# Trazmo Engineering Assignment: Case Pack Analyst

## Why this exists

Trazmo builds credit rails for Sharia-compliant SME lending. Banks and NBFCs use us to take an SME from application to decision.

When a small business applies for financing, a credit analyst receives a "case pack": an application form, bank statements, invoices, an ID, a utility bill, a registration certificate. The analyst spends 2 to 4 hours reading, re-typing, cross-checking and hunting for problems before a credit decision can even start.

**Your job:** build a service that turns a case pack into a decision-ready, evidence-backed case summary, so the analyst spends 20 minutes instead of 3 hours. The human still decides. Your system prepares the case; it never approves or rejects.

## What is in this folder

```
trazmo-intern-assignment/
  README.md                      this brief
  case_summary.schema.json       the output contract (JSON Schema)
  case-packs/
    pack-A/                      clean-ish case
    pack-B/                      case
    pack-C/                      case
  answer-key/
    pack-A.answer.json           labelled answer key, Pack A only
    README.md                    how the Pack A numbers are defined
```

All data is synthetic, but **treat it as if it were real customer data.** Packs B and C have no answer key. We will also run your system on packs you have not seen.

Each pack contains some of: `application.json` (what the applicant declared), bank statements (CSV or PDF, formats differ by bank), invoices, a CNIC image, a utility bill, a business registration certificate, and other documents. Not every pack has every document. That is realistic.

## What to build

1. **An API.** `POST /cases` accepts a case pack (a zip or a folder path, your choice) and returns a `case_id`. `GET /cases/{id}` returns the case summary as JSON matching `case_summary.schema.json`.
2. **Extraction with evidence.** Every extracted field carries its source (document, page or row, snippet) and a confidence.
3. **Cash-flow metrics** from the bank statements: average monthly inflow, average monthly net cash flow, inflow volatility, returned/bounced items, top-customer concentration, months covered. Every number must be reproducible.
4. **Consistency checks across documents:** identity, business name, address, declared revenue vs what the bank statement shows, document validity.
5. **Flags and open questions:** what an analyst must look at, with severity and the evidence behind each flag, plus the questions the analyst should ask the applicant.
6. **A triage outcome**, one of `READY_FOR_REVIEW`, `NEEDS_DOCUMENTS`, `ESCALATE`, with a one-paragraph reason.

No UI needed.

## What to hand in

A private GitHub repo shared with us. Do not squash your commits: we read the history.

- **Code** that runs with one command (`docker compose up` or equivalent).
- **`README.md`**: how to run it, measured cost per case (USD) and latency per case on packs A, B and C.
- **`eval/`**: a script that scores your system against the Pack A answer key and prints per-field accuracy. If you hand-label anything for B or C, include it and say so.
- **`outputs/`**: your system's JSON output for packs A, B and C.
- **`DECISIONS.md`** (max 2 pages): your 5 most important decisions, the options you rejected and why, what you cut, and what you would build next with two more weeks.
- **`AI_LOG.md`**: which AI tools you used and for what; at least 3 moments where the AI was wrong or misleading and how you caught it; the prompts you used for the hardest part. Raw transcripts or exports welcome.

## Rules

- **Use AI.** Claude, Cursor, Copilot, whatever you like. We use them every day. We judge your thinking, not your typing.
- **Timebox:** 72 hours from when you receive this. We expect 10 to 14 hours of real work. Do not spend 40. You will not finish everything: choose, and tell us what you cut.
- **Stack:** Python preferred. Any LLM provider, any OCR. Keep total API spend under USD 10.
- **Data:** treat the packs as real customer PII. You decide what leaves your machine and to which service. Explain the choice.
- **Questions:** reply to the email this came with. Ask the questions that matter. Where you make an assumption instead, write it down.
- **Honesty:** a number you cannot defend is worse than no number. If something does not work, say so. "This fails on X, here is why" beats a polished demo that hides it.

## Stage 2: live session (60 minutes)

If your submission passes, we meet for 60 minutes, screen shared, AI tools allowed:

1. **Walkthrough (10 min):** a case end to end.
2. **Defend your decisions (15 min):** we pick parts of your code and ask why.
3. **Live change (20 min):** we give you a new requirement. Build it in front of us, with your AI tools.
4. **Unseen packs (10 min):** we run your system on new packs together and read the output.
5. **Your questions (5 min).**

## How we evaluate

How you framed and scoped the problem, the quality of your decisions, correctness on packs you have not seen, how you verified your own work, how you used AI, code quality, and the live session. Correctness on unseen cases and the quality of your reasoning matter more than features.

Good luck. Build something an analyst would trust.
