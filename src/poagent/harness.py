"""Local integration stack: mock ERP + TMS + the agent API on ephemeral ports, with helpers for tests and demo."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Callable, Optional

import httpx

from .api import build_agent, create_agent_app
from .mock_systems import create_erp_app, create_tms_app, seed_erp
from .server import BackgroundServer

DEFAULT_WEBHOOK_SECRET = "local-demo-webhook-secret"


def http_json(method: str, url: str, *, body: Any = None, headers: Optional[dict[str, str]] = None,
              timeout: float = 5.0) -> httpx.Response:
    return httpx.request(method, url, json=body, headers=headers, timeout=timeout, trust_env=False)


class Stack:
    def __init__(self, root: str | Path, po_seed: Optional[list[dict[str, Any]]] = None, *,
                 webhook_secret: str = DEFAULT_WEBHOOK_SECRET, extractor: str = "v1_grounded",
                 max_attempts: int = 3, backoff_base: float = 0.01, max_backoff: float = 0.05,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.webhook_secret = webhook_secret
        self._closed = False

        self.tms_db = str(self.root / "tms.db")
        self.erp_db = str(self.root / "erp.db")
        seed_erp(self.erp_db, po_seed or [])

        self.tms_app = create_tms_app(self.tms_db)
        self.tms_server = BackgroundServer(self.tms_app).start()

        # Bind the ERP socket first so its URL is known, then start it after the agent API is up.
        self.webhook: dict[str, Any] = {"url": None, "secret": webhook_secret}
        self.erp_app = create_erp_app(self.erp_db, webhook=self.webhook)
        self.erp_server = BackgroundServer(self.erp_app)

        self.agent = build_agent(
            self.root / "agent",
            erp_url=self.erp_server.url,
            tms_url=self.tms_server.url,
            extractor=extractor,
            max_attempts=max_attempts,
            backoff_base=backoff_base,
            max_backoff=max_backoff,
            sleep=sleep,
        )
        self.agent_app = create_agent_app(self.agent, webhook_secret=webhook_secret)
        self.agent_server = BackgroundServer(self.agent_app).start()
        self.webhook["url"] = f"{self.agent_server.url}/webhooks/erp"
        self.erp_server.start()

    # ---- URLs -------------------------------------------------------------
    @property
    def erp_url(self) -> str:
        return self.erp_server.url

    @property
    def tms_url(self) -> str:
        return self.tms_server.url

    @property
    def agent_url(self) -> str:
        return self.agent_server.url

    # ---- lifecycle --------------------------------------------------------
    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for server in (self.erp_server, self.agent_server, self.tms_server):
            try:
                server.stop()
            except Exception:  # noqa: BLE001
                pass
        try:
            self.agent.erp.close()
            self.agent.tms.close()
            self.agent.store.close()
        except Exception:  # noqa: BLE001
            pass

    def __enter__(self) -> "Stack":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ---- agent API helpers ------------------------------------------------
    def post_email(self, email: dict[str, Any]) -> dict[str, Any]:
        response = http_json("POST", f"{self.agent_url}/emails", body=email)
        response.raise_for_status()
        return response.json()

    def decide(self, approval_id: str, decision: str, decided_by: str = "ops.manager", note: str = "") -> httpx.Response:
        return http_json("POST", f"{self.agent_url}/approvals/{approval_id}/decision",
                         body={"decision": decision, "decided_by": decided_by, "note": note})

    def pending_approvals(self) -> list[dict[str, Any]]:
        response = http_json("GET", f"{self.agent_url}/approvals?status=pending")
        response.raise_for_status()
        return response.json()["approvals"]

    def retry_failed(self) -> dict[str, Any]:
        response = http_json("POST", f"{self.agent_url}/retries")
        response.raise_for_status()
        return response.json()

    # ---- ERP / TMS helpers ------------------------------------------------
    def arm_fault(self, target: str, mode: str, count: int) -> None:
        if target == "erp":
            url = f"{self.erp_url}/_admin/faults"
            path_contains = "/confirmations"
        else:
            url = f"{self.tms_url}/_admin/faults"
            path_contains = "/shipments"
        response = http_json("POST", url, body={"path_contains": path_contains, "mode": mode, "count": count})
        response.raise_for_status()

    def clear_faults(self, target: str) -> None:
        url = f"{self.erp_url}/_admin/faults" if target == "erp" else f"{self.tms_url}/_admin/faults"
        response = http_json("DELETE", url)
        response.raise_for_status()

    def confirmations(self, po_number: str) -> list[dict[str, Any]]:
        response = http_json("GET", f"{self.erp_url}/purchase-orders/{po_number}/confirmations")
        response.raise_for_status()
        return response.json()["confirmations"]

    def get_po(self, po_number: str) -> Optional[dict[str, Any]]:
        response = http_json("GET", f"{self.erp_url}/purchase-orders/{po_number}")
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()

    def shipments(self, po_number: Optional[str] = None) -> list[dict[str, Any]]:
        url = f"{self.tms_url}/shipments" + (f"?po_number={po_number}" if po_number else "")
        response = http_json("GET", url)
        response.raise_for_status()
        return response.json()["shipments"]

    def erp_state(self) -> dict[str, Any]:
        response = http_json("GET", f"{self.erp_url}/_admin/state")
        response.raise_for_status()
        return response.json()

    def erp_events(self) -> list[dict[str, Any]]:
        response = http_json("GET", f"{self.erp_url}/_admin/events")
        response.raise_for_status()
        return response.json()["events"]
