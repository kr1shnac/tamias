"""Deterministic offline BudgetGuard benchmark with an independent oracle.

No network, no provider, no real money. The oracle (``oracle.py``) does not
import Tamias: it implements the safety contract directly in integer
micro-dollars. This script drives the same seeded operation stream through both
the oracle and the real strict-mode ``BudgetLedger`` and compares their full
observable state after every *sequential* transition.  The concurrent storm is
checked for final-state consistency instead: parallel transitions have no
single oracle ordering, so no per-transition equivalence is claimed for it.

Workloads reported:

* ``equivalence`` -- five seeds x 20,000 transitions (100,000 total). Every
  reserve/settle/duplicate/cross-key/unknown-cost is checked against the oracle,
  including the invariant at every admitted state.
* ``storm`` -- eight threads x 5,000 operations hammer one ledger concurrently.
  Only the final state is compared with the exact-Decimal accounting model.
* ``restart`` -- a file-backed ledger is closed and reopened at fixed points
  while the oracle state is carried forward, proving holds survive restart
  without TTL release.
* ``overshoot`` -- a deliberate above-ceiling settlement, oracle-checked
  lockout persistence, and an attributed operator unlock.

Usage::

    PYTHONPATH=src .venv/bin/python benchmark/scripts/benchmark.py \
        --src src --out /tmp/benchmark.json

``--src`` makes the Tamias source root explicit before the production modules
are imported. The oracle still lives beside this script and imports no Tamias
code.
"""

from __future__ import annotations

import argparse
import json
import random
import sqlite3
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from threading import Lock
from typing import Any


def _declared_source_root() -> str | None:
    """Read ``--src`` before importing the production package."""
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--src", default=None, help="directory containing the tamias package")
    known, _unknown = parser.parse_known_args()
    return known.src


_SOURCE_ROOT = _declared_source_root()
if _SOURCE_ROOT:
    sys.path.insert(0, str(Path(_SOURCE_ROOT).resolve()))

# The oracle lives beside this script and must not import Tamias.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from oracle import Oracle, charge_micros  # noqa: E402

from tamias.budget import (  # noqa: E402
    UNBOUNDED_CUTOFF,
    BudgetLedger,
    Limits,
)

KEY = "vk-bench"
OTHER_KEY = "vk-other"
MODEL = "m-bench"
BUDGET_MICROS = 100_000  # $0.10 of purely notional budget
STORM_BUDGET_MICROS = 100_000_000  # every planned admission fits, so counts are deterministic
STORM_DENY_KEY = "vk-storm-deny"
# Deterministic 40,000-op split across eight workers: reserve_ok + settle_ok +
# reserve_denied = 5,000 per worker. Five workers take 1,791 reserve/settle
# pairs and three take 1,790, giving 14,325 pairs and 11,350 refusals overall.
STORM_PAIRS_PER_WORKER = (1791, 1791, 1791, 1791, 1791, 1790, 1790, 1790)
NOW = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)

SEEDS = (11, 23, 37, 51, 73)
TRANSITIONS_PER_SEED = 20_000
STORM_THREADS = 8
STORM_OPS_PER_THREAD = 5_000
RESTART_MARKS = (2_500, 5_000, 7_500, 10_000, 12_500, 15_000, 17_500)
OVERSHOOT_TRANSITIONS = 2_000


def _new_ledger(path: str | None = None) -> tuple[BudgetLedger, sqlite3.Connection]:
    # Production opens key databases with check_same_thread=False and serialises
    # through BudgetLedger's lock; the storm must use the same configuration.
    conn = sqlite3.connect(path or ":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    ledger = BudgetLedger(conn, Lock(), strict=True)
    # A benchmark harness index: without it, per-transition reconcile() calls
    # scan every event and the 162k-transition run becomes quadratic. The real
    # key store keeps comparable indexes; this only affects evidence runtime.
    conn.execute("CREATE INDEX IF NOT EXISTS bench_events_key ON budget_events(key_id)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS bench_res_key ON budget_reservations(key_id)"
    )
    conn.commit()
    return ledger, conn


def _limits(budget_micros: int) -> Limits:
    return Limits(budget_usd=Decimal(budget_micros) / Decimal(1_000_000))


def _ceiling_usd(micros: int) -> Decimal:
    """Exact micros -> USD; ``ceil_micros`` maps it straight back to ``micros``."""
    return Decimal(micros) / Decimal(1_000_000)


def _ledger_state(
    ledger: BudgetLedger, budget_micros: int, key_id: str = KEY
) -> dict[str, Any]:
    """The ledger's observable state, shaped exactly like ``Oracle.observe``."""
    rows = ledger._conn.execute(
        "SELECT reservation_id FROM budget_reservations WHERE key_id = ? ORDER BY reservation_id",
        (key_id,),
    ).fetchall()
    events = ledger._conn.execute(
        "SELECT reservation_id, usd_micros FROM budget_events "
        "WHERE key_id = ? AND reservation_id IS NOT NULL ORDER BY rowid",
        (key_id,),
    ).fetchall()
    report = ledger.reconcile(key_id)
    spent = ledger.spend_micros(key_id, None)
    reserved = ledger.reserved_micros(key_id, UNBOUNDED_CUTOFF)
    return {
        "spent_micros": spent,
        "reserved_micros": reserved,
        "exposure_micros": spent + reserved,
        "outstanding_ids": sorted(int(r["reservation_id"]) for r in rows),
        "events": [(int(r["reservation_id"]), int(r["usd_micros"])) for r in events],
        "blocked": bool(report["overshoot_locked"]),
        "invariant_holds": spent + reserved <= budget_micros,
        "observed_usd_exact": str(report["observed_usd_exact"]),
    }


def _assert_same(
    oracle: Oracle,
    ledger: BudgetLedger,
    *,
    budget_micros: int = BUDGET_MICROS,
    op: str,
    index: int,
    detail: dict[str, Any] | None = None,
) -> None:
    want = oracle.observe()
    got = _ledger_state(ledger, budget_micros)
    if want != got:
        raise AssertionError(
            f"oracle divergence at {op} #{index}: {detail}\n"
            f"  oracle: {want}\n  ledger: {got}"
        )


def _check_admitted(oracle: Oracle, *, op: str, index: int) -> None:
    """The core contract: every admitted state satisfies the integer inequality."""
    state = oracle.observe()
    if not state["invariant_holds"]:
        raise AssertionError(f"admitted state violates the invariant at {op} #{index}: {state}")


def _run_equivalence(seed: int) -> dict[str, Any]:
    """Drive one seeded stream through oracle and ledger in lockstep."""
    rng = random.Random(seed)
    oracle = Oracle(BUDGET_MICROS)
    ledger, conn = _new_ledger()
    limits = _limits(BUDGET_MICROS)
    counters: dict[str, int] = {
        "reserve_ok": 0,
        "reserve_denied": 0,
        "settle_ok": 0,
        "duplicate_noop": 0,
        "cross_key_noop": 0,
        "unknown_cost": 0,
        "admin_unlock": 0,
        "observe": 0,
    }

    try:
        for index in range(TRANSITIONS_PER_SEED):
            outstanding = sorted(oracle.state.reservations)
            roll = rng.random()

            if roll < 0.45:
                ceiling = rng.randint(1, 4_000)
                oid = oracle.reserve(_ceiling_usd(ceiling))
                res = ledger.try_reserve(
                    KEY, limits=limits, model=MODEL,
                    ceiling_usd=_ceiling_usd(ceiling), now=NOW,
                )
                detail = {"ceiling_micros": ceiling, "oracle_id": oid,
                          "ledger_id": res.reservation_id, "reason": res.reason}
                if (oid is None) != (not res.allowed):
                    raise AssertionError(f"reserve admission mismatch #{index}: {detail}")
                if oid is not None:
                    if res.reservation_id != oid:
                        raise AssertionError(
                            f"reservation identity mismatch #{index}: {detail}"
                        )
                    counters["reserve_ok"] += 1
                else:
                    counters["reserve_denied"] += 1
                _assert_same(oracle, ledger, op="reserve", index=index, detail=detail)
                if oid is not None:
                    _check_admitted(oracle, op="reserve", index=index)

            elif roll < 0.78 and outstanding:
                # Settle a real hold. UNKNOWN cost charges its own ceiling;
                # a measured cost stays inside it. Above-ceiling settlements
                # are exercised in the dedicated ``overshoot`` workload.
                rid = rng.choice(outstanding)
                ceiling_micros = charge_micros(oracle.state.reservations[rid])
                if rng.random() < 0.12:
                    actual = None
                    counters["unknown_cost"] += 1
                else:
                    actual = rng.randint(0, ceiling_micros)
                changed_o = oracle.settle(rid, None if actual is None else _ceiling_usd(actual))
                changed_l = ledger.settle(
                    KEY,
                    usd=None if actual is None else _ceiling_usd(actual),
                    model=MODEL, tokens=1, now=NOW, reservation_id=rid,
                )
                detail = {"rid": rid, "ceiling": ceiling_micros, "actual": actual,
                          "oracle_changed": changed_o, "ledger_changed": changed_l}
                if changed_o != changed_l:
                    raise AssertionError(f"settle outcome mismatch #{index}: {detail}")
                counters["settle_ok"] += int(changed_l)
                _assert_same(oracle, ledger, op="settle", index=index, detail=detail)

                # Immediate duplicate: both must be a no-op.
                dup_o = oracle.settle(rid, 0)
                dup_l = ledger.settle(
                    KEY, usd=Decimal("0"), model=MODEL, now=NOW, reservation_id=rid
                )
                if dup_o or dup_l:
                    raise AssertionError(f"duplicate settlement changed state #{index}")
                counters["duplicate_noop"] += 1
                _assert_same(oracle, ledger, op="duplicate", index=index, detail={"rid": rid})

            elif roll < 0.85:
                # Settlement with an invalid / foreign id must be inert.
                foreign = 10_000_000 + rng.randint(0, 999)
                before = oracle.observe()
                changed_l = ledger.settle(
                    OTHER_KEY, usd=Decimal("0.001"), model=MODEL, now=NOW,
                    reservation_id=foreign,
                )
                changed_o = oracle.settle(foreign, Decimal("0.000001"))  # unknown id -> False
                wrong_key = ledger.settle(
                    OTHER_KEY, usd=Decimal("0.001"), model=MODEL, now=NOW,
                    reservation_id=outstanding[0] if outstanding else foreign,
                )
                detail = {"foreign": foreign, "changed_l": changed_l,
                          "wrong_key_changed": wrong_key, "before": before}
                if changed_l or changed_o or wrong_key:
                    raise AssertionError(f"invalid settlement changed state #{index}: {detail}")
                counters["cross_key_noop"] += 1
                _assert_same(oracle, ledger, op="invalid_settle", index=index, detail=detail)

            else:
                # Observation-only transition; still check the full state.
                counters["observe"] += 1
                _assert_same(oracle, ledger, op="observe", index=index, detail={})
    finally:
        conn.close()

    final = oracle.observe()
    return {
        "seed": seed,
        "transitions": TRANSITIONS_PER_SEED,
        "counters": counters,
        "final": {
            "spent_micros": final["spent_micros"],
            "reserved_micros": final["reserved_micros"],
            "exposure_micros": final["exposure_micros"],
            "events": len(final["events"]),
            "blocked": final["blocked"],
            "invariant_holds": final["invariant_holds"],
        },
        "status": "PASS",
    }


def _run_storm() -> dict[str, Any]:
    """Bounded concurrent reserves and settlements against one ledger.

    Parallel transitions have no single serial order, so this workload does
    **not** claim per-transition oracle equivalence.  It checks the final
    accounting against independent exact-Decimal arithmetic instead.  The
    reserve/settle/refusal mix is fixed per worker so a scheduling change can
    never inflate or deflate the reported operation counts.
    """
    tmp = tempfile.mkdtemp(prefix="tamias-bench-storm-")
    path = str(Path(tmp) / "storm.sqlite3")
    ledger, conn = _new_ledger(path)
    limits = _limits(STORM_BUDGET_MICROS)
    deny_limits = Limits(budget_usd=Decimal("0"))

    def worker(worker_id: int) -> dict[str, Any]:
        rng = random.Random(9000 + worker_id)
        planned_pairs = STORM_PAIRS_PER_WORKER[worker_id]
        planned_denials = STORM_OPS_PER_THREAD - 2 * planned_pairs
        local: dict[str, Any] = {
            "reserve_ok": 0,
            "reserve_denied": 0,
            "settle_ok": 0,
            "reserved": [],   # (reservation_id, ceiling_micros)
            "settled": [],    # (reservation_id, ceiling, charged, observed_usd|None)
            "failures": [],
        }
        held: list[tuple[int, int]] = []

        # Reservations first, then deterministic refusals, then settlements.
        # The workers still overlap in SQLite commits; only the mix is fixed.
        for _ in range(planned_pairs):
            ceiling = rng.randint(1, 3_000)
            res = ledger.try_reserve(
                KEY, limits=limits, model=MODEL,
                ceiling_usd=_ceiling_usd(ceiling), now=NOW,
            )
            if not res.allowed or res.reservation_id is None:
                local["failures"].append(f"planned admission refused: {res.reason}")
                continue
            held.append((res.reservation_id, ceiling))
            local["reserved"].append((res.reservation_id, ceiling))
            local["reserve_ok"] += 1

        for _ in range(planned_denials):
            # A zero-budget key makes the refusal deterministic without relying
            # on which worker happened to reach the shared budget first.
            res = ledger.try_reserve(
                STORM_DENY_KEY, limits=deny_limits, model=MODEL,
                ceiling_usd=_ceiling_usd(1), now=NOW,
            )
            if res.allowed:
                local["failures"].append("planned refusal was admitted")
            local["reserve_denied"] += 1

        for _ in range(planned_pairs):
            rid, ceiling = held.pop(rng.randrange(len(held)))
            actual = rng.randint(0, ceiling)
            amount = _ceiling_usd(actual)
            if ledger.settle(
                KEY, usd=amount, model=MODEL,
                tokens=1, now=NOW, reservation_id=rid,
            ):
                local["settled"].append((rid, ceiling, charge_micros(amount), str(amount)))
                local["settle_ok"] += 1
            else:
                local["failures"].append(f"worker {worker_id} failed to settle {rid}")
        return local

    try:
        started = time.perf_counter()
        with ThreadPoolExecutor(max_workers=STORM_THREADS) as pool:
            summaries = list(pool.map(worker, range(STORM_THREADS)))
        elapsed = time.perf_counter() - started

        failures = [f for summary in summaries for f in summary["failures"]]
        state = _ledger_state(ledger, STORM_BUDGET_MICROS)
        admitted = {
            int(rid): int(ceiling)
            for summary in summaries
            for rid, ceiling in summary["reserved"]
        }
        settled_rows = [
            (int(rid), int(ceiling), int(charged), observed)
            for summary in summaries
            for rid, ceiling, charged, observed in summary["settled"]
        ]
        settled = {
            rid: (ceiling, charged, observed)
            for rid, ceiling, charged, observed in settled_rows
        }
        expected_outstanding = sorted(set(admitted) - set(settled))
        expected_spent = sum(charged for _, charged, _ in settled.values())
        expected_reserved = sum(admitted[rid] for rid in expected_outstanding)
        expected_observed = sum(
            (Decimal(observed) for _, _, observed in settled.values() if observed is not None),
            Decimal("0"),
        )
        checks = {
            "event_count": len(state["events"]) == len(settled_rows),
            "no_duplicate_settlements": len(settled_rows) == len(settled),
            "events_match_settlements": sorted(state["events"]) == sorted(
                (rid, charged) for rid, _, charged, _ in settled_rows
            ),
            "outstanding_ids": state["outstanding_ids"] == expected_outstanding,
            "no_settled_and_outstanding": not set(state["events"]) & set(state["outstanding_ids"]),
            "spent_micros": state["spent_micros"] == expected_spent,
            "reserved_micros": state["reserved_micros"] == expected_reserved,
            "exposure_micros": state["exposure_micros"] == expected_spent + expected_reserved,
            "observed_usd_exact": Decimal(str(state["observed_usd_exact"])) == expected_observed,
            "charges_within_ceilings": all(
                charged <= ceiling for ceiling, charged, _ in settled.values()
            ),
            "invariant_holds": state["invariant_holds"],
            "no_overshoot_lockout": not state["blocked"],
        }
        for name, ok in checks.items():
            if not ok:
                failures.append(f"final-state check failed: {name}")

        totals = {
            "reserve_ok": sum(s["reserve_ok"] for s in summaries),
            "reserve_denied": sum(s["reserve_denied"] for s in summaries),
            "settle_ok": sum(s["settle_ok"] for s in summaries),
        }
        return {
            "threads": STORM_THREADS,
            "operations": STORM_THREADS * STORM_OPS_PER_THREAD,
            "planned_pairs_per_worker": list(STORM_PAIRS_PER_WORKER),
            "oracle_equivalence": False,
            "final_state_consistency": True,
            "final_state_checks": checks,
            "elapsed_seconds": round(elapsed, 3),
            "operations_per_second": round(
                STORM_THREADS * STORM_OPS_PER_THREAD / elapsed, 1
            ),
            "totals": totals,
            "final": {
                "spent_micros": state["spent_micros"],
                "reserved_micros": state["reserved_micros"],
                "exposure_micros": state["exposure_micros"],
                "observed_usd_exact": state["observed_usd_exact"],
                "invariant_holds": state["invariant_holds"],
            },
            "failures": failures[:20],
            "status": "PASS" if not failures else "FAIL",
        }
    finally:
        conn.close()


def _run_restart() -> dict[str, Any]:
    """File-backed ledger reopened mid-stream; oracle carries across restarts."""
    tmp = tempfile.mkdtemp(prefix="tamias-bench-restart-")
    path = str(Path(tmp) / "restart.sqlite3")
    rng = random.Random(4242)
    oracle = Oracle(BUDGET_MICROS)
    ledger, conn = _new_ledger(path)
    limits = _limits(BUDGET_MICROS)
    restarts = 0
    transitions = 20_000
    counters = {"reserve_ok": 0, "reserve_denied": 0, "settle_ok": 0, "observe": 0}

    try:
        for index in range(transitions):
            if index in RESTART_MARKS:
                conn.close()
                ledger, conn = _new_ledger(path)
                restarts += 1
                _assert_same(oracle, ledger, op="restart", index=index)

            outstanding = sorted(oracle.state.reservations)
            roll = rng.random()
            if roll < 0.52:
                ceiling = rng.randint(1, 4_000)
                oid = oracle.reserve(_ceiling_usd(ceiling))
                res = ledger.try_reserve(
                    KEY, limits=limits, model=MODEL,
                    ceiling_usd=_ceiling_usd(ceiling), now=NOW,
                )
                if (oid is None) != (not res.allowed):
                    raise AssertionError(f"restart reserve mismatch #{index}")
                if oid is not None and res.reservation_id != oid:
                    raise AssertionError(f"restart id mismatch #{index}")
                counters["reserve_ok" if oid is not None else "reserve_denied"] += 1
                _assert_same(oracle, ledger, op="reserve", index=index)
                if oid is not None:
                    _check_admitted(oracle, op="reserve-after-restart", index=index)
            elif outstanding:
                rid = rng.choice(outstanding)
                ceiling_micros = charge_micros(oracle.state.reservations[rid])
                actual = None if rng.random() < 0.08 else rng.randint(0, ceiling_micros)
                oracle.settle(rid, None if actual is None else _ceiling_usd(actual))
                changed = ledger.settle(
                    KEY,
                    usd=None if actual is None else _ceiling_usd(actual),
                    model=MODEL, tokens=1, now=NOW, reservation_id=rid,
                )
                if not changed:
                    raise AssertionError(f"restart settle failed #{index}")
                counters["settle_ok"] += 1
                _assert_same(oracle, ledger, op="settle", index=index)
            else:
                counters["observe"] += 1
                _assert_same(oracle, ledger, op="observe", index=index)

        state = oracle.observe()
        return {
            "transitions": transitions,
            "restarts": restarts,
            "counters": counters,
            "final": {
                "spent_micros": state["spent_micros"],
                "reserved_micros": state["reserved_micros"],
                "exposure_micros": state["exposure_micros"],
                "invariant_holds": state["invariant_holds"],
                "blocked": state["blocked"],
            },
            "status": "PASS",
        }
    finally:
        conn.close()


def _run_overshoot() -> dict[str, Any]:
    """Above-ceiling settlement is detected, locked, and explicitly recoverable."""
    tmp = tempfile.mkdtemp(prefix="tamias-bench-overshoot-")
    path = str(Path(tmp) / "overshoot.sqlite3")
    rng = random.Random(777)
    oracle = Oracle(BUDGET_MICROS)
    ledger, conn = _new_ledger(path)
    limits = _limits(BUDGET_MICROS)
    counters = {
        "reserve_ok": 0, "reserve_denied": 0, "settle_ok": 0,
        "overshoots": 0, "admin_unlock": 0, "observe": 0,
    }
    try:
        for index in range(OVERSHOOT_TRANSITIONS):
            outstanding = sorted(oracle.state.reservations)
            roll = rng.random()
            if roll < 0.55:
                ceiling = rng.randint(10, 2_000)
                oid = oracle.reserve(_ceiling_usd(ceiling))
                res = ledger.try_reserve(
                    KEY, limits=limits, model=MODEL,
                    ceiling_usd=_ceiling_usd(ceiling), now=NOW,
                )
                if (oid is None) != (not res.allowed):
                    raise AssertionError(f"overshoot reserve mismatch #{index}")
                counters["reserve_ok" if oid is not None else "reserve_denied"] += 1
                _assert_same(oracle, ledger, op="reserve", index=index)
            elif roll < 0.90 and outstanding:
                rid = rng.choice(outstanding)
                ceiling_micros = charge_micros(oracle.state.reservations[rid])
                # Every third settlement is deliberately above the pinned ceiling.
                overshoot = rng.random() < 0.34
                actual = (
                    ceiling_micros + rng.randint(1, 200)
                    if overshoot
                    else rng.randint(0, ceiling_micros)
                )
                oracle.settle(rid, None if actual is None else _ceiling_usd(actual))
                ledger.settle(
                    KEY, usd=_ceiling_usd(actual), model=MODEL,
                    tokens=1, now=NOW, reservation_id=rid,
                )
                counters["settle_ok"] += 1
                counters["overshoots"] += int(overshoot)
                _assert_same(oracle, ledger, op="settle", index=index)
            elif oracle.state.blocked and roll < 0.96:
                override = ledger.clear_overshoot_lockout(
                    KEY, reason=f"benchmark overshoot index {index}", now=NOW
                )
                if override <= 0:
                    raise AssertionError(f"lockout not cleared #{index}")
                oracle.state.blocked = False
                counters["admin_unlock"] += 1
                _assert_same(oracle, ledger, op="admin_unlock", index=index)
            else:
                counters["observe"] += 1
                _assert_same(oracle, ledger, op="observe", index=index)

        state = oracle.observe()
        return {
            "transitions": OVERSHOOT_TRANSITIONS,
            "counters": counters,
            "final": {
                "spent_micros": state["spent_micros"],
                "reserved_micros": state["reserved_micros"],
                "blocked": state["blocked"],
                "invariant_holds": state["invariant_holds"],
            },
            "status": "PASS",
        }
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--src",
        default=_SOURCE_ROOT,
        help="directory containing the tamias package (default: PYTHONPATH/installed package)",
    )
    parser.add_argument("--out", required=True, help="path for the JSON result")
    args = parser.parse_args()

    started = time.perf_counter()
    equivalence = [_run_equivalence(seed) for seed in SEEDS]
    storm = _run_storm()
    restart = _run_restart()
    overshoot = _run_overshoot()
    elapsed = time.perf_counter() - started

    def counter(name: str) -> int:
        return sum(r["counters"].get(name, 0) for r in equivalence)

    equivalence_transitions = sum(r["transitions"] for r in equivalence)
    sequential_transitions = (
        equivalence_transitions + restart["transitions"] + overshoot["transitions"]
    )
    concurrent_operations = storm["operations"]
    total_operations = sequential_transitions + concurrent_operations

    reserve_ok = (
        counter("reserve_ok")
        + restart["counters"]["reserve_ok"]
        + overshoot["counters"]["reserve_ok"]
        + storm["totals"]["reserve_ok"]
    )
    settle_ok = (
        counter("settle_ok")
        + restart["counters"]["settle_ok"]
        + overshoot["counters"]["settle_ok"]
        + storm["totals"]["settle_ok"]
    )
    reserve_settle_operations = reserve_ok + settle_ok
    observations = (
        counter("observe")
        + restart["counters"]["observe"]
        + overshoot["counters"]["observe"]
    )
    refusals = (
        counter("reserve_denied")
        + restart["counters"]["reserve_denied"]
        + overshoot["counters"]["reserve_denied"]
        + storm["totals"]["reserve_denied"]
    )
    cross_key_noops = counter("cross_key_noop")
    admin_unlocks = counter("admin_unlock") + overshoot["counters"]["admin_unlock"]
    duplicate_annotations = counter("duplicate_noop")
    unknown_costs = counter("unknown_cost")
    overshoot_annotations = overshoot["counters"]["overshoots"]

    identities = {
        "operations_162000": total_operations == 162_000,
        "sequential_122000": sequential_transitions == 122_000,
        "concurrent_40000": concurrent_operations == 40_000,
        "reserve_settle_30258": reserve_settle_operations == 30_258,
        "pairs_15129": reserve_ok == settle_ok == 15_129,
        "partition": reserve_settle_operations
        + admin_unlocks
        + refusals
        + observations
        + cross_key_noops
        == total_operations,
        "no_inflated_transitions": (
            sum(r["transitions"] for r in equivalence) == 100_000
            and restart["transitions"] == 20_000
            and overshoot["transitions"] == 2_000
        ),
        "storm_final_state_only": storm["oracle_equivalence"] is False
        and storm["final_state_consistency"] is True,
    }
    if not all(identities.values()):
        counts = dict(
            reserve_ok=reserve_ok,
            settle_ok=settle_ok,
            observations=observations,
            refusals=refusals,
            cross_key_noops=cross_key_noops,
            admin_unlocks=admin_unlocks,
        )
        raise AssertionError(
            f"benchmark accounting identities failed: {identities}; counts={counts}"
        )

    oracle_source = Path(__file__).with_name("oracle.py").read_text(encoding="utf-8")
    oracle_imports_tamias = "import tamias" in oracle_source or "from tamias" in oracle_source
    if oracle_imports_tamias:
        raise AssertionError("the independent oracle must not import Tamias")

    all_pass = (
        all(r["status"] == "PASS" for r in equivalence)
        and storm["status"] == "PASS"
        and restart["status"] == "PASS"
        and overshoot["status"] == "PASS"
    )
    result = {
        "workload": "budgetguard_offline_benchmark",
        "oracle_imports_tamias": oracle_imports_tamias,
        "oracle_money_model": "exact Decimal USD; integer micros only at the observation boundary",
        "network_calls": 0,
        "paid_inference_usd": 0.0,
        "budget_micros": BUDGET_MICROS,
        "operations": {
            "total": total_operations,
            "sequential": sequential_transitions,
            "concurrent": concurrent_operations,
            "sequential_breakdown": {
                "equivalence": equivalence_transitions,
                "restart": restart["transitions"],
                "overshoot": overshoot["transitions"],
            },
        },
        "lifecycle": {
            "reserve_ok": reserve_ok,
            "settle_ok": settle_ok,
            "reserve_settle_operations": reserve_settle_operations,
            "pairs": reserve_settle_operations // 2,
            "sequential_operations": (
                counter("reserve_ok")
                + counter("settle_ok")
                + restart["counters"]["reserve_ok"]
                + restart["counters"]["settle_ok"]
                + overshoot["counters"]["reserve_ok"]
                + overshoot["counters"]["settle_ok"]
            ),
            "concurrent_operations": (
                storm["totals"]["reserve_ok"] + storm["totals"]["settle_ok"]
            ),
        },
        "outcomes": {
            "mutations": reserve_settle_operations,
            "administrative_overrides": admin_unlocks,
            "refusals": refusals,
            "observations": observations,
            "no_ops": cross_key_noops,
            "annotations_not_counted_as_operations": {
                "duplicate_settlements": duplicate_annotations,
                "unknown_cost_settlements": unknown_costs,
                "above_ceiling_settlements": overshoot_annotations,
            },
        },
        "accounting_identities": identities,
        "elapsed_seconds": round(elapsed, 3),
        "equivalence": equivalence,
        "storm": storm,
        "restart": restart,
        "overshoot": overshoot,
        "status": "PASS" if all_pass else "FAIL",
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if all_pass else 1


if __name__ == "__main__":
    raise SystemExit(main())
