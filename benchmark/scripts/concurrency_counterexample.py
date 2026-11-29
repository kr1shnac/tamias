"""Reproduce the Task 01 variable-ceiling BudgetLedger counterexample.

Usage:
    .venv/bin/python benchmark/scripts/concurrency_counterexample.py \
        --src <source-root> --out <result.json> [--strict]

``--strict`` selects the 03C strict contract against the same scenario; omit it
for the pre-fix behaviour.

The scenario is exactly the one reported by independent ChatGPT testing:
$0.010 total budget, A reserves $0.008, B reserves $0.002, B settles first,
the oldest matching-model reservation (A's) is released, C then reserves
$0.006 and is admitted, and all three settle inside their own ceilings.
"""

from __future__ import annotations

import argparse
import inspect
import json
import sqlite3
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from threading import Lock

NOW = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)
KEY = "vk-counterexample"
MODEL = "vendor/model"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--src", required=True, help="directory containing the tamias package")
    parser.add_argument("--out", required=True)
    parser.add_argument("--strict", action="store_true", help="use the 03C strict contract")
    args = parser.parse_args()

    sys.path.insert(0, str(Path(args.src).resolve()))
    from tamias.budget import BudgetLedger, Limits, from_micros, to_micros  # noqa: E402

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    ledger_params = inspect.signature(BudgetLedger.__init__).parameters
    if "strict" in ledger_params:
        ledger = BudgetLedger(conn, Lock(), strict=args.strict)
    else:
        ledger = BudgetLedger(conn, Lock())
    limits = Limits(budget_usd=Decimal("0.010"))

    def state() -> dict[str, object]:
        return {
            "settled_usd": str(from_micros(ledger.spend_micros(KEY, None))),
            "settled_micros": ledger.spend_micros(KEY, None),
            "reserved_usd": str(from_micros(ledger.reserved_micros(KEY, "1970-01-01"))),
            "reserved_micros": ledger.reserved_micros(KEY, "1970-01-01"),
            "reservation_rows": [
                dict(row)
                for row in conn.execute(
                    "SELECT reservation_id, key_id, model, ceiling_micros, created_at "
                    "FROM budget_reservations ORDER BY reservation_id"
                ).fetchall()
            ],
            "event_rows": [
                dict(row)
                for row in conn.execute(
                    "SELECT event_id, model, usd_micros, tokens FROM budget_events "
                    "ORDER BY event_id"
                ).fetchall()
            ],
        }

    trace: list[dict[str, object]] = []

    def record(step: str, **extra: object) -> None:
        row: dict[str, object] = {"step": step, **extra, **state()}
        row["exposure_micros"] = int(row["settled_micros"]) + int(row["reserved_micros"])
        row["invariant_holds"] = row["exposure_micros"] <= to_micros(Decimal("0.010"))
        trace.append(row)

    def reserve(name: str, amount: str) -> dict[str, object]:
        result = ledger.try_reserve(
            KEY,
            limits=limits,
            model=MODEL,
            ceiling_usd=Decimal(amount),
            now=NOW,
        )
        reservation_id = getattr(result, "reservation_id", None)
        record(
            f"reserve_{name}",
            ceiling_usd=amount,
            allowed=result.allowed,
            reason=result.reason,
            reservation_id=reservation_id,
        )
        return {
            "allowed": result.allowed,
            "reason": result.reason,
            "reservation_id": reservation_id,
        }

    settle_params = inspect.signature(BudgetLedger.settle).parameters

    def settle(
        name: str, amount: str | None, reservation_id: int | None = None
    ) -> dict[str, object]:
        params: dict[str, object] = {
            "usd": None if amount is None else Decimal(amount),
            "model": MODEL,
            "tokens": 1,
            "now": NOW,
        }
        if "reservation_id" in settle_params and reservation_id is not None:
            params["reservation_id"] = reservation_id
        result = ledger.settle(KEY, **params)
        record(
            f"settle_{name}",
            settled_usd_reported=amount,
            reservation_id_used=reservation_id,
            reservation_released=result,
        )
        return {"reservation_released": result}

    a = reserve("A", "0.008")
    b = reserve("B", "0.002")
    settle("B_first", "0.002", b.get("reservation_id"))
    admission_c = reserve("C", "0.006")
    settle("A", "0.008", a.get("reservation_id"))
    if admission_c["allowed"]:
        settle("C", "0.006", admission_c.get("reservation_id"))
    else:
        record("C_not_forwarded", reason=admission_c["reason"])

    final = trace[-1]
    # Duplicate settlement: the same request is logged twice.
    dup_params: dict[str, object] = {
        "usd": Decimal("0.001"),
        "model": MODEL,
        "tokens": 1,
        "now": NOW,
    }
    if "reservation_id" in settle_params and a.get("reservation_id") is not None:
        dup_params["reservation_id"] = a["reservation_id"]
    dup = ledger.settle(KEY, **dup_params)
    record("duplicate_settlement", reservation_released=dup)

    out = {
        "scenario": "task_01_variable_ceiling_counterexample",
        "mode": "strict" if args.strict else "legacy",
        "source": str(Path(args.src).resolve()),
        "budget_usd": "0.010",
        "budget_micros": to_micros(Decimal("0.010")),
        "ceilings_usd": {"A": "0.008", "B": "0.002", "C": "0.006"},
        "settle_supports_reservation_id": "reservation_id" in settle_params,
        "admission_C_allowed": admission_c["allowed"],
        "incorrect_admission_count": 1 if admission_c["allowed"] else 0,
        "final_settled_micros": int(final["settled_micros"]),
        "final_reserved_micros": int(final["reserved_micros"]),
        "overshoot_micros": int(final["settled_micros"]) - to_micros(Decimal("0.010")),
        "overshoot_percent": round(
            100.0
            * (int(final["settled_micros"]) - to_micros(Decimal("0.010")))
            / to_micros(Decimal("0.010")),
            3,
        ),
        "duplicate_settlement_changed_spend": (
            ledger.spend_micros(KEY, None) != int(final["settled_micros"])
        ),
        "all_observable_states_valid": all(bool(row["invariant_holds"]) for row in trace),
        "trace": trace,
    }
    Path(args.out).write_text(json.dumps(out, indent=2, sort_keys=True) + "\n")
    print(json.dumps({k: v for k, v in out.items() if k != "trace"}, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
