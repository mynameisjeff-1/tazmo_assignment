"""Case pack -> case summary.

ingest -> read (text layer / local OCR) -> classify -> extract -> merge
statements -> metrics -> checks -> flags/questions -> triage (deterministic
rule + optional Gemini summary phrasing from non-PII facts) -> JSON.
"""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from datetime import date, datetime, timezone

from jsonschema import Draft202012Validator, FormatChecker

from app import checks as checks_mod, documents as dx, findings
from app.cashflow import merge_statements, classify_txns, coverage, compute_metrics
from app.helpers import fld, compare_names, compare_business, compare_addresses, month_key
from app.ingest import read_document, classify
from app.statements import parse_csv_statement, parse_pdf_statement

_SCHEMA_PATH = os.environ.get(
    "SCHEMA_PATH", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "case_summary.schema.json"))
with open(_SCHEMA_PATH) as _sf:
    _VALIDATOR = Draft202012Validator(json.load(_sf), format_checker=FormatChecker())


def validate(summary: dict) -> list[str]:
    return [f"{'/'.join(map(str, e.path))}: {e.message}" for e in _VALIDATOR.iter_errors(summary)]

IGNORED = {".DS_Store", "Thumbs.db", "desktop.ini"}
EXPECTED_MONTHS = 6


def list_pack(folder: str) -> list[tuple[str, str]]:
    out = []
    for root, dirs, files in os.walk(folder):
        dirs[:] = sorted(d for d in dirs if not d.startswith(("__MACOSX", ".")))
        for f in sorted(files):
            if f in IGNORED or f.startswith("._"):
                continue
            full = os.path.join(root, f)
            if os.path.islink(full):
                continue
            out.append((full, os.path.relpath(full, folder)))
    return out


def expected_months(app_date: date | None, txns) -> list[str]:
    """The EXPECTED_MONTHS full calendar months before the application month.
    Without an application date, the months the statements span."""
    if app_date:
        y, m = app_date.year, app_date.month
        out = []
        for _ in range(EXPECTED_MONTHS):
            m -= 1
            if m == 0:
                y, m = y - 1, 12
            out.append(f"{y:04d}-{m:02d}")
        return sorted(out)
    return sorted({month_key(t.date) for t in txns})


# --------------------------------------------------------------------------- field reconciliation

def reconcile(candidates: list[tuple[str, dict | None]], compare=None, prefer: int = 0) -> dict:
    """Build one output field from several sources.

    value = first available candidate in priority order; evidence = all of them;
    confidence = source confidence, reduced when the sources disagree.
    """
    present = [(label, c) for label, c in candidates if c and c.get("value") not in (None, "")]
    if not present:
        return fld(None, 0.0, [], needs_review=True, note="not found in any document")
    label0, best = present[prefer] if prefer < len(present) else present[0]
    evidence = [e for _, c in present for e in c["evidence"]]
    conf = best.get("confidence", 0.9)
    statuses = []
    if compare and len(present) > 1:
        for label, c in present:
            if c is best:
                continue
            statuses.append((label, compare(str(c["value"]), str(best["value"]))[0]))
    if any(s == "FAIL" for _, s in statuses):
        conf *= 0.4
    elif any(s == "SOFT_MATCH" for _, s in statuses):
        conf *= 0.75
    elif statuses:
        conf = min(0.99, conf + 0.02 * len(statuses))
    elif len(present) == 1:
        conf *= 0.9  # single source, nothing to corroborate it
    needs_review = any(s != "PASS" for _, s in statuses) or conf < 0.7
    extra = {"source": label0}
    if statuses:
        extra["agreement"] = {label: s for label, s in statuses}
    if best.get("date_ambiguous"):
        extra["note"] = f"date read day-first from '{best.get('raw_value')}'"
    return fld(best["value"], conf, evidence, needs_review, **extra)


def _exact(a, b):
    import re
    return ("PASS", "") if re.sub(r"\D", "", a) == re.sub(r"\D", "", b) else ("FAIL", "")


def _same(a, b):
    return ("PASS", "") if a == b else ("FAIL", "")


def own_names(app, cnic, reg, acct) -> list[str]:
    names = [(x or {}).get("value") for x in (cnic.get("name"), app.get("applicant_name"), reg.get("proprietor"),
                                              app.get("business_name"), reg.get("business_name"))]
    names += [d.data["meta"].get("title") for d in acct["docs"]]
    return [n for n in names if isinstance(n, str) and len(n) > 3]


# --------------------------------------------------------------------------- main entry

def process_folder(folder: str, case_id: str | None = None, use_llm: bool = True) -> dict:
    t0 = time.perf_counter()
    case_id = case_id or f"case_{uuid.uuid4().hex[:12]}"
    ctx_extra_cnics: list = []
    docs = [read_document(p, n) for p, n in list_pack(folder)]
    for d in docs:
        classify(d)

    app, cnic, reg = {}, {}, {}
    utility, invoices, facility, statement_docs = [], [], [], []
    duplicates_of: dict[str, list[str]] = {}
    for d in docs:
        try:
            if d.detected_type == "application":
                got = dx.extract_application(d) if d.kind == "json" else dx.extract_application_text(d)
                got = {k: v for k, v in got.items() if v}
                if app:
                    duplicates_of.setdefault("application", []).append(d.name)
                for k, v in got.items():   # first document wins, later ones only fill gaps
                    app.setdefault(k, v)
                if not got.get("applicant_name") and not got.get("business_name"):
                    d.status = "PARTIAL"
                    d.notes.append("no applicant or business name found")
            elif d.detected_type == "cnic":
                got = {k: v for k, v in dx.extract_cnic(d).items() if v}
                if not got.get("cnic"):
                    d.status = "PARTIAL"
                    d.notes.append("CNIC number not readable by OCR" if got.get("name") or not cnic
                                   else "no CNIC number on this side (back side of card?)")
                if got.get("cnic") and cnic.get("cnic") and \
                        re.sub(r"\D", "", got["cnic"]["value"]) != re.sub(r"\D", "", cnic["cnic"]["value"]):
                    d.notes.append(f"a second, DIFFERENT CNIC number {got['cnic']['value']}")
                    ctx_extra_cnics.append(got["cnic"])
                for k, v in got.items():
                    if k not in cnic:
                        cnic[k] = v
            elif d.detected_type == "business_registration":
                got = {k: v for k, v in dx.extract_registration(d).items() if v}
                for k, v in got.items():
                    reg.setdefault(k, v)
            elif d.detected_type == "utility_bill":
                utility.append({k: v for k, v in dx.extract_utility(d).items() if v})
            elif d.detected_type == "invoice":
                inv = dx.extract_invoice(d)
                invoices.append(inv)
                if not inv["total"] or not inv["lines"]:
                    d.status = "PARTIAL"
                    d.notes.append("invoice total or line items not found; arithmetic not checked")
            elif d.detected_type == "facility_letter":
                facility.append(dx.extract_facility(d))
            elif d.detected_type == "bank_statement":
                if d.kind in ("csv", "text"):
                    parse_csv_statement(d)
                else:
                    parse_pdf_statement(d)
                statement_docs.append(d)
                if not d.data.get("txns"):
                    d.status = "FAILED"
                    d.notes.append("no transactions could be read")
        except Exception as e:  # one bad document must not sink the case
            d.status = "FAILED"
            d.notes.append(f"extraction error: {e.__class__.__name__}: {e}")
        if d.kind == "image" and d.pages and d.pages[0].ocr_confidence is not None:
            d.notes.append(f"local OCR, mean word confidence {d.pages[0].ocr_confidence:.2f}")
    app_date = (app.get("application_date") or {}).get("value")
    if app_date and not isinstance(app_date, date):
        app_date = None

    # Statements: merge per account, analyse the main account.
    accounts = merge_statements([d for d in statement_docs if d.data.get("txns")])
    main_acct = max(accounts, key=lambda k: len(accounts[k]["txns"])) if accounts else None
    ctx = {"docs": docs, "app": app, "cnic": cnic, "reg": reg, "utility": utility, "invoices": invoices,
           "facility": facility, "statement_docs": statement_docs, "application_date": app_date,
           "integrity_hits": [h for d in docs for h in checks_mod.scan_integrity(d)], "extra_cnics": ctx_extra_cnics,
           "duplicate_docs": duplicates_of, "accounts": accounts, "main_account": main_acct,
           "metrics": None, "coverage": None, "txns": [], "duplicates": [], "sign_fixed": [],
           "use_llm": use_llm}
    if main_acct:
        acct = accounts[main_acct]
        classify_txns(acct["txns"], own_names(app, cnic, reg, acct))
        ctx["expected_months"] = expected_months(app_date, acct["txns"])
        cov = coverage(acct, ctx["expected_months"])
        ctx.update(metrics=compute_metrics(acct, cov), coverage=cov, txns=acct["txns"],
                   duplicates=acct["duplicates"], sign_fixed=acct["sign_fixed"])
    else:
        ctx["expected_months"] = expected_months(app_date, [])

    check_list = checks_mod.run_all(ctx)
    checks = {c["name"]: c for c in check_list}
    flags, questions, requests, triage = findings.build(ctx, checks)
    llm_meta = triage.pop("_llm_meta", {})

    summary = assemble(case_id, ctx, check_list, flags, questions, requests, triage, accounts, main_acct)
    summary["transactions"] = [txn_row(t, a) for a, v in accounts.items() for t in v["txns"]]
    models = ["tesseract (local OCR)", "rules"]
    ext_calls = 0
    cost_usd = 0.0
    if llm_meta.get("used"):
        models.append(f"gemini ({llm_meta.get('model', 'gemini-2.5-flash')})")
        ext_calls = 1
        cost_usd = float(llm_meta.get("cost_usd") or 0.0)
    summary["run"] = {"latency_ms": int((time.perf_counter() - t0) * 1000), "cost_usd": cost_usd,
                      "models": models, "external_calls": ext_calls}
    return to_jsonable(summary)


def assemble(case_id, ctx, check_list, flags, questions, requests, triage, accounts, main_acct) -> dict:
    app, cnic, reg = ctx["app"], ctx["cnic"], ctx["reg"]
    m = ctx["metrics"]

    documents = []
    for d in ctx["docs"]:
        notes = list(d.notes)
        if d.detected_type == "bank_statement" and d.data:
            meta = d.data.get("meta", {})
            notes.append(f"{len(d.data.get('txns', []))} transactions; account {meta.get('account_no', '?')}; "
                         f"title '{meta.get('title', '?')}'"
                         + (f"; period {meta['period_from']} to {meta['period_to']}" if meta.get("period_from") else ""))
            notes += d.data.get("issues", [])
        ocr_pages = [p.number for p in d.pages if p.ocr]
        documents.append({
            "doc": d.name, "detected_type": d.detected_type, "status": d.status,
            "notes": "; ".join(notes) or None, "type_confidence": d.type_confidence,
            "pages": len(d.pages) or None, "ocr_pages": ocr_pages,
            "page_status": d.data.get("page_status") or None if d.detected_type == "bank_statement" else None,
        })

    applicant = {
        "name": reconcile([("cnic", cnic.get("name")), ("application", app.get("applicant_name")),
                           ("registration", reg.get("proprietor"))], compare_names),
        "cnic": reconcile([("cnic", cnic.get("cnic")), ("application", app.get("cnic")),
                           ("registration", reg.get("cnic"))], _exact),
        "cnic_expiry": reconcile([("cnic", cnic.get("expiry"))]),
        "date_of_birth": reconcile([("cnic", cnic.get("dob")), ("application", app.get("dob"))], _same),
        "father_name": reconcile([("cnic", cnic.get("father_name"))]),
    }
    exp_check = next((c for c in check_list if c["name"] == "cnic_valid_at_application"), None)
    if exp_check and exp_check["status"] == "FAIL":
        applicant["cnic_expiry"]["needs_review"] = True
        applicant["cnic_expiry"]["note"] = exp_check["detail"]

    business = {
        "name": reconcile([("registration", reg.get("business_name")), ("application", app.get("business_name"))]
                          + [("invoice", i.get("seller")) for i in ctx["invoices"]], compare_business),
        "address": reconcile([("application", app.get("address")), ("registration", reg.get("address"))]
                             + [("utility_bill", u.get("premises")) for u in ctx["utility"]], compare_addresses),
        "registration_no": reconcile([("registration", reg.get("registration_no"))]),
        "declared_avg_monthly_revenue_pkr": reconcile([("application", app.get("declared_revenue"))]),
        "type": reconcile([("application", app.get("business_type"))]),
        "years_in_operation": reconcile([("application", app.get("years_in_operation"))]),
    }
    financing_request = {k: (app.get(k) or {}).get("value") for k in ("product", "requested_amount", "tenor_months")}

    metrics = metrics_block(ctx, accounts, main_acct)
    def F(item):  # extracted item -> schema field (value, confidence, evidence)
        return reconcile([("document", item)])

    invoices = [{
        "doc": ((i.get("total") or i.get("seller") or {}).get("evidence") or [{}])[0].get("doc"),
        "no": F(i.get("invoice_no")), "date": F(i.get("date")), "seller": F(i.get("seller")),
        "bill_to": F(i.get("bill_to")), "seller_ntn": F(i.get("seller_ntn")),
        "total_pkr": F(i.get("total")), "adjustments_pkr": i.get("adjustments") or {},
        "lines_sum_pkr": i["lines_sum"], "expected_total_pkr": i.get("expected_total"),
        "lines_sum_ok": i["lines_sum_ok"],
        "lines": [{k: v for k, v in l.items()} for l in i["lines"]],
    } for i in ctx["invoices"]]
    existing = [{
        "lender": F(f.get("lender")), "borrower": F(f.get("borrower")), "facility": F(f.get("facility")),
        "limit_pkr": F(f.get("limit")), "pricing": F(f.get("pricing")), "annual_rate": f.get("annual_rate"),
        "sanction_date": F(f.get("sanction_date")), "expiry": F(f.get("expiry")),
        "conventional": f.get("conventional"),
    } for f in ctx["facility"]]

    return {
        "case_id": case_id,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "documents": documents,
        "applicant": applicant,
        "business": business,
        "financing_request": financing_request,
        "metrics": metrics,
        "invoices": invoices,
        "existing_financing": existing,
        "checks": [{k: v for k, v in c.items() if k != "data"} for c in check_list],
        "flags": flags,
        "open_questions": questions,
        "requested_documents": requests,
        "triage": triage,
    }


def metrics_block(ctx, accounts, main_acct) -> dict:
    m = ctx["metrics"]
    definition = ("Inflow = every credit on the statement EXCEPT: deposits of cheques later returned unpaid; transfers "
                  "from the applicant's own accounts; funds sent back to the same counterparty within 7 days at >=90% "
                  "of the amount (round trips); loan/finance disbursements; reversals/refunds. Averages and volatility "
                  "use only complete calendar months (fully inside a statement period, no unreadable pages, balance "
                  "reconciles). Net cash flow = (all credits - all debits) in those months / number of months. "
                  "Volatility = population std dev of monthly inflow / mean. Concentration = largest named payer's "
                  "share of inflow (walk-in/counter/cash deposits are kept in the total but cannot be a 'customer'). "
                  "Rows present in two overlapping statement files are counted once.")
    if not m:
        return {"months_covered": 0, "avg_monthly_inflow_pkr": None, "avg_monthly_net_cash_flow_pkr": None,
                "inflow_volatility_cv": None, "returned_items_count": 0, "top_customer": None,
                "top_customer_concentration": None, "inflow_definition": definition, "confidence": 0.0,
                "note": "no readable bank statement"}
    conf = 0.97
    if m["missing_months"] or m["partial_months"]:
        conf -= 0.12 * (len(m["missing_months"]) + len(m["partial_months"]))
    if ctx["sign_fixed"]:
        conf -= 0.03
    if any(t.ocr for t in ctx["txns"]):
        conf -= 0.1
    conf = max(0.2, round(conf, 2))
    returned_note = None
    if any("unreadable" in g["reason"] for g in ctx["coverage"]["gaps"]):
        returned_note = ("count covers readable pages only; returned items inside the unreadable window "
                         "cannot be counted")
    return {
        "statement_period": {"from": m["period_from"], "to": m["period_to"]},
        "accounts": [{"account_no": k, "transactions": len(v["txns"]),
                      "files": [d.name for d in v["docs"]], "analysed": k == main_acct} for k, v in accounts.items()],
        "months_covered": len(m["complete_months"]),
        "months_list": m["complete_months"],
        "partial_months": m["partial_months"],
        "missing_months": m["missing_months"],
        "expected_months": ctx["expected_months"],
        "avg_monthly_inflow_pkr": m["avg_monthly_inflow"],
        "inflow_definition": definition,
        "monthly_inflow_pkr": m["monthly_inflow"],
        "monthly_inflow_all_months_pkr": m["monthly_organic_all"],
        "monthly_gross_credits_pkr": m["monthly_gross_credits"],
        "monthly_debits_pkr": m["monthly_debits"],
        "avg_monthly_net_cash_flow_pkr": m["avg_monthly_net"],
        "inflow_volatility_cv": m["cv"],
        "returned_items_count": len(m["returned"]),
        "returned_items_note": returned_note,
        "returned_items": [{"date": t.date, "cheque_no": t.cheque_no, "amount_pkr": t.debit,
                            "counterparty": t.counterparty.title(), "evidence": [t.evidence()]} for t in m["returned"]],
        "top_customer": m["top_customer"],
        "top_customer_concentration": m["concentration"],
        "customer_shares": m["customer_shares"],
        "excluded_credits": [{"date": t.date, "amount_pkr": t.credit, "category": t.category,
                              "description": t.description, "reason": t.note, "evidence": [t.evidence()]}
                             for t in m["excluded"]],
        "opening_balance_pkr": m["opening_balance"],
        "closing_balance_pkr": m["closing_balance"],
        "min_balance_pkr": m["min_balance"],
        "confidence": conf,
    }


def txn_row(t, account) -> dict:
    return {"account": account, "date": t.date.isoformat(), "description": t.description, "debit": t.debit,
            "credit": t.credit, "balance": t.balance, "category": t.category, "counterparty": t.counterparty,
            "cheque_no": t.cheque_no, "note": t.note, "doc": t.doc, "page": t.page, "row": t.row}


def to_jsonable(o):
    if isinstance(o, dict):
        return {str(k): to_jsonable(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [to_jsonable(v) for v in o]
    if isinstance(o, (date, datetime)):
        return o.isoformat()
    if isinstance(o, float) and o.is_integer():
        return int(o)
    return o
