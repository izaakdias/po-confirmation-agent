"""FastAPI surface for the PO confirmation agent: email intake, approvals, retries, webhooks, metrics."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Callable, Literal, Optional

from fastapi import Body, FastAPI, Header, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from .agent import POAgent
from .integrations import ERPClient, TMSClient
from .store import AgentStore
from .webhooks import EVENT_ID_HEADER, SIGNATURE_HEADER, TIMESTAMP_HEADER, verify_webhook_signature


class DecisionIn(BaseModel):
    decision: Literal["approve", "reject"]
    decided_by: str
    note: str = ""


def build_agent(state_dir: str | Path, *, erp_url: str, tms_url: str, extractor: str = "v1_grounded",
                max_attempts: int = 3, backoff_base: float = 0.02, max_backoff: float = 0.5,
                timeout: float = 3.0, sleep: Callable[[float], None] = time.sleep,
                clock: Callable[[], float] = time.time) -> POAgent:
    state = Path(state_dir)
    state.mkdir(parents=True, exist_ok=True)
    store = AgentStore(state / "agent.db")
    common = {"max_attempts": max_attempts, "backoff_base": backoff_base, "max_backoff": max_backoff,
              "timeout": timeout, "sleep": sleep}
    erp = ERPClient(erp_url, store, **common)
    tms = TMSClient(tms_url, store, **common)
    return POAgent(store, erp, tms, extractor=extractor, clock=clock)


def create_agent_app(agent: POAgent, *, webhook_secret: str = "", clock: Callable[[], float] = time.time) -> FastAPI:
    app = FastAPI(title="PO Confirmation Agent", version="0.1.0")
    app.state.agent = agent
    app.state.webhook_secret = webhook_secret
    app.state.clock = clock

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "service": "po-confirmation-agent", "extractor": agent.extractor}

    @app.post("/emails")
    def post_email(payload: dict[str, Any] = Body(...)) -> JSONResponse:
        if not payload.get("from") or not payload.get("subject"):
            return JSONResponse(status_code=400, content={"detail": "'from' and 'subject' are required"})
        if not payload.get("body") and not payload.get("body_html") and not payload.get("attachments"):
            return JSONResponse(status_code=400, content={"detail": "email has no body, body_html or attachments"})
        result = agent.process_email(payload)
        return JSONResponse(status_code=200, content=result)

    @app.get("/approvals")
    def list_approvals(status: Optional[str] = Query(default=None)) -> dict[str, Any]:
        approvals = agent.store.list_approvals(status=status)
        return {"approvals": approvals, "count": len(approvals)}

    @app.get("/approvals/{approval_id}")
    def get_approval(approval_id: str) -> JSONResponse:
        approval = agent.store.get_approval(approval_id)
        if approval is None:
            return JSONResponse(status_code=404, content={"detail": "approval not found"})
        return JSONResponse(status_code=200, content=approval)

    @app.post("/approvals/{approval_id}/decision")
    def decide_approval(approval_id: str, body: DecisionIn) -> JSONResponse:
        if not body.decided_by.strip():
            return JSONResponse(status_code=422, content={"detail": "decided_by is required"})
        result = agent.decide(approval_id, body.decision == "approve", body.decided_by.strip(), body.note)
        http_status = int(result.pop("http_status", 200 if result.get("ok") else 400))
        if http_status == 200 and result.get("approval"):
            result["approval"] = agent.store.get_approval(approval_id) or result["approval"]
        return JSONResponse(status_code=http_status, content=result)

    @app.post("/retries")
    def retry_failed() -> dict[str, Any]:
        return agent.retry_failed()

    @app.post("/webhooks/erp")
    async def erp_webhook(request: Request,
                          signature: Optional[str] = Header(default=None, alias=SIGNATURE_HEADER),
                          timestamp: Optional[str] = Header(default=None, alias=TIMESTAMP_HEADER),
                          event_id_header: Optional[str] = Header(default=None, alias=EVENT_ID_HEADER)) -> JSONResponse:
        raw = await request.body()
        ok, reason = verify_webhook_signature(app.state.webhook_secret, timestamp or "", raw, signature or "", now=app.state.clock())
        if not ok:
            agent.record_rejected_webhook(reason)
            return JSONResponse(status_code=401, content={"detail": "invalid webhook signature", "reason": reason})
        try:
            event = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            agent.record_rejected_webhook("invalid JSON body")
            return JSONResponse(status_code=400, content={"detail": "invalid JSON body"})
        if not isinstance(event, dict):
            return JSONResponse(status_code=400, content={"detail": "JSON object expected"})
        if not event.get("event_id") and event_id_header:
            event["event_id"] = event_id_header
        result = agent.handle_webhook_event(event)
        if result.get("status") == "invalid":
            return JSONResponse(status_code=400, content=result)
        return JSONResponse(status_code=200, content=result)

    @app.get("/runs")
    def list_runs(status: Optional[str] = Query(default=None), limit: int = Query(default=200, ge=1, le=1000)) -> dict[str, Any]:
        runs = agent.store.list_runs(status=status, limit=limit)
        return {"runs": runs, "count": len(runs)}

    @app.get("/runs/{run_id}")
    def get_run(run_id: str) -> JSONResponse:
        run = agent.store.get_run(run_id)
        if run is None:
            return JSONResponse(status_code=404, content={"detail": "run not found"})
        return JSONResponse(status_code=200, content=run)

    @app.get("/outbox")
    def list_outbox(email_id: Optional[str] = Query(default=None)) -> dict[str, Any]:
        messages = agent.store.list_outbox(email_id)
        return {"messages": messages, "count": len(messages)}

    @app.get("/audit")
    def list_audit(email_id: Optional[str] = Query(default=None), limit: int = Query(default=200, ge=1, le=2000)) -> dict[str, Any]:
        entries = agent.store.list_audit(email_id, limit)
        return {"entries": entries, "count": len(entries)}

    @app.get("/metrics")
    def metrics() -> dict[str, Any]:
        return agent.store.metrics()

    return app


def agent_app_factory() -> FastAPI:
    """Uvicorn factory used by docker-compose and `poagent serve`."""
    state_dir = os.environ.get("POAGENT_STATE_DIR", "./state/agent")
    agent = build_agent(
        state_dir,
        erp_url=os.environ.get("ERP_URL", "http://127.0.0.1:8100"),
        tms_url=os.environ.get("TMS_URL", "http://127.0.0.1:8101"),
        extractor=os.environ.get("POAGENT_EXTRACTOR", "v1_grounded"),
        max_attempts=int(os.environ.get("POAGENT_MAX_ATTEMPTS", "3")),
        backoff_base=float(os.environ.get("POAGENT_BACKOFF_BASE", "0.05")),
    )
    return create_agent_app(agent, webhook_secret=os.environ.get("WEBHOOK_SECRET", ""))
