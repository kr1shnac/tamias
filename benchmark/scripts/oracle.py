"""Independent exact-Decimal reference model for the BudgetGuard benchmark.

This module imports no Tamias code. Money is represented as exact ``Decimal``
USD; the observable ledger state is integer micro-dollars obtained by an
independent ceiling conversion. It implements the contract directly:

    settled_charges + sum(outstanding_reserved_ceilings) <= budget

at every committed state, with unique reservation identities and atomic
reserve/settle transitions.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_CEILING, Decimal

MICROS_PER_USD = Decimal(1_000_000)


def charge_micros(amount_usd: Decimal) -> int:
    """Conservatively charge an exact USD amount to whole micro-dollars."""
    return int((amount_usd * MICROS_PER_USD).to_integral_value(rounding=ROUND_CEILING))


@dataclass
class OracleState:
    budget_micros: int
    spent_micros: int = 0
    observed_usd_exact: Decimal = Decimal("0")
    reservations: dict[int, Decimal] = field(default_factory=dict)
    events: list[tuple[int, int]] = field(default_factory=list)  # (reservation_id, charged)
    next_id: int = 1
    blocked: bool = False

    @property
    def reserved_micros(self) -> int:
        return sum(charge_micros(ceiling) for ceiling in self.reservations.values())

    @property
    def exposure_micros(self) -> int:
        return self.spent_micros + self.reserved_micros

    @property
    def invariant_holds(self) -> bool:
        return self.exposure_micros <= self.budget_micros


class Oracle:
    """Reference model; every method returns what a correct gateway must do."""

    def __init__(self, budget_micros: int) -> None:
        self.state = OracleState(budget_micros=budget_micros)

    def reserve(self, ceiling_usd: Decimal) -> int | None:
        s = self.state
        ceiling = charge_micros(ceiling_usd)
        if s.blocked or ceiling < 0:
            return None
        if s.exposure_micros + ceiling > s.budget_micros:
            return None
        reservation_id = s.next_id
        s.next_id += 1
        s.reservations[reservation_id] = ceiling_usd
        return reservation_id

    def settle(self, reservation_id: int, actual_usd: Decimal | None) -> bool:
        s = self.state
        if reservation_id not in s.reservations:
            return False  # duplicate or invalid: no state change
        ceiling_usd = s.reservations.pop(reservation_id)
        amount_usd = ceiling_usd if actual_usd is None else actual_usd
        charged = charge_micros(amount_usd)
        s.spent_micros += charged
        if actual_usd is not None:
            s.observed_usd_exact += actual_usd
        s.events.append((reservation_id, charged))
        if charged > charge_micros(ceiling_usd):
            s.blocked = True
        return True

    def observe(self) -> dict[str, object]:
        s = self.state
        return {
            "spent_micros": s.spent_micros,
            "reserved_micros": s.reserved_micros,
            "exposure_micros": s.exposure_micros,
            "outstanding_ids": sorted(s.reservations),
            "events": list(s.events),
            "blocked": s.blocked,
            "invariant_holds": s.invariant_holds,
            "observed_usd_exact": str(s.observed_usd_exact),
        }
