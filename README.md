# German Payslip OCR

Extract structured data from scanned, image-only German payslip PDFs. Each page
is rendered at 300 DPI, preprocessed, OCRed with German Tesseract data, and
written to structured JSON plus a semicolon-delimited CSV summary.

Two interfaces share the same offline OCR pipeline:

- A command-line tool (`app.py`)
- A private, local-only web UI (`web_app.py`) for uploading PDFs from a browser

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

## Web UI (private, local only)

Start the browser interface:

```bash
./.venv/bin/python web_app.py
```

Then open `http://127.0.0.1:5000` in your browser. Upload a PDF; it is OCRed on
this machine and the extracted months, downloads (JSON, CSV, original PDF), and
a permanent delete button appear on the document page.

Privacy properties:

- The server binds only to `127.0.0.1` and rejects any non-local `Host` header,
  so it is not reachable from other devices or the internet.
- Uploads and results are stored under `private_data/<id>/` with owner-only
  permissions (`0700` directories, `0600` files). This folder is git-ignored.
- No content is ever sent to any external service; there are no CDNs, fonts, or
  analytics. Files remain until you delete them.
- Security relies on your macOS user account and FileVault. Anyone with access
  to your unlocked account can read these files, so keep FileVault enabled.

Optional environment variables: `PAYSLIP_PORT` (default `5000`). The host is
fixed to loopback and will refuse to bind to a non-local address.

## Command line

```bash
python app.py /path/to/payslips.pdf
```

By default, files are created in a `<pdf-name>_extracted` directory beside the
input PDF:

- `<pdf-name>.json`: all structured values, OCR confidence, and complete raw
  OCR text for every page
- `<pdf-name>_summary.csv`: month, gross/net totals, overtime, and earnings
  components; UTF-8 with BOM and `;` separator for German Excel

Useful options:

```bash
python app.py payslips.pdf --output-dir results --keep-images
python app.py payslips.pdf --dpi 400 --tesseract-config "--oem 3 --psm 6"
```

Use `python app.py --help` for all options. Missing or unreadable fields are
stored as JSON `null`; processing continues and a warning is printed. Earnings
that do not occur on a page are `null`, while overtime is an empty list.

OCR is probabilistic. For payroll or legal use, review the JSON values against
the original scans. The `ocr.raw_text` field preserves all recognized text for
manual checking and parser improvements.
