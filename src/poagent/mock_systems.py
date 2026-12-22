"""Synthetic ERP and TMS systems: REST APIs over SQLite with idempotency keys, faults and signed webhooks."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional

import httpx
from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse

from .integrations import canonical_json
from .webhooks import EVENT_ID_HEADER, SIGNATURE_HEADER, TIMESTAMP_HEADER, sign_webhook

# ---------------------------------------------------------------------------
# Schema + seeding
# ---------------------------------------------------------------------------

_ERP_SCHEMA = """
CREATE TABLE IF NOT EXISTS purchase_orders (
    po_number TEXT PRIMARY KEY,
    supplier_name TEXT,
    supplier_domain TEXT,
    currency TEXT,
    required_date TEXT,
    incoterms TEXT,
    ship_to TEXT,
    status TEXT,
    version INTEGER
);
CREATE TABLE IF NOT EXISTS po_lines (
    po_number TEXT,
    line_no INTEGER,
    sku TEXT,
    description TEXT,
    qty REAL,
    unit_price REAL,
    uom TEXT,
    required_date TEXT,
    PRIMARY KEY (po_number, line_no)
);
CREATE TABLE IF NOT EXISTS confirmations (
    confirmation_id TEXT PRIMARY KEY,
    po_number TEXT,
    idempotency_key TEXT UNIQUE,
    email_id TEXT,
    source TEXT,
    status TEXT,
    version_after INTEGER,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS confirmation_lines (
    confirmation_id TEXT,
    line_no INTEGER,
    sku TEXT,
    qty_confirmed REAL,
    unit_price REAL,
    promised_date TEXT
);
CREATE TABLE IF NOT EXISTS idempotency (
    key TEXT PRIMARY KEY,
    method TEXT,
    path TEXT,
    request_hash TEXT,
    status_code INTEGER,
    response_json TEXT,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS faults (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path_contains TEXT,
    mode TEXT,
    remaining INTEGER
);
CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY,
    type TEXT,
    payload_json TEXT,
    created_at TEXT,
    delivered INTEGER DEFAULT 0,
    delivery_attempts INTEGER DEFAULT 0,
    last_error TEXT
);
"""

_TMS_SCHEMA = """
CREATE TABLE IF NOT EXISTS shipments (
    shipment_id TEXT PRIMARY KEY,
    po_number TEXT,
    supplier_name TEXT,
    email_id TEXT,
    status TEXT,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS shipment_lines (
    shipment_id TEXT,
    sku TEXT,
    qty REAL,
    promised_date TEXT
);
CREATE TABLE IF NOT EXISTS idempotency (
    key TEXT PRIMARY KEY,
    method TEXT,
    path TEXT,
    request_hash TEXT,
    status_code INTEGER,
    response_json TEXT,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS faults (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path_contains TEXT,
    mode TEXT,
    remaining INTEGER
);
"""


@contextmanager
def _db(db_path: str) -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _request_hash(method: str, path: str, body: Any) -> str:
    return hashlib.sha256(f"{method} {path} {canonical_json(body)}".encode("utf-8")).hexdigest()


def init_erp_db(db_path: str | Path) -> None:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    with _db(str(db_path)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(_ERP_SCHEMA)
        conn.commit()


def init_tms_db(db_path: str | Path) -> None:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    with _db(str(db_path)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(_TMS_SCHEMA)
        conn.commit()


def seed_erp(db_path: str | Path, purchase_orders: list[dict[str, Any]]) -> int:
    """Insert POs if absent; returns how many were inserted."""
    init_erp_db(db_path)
    inserted = 0
    with _db(str(db_path)) as conn:
        for po in purchase_orders:
            cur = conn.execute(
                "INSERT OR IGNORE INTO purchase_orders(po_number, supplier_name, supplier_domain, currency, required_date, incoterms, ship_to, status, version) VALUES (?,?,?,?,?,?,?,?,?)",
                (po["po_number"], po["supplier_name"], po["supplier_domain"], po["currency"], po.get("required_date", ""),
                 po.get("incoterms", "DAP"), po.get("ship_to", ""), po.get("status", "open"), int(po.get("version", 1))),
            )
            if cur.rowcount:
                inserted += 1
                for line in po.get("lines", []):
                    conn.execute(
                        "INSERT OR IGNORE INTO po_lines(po_number, line_no, sku, description, qty, unit_price, uom, required_date) VALUES (?,?,?,?,?,?,?,?)",
                        (po["po_number"], int(line["line_no"]), str(line["sku"]).upper(), line.get("description", ""),
                         float(line["qty"]), float(line["unit_price"]), line.get("uom", "EA"), line.get("required_date", "")),
                    )
        conn.commit()
    return inserted


# ---------------------------------------------------------------------------
# Faults, idempotency, webhook delivery (shared helpers)
# ---------------------------------------------------------------------------

def _take_fault(conn: sqlite3.Connection, path: str, modes: tuple[str, ...] | None = None) -> Optional[str]:
    rows = conn.execute("SELECT * FROM faults WHERE remaining > 0 ORDER BY id").fetchall()
    for row in rows:
        if row["path_contains"] in path and (modes is None or row["mode"] in modes):
            conn.execute("UPDATE faults SET remaining = remaining - 1 WHERE id=?", (row["id"],))
            conn.commit()
            return str(row["mode"])
    return None


def _idempotency_replay(conn: sqlite3.Connection, key: str, method: str, path: str, req_hash: str) -> Optional[JSONResponse]:
    row = conn.execute("SELECT * FROM idempotency WHERE key=?", (key,)).fetchone()
    if row is None:
        return None
    if row["method"] != method or row["path"] != path or row["request_hash"] != req_hash:
        return JSONResponse(status_code=409, content={"detail": "Idempotency-Key reused with a different request"})
    return JSONResponse(status_code=int(row["status_code"]), content=json.loads(row["response_json"]),
                        headers={"Idempotent-Replayed": "true"})


def _store_idempotency(conn: sqlite3.Connection, key: str, method: str, path: str, req_hash: str,
                       status_code: int, response: dict[str, Any]) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO idempotency(key, method, path, request_hash, status_code, response_json, created_at) VALUES (?,?,?,?,?,?,?)",
        (key, method, path, req_hash, status_code, json.dumps(response, ensure_ascii=False), _now()),
    )


def _deliver_webhook(webhook: dict[str, Any], event_id: str, payload: dict[str, Any]) -> tuple[bool, str]:
    url = webhook.get("url")
    if not url:
        return False, "no webhook url configured"
    body = canonical_json(payload).encode("utf-8")
    timestamp = str(int(time.time()))
    signature = sign_webhook(webhook.get("secret", ""), timestamp, body)
    try:
        response = httpx.post(
            url,
            content=body,
            headers={
                "Content-Type": "application/json",
                EVENT_ID_HEADER: event_id,
                TIMESTAMP_HEADER: timestamp,
                SIGNATURE_HEADER: signature,
            },
            timeout=2.0,
            trust_env=False,
        )
        if 200 <= response.status_code < 300:
            return True, ""
        return False, f"HTTP {response.status_code}: {response.text[:160]}"
    except Exception as exc:  # noqa: BLE001 - delivery failures must never break the write
        return False, f"{type(exc).__name__}: {exc}"


def _fault_response(mode: str) -> JSONResponse:
    status = 500 if mode == "500" else 503
    return JSONResponse(status_code=status, content={"detail": "injected upstream failure", "fault": mode})


# ---------------------------------------------------------------------------
# ERP app
# ---------------------------------------------------------------------------

def create_erp_app(db_path: str | Path, webhook: Optional[dict[str, Any]] = None) -> FastAPI:
    init_erp_db(db_path)
    app = FastAPI(title="Synthetic ERP", version="0.1.0")
    app.state.db_path = str(db_path)
    app.state.webhook = webhook if webhook is not None else {"url": None, "secret": ""}

    @contextmanager
    def db() -> Iterator[sqlite3.Connection]:
        with _db(app.state.db_path) as conn:
            yield conn

    def _po_dict(conn: sqlite3.Connection, po_number: str) -> Optional[dict[str, Any]]:
        po = conn.execute("SELECT * FROM purchase_orders WHERE po_number=?", (po_number,)).fetchone()
        if po is None:
            return None
        lines = conn.execute("SELECT * FROM po_lines WHERE po_number=? ORDER BY line_no", (po_number,)).fetchall()
        data = dict(po)
        data["lines"] = [dict(line) for line in lines]
        return data

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "service": "erp", "webhook_configured": bool(app.state.webhook.get("url"))}

    @app.get("/purchase-orders/{po_number}")
    def get_purchase_order(po_number: str) -> JSONResponse:
        with db() as conn:
            po = _po_dict(conn, po_number)
        if po is None:
            return JSONResponse(status_code=404, content={"detail": f"purchase order {po_number} not found"})
        return JSONResponse(status_code=200, content=po)

    @app.post("/purchase-orders/{po_number}/confirmations")
    async def create_confirmation(po_number: str, request: Request,
                                  idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key")) -> JSONResponse:
        path = request.url.path
        if not idempotency_key:
            return JSONResponse(status_code=400, content={"detail": "Idempotency-Key header is required"})
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return JSONResponse(status_code=400, content={"detail": "invalid JSON body"})
        if not isinstance(body, dict):
            return JSONResponse(status_code=400, content={"detail": "JSON object expected"})
        req_hash = _request_hash("POST", path, body)
        fault = _take_fault_with_db(app.state.db_path, path, ("503", "500"))
        if fault:
            return _fault_response(fault)

        with db() as conn:
            replay = _idempotency_replay(conn, idempotency_key, "POST", path, req_hash)
            if replay is not None:
                return replay
            po = conn.execute("SELECT * FROM purchase_orders WHERE po_number=?", (po_number,)).fetchone()
            if po is None:
                return JSONResponse(status_code=404, content={"detail": f"purchase order {po_number} not found"})
            po_lines = {int(r["line_no"]): dict(r) for r in conn.execute("SELECT * FROM po_lines WHERE po_number=?", (po_number,)).fetchall()}
            raw_lines = body.get("lines")
            if not isinstance(raw_lines, list) or not raw_lines:
                return JSONResponse(status_code=422, content={"detail": "lines must be a non-empty list"})
            parsed: list[dict[str, Any]] = []
            for i, item in enumerate(raw_lines):
                if not isinstance(item, dict):
                    return JSONResponse(status_code=422, content={"detail": f"lines[{i}] must be an object"})
                try:
                    line_no = int(item["line_no"])
                    sku = str(item["sku"]).upper()
                    qty = float(item["qty_confirmed"])
                    price = float(item["unit_price"])
                except (KeyError, TypeError, ValueError):
                    return JSONResponse(status_code=422, content={"detail": f"lines[{i}] has missing or invalid fields"})
                if line_no not in po_lines:
                    return JSONResponse(status_code=422, content={"detail": f"line {line_no} does not exist on PO {po_number}"})
                if po_lines[line_no]["sku"] != sku:
                    return JSONResponse(status_code=422, content={"detail": f"line {line_no}: sku {sku} does not match PO line {po_lines[line_no]['sku']}"})
                if qty <= 0 or price < 0:
                    return JSONResponse(status_code=422, content={"detail": f"line {line_no}: qty_confirmed must be > 0 and unit_price >= 0"})
                promised = str(item.get("promised_date") or po_lines[line_no]["required_date"])
                parsed.append({"line_no": line_no, "sku": sku, "qty_confirmed": qty, "unit_price": round(price, 2), "promised_date": promised})

            confirmation_id = "conf_" + uuid.uuid4().hex[:12]
            # Totals include the new lines about to be inserted.
            totals: dict[int, float] = {ln: 0.0 for ln in po_lines}
            for row in conn.execute(
                "SELECT cl.line_no, cl.qty_confirmed FROM confirmation_lines cl JOIN confirmations c ON c.confirmation_id = cl.confirmation_id WHERE c.po_number=?",
                (po_number,),
            ).fetchall():
                totals[int(row["line_no"])] = totals.get(int(row["line_no"]), 0.0) + float(row["qty_confirmed"])
            for item in parsed:
                totals[item["line_no"]] = totals.get(item["line_no"], 0.0) + item["qty_confirmed"]
            all_confirmed = all(totals.get(ln, 0.0) >= float(line["qty"]) - 1e-9 for ln, line in po_lines.items())
            new_status = "confirmed" if all_confirmed else "partially_confirmed"
            new_version = int(po["version"]) + 1
            conn.execute(
                "INSERT INTO confirmations(confirmation_id, po_number, idempotency_key, email_id, source, status, version_after, created_at) VALUES (?,?,?,?,?,?,?,?)",
                (confirmation_id, po_number, idempotency_key, str(body.get("email_id", "")), str(body.get("source", "")), new_status, new_version, _now()),
            )
            for item in parsed:
                conn.execute(
                    "INSERT INTO confirmation_lines(confirmation_id, line_no, sku, qty_confirmed, unit_price, promised_date) VALUES (?,?,?,?,?,?)",
                    (confirmation_id, item["line_no"], item["sku"], item["qty_confirmed"], item["unit_price"], item["promised_date"]),
                )
            conn.execute("UPDATE purchase_orders SET status=?, version=? WHERE po_number=?", (new_status, new_version, po_number))
            response_body = {
                "confirmation_id": confirmation_id,
                "po_number": po_number,
                "status": new_status,
                "version": new_version,
                "lines": parsed,
            }
            _store_idempotency(conn, idempotency_key, "POST", path, req_hash, 201, response_body)
            event_id = "evt_" + uuid.uuid4().hex[:16]
            event_payload = {
                "event_id": event_id,
                "type": "po.confirmation_recorded",
                "po_number": po_number,
                "confirmation_id": confirmation_id,
                "email_id": str(body.get("email_id", "")),
                "version": new_version,
                "status": new_status,
                "lines": parsed,
            }
            conn.execute(
                "INSERT INTO events(event_id, type, payload_json, created_at) VALUES (?,?,?,?)",
                (event_id, event_payload["type"], json.dumps(event_payload, ensure_ascii=False), _now()),
            )
            conn.commit()

        webhook = dict(app.state.webhook)
        delivered, error = _deliver_webhook(webhook, event_id, event_payload)
        with db() as conn:
            conn.execute("UPDATE events SET delivered=?, delivery_attempts=delivery_attempts+1, last_error=? WHERE event_id=?",
                         (1 if delivered else 0, error or None, event_id))
            conn.commit()

        late_fault = _take_fault_with_db(app.state.db_path, path, ("commit_then_503",))
        if late_fault:
            return _fault_response(late_fault)
        return JSONResponse(status_code=201, content=response_body)

    @app.get("/purchase-orders/{po_number}/confirmations")
    def list_confirmations(po_number: str) -> JSONResponse:
        with db() as conn:
            rows = conn.execute("SELECT * FROM confirmations WHERE po_number=? ORDER BY created_at, confirmation_id", (po_number,)).fetchall()
            out = []
            for row in rows:
                data = dict(row)
                data["lines"] = [dict(r) for r in conn.execute("SELECT line_no, sku, qty_confirmed, unit_price, promised_date FROM confirmation_lines WHERE confirmation_id=?", (row["confirmation_id"],)).fetchall()]
                out.append(data)
        return JSONResponse(status_code=200, content={"po_number": po_number, "confirmations": out, "count": len(out)})

    @app.post("/_admin/faults")
    async def add_fault(request: Request) -> dict[str, Any]:
        body = await request.json()
        path_contains = str(body.get("path_contains", "/confirmations"))
        mode = str(body.get("mode", "503"))
        count = int(body.get("count", 1))
        with db() as conn:
            conn.execute("INSERT INTO faults(path_contains, mode, remaining) VALUES (?,?,?)", (path_contains, mode, count))
            conn.commit()
        return {"status": "armed", "path_contains": path_contains, "mode": mode, "count": count}

    @app.delete("/_admin/faults")
    def clear_faults() -> dict[str, Any]:
        with _db(app.state.db_path) as conn:
            conn.execute("DELETE FROM faults")
            conn.commit()
        return {"status": "cleared"}

    @app.get("/_admin/state")
    def admin_state() -> dict[str, Any]:
        with _db(app.state.db_path) as conn:
            def n(sql: str) -> int:
                return int(conn.execute(sql).fetchone()[0])
            statuses = {row["status"]: row["n"] for row in conn.execute("SELECT status, COUNT(*) AS n FROM confirmations GROUP BY status").fetchall()}
            return {
                "purchase_orders": n("SELECT COUNT(*) FROM purchase_orders"),
                "confirmations": n("SELECT COUNT(*) FROM confirmations"),
                "confirmations_by_status": statuses,
                "events": n("SELECT COUNT(*) FROM events"),
                "undelivered_events": n("SELECT COUNT(*) FROM events WHERE delivered=0"),
                "faults_pending": n("SELECT COALESCE(SUM(remaining), 0) FROM faults"),
            }

    @app.get("/_admin/events")
    def admin_events() -> dict[str, Any]:
        with _db(app.state.db_path) as conn:
            rows = conn.execute("SELECT * FROM events ORDER BY created_at, event_id").fetchall()
        return {"events": [dict(r) for r in rows]}

    @app.post("/_admin/webhooks/retry")
    def admin_retry_webhooks() -> dict[str, Any]:
        webhook = dict(app.state.webhook)
        delivered = failed = 0
        with _db(app.state.db_path) as conn:
            rows = conn.execute("SELECT * FROM events WHERE delivered=0").fetchall()
        for row in rows:
            ok, error = _deliver_webhook(webhook, row["event_id"], json.loads(row["payload_json"]))
            with _db(app.state.db_path) as conn:
                conn.execute("UPDATE events SET delivered=?, delivery_attempts=delivery_attempts+1, last_error=? WHERE event_id=?",
                             (1 if ok else 0, error or None, row["event_id"]))
                conn.commit()
            delivered += int(ok)
            failed += int(not ok)
        return {"delivered": delivered, "failed": failed}

    return app


def _take_fault_with_db(db_path: str, path: str, modes: tuple[str, ...]) -> Optional[str]:
    with _db(db_path) as conn:
        return _take_fault(conn, path, modes)


# ---------------------------------------------------------------------------
# TMS app
# ---------------------------------------------------------------------------

def create_tms_app(db_path: str | Path) -> FastAPI:
    init_tms_db(db_path)
    app = FastAPI(title="Synthetic TMS", version="0.1.0")
    app.state.db_path = str(db_path)

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "service": "tms"}

    @app.post("/shipments")
    async def create_shipment(request: Request,
                              idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key")) -> JSONResponse:
        path = request.url.path
        if not idempotency_key:
            return JSONResponse(status_code=400, content={"detail": "Idempotency-Key header is required"})
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return JSONResponse(status_code=400, content={"detail": "invalid JSON body"})
        if not isinstance(body, dict):
            return JSONResponse(status_code=400, content={"detail": "JSON object expected"})
        req_hash = _request_hash("POST", path, body)
        fault = _take_fault_with_db(app.state.db_path, path, ("503", "500"))
        if fault:
            return _fault_response(fault)
        po_number = str(body.get("po_number", ""))
        raw_lines = body.get("lines")
        if not po_number or not isinstance(raw_lines, list) or not raw_lines:
            return JSONResponse(status_code=422, content={"detail": "po_number and a non-empty lines list are required"})
        lines: list[dict[str, Any]] = []
        for i, item in enumerate(raw_lines):
            try:
                sku = str(item["sku"]).upper()
                qty = float(item["qty"])
            except (KeyError, TypeError, ValueError):
                return JSONResponse(status_code=422, content={"detail": f"lines[{i}] has missing or invalid fields"})
            if qty <= 0:
                return JSONResponse(status_code=422, content={"detail": f"lines[{i}]: qty must be > 0"})
            lines.append({"sku": sku, "qty": qty, "promised_date": str(item.get("promised_date", ""))})

        with _db(app.state.db_path) as conn:
            replay = _idempotency_replay(conn, idempotency_key, "POST", path, req_hash)
            if replay is not None:
                return replay
            shipment_id = "shp_" + uuid.uuid4().hex[:12]
            conn.execute(
                "INSERT INTO shipments(shipment_id, po_number, supplier_name, email_id, status, created_at) VALUES (?,?,?,?,?,?)",
                (shipment_id, po_number, str(body.get("supplier_name", "")), str(body.get("email_id", "")), "scheduled", _now()),
            )
            for item in lines:
                conn.execute("INSERT INTO shipment_lines(shipment_id, sku, qty, promised_date) VALUES (?,?,?,?)",
                             (shipment_id, item["sku"], item["qty"], item["promised_date"]))
            response_body = {"shipment_id": shipment_id, "po_number": po_number, "status": "scheduled", "lines": lines}
            _store_idempotency(conn, idempotency_key, "POST", path, req_hash, 201, response_body)
            conn.commit()
        return JSONResponse(status_code=201, content=response_body)

    @app.get("/shipments")
    def list_shipments(po_number: Optional[str] = None) -> dict[str, Any]:
        with _db(app.state.db_path) as conn:
            if po_number:
                rows = conn.execute("SELECT * FROM shipments WHERE po_number=? ORDER BY created_at, shipment_id", (po_number,)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM shipments ORDER BY created_at, shipment_id").fetchall()
            out = []
            for row in rows:
                data = dict(row)
                data["lines"] = [dict(r) for r in conn.execute("SELECT sku, qty, promised_date FROM shipment_lines WHERE shipment_id=?", (row["shipment_id"],)).fetchall()]
                out.append(data)
        return {"shipments": out, "count": len(out)}

    @app.post("/_admin/faults")
    async def add_fault(request: Request) -> dict[str, Any]:
        body = await request.json()
        path_contains = str(body.get("path_contains", "/shipments"))
        mode = str(body.get("mode", "503"))
        count = int(body.get("count", 1))
        with _db(app.state.db_path) as conn:
            conn.execute("INSERT INTO faults(path_contains, mode, remaining) VALUES (?,?,?)", (path_contains, mode, count))
            conn.commit()
        return {"status": "armed", "path_contains": path_contains, "mode": mode, "count": count}

    @app.delete("/_admin/faults")
    def clear_faults() -> dict[str, Any]:
        with _db(app.state.db_path) as conn:
            conn.execute("DELETE FROM faults")
            conn.commit()
        return {"status": "cleared"}

    @app.get("/_admin/state")
    def admin_state() -> dict[str, Any]:
        with _db(app.state.db_path) as conn:
            return {
                "shipments": int(conn.execute("SELECT COUNT(*) FROM shipments").fetchone()[0]),
                "faults_pending": int(conn.execute("SELECT COALESCE(SUM(remaining), 0) FROM faults").fetchone()[0]),
            }

    return app


# ---------------------------------------------------------------------------
# Uvicorn factories (used by docker-compose and `poagent serve-mocks`)
# ---------------------------------------------------------------------------

def erp_app_factory() -> FastAPI:
    db_path = os.environ.get("ERP_DB", "./state/erp.db")
    if os.environ.get("ERP_SEED_DEMO", "0") == "1":
        from .corpus import generate_corpus

        seed = int(os.environ.get("ERP_SEED", "20261222"))
        init_erp_db(db_path)
        with _db(db_path) as conn:
            has_pos = conn.execute("SELECT COUNT(*) FROM purchase_orders").fetchone()[0] > 0
        if not has_pos:
            seed_erp(db_path, generate_corpus(seed)["po_seed"])
    webhook = {
        "url": os.environ.get("WEBHOOK_URL") or None,
        "secret": os.environ.get("WEBHOOK_SECRET", ""),
    }
    return create_erp_app(db_path, webhook=webhook)


def tms_app_factory() -> FastAPI:
    return create_tms_app(os.environ.get("TMS_DB", "./state/tms.db"))
