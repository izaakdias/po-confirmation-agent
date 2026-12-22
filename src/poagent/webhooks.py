"""HMAC-SHA256 signing and verification for ERP/TMS webhooks."""

from __future__ import annotations

import hashlib
import hmac
import time

SIGNATURE_HEADER = "X-Webhook-Signature"
TIMESTAMP_HEADER = "X-Webhook-Timestamp"
EVENT_ID_HEADER = "X-Webhook-Id"
DEFAULT_TOLERANCE_SECONDS = 300


def sign_webhook(secret: str, timestamp: str, body: bytes) -> str:
    """Signature over '<timestamp>.<raw body>' so a captured body cannot be re-dated."""
    digest = hmac.new(secret.encode("utf-8"), timestamp.encode("utf-8") + b"." + body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_webhook_signature(secret: str, timestamp: str, body: bytes, signature: str,
                             *, now: float | None = None, tolerance: int = DEFAULT_TOLERANCE_SECONDS) -> tuple[bool, str]:
    """Return (ok, reason). Rejects missing headers, stale timestamps and tampered bodies."""
    if not secret:
        return False, "webhook secret not configured"
    if not signature or not timestamp:
        return False, "missing signature or timestamp"
    if not signature.startswith("sha256="):
        return False, "unsupported signature scheme"
    try:
        ts_value = int(timestamp)
    except (TypeError, ValueError):
        return False, "invalid timestamp"
    current = time.time() if now is None else now
    if abs(current - ts_value) > tolerance:
        return False, "timestamp outside tolerance"
    expected = sign_webhook(secret, timestamp, body)
    if not hmac.compare_digest(expected, signature):
        return False, "signature mismatch"
    return True, "ok"
