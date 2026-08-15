#!/usr/bin/env python3
"""Private, local-only web UI for the German payslip OCR pipeline.

This server is intentionally bound to the loopback interface (127.0.0.1) and
performs all OCR on this machine using local Poppler and Tesseract. Uploaded
PDFs and their extracted results never leave the computer: nothing is sent to
the internet, and every file is stored under an owner-only local directory.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from flask import (
    Flask,
    Response,
    abort,
    g,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from werkzeug.exceptions import RequestEntityTooLarge

import app as pipeline

# --- Configuration -----------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent
PRIVATE_DATA_DIR = BASE_DIR / "private_data"
SECRET_KEY_FILE = PRIVATE_DATA_DIR / ".secret_key"
MAX_UPLOAD_BYTES = 50 * 1024 * 1024  # 50 MB is generous for a scanned payslip.
ALLOWED_HOSTS = {"localhost", "127.0.0.1", "[::1]"}
DOC_ID_RE = re.compile(r"^[0-9a-f]{32}$")
DOWNLOADS = {
    "pdf": ("original.pdf", "application/pdf"),
    "json": ("result.json", "application/json"),
    "csv": ("summary.csv", "text/csv"),
}

# One worker keeps the machine responsive and serializes heavy OCR jobs.
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ocr")
_meta_lock = threading.Lock()


# --- Private local storage helpers -------------------------------------------

def ensure_private_root() -> None:
    """Create the private data directory with owner-only permissions."""
    PRIVATE_DATA_DIR.mkdir(mode=0o700, exist_ok=True)
    # Re-assert permissions in case the directory pre-existed with looser bits.
    os.chmod(PRIVATE_DATA_DIR, 0o700)


def load_or_create_secret_key() -> bytes:
    ensure_private_root()
    if SECRET_KEY_FILE.exists():
        return SECRET_KEY_FILE.read_bytes()
    key = secrets.token_bytes(32)
    # Write with a private mode from the start to avoid a readable window.
    fd = os.open(SECRET_KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(key)
    return key


def doc_dir(doc_id: str) -> Path:
    return PRIVATE_DATA_DIR / doc_id


def meta_path(doc_id: str) -> Path:
    return doc_dir(doc_id) / "meta.json"


def write_private_json(path: Path, payload: dict[str, Any]) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(path, 0o600)


def read_meta(doc_id: str) -> dict[str, Any] | None:
    path = meta_path(doc_id)
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def update_meta(doc_id: str, **changes: Any) -> None:
    """Atomically merge changes into a document's metadata file."""
    with _meta_lock:
        current = read_meta(doc_id) or {}
        current.update(changes)
        write_private_json(meta_path(doc_id), current)


def list_documents() -> list[dict[str, Any]]:
    if not PRIVATE_DATA_DIR.is_dir():
        return []
    docs: list[dict[str, Any]] = []
    for child in PRIVATE_DATA_DIR.iterdir():
        if child.is_dir() and DOC_ID_RE.match(child.name):
            meta = read_meta(child.name)
            if meta:
                docs.append(meta)
    docs.sort(key=lambda m: m.get("uploaded_at", ""), reverse=True)
    return docs


def resolved_within(base: Path, target: Path) -> bool:
    """Guard against path traversal: target must live inside base."""
    try:
        target.resolve().relative_to(base.resolve())
        return True
    except ValueError:
        return False


# --- Extraction summary for display ------------------------------------------

def build_summary(document: dict[str, Any]) -> list[dict[str, Any]]:
    summary: list[dict[str, Any]] = []
    for item in document.get("payslips", []):
        earnings = item.get("earnings", {})
        overtime = earnings.get("overtime", []) or []
        totals = item.get("totals", {})
        summary.append(
            {
                "page": item.get("page"),
                "month": item.get("month"),
                "gross": totals.get("gross"),
                "net_paid": totals.get("net_paid"),
                "year_to_date_gross": totals.get("year_to_date_gross"),
                "overtime_hours": pipeline.total_overtime_hours(overtime) if overtime else None,
                "mean_confidence": item.get("ocr", {}).get("mean_confidence"),
                "warnings": pipeline.warn_missing(item),
                "error": item.get("error"),
            }
        )
    return sorted(summary, key=lambda row: row.get("month") or "9999-99")


# --- Background processing ----------------------------------------------------

def run_job(doc_id: str) -> None:
    directory = doc_dir(doc_id)
    pdf_path = directory / "original.pdf"
    update_meta(doc_id, status="processing", message=None)

    def on_render(count: int) -> None:
        update_meta(doc_id, pages_total=count, pages_done=0)

    def on_page(item: dict[str, Any]) -> None:
        with _meta_lock:
            current = read_meta(doc_id) or {}
            current["pages_done"] = int(current.get("pages_done") or 0) + 1
            write_private_json(meta_path(doc_id), current)

    try:
        pipeline.check_dependencies()
        document = pipeline.process_pdf(
            pdf_path, directory, dpi=300, on_render=on_render, on_page=on_page
        )
        # process_pdf names outputs after the PDF stem ("original"); normalize.
        for produced, canonical in (
            (directory / "original.json", directory / "result.json"),
            (directory / "original_summary.csv", directory / "summary.csv"),
        ):
            if produced.exists():
                produced.replace(canonical)
                os.chmod(canonical, 0o600)
        update_meta(
            doc_id,
            status="done",
            processed_at=document.get("processed_at"),
            summary=build_summary(document),
            message=None,
        )
    except Exception as exc:  # Record and surface, never crash the server.
        update_meta(doc_id, status="error", message=str(exc))


# --- Flask application --------------------------------------------------------

def create_app() -> Flask:
    ensure_private_root()
    flask_app = Flask(__name__)
    flask_app.config.update(
        SECRET_KEY=load_or_create_secret_key(),
        MAX_CONTENT_LENGTH=MAX_UPLOAD_BYTES,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Strict",
        JSON_SORT_KEYS=False,
    )

    @flask_app.before_request
    def enforce_localhost() -> Response | None:
        # Defense in depth: even though we bind to loopback, reject any request
        # whose Host header is not local, blocking DNS-rebinding style access.
        host = urlsplit(f"//{request.host}").hostname or ""
        if host not in {"localhost", "127.0.0.1", "::1"}:
            abort(403)
        return None

    @flask_app.after_request
    def security_headers(response: Response) -> Response:
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        # Fully self-contained: only same-origin assets, no external network.
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; img-src 'self'; style-src 'self'; "
            "script-src 'self'; connect-src 'self'; form-action 'self'; "
            "base-uri 'none'; frame-ancestors 'none'"
        )
        return response

    @flask_app.context_processor
    def inject_csrf() -> dict[str, Any]:
        return {"csrf_token": get_csrf_token()}

    def get_csrf_token() -> str:
        token = session.get("csrf_token")
        if not token:
            token = secrets.token_hex(32)
            session["csrf_token"] = token
        return token

    def require_csrf() -> None:
        submitted = request.form.get("csrf_token", "")
        expected = session.get("csrf_token", "")
        if not expected or not secrets.compare_digest(submitted, expected):
            abort(400, description="Invalid or missing CSRF token.")

    def valid_doc_id(doc_id: str) -> str:
        if not DOC_ID_RE.match(doc_id) or not doc_dir(doc_id).is_dir():
            abort(404)
        return doc_id

    @flask_app.errorhandler(RequestEntityTooLarge)
    def too_large(_: Exception) -> tuple[str, int]:
        limit_mb = MAX_UPLOAD_BYTES // (1024 * 1024)
        return render_template("error.html", message=f"File exceeds the {limit_mb} MB limit."), 413

    @flask_app.route("/")
    def index() -> str:
        return render_template("index.html", documents=list_documents())

    @flask_app.route("/upload", methods=["POST"])
    def upload() -> Response:
        require_csrf()
        upload_file = request.files.get("pdf")
        if upload_file is None or not upload_file.filename:
            abort(400, description="No file was provided.")

        display_name = Path(upload_file.filename).name
        if not display_name.lower().endswith(".pdf"):
            abort(400, description="Only PDF files are accepted.")

        # Verify the actual content, not the client-supplied name/extension.
        signature = upload_file.stream.read(5)
        upload_file.stream.seek(0)
        if signature[:4] != b"%PDF":
            abort(400, description="The uploaded file is not a valid PDF.")

        doc_id = secrets.token_hex(16)
        directory = doc_dir(doc_id)
        directory.mkdir(mode=0o700)
        pdf_path = directory / "original.pdf"
        upload_file.save(pdf_path)
        os.chmod(pdf_path, 0o600)

        write_private_json(
            meta_path(doc_id),
            {
                "id": doc_id,
                "original_filename": display_name,
                "uploaded_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "status": "queued",
                "message": None,
                "pages_total": None,
                "pages_done": 0,
                "processed_at": None,
                "summary": [],
            },
        )
        _executor.submit(run_job, doc_id)
        return redirect(url_for("document", doc_id=doc_id))

    @flask_app.route("/document/<doc_id>")
    def document(doc_id: str) -> str:
        doc_id = valid_doc_id(doc_id)
        meta = read_meta(doc_id)
        if meta is None:
            abort(404)
        return render_template("document.html", meta=meta)

    @flask_app.route("/status/<doc_id>")
    def status(doc_id: str) -> Response:
        doc_id = valid_doc_id(doc_id)
        meta = read_meta(doc_id) or {}
        return flask_app.response_class(
            json.dumps(
                {
                    "status": meta.get("status"),
                    "message": meta.get("message"),
                    "pages_total": meta.get("pages_total"),
                    "pages_done": meta.get("pages_done"),
                },
                ensure_ascii=False,
            ),
            mimetype="application/json",
        )

    @flask_app.route("/download/<doc_id>/<kind>")
    def download(doc_id: str, kind: str) -> Response:
        doc_id = valid_doc_id(doc_id)
        if kind not in DOWNLOADS:
            abort(404)
        filename, mimetype = DOWNLOADS[kind]
        target = doc_dir(doc_id) / filename
        if not target.is_file() or not resolved_within(PRIVATE_DATA_DIR, target):
            abort(404)
        meta = read_meta(doc_id) or {}
        stem = Path(meta.get("original_filename", doc_id)).stem or doc_id
        pretty = {"pdf": f"{stem}.pdf", "json": f"{stem}.json", "csv": f"{stem}_summary.csv"}[kind]
        return send_file(
            target, mimetype=mimetype, as_attachment=True, download_name=pretty
        )

    @flask_app.route("/delete/<doc_id>", methods=["POST"])
    def delete(doc_id: str) -> Response:
        require_csrf()
        doc_id = valid_doc_id(doc_id)
        directory = doc_dir(doc_id)
        if resolved_within(PRIVATE_DATA_DIR, directory):
            shutil.rmtree(directory, ignore_errors=True)
        return redirect(url_for("index"))

    return flask_app


app_wsgi = create_app()


def main() -> int:
    host = os.environ.get("PAYSLIP_HOST", "127.0.0.1")
    port = int(os.environ.get("PAYSLIP_PORT", "5000"))
    if host not in ALLOWED_HOSTS:
        # Prevent accidentally exposing private payslips on the network.
        print(f"Refusing to bind to non-local host '{host}'. Use 127.0.0.1.")
        return 2
    print(f"Private payslip UI running at http://{host}:{port}  (local only)")
    print("Uploaded files are stored under:", PRIVATE_DATA_DIR)
    app_wsgi.run(host=host, port=port, debug=False, use_reloader=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
