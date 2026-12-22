from __future__ import annotations

import json

from conftest import pick, pos_for

from poagent.harness import Stack


def _stack(tmp_path, corpus, emails, **kwargs) -> Stack:
    po_numbers: list[str] = []
    for email in emails:
        po_numbers.extend(email["golden"]["po_numbers"])
    return Stack(tmp_path / "stack", pos_for(corpus, po_numbers), **kwargs)


def _outbox_kinds(stack: Stack, email_id: str) -> list[str]:
    return [m["kind"] for m in stack.agent.store.list_outbox(email_id)]


def _audit_actions(stack: Stack, email_id: str) -> list[str]:
    return [a["action"] for a in stack.agent.store.list_audit(email_id)]


def test_clean_email_auto_confirms_with_audit_and_webhook(corpus, tmp_path):
    email = pick(corpus, "clean_confirm", 0)
    po_number = email["golden"]["po_numbers"][0]
    with _stack(tmp_path, corpus, [email]) as st:
        result = st.post_email(email)
        assert result["status"] == "processed"
        assert result["decision"] == "auto_confirm"
        assert result["reasons"] == [] and result["primary_reason"] is None
        assert result["po_number"] == po_number
        assert result["approval_id"] is None
        assert result["confirmation_id"] and result["shipment_id"]

        confirmations = st.confirmations(po_number)
        assert len(confirmations) == 1
        recorded = sorted((l["sku"], l["qty_confirmed"], l["unit_price"]) for l in confirmations[0]["lines"])
        gold = email["golden"]["lines"]
        assert len(recorded) == len(gold)
        assert st.get_po(po_number)["status"] == "confirmed"

        shipments = st.shipments(po_number)
        assert len(shipments) == 1 and shipments[0]["shipment_id"] == result["shipment_id"]
        assert shipments[0]["lines"][0]["promised_date"]

        outbox = st.agent.store.list_outbox(email["email_id"])
        assert [m["kind"] for m in outbox] == ["confirmation_reply"]
        assert po_number in outbox[0]["body"] and result["confirmation_id"] in outbox[0]["body"]
        assert "Total confirmed value:" in outbox[0]["body"]

        actions = _audit_actions(st, email["email_id"])
        for expected in ("email_received", "extracted", "decision", "erp_confirmation_recorded", "tms_shipment_created", "supplier_reply_queued"):
            assert expected in actions

        webhooks = st.agent.store.list_webhooks()
        assert len(webhooks) == 1 and webhooks[0]["event_type"] == "po.confirmation_recorded" and webhooks[0]["status"] == "processed"
        sync = st.agent.store.get_erp_sync(po_number)
        assert sync["confirmations"] == 1 and sync["last_version"] == 2


def test_thread_email_confirms_newest_po_not_quoted_old_po(corpus, tmp_path):
    email = pick(corpus, "clean_confirm_thread", 0)
    po_number = email["golden"]["po_numbers"][0]
    quoted = [int(tok) for tok in email["body"].replace("#", " ").replace(".", " ").split() if tok.startswith("4500") and tok != po_number]
    assert quoted, "thread email should carry an older quoted PO"
    with _stack(tmp_path, corpus, [email]) as st:
        result = st.post_email(email)
        assert result["decision"] == "auto_confirm" and result["po_number"] == po_number
        assert len(st.confirmations(po_number)) == 1
        # The older quoted PO is seeded in the ERP but must remain untouched.
        for old_po in set(quoted):
            assert len(st.confirmations(str(old_po))) == 0


def test_csv_full_html_and_bullet_variants_auto_confirm(corpus, tmp_path):
    emails = [pick(corpus, "clean_confirm_csv", 0), pick(corpus, "clean_confirm_csv", 4),
              pick(corpus, "clean_confirm_full", 0), pick(corpus, "clean_confirm", 2),
              pick(corpus, "clean_confirm", 3), pick(corpus, "clean_confirm", 4)]
    with _stack(tmp_path, corpus, emails) as st:
        for email in emails:
            result = st.post_email(email)
            po_number = email["golden"]["po_numbers"][0]
            assert result["decision"] == "auto_confirm", (email["scenario"], email["email_id"], result)
            assert result["status"] == "processed"
            assert len(st.confirmations(po_number)) == 1
            confirmation_lines = st.confirmations(po_number)[0]["lines"]
            po = st.get_po(po_number)
            if email["golden"]["full_confirmation"]:
                assert sorted(l["qty_confirmed"] for l in confirmation_lines) == sorted(line["qty"] for line in po["lines"])
                assert sorted(l["unit_price"] for l in confirmation_lines) == sorted(line["unit_price"] for line in po["lines"])
            else:
                assert sorted((l["sku"], l["qty_confirmed"], l["unit_price"], l["promised_date"]) for l in confirmation_lines) == sorted(
                    (l["sku"], float(l["qty"]), float(l["unit_price"]), l["promised_date"]) for l in email["golden"]["lines"]
                )


def test_approval_approve_executes_once_with_quoted_prices(corpus, tmp_path):
    email = pick(corpus, "price_variance", 0)
    po_number = email["golden"]["po_numbers"][0]
    with _stack(tmp_path, corpus, [email]) as st:
        result = st.post_email(email)
        assert result["decision"] == "needs_approval"
        assert result["primary_reason"] == "price_variance"
        approval_id = result["approval_id"]
        assert approval_id
        assert len(st.confirmations(po_number)) == 0
        assert len(st.shipments(po_number)) == 0
        assert _outbox_kinds(st, email["email_id"]) == ["holding_reply"]

        approval = st.agent.store.get_approval(approval_id)
        assert approval["status"] == "pending"
        assert approval["proposed_action"]["type"] == "confirm_with_variances"
        assert approval["proposed_action"]["lines"]
        assert "price_variance" in approval["reasons"]

        decision = st.decide(approval_id, "approve", "ops.manager", "accept the documented increase")
        assert decision.status_code == 200
        body = decision.json()
        assert body["ok"] is True and body["status"] == "approved"
        assert body["approval"]["status"] == "approved" and body["approval"]["decided_by"] == "ops.manager"

        confirmations = st.confirmations(po_number)
        assert len(confirmations) == 1
        po = st.get_po(po_number)
        po_prices = {line["line_no"]: line["unit_price"] for line in po["lines"]}
        quoted_prices = {line["sku"]: line["unit_price"] for line in email["golden"]["lines"]}
        assert all(abs(line["unit_price"] - quoted_prices[line["sku"]]) < 1e-9 for line in confirmations[0]["lines"])
        assert any(abs(line["unit_price"] - po_prices[line["line_no"]]) > 0.001 for line in confirmations[0]["lines"])
        assert len(st.shipments(po_number)) == 1
        assert _outbox_kinds(st, email["email_id"]) == ["holding_reply", "confirmation_reply"]
        audit = st.agent.store.list_audit(email["email_id"])
        assert any(a["actor"] == "human:ops.manager" and a["action"] == "approval_decided" for a in audit)
        assert any(a["actor"] == "human:ops.manager" and a["action"] == "erp_confirmation_recorded" for a in audit)

        again = st.decide(approval_id, "approve", "ops.manager", "double click")
        assert again.status_code == 409
        assert len(st.confirmations(po_number)) == 1
        assert len(st.shipments(po_number)) == 1
        assert _outbox_kinds(st, email["email_id"]) == ["holding_reply", "confirmation_reply"]


def test_approval_reject_writes_nothing(corpus, tmp_path):
    email = pick(corpus, "qty_short", 0)
    po_number = email["golden"]["po_numbers"][0]
    with _stack(tmp_path, corpus, [email]) as st:
        result = st.post_email(email)
        assert result["decision"] == "needs_approval" and result["primary_reason"] == "qty_variance"
        decision = st.decide(result["approval_id"], "reject", "ops.manager", "shortfall too large")
        assert decision.status_code == 200
        payload = decision.json()
        assert payload["ok"] is True and payload["status"] == "rejected"
        assert payload["approval"]["status"] == "rejected"
        assert len(st.confirmations(po_number)) == 0
        assert len(st.shipments(po_number)) == 0
        assert _outbox_kinds(st, email["email_id"]) == ["holding_reply", "rejection_reply"]
        assert st.decide(result["approval_id"], "approve", "ops.manager").status_code == 409
        assert len(st.confirmations(po_number)) == 0


def test_manual_review_approval_sends_followup_only(corpus, tmp_path):
    email = pick(corpus, "substitution", 0)
    po_number = email["golden"]["po_numbers"][0]
    with _stack(tmp_path, corpus, [email]) as st:
        result = st.post_email(email)
        assert result["decision"] == "needs_approval" and result["primary_reason"] == "substitution"
        approval = st.agent.store.get_approval(result["approval_id"])
        assert approval["proposed_action"]["type"] == "manual_review"
        decision = st.decide(result["approval_id"], "approve", "ops.manager", "call supplier")
        assert decision.status_code == 200
        payload = decision.json()
        assert payload["execution"]["outcome"] == "reviewed_manually"
        assert len(st.confirmations(po_number)) == 0
        assert len(st.shipments(po_number)) == 0
        assert _outbox_kinds(st, email["email_id"]) == ["holding_reply", "manual_followup"]
        run = st.agent.store.get_run(result["run_id"])
        assert run["details"]["execution"]["outcome"] == "reviewed_manually"


def test_duplicate_delivery_is_a_noop_without_second_run(corpus, tmp_path):
    email = pick(corpus, "clean_confirm", 3)
    po_number = email["golden"]["po_numbers"][0]
    with _stack(tmp_path, corpus, [email]) as st:
        first = st.post_email(email)
        redelivery = dict(email)
        redelivery["email_id"] = "em_redelivery"
        second = st.post_email(redelivery)
        assert first["status"] == "processed" and first["decision"] == "auto_confirm"
        assert second["status"] == "duplicate" and second["decision"] == "duplicate"
        assert second["run_id"] is None
        assert second["message_duplicate_of"] == email["email_id"]
        assert len(st.agent.store.list_runs()) == 1
        assert len(st.confirmations(po_number)) == 1
        assert len(st.shipments(po_number)) == 1
        assert len(st.agent.store.list_outbox()) == 1
        assert any(a["action"] == "duplicate_email" for a in st.agent.store.list_audit("em_redelivery"))


def test_retry_after_erp_outage_confirms_once(corpus, tmp_path):
    email = pick(corpus, "clean_confirm", 2)
    po_number = email["golden"]["po_numbers"][0]
    with _stack(tmp_path, corpus, [email]) as st:
        st.arm_fault("erp", "503", 10)
        result = st.post_email(email)
        assert result["decision"] == "auto_confirm" and result["status"] == "failed_retryable"
        assert len(st.confirmations(po_number)) == 0
        assert len(st.shipments(po_number)) == 0
        assert _outbox_kinds(st, email["email_id"]) == []
        run = st.agent.store.get_run(result["run_id"])
        assert run["details"]["execution"]["failed_target"] == "erp"
        assert run["details"]["execution"]["requested_lines"]

        st.clear_faults("erp")
        retried = st.retry_failed()
        assert retried["retried"] == 1 and retried["succeeded"] == 1
        assert st.agent.store.get_run(result["run_id"])["status"] == "processed"
        assert len(st.confirmations(po_number)) == 1
        assert len(st.shipments(po_number)) == 1
        assert _outbox_kinds(st, email["email_id"]) == ["confirmation_reply"]
        actions = _audit_actions(st, email["email_id"])
        assert "dead_letter" in actions and "retry_succeeded" in actions
        assert st.retry_failed()["retried"] == 0


def test_tms_failure_after_erp_commit_retries_only_tms(corpus, tmp_path):
    email = pick(corpus, "clean_confirm", 4)
    po_number = email["golden"]["po_numbers"][0]
    with _stack(tmp_path, corpus, [email]) as st:
        st.arm_fault("tms", "503", 10)
        result = st.post_email(email)
        assert result["decision"] == "auto_confirm" and result["status"] == "failed_retryable"
        assert len(st.confirmations(po_number)) == 1
        assert len(st.shipments(po_number)) == 0
        assert _outbox_kinds(st, email["email_id"]) == []
        for se in st.agent.store.list_side_effects():
            if se["target"] == "erp:confirm":
                assert se["status"] == "succeeded" and se["attempts"] == 1
            if se["target"] == "tms:shipment":
                assert se["status"] == "dead_letter" and se["attempts"] == 3

        st.clear_faults("tms")
        retried = st.retry_failed()
        assert retried["succeeded"] == 1
        assert st.agent.store.get_run(result["run_id"])["status"] == "processed"
        assert len(st.confirmations(po_number)) == 1  # ERP was not called again
        assert len(st.shipments(po_number)) == 1
        assert _outbox_kinds(st, email["email_id"]) == ["confirmation_reply"]
        for se in st.agent.store.list_side_effects():
            if se["target"] == "erp:confirm":
                assert se["attempts"] == 1
            if se["target"] == "tms:shipment":
                assert se["attempts"] == 4


def test_guardrails_never_write(corpus, tmp_path):
    cases = [
        (pick(corpus, "unknown_po", 0), "needs_approval", "unknown_po"),
        (pick(corpus, "supplier_mismatch", 0), "needs_approval", "supplier_mismatch"),
        (pick(corpus, "multi_po", 0), "needs_approval", "multiple_pos"),
        (pick(corpus, "supplier_question", 0), "needs_approval", "supplier_question"),
        (pick(corpus, "supplier_changes", 0), "needs_approval", "supplier_rejected"),
        (pick(corpus, "supplier_changes", 1), "needs_approval", "supplier_change_request"),
        (pick(corpus, "non_actionable", 0), "ignore", None),
    ]
    with _stack(tmp_path, corpus, [e for e, _, _ in cases]) as st:
        for email, decision, reason in cases:
            result = st.post_email(email)
            assert result["decision"] == decision, (email["email_id"], result)
            assert result["primary_reason"] == reason, (email["email_id"], result)
        state = st.erp_state()
        assert state["confirmations"] == 0
        assert len(st.shipments()) == 0
        assert len(st.agent.store.list_outbox()) == 0
        assert st.agent.store.list_side_effects() == []
        assert len(st.pending_approvals()) == 6
        assert len(st.agent.store.list_runs()) == len(cases)


def test_run_details_capture_extraction_and_policy(corpus, tmp_path):
    email = pick(corpus, "date_slip", 0)
    with _stack(tmp_path, corpus, [email]) as st:
        result = st.post_email(email)
        run = st.agent.store.get_run(result["run_id"])
        details = run["details"]
        assert details["extraction"]["intent"] == "confirm"
        assert details["policy"]["primary_reason"] == "date_slip"
        assert details["extraction"]["evidence"]
        assert json.dumps(details["extraction"]["lines"][0]["evidence"]).find("verified") != -1
