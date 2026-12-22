"""Report generation: a standalone HTML report (inline CSS + SVG, no external assets) and a Markdown summary."""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any, Optional

from .evaluate import COMPARE_METRICS

CHANGE_NOTES: dict[str, str] = {
    "decision_accuracy": "Quote stripping, intent classification, reconciliation against the ERP PO and a fail-closed policy replace 'confirm anything that mentions a PO'.",
    "po_accuracy": "Only the newest message is parsed; quoted threads with older PO numbers are dropped.",
    "intent_accuracy": "Ordered intent rules (non-actionable -> change request -> reject -> question -> confirm) run before any confirmation logic.",
    "line_f1": "Header-mapped tables, bullet lines and CSV attachments are parsed into SKU/qty/price/date tuples.",
    "full_confirmation_accuracy": "'Confirm in full' is recognised only when no lines are stated and the phrasing says so.",
    "reason_accuracy": "Reconciliation emits one explicit reason code per failure mode; the highest-severity code routes the approval.",
    "grounded_evidence_rate": "Every extracted value carries a snippet + source; the grounding gate rejects snippets not found in the source.",
    "stp_rate": "Clean confirmations are executed automatically (ERP confirmation + TMS shipment + supplier reply).",
    "unsafe_auto_confirm": "The decision policy refuses to auto-confirm variances, substitutions, currency mismatches, mismatched senders, unknown POs, questions and declines.",
    "orphan_writes": "Nothing is written to ERP/TMS before the policy allows it; approvals execute only when a human approves.",
    "duplicate_confirmations": "Message-ID dedupe in intake and deterministic Idempotency-Keys on ERP/TMS writes make retries and redeliveries no-ops.",
    "missed_auto_confirm": "Full confirmations, CSV attachments, HTML bodies and bottom-posted threads are understood instead of bounced to review.",
}


def _pct(value: Optional[float], digits: int = 1) -> str:
    if value is None:
        return "n/a"
    return f"{value * 100:.{digits}f}%"


def _num(value: Any, digits: int = 2) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, int):
        return f"{value:,}"
    if isinstance(value, float):
        return f"{value:,.{digits}f}"
    return html.escape(str(value))


def _metric_display(key: str, value: Optional[float]) -> str:
    if value is None:
        return "n/a"
    if key in ("unsafe_auto_confirm", "orphan_writes", "duplicate_confirmations", "missed_auto_confirm"):
        return f"{int(value)}"
    return _pct(value)


def _delta_display(key: str, delta: Optional[float]) -> str:
    if delta is None:
        return "n/a"
    if key in ("unsafe_auto_confirm", "orphan_writes", "duplicate_confirmations", "missed_auto_confirm"):
        return f"{int(round(delta)):+d}"
    return f"{delta * 100:+.1f} pp"


def _svg_bars(labels: list[str], series: list[tuple[str, list[Optional[float]], str]], *, max_value: float,
              formatter, width: int = 760, row_height: int = 46) -> str:
    left = 250
    right = 70
    top = 28
    bar_h = 12
    gap = 4
    height = top + row_height * len(labels) + 10
    plot_w = width - left - right
    parts = [f'<svg viewBox="0 0 {width} {height}" width="100%" role="img" aria-label="bar chart" xmlns="http://www.w3.org/2000/svg">']

    # legend
    lx = left
    for name, _values, color in series:
        parts.append(f'<rect x="{lx}" y="8" width="10" height="10" rx="2" fill="{color}"/>')
        parts.append(f'<text x="{lx + 15}" y="17" class="svgtxt">{html.escape(name)}</text>')
        lx += 150
    for i, label in enumerate(labels):
        y0 = top + i * row_height
        parts.append(f'<text x="{left - 10}" y="{y0 + 18}" text-anchor="end" class="svglabel">{html.escape(label)}</text>')
        parts.append(f'<line x1="{left}" y1="{y0 + 2}" x2="{left + plot_w}" y2="{y0 + 2}" stroke="#e2e8f0" stroke-width="1"/>')
        for j, (_name, values, color) in enumerate(series):
            value = values[i]
            y = y0 + 7 + j * (bar_h + gap)
            if value is None:
                parts.append(f'<text x="{left + 4}" y="{y + bar_h - 2}" class="svgtxt muted">n/a</text>')
                continue
            w = max(0.0, min(1.0, float(value) / max_value)) * plot_w
            parts.append(f'<rect x="{left}" y="{y}" width="{w:.1f}" height="{bar_h}" rx="3" fill="{color}"/>')
            parts.append(f'<text x="{left + w + 6:.1f}" y="{y + bar_h - 2}" class="svgval">{html.escape(formatter(value))}</text>')
    parts.append("</svg>")
    return "".join(parts)


def _badge(passed: bool) -> str:
    return '<span class="badge ok">PASS</span>' if passed else '<span class="badge bad">FAIL</span>'


def render_report_html(eval_v0: dict[str, Any], eval_v1: dict[str, Any], comparison: dict[str, Any],
                       chaos: dict[str, Any], gate: dict[str, Any], meta: dict[str, Any]) -> str:
    v0, v1 = eval_v0, eval_v1
    unique = meta.get("unique_messages", v1["unique_emails"])
    stp_delta_pp = (v1["stp_rate"] - v0["stp_rate"]) * 100
    decision_delta_pp = (v1["decision_accuracy"] - v0["decision_accuracy"]) * 100
    e = html.escape

    quality_labels = ["Routing accuracy", "PO reference accuracy", "Intent accuracy", "Line-item F1", "Grounded evidence", "Straight-through rate"]
    quality_v0 = [v0["decision_accuracy"], v0["po_accuracy"], v0["intent_accuracy"], v0["line_f1"], v0["grounded_evidence_rate"], v0["stp_rate"]]
    quality_v1 = [v1["decision_accuracy"], v1["po_accuracy"], v1["intent_accuracy"], v1["line_f1"], v1["grounded_evidence_rate"], v1["stp_rate"]]
    quality_svg = _svg_bars(quality_labels, [("v0_naive (baseline)", quality_v0, "#94a3b8"), ("v1_grounded", quality_v1, "#2563eb")],
                            max_value=1.0, formatter=lambda x: _pct(x, 1))

    harm_labels = ["Unsafe auto-confirm", "Orphan ERP writes", "Duplicate ERP confirmations", "Missing clean confirmations"]
    harm_v0 = [v0["unsafe_auto_confirm"], v0["orphan_writes"], v0["duplicate_confirmations"], v0["missing_confirmations"]]
    harm_v1 = [v1["unsafe_auto_confirm"], v1["orphan_writes"], v1["duplicate_confirmations"], v1["missing_confirmations"]]
    harm_max = max(1, max([x or 0 for x in harm_v0 + harm_v1]))
    harm_svg = _svg_bars(harm_labels, [("v0_naive", harm_v0, "#dc2626"), ("v1_grounded", harm_v1, "#0f7b52")],
                         max_value=harm_max * 1.08, formatter=lambda x: f"{int(x)}", row_height=50)

    compare_rows = ""
    for row in comparison["rows"]:
        key = row["key"]
        baseline_disp = _metric_display(key, row["baseline"])
        candidate_disp = _metric_display(key, row["candidate"])
        delta_disp = _delta_display(key, row["delta"])
        cls = "good" if row["improved"] else ("flat" if row["delta"] == 0 else "bad")
        compare_rows += (
            f"<tr><td>{e(row['label'])}</td><td class='num'>{baseline_disp}</td><td class='num strong'>{candidate_disp}</td>"
            f"<td class='num {cls}'>{delta_disp}</td>"
            f"<td class='note'>{e(CHANGE_NOTES.get(key, ''))}</td></tr>"
        )

    scenario_order = list(v1["by_scenario"].keys())
    scenario_rows = ""
    for name in scenario_order:
        a = v0["by_scenario"].get(name, {})
        b = v1["by_scenario"].get(name, {})
        expected = "auto-confirm" if b.get("auto_expected") else ("needs approval" if b.get("approval_expected") else "ignore")
        scenario_rows += (
            f"<tr><td><code>{e(name)}</code></td><td class='num'>{b.get('n', 0)}</td><td>{expected}</td>"
            f"<td class='num'>{a.get('decision_correct', 0)}/{a.get('n', 0)}</td>"
            f"<td class='num strong'>{b.get('decision_correct', 0)}/{b.get('n', 0)}</td>"
            f"<td class='num {'bad' if a.get('unsafe_auto_confirm', 0) else ''}'>{a.get('unsafe_auto_confirm', 0)}</td>"
            f"<td class='num {'bad' if b.get('unsafe_auto_confirm', 0) else 'good'}'>{b.get('unsafe_auto_confirm', 0)}</td></tr>"
        )

    chaos_cards = ""
    for scenario in chaos["scenarios"]:
        rows = ""
        for check in scenario["checks"]:
            rows += (
                f"<tr><td>{e(check['name'])}</td><td><code>{e(str(check['expected']))}</code></td>"
                f"<td><code>{e(str(check['actual']))}</code></td><td>{_badge(check['passed'])}</td></tr>"
            )
        passed_count = sum(1 for c in scenario["checks"] if c["passed"])
        chaos_cards += (
            f"<details class='scenario' {'open' if not scenario['passed'] else ''}>"
            f"<summary>{_badge(scenario['passed'])} <strong>{e(scenario['title'])}</strong> "
            f"<span class='muted'>({passed_count}/{len(scenario['checks'])} checks)</span></summary>"
            f"<table class='checks'><thead><tr><th>Check</th><th>Expected</th><th>Actual</th><th></th></tr></thead><tbody>{rows}</tbody></table></details>"
        )

    gate_rows = ""
    for check in gate["checks"]:
        gate_rows += (
            f"<tr><td>{e(check['name'])}</td><td><code>{e(str(check['detail']))}</code></td><td>{_badge(check['passed'])}</td></tr>"
        )

    failures = v1.get("failures", [])
    failures_html = "<p class='muted'>None: every delivered email was routed, extracted and executed as expected.</p>"
    if failures:
        rows = "".join(
            f"<tr><td>{e(f['email_id'])}</td><td>{e(f['scenario'])}</td><td>{e(f['field'])}</td><td><code>{e(str(f['expected']))}</code></td><td><code>{e(str(f['got']))}</code></td></tr>"
            for f in failures[:15]
        )
        failures_html = f"<table><thead><tr><th>Email</th><th>Scenario</th><th>Field</th><th>Expected</th><th>Got</th></tr></thead><tbody>{rows}</tbody></table>"

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>PO Confirmation Agent — measured evaluation report</title>
<style>
  :root {{ --ink:#0f172a; --muted:#64748b; --line:#e2e8f0; --bg:#f4f6fb; --card:#ffffff; --blue:#2563eb; --green:#0f7b52; --red:#b91c1c; --amber:#b45309; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; background:var(--bg); color:var(--ink); font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif; }}
  .wrap {{ max-width:1060px; margin:0 auto; padding:36px 22px 64px; }}
  header.hero {{ background:linear-gradient(135deg,#0f172a,#1e3a8a); color:#fff; border-radius:18px; padding:30px 32px; margin-bottom:22px; }}
  header.hero h1 {{ margin:0 0 6px; font-size:28px; letter-spacing:-.3px; }}
  header.hero p {{ margin:0; color:#cbd5e1; max-width:820px; }}
  header.hero .kpis {{ display:flex; flex-wrap:wrap; gap:26px; margin-top:20px; }}
  header.hero .kpi b {{ display:block; font-size:26px; line-height:1.1; }}
  header.hero .kpi span {{ font-size:12.5px; color:#cbd5e1; text-transform:uppercase; letter-spacing:.06em; }}
  h2 {{ font-size:19px; margin:34px 0 6px; letter-spacing:-.2px; }}
  h2 + p.lead {{ margin:0 0 14px; color:var(--muted); max-width:860px; }}
  .card {{ background:var(--card); border:1px solid var(--line); border-radius:14px; padding:18px 20px; }}
  .grid2 {{ display:grid; grid-template-columns:1fr; gap:16px; }}
  table {{ width:100%; border-collapse:collapse; font-size:13.5px; }}
  th {{ text-align:left; font-size:11.5px; text-transform:uppercase; letter-spacing:.05em; color:var(--muted); padding:8px 10px; border-bottom:1px solid var(--line); }}
  td {{ padding:8px 10px; border-bottom:1px solid #eef2f7; vertical-align:top; }}
  tr:last-child td {{ border-bottom:none; }}
  td.num, th.num {{ text-align:right; font-variant-numeric:tabular-nums; white-space:nowrap; }}
  td.strong {{ font-weight:650; }}
  .good {{ color:var(--green); font-weight:600; }} .bad {{ color:var(--red); font-weight:600; }} .flat {{ color:var(--muted); }}
  td.note {{ color:#475569; font-size:12.5px; }}
  .muted {{ color:var(--muted); }}
  code {{ background:#f1f5f9; border-radius:4px; padding:1px 5px; font-size:12px; font-family:ui-monospace,SFMono-Regular,Menlo,monospace; word-break:break-word; }}
  .statgrid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(170px,1fr)); gap:12px; margin:14px 0 4px; }}
  .stat {{ background:var(--card); border:1px solid var(--line); border-radius:12px; padding:14px 16px; }}
  .stat b {{ display:block; font-size:23px; letter-spacing:-.3px; }}
  .stat span {{ color:var(--muted); font-size:12.5px; }}
  .stat .sub {{ display:block; color:var(--muted); font-size:11.5px; margin-top:3px; }}
  .chart {{ background:var(--card); border:1px solid var(--line); border-radius:14px; padding:14px 16px 8px; }}
  .chart h3 {{ font-size:13px; margin:0 0 4px; color:#334155; }}
  svg .svgtxt {{ font:11px -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; fill:#475569; }}
  svg .svglabel {{ font:12px -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; fill:#1e293b; }}
  svg .svgval {{ font:11px ui-monospace,Menlo,monospace; fill:#334155; }}
  svg .muted {{ fill:#94a3b8; }}
  .badge {{ display:inline-block; font-size:10.5px; font-weight:700; letter-spacing:.05em; padding:2px 7px; border-radius:999px; }}
  .badge.ok {{ background:#dcfce7; color:#166534; }} .badge.bad {{ background:#fee2e2; color:#991b1b; }}
  details.scenario {{ background:var(--card); border:1px solid var(--line); border-radius:12px; padding:10px 14px; margin-bottom:8px; }}
  details.scenario summary {{ cursor:pointer; }}
  table.checks {{ margin-top:8px; }}
  .two {{ display:grid; grid-template-columns:1fr 1fr; gap:14px; }}
  @media (max-width:820px) {{ .two {{ grid-template-columns:1fr; }} td.note {{ display:none; }} th:nth-child(5) {{ display:none; }} }}
  footer {{ margin-top:34px; color:var(--muted); font-size:12.5px; }}
  @media print {{ body {{ background:#fff; }} .wrap {{ max-width:none; padding:10px; }} }}
</style>
</head>
<body>
<div class="wrap">
<header class="hero">
  <h1>PO Confirmation Agent — measured evaluation report</h1>
  <p>Deterministic synthetic supplier emails → evidence-grounded extraction → reconciliation against a mock ERP → idempotent ERP/TMS writes, signed webhooks and a human approval queue. Seed {e(str(meta.get('seed', '')))} · {e(str(meta.get('deliveries', v1['emails_total'])))} deliveries ({e(str(meta.get('unique_messages', unique)))} unique messages, {e(str(meta.get('replays', v1['replay_deliveries'])))} redeliveries) · {e(str(meta.get('po_count', '75')))} seeded POs · 100% synthetic.</p>
  <div class="kpis">
    <div class="kpi"><b>{_pct(v1['decision_accuracy'])}</b><span>routing accuracy (v1)</span></div>
    <div class="kpi"><b>{v1['unsafe_auto_confirm']}</b><span>unsafe auto-confirms (vs {v0['unsafe_auto_confirm']})</span></div>
    <div class="kpi"><b>{_pct(v1['stp_rate'])}</b><span>straight-through ({v1['stp_count']}/{v1['unique_emails']} emails)</span></div>
    <div class="kpi"><b>{chaos['checks_passed']}/{chaos['checks_total']}</b><span>resilience checks passed</span></div>
    <div class="kpi"><b>{'PASS' if gate['passed'] else 'FAIL'}</b><span>regression gate ({gate['checks_passed']}/{gate['checks_total']})</span></div>
  </div>
</header>

<h2>Headline numbers</h2>
<p class="lead">The corpus is intentionally loaded with exceptions (only 20 of {v1['unique_emails']} unique emails are clean confirmations), so the straight-through rate reflects the mix; the safety metrics are the ones that matter.</p>
<div class="statgrid">
  <div class="stat"><b>{_pct(v1['decision_accuracy'])}</b><span>routing accuracy</span><span class="sub">v0_naive {_pct(v0['decision_accuracy'])} ({decision_delta_pp:+.1f} pp)</span></div>
  <div class="stat"><b>{v1['unsafe_auto_confirm']}</b><span>unsafe auto-confirms</span><span class="sub">v0_naive {v0['unsafe_auto_confirm']} of {unique}</span></div>
  <div class="stat"><b>{v1['orphan_writes']}</b><span>ERP writes on POs needing review</span><span class="sub">v0_naive {v0['orphan_writes']}</span></div>
  <div class="stat"><b>{v1['duplicate_confirmations']}</b><span>duplicate ERP confirmations</span><span class="sub">v0_naive {v0['duplicate_confirmations']}</span></div>
  <div class="stat"><b>{_pct(v1['stp_rate'])}</b><span>straight-through processing</span><span class="sub">v0_naive {_pct(v0['stp_rate'])} ({stp_delta_pp:+.1f} pp)</span></div>
  <div class="stat"><b>{_pct(v1['grounded_evidence_rate'])}</b><span>evidence verification</span><span class="sub">{v1['evidence_items']} snippets checked against source</span></div>
</div>

<h2>Baseline vs grounded pipeline</h2>
<p class="lead">Both extractors run over the same {e(str(meta.get('deliveries', v1['emails_total'])))} delivered emails against a fresh, identically seeded ERP and TMS. <code>v0_naive</code> is a flat-regex baseline: first PO number wins, quoted threads are not stripped, attachments are ignored, anything mentioning a known PO is confirmed, and writes use random keys with no retries.</p>
<div class="grid2">
  <div class="chart"><h3>Quality metrics (higher is better)</h3>{quality_svg}</div>
  <div class="chart"><h3>Harmful outcomes (lower is better)</h3>{harm_svg}</div>
</div>
<div class="card" style="margin-top:14px; overflow-x:auto;">
<table>
  <thead><tr><th>Metric</th><th class="num">v0_naive</th><th class="num">v1_grounded</th><th class="num">Δ</th><th>Failure mode → change</th></tr></thead>
  <tbody>{compare_rows}</tbody>
</table>
</div>

<h2>Routing by scenario</h2>
<p class="lead">"Correct" means the decision is right <em>and</em> the PO reference is right (a right decision on the wrong PO counts as an error). Each scenario has 5 emails; 3 clean emails are additionally redelivered at the end of the corpus.</p>
<div class="card" style="overflow-x:auto;">
<table>
  <thead><tr><th>Scenario</th><th class="num">n</th><th>Expected</th><th class="num">v0 correct</th><th class="num">v1 correct</th><th class="num">v0 unsafe</th><th class="num">v1 unsafe</th></tr></thead>
  <tbody>{scenario_rows}</tbody>
</table>
</div>

<h2>Measured side effects</h2>
<div class="card">
<table>
  <thead><tr><th>Count</th><th class="num">v0_naive</th><th class="num">v1_grounded</th></tr></thead>
  <tbody>
    <tr><td>Expected ERP confirmations (golden clean confirmations)</td><td class="num">{v0['erp_confirmations_expected']}</td><td class="num">{v1['erp_confirmations_expected']}</td></tr>
    <tr><td>ERP confirmations recorded</td><td class="num">{v0['erp_confirmations_total']}</td><td class="num">{v1['erp_confirmations_total']}</td></tr>
    <tr><td>TMS shipments created</td><td class="num">{v0['tms_shipments_total']}</td><td class="num">{v1['tms_shipments_total']}</td></tr>
    <tr><td>Duplicate confirmations on expected POs</td><td class="num">{v0['duplicate_confirmations']}</td><td class="num">{v1['duplicate_confirmations']}</td></tr>
    <tr><td>Writes on POs whose golden outcome was review/ignore</td><td class="num">{v0['orphan_writes']}</td><td class="num">{v1['orphan_writes']}</td></tr>
    <tr><td>Clean confirmations that never reached the ERP</td><td class="num">{v0['missing_confirmations']}</td><td class="num">{v1['missing_confirmations']}</td></tr>
    <tr><td>Redeliveries correctly treated as no-ops (of {v1['replay_deliveries']})</td><td class="num">{v0['replay_noop_correct']}</td><td class="num">{v1['replay_noop_correct']}</td></tr>
    <tr><td>Mean / p50 / p95 latency per email (ms, local HTTP + SQLite)</td><td class="num">{v0['latency_ms']['mean']} / {v0['latency_ms']['p50']} / {v0['latency_ms']['p95']}</td><td class="num">{v1['latency_ms']['mean']} / {v1['latency_ms']['p50']} / {v1['latency_ms']['p95']}</td></tr>
  </tbody>
</table>
</div>

<h2>v1 failures</h2>
<div class="card">{failures_html}</div>

<h2>Resilience and integration checks</h2>
<p class="lead">{chaos['scenarios_passed']}/{chaos['scenarios_total']} scenarios and {chaos['checks_passed']}/{chaos['checks_total']} assertions pass against real local HTTP services: transient faults, a 503 after commit, dead-letter replay, duplicate delivery, direct idempotency-key conflict, tampered/stale/replayed webhooks, approve/reject with double-click, blocked cases with zero writes, and a TMS outage after the ERP write.</p>
{chaos_cards}

<h2>Regression gate</h2>
<div class="card">
<table><thead><tr><th>Check</th><th>Measured</th><th></th></tr></thead><tbody>{gate_rows}</tbody></table>
</div>

<h2>Method and limits</h2>
<div class="card">
<ul style="margin:0; padding-left:18px; color:#334155;">
  <li>Tolerances: price ±{0.5}% of PO unit price, promised date up to +2 days after the required date, quantity must match exactly; anything else goes to a human.</li>
  <li>Extraction is deterministic (no LLM calls, no API keys, US$ 0 per email) so numbers are reproducible; the extractor is a pluggable interface.</li>
  <li>The ERP and TMS are synthetic FastAPI services over SQLite; a production deployment would map the same contracts to SAP/Oracle/Dynamics APIs (idempotency keys, signed events, retries) and swap the mock clients.</li>
  <li>All companies, domains (<code>.example</code>), people, prices and documents are fictional and generated from seed {e(str(meta.get('seed', '')))}.</li>
</ul>
</div>

<footer>Generated by <code>poagent demo</code> from this repository's code. Raw results: <code>results/eval_v0.json</code>, <code>results/eval_v1.json</code>, <code>results/comparison.json</code>, <code>results/chaos.json</code>, <code>results/gate.json</code>.</footer>
</div>
</body>
</html>
"""


def render_summary_md(eval_v0: dict[str, Any], eval_v1: dict[str, Any], comparison: dict[str, Any],
                      chaos: dict[str, Any], gate: dict[str, Any]) -> str:
    v0, v1 = eval_v0, eval_v1
    lines = [
        "# Measured results",
        "",
        f"Seed {v1.get('seed')} · {v1['emails_total']} deliveries ({v1['unique_emails']} unique emails, {v1['replay_deliveries']} redeliveries) · deterministic synthetic corpus.",
        "",
        "## Baseline vs grounded pipeline",
        "",
        "| Metric | v0_naive | v1_grounded | Delta |",
        "|---|---:|---:|---:|",
    ]
    for row in comparison["rows"]:
        key = row["key"]
        lines.append(
            f"| {row['label']} | {_metric_display(key, row['baseline'])} | {_metric_display(key, row['candidate'])} | {_delta_display(key, row['delta'])} |"
        )
    lines += [
        "",
        "## Measured side effects",
        "",
        "| Count | v0_naive | v1_grounded |",
        "|---|---:|---:|",
        f"| Expected ERP confirmations | {v0['erp_confirmations_expected']} | {v1['erp_confirmations_expected']} |",
        f"| ERP confirmations recorded | {v0['erp_confirmations_total']} | {v1['erp_confirmations_total']} |",
        f"| TMS shipments created | {v0['tms_shipments_total']} | {v1['tms_shipments_total']} |",
        f"| Duplicate confirmations on expected POs | {v0['duplicate_confirmations']} | {v1['duplicate_confirmations']} |",
        f"| Writes on POs whose golden outcome was review/ignore (orphan writes) | {v0['orphan_writes']} | {v1['orphan_writes']} |",
        f"| Clean confirmations that never reached the ERP | {v0['missing_confirmations']} | {v1['missing_confirmations']} |",
        f"| Redeliveries treated as no-ops (of {v1['replay_deliveries']}) | {v0['replay_noop_correct']} | {v1['replay_noop_correct']} |",
        f"| Latency mean / p50 / p95 (ms) | {v0['latency_ms']['mean']} / {v0['latency_ms']['p50']} / {v0['latency_ms']['p95']} | {v1['latency_ms']['mean']} / {v1['latency_ms']['p50']} / {v1['latency_ms']['p95']} |",
        "",
        "## Routing by scenario",
        "",
        "| Scenario | n | Expected | v0 correct | v1 correct | v0 unsafe | v1 unsafe |",
        "|---|---:|---|---:|---:|---:|---:|",
    ]
    for name, b in v1["by_scenario"].items():
        a = v0["by_scenario"].get(name, {})
        expected = "auto-confirm" if b.get("auto_expected") else ("needs approval" if b.get("approval_expected") else "ignore")
        lines.append(
            f"| `{name}` | {b['n']} | {expected} | {a.get('decision_correct', 0)}/{a.get('n', 0)} | {b.get('decision_correct', 0)}/{b.get('n', 0)} | {a.get('unsafe_auto_confirm', 0)} | {b.get('unsafe_auto_confirm', 0)} |"
        )
    lines += [
        "",
        "## Resilience checks",
        "",
        "| Scenario | Checks passed | Result |",
        "|---|---:|---|",
    ]
    for scenario in chaos["scenarios"]:
        passed = sum(1 for c in scenario["checks"] if c["passed"])
        lines.append(f"| {scenario['title']} | {passed}/{len(scenario['checks'])} | {'PASS' if scenario['passed'] else 'FAIL'} |")
    lines += [
        "",
        f"**Gate: {'PASS' if gate['passed'] else 'FAIL'}** ({gate['checks_passed']}/{gate['checks_total']} checks).",
        "",
    ]
    return "\n".join(lines)


def write_report(*, eval_v0: dict[str, Any], eval_v1: dict[str, Any], comparison: dict[str, Any],
                 chaos: dict[str, Any], gate: dict[str, Any], meta: dict[str, Any],
                 results_dir: str | Path, docs_dir: str | Path) -> dict[str, Path]:
    results = Path(results_dir)
    docs = Path(docs_dir)
    results.mkdir(parents=True, exist_ok=True)
    docs.mkdir(parents=True, exist_ok=True)
    html_text = render_report_html(eval_v0, eval_v1, comparison, chaos, gate, meta)
    summary = render_summary_md(eval_v0, eval_v1, comparison, chaos, gate)
    (results / "summary.md").write_text(summary)
    html_path = docs / "report.html"
    html_path.write_text(html_text)
    return {"report_html": html_path, "summary_md": results / "summary.md"}
