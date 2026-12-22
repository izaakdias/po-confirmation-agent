"""Email intake helpers: HTML to text, quote stripping, sender parsing, attachments."""

from __future__ import annotations

import re
from html.parser import HTMLParser
from typing import Any

_QUOTE_HEADER = re.compile(r"^\s*On .+wrote:\s*$", re.IGNORECASE)
_QUOTE_HEADER_PT = re.compile(r"^\s*Em .+escreveu:\s*$", re.IGNORECASE)
_OUTLOOK_SEP = re.compile(r"^\s*-{2,}\s*(Original Message|Mensagem original)\s*-{2,}\s*$", re.IGNORECASE)
_OUTLOOK_FROM = re.compile(r"^\s*From:\s+\S", re.IGNORECASE)
_OUTLOOK_SENT = re.compile(r"^\s*(Sent|Date|Enviado em):\s+\S", re.IGNORECASE)


class _HTMLText(HTMLParser):
    """Small HTML to pipe-table/preserving-lines converter for email bodies."""

    _BLOCK = {"p", "div", "h1", "h2", "h3", "h4", "li", "tr", "table", "ul", "ol", "blockquote"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in ("script", "style"):
            self._skip += 1
        elif tag == "br":
            self.parts.append("\n")
        elif tag == "tr":
            self.parts.append("\n")
        elif tag in ("td", "th"):
            self.parts.append(" | ")
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in ("script", "style"):
            self._skip = max(0, self._skip - 1)
        elif tag in self._BLOCK and tag != "tr":
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def _clean_line(line: str) -> str:
    line = re.sub(r"[ \t\u00a0]+", " ", line).strip()
    # " | a | b | " -> "a | b"
    if line.startswith("|"):
        line = line.lstrip("|").strip()
    return line


def html_to_text(html: str) -> str:
    """Convert an HTML email body into plain text; table rows become pipe-delimited lines."""
    parser = _HTMLText()
    parser.feed(html or "")
    parser.close()
    raw = "".join(parser.parts)
    lines = [_clean_line(line) for line in raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    # Collapse runs of blank lines but keep single blank lines between blocks.
    out: list[str] = []
    for line in lines:
        if line:
            out.append(line)
        elif out and out[-1] != "":
            out.append("")
    return "\n".join(out).strip()


def raw_email_text(email: dict[str, Any]) -> str:
    """Plain text of the email body as received (HTML converted, nothing stripped)."""
    body = email.get("body")
    html = email.get("body_html")
    if isinstance(body, str) and body.strip():
        return body.replace("\r\n", "\n").replace("\r", "\n")
    if isinstance(html, str) and html.strip():
        return html_to_text(html)
    return ""


def strip_quoted(text: str) -> str:
    """Return only the newest message: drop quoted lines and quoted reply headers.

    Handles bottom-posted replies (quote first, reply after), top-posted replies
    (reply first, "On ... wrote:" + ">" lines after) and Outlook-style
    "-----Original Message-----" blocks (everything after is quoted).
    """
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    kept: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if _OUTLOOK_SEP.match(line):
            break
        if _OUTLOOK_FROM.match(line) and i + 1 < len(lines) and _OUTLOOK_SENT.match(lines[i + 1]):
            break
        if stripped.startswith(">"):
            i += 1
            continue
        if _QUOTE_HEADER.match(line) or _QUOTE_HEADER_PT.match(line):
            i += 1
            continue
        kept.append(line)
        i += 1
    return "\n".join(kept)


def split_sentences(text: str) -> list[str]:
    """Split text into sentence-like chunks that keep their original characters."""
    chunks: list[str] = []
    for line in text.replace("\r\n", "\n").split("\n"):
        line = line.strip()
        if not line:
            continue
        # Split after sentence terminators followed by whitespace, keep delimiters.
        start = 0
        for match in re.finditer(r"[.!?](?=\s+[A-Z0-9])", line):
            end = match.end()
            chunks.append(line[start:end].strip())
            start = end
        tail = line[start:].strip()
        if tail:
            chunks.append(tail)
    return [chunk for chunk in chunks if chunk]


def parse_sender(from_header: str) -> tuple[str, str]:
    """Return (display_name, address) from a From header."""
    match = re.search(r"<([^>]+)>", from_header or "")
    if match:
        address = match.group(1).strip().lower()
        name = (from_header[: match.start()].strip().strip('"') or address.split("@")[0]).strip()
        return name, address
    address = (from_header or "").strip().lower()
    return address.split("@")[0] if address else "", address


def sender_domain(from_header: str) -> str:
    _, address = parse_sender(from_header)
    return address.split("@")[-1].lower() if "@" in address else ""


def attachment_items(email: dict[str, Any]) -> list[dict[str, Any]]:
    items = email.get("attachments") or []
    return [item for item in items if isinstance(item, dict) and isinstance(item.get("content"), str)]


def sources_for_verification(email: dict[str, Any]) -> dict[str, str]:
    """Map evidence source name to the raw text a snippet must be found in."""
    sources: dict[str, str] = {"body": raw_email_text(email), "subject": str(email.get("subject", ""))}
    if isinstance(email.get("body_html"), str) and email["body_html"].strip():
        # Snippets extracted from the converted HTML are matched against the converted text.
        sources["body_html"] = raw_email_text(email)
    for item in attachment_items(email):
        name = str(item.get("filename", "attachment"))
        sources[f"attachment:{name}"] = str(item["content"]).replace("\r\n", "\n").replace("\r", "\n")
    return sources


def normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()
