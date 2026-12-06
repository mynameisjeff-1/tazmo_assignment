# Run report

Measured by `python -m eval.run_packs`. Extraction, checks, metrics, and triage run locally; when `GEMINI_API_KEY` is set, Gemini phrases `triage.reason` from non-PII processed facts.

| pack | triage | flags (H/M/L) | summary source | cost (USD) | latency median ms | latency min-max ms | schema valid |
|---|---|---|---|---|---|---|---|
| pack-A | READY_FOR_REVIEW | 0/0/1 | gemini | $0.000126 | 539 | 500-1714 | yes |
| pack-B | ESCALATE | 3/2/2 | gemini | $0.000209 | 495 | 481-1741 | yes |
| pack-C | ESCALATE | 4/3/0 | gemini | $0.000239 | 7975 | 7968-9854 | yes |
