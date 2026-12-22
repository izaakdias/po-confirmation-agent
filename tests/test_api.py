from __future__ import annotations

import time

import httpx

from conftest import pick, pos_for

from poagent.harness import Stack, http_json
from poagent.integrations import canonical_json
from poagent.webhooks import EVENT_ID_HEADER, SIGNATURE_HEADER, TIMESTAMP_HEADER, sign_webhook


def test_health_and_email_validation(corpus, tmp_path):
    with Stack(tmp_path / "s", []) as st:
        health = http_json("GET", f"{st.agent_url}/health")
        assert health.status_code == 200 and health.json()["status"] == "ok"
        assert health.json()["extractor"] == "v1_grounded"
        missing_from = http_json("POST", f"{st.agent_url}/emails", body={"subject": "hi", "body": "text"})
        assert missing_from.status_code == 400
        missing_subject = http_json("POST", f"{st.agent_url}/emails", body={"from": "a@b.example", "body": "text"})
        assert missing_subject.status_code == 400
        empty_body = http_json("POST", f"{st.agent_url}/emails", body={"from": "a@b.example", "subject": "hi"})
        assert empty_body.status_code == 400


def test_runs_outbox_audit_metrics_endpoints(corpus, tmp_path):
    email = pick(corpus, "clean_confirm", 0)
    po_number = email["golden"]["po_numbers"][0]
    with Stack(tmp_path / "s", pos_for(corpus, [po_number])) as st:
        assert http_json("POST", f"{st.agent_url}/emails", body=email).status_code == 200
        runs = http_json("GET", f"{st.agent_url}/runs").json()
        assert runs["count"] == 1
        run_id = runs["runs"][0]["run_id"]
        run = http_json("GET", f"{st.agent_url}/runs/{run_id}")
        assert run.status_code == 200 and run.json()["decision"] == "auto_confirm"
        assert http_json("GET", f"{st.agent_url}/runs/run_missing").status_code == 404
        outbox = http_json("GET", f"{st.agent_url}/outbox").json()
        assert outbox["count"] == 1 and outbox["messages"][0]["kind"] == "confirmation_reply"
        audit = http_json("GET", f"{st.agent_url}/audit?email_id={email['email_id']}").json()
        assert audit["count"] >= 5
        metrics = http_json("GET", f"{st.agent_url}/metrics").json()
        assert metrics["emails_unique"] == 1
        assert metrics["runs_by_decision"] == {"auto_confirm": 1}
        assert metrics["runs_by_status"] == {"processed": 1}
        assert metrics["outbox"] == {"confirmation_reply": 1}
        assert metrics["side_effects"] == {"succeeded": 2}
        assert metrics["webhook_events"] == 1


def test_approval_endpoints_and_validation(corpus, tmp_path):
    email = pick(corpus, "price_variance", 0)
    with Stack(tmp_path / "s", pos_for(corpus, email["golden"]["po_numbers"])) as st:
        result = st.post_email(email)
        approval_id = result["approval_id"]
        listed = http_json("GET", f"{st.agent_url}/approvals?status=pending").json()
        assert listed["count"] == 1 and listed["approvals"][0]["approval_id"] == approval_id
        one = http_json("GET", f"{st.agent_url}/approvals/{approval_id}")
        assert one.status_code == 200 and one.json()["status"] == "pending"
        assert http_json("GET", f"{st.agent_url}/approvals/aprv_missing").status_code == 404
        assert http_json("POST", f"{st.agent_url}/approvals/aprv_missing/decision", body={"decision": "approve", "decided_by": "x"}).status_code == 404
        assert http_json("POST", f"{st.agent_url}/approvals/{approval_id}/decision", body={"decision": "maybe", "decided_by": "x"}).status_code == 422
        assert http_json("POST", f"{st.agent_url}/approvals/{approval_id}/decision", body={"decision": "approve", "decided_by": "  "}).status_code == 422
        assert len(st.confirmations(email["golden"]["po_numbers"][0])) == 0
        ok = st.decide(approval_id, "approve", "ops.manager", "ok")
        assert ok.status_code == 200
        assert ok.json()["approval"]["status"] == "approved"
        assert http_json("GET", f"{st.agent_url}/approvals?status=pending").json()["count"] == 0
        assert http_json("GET", f"{st.agent_url}/approvals?status=approved").json()["count"] == 1
        assert st.decide(approval_id, "reject", "ops.manager").status_code == 409


def test_retries_endpoint(corpus, tmp_path):
    email = pick(corpus, "clean_confirm", 2)
    po_number = email["golden"]["po_numbers"][0]
    with Stack(tmp_path / "s", pos_for(corpus, [po_number])) as st:
        st.arm_fault("erp", "503", 10)
        result = st.post_email(email)
        assert result["status"] == "failed_retryable"
        st.clear_faults("erp")
        retried = st.retry_failed()
        assert retried["retried"] == 1 and retried["succeeded"] == 1
        assert len(st.confirmations(po_number)) == 1
        assert st.retry_failed()["retried"] == 0


def test_env_configured_factories_wire_the_three_services(corpus, tmp_path, monkeypatch):
    """Exercise the same env-driven entrypoints that docker-compose uses, without Docker."""
    from poagent.api import agent_app_factory
    from poagent.mock_systems import erp_app_factory, tms_app_factory
    from poagent.server import BackgroundServer

    monkeypatch.setenv("ERP_DB", str(tmp_path / "erp.db"))
    monkeypatch.setenv("ERP_SEED_DEMO", "1")
    monkeypatch.setenv("ERP_SEED", "20261222")
    monkeypatch.setenv("TMS_DB", str(tmp_path / "tms.db"))
    monkeypatch.setenv("POAGENT_STATE_DIR", str(tmp_path / "agent"))
    monkeypatch.setenv("POAGENT_BACKOFF_BASE", "0.01")
    monkeypatch.setenv("WEBHOOK_SECRET", "factory-secret")
    monkeypatch.setenv("WEBHOOK_URL", "http://127.0.0.1:1/placeholder")

    tms = BackgroundServer(tms_app_factory()).start()
    erp_app = erp_app_factory()
    erp = BackgroundServer(erp_app)  # bound so its URL is known before startup
    monkeypatch.setenv("ERP_URL", erp.url)
    monkeypatch.setenv("TMS_URL", tms.url)
    agent = BackgroundServer(agent_app_factory()).start()
    erp_app.state.webhook["url"] = f"{agent.url}/webhooks/erp"
    erp.start()
    try:
        email = pick(corpus, "clean_confirm", 0)
        po_number = email["golden"]["po_numbers"][0]
        assert http_json("GET", f"{agent.url}/health").json()["extractor"] == "v1_grounded"
        state = http_json("GET", f"{erp.url}/_admin/state").json()
        assert state["purchase_orders"] == 75
        result = http_json("POST", f"{agent.url}/emails", body=email).json()
        assert result["decision"] == "auto_confirm" and result["status"] == "processed"
        assert http_json("GET", f"{erp.url}/_admin/state").json()["confirmations"] == 1
        assert http_json("GET", f"{tms.url}/shipments?po_number={po_number}").json()["count"] == 1
        metrics = http_json("GET", f"{agent.url}/metrics").json()
        assert metrics["webhook_events"] == 1 and metrics["erp_sync_pos"] == 1
        assert metrics["outbox"] == {"confirmation_reply": 1}
    finally:
        for server in (agent, erp, tms):
            server.stop()


def test_webhook_endpoint_signature_replay_and_unknown_type(corpus, tmp_path):
    secret = "unit-test-secret"
    with Stack(tmp_path / "s", [], webhook_secret=secret) as st:
        url = f"{st.agent_url}/webhooks/erp"
        event = {"event_id": "evt_unit_001", "type": "po.confirmation_recorded", "po_number": "4500188888", "version": 2, "lines": []}
        body = canonical_json(event).encode()

        def post(raw: bytes, headers: dict[str, str]) -> httpx.Response:
            return httpx.post(url, content=raw, headers={"Content-Type": "application/json", **headers}, timeout=5.0, trust_env=False)

        ts = str(int(time.time()))
        bad = post(body, {TIMESTAMP_HEADER: ts, SIGNATURE_HEADER: "sha256=" + "1" * 64})
        assert bad.status_code == 401 and bad.json()["reason"] == "signature mismatch"
        assert post(body, {}).status_code == 401
        stale = str(int(time.time()) - 5000)
        stale_resp = post(body, {TIMESTAMP_HEADER: stale, SIGNATURE_HEADER: sign_webhook(secret, stale, body)})
        assert stale_resp.status_code == 401 and stale_resp.json()["reason"] == "timestamp outside tolerance"
        assert st.agent.store.list_webhooks() == []

        headers = {TIMESTAMP_HEADER: ts, SIGNATURE_HEADER: sign_webhook(secret, ts, body), EVENT_ID_HEADER: "evt_unit_001"}
        ok = post(body, headers)
        assert ok.status_code == 200 and ok.json()["status"] == "processed"
        dup = post(body, headers)
        assert dup.status_code == 200 and dup.json()["status"] == "duplicate"
        assert st.agent.store.get_erp_sync("4500188888")["confirmations"] == 1
        assert len(st.agent.store.list_webhooks()) == 1

        unknown = {"event_id": "evt_unit_002", "type": "po.updated", "po_number": "4500188888"}
        raw = canonical_json(unknown).encode()
        ts2 = str(int(time.time()))
        resp = post(raw, {TIMESTAMP_HEADER: ts2, SIGNATURE_HEADER: sign_webhook(secret, ts2, raw)})
        assert resp.status_code == 200 and resp.json()["status"] == "ignored"
        # The X-Webhook-Id header is used when the payload has no event_id.
        no_id = {"type": "po.confirmation_recorded", "po_number": "4500188889", "version": 2}
        raw2 = canonical_json(no_id).encode()
        resp2 = post(raw2, {TIMESTAMP_HEADER: ts2, SIGNATURE_HEADER: sign_webhook(secret, ts2, raw2), EVENT_ID_HEADER: "evt_unit_003"})
        assert resp2.status_code == 200 and resp2.json()["status"] == "processed"
        assert st.agent.store.get_erp_sync("4500188889")["confirmations"] == 1
        invalid = post(b"not json", {TIMESTAMP_HEADER: ts2, SIGNATURE_HEADER: sign_webhook(secret, ts2, b"not json")})
        assert invalid.status_code == 400
        actions = [a["action"] for a in st.agent.store.list_audit(limit=2000)]
        assert actions.count("webhook_rejected") == 4
