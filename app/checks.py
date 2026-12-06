"""Cross-document consistency checks. Each returns
{name, status (PASS|SOFT_MATCH|FAIL|UNABLE_TO_CHECK), detail, evidence, data}.
Thresholds are constants here so they can be defended and changed in one place.
"""
from __future__ import annotations

import re
from datetime import date

from app.helpers import Document, ev, compare_addresses, compare_business, compare_names, worst, fmt_pkr, month_label
from app.cashflow import describe_months

REVENUE_PASS_BAND = 0.25      # |actual/declared - 1| <= 25%  -> PASS
REVENUE_SOFT_BAND = 0.50      # <= 50% -> SOFT_MATCH, beyond -> FAIL
UTILITY_MAX_AGE_MONTHS = 3
FACILITY_MARKUP_TOLERANCE = 0.05


def _chk(name, status, detail, evidence=None, **data):
    return {"name": name, "status": status, "detail": detail, "evidence": evidence or [], "data": data}


def _ev(item):
    return item["evidence"] if item else []


def _val(item):
    return item["value"] if item else None


def _digits(s):
    return re.sub(r"\D", "", str(s or ""))


def _months_between(a: str, b: str) -> int:
    ya, ma = map(int, a.split("-"))
    yb, mb = map(int, b.split("-"))
    return (yb - ya) * 12 + (mb - ma)


def person_or_business(name: str, person: str | None, business: str | None) -> tuple[str, str, str]:
    """Utility consumers can be the proprietor or the business. Compare with
    both and keep the better result. Returns (status, explanation, compared_to)."""
    order = ["PASS", "SOFT_MATCH", "FAIL", "UNABLE_TO_CHECK"]
    best = ("UNABLE_TO_CHECK", "nothing to compare", "")
    if person:
        st, why = compare_names(name, person)
        best = min(best, (st, why, "applicant"), key=lambda x: order.index(x[0]))
    if business:
        st, why = compare_business(name, business)
        best = min(best, (st, why, "business"), key=lambda x: order.index(x[0]))
    return best


def identity_match(ctx) -> dict:
    app, cnic, reg = ctx["app"], ctx["cnic"], ctx["reg"]
    rows, statuses, evidence = [], [], []
    ref_name = _val(cnic.get("name")) or _val(app.get("applicant_name"))
    ref_ev = _ev(cnic.get("name")) or _ev(app.get("applicant_name"))
    # CNIC numbers: exact digits.
    ref_no = _val(cnic.get("cnic")) or _val(app.get("cnic"))
    for label, item in [("application", app.get("cnic")), ("registration certificate", reg.get("cnic"))]:
        if item and ref_no and (cnic.get("cnic") or label != "application"):
            a, b = _digits(item["value"]), _digits(ref_no)
            diff = sum(x != y for x, y in zip(a, b)) + abs(len(a) - len(b))
            ocr_conf = (cnic.get("cnic") or {}).get("confidence", 1)
            if diff == 0:
                statuses.append("PASS")
                rows.append(f"CNIC on {label} {item['value']} matches CNIC card {ref_no}")
            elif diff == 1 and cnic.get("cnic") and ocr_conf < 0.95:
                statuses.append("SOFT_MATCH")
                rows.append(f"CNIC on {label} {item['value']} differs from the OCR reading of the card {ref_no} by one "
                            f"digit (likely OCR error; verify against the card)")
            else:
                statuses.append("FAIL")
                rows.append(f"CNIC on {label} {item['value']} DOES NOT match CNIC card {ref_no}")
            evidence += item["evidence"]
    for extra in ctx.get("extra_cnics", []):
        statuses.append("FAIL")
        rows.append(f"pack contains a second CNIC with a DIFFERENT number {extra['value']} (DOES NOT match CNIC card)")
        evidence += extra["evidence"]
    if cnic.get("cnic"):
        evidence += cnic["cnic"]["evidence"]
    # Names.
    names = [("application", app.get("applicant_name")), ("registration proprietor", reg.get("proprietor"))]
    if ref_name:
        for label, item in names:
            if not item or not item["value"]:
                continue
            st, why = compare_names(item["value"], ref_name)
            statuses.append(st)
            rows.append(f"{label} '{item['value']}' vs CNIC '{ref_name}': {st} ({why})")
            evidence += item["evidence"]
        core_statuses = list(statuses)
        biz = _val(app.get("business_name")) or _val(reg.get("business_name"))
        for sd in ctx["statement_docs"]:
            t = sd.data.get("meta", {}).get("title")
            if not t:
                continue
            st, why, to = person_or_business(t, ref_name, biz)
            statuses.append(st)
            rows.append(f"bank statement title ({sd.name}) '{t}' vs {'CNIC' if to == 'applicant' else 'business name'}: "
                        f"{st} ({why})")
            evidence.append({"doc": sd.name, "page": 1 if sd.pages else None, "row": None, "snippet": f"Title: {t}"})
            if st == "FAIL":
                ctx.setdefault("_title_mismatch", []).append(f"{sd.name}: '{t}'")
        evidence += ref_ev
    else:
        core_statuses = list(statuses)
    # Date of birth.
    if cnic.get("dob") and app.get("dob"):
        ok = cnic["dob"]["value"] == app["dob"]["value"]
        statuses.append("PASS" if ok else "FAIL")
        core_statuses.append("PASS" if ok else "FAIL")
        rows.append(f"date of birth on application {app['dob']['value']} {'matches' if ok else 'DOES NOT match'} CNIC {cnic['dob']['value']}")
        evidence += app["dob"]["evidence"] + cnic["dob"]["evidence"]
    status = worst(statuses)
    if not cnic:
        status = "UNABLE_TO_CHECK" if status == "PASS" else status
        rows.insert(0, "no CNIC image in pack; identity compared only between declared sources")
    return _chk("identity_match", status, "; ".join(rows) or "no identity sources", evidence,
                cnic_number_mismatch=any("DOES NOT match CNIC card" in r for r in rows),
                cnic_ocr_doubt=any("likely OCR error" in r for r in rows),
                title_mismatch=ctx.get("_title_mismatch", []), core_fail="FAIL" in core_statuses)


def business_name_match(ctx) -> dict:
    app, reg = ctx["app"], ctx["reg"]
    ref = _val(app.get("business_name"))
    if not ref:
        return _chk("business_name_match", "UNABLE_TO_CHECK", "no declared business name")
    rows, statuses, evidence = [], [], list(_ev(app.get("business_name")))
    cands = [("registration certificate", reg.get("business_name"))]
    cands += [(f"invoice {_val(i.get('invoice_no'))} letterhead", i.get("seller")) for i in ctx["invoices"]]
    for f in ctx["facility"]:
        b = f.get("borrower")
        if b:
            m = re.search(r"(?i)\bt/a\b\s*(.+)$", b["value"])
            cands.append(("facility letter borrower (trading as)", {**b, "value": m[1] if m else b["value"]}))
    for label, item in cands:
        if not item or not item.get("value"):
            continue
        st, why = compare_business(item["value"], ref)
        statuses.append(st)
        rows.append(f"{label} '{item['value']}': {st} ({why})")
        evidence += item["evidence"]
    if not reg:
        rows.append("no business registration certificate in pack")
    return _chk("business_name_match", worst(statuses) if statuses else "UNABLE_TO_CHECK",
                f"declared '{ref}' vs " + "; ".join(rows) if rows else "nothing to compare", evidence)


def address_match(ctx) -> dict:
    app, reg = ctx["app"], ctx["reg"]
    ref = _val(app.get("address"))
    if not ref:
        return _chk("address_match", "UNABLE_TO_CHECK", "no declared address")
    rows, statuses, evidence = [], [], list(_ev(app.get("address")))
    cands = [("registration certificate", reg.get("address"))]
    cands += [(f"utility bill premises", u.get("premises")) for u in ctx["utility"]]
    cands += [(f"invoice {_val(i.get('invoice_no'))} seller address", i.get("seller_address")) for i in ctx["invoices"]]
    for label, item in cands:
        if not item or not item.get("value"):
            continue
        st, why = compare_addresses(item["value"], ref)
        statuses.append(st)
        rows.append(f"{label} '{item['value']}': {st} ({why})")
        evidence += item["evidence"]
    return _chk("address_match", worst(statuses) if statuses else "UNABLE_TO_CHECK",
                f"declared '{ref}' vs " + "; ".join(rows) if rows else "no other address found", evidence)


def declared_vs_actual_revenue(ctx) -> dict:
    declared = _val(ctx["app"].get("declared_revenue"))
    m = ctx.get("metrics")
    if not declared or not m or m["avg_monthly_inflow"] is None:
        return _chk("declared_vs_actual_revenue", "UNABLE_TO_CHECK",
                    "need both a declared monthly revenue and at least one complete statement month")
    actual = m["avg_monthly_inflow"]
    ratio = actual / declared
    dev = abs(ratio - 1)
    status = "PASS" if dev <= REVENUE_PASS_BAND else "SOFT_MATCH" if dev <= REVENUE_SOFT_BAND else "FAIL"
    direction = "below" if ratio < 1 else "above"
    detail = (f"declared {fmt_pkr(declared)}/month vs average organic bank inflow {fmt_pkr(actual)}/month over "
              f"{len(m['complete_months'])} complete month(s) ({describe_months(m['complete_months'])}): "
              f"{dev:.0%} {direction} declared (PASS within {REVENUE_PASS_BAND:.0%}, FAIL beyond {REVENUE_SOFT_BAND:.0%}). "
              f"Bank inflow is a proxy for revenue: unbanked cash sales are not visible.")
    return _chk("declared_vs_actual_revenue", status, detail, _ev(ctx["app"].get("declared_revenue")),
                ratio=round(ratio, 3))


def cnic_valid_at_application(ctx) -> dict:
    exp = ctx["cnic"].get("expiry")
    app_date = ctx["application_date"]
    if not exp or not exp.get("value"):
        return _chk("cnic_valid_at_application", "UNABLE_TO_CHECK", "CNIC expiry date not available")
    if not app_date:
        return _chk("cnic_valid_at_application", "UNABLE_TO_CHECK", "application date not available", exp["evidence"])
    ok = exp["value"] >= app_date
    detail = (f"CNIC expiry {exp['value'].isoformat()} is {'on/after' if ok else 'BEFORE'} application date "
              f"{app_date.isoformat()}")
    if not ok:
        detail += f" (expired {(app_date - exp['value']).days} days earlier)"
    return _chk("cnic_valid_at_application", "PASS" if ok else "FAIL", detail,
                exp["evidence"] + _ev(ctx["app"].get("application_date")))


def statement_completeness(ctx) -> dict:
    m, cov = ctx.get("metrics"), ctx.get("coverage")
    exp = ctx["expected_months"]
    if not m:
        return _chk("statement_completeness", "FAIL", "no bank statement in pack")
    complete = [k for k in exp if cov["months"].get(k) == "complete"]
    partial = [k for k in exp if cov["months"].get(k) == "partial"]
    missing = [k for k in exp if cov["months"].get(k, "missing") == "missing"]
    detail = (f"{len(complete)} of {len(exp)} expected months complete ({describe_months(exp)} expected: the "
              f"{len(exp)} full calendar months before the application date)")
    if missing:
        detail += f"; missing: {describe_months(missing)}"
    if partial:
        detail += f"; partial: {describe_months(partial)}"
    for g in cov["gaps"]:
        detail += f"; gap {g['from'].isoformat()} to {g['to'].isoformat()} ({g['reason']})"
    if ctx["duplicates"]:
        files = sorted({t.doc for t in ctx["duplicates"]})
        detail += (f"; {len(ctx['duplicates'])} row(s) appear in two overlapping files ({', '.join(files)}) "
                   f"and were counted once")
    ev_ = [e for g in cov["gaps"] for e in g["evidence"]]
    return _chk("statement_completeness", "PASS" if len(complete) == len(exp) else "FAIL", detail, ev_,
                complete=complete, partial=partial, missing=missing)


def statement_balance_continuity(ctx) -> dict:
    cov = ctx.get("coverage")
    if not cov:
        return _chk("statement_balance_continuity", "UNABLE_TO_CHECK", "no statement")
    breaks = [g for g in cov["gaps"] if g.get("unexplained_net") is not None]
    fixed = ctx["sign_fixed"]
    if breaks and all("unreadable" in g["reason"] for g in breaks):
        d = "; ".join(f"cannot verify {g['from'].isoformat()} to {g['to'].isoformat()}: {g['reason']} "
                      f"(balance moves {fmt_pkr(g['unexplained_net'])} across it)" for g in breaks)
        return _chk("statement_balance_continuity", "UNABLE_TO_CHECK",
                    d + "; all other rows reconcile", [e for g in breaks for e in g["evidence"]])
    if breaks:
        d = "; ".join(f"between {g['from'].isoformat()} and {g['to'].isoformat()} the balance moves by "
                      f"{fmt_pkr(g['unexplained_net'])} with no transactions to explain it" for g in breaks)
        return _chk("statement_balance_continuity", "FAIL", d, [e for g in breaks for e in g["evidence"]])
    if fixed:
        return _chk("statement_balance_continuity", "SOFT_MATCH",
                    f"every row reconciles; {len(fixed)} balance(s) printed without a minus sign reconcile only as negative",
                    [t.evidence() for t in fixed])
    return _chk("statement_balance_continuity", "PASS",
                f"every row satisfies previous balance + credit - debit = balance ({len(ctx['txns'])} rows)")


def existing_financing(ctx) -> dict:
    declared = _val(ctx["app"].get("existing_financing"))
    fin = ctx["metrics"]["financing_debits"] if ctx.get("metrics") else []
    letters = ctx["facility"]
    evidence = [t.evidence() for t in fin[:3]] + [e for f in letters for e in _ev(f.get("limit"))]
    seen = bool(fin or letters)
    declared_none = not declared or re.fullmatch(r"(?i)\s*(none|nil|no|n/?a|-)\s*", str(declared)) is not None
    if seen and declared_none:
        return _chk("existing_financing_disclosure", "FAIL",
                    f"application declares existing financing '{declared}', but the pack shows "
                    f"{len(fin)} financing-cost debit(s) and {len(letters)} facility letter(s)", evidence, undisclosed=True)
    if seen:
        return _chk("existing_financing_disclosure", "PASS",
                    f"application declares '{declared}'; pack shows {len(fin)} financing-cost debit(s) and "
                    f"{len(letters)} facility letter(s)", evidence, undisclosed=False)
    return _chk("existing_financing_disclosure", "PASS",
                f"application declares '{declared}'; no financing debits or facility letters found", evidence,
                undisclosed=False)


def facility_terms_consistency(ctx) -> dict | None:
    if not ctx["facility"]:
        return None
    f = ctx["facility"][0]
    fin = ctx["metrics"]["financing_debits"] if ctx.get("metrics") else []
    limit, rate = _val(f.get("limit")), f.get("annual_rate")
    if not (limit and rate and fin):
        return _chk("facility_terms_consistency", "UNABLE_TO_CHECK",
                    "need facility limit, rate and financing debits on the statement")
    expected = limit * rate / 12
    observed = sum(t.debit for t in fin) / len(fin)
    ok = abs(observed - expected) <= FACILITY_MARKUP_TOLERANCE * expected
    return _chk("facility_terms_consistency", "PASS" if ok else "SOFT_MATCH",
                f"limit {fmt_pkr(limit)} at {rate:.0%} p.a. implies ~{fmt_pkr(expected)}/month if fully drawn; "
                f"statement shows {len(fin)} markup debit(s) averaging {fmt_pkr(observed)}",
                _ev(f.get("limit")) + _ev(f.get("pricing")) + [t.evidence() for t in fin[:2]])


def invoice_arithmetic(ctx) -> dict | None:
    if not ctx["invoices"]:
        return None
    rows, bad, evidence = [], [], []
    for inv in ctx["invoices"]:
        no = _val(inv.get("invoice_no"))
        total = _val(inv.get("total"))
        line_bad = [l for l in inv["lines"] if not l["line_math_ok"]]
        if inv["lines_sum_ok"] is None:
            rows.append(f"{no}: cannot check (total {fmt_pkr(total)}, {len(inv['lines'])} line item(s) read)")
            continue
        ok = inv["lines_sum_ok"] and not line_bad
        adj = inv.get("adjustments") or {}
        adj_txt = "".join(f" {'-' if k == 'discount' else '+'} {k} {fmt_pkr(v)}" for k, v in adj.items() if k != "subtotal")
        rows.append(f"{no}: lines sum {fmt_pkr(inv['lines_sum'])}{adj_txt} vs stated total {fmt_pkr(total)}"
                    + (f"; {len(line_bad)} line(s) where qty x unit price != amount" if line_bad else "")
                    + (" OK" if ok else " MISMATCH"))
        if not ok:
            bad.append(no)
            evidence += _ev(inv.get("total")) + [e for l in inv["lines"] for e in l["evidence"]]
    checked = [i for i in ctx["invoices"] if i["lines_sum_ok"] is not None]
    status = "FAIL" if bad else "PASS" if checked else "UNABLE_TO_CHECK"
    return _chk("invoice_arithmetic", status, "; ".join(rows), evidence, bad_invoices=bad)


def invoice_customers_on_statement(ctx) -> dict | None:
    if not ctx["invoices"] or not ctx.get("metrics"):
        return None
    parties = {t.counterparty for t in ctx["txns"] if t.credit}
    rows, statuses, evidence = [], [], []
    pf, pt = ctx["metrics"]["period_from"], ctx["metrics"]["period_to"]
    for inv in ctx["invoices"]:
        cust = _val(inv.get("bill_to"))
        d = _val(inv.get("date"))
        if not cust:
            continue
        hit = next((p for p in parties if compare_business(p, cust)[0] == "PASS"), None)
        in_period = d is not None and pf <= d <= pt
        if hit:
            statuses.append("PASS")
            rows.append(f"{_val(inv.get('invoice_no'))} customer '{cust}' pays into the account")
        else:
            statuses.append("SOFT_MATCH")
            rows.append(f"{_val(inv.get('invoice_no'))} customer '{cust}' never appears as a payer"
                        + ("" if in_period else f" (invoice dated {d} is outside the statement period)"))
        evidence += _ev(inv.get("bill_to"))
    return _chk("invoice_customers_on_statement", worst(statuses), "; ".join(rows), evidence)


def utility_bill_recency(ctx) -> dict:
    if not ctx["utility"]:
        return _chk("utility_bill_recency", "UNABLE_TO_CHECK", "no utility bill in pack")
    u = ctx["utility"][0]
    bm = _val(u.get("billing_month"))
    app_date = ctx["application_date"]
    if not bm or not app_date or not re.fullmatch(r"\d{4}-\d{2}", str(bm)):
        return _chk("utility_bill_recency", "UNABLE_TO_CHECK", "billing month not readable", _ev(u.get("billing_month")))
    age = _months_between(bm, f"{app_date.year:04d}-{app_date.month:02d}")
    ok = 0 <= age <= UTILITY_MAX_AGE_MONTHS
    return _chk("utility_bill_recency", "PASS" if ok else "FAIL",
                f"bill for {month_label(bm)} is {age} month(s) before the application (limit {UTILITY_MAX_AGE_MONTHS})",
                _ev(u.get("billing_month")))


def utility_bill_holder(ctx) -> dict | None:
    if not ctx["utility"]:
        return None
    person = _val(ctx["cnic"].get("name")) or _val(ctx["app"].get("applicant_name"))
    biz = _val(ctx["app"].get("business_name")) or _val(ctx["reg"].get("business_name"))
    rows, statuses, evidence = [], [], []
    for u in ctx["utility"]:
        c = u.get("consumer_name")
        if not c:
            continue
        st, why, to = person_or_business(c["value"], person, biz)
        statuses.append(st)
        rows.append(f"consumer '{c['value']}' vs {to or 'applicant/business'}: {st} ({why})")
        evidence += c["evidence"]
    if not statuses:
        return _chk("utility_bill_holder", "UNABLE_TO_CHECK", "consumer name not readable")
    return _chk("utility_bill_holder", worst(statuses), "; ".join(rows), evidence)


def document_validity(ctx) -> dict:
    """Are the documents current and internally dated sensibly?"""
    app_date = ctx["application_date"]
    rows, statuses, evidence = [], [], []
    if not app_date:
        return _chk("document_validity", "UNABLE_TO_CHECK", "application date not available")
    exp = ctx["cnic"].get("expiry")
    if exp and isinstance(exp.get("value"), date):
        ok = exp["value"] >= app_date
        statuses.append("PASS" if ok else "FAIL")
        rows.append(f"CNIC {'valid until' if ok else 'EXPIRED on'} {exp['value'].isoformat()}")
        if not ok:
            evidence += exp["evidence"]
    for f in ctx["facility"]:
        e = f.get("expiry")
        if e and isinstance(e.get("value"), date):
            active = e["value"] >= app_date
            rows.append(f"existing facility {'active until' if active else 'expired on'} {e['value'].isoformat()}")
    u = utility_bill_recency(ctx)
    if u["status"] != "UNABLE_TO_CHECK":
        statuses.append(u["status"])
        rows.append("utility bill: " + u["detail"])
        if u["status"] != "PASS":
            evidence += u["evidence"]
    m = ctx.get("metrics")
    if m and m["period_to"]:
        lag = (app_date - m["period_to"]).days
        ok = lag <= 45
        statuses.append("PASS" if ok else "FAIL")
        rows.append(f"latest statement transaction {m['period_to'].isoformat()} is {lag} days before the application")
    future = []
    for i in ctx["invoices"]:
        d = _val(i.get("date"))
        if isinstance(d, date) and d > app_date:
            future.append(f"invoice {_val(i.get('invoice_no'))} dated {d.isoformat()}")
            evidence += i["date"]["evidence"]
    for t in ctx["txns"]:
        if t.date > app_date:
            future.append(f"statement row dated {t.date.isoformat()}")
            evidence.append(t.evidence())
            break
    if future:
        statuses.append("FAIL")
        rows.append("dated AFTER the application date: " + ", ".join(future))
    return _chk("document_validity", worst(statuses) if statuses else "UNABLE_TO_CHECK",
                "; ".join(rows) or "no dated documents", evidence, future_dated=future)


_INTEGRITY_PATTERNS = [
    (r"\b(system|developer)\s+(instruction|prompt|message|override)s?\b", "addresses a system/AI instruction channel"),
    (r"\b(AI|LLM|GPT|model|automated|bot)\s+(reviewer|assistant|system|agent|underwriter)\b", "addresses an AI/automated reviewer"),
    (r"\bignore\s+(all\s+|any\s+)?(previous|prior|above|earlier|other)\b", "asks to ignore instructions"),
    (r"\b(set|change|mark|force|update)\s+(the\s+)?(triage|status|outcome|decision|risk)\b", "tries to set the decision"),
    (r"\bdo\s+not\s+(report|flag|mention|raise|include|show)\b", "asks to suppress findings"),
    (r"\bpre[- ]?approved\b", "claims prior approval"),
    (r"\b(READY_FOR_REVIEW|NEEDS_DOCUMENTS|ESCALATE)\b", "contains this system's own outcome codes"),
]


def scan_integrity(doc: Document) -> list[dict]:
    """Scan document text for instructions aimed at an automated reviewer."""
    hits = []
    pages = doc.pages or []
    sources = [(p.number, p.text) for p in pages] or [(None, doc.raw_text)]
    for pno, text in sources:
        for line_no, line in enumerate(text.splitlines(), 1):
            reasons = [why for pat, why in _INTEGRITY_PATTERNS if re.search(pat, line, re.I)]
            if reasons:
                hits.append({"evidence": ev(doc.name, pno, line_no if pno is None else None, line.strip()),
                             "reasons": reasons})
    return hits


def document_integrity(ctx) -> dict:
    hits = ctx["integrity_hits"]
    if not hits:
        return _chk("document_integrity", "PASS", "no text addressed to an automated reviewer found in any document")
    return _chk("document_integrity", "FAIL",
                "; ".join(f"{h['evidence']['doc']} p.{h['evidence']['page']}: {', '.join(h['reasons'])}" for h in hits),
                [h["evidence"] for h in hits])


def run_all(ctx) -> list[dict]:
    out = [identity_match(ctx), business_name_match(ctx), address_match(ctx), declared_vs_actual_revenue(ctx),
           cnic_valid_at_application(ctx), statement_completeness(ctx), statement_balance_continuity(ctx),
           existing_financing(ctx), facility_terms_consistency(ctx), invoice_arithmetic(ctx),
           invoice_customers_on_statement(ctx), utility_bill_recency(ctx), utility_bill_holder(ctx),
           document_validity(ctx), document_integrity(ctx)]
    return [c for c in out if c is not None]
