"""Shared data structures and deterministic parsing/comparison helpers.

Everything here is dependency-free and deterministic so that every number in
the output can be reproduced by hand from the source documents.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field as dc_field
from datetime import date, datetime
from difflib import SequenceMatcher
from typing import Any


# --------------------------------------------------------------------------- data structures

def ev(doc: str, page: int | None = None, row: int | None = None, snippet: str | None = None) -> dict:
    """Evidence record matching case_summary.schema.json $defs/evidence."""
    if snippet is not None:
        snippet = " ".join(str(snippet).split())[:300]
    return {"doc": doc, "page": page, "row": row, "snippet": snippet}


def fld(value: Any, confidence: float, evidence: list[dict], needs_review: bool = False, **extra) -> dict:
    """Field record matching $defs/field."""
    out = {"value": value, "confidence": round(float(confidence), 2), "evidence": evidence,
           "needs_review": bool(needs_review)}
    out.update(extra)
    return out


@dataclass
class Page:
    number: int                 # 1-based
    text: str                   # layout-preserving text
    ocr: bool = False
    ocr_confidence: float | None = None
    words: list[dict] = dc_field(default_factory=list)  # pdfplumber words (text-layer pages only)
    has_image: bool = False


@dataclass
class Document:
    name: str                   # file name inside the pack (relative path)
    path: str
    kind: str                   # extension family: pdf | csv | json | image | other
    pages: list[Page] = dc_field(default_factory=list)
    raw_text: str = ""          # csv/json/plain text content
    detected_type: str = "other"
    type_confidence: float = 0.0
    status: str = "PARSED"
    notes: list[str] = dc_field(default_factory=list)
    data: dict = dc_field(default_factory=dict)   # extractor output

    @property
    def full_text(self) -> str:
        if self.pages:
            return "\n".join(p.text for p in self.pages)
        return self.raw_text


@dataclass
class Txn:
    date: date
    description: str
    debit: float
    credit: float
    balance: float | None
    doc: str
    page: int | None
    row: int | None
    snippet: str
    ocr: bool = False
    date_ambiguous: bool = False
    # filled in by analysis
    category: str = ""          # organic | returned_cheque_deposit | own_account_transfer | round_trip | financing_proceeds | reversal | debit
    counterparty: str = ""
    cheque_no: str | None = None
    note: str = ""
    candidates: list = dc_field(default_factory=list)  # OCR only: possible (amount, balance) readings

    def evidence(self) -> dict:
        return ev(self.doc, self.page, self.row, self.snippet)


# --------------------------------------------------------------------------- money

_CURRENCY = re.compile(r"(?i)\b(pkr|rs\.?|rupees)\s*")


def parse_amount(text: str | None) -> float | None:
    """Parse '1,24,000', 'PKR 1,24,000', 'Rs. 4,49,000', '(1,64,000)', '-500'.

    Parentheses or a leading minus mean negative. Lakh-style commas are just
    stripped. Returns None when the text is not a number.
    """
    if text is None:
        return None
    s = str(text).strip()
    if not s:
        return None
    s = _CURRENCY.sub("", s).strip()
    neg = False
    if s.startswith("(") and s.endswith(")"):
        neg, s = True, s[1:-1].strip()
    s = _CURRENCY.sub("", s).strip()
    if s.startswith("-"):
        neg, s = True, s[1:].strip()
    elif s.endswith("-"):
        neg, s = True, s[:-1].strip()
    if s.upper().endswith(("DR",)):
        neg, s = True, s[:-2].strip()
    if s.upper().endswith(("CR",)):
        s = s[:-2].strip()
    s = s.replace(",", "").replace(" ", "")
    if not re.fullmatch(r"\d+(\.\d+)?", s):
        return None
    v = float(s)
    if v.is_integer():
        v = int(v)
    return -v if neg else v


_UNITS = {"k": 1e3, "thousand": 1e3, "lac": 1e5, "lakh": 1e5, "lakhs": 1e5, "lacs": 1e5,
          "m": 1e6, "mn": 1e6, "million": 1e6, "cr": 1e7, "crore": 1e7, "crores": 1e7}


def parse_money(value) -> float | None:
    """Like parse_amount but also accepts numbers and '1.15M', '11.5 lakh', '2 crore'."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return value
    v = parse_amount(value)
    if v is not None:
        return v
    m = re.fullmatch(r"(?i)\s*(?:pkr|rs\.?)?\s*([\d,]*\.?\d+)\s*([a-z]+)\.?\s*", str(value or ""))
    if m and m[2].lower() in _UNITS:
        v = float(m[1].replace(",", "")) * _UNITS[m[2].lower()]
        return int(v) if v.is_integer() else v
    return None


def fmt_pkr(v: float | None) -> str:
    if v is None:
        return "n/a"
    return f"PKR {v:,.0f}"


# --------------------------------------------------------------------------- dates

_MONTHS = {m: i for i, m in enumerate(
    ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], 1)}

DATE_TOKEN = re.compile(
    r"\b(\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}[-/.](?:\d{1,2}|[A-Za-z]{3,9})[-/.]\d{2,4}"
    r"|\d{1,2}\s+[A-Za-z]{3,9},?\s+\d{4}|[A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4})\b")


def parse_date(text: str | None) -> tuple[date | None, bool]:
    """Return (date, ambiguous).

    Supported: 2026-06-01, 01-Jun-2026, 01/06/2026, 01.06.2026.
    Numeric d/m/y is read day-first (Pakistani convention). `ambiguous` is
    True when both day and month are <= 12 and differ, so the reading could
    flip under a US-style convention; callers record that as a note.
    """
    if not text:
        return None, False
    s = " ".join(text.strip().split())
    s = re.sub(r"(?i)^(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*,?\s+", "", s)  # weekday prefix
    s = re.sub(r"\s+\d{1,2}:\d{2}(:\d{2})?(\s*[AP]M)?$", "", s, flags=re.I)  # trailing time
    m = re.fullmatch(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?:T.*)?", s)
    if m:
        try:
            return date(int(m[1]), int(m[2]), int(m[3])), False
        except ValueError:
            return None, False
    m = (re.fullmatch(r"(\d{1,2})[-/.\s]([A-Za-z]{3,9})[-/.,\s]+(\d{2,4})", s)
         or re.fullmatch(r"([A-Za-z]{3,9})[-/.\s](\d{1,2}),?[-/.\s]+(\d{4})", s))
    if m:
        a, b, y = m[1], m[2], int(m[3])
        day, mon_s = (int(a), b) if a.isdigit() else (int(b), a)
        mon = _MONTHS.get(mon_s[:3].upper())
        y = y + 2000 if y < 100 else y
        if mon:
            try:
                return date(y, mon, day), False
            except ValueError:
                return None, False
    m = re.fullmatch(r"(\d{1,2})[-/.](\d{1,2})[-/.](\d{2}|\d{4})", s)
    if m:
        d, mo, y = int(m[1]), int(m[2]), int(m[3])
        y = y + 2000 if y < 100 else y
        try:
            return date(y, mo, d), (d <= 12 and mo <= 12 and d != mo)
        except ValueError:
            return None, False
    return None, False


def parse_month(text: str) -> str | None:
    """'NOV-2026' / 'November 2026' -> '2026-11'."""
    m = re.search(r"(?i)\b([A-Za-z]{3})[A-Za-z]*[-\s]+(\d{4})\b", text or "")
    if m and m[1].upper() in _MONTHS:
        return f"{m[2]}-{_MONTHS[m[1].upper()]:02d}"
    return None


def month_key(d: date) -> str:
    return f"{d.year:04d}-{d.month:02d}"


def month_label(key: str) -> str:
    return datetime.strptime(key, "%Y-%m").strftime("%b %Y")


# --------------------------------------------------------------------------- names

_MUHAMMAD = {"MUHAMMAD", "MOHAMMAD", "MOHAMMED", "MUHAMMED", "MOHD", "MHD"}
_NAME_NOISE = {"MR", "MRS", "MS", "MST", "SYED", "SYEDA", "DR"}


def name_tokens(name: str) -> list[str]:
    s = re.sub(r"[^A-Za-z\s]", " ", name or "").upper()
    out = []
    for t in s.split():
        if t in _MUHAMMAD:
            t = "MUHAMMAD"
        if t in _NAME_NOISE:
            continue
        out.append(t)
    return out


def compare_names(a: str, b: str) -> tuple[str, str]:
    """Compare two person names. Returns (status, explanation).

    PASS: same tokens. SOFT_MATCH: one is a subset of the other, allowing
    initials ('M.' for MUHAMMAD) and a dropped 'Muhammad'. FAIL otherwise.
    """
    ta, tb = name_tokens(a), name_tokens(b)
    if not ta or not tb:
        return "UNABLE_TO_CHECK", "empty name"
    if ta == tb or sorted(ta) == sorted(tb):
        return "PASS", "identical after normalisation"

    fuzzy: list[str] = []
    leftover: list[str] = []

    def covered(small: list[str], big: list[str]) -> bool:
        pool = list(big)
        for t in small:
            hit = next((p for p in pool if p == t or (len(t) == 1 and p.startswith(t))), None)
            if hit is None:  # transliteration variants: MEHMOOD/MAHMOOD, USMAN/OSMAN
                hit = next((p for p in pool if len(t) >= 4 and len(p) >= 4
                            and SequenceMatcher(None, t, p).ratio() >= 0.8), None)
                if hit is not None:
                    fuzzy.append(f"{t}~{hit}")
            if hit is None:
                return False
            pool.remove(hit)
        leftover[:] = pool
        return True

    short, long_ = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    if covered(short, long_):
        missing = [t for t in leftover if not any(len(i) == 1 and t.startswith(i) for i in short)]
        initials = [t for t in short if len(t) == 1]
        why = []
        if fuzzy:
            why.append("spelling variant(s) " + ", ".join(fuzzy))
        if initials:
            why.append("initial(s) " + ", ".join(initials))
        if missing:
            why.append("missing token(s) " + ", ".join(missing))
        return "SOFT_MATCH", "partial match: " + ("; ".join(why) or "token order")
    ratio = SequenceMatcher(None, " ".join(ta), " ".join(tb)).ratio()
    return "FAIL", f"names differ (similarity {ratio:.2f})"


# --------------------------------------------------------------------------- business names

_BIZ_NOISE = {"M/S", "MS", "THE", "PVT", "LTD", "PRIVATE", "LIMITED", "CO", "COMPANY", "AND", "&"}


def biz_tokens(name: str) -> list[str]:
    s = re.sub(r"[^A-Za-z0-9\s]", " ", name or "").upper()
    return [t for t in s.split() if t not in _BIZ_NOISE]


def compare_business(a: str, b: str) -> tuple[str, str]:
    ta, tb = biz_tokens(a), biz_tokens(b)
    if not ta or not tb:
        return "UNABLE_TO_CHECK", "empty name"
    if ta == tb:
        return "PASS", "identical after normalisation"
    sa, sb = set(ta), set(tb)
    jac = len(sa & sb) / len(sa | sb)
    if sa <= sb or sb <= sa or jac >= 0.6:
        return "SOFT_MATCH", f"token overlap {jac:.2f}"
    return "FAIL", f"token overlap {jac:.2f}"


# --------------------------------------------------------------------------- addresses

_ADDR_ABBR = [
    (r"\bshop\s*no\.?\s*", "shop "), (r"\bplot\s*no\.?\s*", "plot "), (r"\bhouse\s*no\.?\s*", "house "),
    (r"\bmkt\b", "market"), (r"\brd\b", "road"), (r"\bst\b", "street"), (r"\bsec\b", "sector"),
    (r"\bblk\b", "block"), (r"\bno\.", ""),
]


def addr_tokens(addr: str) -> list[str]:
    s = (addr or "").lower()
    for pat, rep in _ADDR_ABBR:
        s = re.sub(pat, rep, s)
    s = re.sub(r"[^a-z0-9\s-]", " ", s)
    return s.split()


def compare_addresses(a: str, b: str) -> tuple[str, str]:
    """PASS when normalised tokens are identical. SOFT_MATCH when the
    unit numbers and the city agree and most other tokens overlap.
    FAIL otherwise."""
    ta, tb = addr_tokens(a), addr_tokens(b)
    if not ta or not tb:
        return "UNABLE_TO_CHECK", "empty address"
    if ta == tb:
        return "PASS", "identical after normalisation"
    nums_a = {t for t in ta if re.search(r"\d", t)}
    nums_b = {t for t in tb if re.search(r"\d", t)}
    city_same = ta[-1] == tb[-1]
    sa, sb = set(ta), set(tb)
    jac = len(sa & sb) / len(sa | sb)
    diff = sorted((sa ^ sb))
    if nums_a == nums_b and city_same and jac >= 0.5:
        return "SOFT_MATCH", f"same unit number(s) and city; differing words: {', '.join(diff)}"
    return "FAIL", f"token overlap {jac:.2f}; differing words: {', '.join(diff)}"


def worst(statuses: list[str]) -> str:
    order = ["FAIL", "SOFT_MATCH", "PASS", "UNABLE_TO_CHECK"]
    real = [s for s in statuses if s != "UNABLE_TO_CHECK"]
    if not real:
        return "UNABLE_TO_CHECK"
    return min(real, key=order.index)
