from __future__ import annotations

import json

from conftest import po_for

from poagent.corpus import SCENARIOS, generate_corpus, load_corpus, write_corpus


def test_corpus_is_deterministic():
    a = generate_corpus(seed=123)
    b = generate_corpus(seed=123)
    c = generate_corpus(seed=124)
    assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)
    assert json.dumps(a["emails"], sort_keys=True) != json.dumps(c["emails"], sort_keys=True)


def test_corpus_counts_and_identifiers(corpus):
    meta = corpus["meta"]
    assert meta["deliveries"] == 78
    assert meta["unique_messages"] == 75
    assert meta["replays"] == 3
    assert meta["po_count"] == 75
    assert set(meta["scenarios"]) == set(SCENARIOS)
    email_ids = [e["email_id"] for e in corpus["emails"]]
    assert len(set(email_ids)) == len(email_ids)
    message_ids = {e["message_id"] for e in corpus["emails"]}
    assert len(message_ids) == 75
    replays = [e for e in corpus["emails"] if e["delivery_role"] == "replay"]
    assert len(replays) == 3
    originals = {e["email_id"]: e for e in corpus["emails"] if e["delivery_role"] == "unique"}
    for replay in replays:
        assert replay["golden"]["expected_decision"] == "duplicate"
        assert replay["golden"]["replay_of"] in originals
        original = originals[replay["golden"]["replay_of"]]
        assert replay["message_id"] == original["message_id"]
        assert replay["email_id"] != original["email_id"]


def test_corpus_golden_labels_are_consistent(corpus):
    unique = [e for e in corpus["emails"] if e["delivery_role"] == "unique"]
    by_scenario: dict[str, list[dict]] = {}
    for email in unique:
        by_scenario.setdefault(email["scenario"], []).append(email)
    assert all(len(v) == 5 for v in by_scenario.values())
    for scenario in ("clean_confirm", "clean_confirm_full", "clean_confirm_csv", "clean_confirm_thread"):
        for email in by_scenario[scenario]:
            assert email["golden"]["expected_decision"] == "auto_confirm"
            assert email["golden"]["primary_reason"] is None
    for scenario in ("price_variance", "qty_short", "date_slip", "substitution", "supplier_changes",
                     "currency_mismatch", "unknown_po", "supplier_mismatch", "supplier_question", "multi_po"):
        for email in by_scenario[scenario]:
            assert email["golden"]["expected_decision"] == "needs_approval"
            assert email["golden"]["primary_reason"]
    for email in by_scenario["non_actionable"]:
        assert email["golden"]["expected_decision"] == "ignore"
        assert email["golden"]["po_numbers"] == []
    seeded = {po["po_number"] for po in corpus["po_seed"]}
    for email in unique:
        golden = email["golden"]
        for po_number in golden["po_numbers"]:
            if email["scenario"] == "unknown_po":
                assert po_number.startswith("45008")
                assert po_number not in seeded
            else:
                assert po_number in seeded, f"{po_number} missing from ERP seed"
        if email["scenario"] == "clean_confirm_thread":
            # The quoted older PO exists in the ERP, but is not the PO being confirmed.
            all_pos = {m for m in email["body"].replace("#", " ").replace(",", " ").replace(".", " ").split() if m.startswith("4500")}
            assert len(golden["po_numbers"]) == 1
            assert any(p != golden["po_numbers"][0] for p in all_pos)
    for po in corpus["po_seed"]:
        skus = [line["sku"] for line in po["lines"]]
        assert len(skus) == len(set(skus))
        assert 2 <= len(po["lines"]) <= 4
        assert po["supplier_domain"].endswith(".example")


def test_write_and_load_corpus_roundtrip(corpus, tmp_path):
    write_corpus(corpus, tmp_path / "corpus")
    loaded = load_corpus(tmp_path / "corpus")
    assert loaded["emails"] == corpus["emails"]
    assert loaded["po_seed"] == corpus["po_seed"]
    assert loaded["meta"] == corpus["meta"]
    assert (tmp_path / "corpus" / "golden.json").exists()
    golden = json.loads((tmp_path / "corpus" / "golden.json").read_text())
    assert len(golden) == 78


def test_price_variance_and_qty_short_differ_from_po(corpus):
    emails = {e["email_id"]: e for e in corpus["emails"] if e["delivery_role"] == "unique"}
    for email in emails.values():
        if email["scenario"] == "price_variance":
            po = po_for(corpus, email["golden"]["po_numbers"][0])
            po_prices = {line["sku"]: line["unit_price"] for line in po["lines"]}
            assert any(abs(line["unit_price"] - po_prices[line["sku"]]) / po_prices[line["sku"]] > 0.005
                       for line in email["golden"]["lines"])
        if email["scenario"] == "qty_short":
            po = po_for(corpus, email["golden"]["po_numbers"][0])
            po_qty = {line["sku"]: line["qty"] for line in po["lines"]}
            assert any(line["qty"] < po_qty[line["sku"]] for line in email["golden"]["lines"])
        if email["scenario"] == "date_slip":
            po = po_for(corpus, email["golden"]["po_numbers"][0])
            po_dates = {line["sku"]: line["required_date"] for line in po["lines"]}
            assert any(line["promised_date"] > po_dates[line["sku"]] for line in email["golden"]["lines"])
