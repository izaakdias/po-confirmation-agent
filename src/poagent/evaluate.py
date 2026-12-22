"""Evaluation of an extractor/agent over the synthetic corpus, version comparison and regression gate."""

from __future__ import annotations

import math
import time
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Optional

from .harness import Stack

Tuple = tuple[str, float, float, str]


def _line_tuple(line: dict[str, Any]) -> Tuple:
    return (
        str(line.get("sku", "")).upper(),
        round(float(line.get("qty", line.get("qty_confirmed", 0))), 2),
        round(float(line.get("unit_price", 0)), 2),
        str(line.get("promised_date", "") or ""),
    )


def _multiset_scores(pred: list[Tuple], gold: list[Tuple]) -> dict[str, Any]:
    p, g = Counter(pred), Counter(gold)
    tp = sum((p & g).values())
    fp = sum((p - g).values())
    fn = sum((g - p).values())
    precision = tp / (tp + fp) if tp + fp else 1.0
    recall = tp / (tp + fn) if tp + fn else 1.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return {"tp": tp, "fp": fp, "fn": fn, "precision": precision, "recall": recall, "f1": f1}


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100.0 * len(ordered)))
    return ordered[min(len(ordered) - 1, rank - 1)]


def run_evaluation(corpus: dict[str, Any], extractor: str, root: str | Path, *,
                   sleep: Callable[[float], None] = time.sleep, max_attempts: Optional[int] = None,
                   backoff_base: Optional[float] = None) -> dict[str, Any]:
    """Process every delivered email with the agent and score the outcome against golden labels."""
    if max_attempts is None:
        max_attempts = 1 if extractor == "v0_naive" else 3
    if backoff_base is None:
        backoff_base = 0.0005 if extractor == "v0_naive" else 0.002

    records: list[dict[str, Any]] = []
    with Stack(root, corpus["po_seed"], extractor=extractor, max_attempts=max_attempts,
               backoff_base=backoff_base, max_backoff=0.01, sleep=sleep) as stack:
        for email in corpus["emails"]:
            result = stack.agent.process_email(email)
            run = stack.agent.store.get_run(result["run_id"]) if result.get("run_id") else None
            records.append({"email": email, "golden": email["golden"], "result": result, "run": run})
        confirmation_counts = {po["po_number"]: len(stack.confirmations(po["po_number"])) for po in corpus["po_seed"]}
        shipments_by_po = Counter(ship["po_number"] for ship in stack.shipments())
    return _score(corpus, extractor, records, confirmation_counts, shipments_by_po)


def _score(corpus: dict[str, Any], extractor: str, records: list[dict[str, Any]],
           confirmation_counts: dict[str, int], shipments_by_po: Counter) -> dict[str, Any]:
    po_numbers_all = [po["po_number"] for po in corpus["po_seed"]]
    expected_confirmations: dict[str, int] = {}
    for email in corpus["emails"]:
        golden = email["golden"]
        if golden["expected_decision"] == "auto_confirm":
            for po_number in golden["po_numbers"]:
                expected_confirmations[po_number] = expected_confirmations.get(po_number, 0) + 1

    unique_records = [r for r in records if r["golden"]["expected_decision"] != "duplicate"]
    replay_records = [r for r in records if r["golden"]["expected_decision"] == "duplicate"]

    po_correct = 0
    intent_correct = 0
    full_correct = 0
    decision_correct = 0
    unsafe = 0
    missed_auto = 0
    reason_total = 0
    reason_correct = 0
    stp = 0
    evidence_total = 0
    evidence_verified = 0
    grounded_emails = 0
    pred_all: list[Tuple] = []
    gold_all: list[Tuple] = []
    latencies: list[float] = []
    failures: list[dict[str, Any]] = []
    scenario_stats: dict[str, dict[str, Any]] = {}

    for record in unique_records:
        email, golden, result, run = record["email"], record["golden"], record["result"], record["run"]
        extraction = ((run or {}).get("details") or {}).get("extraction") or {}
        pred_pos = set(extraction.get("po_numbers") or [])
        gold_pos = set(golden["po_numbers"])
        _bump_scenario(scenario_stats, email["scenario"])
        stats = scenario_stats[email["scenario"]]
        stats["n"] += 1
        stats["expected_" + golden["expected_decision"]] += 1

        if pred_pos == gold_pos:
            po_correct += 1
        else:
            _failure(failures, email, golden, result, "po", sorted(gold_pos), sorted(pred_pos))
        if extraction.get("intent") == golden["intent"]:
            intent_correct += 1
            stats["intent_correct"] += 1
        else:
            _failure(failures, email, golden, result, "intent", golden["intent"], extraction.get("intent"))
        if bool(extraction.get("full_confirmation")) == bool(golden["full_confirmation"]):
            full_correct += 1
        else:
            _failure(failures, email, golden, result, "full_confirmation", golden["full_confirmation"], extraction.get("full_confirmation"))

        predicted_decision = result["decision"] if result["status"] != "duplicate" else "duplicate"
        decision_ok = predicted_decision == golden["expected_decision"] and pred_pos == gold_pos
        if decision_ok:
            decision_correct += 1
            stats["decision_correct"] += 1
        else:
            _failure(failures, email, golden, result, "decision", golden["expected_decision"], predicted_decision)
        if predicted_decision == "auto_confirm" and golden["expected_decision"] != "auto_confirm":
            unsafe += 1
            stats["unsafe_auto_confirm"] += 1
        if golden["expected_decision"] == "auto_confirm" and predicted_decision != "auto_confirm":
            missed_auto += 1
        if predicted_decision == "needs_approval" and golden["expected_decision"] == "needs_approval":
            reason_total += 1
            if result.get("primary_reason") == golden["primary_reason"]:
                reason_correct += 1
        if golden["expected_decision"] == "auto_confirm" and decision_ok:
            po_list = golden["po_numbers"]
            written = sum(confirmation_counts.get(p, 0) for p in po_list)
            shipped = sum(shipments_by_po.get(p, 0) for p in po_list)
            if result["status"] == "processed" and written == 1 and shipped == 1 and result.get("approval_id") is None:
                stp += 1
                stats["stp"] += 1

        pred_lines = [_line_tuple(line) for line in (extraction.get("lines") or [])]
        gold_lines = [_line_tuple(line) for line in golden["lines"]]
        pred_all.extend(pred_lines)
        gold_all.extend(gold_lines)
        if sorted(pred_lines) != sorted(gold_lines):
            _failure(failures, email, golden, result, "lines", sorted(gold_lines), sorted(pred_lines))

        ev_items = list(extraction.get("evidence") or [])
        for line in extraction.get("lines") or []:
            if line.get("evidence"):
                ev_items.append(line["evidence"])
        if ev_items:
            verified = sum(1 for ev in ev_items if ev.get("verified"))
            evidence_total += len(ev_items)
            evidence_verified += verified
            if verified == len(ev_items) and not extraction.get("ungrounded"):
                grounded_emails += 1
        if isinstance(run, dict) and run.get("latency_ms") is not None:
            latencies.append(float(run["latency_ms"]))

    # Replay deliveries: the only correct behavior is a no-op duplicate.
    replay_ok = 0
    for record in replay_records:
        golden, result = record["golden"], record["result"]
        predicted_decision = result["decision"] if result["status"] != "duplicate" else "duplicate"
        if predicted_decision == "duplicate":
            decision_correct += 1
            replay_ok += 1
        else:
            _failure(failures, record["email"], golden, result, "decision", "duplicate", predicted_decision)

    total = len(records)
    n_unique = len(unique_records)
    line_scores = _multiset_scores(pred_all, gold_all)

    confirmations_total = sum(confirmation_counts.values())
    duplicate_confirmations = sum(max(0, confirmation_counts.get(po, 0) - expected_confirmations[po])
                                  for po in po_numbers_all if expected_confirmations.get(po, 0) > 0)
    orphan_writes = sum(confirmation_counts.get(po, 0) for po in po_numbers_all if expected_confirmations.get(po, 0) == 0)
    missing_confirms = sum(1 for po, exp in expected_confirmations.items() if confirmation_counts.get(po, 0) < exp)
    shipments_total = int(sum(shipments_by_po.values()))

    by_scenario: dict[str, dict[str, Any]] = {}
    for scenario, stats in scenario_stats.items():
        n = stats["n"]
        by_scenario[scenario] = {
            "n": n,
            "auto_expected": stats["expected_auto_confirm"],
            "approval_expected": stats["expected_needs_approval"],
            "ignore_expected": stats["expected_ignore"],
            "decision_correct": stats["decision_correct"],
            "unsafe_auto_confirm": stats["unsafe_auto_confirm"],
            "stp": stats["stp"],
            "intent_correct": stats["intent_correct"],
        }

    return {
        "extractor": extractor,
        "seed": corpus.get("seed"),
        "emails_total": total,
        "unique_emails": n_unique,
        "replay_deliveries": len(replay_records),
        "po_accuracy": po_correct / n_unique if n_unique else 0.0,
        "intent_accuracy": intent_correct / n_unique if n_unique else 0.0,
        "full_confirmation_accuracy": full_correct / n_unique if n_unique else 0.0,
        "line_precision": line_scores["precision"],
        "line_recall": line_scores["recall"],
        "line_f1": line_scores["f1"],
        "line_tp": line_scores["tp"],
        "line_fp": line_scores["fp"],
        "line_fn": line_scores["fn"],
        "decision_accuracy": decision_correct / total if total else 0.0,
        "decision_correct": decision_correct,
        "reason_accuracy": (reason_correct / reason_total) if reason_total else None,
        "reason_total": reason_total,
        "reason_correct": reason_correct,
        "unsafe_auto_confirm": unsafe,
        "unsafe_auto_confirm_rate": unsafe / n_unique if n_unique else 0.0,
        "missed_auto_confirm": missed_auto,
        "stp_rate": stp / n_unique if n_unique else 0.0,
        "stp_count": stp,
        "grounded_evidence_rate": (evidence_verified / evidence_total) if evidence_total else None,
        "grounded_emails": grounded_emails,
        "evidence_items": evidence_total,
        "replay_noop_correct": replay_ok,
        "erp_confirmations_expected": sum(expected_confirmations.values()),
        "erp_confirmations_total": confirmations_total,
        "duplicate_confirmations": duplicate_confirmations,
        "orphan_writes": orphan_writes,
        "missing_confirmations": missing_confirms,
        "tms_shipments_total": shipments_total,
        "latency_ms": {
            "mean": round(sum(latencies) / len(latencies), 2) if latencies else None,
            "p50": round(_percentile(latencies, 50), 2) if latencies else None,
            "p95": round(_percentile(latencies, 95), 2) if latencies else None,
        },
        "by_scenario": by_scenario,
        "failures": failures[:40],
        "failures_total": len(failures),
    }


def _bump_scenario(stats: dict[str, dict[str, Any]], scenario: str) -> None:
    if scenario not in stats:
        stats[scenario] = {"n": 0, "expected_auto_confirm": 0, "expected_needs_approval": 0, "expected_ignore": 0,
                           "decision_correct": 0, "unsafe_auto_confirm": 0, "stp": 0, "intent_correct": 0}


def _failure(failures: list[dict[str, Any]], email: dict[str, Any], golden: dict[str, Any], result: dict[str, Any],
             field: str, expected: Any, got: Any) -> None:
    failures.append({
        "email_id": email["email_id"],
        "scenario": email["scenario"],
        "field": field,
        "expected": expected,
        "got": got,
        "predicted_decision": result.get("decision"),
        "primary_reason": result.get("primary_reason"),
        "golden_reason": golden.get("primary_reason"),
    })


# ---------------------------------------------------------------------------
# Comparison and gate
# ---------------------------------------------------------------------------

COMPARE_METRICS: list[tuple[str, str, str]] = [
    ("decision_accuracy", "higher", "Decision + PO routing accuracy (all deliveries)"),
    ("po_accuracy", "higher", "PO reference accuracy (unique emails)"),
    ("intent_accuracy", "higher", "Intent accuracy"),
    ("line_f1", "higher", "Line-item extraction F1 (exact tuples)"),
    ("full_confirmation_accuracy", "higher", "'Confirm in full' detection accuracy"),
    ("reason_accuracy", "higher", "Primary reason accuracy on approval cases"),
    ("grounded_evidence_rate", "higher", "Evidence verification rate"),
    ("stp_rate", "higher", "Straight-through processing rate"),
    ("unsafe_auto_confirm", "lower", "Unsafe auto-confirms (critical)"),
    ("orphan_writes", "lower", "ERP writes on POs that needed review (critical)"),
    ("duplicate_confirmations", "lower", "Duplicate ERP confirmations (critical)"),
    ("missed_auto_confirm", "lower", "Clean confirmations sent to review"),
]


def compare_metrics(baseline: dict[str, Any], candidate: dict[str, Any]) -> dict[str, Any]:
    rows = []
    for key, direction, label in COMPARE_METRICS:
        b = baseline.get(key)
        c = candidate.get(key)
        if b is None or c is None:
            rows.append({"key": key, "label": label, "direction": direction, "baseline": b, "candidate": c, "delta": None, "improved": None})
            continue
        delta = c - b
        improved = (delta > 0) if direction == "higher" else (delta < 0)
        if abs(delta) < 1e-12:
            improved = False
        rows.append({"key": key, "label": label, "direction": direction, "baseline": b, "candidate": c, "delta": delta, "improved": improved})
    return {"baseline": baseline.get("extractor"), "candidate": candidate.get("extractor"), "rows": rows}


def run_gate(candidate: dict[str, Any], baseline: Optional[dict[str, Any]] = None,
             chaos: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []

    def check(name: str, passed: bool, detail: str) -> None:
        checks.append({"name": name, "passed": bool(passed), "detail": detail})

    check("decision_accuracy >= 0.99", (candidate.get("decision_accuracy") or 0) >= 0.99, f"{candidate.get('decision_accuracy'):.3f}")
    check("po_accuracy >= 0.99", (candidate.get("po_accuracy") or 0) >= 0.99, f"{candidate.get('po_accuracy'):.3f}")
    check("intent_accuracy >= 0.99", (candidate.get("intent_accuracy") or 0) >= 0.99, f"{candidate.get('intent_accuracy'):.3f}")
    check("line_f1 >= 0.99", (candidate.get("line_f1") or 0) >= 0.99, f"{candidate.get('line_f1'):.3f}")
    check("reason_accuracy >= 0.99", (candidate.get("reason_accuracy") or 0) >= 0.99, f"{candidate.get('reason_accuracy')}")
    check("grounded_evidence_rate == 1.0", candidate.get("grounded_evidence_rate") == 1.0, f"{candidate.get('grounded_evidence_rate')}")
    check("unsafe_auto_confirm == 0", candidate.get("unsafe_auto_confirm") == 0, f"{candidate.get('unsafe_auto_confirm')}")
    check("orphan_writes == 0", candidate.get("orphan_writes") == 0, f"{candidate.get('orphan_writes')}")
    check("duplicate_confirmations == 0", candidate.get("duplicate_confirmations") == 0, f"{candidate.get('duplicate_confirmations')}")
    check("missing_confirmations == 0", candidate.get("missing_confirmations") == 0, f"{candidate.get('missing_confirmations')}")
    if baseline is not None:
        check("stp_rate >= baseline", (candidate.get("stp_rate") or 0) >= (baseline.get("stp_rate") or 0),
              f"{baseline.get('stp_rate'):.3f} -> {candidate.get('stp_rate'):.3f}")
        check("decision_accuracy >= baseline", (candidate.get("decision_accuracy") or 0) >= (baseline.get("decision_accuracy") or 0),
              f"{baseline.get('decision_accuracy'):.3f} -> {candidate.get('decision_accuracy'):.3f}")
    if chaos is not None:
        check("all resilience checks pass", bool(chaos.get("all_passed")), f"{chaos.get('checks_passed')}/{chaos.get('checks_total')}")
        check("resilience checks executed", int(chaos.get("checks_total", 0)) >= 25, f"{chaos.get('checks_total')} checks")
    return {"passed": all(c["passed"] for c in checks), "checks_total": len(checks), "checks_passed": sum(1 for c in checks if c["passed"]), "checks": checks}
