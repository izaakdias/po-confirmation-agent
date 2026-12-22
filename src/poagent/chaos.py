"""Resilience / end-to-end scenarios run against real local HTTP mocks (ERP, TMS, agent API)."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Optional

import httpx

from .harness import Stack, http_json
from .integrations import canonical_json
from .webhooks import EVENT_ID_HEADER, SIGNATURE_HEADER, TIMESTAMP_HEADER, sign_webhook


class Checks:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def add(self, name: str, expected: Any, actual: Any) -> None:
        passed = expected == actual
        self.items.append({"name": name, "expected": expected, "actual": actual, "passed": bool(passed)})

    def ok(self, name: str, condition: bool, detail: Any = True) -> None:
        self.items.append({"name": name, "expected": True, "actual": bool(condition), "passed": bool(condition)})


class _Scenario:
    def __init__(self, name: str, title: str, root: Path) -> None:
        self.name = name
        self.title = title
        self.root = root / name
        self.checks = Checks()

    def result(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "title": self.title,
            "checks": self.checks.items,
            "passed": all(item["passed"] for item in self.checks.items),
        }


def _pos_for(corpus: dict[str, Any], po_numbers: list[str]) -> list[dict[str, Any]]:
    wanted = set(po_numbers)
    return [po for po in corpus["po_seed"] if po["po_number"] in wanted]


def _pick(corpus: dict[str, Any], scenario: str, index: int) -> dict[str, Any]:
    matches = [e for e in corpus["emails"] if e["scenario"] == scenario and e["delivery_role"] == "unique"]
    return matches[index]


def _side_effect(stack: Stack, target: str) -> Optional[dict[str, Any]]:
    for row in stack.agent.store.list_side_effects():
        if row["target"] == target:
            return row
    return None


def _outbox_kinds(stack: Stack, email_id: str) -> list[str]:
    return [m["kind"] for m in stack.agent.store.list_outbox(email_id)]


# ---------------------------------------------------------------------------
# Scenarios
# ---------------------------------------------------------------------------

def _flaky_erp_recovers(root: Path, corpus: dict[str, Any]) -> dict[str, Any]:
    sc = _Scenario("flaky_erp_recovers", "Transient ERP 503s are retried and succeed once", root)
    email = _pick(corpus, "clean_confirm", 0)
    po = email["golden"]["po_numbers"][0]
    with Stack(sc.root, _pos_for(corpus, [po])) as st:
        st.arm_fault("erp", "503", 2)
        result = st.post_email(email)
        se = _side_effect(st, "erp:confirm") or {}
        sync = st.agent.store.get_erp_sync(po) or {}
        sc.checks.add("decision", "auto_confirm", result["decision"])
        sc.checks.add("run status", "processed", result["status"])
        sc.checks.add("ERP confirmations for PO", 1, len(st.confirmations(po)))
        sc.checks.add("ERP side-effect attempts", 3, se.get("attempts"))
        sc.checks.add("ERP side-effect final status", "succeeded", se.get("status"))
        sc.checks.add("TMS shipments for PO", 1, len(st.shipments(po)))
        sc.checks.add("outbox kinds", ["confirmation_reply"], _outbox_kinds(st, email["email_id"]))
        sc.checks.add("webhook events recorded", 1, len(st.agent.store.list_webhooks()))
        sc.checks.add("ERP mirror confirmations", 1, sync.get("confirmations"))
    return sc.result()


def _commit_then_503_replays(root: Path, corpus: dict[str, Any]) -> dict[str, Any]:
    sc = _Scenario("commit_then_503_replays", "A 503 after the ERP committed is retried with the same key and does not duplicate", root)
    email = _pick(corpus, "clean_confirm", 1)
    po = email["golden"]["po_numbers"][0]
    with Stack(sc.root, _pos_for(corpus, [po])) as st:
        st.arm_fault("erp", "commit_then_503", 1)
        result = st.post_email(email)
        se = _side_effect(st, "erp:confirm") or {}
        events = [ev for ev in st.erp_events() if po in ev["payload_json"]]
        sc.checks.add("decision", "auto_confirm", result["decision"])
        sc.checks.add("run status", "processed", result["status"])
        sc.checks.add("ERP confirmations for PO", 1, len(st.confirmations(po)))
        sc.checks.add("ERP side-effect attempts", 2, se.get("attempts"))
        sc.checks.add("ERP side-effect final status", "succeeded", se.get("status"))
        sc.checks.add("ERP emitted one event", 1, len(events))
        sc.checks.add("TMS shipments for PO", 1, len(st.shipments(po)))
        sc.checks.add("outbox kinds", ["confirmation_reply"], _outbox_kinds(st, email["email_id"]))
        sc.checks.add("agent webhook events", 1, len(st.agent.store.list_webhooks()))
    return sc.result()


def _dead_letter_then_retry(root: Path, corpus: dict[str, Any]) -> dict[str, Any]:
    sc = _Scenario("dead_letter_then_retry", "An ERP outage dead-letters the write; replay after recovery confirms exactly once", root)
    email = _pick(corpus, "clean_confirm", 2)
    po = email["golden"]["po_numbers"][0]
    with Stack(sc.root, _pos_for(corpus, [po])) as st:
        st.arm_fault("erp", "503", 10)
        result = st.post_email(email)
        se = _side_effect(st, "erp:confirm") or {}
        run = st.agent.store.get_run(result["run_id"]) or {}
        sc.checks.add("decision", "auto_confirm", result["decision"])
        sc.checks.add("run status while ERP is down", "failed_retryable", result["status"])
        sc.checks.add("ERP confirmations while down", 0, len(st.confirmations(po)))
        sc.checks.add("TMS shipments while down", 0, len(st.shipments(po)))
        sc.checks.add("supplier replies while down", 0, len(_outbox_kinds(st, email["email_id"])))
        sc.checks.add("ERP side-effect status", "dead_letter", se.get("status"))
        sc.checks.add("ERP side-effect attempts", 3, se.get("attempts"))
        sc.checks.add("no approval created", 0, len(st.pending_approvals()))
        sc.checks.ok("run details carry lines for replay", bool((run.get("details") or {}).get("execution", {}).get("requested_lines")))

        st.clear_faults("erp")
        retried = st.retry_failed()
        se2 = _side_effect(st, "erp:confirm") or {}
        run2 = st.agent.store.get_run(result["run_id"]) or {}
        sync = st.agent.store.get_erp_sync(po) or {}
        sc.checks.add("retry count", 1, retried["retried"])
        sc.checks.add("retry succeeded", 1, retried["succeeded"])
        sc.checks.add("run status after retry", "processed", run2.get("status"))
        sc.checks.add("ERP confirmations after retry", 1, len(st.confirmations(po)))
        sc.checks.add("TMS shipments after retry", 1, len(st.shipments(po)))
        sc.checks.add("outbox kinds after retry", ["confirmation_reply"], _outbox_kinds(st, email["email_id"]))
        sc.checks.add("total ERP attempts across retries", 4, se2.get("attempts"))
        sc.checks.add("ERP side-effect status after retry", "succeeded", se2.get("status"))
        sc.checks.add("ERP mirror confirmations", 1, sync.get("confirmations"))
    return sc.result()


def _duplicate_delivery(root: Path, corpus: dict[str, Any]) -> dict[str, Any]:
    sc = _Scenario("duplicate_delivery", "Redelivery by Message-ID is a no-op; ERP idempotency rejects key reuse with a different payload", root)
    email = _pick(corpus, "clean_confirm", 3)
    po = email["golden"]["po_numbers"][0]
    other = _pick(corpus, "clean_confirm", 4)
    po2 = other["golden"]["po_numbers"][0]
    with Stack(sc.root, _pos_for(corpus, [po, po2])) as st:
        first = st.post_email(email)
        again = dict(email)
        again["email_id"] = "em_redelivery"
        second = st.post_email(again)
        sc.checks.add("first delivery decision", "auto_confirm", first["decision"])
        sc.checks.add("second delivery status", "duplicate", second["status"])
        sc.checks.add("second delivery decision", "duplicate", second["decision"])
        sc.checks.add("duplicate points to original email", email["email_id"], second.get("message_duplicate_of"))
        sc.checks.add("ERP confirmations for PO", 1, len(st.confirmations(po)))
        sc.checks.add("TMS shipments for PO", 1, len(st.shipments(po)))
        sc.checks.add("supplier replies", 1, len(_outbox_kinds(st, email["email_id"])))

        # ERP-level idempotency contract, exercised directly over HTTP.
        line1 = st.get_po(po2)["lines"][0]
        body = {"email_id": "manual", "lines": [{"line_no": line1["line_no"], "sku": line1["sku"], "qty_confirmed": 1, "unit_price": line1["unit_price"], "promised_date": line1["required_date"]}]}
        missing_key = http_json("POST", f"{st.erp_url}/purchase-orders/{po2}/confirmations", body=body)
        sc.checks.add("ERP rejects a confirmation without Idempotency-Key", 400, missing_key.status_code)
        keyed = http_json("POST", f"{st.erp_url}/purchase-orders/{po2}/confirmations", body=body, headers={"Idempotency-Key": "demo-fixed-key"})
        sc.checks.add("first request with a fixed key", 201, keyed.status_code)
        replay = http_json("POST", f"{st.erp_url}/purchase-orders/{po2}/confirmations", body=body, headers={"Idempotency-Key": "demo-fixed-key"})
        sc.checks.add("replay with same key and payload", 201, replay.status_code)
        sc.checks.add("replay is flagged", "true", replay.headers.get("Idempotent-Replayed"))
        changed = {"email_id": "manual", "lines": [{"line_no": line1["line_no"], "sku": line1["sku"], "qty_confirmed": 2, "unit_price": line1["unit_price"], "promised_date": line1["required_date"]}]}
        conflict = http_json("POST", f"{st.erp_url}/purchase-orders/{po2}/confirmations", body=changed, headers={"Idempotency-Key": "demo-fixed-key"})
        sc.checks.add("key reuse with a different payload", 409, conflict.status_code)
        sc.checks.add("confirmations on the second PO", 1, len(st.confirmations(po2)))
    return sc.result()


def _webhooks(root: Path, corpus: dict[str, Any]) -> dict[str, Any]:
    sc = _Scenario("webhooks", "Webhook signatures, timestamp tolerance, replay dedupe and unknown event types", root)
    secret = "webhook-test-secret"
    with Stack(sc.root, [], webhook_secret=secret) as st:
        url = f"{st.agent_url}/webhooks/erp"
        now = int(time.time())
        event = {"event_id": "evt_sig_001", "type": "po.confirmation_recorded", "po_number": "4500199999",
                 "confirmation_id": "conf_x", "version": 2, "status": "confirmed", "lines": []}
        body = canonical_json(event).encode("utf-8")

        def post(raw: bytes, headers: dict[str, str]) -> httpx.Response:
            return httpx.post(url, content=raw, headers={"Content-Type": "application/json", **headers}, timeout=5.0, trust_env=False)

        tampered = post(body, {TIMESTAMP_HEADER: str(now), SIGNATURE_HEADER: "sha256=" + "0" * 64, EVENT_ID_HEADER: "evt_sig_001"})
        sc.checks.add("tampered signature rejected", 401, tampered.status_code)
        sc.checks.add("rejected webhook not stored", 0, len(st.agent.store.list_webhooks()))

        stale_ts = str(now - 1000)
        stale = post(body, {TIMESTAMP_HEADER: stale_ts, SIGNATURE_HEADER: sign_webhook(secret, stale_ts, body), EVENT_ID_HEADER: "evt_sig_001"})
        sc.checks.add("stale timestamp rejected", 401, stale.status_code)
        sc.checks.add("stale rejection reason", "timestamp outside tolerance", stale.json().get("reason"))

        missing = post(body, {EVENT_ID_HEADER: "evt_sig_001"})
        sc.checks.add("missing signature rejected", 401, missing.status_code)

        valid_headers = {TIMESTAMP_HEADER: str(now), SIGNATURE_HEADER: sign_webhook(secret, str(now), body), EVENT_ID_HEADER: "evt_sig_001"}
        valid = post(body, valid_headers)
        sc.checks.add("valid webhook accepted", 200, valid.status_code)
        sc.checks.add("valid webhook status", "processed", valid.json().get("status"))
        sync = st.agent.store.get_erp_sync("4500199999") or {}
        sc.checks.add("ERP mirror confirmations", 1, sync.get("confirmations"))

        # Same timestamp/signature replayed (e.g. an at-least-once redelivery).
        replay = post(body, valid_headers)
        sc.checks.add("replayed webhook accepted as duplicate", 200, replay.status_code)
        sc.checks.add("replayed webhook status", "duplicate", replay.json().get("status"))
        sync2 = st.agent.store.get_erp_sync("4500199999") or {}
        sc.checks.add("replay does not double count", 1, sync2.get("confirmations"))
        sc.checks.add("webhook stored once", 1, len(st.agent.store.list_webhooks()))

        unknown = {"event_id": "evt_unknown_001", "type": "po.some_future_event", "po_number": "4500199999"}
        unknown_body = canonical_json(unknown).encode("utf-8")
        ts2 = str(int(time.time()))
        resp = post(unknown_body, {TIMESTAMP_HEADER: ts2, SIGNATURE_HEADER: sign_webhook(secret, ts2, unknown_body), EVENT_ID_HEADER: "evt_unknown_001"})
        sc.checks.add("unknown event accepted", 200, resp.status_code)
        sc.checks.add("unknown event status", "ignored", resp.json().get("status"))
        statuses = {w["event_id"]: w["status"] for w in st.agent.store.list_webhooks()}
        sc.checks.add("unknown event recorded as ignored", "ignored", statuses.get("evt_unknown_001"))
        rejected = [a for a in st.agent.store.list_audit(limit=2000) if a["action"] == "webhook_rejected"]
        sc.checks.add("rejected attempts audited", 3, len(rejected))
    return sc.result()


def _approval_flow(root: Path, corpus: dict[str, Any]) -> dict[str, Any]:
    sc = _Scenario("approval_flow", "Variance goes to the approval queue; approve executes once, reject writes nothing", root)
    price_email = _pick(corpus, "price_variance", 0)
    price_po = price_email["golden"]["po_numbers"][0]
    qty_email = _pick(corpus, "qty_short", 0)
    qty_po = qty_email["golden"]["po_numbers"][0]
    with Stack(sc.root, _pos_for(corpus, [price_po, qty_po])) as st:
        result = st.post_email(price_email)
        sc.checks.add("decision", "needs_approval", result["decision"])
        sc.checks.add("primary reason", "price_variance", result["primary_reason"])
        approval_id = result.get("approval_id")
        sc.checks.ok("approval id returned", bool(approval_id))
        pending = st.pending_approvals()
        sc.checks.add("pending approvals", 1, len(pending))
        proposal = pending[0]["proposed_action"] if pending else {}
        sc.checks.add("proposed action type", "confirm_with_variances", proposal.get("type"))
        sc.checks.ok("proposal carries the supplier's lines", bool(proposal.get("lines")))
        sc.checks.add("ERP untouched before approval", 0, len(st.confirmations(price_po)))
        sc.checks.add("TMS untouched before approval", 0, len(st.shipments(price_po)))
        sc.checks.add("holding reply queued", ["holding_reply"], _outbox_kinds(st, price_email["email_id"]))

        decided = st.decide(approval_id, "approve", "ops.manager", "accept the documented increase")
        sc.checks.add("approve HTTP status", 200, decided.status_code)
        payload = decided.json()
        sc.checks.add("approve ok", True, payload.get("ok"))
        sc.checks.add("approval status", "approved", (payload.get("approval") or {}).get("status"))
        sc.checks.add("decided_by recorded", "ops.manager", (payload.get("approval") or {}).get("decided_by"))
        confirmations = st.confirmations(price_po)
        sc.checks.add("ERP confirmation after approval", 1, len(confirmations))
        sc.checks.add("TMS shipment after approval", 1, len(st.shipments(price_po)))
        sc.checks.add("outbox kinds after approve", ["holding_reply", "confirmation_reply"], _outbox_kinds(st, price_email["email_id"]))
        po_after = st.get_po(price_po) or {}
        po_prices = {line["line_no"]: line["unit_price"] for line in po_after.get("lines", [])}
        recorded = (confirmations[0]["lines"] if confirmations else [])
        sc.checks.ok("confirmations use the approved supplier prices",
                     any(abs(line["unit_price"] - po_prices.get(line["line_no"], 0)) > 0.001 for line in recorded))
        audit = st.agent.store.list_audit(price_email["email_id"])
        sc.checks.ok("audit records the human decision", any(a["actor"] == "human:ops.manager" and a["action"] == "approval_decided" for a in audit))
        sc.checks.ok("audit records who wrote to the ERP", any(a["actor"] == "human:ops.manager" and a["action"] == "erp_confirmation_recorded" for a in audit))

        again = st.decide(approval_id, "approve", "ops.manager", "double click")
        sc.checks.add("second decision rejected with 409", 409, again.status_code)
        sc.checks.add("no duplicate confirmation after double click", 1, len(st.confirmations(price_po)))
        sc.checks.add("no duplicate shipment after double click", 1, len(st.shipments(price_po)))
        sc.checks.add("no duplicate reply after double click", 2, len(_outbox_kinds(st, price_email["email_id"])))

        # Reject path on a quantity shortfall.
        result2 = st.post_email(qty_email)
        sc.checks.add("shortfall decision", "needs_approval", result2["decision"])
        sc.checks.add("shortfall primary reason", "qty_variance", result2["primary_reason"])
        rejected = st.decide(result2["approval_id"], "reject", "ops.manager", "shortfall too large")
        sc.checks.add("reject HTTP status", 200, rejected.status_code)
        sc.checks.add("reject status", "rejected", rejected.json().get("status"))
        sc.checks.add("rejected shortfall: no ERP write", 0, len(st.confirmations(qty_po)))
        sc.checks.add("rejected shortfall: no TMS write", 0, len(st.shipments(qty_po)))
        sc.checks.add("rejected shortfall outbox", ["holding_reply", "rejection_reply"], _outbox_kinds(st, qty_email["email_id"]))
        sc.checks.ok("audit records the rejection", any(a["action"] == "approval_decided" and a["detail"].get("decision") == "rejected" for a in st.agent.store.list_audit(qty_email["email_id"])))
        third = st.decide(result2["approval_id"], "approve", "ops.manager")
        sc.checks.add("cannot flip a rejected approval", 409, third.status_code)
    return sc.result()


def _guardrails(root: Path, corpus: dict[str, Any]) -> dict[str, Any]:
    sc = _Scenario("guardrails", "Blocked cases never write to ERP or TMS", root)
    multi = _pick(corpus, "multi_po", 0)
    mismatch = _pick(corpus, "supplier_mismatch", 0)
    unknown = _pick(corpus, "unknown_po", 0)
    noise = _pick(corpus, "non_actionable", 0)
    question = _pick(corpus, "supplier_question", 0)
    change = _pick(corpus, "supplier_changes", 1)
    seeded: list[str] = []
    for email in (multi, mismatch, question, change):
        seeded.extend(email["golden"]["po_numbers"])
    with Stack(sc.root, _pos_for(corpus, seeded)) as st:
        expectations = [
            (multi, "needs_approval", "multiple_pos"),
            (mismatch, "needs_approval", "supplier_mismatch"),
            (unknown, "needs_approval", "unknown_po"),
            (noise, "ignore", None),
            (question, "needs_approval", "supplier_question"),
            (change, "needs_approval", "supplier_change_request"),
        ]
        for email, decision, reason in expectations:
            result = st.post_email(email)
            sc.checks.add(f"{email['scenario']}: decision", decision, result["decision"])
            sc.checks.add(f"{email['scenario']}: primary reason", reason, result["primary_reason"])
            sc.checks.add(f"{email['scenario']}: status", "processed", result["status"])
        state = st.erp_state()
        sc.checks.add("ERP confirmations total", 0, state["confirmations"])
        sc.checks.add("TMS shipments total", 0, len(st.shipments()))
        sc.checks.add("outbox messages total", 0, len(st.agent.store.list_outbox()))
        sc.checks.add("pending approvals", 5, len(st.pending_approvals()))
        sc.checks.add("runs executed", 6, len(st.agent.store.list_runs()))
        sc.checks.ok("no side effects attempted", len(st.agent.store.list_side_effects()) == 0)
    return sc.result()


def _tms_outage(root: Path, corpus: dict[str, Any]) -> dict[str, Any]:
    sc = _Scenario("tms_outage_after_erp_commit", "TMS outage after the ERP write is retried without re-confirming the PO", root)
    email = _pick(corpus, "clean_confirm", 4)
    po = email["golden"]["po_numbers"][0]
    with Stack(sc.root, _pos_for(corpus, [po])) as st:
        st.arm_fault("tms", "503", 10)
        result = st.post_email(email)
        erp_se = _side_effect(st, "erp:confirm") or {}
        tms_se = _side_effect(st, "tms:shipment") or {}
        sc.checks.add("decision", "auto_confirm", result["decision"])
        sc.checks.add("run status", "failed_retryable", result["status"])
        sc.checks.add("ERP confirmation committed", 1, len(st.confirmations(po)))
        sc.checks.add("TMS shipments while down", 0, len(st.shipments(po)))
        sc.checks.add("supplier replies while down", 0, len(_outbox_kinds(st, email["email_id"])))
        sc.checks.add("ERP side-effect status", "succeeded", erp_se.get("status"))
        sc.checks.add("TMS side-effect status", "dead_letter", tms_se.get("status"))
        sc.checks.add("TMS side-effect attempts", 3, tms_se.get("attempts"))

        st.clear_faults("tms")
        retried = st.retry_failed()
        run = st.agent.store.get_run(result["run_id"]) or {}
        erp_se2 = _side_effect(st, "erp:confirm") or {}
        tms_se2 = _side_effect(st, "tms:shipment") or {}
        sc.checks.add("retry succeeded", 1, retried["succeeded"])
        sc.checks.add("run status after retry", "processed", run.get("status"))
        sc.checks.add("ERP confirmations after retry", 1, len(st.confirmations(po)))
        sc.checks.add("ERP call skipped on retry (attempts unchanged)", 1, erp_se2.get("attempts"))
        sc.checks.add("TMS shipments after retry", 1, len(st.shipments(po)))
        sc.checks.add("TMS attempts across calls", 4, tms_se2.get("attempts"))
        sc.checks.add("outbox kinds after retry", ["confirmation_reply"], _outbox_kinds(st, email["email_id"]))
    return sc.result()


SCENARIOS = [
    _flaky_erp_recovers,
    _commit_then_503_replays,
    _dead_letter_then_retry,
    _duplicate_delivery,
    _webhooks,
    _approval_flow,
    _guardrails,
    _tms_outage,
]


def run_chaos(corpus: dict[str, Any], root: str | Path, *, sleep: Any = time.sleep) -> dict[str, Any]:
    root_path = Path(root)
    root_path.mkdir(parents=True, exist_ok=True)
    results = [scenario(root_path, corpus) for scenario in SCENARIOS]
    checks_total = sum(len(r["checks"]) for r in results)
    checks_passed = sum(1 for r in results for c in r["checks"] if c["passed"])
    return {
        "scenarios": results,
        "scenarios_total": len(results),
        "scenarios_passed": sum(1 for r in results if r["passed"]),
        "checks_total": checks_total,
        "checks_passed": checks_passed,
        "all_passed": checks_passed == checks_total,
    }
