"""The report counts metered chat rows the upstream refused with an HTTP error.

Such a row is stored with the code in ``status`` and no ``failure_*`` pair, so
before this line it appeared in neither the cost total nor the
"receipt incomplete" count.  The count covers ``>= 400`` over metered rows
only: a passthrough row is count-only and says nothing about a priced receipt.
"""

from __future__ import annotations

from collections.abc import Sequence

from tamias.cli import main
from tamias.store import Store
from tamias.types import CostBreakdown, Decision, Usage

PRICES = "tests/data/prices.openrouter.toml"
SHEET_DATE = "2026-10-04"
MODEL = "nvidia/nemotron-3-ultra-550b-a55b:free"


def _log(db: str, statuses: Sequence[int], *, route: str = "chat") -> None:
    store = Store(db)
    for index, status in enumerate(statuses):
        passthrough = route == "passthrough"
        store.log_request(
            ts=f"2026-10-04T00:00:{index:02d}Z",
            session_id="s1",
            model_requested="-" if passthrough else MODEL,
            model_used="-" if passthrough else MODEL,
            usage=Usage(
                input_tokens=None if passthrough else 10,
                output_tokens=None if passthrough else 5,
                cached_input_tokens=None,
                cache_write_tokens=None,
            ),
            cost=CostBreakdown(usd=None, formula="test", price_sheet_date=SHEET_DATE),
            latency_ms=100,
            status=str(status),
            decision=Decision(action="STAY", target_model=None, reason="test"),
            price_sheet=PRICES,
            price_simulated=False,
            failure_type="connect_error" if status == 502 else None,
            route=route,
            path="/v1/models" if passthrough else None,
        )
    store.close()


def _run(capsys, db: str) -> str:
    code = main(["report", "--db", db, "--prices", PRICES])
    out = capsys.readouterr().out
    assert code == 0
    return out


def _error_line(out: str) -> str:
    lines = [line for line in out.splitlines() if line.startswith("upstream errors")]
    assert len(lines) == 1, f"expected exactly one upstream-errors line, got {lines}"
    return lines[0]


def test_counts_errors_over_metered_requests_only(tmp_path, capsys):
    db = str(tmp_path / "log.db")
    _log(db, [200, 200, 200, 200, 402, 402, 402, 403, 429, 429])

    line = _error_line(_run(capsys, db))

    assert line.startswith(
        "upstream errors (HTTP >= 400, metered requests): 6 of 10"
    ), line


def test_breakdown_lists_each_status_by_code(tmp_path, capsys):
    db = str(tmp_path / "log.db")
    _log(db, [200, 402, 402, 402, 403, 429, 429])

    line = _error_line(_run(capsys, db))

    assert "(402: 3, 403: 1, 429: 2)" in line, line


def test_passthrough_rows_are_excluded(tmp_path, capsys):
    db = str(tmp_path / "log.db")
    _log(db, [200, 402], route="chat")
    _log(db, [404, 502], route="passthrough")

    line = _error_line(_run(capsys, db))

    assert line == "upstream errors (HTTP >= 400, metered requests): 1 of 2 (402: 1)", line
    assert "404" not in line and "502" not in line


def test_zero_errors_prints_zero_of_metered(tmp_path, capsys):
    db = str(tmp_path / "log.db")
    _log(db, [200, 200, 200])

    line = _error_line(_run(capsys, db))

    assert line == "upstream errors (HTTP >= 400, metered requests): 0 of 3", line
