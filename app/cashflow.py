"""Cash-flow analysis over parsed statement transactions.

Rules (all deterministic, all listed in the output under metrics.inflow_definition):

* Statements are merged per account. A row that appears in two files
  (same date, narration, amounts and balance) is counted once.
* A credit is ORGANIC inflow unless it is one of:
    - returned_cheque_deposit: a cheque deposit whose cheque number is later
      returned unpaid (RETURNED CHQ <no>);
    - own_account_transfer: narration says the money came from the
      applicant's own account (OWN A/C, SELF, INTER ACCOUNT);
    - round_trip: money from a counterparty that is sent back to the same
      counterparty within 7 days at >= 90% of the amount (window dressing);
    - financing_proceeds: loan/finance disbursements;
    - reversal: reversals / refunds.
* Monthly figures use calendar months. Averages use only COMPLETE months:
  months fully inside the statement period(s) with no missing pages and no
  balance-chain break. Partial months are reported but not averaged.
"""
from __future__ import annotations

import calendar
import re
from collections import defaultdict
from datetime import date, timedelta
from statistics import mean, pstdev

from app.statements import chain_breaks, opening_balance, fix_unsigned_negative_balances
from app.helpers import Txn, month_key, month_label, fmt_pkr, compare_names, compare_business

# Leading words that describe the channel, not the counterparty.
_CHANNEL = {"IBFT", "CR", "DR", "FROM", "TO", "BY", "CASH", "DEP", "DEPOSIT", "DEPOSITED", "CHQ", "CHEQUE", "CHECK",
            "NO", "NO.", "CLG", "CLEARING", "INWARD", "OUTWARD", "TRF", "TRANSFER", "FT", "ONLINE", "FUNDS", "FUND",
            "RAAST", "RTGS", "1LINK", "MOBILE", "BANKING", "INTERNET", "IB", "MB", "RECEIVED", "PAYMENT", "PMT",
            "SUPPLIER", "RETURNED", "RETURN", "BOUNCED", "DISHONOURED", "DISHONORED", "UNPAID", "INSUFFICIENT",
            "FUNDS", "ACCOUNT", "CLOSED", "STOPPED", "SIGNATURE", "MISMATCH", "REFER", "DRAWER", "REMITTANCE",
            "INTER", "BANK", "IBG", "ATM", "POS", "#", "-", "/"}
GENERIC_PARTIES = re.compile(r"WALK[- ]?IN|COUNTER|^CASH$|UNKNOWN|^SELF$|^$", re.I)
OWN_ACCOUNT = re.compile(r"\bOWN\s+A/?C\b|\bOWN\s+ACCOUNT\b|\bSELF\s+(TRANSFER|TRF)\b|\bINTER[- ]?ACCOUNT\b|\bFROM\s+OWN\b|\bSELF\b", re.I)
FINANCING = re.compile(r"\bDISBURSE|\bLOAN\b|\bFINANCE\s+(?:CR|PROCEEDS)|\bFACILITY\s+(?:CR|DRAWDOWN)|\bDRAWDOWN\b", re.I)
REVERSAL = re.compile(r"\bREVERSAL\b|\bREFUND\b|\bREVERSED\b|\bRVSL\b", re.I)
_RET_WORD = r"(?:RETURN(?:ED)?|BOUNCED?|DISHONOU?RED|UNPAID|RTN|RTD)"
_CHQ_WORD = r"(?:CHQ|CHEQUE|CHECK|CHQS)"
RETURNED = re.compile(rf"\b{_RET_WORD}\s+{_CHQ_WORD}\b(?:\s*(?:NO\.?|#)?\s*(\d{{3,}}))?|\b{_CHQ_WORD}\s*(?:NO\.?|#)?\s*(\d{{3,}})?\s+{_RET_WORD}\b", re.I)
RET_FEE = re.compile(r"CHARGE|FEE|COMMISSION|\bFED\b|\bTAX\b|PENALTY", re.I)
CHEQUE_DEP = re.compile(rf"\b(?:{_CHQ_WORD}\s*(?:DEP(?:OSIT)?|CLG|CLEARING)?|CLG\s+{_CHQ_WORD}|CLEARING\s+{_CHQ_WORD})\s*(?:NO\.?|#)?\s*(\d{{4,}})", re.I)
FIN_DEBIT = re.compile(r"\bMARKUP\b|\bMARK-UP\b|\bINTEREST\b|\bINSTAL+MENT\b|\bEMI\b|\bLOAN\b|\bLEASE\s+RENTAL\b|\bIJARAH\s+RENTAL\b|\bRF[- ]A/?C\b|\bPROFIT\s+PAYMENT\b|\bMURABAHA\b", re.I)


def counterparty(desc: str) -> str:
    toks = re.sub(r"[,:;]", " ", desc.upper()).split()
    while toks and (toks[0] in _CHANNEL or re.fullmatch(r"[\d#/.-]+", toks[0])):
        toks.pop(0)
    # trailing reference numbers
    while toks and re.fullmatch(r"[\d#/.-]{4,}", toks[-1]):
        toks.pop()
    return " ".join(toks)


def merge_statements(docs: list) -> dict:
    """Merge statement docs (already parsed) into one ordered transaction list per account."""
    accounts: dict[str, list] = defaultdict(list)
    known = {d.data.get("meta", {}).get("account_no") for d in docs} - {None}
    for d in docs:
        acct = d.data.get("meta", {}).get("account_no")
        if not acct:
            if len(known) == 1:
                acct = next(iter(known))
                d.notes.append(f"no account number printed; assumed to be account {acct} (the only one in the pack)")
            else:
                acct = "unknown"
        accounts[acct].append(d)
    result = {}
    for acct, ds in accounts.items():
        ds.sort(key=lambda d: (d.data["meta"].get("period_from") or (d.data["txns"][0].date if d.data["txns"] else date.max)))
        seen: dict[tuple, str] = {}   # row key -> file it was first seen in
        merged: list[Txn] = []
        dupes = []
        for d in ds:
            for t in d.data["txns"]:
                key = (t.date, t.description.upper(), t.debit, t.credit, t.balance)
                if key in seen and seen[key] != t.doc:   # same row in another file = overlap
                    dupes.append(t)
                    continue
                seen.setdefault(key, t.doc)
                merged.append(t)
        # Stable sort by date keeps within-file order for same-day rows.
        merged.sort(key=lambda t: t.date)
        overdrawn = fix_unsigned_negative_balances(merged)
        result[acct] = {"docs": ds, "txns": merged, "duplicates": dupes, "sign_fixed": overdrawn}
    return result


def classify_txns(txns: list[Txn], own_names: list[str] | None = None) -> None:
    """own_names: applicant / business / account-title names. A credit whose
    counterparty is one of them is the applicant moving their own money."""
    own_names = [n for n in (own_names or []) if n]
    returned_nos = {}
    returned_unnumbered = []
    for t in txns:
        m = RETURNED.search(t.description)
        if m and not RET_FEE.search(t.description):
            no = m[1] or m[2]
            t.cheque_no = no
            t.category = "returned_item"
            if no:
                returned_nos[no] = t
            elif t.debit:
                returned_unnumbered.append(t)
    for t in txns:
        t.counterparty = counterparty(t.description)
        if t.category == "returned_item":
            continue
        if not t.credit:
            t.category = "financing_cost" if FIN_DEBIT.search(t.description) else "debit"
            continue
        m = CHEQUE_DEP.search(t.description)
        if m:
            t.cheque_no = m[1]
            if m[1] in returned_nos and returned_nos[m[1]].date >= t.date:
                r = returned_nos[m[1]]
                t.category = "returned_cheque_deposit"
                t.note = f"cheque {m[1]} returned unpaid on {r.date.isoformat()}"
                continue
        if m or re.search(_CHQ_WORD, t.description, re.I):
            # A return without a cheque number: match the same amount within 21 days.
            r = next((r for r in returned_unnumbered if abs(r.debit - t.credit) < 0.5
                      and timedelta(0) <= r.date - t.date <= timedelta(days=21) and not r.note), None)
            if r:
                r.note = f"matched by amount to deposit on {t.date.isoformat()}"
                t.category = "returned_cheque_deposit"
                t.note = f"returned unpaid on {r.date.isoformat()} (matched by amount)"
                continue
        if OWN_ACCOUNT.search(t.description):
            t.category = "own_account_transfer"
            t.note = "transfer from the applicant's own account; not revenue"
            continue
        if t.counterparty and own_names and any(
                compare_names(t.counterparty, n)[0] == "PASS" or compare_business(t.counterparty, n)[0] == "PASS"
                for n in own_names):
            t.category = "own_account_transfer"
            t.note = "sender is the applicant/business itself; personal or inter-account funds, not revenue"
            continue
        if FINANCING.search(t.description):
            t.category = "financing_proceeds"
            continue
        if REVERSAL.search(t.description):
            t.category = "reversal"
            continue
        t.category = "organic"
    # Round trips: credit from X, then a debit to X within 7 days of >= 90% of it.
    for i, t in enumerate(txns):
        if t.category != "organic" or GENERIC_PARTIES.search(t.counterparty):
            continue
        for u in txns[i + 1:]:
            if u.date - t.date > timedelta(days=7):
                break
            if u.debit and counterparty(u.description) == t.counterparty and 0.9 * t.credit <= u.debit <= 1.1 * t.credit:
                t.category = "round_trip"
                t.note = f"{fmt_pkr(u.debit)} sent back to {t.counterparty} on {u.date.isoformat()}"
                u.category = "round_trip_out"
                u.note = f"returns {fmt_pkr(t.credit)} received on {t.date.isoformat()}"
                break


LARGE_CREDIT_X_MEDIAN = 4      # a credit >= 4x the median organic credit ...
LARGE_CREDIT_SHARE = 0.25      # ... and >= 25% of an average month's inflow is "unusually large"
SPIKE_RATIO = 1.5              # last complete month >= 1.5x the average of the earlier ones


def _month_bounds(key: str) -> tuple[date, date]:
    y, m = map(int, key.split("-"))
    return date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])


def _months_between(a: date, b: date) -> list[str]:
    out, y, m = [], a.year, a.month
    while (y, m) <= (b.year, b.month):
        out.append(f"{y:04d}-{m:02d}")
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return out


def coverage(acct: dict, expected_months: list[str]) -> dict:
    """Which months are complete, partial or missing, and why."""
    txns: list[Txn] = acct["txns"]
    intervals = []
    for d in acct["docs"]:
        meta = d.data["meta"]
        if meta.get("pages_absent") and d.data["txns"]:
            # Pages are missing: the header period overstates what we actually have.
            ts = d.data["txns"]
            start = meta.get("period_from") if meta.get("period_from") and 1 not in meta["pages_absent"] else ts[0].date
            intervals.append((start, ts[-1].date, d.name, "rows actually present (pages missing)"))
        elif meta.get("period_from") and meta.get("period_to"):
            intervals.append((meta["period_from"], meta["period_to"], d.name, "statement header"))
        elif d.data["txns"]:
            ts = d.data["txns"]
            a, b = ts[0].date, ts[-1].date
            # No declared period: assume the file covers whole months when the
            # first/last rows fall within 3 days of the month edges.
            if a.day <= 4:
                a = a.replace(day=1)
            last = calendar.monthrange(b.year, b.month)[1]
            if b.day >= last - 3:
                b = b.replace(day=last)
            intervals.append((a, b, d.name, "first/last transaction"))
    # Uncertain spans: unreadable pages and balance-chain breaks.
    gaps = []
    for br in chain_breaks(txns):
        gaps.append({"from": br["after"].date, "to": br["before"].date,
                     "reason": "running balance does not reconcile",
                     "unexplained_net": br["unexplained_net"],
                     "evidence": [br["after"].evidence(), br["before"].evidence()]})
    for d in acct["docs"]:
        for pno, st in d.data.get("page_status", {}).items():
            if st != "FAILED":
                continue
            before = [t for t in txns if t.doc == d.name and t.page is not None and t.page < pno]
            after = [t for t in txns if t.doc == d.name and t.page is not None and t.page > pno]
            meta = d.data["meta"]
            g_from = before[-1].date if before else meta.get("period_from")
            g_to = after[0].date if after else meta.get("period_to")
            if g_from and g_to and not any(g["from"] == g_from and g["to"] == g_to for g in gaps):
                gaps.append({"from": g_from, "to": g_to, "reason": f"page {pno} of {d.name} unreadable",
                             "unexplained_net": None, "evidence": [{"doc": d.name, "page": pno, "row": None,
                                                                     "snippet": None}]})
            elif g_from and g_to:
                for g in gaps:
                    if g["from"] == g_from and g["to"] == g_to:
                        g["reason"] = f"page {pno} of {d.name} unreadable; running balance does not reconcile across it"
                        g["evidence"].append({"doc": d.name, "page": pno, "row": None, "snippet": None})
    all_months = sorted(set(expected_months) | {month_key(t.date) for t in txns})
    status = {}
    for mk in all_months:
        a, b = _month_bounds(mk)
        covered_days = set()
        for (s, e, *_r) in intervals:
            d0, d1 = max(a, s), min(b, e)
            for k in range((d1 - d0).days + 1):
                covered_days.add(d0 + timedelta(days=k))
        full = len(covered_days) == (b - a).days + 1
        hit_gap = [g for g in gaps if not (g["to"] < a or g["from"] > b)]
        if not covered_days:
            status[mk] = "missing"
        elif full and not hit_gap:
            status[mk] = "complete"
        else:
            status[mk] = "partial"
    return {"intervals": intervals, "gaps": gaps, "months": status}


def compute_metrics(acct: dict, cov: dict) -> dict:
    txns: list[Txn] = acct["txns"]
    complete = [m for m, s in cov["months"].items() if s == "complete"]
    by_month_organic = defaultdict(float)
    by_month_gross = defaultdict(float)
    by_month_debit = defaultdict(float)
    for t in txns:
        mk = month_key(t.date)
        by_month_gross[mk] += t.credit
        by_month_debit[mk] += t.debit
        if t.category == "organic":
            by_month_organic[mk] += t.credit
    n = len(complete)
    monthly = {m: round(by_month_organic[m], 2) for m in complete}
    avg_in = round(sum(monthly.values()) / n, 2) if n else None
    net = round(sum(by_month_gross[m] - by_month_debit[m] for m in complete) / n, 2) if n else None
    cv = round(pstdev(monthly.values()) / mean(monthly.values()), 3) if n >= 2 and mean(monthly.values()) else None
    # Customer concentration over organic inflow in complete months.
    per_party = defaultdict(float)
    organic_total = 0.0
    for t in txns:
        if t.category == "organic" and month_key(t.date) in complete:
            organic_total += t.credit
            per_party[t.counterparty] += t.credit
    named = {k: v for k, v in per_party.items() if not GENERIC_PARTIES.search(k)}
    top = max(named, key=named.get) if named else None
    conc = round(named[top] / organic_total, 3) if top and organic_total else None
    organic_credits = sorted(t.credit for t in txns if t.category == "organic")
    median_credit = organic_credits[len(organic_credits) // 2] if organic_credits else 0
    large = [t for t in txns if t.category == "organic" and median_credit and avg_in
             and t.credit >= LARGE_CREDIT_X_MEDIAN * median_credit and t.credit >= LARGE_CREDIT_SHARE * avg_in]
    spike = None
    if n >= 3:
        last, prev = complete[-1], complete[:-1]
        prev_avg = sum(monthly[k] for k in prev) / len(prev)
        if prev_avg and monthly[last] >= SPIKE_RATIO * prev_avg:
            spike = {"month": last, "inflow": monthly[last], "previous_avg": round(prev_avg, 2)}
    returned = [t for t in txns if t.category == "returned_item"]
    excluded = [t for t in txns if t.credit and t.category != "organic"]
    fin_debits = [t for t in txns if t.category == "financing_cost"]
    first, last = (txns[0], txns[-1]) if txns else (None, None)
    return {
        "complete_months": complete,
        "partial_months": [m for m, s in cov["months"].items() if s == "partial"],
        "missing_months": [m for m, s in cov["months"].items() if s == "missing"],
        "monthly_inflow": monthly,
        "monthly_gross_credits": {m: round(by_month_gross[m], 2) for m in sorted(by_month_gross)},
        "monthly_debits": {m: round(by_month_debit[m], 2) for m in sorted(by_month_debit)},
        "monthly_organic_all": {m: round(by_month_organic[m], 2) for m in sorted(by_month_organic)},
        "avg_monthly_inflow": avg_in,
        "avg_monthly_net": net,
        "cv": cv,
        "top_customer": top.title() if top else None,
        "top_customer_raw": top,
        "concentration": conc,
        "customer_shares": {k.title(): round(v / organic_total, 3) for k, v in sorted(per_party.items(), key=lambda kv: -kv[1])} if organic_total else {},
        "returned": returned,
        "large_credits": large,
        "median_credit": median_credit,
        "spike": spike,
        "excluded": excluded,
        "financing_debits": fin_debits,
        "overdrawn": [t for t in txns if t.balance is not None and t.balance < 0],
        "min_balance": min((t.balance for t in txns if t.balance is not None), default=None),
        "opening_balance": opening_balance(first) if first else None,
        "closing_balance": last.balance if last else None,
        "period_from": first.date if first else None,
        "period_to": last.date if last else None,
    }


def describe_months(keys: list[str]) -> str:
    return ", ".join(month_label(k) for k in keys) or "none"
