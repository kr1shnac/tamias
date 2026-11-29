"""B-05: strict-hold recovery must be reachable by an operator.

The independent QA package shipped three strict ``xfail`` placeholders because
the reviewed candidate had no administrative CLI.  The corrected candidate has
``tamias admin budget``, so these are now executable tests against real keys,
real reservations and the shipped command parser.  No command is treated as
passing merely because its help text exists.
"""

from __future__ import annotations

import sqlite3
from decimal import Decimal
from pathlib import Path
from threading import Lock

import pytest
from helpers import PAID, event_rows, reservation_rows

from tamias import cli
from tamias.budget import UNBOUNDED_CUTOFF, BudgetError, BudgetLedger, Limits
from tamias.keys import KeyStore

CEILING = Decimal("0.004224")
OVERSHOOT = Decimal("0.020")
NO_BILL_REASON = "zero-cost acknowledgement: provider confirmed no bill"


def _seed_hold(db: Path, *, label: str = "strict") -> tuple[str, int]:
    """Create a real key and a real strict hold, then close the store."""
    store = KeyStore(db)
    try:
        ledger = store.budget(strict=True)
        key, _token = store.issue(
            label=label, models=[PAID], budget_usd=Decimal("1.00")
        )
        reserve = ledger.try_reserve(
            key.key_id,
            limits=Limits(budget_usd=Decimal("1.00")),
            model=PAID,
            ceiling_usd=CEILING,
        )
        assert reserve.allowed and reserve.reservation_id is not None
        return key.key_id, reserve.reservation_id
    finally:
        store.close()


def _state(db: Path, key_id: str) -> tuple[tuple[object, ...], ...]:
    """Every persisted row the recovery commands may change, in stable form."""
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        holds = conn.execute(
            "SELECT reservation_id, key_id, model, ceiling_micros, created_at "
            "FROM budget_reservations WHERE key_id = ? ORDER BY reservation_id",
            (key_id,),
        ).fetchall()
        events = conn.execute(
            "SELECT reservation_id, usd_micros, settlement_source FROM budget_events "
            "WHERE key_id = ? ORDER BY rowid",
            (key_id,),
        ).fetchall()
    finally:
        conn.close()
    return (
        *(
            (
                "hold",
                row["reservation_id"],
                row["key_id"],
                row["model"],
                row["ceiling_micros"],
                row["created_at"],
            )
            for row in holds
        ),
        *(
            (
                "event",
                row["reservation_id"],
                row["usd_micros"],
                row["settlement_source"],
            )
            for row in events
        ),
    )


def _base_resolve(db: Path, key_id: str, reservation_id: int) -> list[str]:
    return [
        "admin",
        "budget",
        "resolve",
        "--keys-db",
        str(db),
        "--key",
        key_id,
        "--reservation-id",
        str(reservation_id),
        "--usd",
        "0",
    ]


def test_b05_cli_inspects_and_resolves_a_real_hold(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """holds/status preview the exact hold; resolve writes an attributed zero."""
    db = tmp_path / "keys.db"
    key_id, reservation_id = _seed_hold(db)

    assert cli.main(["admin", "budget", "holds", "--keys-db", str(db)]) == 0
    holds = capsys.readouterr().out
    assert str(reservation_id) in holds
    assert key_id in holds
    assert PAID in holds

    assert (
        cli.main(
            ["admin", "budget", "status", "--keys-db", str(db), "--key", key_id]
        )
        == 0
    )
    status = capsys.readouterr().out
    assert "mode: strict" in status
    assert "reservation_count: 1" in status

    before = _state(db, key_id)
    assert cli.main([*_base_resolve(db, key_id, reservation_id), "--reason", "x", "--dry-run"]) == 0
    assert "no writes" in capsys.readouterr().out
    assert _state(db, key_id) == before

    assert (
        cli.main(
            [
                *_base_resolve(db, key_id, reservation_id),
                "--reason",
                NO_BILL_REASON,
                "--yes",
            ]
        )
        == 0
    )
    assert f"resolved hold {reservation_id}" in capsys.readouterr().out
    state = _state(db, key_id)
    assert not [row for row in state if row[0] == "hold" and row[1] == reservation_id]
    assert f"administrative_resolution: {NO_BILL_REASON}" in [
        str(row[-1]) for row in state
    ]

    # Persistence across restart: reopening the database must not resurrect it.
    store = KeyStore(db)
    try:
        assert store.budget(strict=True).reconcile(key_id)["reservation_count"] == 0
    finally:
        store.close()

    assert (
        cli.main(
            ["admin", "budget", "status", "--keys-db", str(db), "--key", key_id]
        )
        == 0
    )
    assert "reservation_count: 0" in capsys.readouterr().out


def test_b05_reason_is_mandatory_and_wrong_or_duplicate_resolution_is_inert(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "keys.db"
    key_id, reservation_id = _seed_hold(db, label="alice")
    # A second real key in the same database is the wrong-key control: its
    # identity is valid, but it does not own the first key's reservation.
    other_key, other_reservation = _seed_hold(db, label="bob")
    assert other_reservation != reservation_id
    before = _state(db, key_id)

    with pytest.raises(SystemExit) as missing:
        cli.main([*_base_resolve(db, key_id, reservation_id), "--dry-run"])
    assert missing.value.code == 2

    assert cli.main([*_base_resolve(db, key_id, reservation_id), "--reason", " ", "--dry-run"]) == 1
    assert "cannot be empty" in capsys.readouterr().err
    assert _state(db, key_id) == before

    wrong = [
        "admin",
        "budget",
        "resolve",
        "--keys-db",
        str(db),
        "--key",
        other_key,
        "--reservation-id",
        str(reservation_id),
        "--usd",
        "0",
        "--reason",
        NO_BILL_REASON,
        "--yes",
    ]
    assert cli.main(wrong) == 1
    assert "no strict hold" in capsys.readouterr().err
    assert _state(db, key_id) == before

    assert (
        cli.main(
            [
                *_base_resolve(db, key_id, reservation_id),
                "--reason",
                NO_BILL_REASON,
                "--yes",
            ]
        )
        == 0
    )
    capsys.readouterr()
    resolved = _state(db, key_id)

    assert (
        cli.main(
            [
                *_base_resolve(db, key_id, reservation_id),
                "--reason",
                NO_BILL_REASON,
                "--yes",
            ]
        )
        == 1
    )
    duplicate_error = capsys.readouterr().err
    assert "no strict hold" in duplicate_error or "disappeared before resolution" in (
        duplicate_error
    )
    assert _state(db, key_id) == resolved, "duplicate resolution changed the ledger"


def test_b05_cli_clears_overshoot_lockout_with_an_attributed_reason(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "keys.db"
    key_id, reservation_id = _seed_hold(db)
    store = KeyStore(db)
    try:
        ledger = store.budget(strict=True)
        assert ledger.settle(
            key_id,
            usd=OVERSHOOT,
            model=PAID,
            reservation_id=reservation_id,
        )
        assert ledger.reconcile(key_id)["overshoot_locked"] is True
    finally:
        store.close()

    base = [
        "admin",
        "budget",
        "clear-overshoot",
        "--keys-db",
        str(db),
        "--key",
        key_id,
        "--reason",
        "declared bound corrected by operator",
    ]
    before = _state(db, key_id)
    assert cli.main([*base, "--dry-run"]) == 0
    assert "no writes" in capsys.readouterr().out
    assert _state(db, key_id) == before

    assert cli.main([*base, "--yes"]) == 0
    assert "cleared overshoot lockout" in capsys.readouterr().out
    assert "overshoot_override: declared bound corrected by operator" in [
        str(row[-1]) for row in _state(db, key_id)
    ]

    assert (
        cli.main(
            ["admin", "budget", "status", "--keys-db", str(db), "--key", key_id]
        )
        == 0
    )
    assert "overshoot_locked: False" in capsys.readouterr().out

    # Recovery is persisted: a reopened ledger admits a fresh reservation.
    store = KeyStore(db)
    try:
        ledger = store.budget(strict=True)
        assert ledger.try_reserve(
            key_id,
            limits=Limits(budget_usd=Decimal("1.00")),
            model=PAID,
            ceiling_usd=CEILING,
        ).allowed
    finally:
        store.close()


def test_b05_reconcile_exposes_unresolved_strict_holds() -> None:
    """Ledger-level acceptance: a hold is visible until an operator resolves it."""
    keys = KeyStore(":memory:")
    try:
        key, _token = keys.issue(label="strict", models=[PAID], budget_usd="1.00")
        ledger = keys.budget(strict=True)
        reserve = ledger.try_reserve(
            key.key_id,
            limits=key.limits,
            model=PAID,
            ceiling_usd=CEILING,
        )
        assert reserve.allowed and reserve.reservation_id is not None
        report = ledger.reconcile(key.key_id)
        assert report["reservation_count"] == 1
        assert report["reserved_micros"] > 0
        assert report["settled_micros"] == 0
        assert ledger.resolve_uncertain(
            key.key_id, reserve.reservation_id, usd=Decimal("0")
        )
        assert ledger.reconcile(key.key_id)["reservation_count"] == 0
    finally:
        keys.close()


def test_b05_resolve_is_attributed_and_by_exact_reservation_id() -> None:
    keys = KeyStore(":memory:")
    try:
        key, _token = keys.issue(label="strict", models=[PAID], budget_usd="1.00")
        ledger = keys.budget(strict=True)
        first = ledger.try_reserve(
            key.key_id, limits=key.limits, model=PAID, ceiling_usd=Decimal("0.002")
        )
        second = ledger.try_reserve(
            key.key_id, limits=key.limits, model=PAID, ceiling_usd=Decimal("0.002")
        )
        assert first.allowed and second.allowed
        assert not ledger.resolve_uncertain(
            key.key_id, first.reservation_id + 999, usd=Decimal("0")
        )
        assert len(reservation_rows(ledger, key.key_id)) == 2
        assert ledger.resolve_uncertain(
            key.key_id, second.reservation_id, usd=Decimal("0")
        )
        event = event_rows(ledger, key.key_id)[-1]
        assert event["reservation_id"] == second.reservation_id
        assert event["settlement_source"] == "administrative_resolution"
        assert event["usd_micros"] == 0
    finally:
        keys.close()


def test_b05_overshoot_lockout_clearance_is_attributed(tmp_path: Path) -> None:
    conn = sqlite3.connect(str(tmp_path / "budget.db"))
    conn.row_factory = sqlite3.Row
    ledger = BudgetLedger(conn, Lock(), strict=True)
    key_id = "vk-overshoot"
    limits = Limits(budget_usd=Decimal("0.010"))
    reserve = ledger.try_reserve(
        key_id, limits=limits, model=PAID, ceiling_usd=Decimal("0.003")
    )
    assert reserve.reservation_id is not None
    assert ledger.settle(
        key_id,
        usd=Decimal("0.004"),
        model=PAID,
        reservation_id=reserve.reservation_id,
    )
    assert ledger.reconcile(key_id)["overshoot_locked"] is True
    assert ledger.try_reserve(
        key_id, limits=limits, model=PAID, ceiling_usd=Decimal("0.003")
    ).reason == "overshoot"

    with pytest.raises(BudgetError, match="non-empty reason"):
        ledger.clear_overshoot_lockout(key_id, reason="  ")
    override_id = ledger.clear_overshoot_lockout(
        key_id, reason="sheet rate corrected by operator"
    )
    assert override_id > 0
    assert "overshoot_override" in event_rows(ledger, key_id)[-1]["settlement_source"]
    assert ledger.try_reserve(
        key_id, limits=limits, model=PAID, ceiling_usd=Decimal("0.003")
    ).allowed
    assert ledger.spend_micros(key_id, UNBOUNDED_CUTOFF) == 4_000
    conn.close()


def test_b05_unknown_outcome_is_charged_not_forgiven(tmp_path: Path) -> None:
    """Conservative control: missing evidence must never become a zero charge."""
    conn = sqlite3.connect(str(tmp_path / "budget.db"))
    conn.row_factory = sqlite3.Row
    ledger = BudgetLedger(conn, Lock(), strict=True)
    limits = Limits(budget_usd=Decimal("0.010"))
    reserve = ledger.try_reserve(
        "vk-unknown", limits=limits, model=PAID, ceiling_usd=Decimal("0.004")
    )
    assert reserve.reservation_id is not None
    assert ledger.settle(
        "vk-unknown",
        usd=None,
        model=PAID,
        reservation_id=reserve.reservation_id,
        conservative=True,
    )
    event = event_rows(ledger, "vk-unknown")[-1]
    assert event["settlement_source"] == "unknown_cost_charged_ceiling"
    assert event["usd_micros"] > 0
    conn.close()
