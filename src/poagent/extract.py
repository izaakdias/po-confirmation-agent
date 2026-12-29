"""Email extraction: a flat baseline (v0_naive) and an evidence-grounded extractor (v1_grounded)."""

from __future__ import annotations

import csv
import re
from typing import Any, Optional

from .email_intake import (
    attachment_items,
    raw_email_text,
    sources_for_verification,
    split_sentences,
    strip_quoted,
)
from .models import Evidence, ExtractedLine, Extraction

# ---------------------------------------------------------------------------
# Primitive parsers
# ---------------------------------------------------------------------------

_PO_NUMBER_RE = re.compile(
    r"(?:(?:PO|P\.\s*O\.?|Purchase\s+Order|Order\s+(?:Ref(?:erence)?\.?|No\.?|Number|#))"
    r"\s*(?:#|No\.?|Number|Ref(?:erence)?\.?|:|-)?\s*)?\b(4500\d{6})\b",
    re.IGNORECASE,
)

_CURRENCY_SYMBOLS = {"€": "EUR", "$": "USD", "£": "GBP"}
_CURRENCY_CODE_RE = re.compile(r"\b(USD|EUR|GBP)\b", re.IGNORECASE)
_CURRENCY_SYMBOL_RE = re.compile(r"[€$£]")
_NUMBER_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")
_MONTHS = {m: i + 1 for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}
_SKU_RE = re.compile(r"^[A-Z]{2,4}-\d{4}$")


def find_po_numbers(text: str) -> list[str]:
    """All PO-like numbers in order of appearance (deduplicated)."""
    seen: set[str] = set()
    out: list[str] = []
    for match in _PO_NUMBER_RE.finditer(text or ""):
        number = match.group(1)
        if number not in seen:
            seen.add(number)
            out.append(number)
    return out


def parse_currency(text: str) -> str:
    match = _CURRENCY_CODE_RE.search(text or "")
    if match:
        return match.group(1).upper()
    match = _CURRENCY_SYMBOL_RE.search(text or "")
    if match:
        return _CURRENCY_SYMBOLS[match.group(0)]
    return ""


def _to_float(token: str) -> Optional[float]:
    token = (token or "").strip().replace(" ", "")
    if not token:
        return None
    if "," in token and "." in token:
        token = token.replace(",", "")
    elif "," in token:
        token = token.replace(",", "")
    try:
        return float(token)
    except ValueError:
        return None


def parse_price_cell(text: str) -> tuple[Optional[float], str]:
    """Parse a price cell such as 'USD 1,250.00', '€0.39', '0.42 USD' or '1,250.00'."""
    text = text or ""
    currency = parse_currency(text)
    match = _NUMBER_RE.search(text)
    if not match:
        return None, currency
    return _to_float(match.group(0)), currency


def parse_qty_cell(text: str) -> Optional[float]:
    match = _NUMBER_RE.search(text or "")
    if not match:
        return None
    return _to_float(match.group(0))


def parse_date(text: str) -> str:
    """Normalize ISO, '15 Jan 2027' and 'Jan 15, 2027' dates to ISO; '' if none."""
    text = text or ""
    match = re.search(r"\b(\d{4})-(\d{2})-(\d{2})\b", text)
    if match:
        return match.group(0)
    match = re.search(r"\b(\d{1,2})\s+([A-Za-z]{3,9})\.?,?\s+(\d{4})\b", text)
    if match and match.group(2)[:3].lower() in _MONTHS:
        month = _MONTHS[match.group(2)[:3].lower()]
        return f"{int(match.group(3)):04d}-{month:02d}-{int(match.group(1)):02d}"
    match = re.search(r"\b([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(\d{4})\b", text)
    if match and match.group(1)[:3].lower() in _MONTHS:
        month = _MONTHS[match.group(1)[:3].lower()]
        return f"{int(match.group(3)):04d}-{month:02d}-{int(match.group(2)):02d}"
    return ""


def _norm_header(cell: str) -> str:
    return re.sub(r"\s+", " ", (cell or "").strip().lower()).rstrip(".:")


_SKU_HEADERS = {"sku", "sku #", "part no", "part number", "part", "item no", "item number", "item #", "item code", "material", "material no"}
_QTY_HEADERS = {"qty", "quantity", "confirmed qty", "qty confirmed", "ordered qty", "order qty"}
_PRICE_HEADERS = {"unit price", "price", "unit cost", "unit_price", "rate", "price per unit"}


def _map_header(cells: list[str]) -> Optional[dict[str, int]]:
    cols: dict[str, int] = {}
    for i, raw in enumerate(cells):
        cell = _norm_header(raw)
        if not cell:
            continue
        if cell in _SKU_HEADERS and "sku" not in cols:
            cols["sku"] = i
        elif ("description" in cell or cell in ("item", "product", "desc", "item description", "product description")) and "description" not in cols:
            cols["description"] = i
        elif (cell in _QTY_HEADERS or "qty" in cell or "quantity" in cell) and "qty" not in cols:
            cols["qty"] = i
        elif (cell in _PRICE_HEADERS or "price" in cell or "unit cost" in cell) and "price" not in cols:
            cols["price"] = i
        elif any(k in cell for k in ("promised", "delivery", "eta", "ship date", "promise", "due date", "date")) and "date" not in cols:
            cols["date"] = i
        elif cell in ("currency", "cur") and "currency" not in cols:
            cols["currency"] = i
    if {"sku", "qty", "price"} <= set(cols):
        return cols
    return None


def _split_cells(line: str) -> list[str]:
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|"):
        line = line[:-1]
    return [cell.strip() for cell in re.split(r"\s*\|\s*|\t+", line)]


def _is_separator(cells: list[str]) -> bool:
    return all(re.fullmatch(r"[-:+\s]*", cell or "") for cell in cells)


def _row_to_line(header: dict[str, int], cells: list[str], raw: str, source: str,
                 default_currency: str = "") -> Optional[ExtractedLine]:
    needed = max(header["sku"], header["qty"], header["price"])
    if len(cells) <= needed:
        return None
    sku = cells[header["sku"]].strip().upper()
    if not _SKU_RE.match(sku):
        return None
    qty = parse_qty_cell(cells[header["qty"]])
    price, price_currency = parse_price_cell(cells[header["price"]])
    if qty is None or price is None or qty <= 0 or price < 0:
        return None
    currency = price_currency
    if not currency and "currency" in header and len(cells) > header["currency"]:
        currency = parse_currency(cells[header["currency"]])
    if not currency:
        currency = default_currency
    promised = ""
    if "date" in header and len(cells) > header["date"]:
        promised = parse_date(cells[header["date"]])
    description = ""
    if "description" in header and len(cells) > header["description"]:
        description = cells[header["description"]].strip()
    return ExtractedLine(
        sku=sku,
        qty=float(qty),
        unit_price=round(float(price), 2),
        promised_date=promised,
        currency=currency,
        description=description,
        evidence=Evidence(snippet=raw.strip(), source=source, verified=True),
    )


_BULLET_RE = re.compile(
    r"^\s*[-*\u2022]\s*(?P<sku>[A-Z]{2,4}-\d{4})\s*[:\-\u2013\u2014]\s*"
    r"(?P<qty>[\d,]+)\s*(?:pcs|units|ea|kg|m|rl|boxes|pallets)?\s*(?:at|@)\s*"
    r"(?P<price>(?:USD|EUR|GBP)\s*\d[\d,]*(?:\.\d+)?|[€$£]\s*\d[\d,]*(?:\.\d+)?)"
    r"\s*(?:each|per unit|/unit)?"
    r"(?:[\s,\u2014\u2013;\-]*(?:promised|delivery(?:\s+(?:by|date))?|ship(?:ping)?(?:\s+by)?|eta)\s*[:\-]?\s*"
    r"(?P<date>\d{4}-\d{2}-\d{2}|\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4}|\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4}))?",
    re.IGNORECASE,
)


def parse_bullets(text: str, source: str = "body", default_currency: str = "") -> list[ExtractedLine]:
    out: list[ExtractedLine] = []
    for line in (text or "").split("\n"):
        match = _BULLET_RE.match(line)
        if not match:
            continue
        qty = parse_qty_cell(match.group("qty"))
        price, price_currency = parse_price_cell(match.group("price"))
        if qty is None or price is None or qty <= 0:
            continue
        out.append(
            ExtractedLine(
                sku=match.group("sku").upper(),
                qty=float(qty),
                unit_price=round(float(price), 2),
                promised_date=parse_date(match.group("date") or ""),
                currency=price_currency or default_currency,
                description="",
                evidence=Evidence(snippet=line.strip(), source=source, verified=True),
            )
        )
    return out


def parse_tables(text: str, source: str = "body", default_currency: str = "") -> list[ExtractedLine]:
    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[ExtractedLine] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if "|" not in line and "\t" not in line:
            i += 1
            continue
        header = _map_header(_split_cells(line))
        if not header:
            i += 1
            continue
        j = i + 1
        while j < len(lines):
            row_line = lines[j]
            if not row_line.strip() or ("|" not in row_line and "\t" not in row_line):
                break
            cells = _split_cells(row_line)
            if _is_separator(cells):
                j += 1
                continue
            parsed = _row_to_line(header, cells, row_line, source, default_currency)
            if parsed is not None:
                out.append(parsed)
            j += 1
        i = j
    return out


def _is_csv(item: dict[str, Any]) -> bool:
    return str(item.get("filename", "")).lower().endswith(".csv") or "csv" in str(item.get("content_type", "")).lower()


def parse_csv_text(content: str, filename: str, default_currency: str = "") -> list[ExtractedLine]:
    rows = [line for line in (content or "").replace("\r\n", "\n").replace("\r", "\n").split("\n") if line.strip()]
    if len(rows) < 2:
        return []
    try:
        header_cells = next(csv.reader([rows[0]]))
    except (csv.Error, StopIteration):
        return []
    header = _map_header([h.strip() for h in header_cells])
    if not header:
        return []
    out: list[ExtractedLine] = []
    source = f"attachment:{filename}"
    for raw in rows[1:]:
        try:
            cells = next(csv.reader([raw]))
        except (csv.Error, StopIteration):
            continue
        if len(cells) < max(header.values()) + 1:
            continue
        parsed = _row_to_line(header, [c.strip() for c in cells], raw, source, default_currency)
        if parsed is not None:
            out.append(parsed)
    return out


# ---------------------------------------------------------------------------
# Currency, intent and evidence
# ---------------------------------------------------------------------------

_CURRENCY_NOTE_RES = [
    re.compile(r"\bprices?\s+(?:are\s+|is\s+)?(?:quoted\s+|issued\s+|invoiced\s+)?in\s+(USD|EUR|GBP)\b", re.IGNORECASE),
    re.compile(r"\b(?:quoted|issued|invoiced|stated)\s+in\s+(USD|EUR|GBP)\b", re.IGNORECASE),
    re.compile(r"\bcurrency\s*[:=]\s*(USD|EUR|GBP)\b", re.IGNORECASE),
    re.compile(r"\b(USD|EUR|GBP)\s+price\s+list\b", re.IGNORECASE),
]


def detect_email_currency(text: str) -> str:
    for pattern in _CURRENCY_NOTE_RES:
        match = pattern.search(text or "")
        if match:
            return match.group(1).upper()
    return ""


_NON_ACTIONABLE_BODY = re.compile(
    r"out of (?:the )?office|automatic reply|auto-?reply|autoreply|this is an automated|automated (?:message|acknowledg\w*)|"
    r"newsletter|unsubscribe|webinar|limited[- ]time offer|clearance|click here to claim|gift card",
    re.IGNORECASE,
)
_NON_ACTIONABLE_SUBJECT = re.compile(r"automatic reply|auto-?reply|out of office|newsletter|clearance|ticket .* received", re.IGNORECASE)

_CHANGE_RE = re.compile(
    r"revised price|price\s+(?:increase|adjustment|update)|new\s+(?:unit\s+)?price|surcharge|we can (?:only|confirm this order only)|"
    r"only with a revised|only if the (?:unit )?price|request a price|change the (?:delivery|ship|lead) date|reschedul|postpone|"
    r"we need to change|revise the (?:quantity|price|delivery)|minimum order (?:quantity|value)",
    re.IGNORECASE,
)
_REJECT_RE = re.compile(
    r"cannot accept|can't accept|unable to (?:fulfill|fulfil|accept|supply|deliver)|regret to inform|must decline|we decline|declined|"
    r"out of capacity|discontinued|no longer (?:available|in production)|not able to supply|"
    r"will not be able to (?:supply|fulfill|deliver)",
    re.IGNORECASE,
)
_QUESTION_RE = re.compile(
    r"could you|can you (?:please )?|would you|please (?:confirm|clarify|advise)|before we can confirm|before confirming|"
    r"once we (?:hear back|receive)|as soon as we (?:hear back|receive)|we have a question|which .+\?|is a .+\?|are .+\?|do you .+\?",
    re.IGNORECASE,
)
_CONFIRM_RE = re.compile(
    r"we (?:hereby |are pleased to |are happy to |pleased to )?confirm\b|confirm(?:ed|ing)?\b|order confirmation|"
    r"confirmation (?:for|of|attached|below)|we accept\b|we have accepted\b|accepted\b|we acknowledge\b|confirming the order",
    re.IGNORECASE,
)
_FULL_RE = re.compile(
    r"in full|all lines|all items|entire order|whole order|as per (?:the )?po terms|as per po\b|without changes|"
    r"no changes to prices|at the agreed prices|as ordered|as per the agreed",
    re.IGNORECASE,
)
_BACKORDER_RE = re.compile(r"back[\s-]?order", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Remarks: anything the supplier wrote that is not recognised as harmless
# ---------------------------------------------------------------------------

_GREETING_RE = re.compile(r"^(?i:hi|hello|dear|good (?:morning|afternoon))(?: (?:[A-Z][\w'-]*|all|team|there)){0,3}[,!.]?$")
_SIGN_OFF_RE = re.compile(r"^(?:(?:best|kind|warm|many)\s+)?(?:regards|wishes|thanks|cheers|sincerely)[,.!]?$|^yours\s+\w+[,.]?$", re.IGNORECASE)
_SIGNATURE_RE = re.compile(
    r"^(?:\S+@\S+|(?:https?://|www\.)\S+|\+[\d\s()-]{6,}|(?:[A-Z][\w.&'-]*|van|von|de|der|and|of|&)(?:,?\s+(?:[A-Z][\w.&'-]*|van|von|de|der|and|of|&))*)$"
)
_COURTESY_RE = re.compile(
    r"^(?:(?:many )?thanks|thank you)(?: (?:very much )?for (?:your|the) (?:order|message|patience|email|purchase order))?[.!]?$|"
    r"^(?:apologies|sorry) for the (?:delayed|slow|late) (?:reply|response)[.!]?$|"
    r"^please let us know if you need anything else[.!]?$|"
    r"^our dispatch team will (?:share the tracking details shortly|send the shipping notice once the goods leave our warehouse)[.!]?$|"
    r"^we will (?:notify you as soon as the shipment is booked|arrange collection with our forwarder this week)[.!]?$|"
    r"^all prices are in (?:USD|EUR|GBP)[.!]?$",
    re.IGNORECASE,
)
_CONFIRM_PHRASES_RE = re.compile(r"\b(?:our confirmation|our standard lead time covers|following your message|please note that)\b", re.IGNORECASE)
_CONFIRM_VOCAB = frozenset(
    "a we are is this to that hereby pleased happy confirm confirmed confirming confirmation accept accepted acknowledge "
    "order po purchase number no ref reference in full all lines items entire whole as per the terms and at agreed prices "
    "quantities dates date delivery schedule required ordered without changes with will be supplied ship accordance on or "
    "before follows following below against for of please find attached thank you your".split()
)
_SUBJECT_CAVEAT_RE = re.compile(
    r"[€$£%]|\b(?:USD|EUR|GBP|but|except\w*|only|partial\w*|short\w*|late|delay\w*|new|chang\w*|increase\w*|revis\w*|updat\w*|"
    r"back\s?-?order\w*|substitut\w*|not|cannot|unable)\b",
    re.IGNORECASE,
)


def _is_plain_confirmation(sentence: str) -> bool:
    """True if every word belongs to a small confirmation vocabulary; one unknown word is enough to hold."""
    bare = _CONFIRM_PHRASES_RE.sub(" ", _PO_NUMBER_RE.sub(" ", sentence))
    if re.search(r"[\d%€$£?]", bare) or not (_CONFIRM_RE.search(sentence) or _FULL_RE.search(sentence)):
        return False
    return all(word in _CONFIRM_VOCAB for word in re.findall(r"[^\W\d_]+", bare.lower()))


def _unread_columns(header_cells: list[str]) -> list[str]:
    columns = _map_header(header_cells) or {}
    return [f"Unread column: {cell}" for i, cell in enumerate(header_cells) if cell and i not in columns.values()]


def _body_remarks(latest: str, used: set[str]) -> list[str]:
    remarks: list[str] = []
    in_signature = False
    for text in filter(None, map(str.strip, latest.split("\n"))):
        if text in used or _GREETING_RE.match(text):
            continue
        if _SIGN_OFF_RE.match(text):
            in_signature = True
            continue
        if in_signature and _SIGNATURE_RE.match(text):
            continue
        cells = _split_cells(text) if "|" in text or "\t" in text else []
        if cells and _is_separator(cells):
            continue
        if cells and _map_header(cells):
            remarks.extend(_unread_columns(cells))
            continue
        remarks.extend(s for s in split_sentences(text) if not _COURTESY_RE.match(s) and not _is_plain_confirmation(s))
    return remarks


def _attachment_remarks(email: dict[str, Any], used: set[str]) -> list[str]:
    remarks: list[str] = []
    readable = {id(item) for item in attachment_items(email)}
    for item in email.get("attachments") or []:
        name = str(item.get("filename", "attachment")) if isinstance(item, dict) else "attachment"
        if id(item) not in readable or not _is_csv(item):
            remarks.append(f"Unread attachment: {name}")
            continue
        rows = [row for row in str(item["content"]).splitlines() if row.strip()]
        if rows:
            remarks.extend(_unread_columns([cell.strip() for cell in next(csv.reader([rows[0]]))]))
            remarks.extend(row.strip() for row in rows[1:] if row.strip() not in used)
    return remarks


def find_remarks(email: dict[str, Any], latest: str, lines: list[ExtractedLine]) -> list[str]:
    """Return everything in a confirmation that a person still has to read."""
    used = {line.evidence.snippet for line in lines if line.evidence}
    subject = str(email.get("subject", "") or "")
    remarks = [subject] if _SUBJECT_CAVEAT_RE.search(subject) else []
    return remarks + _body_remarks(latest, used) + _attachment_remarks(email, used)


def _sentence_with(text: str, pattern: re.Pattern[str]) -> str:
    for sentence in split_sentences(text):
        if pattern.search(sentence):
            return sentence
    return ""


def _snippet_line_with(text: str, needle: str) -> str:
    for line in (text or "").split("\n"):
        if needle in line:
            return line.strip()
    return needle


def verify_evidence(evidence: list[Evidence], sources: dict[str, str]) -> bool:
    """Ground every evidence snippet in its source. Returns True if all verify."""
    all_ok = True
    for ev in evidence:
        if ev.source == "po_terms":
            ev.verified = True
            continue
        source_text = sources.get(ev.source, "")
        snippet = (ev.snippet or "").strip()
        ev.verified = bool(snippet) and snippet in source_text
        all_ok = all_ok and ev.verified
    return all_ok


# ---------------------------------------------------------------------------
# v1_grounded
# ---------------------------------------------------------------------------

def extract_grounded(email: dict[str, Any]) -> Extraction:
    raw = raw_email_text(email)
    latest = strip_quoted(raw).strip()
    subject = str(email.get("subject", "") or "")
    headers = {str(k).lower(): str(v) for k, v in (email.get("headers") or {}).items()}
    sources = sources_for_verification(email)
    evidence: list[Evidence] = []
    notes: list[str] = []

    # --- non-actionable (auto-replies, newsletters, promotions, auto-acks) ---
    auto_header = headers.get("auto-submitted", "").lower()
    if "auto-replied" in auto_header or "auto-generated" in auto_header:
        snippet = _sentence_with(latest, _NON_ACTIONABLE_BODY) or subject
        source = "body" if snippet and snippet in latest else "subject"
        evidence.append(Evidence(snippet=snippet or subject, source=source))
        return _finish(email, Extraction(extractor="v1_grounded", intent="non_actionable", evidence=evidence), sources)
    if _NON_ACTIONABLE_SUBJECT.search(subject) or _NON_ACTIONABLE_BODY.search(latest):
        if _NON_ACTIONABLE_BODY.search(latest):
            snippet = _sentence_with(latest, _NON_ACTIONABLE_BODY)
            evidence.append(Evidence(snippet=snippet, source="body"))
        else:
            evidence.append(Evidence(snippet=subject, source="subject"))
        return _finish(email, Extraction(extractor="v1_grounded", intent="non_actionable", evidence=evidence), sources)

    # --- PO references ---
    po_numbers = find_po_numbers(latest)
    if po_numbers:
        evidence.append(Evidence(snippet=_snippet_line_with(latest, po_numbers[0]), source="body"))
        if len(po_numbers) > 1:
            evidence.append(Evidence(snippet=_snippet_line_with(latest, po_numbers[1]), source="body"))

    # --- intent (ordered: change request -> reject -> question -> confirm) ---
    intent = "ambiguous"
    for candidate, pattern in (("change_request", _CHANGE_RE), ("reject", _REJECT_RE)):
        sentence = _sentence_with(latest, pattern)
        if sentence:
            intent = candidate
            evidence.append(Evidence(snippet=sentence, source="body"))
            break
    if intent == "ambiguous" and "?" in latest:
        sentence = _sentence_with(latest, _QUESTION_RE)
        if sentence:
            intent = "question"
            evidence.append(Evidence(snippet=sentence, source="body"))
    if intent == "ambiguous":
        sentence = _sentence_with(latest, _CONFIRM_RE)
        if sentence:
            intent = "confirm"
            evidence.append(Evidence(snippet=sentence, source="body"))

    # --- stated currency (body notes and attachment bodies) ---
    note_currency = detect_email_currency(latest)
    for item in attachment_items(email):
        note_currency = note_currency or detect_email_currency(str(item.get("content", "")))

    # --- lines: body tables + bullets, then CSV attachments ---
    lines: list[ExtractedLine] = []
    lines.extend(parse_tables(latest, "body", note_currency))
    lines.extend(parse_bullets(latest, "body", note_currency))
    for item in attachment_items(email):
        if _is_csv(item):
            lines.extend(parse_csv_text(str(item["content"]), str(item.get("filename", "attachment")), note_currency))
    if _BACKORDER_RE.search(latest):
        notes.append("backorder")

    # email-level currency: what the lines state, else the note ("all prices in X")
    line_currencies = [line.currency for line in lines if line.currency]
    currency = max(set(line_currencies), key=line_currencies.count) if line_currencies else note_currency
    for line in lines:
        line.evidence = line.evidence or Evidence(snippet="", source="body", verified=False)

    full_confirmation = intent == "confirm" and not lines and bool(_FULL_RE.search(latest))
    if intent == "confirm" and not lines and not full_confirmation:
        intent = "ambiguous"  # "we confirm" with no lines and no "in full" phrase

    extraction = Extraction(
        extractor="v1_grounded",
        po_numbers=po_numbers,
        intent=intent,
        full_confirmation=full_confirmation,
        lines=lines,
        currency=currency,
        evidence=evidence,
        notes=notes,
        remarks=find_remarks(email, latest, lines) if intent == "confirm" else [],
    )
    return _finish(email, extraction, sources)


def _finish(email: dict[str, Any], extraction: Extraction, sources: dict[str, str]) -> Extraction:
    """Run the grounding gate over every evidence item (including lines)."""
    all_evidence: list[Evidence] = list(extraction.evidence)
    for line in extraction.lines:
        if line.evidence is not None:
            all_evidence.append(line.evidence)
    ok = verify_evidence(all_evidence, sources)
    extraction.ungrounded = not ok
    return extraction


# ---------------------------------------------------------------------------
# v0_naive: flat regex baseline (no quote stripping, no attachments, no evidence)
# ---------------------------------------------------------------------------

def extract_naive(email: dict[str, Any]) -> Extraction:
    raw = raw_email_text(email)
    po_numbers = find_po_numbers(raw)
    lines = parse_tables(raw, "body") + parse_bullets(raw, "body")
    for line in lines:
        line.evidence = None  # the baseline emits no evidence at all
    if not po_numbers:
        intent = "non_actionable"
        lines = []
    else:
        intent = "confirm"
    full = intent == "confirm" and not lines
    return Extraction(
        extractor="v0_naive",
        po_numbers=po_numbers,
        intent=intent,
        full_confirmation=full,
        lines=lines,
        currency="",
        evidence=[],
        notes=[],
        ungrounded=False,
    )


EXTRACTORS = {"v0_naive": extract_naive, "v1_grounded": extract_grounded}


def extract(email: dict[str, Any], extractor: str = "v1_grounded") -> Extraction:
    if extractor not in EXTRACTORS:
        raise ValueError(f"unknown extractor: {extractor}")
    return EXTRACTORS[extractor](email)
