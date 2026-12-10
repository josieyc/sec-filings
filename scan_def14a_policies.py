from __future__ import annotations

import argparse
import csv
import os
import sys
import time
import zipfile
from urllib.parse import urlparse
from xml.etree import ElementTree as ET

from openai import OpenAI

from common import (
    _ProgressReporter,
    _filing_year,
    _format_filing_date,
    _primary_key,
    _result_row,
    _year_output_path,
    normalize_for_match,
    read_workbook_records,
    validate_user_agent,
)
from config import (
    CRAWL_WORKERS_DEFAULT,
    DETAIL_OUTPUT_FIELDS,
    LOCAL_LLM_HOSTS,
    MAX_LLM_CHARS,
    MAIN_OUTPUT_FIELDS,
    OLLAMA_CONTEXT_WINDOW_DEFAULT,
    OUTPUT_DIR_DEFAULT,
    WORKBOOK_DEFAULT,
)
from step1_crawl import (
    extract_def14a_html,
    fetch_filing,
    find_policy_paragraphs,
    scan_workbook as crawl_workbook,
)
from step2_llm import (
    _request_ollama_chat,
    _select_paragraphs_for_llm,
    analyze_policy_candidates,
    process_candidate_workbooks,
)


def scan_workbook(
    input_path: str,
    output_dir: str,
    user_agent: str,
    start_row: int,
    end_row: int | None,
    delay: float,
    client: OpenAI | None = None,
    model: str = "llama3:latest",
    resume: bool = False,
    retries: int = 3,
    retry_backoff: float = 1.0,
    max_llm_chars: int = MAX_LLM_CHARS,
    start_year: int | None = None,
    end_year: int | None = None,
    num_ctx: int = OLLAMA_CONTEXT_WINDOW_DEFAULT,
    ollama_base_url: str | None = None,
    workers: int = CRAWL_WORKERS_DEFAULT,
) -> tuple[int, int]:
    if client is None:
        return crawl_workbook(
            input_path,
            output_dir,
            user_agent,
            start_row,
            end_row,
            delay,
            resume=resume,
            retries=retries,
            retry_backoff=retry_backoff,
            start_year=start_year,
            end_year=end_year,
            workers=workers,
        )

    candidate_dir = os.path.join(output_dir, ".step1_candidates")
    scanned, mentions_found = crawl_workbook(
        input_path,
        candidate_dir,
        user_agent,
        start_row,
        end_row,
        delay,
        resume=resume,
        retries=retries,
        retry_backoff=retry_backoff,
        start_year=start_year,
        end_year=end_year,
    )
    process_candidate_workbooks(
        candidate_dir,
        output_dir,
        client=client,
        model=model,
        max_llm_chars=max_llm_chars,
        start_year=start_year,
        end_year=end_year,
        num_ctx=num_ctx,
        ollama_base_url=ollama_base_url,
        resume=resume,
    )
    return scanned, mentions_found


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Scan an XLSX list of SEC DEF 14A filings for pledging/hedging passages."
    )
    parser.add_argument("--input", default=WORKBOOK_DEFAULT, help="Input SEC filing list (.xlsx)")
    parser.add_argument(
        "--output-dir",
        help=f"Directory for yearly XLSX outputs (default: {OUTPUT_DIR_DEFAULT})",
    )
    parser.add_argument(
        "--output",
        help=argparse.SUPPRESS,
    )
    parser.add_argument("--start-row", type=int, default=2, help="First Excel row to scan")
    parser.add_argument(
        "--end-row",
        type=int,
        help="Last Excel row to scan (inclusive); omit to scan through the end",
    )
    parser.add_argument(
        "--start-year",
        type=int,
        help="First filing year to scan (inclusive)",
    )
    parser.add_argument(
        "--end-year",
        type=int,
        help="Last filing year to scan (inclusive)",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Resume each year's XLSX or interrupted progress; retry failed rows",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=CRAWL_WORKERS_DEFAULT,
        help=f"Concurrent download/parse workers (default: {CRAWL_WORKERS_DEFAULT})",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=0.12,
        help="Seconds between SEC requests (default: 0.12)",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=3,
        help="Number of download attempts for each filing (default: 3)",
    )
    parser.add_argument(
        "--retry-backoff",
        type=float,
        default=1.0,
        help="Initial retry delay in seconds; doubles after each retry (default: 1.0)",
    )
    parser.add_argument(
        "--user-agent",
        default=os.environ.get("SEC_USER_AGENT"),
        help="SEC contact-bearing User-Agent; may also be set with SEC_USER_AGENT",
    )
    parser.add_argument(
        "--llm",
        action="store_true",
        help="Classify policy scope, covered people, exceptions, and strictness with Ollama or a cloud API",
    )
    parser.add_argument(
        "--base-url",
        default=os.environ.get(
            "OPENAI_BASE_URL",
            os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434/v1"),
        ),
        help="Ollama URL or OpenAI-compatible API base URL (used with --llm)",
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
        help="Model name on the selected Ollama server or cloud API",
    )
    parser.add_argument(
        "--num-ctx",
        type=int,
        default=OLLAMA_CONTEXT_WINDOW_DEFAULT,
        help=(
            "Ollama context window size (default: "
            f"{OLLAMA_CONTEXT_WINDOW_DEFAULT}); must not exceed the model limit"
        ),
    )
    parser.add_argument(
        "--max-llm-chars",
        type=int,
        default=MAX_LLM_CHARS,
        help=f"Maximum candidate paragraph characters sent to LLM (default: {MAX_LLM_CHARS})",
    )
    args = parser.parse_args()

    if args.output is not None and args.output_dir is not None:
        parser.error("Use either --output-dir or the legacy --output option, not both.")
    if args.output is not None:
        legacy_output = os.path.abspath(args.output)
        output_dir = (
            os.path.dirname(legacy_output)
            if legacy_output.lower().endswith(".xlsx")
            else args.output
        )
    else:
        output_dir = args.output_dir or OUTPUT_DIR_DEFAULT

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
    if args.max_llm_chars < 1000:
        parser.error("--max-llm-chars must be 1000 or greater.")
    if args.num_ctx < 1:
        parser.error("--num-ctx must be greater than zero.")
    try:
        validate_user_agent(args.user_agent)
    except ValueError as error:
        parser.error(str(error))

    client = None
    is_local_ollama = urlparse(args.base_url).hostname in LOCAL_LLM_HOSTS
    if args.llm:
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

    scan_started_at = time.monotonic()
    try:
        scanned, mentions_found = scan_workbook(
            args.input,
            output_dir,
            args.user_agent,
            args.start_row,
            args.end_row,
            args.delay,
            client,
            args.model,
            args.resume,
            args.retries,
            args.retry_backoff,
            args.max_llm_chars,
            start_year=args.start_year,
            end_year=args.end_year,
            num_ctx=args.num_ctx,
            ollama_base_url=(
                args.base_url if args.llm and is_local_ollama else None
            ),
            workers=args.workers,
        )
    except (OSError, csv.Error, zipfile.BadZipFile, ET.ParseError, ValueError) as error:
        print(f"Could not scan workbook: {error}", file=sys.stderr)
        return 1
    print(
        f"Finished: scanned {scanned} filing(s), "
        f"{mentions_found} filing(s) had candidate paragraph(s). "
        f"Elapsed: {time.monotonic() - scan_started_at:.1f}s. "
        f"Results directory: {output_dir}"
    )
    return 0

if __name__ == "__main__":
    raise SystemExit(main())