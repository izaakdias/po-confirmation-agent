from __future__ import annotations

from poagent.models import POLine, PurchaseOrder, ExtractedLine, Extraction, primary_reason
from poagent.policy import evaluate_policy


def make_po(currency: str = "EUR") -> PurchaseOrder:
    return PurchaseOrder(
        po_number="4500100001",
        supplier_name="Kestrel Components GmbH",
        supplier_domain="kestrel-components.example",
        currency=currency,
        required_date="2027-02-01",
        lines=[
            POLine(line_no=1, sku="KX-1001", description="Hex bolt", qty=100, unit_price=10.00, required_date="2027-02-01"),
            POLine(line_no=2, sku="KX-1002", description="Washer", qty=50, unit_price=20.00, required_date="2027-02-01"),
        ],
    )


EMAIL = {"from": "Kestrel Components GmbH <orders@kestrel-components.example>"}


def line(sku: str = "KX-1001", qty: float = 100, price: float = 10.00, date: str = "2027-02-01") -> ExtractedLine:
    return ExtractedLine(sku=sku, qty=qty, unit_price=price, promised_date=date, currency="EUR")


def make_ext(**overrides) -> Extraction:
    base = dict(
        extractor="v1_grounded",
        po_numbers=["4500100001"],
        intent="confirm",
        full_confirmation=False,
        lines=[line(), line("KX-1002", 50, 20.00)],
        currency="EUR",
        evidence=[],
        notes=[],
        ungrounded=False,
    )
    base.update(overrides)
    return Extraction(**base)


def test_exact_lines_auto_confirm():
    decision = evaluate_policy(make_ext(), make_po(), EMAIL)
    assert decision.decision == "auto_confirm"
    assert decision.reasons == [] and decision.primary_reason is None
    assert decision.proposed_action["type"] == "confirm"
    assert [l["line_no"] for l in decision.confirmation_lines] == [1, 2]
    assert decision.proposed_action["lines"][0]["unit_price"] == 10.0


def test_price_tolerance_boundary():
    at_limit = make_ext(lines=[line(price=10.05), line("KX-1002", 50, 20.00)])
    assert evaluate_policy(at_limit, make_po(), EMAIL).decision == "auto_confirm"
    over_limit = make_ext(lines=[line(price=10.06), line("KX-1002", 50, 20.00)])
    decision = evaluate_policy(over_limit, make_po(), EMAIL)
    assert decision.decision == "needs_approval"
    assert decision.primary_reason == "price_variance"
    assert decision.proposed_action["type"] == "confirm_with_variances"
    assert decision.proposed_action["lines"][0]["unit_price"] == 10.06


def test_date_grace_boundary():
    within = make_ext(lines=[line(date="2027-02-03"), line("KX-1002", 50, 20.00)])
    assert evaluate_policy(within, make_po(), EMAIL).decision == "auto_confirm"
    late = make_ext(lines=[line(date="2027-02-04"), line("KX-1002", 50, 20.00)])
    decision = evaluate_policy(late, make_po(), EMAIL)
    assert decision.decision == "needs_approval"
    assert decision.primary_reason == "date_slip"
    assert "+3 days" in decision.proposed_action["variances"][0]["detail"]


def test_early_or_missing_promised_date_is_accepted():
    early = make_ext(lines=[line(date="2027-01-20"), line("KX-1002", 50, 20.00, date="")])
    decision = evaluate_policy(early, make_po(), EMAIL)
    assert decision.decision == "auto_confirm"
    assert decision.confirmation_lines[1]["promised_date"] == "2027-02-01"  # falls back to required date


def test_quantity_short_and_over_need_approval():
    short = make_ext(lines=[line(qty=80), line("KX-1002", 50, 20.00)], notes=["backorder"])
    decision = evaluate_policy(short, make_po(), EMAIL)
    assert decision.decision == "needs_approval"
    assert decision.primary_reason == "qty_variance"
    assert "backorder" in decision.proposed_action["variances"][0]["detail"]
    over = make_ext(lines=[line(qty=120), line("KX-1002", 50, 20.00)])
    decision_over = evaluate_policy(over, make_po(), EMAIL)
    assert decision_over.primary_reason == "qty_variance"
    assert "over" in decision_over.proposed_action["variances"][0]["detail"]


def test_substitution_is_manual_review():
    ext = make_ext(lines=[line("KX-9999", 100, 10.00), line("KX-1002", 50, 20.00)])
    decision = evaluate_policy(ext, make_po(), EMAIL)
    assert decision.decision == "needs_approval"
    assert decision.primary_reason == "substitution"
    assert decision.proposed_action["type"] == "manual_review"


def test_missing_line_and_duplicate_line():
    missing = make_ext(lines=[line()])
    decision = evaluate_policy(missing, make_po(), EMAIL)
    assert decision.primary_reason == "missing_lines"
    assert decision.proposed_action["type"] == "manual_review"
    duplicate = make_ext(lines=[line(), line(), line("KX-1002", 50, 20.00)])
    decision_dup = evaluate_policy(duplicate, make_po(), EMAIL)
    assert "duplicate_line" in decision_dup.reasons
    assert decision_dup.proposed_action["type"] == "manual_review"


def test_currency_mismatch_skips_price_comparison():
    ext = make_ext(lines=[line(price=9.20), line("KX-1002", 50, 18.40)], currency="USD")
    decision = evaluate_policy(ext, make_po(currency="EUR"), EMAIL)
    assert decision.decision == "needs_approval"
    assert decision.reasons == ["currency_mismatch"]
    assert decision.proposed_action["type"] == "manual_review"


def test_missing_currency_statement_is_assumed_to_be_po_currency():
    ext = make_ext(currency="", lines=[line(price=10.00), line("KX-1002", 50, 20.00)])
    assert evaluate_policy(ext, make_po(), EMAIL).decision == "auto_confirm"


def test_supplier_mismatch_unknown_po_and_multiple_pos():
    wrong_sender = {"from": "Other Supplier <sales@other.example>"}
    d = evaluate_policy(make_ext(), make_po(), wrong_sender)
    assert d.primary_reason == "supplier_mismatch"
    d2 = evaluate_policy(make_ext(), None, EMAIL)
    assert d2.primary_reason == "unknown_po"
    d3 = evaluate_policy(make_ext(po_numbers=["4500100001", "4500100002"]), make_po(), EMAIL)
    assert d3.primary_reason == "multiple_pos"
    assert d3.decision == "needs_approval"
    d4 = evaluate_policy(make_ext(po_numbers=[]), None, EMAIL)
    assert d4.primary_reason == "no_po_reference"
    d5 = evaluate_policy(make_ext(), None, EMAIL, erp_error=True)
    assert d5.primary_reason == "erp_unavailable"


def test_full_confirmation_uses_po_terms():
    ext = make_ext(full_confirmation=True, lines=[])
    decision = evaluate_policy(ext, make_po(), EMAIL)
    assert decision.decision == "auto_confirm"
    assert decision.proposed_action["type"] == "confirm_in_full"
    assert [(l["sku"], l["qty_confirmed"], l["unit_price"], l["promised_date"]) for l in decision.confirmation_lines] == [
        ("KX-1001", 100.0, 10.0, "2027-02-01"),
        ("KX-1002", 50.0, 20.0, "2027-02-01"),
    ]


def test_confirm_without_lines_or_full_phrase_is_ambiguous():
    ext = make_ext(full_confirmation=False, lines=[])
    decision = evaluate_policy(ext, make_po(), EMAIL)
    assert decision.decision == "needs_approval"
    assert decision.primary_reason == "ambiguous_intent"


def test_reject_change_question_and_non_actionable():
    assert evaluate_policy(make_ext(intent="reject", lines=[]), make_po(), EMAIL).primary_reason == "supplier_rejected"
    assert evaluate_policy(make_ext(intent="change_request", lines=[]), make_po(), EMAIL).primary_reason == "supplier_change_request"
    assert evaluate_policy(make_ext(intent="question", lines=[]), make_po(), EMAIL).primary_reason == "supplier_question"
    ignored = evaluate_policy(make_ext(intent="non_actionable", po_numbers=[], lines=[]), None, EMAIL)
    assert ignored.decision == "ignore" and ignored.primary_reason is None
    assert ignored.proposed_action == {"type": "archive"}


def test_ungrounded_blocks_auto_confirm():
    decision = evaluate_policy(make_ext(ungrounded=True), make_po(), EMAIL)
    assert decision.decision == "needs_approval"
    assert decision.primary_reason == "ungrounded"


def test_primary_reason_is_highest_severity():
    assert primary_reason(["date_slip", "price_variance", "qty_variance"]) == "qty_variance"
    assert primary_reason(["price_variance", "currency_mismatch"]) == "currency_mismatch"
    assert primary_reason(["supplier_question", "unknown_po"]) == "unknown_po"
    assert primary_reason([]) is None


def test_multiple_variances_route_to_approval_with_all_reasons():
    ext = make_ext(lines=[line(qty=90, price=11.00, date="2027-02-10"), line("KX-1002", 50, 20.00)])
    decision = evaluate_policy(ext, make_po(), EMAIL)
    assert decision.primary_reason == "qty_variance"
    assert set(decision.reasons) == {"qty_variance", "price_variance", "date_slip"}
    assert decision.proposed_action["type"] == "confirm_with_variances"
    assert len(decision.proposed_action["variances"]) == 3
