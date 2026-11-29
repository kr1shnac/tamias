# Offline BudgetGuard benchmark

This directory contains a reproducible benchmark of Tamias's budget-ledger
safety path. It measures local SQLite state transitions against an independent
arithmetic oracle. **It is not live LLM traffic.** No provider call is made, no
API key is required, and the recorded expenditure is USD 0.00.

## What the evidence supports

The accepted baseline and the later independent rerun both reported:

| Measure | Value |
| --- | ---: |
| Total operations | **162,000** |
| Sequential operations | **122,000** |
| Concurrent operations | **40,000** |
| Reserve/settle lifecycle operations | **30,258** |
| Reservation-settlement pairs | **15,129** |
| Concurrent workers | **8** |
| Network calls | **0** |
| Paid inference | **USD 0.00** |
| Oracle imports Tamias code | **false** |
| Result | **PASS** |

The 122,000 sequential operations are 100,000 equivalence transitions, 20,000
restart transitions and 2,000 overshoot transitions. The 40,000 concurrent
operations are the storm workload.

The concurrent storm checks **final-state consistency**, not per-transition
equivalence with a sequential oracle; parallel transitions have no single oracle
ordering. The result field `oracle_equivalence` is explicitly `false`. Final
checks include exact observed spend, exposure, reserved and settled totals,
event/settlement agreement, outstanding ids, no duplicate settlements, no
settled-and-outstanding row, charges within ceilings, and no overshoot lockout.
The independent oracle is used for the sequential workload and imports no Tamias
code.

These are deterministic offline ledger traces. They do not prove that provider
invoices match computed costs, and they are not an HTTP load test.

## Reproducibility files

- `benchmark/scripts/benchmark.py` — the 162,000-operation driver.
- `benchmark/scripts/oracle.py` — the independent integer-micro-dollar oracle.
- `benchmark/scripts/bg05_repro.py` — pricing-identity before/after reproducer.
- `benchmark/scripts/concurrency_counterexample.py` — variable-ceiling
  counterexample driver.
- `benchmark/fixtures/` — immutable before/after source trees and their public
  SHA-256 manifest.

The original machine-readable traces and console logs are retained in the
private review evidence and are deliberately not redistributed. Their aggregate
values and interpretation boundaries are preserved above.

## Verify the public fixtures

From the repository root:

```sh
sha256sum -c benchmark/fixtures/SHA256SUMS.txt
```

The manifest lists only the immutable fixture files shipped in this repository.
It verifies with no missing entries from a clean checkout.

## Regenerate the results

All commands run from the repository root with Python 3.11 or newer. They write
new JSON to `/tmp`; they do not overwrite accepted fixtures or require a
network connection.

Run the 162,000-operation benchmark against this source tree:

```sh
python3 benchmark/scripts/benchmark.py --src src --out /tmp/budget-benchmark.json
```

The generated JSON reports status, workloads, transition totals, accounting
identities, oracle independence, network calls and paid inference. The accepted
aggregate counts are listed above.

Reproduce the variable-ceiling counterexample before and after the strict-mode
fix:

```sh
python3 benchmark/scripts/concurrency_counterexample.py \
  --src benchmark/fixtures/03c_before/src \
  --out /tmp/counterexample-before.json

python3 benchmark/scripts/concurrency_counterexample.py \
  --src src --strict \
  --out /tmp/counterexample-after.json
```

The before trace shows `$0.016` settled against a `$0.010` budget (60% overshoot),
a duplicate settlement that changed spend, and invalid observable states. The
strict after trace settles `$0.010`, records no overshoot, makes duplicate
settlement a no-op, keeps all states valid, and refuses the third over-budget
admission.

Reproduce the pricing-identity counterexample before and after its fix:

```sh
python3 benchmark/scripts/bg05_repro.py \
  --package-root benchmark/fixtures/03cr_after/src \
  --out /tmp/pricing-identity-before.json

python3 benchmark/scripts/bg05_repro.py \
  --package-root src \
  --out /tmp/pricing-identity-after.json
```

The counterexample shows why a reported model alias may not release a hold at a
cheaper recomputed price: settlement spends against the pricing contract pinned
at admission, or charges at least the full reserved ceiling when the reported
identity cannot be verified.

## Interpretation limits

- This is ledger accounting under defined inputs, not a live gateway load test
  or a provider bill.
- Timing depends on machine and Python version. Accepted runs took 64.318 s and
  62.896 s; neither is a performance guarantee.
- The strict invariant holds only under protocol-valid token bounds, a fully
  quoted price sheet, one billable attempt and a computed charge no greater
  than the pinned ceiling.
- No saving is established until computed and provider-billed sides are
  reconciled separately.

## Provenance

The accepted baseline archive SHA-256 was
`0ea131eaa50040df9910be6393b2ec66017e5d0e2e71b0a47febd57b82b2c78e`. The
corrected strict-ledger archive SHA-256 was
`5cfcb24d54acc8cfee40f7180ab8d365d2eec57b0af8b555808669cd7cea43a9`. The later
rerun matched the accepted result on status, operation counts, lifecycle
counts, accounting identities, network calls, paid inference and oracle
independence.
