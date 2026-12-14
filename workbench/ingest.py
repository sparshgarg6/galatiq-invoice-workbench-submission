"""Document adapters and evidence-preserving normalization."""
from __future__ import annotations

import csv
import io
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from xml.etree import ElementTree

MAX_BYTES = 5_000_000
MONEY = r"\$?\s*-?\d[\d,]*(?:\.\d{1,2})?"


@dataclass
class Line:
    item: str
    quantity: int | None
    price: int | None
    amount: int | None = None


@dataclass
class Invoice:
    number: str = ""
    vendor: str = ""
    issued: str | None = None
    due: str | None = None
    currency: str = "USD"
    subtotal: int | None = None
    tax: int = 0
    shipping: int = 0
    total: int | None = None
    revision: str = ""
    lines: list[Line] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def cents(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        d = Decimal(str(value).strip().replace("$", "").replace(",", ""))
        n = d * 100
        if n.is_finite() and abs(n) <= 10**12 and n == n.to_integral_value():
            return int(n)
    except (InvalidOperation, ValueError):
        pass
    return None


def integer(value):
    if isinstance(value, bool) or not re.fullmatch(r"-?\d{1,9}", str(value).strip()):
        return None
    return int(value)


def parsed_date(value, field_name, notes):
    s = str(value or "").strip()
    repaired = re.sub(r"(?<=\d)[Oo](?=\d)", "0", s)
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%B %d, %Y", "%b %d %Y", "%d-%b-%Y"):
        try:
            result: date = datetime.strptime(repaired, fmt).date()
            if s != repaired:
                notes.append(f"{field_name}: corrected digit in {s!r} → {result.isoformat()}.")
            return result.isoformat()
        except ValueError:
            continue
    return None


def line(row):
    if not isinstance(row, dict):
        raise ValueError("Each line item must be an object.")
    item = str(row.get("item") or row.get("name") or "").strip()
    return Line(item, integer(row.get("quantity")), cents(row.get("unit_price")), cents(row.get("amount")))


def build(data):
    if not isinstance(data, dict) or not isinstance(data.get("line_items", []), list):
        raise ValueError("Invoice and its line items have an invalid shape.")
    if len(data.get("line_items", [])) > 250:
        raise ValueError("Invoice exceeds the 250-line limit.")
    notes = list(data.get("_notes", []))
    vendor = data.get("vendor")
    if isinstance(vendor, dict):
        vendor = vendor.get("name")
    number = str(data.get("invoice_number") or "").strip().upper()
    match = re.fullmatch(r"(?:INV[\s-]*)?(\d+)", number)
    if match:
        number = "INV-" + match[1]
    tax = cents(data.get("tax_amount", data.get("tax", 0)))
    shipping = cents(data.get("shipping", 0))
    warnings = list(data.get("_warnings", []))
    if tax is None or shipping is None:
        warnings.append("Tax or shipping was present but unreadable.")
    return Invoice(number, str(vendor or "").strip(), parsed_date(data.get("date"), "Invoice date", notes),
                   parsed_date(data.get("due_date"), "Due date", notes),
                   str(data.get("currency") or "USD").upper(), cents(data.get("subtotal")),
                   tax or 0, shipping or 0, cents(data.get("total")), str(data.get("revision") or ""),
                   [line(row) for row in data.get("line_items", [])], notes, warnings)


def csv_data(source):
    rows = list(csv.reader(io.StringIO(source)))
    if not rows:
        raise ValueError("Empty CSV.")
    head = [s.strip().lower() for s in rows[0]]
    data = {"line_items": []}
    if head == ["field", "value"]:
        current = None
        for k, v, *_ in (r for r in rows[1:] if len(r) >= 2):
            if k == "item":
                current = {"item": v}
                data["line_items"].append(current)
            elif current is not None and k in {"quantity", "unit_price"}:
                current[k] = v
            else:
                data[k] = v
        return data
    expected = ["invoice number", "vendor", "date", "due date", "item", "qty", "unit price", "line total"]
    if head != expected:
        raise ValueError("Unrecognized invoice CSV columns.")
    for raw in rows[1:]:
        n, v, d, due, item, qty, price, amount = (raw + [""] * 8)[:8]
        if n.strip():
            metadata = dict(invoice_number=n, vendor=v, date=d, due_date=due)
            if "invoice_number" in data and any(data[k] != val for k, val in metadata.items()):
                raise ValueError("Multiple invoice headers in one CSV.")
            data.update(metadata)
            data["line_items"].append(dict(item=item, quantity=qty, unit_price=price, amount=amount))
        elif price.lower().startswith(("total", "subtotal", "tax")):
            data[price.split(":")[0].split(" ")[0].lower()] = amount
    return data


def xml_data(source):
    if re.search(r"<!\s*(?:doctype|entity)", source, re.I):
        raise ValueError("XML DTDs and entities are not supported.")
    root = ElementTree.fromstring(source)
    header = root.find("header")
    totals = root.find("totals")
    data = {c.tag: c.text for node in (header, totals) if node is not None for c in node}
    data["line_items"] = [{c.tag: c.text for c in entry} for entry in root.findall("./line_items/item")]
    return data


def text_data(source):
    def extract(expr):
        m = re.search(expr, source, re.I | re.M)
        return m[1].strip() if m else None

    def label(expr):
        return extract(r"^\s*(?:" + expr + r")\s*:\s*([^\n]+)")

    data = {
        "invoice_number": extract(r"^\s*(?:invoice\s*(?:number\s*:|:|#)|inv\s*(?:no\s*:|#\s*:))\s*((?:INV[\s-]*)?\d+)"),
        "vendor": label(r"vendor|vndr|from"),
        "date": extract(r"(?:^|[ \t]{2,})(?:date|dt)\s*:\s*([^\n]+)"),
        "due_date": extract(r"(?:^|[ \t]{2,})(?:due(?:\s+(?:date|dt))?)\s*:\s*([^\n]+)"),
        "subtotal": label("subtotal"), "tax": label(r"(?:sales\s+)?tax(?:\s*\([^)\n]*\))?") or 0,
        "shipping": label("shipping") or 0,
        "total": label(r"(?:grand\s+)?total(?:\s+amount)?|amt"),
        "line_items": [], "_notes": [], "_warnings": [],
    }
    patterns = [
        r"^\s*(?P<item>\S[^\n]*?)\s+qty\s*:?\s*(?P<qty>-?\d+)\s+(?:unit price\s*:\s*|@\s*)(?P<price>" + MONEY + r")(?:\s*ea)?\s*$",
        r"^\s*-\s*(?P<item>\S[^\n]*?)\s+x(?P<qty>-?\d+)\s+(?P<price>" + MONEY + r")\s+each\s*$",
        r"^\s*(?P<item>\S[^\n]*?)\s{2,}(?P<qty>-?\d+)\s+\$?(?P<price>\d[\d,]*(?:\.\d{1,2})?)\s+\$?(?P<extended>[\dO][\d,O]*(?:\.[\dO]{1,2})?)(?:\s+.*)?$",
    ]
    for raw in source.splitlines():
        for regex in patterns:
            m = re.match(regex, raw, re.I)
            if not m:
                continue
            values = m.groupdict()
            extended = values.get("extended")
            if extended and "O" in extended:
                fixed = extended.replace("O", "0")
                if cents(fixed) == integer(values["qty"]) * cents(values["price"]):
                    data["_notes"].append(f"{values['item']}: corrected {extended} to {fixed}; matches quantity × price.")
                    extended = fixed
                else:
                    data["_warnings"].append(f"{values['item']}: extended amount unreadable.")
            data["line_items"].append(dict(item=values["item"], quantity=values["qty"], unit_price=values["price"], amount=extended))
            break
        else:
            if re.match(r"^\s*\d*(?:[A-Za-z][\w .()/-]*?)\s+(?:qty\s*:?\s*|x)\s*[-\d]", raw, re.I):
                data["_warnings"].append("A possible item row could not be read.")
    if data["vendor"] and "@" in data["vendor"]:
        data["vendor"] = label(r"vendor|vndr")
    if re.search(r"wire transfer|pay immediately|avoid penalties", source, re.I):
        data["_warnings"].append("Source requests urgent payment or changed payment channel.")
    return data


def ingest(path: Path) -> Invoice:
    if not path.is_file() or path.stat().st_size > MAX_BYTES:
        raise ValueError("Missing document or file exceeds 5 MB.")
    ext = path.suffix.lower()
    if ext == ".pdf":
        from pypdf import PdfReader
        reader = PdfReader(str(path))
        if reader.is_encrypted or len(reader.pages) > 20:
            raise ValueError("Encrypted or over-20-page PDFs are not supported.")
        source = "\n".join(page.extract_text(extraction_mode="layout") for page in reader.pages)
        if not source.strip():
            raise ValueError("No readable PDF text; send to manual review (OCR not installed).")
    else:
        source = path.read_text(encoding="utf-8-sig")
    if len(source) > 250_000:
        raise ValueError("Extracted document exceeds the text limit.")
    parsers = {".pdf": text_data, ".txt": text_data, ".json": json.loads, ".csv": csv_data, ".xml": xml_data}
    if ext not in parsers:
        raise ValueError(f"Unsupported format: {ext or '(none)'}.")
    try:
        return build(parsers[ext](source))
    except (ElementTree.ParseError, csv.Error, json.JSONDecodeError) as exc:
        raise ValueError("Malformed structured document.") from exc
