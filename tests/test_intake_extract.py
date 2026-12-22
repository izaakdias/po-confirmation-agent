from __future__ import annotations

import json

from conftest import pick

from poagent.email_intake import html_to_text, raw_email_text, sources_for_verification, strip_quoted
from poagent.extract import (
    _finish,
    detect_email_currency,
    extract,
    extract_grounded,
    find_po_numbers,
    parse_bullets,
    parse_csv_text,
    parse_date,
    parse_price_cell,
    parse_qty_cell,
    parse_tables,
)
from poagent.models import Evidence

REPLY = "Hello Alex,\n\nApologies for the delay. We confirm PO #4500100001 as follows:\n\n{body}\n\nBest regards,\nLena"


def test_strip_quoted_bottom_posted_removes_quoted_thread():
    text = (
        "On 18 Dec 2026, at 09:12, Alex Morgan <purchasing@acme-industrial.example> wrote:\n"
        "> Hello Lena,\n"
        "> Could you please confirm PO #4500900001 for 400 pcs at USD 0.40?\n"
        "> Thanks,\n> Alex\n\n"
        "Hello Alex,\n\nWe confirm PO #4500100001.\n\nBest regards,\nLena"
    )
    cleaned = strip_quoted(text)
    assert "4500900001" not in cleaned
    assert "4500100001" in cleaned
    assert "We confirm PO #4500100001." in cleaned


def test_strip_quoted_top_posted_and_outlook_blocks():
    top = "We confirm PO #4500100002.\n\nOn 18 Dec 2026, Alex wrote:\n> Please confirm PO #4500900002.\n> Thanks"
    assert "4500900002" not in strip_quoted(top)
    assert "4500100002" in strip_quoted(top)
    outlook = "We confirm PO #4500100003.\n\n-----Original Message-----\nFrom: Alex Morgan\nSent: Friday\nPlease confirm PO #4500900003."
    cleaned = strip_quoted(outlook)
    assert "4500100003" in cleaned and "4500900003" not in cleaned


def test_html_to_text_converts_table_rows_to_pipes():
    html = (
        "<p>Hello Alex,</p><p>We confirm PO #4500100001.</p>"
        "<table><tr><th>SKU</th><th>Description</th><th>Qty</th><th>Unit Price</th><th>Promised Date</th></tr>"
        "<tr><td>KX-1234</td><td>Hex bolt, 50 mm</td><td>1,200</td><td>EUR 0.42</td><td>2027-01-20</td></tr></table>"
        "<p>Best regards</p>"
    )
    text = html_to_text(html)
    assert "SKU | Description | Qty | Unit Price | Promised Date" in text
    lines = parse_tables(text)
    assert len(lines) == 1
    assert lines[0].sku == "KX-1234" and lines[0].qty == 1200 and lines[0].unit_price == 0.42
    assert lines[0].currency == "EUR" and lines[0].promised_date == "2027-01-20"


def test_find_po_numbers_variants_and_dedupe():
    text = (
        "Against PO #4500100001 we confirm.\n"
        "Purchase Order: 4500100002 is separate.\n"
        "P.O. No. 4500100003 was sent earlier. Reference 4500100001 again.\n"
        "Order ref. 4500100004."
    )
    assert find_po_numbers(text) == ["4500100001", "4500100002", "4500100003", "4500100004"]
    assert find_po_numbers("No reference here, call 555-0100.") == []


def test_parsers_for_prices_quantities_and_dates():
    assert parse_price_cell("USD 1,250.00") == (1250.0, "USD")
    assert parse_price_cell("EUR 0.42") == (0.42, "EUR")
    assert parse_price_cell("€0.39") == (0.39, "EUR")
    assert parse_price_cell("£12.50") == (12.5, "GBP")
    assert parse_price_cell("0.42 USD") == (0.42, "USD")
    assert parse_price_cell("1,250.00") == (1250.0, "")
    assert parse_qty_cell("1,200 pcs") == 1200.0
    assert parse_qty_cell("no quantity") is None
    assert parse_date("2027-01-14") == "2027-01-14"
    assert parse_date("5 Feb 2027") == "2027-02-05"
    assert parse_date("Feb 5, 2027") == "2027-02-05"
    assert parse_date("soon") == ""


def test_parse_tables_skips_separators_and_alt_headers():
    text = (
        "Part No. | Description | Quantity | Unit Price | Delivery Date\n"
        "---------|-------------|----------|------------|--------------\n"
        "NW-4410 | Copper busbar, 20 x 3 mm | 1,500 | USD 18.20 | 12 Feb 2027\n"
        "NW-9001 | Brass rod, 10 mm | 250 | USD 11.35 | 2027-02-14\n"
        "\nTotal: USD 30,000.00\n"
    )
    lines = parse_tables(text)
    assert [(l.sku, l.qty, l.unit_price, l.promised_date) for l in lines] == [
        ("NW-4410", 1500.0, 18.2, "2027-02-12"),
        ("NW-9001", 250.0, 11.35, "2027-02-14"),
    ]
    assert all(line.evidence and line.evidence.source == "body" for line in lines)


def test_parse_bullets_extracts_lines_with_dates():
    text = (
        "- KX-1234: 1,200 pcs at EUR 0.42 each — promised 2027-01-20\n"
        "- KX-5678: 300 pcs at €1.10 each — promised 5 Feb 2027\n"
        "Some prose that is not a line item\n"
    )
    lines = parse_bullets(text)
    assert [(l.sku, l.qty, l.unit_price, l.currency, l.promised_date) for l in lines] == [
        ("KX-1234", 1200.0, 0.42, "EUR", "2027-01-20"),
        ("KX-5678", 300.0, 1.10, "EUR", "2027-02-05"),
    ]


def test_parse_csv_attachment():
    csv_text = (
        "sku,description,qty,unit_price,currency,promised_date\n"
        'HP-1001,"LDPE film roll, 500 mm x 200 m",250,24.50,EUR,2027-02-01\n'
        "HP-1002,HDPE granulate natural,1500,1.35,EUR,2027-02-03\n"
    )
    lines = parse_csv_text(csv_text, "confirmation.csv")
    assert [(l.sku, l.qty, l.unit_price, l.currency, l.promised_date) for l in lines] == [
        ("HP-1001", 250.0, 24.5, "EUR", "2027-02-01"),
        ("HP-1002", 1500.0, 1.35, "EUR", "2027-02-03"),
    ]
    assert all(l.evidence and l.evidence.source == "attachment:confirmation.csv" for l in lines)
    sources = {"attachment:confirmation.csv": csv_text}
    assert all(l.evidence.snippet in sources[l.evidence.source] for l in lines)


def test_currency_note_detection():
    assert detect_email_currency("All prices are quoted in EUR as per our list.") == "EUR"
    assert detect_email_currency("All prices are in USD.") == "USD"
    assert detect_email_currency("Currency: GBP") == "GBP"
    assert detect_email_currency("No currency mentioned") == ""


def test_grounded_extractor_matches_every_golden_label(corpus):
    mismatches = []
    for email in corpus["emails"]:
        if email["delivery_role"] == "replay":
            continue
        golden = email["golden"]
        extraction = extract(email, "v1_grounded")
        gold_lines = sorted((l["sku"], round(l["qty"], 2), round(l["unit_price"], 2), l["promised_date"]) for l in golden["lines"])
        pred_lines = sorted(line.key_tuple() for line in extraction.lines)
        ok = (
            set(extraction.po_numbers) == set(golden["po_numbers"])
            and extraction.intent == golden["intent"]
            and extraction.full_confirmation == golden["full_confirmation"]
            and pred_lines == gold_lines
            and not extraction.ungrounded
        )
        if not ok:
            mismatches.append((email["email_id"], email["scenario"]))
    assert mismatches == []
    assert extract(corpus["emails"][0], "v0_naive").extractor == "v0_naive"
    assert extract(corpus["emails"][0], "v1_grounded").extractor == "v1_grounded"


def test_extractor_unknown_name_raises():
    import pytest

    with pytest.raises(ValueError):
        extract({}, "v9")


def test_naive_extractor_fails_on_quotes_and_attachments(corpus):
    thread = pick(corpus, "clean_confirm_thread", 0)
    naive = extract(thread, "v0_naive")
    assert naive.po_numbers != thread["golden"]["po_numbers"]
    assert naive.po_numbers[0].startswith("45001")
    csv_email = pick(corpus, "clean_confirm_csv", 0)
    naive_csv = extract(csv_email, "v0_naive")
    assert naive_csv.lines == []
    assert naive_csv.full_confirmation is True
    assert naive_csv.evidence == []


def test_every_grounded_evidence_snippet_verifies_against_its_source(corpus):
    for email in corpus["emails"]:
        if email["delivery_role"] == "replay":
            continue
        extraction = extract_grounded(email)
        sources = sources_for_verification(email)
        evidence = list(extraction.evidence)
        for line in extraction.lines:
            if line.evidence:
                evidence.append(line.evidence)
        for ev in evidence:
            assert ev.source in sources, (email["email_id"], ev.source)
            assert ev.snippet in sources[ev.source], (email["email_id"], ev.snippet[:80], ev.source)
            assert ev.verified is True


def test_grounding_gate_flags_fabricated_snippet(corpus):
    email = pick(corpus, "clean_confirm", 0)
    extraction = extract_grounded(email)
    sources = sources_for_verification(email)
    assert extraction.ungrounded is False
    extraction.evidence.append(Evidence(snippet="This sentence does not exist in the email.", source="body"))
    _finish(email, extraction, sources)
    assert extraction.ungrounded is True
    assert extraction.evidence[-1].verified is False


def test_raw_email_text_prefers_plain_body_and_falls_back_to_html():
    assert raw_email_text({"body": "plain", "body_html": "<p>html</p>"}) == "plain"
    assert "html" in raw_email_text({"body": None, "body_html": "<p>html</p>"})
    assert raw_email_text({"body": None, "body_html": None}) == ""
