# SEC DEF 14A Policy Scanner

This project scans SEC DEF 14A proxy filings for candidate passages about
company policies restricting insiders' pledging or hedging of company
securities. It can stop after rule-based extraction or pass the candidates to
an LLM for a separate policy assessment.

## Requirements

- Python and the packages in `requirements.txt`
- An input `.xlsx` workbook whose first worksheet has a header row and columns
  named `CIK`, `FILEDATE`, and `filename` (the SEC filing URL). A `cname` column
  is optional.
- A contact-bearing SEC User-Agent. Set it in the shell; do not put contact
  details or API keys in source code. Use ASCII/Latin-1-compatible characters.

Install the Python dependencies and configure the SEC User-Agent:

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r .\requirements.txt
$env:SEC_USER_AGENT = "Your Name your.email@example.com"
```

The default input workbook is `DEF14A_2006_2025.xlsx`.

## Windows menu launcher

Double-click `run_def14a.bat` (or run it from PowerShell) and choose:

1. Download SEC filings and create candidate workbooks only.
2. Analyze existing candidate workbooks with the configured LLM.
3. Run both stages in one operation.
4. Exit.

The launcher uses the project `.venv`, the default input and output folders,
and prompts for an optional year range. It asks for `SEC_USER_AGENT` when a
download is needed. LLM choices use the environment settings described below;
the default is local Ollama with `llama3:latest`. Its prompts use ASCII text
to avoid Windows CMD code-page issues.

## Run the two stages separately

### Step 1: Download and extract candidates

```powershell
.\.venv\Scripts\python.exe .\step1_crawl.py `
  --input .\DEF14A_2006_2025.xlsx `
  --output-dir .\candidates_by_year
```

Step 1 downloads filings from SEC, extracts relevant paragraphs, and writes
candidate workbooks without calling an LLM. To scan only one year:

In candidate workbooks, `Matched Category` uses compact numeric codes:
`1` = anti-pledging, `2` = anti-hedging, and `3` = both. `0` is used for
non-policy/no-related-term rows. Step 2 decodes these codes automatically
and also remains compatible with older workbooks containing full category text.

```powershell
.\.venv\Scripts\python.exe .\step1_crawl.py `
  --input .\DEF14A_2006_2025.xlsx `
  --output-dir .\candidates_by_year `
  --start-year 2016 --end-year 2016
```

`--start-year` and `--end-year` are inclusive. `--start-row` and `--end-row`
can limit the Excel input rows; row 1 is the header and the default start row
is 2. Use `--help` to see retry and request-delay options.

### Step 2: Classify candidates

Step 2 reads Step 1's annual workbooks, filters known non-policy noise, and
assesses anti-pledging and anti-hedging policies separately. By default it
uses local Ollama at `http://localhost:11434/v1` with model `llama3:latest`:

```powershell
$env:OLLAMA_BASE_URL = "http://localhost:11434/v1"
$env:OLLAMA_MODEL = "llama3:latest"
.\.venv\Scripts\python.exe .\step2_llm.py `
  --input-dir .\candidates_by_year `
  --output-dir .\output_by_year
```

Make sure Ollama is running and the model is available (for example,
`ollama pull llama3:latest`). Step 2 does not download filings and does not
need `SEC_USER_AGENT`.

For an OpenAI-compatible remote service, configure its URL, model, and key:

```powershell
$env:OPENAI_BASE_URL = "https://api.example.com/v1"
$env:OPENAI_MODEL = "your-model"
$env:OPENAI_API_KEY = "your-api-key"
.\.venv\Scripts\python.exe .\step2_llm.py `
  --input-dir .\candidates_by_year `
  --output-dir .\output_by_year
```

`OPENAI_BASE_URL`, `OPENAI_MODEL`, and `OPENAI_API_KEY` take precedence over
their `OLLAMA_*` alternatives. A remote endpoint receives candidate filing
text; local Ollama keeps that analysis on the configured local server. Never
commit API keys.

## Run both stages together

The combined command runs Step 1 by default. Add `--llm` to run Step 2 after
the crawl:

`run_def14a.bat` enables `--resume` for all three run modes, so interrupted
downloads or LLM analyses continue from existing progress on the next run.

Choose menu option `4` to start the full workbook from scratch. It asks for
confirmation, removes existing candidate/final XLSX and `.progress` files
from the configured directories, and then runs without `--resume`.

```powershell
.\.venv\Scripts\python.exe .\scan_def14a_policies.py `
  --input .\DEF14A_2006_2025.xlsx `
  --output-dir .\output_by_year `
  --llm
```

Without `--llm`, the annual candidate workbooks are written directly to
`--output-dir`. With `--llm`, intermediate candidates are stored in
`<output-dir>\.step1_candidates` and the final workbooks are written to
`--output-dir`.

The combined command accepts the Step 1 row/year filters and SEC retry
settings, plus the Step 2 model settings. Use `--help` on any entry point for
the complete option list. Step 1 and Step 2 both support `--resume`; keep the
input, output directories, and filters consistent when resuming an interrupted
run.

## Output

Each stage writes `def14a_policy_mentions_YYYY.xlsx` per filing year. Filings
with missing or unparseable dates are written to
`def14a_policy_mentions_unknown.xlsx` when no year filter excludes them.
Workbooks contain:

- **Main Analysis Table** — filing metadata, scan status, and (after Step 2)
  policy assessments, evidence, and scores.
- **Raw Paragraph Detail** — numbered source paragraphs and their matched
  category labels. A paragraph match is a candidate, not confirmation that a
  formal company policy exists.

The Step 1 parser uses policy headings and direct term matches, while excluding
known non-policy material such as corporate financial hedging, ASC 815
accounting, advance-notice bylaw text, equity-award mechanics, ownership
footnotes, change-in-control boilerplate, and business collateral disclosures.
Multi-category labels use the order anti-pledging, then anti-hedging.

Step 2 returns separate assessments for each policy. `prohibition_status` is
`0` for no policy, `1` for a complete prohibition, and `2` for a conditional
restriction or prohibition with exceptions. Scope and wording-rigor scores
range from `0` to `3`; zero is used when no policy is found. Evidence is copied
from source sentences and linked to candidate paragraph numbers.

The default LLM limits are `--max-llm-chars 16000` and `--num-ctx 8192`.
Choose a context size supported by the selected model. Step 1 and Step 2 save
progress during long runs; temporary recovery files are stored under the
output directory's `.progress` folder and removed after successful completion.

## Tests

Run the unit tests with:

```powershell
.\.venv\Scripts\python.exe -m unittest test_step1_crawl test_step2_llm test_common -v
```
