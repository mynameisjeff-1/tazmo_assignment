# AI Log

## Tools Used
- **Coding assistants (development):** Used to inspect packs, scaffold the FastAPI service, write cross-checks and adversarial tests (`eval/robustness.py`), clean up the module structure, and draft docs.
- **Local runtime tools:** `pdfplumber`, `openpyxl`, `Pillow`, and local Tesseract OCR.
- **Gemini (`gemini-2.5-flash`):** Called at runtime only in `app/findings.py` (`_gemini_analyst_summary`) to turn sanitized, non-PII processed facts into the one-paragraph `triage.reason` (with deterministic fallback).

## Bugs Caught During Review

1. **Wrong Debit/Credit columns in Pack C's PDF**
   The first parser matched numbers to the nearest header right edge, which flipped debits and credits because headers were left-aligned and amounts right-aligned. The balance-chain check caught 27 inverted rows and a mismatched opening balance. Fixed by matching each number to the rightmost header starting at or before the number's right edge.

2. **Unsigned overdraft treated as missing rows**
   Pack C prints an overdrawn `-2,000` balance on July 9 simply as `2,000`, which initially triggered a false balance break. Checking `250,000 - 252,000` by hand revealed it was sign-less negative balance. Added `fix_unsigned_negative_balances()` and raised a `MEDIUM` overdrawn flag instead.

3. **Cloud vision suggestion vs PII requirement**
   Early drafts suggested sending blurry statement scans to a cloud vision API. Caught that against the customer-PII rule and kept all OCR local, limiting Gemini strictly to non-PII `triage.reason` phrasing over aggregated JSON numbers.

4. **Missing end-pages counted as zero-revenue months**
   A truncated PDF test in `eval/robustness.py` showed absent tail months as `complete` with `0` inflow because coverage trusted the header date range. Clipped coverage to observed transaction dates when pages are missing/unreadable.

5. **Wrong dict key dropped concentration from Gemini summary**
   `_build_summary_facts()` initially read `m.get("top_customer_share")` instead of `m.get("concentration")` from `compute_metrics()`, causing `pack-A.json` to say concentration data was unavailable despite `0.33` being computed. Checking the saved JSON output caught it immediately.

## Hardest Parts & Prompts
The hardest pieces were balance-chain verification across messy bank formats and keeping Gemini strictly grounded:
- Kept prompts focused on invariants (`prev_balance + credit - debit = balance`, explicit `partial`/`missing` months, evidence snippets on every claim) and built 21 mutation tests in `eval/robustness.py` to test odd CSVs, XLSX, rotated CNICs, and embedded prompt injections.
- Locked Gemini's system prompt and JSON input so it only rephrases already-verified counts, flags, and metrics without inventing evidence or deciding credit.
