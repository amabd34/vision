#!/usr/bin/env python3
"""Private, local-only web UI for the German payslip OCR pipeline.

This server is intentionally bound to the loopback interface (127.0.0.1) and
performs all OCR on this machine using local Poppler and Tesseract. Uploaded
PDFs or page images and their extracted results never leave the computer:
nothing is sent to the internet, and every file is stored under an owner-only
local directory.
"""

from __future__ import annotations

import hmac
import io
import ipaddress
import json
import os
import re
import secrets
import shutil
import sys
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from flask import (
    Flask,
    Response,
    abort,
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
STATIC_DIR = BASE_DIR / "static"
PRIVATE_DATA_DIR = BASE_DIR / "private_data"
SECRET_KEY_FILE = PRIVATE_DATA_DIR / ".secret_key"
# TLS material for the installable offline PWA lives here, git-ignored with the
# rest of private_data. Only the public CA copy is ever meant to leave the Mac.
TLS_DIR = PRIVATE_DATA_DIR / "tls"
CERT_FILE = TLS_DIR / "cert.pem"
KEY_FILE = TLS_DIR / "key.pem"
CA_COPY = TLS_DIR / "rootCA.pem"
MAX_UPLOAD_BYTES = 80 * 1024 * 1024  # Generous for a PDF or a batch of photos.
MAX_IMAGES = 40  # Upper bound on a single grouped image upload.
ALLOWED_HOSTS = {"localhost", "127.0.0.1", "[::1]"}
DOC_ID_RE = re.compile(r"^[0-9a-f]{32}$")
CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")

# --- Optional LAN access (e.g. from your phone on the same Wi-Fi) ------------
# By default the app is loopback-only. Set PAYSLIP_LAN=1 (or bind a non-local
# host) to also accept requests from private-network addresses. Because the app
# holds sensitive payslips, LAN mode REQUIRES a shared passcode: set
# PAYSLIP_PASSCODE to a value only you know. Requests from private IPs are then
# gated behind a login; loopback access is trusted as before.
PASSCODE = os.environ.get("PAYSLIP_PASSCODE", "").strip()
LAN_ENABLED = (
    os.environ.get("PAYSLIP_LAN") == "1"
    or os.environ.get("PAYSLIP_HOST", "127.0.0.1") not in ALLOWED_HOSTS
)
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
_failed_logins: dict[str, float] = {}
# Only extensions we can OCR. Kept in sync with app.IMAGE_SUFFIXES.
IMAGE_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff", ".bmp", ".heic", ".heif",
}
# Downloads that are always derived outputs, regardless of source type.
RESULT_DOWNLOADS = {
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


def originals_dir(doc_id: str) -> Path:
    return doc_dir(doc_id) / "originals"


# --- Local HTTPS for the installable PWA -------------------------------------

def ensure_tls_dir() -> None:
    ensure_private_root()
    TLS_DIR.mkdir(mode=0o700, exist_ok=True)
    os.chmod(TLS_DIR, 0o700)


def resolve_tls() -> tuple[Path, Path] | None:
    """Return (cert, key) if a usable local certificate is configured."""
    cert = Path(os.environ.get("PAYSLIP_CERT", CERT_FILE))
    key = Path(os.environ.get("PAYSLIP_KEY", KEY_FILE))
    if cert.is_file() and key.is_file():
        return cert, key
    return None


def local_hostname() -> str:
    """Best-effort Bonjour/mDNS hostname (e.g. ``Amers-MacBook-Air.local``).

    Prefer the macOS LocalHostName over ``socket.gethostname()``, which often
    returns a router-assigned name like ``Mac.fritz.box`` that iPhones cannot
    resolve.
    """
    import shutil as sh
    import socket
    import subprocess

    if sh.which("scutil"):
        try:
            local = subprocess.run(
                ["scutil", "--get", "LocalHostName"],
                capture_output=True, text=True, check=True,
            ).stdout.strip()
            if local:
                return local if local.endswith(".local") else f"{local}.local"
        except (subprocess.CalledProcessError, OSError):
            pass
    try:
        name = socket.gethostname()
    except OSError:
        return "localhost"
    if not name or name in {"localhost", "localhost.local"}:
        return "localhost"
    return name if name.endswith(".local") else f"{name.split('.')[0]}.local"


def setup_local_cert() -> int:
    """Generate a trusted local certificate with mkcert into private_data/tls.

    The mkcert CA public certificate is copied next to it so it can be installed
    on the iPhone. The CA *private* key is never touched or copied.
    """
    import shutil as sh
    import subprocess

    ensure_tls_dir()
    if sh.which("mkcert") is None:
        print(
            "mkcert was not found. Install it first, then re-run:\n"
            "  brew install mkcert nss\n"
            "  ./.venv/bin/python web_app.py --setup-cert"
        )
        return 2

    hostname = local_hostname()
    lan = _lan_ip()
    names = [hostname, "localhost", "127.0.0.1", "::1"]
    if lan and lan not in names:
        names.insert(1, lan)

    install = subprocess.run(["mkcert", "-install"])
    if install.returncode != 0:
        print(
            "Note: could not add the CA to this Mac's system keychain "
            "(needs your password). The iPhone install still works: you trust "
            "the public CA there separately. To trust it on this Mac later, run:\n"
            "  mkcert -install"
        )
    try:
        subprocess.run(
            ["mkcert", "-cert-file", str(CERT_FILE), "-key-file", str(KEY_FILE), *names],
            check=True,
        )
    except subprocess.CalledProcessError as exc:
        print(f"mkcert failed: {exc}")
        return 2
    os.chmod(CERT_FILE, 0o600)
    os.chmod(KEY_FILE, 0o600)

    try:
        caroot = subprocess.run(
            ["mkcert", "-CAROOT"], capture_output=True, text=True, check=True
        ).stdout.strip()
        root = Path(caroot) / "rootCA.pem"
        if root.is_file():
            sh.copyfile(root, CA_COPY)
            os.chmod(CA_COPY, 0o600)
    except (subprocess.CalledProcessError, OSError):
        pass

    print("Local certificate created for:", ", ".join(names))
    print(f"  Certificate: {CERT_FILE}")
    print(f"  Private key: {KEY_FILE}")
    if CA_COPY.is_file():
        print(f"  CA to trust on the iPhone (AirDrop this file only): {CA_COPY}")
    print(
        "\nNext: AirDrop the rootCA.pem to your iPhone, install it "
        "(Settings > Profile Downloaded), then enable full trust under\n"
        "  Settings > General > About > Certificate Trust Settings.\n"
        f"Then start the app and open  https://{hostname}:8000  in Safari."
    )
    return 0


# --- Network access helpers --------------------------------------------------

def _is_private_host(host: str) -> bool:
    """True for a private-range IPv4/IPv6 literal or an mDNS ``*.local`` name."""
    if host.endswith(".local"):
        return True
    try:
        return ipaddress.ip_address(host).is_private
    except ValueError:
        return False


def host_allowed(host: str) -> bool:
    """Decide whether a request's Host header may be served.

    Loopback is always allowed. When LAN mode is on, private-network addresses
    are allowed too; public hostnames are always rejected to block
    DNS-rebinding style access from the internet.
    """
    if host in LOOPBACK_HOSTS:
        return True
    return LAN_ENABLED and _is_private_host(host)


def is_loopback_request(host: str) -> bool:
    return host in LOOPBACK_HOSTS


# --- Upload validation -------------------------------------------------------

def sniff_upload_kind(head: bytes) -> str | None:
    """Classify an upload by its magic bytes, ignoring the client filename.

    Returns "pdf", "image", or None. This is a fast gate; the OCR pipeline
    still fully decodes each image and records a per-page error if a file turns
    out to be unreadable.
    """
    if head[:4] == b"%PDF":
        return "pdf"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "image"
    if head[:3] == b"\xff\xd8\xff":  # JPEG
        return "image"
    if head[:2] in (b"II", b"MM") and head[2:4] in (b"\x2a\x00", b"\x00\x2a"):
        return "image"  # TIFF (little/big endian)
    if head[:2] == b"BM":
        return "image"  # BMP
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image"
    if head[4:8] == b"ftyp":  # ISO-BMFF container: HEIC/HEIF and friends
        brand = head[8:12]
        if brand in (b"heic", b"heix", b"heif", b"mif1", b"msf1", b"hevc", b"hevx"):
            return "image"
    return None


def store_upload(directory: Path, data: bytes, filename: str) -> Path:
    """Write an uploaded blob with owner-only permissions and return its path."""
    fd = os.open(directory / filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    return directory / filename


def build_originals_zip(doc_id: str) -> bytes | None:
    """Bundle a grouped image upload's originals into an in-memory ZIP."""
    source = originals_dir(doc_id)
    if not source.is_dir():
        return None
    files = sorted(p for p in source.iterdir() if p.is_file())
    if not files:
        return None
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in files:
            if resolved_within(source, path):
                archive.write(path, arcname=path.name)
    return buffer.getvalue()


# --- Shared upload handling (server form + offline queue API) ----------------

def find_doc_by_client_id(client_id: str) -> str | None:
    """Return an existing document id for a client upload id, if any.

    Lets the offline queue retry safely: if a previous attempt already stored
    the document (even if the response was lost), the retry is a no-op rather
    than creating a duplicate.
    """
    for meta in list_documents():
        if meta.get("client_id") == client_id and meta.get("status") != "error":
            return meta.get("id")
    return None


def create_document_from_blobs(
    blobs: list[tuple[str, bytes]], *, client_id: str | None = None
) -> tuple[str, str]:
    """Validate, privately store, and enqueue OCR for an upload.

    ``blobs`` is a list of (filename, data). Returns (doc_id, source_type).
    Raises ValueError with a user-facing message on invalid input.
    """
    if not blobs:
        raise ValueError("No file was provided.")
    if len(blobs) > MAX_IMAGES:
        raise ValueError(f"Too many files (max {MAX_IMAGES}).")

    kinds: set[str] = set()
    for name, data in blobs:
        if not data:
            raise ValueError(f"Empty file: {Path(name).name}")
        kind = sniff_upload_kind(data[:16])
        if kind is None:
            raise ValueError(
                f"Unsupported or unreadable file: {Path(name).name}. "
                "Upload a PDF or page images (JPG, PNG, WEBP, TIFF, HEIC)."
            )
        kinds.add(kind)
    if "pdf" in kinds and "image" in kinds:
        raise ValueError("Please upload either one PDF or image files, not both.")
    if kinds == {"pdf"} and len(blobs) > 1:
        raise ValueError("Please upload a single PDF per document.")

    doc_id = secrets.token_hex(16)
    directory = doc_dir(doc_id)
    directory.mkdir(mode=0o700)

    if kinds == {"pdf"}:
        source_type = "pdf"
        display_name, data = blobs[0]
        store_upload(directory, data, "original.pdf")
        source_files = [Path(display_name).name]
    else:
        source_type = "images"
        images = originals_dir(doc_id)
        images.mkdir(mode=0o700)
        source_files = []
        for index, (name, data) in enumerate(blobs, start=1):
            suffix = Path(name).suffix.lower()
            if suffix not in IMAGE_EXTENSIONS:
                suffix = ".jpg"  # HEIC misnamed etc.; extension is cosmetic here
            store_upload(images, data, f"page_{index:03d}{suffix}")
            source_files.append(Path(name).name)

    meta: dict[str, Any] = {
        "id": doc_id,
        "source_type": source_type,
        "original_filename": source_files[0],
        "source_files": source_files,
        "file_count": len(source_files),
        "uploaded_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "status": "queued",
        "message": None,
        "pages_total": None,
        "pages_done": 0,
        "processed_at": None,
        "summary": [],
    }
    if client_id:
        meta["client_id"] = client_id
    write_private_json(meta_path(doc_id), meta)
    _executor.submit(run_job, doc_id)
    return doc_id, source_type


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


# --- Cross-document dashboard aggregation ------------------------------------

def load_result(doc_id: str) -> dict[str, Any] | None:
    path = doc_dir(doc_id) / "result.json"
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _round(value: float | None) -> float | None:
    return round(value, 2) if isinstance(value, (int, float)) else None


def collect_month_records() -> list[dict[str, Any]]:
    """Flatten every completed document into one record per payroll month.

    When the same month appears in more than one upload, the newest upload wins
    (by upload time, then processing time). Each record carries the numbers the
    dashboard needs plus a back-reference to its source document.
    """
    chosen: dict[str, dict[str, Any]] = {}
    for meta in list_documents():
        if meta.get("status") != "done":
            continue
        document = load_result(meta.get("id", ""))
        if not document:
            continue
        upload_key = (meta.get("uploaded_at") or "", meta.get("processed_at") or "")
        for payslip in document.get("payslips", []):
            month = payslip.get("month")
            if not month:
                continue
            record = _record_from_payslip(payslip, meta)
            record["_key"] = upload_key
            existing = chosen.get(month)
            if existing is None or upload_key >= existing["_key"]:
                chosen[month] = record

    records = sorted(chosen.values(), key=lambda r: r["month"])
    for record in records:
        record.pop("_key", None)
    return records


def _record_from_payslip(payslip: dict[str, Any], meta: dict[str, Any]) -> dict[str, Any]:
    earnings = payslip.get("earnings", {}) or {}
    overtime = earnings.get("overtime", []) or []
    totals = payslip.get("totals", {}) or {}
    deductions = payslip.get("deductions", {}) or {}
    overtime_amount = sum(
        e["amount"] for e in overtime if e.get("amount") is not None
    ) if any(e.get("amount") is not None for e in overtime) else None
    return {
        "month": payslip.get("month"),
        "document_id": meta.get("id"),
        "source_type": meta.get("source_type"),
        "gross": _round(totals.get("gross")),
        "net_paid": _round(totals.get("net_paid")),
        "year_to_date_gross": _round(totals.get("year_to_date_gross")),
        "overtime_hours": pipeline.total_overtime_hours(overtime) if overtime else None,
        "overtime_amount": _round(overtime_amount),
        "earnings": {
            "festlohn": _round(pipeline.sum_component(earnings, "festlohn")),
            "schichtzulage": _round(pipeline.sum_component(earnings, "schichtzulage")),
            "schmutzzulage": _round(pipeline.sum_component(earnings, "schmutzzulage")),
            "urlaubsgeld": _round(pipeline.sum_component(earnings, "urlaubsgeld")),
            "overtime": _round(overtime_amount),
        },
        "deductions": {key: _round(deductions.get(key)) for key in
                       ("lohnsteuer", "solidaritaetszuschlag", "kv", "rv", "av", "pv")},
        "mean_confidence": payslip.get("ocr", {}).get("mean_confidence"),
        "warnings": pipeline.warn_missing(payslip),
        "error": payslip.get("error"),
        "employee": payslip.get("employee", {}),
        "employer": payslip.get("employer", {}),
    }


def build_dashboard_payload() -> dict[str, Any]:
    """Assemble the JSON the dashboard renders, aggregated across all uploads."""
    records = collect_month_records()

    def consensus(field_path: tuple[str, str]) -> Any:
        group, key = field_path
        values = [r.get(group, {}).get(key) for r in records]
        return pipeline._consensus(values)

    # Recompute a clean cumulative gross per calendar year from the merged
    # months. This is more reliable for a combined, possibly piecemeal, upload
    # history than trusting each document's own year-to-date figure.
    cumulative_by_year: dict[str, float] = {}
    for record in records:
        year = record["month"][:4]
        if record["gross"] is not None:
            cumulative_by_year[year] = round(
                cumulative_by_year.get(year, 0.0) + record["gross"], 2
            )
            record["cumulative_gross"] = cumulative_by_year[year]
        else:
            record["cumulative_gross"] = cumulative_by_year.get(year)

    def total(field: str) -> float | None:
        values = [r[field] for r in records if r.get(field) is not None]
        return round(sum(values), 2) if values else None

    def deduction_total(key: str) -> float | None:
        values = [r["deductions"][key] for r in records if r["deductions"].get(key) is not None]
        return round(sum(values), 2) if values else None

    gross_values = [r["gross"] for r in records if r["gross"] is not None]
    net_values = [r["net_paid"] for r in records if r["net_paid"] is not None]
    total_gross = round(sum(gross_values), 2) if gross_values else None
    total_net = round(sum(net_values), 2) if net_values else None
    confidences = [r["mean_confidence"] for r in records if r["mean_confidence"] is not None]
    warning_months = sum(1 for r in records if r["warnings"])

    totals = {
        "months": len(records),
        "gross": total_gross,
        "net_paid": total_net,
        "overtime_hours": total("overtime_hours"),
        "overtime_amount": total("overtime_amount"),
        "avg_gross": round(total_gross / len(gross_values), 2) if gross_values else None,
        "avg_net": round(total_net / len(net_values), 2) if net_values else None,
        "net_ratio": round(total_net / total_gross, 4) if total_gross and total_net else None,
        "deductions": {
            key: deduction_total(key)
            for key in ("lohnsteuer", "solidaritaetszuschlag", "kv", "rv", "av", "pv")
        },
        "earnings": {
            key: total_earn
            for key in ("festlohn", "schichtzulage", "schmutzzulage", "urlaubsgeld", "overtime")
            if (total_earn := round(sum(
                r["earnings"][key] for r in records if r["earnings"].get(key) is not None
            ), 2) if any(r["earnings"].get(key) is not None for r in records) else None) is not None
        },
    }
    total_deductions = round(
        sum(v for v in totals["deductions"].values() if v is not None), 2
    ) if any(v is not None for v in totals["deductions"].values()) else None
    totals["deductions_total"] = total_deductions

    return {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "employee": {
            "name": consensus(("employee", "name")),
            "personal_number": consensus(("employee", "personal_number")),
            "social_security_number": consensus(("employee", "social_security_number")),
            "health_insurance": consensus(("employee", "health_insurance")),
            "tax_class": consensus(("employee", "tax_class")),
            "iban": consensus(("employee", "iban")),
        },
        "employer": {
            "name": consensus(("employer", "name")),
            "address": consensus(("employer", "address")),
        },
        "quality": {
            "mean_confidence": round(sum(confidences) / len(confidences), 1) if confidences else None,
            "months_with_warnings": warning_months,
        },
        "totals": totals,
        "months": records,
    }


# --- Background processing ----------------------------------------------------

def resolve_sources(doc_id: str, meta: dict[str, Any]) -> Path | list[Path]:
    """Locate the stored originals to feed the OCR pipeline."""
    directory = doc_dir(doc_id)
    if meta.get("source_type") == "pdf":
        return directory / "original.pdf"
    images = originals_dir(doc_id)
    return sorted(p for p in images.iterdir() if p.is_file())


def run_job(doc_id: str) -> None:
    update_meta(doc_id, status="processing", message=None)

    def on_render(count: int) -> None:
        update_meta(doc_id, pages_total=count, pages_done=0)

    def on_page(item: dict[str, Any]) -> None:
        with _meta_lock:
            current = read_meta(doc_id) or {}
            current["pages_done"] = int(current.get("pages_done") or 0) + 1
            write_private_json(meta_path(doc_id), current)

    try:
        meta = read_meta(doc_id) or {}
        source_type = meta.get("source_type", "pdf")
        sources = resolve_sources(doc_id, meta)
        pipeline.check_dependencies(require_pdf=source_type == "pdf")
        directory = doc_dir(doc_id)
        document = pipeline.process_document(
            sources, directory, dpi=300, output_stem="result",
            on_render=on_render, on_page=on_page,
        )
        # process_document writes result.json + result_summary.csv; give the
        # CSV the canonical name the download route expects.
        produced_csv = directory / "result_summary.csv"
        if produced_csv.exists():
            produced_csv.replace(directory / "summary.csv")
            os.chmod(directory / "summary.csv", 0o600)
        os.chmod(directory / "result.json", 0o600)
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
    def enforce_host() -> Response | None:
        # Defense in depth: reject any request whose Host header is not local
        # (or, in LAN mode, not a private-network address). This blocks
        # DNS-rebinding style access from the public internet.
        host = urlsplit(f"//{request.host}").hostname or ""
        if not host_allowed(host):
            abort(403)
        return None

    @flask_app.before_request
    def require_login() -> Response | None:
        # Loopback access on this Mac is trusted and never prompts. Requests
        # arriving over the LAN must present the shared passcode first.
        if not PASSCODE:
            return None
        host = urlsplit(f"//{request.host}").hostname or ""
        if is_loopback_request(host) or session.get("authed"):
            return None
        # The PWA shell assets and connectivity probe must load before login so
        # the app can install, open offline, and detect when to prompt sign-in.
        if request.endpoint in {"login", "static", "service_worker", "manifest", "api_health"}:
            return None
        return redirect(url_for("login", next=request.full_path))

    @flask_app.after_request
    def security_headers(response: Response) -> Response:
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        # Fully self-contained: only same-origin assets, no external network.
        # manifest-src/worker-src are required for the installable offline PWA.
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; img-src 'self'; style-src 'self'; "
            "script-src 'self'; connect-src 'self'; manifest-src 'self'; "
            "worker-src 'self'; form-action 'self'; "
            "base-uri 'none'; frame-ancestors 'none'"
        )
        return response

    @flask_app.context_processor
    def inject_globals() -> dict[str, Any]:
        host = urlsplit(f"//{request.host}").hostname or ""
        # Only show a logout button when a passcode session is actually in use.
        show_logout = bool(PASSCODE) and not is_loopback_request(host) and bool(session.get("authed"))
        return {"csrf_token": get_csrf_token(), "show_logout": show_logout}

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

    @flask_app.route("/login", methods=["GET", "POST"])
    def login() -> Response | str:
        if not PASSCODE:
            return redirect(url_for("index"))
        target = request.values.get("next") or url_for("index")
        if not target.startswith("/"):  # only allow same-site relative redirects
            target = url_for("index")
        if request.method == "POST":
            require_csrf()
            addr = request.remote_addr or "unknown"
            # Simple throttle: slow down repeated wrong guesses per client.
            last = _failed_logins.get(addr)
            if last and time.time() - last < 1.0:
                time.sleep(1.0)
            submitted = request.form.get("passcode", "")
            if hmac.compare_digest(submitted, PASSCODE):
                session["authed"] = True
                _failed_logins.pop(addr, None)
                return redirect(target)
            _failed_logins[addr] = time.time()
            return render_template("login.html", error="Incorrect passcode.", next=target), 401
        return render_template("login.html", error=None, next=target)

    @flask_app.route("/logout", methods=["POST"])
    def logout() -> Response:
        require_csrf()
        session.pop("authed", None)
        return redirect(url_for("login"))

    @flask_app.route("/")
    def index() -> str:
        return render_template("index.html", documents=list_documents())

    @flask_app.route("/dashboard")
    def dashboard() -> str:
        return render_template("dashboard.html")

    @flask_app.route("/api/dashboard")
    def api_dashboard() -> Response:
        payload = build_dashboard_payload()
        return flask_app.response_class(
            json.dumps(payload, ensure_ascii=False),
            mimetype="application/json",
        )

    def _json(payload: dict[str, Any], status: int = 200) -> Response:
        return flask_app.response_class(
            json.dumps(payload, ensure_ascii=False), status=status,
            mimetype="application/json",
        )

    @flask_app.route("/manifest.webmanifest")
    def manifest() -> Response:
        response = send_file(STATIC_DIR / "manifest.webmanifest",
                             mimetype="application/manifest+json")
        response.headers["Cache-Control"] = "no-cache"
        return response

    @flask_app.route("/service-worker.js")
    def service_worker() -> Response:
        # Served from the root so its scope covers the whole origin.
        response = send_file(STATIC_DIR / "service-worker.js",
                             mimetype="text/javascript")
        response.headers["Service-Worker-Allowed"] = "/"
        response.headers["Cache-Control"] = "no-cache"
        return response

    @flask_app.route("/api/health")
    def api_health() -> Response:
        # Reachable without login so the phone can detect connectivity and
        # decide whether to prompt sign-in before syncing the queue.
        host = urlsplit(f"//{request.host}").hostname or ""
        authed = is_loopback_request(host) or bool(session.get("authed"))
        return _json({"ok": True, "authed": authed})

    @flask_app.route("/api/csrf")
    def api_csrf() -> Response:
        return _json({"csrf_token": get_csrf_token()})

    def _read_upload_blobs() -> list[tuple[str, bytes]]:
        uploads = request.files.getlist("files") or request.files.getlist("pdf")
        uploads = [f for f in uploads if f and f.filename]
        return [(Path(f.filename).name, f.read()) for f in uploads]

    @flask_app.route("/upload", methods=["POST"])
    def upload() -> Response:
        require_csrf()
        try:
            doc_id, _ = create_document_from_blobs(_read_upload_blobs())
        except ValueError as exc:
            abort(400, description=str(exc))
        return redirect(url_for("document", doc_id=doc_id))

    @flask_app.route("/api/upload", methods=["POST"])
    def api_upload() -> Response:
        """Idempotent JSON upload used by the offline queue sync.

        A stable ``client_id`` makes retries safe: if the same id was already
        stored, we return the existing document instead of duplicating it.
        """
        require_csrf()
        client_id = (request.form.get("client_id") or "").strip()
        if client_id and not CLIENT_ID_RE.match(client_id):
            return _json({"error": "Invalid client_id."}, 400)
        if client_id:
            existing = find_doc_by_client_id(client_id)
            if existing:
                return _json({"doc_id": existing, "duplicate": True})
        try:
            doc_id, source_type = create_document_from_blobs(
                _read_upload_blobs(), client_id=client_id or None
            )
        except ValueError as exc:
            return _json({"error": str(exc)}, 400)
        return _json({"doc_id": doc_id, "source_type": source_type})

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
        meta = read_meta(doc_id) or {}
        stem = Path(meta.get("original_filename", doc_id)).stem or doc_id

        if kind in RESULT_DOWNLOADS:
            filename, mimetype = RESULT_DOWNLOADS[kind]
            target = doc_dir(doc_id) / filename
            if not target.is_file() or not resolved_within(PRIVATE_DATA_DIR, target):
                abort(404)
            pretty = {"json": f"{stem}.json", "csv": f"{stem}_summary.csv"}[kind]
            return send_file(target, mimetype=mimetype, as_attachment=True, download_name=pretty)

        if kind == "pdf" and meta.get("source_type") == "pdf":
            target = doc_dir(doc_id) / "original.pdf"
            if not target.is_file() or not resolved_within(PRIVATE_DATA_DIR, target):
                abort(404)
            return send_file(
                target, mimetype="application/pdf", as_attachment=True,
                download_name=f"{stem}.pdf",
            )

        if kind == "images" and meta.get("source_type") == "images":
            payload = build_originals_zip(doc_id)
            if payload is None:
                abort(404)
            return send_file(
                io.BytesIO(payload), mimetype="application/zip", as_attachment=True,
                download_name=f"{stem}_images.zip",
            )

        abort(404)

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


def _lan_ip() -> str | None:
    """Best-effort primary LAN IPv4 for printing a reachable phone URL."""
    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("192.168.255.255", 1))  # no packets sent; picks the route
        return sock.getsockname()[0]
    except OSError:
        return None
    finally:
        sock.close()


def main() -> int:
    if "--setup-cert" in sys.argv[1:]:
        return setup_local_cert()

    port = int(os.environ.get("PAYSLIP_PORT", "5000"))
    env_host = os.environ.get("PAYSLIP_HOST")
    tls = resolve_tls()
    ssl_context = (str(tls[0]), str(tls[1])) if tls else None
    scheme = "https" if ssl_context else "http"

    if LAN_ENABLED:
        # Reachable from other devices (e.g. your phone) on the same network.
        if not PASSCODE:
            print(
                "Refusing to expose payslips on the LAN without a passcode.\n"
                "Set one first, for example:\n"
                "  PAYSLIP_LAN=1 PAYSLIP_PASSCODE='choose-a-strong-passcode' "
                "./.venv/bin/python web_app.py"
            )
            return 2
        host = env_host or "0.0.0.0"
        lan_ip = _lan_ip()
        hostname = local_hostname()
        print(f"Payslip UI listening on {scheme}://{host}:{port}")
        print(f"  On this Mac:     {scheme}://127.0.0.1:{port}")
        if ssl_context:
            print(f"  From your phone: {scheme}://{hostname}:{port}  (install as an app; passcode required)")
        elif lan_ip:
            print(f"  From your phone: {scheme}://{lan_ip}:{port}  (same Wi-Fi, passcode required)")
        print("  A passcode is required for network access; loopback is trusted.")
        if not ssl_context:
            print(
                "  Tip: installing the offline app on iPhone needs HTTPS. Run\n"
                "       ./.venv/bin/python web_app.py --setup-cert  to enable it."
            )
    else:
        host = env_host or "127.0.0.1"
        if host not in ALLOWED_HOSTS:
            print(f"Refusing to bind to non-local host '{host}'. Use PAYSLIP_LAN=1 for LAN access.")
            return 2
        print(f"Private payslip UI running at {scheme}://{host}:{port}  (local only)")

    print("Uploaded files are stored under:", PRIVATE_DATA_DIR)
    app_wsgi.run(
        host=host, port=port, debug=False, use_reloader=False, ssl_context=ssl_context
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
