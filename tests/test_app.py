#!/usr/bin/env python3
"""End-to-end tests for the payslip OCR pipeline and private web app.

Runs without any third-party test framework: execute directly with

    ./.venv/bin/python tests/test_app.py

The tests build synthetic German payslip images on the fly, so they exercise
real OCR (Tesseract + optional HEIF) and the full Flask upload/dashboard flow
using an isolated temporary private-data directory. Nothing touches the real
``private_data`` folder.
"""

from __future__ import annotations

import io
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

# Import the package under test from the repository root.
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from PIL import Image, ImageDraw, ImageFont  # noqa: E402


PASSED = 0


def check(condition: bool, label: str) -> None:
    global PASSED
    if not condition:
        raise AssertionError(f"FAILED: {label}")
    PASSED += 1
    print(f"ok - {label}")


def _font(size: int) -> ImageFont.ImageFont:
    for path in (
        "/System/Library/Fonts/Supplemental/Arial.ttf",
        "/Library/Fonts/Arial.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ):
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                pass
    return ImageFont.load_default()


def make_payslip_image(month_line: str, gross: str, net: str, overtime: str | None = None) -> Image.Image:
    lines = [
        "Kollinger Metallbau GmbH*Memminger Straße 17*87749 Hawangen",
        f"Abrechnung der Brutto/Netto-Bezüge für {month_line}",
        "Personal-Nr. Geburtsdatum StKl",
        "00221 030498 1",
        "SV-Nummer Krankenkasse",
        "21030498A025 BARMER",
        "Amer Abdulai",
        "Benninger Str. 44",
        "87700 Memmingen",
        "1030 Schichtzulage FS/SS Std 174,00 1,00 L L J 174,00",
        "1040 Schmutzzulage Std 200,00 1,00 L L J 200,00",
    ]
    if overtime:
        lines.append(f"1200 Überstundenzuschlag, 25% Std {overtime} 17,00 25,00 L L J 150,00")
        lines.append(f"1300 Überstd.grundverg.+ FLA (25%) Std {overtime} 17,00 L L J 400,00")
    lines += [
        "2020 Festlohn L L J 2.824,14",
        "Steuerrechtliche Abzüge",
        "L 3.238,39 351,16 351,16",
        "SV-rechtliche Abzüge",
        "L 3238,39 289,67 301,17 42,10 77,72 710,66",
        "Netto-Verdienst",
        f"Gesamt-Brutto {gross}",
        f"Auszahlungsbetrag {net}",
        "Konto DE69 7314 0046 0730 1427 00",
    ]
    image = Image.new("RGB", (1240, 1000), "white")
    draw = ImageDraw.Draw(image)
    font = _font(21)
    y = 18
    for line in lines:
        draw.text((45, y), line, fill="black", font=font)
        y += 30
    return image


def test_pure_functions() -> None:
    import app

    check(app.parse_german_number("2.824,14 €") == 2824.14, "parse German money")
    check(app.parse_german_number("123,45-") == -123.45, "parse trailing-minus")
    check(app.extract_month(["Abrechnung der Brutto/Netto-Bezüge für Juli 2026"]) == "2026-07",
          "month from DATEV title")

    # File signature sniffing (independent of the client-supplied filename).
    import web_app
    check(web_app.sniff_upload_kind(b"%PDF-1.7 xxxxxxxx") == "pdf", "sniff PDF")
    check(web_app.sniff_upload_kind(b"\xff\xd8\xff\xe0xxxxxxxx") == "image", "sniff JPEG")
    check(web_app.sniff_upload_kind(b"\x89PNG\r\n\x1a\nxxxx") == "image", "sniff PNG")
    check(web_app.sniff_upload_kind(b"hello world text!") is None, "sniff rejects text")

    # classify_inputs requires existing files; validate the error paths.
    try:
        app.classify_inputs([Path("/does/not/exist.jpg")])
        raised = False
    except ValueError:
        raised = True
    check(raised, "classify_inputs rejects missing files")


def test_web_flow() -> None:
    import app
    import web_app

    client = web_app.app_wsgi.test_client()

    def token() -> str:
        page = client.get("/").data
        return re.search(rb'name="csrf_token" value="([0-9a-f]+)"', page).group(1).decode()

    def upload(paths: list[Path]) -> str:
        data = {"csrf_token": token(),
                "files": [(open(p, "rb"), p.name) for p in paths]}
        resp = client.post("/upload", data=data, content_type="multipart/form-data")
        check(resp.status_code == 302, f"upload accepted ({[p.name for p in paths]})")
        return resp.headers["Location"].rsplit("/", 1)[-1]

    def wait(doc_id: str) -> dict:
        for _ in range(120):
            status = json.loads(client.get(f"/status/{doc_id}").data)
            if status["status"] in ("done", "error"):
                return status
            time.sleep(0.5)
        return status

    tmp = Path(tempfile.mkdtemp(prefix="payslip_tests_"))

    # Page loads
    check(client.get("/").status_code == 200, "index page loads")
    check(client.get("/dashboard").status_code == 200, "dashboard page loads")
    check(client.get("/static/dashboard.js").status_code == 200, "dashboard.js served")

    # Single JPG image
    jpg = tmp / "sep.jpg"
    make_payslip_image("September 2026", "2.824,14", "1.945,22", overtime="20,00").save(jpg, "JPEG", quality=92)
    id_single = upload([jpg])
    check(wait(id_single)["status"] == "done", "single image processed")
    meta = web_app.read_meta(id_single)
    check(meta["source_type"] == "images", "single image tagged as images")
    check(meta["summary"][0]["month"] == "2026-09", "single image month detected")
    zip_resp = client.get(f"/download/{id_single}/images")
    check(zip_resp.status_code == 200 and zip_resp.data[:2] == b"PK", "images ZIP download")

    # Owner-only permissions on stored originals
    originals = web_app.originals_dir(id_single)
    modes = {oct(os.stat(p).st_mode & 0o777) for p in originals.iterdir()}
    check(modes == {"0o600"}, "stored images are 0600")
    check(oct(os.stat(web_app.doc_dir(id_single)).st_mode & 0o777) == "0o700", "doc dir is 0700")

    # Grouped multi-image document
    a = tmp / "okt.png"
    b = tmp / "nov.png"
    make_payslip_image("Oktober 2026", "2.900,00", "2.000,00").save(a, "PNG")
    make_payslip_image("November 2026", "3.100,00", "2.100,00").save(b, "PNG")
    id_group = upload([a, b])
    check(wait(id_group)["status"] == "done", "grouped images processed")
    meta = web_app.read_meta(id_group)
    check(meta["file_count"] == 2 and len(meta["summary"]) == 2, "grouped images -> two pages")

    # Mixed PDF + image is rejected
    mixed = client.post(
        "/upload",
        data={"csrf_token": token(), "files": [(open(jpg, "rb"), "x.jpg"), (io.BytesIO(b"%PDF-1.4 fake"), "y.pdf")]},
        content_type="multipart/form-data",
    )
    check(mixed.status_code == 400, "mixed PDF+image rejected")

    # Non-payslip binary rejected by signature sniff
    bad = client.post(
        "/upload",
        data={"csrf_token": token(), "files": [(io.BytesIO(b"not an image or pdf"), "note.txt")]},
        content_type="multipart/form-data",
    )
    check(bad.status_code == 400, "unsupported file rejected")

    # Dashboard aggregation includes the new months
    payload = json.loads(client.get("/api/dashboard").data)
    months = {m["month"] for m in payload["months"]}
    check({"2026-09", "2026-10", "2026-11"} <= months, "dashboard includes new months")
    check(payload["totals"]["net_ratio"] is not None, "dashboard computes net ratio")

    # Duplicate month: newest upload wins
    okt_v2 = tmp / "okt_v2.png"
    make_payslip_image("Oktober 2026", "2.900,00", "8.888,00").save(okt_v2, "PNG")
    id_dup = upload([okt_v2])
    wait(id_dup)
    payload = json.loads(client.get("/api/dashboard").data)
    okt = [m for m in payload["months"] if m["month"] == "2026-10"]
    check(len(okt) == 1, "duplicate month collapses to one entry")
    check(okt[0]["document_id"] == id_dup, "newest upload wins for duplicate month")
    check(okt[0]["net_paid"] == 8888.0, "newest upload's values are used")

    # Clean up everything this test created.
    for doc_id in (id_single, id_group, id_dup):
        client.post(f"/delete/{doc_id}", data={"csrf_token": token()})
        check(not web_app.doc_dir(doc_id).exists(), f"deleted {doc_id[:8]}")


def test_pwa_offline_queue() -> None:
    """Installable shell delivery, idempotent sync API, and privacy exclusions."""
    import web_app

    client = web_app.app_wsgi.test_client()

    def token() -> str:
        page = client.get("/").data
        return re.search(rb'name="csrf_token" value="([0-9a-f]+)"', page).group(1).decode()

    # --- Installable app shell delivery --------------------------------------
    manifest = client.get("/manifest.webmanifest")
    check(manifest.status_code == 200, "manifest served")
    check("application/manifest+json" in manifest.headers.get("Content-Type", ""),
          "manifest content type")
    man = json.loads(manifest.data)
    check(man.get("scope") == "/" and man.get("start_url") == "/", "manifest scope/start_url")
    check(len(man.get("icons", [])) >= 2, "manifest lists icons")

    sw = client.get("/service-worker.js")
    check(sw.status_code == 200, "service worker served")
    check(sw.headers.get("Service-Worker-Allowed") == "/", "service worker root scope header")

    for asset in ("/static/app.js", "/static/idb.js", "/static/queue.js",
                  "/static/icons/icon-192.png", "/static/icons/apple-touch-icon-180.png"):
        check(client.get(asset).status_code == 200, f"shell asset served: {asset}")

    # --- Security headers allow the PWA without loosening the sandbox --------
    csp = client.get("/").headers.get("Content-Security-Policy", "")
    check("manifest-src 'self'" in csp, "CSP allows same-origin manifest")
    check("worker-src 'self'" in csp, "CSP allows same-origin worker")
    check("default-src 'none'" in csp and "'unsafe-inline'" not in csp,
          "CSP stays locked down")

    # --- Connectivity/auth probe and CSRF refresh ----------------------------
    health = json.loads(client.get("/api/health").data)
    check(health.get("ok") is True and health.get("authed") is True,
          "health reports reachable + authed on loopback")
    csrf = json.loads(client.get("/api/csrf").data)["csrf_token"]
    check(bool(csrf), "csrf endpoint returns a token")

    # --- Idempotent upload used by the offline queue -------------------------
    tmp = Path(tempfile.mkdtemp(prefix="payslip_queue_"))
    png = tmp / "dec.png"
    make_payslip_image("Dezember 2026", "3.000,00", "2.050,00").save(png, "PNG")

    def api_upload(client_id: str) -> tuple[int, dict]:
        data = {"client_id": client_id, "csrf_token": token(),
                "files": [(open(png, "rb"), "dec.png")]}
        resp = client.post("/api/upload", data=data, content_type="multipart/form-data")
        return resp.status_code, json.loads(resp.data)

    cid = "queue-client-abcdef01"
    s1, j1 = api_upload(cid)
    check(s1 == 200 and "doc_id" in j1, "api upload accepted")
    s2, j2 = api_upload(cid)
    check(s2 == 200 and j2.get("duplicate") is True and j2["doc_id"] == j1["doc_id"],
          "repeat client_id is idempotent (no duplicate document)")
    sbad, jbad = api_upload("short")
    check(sbad == 400 and "error" in jbad, "invalid client_id rejected")

    # find_doc_by_client_id backs the idempotency guarantee
    check(web_app.find_doc_by_client_id(cid) == j1["doc_id"], "client_id lookup finds the document")

    client.post(f"/delete/{j1['doc_id']}", data={"csrf_token": token()})
    check(not web_app.doc_dir(j1["doc_id"]).exists(), "queue test document cleaned up")

    # --- Privacy: the service worker must never cache sensitive endpoints ----
    sw_src = (ROOT / "static" / "service-worker.js").read_text(encoding="utf-8")
    for guarded in ("/api/", "/status/", "/download/", "/upload", "/login", "/logout", "/delete"):
        check(guarded in sw_src, f"service worker excludes {guarded} from caching")
    check("private_data" not in sw_src, "service worker never references private storage")
    # Precache list must only hold static app-shell assets, never an
    # authenticated navigation (like "/", "/dashboard", or a document route).
    shell_block = sw_src.split("SHELL_ASSETS")[1].split("]")[0]
    precached = re.findall(r'"([^"]+)"', shell_block)
    check(bool(precached), "shell precache list parsed")
    check(all(p.startswith("/static/") or p == "/manifest.webmanifest" for p in precached),
          "shell precache holds only static assets, no private navigations")


LAN_TEST_SNIPPET = """
import os, re, tempfile
from pathlib import Path
os.environ["PAYSLIP_LAN"] = "1"
os.environ["PAYSLIP_PASSCODE"] = "test-passcode-xyz"
os.environ["PAYSLIP_PORT"] = "5098"
import web_app
sandbox = Path(tempfile.mkdtemp(prefix="payslip_lan_"))
web_app.PRIVATE_DATA_DIR = sandbox
web_app.SECRET_KEY_FILE = sandbox / ".secret_key"
web_app.ensure_private_root()
web_app.app_wsgi.config["SECRET_KEY"] = web_app.load_or_create_secret_key()
c = web_app.app_wsgi.test_client()
LAN = {"Host": "192.168.50.10:5098"}
assert c.get("/").status_code == 200, "loopback trusted"
r = c.get("/dashboard", headers=LAN)
assert r.status_code == 302 and "/login" in r.headers["Location"], "LAN requires login"
# PWA shell + probe must load before login so the app can install/open offline.
assert c.get("/manifest.webmanifest", headers=LAN).status_code == 200, "manifest pre-login"
assert c.get("/service-worker.js", headers=LAN).status_code == 200, "service worker pre-login"
import json as _json
h = _json.loads(c.get("/api/health", headers=LAN).data)
assert h["ok"] is True and h["authed"] is False, "health pre-login reports not authed on LAN"
page = c.get("/login", headers=LAN).data
tok = re.search(rb'name="csrf_token" value="([0-9a-f]+)"', page).group(1).decode()
assert c.post("/login", headers=LAN, data={"csrf_token": tok, "passcode": "wrong"}).status_code == 401
assert c.post("/login", headers=LAN, data={"csrf_token": tok, "passcode": "test-passcode-xyz"}).status_code == 302
assert c.get("/dashboard", headers=LAN).status_code == 200, "LAN allowed after login"
assert c.get("/", headers={"Host": "evil.example.com"}).status_code == 403, "public host rejected"
print("LAN_OK")
"""


def test_lan_passcode() -> None:
    # LAN mode is decided from env at import time, so exercise it in a fresh
    # interpreter to avoid disturbing the loopback tests above.
    import subprocess

    result = subprocess.run(
        [sys.executable, "-c", LAN_TEST_SNIPPET],
        capture_output=True, text=True, cwd=str(ROOT),
    )
    check("LAN_OK" in result.stdout, "LAN passcode gate (login required, wrong rejected, public blocked)")
    if "LAN_OK" not in result.stdout:
        print(result.stdout)
        print(result.stderr)


def main() -> int:
    # Redirect the web app's private storage to a throwaway directory so tests
    # never read or write the user's real payslips.
    sandbox = Path(tempfile.mkdtemp(prefix="payslip_private_"))
    os.environ["PAYSLIP_PORT"] = "5099"

    import web_app  # noqa: F401  (import first so we can rebind its paths)
    web_app.PRIVATE_DATA_DIR = sandbox
    web_app.SECRET_KEY_FILE = sandbox / ".secret_key"
    web_app.ensure_private_root()
    web_app.app_wsgi.config["SECRET_KEY"] = web_app.load_or_create_secret_key()

    test_pure_functions()
    test_web_flow()
    test_pwa_offline_queue()
    test_lan_passcode()
    print(f"\nAll {PASSED} checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
