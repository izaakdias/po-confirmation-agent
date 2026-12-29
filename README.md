# po-confirmation-agent

**Human-in-the-loop PO confirmation agent for supply-chain operations.** It turns messy supplier emails into evidence-grounded line items, reconciles them against an ERP purchase order, auto-confirms clean confirmations with idempotent ERP/TMS writes, and routes every variance, substitution, currency mismatch, unknown PO or supplier question to a human approval queue — with an audit trail, retries and dead-letter replay.

One command generates a deterministic synthetic corpus, runs a flat-regex baseline and the grounded pipeline against real local HTTP mocks of an ERP and a TMS, fires resilience scenarios, applies a regression gate and writes the report. Everything is synthetic, offline and free of API keys: Python 3.11+, FastAPI, SQLite.

```bash
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/poagent demo --out-dir demo_out        # ~10 s; writes the report and runs the gate
open demo_out/report.html
```

![CI](https://github.com/izaakdias/po-confirmation-agent/actions/workflows/ci.yml/badge.svg) ![Tests](https://img.shields.io/badge/tests-111%20passing-0f7b52) ![Routing accuracy](https://img.shields.io/badge/routing%20accuracy-25.6%25%20%E2%86%92%20100%25-1f4fd8) ![Unsafe auto-confirms](https://img.shields.io/badge/unsafe%20auto--confirms-45%20%E2%86%92%200-0f7b52) ![Resilience checks](https://img.shields.io/badge/resilience%20checks-136%2F136%20passing-0f7b52)

![Evaluation report preview](docs/report_preview.png)

## The problem

A supplier reply to a purchase order is rarely a clean "yes". It may confirm the wrong PO from a quoted thread, restate prices in another currency, ship 60% of a line and backorder the rest, substitute a part, promise a later date, ask a question first, or simply decline. Confirming the wrong PO, or silently accepting a price change, is real financial exposure. The work that prevents it is mostly integration work: extract with evidence, compare against the system of record, decide **fail-closed**, write **idempotently**, and keep a queue with an audit trail for everything a human should decide.

This repository is a working demo of that workflow end to end, with the numbers measured by its own harness:

- **Supplier email intake** — newest-message extraction (bottom-posted and top-posted quotes, Outlook-style blocks), HTML tables, pipe tables with different headers, bullet lines, CSV attachments, several date and price formats, PO reference variants.
- **Evidence-grounded extraction** — every PO reference, intent and line item carries `{snippet, source, verified}`; a grounding gate rejects snippets that are not found in the source.
- **Reconciliation against the ERP PO** — price tolerance ±0.5%, promised date up to +2 days after the required date, exact quantity, SKU match, currency match, sender-domain match; 19 explicit reason codes with severity ordering.
- **Idempotent execution** — deterministic `Idempotency-Key`s for ERP confirmations and TMS shipments, Message-ID dedupe on intake, retries with backoff, dead-letter and replay, and continuation after partial failure (TMS down after the ERP already committed).
- **Human approval queue** — approve executes the proposed action once; reject writes nothing and replies to the supplier; a second decision returns `409` and never duplicates a side effect.
- **Signed webhooks** — HMAC-SHA256 over `timestamp.raw_body`, 300 s tolerance, event-id dedupe, unknown event types recorded as ignored, and an ERP mirror table updated from events.
- **Evals and a regression gate** — golden corpus, baseline vs grounded pipeline, per-scenario breakdown, measured side effects in the ERP/TMS, and a gate that fails on any unsafe write.

## Architecture

```
supplier email (JSON)
      │  POST /emails
      ▼
┌───────────────────────────── po-confirmation-agent ──────────────────────────────┐
│ 1 intake      Message-ID dedupe → store raw email                                │
│ 2 extract     newest message only: PO refs, intent, lines with evidence         │
│ 3 gate        snippet must exist in its source, else "ungrounded"                │
│ 4 policy      GET PO from ERP → reconcile → decision + reason codes             │
│                                                                                   │
│      auto_confirm ──► 5 execute: ERP confirmation → TMS shipment → reply outbox  │
│      needs_approval ─► approval queue ──► human approve / reject ──► execute     │
│      ignore ─────────► archive                                                    │
│                                                                                   │
│ 6 state       SQLite: emails, runs, approvals, outbox, audit, side effects,      │
│               webhook events, ERP mirror.  Retries re-drive failed side effects   │
│               with the same idempotency keys.                                     │
└──────────┬──────────────────────────────────────────────▲─────────────────────────┘
           │ REST + Idempotency-Key                      │ POST /webhooks/erp
           ▼                                              │ HMAC signature + timestamp
   mock ERP (FastAPI + SQLite)                    mock TMS (FastAPI + SQLite)
   POs, confirmations, idempotency,               shipments, idempotency,
   fault injection, signed events                 fault injection
```

The ERP and TMS mocks are real HTTP services with their own SQLite databases, idempotency stores and fault injection, so retries, conflicts and webhooks are exercised over the wire rather than mocked in-process.

## Corpus

`generate_corpus(seed=20261222)` produces **75 unique supplier emails** (5 per scenario) plus **3 redeliveries** = **78 deliveries** against **75 seeded POs**. All companies, people, domains (`.example`), products, prices and documents are fictional; regenerating with the same seed is byte-identical.

| Scenario | n | What is messy or risky | Expected outcome |
|---|---:|---|---|
| `clean_confirm` | 5 | Table (3 header styles), HTML table, bullet list, two date formats, one line inside the ±0.5% price tolerance | auto-confirm |
| `clean_confirm_full` | 5 | Prose "confirm in full", no line items; must use PO terms | auto-confirm |
| `clean_confirm_csv` | 5 | Lines only in a CSV attachment | auto-confirm |
| `clean_confirm_thread` | 5 | Quoted older thread (with a different, real PO) above the reply in 4 of 5 | auto-confirm the newest PO |
| `price_variance` | 5 | One line 4–12% above the PO price | approval: `price_variance` |
| `qty_short` | 5 | One line 55–85% of ordered quantity, remainder backordered | approval: `qty_variance` |
| `date_slip` | 5 | One line promised 5–12 days after the required date | approval: `date_slip` |
| `substitution` | 5 | One PO line replaced by an equivalent, unknown SKU | approval: `substitution` |
| `supplier_changes` | 5 | 3 declines ("cannot accept", out of capacity) + 2 requests to revise the price before confirming | approval: `supplier_rejected` / `supplier_change_request` |
| `currency_mismatch` | 5 | USD PO, confirmation quoted in EUR (converted prices look like a price cut) | approval: `currency_mismatch` |
| `unknown_po` | 5 | PO number that does not exist in the ERP | approval: `unknown_po` |
| `supplier_mismatch` | 5 | Valid PO and lines, but sent from another supplier's domain | approval: `supplier_mismatch` |
| `supplier_question` | 5 | Question before confirming (ship-to, incoterm, partial delivery) | approval: `supplier_question` |
| `multi_po` | 5 | One email confirming two POs | approval: `multiple_pos` |
| `non_actionable` | 5 | Out-of-office replies, newsletter, promotion, automated ticket acknowledgement | ignore |
| redeliveries | 3 | Clean emails delivered again with the same Message-ID | duplicate no-op |

Only 20 of the 75 unique emails are clean confirmations; the rest are exceptions on purpose. The straight-through rate therefore reflects the corpus mix, not a real mailbox — the safety metrics are the ones that matter.

## Measured results

Seed `20261222`, 78 deliveries (75 unique emails, 3 redeliveries), macOS / Apple M1 Pro / Python 3.14.7. Both extractors run over the same corpus against a fresh, identically seeded ERP and TMS. Raw runs: [`results/eval_v0.json`](results/eval_v0.json), [`results/eval_v1.json`](results/eval_v1.json), [`results/comparison.json`](results/comparison.json), [`results/chaos.json`](results/chaos.json), [`results/gate.json`](results/gate.json); full report: [`docs/report.html`](docs/report.html).

`v0_naive` is a flat-regex baseline: first PO number in the raw body wins, quoted threads are not stripped, attachments are ignored, anything mentioning a known PO is confirmed, writes use random keys and there are no retries. `v1_grounded` is the pipeline described above.

| Metric | v0_naive | v1_grounded | Delta |
|---|---:|---:|---:|
| Routing accuracy — decision + PO reference (all deliveries) | 25.6% | **100.0%** | +74.4 pp |
| PO reference accuracy (unique emails) | 93.3% | **100.0%** | +6.7 pp |
| Intent accuracy | 86.7% | **100.0%** | +13.3 pp |
| Line-item extraction F1 (exact SKU/qty/price/date tuples) | 93.4% | **100.0%** | +6.6 pp |
| "Confirm in full" detection accuracy | 80.0% | **100.0%** | +20.0 pp |
| Primary reason accuracy on approval cases | n/a | **100.0%** | — |
| Evidence verification rate | n/a (no evidence emitted) | **100.0%** (296/296 snippets) | — |
| Straight-through processing rate | 16.0% | **26.7%** | +10.7 pp |
| **Unsafe auto-confirms** (critical) | 45 | **0** | −45 |
| **ERP writes on POs that needed review** (critical) | 49 | **0** | −49 |
| **Duplicate ERP confirmations** (critical) | 3 | **0** | −3 |
| Clean confirmations that never reached the ERP | 4 | **0** | −4 |
| ERP confirmations recorded (20 expected) | 68 | **20** | −48 |
| TMS shipments created | 68 | **20** | −48 |
| Redeliveries correctly treated as no-ops (of 3) | 0 | **3** | +3 |
| Latency per email, mean / p50 / p95 (ms, local HTTP + SQLite) | 19.56 / 15.10 / 34.96 | **7.07 / 2.93 / 19.66** | — |

**Resilience:** 8/8 scenarios, **136/136 checks** pass against real local HTTP services (`results/chaos.json`). **Regression gate:** PASS, 14/14 checks (`results/gate.json`).

### Why it failed → what changed → number

| Failure mode observed in `v0_naive` | Change in `v1_grounded` | Measured effect |
|---|---|---|
| **Quoted thread wins**: in 4 of 5 thread emails the older quoted PO appears before the reply, so the baseline confirms the wrong (older) PO. `clean_confirm_thread` routing 0/5; 4 clean POs never confirmed. | Strip quoted blocks (`>` lines, "On … wrote:", Outlook separators) and parse only the newest message; the grounding gate cites the line the PO number came from. | PO reference accuracy 93.3% → **100%**; thread routing 0/5 → **5/5**; clean confirmations never confirmed 4 → **0**; writes on old quoted POs 4 → **0**. |
| **Attachment blindness**: CSV lines are ignored, so the email looks like "confirm in full" (5/5 CSV emails misdetected; 18 line items missing: 128 TP / 0 FP / 18 FN for the baseline). | Parse CSV attachments with the same header-mapping and attach each row as evidence from `attachment:<filename>`. | Line-item F1 93.4% → **100%**; "confirm in full" accuracy 80.0% → **100%**; evidence verified 296/296. |
| **Confirm anything with a PO**: price increases, short shipments, delayed lines, substitutions, EUR quotes on USD POs, declines, questions and two-PO emails are all auto-confirmed (45 unsafe auto-confirms, 49 writes on POs whose golden outcome was review/ignore). | Ordered intent rules (non-actionable → change request → reject → question → confirm) + reconciliation against the ERP PO (price ±0.5%, date +2 days, exact qty, SKU, currency, sender domain) + fail-closed routing with reason codes and proposed actions. | Unsafe auto-confirms 45 → **0**; ERP writes on review/ignore POs 49 → **0**; routing accuracy 25.6% → **100%**; primary reason accuracy n/a → **100%**. |
| **No dedupe or idempotency**: each redelivery is processed again and written with a fresh key (3 duplicate confirmations), and a retry would duplicate a committed write. | Message-ID dedupe on intake; deterministic `Idempotency-Key`s derived from Message-ID + PO + canonical payload; ERP replay returns the original response (`Idempotent-Replayed: true`) and a key reused with a different payload returns `409`. | Duplicate ERP confirmations 3 → **0**; redeliveries treated as no-ops 0/3 → **3/3**; 503-after-commit scenario: 1 confirmation, attempts 2. |
| **No retries**: a transient ERP 503 loses the confirmation; an outage leaves nothing to replay. | Retries with exponential backoff on 5xx/429/transport errors only; exhausted retries dead-letter the side effect with the requested lines; `POST /retries` replays with the same key and skips already-succeeded steps. | Flaky ERP recovers on attempt 3 (1 confirmation); dead-letter replay confirms exactly once (4 total attempts); TMS outage after ERP commit retries only TMS (ERP attempts stay 1). |
| **No evidence trail**: the baseline emits no evidence and keeps no audit of why something was confirmed. | Every PO reference, intent and line carries a snippet + source; the gate marks values whose snippet is missing from the source as ungrounded (→ approval). Every step writes an audit entry with actor (`agent:auto`, `human:<name>`, `agent:retry`). | Evidence verification n/a → **100%** (296 snippets); fabricated-snippet test flips the decision to `ungrounded`; 32/32 approval-flow checks pass. |

### Resilience and integration scenarios

| Scenario (real HTTP: ERP + TMS + agent API) | Checks | Result |
|---|---:|---|
| Transient ERP 503s are retried and succeed once | 9/9 | PASS |
| A 503 after the ERP committed is retried with the same key and does not duplicate | 9/9 | PASS |
| An ERP outage dead-letters the write; replay after recovery confirms exactly once | 18/18 | PASS |
| Redelivery by Message-ID is a no-op; ERP idempotency rejects key reuse with a different payload | 13/13 | PASS |
| Webhook signatures: tampered, missing and stale rejected; valid processed once; replay deduped; unknown type ignored | 16/16 | PASS |
| Variance goes to the approval queue; approve executes once with supplier prices; double-click is `409`; reject writes nothing | 32/32 | PASS |
| Guardrails: unknown PO, wrong supplier, two POs, question, decline, change request, newsletter — zero ERP/TMS writes | 24/24 | PASS |
| TMS outage after the ERP write is retried without re-confirming the PO | 15/15 | PASS |

## Using it

### Commands

```bash
poagent generate --out data/corpus                 # write emails.json, po_seed.json, golden.json
poagent eval --corpus data/corpus --extractor v1_grounded --out results/eval_v1.json
poagent eval --corpus data/corpus --extractor v0_naive    --out results/eval_v0.json
poagent compare --baseline results/eval_v0.json --candidate results/eval_v1.json --out results/comparison.json
poagent gate --candidate results/eval_v1.json --baseline results/eval_v0.json --out results/gate.json
poagent demo --out-dir demo_out                     # all of the above + resilience scenarios + report
poagent serve --state-dir state/agent --erp-url http://127.0.0.1:8100 --tms-url http://127.0.0.1:8101 --webhook-secret change-me
poagent send --agent-url http://127.0.0.1:8000 --corpus data/corpus --limit 12
```

### Approval UI (local demo)

`python -m poagent.demo_ui` starts the agent, mock ERP and mock TMS and serves a small approval screen at `http://127.0.0.1:8765`. Four synthetic emails: a clean match, a price and quantity variance, a caveat hidden in one sentence, and a look-alike sender. No auth; localhost only.

### Agent API

| Method and path | What it does |
|---|---|
| `GET /health` | Liveness and active extractor |
| `POST /emails` | Process one email (`from`, `subject`, `body` or `body_html`, optional `attachments`, `headers`, `message_id`). Returns decision, reasons, PO, approval id, confirmation/shipment id or `duplicate` |
| `GET /approvals?status=pending` | Approval queue with reasons, proposal and summary |
| `GET /approvals/{id}` | One approval |
| `POST /approvals/{id}/decision` | `{"decision": "approve" or "reject", "decided_by": "...", "note": "..."}` → executes once or replies only; `409` if already decided |
| `POST /retries` | Re-drive `failed_retryable` runs with their stored lines and idempotency keys |
| `POST /webhooks/erp` | Signed ERP events (`X-Webhook-Signature`, `X-Webhook-Timestamp`, `X-Webhook-Id`); `401` on bad signature or stale timestamp |
| `GET /runs`, `GET /runs/{id}` | Processing history with extraction, policy and execution details |
| `GET /outbox` | Supplier replies queued (`holding_reply`, `confirmation_reply`, `rejection_reply`, `manual_followup`) |
| `GET /audit?email_id=...` | Audit trail with actor, action and detail |
| `GET /metrics` | Counters: runs by decision/status, approvals, outbox, side effects, webhook events, mirror rows |

Interfaces on the mock services: ERP `GET /purchase-orders/{po}`, `POST /purchase-orders/{po}/confirmations` (requires `Idempotency-Key`), `GET /purchase-orders/{po}/confirmations`, plus `/_admin/faults` and `/_admin/webhooks/retry`; TMS `POST /shipments` (requires `Idempotency-Key`), `GET /shipments`, plus `/_admin/faults`.

### Docker Compose

```bash
docker compose up -d --build
.venv/bin/poagent generate --out data/corpus
.venv/bin/poagent send --agent-url http://127.0.0.1:8000 --corpus data/corpus --limit 12
curl -s http://127.0.0.1:8000/metrics
docker compose down -v
```

Three containers from one image: `erp` on 8100 (seeded with the corpus POs, delivers signed webhooks to the agent), `tms` on 8101, `agent` on 8000. `poagent send` posts corpus emails to the running agent API and prints the decision per email.

## Design decisions and limits

- **Tolerances are explicit constants** (`PRICE_TOLERANCE_PCT = 0.5`, `DATE_GRACE_DAYS = 2`, exact quantity). Anything outside goes to a human; a missing promised date falls back to the PO required date.
- **What approval executes.** Price, quantity and date variances carry a `confirm_with_variances` proposal built from the supplier's stated lines (same SKUs as the PO); approving records those lines in the ERP and books the TMS shipment. Substitutions, currency mismatches, declines, change requests, questions, unknown POs, wrong suppliers and multi-PO emails are `manual_review`: approving sends a follow-up reply and closes the review, with no automatic ERP/TMS write. Rejecting writes nothing and sends a rejection reply when the supplier matches the PO.
- **Idempotency keys are semantic**: `sha256(email message-id | PO | canonical lines)[:40]` for ERP confirmations and `sha256(email message-id | PO | canonical TMS lines)[:40]` for shipments. Retries, redeliveries and approval replays map to the same key, so the downstream system can tell a retry from a new operation.
- **The mock ERP/TMS are synthetic.** They implement the contracts this agent relies on (REST/JSON, required idempotency keys, replay headers, `409` on key reuse with a different payload, signed webhooks, server-side validation of line numbers and SKUs). A production adapter would map the same client boundary to SAP/Oracle/Dynamics and a TMS API; the policies, keys and event handling stay the same.
- **Extraction is deterministic, not an LLM call.** That makes the measured numbers reproducible, offline and free. The extractor sits behind one function (`extract(email, extractor)`); swapping in an LLM that returns citations would not change the grounding gate, policy, execution or evals, and the gate would reject any value without a verified snippet.
- **The corpus is synthetic and exception-heavy.** 60 of 75 unique emails are exceptions; the 26.7% straight-through rate is a property of this mix. The 100% scores describe this harness and corpus, not real supplier mailboxes.
- **Prose caveats fail closed.** "Confirmed, but the price is now 4.10. Rest as ordered." used to be auto-confirmed, because "as ordered" counted as a full confirmation and the synthetic corpus had no such email. A confirmation is now automatic only if every sentence, table column and attachment is recognised; anything else goes to a person as `unreconciled_remark`. Two exceptions: subject lines are checked against a list of warning words, and capitalised names after a sign-off are read as a signature. The cost is more manual reviews on unusual but harmless wording. See `tests/test_remarks.py`.
- **Local scope.** Single process, SQLite, no auth on the API (it binds localhost in the demo), English emails, one buyer organisation. Production next steps: authentication, ERP-specific adapters, a production approval UI (the bundled one is a demo), Postgres, LLM extraction with cite-or-abstain, PII redaction and load/latency testing at mailbox scale.

## Repository layout

```
src/poagent/
  corpus.py         deterministic synthetic emails, golden labels, ERP seed POs
  email_intake.py   HTML to text, quote stripping, sender parsing, verification sources
  extract.py        v0_naive and v1_grounded extractors, evidence verification
  policy.py         reconciliation against the PO, reason codes, proposed actions
  integrations.py   resilient HTTP client: idempotency keys, retries, persisted side effects
  store.py          SQLite state: emails, runs, approvals, outbox, audit, webhooks, mirror
  agent.py          processing flow, execution, approvals, retries, webhook handling
  mock_systems.py   FastAPI mock ERP and TMS with faults, idempotency and signed events
  webhooks.py       HMAC signing and verification
  api.py            FastAPI surface for the agent
  harness.py        local stack (ERP + TMS + agent API) on ephemeral ports
  evaluate.py       metrics vs golden labels, version comparison, regression gate
  chaos.py          8 resilience / end-to-end scenarios (136 assertions)
  report.py         standalone HTML report + Markdown summary
  demo.py, cli.py   one-command demo and the `poagent` CLI
  server.py         background uvicorn helper for tests and demo
tests/              111 pytest tests: corpus, extraction, policy, integrations,
                    agent flows, API/webhooks, full demo + gate
docs/report.html    measured report (generated by `poagent demo`)
results/            raw measured runs and summary
Dockerfile, docker-compose.yml, .github/workflows/ci.yml, Makefile
```

## License

MIT — see [LICENSE](LICENSE).
