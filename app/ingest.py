"""Step 1: Read raw files (PDF, OCR, CSV, Excel, JSON) and classify by content.

* File type is sniffed from bytes, not extension.
* Digital PDFs use pdfplumber; scans and images use local Tesseract OCR with
  90/180/270-degree rotation retries when confidence < 0.70.
* Document type is scored from content keywords; filename is only a tie-breaker.
Nothing leaves the machine.
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
from statistics import mean

import pdfplumber
import pytesseract
from PIL import Image, ImageFilter, ImageOps

from app.helpers import Document, Page

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp", ".webp", ".gif"}
MAX_PDF_PAGES = 60
GOOD_OCR = 0.70


# --------------------------------------------------------------------------- reading & OCR

def sniff(path: str, name: str) -> str:
    """Return pdf | image | xlsx | json | csv | text | other, from content first."""
    try:
        with open(path, "rb") as f:
            head = f.read(2048)
    except OSError:
        return "other"
    ext = os.path.splitext(name)[1].lower()
    if head.startswith(b"%PDF"):
        return "pdf"
    if head[:3] == b"\xff\xd8\xff" or head.startswith((b"\x89PNG", b"GIF8", b"II*\x00", b"MM\x00*", b"BM")) \
            or (head[:4] == b"RIFF" and head[8:12] == b"WEBP"):
        return "image"
    if head.startswith(b"PK\x03\x04"):
        return "xlsx" if ext in (".xlsx", ".xlsm") or b"xl/" in head else "other"
    if not head:
        return "empty"
    try:
        text = head.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = head.decode("latin-1")
        except UnicodeDecodeError:
            return "other"
    if b"\x00" in head:
        return "other"
    stripped = text.lstrip()
    if stripped.startswith(("{", "[")):
        return "json"
    if ext in (".csv", ".tsv") or stripped.count(",") + stripped.count(";") + stripped.count("\t") >= 5:
        return "csv"
    return "text"


def _ocr_once(g: Image.Image) -> tuple[str, float]:
    data = pytesseract.image_to_data(g, config="--psm 6", output_type=pytesseract.Output.DICT)
    words = [(w, float(c)) for w, c in zip(data["text"], data["conf"]) if w.strip() and float(c) >= 0]
    conf = mean(c for _, c in words) / 100 if words else 0.0
    lines: dict[tuple, list[str]] = {}
    for i, w in enumerate(data["text"]):
        if w.strip():
            lines.setdefault((data["block_num"][i], data["par_num"][i], data["line_num"][i]), []).append(w)
    text = "\n".join(" ".join(ws) for ws in lines.values())
    return text, round(conf, 2)


def ocr_image(img: Image.Image) -> tuple[str, float | None]:
    """OCR an image locally. Returns (text, mean word confidence 0..1)."""
    g = ImageOps.exif_transpose(img) if hasattr(ImageOps, "exif_transpose") else img
    g = ImageOps.grayscale(g)
    if min(g.size) < 900:
        g = g.resize((g.width * 2, g.height * 2), Image.LANCZOS)
    g = ImageOps.autocontrast(g.filter(ImageFilter.MedianFilter(3)))
    best = _ocr_once(g)
    if best[1] < GOOD_OCR:  # maybe the page is rotated
        for angle in (90, 180, 270):
            cand = _ocr_once(g.rotate(angle, expand=True))
            if cand[1] > best[1] + 0.1:
                best = cand
    return best[0], best[1]


def _xlsx_to_csv(path: str) -> str:
    from openpyxl import load_workbook
    wb = load_workbook(path, read_only=True, data_only=True)
    out = io.StringIO()
    w = csv.writer(out)
    for ws in wb.worksheets:
        for row in ws.iter_rows(values_only=True):
            cells = ["" if v is None else (v.date().isoformat() if hasattr(v, "date") and hasattr(v, "hour") else str(v))
                     for v in row]
            if any(c.strip() for c in cells):
                w.writerow(cells)
        break
    return out.getvalue()


def read_document(path: str, name: str) -> Document:
    kind = sniff(path, name)
    if kind == "pdf":
        doc = Document(name=name, path=path, kind="pdf")
        try:
            with pdfplumber.open(path) as pdf:
                if len(pdf.pages) > MAX_PDF_PAGES:
                    doc.notes.append(f"only the first {MAX_PDF_PAGES} of {len(pdf.pages)} pages were read")
                for i, p in enumerate(pdf.pages[:MAX_PDF_PAGES], 1):
                    text = p.extract_text(layout=True) or ""
                    words = p.extract_words(keep_blank_chars=False, use_text_flow=False) or []
                    page = Page(number=i, text=text, words=words, has_image=bool(p.images))
                    if len(text.strip()) < 20 and p.images:
                        img = p.to_image(resolution=300).original
                        page.text, page.ocr_confidence = ocr_image(img)
                        page.ocr = True
                        page.words = []
                    doc.pages.append(page)
        except Exception as e:
            doc.status = "FAILED"
            doc.notes.append(f"could not open PDF ({e.__class__.__name__}); it may be encrypted or damaged")
        return doc
    if kind == "image":
        doc = Document(name=name, path=path, kind="image")
        try:
            with Image.open(path) as img:
                text, conf = ocr_image(img.convert("RGB"))
            doc.pages.append(Page(number=1, text=text, ocr=True, ocr_confidence=conf))
        except Exception as e:
            doc.status = "FAILED"
            doc.notes.append(f"could not OCR image: {e.__class__.__name__}")
        return doc
    if kind == "xlsx":
        doc = Document(name=name, path=path, kind="csv")
        try:
            doc.raw_text = _xlsx_to_csv(path)
            doc.notes.append("Excel workbook: first sheet read as a table")
        except Exception as e:
            doc.status = "FAILED"
            doc.notes.append(f"could not read spreadsheet: {e.__class__.__name__}")
        return doc
    if kind == "empty":
        doc = Document(name=name, path=path, kind="other", status="FAILED")
        doc.notes.append("file is empty")
        return doc
    doc = Document(name=name, path=path, kind=kind)
    if kind == "other":
        ext = os.path.splitext(name)[1].lower() or "no extension"
        doc.notes.append(f"unsupported file format ({ext}); not read")
        return doc
    try:
        with open(path, "rb") as f:
            raw = f.read()
        try:
            doc.raw_text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            doc.raw_text = raw.decode("latin-1")
            doc.notes.append("not UTF-8; read as Latin-1")
    except Exception as e:
        doc.status = "FAILED"
        doc.notes.append(f"could not read file: {e.__class__.__name__}")
    return doc


# --------------------------------------------------------------------------- classification

RULES: dict[str, list[tuple[str, float]]] = {
    "application": [(r"application\s+form|loan\s+application|financing\s+application", 4),
                    (r"financing\s+request|amount\s+requested|requested\s+amount", 2),
                    (r"declared|monthly\s+(revenue|sales|turnover)", 2), (r"applicant", 1), (r"tenor", 1)],
    "cnic": [(r"identity\s*card", 3), (r"identity\s*number", 2), (r"\b\d{5}-\d{7}-\d\b", 1),
             (r"date\s*of\s*expiry", 2), (r"father\s*name", 2)],
    "bank_statement": [(r"statement\s+of\s+account|account\s+statement", 3), (r"\bbalance\b", 1),
                       (r"\b(narration|particulars)\b", 2), (r"\bA/?C\b", 1), (r"\bdebit\b.*\bcredit\b", 2)],
    "invoice": [(r"\binvoice\b", 3), (r"bill\s*to", 2), (r"total\s+payable|grand\s+total", 2), (r"\bqty\b", 1)],
    "utility_bill": [(r"electricity|gas\s+bill|water\s+bill|power", 2), (r"consumer\s*name", 3),
                     (r"billing\s*month", 3), (r"amount\s*due", 1)],
    "business_registration": [(r"certificate\s+of\s+(registration|incorporation)", 4), (r"registrar", 2),
                              (r"registration\s*no", 2), (r"proprietor", 1)],
    "facility_letter": [(r"sanction\s+(advice|letter)", 4), (r"running\s+finance|facility", 2),
                        (r"\blimit\b", 1), (r"markup|kibor|profit\s+rate", 2)],
}

FILENAME_HINTS = {
    "application": r"applic|form",
    "cnic": r"cnic|nic|identity|id_card",
    "bank_statement": r"statement|bank|stmt",
    "invoice": r"inv(oice)?",
    "utility_bill": r"utility|electric|bill",
    "business_registration": r"registration|certificate|ntn|secp",
    "facility_letter": r"facility|sanction|loan",
}


def _all_keys(obj, depth=0):
    if depth > 4:
        return []
    if isinstance(obj, dict):
        return list(obj) + [k for v in obj.values() for k in _all_keys(v, depth + 1)]
    if isinstance(obj, list):
        return [k for v in obj[:20] for k in _all_keys(v, depth + 1)]
    return []


def classify(doc: Document) -> None:
    if doc.status == "FAILED" or doc.kind == "other":
        doc.detected_type, doc.type_confidence = "other", 0.0
        return
    if doc.kind == "json":
        try:
            obj = json.loads(doc.raw_text)
            keys = " ".join(_all_keys(obj)).lower()
            if isinstance(obj, dict) and re.search(r"applicant|borrower|business|cnic|declared|financing", keys):
                doc.detected_type, doc.type_confidence = "application", 1.0 if "applicant" in obj else 0.85
                return
        except json.JSONDecodeError as e:
            doc.status = "FAILED"
            doc.notes.append(f"invalid JSON (line {e.lineno}): {e.msg}")
            doc.detected_type, doc.type_confidence = "other", 0.0
            return
    text = doc.full_text[:20000]
    scores = {}
    for t, rules in RULES.items():
        s = sum(w for pat, w in rules if re.search(pat, text, re.I))
        if re.search(FILENAME_HINTS[t], doc.name, re.I):
            s += 1.5
        scores[t] = s
    if doc.kind == "csv":
        scores["bank_statement"] += 2
    best = max(scores, key=scores.get)
    total = sum(scores.values()) or 1
    if scores[best] < 3:
        doc.detected_type, doc.type_confidence = "other", 0.3
        doc.notes.append("no document type matched with confidence")
        return
    doc.detected_type = best
    doc.type_confidence = round(min(0.99, scores[best] / total + 0.3), 2)
