"""SQLite-backed state for the agent: emails, runs, approvals, outbox, audit, side effects, webhooks."""

from __future__ import annotations

import datetime as _dt
import json
import sqlite3
import threading
from pathlib import Path
from typing import Any, Optional

_SCHEMA = """
CREATE TABLE IF NOT EXISTS emails (
    message_id TEXT PRIMARY KEY,
    email_id TEXT,
    sender TEXT,
    subject TEXT,
    received_at TEXT,
    raw_json TEXT,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    email_id TEXT,
    message_id TEXT,
    scenario TEXT,
    extractor TEXT,
    decision TEXT,
    primary_reason TEXT,
    reasons_json TEXT,
    po_number TEXT,
    intent TEXT,
    approval_id TEXT,
    status TEXT,
    error TEXT,
    started_at TEXT,
    finished_at TEXT,
    latency_ms REAL,
    details_json TEXT
);
CREATE TABLE IF NOT EXISTS approvals (
    approval_id TEXT PRIMARY KEY,
    email_id TEXT,
    run_id TEXT,
    po_number TEXT,
    status TEXT,
    reasons_json TEXT,
    primary_reason TEXT,
    proposed_action_json TEXT,
    summary TEXT,
    created_at TEXT,
    decided_by TEXT,
    decided_at TEXT,
    note TEXT
);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedupe_key TEXT UNIQUE,
    email_id TEXT,
    recipient TEXT,
    subject TEXT,
    body TEXT,
    kind TEXT,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT,
    email_id TEXT,
    actor TEXT,
    action TEXT,
    detail_json TEXT
);
CREATE TABLE IF NOT EXISTS side_effects (
    idempotency_key TEXT PRIMARY KEY,
    email_id TEXT,
    run_id TEXT,
    target TEXT,
    request_json TEXT,
    status TEXT,
    attempts INTEGER,
    last_status_code INTEGER,
    last_error TEXT,
    response_json TEXT,
    created_at TEXT,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS webhook_events (
    event_id TEXT PRIMARY KEY,
    event_type TEXT,
    received_at TEXT,
    payload_json TEXT,
    status TEXT,
    detail_json TEXT
);
CREATE TABLE IF NOT EXISTS erp_sync (
    po_number TEXT PRIMARY KEY,
    last_version INTEGER,
    confirmations INTEGER,
    last_event_id TEXT,
    updated_at TEXT
);
"""


def utc_now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="milliseconds")


class AgentStore:
    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        if self.path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---- low-level helpers ------------------------------------------------
    def _execute(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._conn.execute(sql, params)
            self._conn.commit()
            return cur

    def _query(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    @staticmethod
    def _row(row: Optional[sqlite3.Row]) -> Optional[dict[str, Any]]:
        return dict(row) if row is not None else None

    # ---- emails -----------------------------------------------------------
    def insert_email(self, *, message_id: str, email_id: str, sender: str, subject: str,
                     received_at: str, raw: dict[str, Any]) -> bool:
        cur = self._execute(
            "INSERT OR IGNORE INTO emails(message_id, email_id, sender, subject, received_at, raw_json, created_at) VALUES (?,?,?,?,?,?,?)",
            (message_id, email_id, sender, subject, received_at, json.dumps(raw, ensure_ascii=False), utc_now()),
        )
        return cur.rowcount == 1

    def get_email(self, message_id: str) -> Optional[dict[str, Any]]:
        rows = self._query("SELECT * FROM emails WHERE message_id=?", (message_id,))
        return dict(rows[0]) if rows else None

    def count_emails(self) -> int:
        return int(self._query("SELECT COUNT(*) AS n FROM emails")[0]["n"])

    # ---- runs -------------------------------------------------------------
    def create_run(self, *, run_id: str, email_id: str, message_id: str, scenario: str, extractor: str,
                   started_at: str) -> None:
        self._execute(
            "INSERT INTO runs(run_id, email_id, message_id, scenario, extractor, status, started_at, details_json) VALUES (?,?,?,?,?,?,?,?)",
            (run_id, email_id, message_id, scenario, extractor, "running", started_at, "{}"),
        )

    _RUN_FIELDS = {"decision", "primary_reason", "reasons_json", "po_number", "intent", "approval_id", "status",
                   "error", "finished_at", "latency_ms", "details_json"}

    def update_run(self, run_id: str, **fields: Any) -> None:
        clean = {k: v for k, v in fields.items() if k in self._RUN_FIELDS}
        if not clean:
            return
        assignments = ", ".join(f"{k}=?" for k in clean)
        self._execute(f"UPDATE runs SET {assignments} WHERE run_id=?", (*clean.values(), run_id))

    def get_run(self, run_id: str) -> Optional[dict[str, Any]]:
        rows = self._query("SELECT * FROM runs WHERE run_id=?", (run_id,))
        return self._decode_run(rows[0]) if rows else None

    def get_run_for_email(self, email_id: str) -> Optional[dict[str, Any]]:
        rows = self._query("SELECT * FROM runs WHERE email_id=? ORDER BY started_at DESC LIMIT 1", (email_id,))
        return self._decode_run(rows[0]) if rows else None

    def list_runs(self, status: Optional[str] = None, limit: int = 500) -> list[dict[str, Any]]:
        if status:
            rows = self._query("SELECT * FROM runs WHERE status=? ORDER BY started_at LIMIT ?", (status, limit))
        else:
            rows = self._query("SELECT * FROM runs ORDER BY started_at LIMIT ?", (limit,))
        return [self._decode_run(r) for r in rows]

    @staticmethod
    def _decode_run(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["reasons"] = json.loads(data.pop("reasons_json") or "[]")
        data["details"] = json.loads(data.pop("details_json") or "{}")
        return data

    # ---- approvals --------------------------------------------------------
    def create_approval(self, *, approval_id: str, email_id: str, run_id: str, po_number: Optional[str],
                        primary_reason: Optional[str], reasons: list[str], proposed_action: dict[str, Any],
                        summary: str) -> None:
        self._execute(
            "INSERT INTO approvals(approval_id, email_id, run_id, po_number, status, reasons_json, primary_reason, proposed_action_json, summary, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (approval_id, email_id, run_id, po_number, "pending", json.dumps(reasons), primary_reason,
             json.dumps(proposed_action, ensure_ascii=False), summary, utc_now()),
        )

    @staticmethod
    def _decode_approval(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["reasons"] = json.loads(data.pop("reasons_json") or "[]")
        data["proposed_action"] = json.loads(data.pop("proposed_action_json") or "{}")
        return data

    def get_approval(self, approval_id: str) -> Optional[dict[str, Any]]:
        rows = self._query("SELECT * FROM approvals WHERE approval_id=?", (approval_id,))
        return self._decode_approval(rows[0]) if rows else None

    def list_approvals(self, status: Optional[str] = None) -> list[dict[str, Any]]:
        if status:
            rows = self._query("SELECT * FROM approvals WHERE status=? ORDER BY created_at", (status,))
        else:
            rows = self._query("SELECT * FROM approvals ORDER BY created_at")
        return [self._decode_approval(r) for r in rows]

    def decide_approval(self, approval_id: str, status: str, decided_by: str, note: str) -> bool:
        cur = self._execute(
            "UPDATE approvals SET status=?, decided_by=?, decided_at=?, note=? WHERE approval_id=? AND status='pending'",
            (status, decided_by, utc_now(), note, approval_id),
        )
        return cur.rowcount == 1

    # ---- outbox -----------------------------------------------------------
    def enqueue_outbox(self, *, dedupe_key: str, email_id: str, recipient: str, subject: str, body: str, kind: str) -> bool:
        cur = self._execute(
            "INSERT OR IGNORE INTO outbox(dedupe_key, email_id, recipient, subject, body, kind, created_at) VALUES (?,?,?,?,?,?,?)",
            (dedupe_key, email_id, recipient, subject, body, kind, utc_now()),
        )
        return cur.rowcount == 1

    def list_outbox(self, email_id: Optional[str] = None) -> list[dict[str, Any]]:
        if email_id:
            rows = self._query("SELECT * FROM outbox WHERE email_id=? ORDER BY id", (email_id,))
        else:
            rows = self._query("SELECT * FROM outbox ORDER BY id")
        return [dict(r) for r in rows]

    # ---- audit ------------------------------------------------------------
    def add_audit(self, email_id: Optional[str], actor: str, action: str, detail: Optional[dict[str, Any]] = None) -> None:
        self._execute(
            "INSERT INTO audit(ts, email_id, actor, action, detail_json) VALUES (?,?,?,?,?)",
            (utc_now(), email_id, actor, action, json.dumps(detail or {}, ensure_ascii=False)),
        )

    def list_audit(self, email_id: Optional[str] = None, limit: int = 500) -> list[dict[str, Any]]:
        if email_id:
            rows = self._query("SELECT * FROM audit WHERE email_id=? ORDER BY id LIMIT ?", (email_id, limit))
        else:
            rows = self._query("SELECT * FROM audit ORDER BY id LIMIT ?", (limit,))
        out = []
        for row in rows:
            data = dict(row)
            data["detail"] = json.loads(data.pop("detail_json") or "{}")
            out.append(data)
        return out

    # ---- side effects -----------------------------------------------------
    def get_side_effect(self, key: str) -> Optional[dict[str, Any]]:
        rows = self._query("SELECT * FROM side_effects WHERE idempotency_key=?", (key,))
        return dict(rows[0]) if rows else None

    def begin_side_effect(self, *, key: str, email_id: str, run_id: str, target: str, request: dict[str, Any]) -> None:
        self._execute(
            "INSERT OR IGNORE INTO side_effects(idempotency_key, email_id, run_id, target, request_json, status, attempts, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (key, email_id, run_id, target, json.dumps(request, ensure_ascii=False), "pending", 0, utc_now(), utc_now()),
        )

    def record_side_effect_attempt(self, *, key: str, status: str, attempts: int, last_status_code: Optional[int],
                                   last_error: Optional[str], response: Optional[dict[str, Any]]) -> None:
        self._execute(
            "UPDATE side_effects SET status=?, attempts=?, last_status_code=?, last_error=?, response_json=?, updated_at=? WHERE idempotency_key=?",
            (status, attempts, last_status_code, last_error, json.dumps(response, ensure_ascii=False) if response is not None else None, utc_now(), key),
        )

    def list_side_effects(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._query("SELECT * FROM side_effects ORDER BY created_at, idempotency_key")]

    # ---- webhooks ---------------------------------------------------------
    def record_webhook(self, *, event_id: str, event_type: str, payload: dict[str, Any]) -> bool:
        cur = self._execute(
            "INSERT OR IGNORE INTO webhook_events(event_id, event_type, received_at, payload_json, status) VALUES (?,?,?,?,?)",
            (event_id, event_type, utc_now(), json.dumps(payload, ensure_ascii=False), "processed"),
        )
        return cur.rowcount == 1

    def update_webhook(self, event_id: str, status: str, detail: Optional[dict[str, Any]] = None) -> None:
        self._execute("UPDATE webhook_events SET status=?, detail_json=? WHERE event_id=?",
                      (status, json.dumps(detail or {}, ensure_ascii=False), event_id))

    def list_webhooks(self) -> list[dict[str, Any]]:
        out = []
        for row in self._query("SELECT * FROM webhook_events ORDER BY received_at"):
            data = dict(row)
            data["payload"] = json.loads(data.pop("payload_json") or "{}")
            data["detail"] = json.loads(data.pop("detail_json") or "{}")
            out.append(data)
        return out

    # ---- ERP sync mirror --------------------------------------------------
    def upsert_erp_sync(self, *, po_number: str, version: int, event_id: str) -> None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM erp_sync WHERE po_number=?", (po_number,)).fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO erp_sync(po_number, last_version, confirmations, last_event_id, updated_at) VALUES (?,?,?,?,?)",
                    (po_number, int(version), 1, event_id, utc_now()),
                )
            else:
                self._conn.execute(
                    "UPDATE erp_sync SET last_version=?, confirmations=confirmations+1, last_event_id=?, updated_at=? WHERE po_number=?",
                    (max(int(version), int(row["last_version"] or 0)), event_id, utc_now(), po_number),
                )
            self._conn.commit()

    def get_erp_sync(self, po_number: str) -> Optional[dict[str, Any]]:
        rows = self._query("SELECT * FROM erp_sync WHERE po_number=?", (po_number,))
        return dict(rows[0]) if rows else None

    # ---- metrics ----------------------------------------------------------
    def metrics(self) -> dict[str, Any]:
        def count(table: str, where: str = "", params: tuple[Any, ...] = ()) -> int:
            sql = f"SELECT COUNT(*) AS n FROM {table}" + (f" WHERE {where}" if where else "")
            return int(self._query(sql, params)[0]["n"])

        decision_rows = self._query("SELECT decision, COUNT(*) AS n FROM runs GROUP BY decision")
        status_rows = self._query("SELECT status, COUNT(*) AS n FROM runs GROUP BY status")
        side_rows = self._query("SELECT status, COUNT(*) AS n FROM side_effects GROUP BY status")
        outbox_rows = self._query("SELECT kind, COUNT(*) AS n FROM outbox GROUP BY kind")
        return {
            "emails_unique": count("emails"),
            "runs": count("runs"),
            "runs_by_decision": {r["decision"] or "none": r["n"] for r in decision_rows},
            "runs_by_status": {r["status"] or "none": r["n"] for r in status_rows},
            "approvals_pending": count("approvals", "status='pending'"),
            "approvals_approved": count("approvals", "status='approved'"),
            "approvals_rejected": count("approvals", "status='rejected'"),
            "outbox": {r["kind"] or "unknown": r["n"] for r in outbox_rows},
            "side_effects": {r["status"] or "unknown": r["n"] for r in side_rows},
            "webhook_events": count("webhook_events"),
            "erp_sync_pos": count("erp_sync"),
            "audit_entries": count("audit"),
        }
