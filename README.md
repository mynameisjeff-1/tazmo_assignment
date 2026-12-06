# Trazmo Case Pack Analyst

Reads an SME financing case pack (`.zip`, folder upload, or local pack path) and returns an evidence-backed JSON summary matching [case_summary.schema.json](case_summary.schema.json).

Prepares the file for a human credit analyst — it never approves or rejects credit.

## Run with Docker (recommended)

Optional: add a `.env` file if you want Gemini (`gemini-2.5-flash`) to phrase the one-paragraph `triage.reason` (otherwise it falls back to deterministic text):

```bash
GEMINI_API_KEY=your_key_here
```

Start the API and run the batch eval:

```bash
docker compose up --build
```

- API runs at `http://localhost:8000` (Swagger docs at `/docs`)
- Batch container generates `outputs/`, runs `eval.score` (`78/78` checks), and runs `eval.robustness` (21 scenarios)

### Run without Docker (Python 3.12 + `tesseract-ocr`)

```bash
make setup
GEMINI_API_KEY=your_key_here make run       # FastAPI on :8000
GEMINI_API_KEY=your_key_here make outputs   # regenerate outputs/
make eval                                   # score Pack A + B/C labels
```

## API

- `GET /health` — liveness check
- `POST /cases` — accepts a `.zip`, multi-file upload, or `{"path": "pack-A"}` -> returns `case_id`, `triage`, `latency_ms`
- `GET /cases/{case_id}` — returns the validated case summary JSON
- `GET /cases/{case_id}/transactions.csv` — statement rows with inflow classifications
- `GET /cases` — lists saved cases

Example:

```bash
curl -s -F "file=@pack-A.zip" http://localhost:8000/cases
```

## How It Works

All extraction, local OCR (`pytesseract`), PDF/CSV/XLSX statement reconciliation, cash-flow math, cross-document checks, flags, and triage outcomes run locally and deterministically in `app/`.

When `GEMINI_API_KEY` is provided, `app/findings.py` sends **only** aggregated non-PII facts (triage outcome, flag titles/severities, requested doc types, and numeric metrics) to `gemini-2.5-flash` to write the one-paragraph `triage.reason`. No customer names, CNICs, addresses, account numbers, or raw document text leave the container.

## Measured Cost & Latency (Packs A, B, C)

Measured in Docker with `eval.run_packs`:

| Pack | Triage | Flags (H/M/L) | Latency (with Gemini) | Local Median | Gemini Cost (USD) |
|---|---|---|---:|---:|---:|
| `pack-A` | `READY_FOR_REVIEW` | 0 / 0 / 1 | 1,711 ms | 539 ms | \$0.000126 |
| `pack-B` | `ESCALATE` | 3 / 2 / 2 | 1,737 ms | 495 ms | \$0.000209 |
| `pack-C` | `ESCALATE` | 4 / 3 / 0 | 9,850 ms | 7,975 ms | \$0.000239 |

Pack C takes ~8–10s because of local Tesseract OCR across 4 scanned pages. Total Gemini spend across all 3 packs is ~\$0.00057.

## Layout

- `app/` — FastAPI server (`main.py`), pipeline (`pipeline.py`), ingestion/OCR (`ingest.py`), extractors (`documents.py`), bank statements (`statements.py`), metrics (`cashflow.py`), cross-checks (`checks.py`), flags & triage (`findings.py`), shared parsers (`helpers.py`)
- `eval/` — `run_packs.py`, `score.py`, `robustness.py`, and hand-verified B/C labels (`labels/`)
- `outputs/` — generated summaries, transaction CSVs, and run report
- `DECISIONS.md` & `AI_LOG.md` — engineering tradeoffs and AI development notes
