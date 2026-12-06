"""Score the system against labelled packs and print per-field accuracy.

  python -m eval.score                 # run the pipeline fresh on every labelled pack
  python -m eval.score --from-outputs  # score the JSON files already in outputs/
  python -m eval.score --api http://localhost:8000   # score through the HTTP API

Labels:
  * Pack A: answer-key/pack-A.answer.json (provided by Trazmo).
  * Packs B and C: eval/labels/pack-B.labels.json, pack-C.labels.json, HAND-LABELLED
    during development by reading the source documents (see the "_provenance" field in
    each file). They cover facts that can be checked by eye; they deliberately do not
    label B/C cash-flow amounts, because those could only be produced by the system
    under test.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


# --------------------------------------------------------------------------- label loading

def labels_from_answer_key(path: str) -> dict:
    k = json.load(open(path))
    a, m = k["applicant"], k["metrics"]
    fields = {
        "applicant.name": a["name"], "applicant.cnic": a["cnic"], "applicant.cnic_expiry": a["cnic_expiry"],
        "business.name": a["business_name"], "business.address": a["business_address"],
        "business.declared_avg_monthly_revenue_pkr": k["declared_avg_monthly_revenue_pkr"],
    }
    metrics = {
        "months_covered": {"expected": m["months_covered"]},
        "months_list": {"expected": m["months_list"]},
        "avg_monthly_inflow_pkr": {"expected": m["avg_monthly_organic_inflow_pkr"], "rel_tol": 0.005},
        "avg_monthly_net_cash_flow_pkr": {"expected": m["avg_monthly_net_cash_flow_pkr"], "rel_tol": 0.005},
        "inflow_volatility_cv": {"expected": m["inflow_volatility_cv"], "abs_tol": 0.005},
        "returned_items_count": {"expected": m["returned_items_count"]},
        "top_customer": {"expected": m["top_customer"]},
        "top_customer_concentration": {"expected": m["top_customer_concentration"], "abs_tol": 0.01},
    }
    for mon, v in m["monthly_organic_inflow_pkr"].items():
        metrics[f"monthly_inflow_pkr.{mon}"] = {"expected": v, "rel_tol": 0.001}
    checks = {name: v.split()[0] for name, v in k["checks"].items()}
    flags = [{"severity": f["severity"], "match": r"returned cheque.*sep 2026"} for f in k["expected_flags"]]
    return {"pack": "A", "source": "answer-key (provided)", "fields": fields, "metrics": metrics, "checks": checks,
            "invoices": {i["no"]: {"total_pkr": i["total_pkr"], "lines_sum_ok": i["lines_sum_ok"]} for i in k["invoices"]},
            "flags": flags, "flags_exhaustive": True, "triage": k["expected_triage"]}


def load_labels() -> list[dict]:
    out = [labels_from_answer_key(os.path.join(ROOT, "answer-key", "pack-A.answer.json"))]
    ldir = os.path.join(ROOT, "eval", "labels")
    for fn in sorted(os.listdir(ldir)):
        if fn.endswith(".labels.json"):
            lab = json.load(open(os.path.join(ldir, fn)))
            lab["source"] = "hand-labelled (see _provenance)"
            out.append(lab)
    return out


# --------------------------------------------------------------------------- scoring

def _get(summary: dict, dotted: str):
    cur = summary
    for k in dotted.split("."):
        if not isinstance(cur, dict) or k not in cur:
            return None
        cur = cur[k]
    if isinstance(cur, dict) and "value" in cur:
        return cur["value"]
    return cur


def _norm(v):
    if isinstance(v, str):
        return " ".join(v.lower().split())
    return v


def _close(got, spec) -> bool:
    exp = spec["expected"]
    if got is None:
        return exp is None
    if "rel_tol" in spec:
        return abs(got - exp) <= spec["rel_tol"] * abs(exp)
    if "abs_tol" in spec:
        return abs(got - exp) <= spec["abs_tol"]
    return _norm(got) == _norm(exp)


def score(summary: dict, lab: dict) -> list[tuple[str, str, object, object, bool]]:
    rows = []
    for path, exp in lab.get("fields", {}).items():
        got = _get(summary, path)
        rows.append(("field", path, exp, got, _norm(got) == _norm(exp)))
    for name, spec in lab.get("metrics", {}).items():
        got = _get(summary["metrics"], name)
        rows.append(("metric", name, spec["expected"], got, _close(got, spec)))
    checks = {c["name"]: c["status"] for c in summary["checks"]}
    for name, exp in lab.get("checks", {}).items():
        rows.append(("check", name, exp, checks.get(name), checks.get(name) == exp))
    def val(x):
        return x["value"] if isinstance(x, dict) and "value" in x else x
    invs = {val(i["no"]): i for i in summary.get("invoices", [])}
    for no, exp in lab.get("invoices", {}).items():
        for k, v in exp.items():
            got = val((invs.get(no) or {}).get(k))
            rows.append(("invoice", f"{no}.{k}", v, got, got == v))
    matched = set()
    for fl in lab.get("flags", []):
        hit = next((i for i, f in enumerate(summary["flags"])
                    if i not in matched and re.search(fl["match"], f["title"], re.I)), None)
        ok = hit is not None and summary["flags"][hit]["severity"] == fl["severity"]
        if hit is not None:
            matched.add(hit)
        got = f"{summary['flags'][hit]['severity']}: {summary['flags'][hit]['title']}" if hit is not None else "(not raised)"
        rows.append(("flag", fl["match"], fl["severity"], got, ok))
    if lab.get("flags_exhaustive"):
        # On a labelled-exhaustive pack, any extra MEDIUM/HIGH flag is a false positive.
        for i, f in enumerate(summary["flags"]):
            if i not in matched and f["severity"] in ("HIGH", "MEDIUM"):
                rows.append(("flag", "unexpected", "(none)", f"{f['severity']}: {f['title']}", False))
    rows.append(("triage", "outcome", lab["triage"], summary["triage"]["outcome"], summary["triage"]["outcome"] == lab["triage"]))
    return rows


def get_summary(pack: str, mode: str, api: str | None) -> dict:
    folder = os.path.join(ROOT, "case-packs", f"pack-{pack}")
    if mode == "outputs":
        return json.load(open(os.path.join(ROOT, "outputs", f"pack-{pack}.json")))
    if mode == "api":
        import urllib.request
        req = urllib.request.Request(f"{api}/cases", data=json.dumps({"path": f"pack-{pack}"}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        cid = json.load(urllib.request.urlopen(req))["case_id"]
        return json.load(urllib.request.urlopen(f"{api}/cases/{cid}"))
    from app.pipeline import process_folder
    return process_folder(folder, f"pack-{pack}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--from-outputs", action="store_true")
    ap.add_argument("--api")
    args = ap.parse_args()
    mode = "outputs" if args.from_outputs else "api" if args.api else "fresh"
    grand_ok = grand_n = 0
    for lab in load_labels():
        summary = get_summary(lab["pack"], mode, args.api)
        rows = score(summary, lab)
        print(f"\n=== Pack {lab['pack']}  [{lab['source']}] ===")
        print(f"{'kind':<8} {'field':<46} {'expected':<28} {'got':<40} ok")
        for kind, name, exp, got, ok in rows:
            print(f"{kind:<8} {name[:46]:<46} {str(exp)[:28]:<28} {str(got)[:40]:<40} {'✓' if ok else '✗'}")
        by = {}
        for kind, *_r, ok in rows:
            a, n = by.get(kind, (0, 0))
            by[kind] = (a + ok, n + 1)
        ok_n = sum(r[-1] for r in rows)
        print("accuracy: " + ", ".join(f"{k} {a}/{n}" for k, (a, n) in by.items())
              + f"  | total {ok_n}/{len(rows)} = {ok_n / len(rows):.1%}")
        grand_ok += ok_n
        grand_n += len(rows)
    print(f"\nOVERALL {grand_ok}/{grand_n} = {grand_ok / grand_n:.1%}")
    return 0 if grand_ok == grand_n else 1


if __name__ == "__main__":
    sys.exit(main())
