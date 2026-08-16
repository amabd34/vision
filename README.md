# German Payslip OCR

Extract structured data from scanned German payslips — either an image-only PDF
or photos of your payslips. Each page is preprocessed, OCRed with German
Tesseract data, and written to structured JSON plus a semicolon-delimited CSV
summary.

Two interfaces share the same offline OCR pipeline:

- A command-line tool (`app.py`)
- A private, local-only web UI (`web_app.py`) with uploads and a payroll
  dashboard that aggregates every payslip you add

Supported inputs: a single image-only PDF, or one/more page images
(JPG, PNG, WEBP, TIFF, HEIC). Multiple images are treated as ordered pages of
one document.

## Install

Python 3.10 or newer is recommended.

```bash
sudo apt update
sudo apt install tesseract-ocr tesseract-ocr-deu poppler-utils
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

On macOS:

```bash
brew install tesseract tesseract-lang poppler
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

HEIC/HEIF photos (the iPhone default) are supported through the `pillow-heif`
package, which is included in `requirements.txt`.

## Web UI (private, local only)

Start the browser interface:

```bash
./.venv/bin/python web_app.py
```

Then open `http://127.0.0.1:5000` in your browser. Upload a PDF or one/more
photos of a payslip; they are OCRed on this machine and the extracted months,
downloads (JSON, CSV, and the original PDF or an images ZIP), and a permanent
delete button appear on the document page.

### Dashboard

The dashboard at `http://127.0.0.1:5000/dashboard` aggregates every completed
upload into one payroll overview. It opens with a **Latest month** highlight —
your most recent payslip's gross, net, deductions, overtime, and full
earnings/deduction breakdown, with a link to the source document — followed by
an all-time overview: gross vs net trends, cumulative gross, overtime, earnings
composition, deduction breakdown, and a full monthly table with summary cards.
If the same payroll month is uploaded more than once, the newest upload is used.
All charts are drawn locally with inline SVG — no charting CDN and no network
access.

Privacy properties:

- The server binds only to `127.0.0.1` and rejects any non-local `Host` header,
  so it is not reachable from other devices or the internet.
- Uploads and results are stored under `private_data/<id>/` with owner-only
  permissions (`0700` directories, `0600` files). This folder is git-ignored.
- No content is ever sent to any external service; there are no CDNs, fonts, or
  analytics. Files remain until you delete them.
- Security relies on your macOS user account and FileVault. Anyone with access
  to your unlocked account can read these files, so keep FileVault enabled.

Optional environment variables: `PAYSLIP_PORT` (default `5000`). By default the
host is fixed to loopback and will refuse to bind to a non-local address.

### Access from your phone (same Wi-Fi)

You can reach the app from another device on your local network — for example
your iPhone. Because your payslips are sensitive, LAN access **requires a
passcode**: the server refuses to expose them on the network without one.

```bash
PAYSLIP_LAN=1 PAYSLIP_PORT=8000 PAYSLIP_PASSCODE='choose-a-strong-passcode' \
  ./.venv/bin/python web_app.py
```

On startup it prints the exact address to open on your phone, e.g.
`http://192.168.178.22:8000`. The first time a networked device connects it must
enter the passcode; access from this Mac over loopback (`127.0.0.1`) stays
trusted and is never prompted.

Notes and safeguards:

- Port `5000` is used by macOS AirPlay Receiver, so pick another port such as
  `8000` for LAN use (or disable *AirPlay Receiver* in System Settings).
- Requests are only accepted from loopback and private-network addresses;
  public hostnames are always rejected (anti DNS-rebinding).
- Your Mac and phone must be on the same Wi-Fi. Traffic is plain HTTP on your
  local network, so only enable this on a network you trust.
- Anyone on your Wi-Fi who has the passcode can view your payslips, so choose a
  strong passcode and keep it private.

### Install the offline app on your iPhone

The web UI can be installed on your iPhone as an app that opens even while your
Mac is off. You can select payslip photos while offline; they are stored on the
phone and upload themselves the next time you open the app with the Mac
reachable. iOS has no true background sync, so uploads are retried when the app
launches, returns to the foreground, or the network comes back, plus a **Sync
now** button.

Installing requires HTTPS (iOS only enables service workers in a secure
context). A one-time local certificate makes this work without any cloud
service.

1. Create a trusted local certificate (uses [`mkcert`](https://github.com/FiloSottile/mkcert)):

   ```bash
   brew install mkcert nss
   ./.venv/bin/python web_app.py --setup-cert
   ```

   This writes `cert.pem`, `key.pem`, and a public `rootCA.pem` into
   `private_data/tls/` (git-ignored, owner-only). Only the public `rootCA.pem`
   is meant to leave the Mac — the CA **private** key is never copied.

2. Trust the CA on the iPhone (one time): AirDrop `private_data/tls/rootCA.pem`
   to the phone, then *Settings → General → VPN & Device Management* to install
   the profile, and enable it under *Settings → General → About → Certificate
   Trust Settings*.

3. Start the app for LAN access (HTTPS is used automatically once the
   certificate exists):

   ```bash
   PAYSLIP_LAN=1 PAYSLIP_PORT=8000 PAYSLIP_PASSCODE='choose-a-strong-passcode' \
     ./.venv/bin/python web_app.py
   ```

   It prints an `https://<your-mac-name>.local:8000` address. Open it in Safari,
   enter the passcode, then use *Share → Add to Home Screen*.

Using the offline queue:

- Selecting files always saves them on the phone first, then uploads. If the Mac
  is unreachable they stay queued (with a pending count and per-item status).
- Each queued item carries a stable client id, so retries never create duplicate
  documents — if a response is lost, the next attempt is recognized as the same
  upload. A phone-side copy is deleted only after the Mac confirms it stored it.
- If your login expired while offline, the queue shows **Sign in to sync**
  without dropping any queued files.
- The dashboard keeps a labelled snapshot of the last data it loaded, so it can
  be viewed offline; an **Offline** badge and the saved timestamp make clear it
  is a saved copy, not live server data.
- **Clear offline data** on the upload page removes every queued file and the
  cached snapshot from the phone.

Privacy note for the phone copy: queued payslip images and the dashboard
snapshot are stored in app-scoped storage on the iPhone and are protected by iOS
device encryption, but they are still private payroll data kept on the phone
until they upload or you clear them. TLS keeps LAN traffic encrypted, and public
hostnames are still rejected.

## Command line

```bash
# A single image-only PDF
python app.py /path/to/payslips.pdf

# One or more page images, in page order
python app.py page1.jpg page2.jpg page3.png
```

By default, files are created in a `<name>_extracted` directory beside the first
input:

- `<name>.json`: all structured values, OCR confidence, and complete raw OCR
  text for every page
- `<name>_summary.csv`: month, gross/net totals, overtime, and earnings
  components; UTF-8 with BOM and `;` separator for German Excel

Useful options:

```bash
python app.py payslips.pdf --output-dir results --keep-images
python app.py payslips.pdf --dpi 400 --tesseract-config "--oem 3 --psm 6"
```

Use `python app.py --help` for all options. A PDF and image files cannot be
mixed in one run. Missing or unreadable fields are stored as JSON `null`;
processing continues and a warning is printed. Earnings that do not occur on a
page are `null`, while overtime is an empty list.

## Tests

The test suite has no third-party dependencies and drives the pipeline plus the
Flask app end to end (image ingestion, grouped photos, PDF regression, dashboard
aggregation, duplicate-month handling, private file permissions, and the offline
PWA: manifest/service-worker delivery, security headers, idempotent upload
retries, and cache privacy exclusions):

```bash
./.venv/bin/python tests/test_app.py
```

OCR is probabilistic. For payroll or legal use, review the JSON values against
the original scans. The `ocr.raw_text` field preserves all recognized text for
manual checking and parser improvements.
