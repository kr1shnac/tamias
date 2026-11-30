"""Tests for the SQLite request log.

The two properties that matter here are that UNKNOWN stays distinguishable
from zero after a round trip through the database, and that the schema has
nowhere to put prompt or response text.  No test touches the network.
"""

import sqlite3
import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from tamias.store import (  # noqa: E402
    COLUMNS,
    EFFORT_VALUES,
    GENERATION_ID_MAX_CHARS,
    PATH_MAX_CHARS,
    ROUTE_VALUES,
    Store,
    StoreError,
    sanitize_effort,
    sanitize_path,
    sanitize_route,
)
from tamias.types import CostBreakdown, Decision, Usage  # noqa: E402

SHEET_DATE = "2026-10-04"
TS = "2026-10-04T12:00:00Z"


def days_ago(days: int) -> str:
    """An ISO timestamp relative to the clock, not a date baked into the test.

    ``prune`` compares against ``datetime.now(UTC)``, so a literal date that is
    inside a 30-day window today falls out of it tomorrow.  Anchoring to now
    keeps these tests about the policy, not about the calendar.
    """
    return (datetime.now(UTC) - timedelta(days=days)).isoformat()

KNOWN_USAGE = Usage(1_000, 200, 200, 0)
UNKNOWN_USAGE = Usage(None, None, None, None)
KNOWN_COST = CostBreakdown(0.00246, "usd = (0.00246)", SHEET_DATE)
UNKNOWN_COST = CostBreakdown(
    None, "usd = unknown: output", SHEET_DATE, source="unknown"
)
STAY = Decision(action="STAY", target_model=None, reason="already on the cheap model")
SWITCH = Decision(
    action="SWITCH", target_model="model-b", reason="request 3 of 3", persisted_only=True
)


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    opened = Store(tmp_path / "requests.sqlite")
    try:
        yield opened
    finally:
        opened.close()


def log(
    store: Store,
    usage: Usage = KNOWN_USAGE,
    cost: CostBreakdown = KNOWN_COST,
    decision: Decision = STAY,
    latency_ms: int | None = 120,
    ts: str = TS,
    generation_id: str | None = None,
    effort_requested: str | None = None,
    effort_used: str | None = None,
    decision_target_effort: str | None = None,
    route: str | None = None,
    path: object = None,
) -> int:
    return store.log_request(
        ts,
        "session-1",
        "model-a",
        "model-a",
        usage,
        cost,
        latency_ms,
        "200",
        decision,
        price_sheet=SHEET_DATE,
        price_simulated=False,
        generation_id=generation_id,
        effort_requested=effort_requested,
        effort_used=effort_used,
        decision_target_effort=decision_target_effort,
        route=route,
        path=path,
    )


def test_log_request_persists_every_field(store: Store) -> None:
    row_id = log(store)

    (row,) = store.rows()
    assert row["id"] == row_id == 1
    assert row["ts"] == TS
    assert row["session_id"] == "session-1"
    assert row["model_requested"] == "model-a"
    assert row["model_used"] == "model-a"
    assert row["input_tokens"] == 1_000
    assert row["output_tokens"] == 200
    assert row["cached_input_tokens"] == 200
    assert row["cache_write_tokens"] == 0
    assert row["cost_usd"] is None, "new rows never write the pre-split generic column"
    assert row["computed_list_cost_usd"] == 0.00246
    assert row["cost_source"] == "computed"
    assert row["price_sheet_date"] == SHEET_DATE
    assert row["latency_ms"] == 120
    assert row["status"] == "200"
    assert row["decision_action"] == "STAY"
    assert row["decision_target_model"] is None
    assert row["decision_reason"] == "already on the cheap model"


def test_generation_id_is_nullable_and_persisted(store: Store) -> None:
    log(store, generation_id="gen-123")
    (row,) = store.rows()
    assert row["generation_id"] == "gen-123"


@pytest.mark.parametrize(
    "value",
    [
        "gen with spaces",
        "gen\tid",
        "gen id\nwith newline",
        "a" * (GENERATION_ID_MAX_CHARS + 1),
        "",
        None,
        12345,
        ["gen-123"],
    ],
    ids=["spaces", "tab", "newline", "too-long", "empty", "none", "number", "list"],
)
def test_a_generation_id_that_is_not_a_bare_identifier_is_stored_as_null(
    store: Store, value: object
) -> None:
    """The log itself refuses the value, whatever the caller passes.

    This is the store's own guarantee rather than the proxy's: the only writer of
    the row decides, so no caller can put prose into ``generation_id``.
    """
    log(store, generation_id=value)  # type: ignore[arg-type]

    (row,) = store.rows()
    assert row["generation_id"] is None


def test_a_generation_id_at_the_length_cap_is_still_persisted(store: Store) -> None:
    """The cap is inclusive; the longest admissible id survives."""
    longest = "g" * GENERATION_ID_MAX_CHARS
    log(store, generation_id=longest)

    (row,) = store.rows()
    assert row["generation_id"] == longest


def test_unknown_fields_are_stored_as_null_never_as_zero(store: Store) -> None:
    log(store, usage=UNKNOWN_USAGE, cost=UNKNOWN_COST, latency_ms=None)

    (row,) = store.rows()
    for field in ("input_tokens", "output_tokens", "cached_input_tokens", "cache_write_tokens"):
        assert row[field] is None, f"{field} must be NULL, not 0"
        assert row[field] != 0
    assert row["cost_usd"] is None
    assert row["computed_list_cost_usd"] is None
    assert row["cost_source"] == "unknown"
    assert row["latency_ms"] is None


def test_nulls_survive_a_reopen_of_the_database_file(tmp_path: Path) -> None:
    path = tmp_path / "requests.sqlite"
    first = Store(path)
    try:
        log(first, usage=UNKNOWN_USAGE, cost=UNKNOWN_COST, latency_ms=None)
    finally:
        first.close()

    # Read the file with plain sqlite3 to prove the values really are NULL on
    # disk, not merely None through this module's row factory.
    with sqlite3.connect(path) as reader:
        stored = reader.execute(
            "SELECT input_tokens, output_tokens, cached_input_tokens, cache_write_tokens,"
            " cost_usd, latency_ms, price_sheet_date, computed_list_cost_usd, cost_source"
            " FROM requests"
        ).fetchone()
    assert stored == (None, None, None, None, None, None, SHEET_DATE, None, "unknown")


def test_zero_fields_are_stored_as_zero_not_as_null(store: Store) -> None:
    # Zero is a real measurement and must not be confused with unknown.
    log(
        store,
        usage=Usage(0, 0, 0, 0),
        cost=CostBreakdown(0.0, "usd = 0.0", SHEET_DATE),
        latency_ms=0,
    )

    (row,) = store.rows()
    assert (row["input_tokens"], row["output_tokens"]) == (0, 0)
    assert (row["cached_input_tokens"], row["cache_write_tokens"]) == (0, 0)
    assert row["cost_usd"] is None
    assert row["computed_list_cost_usd"] == 0.0
    assert row["cost_source"] == "computed"
    assert row["latency_ms"] == 0


def test_stay_decision_records_no_target_model(store: Store) -> None:
    # A STAY decision has no target, so the column stays NULL rather than
    # repeating the model that was already in use.
    log(store, decision=STAY)

    (row,) = store.rows()
    assert row["decision_action"] == "STAY"
    assert row["decision_target_model"] is None


def test_shadow_decision_is_recorded_alongside_the_model_actually_used(store: Store) -> None:
    # In shadow mode the switch was not acted on, but it is still logged, and
    # model_used still names the model that really served the request.
    store.log_request(
        TS,
        "session-1",
        "model-a",
        "model-a",
        KNOWN_USAGE,
        KNOWN_COST,
        120,
        "200",
        SWITCH,
    )

    (row,) = store.rows()
    assert row["model_requested"] == "model-a"
    assert row["model_used"] == "model-a"
    assert row["decision_action"] == "SWITCH"
    assert row["decision_target_model"] == "model-b"
    assert row["decision_reason"] == "request 3 of 3"


def test_store_creates_the_database_file_and_table(tmp_path: Path) -> None:
    path = tmp_path / "logs" / "requests.sqlite"

    created = Store(path)
    try:
        assert path.exists()
        assert created.rows() == []
    finally:
        created.close()

    # Reopening the same path must not fail on the existing table.
    reopened = Store(path)
    try:
        log(reopened, usage=UNKNOWN_USAGE, cost=UNKNOWN_COST)
        assert len(reopened.rows()) == 1
    finally:
        reopened.close()


def test_rows_are_returned_oldest_first(store: Store) -> None:
    log(store, ts="2026-10-04T12:00:00Z")
    log(store, ts="2026-10-04T12:00:01Z")
    log(store, ts="2026-10-04T12:00:02Z")

    ids = [row["id"] for row in store.rows()]
    timestamps = [row["ts"] for row in store.rows()]
    assert ids == sorted(ids)
    assert timestamps == [
        "2026-10-04T12:00:00Z",
        "2026-10-04T12:00:01Z",
        "2026-10-04T12:00:02Z",
    ]


def test_schema_has_no_column_for_request_or_response_text(store: Store) -> None:
    log(store)
    (row,) = store.rows()

    # Every string in the row is one of the fixed metadata fields below: there
    # is no column that could hold a prompt, a response or any other free text.
    text_columns = {
        key for key, value in zip(row.keys(), row, strict=True) if isinstance(value, str)
    }
    assert text_columns == {
        "ts",
        "session_id",
        "model_requested",
        "model_used",
        "price_sheet_date",
        "price_sheet",
        "status",
        "decision_action",
        "decision_reason",
        "cost_source",
    }
    for forbidden in ("prompt", "content", "text", "message", "body", "completion"):
        assert forbidden not in " ".join(row.keys())


def test_columns_are_the_documented_set(store: Store) -> None:
    log(store)
    (row,) = store.rows()

    assert tuple(row.keys()) == ("id", *COLUMNS)
    # The audit columns are appended, not slotted into the middle:
    # ALTER TABLE can only add at the end, so this order is the one an existing
    # log has too.
    assert COLUMNS == (
        "ts",
        "session_id",
        "model_requested",
        "model_used",
        "input_tokens",
        "output_tokens",
        "cached_input_tokens",
        "cache_write_tokens",
        "cost_usd",
        "price_sheet_date",
        "latency_ms",
        "status",
        "decision_action",
        "decision_target_model",
        "decision_reason",
        "price_sheet",
        "price_simulated",
        "provider_cost_usd",
        "generation_id",
        "project",
        "effort_requested",
        "effort_used",
        "decision_target_effort",
        "computed_list_cost_usd",
        "cost_source",
        "failure_stage",
        "failure_type",
        "router_mode",
        "route",
        "path",
    )


def test_price_provenance_is_persisted_with_the_number(store: Store) -> None:
    """A number carries the sheet identity that produced it."""
    log(store)

    (row,) = store.rows()
    assert row["price_sheet"] == SHEET_DATE
    assert row["price_simulated"] == 0
    assert row["cost_source"] == "computed"


def test_provider_cost_is_nullable_and_persisted(store: Store) -> None:
    log(store, usage=Usage(1_000, 200, 200, 0, provider_cost_usd=0.0025))

    (row,) = store.rows()
    assert row["provider_cost_usd"] == 0.0025


def test_failure_ledger_accepts_only_coded_values(store: Store) -> None:
    store.log_request(
        TS,
        "session-1",
        "model-a",
        "model-a",
        KNOWN_USAGE,
        KNOWN_COST,
        120,
        "502",
        STAY,
        failure_stage="stream",
        failure_type="read_error",
    )
    store.log_request(
        TS,
        "session-2",
        "model-a",
        "model-a",
        KNOWN_USAGE,
        KNOWN_COST,
        120,
        "502",
        STAY,
        failure_stage='raw exception: sk-or-v1-SECRET',
        failure_type='raw exception: sk-or-v1-SECRET',
    )

    rows = store.rows()
    assert (rows[0]["failure_stage"], rows[0]["failure_type"]) == ("stream", "read_error")
    assert rows[1]["failure_stage"] is None
    assert rows[1]["failure_type"] is None


def test_the_three_money_columns_stay_independent(store: Store) -> None:
    """Billed, computed and the pre-split generic never share a meaning.

    The provider may bill one number (0.0025), the sheet-computed list price is
    another (0.00246), and the legacy ``cost_usd`` column must not read as
    either of them -- new rows leave it NULL so nothing can mistake it for the
    computed number the old engine used to store there.
    """
    log(
        store,
        usage=Usage(1_000, 200, 200, 0, provider_cost_usd=0.0025),
        cost=CostBreakdown(0.00246, "usd = (0.00246)", SHEET_DATE),
    )

    (row,) = store.rows()
    assert row["provider_cost_usd"] == 0.0025
    assert row["computed_list_cost_usd"] == 0.00246
    assert row["cost_source"] == "computed"
    assert row["cost_usd"] is None


def test_reopening_an_old_schema_adds_nullable_audit_columns(tmp_path: Path) -> None:
    path = tmp_path / "old.sqlite"
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE requests (id INTEGER PRIMARY KEY, ts TEXT NOT NULL, "
            "session_id TEXT NOT NULL, "
            "model_requested TEXT NOT NULL, model_used TEXT NOT NULL, input_tokens INTEGER, "
            "output_tokens INTEGER, cached_input_tokens INTEGER, cache_write_tokens INTEGER, "
            "cost_usd REAL, price_sheet_date TEXT NOT NULL, latency_ms INTEGER, "
            "status TEXT NOT NULL, decision_action TEXT NOT NULL, "
            "decision_target_model TEXT, decision_reason TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO requests (id, ts, session_id, model_requested, model_used, "
            "price_sheet_date, status, decision_action, decision_reason, input_tokens) "
            "VALUES (1, ?, 'session-old', 'model-a', 'model-a', ?, '200', 'STAY', "
            "'old row', 5)",
            (TS, SHEET_DATE),
        )

    opened = Store(path)
    try:
        columns = {row[1] for row in opened._conn.execute("PRAGMA table_info(requests)")}
        kept = opened.rows()
    finally:
        opened.close()

    assert {
        "price_sheet",
        "price_simulated",
        "provider_cost_usd",
        "generation_id",
        "effort_requested",
        "effort_used",
        "decision_target_effort",
        "computed_list_cost_usd",
        "cost_source",
        "failure_stage",
        "failure_type",
        "router_mode",
        "route",
        "path",
    } <= columns
    # The upgrade adds a NULL column; it does not lose the rows already there.
    assert len(kept) == 1
    assert kept[0]["input_tokens"] == 5
    assert kept[0]["path"] is None


def test_effort_fields_are_nullable_and_persisted(store: Store) -> None:
    log(
        store,
        effort_requested="high",
        effort_used="low",
        decision_target_effort="low",
    )

    (row,) = store.rows()
    assert row["effort_requested"] == "high"
    assert row["effort_used"] == "low"
    assert row["decision_target_effort"] == "low"


# --- effort is a closed vocabulary, never request text ------------------------


def test_every_known_effort_level_survives_the_round_trip(store: Store) -> None:
    """The six admissible values are stored verbatim, so no real level is lost."""
    for value in sorted(EFFORT_VALUES):
        log(
            store,
            effort_requested=value,
            effort_used=value,
            decision_target_effort=value,
        )
        row = store.rows()[-1]
        assert row["effort_requested"] == value, f"{value!r} was dropped"
        assert row["effort_used"] == value
        assert row["decision_target_effort"] == value
    assert len(store.rows()) == len(EFFORT_VALUES)


@pytest.mark.parametrize(
    "value",
    [
        "ultra",
        "HIGH",
        "high priority",
        "sk-or-v1-0123456789abcdef",
        "SECRET-PROMPT",
        "effort\nhigh",
        "",
        "a" * 4096,
        None,
        123,
        ["high"],
    ],
    ids=[
        "unknown-level",
        "wrong-case",
        "with-space",
        "api-key",
        "prompt-like",
        "with-newline",
        "empty",
        "very-long",
        "none-value",
        "not-a-string",
        "not-a-scalar",
    ],
)
def test_effort_that_is_not_a_known_level_is_stored_as_null(
    store: Store, value: object
) -> None:
    """The store refuses it, whatever the caller passes.

    ``effort_requested`` comes from the client's request body, so this is the
    only place that decides what may be written: no caller can put a prompt or
    a credential into an effort column.  A fixed vocabulary rather than a
    character class, because ``sk-or-v1-...`` has no space in it and would
    pass a shape check.
    """
    log(store, effort_requested=value, effort_used=value, decision_target_effort=value)  # type: ignore[arg-type]

    (row,) = store.rows()
    assert row["effort_requested"] is None
    assert row["effort_used"] is None
    assert row["decision_target_effort"] is None


def test_sanitize_effort_is_pure_and_type_tolerant() -> None:
    """A non-string is never coerced into a level."""
    assert sanitize_effort(None) is None
    assert sanitize_effort(True) is None
    assert sanitize_effort(b"high") is None
    assert sanitize_effort("high") == "high"


# --- route is a closed vocabulary, never a request path -----------------------


def test_every_known_route_survives_the_round_trip(store: Store) -> None:
    """Each route label is stored verbatim, so the coverage matrix is exact."""
    for value in sorted(ROUTE_VALUES):
        log(store, route=value)
        assert store.rows()[-1]["route"] == value
    assert len(store.rows()) == len(ROUTE_VALUES)
    assert store.rows()[0]["route"] == "chat"


@pytest.mark.parametrize(
    "value",
    [
        "/v1/embeddings",
        "PASSTHROUGH",
        "passthrough ",
        "sk-or-v1-0123456789abcdef",
        "SECRET-PROMPT",
        "",
        "a" * 4096,
        None,
        123,
        ["chat"],
    ],
    ids=[
        "request-path",
        "wrong-case",
        "with-space",
        "api-key",
        "prompt-like",
        "empty",
        "very-long",
        "none-value",
        "not-a-string",
        "not-a-scalar",
    ],
)
def test_a_route_that_is_not_known_is_stored_as_null(store: Store, value: object) -> None:
    """The store refuses it, whatever the caller passes.

    A route label is written by the proxy's own handlers, never from the wire,
    but the store is the last line: a value that is not one of tamias's own
    routes -- a request path, a header, a key -- becomes NULL rather than text.
    """
    log(store, route=value)  # type: ignore[arg-type]

    (row,) = store.rows()
    assert row["route"] is None


def test_sanitize_route_is_pure_and_type_tolerant() -> None:
    """A non-string is never coerced into a route label."""
    assert sanitize_route(None) is None
    assert sanitize_route(True) is None
    assert sanitize_route(b"chat") is None
    assert sanitize_route("chat") == "chat"


# --- path is a bare relayed path, never the query string, headers or body -----


def test_a_passthrough_row_stores_the_path_it_relayed(store: Store) -> None:
    log(store, route="passthrough", path="/v1/embeddings")

    assert store.rows()[-1]["path"] == "/v1/embeddings"


def test_a_metered_row_stores_no_path(store: Store) -> None:
    log(store, route="chat")

    assert store.rows()[-1]["path"] is None


@pytest.mark.parametrize(
    "value",
    [
        "/v1/models?api_key=sk-or-v1-0123456789abcdef",
        "/v1/models#fragment",
        "/v1/models ",
        "authorization: Bearer sk-or-v1-0123456789abcdef",
        '{"prompt":"SECRET-PROMPT"}',
        "v1/models",
        "",
        "/v1/" + "a" * PATH_MAX_CHARS,
        None,
        123,
        ["/v1/models"],
    ],
    ids=[
        "query-string",
        "fragment",
        "trailing-space",
        "header",
        "body",
        "not-absolute",
        "empty",
        "too-long",
        "none-value",
        "not-a-string",
        "not-a-scalar",
    ],
)
def test_a_path_that_is_not_a_bare_path_is_stored_as_null(
    store: Store, value: object
) -> None:
    log(store, route="passthrough", path=value)

    (row,) = store.rows()
    assert row["path"] is None


def test_sanitize_path_is_pure_and_type_tolerant() -> None:
    assert sanitize_path(None) is None
    assert sanitize_path(True) is None
    assert sanitize_path(b"/v1/models") is None
    assert sanitize_path("/v1/models?stream=true") is None
    assert sanitize_path("/v1/models") == "/v1/models"
    assert sanitize_path("/v1/threads/abc%20def") == "/v1/threads/abc%20def"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_a_new_database_and_any_sidecars_are_private_to_the_user(tmp_path: Path) -> None:
    """The log is per-session metering: the file, WAL, SHM and journal are 0600.

    The chmod happens at open so an existing world-readable database is quietly
    repaired; sqlite may not have written sidecars yet, so they are checked as
    "not looser than 0600" when they exist rather than required to exist.
    """
    import os

    db_path = tmp_path / "requests.sqlite"
    for sidecar in (Path(f"{db_path}-wal"), Path(f"{db_path}-shm"), Path(f"{db_path}-journal")):
        sidecar.write_bytes(b"")
        sidecar.chmod(0o644)

    db_path.write_bytes(b"")
    db_path.chmod(0o644)
    opened = Store(db_path)
    opened.close()

    for path in (db_path, *[Path(f"{db_path}{suffix}") for suffix in ("-wal", "-shm", "-journal")]):
        if path.exists():
            assert os.stat(path).st_mode & 0o777 == 0o600, f"{path.name} must be 0600"


def test_store_persists_salt_and_migrates_legacy_session_values(tmp_path: Path) -> None:
    path = tmp_path / "legacy.sqlite"
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE requests (id INTEGER PRIMARY KEY, session_id TEXT NOT NULL, "
            "ts TEXT NOT NULL, model_requested TEXT NOT NULL, model_used TEXT NOT NULL, "
            "input_tokens INTEGER, output_tokens INTEGER, cached_input_tokens INTEGER, "
            "cache_write_tokens INTEGER, cost_usd REAL, price_sheet_date TEXT NOT NULL, "
            "latency_ms INTEGER, status TEXT NOT NULL, decision_action TEXT NOT NULL, "
            "decision_target_model TEXT, decision_reason TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO requests (id, session_id, ts, model_requested, model_used, "
            "price_sheet_date, status, decision_action, decision_reason) VALUES "
            "(1, 'raw-session', 'now', 'model', 'model', 'today', '200', 'STAY', 'ok')"
        )
    first = Store(path)
    salt = first.session_salt
    first.close()
    second = Store(path)
    try:
        assert second.session_salt == salt
        assert second.rows()[0]["session_id"].startswith("auto-")
        assert second.rows()[0]["session_id"] != "raw-session"
    finally:
        second.close()


def test_prune_requires_a_policy(store: Store) -> None:
    with pytest.raises(ValueError, match="keep_days and/or keep_rows"):
        store.prune()


def test_an_unusable_database_path_is_a_clear_store_error(tmp_path: Path) -> None:
    """A path under a regular file must not surface as a sqlite traceback."""
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("x", encoding="utf-8")

    with pytest.raises(StoreError, match="request log directory"):
        Store(blocker / "requests.db")


def test_a_file_that_is_not_a_database_is_a_clear_store_error(tmp_path: Path) -> None:
    """A corrupt log is reported as the log's problem, not an internal error."""
    corrupt = tmp_path / "requests.db"
    corrupt.write_bytes(b"this is not sqlite")

    with pytest.raises(StoreError, match="initialise the request log"):
        Store(corrupt)


def test_prune_deletes_rows_older_than_keep_days(store: Store) -> None:
    log(store, ts=days_ago(400))
    log(store, ts=days_ago(1))

    result = store.prune(keep_days=30)

    assert result == {"deleted": 1, "remaining": 1}
    assert len(store.rows()) == 1


def test_prune_dry_run_counts_without_deleting(store: Store) -> None:
    log(store, ts=days_ago(400))
    log(store, ts=days_ago(1))

    result = store.prune(keep_days=30, dry_run=True)

    assert result == {"deleted": 1, "remaining": 1}
    assert len(store.rows()) == 2


def test_prune_keeps_only_the_newest_rows(store: Store) -> None:
    for index in range(5):
        log(store, ts=f"2026-10-04T12:00:0{index}Z")

    result = store.prune(keep_rows=2)

    assert result == {"deleted": 3, "remaining": 2}
    assert len(store.rows()) == 2


def test_prune_deletes_more_rows_than_one_statement_can_bind(store: Store) -> None:
    """A large log must not make prune fail on SQLite's variable limit.

    The limit is lowered here so the regression is visible on every build, not
    only the ones with the historical 999-variable cap.
    """
    for index in range(1200):
        log(store, ts=f"2026-10-04T12:00:00.{index:04d}Z")
    store._conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 400)

    result = store.prune(keep_rows=1)

    assert result == {"deleted": 1199, "remaining": 1}
    assert len(store.rows()) == 1


def _identity(row: sqlite3.Row) -> tuple[int, str, str, int | None]:
    """The fields a prune must never silently change on a surviving row."""
    return (int(row["id"]), str(row["ts"]), str(row["generation_id"]), row["input_tokens"])


@pytest.mark.parametrize(
    "kwargs",
    [
        pytest.param({"keep_days": -1}, id="keep_days=-1"),
        pytest.param({"keep_days": 0}, id="keep_days=0"),
        pytest.param({"keep_rows": -1}, id="keep_rows=-1"),
        pytest.param({"keep_rows": 0}, id="keep_rows=0"),
    ],
)
def test_prune_rejects_non_positive_retention(store: Store, kwargs: dict[str, int]) -> None:
    """A bad retention count must not reach a DELETE, even via the Store API."""
    log(store, ts=days_ago(400), generation_id="gen-old")
    log(store, ts=days_ago(1), generation_id="gen-new")
    before = [_identity(row) for row in store.rows()]

    with pytest.raises(ValueError, match="must be a positive integer"):
        store.prune(**kwargs)

    assert [_identity(row) for row in store.rows()] == before


@pytest.mark.parametrize(
    ("name", "value"),
    [
        pytest.param("keep_days", True, id="keep_days=True"),
        pytest.param("keep_rows", False, id="keep_rows=False"),
        pytest.param("keep_days", 1.0, id="keep_days=1.0"),
        pytest.param("keep_rows", "1", id="keep_rows='1'"),
        pytest.param("keep_days", object(), id="keep_days=object()"),
    ],
)
def test_prune_rejects_invalid_retention_types(store: Store, name: str, value: object) -> None:
    """Booleans are ints in Python but are not retention counts."""
    log(store)
    before = [_identity(row) for row in store.rows()]

    with pytest.raises(ValueError, match="must be a positive integer"):
        store.prune(**{name: value})

    assert [_identity(row) for row in store.rows()] == before


@pytest.mark.parametrize(
    "kwargs",
    [{"keep_days": -1}, {"keep_rows": 0}],
    ids=["dry-run-keep_days=-1", "dry-run-keep_rows=0"],
)
def test_prune_dry_run_still_rejects_invalid_retention(
    store: Store, kwargs: dict[str, int]
) -> None:
    log(store, ts=days_ago(400), generation_id="gen-old")
    log(store, ts=days_ago(1), generation_id="gen-new")
    before = [_identity(row) for row in store.rows()]

    with pytest.raises(ValueError, match="must be a positive integer"):
        store.prune(dry_run=True, **kwargs)

    assert [_identity(row) for row in store.rows()] == before


@pytest.mark.parametrize(
    ("kwargs", "offender"),
    [
        pytest.param({"keep_days": 30, "keep_rows": 0}, "keep_rows", id="valid-days-bad-rows"),
        pytest.param({"keep_days": -1, "keep_rows": 2}, "keep_days", id="bad-days-valid-rows"),
    ],
)
def test_combined_prune_policy_rejects_the_invalid_half(
    store: Store, kwargs: dict[str, int], offender: str
) -> None:
    """One valid policy does not excuse an invalid one in the same call."""
    log(store, ts=days_ago(400), generation_id="gen-old")
    log(store, ts=days_ago(1), generation_id="gen-new")
    before = [_identity(row) for row in store.rows()]

    with pytest.raises(ValueError, match=rf"{offender} must be a positive integer"):
        store.prune(**kwargs)

    assert [_identity(row) for row in store.rows()] == before


def test_combined_positive_prune_policies_still_union(store: Store) -> None:
    """Both supplied policies still apply together, not one instead of the other."""
    old_id = log(store, ts=days_ago(400), generation_id="gen-old")
    mid_id = log(store, ts=days_ago(10), generation_id="gen-mid")
    new_id = log(store, ts=days_ago(1), generation_id="gen-new")

    result = store.prune(keep_days=30, keep_rows=1)

    assert result == {"deleted": 2, "remaining": 1}
    [(row_id, generation_id)] = [(row[0], row[2]) for row in map(_identity, store.rows())]
    assert (row_id, generation_id) == (new_id, "gen-new")
    assert old_id != row_id
    assert mid_id != row_id


def test_prune_positive_keep_rows_keeps_the_newest_identities(store: Store) -> None:
    old_id = log(store, ts=days_ago(400), generation_id="gen-old")
    mid_id = log(store, ts=days_ago(10), generation_id="gen-mid")
    new_id = log(store, ts=days_ago(1), generation_id="gen-new")

    result = store.prune(keep_rows=2)

    assert result == {"deleted": 1, "remaining": 2}
    remaining = [_identity(row) for row in store.rows()]
    assert [(row[0], row[2]) for row in remaining] == [
        (mid_id, "gen-mid"),
        (new_id, "gen-new"),
    ]
    assert old_id not in [row[0] for row in remaining]


def test_prune_positive_keep_days_keeps_the_recent_identities(store: Store) -> None:
    old_id = log(store, ts=days_ago(400), generation_id="gen-old")
    recent_id = log(store, ts=days_ago(1), generation_id="gen-new")

    result = store.prune(keep_days=30)

    assert result == {"deleted": 1, "remaining": 1}
    [(row_id, row)] = [(int(row["id"]), row) for row in store.rows()]
    assert row_id == recent_id
    assert row_id != old_id
    assert row["generation_id"] == "gen-new"
    assert row["input_tokens"] == KNOWN_USAGE.input_tokens


def test_prune_valid_dry_run_preserves_every_row(store: Store) -> None:
    log(store, ts=days_ago(400), generation_id="gen-old")
    log(store, ts=days_ago(1), generation_id="gen-new")
    log(store, ts=days_ago(2), generation_id="gen-middle")
    before = [_identity(row) for row in store.rows()]

    result = store.prune(keep_days=30, dry_run=True)

    assert result == {"deleted": 1, "remaining": 2}
    assert [_identity(row) for row in store.rows()] == before
