"""Step 3: Bank statement parsing (CSV and PDF/OCR) and running-balance verification.

Output per document (doc.data):
  meta:        {bank, title, account_no, period_from, period_to, pages_declared, pages_seen}
  txns:        [Txn]
  page_status: {page_no: PARSED | PARTIAL | FAILED}
  issues:      [str]

Direction (debit/credit) is verified against the running balance:
previous balance + credit - debit = balance.
"""
from __future__ import annotations

import csv
import re

from app.helpers import Document, Txn, parse_amount, parse_date

COLS = {
    "date": [r"(txn|transaction|value|posting)?\s*date"],
    "desc": [r"description", r"narration", r"particulars", r"details", r"remarks"],
    "debit": [r"debit", r"withdrawals?", r"dr\.?", r"paid\s*out"],
    "credit": [r"credit", r"deposits?", r"cr\.?", r"paid\s*in"],
    "amount": [r"amount", r"txn\s*amount", r"transaction\s*amount", r"amount\s*\(pkr\)"],
    "balance": [r"(running\s*|closing\s*|available\s*|ledger\s*)?balance(\s*\(pkr\))?"],
    "drcr": [r"dr\s*/\s*cr", r"cr\s*/\s*dr", r"type", r"txn\s*type", r"d/c"],
}
DELIMS = [",", ";", "\t", "|"]


def _match_col(header: str) -> str | None:
    h = header.strip().lower()
    h = re.sub(r"\s*\((pkr|rs\.?)\)\s*$", "", h)
    for key, pats in COLS.items():
        if any(re.fullmatch(p, h) for p in pats):
            return key
    return None


def parse_meta(text: str) -> dict:
    meta: dict = {}
    m = re.search(r"(?i)(?:account\s*)?title\s*[:\-]\s*([A-Za-z][A-Za-z .'\-]+?)(?=\s*(?:[,|]|A/?C\b|Account|Period|$))", text, re.M)
    if m:
        meta["title"] = m[1].strip()
    m = re.search(r"(?i)(?:A/?C|Account\s*No\.?)\s*[:#]?\s*([\d][\d\- ]{6,}\d)", text)
    if m:
        meta["account_no"] = re.sub(r"\s", "", m[1])
    m = re.search(r"(?i)period\s*[:\-]?\s*(\S+)\s+(?:to|-)\s+(\S+)", text)
    if m:
        meta["period_from"] = parse_date(m[1])[0]
        meta["period_to"] = parse_date(m[2])[0]
    m = re.search(r"^[#\s]*(?:Statement of Account\s*-\s*)?([A-Z][A-Za-z ]+?(?:Bank|Modaraba|Finance)[A-Za-z ]*)", text, re.M)
    if m:
        meta["bank"] = m[1].strip()
    m = re.search(r"(?i)page\s+(\d+)\s+of\s+(\d+)", text)
    if m:
        meta["pages_declared"] = int(m[2])
    return meta


# --------------------------------------------------------------------------- CSV

def _cells(line: str, delim: str) -> list[str]:
    return next(csv.reader([line], delimiter=delim), [])


def parse_csv_statement(doc: Document) -> None:
    lines = doc.raw_text.splitlines()
    header_idx, mapping, delim = None, {}, ","
    best = 0
    for d in DELIMS:
        for i, line in enumerate(lines[:60]):
            cells = _cells(line, d)
            m = {}
            for j, c in enumerate(cells):
                k = _match_col(c)
                if k and k not in m:
                    m[k] = j
            if "date" in m and ("amount" in m or "credit" in m or "debit" in m) and len(m) > best:
                header_idx, mapping, delim, best = i, m, d, len(m)
                break
    meta = parse_meta("\n".join(lines[:header_idx or 5]))
    txns, issues = [], []
    if header_idx is None:
        doc.status = "FAILED"
        doc.notes.append("no recognisable header row (need a date column and amount or debit/credit columns)")
        doc.data = {"meta": meta, "txns": [], "issues": ["no header"], "page_status": {}}
        return
    bad = 0
    for i in range(header_idx + 1, len(lines)):
        line = lines[i]
        if not line.strip():
            continue
        cells = _cells(line, delim)
        get = lambda k: cells[mapping[k]].strip() if k in mapping and mapping[k] < len(cells) else ""
        d, amb = parse_date(get("date"))
        if d is None:
            raw_desc = (get("desc") + " " + line).upper()
            if re.search(r"OPENING|CLOSING|BROUGHT\s+FORWARD|CARRIED\s+FORWARD|B/F|C/F|TOTAL", raw_desc) or not get("date"):
                continue
            bad += 1
            issues.append(f"line {i + 1}: unreadable date {get('date')!r}")
            continue
        debit = credit = 0.0
        if "amount" in mapping and not ("debit" in mapping or "credit" in mapping):
            a = parse_amount(get("amount"))
            if a is None:
                bad += 1
                issues.append(f"line {i + 1}: unreadable amount {get('amount')!r}")
                continue
            flag = get("drcr").upper()
            if flag.startswith(("DR", "D", "W")):
                a = -abs(a)
            elif flag.startswith(("CR", "C")):
                a = abs(a)
            debit, credit = (-a, 0.0) if a < 0 else (0.0, a)
        else:
            debit = abs(parse_amount(get("debit")) or 0.0)
            credit = abs(parse_amount(get("credit")) or 0.0)
        bal = parse_amount(get("balance"))
        if not debit and not credit:
            continue
        txns.append(Txn(date=d, description=" ".join(get("desc").split()), debit=debit, credit=credit,
                        balance=bal, doc=doc.name, page=None, row=i + 1, snippet=line, date_ambiguous=amb))
    if "balance" not in mapping:
        issues.append("no balance column: debit/credit direction and completeness cannot be verified")
    txns = chronological(txns, issues)
    fixed = verify_direction(txns)
    if fixed:
        issues.append(f"{fixed} row(s) had debit/credit direction corrected from the running balance")
    if bad:
        doc.status = "PARTIAL"
        doc.notes.append(f"{bad} row(s) could not be parsed")
    doc.data = {"meta": meta, "txns": txns, "issues": issues, "page_status": {}}


# --------------------------------------------------------------------------- PDF

def _group_lines(words: list[dict], tol: float = 3.0) -> list[list[dict]]:
    rows: list[list[dict]] = []
    for w in sorted(words, key=lambda w: (round(w["top"]), w["x0"])):
        if rows and abs(rows[-1][0]["top"] - w["top"]) <= tol:
            rows[-1].append(w)
        else:
            rows.append([w])
    return [sorted(r, key=lambda w: w["x0"]) for r in rows]


def _parse_text_page(doc: Document, page) -> list[Txn]:
    """Digital page: use word x-positions to put numbers in Debit/Credit/Balance columns."""
    lines = _group_lines(page.words)
    cols = {}
    syn = {"debit": ("debit", "debits", "withdrawal", "withdrawals", "dr", "dr.", "paid"),
           "credit": ("credit", "credits", "deposit", "deposits", "cr", "cr.", "received"),
           "balance": ("balance",)}
    for ln in lines:
        names = {w["text"].lower().strip(":()"): w for w in ln}
        found = {k: next((names[n] for n in v if n in names), None) for k, v in syn.items()}
        if found["balance"] and (found["debit"] or found["credit"]):
            cols = {k: w["x0"] for k, w in found.items() if w}
            break
    num_zone = (min(cols.values()) - 40) if cols else None
    txns = []
    for ln in lines:
        d, amb = parse_date(ln[0]["text"])
        if d is None:
            continue
        nums, desc = [], []
        for w in ln[1:]:
            v = parse_amount(w["text"])
            if v is not None and re.search(r"[\d,]{2,}", w["text"]) and w["x1"] > (num_zone if num_zone is not None else ln[0]["x1"] + 150):
                nums.append((w, v))
            else:
                desc.append(w["text"])
        debit = credit = 0.0
        bal = None
        for w, v in nums:
            if not cols:
                continue
            left_of = [k for k in cols if cols[k] <= w["x1"]]
            if not left_of:
                continue
            col = max(left_of, key=lambda k: cols[k])
            if col == "balance":
                bal = v
            elif col == "debit":
                debit = abs(v)
            else:
                credit = abs(v)
        if not cols and nums:
            bal = nums[-1][1]
            if len(nums) >= 2:
                credit = abs(nums[-2][1])
        raw = " ".join(w["text"] for w in ln)
        txns.append(Txn(date=d, description=" ".join(desc), debit=debit, credit=credit, balance=bal,
                        doc=doc.name, page=page.number, row=None, snippet=raw, date_ambiguous=amb))
    return txns


_LIKELY_DEBIT = re.compile(r"PAYMENT|SALAR|RENT|CHARGE|\bDR\b|WITHDRAW|TRANSFER\s+TO|UTILITY|MARKUP|BILL|FEE|RETURNED", re.I)
_LIKELY_CREDIT = re.compile(r"\bCR\b|DEP\b|DEPOSIT|RECEIVED|INWARD|PROFIT\s+CREDIT|\bFROM\b", re.I)
_OCR_TAIL = re.compile(r"\s(\d[\d,.\s/OoIl|]*?)\s*(DR|CR|Dr|Cr)?\s*$")
_CONFUSABLE = str.maketrans({"/": "7", "O": "0", "o": "0", "I": "1", "l": "1", "|": "1"})


def _amount_splits(tail: str) -> list[tuple[float, float]]:
    toks = tail.translate(_CONFUSABLE).split()
    out = []
    for k in range(1, len(toks)):
        a_toks, b_toks = toks[:k], toks[k:]
        if any(not re.fullmatch(r"\d{3}(,\d{3})*(\.\d{1,2})?", t) for t in a_toks[1:] + b_toks[1:]):
            continue
        a, b = parse_amount("".join(a_toks)), parse_amount("".join(b_toks))
        if a is not None and b is not None and a > 0:
            out.append((a, b))
    return out


def _parse_ocr_page(doc: Document, page) -> list[Txn]:
    out = []
    for line in page.text.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) < 2:
            continue
        d, amb = parse_date(parts[0])
        if d is None:
            continue
        m = _OCR_TAIL.search(" " + parts[1])
        if not m:
            continue
        desc = (" " + parts[1])[: m.start()].strip()
        cands = _amount_splits(m[1])
        if not cands or not desc:
            continue
        if m[2] and m[2].upper() == "DR":
            cands = [(a, -b) for a, b in cands]
        is_debit = bool(_LIKELY_DEBIT.search(desc)) and not _LIKELY_CREDIT.search(desc)
        amt, bal = cands[-1]
        out.append(Txn(date=d, description=desc, debit=amt if is_debit else 0.0, credit=0.0 if is_debit else amt,
                       balance=bal, doc=doc.name, page=page.number, row=None, snippet=line.strip(), ocr=True,
                       date_ambiguous=amb, candidates=cands))
    return out


def resolve_ocr_chain(rows: list[Txn], opening: float | None) -> int:
    unresolved = 0
    prev = opening
    for t in rows:
        if prev is None:
            prev = t.balance
            continue
        choice = None
        for a, b in t.candidates or [(t.debit or t.credit, t.balance)]:
            for sign in (1, -1):
                bb = b
                if abs(prev + sign * a - bb) >= 0.5 and abs(prev + sign * a + bb) < 0.5 and bb > 0:
                    bb = -bb
                if abs(prev + sign * a - bb) < 0.5:
                    choice = (a, sign, bb)
                    break
            if choice:
                break
        if choice:
            a, sign, bb = choice
            t.credit, t.debit = (a, 0.0) if sign > 0 else (0.0, a)
            t.balance = bb
        else:
            unresolved += 1
        prev = t.balance
    return unresolved


def parse_pdf_statement(doc: Document) -> None:
    meta = parse_meta(doc.pages[0].text if doc.pages else "")
    page_status: dict[int, str] = {}
    issues: list[str] = []
    per_page: dict[int, list[Txn]] = {}
    seen_labels = set()
    for p in doc.pages:
        m = re.search(r"(?i)page\s+(\d+)\s+of\s+(\d+)", p.text)
        if m:
            seen_labels.add(int(m[1]))
        if p.ocr:
            rows = _parse_ocr_page(doc, p)
            per_page[p.number] = rows
            page_status[p.number] = "PARTIAL" if rows else "FAILED"
            if not rows:
                issues.append(f"page {p.number} is a scanned image; local OCR "
                              f"(mean confidence {p.ocr_confidence}) could not read any transaction row")
        else:
            rows = _parse_text_page(doc, p)
            per_page[p.number] = rows
            page_status[p.number] = "PARSED" if rows else "FAILED"
    for pno in sorted(per_page):
        rows = per_page[pno]
        if not rows or not rows[0].ocr:
            continue
        prev = next((r for q in sorted(per_page) if q < pno for r in per_page[q][::-1]), None)
        nxt = next((r for q in sorted(per_page) if q > pno for r in per_page[q] if not r.ocr), None)
        bad = resolve_ocr_chain(rows, prev.balance if prev else None)
        ok = bad == 0 and _chain_ok(([prev] if prev else []) + rows + ([nxt] if nxt else []))
        if ok:
            page_status[pno] = "PARSED"
            issues.append(f"page {pno}: {len(rows)} rows read by local OCR; every row reconciles with the running "
                          f"balance{' and with the neighbouring pages' if prev or nxt else ''}")
        if not ok:
            issues.append(f"page {pno}: OCR produced {len(rows)} candidate rows but they do not reconcile "
                          f"with the running balance; discarded")
            per_page[pno] = []
            page_status[pno] = "FAILED"
    txns = [t for q in sorted(per_page) for t in per_page[q]]
    txns = chronological(txns, issues)
    fixed = verify_direction([t for t in txns if not t.ocr])
    if fixed:
        issues.append(f"{fixed} row(s) had debit/credit direction corrected from the running balance")
    meta["pages_seen"] = len(doc.pages)
    if meta.get("pages_declared") and len(doc.pages) < meta["pages_declared"]:
        absent = sorted(set(range(1, meta["pages_declared"] + 1)) - seen_labels)
        meta["pages_absent"] = absent[: meta["pages_declared"] - len(doc.pages)]
        issues.append(f"statement says {meta['pages_declared']} pages but the file has {len(doc.pages)}"
                      + (f"; page label(s) {', '.join(map(str, meta['pages_absent']))} not present" if absent else ""))
        doc.status = "PARTIAL"
    if any(s == "FAILED" for s in page_status.values()):
        doc.status = "PARTIAL"
        failed = [str(k) for k, v in page_status.items() if v == "FAILED"]
        doc.notes.append(f"page(s) {', '.join(failed)} unreadable")
    doc.data = {"meta": meta, "txns": txns, "issues": issues, "page_status": page_status}


def chronological(txns: list[Txn], issues: list[str]) -> list[Txn]:
    """Statements exported newest-first are reversed so the balance chain runs forward."""
    if len(txns) >= 2 and txns[0].date > txns[-1].date:
        issues.append("rows were in newest-first order; reversed for analysis")
        return txns[::-1]
    return txns


# --------------------------------------------------------------------------- balance chain

def verify_direction(txns: list[Txn], opening: float | None = None) -> int:
    """Use consecutive balances to confirm/correct each row's direction."""
    fixed = 0
    prev = opening
    for t in txns:
        if prev is not None and t.balance is not None:
            amt = t.debit or t.credit
            if abs(prev + amt - t.balance) < 0.5 and t.debit and not t.credit:
                t.credit, t.debit = amt, 0.0
                fixed += 1
            elif abs(prev - amt - t.balance) < 0.5 and t.credit and not t.debit:
                t.debit, t.credit = amt, 0.0
                fixed += 1
        if t.balance is not None:
            prev = t.balance
    return fixed


def _chain_ok(txns: list[Txn]) -> bool:
    for a, b in zip(txns, txns[1:]):
        if a.balance is None or b.balance is None:
            continue
        if abs(a.balance + b.credit - b.debit - b.balance) >= 0.5:
            return False
    return True


def chain_breaks(txns: list[Txn]) -> list[dict]:
    """Points where balance[i-1] + credit[i] - debit[i] != balance[i]."""
    out = []
    for a, b in zip(txns, txns[1:]):
        if a.balance is None or b.balance is None:
            continue
        expected = a.balance + b.credit - b.debit
        if abs(expected - b.balance) >= 0.5:
            out.append({"after": a, "before": b, "expected": expected, "actual": b.balance,
                        "unexplained_net": b.balance - expected})
    return out


def opening_balance(t: Txn) -> float | None:
    if t.balance is None:
        return None
    return t.balance - t.credit + t.debit


def fix_unsigned_negative_balances(txns: list[Txn]) -> list[Txn]:
    """Negate overdrawn balances printed without a minus sign when the chain proves it."""
    changed = []
    for a, b in zip(txns, txns[1:]):
        if a.balance is None or b.balance is None or b.balance <= 0:
            continue
        expected = a.balance + b.credit - b.debit
        if abs(expected - b.balance) >= 0.5 and abs(expected + b.balance) < 0.5:
            b.balance = -b.balance
            b.note = (b.note + "; " if b.note else "") + \
                "balance printed without sign; reconciles only as a negative (overdrawn) balance"
            changed.append(b)
    return changed
