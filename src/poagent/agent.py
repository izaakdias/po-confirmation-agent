"""PO confirmation agent: intake -> extraction -> policy -> idempotent execution / approvals / retries."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Callable, Optional

from .corpus import BUYER_COMPANY, BUYER_NAME
from .email_intake import parse_sender, sender_domain
from .extract import extract
from .integrations import ERPClient, TMSClient, canonical_json, make_idempotency_key
from .models import PurchaseOrder
from .policy import evaluate_policy
from .store import AgentStore, utc_now


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


class POAgent:
    def __init__(self, store: AgentStore, erp: ERPClient, tms: TMSClient, *, extractor: str = "v1_grounded",
                 clock: Callable[[], float] = time.time) -> None:
        if extractor not in ("v0_naive", "v1_grounded"):
            raise ValueError("extractor must be v0_naive or v1_grounded")
        self.store = store
        self.erp = erp
        self.tms = tms
        self.extractor = extractor
        self.clock = clock

    # ------------------------------------------------------------------
    # Intake
    # ------------------------------------------------------------------
    def process_email(self, email: dict[str, Any]) -> dict[str, Any]:
        email_id = str(email.get("email_id") or _new_id("em"))
        message_id = str(email.get("message_id") or f"<{email_id}@mail.local>")
        scenario = str(email.get("scenario", ""))
        # The grounded agent dedupes redeliveries by RFC Message-ID; the naive baseline has no dedupe.
        dedupe_key = message_id if self.extractor == "v1_grounded" else f"{message_id}#{email_id}"
        is_new = self.store.insert_email(
            message_id=dedupe_key,
            email_id=email_id,
            sender=str(email.get("from", "")),
            subject=str(email.get("subject", "")),
            received_at=str(email.get("date", "")),
            raw=email,
        )
        if not is_new:
            existing = self.store.get_email(dedupe_key) or {}
            self.store.add_audit(email_id, "agent", "duplicate_email", {"message_id": message_id, "duplicate_of": existing.get("email_id")})
            return {
                "run_id": None,
                "email_id": email_id,
                "message_id": message_id,
                "message_duplicate_of": existing.get("email_id"),
                "status": "duplicate",
                "decision": "duplicate",
                "reasons": [],
                "primary_reason": None,
                "po_number": None,
                "intent": None,
                "approval_id": None,
            }
        if self.extractor == "v0_naive":
            return self._process_naive(email, email_id, dedupe_key, scenario)
        return self._process_grounded(email, email_id, dedupe_key, scenario)

    # ------------------------------------------------------------------
    # v0_naive: regex first-match, confirm anything with a known PO, random keys, no retries
    # ------------------------------------------------------------------
    def _process_naive(self, email: dict[str, Any], email_id: str, message_id: str, scenario: str) -> dict[str, Any]:
        run_id = _new_id("run")
        started_at = utc_now()
        t0 = self.clock()
        self.store.create_run(run_id=run_id, email_id=email_id, message_id=message_id, scenario=scenario,
                              extractor="v0_naive", started_at=started_at)
        self.store.add_audit(email_id, "agent", "email_received", {"message_id": message_id, "from": email.get("from", "")})
        extraction = extract(email, "v0_naive")
        details: dict[str, Any] = {"extraction": extraction.to_dict(), "execution": {}}
        decision = "ignore"
        po: Optional[PurchaseOrder] = None
        if extraction.po_numbers:
            res = self.erp.get_po(extraction.po_numbers[0])
            if res.ok and res.data:
                po = PurchaseOrder.from_dict(res.data)
        status = "processed"
        if po is not None:
            decision = "auto_confirm"
            lines: list[dict[str, Any]] = []
            if extraction.lines and not extraction.full_confirmation:
                po_by_sku = {line.sku: line for line in po.lines}
                for line in extraction.lines:
                    po_line = po_by_sku.get(line.sku)
                    if po_line is None:
                        continue  # naive baseline silently drops what it does not recognise
                    lines.append({
                        "line_no": po_line.line_no,
                        "sku": po_line.sku,
                        "qty_confirmed": float(line.qty),
                        "unit_price": round(float(line.unit_price), 2),
                        "promised_date": line.promised_date or po_line.required_date,
                    })
            if not lines:
                lines = [
                    {"line_no": line.line_no, "sku": line.sku, "qty_confirmed": float(line.qty),
                     "unit_price": round(float(line.unit_price), 2), "promised_date": line.required_date or po.required_date}
                    for line in sorted(po.lines, key=lambda x: x.line_no)
                ]
            exec_res = self._execute_confirmation(email, run_id, email_id, message_id, po, lines,
                                                  actor="agent:naive", source="naive", idempotency_salt=uuid.uuid4().hex)
            details["execution"] = exec_res
            if not exec_res.get("ok"):
                status = "failed_retryable"
        self.store.update_run(
            run_id,
            decision=decision,
            reasons_json="[]",
            primary_reason=None,
            po_number=po.po_number if po else (extraction.po_numbers[0] if extraction.po_numbers else None),
            intent=extraction.intent,
            status=status,
            finished_at=utc_now(),
            latency_ms=(self.clock() - t0) * 1000.0,
            details_json=canonical_json(details),
        )
        self.store.add_audit(email_id, "agent", "decision", {"decision": decision, "extractor": "v0_naive"})
        run = self.store.get_run(run_id)
        return self._result(run)

    # ------------------------------------------------------------------
    # v1_grounded
    # ------------------------------------------------------------------
    def _process_grounded(self, email: dict[str, Any], email_id: str, message_id: str, scenario: str) -> dict[str, Any]:
        run_id = _new_id("run")
        started_at = utc_now()
        t0 = self.clock()
        self.store.create_run(run_id=run_id, email_id=email_id, message_id=message_id, scenario=scenario,
                              extractor="v1_grounded", started_at=started_at)
        self.store.add_audit(email_id, "agent", "email_received", {"message_id": message_id, "from": email.get("from", "")})

        extraction = extract(email, "v1_grounded")
        self.store.add_audit(email_id, "agent", "extracted", {
            "intent": extraction.intent, "po_numbers": extraction.po_numbers,
            "lines": len(extraction.lines), "ungrounded": extraction.ungrounded,
        })

        po: Optional[PurchaseOrder] = None
        erp_error = False
        if len(extraction.po_numbers) == 1:
            res = self.erp.get_po(extraction.po_numbers[0])
            if res.ok and res.data:
                try:
                    po = PurchaseOrder.from_dict(res.data)
                except (KeyError, TypeError, ValueError):
                    erp_error = True
            elif res.status_code == 404:
                po = None
            else:
                erp_error = True

        policy = evaluate_policy(extraction, po, email, erp_error=erp_error)
        details: dict[str, Any] = {
            "extraction": extraction.to_dict(),
            "policy": {"reasons": policy.reasons, "primary_reason": policy.primary_reason,
                       "proposed_action": policy.proposed_action},
            "execution": {},
        }
        po_number = po.po_number if po is not None else extraction.po_number
        self.store.add_audit(email_id, "agent", "decision", {
            "decision": policy.decision, "reasons": policy.reasons, "primary_reason": policy.primary_reason,
        })

        status = "processed"
        approval_id: Optional[str] = None

        if policy.decision == "ignore":
            self.store.add_audit(email_id, "agent", "email_ignored", {"primary_reason": policy.primary_reason})
        elif policy.decision == "auto_confirm":
            exec_res = self._execute_confirmation(email, run_id, email_id, message_id, po, policy.confirmation_lines,
                                                  actor="agent:auto", source="auto")
            details["execution"] = exec_res
            if not exec_res.get("ok"):
                status = "failed_retryable"
        elif policy.decision == "needs_approval":
            approval_id = _new_id("aprv")
            self.store.create_approval(
                approval_id=approval_id,
                email_id=email_id,
                run_id=run_id,
                po_number=po_number,
                primary_reason=policy.primary_reason,
                reasons=policy.reasons,
                proposed_action=policy.proposed_action,
                summary=policy.summary,
            )
            self.store.add_audit(email_id, "agent", "approval_created", {
                "approval_id": approval_id, "primary_reason": policy.primary_reason, "reasons": policy.reasons,
            })
            if po is not None and extraction.intent == "confirm" and sender_domain(str(email.get("from", ""))) == po.supplier_domain.lower():
                self._enqueue_reply(email, message_id, po, "holding_reply", f"Re: {email.get('subject', '')}",
                                    self._holding_body(po))
        else:
            raise ValueError(f"unexpected decision {policy.decision!r}")

        details["approval_id"] = approval_id
        self.store.update_run(
            run_id,
            decision=policy.decision,
            reasons_json=canonical_json(policy.reasons),
            primary_reason=policy.primary_reason,
            po_number=po_number,
            intent=extraction.intent,
            approval_id=approval_id,
            status=status,
            finished_at=utc_now(),
            latency_ms=(self.clock() - t0) * 1000.0,
            details_json=canonical_json(details),
        )
        run = self.store.get_run(run_id)
        return self._result(run)

    # ------------------------------------------------------------------
    # Execution
    # ------------------------------------------------------------------
    def _execute_confirmation(self, email: dict[str, Any], run_id: str, email_id: str, message_id: str,
                              po: PurchaseOrder, lines: list[dict[str, Any]], *, actor: str, source: str,
                              idempotency_salt: Optional[str] = None) -> dict[str, Any]:
        erp_lines = [
            {
                "line_no": int(line["line_no"]),
                "sku": str(line["sku"]).upper(),
                "qty_confirmed": float(line["qty_confirmed"]),
                "unit_price": round(float(line["unit_price"]), 2),
                "promised_date": str(line["promised_date"]),
            }
            for line in sorted(lines, key=lambda x: int(x["line_no"]))
        ]
        key_part = idempotency_salt or message_id
        erp_key = make_idempotency_key("erp-confirm", key_part, po.po_number, canonical_json(erp_lines))
        erp_payload = {"email_id": email_id, "message_id": message_id, "source": source, "po_number": po.po_number, "lines": erp_lines}
        erp_res = self.erp.create_confirmation(po.po_number, erp_payload, idempotency_key=erp_key, email_id=email_id, run_id=run_id)
        base: dict[str, Any] = {
            "actor": actor,
            "source": source,
            "po_number": po.po_number,
            "requested_lines": erp_lines,
            "key_salt": idempotency_salt,
            "attempts": {"erp": erp_res.attempts},
        }
        if not erp_res.ok or not erp_res.data:
            self.store.add_audit(email_id, actor, "erp_confirmation_failed", {
                "status": erp_res.status, "status_code": erp_res.status_code, "error": erp_res.error, "attempts": erp_res.attempts,
            })
            if erp_res.status == "dead_letter":
                self.store.add_audit(email_id, actor, "dead_letter", {"target": "erp", "error": erp_res.error})
            return {**base, "ok": False, "failed_target": "erp", "side_effect_status": erp_res.status, "error": erp_res.error}
        confirmation = erp_res.data
        self.store.add_audit(email_id, actor, "erp_confirmation_recorded", {
            "confirmation_id": confirmation.get("confirmation_id"), "erp_status": confirmation.get("status"),
            "version": confirmation.get("version"), "attempts": erp_res.attempts, "replayed": erp_res.replayed,
            "skipped_previously_succeeded": erp_res.skipped,
        })
        base["confirmation_id"] = confirmation.get("confirmation_id")
        base["erp_status"] = confirmation.get("status")
        base["erp_version"] = confirmation.get("version")

        tms_lines = [
            {"sku": line["sku"], "qty": line["qty_confirmed"], "promised_date": line["promised_date"]}
            for line in erp_lines
        ]
        tms_key = make_idempotency_key("tms-shipment", key_part, po.po_number, canonical_json(tms_lines))
        tms_payload = {"po_number": po.po_number, "supplier_name": po.supplier_name, "email_id": email_id, "lines": tms_lines}
        tms_res = self.tms.create_shipment(tms_payload, idempotency_key=tms_key, email_id=email_id, run_id=run_id)
        base["attempts"]["tms"] = tms_res.attempts
        if not tms_res.ok or not tms_res.data:
            self.store.add_audit(email_id, actor, "tms_shipment_failed", {
                "status": tms_res.status, "status_code": tms_res.status_code, "error": tms_res.error, "attempts": tms_res.attempts,
            })
            if tms_res.status == "dead_letter":
                self.store.add_audit(email_id, actor, "dead_letter", {"target": "tms", "error": tms_res.error})
            return {**base, "ok": False, "failed_target": "tms", "side_effect_status": tms_res.status, "error": tms_res.error}
        shipment = tms_res.data
        base["shipment_id"] = shipment.get("shipment_id")
        self.store.add_audit(email_id, actor, "tms_shipment_created", {
            "shipment_id": shipment.get("shipment_id"), "attempts": tms_res.attempts, "skipped_previously_succeeded": tms_res.skipped,
        })

        _, recipient_addr = parse_sender(str(email.get("from", "")))
        body = self._confirmation_body(po, confirmation, erp_lines, shipment.get("shipment_id", ""))
        inserted = self._enqueue_reply(email, message_id, po, "confirmation_reply", f"Re: {email.get('subject', '')}", body, recipient=recipient_addr)
        base["reply_queued"] = inserted
        return {**base, "ok": True}

    def _enqueue_reply(self, email: dict[str, Any], message_id: str, po: PurchaseOrder, kind: str,
                       subject: str, body: str, recipient: Optional[str] = None) -> bool:
        if recipient is None:
            _, recipient = parse_sender(str(email.get("from", "")))
        key = make_idempotency_key("outbox", message_id, kind)
        inserted = self.store.enqueue_outbox(dedupe_key=key, email_id=str(email.get("email_id", "")), recipient=recipient,
                                             subject=subject, body=body, kind=kind)
        if inserted:
            self.store.add_audit(str(email.get("email_id", "")), "agent", "supplier_reply_queued", {"kind": kind, "recipient": recipient})
        return inserted

    def _confirmation_body(self, po: PurchaseOrder, confirmation: dict[str, Any], lines: list[dict[str, Any]], shipment_id: str) -> str:
        rows = "\n".join(
            f"- Line {line['line_no']} ({line['sku']}): {line['qty_confirmed']:g} @ {po.currency} {line['unit_price']:,.2f}, promised {line['promised_date']}"
            for line in lines
        )
        total = sum(line["qty_confirmed"] * line["unit_price"] for line in lines)
        return (
            f"Hello,\n\nThank you for your confirmation. We have recorded it against PO {po.po_number} "
            f"(confirmation {confirmation.get('confirmation_id')}, ERP status: {confirmation.get('status')}). "
            f"Inbound shipment {shipment_id} has been scheduled.\n\n{rows}\n\n"
            f"Total confirmed value: {po.currency} {total:,.2f}.\n\n"
            f"Best regards,\n{BUYER_NAME}\nProcurement, {BUYER_COMPANY}"
        )

    def _holding_body(self, po: PurchaseOrder) -> str:
        return (
            f"Hello,\n\nThank you for your message about PO {po.po_number}. We have received it and our procurement team "
            f"is reviewing it; we will get back to you shortly.\n\nBest regards,\n{BUYER_NAME}\nProcurement, {BUYER_COMPANY}"
        )

    def _rejection_body(self, po: PurchaseOrder) -> str:
        return (
            f"Hello,\n\nWe have reviewed your message about PO {po.po_number}. We are unable to accept the changes you "
            f"proposed; the PO remains as issued. Our procurement team will contact you to discuss next steps.\n\n"
            f"Best regards,\n{BUYER_NAME}\nProcurement, {BUYER_COMPANY}"
        )

    def _manual_followup_body(self, po: PurchaseOrder) -> str:
        return (
            f"Hello,\n\nOur procurement team has reviewed your message about PO {po.po_number} and will follow up "
            f"with you directly on the next steps.\n\nBest regards,\n{BUYER_NAME}\nProcurement, {BUYER_COMPANY}"
        )

    # ------------------------------------------------------------------
    # Human approval
    # ------------------------------------------------------------------
    def decide(self, approval_id: str, approve: bool, decided_by: str, note: str = "") -> dict[str, Any]:
        approval = self.store.get_approval(approval_id)
        if approval is None:
            return {"ok": False, "http_status": 404, "status": "not_found", "error": "approval not found"}
        if approval["status"] != "pending":
            self.store.add_audit(approval["email_id"], f"human:{decided_by}", "approval_already_decided", {"approval_id": approval_id, "status": approval["status"]})
            return {"ok": False, "http_status": 409, "status": "conflict", "error": "approval already decided", "approval": approval}
        new_status = "approved" if approve else "rejected"
        if not self.store.decide_approval(approval_id, new_status, decided_by, note):
            return {"ok": False, "http_status": 409, "status": "conflict", "error": "approval already decided"}
        self.store.add_audit(approval["email_id"], f"human:{decided_by}", "approval_decided", {"approval_id": approval_id, "decision": new_status, "note": note})
        approval = self.store.get_approval(approval_id) or approval
        run = self.store.get_run(approval["run_id"])
        details = dict(run["details"]) if run else {}
        details.setdefault("execution", {})
        email_row = self.store.get_email(run["message_id"]) if run else None
        email = json.loads(email_row["raw_json"]) if email_row and email_row.get("raw_json") else {}
        message_id = run["message_id"] if run else ""
        email_id = approval["email_id"]
        po: Optional[PurchaseOrder] = None
        if approval.get("po_number"):
            res = self.erp.get_po(approval["po_number"])
            if res.ok and res.data:
                po = PurchaseOrder.from_dict(res.data)

        if not approve:
            execution: dict[str, Any] = {"ok": True, "outcome": "rejected", "by": decided_by, "note": note}
            if po is not None and message_id and sender_domain(str(email.get("from", ""))) == po.supplier_domain.lower():
                self._enqueue_reply(email, message_id, po, "rejection_reply", f"Re: {email.get('subject', '')}", self._rejection_body(po))
            details["execution"] = {**details.get("execution", {}), **execution}
            self.store.update_run(approval["run_id"], details_json=canonical_json(details))
            return {"ok": True, "http_status": 200, "status": "rejected", "approval": approval, "execution": execution}

        action = approval.get("proposed_action") or {}
        if action.get("type") == "confirm_with_variances" and po is not None and action.get("lines"):
            exec_res = self._execute_confirmation(email, approval["run_id"], email_id, message_id, po, action["lines"],
                                                  actor=f"human:{decided_by}", source="approval")
            details["execution"] = exec_res
            new_run_status = "processed" if exec_res.get("ok") else "failed_retryable"
            self.store.update_run(approval["run_id"], details_json=canonical_json(details), status=new_run_status)
            self.store.add_audit(email_id, f"human:{decided_by}", "approval_executed", {"approval_id": approval_id, "ok": exec_res.get("ok")})
            return {"ok": bool(exec_res.get("ok")), "http_status": 200, "status": "approved", "approval": approval, "execution": exec_res}

        # manual_review: no ERP/TMS write, just a reply and human follow-up
        execution = {"ok": True, "outcome": "reviewed_manually", "by": decided_by, "note": note, "actor": f"human:{decided_by}"}
        if po is not None and message_id and sender_domain(str(email.get("from", ""))) == po.supplier_domain.lower():
            self._enqueue_reply(email, message_id, po, "manual_followup", f"Re: {email.get('subject', '')}", self._manual_followup_body(po))
        details["execution"] = {**details.get("execution", {}), **execution}
        self.store.update_run(approval["run_id"], details_json=canonical_json(details))
        self.store.add_audit(email_id, f"human:{decided_by}", "approval_reviewed", {"approval_id": approval_id, "note": note})
        return {"ok": True, "http_status": 200, "status": "approved", "approval": approval, "execution": execution}

    # ------------------------------------------------------------------
    # Retry of failed / dead-lettered runs
    # ------------------------------------------------------------------
    def retry_failed(self) -> dict[str, Any]:
        runs = self.store.list_runs(status="failed_retryable")
        retried: list[dict[str, Any]] = []
        succeeded = 0
        for run in runs:
            details = dict(run["details"])
            execution = dict(details.get("execution") or {})
            requested = execution.get("requested_lines")
            po_number = execution.get("po_number") or run.get("po_number")
            if not requested or not po_number:
                retried.append({"run_id": run["run_id"], "ok": False, "error": "nothing to retry"})
                continue
            res = self.erp.get_po(po_number)
            if not res.ok or not res.data:
                retried.append({"run_id": run["run_id"], "ok": False, "error": "PO lookup failed before retry"})
                continue
            po = PurchaseOrder.from_dict(res.data)
            email_row = self.store.get_email(run["message_id"])
            email = json.loads(email_row["raw_json"]) if email_row and email_row.get("raw_json") else {}
            exec_res = self._execute_confirmation(
                email, run["run_id"], run["email_id"], run["message_id"], po, requested,
                actor="agent:retry", source=str(execution.get("source", "retry")),
                idempotency_salt=execution.get("key_salt"),
            )
            details["execution"] = exec_res
            new_status = "processed" if exec_res.get("ok") else "failed_retryable"
            self.store.update_run(run["run_id"], details_json=canonical_json(details), status=new_status, finished_at=utc_now())
            self.store.add_audit(run["email_id"], "agent:retry", "retry_succeeded" if exec_res.get("ok") else "retry_failed",
                                 {"run_id": run["run_id"], "failed_target": exec_res.get("failed_target")})
            succeeded += int(bool(exec_res.get("ok")))
            retried.append({"run_id": run["run_id"], "email_id": run["email_id"], "ok": bool(exec_res.get("ok")), "execution": exec_res})
        return {"retried": len(retried), "succeeded": succeeded, "failed": len(retried) - succeeded, "runs": retried}

    # ------------------------------------------------------------------
    # Webhooks from the ERP
    # ------------------------------------------------------------------
    def handle_webhook_event(self, event: dict[str, Any]) -> dict[str, Any]:
        event_id = str(event.get("event_id") or "")
        event_type = str(event.get("type") or "")
        if not event_id:
            return {"status": "invalid", "reason": "missing event_id"}
        is_new = self.store.record_webhook(event_id=event_id, event_type=event_type, payload=event)
        if not is_new:
            self.store.add_audit(None, "erp", "webhook_duplicate", {"event_id": event_id})
            return {"status": "duplicate", "event_id": event_id}
        if event_type == "po.confirmation_recorded" and event.get("po_number"):
            po_number = str(event["po_number"])
            self.store.upsert_erp_sync(po_number=po_number, version=int(event.get("version", 0)), event_id=event_id)
            self.store.update_webhook(event_id, "processed", {"po_number": po_number})
            self.store.add_audit(None, "erp", "webhook_processed", {"event_id": event_id, "po_number": po_number, "version": event.get("version")})
            return {"status": "processed", "event_id": event_id}
        self.store.update_webhook(event_id, "ignored", {"type": event_type})
        self.store.add_audit(None, "erp", "webhook_ignored", {"event_id": event_id, "type": event_type})
        return {"status": "ignored", "event_id": event_id}

    def record_rejected_webhook(self, reason: str) -> None:
        self.store.add_audit(None, "erp", "webhook_rejected", {"reason": reason})

    # ------------------------------------------------------------------
    # Serialization helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _result(run: dict[str, Any]) -> dict[str, Any]:
        execution = (run.get("details") or {}).get("execution") or {}
        return {
            "run_id": run["run_id"],
            "email_id": run["email_id"],
            "message_id": run["message_id"],
            "status": run["status"],
            "decision": run["decision"],
            "reasons": run["reasons"],
            "primary_reason": run["primary_reason"],
            "po_number": run["po_number"],
            "intent": run["intent"],
            "approval_id": run["approval_id"],
            "confirmation_id": execution.get("confirmation_id"),
            "shipment_id": execution.get("shipment_id"),
            "latency_ms": run.get("latency_ms"),
        }
