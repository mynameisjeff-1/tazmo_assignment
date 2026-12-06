"""Step 2: Field extractors for non-statement documents.

Each extractor returns a dict of {field_name: {"value", "evidence", "confidence"}}
plus any document-specific extras. Values are read by label, never guessed.
"""
from __future__ import annotations

import json
import re

from app.helpers import Document, ev, parse_amount, parse_date, parse_month, parse_money, DATE_TOKEN

CNIC_RE = re.compile(r"\b(\d{5})[- ]?(\d{7})[- ]?(\d)\b")


def _item(value, doc: Document, page: int | None, snippet: str, conf: float, **extra) -> dict:
    if isinstance(value, str):
        value = " ".join(value.split())
    out = {"value": value, "evidence": [ev(doc.name, page, None, snippet)], "confidence": conf}
    out.update(extra)
    return out


def _text_conf(doc: Document, page_no: int) -> float:
    p = doc.pages[page_no - 1] if doc.pages else None
    if p is None:
        return 0.9
    if p.ocr:
        return round(min(0.9, (p.ocr_confidence or 0.5)), 2)
    return 0.97  # digital text layer: exact characters, small risk of label mis-mapping


def kv_lines(doc: Document) -> list[tuple[int, str, str, str]]:
    """Split layout text into (page, label, value, raw_line) using runs of 2+ spaces."""
    out = []
    for p in doc.pages:
        for line in p.text.splitlines():
            raw = line.strip()
            if not raw:
                continue
            parts = re.split(r"\s{2,}", raw)
            if len(parts) >= 2:
                out.append((p.number, parts[0].strip(), "  ".join(parts[1:]).strip(), raw))
            elif ":" in raw:
                lab, _, val = raw.partition(":")
                out.append((p.number, lab.strip(), val.strip(), raw))
    return out


def _find(doc: Document, labels: list[str]) -> tuple[int, str, str] | None:
    for page, lab, val, raw in kv_lines(doc):
        for want in labels:
            if re.fullmatch(want, lab, re.I):
                return page, val, raw
    # OCR text (and some exports) separate label and value by a single space:
    # match the label at the start of the line instead.
    for p in doc.pages:
        for raw in p.text.splitlines():
            line = raw.strip()
            for want in labels:
                m = re.match(rf"(?i)^(?:{want})\s*[:\-]?\s+(?P<val>.+)$", line)
                if m and m["val"].strip():
                    return p.number, m["val"].strip(), line
    return None


def _field(doc: Document, labels: list[str], parse=None) -> dict | None:
    hit = _find(doc, labels)
    if not hit:
        return None
    page, val, raw = hit
    conf = _text_conf(doc, page)
    extra = {}
    if parse == "date":
        d, amb = parse_date(val)
        if d is None:
            return _item(val, doc, page, raw, conf * 0.5, raw_value=val, parse_error=True)
        if amb:
            extra["date_ambiguous"] = True
            conf *= 0.9
        return _item(d, doc, page, raw, conf, raw_value=val, **extra)
    if parse == "amount":
        v = parse_amount(val)
        return _item(v, doc, page, raw, conf if v is not None else 0.3, raw_value=val)
    return _item(val, doc, page, raw, conf)


def _first_line(doc: Document) -> tuple[int, str] | None:
    for p in doc.pages:
        for line in p.text.splitlines():
            if line.strip():
                return p.number, line.strip()
    return None


# --------------------------------------------------------------------------- application

APP_FIELDS = [
    ("applicant_name", [(r"applicant|borrower|proprietor|owner", r"full_?name|name"), (None, r"applicant_?name|full_?name")], None),
    ("cnic", [(None, r"cnic|nic(_?no)?|national_?id|id_?number")], None),
    ("dob", [(None, r"dob|date_?of_?birth|birth_?date")], "date"),
    ("business_name", [(r"business|company|firm", r"name|business_?name|trade_?name"), (None, r"business_?name|trade_?name|company_?name")], None),
    ("business_type", [(r"business", r"type|legal_?form|constitution")], None),
    ("address", [(r"business", r"address|premises"), (None, r"business_?address|address")], None),
    ("years_in_operation", [(None, r"years_?in_?(operation|business)|business_?age")], None),
    ("requested_amount", [(r"financing|request|loan|facility", r"amount(_?pkr)?"), (None, r"requested_?amount|loan_?amount")], "money"),
    ("product", [(r"financing|request", r"product|type")], None),
    ("tenor_months", [(None, r"tenor(_?months)?|term_?months")], None),
    ("declared_revenue", [(None, r"avg_?monthly_?(revenue|sales|turnover)(_?pkr)?|monthly_?(revenue|sales|turnover)(_?pkr)?|declared_?revenue")], "money"),
    ("existing_financing", [(None, r"existing_?(financing|loans?|facilit(y|ies))|other_?loans?")], None),
    ("declared_statement_period", [(None, r"bank_?statements?_?period|statement_?period")], None),
    ("application_date", [(None, r"application_?date|date_?of_?application|submitted_?(on|at)"), (None, r"date")], "date"),
]


def _walk(obj, path=()):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, (dict, list)):
                yield from _walk(v, path + (str(k),))
            else:
                yield path, str(k), v
    elif isinstance(obj, list):
        for i, v in enumerate(obj[:50]):
            yield from _walk(v, path + (str(i),))


def extract_application(doc: Document) -> dict:
    obj = json.loads(doc.raw_text)
    lines = doc.raw_text.splitlines()
    leaves = list(_walk(obj))
    used = set()
    out = {}
    for key, rules, parse in APP_FIELDS:
        hit = None
        for sect, kre in rules:
            for path, k, v in leaves:
                if (path, k) in used or v in (None, ""):
                    continue
                if not re.fullmatch(kre, k, re.I):
                    continue
                if sect and not any(re.search(sect, p, re.I) for p in path):
                    continue
                hit = (path, k, v)
                break
            if hit:
                break
        if not hit:
            out[key] = None
            continue
        path, k, v = hit
        used.add((path, k))
        row = next((i for i, l in enumerate(lines, 1) if f'"{k}"' in l and str(v)[:20] in l), None) \
            or next((i for i, l in enumerate(lines, 1) if f'"{k}"' in l), None)
        snippet = lines[row - 1].strip() if row else f"{'.'.join(path + (k,))}: {v}"
        conf = 1.0
        if parse == "date":
            v, amb = parse_date(str(v))
            if v is None:
                conf = 0.3
        elif parse == "money":
            pv = parse_money(v)
            conf = 1.0 if pv is not None else 0.3
            v = pv if pv is not None else v
        out[key] = {"value": v, "evidence": [ev(doc.name, None, row, snippet)], "confidence": conf,
                    "json_path": ".".join(path + (k,))}
    return out


def extract_application_text(doc: Document) -> dict:
    """Application form delivered as PDF/text/scan: read by label."""
    out = {
        "applicant_name": _field(doc, [r"(applicant('?s)?\s*)?(full\s*)?name", r"name\s*of\s*applicant"]),
        "cnic": _field(doc, [r"cnic(\s*no\.?)?", r"nic\s*no\.?"]),
        "dob": _field(doc, [r"date\s*of\s*birth", r"dob"], "date"),
        "business_name": _field(doc, [r"business\s*name", r"name\s*of\s*business", r"trade\s*name"]),
        "business_type": _field(doc, [r"business\s*type", r"type\s*of\s*business"]),
        "address": _field(doc, [r"business\s*address", r"address"]),
        "requested_amount": _field(doc, [r"(financing|loan)?\s*amount\s*(requested)?(\s*\(pkr\))?", r"requested\s*amount"], "amount"),
        "tenor_months": _field(doc, [r"tenor(\s*\(months\))?"]),
        "declared_revenue": _field(doc, [r"(avg\.?|average)?\s*monthly\s*(revenue|sales|turnover)(\s*\(pkr\))?",
                                         r"declared\s*revenue"], "amount"),
        "existing_financing": _field(doc, [r"existing\s*(financing|loans?|facilit(y|ies))"]),
        "application_date": _field(doc, [r"application\s*date", r"date\s*of\s*application", r"date"], "date"),
    }
    if out.get("cnic"):
        m = CNIC_RE.search(out["cnic"]["value"])
        if m:
            out["cnic"]["value"] = f"{m[1]}-{m[2]}-{m[3]}"
    return out


# --------------------------------------------------------------------------- registration

def extract_registration(doc: Document) -> dict:
    head = _first_line(doc)
    return {
        "issuer": _item(head[1], doc, head[0], head[1], 0.9) if head else None,
        "business_name": _field(doc, [r"business\s*name", r"name\s*of\s*(firm|business)"]),
        "proprietor": _field(doc, [r"proprietor", r"owner", r"partner"]),
        "cnic": _field(doc, [r"cnic", r"nic\s*no", r"identity\s*no"]),
        "address": _field(doc, [r"address", r"principal\s*place.*"]),
        "registration_no": _field(doc, [r"registration\s*no\.?", r"reg\.?\s*no\.?", r"certificate\s*no\.?"]),
        "registration_date": _field(doc, [r"date\s*of\s*registration", r"registration\s*date"], "date"),
    }


# --------------------------------------------------------------------------- utility bill

def extract_utility(doc: Document) -> dict:
    head = _first_line(doc)
    out = {
        "provider": _item(head[1], doc, head[0], head[1], 0.9) if head else None,
        "consumer_name": _field(doc, [r"consumer\s*name", r"name"]),
        "premises": _field(doc, [r"premises", r"(service\s*)?address"]),
        "reference_no": _field(doc, [r"reference\s*no\.?", r"account\s*no\.?", r"consumer\s*no\.?"]),
        "amount_due": _field(doc, [r"amount\s*due", r"payable.*"], "amount"),
        "due_date": _field(doc, [r"due\s*date"], "date"),
    }
    bm = _field(doc, [r"billing\s*month", r"bill\s*month"])
    if bm:
        bm["value"] = parse_month(bm["value"]) or bm["value"]
    out["billing_month"] = bm
    return out


# --------------------------------------------------------------------------- invoice

_INV_TOTAL = re.compile(r"(?i)\b(total\s+payable|grand\s+total|total\s+amount|amount\s+payable|net\s+payable|invoice\s+total|total)\b\s*(?:\(pkr\))?\s*[:\-]?\s*(?:PKR|Rs\.?)?\s*([\d,]+(?:\.\d+)?)")
_INV_ADJ = {
    "subtotal": re.compile(r"(?i)\b(sub[\s-]?total)\b\s*[:\-]?\s*(?:PKR|Rs\.?)?\s*([\d,]+(?:\.\d+)?)"),
    "tax": re.compile(r"(?i)\b(gst|sales\s+tax|s\.?\s*tax|vat|tax)\b[^\d]{0,25}?([\d,]+(?:\.\d+)?)\s*$"),
    "discount": re.compile(r"(?i)\b(discount|less)\b[^\d]{0,25}?([\d,]+(?:\.\d+)?)\s*$"),
    "freight": re.compile(r"(?i)\b(freight|delivery|transport(ation)?)\s+(charges?)?[^\d]{0,15}?([\d,]+(?:\.\d+)?)\s*$"),
}


def extract_invoice(doc: Document) -> dict:
    head = _first_line(doc)
    lines_out = []
    total = None
    adj: dict[str, dict] = {}
    for p in doc.pages:
        for raw in p.text.splitlines():
            line = raw.strip()
            if not line:
                continue
            low = line.lower()
            if "unit" in low and "price" in low:
                continue
            sub = _INV_ADJ["subtotal"].search(line)
            if sub:
                adj["subtotal"] = _item(parse_amount(sub[2]), doc, p.number, line, _text_conf(doc, p.number))
                continue
            hit_adj = False
            for k in ("tax", "discount", "freight"):
                m = _INV_ADJ[k].search(line)
                if m and not _INV_TOTAL.search(line.replace(m[0], "")):
                    adj[k] = _item(parse_amount(m.groups()[-1]), doc, p.number, line, _text_conf(doc, p.number))
                    hit_adj = True
                    break
            if hit_adj:
                continue
            m = _INV_TOTAL.search(line)
            if m and not re.search(r"(?i)sub[\s-]?total", line):
                total = _item(parse_amount(m[2]), doc, p.number, line, _text_conf(doc, p.number))
                continue
            parts = re.split(r"\s{2,}", line) if not doc.pages[p.number - 1].ocr else line.split()
            if len(parts) >= 4:
                nums = [parse_amount(x) for x in parts[-3:]]
                if all(n is not None for n in nums) and nums[2] != 0:
                    qty, unit, amt = nums
                    lines_out.append({
                        "description": " ".join(parts[:-3]), "qty": qty, "unit_price": unit, "amount": amt,
                        "line_math_ok": abs(qty * unit - amt) < max(0.5, 0.001 * amt),
                        "evidence": [ev(doc.name, p.number, None, line)],
                    })
    lines_sum = sum(l["amount"] for l in lines_out) if lines_out else None
    tax = (adj.get("tax") or {}).get("value") or 0
    disc = (adj.get("discount") or {}).get("value") or 0
    freight = (adj.get("freight") or {}).get("value") or 0
    expected_total = None if lines_sum is None else lines_sum + tax + freight - disc
    if total is None or lines_sum is None:
        ok = None
    else:
        ok = abs(expected_total - total["value"]) < 0.5
        if not ok and adj.get("subtotal"):
            ok = abs(adj["subtotal"]["value"] - lines_sum) < 0.5 and \
                abs(adj["subtotal"]["value"] + tax + freight - disc - total["value"]) < 0.5
    return {
        "seller": _item(head[1], doc, head[0], head[1], 0.9) if head else None,
        "invoice_no": _field(doc, [r"invoice\s*(no\.?|number|#)", r"inv\.?\s*no\.?", r"bill\s*no\.?"]),
        "date": _field(doc, [r"(invoice\s*)?date", r"dated"], "date"),
        "bill_to": _field(doc, [r"bill\s*to", r"customer(\s*name)?", r"buyer", r"sold\s*to"]),
        "seller_ntn": _field(doc, [r"(seller\s*)?ntn(\s*no\.?)?"]),
        "seller_address": _field(doc, [r"seller\s*address", r"address"]),
        "total": total,
        "adjustments": {k: v["value"] for k, v in adj.items()},
        "lines": lines_out,
        "lines_sum": lines_sum,
        "expected_total": expected_total,
        "lines_sum_ok": ok,
    }


# --------------------------------------------------------------------------- facility letter

def extract_facility(doc: Document) -> dict:
    head = _first_line(doc)
    pricing = _field(doc, [r"pricing", r"markup", r"profit\s*rate", r"rate"])
    rate = None
    if pricing:
        m = re.search(r"(\d+(?:\.\d+)?)\s*%", pricing["value"])
        rate = float(m[1]) / 100 if m else None
    text = doc.full_text.lower()
    conventional = bool(re.search(r"\bconventional\b|\binterest\b|\bmarkup\b|\bkibor\b|\brunning\s+finance\b", text))
    sharia = bool(re.search(r"murabaha|ijarah|musharakah|diminishing|islamic|shariah|sharia", text))
    return {
        "lender": _item(head[1], doc, head[0], head[1], 0.9) if head else None,
        "borrower": _field(doc, [r"borrower", r"customer"]),
        "facility": _field(doc, [r"facility", r"facility\s*type"]),
        "limit": _field(doc, [r"limit", r"amount", r"sanctioned\s*limit"], "amount"),
        "pricing": pricing,
        "annual_rate": rate,
        "tenor": _field(doc, [r"tenor"]),
        "sanction_date": _field(doc, [r"sanction\s*date", r"date"], "date"),
        "expiry": _field(doc, [r"expiry", r"expiry\s*date", r"maturity"], "date"),
        "security": _field(doc, [r"security", r"collateral"]),
        "conventional": conventional and not sharia,
    }


# --------------------------------------------------------------------------- CNIC (OCR)

def extract_cnic(doc: Document) -> dict:
    page = doc.pages[0] if doc.pages else None
    if page is None:
        return {}
    lines = [l.strip() for l in page.text.splitlines() if l.strip()]
    conf = page.ocr_confidence or 0.5
    out: dict = {}

    def after(label_re: str) -> tuple[str, str] | None:
        for i, l in enumerate(lines):
            if re.fullmatch(label_re, l, re.I) and i + 1 < len(lines):
                return lines[i + 1], f"{l}: {lines[i + 1]}"
            m = re.match(label_re + r"\s*[:\-]?\s+(.+)$", l, re.I)
            if m and m.groups()[-1].strip():
                return m.groups()[-1].strip(), l
        return None

    hit = after(r"name")
    if hit and not re.search(r"\d", hit[0]):
        out["name"] = _item(hit[0], doc, 1, hit[1], conf)
    hit = after(r"father\s*name|husband\s*name")
    if hit:
        out["father_name"] = _item(hit[0], doc, 1, hit[1], conf)
    for l in lines:
        m = CNIC_RE.search(l)
        if m:
            out["cnic"] = _item(f"{m[1]}-{m[2]}-{m[3]}", doc, 1, l, conf)
            break
    for i, l in enumerate(lines):
        dates = DATE_TOKEN.findall(l)
        prev = lines[i - 1] if i else ""
        if not dates:
            continue
        parsed = [parse_date(d)[0] for d in dates]
        if re.search(r"birth", prev + l, re.I) and "dob" not in out:
            out["dob"] = _item(parsed[0], doc, 1, f"{prev} {l}".strip(), conf)
        elif re.search(r"issue|expiry", prev + l, re.I):
            if len(parsed) >= 2:
                out["issue_date"] = _item(parsed[0], doc, 1, f"{prev} {l}".strip(), conf)
                out["expiry"] = _item(parsed[-1], doc, 1, f"{prev} {l}".strip(), conf)
            elif re.search(r"expiry", prev, re.I):
                out["expiry"] = _item(parsed[0], doc, 1, f"{prev} {l}".strip(), conf)
    return out
