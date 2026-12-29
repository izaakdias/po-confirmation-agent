"""Reconciliation against the ERP purchase order and fail-closed decision policy."""

from __future__ import annotations

import datetime as _dt
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

from .email_intake import sender_domain
from .models import (
    DATE_GRACE_DAYS,
    PRICE_TOLERANCE_PCT,
    REASON_LABELS,
    REASON_SEVERITY,
    ExtractedLine,
    Extraction,
    PurchaseOrder,
    primary_reason,
)


@dataclass
class PolicyDecision:
    decision: str  # auto_confirm | needs_approval | ignore
    reasons: list[str] = field(default_factory=list)
    primary_reason: Optional[str] = None
    proposed_action: dict[str, Any] = field(default_factory=dict)
    summary: str = ""
    confirmation_lines: list[dict[str, Any]] = field(default_factory=list)
    outliers: list[dict[str, Any]] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _sorted_reasons(reasons: list[str]) -> list[str]:
    return sorted(set(reasons), key=lambda r: (-REASON_SEVERITY.get(r, 10), r))


def _confirm_line(line: ExtractedLine, line_no: int, po_qty: float, po_price: float,
                  required_date: str, sku: Optional[str] = None) -> dict[str, Any]:
    return {
        "line_no": int(line_no),
        "sku": (sku or line.sku).upper(),
        "qty_confirmed": float(line.qty),
        "unit_price": round(float(line.unit_price), 2),
        "promised_date": line.promised_date or required_date,
        "po_qty": float(po_qty),
        "po_unit_price": round(float(po_price), 2),
        "po_required_date": required_date,
    }


def _erp_line(line: dict[str, Any]) -> dict[str, Any]:
    return {
        "line_no": line["line_no"],
        "sku": line["sku"],
        "qty_confirmed": line["qty_confirmed"],
        "unit_price": line["unit_price"],
        "promised_date": line["promised_date"],
    }


def _manual(decision: str, reasons: list[str], summary: str, po_number: Optional[str] = None,
            details: Optional[dict[str, Any]] = None) -> PolicyDecision:
    reasons_sorted = _sorted_reasons(reasons)
    return PolicyDecision(
        decision=decision,
        reasons=reasons_sorted,
        primary_reason=primary_reason(reasons_sorted),
        proposed_action={"type": "manual_review", "po_number": po_number, "steps": ["Procurement reviews the email and replies manually."]},
        summary=summary,
        details=details or {},
    )


def _held_for_remarks(extraction: Extraction, po_number: str) -> PolicyDecision:
    return _manual("needs_approval", ["unreconciled_remark"],
                   f"PO {po_number} looks confirmed, but the supplier also wrote: \"{extraction.remarks[0]}\"", po_number,
                   {"remarks": list(extraction.remarks)})


def evaluate_policy(extraction: Extraction, po: Optional[PurchaseOrder], email: dict[str, Any],
                    erp_error: bool = False) -> PolicyDecision:
    """Turn an extraction plus the ERP PO into a decision with explicit reason codes."""
    intent = extraction.intent
    if intent == "non_actionable":
        return PolicyDecision(decision="ignore", reasons=[], primary_reason=None, proposed_action={"type": "archive"},
                              summary="Ignored: auto-reply, newsletter or other non-actionable message.")

    if not extraction.po_numbers:
        return _manual("needs_approval", ["no_po_reference"], "No PO reference found in the email; needs a human to route it.")
    if len(extraction.po_numbers) > 1:
        return _manual("needs_approval", ["multiple_pos"],
                       f"Email references {len(extraction.po_numbers)} POs ({', '.join(extraction.po_numbers)}); split and review manually.")
    po_number = extraction.po_numbers[0]
    if erp_error:
        return _manual("needs_approval", ["erp_unavailable"], f"Could not load PO {po_number} from the ERP; retry or review manually.", po_number)
    if po is None:
        return _manual("needs_approval", ["unknown_po"], f"PO {po_number} was not found in the ERP; nothing was written.", po_number)
    if sender_domain(str(email.get("from", ""))) != po.supplier_domain.lower():
        return _manual("needs_approval", ["supplier_mismatch"],
                       f"Sender domain does not match the supplier on PO {po_number} ({po.supplier_name}); nothing was written.", po_number)
    if extraction.ungrounded:
        return _manual("needs_approval", ["ungrounded"],
                       f"Extracted values for PO {po_number} failed evidence verification; nothing was written.", po_number)
    if intent == "reject":
        return _manual("needs_approval", ["supplier_rejected"], f"Supplier declined PO {po_number}; procurement must decide how to respond.", po_number)
    if intent == "change_request":
        return _manual("needs_approval", ["supplier_change_request"],
                       f"Supplier asks to change terms on PO {po_number} before confirming; procurement must approve or decline.", po_number)
    if intent == "question":
        return _manual("needs_approval", ["supplier_question"], f"Supplier has a question about PO {po_number} before confirming.", po_number)
    if intent != "confirm":
        return _manual("needs_approval", ["ambiguous_intent"], f"Intent for PO {po_number} is not clearly a confirmation.", po_number)

    # --- confirmation path ------------------------------------------------
    if extraction.full_confirmation and not extraction.lines:
        if extraction.remarks:
            return _held_for_remarks(extraction, po_number)
        lines = [
            {
                "line_no": line.line_no,
                "sku": line.sku,
                "qty_confirmed": float(line.qty),
                "unit_price": round(float(line.unit_price), 2),
                "promised_date": line.required_date or po.required_date,
                "po_qty": float(line.qty),
                "po_unit_price": round(float(line.unit_price), 2),
                "po_required_date": line.required_date,
            }
            for line in sorted(po.lines, key=lambda x: x.line_no)
        ]
        action = {"type": "confirm_in_full", "po_number": po.po_number, "lines": [_erp_line(x) for x in lines]}
        return PolicyDecision(
            decision="auto_confirm",
            reasons=[],
            primary_reason=None,
            proposed_action=action,
            summary=f"PO {po.po_number} confirmed in full by the supplier at PO terms ({len(lines)} lines).",
            confirmation_lines=lines,
        )

    if not extraction.lines:
        return _manual("needs_approval", ["ambiguous_intent"],
                       f"Supplier mentions PO {po_number} but neither restates lines nor confirms in full.", po_number)

    po_by_sku = {line.sku.upper(): line for line in po.lines}
    issues: list[str] = []
    variances: list[dict[str, Any]] = []
    outliers: list[dict[str, Any]] = []
    mapped: list[tuple[ExtractedLine, Any]] = []
    seen_skus: set[str] = set()
    unknown_skus: list[str] = []
    currency_mismatch = bool(extraction.currency) and extraction.currency.upper() != po.currency.upper()

    for line in extraction.lines:
        sku = line.sku.upper()
        if sku in seen_skus:
            issues.append("duplicate_line")
            variances.append({"code": "duplicate_line", "sku": sku, "detail": "SKU listed more than once"})
            continue
        seen_skus.add(sku)
        if sku not in po_by_sku:
            unknown_skus.append(sku)
            outliers.append(line.to_dict())
            continue
        po_line = po_by_sku[sku]
        mapped.append((line, po_line))

    missing = [line.sku for line in po.lines if line.sku.upper() not in seen_skus]
    if unknown_skus:
        issues.append("substitution")
        for sku in unknown_skus:
            variances.append({"code": "substitution", "sku": sku, "detail": f"{sku} is not on PO {po.po_number}"})
    elif missing:
        issues.append("missing_lines")
        for sku in missing:
            variances.append({"code": "missing_lines", "sku": sku, "detail": f"PO line {sku} is not confirmed in the email"})

    if currency_mismatch:
        issues.append("currency_mismatch")
        variances.append({
            "code": "currency_mismatch",
            "detail": f"email quotes {extraction.currency.upper()} but PO {po.po_number} is in {po.currency.upper()}",
        })

    confirmation_lines: list[dict[str, Any]] = []
    for line, po_line in mapped:
        confirmation_lines.append(
            _confirm_line(line, po_line.line_no, po_line.qty, po_line.unit_price, po_line.required_date)
        )
        if currency_mismatch:
            continue  # price comparison is meaningless across currencies
        if abs(line.qty - po_line.qty) > 1e-6:
            direction = "short" if line.qty < po_line.qty else "over"
            issues.append("qty_variance")
            detail = (
                f"confirmed {line.qty:g} vs ordered {po_line.qty:g} ({direction}"
                + (", backorder mentioned" if "backorder" in extraction.notes else "") + ")"
            )
            variances.append({"code": "qty_variance", "sku": po_line.sku, "detail": detail})
        delta_pct = (line.unit_price - po_line.unit_price) / po_line.unit_price * 100 if po_line.unit_price else 0.0
        if abs(delta_pct) > PRICE_TOLERANCE_PCT + 1e-9:
            issues.append("price_variance")
            variances.append({
                "code": "price_variance",
                "sku": po_line.sku,
                "detail": f"quoted {po.currency} {line.unit_price:,.2f} vs PO {po.currency} {po_line.unit_price:,.2f} ({delta_pct:+.1f}%)",
            })
        if line.promised_date and po_line.required_date:
            late_days = (_dt.date.fromisoformat(line.promised_date) - _dt.date.fromisoformat(po_line.required_date)).days
            if late_days > DATE_GRACE_DAYS:
                issues.append("date_slip")
                variances.append({
                    "code": "date_slip",
                    "sku": po_line.sku,
                    "detail": f"promised {line.promised_date} vs required {po_line.required_date} (+{late_days} days)",
                })

    issues_sorted = _sorted_reasons(issues)
    if not issues_sorted:
        if extraction.remarks:
            return _held_for_remarks(extraction, po_number)
        clean_lines = [_erp_line(x) for x in confirmation_lines]
        action = {"type": "confirm", "po_number": po.po_number, "lines": clean_lines}
        return PolicyDecision(
            decision="auto_confirm",
            reasons=[],
            primary_reason=None,
            proposed_action=action,
            summary=f"PO {po.po_number} confirmed by {po.supplier_name}: {len(clean_lines)} lines match the PO within tolerance.",
            confirmation_lines=confirmation_lines,
        )

    primary = primary_reason(issues_sorted)
    can_auto_execute = (
        not currency_mismatch
        and "substitution" not in issues_sorted
        and "duplicate_line" not in issues_sorted
        and "missing_lines" not in issues_sorted
        and bool(confirmation_lines)
    )
    if can_auto_execute:
        proposed: dict[str, Any] = {
            "type": "confirm_with_variances",
            "po_number": po.po_number,
            "lines": [_erp_line(x) for x in confirmation_lines],
            "variances": variances,
        }
    else:
        proposed = {
            "type": "manual_review",
            "po_number": po.po_number,
            "steps": ["Procurement reviews the supplier offer against the PO and replies manually."],
            "variances": variances,
        }
    label = REASON_LABELS.get(primary or "", primary or "review")
    summary = f"PO {po.po_number} needs approval — {label}." + (f" {variances[0]['detail']}." if variances else "")
    return PolicyDecision(
        decision="needs_approval",
        reasons=issues_sorted,
        primary_reason=primary,
        proposed_action=proposed,
        summary=summary,
        confirmation_lines=confirmation_lines if can_auto_execute else [],
        outliers=outliers,
        details={"variances": variances},
    )
