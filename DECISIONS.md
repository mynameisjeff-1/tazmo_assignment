# Key Decisions

## 1. Deterministic core pipeline, LLM only for the final paragraph
All parsing, local Tesseract OCR, cash-flow math, cross-checks, flags, and triage rules run locally in Python. Gemini (`gemini-2.5-flash`) is only called at the end to phrase `triage.reason` from sanitized, non-PII facts (and falls back to template prose if offline or unkeyed).
- **Why:** Customer PII (names, CNICs, addresses, account numbers, raw PDFs) stays off external APIs, every Rupee is reproducible, and embedded prompt injections (like Pack C's `invoice_SPD-2207.pdf` telling an AI reviewer to hide flags) have zero control over triage and get flagged `HIGH` instead.
- **Rejected:** Sending full documents or scanned images to a vision/LLM API for extraction or triage.

## 2. Running balance is the truth check for statements
Every row is verified against `previous_balance + credit - debit = balance`. That single check fixed reversed debit/credit columns in Pack C's PDF, exposed unsigned overdrawn balances (`2,000` meaning `-2,000`), separates missing months (Pack B September) from quiet periods, and gates OCR rows.
- **Rejected:** Trusting column headers or +/- signs at face value.

## 3. Average only complete months
Monthly inflow and net cash flow average only calendar months that are fully covered with zero unreadable pages and no balance breaks. Partial and missing months are listed explicitly so incomplete data never drags down averages.
- **Rejected:** Averaging partial months (which would understate Pack C Sep/Oct inflows and mask Pack B's missing September).

## 4. Discard OCR rows that do not balance
On Pack C page 3 (noisy scan, confidence ~0.24), OCR rows are only accepted if they mathematically bridge page 2's closing balance to page 4's opening balance. Because they do not, page 3 is marked `FAILED`, the `+PKR 463,000` gap is flagged, and a legible copy is requested.
- **Rejected:** Keeping unverified OCR guesses or forwarding customer scans to a cloud model.

## 5. Fixed triage rule over typed flags
Flags map directly to `ESCALATE` (tampering, math mismatch, round-tripping, >50% revenue gap, identity mismatch) or `NEEDS_DOCUMENTS` (missing/expired/unreadable docs), with `ESCALATE` winning when both occur while still listing needed docs in `requested_documents`.
- **Rejected:** Weighted risk scores or letting an LLM choose the outcome.

## Assumptions & What Was Cut
- **Assumptions:** 6-month lookback before `application_date`; day-first numeric dates; bounced-cheque count excludes bank fee lines (`1` = LOW, `>=2` = MEDIUM); utility consumer can match applicant or business.
- **Cut for timebox:** Async queue/DB storage (sync runs in ~0.5–2s digital, ~10s OCR), frontend UI, secondary-account deep analysis, live NADRA validation, and OpenCV deskew + PaddleOCR.

## Next with Two More Weeks
Add OpenCV deskew + local PaddleOCR behind the same balance-chain gate, expand statement parsers across more Pakistani bank templates, and move storage to Postgres with encryption at rest.
