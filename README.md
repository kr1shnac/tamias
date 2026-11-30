![Tamias — Big brain. Small bill.](docs/assets/tamias-banner.svg)

# Tamias

**Big brain. Small bill.**

**Know what your AI costs. Control what it spends.**

Tamias is an open-source LLM gateway for cost-aware routing, usage visibility and
budget control. One local OpenAI-compatible endpoint records what was requested,
what actually ran, the computed list-price cost, and whether a deterministic rule
moved the request to an approved cheaper model.

[![PyPI](https://img.shields.io/pypi/v/tamias?color=0F766E)](https://pypi.org/project/tamias/)
[![CI](https://github.com/kr1shnac/tamias/actions/workflows/ci.yml/badge.svg)](https://github.com/kr1shnac/tamias/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-0F766E.svg)](LICENSE)
[![Python 3.11–3.14](https://img.shields.io/badge/python-3.11--3.14-0F766E.svg)](pyproject.toml)

Install the published package from PyPI:

```sh
python -m pip install tamias
tamias demo
```

From source instead:

```sh
python -m pip install .
tamias demo
```

> **Published:** `2.0.0` is available on [PyPI](https://pypi.org/project/tamias/2.0.0/)
> and tagged as [`v2.0.0`](https://github.com/kr1shnac/tamias/releases/tag/v2.0.0).
> Read [`docs/MIGRATION_2_0.md`](docs/MIGRATION_2_0.md) before upgrading.

## See Tamias in action

![Tamias offline demo receipt](docs/assets/terminal-demo.svg)

The offline demo uses a bundled mock upstream and writes a SQLite receipt. It
makes no network call and needs no API key. The amount is a list-price estimate,
not a provider bill.

<details>
<summary>Text version of the local capture</summary>

```text
$ tamias demo
status: 200
db: [redacted]
requests: 1
tokens: 11 input / 7 output / 3 cached (1 of 1 requests report counts)
total cost (computed, not billed; list prices from [redacted]): <$0.0001
requests shadow mode would have switched: 0
upstream errors (HTTP >= 400, metered requests): 0 of 1
billed cost: UNKNOWN
price provenance: [redacted]
estimated saving: $0.00 (estimate; cache-aware, can be negative; not measured)

switch target: not recorded yet (no routed request in this log)
sheet passed on the command line (used only for savings estimates): [redacted] (2026-10-19)
```

Absolute machine paths have been redacted. The command was run from this
checkout; the demo writes `.tamias-demo/demo.db` under the working directory.

</details>

The same ledger powers `tamias report`, `tamias reconcile`, the OpenCode pop-up
and the `/tamias` report command. No dashboard or live-request screenshot is
implied.

## Why Tamias?

*Let AI cook. Not your wallet.*

- **Route** — Evaluate deterministic, operator-configured rules for eligible Chat
  Completions and Messages requests. Decisions are inspectable; `shadow` records
  without rewriting.
- **Observe** — See requested and served models, token counts when reported,
  computed list-price cost, routing reasons and upstream failures in one SQLite
  ledger. Prompt and response bodies are never stored.
- **Control** — Apply per-key budgets, per-model caps and rolling rate windows
  before forwarding. Optional strict mode pins prices and bounds at admission.

Tamias does not ship a model or become a provider. It does not claim that a
cheaper model preserves quality for every task.

## Engineering confidence

Validation results accepted for this release:

- **1,583** main Python tests passed.
- **61** independent adversarial QA tests passed.
- **1,644** combined distinct passing test executions.
- **56** plugin verification checks passed.
- **162,000** offline BudgetGuard ledger operations passed.

The financial benchmark is offline ledger accounting against an independent
arithmetic oracle. It is not live LLM traffic, provider invoices, measured
production savings or a throughput claim. The 11 publication-workflow tests are
a subset of the main suite and are not counted again. Canonical CI and the
publication workflow passed for the tagged release; see
[`docs/VERIFICATION.md`](docs/VERIFICATION.md),
[`benchmark/README.md`](benchmark/README.md) and the
[publication run](https://github.com/kr1shnac/tamias/actions/runs/46425954969).

## Architecture and routing modes

![Tamias request lifecycle](docs/assets/architecture.svg)

Clients send forwarded API requests, which pass authentication and request
validation first. Chat and Messages may take a deterministic routing decision.
Responses keeps the requested model and is metered only. Other forwarded API
paths are count-only passthrough. On metered routes, provider and wire resolution
happens before budget admission and reservation. All admitted requests execute
upstream; metered routes then record usage and settle budget holds. The SQLite log
feeds reports, reconciliation and the OpenCode pop-up.

A Responses request still requires applicable authentication, validation, budget
admission, upstream execution, usage metering and settlement; it is **never**
rewritten and its refusals do not fail over. Other passthrough endpoints stay
count-only, with no token or cost figures, and budgeted keys may not name a model
there. The implementation is in [`src/tamias/proxy.py`](src/tamias/proxy.py) and
[`src/tamias/responses_adapter.py`](src/tamias/responses_adapter.py). See
[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

| Endpoint | Boundary |
| --- | --- |
| `POST /v1/chat/completions` | OpenAI Chat Completions. Metered; may be rewritten in `active` mode. |
| `POST /v1/messages` | Anthropic Messages. Metered; may be rewritten in `active` mode. |
| `POST /v1/responses` | OpenAI Responses. Metered only: never rewritten, and refusals do not fail over. |
| `GET /health` | Local, auth-exempt liveness JSON. No ledger row. |
| `GET /limits` | Read-only provider cooldown and candidate status; never prints secrets. |
| `GET /policy` | Signed policy manifest, only when configured and the caller is authenticated. |
| `GET /v1/models` | Locally declared models, only when a provider catalogue is configured. |
| Any other forwarded path | Count-only passthrough to the configured upstream. No model-aware rewrite or computed charge. |

- `off` — No router decision is recorded; the caller's model is forwarded.
- `shadow` (default) — Record what the router would do, then forward the caller's
  request unchanged. Evaluate this first.
- `active` — Rewrite eligible Chat Completions and Messages requests to an
  approved, priced, available model when the rule says `SWITCH`.

A candidate must pass registry capability, effective price, provider, key and
quality gates. Active routing fails closed at startup without a valid target;
`--allow-below-floor` is required for below-floor fallback. Cheaper models are
not assumed to be better for every task. See [`docs/ROUTING.md`](docs/ROUTING.md).

The separately developed quality-constrained learned policy is research only.
It is not bundled with Tamias `2.0.0`.

## BudgetGuard and OpenCode

Tamias can enforce:

- a per-key financial budget and period,
- per-model sub-caps,
- requests and tokens per rolling minute window,
- project-bound keys and signed policy manifests.

The default ledger reserves a ceiling before forwarding and settles it when usage
is known. Opt-in `--strict-budget` pins prices and bounds at admission, avoids
uncertain hold expiry and allows one upstream attempt for a money-limited
request. It maintains its invariant only under the documented pricing,
token-bound, identity and single-attempt assumptions. See
[`docs/BUDGET.md`](docs/BUDGET.md), [`docs/KEYS.md`](docs/KEYS.md) and
[`docs/MANIFEST.md`](docs/MANIFEST.md).

**Computed expenditure is not an invoice.** Tamias uses the operator's price
sheet; the provider bill remains authoritative. Unpriced requests stay
`UNKNOWN`, and a computed saving can be zero or negative.

The default ledger can overshoot on the settling request by `settled - ceiling`.
A strict money-limited request the sheet `cannot price` is refused; a budgeted
passthrough body that `names a model` receives `403`. The strict invariant is
about `computed cost, not the bill`, and it is `not about the proxy being`
unbypassable by someone who controls the host.

For real providers, fetch a price catalogue first:

```sh
tamias prices fetch --out ~/.tamias/prices.toml
```

Manual overrides must use **verified provider rates** in the documented units:
USD per **1,000,000 tokens**. `tamias prices set MODEL --input RATE --output RATE
--sheet ~/.tamias/prices.toml` writes an overlay beside the generated sheet. A
zero rate is appropriate only when the relevant provider rate is genuinely zero.
A missing, unverified or unsupported rate must remain `UNKNOWN`, never `$0.00`.
Provider TOML, registry, serving and client wiring live in
[`docs/PROVIDERS.md`](docs/PROVIDERS.md) and [`docs/CLI.md`](docs/CLI.md);
pricing rules are in [`docs/PRICING.md`](docs/PRICING.md).

`tamias opencode setup` merges a `tamias` provider into OpenCode's config, writes
a timestamped backup and stages the bundled TUI pop-up. `opencode install` adds
the `/tamias` report command, or `/tamias-report` when the pop-up owns `/tamias`.

```sh
tamias opencode setup \
  --providers ~/.tamias/providers.toml \
  --registry ~/.tamias/models.toml \
  --prices ~/.tamias/prices.toml \
  --cheap-model vendor/cheap-model \
  --dry-run

# Remove --dry-run to apply it. Run the printed tamias serve command in one
# terminal, then restart OpenCode.
```

The OpenCode `apiKey` is the literal placeholder `tamias-local`; Tamias replaces
it with the selected provider's own credential on the way out. Use
`tamias opencode uninstall` to remove only Tamias-managed entries. See
[`docs/OPENCODE.md`](docs/OPENCODE.md).

## Research

A separate retrospective, quality-constrained routing study reported:

- **37.19%** benchmark-derived historical inference expenditure reduction versus
  fixed GPT-5 Medium (95% CI **35.18%–39.24%**).
- **+1.66 percentage points** mean benchmark quality, or **102.77%** relative
  quality retention.
- **6,382** held-out tasks across **13** model configurations and **12** benchmark
  datasets, from **536,716** valid model-task observations.

The 6,382-task confirmation set is short of the original 10,000-task target.
These are historical benchmark results with cost imputation where invoices were
unavailable. They are not measured savings of the released gateway, not live
invoices, and not evidence of superiority over all learned routers.
Coding-specific quality regressions were observed and remain unresolved. The
trained policy, its vocabulary and third-party evaluation records are **not
included** in the public package; redistribution restrictions apply. This result
is not the product's savings promise, and the research-trained policy does not
ship with the gateway.

## Documentation and limitations

| Topic | Document |
| --- | --- |
| Installation and commands | [`docs/CLI.md`](docs/CLI.md) |
| Provider configuration | [`docs/PROVIDERS.md`](docs/PROVIDERS.md), [`docs/OPENROUTER.md`](docs/OPENROUTER.md) |
| Pricing and `UNKNOWN` | [`docs/PRICING.md`](docs/PRICING.md) |
| Routing | [`docs/ROUTING.md`](docs/ROUTING.md) |
| BudgetGuard | [`docs/BUDGET.md`](docs/BUDGET.md) |
| Reconciliation | [`docs/RECONCILE.md`](docs/RECONCILE.md) |
| OpenCode | [`docs/OPENCODE.md`](docs/OPENCODE.md) |
| Security | [`SECURITY.md`](SECURITY.md), [`docs/PUBLICATION_SAFETY.md`](docs/PUBLICATION_SAFETY.md) |
| Migration | [`docs/MIGRATION_2_0.md`](docs/MIGRATION_2_0.md) |
| Verification | [`docs/VERIFICATION.md`](docs/VERIFICATION.md) |
| Contributing | [`CONTRIBUTING.md`](CONTRIBUTING.md), [`.github/SUPPORT.md`](.github/SUPPORT.md) |
| Licence | [`LICENSE`](LICENSE) |
| Package | [PyPI](https://pypi.org/project/tamias/) |

### Upgrading from v1.x

Read [`docs/MIGRATION_2_0.md`](docs/MIGRATION_2_0.md). Six externally visible
contracts changed: below-floor fallback is opt-in; held sessions forward the
router's target; installed services inherit `serve`'s `--min-gap` default;
`/health` is answered locally without auth; a bad token file fails closed; and
budget databases record legacy/strict mode with persistent strict holds.

### Honest boundaries

- Computed costs and savings are price-sheet estimates; provider bills are
  authoritative.
- Routing gates are operator declarations, not proof of task success or quality.
- Live compatibility is demonstrated for a limited set of providers and
  OpenCode; other adapters and routes are fixture-tested unless stated.
- Effort settings are metering-only unless `--effort-mode apply` is used.
- Strict-budget guarantees are conditional on the documented assumptions and do
  not make a locally controlled proxy unbypassable.
- Tamias is single-user infrastructure, not a hardened multi-tenant service.
  Revoking a key stops new requests but does not cancel one already in flight.
- The research policy is separate and is not bundled.

### Security

Loopback bind is the default. A wider bind requires `--allow-non-loopback` plus
`--auth-token`, `$TAMIAS_AUTH_TOKEN`, or `--keys-db`; `--trusted-host` controls
Host-header acceptance. Provider credentials come from an environment variable
or a command and are redacted from logs and error bodies. Prompt and response
bodies are not written to the request log. `--manifest` verifies a signed policy
at startup and on every request; optional TLS is available with `--tls-cert` and
`--tls-key`.

Report vulnerabilities privately as described in [`SECURITY.md`](SECURITY.md).
Tamias is licensed under the MIT licence.
