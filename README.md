# SEC Filing Structurer

## Run

```powershell
.\.venv\Scripts\python.exe -m pip install -r .\requirements.txt
$env:SEC_USER_AGENT = "Your Name your.email@example.com"
$env:OLLAMA_BASE_URL = "http://localhost:11434/v1"
$env:OLLAMA_MODEL = "llama3:latest"
.\.venv\Scripts\python.exe .\crawl_ai_companies.py --ticker NVDA
```

The crawler finds the latest 10-K for the selected SEC ticker. `--ticker` defaults to `NVDA`; it accepts the preset AI-company tickers and other tickers in the SEC company directory. It prints the filing's HTML link and writes:

- `ai_giants_10k.json`: complete filing data, original HTML table cells, and structured table rows.
- `ai_giants_10k.csv`: one concise summary row per company.
- `ai_giants_10k_items.csv`: prose from Items 1–9C, excluding Item 8 and financial statement tables. Colon-ended introductions immediately before financial tables and immediately following numbered table notes are excluded. Long Items continue on additional rows with the same company, date, and Item; each row uses `item內容` and `item內容2` and is limited to 30,000 serialized characters for reliable spreadsheet import. Override its path with `--items-csv-output`.
- `ai_giants_10k_tables.csv`: one row per table row, with the table's Chinese title/category and original cell values in `values_json`.
- `ai_giants_10k_sections_chunks.csv`: one original prose paragraph per row, with its `doc_id`, ticker, fiscal year end, SEC Item, nearest subheading, and document-wide paragraph index. The same records are included in each filing's `section_chunks` array in the JSON file. Table of contents, page furniture, and financial data tables are excluded; explanatory prose around tables is retained.
- Each downloaded filing includes a `crawl_audit` in JSON. It checks that the downloaded HTML is non-empty, the core Items 1, 1A, and 7 have source text and extracted prose, Item 7A is checked when present, and paragraph indexes are complete and sequential. Per-item source/chunk character counts and a diagnostic prose-to-section character ratio are reported; this ratio is not paragraph recall because source sections can include tables and page furniture. Sections without prose chunks are listed separately because reserved items and signature material are not analysis prose.
- `ai_giants_10k_structured.json`: traceable analysis records made from the saved chunks and table rows. All original paragraph and table-row text is copied by code; only Item 1A risks and Item 7 MD&A are analyzed by local Ollama. Table values are not calculated or rewritten.

### Select a company

Pass a ticker on each run to switch companies without editing Python files. For example, to retrieve Microsoft's latest 10-K and keep its output separate from NVIDIA's:

```powershell
.\.venv\Scripts\python.exe .\crawl_ai_companies.py --ticker MSFT `
  --json-output .\msft_10k.json `
  --csv-output .\msft_10k.csv `
  --tables-csv-output .\msft_10k_tables.csv `
  --chunks-csv-output .\msft_10k_sections_chunks.csv `
  --items-csv-output .\msft_10k_items.csv

.\.venv\Scripts\python.exe .\analyze_10k.py `
  --input .\msft_10k.json `
  --output .\msft_10k_structured.json `
  --base-url http://localhost:11434/v1 `
  --model llama3:latest
```

Replace `MSFT` and the output filenames with the desired ticker and filenames. SEC-listed companies not in the preset list are looked up using SEC's company ticker directory. The crawler retrieves the latest available 10-K; it does not select an arbitrary filing year. If output paths are omitted, the default `ai_giants_10k*` files are overwritten.

The SEC User-Agent should identify you and include a valid contact email. Its characters must be ASCII/Latin-1, so use a romanized name if needed; do not copy a non-English placeholder literally. The example uses a local Ollama server and the installed `llama3:latest` model, so it does not require `OLLAMA_API_KEY` or send filing text to Ollama Cloud. The Python parser preserves original cell values and makes a best-effort table grid including row/column spans. Every table receives a heuristic category and title; unrecognized tables fall back to their source column names. Ollama adds a more specific Chinese title and explanation to share repurchase/dividend, segment-performance, and exhibit tables. Ollama never rewrites table values. The script prints progress and saves JSON/CSV progress after every company.

If writing an output CSV raises `PermissionError`, close that CSV in Excel or any other application and rerun the crawler. The error message identifies the output path.

To analyze an already-downloaded filing without contacting SEC or Ollama Cloud, run:

```powershell
.\.venv\Scripts\python.exe .\analyze_10k.py --input .\ai_giants_10k.json --output .\ai_giants_10k_structured.json --base-url http://localhost:11434/v1 --model llama3:latest
```

The analysis command requires a local Ollama URL and preserves all source paragraphs and table rows. Fast mode is the default: it adds one cited Item 1A summary and one cited Item 7 summary based on representative paragraph samples; the complete original paragraphs remain as separate `section_chunk` records. Use `--mode full` to request per-paragraph analysis; this can take substantially longer on a CPU-only model. It currently accepts one filing per input JSON file.

Fast mode limits analysis time, not crawl coverage: the output retains the complete extracted text and table rows while marking the two summaries as sample-based. Full mode analyzes each non-heading Item 1A/7 paragraph in batches and saves output after each batch, so it is more thorough and recoverable but requires more model time. `analysis_progress` in the output reports completed batches, elapsed seconds, and a remaining-time estimate based on the average duration of completed batches. Check `crawl_audit` before analysis to confirm the source filing and key prose sections were captured.

To limit runtime and input size, one JSON-mode request summarizes up to the first 1,500 characters of each available Item 1, 1A, 7, and 7A section. A second request is made only if the filing has tables in the three selected categories; it labels those tables based on short previews. The JSON summary identifies its excerpt-based scope. A local model running on CPU can still take several minutes per company; progress is printed and completed output is saved as the script runs.

To use Ollama Cloud instead, set the API key in the shell environment (never in source code), remove the local base URL, and choose the cloud model. Revoke any key previously pasted into chat and use a newly generated key:

```powershell
$env:OLLAMA_API_KEY = "your-new-key"
Remove-Item Env:OLLAMA_BASE_URL -ErrorAction SilentlyContinue
$env:OLLAMA_MODEL = "deepseek-v4.1-flash"
.\.venv\Scripts\python.exe .\crawl_ai_companies.py
```

Ollama Cloud requires available usage credits or a subscription; an HTTP 402 stops further summaries while still saving SEC filing data. Use `--skip-summary` to retrieve filings without sending text to any Ollama server.

The original single-filing command is still available if you want to choose a filing URL or output path:

```powershell
python .\structure_sec_filing.py --url "https://www.sec.gov/Archives/edgar/data/.../filing.htm" --output filing.json
```

The generated JSON preserves table cells and XBRL values as displayed, along with context, units, scale, sign, and decimals when present. Numeric values are not converted, so scaling and sign conventions remain explicit.

## Scan DEF 14A filings for pledging and hedging policies

`scan_def14a_policies.py` reads filing URLs from the first worksheet in `DEF14A_2006_2025.xlsx`, downloads SEC submissions, and writes one workbook per filing year into `output_by_year` by default. The files are named `def14a_policy_mentions_YYYY.xlsx`; records with blank or unparseable `FILEDATE` go to `def14a_policy_mentions_unknown.xlsx`. Each year's data is kept together in one workbook containing `Main Analysis Table` and `Raw Paragraph Detail`. Text under an explicit anti-hedging/anti-pledging policy heading is captured through the next section heading, including contextual paragraphs without direct keyword matches. Headings naming hedging/pledging policies or prohibitions seed the matching category for following text; when a paragraph directly matches policy terms, only its directly matched categories are assigned, and inherited heading categories are used only when there are no direct matches. Multi-category labels use a consistent anti-pledging-then-anti-hedging order. Unrelated bold standalone headings, page numbers, contents pages, and tables terminate inherited policy context so later compensation tables are not added as policy text. Leading `•` bullets are removed from exported evidence and source paragraph text. A term match is only a candidate, not confirmation that a company has a formal anti-pledging or anti-hedging policy. Fetch/parse failures are recorded and retried on resume.

Step 1 excludes corporate financial-risk hedging and ASC 815 accounting, stockholder advance-notice disclosures, equity-award mechanics, change-in-control boilerplate, business collateral, and no-pledge ownership footnotes as non-policy text.

Set a contact-bearing SEC User-Agent before running the scan. To scan the full input:

```powershell
$env:SEC_USER_AGENT = "Your Name your.email@example.com"
.\.venv\Scripts\python.exe .\scan_def14a_policies.py
```

Use `--output-dir` to choose another output folder; it is created automatically. `--start-year` and `--end-year` are optional inclusive year filters. For example, to scan years 2006 through 2010 and only write those years' workbooks:

```powershell
.\.venv\Scripts\python.exe .\scan_def14a_policies.py `
  --start-year 2006 --end-year 2010 `
  --output-dir .\output_2006_2010
```

To crawl filings without running any LLM, run Step 1 directly. Omit the year options to scan every input row; set both to limit the run to a year:

```powershell
$env:SEC_USER_AGENT = "Your Name your.email@example.com"
.\.venv\Scripts\python.exe .\step1_crawl.py `
  --input .\DEF14A_2006_2025.xlsx `
  --output-dir .\candidates_by_year `
  --start-year 2016 --end-year 2016
```

Use `--input .\DEF14A_2006_2025_1.xlsx` instead if that is the filing list you intend to crawl.

The scan can also be run as two independent stages. Step 1 downloads SEC filings and writes candidate workbooks only; it does not call an LLM. Step 2 reads those annual workbooks, evaluates candidate paragraphs with Ollama or an OpenAI-compatible cloud API, and writes the final annual workbooks with the same two worksheets:

```powershell
$env:SEC_USER_AGENT = "Your Name your.email@example.com"
$env:OLLAMA_BASE_URL = "http://localhost:11434/v1"
$env:OLLAMA_MODEL = "llama3:latest"

.\.venv\Scripts\python.exe .\step1_crawl.py `
  --input .\DEF14A_2006_2025.xlsx `
  --output-dir .\candidates_by_year `
  --start-year 2006 --end-year 2010

.\.venv\Scripts\python.exe .\step2_llm.py `
  --input-dir .\candidates_by_year `
  --output-dir .\output_2006_2010 `
  --start-year 2006 --end-year 2010
```

Use `--resume` independently on either step after an interruption. Step 1 uses the SEC User-Agent and retry options; Step 2 uses the configured Ollama or cloud API URL/model and supports `--num-ctx` and `--max-llm-chars`. Both steps preserve the annual workbook format and can process years independently.

Local Ollama remains the default. To use a cloud provider with an OpenAI-compatible chat-completions API, set `OPENAI_API_KEY` and optionally `OPENAI_BASE_URL` / `OPENAI_MODEL`, or pass `--api-key`, `--base-url`, and `--model` to Step 2. For example:

```powershell
$env:OPENAI_API_KEY = "your-api-key"
$env:OPENAI_BASE_URL = "https://api.openai.com/v1"
$env:OPENAI_MODEL = "your-model"
.\.venv\Scripts\python.exe .\step2_llm.py `
  --input-dir .\candidates_by_year `
  --output-dir .\output_2006_2010 `
  --start-year 2006 --end-year 2010
```

For Ollama Cloud, use `OLLAMA_API_KEY`, set `OLLAMA_BASE_URL` to its OpenAI-compatible `/v1` endpoint, and set `OLLAMA_MODEL`. Cloud endpoints require a valid API key. Filing text is sent to the configured cloud provider when a remote URL is used; local Ollama continues to use its native `/api/chat` endpoint.

`--start-row` and `--end-row` can also limit the input spreadsheet rows. Year files are handled independently, so input rows need not be sorted by date. The scanner reports row counts, elapsed time, and average throughput every 10 input rows, and emits a 30-second heartbeat while downloading, analyzing, or saving takes longer. Recovery CSVs are flushed every 25 scanned filings; yearly XLSX snapshots are saved after the first filing, every 1,000 filings, and at completion to avoid repeatedly rewriting large workbooks. Recovery CSVs are kept under the output directory's `.progress` folder, leaving the annual XLSX workbooks as the visible outputs; the recovery files are removed after a successful run. If interrupted, rerun with `--resume`: completed rows are skipped, while previous failures are retried. Resume uses that year's progress CSVs when present or imports the existing yearly workbook otherwise.

Downloads automatically retry transient SEC/network failures (HTTP 429, 500, 502, 503, 504, connection errors, timeouts, and empty responses). Use `--retries` to set the maximum attempts per filing and `--retry-backoff` to set the initial delay; the delay doubles after each retry. Permanent HTTP errors such as 404 are not retried.

For backwards compatibility, `scan_def14a_policies.py --llm` still runs Step 1 and then Step 2 automatically. Prefer the separate commands above when you want to inspect or reuse candidate workbooks. The main worksheet includes separate pledge and hedge judgments and cited evidence. Step 1 joins paragraph fragments when a line continues in lowercase, including across standalone page numbers, “Table of Contents” artifacts, and table-row breaks only when the preceding text is syntactically incomplete; empty table cells do not create stray separators. Distinct table entries stay separate, while multiple blocks within one cell are separated. Bold policy sentences are treated as body text rather than headings when they continue across fragments. Zero-width formatting characters are removed. Governance-summary table rows retain cell boundaries and map “What We Do” / “What We Don't Do” headers using column spans even when there are blank spacer cells or icon columns. Redundant cross marks are removed when a row already says “No-hedging/No-pledging policy” and explicitly states a prohibition. Heading-only labels, ownership disclosures, RSU/Grantee-only equity-plan transfer restrictions, and derivative-litigation references are not treated as policy evidence. Non-policy hedge-fund/investment biographies, charitable giving, and university-related donation or pledge passages are excluded; paragraphs with explicit policy restrictions remain eligible. Confirmed evidence is expanded to its complete source paragraph so adjacent exceptions and scope details are retained; when an exception clause ends at a colon, Step 2 adds a later complete source sentence that states the exception and omits the dangling fragment. Exception handling is policy-specific and ignores negative forms such as “no waivers” and “without any exception.” Step 2 rebuilds exported evidence from cited source paragraphs, so model-generated paraphrases are never used as evidence. Unverified policies are reported as failures instead of being replaced with all candidate paragraphs. Scope and wording scores now use `1` for the loosest/narrowest and `3` for the strictest/broadest; a director/officer-only policy cannot receive the broadest scope score. The scanner accepts local Ollama or OpenAI-compatible cloud endpoints; local Ollama uses its native `/api/chat` endpoint and explicitly sets the context window with `--num-ctx` (default `8192`; do not exceed the selected model's supported limit). Each filing with candidates normally uses one LLM request; a missing policy object can trigger one targeted retry, and persistent failures report prompt-token usage when the server provides it.

The workbook's Excel row 137 is AMD's 2014-03-25 DEF 14A. To test the LLM on that filing:

```powershell
$env:SEC_USER_AGENT = "Your Name your.email@example.com"
$env:OLLAMA_BASE_URL = "http://localhost:11434/v1"
$env:OLLAMA_MODEL = "llama3:latest"
.\.venv\Scripts\python.exe .\scan_def14a_policies.py `
  --start-row 137 --end-row 137 --llm `
  --output-dir .\def14a_policy_2014_test
```

Ensure Ollama is running locally and the model is available (`ollama pull llama3:latest` if needed). Add `--resume` to recover an interrupted run with the same input, output directory, row/year filters, and LLM settings.
