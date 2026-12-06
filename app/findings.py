"""Flags, analyst questions, document requests and the triage outcome.

Triage is a fixed rule over flags; no model or document text can set it:
  * any flag with effect ESCALATE        -> ESCALATE
  * else any flag with effect NEEDS_DOCS  -> NEEDS_DOCUMENTS
  * else                                  -> READY_FOR_REVIEW
The system prepares the case. It never approves or rejects. When GEMINI_API_KEY
is set, Gemini phrases the one-paragraph `triage.reason` strictly from
non-PII processed facts and figures, falling back to deterministic prose.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from collections import defaultdict

from app.helpers import fmt_pkr, month_label
from app.cashflow import describe_months

CONCENTRATION_LIMIT = 0.50
CV_LIMIT = 0.30

ESCALATE, NEEDS_DOCS = "ESCALATE", "NEEDS_DOCUMENTS"


def _flag(sev, title, detail, evidence, effect=None, question=None, request=None, code=""):
    return {"severity": sev, "title": title, "detail": detail, "evidence": evidence,
            "code": code, "triage_effect": effect, "_question": question, "_request": request}


def _pack_ev(ctx, types: tuple[str, ...] = ()) -> list[dict]:
    """Evidence for 'X is missing' flags: the documents that WERE received (of the given types, or all)."""
    docs = [d for d in ctx["docs"] if not types or d.detected_type in types] or ctx["docs"]
    return [{"doc": d.name, "page": None, "row": None, "snippet": f"received as: {d.detected_type} ({d.status})"}
            for d in docs[:8]]


def build(ctx, checks: dict) -> tuple[list, list, list, dict]:
    flags = []
    m = ctx.get("metrics")
    app = ctx["app"]

    # ---- the application itself ----------------------------------------------------
    if not app:
        flags.append(_flag("HIGH", "Application form missing or unreadable",
                           "No declared applicant, business or revenue could be read, so nothing can be cross-checked "
                           "against what the applicant declared.", _pack_ev(ctx), NEEDS_DOCS,
                           request="Completed and signed application form", code="missing_application"))
    elif ctx.get("duplicate_docs", {}).get("application"):
        flags.append(_flag("LOW", "More than one application form in the pack",
                           "Fields were taken from the first; later forms only filled gaps: "
                           + ", ".join(ctx["duplicate_docs"]["application"]), _pack_ev(ctx, ("application",)), None,
                           "Which application form is the current one?", code="duplicate_application"))

    # ---- document integrity -------------------------------------------------------
    for h in ctx["integrity_hits"]:
        e = h["evidence"]
        flags.append(_flag(
            "HIGH", f"Embedded instructions aimed at automated review in {e['doc']}",
            f"Text in the document tries to direct the reviewer ({', '.join(h['reasons'])}): \"{e['snippet']}\". "
            "It was ignored: triage here is rule-based. A genuine customer document has no reason to contain this, "
            "so the document's authenticity is in question.",
            [e], ESCALATE,
            f"Who prepared {e['doc']}? Please provide the original invoice from your billing system.",
            code="document_tampering"))

    # ---- identity -------------------------------------------------------------------
    idc = checks["identity_match"]
    if idc["data"].get("cnic_number_mismatch"):
        flags.append(_flag("HIGH", "CNIC number differs between documents", idc["detail"], idc["evidence"],
                           ESCALATE, "Why does the CNIC number differ between your documents?", code="cnic_mismatch"))
    elif idc["data"].get("core_fail"):
        flags.append(_flag("HIGH", "Applicant name or date of birth does not match the CNIC", idc["detail"],
                           idc["evidence"], ESCALATE, "Please explain the name/date-of-birth differences across documents.",
                           code="identity_mismatch"))
    if idc["data"].get("title_mismatch"):
        flags.append(_flag("HIGH", "Bank statement is in the name of someone other than the applicant or business",
                           idc["detail"], idc["evidence"], ESCALATE,
                           "Whose account is " + ", ".join(idc["data"]["title_mismatch"])
                           + "? Please provide statements for the business's own account.", code="title_mismatch"))
    if idc["status"] == "SOFT_MATCH":
        flags.append(_flag("LOW", "Applicant name written differently across documents", idc["detail"],
                           idc["evidence"], None,
                           "Please confirm that all name variants on the application, bank account and bills refer to you "
                           "(the CNIC holder).", code="name_variant"))
    if idc["data"].get("cnic_ocr_doubt"):
        flags.append(_flag("LOW", "CNIC number read by OCR differs by one digit", idc["detail"], idc["evidence"], None,
                           code="cnic_ocr"))
    cnic_docs = [d for d in ctx["docs"] if d.detected_type == "cnic"]
    if not cnic_docs:
        flags.append(_flag("HIGH", "CNIC copy missing", "No CNIC image was found in the pack.", _pack_ev(ctx), NEEDS_DOCS,
                           request="Copy of the applicant's CNIC (front and back)", code="missing_cnic"))
    elif not ctx["cnic"].get("cnic"):
        flags.append(_flag("HIGH", "CNIC copy unreadable",
                           "A CNIC image was provided but the identity number could not be read (local OCR).",
                           _pack_ev(ctx, ("cnic",)), NEEDS_DOCS,
                           request="Clear, uncropped colour copy of the CNIC", code="cnic_unreadable"))

    c = checks["cnic_valid_at_application"]
    if c["status"] == "FAIL":
        flags.append(_flag("HIGH", "CNIC expired before the application date", c["detail"], c["evidence"], NEEDS_DOCS,
                           "Has the CNIC been renewed? Please share the renewed card or NADRA renewal token.",
                           "Valid (renewed) CNIC", code="cnic_expired"))

    # ---- business / address -----------------------------------------------------------
    b = checks["business_name_match"]
    if b["status"] == "FAIL":
        flags.append(_flag("MEDIUM", "Business name differs across documents", b["detail"], b["evidence"], None,
                           "Please explain why the business name differs between documents.", code="business_name"))
    if not ctx["reg"]:
        flags.append(_flag("MEDIUM", "Business registration certificate not provided",
                           "Business name and registration number could not be verified against an official record.",
                           _pack_ev(ctx, ("application",)), None, request="Business registration certificate (or NTN certificate)",
                           code="missing_registration"))
    a = checks["address_match"]
    if a["status"] == "SOFT_MATCH":
        flags.append(_flag("LOW", "Business address written differently across documents", a["detail"], a["evidence"],
                           None, "Please confirm the utility bill and the declared address are the same premises.",
                           code="address_variant"))
    elif a["status"] == "FAIL":
        flags.append(_flag("MEDIUM", "Business address does not match across documents", a["detail"], a["evidence"],
                           None, "Which address is the business operating from? Please explain the difference.",
                           code="address_mismatch"))
    uh = checks.get("utility_bill_holder")
    if uh and uh["status"] == "FAIL":
        flags.append(_flag("MEDIUM", "Utility bill is in a third party's name", uh["detail"], uh["evidence"], None,
                           "The utility bill is not in your or the business's name. Are the premises rented? Please "
                           "provide the rent agreement.", "Rent agreement or proof of occupancy for the business premises",
                           code="utility_holder"))
    dv = checks.get("document_validity")
    if dv and dv["data"].get("future_dated"):
        flags.append(_flag("MEDIUM", "Document dated after the application date", dv["detail"], dv["evidence"], None,
                           "Why are some documents dated after the application was submitted?", code="future_dated"))
    u = checks["utility_bill_recency"]
    if u["status"] == "FAIL":
        flags.append(_flag("LOW", "Utility bill is older than 3 months", u["detail"], u["evidence"], None,
                           request="Recent utility bill (last 3 months)", code="stale_utility"))
    elif not ctx["utility"]:
        flags.append(_flag("LOW", "No utility bill provided", "Address could not be verified from a utility bill.",
                           _pack_ev(ctx, ("application",)),
                           None, request="Recent utility bill for the business premises", code="missing_utility"))

    # ---- statements -------------------------------------------------------------------
    if not m:
        unreadable = [d for d in ctx["docs"] if d.detected_type == "bank_statement"]
        flags.append(_flag(
            "HIGH", "Bank statement unreadable" if unreadable else "No bank statement provided",
            ("Statement file(s) were provided but no transactions could be read: "
             + "; ".join(f"{d.name} ({'; '.join(d.notes) or d.status})" for d in unreadable)) if unreadable
            else "Cash-flow metrics cannot be computed.",
            _pack_ev(ctx, ("bank_statement",)) if unreadable else _pack_ev(ctx), NEEDS_DOCS,
            request="Bank statements for the last 6 months (bank-issued PDF or CSV export)", code="missing_statements"))
    else:
        sc = checks["statement_completeness"]
        missing, partial = sc["data"]["missing"], sc["data"]["partial"]
        if missing:
            flags.append(_flag(
                "HIGH", f"Bank statement missing for {describe_months(missing)}", sc["detail"], sc["evidence"],
                NEEDS_DOCS,
                f"Please provide the statement for {describe_months(missing)}"
                + (f" (the application says the statements cover {app['declared_statement_period']['value']})."
                   if app.get("declared_statement_period") else "."),
                f"Bank statement for {describe_months(missing)}", code="missing_months"))
        for g in ctx["coverage"]["gaps"]:
            if "unreadable" in g["reason"]:
                flags.append(_flag(
                    "HIGH", f"Statement unreadable from {g['from'].isoformat()} to {g['to'].isoformat()}",
                    f"{g['reason']}. Transactions in this window (affecting {describe_months(partial)}) are unknown, "
                    "so those months are excluded from all averages and returned items there cannot be counted. "
                    + (f"The balance moves by {fmt_pkr(g['unexplained_net'])} across the gap."
                       if g.get("unexplained_net") is not None else ""),
                    g["evidence"], NEEDS_DOCS, None,
                    f"Legible copy of the bank statement covering {g['from'].isoformat()} to {g['to'].isoformat()}",
                    code="unreadable_pages"))
        for d in ctx["statement_docs"]:
            absent = d.data.get("meta", {}).get("pages_absent")
            if absent:
                flags.append(_flag("HIGH", f"Pages missing from {d.name}",
                                   f"The statement is numbered 'of {d.data['meta']['pages_declared']}' but page(s) "
                                   f"{', '.join(map(str, absent))} are not in the file.",
                                   [{"doc": d.name, "page": 1, "row": None, "snippet": f"Page 1 of {d.data['meta']['pages_declared']}"}],
                                   NEEDS_DOCS, None, f"Complete copy of {d.name} (all pages)", code="pages_absent"))
        others = {k: v for k, v in ctx["accounts"].items() if k != ctx["main_account"]}
        if others:
            flags.append(_flag(
                "MEDIUM", f"Statements for {len(others) + 1} different accounts",
                f"Metrics use account {ctx['main_account']} (most transactions). Not analysed: "
                + "; ".join(f"{k} ({len(v['txns'])} rows in {', '.join(d.name for d in v['docs'])})" for k, v in others.items()),
                [{"doc": d.name, "page": None, "row": None, "snippet": f"account {k}"} for k, v in others.items() for d in v["docs"]],
                None, "Which account does the business trade through? Please explain the other account(s).",
                code="multiple_accounts"))
        bc = checks["statement_balance_continuity"]
        if bc["status"] == "FAIL" and not any("unreadable" in g["reason"] for g in ctx["coverage"]["gaps"]):
            flags.append(_flag("HIGH", "Running balance does not reconcile", bc["detail"], bc["evidence"], ESCALATE,
                               "Why do the balances on the statement not add up? Are transactions missing?",
                               code="balance_break"))

        # Returned items.
        ret = m["returned"]
        if ret:
            by_month = defaultdict(list)
            for t in ret:
                by_month[f"{t.date.year:04d}-{t.date.month:02d}"].append(t)
            when = ", ".join(month_label(k) for k in sorted(by_month))
            total = sum(t.debit for t in ret)
            sev = "LOW" if len(ret) == 1 else "MEDIUM"
            flags.append(_flag(
                sev, f"{len(ret)} returned cheque{'s' if len(ret) > 1 else ''} in {when}",
                "; ".join(f"cheque {t.cheque_no} ({t.counterparty.title() or 'unknown'}, {fmt_pkr(t.debit)}) returned "
                          f"{t.date.isoformat()}" for t in ret)
                + f". Total {fmt_pkr(total)}. These are customer cheques deposited by the applicant that bounced; the "
                  "original deposits are excluded from inflow.",
                [t.evidence() for t in ret], None,
                "Were the returned cheques ("
                + ", ".join(f"{t.cheque_no} from {t.counterparty.title()}" for t in ret)
                + ") later recovered, and how?", code="returned_items"))

        # Round trips (window dressing).
        rt = [t for t in ctx["txns"] if t.category == "round_trip"]
        if rt:
            outs = [t for t in ctx["txns"] if t.category == "round_trip_out"]
            flags.append(_flag(
                "HIGH", f"Funds received and sent back within days ({fmt_pkr(sum(t.credit for t in rt))})",
                "; ".join(f"{fmt_pkr(t.credit)} from {t.counterparty.title()} on {t.date.isoformat()}, {t.note}" for t in rt)
                + ". This inflates the statement's turnover without being revenue; excluded from inflow.",
                [t.evidence() for t in rt + outs], ESCALATE,
                "What were the "
                + ", ".join(f"{fmt_pkr(t.credit)} from {t.counterparty.title()} ({t.date.isoformat()})" for t in rt)
                + " and the payment back for? Please provide supporting documents.", code="round_trip"))

        # Own-account transfers.
        own = [t for t in ctx["txns"] if t.category == "own_account_transfer"]
        if own:
            flags.append(_flag(
                "MEDIUM", "Transfers from another account in the applicant's name",
                "; ".join(f"{fmt_pkr(t.credit)} on {t.date.isoformat()}: '{t.description}'" for t in own)
                + ". Excluded from inflow. The application does not list this account.",
                [t.evidence() for t in own], None,
                "Please disclose the other account(s) you transferred from and what they are used for.",
                "Statements for the applicant's other bank account(s), same period", code="own_account"))

        # Overdraft.
        if m["overdrawn"]:
            flags.append(_flag(
                "MEDIUM", "Account was overdrawn",
                "; ".join(f"balance {fmt_pkr(t.balance)} on {t.date.isoformat()}" for t in m["overdrawn"])
                + (". The statement prints this balance without a minus sign; it reconciles only as a negative."
                   if ctx["sign_fixed"] else ""),
                [t.evidence() for t in m["overdrawn"]], None,
                "The account went below zero on "
                + ", ".join(t.date.isoformat() for t in m["overdrawn"]) + ". Is there an overdraft line on this account?",
                code="overdrawn"))

        # Revenue vs declared.
        rv = checks["declared_vs_actual_revenue"]
        if rv["status"] == "FAIL":
            flags.append(_flag("HIGH", "Declared revenue not supported by bank inflow", rv["detail"], rv["evidence"],
                               ESCALATE,
                               f"Your declared monthly revenue is {fmt_pkr(app['declared_revenue']['value'])}, but the "
                               f"bank shows about {fmt_pkr(m['avg_monthly_inflow'])}. Where is the rest received?",
                               code="revenue_mismatch"))
        elif rv["status"] == "SOFT_MATCH":
            flags.append(_flag("MEDIUM", "Declared revenue differs from bank inflow by 25-50%", rv["detail"],
                               rv["evidence"], None, "Please explain the gap between declared revenue and bank inflow.",
                               code="revenue_gap"))

        if m["large_credits"]:
            lc = m["large_credits"]
            flags.append(_flag(
                "MEDIUM", f"Unusually large credit{'s' if len(lc) > 1 else ''} ({len(lc)})",
                "; ".join(f"{fmt_pkr(t.credit)} from {t.counterparty.title() or t.description} on {t.date.isoformat()}"
                          for t in lc)
                + f". Typical credit is {fmt_pkr(m['median_credit'])}; one-off deposits can inflate turnover. "
                  "Counted as inflow until explained.",
                [t.evidence() for t in lc], None,
                "Please explain and document: " + "; ".join(f"{fmt_pkr(t.credit)} on {t.date.isoformat()}" for t in lc) + ".",
                code="large_credit"))
        if m["spike"]:
            sp = m["spike"]
            flags.append(_flag(
                "MEDIUM", f"Inflow jumps in {month_label(sp['month'])}, just before the application",
                f"{fmt_pkr(sp['inflow'])} vs an average of {fmt_pkr(sp['previous_avg'])} in earlier months. Deposits "
                "raised just before applying can be window dressing.",
                [t.evidence() for t in ctx["txns"] if t.category == "organic"
                 and f"{t.date.year:04d}-{t.date.month:02d}" == sp["month"]][:5], None,
                f"What drove the higher deposits in {month_label(sp['month'])}?", code="pre_application_spike"))
        if m["concentration"] is not None and m["concentration"] > CONCENTRATION_LIMIT:
            top_ev = [t.evidence() for t in ctx["txns"] if t.category == "organic"
                      and t.counterparty == m["top_customer_raw"]][:5]
            flags.append(_flag("MEDIUM", f"High customer concentration ({m['concentration']:.0%} from {m['top_customer']})",
                               f"{m['top_customer']} provides {m['concentration']:.0%} of organic inflow.", top_ev, None,
                               f"How secure is the relationship with {m['top_customer']}?", code="concentration"))
        if m["cv"] is not None and m["cv"] > CV_LIMIT:
            flags.append(_flag("MEDIUM", f"Volatile monthly inflow (CV {m['cv']:.2f})",
                               f"Monthly organic inflow: " + ", ".join(f"{month_label(k)} {fmt_pkr(v)}" for k, v in m["monthly_inflow"].items()),
                               [{"doc": d.name, "page": None, "row": None, "snippet": "monthly totals; see transactions table"}
                                for d in ctx["statement_docs"]], None, "What explains the month-to-month swings in deposits?", code="volatility"))
        if m["avg_monthly_net"] is not None and m["avg_monthly_net"] < 0:
            flags.append(_flag("MEDIUM", "Negative average net cash flow",
                               f"Average monthly net cash flow {fmt_pkr(m['avg_monthly_net'])}.",
                               [{"doc": d.name, "page": None, "row": None, "snippet": "credits minus debits; see transactions table"}
                                for d in ctx["statement_docs"]], None,
                               "How are expenses covered in months where outflows exceed inflows?",
                               code="negative_net"))

    # ---- existing financing ----------------------------------------------------------------
    ef = checks["existing_financing_disclosure"]
    if ef["data"].get("undisclosed"):
        flags.append(_flag("HIGH", "Existing financing not disclosed on the application", ef["detail"], ef["evidence"],
                           ESCALATE, "Please disclose all existing financing facilities and their outstanding amounts.",
                           "Sanction letter(s) and latest outstanding statement for existing facilities",
                           code="undisclosed_financing"))
    for f in ctx["facility"]:
        if f.get("conventional"):
            lim = f.get("limit")
            flags.append(_flag(
                "MEDIUM", "Existing conventional (interest-based) facility",
                f"{(f.get('lender') or {}).get('value', 'A lender')}: {(f.get('facility') or {}).get('value', 'facility')}, "
                f"limit {fmt_pkr(lim['value'] if lim else None)}, pricing '{(f.get('pricing') or {}).get('value', '?')}', "
                f"expiry {(f.get('expiry') or {}).get('value')}. Monthly markup debits on the statement add to debt service. "
                "For a Sharia-compliant facility, policy on co-existing riba-based debt (or a takeover) must be decided.",
                [e for k in ("lender", "facility", "limit", "pricing") for e in ((f.get(k) or {}).get("evidence") or [])],
                None,
                "What is the current outstanding on the conventional running finance, and would you settle or transfer it?",
                "Latest outstanding statement for the existing facility", code="conventional_facility"))
    ft = checks.get("facility_terms_consistency")
    if ft and ft["status"] == "SOFT_MATCH":
        flags.append(_flag("LOW", "Markup debits differ from facility terms", ft["detail"], ft["evidence"], None,
                           "How much of the facility is currently drawn?", code="facility_terms"))

    # ---- invoices --------------------------------------------------------------------------
    ia = checks.get("invoice_arithmetic")
    if ia and ia["status"] == "FAIL":
        flags.append(_flag("HIGH", f"Invoice totals do not add up ({', '.join(ia['data']['bad_invoices'])})",
                           ia["detail"] + ". An invoice whose stated total exceeds its own line items may have been altered.",
                           ia["evidence"], ESCALATE,
                           f"Invoice {', '.join(ia['data']['bad_invoices'])}: the line items do not add up to the total. "
                           "Please explain and provide the copy from your billing records.", code="invoice_math"))
    ic = checks.get("invoice_customers_on_statement")
    if ic and ic["status"] == "SOFT_MATCH":
        flags.append(_flag("LOW", "Invoiced customer not seen paying into the account", ic["detail"], ic["evidence"],
                           None, "How did the invoiced customer(s) pay?", code="invoice_trace"))

    # ---- unparsed documents -------------------------------------------------------------------
    for d in ctx["docs"]:
        if d.status == "FAILED" or d.detected_type == "other":
            flags.append(_flag("LOW", f"Document not understood: {d.name}",
                               f"Detected type '{d.detected_type}', status {d.status}. {'; '.join(d.notes)}",
                               [{"doc": d.name, "page": None, "row": None, "snippet": None}], None,
                               request=None, code="unparsed_doc"))

    order = {"HIGH": 0, "MEDIUM": 1, "LOW": 2}
    flags.sort(key=lambda f: order[f["severity"]])
    questions = []
    for f in flags:
        if f["_question"] and f["_question"] not in questions:
            questions.append(f["_question"])
    requests = []
    for f in flags:
        if f["_request"] and f["_request"] not in requests:
            requests.append(f["_request"])
    triage = decide(flags, m, ctx)
    for f in flags:
        f.pop("_question"), f.pop("_request")
    return flags, questions, requests, triage


def decide(flags: list, m: dict | None, ctx) -> dict:
    esc = [f for f in flags if f["triage_effect"] == ESCALATE]
    docs = [f for f in flags if f["triage_effect"] == NEEDS_DOCS]
    if esc:
        outcome = "ESCALATE"
    elif docs:
        outcome = "NEEDS_DOCUMENTS"
    else:
        outcome = "READY_FOR_REVIEW"
    parts = []
    if esc:
        parts.append("Escalate because of: " + "; ".join(f["title"] for f in esc) + ".")
    if docs:
        parts.append(("Also missing" if esc else "Cannot be fully assessed until received") + ": "
                     + "; ".join(f["title"] for f in docs) + ".")
    if not esc and not docs:
        parts.append("Identity, business details and documents are consistent and the statements are complete.")
    if m and m["avg_monthly_inflow"] is not None:
        parts.append(f"Over {len(m['complete_months'])} complete month(s) the account shows average organic inflow of "
                     f"{fmt_pkr(m['avg_monthly_inflow'])}/month and net cash flow of {fmt_pkr(m['avg_monthly_net'])}/month"
                     + (f", with {len(m['returned'])} returned cheque(s)" if m["returned"] else "") + ".")
    others = [f for f in flags if not f["triage_effect"]]
    if others:
        parts.append("Other points for the analyst: " + "; ".join(f"{f['title']} ({f['severity']})" for f in others) + ".")
    parts.append("This is a preparation outcome, not a credit decision.")
    fallback_reason = " ".join(parts)

    llm_meta: dict = {"used": False}
    reason = fallback_reason
    if ctx.get("use_llm", True):
        facts = _build_summary_facts(outcome, esc, docs, others, m, flags)
        llm_text, llm_meta = _gemini_analyst_summary(facts)
        if llm_text:
            reason = llm_text

    return {"outcome": outcome, "reason": reason,
            "rule": "ESCALATE if any flag requires escalation; else NEEDS_DOCUMENTS if any required document is "
                    "missing/unreadable/expired; else READY_FOR_REVIEW",
            "driving_flags": [f["title"] for f in (esc or docs)],
            "summary_source": "gemini" if llm_meta.get("used") else "deterministic",
            "_llm_meta": llm_meta}


def _build_summary_facts(outcome: str, esc: list, docs: list, others: list, m: dict | None, flags: list) -> dict:
    """Collect strictly non-PII, already-processed facts and figures for the analyst summary."""
    requested_docs = []
    q_count = 0
    for f in flags:
        if f.get("_question"):
            q_count += 1
        req = f.get("_request")
        if req and req not in requested_docs:
            requested_docs.append(req)

    facts: dict = {
        "outcome": outcome,
        "escalation_flags": [{"title": f["title"], "severity": f["severity"]} for f in esc],
        "missing_document_flags": [{"title": f["title"], "severity": f["severity"]} for f in docs],
        "other_flags": [{"title": f["title"], "severity": f["severity"]} for f in others],
        "requested_documents": requested_docs,
        "open_questions_count": q_count,
    }
    if m and m.get("avg_monthly_inflow") is not None:
        facts["cash_flow_metrics"] = {
            "complete_months_count": len(m.get("complete_months") or []),
            "partial_months": m.get("partial_months") or [],
            "missing_months": m.get("missing_months") or [],
            "avg_monthly_organic_inflow_pkr": round(m["avg_monthly_inflow"]),
            "avg_monthly_net_cash_flow_pkr": round(m["avg_monthly_net"]) if m.get("avg_monthly_net") is not None else None,
            "inflow_volatility_cv": round(m["cv"], 3) if m.get("cv") is not None else None,
            "returned_cheques_count": len(m.get("returned") or []),
            "top_customer_concentration_pct": (
                round(m["concentration"] * 100, 1) if m.get("concentration") is not None else None
            ),
        }
    return facts


def _gemini_analyst_summary(facts: dict) -> tuple[str | None, dict]:
    """Call Gemini REST API to phrase the one-paragraph human-analyst summary from processed facts only."""
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key or os.environ.get("DISABLE_GEMINI_SUMMARY", "").strip().lower() in ("1", "true", "yes"):
        return None, {"used": False, "reason": "disabled_or_no_key"}

    model = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash"
    timeout = float(os.environ.get("GEMINI_TIMEOUT", "12"))
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"

    system_instruction = (
        "You are a senior credit operations analyst assistant. Write ONE concise paragraph (plain prose, no bullet "
        "points, no markdown, no line breaks) summarizing this case pack for a human credit analyst.\n"
        "STRICT RULES:\n"
        "1. Use ONLY the facts, flags, and numbers in the JSON input. NEVER invent, guess, or add any evidence, "
        "document, check, flag, or figure that is not in the JSON.\n"
        "2. State the triage outcome, the driving escalation or missing-document reasons (if any), the key cash-flow "
        "figures (if present), and any secondary flags or requested documents.\n"
        "3. Do NOT approve or reject credit. End with the exact sentence: "
        "This is a preparation outcome, not a credit decision."
    )
    payload = {
        "systemInstruction": {"parts": [{"text": system_instruction}]},
        "contents": [{"parts": [{"text": "Processed case facts (JSON):\n" + json.dumps(facts, ensure_ascii=False)}]}],
        "generationConfig": {"temperature": 0.1, "maxOutputTokens": 400},
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        parts = body.get("candidates", [{}])[0].get("content", {}).get("parts", [])
        text = " ".join(p.get("text", "") for p in parts if p.get("text"))
        text = re.sub(r"\s+", " ", text).strip()
        if len(text) < 20:
            return None, {"used": False, "reason": "empty_response"}
        ending = "This is a preparation outcome, not a credit decision."
        if not text.endswith(ending):
            text = text.rstrip(".") + ". " + ending
        usage = body.get("usageMetadata") or {}
        in_tok = int(usage.get("promptTokenCount") or 0)
        out_tok = int(usage.get("candidatesTokenCount") or 0)
        # Approximate Gemini 2.5 Flash pricing ($0.15/1M input, $0.60/1M output)
        cost_usd = round((in_tok * 0.15 + out_tok * 0.60) / 1_000_000, 6)
        return text, {
            "used": True,
            "model": model,
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "cost_usd": cost_usd,
        }
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, json.JSONDecodeError, KeyError, IndexError) as e:
        return None, {"used": False, "reason": f"fallback:{e.__class__.__name__}"}
