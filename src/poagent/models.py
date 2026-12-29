"""Core data models shared by intake, extraction, policy, integrations and evals."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Optional

DECISIONS = ("auto_confirm", "needs_approval", "ignore")

# Reason codes, highest severity first. The primary reason of a run is the
# highest-severity code in its reason list; the table drives approval routing.
REASON_SEVERITY: dict[str, int] = {
    "erp_unavailable": 99,
    "supplier_mismatch": 96,
    "unknown_po": 95,
    "ungrounded": 94,
    "multiple_pos": 92,
    "no_po_reference": 90,
    "currency_mismatch": 85,
    "substitution": 80,
    "supplier_rejected": 76,
    "supplier_change_request": 75,
    "qty_variance": 70,
    "duplicate_line": 68,
    "missing_lines": 66,
    "price_variance": 60,
    "ambiguous_intent": 58,
    "unreconciled_remark": 57,
    "supplier_question": 55,
    "date_slip": 50,
    "non_actionable": 0,
}

REASON_LABELS: dict[str, str] = {
    "erp_unavailable": "ERP lookup failed",
    "supplier_mismatch": "Sender is not the PO's supplier",
    "unknown_po": "PO not found in ERP",
    "ungrounded": "Extracted value has no verified evidence",
    "multiple_pos": "Email references more than one PO",
    "no_po_reference": "No PO reference found",
    "currency_mismatch": "Quoted currency differs from the PO currency",
    "substitution": "Supplier offers a different SKU",
    "supplier_rejected": "Supplier declined the PO",
    "supplier_change_request": "Supplier asks to change commercial terms",
    "qty_variance": "Confirmed quantity differs from the PO",
    "duplicate_line": "Same SKU listed more than once",
    "missing_lines": "Some PO lines are not confirmed",
    "price_variance": "Quoted unit price differs from the PO",
    "ambiguous_intent": "Intent is not clearly a confirmation",
    "unreconciled_remark": "Supplier wrote something the agent could not reconcile",
    "supplier_question": "Supplier asks a question before confirming",
    "date_slip": "Promised date is later than required",
    "non_actionable": "Auto-reply, newsletter or other non-actionable message",
}

# Tolerance policy (documented in the README):
PRICE_TOLERANCE_PCT = 0.5   # relative difference from the PO unit price
DATE_GRACE_DAYS = 2         # days after the PO required date still accepted


def primary_reason(reasons: list[str]) -> Optional[str]:
    """Return the highest-severity reason code, or None for an empty list."""
    if not reasons:
        return None
    return max(reasons, key=lambda r: (REASON_SEVERITY.get(r, 10), r))


@dataclass
class Evidence:
    """A snippet that grounds an extracted value in its source."""

    snippet: str
    source: str = "body"  # "body" | "attachment:<filename>" | "po_terms"
    verified: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Evidence":
        return cls(
            snippet=str(data.get("snippet", "")),
            source=str(data.get("source", "body")),
            verified=bool(data.get("verified", False)),
        )


@dataclass
class ExtractedLine:
    sku: str
    qty: float
    unit_price: float
    promised_date: str = ""
    currency: str = ""
    description: str = ""
    evidence: Optional[Evidence] = None

    def key_tuple(self) -> tuple[str, float, float, str]:
        return (self.sku.upper(), round(float(self.qty), 2), round(float(self.unit_price), 2), self.promised_date)

    def to_dict(self) -> dict[str, Any]:
        data = {
            "sku": self.sku,
            "qty": self.qty,
            "unit_price": self.unit_price,
            "promised_date": self.promised_date,
            "currency": self.currency,
            "description": self.description,
        }
        if self.evidence is not None:
            data["evidence"] = self.evidence.to_dict()
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ExtractedLine":
        ev = data.get("evidence")
        return cls(
            sku=str(data.get("sku", "")).upper(),
            qty=float(data.get("qty", 0)),
            unit_price=float(data.get("unit_price", 0)),
            promised_date=str(data.get("promised_date", "") or ""),
            currency=str(data.get("currency", "") or "").upper(),
            description=str(data.get("description", "") or ""),
            evidence=Evidence.from_dict(ev) if ev else None,
        )


@dataclass
class Extraction:
    """Output of an extractor for one email."""

    extractor: str
    po_numbers: list[str] = field(default_factory=list)
    intent: str = "ambiguous"
    full_confirmation: bool = False
    lines: list[ExtractedLine] = field(default_factory=list)
    currency: str = ""
    evidence: list[Evidence] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    # Whatever the extractor could not account for. Any remark blocks auto-confirmation.
    remarks: list[str] = field(default_factory=list)
    ungrounded: bool = False

    @property
    def po_number(self) -> Optional[str]:
        return self.po_numbers[0] if len(self.po_numbers) == 1 else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "extractor": self.extractor,
            "po_numbers": list(self.po_numbers),
            "intent": self.intent,
            "full_confirmation": self.full_confirmation,
            "lines": [line.to_dict() for line in self.lines],
            "currency": self.currency,
            "evidence": [ev.to_dict() for ev in self.evidence],
            "notes": list(self.notes),
            "remarks": list(self.remarks),
            "ungrounded": self.ungrounded,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Extraction":
        return cls(
            extractor=str(data.get("extractor", "")),
            po_numbers=[str(p) for p in data.get("po_numbers", [])],
            intent=str(data.get("intent", "ambiguous")),
            full_confirmation=bool(data.get("full_confirmation", False)),
            lines=[ExtractedLine.from_dict(x) for x in data.get("lines", [])],
            currency=str(data.get("currency", "") or "").upper(),
            evidence=[Evidence.from_dict(x) for x in data.get("evidence", [])],
            notes=[str(n) for n in data.get("notes", [])],
            remarks=[str(n) for n in data.get("remarks", [])],
            ungrounded=bool(data.get("ungrounded", False)),
        )


@dataclass
class POLine:
    line_no: int
    sku: str
    description: str
    qty: float
    unit_price: float
    uom: str = "EA"
    required_date: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "POLine":
        return cls(
            line_no=int(data["line_no"]),
            sku=str(data["sku"]).upper(),
            description=str(data.get("description", "")),
            qty=float(data["qty"]),
            unit_price=float(data["unit_price"]),
            uom=str(data.get("uom", "EA")),
            required_date=str(data.get("required_date", "")),
        )


@dataclass
class PurchaseOrder:
    po_number: str
    supplier_name: str
    supplier_domain: str
    currency: str
    required_date: str
    lines: list[POLine] = field(default_factory=list)
    incoterms: str = "DAP"
    ship_to: str = ""
    status: str = "open"
    version: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "po_number": self.po_number,
            "supplier_name": self.supplier_name,
            "supplier_domain": self.supplier_domain,
            "currency": self.currency,
            "required_date": self.required_date,
            "incoterms": self.incoterms,
            "ship_to": self.ship_to,
            "status": self.status,
            "version": self.version,
            "lines": [line.to_dict() for line in self.lines],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PurchaseOrder":
        return cls(
            po_number=str(data["po_number"]),
            supplier_name=str(data["supplier_name"]),
            supplier_domain=str(data["supplier_domain"]),
            currency=str(data["currency"]),
            required_date=str(data.get("required_date", "")),
            lines=[POLine.from_dict(x) for x in data.get("lines", [])],
            incoterms=str(data.get("incoterms", "DAP")),
            ship_to=str(data.get("ship_to", "")),
            status=str(data.get("status", "open")),
            version=int(data.get("version", 1)),
        )
