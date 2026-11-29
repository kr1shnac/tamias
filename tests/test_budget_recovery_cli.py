"""Strict budget recovery through the shipped ``tamias admin budget`` CLI.

The regression these tests defend is reachability: holds persist by design, so
an operator must be able to list them, preview the exact charge, and resolve
them with an attributable reason from the command line without editing SQLite
or calling a private Python API.
"""

from __future__ import annotations

import sqlite3
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from tamias import cli
from tamias.budget import Limits
from tamias.keys import KeyStore

MODEL = "vendor/model"
NOW = datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC)
CEILING_USD = Decimal("0.005")


def _seed_hold(db: Path) -> tuple[str, int]:
    store = KeyStore(db)
    try:
        ledger = store.budget(strict=True)
        key, _ = store.issue(label="alice", budget_usd=Decimal("1.00"))
        reserved = ledger.try_reserve(
            key.key_id,
            limits=Limits(budget_usd=Decimal("1.00")),
            model=MODEL,
            ceiling_usd=CEILING_USD,
            now=NOW,
        )
        assert reserved.allowed
        assert reserved.reservation_id is not None
        return key.key_id, reserved.reservation_id
    finally:
        store.close()


def _seed_overshoot(db: Path) -> tuple[str, int]:
    key_id, reservation_id = _seed_hold(db)
    store = KeyStore(db)
    try:
        ledger = store.budget(strict=True)
        assert ledger.settle(
            key_id,
            usd=Decimal("0.02"),
            reservation_id=reservation_id,
            now=NOW,
        )
    finally:
        store.close()
    return key_id, reservation_id


def _budget_state(db: Path, key_id: str) -> tuple[tuple[object, ...], ...]:
    """Every row the recovery commands may change, in stable form."""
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
            ("event", row["reservation_id"], row["usd_micros"], row["settlement_source"])
            for row in events
        ),
    )


def test_admin_budget_holds_and_status_expose_the_strict_hold(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "keys.db"
    key_id, reservation_id = _seed_hold(db)

    assert cli.main(["admin", "budget", "holds", "--keys-db", str(db)]) == 0
    holds = capsys.readouterr().out
    assert str(reservation_id) in holds
    assert key_id in holds
    assert MODEL in holds
    assert "$0.005000" in holds

    assert (
        cli.main(
            ["admin", "budget", "status", "--keys-db", str(db), "--key", key_id]
        )
        == 0
    )
    status = capsys.readouterr().out
    assert "mode: strict" in status
    assert "reservation_count: 1" in status
    assert "reserved_usd: $0.005000" in status
    assert "overshoot_locked: False" in status


def test_admin_budget_resolve_dry_run_prints_the_exact_hold_and_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "keys.db"
    key_id, reservation_id = _seed_hold(db)
    before = _budget_state(db, key_id)
    reason = "upstream cancelled; no bill"

    code = cli.main(
        [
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
            "--reason",
            reason,
            "--dry-run",
        ]
    )

    assert code == 0
    out = capsys.readouterr().out
    assert f"reservation_id={reservation_id}" in out
    assert f"key_id={key_id}" in out
    assert "ceiling=$0.005000" in out
    assert "proposed charge: $0.000000" in out
    assert f"reason={reason}" in out
    assert "no writes" in out
    assert _budget_state(db, key_id) == before


def test_admin_budget_resolve_refuses_a_missing_or_empty_reason(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "keys.db"
    key_id, reservation_id = _seed_hold(db)
    before = _budget_state(db, key_id)
    base = [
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

    with pytest.raises(SystemExit) as missing:
        cli.main([*base, "--dry-run"])
    assert missing.value.code == 2

    assert cli.main([*base, "--reason", "   ", "--dry-run"]) == 1
    assert "cannot be empty" in capsys.readouterr().err
    assert _budget_state(db, key_id) == before


def test_admin_budget_resolve_persists_the_operator_reason(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "keys.db"
    key_id, reservation_id = _seed_hold(db)
    reason = "provider confirmed no bill"

    code = cli.main(
        [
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
            "--reason",
            reason,
            "--yes",
        ]
    )

    assert code == 0
    assert f"resolved hold {reservation_id}" in capsys.readouterr().out
    state = _budget_state(db, key_id)
    assert not [row for row in state if row[0] == "hold" and row[1] == reservation_id]
    assert f"administrative_resolution: {reason}" in [str(row[-1]) for row in state]


def test_admin_budget_clear_overshoot_is_dry_runnable_and_attributed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "keys.db"
    key_id, _ = _seed_overshoot(db)
    before = _budget_state(db, key_id)
    base = [
        "admin",
        "budget",
        "clear-overshoot",
        "--keys-db",
        str(db),
        "--key",
        key_id,
        "--reason",
        "wrong declared bound; corrected",
    ]

    assert cli.main([*base, "--dry-run"]) == 0
    preview = capsys.readouterr().out
    assert "overshoot_locked: True" in preview
    assert "wrong declared bound; corrected" in preview
    assert "no writes" in preview
    assert _budget_state(db, key_id) == before

    assert cli.main([*base, "--yes"]) == 0
    assert "cleared overshoot lockout" in capsys.readouterr().out
    assert "overshoot_override: wrong declared bound; corrected" in [
        str(row[-1]) for row in _budget_state(db, key_id)
    ]
    assert (
        cli.main(["admin", "budget", "status", "--keys-db", str(db), "--key", key_id])
        == 0
    )
    assert "overshoot_locked: False" in capsys.readouterr().out


def test_admin_budget_refuses_a_legacy_keys_db(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "keys.db"
    store = KeyStore(db)
    try:
        store.budget(strict=False)
    finally:
        store.close()

    assert cli.main(["admin", "budget", "holds", "--keys-db", str(db)]) == 1
    errors = capsys.readouterr().err
    assert "strict" in errors
    assert "--keys-db" in errors
