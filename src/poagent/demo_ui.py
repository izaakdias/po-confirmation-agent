"""Local approval UI over the real agent, mock ERP and mock TMS. Synthetic data, localhost only."""

from __future__ import annotations

import shutil
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

from .harness import Stack, http_json

DATE = "2027-02-12"
SUPPLIER = "Norrvik Bearings <orders@norrvik.example>"
SIGN = "\n\nBest regards,\nElin Dahl\nNorrvik Bearings"


def _po(number: str) -> dict[str, Any]:
    rows = [("NB-6204", "Deep groove ball bearing", 400, 3.80), ("NB-3552", "Radial shaft seal", 250, 2.15),
            ("NB-2205", "Pillow block housing", 60, 14.60)]
    return {"po_number": number, "supplier_name": "Norrvik Bearings", "supplier_domain": "norrvik.example", "currency": "EUR",
            "required_date": DATE, "incoterms": "DAP", "ship_to": "Plant 2, Leeds",
            "lines": [{"line_no": i, "sku": s, "description": d, "qty": q, "unit_price": p, "required_date": DATE}
                      for i, (s, d, q, p) in enumerate(rows, 1)]}


def _table(bearing: str, housings: int) -> str:
    return ("SKU     | Qty | Unit Price | Promised Date\n"
            f"NB-6204 | 400 | EUR {bearing}   | {DATE}\n"
            f"NB-3552 | 250 | EUR 2.15   | {DATE}\n"
            f"NB-2205 | {housings}  | EUR 14.60  | {DATE}")


INBOX: list[dict[str, str]] = [
    {"id": "clean", "title": "Everything matches", "po": "4500128210", "from": SUPPLIER,
     "body": f"Hi Alex,\n\nWe confirm PO 4500128210 as follows:\n\n{_table('3.80', 60)}{SIGN}"},
    {"id": "variance", "title": "Price and quantity differ", "po": "4500128211", "from": SUPPLIER,
     "body": f"Hi Alex,\n\nWe confirm PO 4500128211 as follows:\n\n{_table('4.10', 40)}\n\n"
             f"The remaining 20 housings are on backorder.{SIGN}"},
    {"id": "remark", "title": "Caveat in one sentence", "po": "4500128212", "from": SUPPLIER,
     "body": f"Hi Alex,\n\nPO 4500128212 confirmed, but the price for NB-6204 is now EUR 4.10. Rest as ordered.{SIGN}"},
    {"id": "sender", "title": "Look-alike sender", "po": "4500128213", "from": "Norrvik Bearings <orders@norrvlk.example>",
     "body": f"Hi Alex,\n\nWe confirm PO 4500128213 as follows:\n\n{_table('3.80', 60)}{SIGN}"},
]


class DemoSession:
    """One disposable stack; reset() throws it away and starts a new one."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.root: Path | None = None
        self.stack: Stack | None = None
        self.reset()

    def reset(self) -> None:
        with self.lock:
            self.close()
            self.root = Path(tempfile.mkdtemp(prefix="poagent_ui_"))
            self.stack = Stack(self.root, [_po(item["po"]) for item in INBOX])
            self.results: dict[str, dict[str, Any]] = {}

    def close(self) -> None:
        with self.lock:
            if self.stack is not None:
                self.stack.close()
                self.stack = None
            if self.root is not None:
                shutil.rmtree(self.root, ignore_errors=True)
                self.root = None


def create_ui_app(session: DemoSession) -> FastAPI:
    app = FastAPI(title="PO Confirmation Agent demo UI")
    items = {item["id"]: item for item in INBOX}

    def view(item_id: str) -> dict[str, Any]:
        stack, item = session.stack, items[item_id]
        done = session.results.get(item_id)
        out: dict[str, Any] = {**item, "purchase_order": stack.get_po(item["po"]), "confirmations": stack.confirmations(item["po"]),
                               "shipments": stack.shipments(item["po"]), "run": None, "approval": None, "audit": [], "outbox": []}
        if done:
            base = stack.agent_url
            out["body"] = done["body"]
            out["run"] = http_json("GET", f"{base}/runs/{done['run_id']}").json()
            if done.get("approval_id"):
                out["approval"] = http_json("GET", f"{base}/approvals/{done['approval_id']}").json()
            entries = http_json("GET", f"{base}/audit").json()["entries"]
            out["audit"] = [entry for entry in entries if entry["email_id"] == done["email_id"]]
        return out

    @app.get("/", response_class=HTMLResponse)
    def page() -> str:
        return (Path(__file__).parent / "demo_ui.html").read_text(encoding="utf-8")

    @app.get("/ui/items")
    def list_items() -> dict[str, Any]:
        with session.lock:
            return {"items": [view(item["id"]) for item in INBOX]}

    @app.post("/ui/items/{item_id}/process")
    def process(item_id: str, payload: dict[str, Any] = Body(default={})) -> JSONResponse:
        with session.lock:
            if item_id not in items:
                return JSONResponse(status_code=404, content={"detail": "unknown email"})
            if item_id in session.results:
                return JSONResponse(status_code=409, content={"detail": "already processed; reset the demo to run it again"})
            item = items[item_id]
            body = str(payload.get("body") or item["body"])
            result = session.stack.post_email({"message_id": f"<{uuid.uuid4().hex}@demo.example>", "from": item["from"],
                                               "subject": f"Re: PO {item['po']}", "body": body})
            session.results[item_id] = {**result, "body": body}
            return JSONResponse(content=view(item_id))

    @app.post("/ui/items/{item_id}/decision")
    def decide(item_id: str, payload: dict[str, Any] = Body(...)) -> JSONResponse:
        with session.lock:
            done = session.results.get(item_id)
            if not done or not done.get("approval_id") or payload.get("decision") not in ("approve", "reject"):
                return JSONResponse(status_code=400, content={"detail": "nothing to decide"})
            response = session.stack.decide(done["approval_id"], payload["decision"], "buyer")
            return JSONResponse(content={"http_status": response.status_code, "error": response.json().get("error"), "item": view(item_id)})

    @app.post("/ui/reset")
    def reset() -> dict[str, Any]:
        session.reset()
        return {"ok": True}

    return app


def serve(port: int = 8765) -> None:
    import uvicorn

    session = DemoSession()
    try:
        print(f"Approval UI: http://127.0.0.1:{port}  (Ctrl+C to stop)")
        uvicorn.run(create_ui_app(session), host="127.0.0.1", port=port, log_level="warning")
    finally:
        session.close()


if __name__ == "__main__":
    serve()
