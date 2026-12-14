# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Purpose

Python web scraping project that queries a public document lookup portal, solves its image CAPTCHA, downloads result PDFs, and consolidates extracted fields into an Excel spreadsheet.

**Portal-specific configuration** (target URL, form field selectors, error markers, PDF URL signature) lives in `secrets_local.py` (gitignored) for local runs, or in environment variables / GitHub Secrets for CI. See `secrets_local.example.py` for the full list.

## Scraping Workflow

1. **Access site via Playwright** — navigate to `DOC_TARGET_URL` and locate the CAPTCHA image.
2. **Solve CAPTCHA with ddddocr** — crop to top 55%, run OCR, validate exactly 5 alphanumeric characters. Retry on invalid output.
3. **Submit form via AJAX** — fill the document-ID field and CAPTCHA field, click the submit button. The portal uses an ADF partial-page submit, not a standard HTTP POST.
4. **Detect result** — a blank popup window opens via `window.open`. The server fetches the result PDF in the background. Capture the PDF URL via `context.on('request')`, then re-download it using `context.request.get()` (shares session cookies).
5. **Parse PDF** — `pdfplumber` + regex to extract fields (validity, address, district, city, category, audience, owner, operator).
6. **Persist** — write one `DocRecord` row to Excel per successful scrape via `SpreadsheetWriter`.

## Server Response Signals (configured via env)

| Condition | Signal |
|---|---|
| Wrong captcha | Body contains `DOC_CAPTCHA_WRONG_MARKER` — no popup |
| ID not found / other server error | Red banner matching `DOC_RED_MESSAGE_SELECTOR` shown |
| Valid ID + correct captcha | Blank popup opens; server fetches a URL containing `DOC_PDF_URL_MARKER` |

The `DOC_CAPTCHA_ERROR_CLASS` CSS class is checked as fallback captcha-error signal.

### Error-message classification

When the red banner is present, `classify_error` (in `form.py`) categorizes the message by substring match (case-insensitive) against four configurable markers, in this order:

| Category | Marker env var | Orchestrator action |
|---|---|---|
| `EXPIRED` | `DOC_ERROR_EXPIRED_MARKER` (e.g. "vencido") | Write to Errors sheet, next ID |
| `REPLACED` | `DOC_ERROR_REPLACED_MARKER` (e.g. "substituído") | Increment last digit, retry (max 3) |
| `NOT_FOUND_800501` | `DOC_ERROR_NOT_FOUND_MARKER` (e.g. "(800501)") | Log only, no record |
| `INVALID_201705` | `DOC_ERROR_INVALID_MARKER` (e.g. "[201705]") | Write to Errors sheet, next ID |
| `UNKNOWN` | — | Write to Errors sheet (fallback) |

## ID Range and Filtering Rule

- Range configured by `DOC_ID_START` / `DOC_ID_END` / `DOC_ID_PREFIX` / `DOC_ID_ZERO_PADDING`.
- **Only IDs whose numeric part ends in `1` have records.** The `_id_range` generator skips all others (`num % 10 != 1`), reducing total queries by ~90%.
- **Exception**: when the server returns a `REPLACED` error, `_process_id` increments the last digit and retries (tails 2, 3, 4). These retries are scoped to a single logical query and never re-enter `_id_range`.

## Architecture

Clean Code + OOP. Each class has a single responsibility. All configuration lives in `config.py`.

```
repo/
├── main.py                          # Entry point — logging + DocScraper.run_parallel()
├── config.py                        # Frozen dataclass configs (Browser, Captcha, Scraper, Storage, RateLimit, Form)
├── secrets_local.example.py         # Template for portal-specific config
├── secrets_local.py                 # Gitignored — local portal config
├── requirements.txt
└── src/
    └── doc_scraper/
        ├── __init__.py              # Exports DocScraper
        ├── orchestrator.py          # DocScraper — coordinates the pipeline; parallel workers
        ├── browser.py               # BrowserManager — Playwright lifecycle
        ├── captcha.py               # CaptchaSolver + ImageProcessor — ddddocr OCR pipeline
        ├── form.py                  # FormSubmitter — fills form, captures PDF URL, parses PDF
        ├── models.py                # DocRecord / ErrorRecord dataclasses
        └── storage.py               # SpreadsheetWriter — thread-safe incremental Excel writes
```

### Class responsibilities

| Class | File | Responsibility |
|---|---|---|
| `DocScraper` | orchestrator.py | Drives the ID range; coordinates all components; parallel workers |
| `BrowserManager` | browser.py | Opens/closes Playwright browser; stealth context setup |
| `CaptchaSolver` | captcha.py | Downloads captcha screenshot, crops, runs ddddocr, validates length |
| `ImageProcessor` | captcha.py | Crops captcha image before OCR |
| `FormSubmitter` | form.py | Fills form, captures PDF URL via request event, re-downloads PDF, parses with pdfplumber |
| `SpreadsheetWriter` | storage.py | Writes records to Excel incrementally (thread-safe) |
| `DocRecord` / `ErrorRecord` | models.py | Data model for a single query result / error |
| `CaptchaRejectedError` | form.py | Raised when the server rejects a submitted captcha |

## Setup

```bash
pip install -r requirements.txt
playwright install chromium
cp secrets_local.example.py secrets_local.py   # then edit secrets_local.py with your portal's values
```

Dependencies:
- `playwright` — browser automation
- `ddddocr` — CAPTCHA OCR
- `pillow` — image cropping
- `openpyxl` — Excel output
- `pdfplumber` — PDF text extraction

## Running

```bash
# Full run (parallel, 2 workers)
python main.py

# Tight range for smoke tests
DOC_ID_START=11 DOC_ID_END=51 DOC_OUTPUT_PATH=smoke.xlsx python main.py
```

## Monthly incremental run

`scripts/monthly_scrape.py` is what the monthly Windows task runs (from renovacao-avcb-crm's `scripts/monthly_update.py`). It never re-scrapes everything:

- extends the current and previous year's range upwards (`find_range` starting at the known `high`) and scrapes only `done_through + 1 .. high`; `done_through` advances only to the last ID that exists (never past a failed one), so failed slices and not-found IDs at the top are retried next month; an ambiguous probe keeps the known `high`;
- `find_range` takes `--gap-tolerance + 1` missing IDs in a row for the end of the range, and about half of the IDs inside a year do not exist, so after it the extension looks further ahead (`first_existing_ahead`: windows at doubling distances up to `--lookahead`, about 60 queries) and resumes from any ID it finds. Without this the range stalls for good below the first such run (it did from October to December 2026). When the current year gains no ID in a month, the run logs a warning (a `::warning::` annotation on Actions); the state keeps `month` and `month_start_high` per year for that. `--extend-all-years` re-checks the end of every known year once;
- re-queries, by Doc Number, records expiring in the next `--revise-days` (default 60) into `doc_data_rev_YYYY_MM.xlsx`, writing REPLACED for the queried number too (`record_replaced=True`);
- state lives in the JSON passed as `--state`, seeded from `year_ranges.json` when missing;
- `--time-budget MINUTES` stops starting new IDs after that long (the ID in progress finishes); each stopped worker leaves its next ID in `RunStats.pending`, `done_through` never passes it, and the run exits 5 so the caller runs again later (spreadsheet rows already written are skipped on resume);
- exit codes: 0 complete, 3 partial (some IDs exhausted retries), 2 config, 4 portal unreachable, 5 time budget reached.

```bash
.venv/Scripts/python scripts/monthly_scrape.py --output-dir <raw dir> --state <state.json> [--max-revisions N]
```

## CI

`.github/workflows/monthly.yml` is the cloud version of the monthly run. Manual inputs: `force` scrapes again a month already complete, `all_years` passes `--extend-all-years` to that run. renovacao-avcb-crm's `monthly-update` workflow dispatches it every 6 hours until the month is complete, and a run that stops at the time budget (exit 5) dispatches the next one itself, so the scrape runs almost continuously. Each run downloads `pipeline/scrape.tar.gz.enc` (raw spreadsheets + `scrape_state.json`, AES-256 with `DATA_PASSPHRASE`) from a private Supabase bucket, runs `monthly_scrape.py --time-budget 300`, uploads the bundle back and writes the plain `pipeline/scrape-status.json` (`month`, `started`, `exit_code`). It never uploads GitHub artifacts: this repository is public and the spreadsheets hold full CPF. Extra secrets: `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`, `DATA_PASSPHRASE`.

**Warning:** artifacts of a public repository can be downloaded by any GitHub user. The `scrape.yml` workflow below uploads raw spreadsheets as artifacts, so only run it if you delete the run right after downloading the result.

`.github/workflows/scrape.yml` runs a sharded matrix (`max-parallel: 2`, 60 shards) with resume-skip via `SpreadsheetWriter.already_scraped_ids()`. Portal-specific config is injected through GitHub repository Secrets (same keys as `secrets_local.example.py`).
