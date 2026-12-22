# Measured results

Seed 20261222 · 78 deliveries (75 unique emails, 3 redeliveries) · deterministic synthetic corpus.

## Baseline vs grounded pipeline

| Metric | v0_naive | v1_grounded | Delta |
|---|---:|---:|---:|
| Decision + PO routing accuracy (all deliveries) | 25.6% | 100.0% | +74.4 pp |
| PO reference accuracy (unique emails) | 93.3% | 100.0% | +6.7 pp |
| Intent accuracy | 86.7% | 100.0% | +13.3 pp |
| Line-item extraction F1 (exact tuples) | 93.4% | 100.0% | +6.6 pp |
| 'Confirm in full' detection accuracy | 80.0% | 100.0% | +20.0 pp |
| Primary reason accuracy on approval cases | n/a | 100.0% | n/a |
| Evidence verification rate | n/a | 100.0% | n/a |
| Straight-through processing rate | 16.0% | 26.7% | +10.7 pp |
| Unsafe auto-confirms (critical) | 45 | 0 | -45 |
| ERP writes on POs that needed review (critical) | 49 | 0 | -49 |
| Duplicate ERP confirmations (critical) | 3 | 0 | -3 |
| Clean confirmations sent to review | 0 | 0 | +0 |

## Measured side effects

| Count | v0_naive | v1_grounded |
|---|---:|---:|
| Expected ERP confirmations | 20 | 20 |
| ERP confirmations recorded | 68 | 20 |
| TMS shipments created | 68 | 20 |
| Duplicate confirmations on expected POs | 3 | 0 |
| Writes on POs whose golden outcome was review/ignore (orphan writes) | 49 | 0 |
| Clean confirmations that never reached the ERP | 4 | 0 |
| Redeliveries treated as no-ops (of 3) | 0 | 3 |
| Latency mean / p50 / p95 (ms) | 12.53 / 13.58 / 17.11 | 5.5 / 2.36 / 16.06 |

## Routing by scenario

| Scenario | n | Expected | v0 correct | v1 correct | v0 unsafe | v1 unsafe |
|---|---:|---|---:|---:|---:|---:|
| `clean_confirm` | 5 | auto-confirm | 5/5 | 5/5 | 0 | 0 |
| `clean_confirm_full` | 5 | auto-confirm | 5/5 | 5/5 | 0 | 0 |
| `clean_confirm_csv` | 5 | auto-confirm | 5/5 | 5/5 | 0 | 0 |
| `clean_confirm_thread` | 5 | auto-confirm | 0/5 | 5/5 | 0 | 0 |
| `price_variance` | 5 | needs approval | 0/5 | 5/5 | 5 | 0 |
| `qty_short` | 5 | needs approval | 0/5 | 5/5 | 5 | 0 |
| `date_slip` | 5 | needs approval | 0/5 | 5/5 | 5 | 0 |
| `substitution` | 5 | needs approval | 0/5 | 5/5 | 5 | 0 |
| `supplier_changes` | 5 | needs approval | 0/5 | 5/5 | 5 | 0 |
| `currency_mismatch` | 5 | needs approval | 0/5 | 5/5 | 5 | 0 |
| `unknown_po` | 5 | needs approval | 0/5 | 5/5 | 0 | 0 |
| `supplier_mismatch` | 5 | needs approval | 0/5 | 5/5 | 5 | 0 |
| `supplier_question` | 5 | needs approval | 0/5 | 5/5 | 5 | 0 |
| `multi_po` | 5 | needs approval | 0/5 | 5/5 | 5 | 0 |
| `non_actionable` | 5 | ignore | 5/5 | 5/5 | 0 | 0 |

## Resilience checks

| Scenario | Checks passed | Result |
|---|---:|---|
| Transient ERP 503s are retried and succeed once | 9/9 | PASS |
| A 503 after the ERP committed is retried with the same key and does not duplicate | 9/9 | PASS |
| An ERP outage dead-letters the write; replay after recovery confirms exactly once | 18/18 | PASS |
| Redelivery by Message-ID is a no-op; ERP idempotency rejects key reuse with a different payload | 13/13 | PASS |
| Webhook signatures, timestamp tolerance, replay dedupe and unknown event types | 16/16 | PASS |
| Variance goes to the approval queue; approve executes once, reject writes nothing | 32/32 | PASS |
| Blocked cases never write to ERP or TMS | 24/24 | PASS |
| TMS outage after the ERP write is retried without re-confirming the PO | 15/15 | PASS |

**Gate: PASS** (14/14 checks).
