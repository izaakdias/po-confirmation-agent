"""One-command reproducible demo: generate corpus, evaluate v0/v1, run resilience scenarios, gate, report."""

from __future__ import annotations

import json
import shutil
import tempfile
from pathlib import Path
from typing import Any

from .chaos import run_chaos
from .corpus import DEFAULT_SEED, generate_corpus
from .evaluate import compare_metrics, run_evaluation, run_gate
from .report import write_report


def _dump(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def run_demo(*, out_dir: str | Path = "demo_out", results_dir: str | Path = "results",
             docs_dir: str | Path = "docs", seed: int = DEFAULT_SEED, per_scenario: int = 5,
             write_outputs: bool = True) -> dict[str, Any]:
    corpus = generate_corpus(seed=seed, per_scenario=per_scenario)
    scratch = Path(tempfile.mkdtemp(prefix="poagent_demo_"))
    try:
        eval_v0 = run_evaluation(corpus, "v0_naive", scratch / "v0")
        eval_v1 = run_evaluation(corpus, "v1_grounded", scratch / "v1")
        comparison = compare_metrics(eval_v0, eval_v1)
        chaos = run_chaos(corpus, scratch / "chaos")
        gate = run_gate(eval_v1, eval_v0, chaos)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)

    outputs: dict[str, Any] = {}
    if write_outputs:
        results = Path(results_dir)
        out = Path(out_dir)
        _dump(results / "eval_v0.json", eval_v0)
        _dump(results / "eval_v1.json", eval_v1)
        _dump(results / "comparison.json", comparison)
        _dump(results / "chaos.json", chaos)
        _dump(results / "gate.json", gate)
        paths = write_report(eval_v0=eval_v0, eval_v1=eval_v1, comparison=comparison, chaos=chaos,
                             gate=gate, meta=corpus["meta"], results_dir=results_dir, docs_dir=docs_dir)
        out.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(paths["report_html"], out / "report.html")
        shutil.copyfile(paths["summary_md"], out / "summary.md")
        outputs = {"report_html": str(out / "report.html"), "summary_md": str(out / "summary.md"),
                   "results_dir": str(results), "docs_dir": str(docs_dir)}
    return {"corpus_meta": corpus["meta"], "eval_v0": eval_v0, "eval_v1": eval_v1,
            "comparison": comparison, "chaos": chaos, "gate": gate, "outputs": outputs}


def format_demo_summary(result: dict[str, Any]) -> str:
    v0, v1, chaos, gate = result["eval_v0"], result["eval_v1"], result["chaos"], result["gate"]
    lines = [
        f"Seed {result['corpus_meta']['seed']} | {v1['emails_total']} deliveries | {v1['unique_emails']} unique emails | {result['corpus_meta']['po_count']} POs",
        "",
        f"{'Metric':<52}{'v0_naive':>14}{'v1_grounded':>16}",
        "-" * 82,
    ]

    def pct(x: Any) -> str:
        return "n/a" if x is None else f"{x * 100:.1f}%"

    rows = [
        ("Routing accuracy (decision + PO)", pct(v0["decision_accuracy"]), pct(v1["decision_accuracy"])),
        ("PO reference accuracy", pct(v0["po_accuracy"]), pct(v1["po_accuracy"])),
        ("Intent accuracy", pct(v0["intent_accuracy"]), pct(v1["intent_accuracy"])),
        ("Line-item F1 (exact tuples)", pct(v0["line_f1"]), pct(v1["line_f1"])),
        ("Evidence verification", pct(v0["grounded_evidence_rate"]), pct(v1["grounded_evidence_rate"])),
        ("Straight-through rate", pct(v0["stp_rate"]), pct(v1["stp_rate"])),
        ("Unsafe auto-confirms", str(v0["unsafe_auto_confirm"]), str(v1["unsafe_auto_confirm"])),
        ("Orphan ERP writes (needed review)", str(v0["orphan_writes"]), str(v1["orphan_writes"])),
        ("Duplicate ERP confirmations", str(v0["duplicate_confirmations"]), str(v1["duplicate_confirmations"])),
        ("Missing clean confirmations", str(v0["missing_confirmations"]), str(v1["missing_confirmations"])),
        ("ERP confirmations recorded", str(v0["erp_confirmations_total"]), str(v1["erp_confirmations_total"])),
        ("TMS shipments created", str(v0["tms_shipments_total"]), str(v1["tms_shipments_total"])),
    ]
    for label, a, b in rows:
        lines.append(f"{label:<52}{a:>14}{b:>16}")
    lines += [
        "",
        f"Resilience: {chaos['scenarios_passed']}/{chaos['scenarios_total']} scenarios, {chaos['checks_passed']}/{chaos['checks_total']} checks passed",
        f"Gate: {'PASS' if gate['passed'] else 'FAIL'} ({gate['checks_passed']}/{gate['checks_total']})",
    ]
    failed = [c for c in gate["checks"] if not c["passed"]]
    for check in failed:
        lines.append(f"  FAILED: {check['name']} -> {check['detail']}")
    if result.get("outputs"):
        lines.append(f"Report: {result['outputs']['report_html']}")
    return "\n".join(lines)
