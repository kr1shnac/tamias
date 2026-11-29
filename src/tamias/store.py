"""SQLite log of one row per proxied request.

Only metadata is stored: token counts, cost, latency, status and the routing
decision.  No prompt or response text is ever accepted by this module.  Two
columns are written from outside, and both are held to a shape rather than to
trust: ``price_sheet`` comes from configuration alone -- the path of the price
sheet the row was priced with, never from a request or a response -- and
``generation_id`` is the provider's own response id, which
:func:`sanitize_generation_id` reduces to a bare identifier or NULL.

UNKNOWN token counts, costs and latencies are stored as SQL NULL.  They are
never coerced to 0, so "the upstream did not say" stays distinguishable from
"the upstream said zero" after the fact.

Money has one named semantic per column.  ``computed_list_cost_usd`` holds the
list-price arithmetic from the price sheet (or NULL/UNKNOWN); ``cost_source``
labels it ``computed`` or ``unknown``.  ``provider_cost_usd`` holds what the
provider reported it billed, an independent measurement.  The generic
``cost_usd`` column predates the split and is written only by older versions:
new rows leave it NULL, and anything that reads it handles it as legacy data
whose source cannot be proven.

A failed upstream call is its own row, never a silent gap: ``failure_stage``
and ``failure_type`` hold the coded (never raw) reason the request made it no
further than ``status`` 502.
"""

import hashlib
import os
import re
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

from tamias.types import CostBreakdown, Decision, Usage

__all__ = [
    "Store",
    "StoreError",
    "COLUMNS",
    "sanitize_generation_id",
    "sanitize_project",
    "sanitize_effort",
    "sanitize_route",
    "sanitize_path",
    "GENERATION_ID_MAX_CHARS",
    "EFFORT_MAX_CHARS",
    "EFFORT_VALUES",
    "ROUTE_VALUES",
]

TABLE = "requests"
META_TABLE = "tamias_meta"

#: How many ids one prune ``DELETE`` binds.  SQLite caps bound variables per
#: statement, and the cap differs by build; a batch this size stays far below
#: every supported one while keeping the statement count small.
_PRUNE_CHUNK = 400

# The provider's response id is the only value in this log that arrives inside a
# response body, so it is admitted on shape rather than on trust.  A real id is a
# short opaque token: letters, digits and the separators OpenRouter's own examples
# use, which is why `-` and `_` are kept and why prose with spaces in it is not.
# This is a shape guarantee, not a secrecy guarantee: it bounds what a column can
# hold, it does not prove the value is meaningless.
GENERATION_ID_MAX_CHARS = 128
_GENERATION_ID = re.compile(r"[A-Za-z0-9_.:-]+")
PROJECT_MAX_CHARS = 64
_PROJECT = re.compile(r"[A-Za-z0-9_.-]+")
# Effort reaches the log from the *client's* request body (reasoning.effort or
# reasoning_effort), so unlike decision_target_effort it is caller-supplied.
# It is therefore admitted by vocabulary rather than by shape: effort is a
# closed set of short literals by specification, so only those literals can
# ever reach the row. A prompt, a key, or any other string is stored as NULL.
# Shape alone would not do this -- `sk-or-v1-abc123` has no spaces and would
# pass a character class -- whereas a fixed set of six values cannot hold
# arbitrary text by construction.
EFFORT_VALUES = frozenset({"low", "medium", "high", "minimal", "none", "auto"})
EFFORT_MAX_CHARS = max(len(value) for value in EFFORT_VALUES)

# The route a row arrived on.  A closed vocabulary like EFFORT_VALUES, so a
# value tamias did not itself choose is stored as NULL rather than as text.
# "passthrough" is the count-only catch-all: it records that a request reached
# the upstream off the metered routes, without pricing it (F-12).
ROUTE_VALUES = frozenset({"chat", "messages", "responses", "passthrough"})

# A passthrough row records the *path* it relayed, so an off-route request can
# be told apart from another without storing its query string, headers or body.
# Like the other caller-influenced columns it is admitted by shape: an absolute
# path made of the characters RFC 3986 allows, never a query string, header or
# body text.  Anything else is stored as NULL.
PATH_MAX_CHARS = 512
_PATH = re.compile(r"/[A-Za-z0-9._~!$&'()*+,;=:@%/-]*")

FAILURE_STAGES = frozenset({"setup", "stream"})
FAILURE_TYPES = frozenset(
    {
        "connect_timeout",
        "read_timeout",
        "connect_error",
        "read_error",
        "protocol_error",
        "timeout",
        "transport",
        "client_disconnect",
    }
)


def sanitize_effort(value: object) -> str | None:
    """Return `value` when it names a known effort level, else None (SQL NULL)."""
    if not isinstance(value, str):
        return None
    return value if value in EFFORT_VALUES else None


def sanitize_route(value: object) -> str | None:
    """Return `value` when it names a known route, else None (SQL NULL)."""
    if not isinstance(value, str):
        return None
    return value if value in ROUTE_VALUES else None


def sanitize_path(value: object) -> str | None:
    """Return `value` when it is a bare absolute path, else None (SQL NULL).

    A query string, a fragment, whitespace (so no header or body text), or a
    path longer than :data:`PATH_MAX_CHARS` is not a path this column accepts.
    """
    if not isinstance(value, str) or len(value) > PATH_MAX_CHARS:
        return None
    return value if _PATH.fullmatch(value) else None


def sanitize_failure(value: object, allowed: frozenset[str]) -> str | None:
    """Return a known ledger code, never arbitrary exception text."""
    if not isinstance(value, str):
        return None
    return value if value in allowed else None


def sanitize_project(value: object) -> str | None:
    """A project is a bounded identifier, never arbitrary request text."""
    if not isinstance(value, str) or not value or len(value) > PROJECT_MAX_CHARS:
        return None
    return value if _PROJECT.fullmatch(value) else None


def sanitize_generation_id(value: object) -> str | None:
    """Return `value` when it is a bare provider id, else None (SQL NULL).

    Anything else -- a number, a dict, an empty string, an id with a space in it,
    or one longer than :data:`GENERATION_ID_MAX_CHARS` -- is stored as NULL, so
    "the provider said no usable id" stays distinguishable from a real one.
    """
    if not isinstance(value, str):
        return None
    if not _GENERATION_ID.fullmatch(value) or len(value) > GENERATION_ID_MAX_CHARS:
        return None
    return value


# A new column is appended at the end, never inserted in the middle: an existing
# log gets it from ALTER TABLE, which can only add at the end, so a fresh
# CREATE TABLE has to declare the same order or `SELECT *` would return the same
# log's columns in two different sequences depending on how old the file is.
COLUMNS = (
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

_CREATE_TABLE = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    session_id TEXT NOT NULL,
    model_requested TEXT NOT NULL,
    model_used TEXT NOT NULL,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cached_input_tokens INTEGER,
    cache_write_tokens INTEGER,
    cost_usd REAL,
    price_sheet_date TEXT NOT NULL,
    latency_ms INTEGER,
    status TEXT NOT NULL,
    decision_action TEXT NOT NULL,
    decision_target_model TEXT,
    decision_reason TEXT NOT NULL,
    price_sheet TEXT,
    price_simulated INTEGER,
    provider_cost_usd REAL,
    generation_id TEXT,
    project TEXT,
    effort_requested TEXT,
    effort_used TEXT,
    decision_target_effort TEXT,
    computed_list_cost_usd REAL,
    cost_source TEXT,
    failure_stage TEXT,
    failure_type TEXT,
    router_mode TEXT,
    route TEXT,
    path TEXT
);
CREATE INDEX IF NOT EXISTS idx_requests_session ON {TABLE}(session_id);
CREATE TABLE IF NOT EXISTS {META_TABLE} (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

_INSERT = f"INSERT INTO {TABLE} ({', '.join(COLUMNS)}) VALUES ({', '.join('?' * len(COLUMNS))})"

_SELECT = f"SELECT * FROM {TABLE} ORDER BY id"


def apply_ledger_pragmas(conn: sqlite3.Connection) -> None:
    """Put one tamias database into the mode its access pattern needs.

    Three settings, each for a reason that shows up on a real machine:

    * ``journal_mode=WAL`` -- the metering write happens on the event loop's
      worker threads while the TUI pop-up reads the same file.  With the
      default rollback journal a writer blocks every reader for the length of
      its commit; with WAL a reader proceeds and a writer appends.  On Windows,
      where creating and deleting the rollback journal file per row is the
      expensive part, this is also what removes most of the commit cost.
    * ``synchronous=NORMAL`` -- keeps the commit off the disk's worst-case
      fsync latency.  The trade is explicit and intentional: a hard power loss
      can lose the transactions since the last checkpoint, never a whole
      database, and this log is metering rather than money the provider billed.
    * ``busy_timeout`` -- a second tamias process (or the pop-up) waiting for
      the writer gets a bounded wait instead of ``database is locked``.

    ``:memory:`` accepts WAL as a no-op, so tests can share this path.

    The order matters: ``busy_timeout`` first, because converting a database
    from the default rollback journal to WAL needs exclusive access and would
    otherwise fail outright when another tamias is mid-write.

    Each statement is best effort, for the same reason the permission tightening
    in :meth:`Store._restrict_permissions` is: a filesystem that refuses WAL
    (some network mounts, a read-only or unusual mount) leaves the database in a
    mode that still works, just with the old cost.  Failing to start a local
    proxy over a journal mode would be a worse answer than the one it replaced.
    """
    for pragma in ("PRAGMA busy_timeout=5000", "PRAGMA journal_mode=WAL",
                   "PRAGMA synchronous=NORMAL"):
        try:
            conn.execute(pragma)
        except sqlite3.Error:
            return


class StoreError(ValueError):
    """The request log could not be opened, created or initialised.

    A ``ValueError`` on purpose: every CLI entry point already treats a bad
    input as a clean exit 1/2, so an unusable database path reports one line
    instead of a traceback from deep inside :mod:`sqlite3`.
    """


def _positive_retention(value: object, name: str) -> int:
    """Return a positive retention count, or reject it before any deletion.

    Zero and negatives are not "keep less": with ``keep_rows`` they retain no
    rows (or, for -1, all of them via SQLite's unlimited LIMIT), and with
    ``keep_days`` they move the cutoff into the future and drop the ledger.
    Booleans are rejected too: ``True`` is an ``int`` in Python but is not a
    retention count a caller meant to type.
    """
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer (got {value!r})")
    return value


class Store:
    """Append-only request log backed by a local SQLite file.

    The schema is created on first use, so pointing a Store at a path in a
    directory that does not exist yet is fine.  The special path ":memory:"
    gives a private in-memory database, which is handy for tests.
    """

    def __init__(self, db_path: str | Path) -> None:
        self._path = Path(db_path)
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise StoreError(
                f"cannot create the request log directory {self._path.parent}: {exc}"
            ) from exc
        target = db_path if str(db_path) == ":memory:" else self._path
        try:
            self._conn = sqlite3.connect(target, check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            apply_ledger_pragmas(self._conn)
        except sqlite3.Error as exc:
            raise StoreError(f"cannot open the request log {self._path}: {exc}") from exc
        self._lock = threading.Lock()
        try:
            with self._lock:
                self._conn.executescript(_CREATE_TABLE)
                self._migrate()
                self._session_salt = self._ensure_session_salt()
                self._migrate_legacy_sessions()
                self._conn.commit()
        except sqlite3.Error as exc:
            self._conn.close()
            raise StoreError(
                f"cannot initialise the request log {self._path}: {exc}"
            ) from exc
        if target != ":memory:":
            # The log holds per-session metering; keep it private to this user.
            # SQLite creates -wal/-shm/-journal sidecars with the same mode as
            # the main database, so a 0600 main file governs new sidecars too;
            # chmod any sidecars a prior run left behind as well.
            self._restrict_permissions()

    def _restrict_permissions(self) -> None:
        sidecars = [Path(f"{self._path}{suffix}") for suffix in ("-wal", "-shm", "-journal")]
        for path in [self._path, *sidecars]:
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass

    def _migrate(self) -> None:
        """Add nullable audit fields to logs created by older tamias versions."""
        present = {str(row[1]) for row in self._conn.execute(f"PRAGMA table_info({TABLE})")}
        for name, definition in (
            ("price_sheet", "TEXT"),
            ("price_simulated", "INTEGER"),
            ("provider_cost_usd", "REAL"),
            ("generation_id", "TEXT"),
            ("project", "TEXT"),
            ("effort_requested", "TEXT"),
            ("effort_used", "TEXT"),
            ("decision_target_effort", "TEXT"),
            ("computed_list_cost_usd", "REAL"),
            ("cost_source", "TEXT"),
            ("failure_stage", "TEXT"),
            ("failure_type", "TEXT"),
            ("router_mode", "TEXT"),
            ("route", "TEXT"),
            ("path", "TEXT"),
        ):
            if name not in present:
                self._conn.execute(f"ALTER TABLE {TABLE} ADD COLUMN {name} {definition}")

    def _ensure_session_salt(self) -> bytes:
        row = self._conn.execute(
            f"SELECT value FROM {META_TABLE} WHERE key = 'session_salt'"
        ).fetchone()
        if row is not None:
            try:
                value = bytes.fromhex(str(row[0]))
            except ValueError:
                value = b""
            if len(value) == 16:
                return value
        value = os.urandom(16)
        self._conn.execute(
            f"INSERT OR REPLACE INTO {META_TABLE} (key, value) VALUES ('session_salt', ?)",
            (value.hex(),),
        )
        return value

    def _migrate_legacy_sessions(self) -> None:
        rows = self._conn.execute(f"SELECT id, session_id FROM {TABLE}").fetchall()
        for row_id, value in rows:
            if isinstance(value, str) and re.fullmatch(r"auto-[0-9a-f]{12}", value):
                continue
            digest = hashlib.sha256(self._session_salt + str(value).encode()).hexdigest()[:12]
            self._conn.execute(
                f"UPDATE {TABLE} SET session_id = ? WHERE id = ?",
                (f"auto-{digest}", row_id),
            )

    @property
    def session_salt(self) -> bytes:
        """Stable per-database salt used to derive request session ids."""
        return self._session_salt

    def log_request(
        self,
        ts: str,
        session_id: str,
        model_requested: str,
        model_used: str,
        usage: Usage,
        cost: CostBreakdown,
        latency_ms: int | None,
        status: str,
        decision: Decision,
        *,
        price_sheet: str | None = None,
        price_simulated: bool | None = None,
        generation_id: object = None,
        project: object = None,
        effort_requested: str | None = None,
        effort_used: str | None = None,
        decision_target_effort: str | None = None,
        failure_stage: str | None = None,
        failure_type: str | None = None,
        router_mode: str | None = None,
        route: str | None = None,
        path: object = None,
    ) -> int:
        """Append one request and return its row id.

        Every None field is written as NULL.  `decision` is always persisted,
        including a shadow-mode decision that was not acted on; the
        target_model of a STAY decision is NULL rather than the current model.
        `generation_id` is whatever the response carried: it is passed through
        :func:`sanitize_generation_id`, so only a bare id reaches the row.

        The computed list-price value is written to ``computed_list_cost_usd``
        with its ``cost_source`` label; the provider-billed amount travels
        separately in ``usage.provider_cost_usd``.  The legacy ``cost_usd``
        column is left NULL so it can never be mistaken for either number.

        The optional ``failure_stage``/``failure_type`` pair marks a request
        that never produced an upstream response: ``setup`` or ``stream`` for
        the stage, one of the coded types from :mod:`tamias.upstream` for the
        kind.  Only coded values may be written here; a row with either set
        records the proxy's own 502, never upstream text or credentials.

        ``path`` is the relayed path of a passthrough row, passed through
        :func:`sanitize_path` so only a bare absolute path reaches the log: the
        query string, headers and body are never stored.  Metered rows leave it
        NULL.
        """
        row = (
            ts,
            session_id,
            model_requested,
            model_used,
            usage.input_tokens,
            usage.output_tokens,
            usage.cached_input_tokens,
            usage.cache_write_tokens,
            None,
            cost.price_sheet_date,
            latency_ms,
            status,
            decision.action,
            decision.target_model,
            decision.reason,
            price_sheet,
            price_simulated,
            usage.provider_cost_usd,
            sanitize_generation_id(generation_id),
            sanitize_project(project),
            sanitize_effort(effort_requested),
            sanitize_effort(effort_used),
            sanitize_effort(decision_target_effort),
            cost.usd,
            cost.source,
            sanitize_failure(failure_stage, FAILURE_STAGES),
            sanitize_failure(failure_type, FAILURE_TYPES),
            router_mode,
            sanitize_route(route),
            sanitize_path(path),
        )
        with self._lock:
            cursor = self._conn.execute(_INSERT, row)
            self._conn.commit()
            return int(cursor.lastrowid or 0)

    def rows(self) -> list[sqlite3.Row]:
        """Every logged request, oldest first."""
        with self._lock:
            return list(self._conn.execute(_SELECT))

    def prune(
        self,
        *,
        keep_days: int | None = None,
        keep_rows: int | None = None,
        dry_run: bool = False,
    ) -> dict[str, int]:
        """Delete old rows and return ``{"deleted": n, "remaining": m}``.

        ``keep_days`` drops rows whose parseable timestamp is older than that
        many days; an unparseable timestamp is never assumed old.  ``keep_rows``
        drops every row but the newest N by id.  At least one policy is
        required, and every supplied policy must be a positive integer.  With
        ``dry_run`` nothing is deleted, but the same counts are computed and
        returned, for ``tamias prune --dry-run``.
        """
        if keep_days is None and keep_rows is None:
            raise ValueError("prune requires keep_days and/or keep_rows")
        if keep_days is not None:
            keep_days = _positive_retention(keep_days, "keep_days")
        if keep_rows is not None:
            keep_rows = _positive_retention(keep_rows, "keep_rows")
        with self._lock:
            total = int(self._conn.execute(f"SELECT COUNT(*) FROM {TABLE}").fetchone()[0])
            doomed: set[int] = set()
            if keep_days is not None:
                cutoff = datetime.now(UTC) - timedelta(days=keep_days)
                for row in self._conn.execute(f"SELECT id, ts FROM {TABLE}"):
                    value = row["ts"]
                    if not isinstance(value, str):
                        continue
                    try:
                        parsed = datetime.fromisoformat(value)
                    except ValueError:
                        continue
                    if parsed.tzinfo is None:
                        parsed = parsed.replace(tzinfo=UTC)
                    if parsed < cutoff:
                        doomed.add(int(row["id"]))
            if keep_rows is not None:
                newest = [
                    r["id"]
                    for r in self._conn.execute(
                        f"SELECT id FROM {TABLE} ORDER BY id DESC LIMIT ?", (keep_rows,)
                    )
                ]
                kept: set[int] = set(int(x) for x in newest)
                doomed.update(
                    int(r["id"])
                    for r in self._conn.execute(f"SELECT id FROM {TABLE}")
                    if int(r["id"]) not in kept
                )
            deleted = len(doomed)
            if doomed and not dry_run:
                # SQLite has a hard cap on the number of bound variables in one
                # statement (999 on old builds, 32766 in newer ones).  A prune
                # of a large log used to build one ``IN (...)`` with every id,
                # so it failed exactly when it was needed most.  Delete in
                # fixed-size batches instead.
                ids = sorted(doomed)
                for start in range(0, len(ids), _PRUNE_CHUNK):
                    batch = ids[start : start + _PRUNE_CHUNK]
                    placeholders = ",".join("?" * len(batch))
                    self._conn.execute(
                        f"DELETE FROM {TABLE} WHERE id IN ({placeholders})", batch
                    )
                self._conn.commit()
        return {"deleted": deleted, "remaining": total - deleted}

    def close(self) -> None:
        """Close the underlying connection."""
        with self._lock:
            self._conn.close()
