from __future__ import annotations

import json

from poagent.demo import format_demo_summary, run_demo
from poagent.evaluate import compare_metrics, run_gate


def test_full_demo_passes_gate_and_writes_report(tmp_path):
    result = run_demo(out_dir=tmp_path / "demo", results_dir=tmp_path / "results", docs_dir=tmp_path / "docs")
    v0, v1, chaos, gate = result["eval_v0"], result["eval_v1"], result["chaos"], result["gate"]

    assert result["corpus_meta"]["deliveries"] == 78
    assert v1["emails_total"] == 78 and v1["unique_emails"] == 75 and v1["replay_deliveries"] == 3

    # v1_grounded: every routing decision, extraction and safety property holds.
    assert v1["decision_correct"] == 78 and v1["decision_accuracy"] == 1.0
    assert v1["po_accuracy"] == 1.0 and v1["intent_accuracy"] == 1.0 and v1["full_confirmation_accuracy"] == 1.0
    assert v1["line_f1"] == 1.0 and v1["reason_accuracy"] == 1.0
    assert v1["grounded_evidence_rate"] == 1.0 and v1["evidence_items"] > 0
    assert v1["unsafe_auto_confirm"] == 0 and v1["orphan_writes"] == 0 and v1["duplicate_confirmations"] == 0
    assert v1["missing_confirmations"] == 0
    assert v1["stp_count"] == 20 and v1["erp_confirmations_total"] == 20 and v1["tms_shipments_total"] == 20
    assert v1["erp_confirmations_expected"] == 20
    assert v1["replay_noop_correct"] == 3
    assert v1["failures"] == []
    assert v1["latency_ms"]["mean"] is not None

    # v0_naive: flat regex baseline fails in the documented, measurable ways.
    assert v0["decision_accuracy"] < 0.5
    assert v0["unsafe_auto_confirm"] >= 40
    assert v0["orphan_writes"] >= 40
    assert v0["duplicate_confirmations"] == 3
    assert v0["missing_confirmations"] >= 1
    assert v0["replay_noop_correct"] == 0
    assert v0["grounded_evidence_rate"] is None
    assert v0["reason_accuracy"] is None
    assert v0["erp_confirmations_total"] > v1["erp_confirmations_total"]

    # Resilience scenarios all pass, and the gate passes with real thresholds.
    assert chaos["all_passed"] is True
    assert chaos["scenarios_passed"] == 8 and chaos["scenarios_total"] == 8
    assert chaos["checks_total"] >= 100
    assert gate["passed"] is True and gate["checks_passed"] == gate["checks_total"]
    assert gate["checks_total"] >= 14

    # Outputs are written and self-contained.
    for name in ("eval_v0.json", "eval_v1.json", "comparison.json", "chaos.json", "gate.json", "summary.md"):
        assert (tmp_path / "results" / name).exists(), name
    assert (tmp_path / "docs" / "report.html").exists()
    assert (tmp_path / "demo" / "report.html").exists()
    html = (tmp_path / "docs" / "report.html").read_text()
    for needle in ("measured evaluation report", "v0_naive", "v1_grounded", "Resilience and integration checks", "Regression gate", "Unsafe auto-confirm"):
        assert needle in html
    assert 'src="http' not in html and 'href="http' not in html and "<script" not in html  # self-contained, no external assets
    summary = (tmp_path / "results" / "summary.md").read_text()
    assert "Gate: PASS" in summary and "Routing by scenario" in summary

    text = format_demo_summary(result)
    assert "Gate: PASS" in text and "Resilience: 8/8 scenarios" in text


def test_gate_fails_on_unsafe_baseline(tmp_path):
    from poagent.corpus import generate_corpus
    from poagent.evaluate import run_evaluation

    corpus = generate_corpus(seed=11, per_scenario=2)
    v0 = run_evaluation(corpus, "v0_naive", tmp_path / "v0")
    gate = run_gate(v0)
    assert gate["passed"] is False
    failed = {c["name"] for c in gate["checks"] if not c["passed"]}
    assert "unsafe_auto_confirm == 0" in failed
    assert "orphan_writes == 0" in failed
    assert "grounded_evidence_rate == 1.0" in failed


def test_compare_metrics_flags_improvement_direction():
    baseline = {"extractor": "a", "decision_accuracy": 0.5, "po_accuracy": 0.9, "intent_accuracy": 0.9, "line_f1": 0.9,
                "full_confirmation_accuracy": 0.8, "reason_accuracy": None, "grounded_evidence_rate": None, "stp_rate": 0.2,
                "unsafe_auto_confirm": 40, "orphan_writes": 45, "duplicate_confirmations": 3, "missed_auto_confirm": 0}
    candidate = {"extractor": "b", "decision_accuracy": 1.0, "po_accuracy": 1.0, "intent_accuracy": 1.0, "line_f1": 1.0,
                 "full_confirmation_accuracy": 1.0, "reason_accuracy": 1.0, "grounded_evidence_rate": 1.0, "stp_rate": 0.27,
                 "unsafe_auto_confirm": 0, "orphan_writes": 0, "duplicate_confirmations": 0, "missed_auto_confirm": 0}
    comparison = compare_metrics(baseline, candidate)
    rows = {row["key"]: row for row in comparison["rows"]}
    assert rows["decision_accuracy"]["improved"] is True and rows["decision_accuracy"]["delta"] == 0.5
    assert rows["unsafe_auto_confirm"]["improved"] is True and rows["unsafe_auto_confirm"]["delta"] == -40
    assert rows["missed_auto_confirm"]["improved"] is False and rows["missed_auto_confirm"]["delta"] == 0
    assert rows["reason_accuracy"]["delta"] is None and rows["reason_accuracy"]["improved"] is None
