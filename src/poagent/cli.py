"""Command line interface for the PO confirmation agent."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Optional

import httpx
import uvicorn


def _read_json(path: str) -> Any:
    return json.loads(Path(path).read_text())


def _write_json(path: str, data: Any) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def cmd_generate(args: argparse.Namespace) -> int:
    from .corpus import generate_corpus, write_corpus

    corpus = generate_corpus(seed=args.seed, per_scenario=args.per_scenario)
    out = write_corpus(corpus, args.out)
    print(json.dumps(corpus["meta"], indent=2))
    print(f"written to {out}")
    return 0


def cmd_eval(args: argparse.Namespace) -> int:
    import tempfile
    import shutil

    from .corpus import load_corpus
    from .evaluate import run_evaluation

    corpus = load_corpus(args.corpus)
    scratch = Path(tempfile.mkdtemp(prefix="poagent_eval_"))
    try:
        metrics = run_evaluation(corpus, args.extractor, scratch / "run")
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    _write_json(args.out, metrics)
    keys = ["decision_accuracy", "po_accuracy", "intent_accuracy", "line_f1", "reason_accuracy", "stp_rate",
            "grounded_evidence_rate", "unsafe_auto_confirm", "orphan_writes", "duplicate_confirmations"]
    for key in keys:
        print(f"{key}: {metrics[key]}")
    print(f"written to {args.out}")
    return 0


def cmd_compare(args: argparse.Namespace) -> int:
    from .evaluate import compare_metrics

    comparison = compare_metrics(_read_json(args.baseline), _read_json(args.candidate))
    _write_json(args.out, comparison)
    for row in comparison["rows"]:
        print(f"{row['label']}: {row['baseline']} -> {row['candidate']} ({row['delta']})")
    return 0


def cmd_gate(args: argparse.Namespace) -> int:
    from .evaluate import run_gate

    candidate = _read_json(args.candidate)
    baseline = _read_json(args.baseline) if args.baseline else None
    chaos = _read_json(args.chaos) if args.chaos else None
    gate = run_gate(candidate, baseline, chaos)
    _write_json(args.out, gate)
    for check in gate["checks"]:
        print(f"[{'PASS' if check['passed'] else 'FAIL'}] {check['name']} ({check['detail']})")
    print(f"gate: {'PASS' if gate['passed'] else 'FAIL'} ({gate['checks_passed']}/{gate['checks_total']})")
    return 0 if gate["passed"] else 1


def cmd_demo(args: argparse.Namespace) -> int:
    from .demo import format_demo_summary, run_demo

    result = run_demo(out_dir=args.out_dir, results_dir=args.results_dir, docs_dir=args.docs_dir,
                      seed=args.seed, per_scenario=args.per_scenario)
    print(format_demo_summary(result))
    return 0 if result["gate"]["passed"] else 1


def cmd_serve(args: argparse.Namespace) -> int:
    from .api import agent_app_factory

    if args.state_dir:
        Path(args.state_dir).mkdir(parents=True, exist_ok=True)
        import os

        os.environ["POAGENT_STATE_DIR"] = args.state_dir
    if args.erp_url:
        import os

        os.environ["ERP_URL"] = args.erp_url
    if args.tms_url:
        import os

        os.environ["TMS_URL"] = args.tms_url
    if args.webhook_secret is not None:
        import os

        os.environ["WEBHOOK_SECRET"] = args.webhook_secret
    if args.extractor:
        import os

        os.environ["POAGENT_EXTRACTOR"] = args.extractor
    uvicorn.run(agent_app_factory(), host=args.host, port=args.port, log_level="info")
    return 0


def cmd_seed_erp(args: argparse.Namespace) -> int:
    from .corpus import load_corpus
    from .mock_systems import seed_erp

    corpus = load_corpus(args.corpus)
    inserted = seed_erp(args.db, corpus["po_seed"])
    print(f"seeded {inserted} POs into {args.db}")
    return 0


def cmd_send(args: argparse.Namespace) -> int:
    """POST corpus emails to a running agent API (useful with docker compose up)."""
    from .corpus import load_corpus

    corpus = load_corpus(args.corpus)
    emails = [e for e in corpus["emails"] if not args.scenario or e["scenario"] == args.scenario]
    if args.limit:
        emails = emails[: args.limit]
    ok = 0
    for email in emails:
        try:
            response = httpx.post(f"{args.agent_url.rstrip('/')}/emails", json=email, timeout=15.0, trust_env=args.use_env_proxy)
        except httpx.HTTPError as exc:
            print(f"{email['email_id']} {email['scenario']:<22} ERROR {exc}")
            continue
        if response.status_code != 200:
            print(f"{email['email_id']} {email['scenario']:<22} HTTP {response.status_code}: {response.text[:120]}")
            continue
        result = response.json()
        ok += 1
        print(f"{email['email_id']} {email['scenario']:<22} {str(result.get('decision')):<14} {str(result.get('primary_reason') or '-'):<24} po={result.get('po_number') or '-'} approval={result.get('approval_id') or '-'}")
    print(f"sent {len(emails)} emails, {ok} accepted")
    return 0 if ok == len(emails) else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="poagent", description="PO confirmation agent: synthetic supplier emails, ERP/TMS integrations, approvals and evals.")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("generate", help="generate the synthetic corpus")
    p.add_argument("--out", default="data/corpus")
    p.add_argument("--seed", type=int, default=20261222)
    p.add_argument("--per-scenario", type=int, default=5)
    p.set_defaults(func=cmd_generate)

    p = sub.add_parser("eval", help="evaluate one extractor/agent over a corpus")
    p.add_argument("--corpus", default="data/corpus")
    p.add_argument("--extractor", choices=["v0_naive", "v1_grounded"], default="v1_grounded")
    p.add_argument("--out", default="results/eval_v1.json")
    p.set_defaults(func=cmd_eval)

    p = sub.add_parser("compare", help="compare two evaluation JSON files")
    p.add_argument("--baseline", required=True)
    p.add_argument("--candidate", required=True)
    p.add_argument("--out", default="results/comparison.json")
    p.set_defaults(func=cmd_compare)

    p = sub.add_parser("gate", help="regression gate over an evaluation JSON (and optional baseline/chaos)")
    p.add_argument("--candidate", required=True)
    p.add_argument("--baseline")
    p.add_argument("--chaos")
    p.add_argument("--out", default="results/gate.json")
    p.set_defaults(func=cmd_gate)

    p = sub.add_parser("demo", help="run the full measured demo: corpus, evals, resilience scenarios, gate, report")
    p.add_argument("--out-dir", default="demo_out")
    p.add_argument("--results-dir", default="results")
    p.add_argument("--docs-dir", default="docs")
    p.add_argument("--seed", type=int, default=20261222)
    p.add_argument("--per-scenario", type=int, default=5)
    p.set_defaults(func=cmd_demo)

    p = sub.add_parser("serve", help="serve the agent API")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--state-dir", default="")
    p.add_argument("--erp-url", default="")
    p.add_argument("--tms-url", default="")
    p.add_argument("--webhook-secret", default=None)
    p.add_argument("--extractor", choices=["v0_naive", "v1_grounded"], default=None)
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("seed-erp", help="seed the mock ERP SQLite database from a corpus directory")
    p.add_argument("--db", default="state/erp.db")
    p.add_argument("--corpus", default="data/corpus")
    p.set_defaults(func=cmd_seed_erp)

    p = sub.add_parser("send", help="POST corpus emails to a running agent API")
    p.add_argument("--agent-url", default="http://127.0.0.1:8000")
    p.add_argument("--corpus", default="data/corpus")
    p.add_argument("--scenario", default="")
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--use-env-proxy", action="store_true")
    p.set_defaults(func=cmd_send)
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
