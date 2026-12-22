"""Resilient HTTP clients for the ERP and TMS with idempotency keys, retries and persisted side effects."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

import httpx

from .store import AgentStore

RETRYABLE_STATUS = {429, 500, 502, 503, 504}


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def make_idempotency_key(*parts: Any) -> str:
    """Stable key from semantic parts (never random), so a retry or replay maps to the same operation."""
    joined = "\x1f".join(part if isinstance(part, str) else canonical_json(part) for part in parts)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:40]


@dataclass
class CallResult:
    ok: bool
    status_code: Optional[int]
    data: Optional[dict[str, Any]]
    attempts: int
    error: Optional[str] = None
    status: str = "failed"  # succeeded | failed | dead_letter
    replayed: bool = False
    skipped: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "status_code": self.status_code,
            "data": self.data,
            "attempts": self.attempts,
            "error": self.error,
            "status": self.status,
            "replayed": self.replayed,
            "skipped": self.skipped,
        }


class ResilientClient:
    def __init__(self, base_url: str, *, max_attempts: int = 3, backoff_base: float = 0.02,
                 max_backoff: float = 0.5, timeout: float = 3.0, sleep: Callable[[float], None] = time.sleep,
                 transport: Optional[httpx.BaseTransport] = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.max_attempts = max(1, int(max_attempts))
        self.backoff_base = float(backoff_base)
        self.max_backoff = float(max_backoff)
        self.sleep = sleep
        self._client = httpx.Client(base_url=self.base_url, timeout=timeout, trust_env=False, transport=transport)

    def close(self) -> None:
        self._client.close()

    def get_json(self, path: str, *, attempts: int = 2) -> CallResult:
        last_error: Optional[str] = None
        used = 0
        for attempt in range(1, max(1, attempts) + 1):
            used = attempt
            try:
                response = self._client.get(path)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                if attempt < attempts:
                    self.sleep(min(self.max_backoff, self.backoff_base * (2 ** (attempt - 1))))
                continue
            if 200 <= response.status_code < 300:
                return CallResult(True, response.status_code, _safe_json(response), used, None, "succeeded")
            last_error = f"HTTP {response.status_code}: {response.text[:200]}"
            if response.status_code in RETRYABLE_STATUS and attempt < attempts:
                self.sleep(min(self.max_backoff, self.backoff_base * (2 ** (attempt - 1))))
                continue
            return CallResult(False, response.status_code, _safe_json(response), used, last_error, "failed")
        return CallResult(False, None, None, used, last_error, "failed")

    def call_json(self, *, method: str, path: str, payload: dict[str, Any], idempotency_key: str,
                  target: str, store: Optional[AgentStore] = None, email_id: str = "", run_id: str = "") -> CallResult:
        """Send a mutating request with retries. Never raises for HTTP/transport errors."""
        if store is not None:
            existing = store.get_side_effect(idempotency_key)
            if existing and existing["status"] == "succeeded":
                return CallResult(
                    ok=True,
                    status_code=existing["last_status_code"],
                    data=json.loads(existing["response_json"]) if existing["response_json"] else None,
                    attempts=0,
                    error=None,
                    status="succeeded",
                    replayed=bool(existing["response_json"]),
                    skipped=True,
                )
            store.begin_side_effect(key=idempotency_key, email_id=email_id, run_id=run_id, target=target, request=payload)
            prior = store.get_side_effect(idempotency_key)
            attempts = int(prior["attempts"]) if prior else 0
        else:
            attempts = 0

        headers = {"Idempotency-Key": idempotency_key, "X-Source": "po-confirmation-agent"}
        last_error: Optional[str] = None
        last_status: Optional[int] = None
        last_data: Optional[dict[str, Any]] = None
        retryable_exhausted = False

        for attempt in range(1, self.max_attempts + 1):
            attempts += 1
            last_error = None
            last_status = None
            last_data = None
            try:
                response = self._client.request(method, path, json=payload, headers=headers)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                retryable_exhausted = True
                if attempt < self.max_attempts:
                    self.sleep(min(self.max_backoff, self.backoff_base * (2 ** (attempt - 1))))
                    continue
                break
            last_status = response.status_code
            last_data = _safe_json(response)
            if 200 <= response.status_code < 300:
                if store is not None:
                    store.record_side_effect_attempt(key=idempotency_key, status="succeeded", attempts=attempts,
                                                     last_status_code=last_status, last_error=None, response=last_data)
                return CallResult(True, last_status, last_data, attempts, None, "succeeded",
                                  replayed=response.headers.get("Idempotent-Replayed") == "true")
            last_error = f"HTTP {last_status}: {response.text[:200]}"
            retryable_exhausted = last_status in RETRYABLE_STATUS
            if retryable_exhausted and attempt < self.max_attempts:
                self.sleep(min(self.max_backoff, self.backoff_base * (2 ** (attempt - 1))))
                continue
            break

        final_status = "dead_letter" if retryable_exhausted else "failed"
        if store is not None:
            store.record_side_effect_attempt(key=idempotency_key, status=final_status, attempts=attempts,
                                             last_status_code=last_status, last_error=last_error, response=last_data)
        return CallResult(False, last_status, last_data, attempts, last_error, final_status)


def _safe_json(response: httpx.Response) -> Optional[dict[str, Any]]:
    try:
        data = response.json()
    except ValueError:
        return None
    return data if isinstance(data, dict) else {"data": data}


class ERPClient:
    def __init__(self, base_url: str, store: AgentStore, **kwargs: Any) -> None:
        self.http = ResilientClient(base_url, **kwargs)
        self.store = store

    def close(self) -> None:
        self.http.close()

    def get_po(self, po_number: str) -> CallResult:
        return self.http.get_json(f"/purchase-orders/{po_number}")

    def create_confirmation(self, po_number: str, payload: dict[str, Any], *, idempotency_key: str,
                            email_id: str, run_id: str) -> CallResult:
        return self.http.call_json(
            method="POST",
            path=f"/purchase-orders/{po_number}/confirmations",
            payload=payload,
            idempotency_key=idempotency_key,
            target="erp:confirm",
            store=self.store,
            email_id=email_id,
            run_id=run_id,
        )


class TMSClient:
    def __init__(self, base_url: str, store: AgentStore, **kwargs: Any) -> None:
        self.http = ResilientClient(base_url, **kwargs)
        self.store = store

    def close(self) -> None:
        self.http.close()

    def create_shipment(self, payload: dict[str, Any], *, idempotency_key: str,
                        email_id: str, run_id: str) -> CallResult:
        return self.http.call_json(
            method="POST",
            path="/shipments",
            payload=payload,
            idempotency_key=idempotency_key,
            target="tms:shipment",
            store=self.store,
            email_id=email_id,
            run_id=run_id,
        )
