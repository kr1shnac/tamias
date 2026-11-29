# Key limits: budgets, sub-caps and rates

`docs/KEYS.md` describes *who* is calling. This document describes *how much they
may spend, on what, and how fast* — the limits the gateway enforces on itself,
before a request reaches a provider.

The limits live in `src/tamias/budget.py` and are wired into the gateway by
`proxy.authorize`. A key carries any combination of four, each optional:

| Limit | Key field | CLI flag | Refusal |
| --- | --- | --- | --- |
| Total spend | `budget_usd`, `period_days` | `--budget-usd`, `--period-days` | 402 |
| Per-model spend | `model_caps` | `--model-cap MODEL=USD` | 402 |
| Requests per minute | `rpm` | `--rpm N` | 429 |
| Tokens per minute | `tpm` | `--tpm N` | 429 |

A key with none of them is completely unaffected: no reservation, no settlement,
no 403 for a model the price sheet cannot price. A key with any of them is
**limited**, and every limited key is metered on the three model-bearing routes
(`/v1/chat/completions`, `/v1/messages`, `/v1/responses`).

## Reserve, then settle

Money is never spent by a guess:

1. **Reserve.** Before the request is forwarded, the gateway reserves a fixed
   ceiling (global default `$0.25`, set with `--request-ceiling-usd`) against the
   key and against the named model. If the settled spend plus the outstanding
   reservations plus this ceiling would exceed a limit, the request is refused
   and never reaches the provider. The test is an inequality, not a rounding:
   `spent + reserved + ceiling <= limit`.
2. **Settle.** The one point where a metered request's cost is known is its
   single `log_request` call. There the reservation is released and the cost
   that was settled is recorded. A budget is therefore spent by what was used,
   not by what was guessed.

   **That settled figure is the cost computed from the price sheet, not the
   amount the provider billed.** The provider's own reported cost is stored
   separately, in `provider_cost_usd`, and is never settled against. So the cap
   bounds a *local estimate*, and a stale, missing or wrong rate makes the cap
   and the bill diverge. `tamias report` shows the divergence as
   `difference (billed - computed)` whenever both figures exist.

Every settled request writes one row to `budget_events` (key, model, timestamp,
micro-dollars, tokens), so spend, sub-caps and both rate windows are aggregates
over one append-only table. Reservations are rows in `budget_reservations` in the
same SQLite file as the keys. Both tables are created on first use.

Two details are deliberate, and both came from asking what an *unmeasured*
request means:

- **An unknown cost is charged the ceiling.** When the price sheet cannot finish
  the arithmetic for a usage object — a partial usage, or cache rates the sheet
  does not quote — the request settles at the ceiling it reserved rather than at
  zero. A budget that reads an unmeasured request as free is not a ceiling.
- **An unreported token count is charged the estimate.** When the upstream
  reports no usage at all (a stream without `--inject-usage`), the reservation's
  estimate is recorded in place of a zero.

Money is held until the request settles or, in the default **legacy** mode, the
reservation's TTL expires (`DEFAULT_RESERVATION_TTL_SECONDS`, 1800 s). A
reservation left behind by a crashed or unfinished request stops counting after
the TTL in that mode, and the key's next request deletes it: the table is bounded
and self-healing, and a leak cannot lock a key out forever.

## Strict budget mode (BudgetGuard)

`tamias serve --strict-budget` selects a different, deliberately narrower
contract for keys with money limits. It exists for deployments that need a
deterministic statement about expenditure, and it trades convenience for that
statement:

- **Contract.** At every admitted state,
  `settled_spend + sum(outstanding_reserved_ceilings) <= configured_budget`.
  Per-model sub-caps obey the same inequality against their own settled spend
  and reservations. All arithmetic is integer micro-dollars; ceiling conversion
  rounds **up**, configured cap conversion rounds **down**.
- **Narrow billing contract.** Instead of the flat `--request-ceiling-usd`, an
  admitted request reserves a conservative list-price ceiling from fully
  quoted rates and *declared* upper bounds. Input tokens must be bounded by an
  administrator (`--strict-budget-input-tokens`, or a per-model bound supplied
  programmatically); raw request byte length is **never** used as a token bound.
  Output tokens must be bounded by the route's own field: `max_tokens` /
  `max_completion_tokens` on chat, `max_tokens` on messages, or
  `max_output_tokens` on responses. Conflicting bounds, a missing/non-integer
  bound, `n != 1`, multimodal content, tools, provider-added context, unbounded
  reasoning fields, unknown request fields, tiered prices, missing rates and
  unknown models are refused with `403 unsupported_budget_contract`; no
  provider is called.
- **Final outbound request.** The ceiling is computed from the exact bytes and
  model the gateway will send after routing, effort rewriting and usage
  injection. The reservation records the final model and a SHA-256 of those
  bytes in its pricing basis, together with the source of the input bound.
- **Exact settlement.** A reservation has its own integer identity, returned by
  `try_reserve` and carried with the request task. `settle` releases only that
  row. Duplicates, invalid ids and ids belonging to another key are no-ops.
  An upstream-reported model alias never changes the model the event is charged
  to; it is recorded separately as `reported_model`. In strict mode a non-zero
  fraction of a micro-dollar is charged **up** and the exact observed cost is
  stored in `observed_usd`; `reconcile()` reports both the charged micros and
  the exact Decimal total. Legacy half-up rounding is unchanged.
- **Pinned pricing identity (BG05).** A strict settlement spends against the
  pricing contract pinned on its own reservation -- rates, bounds, final model
  and the sheet id the rates came from -- together with the usage the upstream
  reported. A reported id is accepted as equivalent only when it equals the
  reserved id, the sheet id that supplied the rates, or a declared capability
  alias. A cheaper, more expensive, unknown or missing id is not equivalent:
  at least the reservation's full ceiling is charged and the event records
  `settlement_source='unverified_model_charged_ceiling'`. The reservation's
  `pricing_basis` and structured pinned contract are copied into the settled
  event, so provenance survives settlement and restart. Usage above a declared
  bound is charged in full under the pinned rates, even when the reported id is
  unverified; it is never clipped, and the existing overshoot lockout still
  applies.
- **Three separate money measurements.** `observed_usd` is the list-price cost
  the adapter computed for the reported id; `usd_micros` / `charged_usd` are the
  conservative exposure settled against the reservation;
  `provider_billed_usd` is the provider's own reported amount, kept for
  diagnostics and never settled against. `reconcile()` reports the exact totals
  separately. None of these is a claim about a real provider invoice.
- **Provider-reported billing is diagnostic only.** `provider_billed_usd` is stored beside the computed charge for reconciliation; it is not a settlement input. A provider report above the pinned ceiling does not, by itself, trigger the computed-cost overshoot lockout. The lockout follows the conservative computed charge under the pinned contract. Conversely, a stale or missing price sheet can make computed exposure and the eventual bill diverge; reconcile both.
- **Unknown cost.** A settlement whose computed cost is UNKNOWN charges the
  ceiling of *its own* reservation and records
  `settlement_source='unknown_cost_charged_ceiling'`.
- **No TTL release of uncertain holds.** Time passing never frees a strict
  reservation. A crashed, cancelled or failed-to-settle request keeps its hold,
  so the invariant survives restarts and clock jumps. Once its billable status
  is known, the operator resolves it explicitly with
  `tamias admin budget resolve --keys-db ... --key ... --reservation-id ...
  --usd ... --reason ...` (or `BudgetLedger.resolve_uncertain` from code).
  `tamias admin budget holds` lists the exact holds and
  `tamias admin budget status` exposes the reconciliation; see
  [`docs/CLI.md`](CLI.md#tamias-admin-budget).
- **No unreserved attempts.** A strict-budget admission disables retry and
  failover for that request; the handler makes one billable upstream attempt.
  A client pin and a budget pin both suppress a second attempt.
- **Overshoot lockout.** If an observed settled cost exceeds its pinned ceiling,
  the key is locked against further admission. A genuine violation requires
  reservation provenance: a row without a `reservation_id` is historical spend
  and never locks a key, even when its recorded ceiling is zero. The full
  observed charge is recorded, not clipped to the ceiling, and the lock persists
  across restart and is included in `reconcile()` as `overshoot_events` and
  `zero_ceiling_violations`. An operator who has established why the bound was
  wrong can record an attributable release with
  `tamias admin budget clear-overshoot --keys-db ... --key ... --reason ...`
  (or `BudgetLedger.clear_overshoot_lockout(key_id, reason=...)` from code);
  a later violation locks the key again. The CLI prints the lockout state and
  the proposed override, and `--dry-run` makes no write.
- **Supported pricing.** Flat per-million-token input, cached-input, 5m and 1h
  cache-write, and output rates, plus an optional fixed fee known before
  admission. Tiered pricing, percentage fees, provider-billed cost and any fee
  the price sheet cannot quote are outside the contract and fail closed rather
  than being treated as bounded.
- **Route allowlist.** For a money-limited key, only `POST` to the three metered
  model routes and explicitly local, non-billable `GET`s (`/health`, `/limits`,
  `/policy`, and `/v1/models` only when a local catalogue handler exists) are
  admitted. Multipart bodies, malformed JSON, nested or query-string models,
  and arbitrary passthrough are refused before any upstream call, independent
  of model extraction.

Strict mode does not change keys with no money limit; their rate limits and the
unlimited-key path are unchanged. The default (`--strict-budget` absent) keeps
the legacy behaviour described in the rest of this document. A budget database
is marked the first time it is opened, and opening the same file in the other
mode is refused; mixed legacy/strict access to one ledger is not supported.

## What admission checks, in order

After authentication, the first check that refuses wins:

1. in strict mode, for a money-limited key, the route allowlist (403), before
   JSON parsing or model extraction;
2. the key's model allowlist (403, `docs/KEYS.md`);
3. for a key whose *money* limits are at stake, a named final model that the
   price sheet cannot price (403) and a body that names no model at all (403);
4. in strict mode, the outbound billing contract and declared bounds (403);
5. the passthrough route, if its body names a model (403) — the gateway will not
   claim to bound what it neither prices nor logs (strict mode refuses the whole
   route in step 1);
6. `rpm`, then `tpm` (429);
7. the model's sub-cap, then the key's total budget (402).

Rate limits come first because they are retryable and distinct from having run
out of money. A 429 carries `Retry-After: 60`, the length of the window; a 402
carries the gateway's own arithmetic — spent, reserved, left, and what one more
request needs — so the caller and the operator can both check it.

## Rate windows

Both windows are rolling 60 seconds (`RATE_WINDOW_SECONDS`).

- **`rpm`** counts requests already logged *plus* requests still in flight, so a
  burst of concurrent requests cannot slip past it.
- **`tpm`** counts tokens already recorded *plus* the estimate held by each
  request in flight. The estimate is `len(body) / 4` rounded up, over the prompt
  bytes only. It is an estimate the reservation is settled against, not a
  measurement; if the upstream reports no usage, the estimate is what gets
  recorded.

## Honest limits

These are the things this design does not promise, stated here rather than
discovered later:

- **Legacy may overshoot by one flat ceiling.** In default mode the money
  reserve is the flat `--request-ceiling-usd`, so the request that exhausts a
  limit can push it past by `settled - ceiling`. Strict mode replaces it with a
  computed ceiling, but only inside the narrow contract below.
- **The strict invariant is conditional.** Under the stated assumptions — a
  fully quoted price sheet, an administrator-declared input-token bound that
  actually covers the prompt, a protocol-valid output-token bound that actually
  covers the completion, one billable attempt, one identity-bound settlement,
  and a computed cost no greater than the pinned ceiling — strict mode maintains
  `settled_spend + sum(outstanding_reserved_ceilings) <= configured_budget` at
  every admitted state. A provider that bills outside those declared bounds can
  produce `settled > ceiling`; that request is charged in full and the key is
  locked. The invariant is not claimed to survive, or to bound the external
  bill, once an assumption is false.
- **The cap is enforced against local computation, not the provider's bill.**
  The settled figure is the price-sheet computation; the provider's own reported
  cost is recorded separately and never settled against. A stale or missing rate
  makes the cap and the bill diverge, and `tamias report` shows the divergence
  when both figures are available. No statement here is a claim about what a
  real provider will invoice.
- **A budget smaller than one ceiling admits nothing.** `spent + ceiling > limit`
  is refused. In legacy mode a `$0.10` budget with a `$0.25` ceiling therefore
  refuses every request; strict mode substitutes its smaller computed ceiling.
- **Money limits need a priced model.** A model the sheet cannot price produces
  `UNKNOWN`, which cannot be spent against, so a limited key may not reach it.
- **Passthrough is outside the priced contract.** In legacy mode it is open only
  when its body names no model and writes a count-only row; strict mode refuses
  the whole route for a money-limited key before reading the body.
- **`tpm` can overshoot by output tokens.** Only the prompt is estimated at
  admission; the completion is counted at settlement.
- **An unmeasured cost is charged the ceiling**, so an operator whose sheet lacks
  a rate will see a budget move faster than their true spend until they quote it.
  That is the conservative direction on purpose.
- **Revocation does not cancel in flight.** It applies to new requests.
- **Budgets and keys.** **UNTESTED live** — the arithmetic and the refusals are exercised against mocks; a live exercise (one capped key, one real request, one refusal) has not been run, so the caveat stands. That a provider accepts a rewritten
  effort, or that a real price sheet's cache rates are complete, has not been
  measured either. Company credits are consumed only through the gateway.

## Operating it

```bash
# a $50 monthly budget, $2 of it at most on the expensive model,
# 60 requests and 200k tokens a minute
tamias admin key issue --keys-db keys.db --label alice \
    --budget-usd 50 --period-days 30 \
    --model-cap 'anthropic/claude-sonnet-4=2.00' \
    --rpm 60 --tpm 200000

tamias admin key list --keys-db keys.db

tamias serve --keys-db keys.db --request-ceiling-usd 0.25

# deterministic contract: bounded requests, exact reservations, declared input bound
tamias serve --keys-db keys.db --strict-budget --strict-budget-input-tokens 8192
```

`budget_usd` without `period_days` is a lifetime ceiling: it sums every event the
key has ever written. With `period_days` it sums the events inside the window.
Strict mode requires both an administrator-declared input-token bound and a
genuine, protocol-valid output-token bound on every money-limited request;
without either the request receives `403 unsupported_budget_contract` before it
is forwarded. Use one budget database per mode: opening a strict ledger as
legacy, or a legacy ledger as strict, is refused.

## Upgrading an older database with outstanding reservations

Before upgrading a strict ledger from a version that did not store structured pinned pricing, stop all Tamias processes using that database and make a file-level backup. Do not change the ledger mode: mixed legacy/strict use is refused. Inspect outstanding reservations; older rows may have an empty or absent `pinned_pricing_json`, and upgrading does not invent a retroactive pinned contract. Resolve each old hold deliberately: use `BudgetLedger.resolve_uncertain` only when there is proof the request was not billable, otherwise settle at least its recorded ceiling. A later price sheet is not proof of an earlier request's price. Keep the backup until reconciliation is complete.

## The tests that pin this

- `tests/test_budget.py` — the ledger: parsing, reserve/settle, the flat ceiling,
  sub-caps, both rate windows, the TTL, and the conservative charge.
- `tests/test_gateway_budget.py` — the gateway: 402 and 429 on every metered
  route, refused requests never reaching the provider, settlement, the streaming
  path, the passthrough rules, and that an unlimited key is untouched.
- `tests/test_cli_admin.py` — the flags and what they print.
- `tests/test_budgetguard.py` — the permanent strict-ledger regressions: the
  variable-ceiling counterexample, identity-bound settlement, TTL and restart
  safety, retry bypass prevention and zero-upstream-call refusals.
- The companion financial-safety regression module covers fractional charging,
  exact observed totals, provenance-bound overshoot lockout, route discovery,
  narrow outbound contracts, mixed-mode refusal, concurrency and persistence
  failures.
- `tests/test_budgetguard_bg05.py` — the permanent pricing-identity regressions:
  pinned settlement, verified aliases, unverified cheaper/deeper/missing ids,
  above-ceiling charges, restart provenance, legacy behaviour, and the exact
  gateway counterexample across chat, Messages and Responses, streaming and
  non-streaming.
- Earlier independent evidence is retained in the private review record. The
  corrected 162,000-operation benchmark is reproduced in `benchmark/`.
