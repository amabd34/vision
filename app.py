#!/usr/bin/env python3
"""OCR and structure German scanned payslips from a PDF or images."""

from __future__ import annotations

import argparse
import csv
import json
import re
import shutil
import sys
import tempfile
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Iterable

import pytesseract
from pdf2image import convert_from_path
from PIL import Image, ImageEnhance, ImageFilter, ImageOps
from pytesseract import Output

# HEIC/HEIF is what iPhones produce. Pillow cannot read it on its own, so we
# register the optional decoder when it is installed. Absence is not fatal:
# every other format still works and we surface a clear error only if someone
# actually uploads a HEIC file without the decoder present.
try:
    import pillow_heif

    pillow_heif.register_heif_opener()
    HEIF_SUPPORTED = True
except Exception:  # pragma: no cover - depends on the optional dependency
    HEIF_SUPPORTED = False

# Raster page inputs we accept in addition to PDF. Each image is one page.
IMAGE_SUFFIXES = {
    ".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff", ".bmp", ".heic", ".heif",
}


GERMAN_MONTHS = {
    "januar": 1, "februar": 2, "maerz": 3, "märz": 3, "april": 4,
    "mai": 5, "juni": 6, "juli": 7, "august": 8, "september": 9,
    "oktober": 10, "november": 11, "dezember": 12,
}
MONEY_RE = re.compile(
    r"(?<![\d/])[-−]?\s*(?:\d{1,3}(?:[.\s]\d{3})+|\d+)[,.]\d{2}-?(?!\d)"
)
DATE_RE = r"\d{1,2}[./-]\d{1,2}[./-](?:\d{2}|\d{4})"


@dataclass
class OCRResult:
    text: str
    lines: list[str]
    mean_confidence: float | None


def normalize_for_matching(value: str) -> str:
    """Create a lowercase ASCII-ish form while keeping useful punctuation."""
    value = value.replace("ß", "ss").replace("−", "-")
    value = unicodedata.normalize("NFKD", value)
    return "".join(c for c in value if not unicodedata.combining(c)).lower()


def clean_ocr_text(value: str) -> str:
    return re.sub(r"[ \t]+", " ", value).strip(" |:\t")


def parse_german_number(value: str | None) -> float | None:
    """Parse German money/decimal notation without silently guessing integers."""
    if not value:
        return None
    cleaned = value.strip().replace("€", "").replace("EUR", "")
    cleaned = cleaned.replace("−", "-").replace(" ", "")
    trailing_minus = cleaned.endswith("-")
    cleaned = cleaned.rstrip("-").replace(".", "").replace(",", ".")
    try:
        number = Decimal(cleaned)
        if trailing_minus:
            number = -number
        return float(number)
    except InvalidOperation:
        return None


def money_values(line: str) -> list[float]:
    values: list[float] = []
    for match in MONEY_RE.finditer(line):
        parsed = parse_german_number(match.group())
        if parsed is not None:
            values.append(parsed)
    return values


def preprocess_image(image: Image.Image) -> Image.Image:
    """Improve contrast while retaining the resolution needed for small tables."""
    gray = ImageOps.grayscale(image)
    gray = ImageOps.autocontrast(gray, cutoff=1)
    gray = ImageEnhance.Contrast(gray).enhance(1.35)
    return gray.filter(ImageFilter.SHARPEN)


def run_ocr(image: Image.Image, config: str) -> OCRResult:
    data = pytesseract.image_to_data(
        image, lang="deu", config=config, output_type=Output.DICT
    )
    grouped: dict[tuple[int, int, int, int], list[str]] = {}
    confidences: list[float] = []
    token_count = len(data["text"])
    for index in range(token_count):
        token = clean_ocr_text(data["text"][index])
        if not token:
            continue
        key = (
            data["page_num"][index],
            data["block_num"][index],
            data["par_num"][index],
            data["line_num"][index],
        )
        grouped.setdefault(key, []).append(token)
        try:
            confidence = float(data["conf"][index])
            if confidence >= 0:
                confidences.append(confidence)
        except (TypeError, ValueError):
            pass

    lines = [clean_ocr_text(" ".join(words)) for words in grouped.values()]
    mean = round(sum(confidences) / len(confidences), 1) if confidences else None
    return OCRResult("\n".join(lines), lines, mean)


def matching_lines(lines: Iterable[str], patterns: Iterable[str]) -> list[str]:
    compiled = [re.compile(pattern, re.IGNORECASE) for pattern in patterns]
    return [
        line for line in lines
        if any(pattern.search(normalize_for_matching(line)) for pattern in compiled)
    ]


def value_after_label(
    lines: list[str], patterns: Iterable[str], value_pattern: str
) -> str | None:
    label_patterns = [re.compile(pattern, re.IGNORECASE) for pattern in patterns]
    value_re = re.compile(value_pattern, re.IGNORECASE)
    for index, line in enumerate(lines):
        normalized = normalize_for_matching(line)
        if not any(pattern.search(normalized) for pattern in label_patterns):
            continue
        match = value_re.search(line)
        if match:
            return clean_ocr_text(match.group(1) if match.groups() else match.group())
        if index + 1 < len(lines):
            match = value_re.search(lines[index + 1])
            if match:
                return clean_ocr_text(
                    match.group(1) if match.groups() else match.group()
                )
    return None


def extract_labeled_text(
    lines: list[str], labels: Iterable[str], max_words: int = 8
) -> str | None:
    label_res = [re.compile(label, re.IGNORECASE) for label in labels]
    for index, line in enumerate(lines):
        normalized = normalize_for_matching(line)
        for label_re in label_res:
            match = label_re.search(normalized)
            if not match:
                continue
            # Positions remain close enough after accent normalization for labels.
            remainder = clean_ocr_text(line[match.end():])
            remainder = re.sub(r"^[\s:;|.-]+", "", remainder)
            if remainder and len(remainder.split()) <= max_words:
                return remainder
            if index + 1 < len(lines):
                candidate = clean_ocr_text(lines[index + 1])
                if candidate and len(candidate.split()) <= max_words:
                    return candidate
    return None


def extract_month(lines: list[str]) -> str | None:
    text = "\n".join(lines)
    normalized = normalize_for_matching(text)
    # DATEV prints the payroll period as a German month name in the title and
    # a later issue date (for example 06.11.2025). Prefer the explicit period;
    # treating the issue date as MM/YYYY shifts every payslip by one month.
    title_match = re.search(
        r"brutto\s*/?\s*netto[^\n]{0,40}\bfur\s+"
        r"([a-z]+)\s+(20\d{2})",
        normalized,
        re.IGNORECASE,
    )
    if title_match:
        month = GERMAN_MONTHS.get(title_match.group(1))
        if month:
            return f"{int(title_match.group(2)):04d}-{month:02d}"

    for name, month in GERMAN_MONTHS.items():
        match = re.search(
            rf"\b{re.escape(normalize_for_matching(name))}\s+(20\d{{2}})\b",
            normalized,
        )
        if match:
            return f"{int(match.group(1)):04d}-{month:02d}"

    numeric_patterns = [
        r"(?:abrechnungs(?:monat|zeitraum)|monat)\D{0,15}(0?[1-9]|1[0-2])"
        r"\s*[./-]\s*(20\d{2})",
    ]
    for pattern in numeric_patterns:
        match = re.search(pattern, normalized, re.IGNORECASE)
        if match:
            return f"{int(match.group(2)):04d}-{int(match.group(1)):02d}"
    return None


def extract_employer(lines: list[str]) -> dict[str, Any]:
    company_index = next(
        (
            index for index, line in enumerate(lines)
            if re.search(r"\b(?:gmbh|ag|kg|ohg|ug)\b", normalize_for_matching(line))
        ),
        None,
    )
    if company_index is None:
        return {"name": None, "address": None}
    company_line = clean_ocr_text(lines[company_index])
    # DATEV's return-address line uses asterisks as separators.
    parts = [clean_ocr_text(part) for part in company_line.split("*") if clean_ocr_text(part)]
    name = parts[0]
    address_parts: list[str] = []
    if len(parts) > 1:
        address_parts.append(parts[1])
    if len(parts) > 2:
        city = re.match(r"(\d{5}\s+[A-Za-zÀ-ÖØ-öø-ÿ .-]+)", parts[2])
        address_parts.append(clean_ocr_text(city.group(1)) if city else parts[2])
    for line in lines[company_index + 1:company_index + 4]:
        if re.search(r"\b\d{5}\b", line) or re.search(
            r"(strasse|straße|str\.|weg|platz|allee)\b", normalize_for_matching(line)
        ):
            address_parts.append(clean_ocr_text(line))
    return {"name": name, "address": ", ".join(address_parts) or None}


def extract_employee_name(lines: list[str]) -> str | None:
    labeled = extract_labeled_text(
        lines,
        [r"arbeitnehmer", r"mitarbeiter", r"beschaftigte(?:r|n)?", r"name[,/\s]+vorname"],
        6,
    )
    if labeled:
        return labeled
    # In DATEV forms the unlabelled employee name is immediately followed by
    # the street and postal address.
    for index in range(len(lines) - 1):
        name = clean_ocr_text(lines[index])
        next_line = normalize_for_matching(lines[index + 1])
        if (
            re.fullmatch(r"[A-Za-zÀ-ÖØ-öø-ÿ' -]{4,60}", name)
            and len(name.split()) in {2, 3, 4}
            and re.search(r"(strasse|str\.?|weg|platz|allee)\b", next_line)
        ):
            return name
    return None


def extract_compact_date(lines: list[str]) -> str | None:
    for index, line in enumerate(lines):
        if "geburtsdatum" not in normalize_for_matching(line):
            continue
        for candidate in lines[index:index + 2]:
            match = re.search(r"\b(\d{2})(\d{2})(\d{2})\b", candidate)
            if match:
                day, month, year = map(int, match.groups())
                if 1 <= day <= 31 and 1 <= month <= 12:
                    return f"{day:02d}.{month:02d}.{1900 + year:04d}"
    return None


def extract_social_security_number(lines: list[str]) -> str | None:
    for line in lines:
        compact = re.sub(r"[^A-Z0-9]", "", line.upper())
        match = re.search(r"(\d{8}[A-Z]\d{3})", compact)
        if match:
            return match.group(1)
    return None


def extract_health_insurance(lines: list[str]) -> str | None:
    for index, line in enumerate(lines):
        if "krankenkasse" not in normalize_for_matching(line):
            continue
        for candidate in lines[index:index + 2]:
            match = re.search(r"\b([A-ZÄÖÜ]{4,}(?:\s+[A-ZÄÖÜ]{3,})?)\b", candidate)
            if match and normalize_for_matching(match.group(1)) != "krankenkasse":
                return match.group(1)
    return None


def extract_tax_class(lines: list[str]) -> str | None:
    for index, line in enumerate(lines):
        if not re.search(
            r"\bstk[l1i]?\b|steuerklasse|stki.?faktor|istki.?faktor",
            normalize_for_matching(line),
        ):
            continue
        if index + 1 < len(lines):
            values = re.findall(r"\b\d+\b", lines[index + 1])
            # Personal number, compact DOB, then tax class.
            if len(values) >= 3 and values[2] in {"1", "2", "3", "4", "5", "6"}:
                return values[2]
    return None


def extract_iban(lines: list[str]) -> str | None:
    for line in lines:
        compact = re.sub(r"[^A-Z0-9]", "", line.upper())
        match = re.search(r"(DE\d{20})", compact)
        if match:
            return match.group(1)
    return None


def extract_amount(lines: list[str], labels: Iterable[str]) -> float | None:
    for line in matching_lines(lines, labels):
        values = money_values(line)
        if values:
            return values[-1]
    return None


def extract_component(
    lines: list[str], labels: Iterable[str], include_hours: bool = False
) -> dict[str, Any] | None:
    candidates = matching_lines(lines, labels)
    if not candidates:
        return None
    line = candidates[0]
    amounts = money_values(line)
    component: dict[str, Any] = {
        "description": clean_ocr_text(line),
        "amount": amounts[-1] if amounts else None,
    }
    if include_hours:
        # Prefer a decimal immediately followed by an hours marker.
        hour_match = re.search(
            r"(\d{1,3}(?:[.,]\d{1,2})?)\s*(?:std\.?|stunden|h)\b",
            normalize_for_matching(line),
        )
        if not hour_match:
            # Common payroll tables put quantity before rate and amount.
            decimals = MONEY_RE.findall(line)
            hour_match_value = parse_german_number(decimals[0]) if len(decimals) >= 3 else None
        else:
            hour_match_value = parse_german_number(hour_match.group(1))
        component["hours"] = hour_match_value
    return component


def extract_overtime(lines: list[str]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    patterns = [r"uberstundenzuschlag", r"uberstd\.?grundverg", r"mehrarbeit"]
    for line in matching_lines(lines, patterns):
        normalized = normalize_for_matching(line)
        amounts = money_values(line)
        hour_match = re.search(
            r"(\d{1,3}(?:[.,]\d{1,2})?)\s*(?:std\.?|stunden|h)\b", normalized
        )
        hours = parse_german_number(hour_match.group(1)) if hour_match else None
        if hours is None and len(amounts) >= 3:
            hours = amounts[0]
        surcharge_match = re.search(r"(\d{1,3}(?:[.,]\d+)?)\s*%", normalized)
        surcharge = parse_german_number(surcharge_match.group(1)) if surcharge_match else None
        # DATEV wage type 1200 is the 25% premium; 1300 is the base pay.
        # The latter's description includes "(25%)", so the percent alone
        # cannot classify the row.
        kind = "base" if re.search(r"\b1300\b|grundverg", normalized) else "surcharge"
        result.append(
            {
                "kind": kind,
                "description": clean_ocr_text(line),
                "hours": hours,
                "surcharge_percent": surcharge,
                "amount": amounts[-1] if amounts else None,
            }
        )
    # Both rows carry the same quantity. OCR occasionally inserts a digit in
    # one row (64,75 -> 644,75); use the corroborating row in that case.
    known_hours = [entry["hours"] for entry in result if entry["hours"] is not None]
    if len(known_hours) >= 2:
        smallest = min(known_hours)
        for entry in result:
            hours = entry["hours"]
            if hours is not None and hours > smallest * 2:
                entry["hours"] = smallest
    return result


def _implied_cents(value: str) -> float | None:
    """Parse an OCR table token, allowing a dropped decimal separator."""
    cleaned = re.sub(r"[^\d,.-]", "", value)
    if not cleaned:
        return None
    if "," in cleaned or "." in cleaned:
        return parse_german_number(cleaned)
    try:
        return int(cleaned) / 100
    except ValueError:
        return None


def _rows_after_header(
    lines: list[str], header_pattern: str, row_letters: set[str], limit: int = 5
) -> list[str]:
    for index, line in enumerate(lines):
        if re.search(header_pattern, normalize_for_matching(line)):
            rows: list[str] = []
            for candidate in lines[index + 1:index + 1 + limit]:
                normalized = normalize_for_matching(candidate)
                if re.search(r"kv-brutto|sv-rechtliche|netto-verdienst", normalized):
                    break
                first = normalized.lstrip("®'| ")
                if first and first[0].upper() in row_letters:
                    rows.append(candidate)
            return rows
    return []


def extract_tax_deductions(lines: list[str]) -> tuple[float | None, float | None]:
    rows = _rows_after_header(
        lines, r"steuer\w{0,15}che\s+abzuge", {"L", "S", "E"}, 4
    )
    lohnsteuer = 0.0
    found = False
    for row in rows:
        values = money_values(row)
        if values:
            # The last value is DATEV's "Steuerrechtliche Abzüge". In these
            # forms church tax and solidarity surcharge are blank, so it is
            # the wage-tax amount and remains reliable when earlier separators
            # were dropped by OCR.
            lohnsteuer += values[-1]
            found = True
    return (round(lohnsteuer, 2) if found else None, None)


def extract_social_deductions(lines: list[str]) -> dict[str, float | None]:
    totals = [0.0, 0.0, 0.0, 0.0]
    found = False
    rows = _rows_after_header(lines, r"sv-rechtliche\s+abzuge", {"L", "S", "E"}, 5)
    for row in rows:
        tokens = re.findall(r"\d[\d.,]*", row)
        if len(tokens) < 5:
            continue
        total = _implied_cents(tokens[-1])
        # Last four substantial tokens before the total are KV, RV, AV and PV.
        # Ignore a lone OCR "2" from DATEV's childless-PV marker "Z".
        candidates = [
            token for token in tokens[:-1]
            if len(re.sub(r"\D", "", token)) >= 3
        ]
        contributions = [_implied_cents(token) for token in candidates[-4:]]
        if all(value is not None for value in contributions):
            numeric = [float(value) for value in contributions]
            # A corrupted total can itself gain a digit (803,37 -> 8053,37).
            # In that case the four contribution columns agree with one
            # another and are safer than the checksum.
            if total is not None and total > sum(numeric) * 2:
                total = None
            if total is not None and abs(sum(numeric) - total) > 0.15:
                # Use the printed row total as a checksum. Try repairing each
                # column and choose the distribution closest to normal German
                # employee SV shares (KV, RV, AV, PV). This handles common OCR
                # insertions such as KV 347,01 -> 54701 and AV 2,34 -> 2354.
                target_shares = (0.40, 0.42, 0.06, 0.12)
                repairs: list[tuple[float, list[float]]] = []
                for repair_index in range(4):
                    repaired = numeric.copy()
                    repaired[repair_index] = round(
                        total - sum(
                            value for pos, value in enumerate(repaired)
                            if pos != repair_index
                        ),
                        2,
                    )
                    if repaired[repair_index] < 0 or total <= 0:
                        continue
                    score = sum(
                        (value / total - target_shares[pos]) ** 2
                        for pos, value in enumerate(repaired)
                    )
                    repairs.append((score, repaired))
                if repairs:
                    numeric = min(repairs, key=lambda candidate: candidate[0])[1]
            if any(value < 0 for value in numeric):
                continue
            for index, value in enumerate(numeric):
                totals[index] += value
            found = True
    keys = ("kv", "rv", "av", "pv")
    return {
        key: round(totals[index], 2) if found else None
        for index, key in enumerate(keys)
    }


def amount_near_label(
    lines: list[str], labels: Iterable[str], following_lines: int = 1
) -> float | None:
    normalized_labels = [re.compile(label, re.IGNORECASE) for label in labels]
    for index, line in enumerate(lines):
        normalized = normalize_for_matching(line)
        if not any(label.search(normalized) for label in normalized_labels):
            continue
        for candidate in lines[index:index + following_lines + 1]:
            values = money_values(candidate)
            if values:
                return values[-1]
    return None


def sum_earnings(earnings: dict[str, Any]) -> float | None:
    amounts: list[float] = []
    for key, component in earnings.items():
        if key == "overtime":
            amounts.extend(
                entry["amount"]
                for entry in component
                if entry.get("amount") is not None
            )
        elif isinstance(component, dict) and component.get("amount") is not None:
            amounts.append(component["amount"])
    return round(sum(amounts), 2) if amounts else None


def extract_ytd_gross(lines: list[str]) -> float | None:
    # The cumulative DATEV block appears after Netto-Verdienst and has
    # "Gesamt-Brutto <amount>" on one line. Ignore the earlier standalone
    # monthly heading.
    after_net = False
    for line in lines:
        normalized = normalize_for_matching(line)
        if "netto-verdienst" in normalized:
            after_net = True
        if after_net and re.search(r"gesamt.?brut", normalized):
            values = money_values(line)
            if values:
                return values[-1]
    return None


def extract_payslip(ocr: OCRResult, page_number: int) -> dict[str, Any]:
    lines = ocr.lines
    personal_number = value_after_label(
        lines,
        [r"personal(?:-|\s*)nr", r"pers(?:onal)?\.?\s*nr"],
        r"(?:Personal(?:-|\s*)Nr\.?\s*[:#]?\s*)?(\d{3,10})",
    )
    birth_date = value_after_label(
        lines, [r"geburtsdatum", r"geb\.?\s*datum", r"geboren"], rf"({DATE_RE})"
    )
    if birth_date is None:
        birth_date = extract_compact_date(lines)
    sv_number = extract_social_security_number(lines)
    iban = extract_iban(lines)
    tax_class = extract_tax_class(lines)
    health_insurance = extract_health_insurance(lines)
    employee_name = extract_employee_name(lines)

    earnings = {
        "festlohn": extract_component(lines, [r"festlohn", r"grundlohn"]),
        "schichtzulage": extract_component(lines, [r"schichtzulage"]),
        "schmutzzulage": extract_component(lines, [r"schmutzzulage"]),
        "overtime": extract_overtime(lines),
        "urlaubsgeld": extract_component(lines, [r"urlaubsgeld"]),
    }
    lohnsteuer, solidarity = extract_tax_deductions(lines)
    social = extract_social_deductions(lines)
    deductions = {
        "lohnsteuer": lohnsteuer,
        "solidaritaetszuschlag": solidarity,
        **social,
    }
    # Summing recognized wage rows is more robust than reading DATEV's gross
    # total, whose label and amount are often split across two OCR lines.
    gross = sum_earnings(earnings)
    net_paid = amount_near_label(
        lines, [r"auszahlungsbetrag", r"auszahlungsbe.?rag", r"zahlbetrag"], 1
    )
    if net_paid is None:
        net_paid = amount_near_label(
            lines,
            [r"netto-bezuge\s*/?\s*netto-abzuge", r"netto.?verdienst"],
            1,
        )
    if net_paid is not None:
        net_paid = abs(net_paid)
    ytd_gross = extract_ytd_gross(lines)
    return {
        "page": page_number,
        "month": extract_month(lines),
        "employer": extract_employer(lines),
        "employee": {
            "name": employee_name,
            "personal_number": personal_number,
            "date_of_birth": birth_date,
            "social_security_number": sv_number,
            "health_insurance": health_insurance,
            "tax_class": tax_class,
            "iban": iban,
        },
        "earnings": earnings,
        "deductions": deductions,
        "totals": {
            "gross": gross,
            "net_paid": net_paid,
            "year_to_date_gross": ytd_gross,
        },
        "ocr": {
            "mean_confidence": ocr.mean_confidence,
            "raw_text": ocr.text,
        },
    }


def warn_missing(result: dict[str, Any]) -> list[str]:
    important_paths = {
        "month": result["month"],
        "employer.name": result["employer"]["name"],
        "employee.name": result["employee"]["name"],
        "employee.personal_number": result["employee"]["personal_number"],
        "employee.date_of_birth": result["employee"]["date_of_birth"],
        "employee.social_security_number": result["employee"]["social_security_number"],
        "employee.health_insurance": result["employee"]["health_insurance"],
        "employee.tax_class": result["employee"]["tax_class"],
        "employee.iban": result["employee"]["iban"],
        "totals.gross": result["totals"]["gross"],
        "totals.net_paid": result["totals"]["net_paid"],
        "totals.year_to_date_gross": result["totals"]["year_to_date_gross"],
    }
    return [name for name, value in important_paths.items() if value is None]


def sum_component(entries: dict[str, Any], key: str) -> float | None:
    component = entries.get(key)
    return component.get("amount") if isinstance(component, dict) else None


def total_overtime_hours(entries: list[dict[str, Any]]) -> float | None:
    # Base and surcharge often repeat the same hours; do not double-count them.
    base_hours = [e["hours"] for e in entries if e["kind"] == "base" and e["hours"] is not None]
    if base_hours:
        return round(sum(base_hours), 2)
    unique = {e["hours"] for e in entries if e["hours"] is not None}
    return round(sum(unique), 2) if unique else None


def write_csv(path: Path, payslips: list[dict[str, Any]]) -> None:
    fields = [
        "month", "gross", "net_paid", "year_to_date_gross", "overtime_hours",
        "festlohn", "schichtzulage", "schmutzzulage", "overtime_amount",
        "urlaubsgeld",
    ]
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, delimiter=";")
        writer.writeheader()
        for item in sorted(
            payslips, key=lambda entry: entry.get("month") or "9999-99"
        ):
            overtime = item["earnings"]["overtime"]
            writer.writerow(
                {
                    "month": item["month"],
                    "gross": item["totals"]["gross"],
                    "net_paid": item["totals"]["net_paid"],
                    "year_to_date_gross": item["totals"]["year_to_date_gross"],
                    "overtime_hours": total_overtime_hours(overtime),
                    "festlohn": sum_component(item["earnings"], "festlohn"),
                    "schichtzulage": sum_component(item["earnings"], "schichtzulage"),
                    "schmutzzulage": sum_component(item["earnings"], "schmutzzulage"),
                    "overtime_amount": (
                        round(sum(e["amount"] for e in overtime if e["amount"] is not None), 2)
                        if any(e["amount"] is not None for e in overtime) else None
                    ),
                    "urlaubsgeld": sum_component(item["earnings"], "urlaubsgeld"),
                }
            )


def format_money(value: float | None) -> str:
    if value is None:
        return "not found"
    return f"{value:,.2f} EUR".replace(",", "_").replace(".", ",").replace("_", ".")


def print_page_result(item: dict[str, Any]) -> None:
    overtime = item["earnings"]["overtime"]
    print(
        f"Page {item['page']}: month={item['month'] or 'not found'}, "
        f"gross={format_money(item['totals']['gross'])}, "
        f"net={format_money(item['totals']['net_paid'])}, "
        f"OT hours={total_overtime_hours(overtime) if overtime else 'none'}, "
        f"OCR confidence={item['ocr']['mean_confidence']}"
    )
    for name, component in item["earnings"].items():
        if component:
            if name == "overtime":
                print(f"  {name}: {len(component)} row(s)")
            else:
                print(f"  {name}: {format_money(component['amount'])}")
    for missing in warn_missing(item):
        print(f"  WARNING: could not extract {missing}", file=sys.stderr)


def _consensus(values: Iterable[Any]) -> Any:
    counts: dict[str, tuple[int, Any]] = {}
    for value in values:
        if value is None or value == "":
            continue
        key = json.dumps(value, ensure_ascii=False, sort_keys=True)
        count, _ = counts.get(key, (0, value))
        counts[key] = (count + 1, value)
    return max(counts.values(), default=(0, None), key=lambda entry: entry[0])[1]


def harmonize_document(payslips: list[dict[str, Any]]) -> None:
    """Use cross-page agreement to repair identity fields and YTD totals."""
    if not payslips:
        return

    employee_fields = (
        "name", "personal_number", "date_of_birth", "social_security_number",
        "health_insurance", "tax_class", "iban",
    )
    for field in employee_fields:
        agreed = _consensus(item["employee"].get(field) for item in payslips)
        if agreed is not None:
            for item in payslips:
                item["employee"][field] = agreed

    for field in ("name", "address"):
        agreed = _consensus(item["employer"].get(field) for item in payslips)
        if agreed is not None:
            for item in payslips:
                item["employer"][field] = agreed

    # Establish a reliable YTD sequence by year. DATEV pages include cumulative
    # totals, but OCR frequently drops their decimal separator. The first
    # observed month's readable YTD is the baseline; following months add the
    # independently extracted monthly gross.
    by_year: dict[str, list[dict[str, Any]]] = {}
    for item in payslips:
        month = item.get("month")
        if month:
            by_year.setdefault(month[:4], []).append(item)
    for items in by_year.values():
        items.sort(key=lambda item: item["month"])
        running: float | None = None
        for item in items:
            gross = item["totals"].get("gross")
            raw_ytd = item["totals"].get("year_to_date_gross")
            if running is None:
                running = raw_ytd if raw_ytd is not None and raw_ytd >= (gross or 0) else gross
            elif gross is not None:
                expected = round(running + gross, 2)
                running = raw_ytd if raw_ytd is not None and abs(raw_ytd - expected) <= 1 else expected
            item["totals"]["year_to_date_gross"] = running


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Extract structured data from scanned German payslips "
        "(a single image-only PDF, or one or more page images)."
    )
    parser.add_argument(
        "inputs", type=Path, nargs="+",
        help="Path to one image-only PDF, or one/more page images "
        "(JPG, PNG, WEBP, TIFF, HEIC) in page order",
    )
    parser.add_argument(
        "-o", "--output-dir", type=Path, help="Output directory (default: beside input)"
    )
    parser.add_argument("--dpi", type=int, default=300, help="PDF rendering DPI (default: 300)")
    parser.add_argument(
        "--keep-images", action="store_true", help="Keep rendered/processed page PNG files"
    )
    parser.add_argument(
        "--tesseract-config", default="--oem 3 --psm 6",
        help='Tesseract configuration (default: "--oem 3 --psm 6")',
    )
    return parser.parse_args()


def classify_inputs(inputs: list[Path]) -> tuple[str, Path | list[Path]]:
    """Validate CLI inputs and return ("pdf"|"images", sources).

    Raises ValueError with a user-facing message on invalid combinations.
    """
    missing = [str(path) for path in inputs if not path.is_file()]
    if missing:
        raise ValueError("input does not exist: " + ", ".join(missing))

    suffixes = {path.suffix.lower() for path in inputs}
    pdfs = [path for path in inputs if path.suffix.lower() == ".pdf"]
    images = [path for path in inputs if path.suffix.lower() in IMAGE_SUFFIXES]
    unknown = [
        str(path) for path in inputs
        if path.suffix.lower() != ".pdf" and path.suffix.lower() not in IMAGE_SUFFIXES
    ]
    if unknown:
        raise ValueError("unsupported file type(s): " + ", ".join(unknown))
    if pdfs and images:
        raise ValueError("cannot mix a PDF with image files in one document.")
    if len(pdfs) > 1:
        raise ValueError("please provide a single PDF (one document per run).")
    if pdfs:
        return "pdf", pdfs[0]
    return "images", images


def check_dependencies(*, require_pdf: bool = True) -> None:
    """Verify the local OCR toolchain is available.

    ``require_pdf`` gates the Poppler check: rendering a PDF needs ``pdftoppm``,
    but processing already-rasterized images does not.
    """
    if require_pdf and shutil.which("pdftoppm") is None:
        raise RuntimeError(
            "pdftoppm was not found. Install poppler-utils "
            "(Ubuntu: sudo apt install poppler-utils; macOS: brew install poppler)."
        )
    try:
        languages = pytesseract.get_languages(config="")
    except pytesseract.TesseractNotFoundError as exc:
        raise RuntimeError(
            "Tesseract was not found. Install tesseract-ocr and ensure it is on PATH."
        ) from exc
    if "deu" not in languages:
        raise RuntimeError(
            "German Tesseract data ('deu') is missing. "
            "Ubuntu: sudo apt install tesseract-ocr-deu; macOS: brew install tesseract-lang"
        )


def is_pdf_source(sources: Path | str | list[Path]) -> bool:
    return isinstance(sources, (str, Path)) and Path(sources).suffix.lower() == ".pdf"


def _load_image_page(path: Path) -> Image.Image:
    """Open a raster page and normalize orientation.

    Phone photos frequently rely on an EXIF orientation flag rather than
    physically rotating the pixels; Tesseract reads the raw pixels, so we bake
    the rotation in first.
    """
    image = Image.open(path)
    if path.suffix.lower() in {".heic", ".heif"} and not HEIF_SUPPORTED:
        raise RuntimeError(
            "HEIC/HEIF support is not installed. Run: pip install pillow-heif"
        )
    image.load()
    return ImageOps.exif_transpose(image)


def process_document(
    sources: Path | str | list[Path],
    output_dir: Path,
    *,
    dpi: int = 300,
    keep_images: bool = False,
    tesseract_config: str = "--oem 3 --psm 6",
    output_stem: str = "result",
    on_page: Callable[[dict[str, Any]], None] | None = None,
    on_render: Callable[[int], None] | None = None,
) -> dict[str, Any]:
    """OCR and extract a payslip document from a PDF or ordered image pages.

    ``sources`` is either a single PDF path or a list of image paths, where each
    image is treated as one payslip page in upload order. Writes
    ``<output_stem>.json`` and ``<output_stem>_summary.csv`` into ``output_dir``
    and returns the assembled document. A failure on a single page is recorded
    on that page (``error`` key) and skipped so one bad page cannot abort the
    whole document. Optional callbacks report progress without coupling this
    function to any particular interface (CLI or web).
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / f"{output_stem}.json"
    csv_path = output_dir / f"{output_stem}_summary.csv"
    payslips: list[dict[str, Any]] = []

    pdf_mode = is_pdf_source(sources)
    if pdf_mode:
        source_files = [Path(sources).name]
    elif isinstance(sources, (str, Path)):
        source_files = [Path(sources).name]
    else:
        source_files = [Path(item).name for item in sources]

    with tempfile.TemporaryDirectory(prefix="payslip_ocr_") as temp_dir:
        # A page is either a Poppler-rendered PNG path (PDF) or an image path.
        if pdf_mode:
            rendered = convert_from_path(
                sources, dpi=dpi, fmt="png", output_folder=temp_dir,
                paths_only=True, thread_count=1,
            )
            pages: list[tuple[str, Path]] = [("rendered", Path(p)) for p in rendered]
        else:
            image_paths = (
                [Path(sources)] if isinstance(sources, (str, Path))
                else [Path(item) for item in sources]
            )
            pages = [("image", path) for path in image_paths]

        if on_render is not None:
            on_render(len(pages))

        for page_number, (kind, page_path) in enumerate(pages, start=1):
            source: Image.Image | None = None
            try:
                source = (
                    Image.open(page_path) if kind == "rendered"
                    else _load_image_page(page_path)
                )
                image = preprocess_image(source)
                if keep_images:
                    image.save(output_dir / f"page_{page_number:03d}.png")
                ocr = run_ocr(image, tesseract_config)
                item = extract_payslip(ocr, page_number)
            except Exception as exc:  # Continue after a corrupt page/OCR failure.
                item = extract_payslip(OCRResult("", [], None), page_number)
                item["error"] = str(exc)
            finally:
                if source is not None:
                    source.close()
            payslips.append(item)
            if on_page is not None:
                on_page(item)

    harmonize_document(payslips)
    document = {
        "source_type": "pdf" if pdf_mode else "images",
        "source_files": source_files,
        "processed_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "dpi": dpi if pdf_mode else None,
        "ocr_language": "deu",
        "payslips": payslips,
    }
    with json_path.open("w", encoding="utf-8") as handle:
        json.dump(document, handle, ensure_ascii=False, indent=2)
    write_csv(csv_path, payslips)
    return document


def process_pdf(
    pdf_path: Path,
    output_dir: Path,
    *,
    dpi: int = 300,
    keep_images: bool = False,
    tesseract_config: str = "--oem 3 --psm 6",
    on_page: Callable[[dict[str, Any]], None] | None = None,
    on_render: Callable[[int], None] | None = None,
) -> dict[str, Any]:
    """Backward-compatible wrapper that names outputs after the PDF stem."""
    return process_document(
        pdf_path, output_dir, dpi=dpi, keep_images=keep_images,
        tesseract_config=tesseract_config, output_stem=Path(pdf_path).stem,
        on_page=on_page, on_render=on_render,
    )


def main() -> int:
    args = parse_args()
    try:
        source_kind, sources = classify_inputs(args.inputs)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    if args.dpi < 150:
        print("WARNING: OCR below 150 DPI is likely to be unreliable.", file=sys.stderr)

    try:
        check_dependencies(require_pdf=source_kind == "pdf")
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    primary = sources if source_kind == "pdf" else sources[0]
    stem = Path(primary).stem
    output_dir = args.output_dir or Path(primary).parent / f"{stem}_extracted"

    def report_render(count: int) -> None:
        print(f"Found {count} page(s). Starting German OCR.")

    def report_page(item: dict[str, Any]) -> None:
        if item.get("error"):
            print(
                f"Page {item['page']}: WARNING: OCR failed: {item['error']}",
                file=sys.stderr,
            )
        print_page_result(item)

    label = str(primary) if source_kind == "pdf" else f"{len(sources)} image(s)"
    print(f"Processing {label}...")
    try:
        process_document(
            sources, output_dir, dpi=args.dpi, keep_images=args.keep_images,
            tesseract_config=args.tesseract_config, output_stem=stem,
            on_page=report_page, on_render=report_render,
        )
    except Exception as exc:
        print(f"ERROR: could not process input: {exc}", file=sys.stderr)
        return 1

    print(f"\nJSON: {output_dir / (stem + '.json')}")
    print(f"CSV:  {output_dir / (stem + '_summary.csv')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
