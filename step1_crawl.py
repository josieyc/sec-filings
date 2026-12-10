from __future__ import annotations

import argparse
import csv
import gzip
import http.client
import os
import re
import sys
import threading
import time
import unicodedata
import zipfile
import zlib
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from html.parser import HTMLParser
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree as ET

from config import (
    AWARD_PLEDGE_RESTRICTION_PATTERN,
    BLOCK_TAGS,
    CHECKPOINT_EVERY,
    CLIMATE_PLEDGE_INITIATIVE_PATTERN,
    COMPLETED_STATUSES,
    CRAWL_WORKERS_DEFAULT,
    CORPORATE_ASSET_DISPOSITION_PLEDGE_PATTERN,
    DETAIL_OUTPUT_FIELDS,
    IGNORED_TAGS,
    MAIN_OUTPUT_FIELDS,
    POLICY_ACTIVITY_HEADING_PATTERN,
    POLICY_ACTIVITY_RESTRICTION_SIGNAL,
    POLICY_BODY_VERB_SIGNAL,
    POLICY_SECTION_HEADING_PATTERN,
    POLICY_SIGNAL,
    PROGRESS_EVERY,
    SHARE_PLEDGE_DISCLOSURE_PATTERN,
    STEP1_OUTPUT_DIR_DEFAULT,
    TERM_PATTERNS,
    VOID_TAGS,
    WORKBOOK_DEFAULT,
)
from common import (
    _ProgressReporter,
    _detail_rows,
    _filing_year,
    _primary_key,
    _read_processed_rows,
    _result_row,
    _snapshot_years,
    _flush_year_progress,
    _progress_paths,
    _remove_progress_files,
    _year_output_path,
    read_workbook_records,
    validate_user_agent,
    is_non_policy_pledge_noise
)

class _RateLimiter:
    """Thread-safe minimum-interval rate limiter for SEC EDGAR requests."""

    def __init__(self, min_interval: float) -> None:
        self.min_interval = max(0.0, float(min_interval))
        self._lock = threading.Lock()
        self._next_allowed = 0.0

    def acquire(self) -> None:
        if self.min_interval <= 0:
            return
        with self._lock:
            now = time.monotonic()
            scheduled = max(now, self._next_allowed)
            self._next_allowed = scheduled + self.min_interval
        wait_seconds = scheduled - now
        if wait_seconds > 0:
            time.sleep(wait_seconds)


class _KeepAlivePool:
    """Per-thread HTTP/HTTPS Keep-Alive connection cache using Python stdlib."""

    def __init__(self) -> None:
        self._connections: dict[tuple[str, str], http.client.HTTPConnection] = {}

    def get_connection(
        self, scheme: str, netloc: str, timeout: float
    ) -> http.client.HTTPConnection:
        key = (scheme, netloc)
        conn = self._connections.get(key)
        if conn is not None:
            conn.timeout = timeout
            return conn
        if scheme == "https":
            conn = http.client.HTTPSConnection(netloc, timeout=timeout)
        elif scheme == "http":
            conn = http.client.HTTPConnection(netloc, timeout=timeout)
        else:
            raise ValueError(f"Unsupported URL scheme: {scheme!r}")
        self._connections[key] = conn
        return conn

    def drop_connection(self, scheme: str, netloc: str) -> None:
        conn = self._connections.pop((scheme, netloc), None)
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass

    def close_all(self) -> None:
        for conn in self._connections.values():
            try:
                conn.close()
            except OSError:
                pass
        self._connections.clear()


def _extract_charset(content_type: str | None) -> str:
    if not content_type:
        return "utf-8"
    match = re.search(r"charset=([A-Za-z0-9_.:-]+)", content_type, re.I)
    return match.group(1).strip("'\"") if match else "utf-8"


def _decompress_body(raw_bytes: bytes, content_encoding: str | None) -> bytes:
    if not content_encoding:
        return raw_bytes
    encoding = content_encoding.casefold()
    if "gzip" in encoding:
        return gzip.decompress(raw_bytes)
    if "deflate" in encoding:
        try:
            return zlib.decompress(raw_bytes)
        except zlib.error:
            return zlib.decompress(raw_bytes, -zlib.MAX_WBITS)
    return raw_bytes


def _http_get_once(
    url: str,
    headers: dict[str, str],
    timeout: float,
    pool: _KeepAlivePool,
    max_redirects: int = 5,
) -> tuple[int, http.client.HTTPMessage, bytes]:
    current_url = url
    for _ in range(max_redirects + 1):
        parsed = urlsplit(current_url)
        scheme = parsed.scheme.casefold()
        netloc = parsed.netloc
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        conn = pool.get_connection(scheme, netloc, timeout)
        try:
            conn.request("GET", path, headers=headers)
            response = conn.getresponse()
            raw_bytes = response.read()
        except (http.client.RemoteDisconnected, BrokenPipeError, ConnectionResetError):
            pool.drop_connection(scheme, netloc)
            conn = pool.get_connection(scheme, netloc, timeout)
            conn.request("GET", path, headers=headers)
            response = conn.getresponse()
            raw_bytes = response.read()

        if response.status in {301, 302, 303, 307, 308}:
            location = response.getheader("Location")
            if not location:
                return response.status, response.headers, raw_bytes
            current_url = urljoin(current_url, location)
            continue

        return response.status, response.headers, raw_bytes

    raise ValueError(f"Too many redirects when fetching {url}")


def fetch_filing(
    url: str,
    user_agent: str,
    retries: int = 3,
    retry_backoff: float = 1.0,
    timeout: float = 45,
    pool: _KeepAlivePool | None = None,
    rate_limiter: _RateLimiter | None = None,
) -> str:
    """Download an SEC filing with stdlib Keep-Alive, gzip, and bounded retries."""
    if retries < 1:
        raise ValueError("retries must be 1 or greater.")
    if retry_backoff < 0:
        raise ValueError("retry_backoff must be non-negative.")
    if timeout <= 0:
        raise ValueError("timeout must be greater than zero.")

    normalized_url = url.strip().replace("http://www.sec.gov/", "https://www.sec.gov/")
    headers = {
        "User-Agent": user_agent,
        "Accept": "text/html,text/plain,*/*",
        "Accept-Encoding": "gzip, deflate",
        "Connection": "keep-alive",
    }

    owns_pool = pool is None
    active_pool = pool or _KeepAlivePool()
    last_error: Exception | None = None
    try:
        for attempt in range(1, retries + 1):
            if rate_limiter is not None:
                rate_limiter.acquire()
            delay = retry_backoff * (2 ** (attempt - 1))
            try:
                status, resp_headers, raw_bytes = _http_get_once(
                    normalized_url, headers, timeout, active_pool
                )
                if status >= 400:
                    if status in {429, 500, 502, 503, 504}:
                        retry_after = (resp_headers.get("Retry-After") or "").strip()
                        if retry_after.isdigit():
                            delay = max(delay, float(retry_after))
                    raise HTTPError(
                        normalized_url, status, f"HTTP {status}", resp_headers, None
                    )
                body = _decompress_body(raw_bytes, resp_headers.get("Content-Encoding"))
                charset = _extract_charset(resp_headers.get("Content-Type"))
                content = body.decode(charset, errors="replace")
                if not content.strip():
                    raise ValueError("SEC returned an empty response.")
                return content
            except HTTPError as error:
                last_error = error
                transient = error.code in {429, 500, 502, 503, 504}
                if not transient or attempt == retries:
                    raise
            except (
                http.client.HTTPException,
                URLError,
                TimeoutError,
                OSError,
                ValueError,
                zlib.error,
            ) as error:
                last_error = error
                parsed = urlsplit(normalized_url)
                active_pool.drop_connection(parsed.scheme.casefold(), parsed.netloc)
                if attempt == retries:
                    raise

            print(
                f"Retrying SEC download in {delay:.1f}s "
                f"(attempt {attempt}/{retries}): {last_error}",
                file=sys.stderr,
            )
            if delay > 0:
                time.sleep(delay)
    finally:
        if owns_pool:
            active_pool.close_all()

    raise RuntimeError("SEC download retry loop unexpectedly ended.")


def extract_def14a_html(submission: str) -> str:
    for document in re.findall(
        r"<DOCUMENT>(.*?)</DOCUMENT>", submission, flags=re.IGNORECASE | re.DOTALL
    ):
        form_match = re.search(r"<TYPE>\s*([^\r\n<]+)", document, re.IGNORECASE)
        text_match = re.search(
            r"<TEXT>(.*?)</TEXT>", document, flags=re.IGNORECASE | re.DOTALL
        )
        if form_match and form_match.group(1).strip().upper().startswith("DEF 14A"):
            if text_match:
                return text_match.group(1)
    if "<html" in submission.casefold() or "<body" in submission.casefold():
        return submission
    raise ValueError("Could not find a DEF 14A HTML document in the SEC response.")


def _is_policy_list_introduction(text: str) -> bool:
    return bool(
        (
            POLICY_BODY_VERB_SIGNAL.search(text)
            or re.search(r"\bprovided that\b", text, re.I)
        )
        and (
            text.rstrip().endswith(":")
            or re.search(
                r"\b(?:following|as follows|provided that)\b",
                text[-120:],
                re.I,
            )
        )
    )


class _ParagraphParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.frames: list[dict[str, Any]] = []
        self.ignored: list[str] = []
        self.paragraphs: list[str] = []
        self.paragraph_tags: list[str] = []
        self.paragraph_list_item_ids: list[int | None] = []
        self.list_context_stack: list[tuple[str, str]] = []
        self.list_item_stack: list[int] = []
        self.list_item_serial = 0
        self.table_stack: list[int] = []
        self.table_headers: dict[int, tuple[list[str], list[int]]] = {}
        self.table_contexts: dict[int, str] = {}
        self.pending_governance_header: str | None = None
        self.table_serial = 0
        self.wingdings_elements: list[str] = []
        self.excluded_paragraph_text: set[str] = set()
        self.heading_text: set[str] = set()
        self.formatted_heading_text: set[str] = set()
        self.active_excluded_section_level: int | None = None
        self.bold_depth = 0
        self.excluded_section_pattern = re.compile(
            r"\b(?:non[- ]?transferability|nontransferability|"
            r"transferability)\b.{0,60}\b(?:of\s+)?(?:awards?|grants?)\b",
            re.I,
        )

    def _inside_table_row(self) -> bool:
        return any(frame["tag"] == "tr" for frame in self.frames)

    def _preceding_text(self) -> str:
        for frame in reversed(self.frames):
            cells = frame.get("cells")
            if cells is not None:
                current_cell = frame.get("current_cell")
                if current_cell is not None:
                    text = self._normalize_text("".join(cells[current_cell]))
                    if text:
                        return text
            else:
                text = self._normalize_text("".join(frame["parts"]))
                if text:
                    return text
        return self.paragraphs[-1] if self.paragraphs else ""

    def _emit_frame_text(self, frame: dict[str, Any]) -> None:
        table_header_row = False
        if frame.get("cells") is not None:
            cells = [
                self._normalize_text("".join(cell_parts))
                for cell_parts in frame["cells"]
            ]
            cell_spans = frame.get("cell_spans", [1] * len(cells))
            table_id = frame.get("table_id")
            is_header = frame.get("is_header", False)
            if cells and table_id is not None:
                table_header_row = is_header or self._is_governance_header(cells)
                if table_header_row:
                    self.table_headers[table_id] = (cells, cell_spans)
                else:
                    headers, header_spans = self.table_headers.get(
                        table_id, ([], [])
                    )
                    if self._is_governance_header(headers):
                        cells = self._label_governance_cells(
                            headers, header_spans, cells, cell_spans
                        )
                    elif len(cells) == len(headers) and all(headers):
                        cells = [
                            f"{header}: {cell}" if cell else f"{header}:"
                            for header, cell in zip(headers, cells)
                        ]
            if (
                re.search(
                    r"\bno[- ](?:hedging|pledging)\s+policy\b",
                    " ".join(cells),
                    re.I,
                )
                and POLICY_BODY_VERB_SIGNAL.search(" ".join(cells))
            ):
                cells = [
                    ""
                    if cell.strip().casefold() in {"✗", "✕", "×", "x"}
                    else cell
                    for cell in cells
                ]
            cells = [
                self._label_unheaded_permit_heading(cell) for cell in cells
            ]
            if any(
                re.match(
                    r"^what we don't do:\s*(?:allow|permit)\b.*"
                    r"\b(?:hedg\w*|pledg\w*)\b",
                    cell,
                    re.I,
                )
                for cell in cells
            ):
                cells = [
                    ""
                    if cell.strip().casefold() == "x"
                    else cell
                    for cell in cells
                ]
            text = " | ".join(cell for cell in cells if cell).strip()
            if table_id is not None:
                table_context = self.table_contexts.get(table_id, "")
                if _is_policy_list_introduction(text) and not table_header_row:
                    self.table_contexts[table_id] = text
                elif table_context and not text.startswith(table_context) and any(
                    pattern.search(text) for pattern in TERM_PATTERNS.values()
                ):
                    text = f"{table_context} {text}"
        else:
            text = self._normalize_text("".join(frame["parts"]))
        if self.list_context_stack:
            list_context = self.list_context_stack[-1][1]
            if (
                list_context
                and text
                and frame["tag"].casefold()
                in {"li", "p", "div", "dd", "blockquote", "pre", "section", "article"}
                and not text.startswith(list_context)
            ):
                text = f"{list_context} {text}"
        if (
            re.search(r"\bno[- ](?:hedging|pledging)\s+policy\b", text, re.I)
            and POLICY_BODY_VERB_SIGNAL.search(text)
        ):
            text = re.sub(r"^\s*[✗✕×]\s*(?:\|\s*)?", "", text)
        text = self._label_unheaded_permit_heading(text)
        text = self._separate_joined_policy_sentences(text)
        text = self._correct_governance_label(text)
        if frame.get("cells") is None:
            governance_header = self._governance_column_label(text)
            if governance_header:
                self.pending_governance_header = governance_header
        emphasized_text = re.sub(
            r"\s+", " ", "".join(frame["emphasized_parts"])
        ).strip()
        frame["parts"].clear()
        frame["emphasized_parts"].clear()
        if not text:
            return

        heading_match = re.fullmatch(r"h([1-6])", frame["tag"], re.I)
        if heading_match:
            level = int(heading_match.group(1))
            self.heading_text.add(text)
            if self.excluded_section_pattern.search(text):
                self.active_excluded_section_level = level
            elif (
                self.active_excluded_section_level is not None
                and level <= self.active_excluded_section_level
            ):
                self.active_excluded_section_level = None
        elif (
            frame["tag"].casefold() in {"p", "div", "center"}
            and len(text) <= 180
            and len(re.sub(r"\s+", "", emphasized_text))
            >= 0.8 * len(re.sub(r"\s+", "", text))
            and not text.endswith((".", "!", "?", ";", ":"))
        ):
            self.formatted_heading_text.add(text)
        elif self.active_excluded_section_level is not None:
            self.excluded_paragraph_text.add(text)
        self.paragraphs.append(text)
        self.paragraph_tags.append(frame["tag"])
        self.paragraph_list_item_ids.append(
            self.list_item_stack[-1] if self.list_item_stack else None
        )

    @staticmethod
    def _normalize_text(raw_text: str) -> str:
        return re.sub(
            r"\s+",
            " ",
            "".join(
                character
                for character in raw_text
                if unicodedata.category(character) != "Cf"
            ),
        ).strip()

    @staticmethod
    def _governance_column_label(header: str) -> str | None:
        normalized = (
            re.sub(r"[:\s]+$", "", re.sub(r"\s+", " ", header).strip())
            .replace("’", "'")
            .casefold()
        )
        if normalized in {
            "what we do",
            "allowed",
            "permitted",
            "allowed activities",
            "permitted activities",
            "permitted transactions",
        }:
            return "What We Do"
        if normalized in {
            "what we don't do",
            "what we do not do",
            "what we don't allow",
            "what we do not allow",
            "what we don't permit",
            "what we do not permit",
            "not allowed",
            "not permitted",
            "not allowed activities",
            "not permitted activities",
            "not allowed transactions",
            "not permitted transactions",
            "prohibited",
            "prohibitions",
            "prohibited activities",
            "prohibited transactions",
            "restricted activities",
            "restricted transactions",
            "disallowed activities",
            "disallowed transactions",
            "forbidden activities",
            "forbidden transactions",
        }:
            return "What We Don't Do"
        if re.fullmatch(
            r"no\s+(?:hedging|pledging)(?:\s+(?:or|and)\s+"
            r"(?:hedging|pledging))?\s*(?:policy|activities|transactions)?",
            normalized,
        ):
            return "What We Don't Do"
        return None

    @classmethod
    def _is_governance_header(cls, cells: list[str]) -> bool:
        nonempty = [cell for cell in cells if cell.strip()]
        return bool(nonempty) and all(
            cls._governance_column_label(cell) is not None for cell in nonempty
        )

    @staticmethod
    def _is_icon_cell(cell: str) -> bool:
        return cell.strip().casefold() in {"✓", "✗", "✕", "×", "þ", "x"}

    @classmethod
    def _label_governance_cells(
        cls,
        headers: list[str],
        header_spans: list[int],
        cells: list[str],
        cell_spans: list[int],
    ) -> list[str]:
        def display_label(header: str) -> str:
            normalized_header = (
                re.sub(r"[:\s]+$", "", re.sub(r"\s+", " ", header).strip())
                .replace("’", "'")
                .casefold()
            )
            if normalized_header in {
                "what we do",
                "what we don't do",
                "what we do not do",
            }:
                return header.rstrip(": ").strip()
            return cls._governance_column_label(header) or header

        labels = [
            (display_label(header), span)
            for header, span in zip(headers, header_spans)
            if header
        ]
        if sum(header_spans) == sum(cell_spans):
            header_ranges: list[tuple[str, int, int]] = []
            column = 0
            for header, span in zip(headers, header_spans):
                if header:
                    label = display_label(header)
                    header_ranges.append((label, column, column + span))
                column += span

            labeled_cells = []
            column = 0
            for cell, span in zip(cells, cell_spans):
                end_column = column + span
                label = next(
                    (
                        header
                        for header, start, end in header_ranges
                        if max(column, start) < min(end_column, end)
                    ),
                    "",
                )
                if label and cell and not cls._is_icon_cell(cell):
                    label = cls._governance_label_for_cell(label, cell)
                    cell = f"{label.rstrip(': ').strip()}: {cell}"
                labeled_cells.append(cell)
                column = end_column
            return labeled_cells

        data_indexes = [
            index
            for index, cell in enumerate(cells)
            if cell and not cls._is_icon_cell(cell)
        ]
        for (header, _), index in zip(labels, data_indexes):
            label = cls._governance_label_for_cell(header, cells[index])
            cells[index] = f"{label.rstrip(': ').strip()}: {cells[index]}"
        return cells

    @staticmethod
    def _governance_label_for_cell(header: str, cell: str) -> str:
        normalized_header = header.rstrip(": ").strip().casefold()
        if normalized_header == "what we don't do" or normalized_header == "what we do not do":
            if re.match(
                r"^(?:prohibition\s+on|we\s+prohibit|"
                r"(?:the\s+)?(?:company|policy)\s+prohibit)",
                cell.strip(),
                re.I,
            ):
                return "What We Do"
        if normalized_header == "what we do" and re.match(
            r"^(?:allow|permit)\b.*\b(?:hedg\w*|pledg\w*)\b",
            cell.strip(),
            re.I,
        ):
            return "What We Don't Do"
        return header.rstrip(": ").strip()

    @staticmethod
    def _label_unheaded_permit_heading(text: str) -> str:
        if (
            re.match(
                r"^permit\s+(?:directors?|officers?|executives?|"
                r"hedg\w*|pledg\w*|short\s+sales?)\b",
                text,
                re.I,
            )
            and re.search(r"\b(?:hedg\w*|pledg\w*)\b", text, re.I)
            and not re.match(r"^what\s+we\s+don't\s+do\b", text, re.I)
        ):
            return f"What We Don't Do: {text}"
        return text

    @staticmethod
    def _separate_joined_policy_sentences(text: str) -> str:
        return re.sub(
            r"\b(stock|shares?|securities)\s+(?="
            r"(?:we|the\s+company|our\s+policy)\s+"
            r"(?:(?:expressly|specifically)\s+)?"
            r"(?:prohibit|forbid|ban)\b)",
            r"\1; ",
            text,
            flags=re.I,
        )

    @staticmethod
    def _correct_governance_label(text: str) -> str:
        x_marked_permit = re.search(
            r"(?<!\w)x\s*(?:\|\s*)?"
            r"(?=(?:allow|permit)\b.{0,240}\b(?:hedg\w*|pledg\w*)\b)",
            text,
            re.I,
        )
        if x_marked_permit:
            text = (
                text[: x_marked_permit.start()]
                + "What We Don't Do: "
                + text[x_marked_permit.end() :]
            )
        prefix = re.match(r"^What We Don't Do:\s*", text, re.I)
        if prefix and re.match(
            r"(?:prohibition\s+on|we\s+prohibit|"
            r"(?:the\s+)?(?:company|policy)\s+prohibit)",
            text[prefix.end() :],
            re.I,
        ):
            return "What We Do: " + text[prefix.end() :]
        prefix = re.match(r"^What We Do:\s*", text, re.I)
        if prefix and re.match(
            r"(?:allow|permit)\b.*\b(?:hedg\w*|pledg\w*)\b",
            text[prefix.end() :],
            re.I,
        ):
            return "What We Don't Do: " + text[prefix.end() :]
        return text

    def _append_text(self, frame: dict[str, Any], text: str) -> None:
        cells = frame.get("cells")
        current_cell = frame.get("current_cell")
        if cells is not None and current_cell is not None:
            cells[current_cell].append(text)
        else:
            frame["parts"].append(text)

    def _append_cell_boundary(self, frame: dict[str, Any]) -> None:
        cells = frame.get("cells")
        current_cell = frame.get("current_cell")
        if cells is None or current_cell is None:
            return
        parts = cells[current_cell]
        current_text = "".join(parts).rstrip()
        if not current_text:
            return
        parts.append(
            " "
            if current_text.endswith((".", "!", "?", ";", ":"))
            else "; "
        )

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        style = (attributes.get("style") or "").casefold().replace(" ", "")
        font_face = (attributes.get("face") or "").casefold()
        hidden = (
            "hidden" in attributes
            or (attributes.get("aria-hidden") or "").casefold() == "true"
            or "display:none" in style
            or "visibility:hidden" in style
        )
        if self.ignored:
            if tag not in VOID_TAGS:
                self.ignored.append(tag)
            return
        if tag in IGNORED_TAGS or hidden:
            if tag not in VOID_TAGS:
                self.ignored.append(tag)
            return
        if tag in {"ol", "ul"}:
            preceding_text = self._preceding_text()
            list_context = (
                preceding_text
                if (
                    POLICY_BODY_VERB_SIGNAL.search(preceding_text)
                    or re.search(r"\bprovided that\b", preceding_text, re.I)
                )
                else (
                    self.list_context_stack[-1][1]
                    if self.list_context_stack
                    else ""
                )
            )
            self.list_context_stack.append((tag, list_context))
        if tag == "li":
            self.list_item_serial += 1
            self.list_item_stack.append(self.list_item_serial)
        if "wingdings" in font_face or "wingdings" in style:
            self.wingdings_elements.append(tag)
        if tag == "table":
            self.table_serial += 1
            self.table_stack.append(self.table_serial)
            has_external_header = self.pending_governance_header is not None
            if self.pending_governance_header:
                self.table_headers[self.table_serial] = (
                    [self.pending_governance_header],
                    [1],
                )
                self.pending_governance_header = None
            preceding_text = self._preceding_text()
            if not has_external_header and _is_policy_list_introduction(
                preceding_text
            ):
                self.table_contexts[self.table_serial] = preceding_text
        if tag in {"b", "strong"}:
            self.bold_depth += 1
        if tag in BLOCK_TAGS:
            if self._inside_table_row() and tag != "tr":
                if tag in {"p", "div", "li", "pre", "blockquote", "section", "article"}:
                    self._append_cell_boundary(self.frames[-1])
                    if tag == "li" and self.list_context_stack:
                        list_context = self.list_context_stack[-1][1]
                        if list_context:
                            self._append_text(self.frames[-1], f"{list_context} ")
                else:
                    self._append_text(self.frames[-1], " ")
                return
            if self.frames:
                self._emit_frame_text(self.frames[-1])
            frame: dict[str, Any] = {
                "tag": tag,
                "parts": [],
                "emphasized_parts": [],
            }
            if tag == "tr":
                frame.update(
                    {
                        "cells": [],
                        "current_cell": None,
                        "cell_spans": [],
                        "table_id": self.table_stack[-1] if self.table_stack else None,
                        "is_header": False,
                    }
                )
            self.frames.append(frame)
        elif tag in {"td", "th"} and self._inside_table_row():
            row = self.frames[-1]
            row["cells"].append([])
            row["current_cell"] = len(row["cells"]) - 1
            colspan = (attributes.get("colspan") or "").strip()
            row["cell_spans"].append(
                int(colspan) if re.fullmatch(r"[1-9]\d*", colspan) else 1
            )
            if tag == "th":
                row["is_header"] = True
        elif tag == "br" and self.frames:
            if self._inside_table_row():
                self._append_cell_boundary(self.frames[-1])
            else:
                self._append_text(self.frames[-1], " ")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if self.ignored:
            for index in range(len(self.ignored) - 1, -1, -1):
                if self.ignored[index] == tag:
                    del self.ignored[index:]
                    break
            return
        if tag in {"ol", "ul"}:
            for index in range(len(self.list_context_stack) - 1, -1, -1):
                if self.list_context_stack[index][0] == tag:
                    del self.list_context_stack[index:]
                    break
        if tag in self.wingdings_elements:
            for index in range(len(self.wingdings_elements) - 1, -1, -1):
                if self.wingdings_elements[index] == tag:
                    del self.wingdings_elements[index]
                    break
        if tag in {"b", "strong"}:
            self.bold_depth = max(0, self.bold_depth - 1)
        if tag in BLOCK_TAGS and tag != "tr" and self._inside_table_row():
            self._append_text(self.frames[-1], " ")
            if tag == "li" and self.list_item_stack:
                self.list_item_stack.pop()
            return
        if tag in {"td", "th"} and self._inside_table_row():
            self.frames[-1]["current_cell"] = None
            return
        for index in range(len(self.frames) - 1, -1, -1):
            if self.frames[index]["tag"] == tag:
                while len(self.frames) > index:
                    frame = self.frames.pop()
                    self._emit_frame_text(frame)
                if tag == "li" and self.list_item_stack:
                    self.list_item_stack.pop()
                return
        if tag == "li" and self.list_item_stack:
            self.list_item_stack.pop()
        if tag == "table" and self.table_stack:
            self.table_stack.pop()

    def handle_data(self, data: str) -> None:
        if self.frames and not self.ignored:
            if self.wingdings_elements:
                data = data.translate(str.maketrans({"ü": "✓", "û": "✗"}))
            self._append_text(self.frames[-1], data)
            if self.bold_depth:
                self.frames[-1]["emphasized_parts"].append(data)

    def close(self) -> None:
        super().close()
        while self.frames:
            frame = self.frames.pop()
            self._emit_frame_text(frame)

def _is_non_policy_pledge_paragraph(text: str) -> bool:
    if is_non_policy_pledge_noise(text):
        return True
    if TERM_PATTERNS["anti-hedging related term"].search(text):
        return False
    pledge_sentences = [
        sentence
        for sentence in re.split(r"(?<=[.!?])\s+", text)
        if TERM_PATTERNS["anti-pledging related term"].search(sentence)
    ]
    return bool(pledge_sentences) and all(
        SHARE_PLEDGE_DISCLOSURE_PATTERN.search(sentence)
        or AWARD_PLEDGE_RESTRICTION_PATTERN.search(sentence)
        or CLIMATE_PLEDGE_INITIATIVE_PATTERN.search(sentence)
        or CORPORATE_ASSET_DISPOSITION_PLEDGE_PATTERN.search(sentence)
        for sentence in pledge_sentences
    )

def _is_page_furniture(text: str) -> bool:
    normalized_text = text.strip()
    if (
        normalized_text.casefold() == "table of contents"
        or re.fullmatch(r"\d{1,4}", normalized_text) is not None
        or re.fullmatch(r"[-\u2013\u2014]\s*\d{1,4}\s*[-\u2013\u2014]", normalized_text)
    ):
        return True

    page_number_match = re.search(r"(?<!\d)\d{1,3}\s*$", normalized_text)
    if len(normalized_text) <= 80 and page_number_match:
        page_header = normalized_text[: page_number_match.start()].rstrip(" |-–—")
        if page_header and not page_header.endswith((".", "!", "?", ";", ":")):
            return True

    has_proxy_statement = re.search(
        r"\bproxy\s+statement\b", normalized_text, re.I
    )
    has_page_number = re.search(
        r"(?:^|[\s|])(?:[-\u2013\u2014]\s*)?\d{1,3}"
        r"(?:\s*[-\u2013\u2014])?(?=$|[\s|])",
        normalized_text,
    )
    if len(normalized_text) <= 180 and has_proxy_statement and has_page_number:
        return True

    if (
        not normalized_text
        or len(normalized_text) > 100
        or len(normalized_text.split()) > 10
        or re.search(
            r"\b(?:policy|hedg\w*|pledg\w*|compensation|committee|board|"
            r"director|officer|proposal|shareholder|governance|plan|"
            r"table|contents|item|appendix|annual|meeting|report|statement|"
            r"matters?|information|recommendation|transaction|securities|"
            r"stock|shares|trading|insider|rights|benefits|financial|business)\b",
            normalized_text,
            re.I,
        )
    ):
        return False

    company_name_shape = re.fullmatch(
        r"[A-Z0-9][A-Z0-9 &.,'’()/\-]*", normalized_text
    )
    corporate_suffix = re.search(
        r"\b(?:incorporated|inc|corporation|corp|co|limited|ltd|"
        r"llc|plc|holdings?)\.?\s*$",
        normalized_text,
        re.I,
    )
    return bool(company_name_shape or corporate_suffix)

_LIST_ITEM_START_PATTERN = re.compile(
    r"^(?:\(\s*(?:\d+|[A-Za-z])\s*\)|(?:\d+|[A-Za-z])[.)]|[-*•▪◦])\s+"
)
_NEW_SENTENCE_START_PATTERN = re.compile(
    r"^(?:a|an|the|this|these|those|our|we|i|it|in|on|at|for|from|under|by|"
    r"as|if|when|while|although|but|however|moreover|furthermore|additionally|"
    r"accordingly|directors?|officers?|employees?|company|board|committee|"
    r"management|each|every|any|no|there|shareholders?|stockholders?|"
    r"effective|mr\.|mrs\.|ms\.|dr\.)(?:\b|(?=\s|$))",
    re.I,
)


def _looks_like_title_heading(text: str) -> bool:
    if len(text) > 180 or text.rstrip().endswith((".", "!", "?", ";", ":")):
        return False
    words = re.findall(r"[A-Za-z][A-Za-z'’/-]*|\d+", text)
    if not 1 < len(words) <= 10:
        return False
    minor_words = {
        "and",
        "or",
        "of",
        "the",
        "for",
        "to",
        "in",
        "on",
        "by",
        "with",
    }
    return all(word[0].isupper() or word.casefold() in minor_words for word in words)


def _paragraph_fragments_continue(
    previous_text: str,
    text: str,
    *,
    table_row_boundary: bool = False,
    list_item_boundary: bool = False,
) -> bool:
    normalized_text = text.lstrip()
    first_character = normalized_text[:1]
    if list_item_boundary or _LIST_ITEM_START_PATTERN.match(normalized_text):
        return False

    previous_text_ends_incomplete = (
        re.search(
            r"\b(?:with|requiring|of|to|for|by|the|these|this|those|as|and|or|"
            r"but|including|which|that|whose)$",
            previous_text.rstrip(),
            re.I,
        )
        or re.search(r"(?:['’]s|s['’])$", previous_text.rstrip())
    )
    if _looks_like_title_heading(normalized_text):
        return False

    if table_row_boundary:
        return (
            first_character.isalpha()
            and previous_text_ends_incomplete is not None
            and not previous_text.rstrip().endswith((".", "!", "?", ";"))
        )
    return (
        first_character.isalpha()
        and (
            first_character.islower()
            or previous_text_ends_incomplete is not None
            or not _NEW_SENTENCE_START_PATTERN.match(normalized_text)
        )
        and not previous_text.rstrip().endswith((".", "!", "?", ";"))
    )


def _merge_continued_paragraphs(
    parser: _ParagraphParser,
) -> list[tuple[str, str, int | None]]:
    merged: list[tuple[str, str, int | None]] = []
    structural_tags = {"dt", "dd", "h1", "h2", "h3", "h4", "h5", "h6"}

    def is_boundary(text: str, tag: str) -> bool:
        if (
            tag.casefold() in structural_tags
            or text in parser.heading_text
            or text in parser.excluded_paragraph_text
            or POLICY_ACTIVITY_HEADING_PATTERN.fullmatch(text.strip()) is not None
        ):
            return True
        if text in parser.formatted_heading_text:
            if POLICY_BODY_VERB_SIGNAL.search(text):
                return False
            return (
                not text[:1].islower()
                and len(text.split()) > 1
            )
        return False

    for text, tag, list_item_id in zip(
        parser.paragraphs,
        parser.paragraph_tags,
        parser.paragraph_list_item_ids,
    ):
        if _is_page_furniture(text):
            merged.append((text, tag, list_item_id))
            continue
        previous_index = len(merged) - 1
        while (
            previous_index >= 0
            and _is_page_furniture(merged[previous_index][0])
        ):
            previous_index -= 1
        if previous_index >= 0:
            previous_text, previous_tag, previous_list_item_id = merged[previous_index]
            can_join = (
                _paragraph_fragments_continue(
                    previous_text,
                    text,
                    table_row_boundary=(
                        previous_tag.casefold() == "tr" or tag.casefold() == "tr"
                    ),
                    list_item_boundary=(
                        list_item_id is not None
                        and previous_list_item_id != list_item_id
                    ),
                )
                and not is_boundary(previous_text, previous_tag)
                and not is_boundary(text, tag)
            )
            if can_join:
                merged[previous_index] = (
                    f"{previous_text} {text}",
                    previous_tag,
                    previous_list_item_id,
                )
                del merged[previous_index + 1 :]
                continue
        merged.append((text, tag, list_item_id))

    return merged


def _ordered_policy_categories(categories: list[str]) -> list[str]:
    category_set = set(categories)
    return [category for category in TERM_PATTERNS if category in category_set]


_FAST_PREFILTER_PATTERN = re.compile(
    r"(?:pledg|hedg|margin|collateral|short|put|call|collar|swap|forward|"
    r"exchange\s+fund|monetization)",
    re.I,
)


def find_policy_paragraphs(html_text: str) -> list[dict[str, str]]:
    if not _FAST_PREFILTER_PATTERN.search(html_text):
        return []
    parser = _ParagraphParser()
    parser.feed(html_text)
    parser.close()

    seen: set[str] = set()
    paragraph_candidates: list[tuple[int, str, int | None, dict[str, str]]] = []

    active_policy_categories: list[str] = []
    for source_index, (text, tag, list_item_id) in enumerate(
        _merge_continued_paragraphs(parser)
    ):
        has_both_policy_terms = all(
            TERM_PATTERNS[category].search(text)
            for category in (
                "anti-pledging related term",
                "anti-hedging related term",
            )
        )
        is_unheaded_permit_entry = re.match(
            r"^(?:(?:what we do|what we don't do):\s*)?(?:allow|permit)\b",
            text,
            re.I,
        )
        is_policy_topic_heading = (
            has_both_policy_terms
            and POLICY_BODY_VERB_SIGNAL.search(text) is None
            and is_unheaded_permit_entry is None
            and (
                re.fullmatch(r"h[1-6]", tag, re.I) is not None
                or text in parser.formatted_heading_text
                or (
                    tag.casefold() != "tr" and len(text) <= 120
                    and not text.endswith((".", "!", "?", ";", ":"))
                )
            )
        )
        is_pure_policy_heading = (
            (
                POLICY_SECTION_HEADING_PATTERN.search(text) is not None
                or is_policy_topic_heading
            )
            and (
                text in parser.heading_text or text in parser.formatted_heading_text
                or (
                    len(text) <= 120
                    and POLICY_BODY_VERB_SIGNAL.search(text) is None
                )
            )
        )
        if is_pure_policy_heading:
            if tag == "tr":
                # Table-of-contents rows can look like policy section headings.
                active_policy_categories = []
                continue
            active_policy_categories = [
                category
                for category, pattern in TERM_PATTERNS.items()
                if pattern.search(text)
            ]
            continue

        if tag == "dt" or tag == "dd" or re.fullmatch(r"h[1-6]", tag, re.I):
            active_policy_categories = []

        if tag == "tr":
            active_policy_categories = []
        if _is_page_furniture(text):
            active_policy_categories = []
            continue
        if (
            len(text) <= 120
            and POLICY_BODY_VERB_SIGNAL.search(text) is None
            and not any(pattern.search(text) for pattern in TERM_PATTERNS.values())
        ):
            active_policy_categories = []
        if text in parser.formatted_heading_text:
            active_policy_categories = []

        if POLICY_ACTIVITY_HEADING_PATTERN.fullmatch(text.strip()):
            active_policy_categories = []
            continue
        if (
            text in parser.heading_text
            or text in parser.excluded_paragraph_text
            or parser.excluded_section_pattern.search(text)
        ):
            continue
        if text in seen:
            continue

        matched_categories = [
            category
            for category, pattern in TERM_PATTERNS.items()
            if pattern.search(text)
        ]
        has_term_match = bool(matched_categories)
        is_policy_section_context = bool(active_policy_categories)
        categories = _ordered_policy_categories(
            matched_categories or active_policy_categories
        )
        if not categories:
            continue
        if _is_non_policy_pledge_paragraph(text):
            continue

        seen.add(text)
        if (
            POLICY_SIGNAL.search(text)
            or POLICY_ACTIVITY_RESTRICTION_SIGNAL.search(text)
        ):
            signal = "Possible policy or restriction; manual review required"
        elif is_policy_section_context and not has_term_match:
            signal = "Policy-section context; manual review required"
        else:
            signal = "Term match only; manual review required"
        paragraph_candidates.append(
            (
                source_index,
                tag,
                list_item_id,
                {
                    "categories": "；".join(_ordered_policy_categories(categories)),
                    "policy_signal": signal,
                    "paragraph": text,
                },
            )
        )

    paragraphs: list[dict[str, str]] = []
    previous_source_index: int | None = None
    previous_tag = ""
    previous_list_item_id: int | None = None
    for source_index, tag, list_item_id, candidate in paragraph_candidates:
        table_row_boundary = (
            previous_tag.casefold() == "tr" or tag.casefold() == "tr"
        )
        if (
            paragraphs
            and previous_source_index == source_index - 1
            and _paragraph_fragments_continue(
                paragraphs[-1]["paragraph"],
                candidate["paragraph"],
                table_row_boundary=table_row_boundary,
                list_item_boundary=(
                    list_item_id is not None
                    and previous_list_item_id != list_item_id
                ),
            )
        ):
            previous = paragraphs[-1]
            previous["paragraph"] = (
                f'{previous["paragraph"]} {candidate["paragraph"]}'
            )
            previous["categories"] = "；".join(
                _ordered_policy_categories(
                    previous["categories"].split("；")
                    + candidate["categories"].split("；")
                )
            )
            if (
                POLICY_SIGNAL.search(previous["paragraph"])
                or POLICY_ACTIVITY_RESTRICTION_SIGNAL.search(
                    previous["paragraph"]
                )
            ):
                previous["policy_signal"] = (
                    "Possible policy or restriction; manual review required"
                )
        else:
            paragraphs.append(candidate)
        previous_source_index = source_index
        previous_tag = tag
        previous_list_item_id = list_item_id

    # 將含政策限制訊號的段落排在前面，優先保留較相關的候選內容。
    paragraphs.sort(
        key=lambda item: 0 if POLICY_SIGNAL.search(item["paragraph"]) else 1
    )
    return paragraphs

def _crawl_one_record(
    record: dict[str, Any],
    year_label: str,
    user_agent: str,
    rate_limiter: _RateLimiter,
    retries: int,
    retry_backoff: float,
    thread_local: threading.local,
    workers: int,
) -> tuple[dict[str, Any], str, dict[str, Any], str | None]:
    url = str(record.get("filename", "") or "").strip()
    if not url:
        return (
            record,
            year_label,
            _result_row(
                record,
                status="Missing document link",
                error="filename field is empty",
            ),
            None,
        )

    pool: _KeepAlivePool | None = getattr(thread_local, "pool", None)
    if pool is None:
        pool = _KeepAlivePool()
        thread_local.pool = pool

    try:
        submission = fetch_filing(
            url,
            user_agent,
            retries=retries,
            retry_backoff=retry_backoff,
            pool=pool,
            rate_limiter=rate_limiter,
        )
        filing_html = extract_def14a_html(submission)
        paragraphs = find_policy_paragraphs(filing_html)
    except (
        http.client.HTTPException,
        HTTPError,
        URLError,
        TimeoutError,
        OSError,
        ValueError,
        zlib.error,
    ) as error:
        result_row = _result_row(
            record,
            status="Download or parsing failed",
            error=str(error),
        )
        error_msg = (
            f"[{record['source_row']}] {record.get('cname', '')}: error: {error}"
        )
        return record, year_label, result_row, error_msg

    if paragraphs:
        result_row = _result_row(
            record,
            paragraphs=paragraphs,
            status="Candidate paragraphs found",
        )
    else:
        result_row = _result_row(
            record,
            status="No related terms found",
        )
    return record, year_label, result_row, None


def scan_workbook(
    input_path: str,
    output_dir: str,
    user_agent: str,
    start_row: int,
    end_row: int | None,
    delay: float,
    resume: bool = False,
    retries: int = 3,
    retry_backoff: float = 1.0,
    start_year: int | None = None,
    end_year: int | None = None,
    workers: int = CRAWL_WORKERS_DEFAULT,
) -> tuple[int, int]:
    if start_year is not None and end_year is not None and start_year > end_year:
        raise ValueError("--start-year must be less than or equal to --end-year.")
    if workers < 1:
        raise ValueError("--workers must be 1 or greater.")

    scanned = 0
    mentions_found = 0
    records_seen = 0
    resumed_skips = 0
    scan_started_at = time.monotonic()
    os.makedirs(output_dir, exist_ok=True)
    year_states: dict[str, dict[str, Any]] = {}
    progress = _ProgressReporter()
    rate_limiter = _RateLimiter(delay)
    thread_local = threading.local()
    in_flight_keys: set[str] = set()

    def print_progress(record: dict[str, Any], year_label: str) -> None:
        elapsed = time.monotonic() - scan_started_at
        rate = scanned / elapsed if elapsed else 0
        print(
            f"Progress: input rows={records_seen}; scanned={scanned}; "
            f"resumed skips={resumed_skips}; candidates={mentions_found}; "
            f"average={rate:.2f} filings/s; elapsed={elapsed:.0f}s; "
            f"last row={record['source_row']} (year={year_label}).",
            flush=True,
        )

    def handle_completed_future(future: Future[tuple[dict[str, Any], str, dict[str, Any], str | None]]) -> None:
        nonlocal scanned, mentions_found
        record, year_label, result_row, error_msg = future.result()
        primary_key = result_row["PRIMARY KEY"]
        in_flight_keys.discard(primary_key)
        state = year_states[year_label]

        scanned += 1
        if error_msg:
            print(error_msg, file=sys.stderr)
        elif result_row["Scan Status"] == "Candidate paragraphs found":
            mentions_found += 1

        state["main_writer"].writerow(
            {field: result_row.get(field, "") for field in MAIN_OUTPUT_FIELDS}
        )
        state["detail_writer"].writerows(_detail_rows(result_row))
        state["dirty"] = True
        if result_row["Scan Status"] in COMPLETED_STATUSES:
            state["processed_rows"].add(primary_key)
        if scanned % CHECKPOINT_EVERY == 0:
            progress.update(
                f"Flushing recovery progress for {len(year_states)} year(s)"
            )
            _flush_year_progress(year_states)
        if scanned == 1 or scanned % PROGRESS_EVERY == 0:
            print_progress(record, year_label)

    max_in_flight = max(workers * 4, 16)
    pending: set[Future[tuple[dict[str, Any], str, dict[str, Any], str | None]]] = set()

    try:
        with ThreadPoolExecutor(max_workers=workers) as executor:
            for record in read_workbook_records(input_path, start_row, end_row):
                records_seen += 1
                progress.update(f"Reading Excel row {record['source_row']}")
                year = _filing_year(record.get("filedate", ""))
                if (start_year is not None or end_year is not None) and year is None:
                    if records_seen == 1 or records_seen % PROGRESS_EVERY == 0:
                        print_progress(record, "out-of-range")
                    continue
                if start_year is not None and year is not None and year < start_year:
                    if records_seen == 1 or records_seen % PROGRESS_EVERY == 0:
                        print_progress(record, f"{year:04d}")
                    continue
                if end_year is not None and year is not None and year > end_year:
                    if records_seen == 1 or records_seen % PROGRESS_EVERY == 0:
                        print_progress(record, f"{year:04d}")
                    continue

                year_label = f"{year:04d}" if year is not None else "unknown"
                if year_label not in year_states:
                    output_path = _year_output_path(output_dir, year)
                    main_progress_path, detail_progress_path = _progress_paths(
                        output_path
                    )
                    processed_rows = (
                        _read_processed_rows(
                            output_path, main_progress_path, detail_progress_path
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
                    elif processed_rows:
                        print(
                            f"Resuming {year_label}: skipping {len(processed_rows)} "
                            "completed spreadsheet row(s).",
                            flush=True,
                        )
                    year_states[year_label] = {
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

                state = year_states[year_label]
                primary_key = _primary_key(record)
                if primary_key in state["processed_rows"] or primary_key in in_flight_keys:
                    resumed_skips += 1
                    if records_seen == 1 or records_seen % PROGRESS_EVERY == 0:
                        print_progress(record, year_label)
                    continue

                in_flight_keys.add(primary_key)
                progress.update(
                    f"Crawling {len(pending) + 1} in-flight filing(s) "
                    f"(latest row={record['source_row']}, year={year_label})"
                )
                pending.add(
                    executor.submit(
                        _crawl_one_record,
                        record,
                        year_label,
                        user_agent,
                        rate_limiter,
                        retries,
                        retry_backoff,
                        thread_local,
                        workers,
                    )
                )
                if len(pending) >= max_in_flight:
                    done, pending = wait(pending, return_when=FIRST_COMPLETED)
                    for completed in done:
                        handle_completed_future(completed)

            while pending:
                done, pending = wait(pending, return_when=FIRST_COMPLETED)
                for completed in done:
                    handle_completed_future(completed)

        if year_states:
            progress.update(f"Saving final workbooks for {len(year_states)} year(s)")
            _snapshot_years(year_states)
    finally:
        progress.close()
        for state in year_states.values():
            try:
                state["main_file"].flush()
                state["detail_file"].flush()
            except OSError:
                pass
            state["main_file"].close()
            state["detail_file"].close()

    _remove_progress_files(year_states)
    return scanned, mentions_found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Download SEC DEF 14A filings and write yearly candidate workbooks."
    )
    parser.add_argument("--input", default=WORKBOOK_DEFAULT)
    parser.add_argument("--output-dir", default=STEP1_OUTPUT_DIR_DEFAULT)
    parser.add_argument("--start-row", type=int, default=2)
    parser.add_argument("--end-row", type=int)
    parser.add_argument("--start-year", type=int)
    parser.add_argument("--end-year", type=int)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--workers", type=int, default=CRAWL_WORKERS_DEFAULT)
    parser.add_argument("--delay", type=float, default=0.12)
    parser.add_argument("--retries", type=int, default=3)
    parser.add_argument("--retry-backoff", type=float, default=1.0)
    parser.add_argument(
        "--user-agent",
        default=os.environ.get("SEC_USER_AGENT"),
        help="SEC contact-bearing User-Agent; may also be set with SEC_USER_AGENT",
    )
    args = parser.parse_args(argv)

    if not args.user_agent:
        parser.error("Set SEC_USER_AGENT with your name and contact email.")
    if args.start_row < 2:
        parser.error("--start-row must be 2 or greater.")
    if args.end_row is not None and args.end_row < args.start_row:
        parser.error("--end-row must be greater than or equal to --start-row.")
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
    if args.workers < 1:
        parser.error("--workers must be 1 or greater.")
    if args.delay < 0:
        parser.error("--delay must not be negative.")
    if args.retries < 1:
        parser.error("--retries must be 1 or greater.")
    if args.retry_backoff < 0:
        parser.error("--retry-backoff must be non-negative.")
    try:
        validate_user_agent(args.user_agent)
    except ValueError as error:
        parser.error(str(error))

    started_at = time.monotonic()
    try:
        scanned, mentions_found = scan_workbook(
            args.input,
            args.output_dir,
            args.user_agent,
            args.start_row,
            args.end_row,
            args.delay,
            resume=args.resume,
            retries=args.retries,
            retry_backoff=args.retry_backoff,
            start_year=args.start_year,
            end_year=args.end_year,
            workers=args.workers,
        )
    except (OSError, csv.Error, zipfile.BadZipFile, ET.ParseError, ValueError) as error:
        print(f"Could not crawl workbook: {error}", file=sys.stderr)
        return 1
    print(
        f"Finished: scanned {scanned} filing(s), "
        f"{mentions_found} filing(s) had candidate paragraph(s). "
        f"Elapsed: {time.monotonic() - started_at:.1f}s. "
        f"Candidate directory: {args.output_dir}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())