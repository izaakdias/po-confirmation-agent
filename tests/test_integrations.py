from __future__ import annotations

import pytest

from conftest import pick, pos_for

from poagent.harness import Stack, http_json
from poagent.integrations import ERPClient, TMSClient, canonical_json, make_idempotency_key
from poagent.store import AgentStore


def _payload(po: dict, email_id: str = "em_test") -> dict:
    lines = [
        {"line_no": line["line_no"], "sku": line["sku"], "qty_confirmed": line["qty"], "unit_price": line["unit_price"], "promised_date": line["required_date"]}
        for line in po["lines"]
    ]
    return {"email_id": email_id, "lines": lines}


def test_idempotency_key_is_stable_and_payload_sensitive():
    a = make_idempotency_key("erp-confirm", "<msg@x>", "4500100001", canonical_json([{"line_no": 1, "qty": 5}]))
    b = make_idempotency_key("erp-confirm", "<msg@x>", "4500100001", canonical_json([{"qty": 5, "line_no": 1}]))
    c = make_idempotency_key("erp-confirm", "<msg@x>", "4500100001", canonical_json([{"line_no": 1, "qty": 6}]))
    assert a == b and a != c
    assert len(a) == 40


def test_erp_ack_contract_over_http(corpus, tmp_path):
    email = pick(corpus, "clean_confirm", 0)
    po_number = email["golden"]["po_numbers"][0]
    po = next(p for p in corpus["po_seed"] if p["po_number"] == po_number)
    with Stack(tmp_path / "s", pos_for(corpus, [po_number])) as st:
        url = f"{st.erp_url}/purchase-orders/{po_number}/confirmations"
        body = _payload(po)
        missing = http_json("POST", url, body=body)
        assert missing.status_code == 400

        unknown = http_json("POST", f"{st.erp_url}/purchase-orders/4500199999/confirmations", body=body, headers={"Idempotency-Key": "k0"})
        assert unknown.status_code == 404

        bad_sku = _payload(po)
        bad_sku["lines"][0]["sku"] = "ZZ-0000"
        assert http_json("POST", url, body=bad_sku, headers={"Idempotency-Key": "k1"}).status_code == 422

        bad_qty = _payload(po)
        bad_qty["lines"][0]["qty_confirmed"] = 0
        assert http_json("POST", url, body=bad_qty, headers={"Idempotency-Key": "k2"}).status_code == 422

        empty = {"email_id": "x", "lines": []}
        assert http_json("POST", url, body=empty, headers={"Idempotency-Key": "k3"}).status_code == 422

        first = http_json("POST", url, body=body, headers={"Idempotency-Key": "fixed-1"})
        assert first.status_code == 201
        data = first.json()
        assert data["status"] == "confirmed" and data["version"] == 2
        replay = http_json("POST", url, body=body, headers={"Idempotency-Key": "fixed-1"})
        assert replay.status_code == 201
        assert replay.headers.get("Idempotent-Replayed") == "true"
        assert replay.json()["confirmation_id"] == data["confirmation_id"]
        changed = _payload(po)
        changed["lines"][0]["qty_confirmed"] = po["lines"][0]["qty"] - 1
        conflict = http_json("POST", url, body=changed, headers={"Idempotency-Key": "fixed-1"})
        assert conflict.status_code == 409
        assert len(st.confirmations(po_number)) == 1
        fetched = st.get_po(po_number)
        assert fetched["status"] in ("confirmed", "partially_confirmed") and fetched["version"] == 2


def test_partial_confirmation_marks_po_partially_confirmed(corpus, tmp_path):
    email = pick(corpus, "clean_confirm", 0)
    po_number = email["golden"]["po_numbers"][0]
    po = next(p for p in corpus["po_seed"] if p["po_number"] == po_number)
    with Stack(tmp_path / "s", pos_for(corpus, [po_number])) as st:
        body = _payload(po)
        body["lines"][0]["qty_confirmed"] = po["lines"][0]["qty"] - 1
        res = http_json("POST", f"{st.erp_url}/purchase-orders/{po_number}/confirmations", body=body, headers={"Idempotency-Key": "partial-1"})
        assert res.status_code == 201
        assert res.json()["status"] == "partially_confirmed"
        assert st.get_po(po_number)["status"] == "partially_confirmed"


def test_client_retries_commit_then_503_with_same_key(corpus, tmp_path):
    email = pick(corpus, "clean_confirm", 1)
    po_number = email["golden"]["po_numbers"][0]
    po = next(p for p in corpus["po_seed"] if p["po_number"] == po_number)
    with Stack(tmp_path / "s", pos_for(corpus, [po_number])) as st:
        store = AgentStore(tmp_path / "s" / "direct.db")
        client = ERPClient(st.erp_url, store, max_attempts=2, backoff_base=0.001, max_backoff=0.005, sleep=lambda s: None)
        try:
            st.arm_fault("erp", "commit_then_503", 1)
            key = make_idempotency_key("erp-confirm", "msg-1", po_number, canonical_json(_payload(po)["lines"]))
            result = client.create_confirmation(po_number, _payload(po), idempotency_key=key, email_id="em_test", run_id="run_test")
            assert result.ok is True and result.replayed is True and result.attempts == 2
            row = store.get_side_effect(key)
            assert row["status"] == "succeeded" and row["attempts"] == 2
            assert len(st.confirmations(po_number)) == 1
            assert store.get_side_effect(key)["response_json"]
        finally:
            client.close()
            store.close()


def test_client_dead_letters_then_skips_succeeded_side_effect(corpus, tmp_path):
    email = pick(corpus, "clean_confirm", 1)
    po_number = email["golden"]["po_numbers"][0]
    po = next(p for p in corpus["po_seed"] if p["po_number"] == po_number)
    with Stack(tmp_path / "s", pos_for(corpus, [po_number])) as st:
        store = AgentStore(tmp_path / "s" / "direct.db")
        client = ERPClient(st.erp_url, store, max_attempts=2, backoff_base=0.001, max_backoff=0.005, sleep=lambda s: None)
        try:
            st.arm_fault("erp", "503", 5)
            key = make_idempotency_key("erp-confirm", "msg-2", po_number, canonical_json(_payload(po)["lines"]))
            first = client.create_confirmation(po_number, _payload(po), idempotency_key=key, email_id="em_test", run_id="run_test")
            assert first.ok is False and first.status == "dead_letter" and first.attempts == 2
            assert store.get_side_effect(key)["status"] == "dead_letter"
            assert len(st.confirmations(po_number)) == 0

            st.clear_faults("erp")
            second = client.create_confirmation(po_number, _payload(po), idempotency_key=key, email_id="em_test", run_id="run_test")
            assert second.ok is True and second.attempts == 3  # 2 earlier attempts + 1 success
            assert store.get_side_effect(key)["attempts"] == 3
            assert len(st.confirmations(po_number)) == 1

            third = client.create_confirmation(po_number, _payload(po), idempotency_key=key, email_id="em_test", run_id="run_test")
            assert third.ok is True and third.skipped is True and third.attempts == 0
            assert len(st.confirmations(po_number)) == 1
        finally:
            client.close()
            store.close()


def test_client_does_not_retry_client_errors(corpus, tmp_path):
    email = pick(corpus, "clean_confirm", 1)
    po_number = email["golden"]["po_numbers"][0]
    po = next(p for p in corpus["po_seed"] if p["po_number"] == po_number)
    with Stack(tmp_path / "s", pos_for(corpus, [po_number])) as st:
        store = AgentStore(tmp_path / "s" / "direct.db")
        client = ERPClient(st.erp_url, store, max_attempts=3, backoff_base=0.001, max_backoff=0.005, sleep=lambda s: None)
        try:
            payload = _payload(po)
            payload["lines"][0]["sku"] = "ZZ-0000"
            result = client.create_confirmation(po_number, payload, idempotency_key="bad-key", email_id="em_test", run_id="run_test")
            assert result.ok is False and result.status == "failed" and result.attempts == 1 and result.status_code == 422
            assert store.get_side_effect("bad-key")["status"] == "failed"
            assert len(st.confirmations(po_number)) == 0
        finally:
            client.close()
            store.close()


def test_tms_shipment_idempotency(corpus, tmp_path):
    with Stack(tmp_path / "s", []) as st:
        body = {"po_number": "4500100001", "supplier_name": "Kestrel", "email_id": "em_1",
                "lines": [{"sku": "KX-1001", "qty": 10, "promised_date": "2027-02-01"}]}
        first = http_json("POST", f"{st.tms_url}/shipments", body=body, headers={"Idempotency-Key": "ship-1"})
        assert first.status_code == 201
        replay = http_json("POST", f"{st.tms_url}/shipments", body=body, headers={"Idempotency-Key": "ship-1"})
        assert replay.status_code == 201
        assert replay.json()["shipment_id"] == first.json()["shipment_id"]
        assert replay.headers.get("Idempotent-Replayed") == "true"
        conflict = http_json("POST", f"{st.tms_url}/shipments", body={**body, "po_number": "4500100002"}, headers={"Idempotency-Key": "ship-1"})
        assert conflict.status_code == 409
        assert len(st.shipments()) == 1
        assert st.tms_app.state.db_path == st.tms_db


@pytest.mark.parametrize("mode,count,expected_ok,expected_attempts", [
    ("503", 1, True, 2),
    ("500", 2, True, 3),
    ("503", 3, False, 3),
])
def test_retry_budget(corpus, tmp_path, mode, count, expected_ok, expected_attempts):
    email = pick(corpus, "clean_confirm", 1)
    po_number = email["golden"]["po_numbers"][0]
    po = next(p for p in corpus["po_seed"] if p["po_number"] == po_number)
    with Stack(tmp_path / f"s_{mode}_{count}", pos_for(corpus, [po_number])) as st:
        store = AgentStore(tmp_path / f"s_{mode}_{count}" / "direct.db")
        client = ERPClient(st.erp_url, store, max_attempts=3, backoff_base=0.001, max_backoff=0.002, sleep=lambda s: None)
        try:
            st.arm_fault("erp", mode, count)
            result = client.create_confirmation(po_number, _payload(po), idempotency_key="k", email_id="em", run_id="run")
            assert result.ok is expected_ok
            assert result.attempts == expected_attempts
        finally:
            client.close()
            store.close()
