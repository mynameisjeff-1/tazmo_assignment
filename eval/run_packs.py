"""Process every pack under case-packs/ and write outputs/.

For each pack:  outputs/pack-X.json                (the case summary)
                outputs/pack-X.transactions.csv    (every statement row with its classification,
                                                    so each metric can be recomputed by hand)
Also writes outputs/run_report.md with measured latency and cost.

Usage: python -m eval.run_packs [--packs case-packs] [--out outputs] [--repeat 3]
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import statistics
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.pipeline import process_folder, validate  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--packs", default="case-packs")
    ap.add_argument("--out", default="outputs")
    ap.add_argument("--repeat", type=int, default=3, help="runs per pack for latency measurement")
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)
    packs = sorted(d for d in os.listdir(args.packs) if os.path.isdir(os.path.join(args.packs, d)))
    report = ["# Run report", "", "Measured by `python -m eval.run_packs`. Extraction, checks, metrics, and triage run locally; "
              "when `GEMINI_API_KEY` is set, Gemini phrases `triage.reason` from non-PII processed facts.", "",
              "| pack | triage | flags (H/M/L) | summary source | cost (USD) | latency median ms | latency min-max ms | schema valid |",
              "|---|---|---|---|---|---|---|---|"]
    failed = False
    for p in packs:
        folder = os.path.join(args.packs, p)
        lat, summary = [], None
        for i in range(max(1, args.repeat)):
            t0 = time.perf_counter()
            summary = process_folder(folder, case_id=p, use_llm=(i == max(1, args.repeat) - 1))
            lat.append((time.perf_counter() - t0) * 1000)
        errors = validate(summary)
        failed |= bool(errors)
        with open(os.path.join(args.out, f"{p}.json"), "w") as f:
            json.dump(summary, f, indent=2, ensure_ascii=False)
        rows = summary.get("transactions") or []
        if rows:
            with open(os.path.join(args.out, f"{p}.transactions.csv"), "w", newline="") as f:
                w = csv.DictWriter(f, fieldnames=list(rows[0]))
                w.writeheader()
                w.writerows(rows)
        sev = [f["severity"] for f in summary["flags"]]
        cost = float((summary.get("run") or {}).get("cost_usd") or 0.0)
        src = (summary.get("triage") or {}).get("summary_source", "deterministic")
        report.append(f"| {p} | {summary['triage']['outcome']} | {sev.count('HIGH')}/{sev.count('MEDIUM')}/{sev.count('LOW')} "
                      f"| {src} | ${cost:.6f} | {statistics.median(lat):.0f} | {min(lat):.0f}-{max(lat):.0f} | {'yes' if not errors else 'NO'} |")
        print(f"{p}: {summary['triage']['outcome']:<17} flags={len(sev):<2} src={src} cost=${cost:.6f} "
              f"median={statistics.median(lat):.0f}ms schema={'ok' if not errors else errors[:3]}")
    with open(os.path.join(args.out, "run_report.md"), "w") as f:
        f.write("\n".join(report) + "\n")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
