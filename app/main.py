"""HTTP API.

POST /cases            multipart: one .zip ("file"/"files") or several files (a folder upload)
                       or JSON: {"path": "<folder under CASE_ROOT>"}
                       -> 201 {"case_id", "status", "triage"}
GET  /cases/{id}       -> case summary (case_summary.schema.json)
GET  /cases/{id}/transactions.csv -> every statement row with its classification
GET  /cases            -> list of processed cases
GET  /health

Processing is synchronous (~0.5–2 s for digital packs, ~8–10 s with OCR + Gemini summary).
Extraction, metrics, checks, and triage run locally; optional Gemini 2.5 Flash
calls receive only non-PII processed facts to phrase `triage.reason`. Summaries
are persisted under DATA_DIR/cases/.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import uuid
import zipfile

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from app.pipeline import process_folder, validate

DATA_DIR = os.environ.get("DATA_DIR", os.path.abspath("data"))
CASE_ROOT = os.path.realpath(os.environ.get("CASE_ROOT", os.path.abspath("case-packs")))
MAX_UPLOAD = 50 * 1024 * 1024
MAX_UNZIPPED = 200 * 1024 * 1024
MAX_FILES = 200
CASES_DIR = os.path.join(DATA_DIR, "cases")
os.makedirs(CASES_DIR, exist_ok=True)

app = FastAPI(title="Trazmo Case Pack Analyst", version="1.0")
_ID = re.compile(r"^case_[0-9a-f]{12}$")


def _safe_name(name: str) -> str:
    name = name.replace("\\", "/")
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts) or name.startswith("/"):
        raise HTTPException(400, f"unsafe file name: {name!r}")
    return "/".join(parts)


def _extract_zip(data_path: str, dest: str) -> None:
    try:
        zf = zipfile.ZipFile(data_path)
    except zipfile.BadZipFile:
        raise HTTPException(400, "not a valid zip file")
    with zf:
        infos = [i for i in zf.infolist() if not i.is_dir()]
        if len(infos) > MAX_FILES:
            raise HTTPException(400, f"zip has more than {MAX_FILES} files")
        if sum(i.file_size for i in infos) > MAX_UNZIPPED:
            raise HTTPException(400, "zip expands beyond the size limit")
        for i in infos:
            if (i.external_attr >> 16) & 0o170000 == 0o120000:  # symlink entry
                continue
            name = _safe_name(i.filename)
            target = os.path.join(dest, name)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with zf.open(i) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)
    # A zip of a folder: descend into the single top-level directory.


def _pack_root(dest: str) -> str:
    entries = [e for e in os.listdir(dest) if not e.startswith(("__MACOSX", "."))]
    if len(entries) == 1 and os.path.isdir(os.path.join(dest, entries[0])):
        return os.path.join(dest, entries[0])
    return dest


def _store(summary: dict) -> None:
    path = os.path.join(CASES_DIR, f"{summary['case_id']}.json")
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(summary, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/cases", status_code=201)
async def create_case(request: Request):
    case_id = f"case_{uuid.uuid4().hex[:12]}"
    ctype = request.headers.get("content-type", "")
    work = tempfile.mkdtemp(prefix="pack_")
    try:
        if ctype.startswith("application/json"):
            body = await request.json()
            raw = (body or {}).get("path")
            if not raw:
                raise HTTPException(400, 'JSON body must be {"path": "<folder>"}')
            folder = os.path.realpath(raw if os.path.isabs(raw) else os.path.join(CASE_ROOT, raw))
            if os.path.commonpath([folder, CASE_ROOT]) != CASE_ROOT or not os.path.isdir(folder):
                raise HTTPException(400, f"path must be an existing folder under {CASE_ROOT}")
            root = folder
        elif ctype.startswith("multipart/form-data"):
            form = await request.form()
            uploads = [v for _, v in form.multi_items() if hasattr(v, "filename") and v.filename]
            if not uploads:
                raise HTTPException(400, "no files uploaded")
            total = 0
            if len(uploads) == 1 and uploads[0].filename.lower().endswith(".zip"):
                zpath = os.path.join(work, "_upload.zip")
                with open(zpath, "wb") as out:
                    while chunk := await uploads[0].read(1 << 20):
                        total += len(chunk)
                        if total > MAX_UPLOAD:
                            raise HTTPException(413, "upload too large")
                        out.write(chunk)
                dest = os.path.join(work, "pack")
                os.makedirs(dest)
                _extract_zip(zpath, dest)
                root = _pack_root(dest)
            else:
                if len(uploads) > MAX_FILES:
                    raise HTTPException(400, f"more than {MAX_FILES} files")
                dest = os.path.join(work, "pack")
                os.makedirs(dest)
                for up in uploads:
                    name = _safe_name(up.filename)
                    target = os.path.join(dest, name)
                    os.makedirs(os.path.dirname(target), exist_ok=True)
                    with open(target, "wb") as out:
                        while chunk := await up.read(1 << 20):
                            total += len(chunk)
                            if total > MAX_UPLOAD:
                                raise HTTPException(413, "upload too large")
                            out.write(chunk)
                root = _pack_root(dest)
        else:
            raise HTTPException(415, "send multipart/form-data (zip or files) or application/json {path}")

        summary = process_folder(root, case_id)
        errors = validate(summary)
        if errors:  # never hand out a summary that breaks the contract
            raise HTTPException(500, {"message": "summary failed schema validation", "errors": errors[:5]})
        _store(summary)
        return {"case_id": case_id, "status": "COMPLETED", "triage": summary["triage"]["outcome"],
                "latency_ms": summary["run"]["latency_ms"]}
    finally:
        shutil.rmtree(work, ignore_errors=True)  # uploaded customer files are not kept


@app.get("/cases/{case_id}")
def get_case(case_id: str):
    if not _ID.match(case_id):
        raise HTTPException(404, "case not found")
    path = os.path.join(CASES_DIR, f"{case_id}.json")
    if not os.path.exists(path):
        raise HTTPException(404, "case not found")
    with open(path) as f:
        return JSONResponse(json.load(f))


@app.get("/cases/{case_id}/transactions.csv")
def get_transactions(case_id: str):
    """Every statement row with its classification: recompute any metric by hand."""
    import csv, io
    from fastapi.responses import PlainTextResponse
    s = get_case(case_id).body
    rows = json.loads(s).get("transactions") or []
    buf = io.StringIO()
    if rows:
        w = csv.DictWriter(buf, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    return PlainTextResponse(buf.getvalue(), media_type="text/csv")


@app.get("/cases")
def list_cases():
    out = []
    for fn in sorted(os.listdir(CASES_DIR)):
        if fn.endswith(".json"):
            with open(os.path.join(CASES_DIR, fn)) as f:
                s = json.load(f)
            out.append({"case_id": s["case_id"], "generated_at": s["generated_at"],
                        "triage": s["triage"]["outcome"], "flags": len(s["flags"])})
    return out
