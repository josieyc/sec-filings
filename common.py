from __future__ import annotations

import csv
import html
import os
import posixpath
import re
import sys
import tempfile
import threading
import time
import zipfile
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any, Iterator
from xml.etree import ElementTree as ET

import pandas as pd

from config import (
    COMPLETED_STATUSES,
    DETAIL_OUTPUT_FIELDS,
    LEADING_BULLETS,
    MAIN_OUTPUT_FIELDS,
    MAIN_TEXT_OUTPUT_FIELDS,
    NO_POLICY_TEXT_VALUE,
    POLICY_OUTPUT_LABELS,
    PROGRESS_HEARTBEAT_SECONDS,
    EQUITY_AWARD_NONTRANSFER_RE,
    EQUITY_PLAN_PLEDGE_NOISE_PATTERN,
    POSITIVE_PLEDGE_FOOTNOTE_RE,
    CHANGE_CONTROL_PLEDGE_DISCLOSURE_PATTERN,
    NON_POLICY_BUSINESS_COLLATERAL_PATTERN,
    NON_POLICY_CORPORATE_HEDGING_PATTERN,
    STOCKHOLDER_ADVANCE_NOTICE_NOISE_PATTERN,
    POLICY_SIGNAL_RE,
    POLICY_SIGNAL,
    POLICY_BODY_VERB_SIGNAL,
    POLICY_ACTIVITY_RESTRICTION_SIGNAL,
    NON_POLICY_INVESTMENT_BACKGROUND_RE,
    CHARITABLE_GIVING_NOISE_RE,
    UNIVERSITY_GIVING_NOISE_RE,
)

class _ProgressReporter:
    def __init__(self, interval: float = PROGRESS_HEARTBEAT_SECONDS) -> None:
        self.interval = interval
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._message = "Reading input workbook"
        self._updated_at = time.monotonic()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def update(self, message: str) -> None:
        with self._lock:
            self._message = message
            self._updated_at = time.monotonic()

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            with self._lock:
                message = self._message
                elapsed = time.monotonic() - self._updated_at
            if message and elapsed >= self.interval:
                print(
                    f"Still working ({elapsed:.0f}s): {message}",
                    file=sys.stderr,
                    flush=True,
                )

    def close(self) -> None:
        self._stop.set()
        self._thread.join()

def _tag_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]

def _workbook_parts(archive: zipfile.ZipFile) -> tuple[str, list[str]]:
    workbook = ET.fromstring(archive.read("xl/workbook.xml"))
    relationships = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
    targets = {
        relationship.attrib["Id"]: relationship.attrib["Target"]
        for relationship in relationships
    }
    sheet = next(
        (element for element in workbook.iter() if _tag_name(element.tag) == "sheet"),
        None,
    )
    if sheet is None:
        raise ValueError("The workbook does not contain a worksheet.")
    relation_id = next(
        value for key, value in sheet.attrib.items() if _tag_name(key) == "id"
    )
    target = targets.get(relation_id)
    if not target:
        raise ValueError("Could not locate the workbook's first worksheet.")
    worksheet_path = (
        target.lstrip("/")
        if target.startswith("/")
        else posixpath.normpath(posixpath.join("xl", target))
    )

    shared_strings: list[str] = []
    if "xl/sharedStrings.xml" in archive.namelist():
        root = ET.fromstring(archive.read("xl/sharedStrings.xml"))
        for item in root.iter():
            if _tag_name(item.tag) == "si":
                shared_strings.append(
                    "".join(
                        text.text or ""
                        for text in item.iter()
                        if _tag_name(text.tag) == "t"
                    )
                )
    return worksheet_path, shared_strings

def _cell_value(cell: ET.Element, shared_strings: list[str]) -> str:
    cell_type = cell.attrib.get("t")
    if cell_type == "inlineStr":
        return "".join(
            text.text or ""
            for text in cell.iter()
            if _tag_name(text.tag) == "t"
        )
    value = next(
        (child.text or "" for child in cell if _tag_name(child.tag) == "v"),
        "",
    )
    if cell_type == "s" and value:
        return shared_strings[int(value)]
    return value

def read_workbook_records(
    path: str, start_row: int, end_row: int | None
) -> Iterator[dict[str, Any]]:
    """Yield data rows from an XLSX worksheet without loading the full sheet."""
    with zipfile.ZipFile(path) as archive:
        worksheet_path, shared_strings = _workbook_parts(archive)
        with archive.open(worksheet_path) as worksheet:
            headers: dict[str, str] = {}
            for _, element in ET.iterparse(worksheet, events=("end",)):
                if _tag_name(element.tag) != "row":
                    continue
                row_number = int(element.attrib.get("r", "0"))
                values: dict[str, str] = {}
                for cell in element:
                    if _tag_name(cell.tag) != "c":
                        continue
                    reference = cell.attrib.get("r", "")
                    column_match = re.match(r"[A-Z]+", reference)
                    if column_match:
                        values[column_match.group(0)] = _cell_value(
                            cell, shared_strings
                        )

                if row_number == 1:
                    headers = {
                        column: value.strip().casefold()
                        for column, value in values.items()
                        if value.strip()
                    }
                elif start_row <= row_number and (
                    end_row is None or row_number <= end_row
                ):
                    record = {
                        headers[column]: value
                        for column, value in values.items()
                        if column in headers
                    }
                    if any(value.strip() for value in record.values()):
                        record["source_row"] = row_number
                        yield record

                element.clear()
                if end_row is not None and row_number >= end_row:
                    break

def _format_filing_date(value: str) -> str:
    try:
        date = datetime(1899, 12, 30) + timedelta(days=float(value))
    except (OverflowError, ValueError):
        return value
    return date.strftime("%Y-%m-%d")

def _filing_year(value: Any) -> int | None:
    text = str(value or "").strip()
    if not text:
        return None

    if re.fullmatch(r"\d{4}", text):
        return int(text)

    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        return datetime.fromisoformat(normalized).year
    except ValueError:
        pass

    for date_format in (
        "%m/%d/%Y",
        "%Y/%m/%d",
        "%d-%b-%Y",
        "%b %d, %Y",
        "%B %d, %Y",
    ):
        try:
            return datetime.strptime(text, date_format).year
        except ValueError:
            continue

    try:
        return (datetime(1899, 12, 30) + timedelta(days=float(text))).year
    except (OverflowError, ValueError):
        return None

def _primary_key(record: dict[str, Any]) -> str:
    cik = str(record.get("cik", "") or "")
    filing_date = _format_filing_date(str(record.get("filedate", "") or ""))
    key = f"{cik}|{filing_date}"
    if _filing_year(record.get("filedate", "")) is None:
        fallback = str(record.get("filename", "") or "").strip()
        if not fallback:
            fallback = str(record.get("source_row", "") or "")
        if fallback:
            return f"{key}|{fallback}"
    return key

def _year_output_path(output_dir: str, year: int | None) -> str:
    year_label = f"{year:04d}" if year is not None else "unknown"
    return os.path.join(output_dir, f"def14a_policy_mentions_{year_label}.xlsx")

def normalize_for_match(text: str) -> str:
    text = html.unescape(text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = text.translate(
        str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"'})
    )
    text = re.sub(r"[^A-Za-z0-9\s']", " ", text)
    return re.sub(r"\s+", " ", text).strip().lower()

def encode_matched_categories(categories: str | list[str]) -> str:
    """Encode matched policy categories as 1, 2, or 3 for workbook storage."""
    if isinstance(categories, str):
        category_set = set(categories.replace("；", ";").split(";"))
    else:
        category_set = set(categories)
    category_set = {category.strip() for category in category_set if category.strip()}
    has_pledging = "anti-pledging related term" in category_set
    has_hedging = "anti-hedging related term" in category_set
    if has_pledging and has_hedging:
        return "3"
    if has_pledging:
        return "1"
    if has_hedging:
        return "2"
    return "0"

def decode_matched_categories(categories: str) -> set[str]:
    """Decode workbook category codes while preserving support for old text values."""
    value = str(categories or "").strip()
    if value == "1":
        return {"anti-pledging related term"}
    if value == "2":
        return {"anti-hedging related term"}
    if value == "3":
        return {
            "anti-pledging related term",
            "anti-hedging related term",
        }
    if value == "0":
        return set()
    return {category.strip() for category in value.replace("；", ";").split(";") if category.strip()}

def _result_row(
    record: dict[str, Any],
    *,
    paragraphs: list[dict[str, str]] | None = None,
    llm_analysis: dict[str, dict[str, Any]] | None = None,
    status: str,
    error: str = "",
) -> dict[str, Any]:
    paragraph_rows = paragraphs or []
    filing_date = _format_filing_date(record.get("filedate", ""))
    cik = str(record.get("cik", "") or "")
    has_final_decision = (
        status == "No related terms found"
        or (status == "Candidate paragraphs found" and llm_analysis is not None)
    )

    result: dict[str, Any] = {
        "PRIMARY KEY": _primary_key(record),
        "CIK": cik,
        "FILEDATE": filing_date,
        "Filing Link": str(record.get("filename", "") or "").strip(),
        "paragraphs": paragraph_rows,
        "llm_analysis": llm_analysis or {},
        "Scan Status": status,
        "Error": error,
    }
    for policy_key, label in POLICY_OUTPUT_LABELS.items():
        analysis = (llm_analysis or {}).get(policy_key, {})
        if has_final_decision:
            evidence_text = str(analysis.get("evidence", "") or "").strip()
            result[f"{label} policy Text (LLM Definition)"] = (
                evidence_text if evidence_text else NO_POLICY_TEXT_VALUE
            )
            result[f"{label} policy Status"] = analysis.get("prohibition_status", 0)
            result[f"{label} Scope and Covered Persons Score"] = analysis.get(
                "scope_object_score", 0
            )
            result[f"{label} Wording Rigor Score"] = analysis.get(
                "wording_rigor_score", 0
            )
        else:
            # 若下載／LLM 失敗，或有候選段落但未啟用 --llm，留白避免與真正的 0 混淆
            result[f"{label} policy Text (LLM Definition)"] = ""
            result[f"{label} policy Status"] = ""
            result[f"{label} Scope and Covered Persons Score"] = ""
            result[f"{label} Wording Rigor Score"] = ""
    return result

def validate_user_agent(user_agent: str) -> None:
    try:
        user_agent.encode("latin-1")
    except UnicodeEncodeError as error:
        raise ValueError(
            "SEC_USER_AGENT must use ASCII/Latin-1 characters. "
            "Use a romanized name and a valid contact email."
        ) from error

def _detail_rows(result: dict[str, Any]) -> list[dict[str, str]]:
    if not result["paragraphs"]:
        if result["Scan Status"] == "No related terms found":
            return [
                {
                    "PRIMARY KEY": result["PRIMARY KEY"],
                    "CIK": result["CIK"],
                    "FILEDATE": result["FILEDATE"],
                    "Paragraph Number": "0",
                    "Matched Category": NO_POLICY_TEXT_VALUE,
                    "Original Relevant Paragraph": NO_POLICY_TEXT_VALUE,
                }
            ]
        return []

    details = []
    for paragraph_number, paragraph in enumerate(result["paragraphs"], start=1):
        details.append(
            {
                "PRIMARY KEY": result["PRIMARY KEY"],
                "CIK": result["CIK"],
                "FILEDATE": result["FILEDATE"],
                "Paragraph Number": str(paragraph_number),
                "Matched Category": encode_matched_categories(paragraph["categories"]),
                "Original Relevant Paragraph": paragraph["paragraph"],
            }
        )
    return details

def _progress_paths(output_path: str) -> tuple[str, str]:
    output_directory = os.path.dirname(os.path.abspath(output_path))
    progress_directory = os.path.join(output_directory, ".progress")
    os.makedirs(progress_directory, exist_ok=True)

    output_name = os.path.basename(output_path)
    progress_paths = (
        os.path.join(progress_directory, output_name + ".main-progress.csv"),
        os.path.join(progress_directory, output_name + ".detail-progress.csv"),
    )
    legacy_paths = (
        output_path + ".main-progress.csv",
        output_path + ".detail-progress.csv",
    )
    for legacy_path, progress_path in zip(legacy_paths, progress_paths):
        if os.path.exists(legacy_path) and not os.path.exists(progress_path):
            os.replace(legacy_path, progress_path)

    return progress_paths

def _remove_progress_files(year_states: dict[str, dict[str, Any]]) -> None:
    progress_directories = set()
    for state in year_states.values():
        for key in ("main_progress_path", "detail_progress_path"):
            progress_path = state[key]
            if os.path.exists(progress_path):
                os.remove(progress_path)
            progress_directories.add(os.path.dirname(progress_path))

    for progress_directory in progress_directories:
        if os.path.isdir(progress_directory) and not os.listdir(progress_directory):
            os.rmdir(progress_directory)

def _write_progress_header(path: str, fields: tuple[str, ...]) -> None:
    with open(path, "w", encoding="utf-8-sig", newline="") as progress_file:
        csv.DictWriter(progress_file, fieldnames=fields).writeheader()

def _initialize_progress_from_workbook(
    output_path: str, main_progress_path: str, detail_progress_path: str
) -> None:
    if not os.path.exists(output_path):
        if not os.path.exists(main_progress_path):
            _write_progress_header(main_progress_path, MAIN_OUTPUT_FIELDS)
        if not os.path.exists(detail_progress_path):
            _write_progress_header(detail_progress_path, DETAIL_OUTPUT_FIELDS)
        return
    try:
        with pd.ExcelFile(output_path, engine="openpyxl") as workbook:
            if workbook.sheet_names != ["Main Analysis Table", "Raw Paragraph Detail"]:
                raise ValueError(
                    "The existing XLSX does not contain the expected worksheets."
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
    except (OSError, ValueError, zipfile.BadZipFile) as error:
        raise ValueError(f"Could not resume from existing XLSX: {error}") from error
    if list(main_frame.columns) != list(MAIN_OUTPUT_FIELDS) or list(
        detail_frame.columns
    ) != list(DETAIL_OUTPUT_FIELDS):
        raise ValueError(
            "The existing XLSX schema does not match this scanner version; "
            "choose a new output file or remove --resume."
        )
    if not os.path.exists(main_progress_path):
        main_frame.to_csv(main_progress_path, index=False, encoding="utf-8-sig")
    if not os.path.exists(detail_progress_path):
        detail_frame.to_csv(detail_progress_path, index=False, encoding="utf-8-sig")

def _read_processed_rows(
    output_path: str,
    main_progress_path: str,
    detail_progress_path: str,
    completed_predicate: Callable[[dict[str, str]], bool] | None = None,
) -> set[str]:
    if not os.path.exists(main_progress_path) or not os.path.exists(
        detail_progress_path
    ):
        _initialize_progress_from_workbook(
            output_path, main_progress_path, detail_progress_path
        )

    csv.field_size_limit(2**31 - 1)
    if completed_predicate is None:
        completed_predicate = (
            lambda row: row.get("Scan Status", "") in COMPLETED_STATUSES
        )
    kept_main_rows: list[dict[str, str]] = []
    processed_rows: set[str] = set()

    with open(main_progress_path, encoding="utf-8-sig", newline="") as progress_file:
        reader = csv.DictReader(progress_file)
        if reader.fieldnames != list(MAIN_OUTPUT_FIELDS):
            raise ValueError("The existing main-table progress has an invalid schema.")
        for row in reader:
            primary_key = row.get("PRIMARY KEY", "")
            # 僅保留成功完成的紀錄；先前下載或 LLM 失敗的列會被清除以便自動重跑
            if primary_key and completed_predicate(row):
                processed_rows.add(primary_key)
                kept_main_rows.append(row)

    kept_detail_rows: list[dict[str, str]] = []
    with open(detail_progress_path, encoding="utf-8-sig", newline="") as progress_file:
        reader = csv.DictReader(progress_file)
        if reader.fieldnames != list(DETAIL_OUTPUT_FIELDS):
            raise ValueError("The existing detail-table progress has an invalid schema.")
        for row in reader:
            if row.get("PRIMARY KEY", "") in processed_rows:
                kept_detail_rows.append(row)

    # 回寫乾淨的已完成進度檔，避免重跑失敗列時產生重複資料
    with open(main_progress_path, "w", encoding="utf-8-sig", newline="") as main_file:
        writer = csv.DictWriter(main_file, fieldnames=MAIN_OUTPUT_FIELDS)
        writer.writeheader()
        writer.writerows(kept_main_rows)

    with open(
        detail_progress_path, "w", encoding="utf-8-sig", newline=""
    ) as detail_file:
        writer = csv.DictWriter(detail_file, fieldnames=DETAIL_OUTPUT_FIELDS)
        writer.writeheader()
        writer.writerows(kept_detail_rows)

    return processed_rows

def _strip_leading_bullets(value: Any) -> Any:
    if isinstance(value, str):
        return LEADING_BULLETS.sub("", value)
    return value

def _write_year_workbook(
    output_path: str, main_progress_path: str, detail_progress_path: str
) -> None:
    csv.field_size_limit(2**31 - 1)
    main_frame = pd.read_csv(
        main_progress_path,
        dtype=str,
        keep_default_na=False,
    ).reindex(columns=MAIN_OUTPUT_FIELDS)
    detail_frame = pd.read_csv(
        detail_progress_path,
        dtype=str,
        keep_default_na=False,
    ).reindex(columns=DETAIL_OUTPUT_FIELDS)

    for column in MAIN_TEXT_OUTPUT_FIELDS:
        main_frame[column] = main_frame[column].map(_strip_leading_bullets)
    detail_frame["Original Relevant Paragraph"] = detail_frame[
        "Original Relevant Paragraph"
    ].map(_strip_leading_bullets)
    detail_frame["Paragraph Number"] = detail_frame["Paragraph Number"].apply(
        lambda value: int(value) if str(value).strip().isdigit() else ""
    )

    numeric_cols = [
        "anti-pledging policy Status",
        "anti-hedging policy Status",
        "anti-pledging Scope and Covered Persons Score",
        "anti-pledging Wording Rigor Score",
        "anti-hedging Scope and Covered Persons Score",
        "anti-hedging Wording Rigor Score",
    ]
    for col in numeric_cols:
        main_frame[col] = main_frame[col].apply(
            lambda value: int(value)
            if str(value).strip() in {"0", "1", "2", "3"}
            else ""
        )

    output_directory = os.path.dirname(os.path.abspath(output_path))
    file_descriptor, temporary_output = tempfile.mkstemp(
        suffix=".xlsx", dir=output_directory
    )
    os.close(file_descriptor)
    try:
        with pd.ExcelWriter(temporary_output, engine="openpyxl") as writer:
            main_frame.to_excel(writer, sheet_name="Main Analysis Table", index=False)
            detail_frame.to_excel(writer, sheet_name="Raw Paragraph Detail", index=False)
            main_sheet = writer.sheets["Main Analysis Table"]
            detail_sheet = writer.sheets["Raw Paragraph Detail"]
            for sheet, fields in (
                (main_sheet, MAIN_OUTPUT_FIELDS),
                (detail_sheet, DETAIL_OUTPUT_FIELDS),
            ):
                key_column = fields.index("PRIMARY KEY") + 1
                key_letter = sheet.cell(row=1, column=key_column).column_letter
                sheet.column_dimensions[key_letter].hidden = True
            link_column = MAIN_OUTPUT_FIELDS.index("Filing Link") + 1
            for row_number in range(2, len(main_frame) + 2):
                cell = main_sheet.cell(row=row_number, column=link_column)
                if cell.value:
                    cell.hyperlink = cell.value
                    cell.style = "Hyperlink"
        os.replace(temporary_output, output_path)
    finally:
        if os.path.exists(temporary_output):
            os.remove(temporary_output)

def _flush_year_progress(year_states: dict[str, dict[str, Any]]) -> None:
    for state in year_states.values():
        for progress_file in (state["detail_file"], state["main_file"]):
            progress_file.flush()
            os.fsync(progress_file.fileno())

def _snapshot_years(year_states: dict[str, dict[str, Any]]) -> None:
    for state in year_states.values():
        if not state["dirty"] and os.path.exists(state["output_path"]):
            continue
        for progress_file in (state["detail_file"], state["main_file"]):
            progress_file.flush()
            os.fsync(progress_file.fileno())
        _write_year_workbook(
            state["output_path"],
            state["main_progress_path"],
            state["detail_progress_path"],
        )
        state["dirty"] = False

def is_non_policy_pledge_noise(text: str) -> bool:
    has_policy_restriction = bool(
        POLICY_ACTIVITY_RESTRICTION_SIGNAL.search(text)
        or (
            POLICY_SIGNAL.search(text)
            and POLICY_BODY_VERB_SIGNAL.search(text)
        )
    )
    # 獎勵計畫條款通常不是公司級政策；明確的政策或持股指引禁令除外
    company_policy_context = re.search(
        r"\b(?:insider\s+trading\s+policy|anti-?pledging\s+policy|hedging\s+policy)\b",
        text,
        re.IGNORECASE,
    ) or re.search(
        r"\b(?:stock|equity)\s+ownership\s+guidelines?\b.{0,180}"
        r"\b(?:prohibit\w*|forbid\w*|ban(?:s|ned|ning)?|"
        r"may\s+not|shall\s+not|do(?:es)?\s+not\s+allow)\b.{0,180}"
        r"\b(?:pledg\w*|hedg\w*)\b",
        text,
        re.IGNORECASE,
    )
    if (
        EQUITY_AWARD_NONTRANSFER_RE.search(text)
        or EQUITY_PLAN_PLEDGE_NOISE_PATTERN.search(text)
    ) and not company_policy_context:
        return True
    # 純揭露已質押股數：只要沒有任何政策規範詞，直接排除
    if POSITIVE_PLEDGE_FOOTNOTE_RE.search(text) and not POLICY_SIGNAL_RE.search(text):
        return True
    if (
        CHANGE_CONTROL_PLEDGE_DISCLOSURE_PATTERN.search(text)
        or NON_POLICY_CORPORATE_HEDGING_PATTERN.search(text)
        or STOCKHOLDER_ADVANCE_NOTICE_NOISE_PATTERN.search(text)
        or NON_POLICY_BUSINESS_COLLATERAL_PATTERN.search(text)
    ) and not has_policy_restriction:
        return True
    if (
        NON_POLICY_INVESTMENT_BACKGROUND_RE.search(text)
        or CHARITABLE_GIVING_NOISE_RE.search(text)
        or UNIVERSITY_GIVING_NOISE_RE.search(text)
    ) and not has_policy_restriction:
        return True
    return False
