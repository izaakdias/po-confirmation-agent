"""Hand-written confirmations with a caveat somewhere. None may be auto-confirmed."""

from __future__ import annotations

import pytest

from poagent.extract import extract
from poagent.policy import evaluate_policy

from test_policy import EMAIL, make_po

TABLE = "SKU | Qty | Unit Price | Promised Date\nKX-1001 | 100 | EUR 10.00 | 2027-02-01\nKX-1002 | 50 | EUR 20.00 | 2027-02-01\n\n"

FULL_CAVEATS = [
    "Confirmed, but price for KX-1001 is now EUR 11.20. Rest as ordered.",
    "We confirm PO 4500100001 in full. Price per bolt goes to 11.20.",
    "We confirm all items. Washers will follow in March.",
    "Order accepted as per PO terms, except the washers.",
    "Confirmed in full, delivery two weeks later than requested.",
    "We confirm the entire order. Freight will be charged separately.",
    "Confirmed as ordered. We are sending A4 grade in place of A2.",
    "All lines confirmed. Payment terms change to 30 days net.",
    "Confirmed in full, assuming you take a full pallet.",
    "We accept the order as per PO terms and a 3% energy charge applies.",
    "We confirm all lines. Stock on washers is tight and may not cover everything.",
    "Confirmed without changes. Please note our plant closes from 25 January.",
    "Confirmed as ordered, ship date to be advised.",
    "We confirm in full at the prices in our latest list.",
]
HELD_OUT_CAVEATS = [
    "We confirm all items at our prices.",
    "Confirmed in full, shipping date to follow.",
    "Order accepted as per PO terms. Tooling cost of EUR 400 is on top.",
    "All lines confirmed; incoterms are EXW from today.",
    "Confirmed as ordered. Our factory is on strike.",
    "We confirm the entire order, packed in lots of 90.",
    "Confirmed in full. Please send a signed copy, otherwise the slot is released.",
    "We accept the whole order. Delivery goes to your Lyon site.",
    "Confirmed without changes. The washers come from a different maker.",
    "We confirm all lines, prices per hundred.",
]
TABLE_CAVEATS = [
    "Prices above exclude the energy charge.",
    "Washers ship from our Turkish plant, customs is on your side.",
    "KX-1002 leaves two weeks after the date shown.",
    "Valid only for payment in advance.",
    "Bolts come zinc plated rather than stainless.",
    "Quantities may vary by 10%.",
]
CLEAN = [
    "Thank you for your order.\n\nWe confirm PO 4500100001 in full.",
    "We confirm PO 4500100001 as ordered.\n\nThanks",
    "Order confirmed without changes.",
]


def decide(body: str):
    if "4500100001" not in body:
        body = "We confirm PO 4500100001.\n\n" + body
    email = {**EMAIL, "subject": "Re: PO 4500100001", "body": f"Hello Alex,\n\n{body}\n\nBest regards,\nLena"}
    return evaluate_policy(extract(email), make_po(), email)


@pytest.mark.parametrize("text", FULL_CAVEATS + HELD_OUT_CAVEATS)
def test_caveat_next_to_full_confirmation_is_held(text: str) -> None:
    assert decide(text).decision == "needs_approval"


@pytest.mark.parametrize("text", TABLE_CAVEATS)
def test_caveat_next_to_matching_table_is_held(text: str) -> None:
    assert decide("We confirm the lines below.\n\n" + TABLE + text).decision == "needs_approval"


def test_caveat_after_signature_is_held() -> None:
    assert decide("We confirm in full.\n\nBest regards,\nLena\nPS: bolts are now EUR 11.20").decision == "needs_approval"


@pytest.mark.parametrize("text", CLEAN)
def test_plain_confirmation_still_goes_through(text: str) -> None:
    assert decide(text).decision == "auto_confirm"


def test_matching_table_still_goes_through() -> None:
    assert decide("We confirm the lines below.\n\n" + TABLE).decision == "auto_confirm"


MISPLACED_CAVEATS = {
    "greeting": {"body": "Hi Alex, washers are delayed\n\nWe confirm PO 4500100001 in full.\n\nBest regards,\nLena"},
    "early thanks": {"body": "We confirm PO 4500100001 in full.\n\nThanks,\nWashers come from a different maker.\nLena"},
    "sign-off lookalike": {"body": "We confirm PO 4500100001 in full.\nRegards the bolts: A4 grade supplied.\nLena"},
    "after signature": {"body": "We confirm PO 4500100001 in full.\n\nBest regards,\nLena\nBolts ship from our Turkish plant"},
    "subject": {"subject": "Re: PO 4500100001 - new price EUR 11.20", "body": "We confirm PO 4500100001 in full."},
    "table column": {"body": "We confirm PO 4500100001 as follows:\n\nSKU | Qty | Unit Price | Promised Date | Remark\n"
                             "KX-1001 | 100 | EUR 10.00 | 2027-02-01 | zinc plated\nKX-1002 | 50 | EUR 20.00 | 2027-02-01 | ok"},
    "attachment row": {"body": "We confirm PO 4500100001, please find attached our confirmation.",
                       "attachments": [{"filename": "c.csv", "content_type": "text/csv",
                                        "content": "SKU,Qty,Unit Price,Promised Date\n"
                                                   "KX-1001,100,EUR 10.00,2027-02-01\nKX-1002,50,EUR 20.00,2027-02-01\nFreight not included"}]},
    "unread attachment": {"body": "We confirm PO 4500100001 in full.",
                          "attachments": [{"filename": "terms.pdf", "content_type": "application/pdf"}]},
    "attachment column": {"body": "We confirm PO 4500100001, please find attached our confirmation.",
                          "attachments": [{"filename": "c.csv", "content_type": "text/csv",
                                           "content": "SKU,Qty,Unit Price,Promised Date,Remark\n"
                                                      "KX-1001,100,EUR 10.00,2027-02-01,zinc plated\nKX-1002,50,EUR 20.00,2027-02-01,ok"}]},
}


@pytest.mark.parametrize("where", MISPLACED_CAVEATS)
def test_caveat_outside_the_main_text_is_held(where: str) -> None:
    email = {**EMAIL, "subject": "Re: PO 4500100001", **MISPLACED_CAVEATS[where]}
    assert evaluate_policy(extract(email), make_po(), email).decision == "needs_approval"
