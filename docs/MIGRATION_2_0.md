# Migrating to Tamias 2.0.0

**Audience:** operators upgrading from published `tamias==1.0.2` to published
`tamias==2.0.0`, or reviewing the earlier held tree that was prepared as `1.1.0`.

**Status:** published. `2.0.0` is available on
[PyPI](https://pypi.org/project/tamias/2.0.0/) and tagged as
[`v2.0.0`](https://github.com/kr1shnac/tamias/releases/tag/v2.0.0). Canonical CI
and the [publication workflow](https://github.com/kr1shnac/tamias/actions/runs/46425954969)
passed for the tagged release, and the PyPI distributions were verified against
the validated artifacts.

Tamias `2.0.0` relabels the earlier held engineering tree. That tree was
correctly held as semver-inaccurate when it reported `1.1.0`: it contains six
externally visible changes relative to `1.0.2`. Read this guide before changing
a deployment. The earlier decision is retained in the internal review record and
is not part of this public tree.

Do not publish the same accepted tree under both `1.1.0` and `2.0.0`. The
OpenCode plugin retains its independent `0.3.1` version.

## Quick impact table

| # | Change | Default effect on an existing 1.0.2 operator | Main new control |
|---|---|---|---|
| 1 | Below-floor fallback is opt-in | A weak model is no longer chosen to rescue a request when no candidate meets the quality floor | `serve/run --allow-below-floor` or equivalent config |
| 2 | Held sessions forward the target | In `active` mode, turns held on the cheap target keep sending that target's model id | None; routing mode controls it |
| 3 | `service install --min-gap` inherits `3` | Generated units no longer silently pin `--min-gap 0` | `service install --min-gap 0` |
| 4 | `GET /health` answered locally, auth-exempt | Health probes no longer reach the upstream and no longer need the gateway token | None; do not expose non-local privileged routes |
| 5 | Configured token file fails closed | Bad `$TAMIAS_AUTH_TOKEN_FILE` becomes startup error `2` rather than an unauthenticated server | Fix or unset the file variable |
| 6 | Budget DB records mode; strict holds persist | Legacy and strict ledgers cannot share one database; uncertain strict holds stay held until explicit resolution | One database per mode; admin resolution |

If you use default `shadow` routing with no gateway auth and no strict budget,
items 1 and 2 normally affect only recorded decisions; items 3–6 can still
change service installation, probes, startup and ledger semantics. If you use
`active` routing or `--strict-budget`, read every item.

---

## 1. Below-floor routing fallback is opt-in

### Old behaviour (`1.0.2`)

When no candidate met the requested quality floor, failover or pre-flight
substitution could select the strongest available weaker model. The request was
rewritten even though the router knew the target was below the floor.

### New behaviour (`2.0.0`)

The gateway keeps the caller's requested model unless the operator explicitly
allows below-floor substitution. Failover, pre-flight substitution and unknown
quality models all obey the floor. A limited target that cannot safely run the
request stays put instead of degrading silently.

### Rationale

Silent degradation can make a successfully completed request the wrong request.
The capability floor is a contract, not a suggestion; crossing it must be a
deliberate operator decision.

### Affected operators

- `active` or `shadow` routing deployments with a configured quality/capability
  floor.
- Operators relying on a weak model as an automatic rescue after a stronger
  candidate fails.
- Callers whose prompts were previously rewritten without their knowledge.

### Configuration

```sh
# Restore the 1.0.2-style weaker fallback only where explicitly accepted:
tamias serve --allow-below-floor ...

# Equivalent for one-shot runs:
tamias run --allow-below-floor ...
```

The flag may also be set in the routing config used by `serve`/`run`. CLI flags
take precedence over the config file and the built-in default.

### Migration steps

1. Inspect decision reasons and failovers for below-floor substitutions.
2. Decide whether your workload prefers failure/staying put over weaker output.
3. If the old behaviour is genuinely wanted, pass `--allow-below-floor` in the
   exact service/config where it was previously implicit.
4. Re-run your own quality checks. Do not assume a weaker fallback is sufficient
   because a request returned HTTP 200.

### Rollback limits

There is no hidden compatibility switch that restores the old default: the
restore is the explicit opt-in above. Downgrading the package to `1.0.2` restores
the old behaviour but also loses the other accepted corrections in this tree.
Version-specific routing fixtures must not be edited to make the new default
look historical.

### Regression evidence

- `tests/test_active_routing.py::test_failover_does_not_go_below_the_requested_quality_floor`
- `tests/test_active_routing.py::test_allow_below_floor_restores_the_weaker_failover`
- `tests/test_active_routing.py::test_allow_below_floor_also_covers_an_unknown_quality_model`
- `tests/test_active_routing.py::test_a_limited_model_stays_put_rather_than_degrading`
- `tests/test_active_routing.py::test_allow_below_floor_restores_the_pre_flight_substitution`
- `tests/test_adapter_failover.py::test_a_messages_failover_does_not_go_below_the_quality_floor`
- `tests/test_adapter_failover.py::test_allow_below_floor_restores_the_messages_fallback`

---

## 2. Held sessions forward the router's target model

### Old behaviour (`1.0.2`)

A session already on the selected target was recorded as `STAY`, which forwards
the caller's own model. In `active` mode, the next turn therefore bounced back
to the strong model even though no switch had been requested.

### New behaviour (`2.0.0`)

A same-model held turn is recorded as `SWITCH` with the router's target model so
that `active` mode keeps sending the target's model id on the wire. `STAY` now
means the request is deliberately staying on the caller's requested model.
Shadow mode still records a decision without rewriting the outbound request.

### Rationale

The recorded mechanical hold and the wire request must agree. Otherwise a
session can oscillate while its log claims it is stable, and cost/quality
attribution is wrong.

### Affected operators

- `active` routing deployments with `min_gap` hysteresis.
- Any downstream system that reads `x-tamias-decision` or decision logs and
  treats `STAY` as "on the cheap target".
- Operators comparing prompt-level outcomes across turns.

### Configuration

No new flag. Behaviour follows `--router-mode`, `--min-gap`, registry targets
and per-key allowlists. If an operator genuinely wants every turn to use the
caller's model, use `shadow` or `off` routing rather than trying to reinterpret
held `SWITCH` rows.

### Migration steps

1. Update dashboards and log queries: `SWITCH ... held` is now a normal
   mechanical hold, not a new model change.
2. Re-baseline any wire-level tests that expected the caller's model on a held
   turn.
3. Confirm allowlists still contain the target; an allowlist that omits it
   suppresses the rewrite.
4. Check `active` mode only: `shadow` and `off` must not advertise an applied
   switch.

### Rollback limits

Downgrading to `1.0.2` restores the bouncing behaviour and is not recommended as
a fix for log interpretation. Do not patch the decision label without changing
the forwarding logic; the two are a single contract.

### Regression evidence

- `tests/test_router.py::test_a_held_session_stays_on_the_target`
- `tests/test_router.py::test_held_sessions_do_not_ping_pong`
- `tests/test_router_matcher.py` held-turn assertions (`SWITCH`, target preserved)
- `tests/test_active_routing.py::test_applied_target_applies_only_a_switch_to_a_different_model`
- `tests/test_active_routing.py::test_applied_target_never_acts_when_the_mode_is_not_active`
- `tests/test_active_routing.py::test_applied_target_is_suppressed_by_an_allowlist_that_lacks_the_target`

---

## 3. `service install --min-gap` no longer pins zero

### Old behaviour (`1.0.2`)

`service install` wrote `--min-gap 0` into the generated systemd user unit even
when the operator did not pass the flag. Foreground `serve` used a default of
`3`, so installed and manually started services behaved differently.

### New behaviour (`2.0.0`)

Omitting `--min-gap` on `service install` inherits the `serve` default of `3`.
An operator who wants immediate switching must write `--min-gap 0` explicitly.

### Rationale

Two entry points with the same routing flags should not silently disagree.
Three easy turns before a switch reduce flapping and make held-session semantics
observable.

### Affected operators

- Anyone with a generated systemd user unit that relied on the implicit zero.
- Automation that regenerates units from saved `service install` commands.

### Configuration

```sh
# Preserve the old installed-service behaviour explicitly:
tamias service install --min-gap 0 ...

# Current default (same as foreground serve):
tamias service install ...
```

Use `--dry-run` and inspect the generated unit before replacing a live unit.
`--force` is still required to overwrite an existing managed unit.

### Migration steps

1. List installed units and extract their `ExecStart` lines.
2. If a unit lacks `--min-gap`, decide whether `3` is acceptable.
3. If not, regenerate with `--min-gap 0`, using `--dry-run` first.
4. Restart the service and confirm the effective routing from logs.

### Rollback limits

Editing only the package version does not change an already generated unit.
The unit file is operator-owned after installation; keep it under your own
configuration management. Downgrading the binary does not retroactively add the
old zero to an existing unit that inherited `3`.

### Regression evidence

- `tests/test_service.py::test_install_passes_min_gap_only_when_the_operator_gives_one`
- `tests/test_service.py::test_install_writes_a_systemd_user_unit`
- `tests/test_service.py::test_dry_run_prints_the_unit_without_writing_it`

---

## 4. `GET /health` is answered locally and is auth-exempt

### Old behaviour (`1.0.2`)

A health probe fell through to the upstream relay. With gateway authentication
configured, the probe needed the bearer token, and a relay could add a ledger
row or expose upstream detail.

### New behaviour (`2.0.0`)

`GET /health` is answered by Tamias itself with a small fixed JSON body. It is
the single auth-exempt route, writes no request ledger row and is not relayed.
The body carries no secret or provider detail. Other routes still require the
gateway token when authentication is configured.

### Rationale

Liveness checks must not spend provider calls, leak upstream configuration or
fail merely because a monitor does not hold an application credential.

### Affected operators

- Container orchestrators, systemd units and load balancers using `/health`.
- Operators who used `/health` as a proxy for upstream reachability.
- Monitoring that counted health probes as billable requests.

### Configuration

No new flag. Keep the listener bound to loopback unless you deliberately need
remote access. Do not place privileged routes behind the health exemption.

### Migration steps

1. Point probes at `GET /health` and accept the fixed local response.
2. Remove any bearer token from the probe if it was only present for health.
3. If upstream reachability must be monitored, use a separate authenticated
   model request or your provider's own status signal. `/health` does not prove
   the upstream is healthy.
4. Confirm no ledger rows are generated by probes.

### Rollback limits

There is no flag that sends `/health` to the upstream again. It is a local
control-plane endpoint in `2.0.0`. Downgrading restores the old relay behaviour
but also reintroduces the credential and billing side effects.

### Regression evidence

- `tests/test_health.py::test_health_is_200_with_exact_json_keys`
- `tests/test_health.py::test_health_writes_no_ledger_row_and_is_not_relayed`
- `tests/test_health.py::test_health_body_carries_no_secret_or_provider_detail`
- `tests/test_health.py::test_an_authenticated_gateway_answers_health_without_a_token`
- `tests/test_cross_site_guard.py` (other routes remain protected)

---

## 5. A configured token file fails closed

### Old behaviour (`1.0.2`)

A missing, unreadable, directory, non-UTF-8, empty or whitespace-only
`$TAMIAS_AUTH_TOKEN_FILE` was treated as no token. A deployment could start an
unauthenticated gateway while its operator believed a file-based token was in
force.

### New behaviour (`2.0.0`)

If the environment variable names a configured file, the file must exist, be a
regular readable UTF-8 file and contain a non-empty token after trimming. Any
failure is a startup configuration error and the process exits `2`. An explicit
flag token still wins and does not touch a configured but unused bad file.
No token source at all remains valid for the intentionally unauthenticated local
development setup.

### Rationale

Authentication must not silently disappear because of a path typo or file
permission change. Failing closed is the only safe interpretation of a
configured credential source.

### Affected operators

- Deployments using `$TAMIAS_AUTH_TOKEN_FILE` with generated or mounted files.
- systemd units where the service user cannot read the token file.
- Development setups that set the variable to an absent placeholder path.

### Configuration

```sh
# Correct:
export TAMIAS_AUTH_TOKEN_FILE=/etc/tamias/auth.token   # mode 0600, owned by service user

# To run intentionally without gateway auth, unset it:
unset TAMIAS_AUTH_TOKEN_FILE
```

Never commit the token or paste it into a unit, log or support bundle. The
project remote had no embedded credentials at the start of release preparation.

### Migration steps

1. Inventory every process that sets `$TAMIAS_AUTH_TOKEN_FILE`.
2. Verify the path, ownership, permissions, UTF-8 encoding and trimmed content.
3. Start `2.0.0` in a non-production environment and confirm exit `0`.
4. Deliberately break the path in a test and confirm exit `2` before relying on
   fail-closed behaviour.
5. If no gateway auth is intended, remove the variable rather than pointing it
   at an empty file.

### Rollback limits

Downgrading restores the unsafe "bad file means no token" behaviour. Do not use
a downgrade to work around a credential mount problem. The fallback to no
authentication was the defect, not a compatible configuration mode.

### Regression evidence

- `tests/test_auth_token_delivery.py::test_flag_wins`
- `tests/test_auth_token_delivery.py::test_env_wins_over_file`
- `tests/test_auth_token_delivery.py::test_file_form_is_read_and_trimmed`
- `tests/test_auth_token_delivery.py::test_an_empty_configured_file_is_a_configuration_error`
- `tests/test_auth_token_delivery.py::test_a_whitespace_only_configured_file_is_rejected`
- `tests/test_auth_token_delivery.py::test_a_missing_configured_file_is_a_configuration_error`
- `tests/test_auth_token_delivery.py::test_an_unreadable_configured_file_is_rejected`
- `tests/test_auth_token_delivery.py::test_a_directory_as_the_configured_file_is_rejected`
- `tests/test_auth_token_delivery.py::test_invalid_utf8_in_the_configured_file_is_rejected`
- `tests/test_auth_token_delivery.py::test_no_source_at_all_is_none`
- `tests/test_auth_token_delivery.py::test_a_valid_flag_does_not_touch_a_bad_configured_file`

---

## 6. Budget database records mode; strict uncertain holds persist

### Old behaviour (`1.0.2` / early strict drafts)

The database did not record whether it was opened in legacy or strict mode.
An operator could accidentally alternate modes against one ledger. In strict
mode, an uncertain hold could be released merely because its TTL expired,
turning an unresolved billing question into zero spent.

### New behaviour (`2.0.0`)

The first open records `legacy` or `strict`. Opening the same database in the
other mode is refused; use a separate file for each mode. Strict mode holds
uncertain reservations until an administrator resolves them with proof, rather
than releasing them on TTL expiry. Legacy mode keeps its original TTL
self-healing and rounding behaviour. Existing older databases migrate in place
without changing their mode.

### Rationale

TTL expiry is not evidence that a provider did not bill a request. A
deterministic spend ceiling is meaningless if unresolved exposure disappears on
a timer. Mixing accounting contracts in one file makes both contracts
unverifiable.

### Affected operators

- Anyone using `--strict-budget` or BudgetGuard.
- Operators who share one `--keys-db` between legacy and strict invocations.
- Operators with long-lived uncertain holds after crashes or timeouts.
- Scripts that call `resolve_uncertain` automatically without proof of
  non-billing.

### Configuration

```sh
# Two distinct key stores. `--db` is the request log; the budget ledger lives in
# the `--keys-db` file and is where strict holds persist.
tamias serve --db /var/lib/tamias/legacy-requests.db \
  --keys-db /var/lib/tamias/legacy-keys.db ...
tamias serve --db /var/lib/tamias/strict-requests.db \
  --keys-db /var/lib/tamias/strict-keys.db --strict-budget \
  --strict-budget-input-tokens 8192 ...
```

Strict mode still requires a declared input-token bound and a protocol-valid
output-token bound on every money-limited request. Unbounded or unsupported
shapes receive `403 unsupported_budget_contract` before any provider call.

### Migration steps

1. Stop processes using the ledger and make a file-level backup.
2. Record which mode the ledger was originally opened in.
3. Continue in that mode only. If the other mode is required, use a new file;
   do not rename or reuse the old one.
4. List outstanding strict holds from the strict key store, preview the exact
   hold and proposed charge, then resolve with proof. A hold may be charged zero
   only with proof the request was not billable; otherwise settle at least its
   recorded ceiling.

   ```sh
   KEYS_DB=/var/lib/tamias/strict-keys.db
   tamias admin budget holds --keys-db "$KEYS_DB"
   tamias admin budget resolve --keys-db "$KEYS_DB" --key vk-... \
     --reservation-id 123 --usd 0.00 --reason "provider cancelled; no bill" \
     --dry-run
   # Review the printed hold and charge, then repeat without --dry-run (or with --yes).
   ```

   The required `--reason` is persisted in the settlement source. An overshoot
   lockout is released separately with
   `tamias admin budget clear-overshoot --keys-db "$KEYS_DB" --key vk-... --reason ...`.
   See [`docs/CLI.md`](CLI.md#tamias-admin-budget) for the full contract.
5. Keep the backup through reconciliation. A later price sheet is not proof of
   an earlier request's price.
6. Verify the process survives a restart without dropping unresolved holds.

### Rollback limits

Downgrading to `1.0.2` does not make a mixed-mode ledger safe, and it can restore
TTL release of uncertain strict holds. Do not edit SQLite rows to "clear" an
unresolved exposure. The accepted migration tests cover old-schema migration;
they do not prove that a manually altered ledger is safe.

### Regression evidence

- `tests/test_budgetguard_03cr.py::test_mixed_strict_and_legacy_access_to_one_database_is_refused`
- `tests/test_budgetguard.py::test_strict_holds_are_not_released_by_ttl_and_can_be_admin_resolved`
- `tests/test_budgetguard.py::test_a_pre_03c_database_is_migrated_and_survives_restart`
- `tests/test_budget.py::test_a_database_from_before_the_rename_is_migrated_in_place`
- `tests/test_budgetguard_03cr.py::test_failed_persistence_rolls_back_and_keeps_the_uncertain_hold`
- `tests/test_budgetguard_bg05.py::test_pricing_provenance_and_billing_measurement_survive_restart`
- `tests/test_budgetguard_bg05.py::test_legacy_settlement_is_unchanged`
- `tests/test_budgetguard.py::test_e2e_strict_budget_disables_unreserved_failover`

---

## What this release does **not** claim

- It does not claim measured production savings. A separate retrospective
  research policy study on 6,382 held-out tasks across 13 model configurations
  reported a 37.19% benchmark-derived historical expenditure reduction versus
  fixed GPT-5 Medium (95% CI 35.18%–39.24%), with a 1.66 percentage-point mean
  quality improvement and 102.77% relative quality retention. Those figures are
  not measured Tamias gateway savings, provenance for this release's invoices,
  or evidence of universal coding quality improvement.
- It does not claim model-selection approval. The research policy remains
  separate from the public gateway; redistribution permissions and deployment
  suitability are unresolved.
- It does not lower the original target of 10,000 unique held-out tasks.
- It does not treat canonical CI as evidence of live provider compatibility;
  CI and publication checks passed for the tagged release, but they verify the
  repository gate and distribution provenance, not production outcomes.
- It does not claim that publication itself confers savings or compatibility;
  the tag, GitHub release and PyPI distributions were verified separately from
  the research evidence described above.

Local gate evidence and research evidence boundaries are retained in the
internal review record and are not part of this public tree.
