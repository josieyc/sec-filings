from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
import time
import zipfile
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET

import pandas as pd
from openai import OpenAI, OpenAIError

from config import (
    BROAD_COVERED_PERSONS_SIGNAL,
    CHECKPOINT_EVERY,
    DETAIL_OUTPUT_FIELDS,
    LOCAL_LLM_HOSTS,
    MAIN_OUTPUT_FIELDS,
    MAX_LLM_CHARS,
    OLLAMA_CONTEXT_WINDOW_DEFAULT,
    POLICY_ANALYSIS_PROMPT,
    POLICY_CATEGORY_NAMES,
    POLICY_EXCEPTION_SIGNAL,
    POLICY_EXCEPTION_NEGATION_SIGNAL,
    POLICY_OUTPUT_LABELS,
    POLICY_RESPONSE_SCHEMA,
    POLICY_SIGNAL,
    POLICY_UNSCOPED_EXCEPTION_SIGNAL,
    PROGRESS_EVERY,
    OUTPUT_DIR_DEFAULT,
    STEP2_INPUT_DIR_DEFAULT,
    TERM_PATTERNS,
    LIMITED_COVERED_PERSONS_SIGNAL,
    OWNERSHIP_GUIDELINE_SCOPE_SIGNAL,
    XLSX_SNAPSHOT_EVERY,
)
from common import (
    _ProgressReporter,
    _filing_year,
    decode_matched_categories,
    _progress_paths,
    _remove_progress_files,
    _read_processed_rows,
    _result_row,
    _snapshot_years,
    _flush_year_progress,
    _year_output_path,
    normalize_for_match,
    is_non_policy_pledge_noise
)

def _select_paragraphs_for_llm(
    paragraphs: list[dict[str, str]], max_chars: int
) -> list[dict[str, str]]:
    """依優先順序選取不超過 max_chars 的段落，確保本地 LLM 上下文視窗不被溢位截斷。"""
    if max_chars <= 0:
        return []

    overhead = 20
    ranked = sorted(
        enumerate(paragraphs),
        key=lambda item: (
            0 if POLICY_SIGNAL.search(item[1]["paragraph"]) else 1,
            item[0],
        ),
    )
    selected: dict[int, dict[str, str]] = {}
    used_chars = 0

    category_budget = max_chars // len(POLICY_CATEGORY_NAMES)
    for category in POLICY_CATEGORY_NAMES:
        if any(
            TERM_PATTERNS[category].search(paragraph["paragraph"])
            for paragraph in selected.values()
        ):
            continue

        available = min(category_budget, max_chars - used_chars)
        if available <= overhead:
            continue
        candidates = [
            (index, paragraph)
            for index, paragraph in ranked
            if category in paragraph["categories"].split("；")
            and index not in selected
        ]
        for index, paragraph in candidates:
            text = paragraph["paragraph"]
            if len(text) + overhead <= available:
                selected[index] = paragraph
                used_chars += len(text) + overhead
                break

            truncated_text = text[: available - overhead]
            if TERM_PATTERNS[category].search(truncated_text):
                truncated = dict(paragraph)
                truncated["paragraph"] = truncated_text
                selected[index] = truncated
                used_chars += len(truncated_text) + overhead
                break

    for index, paragraph in ranked:
        if index in selected:
            continue
        text = paragraph["paragraph"]
        if used_chars + len(text) + overhead <= max_chars:
            selected[index] = paragraph
            used_chars += len(text) + overhead

    if not selected and ranked and max_chars > overhead:
        index, paragraph = ranked[0]
        truncated = dict(paragraph)
        truncated["paragraph"] = paragraph["paragraph"][: max_chars - overhead]
        selected[index] = truncated

    return [selected[index] for index in sorted(selected)]

def _citation_numbers(value: Any, policy_key: str) -> list[int]:
    if value is None or value == "":
        return []
    if isinstance(value, int) and not isinstance(value, bool):
        return [value]

    if isinstance(value, str):
        remaining = re.sub(
            r"\d+|paragraphs?|[\[\]、,，;；\s]+",
            "",
            value,
            flags=re.I,
        )
        matches = re.findall(r"\d+", value)
        if not matches or remaining:
            raise ValueError(
                f"LLM response field {policy_key}.citation_paragraphs "
                "must contain paragraph numbers."
            )
        return list(dict.fromkeys(int(number) for number in matches))

    if isinstance(value, list):
        numbers = []
        for item in value:
            if isinstance(item, int) and not isinstance(item, bool):
                numbers.append(item)
            elif isinstance(item, str):
                match = re.fullmatch(r"\s*(?:paragraph\s*)?(\d+)\s*", item, re.I)
                if match is None:
                    raise ValueError(
                        f"LLM response field {policy_key}.citation_paragraphs "
                        "must contain paragraph numbers."
                    )
                numbers.append(int(match.group(1)))
            else:
                raise ValueError(
                    f"LLM response field {policy_key}.citation_paragraphs "
                    "must contain paragraph numbers."
                )
        return list(dict.fromkeys(numbers))

    raise ValueError(
        f"LLM response field {policy_key}.citation_paragraphs "
        "must contain paragraph numbers."
    )
def _extract_policy_sentences(paragraph_text: str, policy_key: str) -> str:
    """在混合段落中只保留屬於目標政策（含其無關鍵字後續補充句）的句子，避免跨政策串擾。"""
    target_pattern = (
        TERM_PATTERNS["anti-pledging related term"]
        if policy_key == "anti_pledging"
        else TERM_PATTERNS["anti-hedging related term"]
    )
    other_pattern = (
        TERM_PATTERNS["anti-hedging related term"]
        if policy_key == "anti_pledging"
        else TERM_PATTERNS["anti-pledging related term"]
    )

    sentences = [
        s.strip()
        for s in re.split(r"(?<=[.!?;])\s+", paragraph_text.strip())
        if s.strip()
    ]
    if len(sentences) <= 1:
        return paragraph_text.strip()

    kept: list[str] = []
    current_belongs_to_target = True
    for sentence in sentences:
        has_target = bool(target_pattern.search(sentence))
        has_other = bool(other_pattern.search(sentence))
        if has_target:
            current_belongs_to_target = True
            kept.append(sentence)
        elif has_other:
            current_belongs_to_target = False
        elif current_belongs_to_target:
            kept.append(sentence)

    return " ".join(kept) if kept else paragraph_text.strip()

def _policy_clauses(
    sentence: str,
    target_pattern: re.Pattern[str],
    other_pattern: re.Pattern[str],
) -> list[str]:
    clauses = re.split(r"\s+\b(?:and|but|while|whereas)\b\s+", sentence, flags=re.I)
    if len(clauses) < 2:
        return [sentence]

    has_separate_policy_statements = any(
        (
            target_pattern.search(left) and other_pattern.search(right)
            or other_pattern.search(left) and target_pattern.search(right)
        )
        and POLICY_SIGNAL.search(left)
        and POLICY_SIGNAL.search(right)
        for index, left in enumerate(clauses[:-1])
        for right in clauses[index + 1 :]
    )
    return clauses if has_separate_policy_statements else [sentence]

def _policy_has_exception(evidence: str, policy_key: str) -> bool:
    target_pattern = (
        TERM_PATTERNS["anti-pledging related term"]
        if policy_key == "anti_pledging"
        else TERM_PATTERNS["anti-hedging related term"]
    )
    other_pattern = (
        TERM_PATTERNS["anti-hedging related term"]
        if policy_key == "anti_pledging"
        else TERM_PATTERNS["anti-pledging related term"]
    )

    for paragraph_text in re.split(r"\n{2,}", evidence):
        follows_policy_statement = False
        sentences = re.split(r"(?<=[.!?;])\s+|\n+", paragraph_text.strip())
        for sentence in sentences:
            if not sentence:
                continue
            for clause in _policy_clauses(sentence, target_pattern, other_pattern):
                has_target = bool(target_pattern.search(clause))
                has_other = bool(other_pattern.search(clause))
                exception_text = POLICY_EXCEPTION_NEGATION_SIGNAL.sub("", clause)
                has_exception = bool(POLICY_EXCEPTION_SIGNAL.search(exception_text))

                if has_target and has_exception:
                    return True
                if (
                    not has_target
                    and not has_other
                    and follows_policy_statement
                    and POLICY_UNSCOPED_EXCEPTION_SIGNAL.search(clause)
                    and has_exception
                ):
                    return True

                if has_target:
                    follows_policy_statement = True
                elif has_other or not (
                    follows_policy_statement
                    and POLICY_UNSCOPED_EXCEPTION_SIGNAL.search(clause)
                ):
                    follows_policy_statement = False

    return False
def _request_ollama_chat(
    base_url: str,
    model: str,
    messages: list[dict[str, str]],
    num_ctx: int,
) -> tuple[str, int | None]:
    api_base_url = base_url.rstrip("/")
    if api_base_url.casefold().endswith("/v1"):
        api_base_url = api_base_url[:-3]
    request_url = f"{api_base_url}/api/chat"
    payload = {
        "model": model,
        "messages": messages,
        "format": POLICY_RESPONSE_SCHEMA,
        "stream": False,
        "options": {
            "num_ctx": num_ctx,
            "num_predict": 1600,
            "temperature": 0,
        },
    }
    request = Request(
        request_url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urlopen(request, timeout=300) as response:
        result = json.loads(response.read().decode("utf-8"))
    if not isinstance(result, dict):
        raise ValueError("Ollama returned an invalid chat response.")
    message = result.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str) or not content.strip():
        raise ValueError("Ollama returned an empty policy analysis.")
    prompt_tokens = result.get("prompt_eval_count")
    if isinstance(prompt_tokens, bool) or not isinstance(prompt_tokens, int):
        prompt_tokens = None
    return content, prompt_tokens

def analyze_policy_candidates(
    paragraphs: list[dict[str, str]],
    client: OpenAI,
    model: str,
    max_chars: int = MAX_LLM_CHARS,
    num_ctx: int = OLLAMA_CONTEXT_WINDOW_DEFAULT,
    ollama_base_url: str | None = None,
) -> dict[str, dict[str, Any]]:
    if num_ctx < 1:
        raise ValueError("num_ctx must be greater than zero.")

    eligible_paragraphs = [
        paragraph
        for paragraph in paragraphs
        if not is_non_policy_pledge_noise(paragraph["paragraph"])
    ]
    selected_paragraphs = _select_paragraphs_for_llm(
        eligible_paragraphs, max_chars
    )
    numbered_paragraphs = list(enumerate(selected_paragraphs, start=1))

    paragraphs_by_policy = {
        policy_key: [
            (paragraph_number, paragraph)
            for paragraph_number, paragraph in numbered_paragraphs
            if category in paragraph["categories"].split("；")
        ]
        for policy_key, category in (
            ("anti_pledging", "anti-pledging related term"),
            ("anti_hedging", "anti-hedging related term"),
        )
    }

    def request_policy_analysis(
        user_content: str,
    ) -> tuple[dict[str, Any], int | None]:
        messages = [
            {"role": "system", "content": POLICY_ANALYSIS_PROMPT},
            {"role": "user", "content": user_content},
        ]
        if ollama_base_url:
            content, prompt_tokens = _request_ollama_chat(
                ollama_base_url,
                model,
                messages,
                num_ctx,
            )
        else:
            completion = client.chat.completions.create(
                model=model,
                messages=messages,
                response_format={"type": "json_object"},
                max_tokens=1600,
                temperature=0,
            )
            if not completion.choices:
                raise ValueError("LLM returned an empty policy analysis.")
            content = completion.choices[0].message.content
            if not isinstance(content, str) or not content.strip():
                raise ValueError("LLM returned an empty policy analysis.")
            usage = getattr(completion, "usage", None)
            prompt_tokens = getattr(usage, "prompt_tokens", None)
            if isinstance(prompt_tokens, bool) or not isinstance(prompt_tokens, int):
                prompt_tokens = None

        cleaned = content.strip()
        if cleaned.startswith("```"):
            lines = cleaned.splitlines()
            if lines[-1].strip() == "```":
                cleaned = "\n".join(lines[1:-1]).strip()
        response = json.loads(cleaned)
        if not isinstance(response, dict):
            raise ValueError("LLM policy analysis must be a JSON object.")
        return response, prompt_tokens

    def candidate_payload(
        policy_paragraphs: list[tuple[int, dict[str, str]]],
        correction: str = "",
    ) -> str:
        payload = json.dumps(
            {
                "candidate_paragraphs": "\n\n".join(
                    f"[Paragraph {paragraph_number}]\n{paragraph['paragraph']}"
                    for paragraph_number, paragraph in policy_paragraphs
                )
            },
            ensure_ascii=False,
        )
        if correction:
            return f"{payload}\n\n{correction}"
        return payload

    result, initial_prompt_tokens = request_policy_analysis(
        candidate_payload(numbered_paragraphs)
    )
    for policy_key in POLICY_OUTPUT_LABELS:
        if isinstance(result.get(policy_key), dict):
            continue
        if not paragraphs_by_policy[policy_key]:
            result[policy_key] = {
                "prohibition_status": 0,
                "scope_object_score": 0,
                "wording_rigor_score": 0,
                "evidence": "",
                "citation_paragraphs": "",
            }
            continue

        correction = (
            f"The previous response omitted the required {policy_key} object. "
            "Return a complete JSON object following the exact system schema, "
            f"including {policy_key}."
        )
        repaired_result, retry_prompt_tokens = request_policy_analysis(
            candidate_payload(paragraphs_by_policy[policy_key], correction)
        )
        repaired_policy = repaired_result.get(policy_key)
        if not isinstance(repaired_policy, dict):
            returned_keys = ", ".join(str(key) for key in repaired_result) or "none"
            raise ValueError(
                f"LLM response is missing {policy_key} after a targeted retry "
                f"(returned keys: {returned_keys}; prompt tokens: "
                f"initial={initial_prompt_tokens or 'unreported'}, "
                f"retry={retry_prompt_tokens or 'unreported'}, num_ctx={num_ctx})."
            )
        result[policy_key] = repaired_policy

    for policy_key in POLICY_OUTPUT_LABELS:
        policy = result.get(policy_key)
        if not isinstance(policy, dict):
            raise ValueError(f"LLM response is missing {policy_key}.")

        if not paragraphs_by_policy[policy_key]:
            policy["prohibition_status"] = 0
            policy["scope_object_score"] = 0
            policy["wording_rigor_score"] = 0
            policy["evidence"] = ""
            policy["citation_paragraphs"] = ""
            continue

        evidence = policy.get("evidence")
        if evidence is None:
            evidence = ""
        if not isinstance(evidence, str):
            raise ValueError(
                f"LLM response field {policy_key}.evidence must be a string."
            )
        policy["evidence"] = evidence

        citation_value = policy.get("citation_paragraphs")
        if citation_value is None:
            citation_value = ""
        if isinstance(citation_value, list):
            citation_numbers = _citation_numbers(citation_value, policy_key)
            citation_value = ", ".join(str(number) for number in citation_numbers)
        if not isinstance(citation_value, str):
            raise ValueError(
                f"LLM response field {policy_key}.citation_paragraphs must be a string."
            )
        policy["citation_paragraphs"] = citation_value

        def coerce_integer(value: Any, field_name: str) -> int:
            if isinstance(value, bool):
                raise ValueError(
                    f"LLM returned an unsupported {field_name} for {policy_key}."
                )
            if isinstance(value, int):
                return value
            if isinstance(value, str):
                stripped = value.strip()
                if re.fullmatch(r"[0-3]", stripped):
                    return int(stripped)
            raise ValueError(
                f"LLM returned an unsupported {field_name} for {policy_key}."
            )

        status = coerce_integer(
            policy.get("prohibition_status"), "prohibition_status"
        )
        if status not in {0, 1, 2}:
            raise ValueError(
                f"LLM returned an unsupported prohibition_status for {policy_key}."
            )
        policy["prohibition_status"] = status

        # 若無政策（status == 0），直接強制歸 0 並清空證據，避免本地 LLM 偶發誤填造成整筆失敗
        if status == 0:
            policy["scope_object_score"] = 0
            policy["wording_rigor_score"] = 0
            policy["evidence"] = ""
            policy["citation_paragraphs"] = ""
            continue

        scope_score = coerce_integer(
            policy.get("scope_object_score"), "scope_object_score"
        )
        wording_score = coerce_integer(
            policy.get("wording_rigor_score"), "wording_rigor_score"
        )
        policy["scope_object_score"] = scope_score
        policy["wording_rigor_score"] = wording_score

        if scope_score not in {1, 2, 3} or wording_score not in {1, 2, 3}:
            raise ValueError(
                f"LLM policy scores for {policy_key} must be integers from 1 to 3."
            )

        evidence = policy["evidence"].strip()
        normalized_sources = [
            (paragraph_number, paragraph, normalize_for_match(paragraph["paragraph"]))
            for paragraph_number, paragraph in paragraphs_by_policy[policy_key]
        ]

        def find_evidence_paragraphs(evidence_text: str) -> list[int]:
            chunks = [
                normalize_for_match(chunk)
                for chunk in re.split(
                    r"\.{3,}|…|\n+|(?<=[.!?])\s+", evidence_text
                )
                if normalize_for_match(chunk)
            ]
            if not chunks:
                return []

            matched_numbers: list[int] = []
            for chunk in chunks:
                chunk_hits = [
                    paragraph_number
                    for paragraph_number, _, norm_text in normalized_sources
                    if chunk in norm_text
                ]
                if not chunk_hits:
                    return []
                matched_numbers.extend(chunk_hits)
            return list(dict.fromkeys(matched_numbers))

        matched_paragraph_numbers = find_evidence_paragraphs(evidence)

        provided_citation_numbers = (
            _citation_numbers(citation_value, policy_key) if citation_value else []
        )
        valid_citation_set = {
            paragraph_number
            for paragraph_number, _ in paragraphs_by_policy[policy_key]
        }
        provided_citation_numbers = [
            number
            for number in provided_citation_numbers
            if number in valid_citation_set
        ]

        matched_paragraph_numbers = list(dict.fromkeys(matched_paragraph_numbers))
        citation_numbers = [
            number
            for number in matched_paragraph_numbers
            if number in provided_citation_numbers
        ]
        if not citation_numbers:
            citation_numbers = (
                matched_paragraph_numbers or provided_citation_numbers
            )

        paragraph_lookup = dict(paragraphs_by_policy[policy_key])
        # --- 新增：排除激勵計畫不可轉讓條款與持股表已質押附註 ---
        if policy_key == "anti_pledging" and citation_numbers:
            non_noise_citations = [
                number
                for number in citation_numbers
                if not is_non_policy_pledge_noise(
                    paragraph_lookup[number]["paragraph"]
                )
            ]
            if not non_noise_citations:
                policy["prohibition_status"] = 0
                policy["scope_object_score"] = 0
                policy["wording_rigor_score"] = 0
                policy["evidence"] = ""
                policy["citation_paragraphs"] = ""
                continue
            citation_numbers = non_noise_citations
        open_exception_numbers = {
            number
            for number in citation_numbers
            if re.search(
                r"\b(?:provided that|subject to|except that)\s*:\s*$",
                _extract_policy_sentences(
                    paragraph_lookup[number]["paragraph"], policy_key
                ),
                re.I,
            )
        }
        supplemental_number = None
        if open_exception_numbers:
            for number, paragraph, _ in normalized_sources:
                if number <= max(open_exception_numbers) or number in citation_numbers:
                    continue
                source_evidence = _extract_policy_sentences(
                    paragraph["paragraph"], policy_key
                )
                complete_sentences = re.split(
                    r"(?<=[.!?])\s+", source_evidence.strip()
                )
                if any(
                    sentence.rstrip().endswith((".", "!", "?"))
                    and _policy_has_exception(sentence, policy_key)
                    for sentence in complete_sentences
                ):
                    supplemental_number = number
                    break

        if supplemental_number is not None:
            citation_numbers = sorted(
                set(citation_numbers + [supplemental_number])
            )

        evidence_parts = []
        for number in citation_numbers:
            source_evidence = _extract_policy_sentences(
                paragraph_lookup[number]["paragraph"], policy_key
            )
            if number in open_exception_numbers and supplemental_number is not None:
                sentences = re.split(
                    r"(?<=[.!?])\s+", source_evidence.strip()
                )
                if sentences and re.search(
                    r"\b(?:provided that|subject to|except that)\s*:\s*$",
                    sentences[-1],
                    re.I,
                ):
                    sentences.pop()
                    source_evidence = " ".join(sentences).strip()
            if source_evidence:
                evidence_parts.append(source_evidence)
        evidence = "\n\n".join(evidence_parts)

        # Rebuild evidence from source sentences so it is always verbatim.
        if evidence and _policy_has_exception(evidence, policy_key):
            status = 2
            policy["prohibition_status"] = status
            wording_score = min(wording_score, 2)
            policy["wording_rigor_score"] = wording_score

        if (
            scope_score == 3
            and LIMITED_COVERED_PERSONS_SIGNAL.search(evidence)
            and not BROAD_COVERED_PERSONS_SIGNAL.search(evidence)
        ) or (
            scope_score == 3
            and OWNERSHIP_GUIDELINE_SCOPE_SIGNAL.search(evidence)
        ):
            scope_score = 2
            policy["scope_object_score"] = scope_score

        if not evidence or not valid_citation_set or not citation_numbers:
            raise ValueError(
                f"LLM policy for {policy_key} has no source paragraph "
                "to support a confirmed policy."
            )
        policy["evidence"] = evidence
        policy["citation_paragraphs"] = ", ".join(
            str(number) for number in citation_numbers
        )

    return result


def _step2_row_is_complete(row: dict[str, str]) -> bool:
    status = row.get("Scan Status", "")
    if status == "Candidate paragraphs found":
        score_fields = (
            "anti-pledging policy Status",
            "anti-hedging policy Status",
            "anti-pledging Scope and Covered Persons Score",
            "anti-pledging Wording Rigor Score",
            "anti-hedging Scope and Covered Persons Score",
            "anti-hedging Wording Rigor Score",
        )
        return all(
            str(row.get(field, "")).strip() in {"0", "1", "2", "3"}
            for field in score_fields
        )
    return status != "LLM analysis failed"


def _candidate_year_from_filename(filename: str) -> int | None:
    stem = os.path.splitext(filename)[0]
    prefix = "def14a_policy_mentions_"
    if stem.startswith(prefix):
        stem = stem[len(prefix) :]
    if stem.casefold() == "unknown":
        return None
    return _filing_year(stem)


def process_candidate_workbooks(
    input_dir: str,
    output_dir: str = OUTPUT_DIR_DEFAULT,
    *,
    client: OpenAI,
    model: str = "llama3:latest",
    max_llm_chars: int = MAX_LLM_CHARS,
    start_year: int | None = None,
    end_year: int | None = None,
    num_ctx: int = OLLAMA_CONTEXT_WINDOW_DEFAULT,
    ollama_base_url: str | None = None,
    resume: bool = False,
) -> tuple[int, int]:
    if start_year is not None and end_year is not None and start_year > end_year:
        raise ValueError("--start-year must be less than or equal to --end-year.")
    if num_ctx < 1:
        raise ValueError("--num-ctx must be greater than zero.")
    if max_llm_chars < 1000:
        raise ValueError("--max-llm-chars must be 1000 or greater.")
    if (
        os.path.abspath(input_dir).casefold()
        == os.path.abspath(output_dir).casefold()
    ):
        raise ValueError("Step 2 input and output directories must be different.")

    candidates: list[tuple[int | None, str]] = []
    candidate_years: set[int | None] = set()
    for filename in sorted(os.listdir(input_dir)):
        if filename.startswith("~$") or not filename.lower().endswith(".xlsx"):
            continue
        year = _candidate_year_from_filename(filename)
        if year is None and os.path.splitext(filename)[0].casefold() != "unknown":
            continue
        if start_year is not None and (year is None or year < start_year):
            continue
        if end_year is not None and (year is None or year > end_year):
            continue
        if year in candidate_years:
            raise ValueError(f"More than one candidate workbook found for {year!r}.")
        candidate_years.add(year)
        candidates.append((year, os.path.join(input_dir, filename)))

    if not candidates:
        raise ValueError(f"No annual candidate workbooks found in {input_dir!r}.")

    os.makedirs(output_dir, exist_ok=True)
    year_states: dict[str, dict[str, Any]] = {}
    progress = _ProgressReporter()
    started_at = time.monotonic()
    scanned = 0
    resumed_skips = 0
    mentions_found = 0
    last_snapshot_scanned: int | None = None

    def print_progress(label: str) -> None:
        elapsed = time.monotonic() - started_at
        rate = scanned / elapsed if elapsed else 0
        print(
            f"Step 2 progress: processed={scanned}; resumed skips={resumed_skips}; "
            f"candidate filings={mentions_found}; average={rate:.2f} filings/s; "
            f"elapsed={elapsed:.0f}s; year={label}.",
            flush=True,
        )

    try:
        records_seen = 0
        for year, candidate_path in candidates:
            year_label = f"{year:04d}" if year is not None else "unknown"
            progress.update(f"Reading candidate workbook for {year_label}")
            with pd.ExcelFile(candidate_path, engine="openpyxl") as workbook:
                if workbook.sheet_names != [
                    "Main Analysis Table",
                    "Raw Paragraph Detail",
                ]:
                    raise ValueError(
                        f"{candidate_path!r} does not contain the expected worksheets."
                    )
                main_frame = pd.read_excel(
                    workbook,
                    sheet_name="Main Analysis Table",
                    dtype=str,
                    keep_default_na=False,
                )
                detail_frame = pd.read_excel(
                    workbook,
                    sheet_name="Raw Paragraph Detail",
                    dtype=str,
                    keep_default_na=False,
                )
            if list(main_frame.columns) != list(MAIN_OUTPUT_FIELDS):
                raise ValueError(
                    f"{candidate_path!r} has an invalid Main Analysis Table schema."
                )
            if list(detail_frame.columns) != list(DETAIL_OUTPUT_FIELDS):
                raise ValueError(
                    f"{candidate_path!r} has an invalid Raw Paragraph Detail schema."
                )

            details_by_key: dict[str, list[dict[str, str]]] = {}
            for detail in detail_frame.to_dict(orient="records"):
                details_by_key.setdefault(
                    str(detail.get("PRIMARY KEY", "")), []
                ).append(detail)

            output_path = _year_output_path(output_dir, year)
            main_progress_path, detail_progress_path = _progress_paths(output_path)
            processed_rows = (
                _read_processed_rows(
                    output_path,
                    main_progress_path,
                    detail_progress_path,
                    completed_predicate=_step2_row_is_complete,
                )
                if resume
                else set()
            )
            file_mode = "a" if resume else "w"
            main_file = open(
                main_progress_path, file_mode, encoding="utf-8-sig", newline=""
            )
            detail_file = open(
                detail_progress_path, file_mode, encoding="utf-8-sig", newline=""
            )
            main_writer = csv.DictWriter(
                main_file, fieldnames=MAIN_OUTPUT_FIELDS
            )
            detail_writer = csv.DictWriter(
                detail_file, fieldnames=DETAIL_OUTPUT_FIELDS
            )
            if not resume:
                main_writer.writeheader()
                detail_writer.writeheader()
            state = {
                "output_path": output_path,
                "main_progress_path": main_progress_path,
                "detail_progress_path": detail_progress_path,
                "main_file": main_file,
                "detail_file": detail_file,
                "main_writer": main_writer,
                "detail_writer": detail_writer,
                "processed_rows": processed_rows,
                "dirty": True,
            }
            year_states[year_label] = state

            for source_row in main_frame.to_dict(orient="records"):
                records_seen += 1
                primary_key = str(source_row.get("PRIMARY KEY", ""))
                if primary_key in processed_rows:
                    resumed_skips += 1
                    if records_seen == 1 or records_seen % PROGRESS_EVERY == 0:
                        print_progress(year_label)
                    continue

                scanned += 1
                status = str(source_row.get("Scan Status", ""))
                output_row = {
                    field: source_row.get(field, "") for field in MAIN_OUTPUT_FIELDS
                }
                if status in {"Candidate paragraphs found", "LLM analysis failed"}:
                    mentions_found += 1
                    candidate_details = [
                        detail
                        for detail in details_by_key.get(primary_key, [])
                        if detail.get("Original Relevant Paragraph", "")
                        and detail.get("Original Relevant Paragraph") != "0"
                        and detail.get("Matched Category", "") != "0"
                    ]
                    paragraphs = [
                        {
                            "categories": "；".join(
                                category
                                for category in POLICY_CATEGORY_NAMES
                                if category
                                in decode_matched_categories(
                                    str(detail.get("Matched Category", ""))
                                )
                            ),
                            "paragraph": str(
                                detail.get("Original Relevant Paragraph", "")
                            ),
                        }
                        for detail in candidate_details
                    ]
                    if not paragraphs:
                        output_row["Scan Status"] = "LLM analysis failed"
                        output_row["Error"] = (
                            "Candidate filing has no raw paragraph detail to analyze."
                        )
                    else:
                        record = {
                            "cik": source_row.get("CIK", ""),
                            "filedate": source_row.get("FILEDATE", ""),
                            "filename": source_row.get("Filing Link", ""),
                            "source_row": records_seen,
                        }
                        try:
                            progress.update(
                                f"Analyzing {len(paragraphs)} paragraph(s) "
                                f"for filing {primary_key} (year={year_label})"
                            )
                            llm_analysis = analyze_policy_candidates(
                                paragraphs,
                                client,
                                model,
                                max_chars=max_llm_chars,
                                num_ctx=num_ctx,
                                ollama_base_url=ollama_base_url,
                            )
                        except (
                            OpenAIError,
                            HTTPError,
                            URLError,
                            TimeoutError,
                            OSError,
                            ValueError,
                        ) as error:
                            output_row = _result_row(
                                record,
                                paragraphs=paragraphs,
                                status="LLM analysis failed",
                                error=str(error),
                            )
                            print(
                                f"{primary_key}: LLM error: {error}",
                                file=sys.stderr,
                                flush=True,
                            )
                        else:
                            output_row = _result_row(
                                record,
                                paragraphs=paragraphs,
                                llm_analysis=llm_analysis,
                                status="Candidate paragraphs found",
                            )

                main_writer.writerow(
                    {field: output_row.get(field, "") for field in MAIN_OUTPUT_FIELDS}
                )
                detail_writer.writerows(
                    {
                        field: detail.get(field, "")
                        for field in DETAIL_OUTPUT_FIELDS
                    }
                    for detail in details_by_key.get(primary_key, [])
                )
                state["dirty"] = True
                if _step2_row_is_complete(output_row):
                    processed_rows.add(primary_key)
                if scanned % CHECKPOINT_EVERY == 0:
                    _flush_year_progress(year_states)
                if scanned % XLSX_SNAPSHOT_EVERY == 0:
                    _snapshot_years(year_states)
                    last_snapshot_scanned = scanned
                if records_seen == 1 or records_seen % PROGRESS_EVERY == 0:
                    print_progress(year_label)

            progress.update(f"Saving completed workbook for {year_label}")
            _flush_year_progress({year_label: state})
            _snapshot_years({year_label: state})
            last_snapshot_scanned = scanned

        if year_states and last_snapshot_scanned != scanned:
            _flush_year_progress(year_states)
            _snapshot_years(year_states)
    finally:
        progress.close()
        for state in year_states.values():
            state["main_file"].close()
            state["detail_file"].close()

    _remove_progress_files(year_states)
    return scanned, mentions_found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Classify candidate paragraphs in yearly SEC workbooks with Ollama or an OpenAI-compatible API."
    )
    parser.add_argument("--input-dir", default=STEP2_INPUT_DIR_DEFAULT)
    parser.add_argument("--output-dir", default=OUTPUT_DIR_DEFAULT)
    parser.add_argument("--start-year", type=int)
    parser.add_argument("--end-year", type=int)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument(
        "--base-url",
        default=os.environ.get(
            "OPENAI_BASE_URL",
            os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434/v1"),
        ),
        help="Ollama URL or OpenAI-compatible API base URL",
    )
    parser.add_argument(
        "--api-key",
        default=os.environ.get("OPENAI_API_KEY") or os.environ.get("OLLAMA_API_KEY"),
        help="Cloud API key; may also be set with OPENAI_API_KEY or OLLAMA_API_KEY",
    )
    parser.add_argument(
        "--model",
        default=os.environ.get(
            "OPENAI_MODEL", os.environ.get("OLLAMA_MODEL", "llama3:latest")
        ),
    )
    parser.add_argument("--num-ctx", type=int, default=OLLAMA_CONTEXT_WINDOW_DEFAULT)
    parser.add_argument("--max-llm-chars", type=int, default=MAX_LLM_CHARS)
    args = parser.parse_args(argv)

    if args.start_year is not None and not 1 <= args.start_year <= 9999:
        parser.error("--start-year must be between 1 and 9999.")
    if args.end_year is not None and not 1 <= args.end_year <= 9999:
        parser.error("--end-year must be between 1 and 9999.")
    if (
        args.start_year is not None
        and args.end_year is not None
        and args.start_year > args.end_year
    ):
        parser.error("--start-year must be less than or equal to --end-year.")
    if args.num_ctx < 1:
        parser.error("--num-ctx must be greater than zero.")
    if args.max_llm_chars < 1000:
        parser.error("--max-llm-chars must be 1000 or greater.")
    is_local_ollama = urlparse(args.base_url).hostname in LOCAL_LLM_HOSTS
    if not is_local_ollama and not args.api_key:
        parser.error(
            "Set --api-key, OPENAI_API_KEY, or OLLAMA_API_KEY for a cloud API."
        )

    client = OpenAI(
        base_url=args.base_url,
        api_key="ollama" if is_local_ollama else args.api_key,
        timeout=300,
        max_retries=0,
    )
    started_at = time.monotonic()
    try:
        scanned, mentions_found = process_candidate_workbooks(
            args.input_dir,
            args.output_dir,
            client=client,
            model=args.model,
            max_llm_chars=args.max_llm_chars,
            start_year=args.start_year,
            end_year=args.end_year,
            num_ctx=args.num_ctx,
            ollama_base_url=args.base_url if is_local_ollama else None,
            resume=args.resume,
        )
    except (
        OSError,
        csv.Error,
        zipfile.BadZipFile,
        ET.ParseError,
        ValueError,
    ) as error:
        print(f"Could not analyze candidate workbooks: {error}", file=sys.stderr)
        return 1
    print(
        f"Finished: processed {scanned} filing(s), "
        f"{mentions_found} filing(s) had candidate paragraph(s). "
        f"Elapsed: {time.monotonic() - started_at:.1f}s. "
        f"Results directory: {args.output_dir}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
