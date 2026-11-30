# Tamias

**Big brain. Small bill.**

**Let AI cook. Not your wallet.**

**Know what your AI costs. Control what it spends.**

Tamias is an open-source LLM gateway for cost-aware routing, usage visibility and
budget control. One local OpenAI-compatible endpoint records what was requested,
what actually ran, the computed list-price cost, and whether a deterministic rule
moved the request to an approved cheaper model.

Tamias does not ship a model and does not become a provider.

## Install

Python 3.11 through 3.14 is supported. The package is MIT licensed.

```sh
python -m pip install tamias
```

## Try it offline

```sh
tamias demo
```

The demo uses a bundled mock upstream, writes a SQLite receipt and makes no
network call. It needs no API key. The printed amount is a list-price estimate,
not a provider bill.

```text
status: 200
requests: 1
tokens: 11 input / 7 output / 3 cached
computed cost: <$0.0001
billed cost: UNKNOWN
```

## What 2.0.0 adds

- Deterministic budget safety with legacy and strict ledger modes.
- Eligible Chat Completions and Messages routing with provider and wire preflight.
- Metered-only Responses: never rewritten.
- Count-only passthrough for other forwarded endpoints.
- SQLite usage, reporting and invoice reconciliation.
- OpenCode setup and a `/tamias` report command.

## Route, observe, control

- **Route.** Evaluate deterministic, operator-configured rules for eligible Chat
  Completions and Messages requests. `shadow` mode records what would happen
  without rewriting; `active` mode may switch to an approved, priced, available
  model. Responses is metered only and is never rewritten. Other forwarded paths
  are count-only passthrough.
- **Observe.** Inspect requested and served models, token counts when reported,
  computed list-price cost, routing reasons and upstream failures in one SQLite
  ledger. Prompt and response bodies are never stored.
- **Control.** Enforce per-key budgets, per-model caps and rolling rate windows
  before forwarding. Optional strict mode pins pricing and token bounds at
  admission under its documented assumptions.

## Documentation

- [GitHub repository](https://github.com/kr1shnac/tamias)
- [Installation and CLI](https://github.com/kr1shnac/tamias/blob/master/docs/CLI.md)
- [Provider configuration](https://github.com/kr1shnac/tamias/blob/master/docs/PROVIDERS.md)
- [Pricing and `UNKNOWN`](https://github.com/kr1shnac/tamias/blob/master/docs/PRICING.md)
- [Routing](https://github.com/kr1shnac/tamias/blob/master/docs/ROUTING.md)
- [BudgetGuard](https://github.com/kr1shnac/tamias/blob/master/docs/BUDGET.md)
- [Reconciliation](https://github.com/kr1shnac/tamias/blob/master/docs/RECONCILE.md)
- [OpenCode integration](https://github.com/kr1shnac/tamias/blob/master/docs/OPENCODE.md)
- [Migration to 2.0](https://github.com/kr1shnac/tamias/blob/master/docs/MIGRATION_2_0.md)
- [Changelog](https://github.com/kr1shnac/tamias/blob/master/CHANGELOG.md)
- [Security policy](https://github.com/kr1shnac/tamias/blob/master/SECURITY.md)

## Operational limits

- Computed cost comes from the operator's price sheet. Provider invoices remain
  authoritative; a computed saving can be zero or negative.
- Routing gates are operator declarations, not proof of task quality or universal
  model capability.
- Strict-budget guarantees are conditional on documented pricing, token-bound,
  identity and single-attempt assumptions. They do not make a locally controlled
  proxy unbypassable.
- Tamias is single-user infrastructure, not a hardened multi-tenant service.
- A separate retrospective research study is documented in the repository. Its
  figures are historical benchmark results, not measured product savings, and its
  trained policy is not bundled with this package.
