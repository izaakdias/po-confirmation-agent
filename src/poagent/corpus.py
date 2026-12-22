"""Deterministic synthetic corpus of supplier emails, golden labels and ERP seed POs.

Everything here is fake: `.example` domains, invented companies, products and
prices. Regenerating with the same seed produces identical output.
"""

from __future__ import annotations

import csv
import datetime as _dt
import io
import json
import random
from pathlib import Path
from typing import Any

from .models import POLine, PurchaseOrder

DEFAULT_SEED = 20261222

BUYER_NAME = "Alex Morgan"
BUYER_EMAIL = "purchasing@acme-industrial.example"
BUYER_COMPANY = "Acme Industrial Manufacturing"
SHIP_TO = [
    "Plant 2, 1400 Foundry Road, Columbus, OH 43228",
    "Warehouse B, 88 Dock Street, Harrisburg, PA 17104",
    "Plant 1, 2150 River Road, Louisville, KY 40206",
]
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

SUPPLIERS: list[dict[str, Any]] = [
    {
        "name": "Kestrel Components GmbH",
        "domain": "kestrel-components.example",
        "currency": "EUR",
        "contact": "Lena Hoffmann",
        "prefix": "KX",
        "catalog": [
            ("Stainless M8 hex bolt, 50 mm", 0.42, "EA"),
            ("Zinc-plated M10 washer, DIN 125", 0.08, "EA"),
            ("Hex nut M8, DIN 934, A2", 0.11, "EA"),
            ("Socket head cap screw M6 x 40", 0.27, "EA"),
            ("Spring lock washer M12", 0.06, "EA"),
            ("Threaded rod M10, 1 m", 3.85, "EA"),
        ],
    },
    {
        "name": "Northwind Metals Ltd",
        "domain": "northwind-metals.example",
        "currency": "USD",
        "contact": "Owen Pratt",
        "prefix": "NW",
        "catalog": [
            ("6061-T6 aluminium sheet, 2 mm", 14.80, "EA"),
            ("304 stainless steel round bar, 12 mm", 6.45, "EA"),
            ("Copper busbar, 20 x 3 mm", 18.20, "EA"),
            ("Galvanized steel angle, 40 x 40 mm", 9.10, "EA"),
            ("Brass rod, 10 mm", 11.35, "EA"),
            ("Cold-rolled steel coil, 1.5 mm", 7.90, "EA"),
        ],
    },
    {
        "name": "Halcyon Polymers SA",
        "domain": "halcyon-polymers.example",
        "currency": "EUR",
        "contact": "Marta Ruiz",
        "prefix": "HP",
        "catalog": [
            ("LDPE film roll, 500 mm x 200 m", 24.50, "RL"),
            ("HDPE granulate, natural", 1.35, "KG"),
            ("Polypropylene sheet, 3 mm", 12.40, "EA"),
            ("PET film, 250 mm x 100 m", 18.75, "RL"),
            ("Nylon rod, 25 mm", 9.60, "EA"),
            ("PVC profile, 20 x 20 mm", 2.15, "M"),
        ],
    },
    {
        "name": "Tidewater Industrial Supply",
        "domain": "tidewater-industrial.example",
        "currency": "USD",
        "contact": "Dana Whitfield",
        "prefix": "TW",
        "catalog": [
            ("Hydraulic hose, 3/8 in, 10 m", 34.90, "EA"),
            ("Ball bearing 6205-2RS", 8.25, "EA"),
            ("V-belt A42", 6.40, "EA"),
            ("Air filter cartridge, 20 in", 15.60, "EA"),
            ("Safety gloves, cut level D", 4.75, "EA"),
            ("Bearing grease, 400 g", 11.20, "EA"),
        ],
    },
    {
        "name": "Meridian Precision Tools",
        "domain": "meridian-tools.example",
        "currency": "USD",
        "contact": "Sven Keller",
        "prefix": "MP",
        "catalog": [
            ("Carbide end mill, 6 mm, 4-flute", 28.50, "EA"),
            ("CNMG insert, 432 grade", 9.80, "EA"),
            ("Drill bit set, cobalt, 19 pcs", 64.00, "EA"),
            ("ER32 collet, 8 mm", 17.30, "EA"),
            ("Digital caliper, 150 mm", 42.90, "EA"),
            ("Tap M8 x 1.25, HSS", 13.75, "EA"),
        ],
    },
    {
        "name": "Orbis Hydraulics BV",
        "domain": "orbis-hydraulics.example",
        "currency": "EUR",
        "contact": "Joost van Dijk",
        "prefix": "OB",
        "catalog": [
            ("Hydraulic cylinder 50/30 x 200", 128.40, "EA"),
            ("Solenoid valve 4/2, 24 VDC", 46.20, "EA"),
            ("Hydraulic filter element 10 um", 22.60, "EA"),
            ("Gear pump 8 cc/rev", 88.15, "EA"),
            ("Pressure gauge 0-250 bar", 19.40, "EA"),
            ("Steel fitting 1/2 in BSP", 3.35, "EA"),
        ],
    },
]

SCENARIOS = [
    "clean_confirm",
    "clean_confirm_full",
    "clean_confirm_csv",
    "clean_confirm_thread",
    "price_variance",
    "qty_short",
    "date_slip",
    "substitution",
    "supplier_changes",
    "currency_mismatch",
    "unknown_po",
    "supplier_mismatch",
    "supplier_question",
    "multi_po",
    "non_actionable",
]

# Duplicate deliveries appended after the scenario emails (same Message-ID).
DUPLICATE_TARGETS = [("clean_confirm", 2), ("clean_confirm_csv", 4), ("clean_confirm_full", 2)]


def _fmt_date(iso: str, style: str = "iso") -> str:
    day = _dt.date.fromisoformat(iso)
    if style == "dmy":
        return f"{day.day} {MONTHS[day.month - 1]} {day.year}"
    return iso


def _shift(iso: str, days: int) -> str:
    return (_dt.date.fromisoformat(iso) + _dt.timedelta(days=days)).isoformat()


def _money(amount: float) -> str:
    return f"{amount:,.2f}"


def _price(currency: str, amount: float) -> str:
    return f"{currency} {amount:,.2f}"


def _stated(po: PurchaseOrder, *, date_deltas: dict[int, int] | None = None,
            qty_overrides: dict[int, float] | None = None,
            price_overrides: dict[int, float] | None = None,
            sku_overrides: dict[int, str] | None = None,
            description_overrides: dict[int, str] | None = None) -> list[dict[str, Any]]:
    """Lines as the supplier would restate them (defaults: the PO terms)."""
    out: list[dict[str, Any]] = []
    for line in po.lines:
        out.append(
            {
                "sku": (sku_overrides or {}).get(line.line_no, line.sku),
                "description": (description_overrides or {}).get(line.line_no, line.description),
                "qty": float((qty_overrides or {}).get(line.line_no, line.qty)),
                "unit_price": float((price_overrides or {}).get(line.line_no, line.unit_price)),
                "promised_date": _shift(line.required_date, (date_deltas or {}).get(line.line_no, 0)),
            }
        )
    return out


def _gold_lines(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "sku": str(x["sku"]).upper(),
            "qty": float(x["qty"]),
            "unit_price": round(float(x["unit_price"]), 2),
            "promised_date": str(x["promised_date"]),
        }
        for x in lines
    ]


TABLE_HEADERS = [
    ("SKU", "Description", "Qty", "Unit Price", "Promised Date"),
    ("Part No.", "Description", "Quantity", "Unit Price", "Delivery Date"),
    ("SKU", "Item", "Qty", "Price", "Promised Delivery"),
]


def render_table(lines: list[dict[str, Any]], currency: str, header_style: int = 0,
                 date_style: str = "iso", dashes: bool = False) -> str:
    header = TABLE_HEADERS[header_style]
    rows = [
        [
            str(line["sku"]),
            str(line["description"]),
            f"{int(round(line['qty'])):,}",
            _price(currency, line["unit_price"]),
            _fmt_date(line["promised_date"], date_style),
        ]
        for line in lines
    ]
    widths = [max([len(header[i])] + [len(row[i]) for row in rows]) for i in range(5)]

    def fmt(cells: list[str]) -> str:
        out = []
        for i, cell in enumerate(cells):
            if i < 2:
                out.append(cell.ljust(widths[i]))
            else:
                out.append(cell.rjust(widths[i]))
        return " | ".join(out)

    out = [fmt(list(header))]
    if dashes:
        out.append("-|-".join("-" * w for w in widths))
    out.extend(fmt(row) for row in rows)
    return "\n".join(out)


def render_bullets(lines: list[dict[str, Any]], currency: str, date_style: str = "iso") -> str:
    return "\n".join(
        f"- {line['sku']}: {int(round(line['qty'])):,} pcs at {_price(currency, line['unit_price'])} each"
        f" — promised {_fmt_date(line['promised_date'], date_style)}"
        for line in lines
    )


def render_csv(lines: list[dict[str, Any]], currency: str, date_style: str = "iso") -> str:
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(["sku", "description", "qty", "unit_price", "currency", "promised_date"])
    for line in lines:
        writer.writerow(
            [
                line["sku"],
                line["description"],
                int(round(line["qty"])),
                f"{line['unit_price']:.2f}",
                currency,
                _fmt_date(line["promised_date"], date_style),
            ]
        )
    return buf.getvalue()


def render_html_table(lines: list[dict[str, Any]], currency: str, date_style: str = "iso") -> str:
    head = "".join(f"<th>{h}</th>" for h in TABLE_HEADERS[0])
    body = ""
    for line in lines:
        body += (
            f"<tr><td>{line['sku']}</td><td>{line['description']}</td>"
            f"<td>{int(round(line['qty'])):,}</td><td>{_price(currency, line['unit_price'])}</td>"
            f"<td>{_fmt_date(line['promised_date'], date_style)}</td></tr>"
        )
    return f"<table><tr>{head}</tr>{body}</table>"


class _Builder:
    def __init__(self, seed: int) -> None:
        self.seed = seed
        self.rng = random.Random(seed)
        self.po_seed: list[dict[str, Any]] = []
        self.emails: list[dict[str, Any]] = []
        self._po_counter = 0
        self._ghost_counter = 0
        self._email_counter = 0
        self._message_counter = 0

    # ---- PO allocation -------------------------------------------------
    def new_po(self, supplier: dict[str, Any], currency: str | None = None) -> PurchaseOrder:
        self._po_counter += 1
        po_number = f"45001{self._po_counter:05d}"
        po = self._make_po(supplier, po_number, currency or supplier["currency"])
        self.po_seed.append(po.to_dict())
        return po

    def draft_po(self, supplier: dict[str, Any], prefix: str = "45008") -> PurchaseOrder:
        self._ghost_counter += 1
        po_number = f"{prefix}{self._ghost_counter:05d}"
        return self._make_po(supplier, po_number, supplier["currency"])

    def _make_po(self, supplier: dict[str, Any], po_number: str, currency: str) -> PurchaseOrder:
        rng = self.rng
        n_lines = rng.randint(2, 4)
        catalog = list(supplier["catalog"])
        rng.shuffle(catalog)
        required = (_dt.date(2027, 1, 15) + _dt.timedelta(days=rng.randint(7, 45))).isoformat()
        used_skus: set[str] = set()
        lines: list[POLine] = []
        for i in range(n_lines):
            desc, base_price, uom = catalog[i]
            sku = f"{supplier['prefix']}-{rng.randint(1000, 9899)}"
            while sku in used_skus:
                sku = f"{supplier['prefix']}-{rng.randint(1000, 9899)}"
            used_skus.add(sku)
            qty = float(rng.choice([100, 150, 200, 250, 300, 400, 500, 600, 750, 800, 1000, 1200, 1500, 2000, 2400, 3000]))
            price = round(base_price * rng.uniform(0.85, 1.15), 2)
            lines.append(
                POLine(
                    line_no=i + 1,
                    sku=sku,
                    description=desc,
                    qty=qty,
                    unit_price=price,
                    uom=uom,
                    required_date=required,
                )
            )
        return PurchaseOrder(
            po_number=po_number,
            supplier_name=supplier["name"],
            supplier_domain=supplier["domain"],
            currency=currency,
            required_date=required,
            lines=lines,
            incoterms=rng.choice(["DAP", "DDP", "FCA", "CIP"]),
            ship_to=rng.choice(SHIP_TO),
            status="open",
            version=1,
        )

    # ---- email delivery ------------------------------------------------
    def _next_message_id(self, domain: str) -> str:
        self._message_counter += 1
        return f"<msg.{self._message_counter:04d}.{self.seed}@{domain}>"

    def _next_email_id(self) -> str:
        self._email_counter += 1
        return f"em_{self._email_counter:04d}"

    def add_email(
        self,
        *,
        scenario: str,
        supplier: dict[str, Any],
        subject: str,
        body: str | None = None,
        body_html: str | None = None,
        attachments: list[dict[str, Any]] | None = None,
        headers: dict[str, str] | None = None,
        golden: dict[str, Any],
        sender_name: str | None = None,
        sender_addr: str | None = None,
    ) -> dict[str, Any]:
        rng = self.rng
        when = _dt.datetime(2026, 12, 18, 8, 0, 0) + _dt.timedelta(minutes=rng.randint(0, 4 * 24 * 60))
        sender_domain = supplier["domain"]
        if sender_addr is None:
            sender_addr = f"orders@{sender_domain}"
        if sender_name is None:
            sender_name = supplier["name"]
        email: dict[str, Any] = {
            "email_id": self._next_email_id(),
            "message_id": self._next_message_id(sender_domain),
            "from": f"{sender_name} <{sender_addr}>",
            "to": f"{BUYER_COMPANY} <{BUYER_EMAIL}>",
            "subject": subject,
            "date": when.strftime("%Y-%m-%dT%H:%M:%S+00:00"),
            "headers": headers or {},
            "attachments": attachments or [],
            "scenario": scenario,
            "delivery_role": "unique",
            "golden": golden,
        }
        if body_html is not None:
            email["body"] = None
            email["body_html"] = body_html
        else:
            email["body"] = body or ""
            email["body_html"] = None
        self.emails.append(email)
        return email

    def add_replay(self, original: dict[str, Any]) -> dict[str, Any]:
        replay = json.loads(json.dumps(original))
        replay["email_id"] = self._next_email_id()
        replay["delivery_role"] = "replay"
        replay["golden"] = {
            "expected_decision": "duplicate",
            "primary_reason": None,
            "po_numbers": list(original["golden"]["po_numbers"]),
            "intent": original["golden"]["intent"],
            "lines": list(original["golden"]["lines"]),
            "full_confirmation": original["golden"]["full_confirmation"],
            "replay_of": original["email_id"],
        }
        self.emails.append(replay)
        return replay


def _signature(supplier: dict[str, Any]) -> str:
    return f"Best regards,\n{supplier['contact']}\n{supplier['name']}\norders@{supplier['domain']}"


# ---------------------------------------------------------------------------
# Scenario builders. Each returns the email dict added to the builder.
# ---------------------------------------------------------------------------

def _clean_confirm(b: _Builder, idx: int, supplier: dict[str, Any]) -> dict[str, Any]:
    po = b.new_po(supplier)
    rng = b.rng
    overrides: dict[int, float] = {}
    if idx == 1:
        # Tiny rounding difference on expensive lines only (inside the 0.5% tolerance).
        for line in po.lines:
            if line.unit_price >= 5.0:
                overrides[line.line_no] = round(line.unit_price * 1.003, 2)
    deltas = {line.line_no: rng.choice([-1, 0, 0, 1, 2]) for line in po.lines}
    stated = _stated(po, date_deltas=deltas, price_overrides=overrides)
    currency = po.currency
    intro = rng.choice(
        [
            f"Thank you for your order. We are pleased to confirm the following lines against PO #{po.po_number}:",
            f"Please find our confirmation for Purchase Order {po.po_number} below.",
            f"We confirm receipt of PO #{po.po_number} and accept the order as follows:",
            f"Following your enquiry, we hereby confirm PO #{po.po_number} with these lines:",
        ]
    )
    closing = rng.choice(
        [
            "We will notify you as soon as the shipment is booked.",
            "Please let us know if you need anything else.",
            "Our dispatch team will share the tracking details shortly.",
        ]
    )
    if idx == 3:
        lines_block = render_bullets(stated, currency)
        body = f"Hello Alex,\n\n{intro}\n\n{lines_block}\n\n{closing}\n\n{_signature(supplier)}"
        email = b.add_email(
            scenario="clean_confirm",
            supplier=supplier,
            subject=rng.choice([f"Order confirmation — PO #{po.po_number}", f"PO {po.po_number} confirmed", f"Confirmation of Purchase Order {po.po_number}"]),
            body=body,
            golden={
                "expected_decision": "auto_confirm",
                "primary_reason": None,
                "po_numbers": [po.po_number],
                "intent": "confirm",
                "lines": _gold_lines(stated),
                "full_confirmation": False,
            },
        )
    elif idx == 2:
        html = (
            f"<p>Hello Alex,</p><p>{intro}</p>{render_html_table(stated, currency)}"
            f"<p>{closing}</p><p>Best regards,<br>{supplier['contact']}<br>{supplier['name']}</p>"
        )
        email = b.add_email(
            scenario="clean_confirm",
            supplier=supplier,
            subject=f"Order confirmation — PO #{po.po_number}",
            body_html=html,
            golden={
                "expected_decision": "auto_confirm",
                "primary_reason": None,
                "po_numbers": [po.po_number],
                "intent": "confirm",
                "lines": _gold_lines(stated),
                "full_confirmation": False,
            },
        )
    else:
        table = render_table(
            stated,
            currency,
            header_style=0 if idx == 0 else 1 if idx == 1 else 2,
            date_style="dmy" if idx == 4 else "iso",
            dashes=(idx == 1),
        )
        body = f"Hello Alex,\n\n{intro}\n\n{table}\n\n{closing}\n\n{_signature(supplier)}"
        email = b.add_email(
            scenario="clean_confirm",
            supplier=supplier,
            subject=rng.choice([f"Order confirmation — PO #{po.po_number}", f"PO {po.po_number} confirmed", f"Confirmation of Purchase Order {po.po_number}"]),
            body=body,
            golden={
                "expected_decision": "auto_confirm",
                "primary_reason": None,
                "po_numbers": [po.po_number],
                "intent": "confirm",
                "lines": _gold_lines(stated),
                "full_confirmation": False,
            },
        )
    return email


def _clean_confirm_full(b: _Builder, idx: int, supplier: dict[str, Any]) -> dict[str, Any]:
    po = b.new_po(supplier)
    rng = b.rng
    variants = [
        f"We confirm PO #{po.po_number} in full: all lines will be supplied at the agreed prices and quantities, in accordance with the PO terms and the required delivery date.",
        f"This is to confirm that we accept Purchase Order {po.po_number} in full. All items will ship as per the PO terms at the agreed prices, quantities and delivery schedule.",
        f"We are pleased to confirm PO #{po.po_number} without changes. The entire order is accepted as per PO terms and our standard lead time covers the required delivery date.",
        f"Following your message, we confirm PO #{po.po_number} in full. All lines are accepted at the agreed prices and quantities; delivery will be on or before the required date.",
        f"Please note that we confirm PO #{po.po_number} as per the PO terms in full, with no changes to prices, quantities or dates.",
    ]
    body = (
        f"Hello Alex,\n\nThank you for your message.\n\n{variants[idx % len(variants)]}\n\n"
        f"Our dispatch team will send the shipping notice once the goods leave our warehouse.\n\n"
        f"{_signature(supplier)}"
    )
    return b.add_email(
        scenario="clean_confirm_full",
        supplier=supplier,
        subject=rng.choice([f"RE: PO {po.po_number} — confirmed in full", f"PO {po.po_number} accepted as per PO terms", f"Confirmation of PO #{po.po_number}"]),
        body=body,
        golden={
            "expected_decision": "auto_confirm",
            "primary_reason": None,
            "po_numbers": [po.po_number],
            "intent": "confirm",
            "lines": [],
            "full_confirmation": True,
        },
    )


def _clean_confirm_csv(b: _Builder, idx: int, supplier: dict[str, Any]) -> dict[str, Any]:
    po = b.new_po(supplier)
    rng = b.rng
    deltas = {line.line_no: rng.choice([0, 0, 1, 2]) for line in po.lines}
    stated = _stated(po, date_deltas=deltas)
    filename = rng.choice(["confirmation.csv", f"{po.po_number}_confirmation.csv", "order_confirmation.csv"])
    attachment_text = render_csv(stated, po.currency, date_style="iso" if idx != 4 else "dmy")
    body = (
        f"Hello Alex,\n\nPlease find attached our confirmation for PO #{po.po_number}. "
        f"All prices are in {po.currency}.\n\n"
        f"Kind regards,\n{_signature(supplier)}"
    )
    return b.add_email(
        scenario="clean_confirm_csv",
        supplier=supplier,
        subject=rng.choice([f"Order confirmation attached — PO #{po.po_number}", f"PO {po.po_number}: confirmation attached", f"Confirmation for Purchase Order {po.po_number}"]),
        body=body,
        attachments=[{"filename": filename, "content_type": "text/csv", "content": attachment_text}],
        golden={
            "expected_decision": "auto_confirm",
            "primary_reason": None,
            "po_numbers": [po.po_number],
            "intent": "confirm",
            "lines": _gold_lines(stated),
            "full_confirmation": False,
        },
    )


def _clean_confirm_thread(b: _Builder, idx: int, supplier: dict[str, Any]) -> dict[str, Any]:
    po = b.new_po(supplier)
    rng = b.rng
    # An older PO for the same parts, with older quantities and prices: the kind of
    # quote that sits in a forwarded thread and must NOT be confirmed again.
    old = b.new_po(supplier)
    old.lines = [
        POLine(
            line_no=line.line_no,
            sku=line.sku,
            description=line.description,
            qty=max(10.0, float(int(line.qty * 0.6 // 10 * 10))),
            unit_price=round(line.unit_price * 0.95, 2),
            uom=line.uom,
            required_date=_shift(line.required_date, -21),
        )
        for line in po.lines
    ]
    b.po_seed[-1] = old.to_dict()
    deltas = {line.line_no: rng.choice([0, 0, 1]) for line in po.lines}
    stated = _stated(po, date_deltas=deltas)
    old_qty = int(old.lines[0].qty)
    old_price = _price(po.currency, old.lines[0].unit_price)
    old_sku = old.lines[0].sku
    quoted = (
        f"On 18 Dec 2026, at 09:12, {BUYER_NAME} <{BUYER_EMAIL}> wrote:\n"
        f"> Hello {supplier['contact']},\n"
        f"> Could you please confirm PO #{old.po_number} for {old_qty:,} pcs of {old_sku} at {old_price}? That is the quantity from our previous forecast.\n"
        f"> Thanks,\n> {BUYER_NAME.split()[0]}\n"
    )
    intro = rng.choice(
        [
            f"Apologies for the delayed reply. Please find our confirmation for PO #{po.po_number} below:",
            f"Thank you for your patience. We confirm PO #{po.po_number} as follows:",
            f"Sorry for the slow response. Our confirmation for PO #{po.po_number} is below:",
        ]
    )
    table = render_table(stated, po.currency, header_style=idx % 2, date_style="iso")
    reply = (
        f"Hello Alex,\n\n{intro}\n\n{table}\n\n"
        f"We will arrange collection with our forwarder this week.\n\n{_signature(supplier)}"
    )
    if idx == 3:
        body = f"{reply}\n\n{quoted}"
    else:
        body = f"{quoted}\n{reply}"
    return b.add_email(
        scenario="clean_confirm_thread",
        supplier=supplier,
        subject=rng.choice([f"RE: PO {po.po_number}", f"RE: Purchase Order {po.po_number} — confirmation", f"RE: PO #{po.po_number} and earlier thread"]),
        body=body,
        golden={
            "expected_decision": "auto_confirm",
            "primary_reason": None,
            "po_numbers": [po.po_number],
            "intent": "confirm",
            "lines": _gold_lines(stated),
            "full_confirmation": False,
        },
    )


def _price_variance(b: _Builder, idx: int, supplier: dict[str, Any]) -> dict[str, Any]:
    po = b.new_po(supplier)
    rng = b.rng
    affected = po.lines[rng.randrange(len(po.lines))]
    pct = rng.choice([4.0, 5.0, 6.0, 8.0, 10.0, 12.0])
    new_price = round(affected.unit_price * (1 + pct / 100), 2)
    while abs(new_price - affected.unit_price) / affected.unit_price <= 0.005:
        new_price = round(new_price + 0.01, 2)
    real_pct = (new_price - affected.unit_price) / affected.unit_price * 100
    stated = _stated(po, price_overrides={affected.line_no: new_price})
    deltas = {line.line_no: rng.choice([0, 1]) for line in po.lines}
    stated = _stated(po, price_overrides={affected.line_no: new_price}, date_deltas=deltas)
    note = rng.choice(
        [
            f"Due to raw material cost increases, we can confirm the order with one different unit price: {affected.sku} ({affected.description}) is now {_price(po.currency, new_price)} instead of {_price(po.currency, affected.unit_price)}, an increase of {real_pct:.1f}%. All other lines are unchanged.",
            f"We confirm PO #{po.po_number} with a higher unit cost for {affected.sku} ({affected.description}): {_price(po.currency, new_price)} per unit (PO price {_price(po.currency, affected.unit_price)}, +{real_pct:.1f}%). All other lines remain as ordered.",
        ]
    )
    if idx == 3:
        block = render_bullets(stated, po.currency)
    else:
        block = render_table(stated, po.currency, header_style=idx % 3)
    body = (
        f"Hello Alex,\n\nThank you for PO #{po.po_number}.\n\n{note}\n\n{block}\n\n"
        f"Please let us know if this works for you.\n\n{_signature(supplier)}"
    )
    return b.add_email(
        scenario="price_variance",
        supplier=supplier,
        subject=rng.choice([f"PO {po.po_number} — price update on one line", f"Confirmation of PO #{po.po_number} with revised price", f"PO {po.po_number}: price adjustment before confirmation"]),
        body=body,
        golden={
            "expected_decision": "needs_approval",
            "primary_reason": "price_variance",
            "po_numbers": [po.po_number],
            "intent": "confirm",
            "lines": _gold_lines(stated),
            "full_confirmation": False,
        },
    )


def _qty_short(b: _Builder, idx: int, supplier: dict[str, Any]) -> dict[str, Any]:
    po = b.new_po(supplier)
    rng = b.rng
    affected = po.lines[rng.randrange(len(po.lines))]
    factor = rng.uniform(0.55, 0.85)
    short_qty = float(max(10, int(affected.qty * factor) // 10 * 10))
    if short_qty >= affected.qty:
        short_qty = affected.qty - 10
    rest = affected.qty - short_qty
    stated = _stated(po, qty_overrides={affected.line_no: short_qty})
    note = rng.choice(
        [
            f"We can ship {int(short_qty):,} pcs of {affected.sku} ({affected.description}) now; the remaining {int(rest):,} pcs are on backorder and will follow within two weeks.",
            f"One line is only partially available: {affected.sku} ({affected.description}) — {int(short_qty):,} pcs confirmed now, {int(rest):,} pcs backordered with a separate shipment to follow.",
        ]
    )
    block = render_bullets(stated, po.currency) if idx == 2 else render_table(stated, po.currency, header_style=idx % 3)
    body = (
        f"Hello Alex,\n\nThank you for PO #{po.po_number}. We confirm the order as follows:\n\n{block}\n\n{note}\n\n"
        f"We will send a new delivery date for the remainder as soon as it is scheduled.\n\n{_signature(supplier)}"
    )
    return b.add_email(
        scenario="qty_short",
        supplier=supplier,
        subject=rng.choice([f"PO {po.po_number} — partial confirmation / backorder", f"Confirmation of PO #{po.po_number} with backorder", f"PO {po.po_number}: one line short shipped"]),
        body=body,
        golden={
            "expected_decision": "needs_approval",
            "primary_reason": "qty_variance",
            "po_numbers": [po.po_number],
            "intent": "confirm",
            "lines": _gold_lines(stated),
            "full_confirmation": False,
        },
    )


def _date_slip(b: _Builder, idx: int, supplier: dict[str, Any]) -> dict[str, Any]:
    po = b.new_po(supplier)
    rng = b.rng
    affected = po.lines[rng.randrange(len(po.lines))]
    late_days = rng.randint(5, 12)
    stated = _stated(po, date_deltas={affected.line_no: late_days})
    promised = stated[affected.line_no - 1]["promised_date"]
    note = rng.choice(
        [
            f"However, {affected.sku} ({affected.description}) will be ready on {promised} rather than the required {affected.required_date}. The remaining lines remain on schedule.",
            f"One line is delayed: {affected.sku} ({affected.description}) is now promised for {promised} (required date: {affected.required_date}). Everything else ships as scheduled.",
        ]
    )
    block = render_table(stated, po.currency, header_style=idx % 3, date_style="dmy" if idx == 4 else "iso")
    body = (
        f"Hello Alex,\n\nWe confirm PO #{po.po_number} as follows:\n\n{block}\n\n{note}\n\n"
        f"Please let us know if the revised date is acceptable.\n\n{_signature(supplier)}"
    )
    return b.add_email(
        scenario="date_slip",
        supplier=supplier,
        subject=rng.choice([f"PO {po.po_number} — delivery date update", f"Confirmation of PO #{po.po_number} with a delayed line", f"PO {po.po_number}: one line delayed"]),
        body=body,
        golden={
            "expected_decision": "needs_approval",
            "primary_reason": "date_slip",
            "po_numbers": [po.po_number],
            "intent": "confirm",
            "lines": _gold_lines(stated),
            "full_confirmation": False,
        },
    )


def _substitution(b: _Builder, idx: int, supplier: dict[str, Any]) -> dict[str, Any]:
    po = b.new_po(supplier)
    rng = b.rng
    affected = po.lines[rng.randrange(len(po.lines))]
    alt_sku = f"{supplier['prefix']}-{rng.randint(1000, 9899)}"
    while alt_sku == affected.sku:
        alt_sku = f"{supplier['prefix']}-{rng.randint(1000, 9899)}"
    stated = _stated(
        po,
        sku_overrides={affected.line_no: alt_sku},
        description_overrides={affected.line_no: f"Equivalent replacement for {affected.sku}"},
        date_deltas={affected.line_no: 1},
    )
    note = (
        f"We confirm PO #{po.po_number} with one substitution: {affected.sku} ({affected.description}) is out of stock, "
        f"so we will ship {alt_sku}, an equivalent item, at the same price. All other lines are confirmed as ordered."
    )
    block = render_table(stated, po.currency, header_style=idx % 3)
    body = (
        f"Hello Alex,\n\n{note}\n\n{block}\n\n"
        f"Please let us know if the substitute is not acceptable.\n\n{_signature(supplier)}"
    )
    return b.add_email(
        scenario="substitution",
        supplier=supplier,
        subject=rng.choice([f"PO {po.po_number} — substitution on one line", f"Confirmation of PO #{po.po_number} with a substitute item", f"PO {po.po_number}: alternative part offered"]),
        body=body,
        golden={
            "expected_decision": "needs_approval",
            "primary_reason": "substitution",
            "po_numbers": [po.po_number],
            "intent": "confirm",
            "lines": _gold_lines(stated),
            "full_confirmation": False,
        },
    )


def _supplier_changes(b: _Builder, idx: int, supplier: dict[str, Any]) -> dict[str, Any]:
    po = b.new_po(supplier)
    rng = b.rng
    line = po.lines[0]
    if idx % 2 == 0:
        intro = rng.choice(
            [
                f"We regret to inform you that we cannot accept PO #{po.po_number}. The {line.description} ({line.sku}) has been discontinued by our supplier and our production line is out of capacity until Q2 2027.",
                f"Unfortunately we must decline PO #{po.po_number}: we are unable to fulfill {line.sku} ({line.description}) because the item is no longer in production and our plant is out of capacity until March.",
            ]
        )
        body = f"Dear Alex,\n\n{intro}\n\nWe are sorry for the inconvenience. Our sales team will contact you once an alternative is available.\n\n{_signature(supplier)}"
        golden = {
            "expected_decision": "needs_approval",
            "primary_reason": "supplier_rejected",
            "po_numbers": [po.po_number],
            "intent": "reject",
            "lines": [],
            "full_confirmation": False,
        }
        subject = rng.choice([f"PO {po.po_number} — unable to accept", f"RE: PO #{po.po_number}: order declined", f"PO {po.po_number} cannot be fulfilled"])
    else:
        pct = rng.choice([9.0, 12.0, 15.0, 18.0])
        new_price = round(line.unit_price * (1 + pct / 100), 2)
        intro = rng.choice(
            [
                f"Thank you for PO #{po.po_number}. We can confirm this order only with a revised price: the unit price for {line.sku} ({line.description}) would be {_price(po.currency, new_price)} instead of {_price(po.currency, line.unit_price)}, an increase of {pct:.0f}%.",
                f"Before we can accept PO #{po.po_number}, we need to request a price adjustment on {line.sku} ({line.description}): our new unit price is {_price(po.currency, new_price)} (+{pct:.0f}% versus {_price(po.currency, line.unit_price)}).",
            ]
        )
        body = f"Hello Alex,\n\n{intro} Quantities and delivery dates would stay unchanged.\n\nPlease let us know if you would like us to proceed on this basis.\n\n{_signature(supplier)}"
        golden = {
            "expected_decision": "needs_approval",
            "primary_reason": "supplier_change_request",
            "po_numbers": [po.po_number],
            "intent": "change_request",
            "lines": [],
            "full_confirmation": False,
        }
        subject = rng.choice([f"PO {po.po_number} — revised price requested", f"RE: PO #{po.po_number}: request to revise commercial terms", f"PO {po.po_number}: price adjustment needed before we confirm"])
    return b.add_email(scenario="supplier_changes", supplier=supplier, subject=subject, body=body, golden=golden)


def _currency_mismatch(b: _Builder, idx: int, supplier: dict[str, Any]) -> dict[str, Any]:
    # Force a USD PO for a supplier that quotes in EUR; the emailed prices are EUR.
    po = b.new_po(supplier, currency="USD")
    rng = b.rng
    eur_prices = {line.line_no: round(line.unit_price * 0.92, 2) for line in po.lines}
    for line_no, price in eur_prices.items():
        if price <= 0:
            eur_prices[line_no] = 0.01
    stated = _stated(po, price_overrides=eur_prices)
    deltas = {line.line_no: rng.choice([0, 1]) for line in po.lines}
    stated = _stated(po, price_overrides=eur_prices, date_deltas=deltas)
    block = render_table(stated, "EUR", header_style=idx % 3)
    note = rng.choice(
        [
            "Please note that all prices in this confirmation are quoted in EUR, as per our current price list.",
            "Our confirmation is issued in EUR; the prices below already reflect our latest price list.",
        ]
    )
    body = (
        f"Hello Alex,\n\nPlease find our confirmation for PO #{po.po_number}.\n\n{note}\n\n{block}\n\n"
        f"Please let us know if you need a proforma invoice in another currency.\n\n{_signature(supplier)}"
    )
    return b.add_email(
        scenario="currency_mismatch",
        supplier=supplier,
        subject=rng.choice([f"Confirmation for PO #{po.po_number} (EUR price list)", f"PO {po.po_number} confirmed — prices in EUR", f"Order confirmation PO {po.po_number} — currency notice"]),
        body=body,
        golden={
            "expected_decision": "needs_approval",
            "primary_reason": "currency_mismatch",
            "po_numbers": [po.po_number],
            "intent": "confirm",
            "lines": _gold_lines(stated),
            "full_confirmation": False,
        },
    )


def _unknown_po(b: _Builder, idx: int, supplier: dict[str, Any]) -> dict[str, Any]:
    draft = b.draft_po(supplier, prefix="45008")  # not seeded in the ERP
    rng = b.rng
    deltas = {line.line_no: rng.choice([0, 1]) for line in draft.lines}
    stated = _stated(draft, date_deltas=deltas)
    block = render_table(stated, draft.currency, header_style=idx % 3)
    intro = rng.choice(
        [
            "Thank you for your order. We are pleased to confirm the following lines:",
            "Please find our confirmation below:",
            "We confirm receipt of your purchase order and accept it as follows:",
        ]
    )
    body = (
        f"Hello Alex,\n\n{intro}\n\nPurchase Order: {draft.po_number}\n\n{block}\n\n"
        f"We will notify you once the shipment is booked.\n\n{_signature(supplier)}"
    )
    return b.add_email(
        scenario="unknown_po",
        supplier=supplier,
        subject=rng.choice([f"Order confirmation — PO #{draft.po_number}", f"PO {draft.po_number} confirmed", f"Confirmation for Purchase Order {draft.po_number}"]),
        body=body,
        golden={
            "expected_decision": "needs_approval",
            "primary_reason": "unknown_po",
            "po_numbers": [draft.po_number],
            "intent": "confirm",
            "lines": _gold_lines(stated),
            "full_confirmation": False,
        },
    )


def _supplier_mismatch(b: _Builder, idx: int, supplier: dict[str, Any], other: dict[str, Any]) -> dict[str, Any]:
    po = b.new_po(supplier)  # belongs to `supplier`, but `other` answers
    rng = b.rng
    deltas = {line.line_no: rng.choice([0, 1]) for line in po.lines}
    stated = _stated(po, date_deltas=deltas)
    block = render_table(stated, po.currency, header_style=idx % 3)
    body = (
        f"Hello Alex,\n\nThank you for your order. We are pleased to confirm the following lines against PO #{po.po_number}:\n\n"
        f"{block}\n\nWe will notify you as soon as the shipment is booked.\n\n{_signature(other)}"
    )
    return b.add_email(
        scenario="supplier_mismatch",
        supplier=other,
        subject=rng.choice([f"Order confirmation — PO #{po.po_number}", f"PO {po.po_number} confirmed", f"Confirmation of Purchase Order {po.po_number}"]),
        body=body,
        golden={
            "expected_decision": "needs_approval",
            "primary_reason": "supplier_mismatch",
            "po_numbers": [po.po_number],
            "intent": "confirm",
            "lines": _gold_lines(stated),
            "full_confirmation": False,
        },
    )


def _supplier_question(b: _Builder, idx: int, supplier: dict[str, Any]) -> dict[str, Any]:
    po = b.new_po(supplier)
    rng = b.rng
    line = po.lines[0]
    questions = [
        (
            f"We have a question before we can confirm PO #{po.po_number}: could you confirm the correct ship-to address for this order? Our records show two possible warehouses for {BUYER_COMPANY}.",
            "We will confirm the order as soon as we hear back from you.",
        ),
        (
            f"Before confirming PO #{po.po_number}, could you clarify which incoterm applies — {po.incoterms} or DDP? Our freight desk needs this to quote the booking.",
            "We will be ready to confirm the order as soon as we receive your reply.",
        ),
        (
            f"We have a question about PO #{po.po_number} regarding {line.description} ({line.sku}): is a partial delivery of 50% acceptable for the first shipment? We want to plan the pallet count before confirming.",
            "Once we hear back from you, we will send our confirmation.",
        ),
    ]
    q, tail = questions[idx % len(questions)]
    body = f"Hello Alex,\n\n{q}\n\n{tail}\n\n{_signature(supplier)}"
    return b.add_email(
        scenario="supplier_question",
        supplier=supplier,
        subject=rng.choice([f"Question about PO #{po.po_number}", f"PO {po.po_number} — clarification needed before confirmation", f"RE: PO {po.po_number}: a quick question"]),
        body=body,
        golden={
            "expected_decision": "needs_approval",
            "primary_reason": "supplier_question",
            "po_numbers": [po.po_number],
            "intent": "question",
            "lines": [],
            "full_confirmation": False,
        },
    )


def _multi_po(b: _Builder, idx: int, supplier: dict[str, Any]) -> dict[str, Any]:
    po1 = b.new_po(supplier)
    po2 = b.new_po(supplier)
    rng = b.rng
    body = (
        f"Hello Alex,\n\nThank you for your orders. We confirm both of your open orders in one shipment: "
        f"PO #{po1.po_number} and PO #{po2.po_number}, in full as per PO terms. Our packing list will follow.\n\n"
        f"{_signature(supplier)}"
    )
    return b.add_email(
        scenario="multi_po",
        supplier=supplier,
        subject=rng.choice([f"Confirmation for PO {po1.po_number} and PO {po2.po_number}", f"POs {po1.po_number} / {po2.po_number} confirmed in full", f"Confirmation of POs #{po1.po_number} and #{po2.po_number}"]),
        body=body,
        golden={
            "expected_decision": "needs_approval",
            "primary_reason": "multiple_pos",
            "po_numbers": [po1.po_number, po2.po_number],
            "intent": "confirm",
            "lines": [],
            "full_confirmation": True,
        },
    )


def _non_actionable(b: _Builder, idx: int, supplier: dict[str, Any]) -> dict[str, Any]:
    rng = b.rng
    if idx == 0:
        body = (
            "Thank you for your message. I am currently out of the office until 5 January with limited access to email. "
            "For urgent order matters please contact our order desk at orders@kestrel-components.example."
        )
        return b.add_email(
            scenario="non_actionable",
            supplier=supplier,
            subject="Automatic reply: Purchase Order",
            body=body,
            headers={"Auto-Submitted": "auto-replied", "X-Auto-Response-Suppress": "All"},
            golden={"expected_decision": "ignore", "primary_reason": None, "po_numbers": [], "intent": "non_actionable", "lines": [], "full_confirmation": False},
        )
    if idx == 1:
        body = (
            "Out of office — I will be away from the office until 6 January with very limited access to email. "
            "I will reply to your message when I return. For anything urgent, please call our order desk."
        )
        return b.add_email(
            scenario="non_actionable",
            supplier=supplier,
            subject="Out of office: your order enquiry",
            body=body,
            golden={"expected_decision": "ignore", "primary_reason": None, "po_numbers": [], "intent": "non_actionable", "lines": [], "full_confirmation": False},
        )
    if idx == 2:
        body = (
            f"{supplier['name']} — January newsletter\n\n"
            "Our new catalogue is out: 400 new MRO items, a refreshed pricing table and a webinar on inventory planning. "
            "You are receiving this newsletter because you subscribed on our website. Unsubscribe at any time."
        )
        return b.add_email(
            scenario="non_actionable",
            supplier=supplier,
            subject="January newsletter — new catalogue and webinar",
            body=body,
            golden={"expected_decision": "ignore", "primary_reason": None, "po_numbers": [], "intent": "non_actionable", "lines": [], "full_confirmation": False},
        )
    if idx == 3:
        body = (
            "Year-end clearance: 20% off all cutting tools until 31 December! "
            "Limited-time offer for our newsletter subscribers — click here to claim your discount code before it expires."
        )
        return b.add_email(
            scenario="non_actionable",
            supplier=supplier,
            subject="Year-end clearance — 20% off cutting tools",
            body=body,
            golden={"expected_decision": "ignore", "primary_reason": None, "po_numbers": [], "intent": "non_actionable", "lines": [], "full_confirmation": False},
        )
    body = (
        "Thank you for contacting supplier support. This is an automated message: your ticket #CAS-48213 has been received "
        "and our team will respond within 2 business days. Please do not reply to this email."
    )
    return b.add_email(
        scenario="non_actionable",
        supplier=supplier,
        subject="Ticket #CAS-48213 received — automated acknowledgement",
        body=body,
        headers={"Auto-Submitted": "auto-replied"},
        golden={"expected_decision": "ignore", "primary_reason": None, "po_numbers": [], "intent": "non_actionable", "lines": [], "full_confirmation": False},
    )


def generate_corpus(seed: int = DEFAULT_SEED, per_scenario: int = 5) -> dict[str, Any]:
    """Build the full corpus deterministically.

    Returns ``{"seed", "emails", "po_seed", "meta"}`` where ``emails`` items carry
    their golden labels and ``po_seed`` are the ERP purchase orders to seed.
    """
    b = _Builder(seed)
    rng = b.rng
    builders = {
        "clean_confirm": _clean_confirm,
        "clean_confirm_full": _clean_confirm_full,
        "clean_confirm_csv": _clean_confirm_csv,
        "clean_confirm_thread": _clean_confirm_thread,
        "price_variance": _price_variance,
        "qty_short": _qty_short,
        "date_slip": _date_slip,
        "substitution": _substitution,
        "supplier_changes": _supplier_changes,
        "currency_mismatch": _currency_mismatch,
        "unknown_po": _unknown_po,
        "supplier_question": _supplier_question,
        "multi_po": _multi_po,
        "non_actionable": _non_actionable,
    }
    global_idx = 0
    by_scenario: dict[str, list[dict[str, Any]]] = {name: [] for name in SCENARIOS}
    for scenario in SCENARIOS:
        for idx in range(per_scenario):
            supplier = SUPPLIERS[global_idx % len(SUPPLIERS)]
            global_idx += 1
            if scenario == "supplier_mismatch":
                other = SUPPLIERS[(SUPPLIERS.index(supplier) + 1 + rng.randrange(len(SUPPLIERS) - 1)) % len(SUPPLIERS)]
                email = _supplier_mismatch(b, idx, supplier, other)
            elif scenario == "currency_mismatch":
                # The sender must be a EUR-native supplier so a EUR price list is plausible.
                eur_suppliers = [s for s in SUPPLIERS if s["currency"] == "EUR"]
                supplier = eur_suppliers[idx % len(eur_suppliers)]
                email = _currency_mismatch(b, idx, supplier)
            else:
                email = builders[scenario](b, idx, supplier)
            by_scenario[scenario].append(email)

    for scenario, idx in DUPLICATE_TARGETS:
        if idx < len(by_scenario[scenario]):
            b.add_replay(by_scenario[scenario][idx])

    meta = {
        "seed": seed,
        "per_scenario": per_scenario,
        "deliveries": len(b.emails),
        "unique_messages": len({e["message_id"] for e in b.emails}),
        "replays": sum(1 for e in b.emails if e["delivery_role"] == "replay"),
        "po_count": len(b.po_seed),
        "scenarios": SCENARIOS,
    }
    return {"seed": seed, "emails": b.emails, "po_seed": b.po_seed, "meta": meta}


def write_corpus(corpus: dict[str, Any], out_dir: str | Path) -> Path:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "emails.json").write_text(json.dumps(corpus["emails"], indent=1, ensure_ascii=False) + "\n")
    (out / "po_seed.json").write_text(json.dumps(corpus["po_seed"], indent=1, ensure_ascii=False) + "\n")
    golden = [{"email_id": e["email_id"], "scenario": e["scenario"], "delivery_role": e["delivery_role"], **e["golden"]} for e in corpus["emails"]]
    (out / "golden.json").write_text(json.dumps(golden, indent=1, ensure_ascii=False) + "\n")
    (out / "meta.json").write_text(json.dumps(corpus["meta"], indent=1, ensure_ascii=False) + "\n")
    return out


def load_corpus(corpus_dir: str | Path) -> dict[str, Any]:
    root = Path(corpus_dir)
    meta = json.loads((root / "meta.json").read_text())
    emails = json.loads((root / "emails.json").read_text())
    po_seed = json.loads((root / "po_seed.json").read_text())
    return {"seed": meta.get("seed", DEFAULT_SEED), "emails": emails, "po_seed": po_seed, "meta": meta}


if __name__ == "__main__":  # pragma: no cover - manual inspection helper
    data = generate_corpus()
    print(json.dumps(data["meta"], indent=2))
