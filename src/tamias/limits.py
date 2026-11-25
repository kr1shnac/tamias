"""Remembered provider limits: which model is cooling down, and until when.

A 429, a 402 ("insufficient credits"), a gated 403 and a 503 all mean the same
operational thing -- *do not send this model there right now*.  Tamias records
that fact the first time a provider says it, and routing skips the model until
the cooldown expires.  Without this memory every request rediscovers the limit,
which is how a routing gateway turns one provider's rate limit into a stream of
failed conversations.

The ledger is a small SQLite table beside the request log, so a restart does not
forget a one-hour lockout.  Strikes escalate: repeated failures on the same model
back off further (60s, 5m, 15m, 1h) instead of retrying a hard limit every
minute.  A ``Retry-After`` header, when the provider sends one, always wins when
it asks for longer than the ladder would.

Nothing here holds a credential, a request body or a provider response body: a
row is ``(provider, model, until, status, reason, strikes)``.

The second table is *quota*: the requests-remaining number a provider publishes
in its own response headers.  It is not a cooldown -- a cooldown says "this
model is refused right now", a quota says "this provider has N left before it
starts refusing".  Tamias records only what a provider actually sent and never
interpolates: no header means no quota line, which is why most providers show
none.
"""

from __future__ import annotations

import math
import re
import sqlite3
import threading
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path

from tamias.store import apply_ledger_pragmas

#: Statuses that mean "this model is unavailable for now".  A 400 or a 422 is a
#: request problem and must not cool the model down.
RETRYABLE_STATUSES = frozenset({402, 403, 429, 500, 502, 503, 504, 529})

#: A 404 from an OpenAI-compatible upstream means the model is not routed there
#: at all: retired, never granted to this account, or served on a different wire.
#: It is not a *rate* limit, so the short ladder is wrong (it would retry a model
#: that will never answer), but ignoring it is worse -- that is how a gateway
#: picks the same dead model on every request.  So it is remembered separately
#: and for much longer, and reported with its own reason.
UNAVAILABLE_STATUSES = frozenset({404})

#: How long a 404 keeps a model out of routing.  Long enough that a retired
#: model is not rediscovered every minute; short enough that a model the
#: provider restores is picked up the same day.
UNAVAILABLE_SECONDS = 12 * 3600

#: How far back a second model's 404 counts as evidence that the whole wire is
#: missing.  One hour is long enough for a probe of two models, short enough
#: that a stale miss does not condemn an endpoint the provider has since added.
WIRE_404_WINDOW_SECONDS = 3600.0

#: A pseudo-status for "the connection never produced a response" -- a refused
#: connection, DNS failure or timeout.  Not an HTTP code, so it is kept outside
#: :data:`RETRYABLE_STATUSES`; without it a provider that accepts a connection and
#: then hangs would cost one request timeout after another.
TRANSPORT_FAILURE = 0

#: Statuses that are about the *provider's* credential, not one model, so the
#: whole provider is skipped until the operator fixes the key.
PROVIDER_STATUSES = frozenset({401})

#: Header names that report a *requests* quota.  Different providers use
#: different conventions, and a few send both styles; tamias reads them all
#: rather than guessing one house style.  Anything absent is simply absent --
#: no default, no "probably 1000 left".
QUOTA_REMAINING_HEADERS = (
    "x-ratelimit-remaining-requests",
    "x-ratelimit-remaining",
    "ratelimit-remaining",
)
QUOTA_RESET_HEADERS = (
    "x-ratelimit-reset-requests",
    "x-ratelimit-reset",
    "ratelimit-reset",
)

#: A quota older than this is not worth showing: a provider that has not
#: answered since the window started has told us nothing new.
QUOTA_TTL_SECONDS = 600.0


class LimitsError(ValueError):
    """The cooldown ledger could not be opened or initialised."""

#: The longest cooldown any one provider hint may impose.  A provider is free to
#: ask for a day off; it is not free to park a model for a century because it
#: sent a malformed or epoch-valued ``Retry-After``.  Without this clamp one
#: header -- ``Wed, 01 Jan 2099`` is a real shape, from a clock skewed backwards
#: or a proxy that echoes an absolute date -- removed a model from routing for
#: 72 years, persistently, with no operator-visible way back.
MAX_COOLDOWN_SECONDS = 86_400


@dataclass(frozen=True)
class Quota:
    """What one provider published about its own request quota."""

    provider: str
    remaining: int | None
    resets_in: float | None
    seen: float


def _first_int(headers: Mapping[str, str], names: Iterable[str]) -> int | None:
    for name in names:
        value = headers.get(name)
        if value is None:
            continue
        text = str(value).strip()
        if not text:
            continue
        try:
            number = float(text)
        except ValueError:
            continue
        # ``inf``, ``nan`` and ``1e999`` are all valid floats and all invalid
        # counts.  ``int()`` raises OverflowError on a non-finite float, which is
        # not a ValueError, so catching only the latter let one malformed quota
        # header turn a *successful* upstream response into a 500.
        if not math.isfinite(number):
            continue
        return int(number)
    return None


def _duration_seconds(text: str) -> float | None:
    """``"1m30s"`` -> 90.  A plain number is not a duration and returns ``None``.

    Several providers send a human duration rather than seconds; parsing it
    keeps their window readable without inventing one for the ones that send a
    number (those take the float path first).
    """
    units = {"h": 3600.0, "m": 60.0, "s": 1.0}
    stripped = text.strip()
    matches = re.findall(r"(\d+(?:\.\d+)?)\s*([hms])", stripped)
    if not matches:
        return None
    # The whole value must be the duration; "1m30s extra" is not one.
    consumed = "".join(f"{value}{unit}" for value, unit in matches)
    if stripped.replace(" ", "") != consumed:
        return None
    return sum(float(value) * units[unit] for value, unit in matches)


def _first_seconds(headers: Mapping[str, str], names: Iterable[str]) -> float | None:
    for name in names:
        value = headers.get(name)
        if value is None:
            continue
        text = str(value).strip()
        if not text:
            continue
        # Most send seconds; some send a duration string like "1m30s"; a few
        # send an HTTP-date, which parse_retry_after already understands.
        try:
            seconds: float | None = float(text)
        except ValueError:
            seconds = _duration_seconds(text)
        if seconds is None:
            seconds = parse_retry_after(text)
        if seconds is None or not math.isfinite(seconds):
            continue
        return max(0.0, seconds)
    return None


def quota_from_headers(provider: str, headers: Mapping[str, str]) -> Quota | None:
    """Read a provider's published quota, or ``None`` when it published none.

    A provider that names no window and no remaining count has said nothing,
    and inventing a remaining number would put a percentage on screen that no
    provider stands behind.
    """
    remaining = _first_int(headers, QUOTA_REMAINING_HEADERS)
    resets = _first_seconds(headers, QUOTA_RESET_HEADERS)
    if remaining is None and resets is None:
        return None
    return Quota(
        provider=provider,
        remaining=remaining,
        resets_in=resets,
        seen=time.time(),
    )


def retryable(status: int) -> bool:
    """Whether ``status`` says a different model could serve the same request.

    This is the question the proxy actually asks before failing over, so both
    a transient limit and a model that is not offered on this provider count.
    """
    return status in RETRYABLE_STATUSES or status in UNAVAILABLE_STATUSES

#: Escalating cooldown ladder, in seconds, indexed by strike count.
BACKOFF_SECONDS = (60, 300, 900, 3600)

_TABLE = "model_limits"
_QUOTA_TABLE = "provider_quota"
_WIRE_TABLE = "unsupported_wires"


@dataclass(frozen=True)
class Limit:
    """One remembered lockout, scoped to one wire."""

    provider: str
    model: str
    wire: str
    until: float
    status: int
    reason: str
    strikes: int

    def remaining(self, now: float | None = None) -> float:
        return max(0.0, self.until - (time.time() if now is None else now))

    def describe(self) -> str:
        return f"{self.provider}/{self.model} until {int(self.remaining())}s ({self.reason})"


def parse_retry_after(value: str | None, now: float | None = None) -> float | None:
    """Seconds to wait from a ``Retry-After`` header, or ``None``.

    RFC 9110 allows both forms: delta-seconds (``120``) and an HTTP-date
    (``Wed, 21 Oct 2015 07:28:00 GMT``).  Providers in the wild send both, and
    more than one sends a date where a number was expected.

    The result is clamped to :data:`MAX_COOLDOWN_SECONDS`.  A date form is
    computed from *this* clock against a clock tamias does not control, so a
    skewed or hostile value is otherwise a permanent lockout rather than a hint.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        seconds = float(text)
        # A negative delta-seconds is nonsense the provider should not have
        # sent, not "retry now".
        if seconds < 0 or seconds != seconds:  # NaN guard
            return None
    except ValueError:
        try:
            when = parsedate_to_datetime(text)
        except (TypeError, ValueError):
            return None
        if when is None:
            return None
        current = time.time() if now is None else now
        # A date in the past means "retry now", so this side clamps at zero.
        seconds = max(0.0, when.timestamp() - current)
    # Both forms are clamped at the top: a date is computed against a clock
    # tamias does not control, and an infinity or an epoch-valued number is a
    # skewed clock, not a request to stop routing for a century.
    if not math.isfinite(seconds):
        seconds = MAX_COOLDOWN_SECONDS
    return min(seconds, MAX_COOLDOWN_SECONDS)


class LimitLedger:
    """Per-model cooldowns, persisted so a restart keeps them."""

    def __init__(self, path: str | Path = ":memory:") -> None:
        self._path = Path(path)
        if str(path) != ":memory:":
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise LimitsError(
                    f"cannot create the limits directory {self._path.parent}: {exc}"
                ) from exc
        target = path if str(path) == ":memory:" else self._path
        try:
            self._conn = sqlite3.connect(target, check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            apply_ledger_pragmas(self._conn)
        except sqlite3.Error as exc:
            raise LimitsError(f"cannot open the limits file {self._path}: {exc}") from exc
        self._lock = threading.Lock()
        try:
            with self._lock:
                self._conn.executescript(
                    f"""
CREATE TABLE IF NOT EXISTS {_TABLE} (
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    wire TEXT NOT NULL DEFAULT 'chat',
    until REAL NOT NULL,
    status INTEGER NOT NULL,
    reason TEXT NOT NULL,
    strikes INTEGER NOT NULL,
    updated REAL NOT NULL,
    PRIMARY KEY (provider, model, wire)
);

CREATE TABLE IF NOT EXISTS {_QUOTA_TABLE} (
    provider TEXT PRIMARY KEY,
    remaining INTEGER,
    resets_at REAL,
    updated REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS {_WIRE_TABLE} (
    provider TEXT NOT NULL,
    wire TEXT NOT NULL,
    until REAL NOT NULL,
    status INTEGER NOT NULL,
    updated REAL NOT NULL,
    PRIMARY KEY (provider, wire)
);
"""
                )
                self._migrate()
                self._conn.commit()
        except sqlite3.Error as exc:
            self._conn.close()
            raise LimitsError(
                f"cannot initialise the limits file {self._path}: {exc}"
            ) from exc
        if str(path) != ":memory:":
            try:
                Path(path).chmod(0o600)
            except OSError:
                pass

    def _migrate(self) -> None:
        """Add the wire to an older cooldown table, keeping old rows on chat.

        SQLite cannot change a primary key in place, so the migration rebuilds
        the table: every existing row was written before wire-scoped cooldowns
        existed, and therefore belongs to ``chat`` by definition.
        """
        present = {str(row[1]) for row in self._conn.execute(f"PRAGMA table_info({_TABLE})")}
        if "wire" in present:
            return
        legacy = f"{_TABLE}_legacy"
        self._conn.execute(f"ALTER TABLE {_TABLE} RENAME TO {legacy}")
        self._conn.execute(
            f"""
CREATE TABLE {_TABLE} (
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    wire TEXT NOT NULL DEFAULT 'chat',
    until REAL NOT NULL,
    status INTEGER NOT NULL,
    reason TEXT NOT NULL,
    strikes INTEGER NOT NULL,
    updated REAL NOT NULL,
    PRIMARY KEY (provider, model, wire)
)
"""
        )
        self._conn.execute(
            f"INSERT INTO {_TABLE} "
            "(provider, model, wire, until, status, reason, strikes, updated) "
            f"SELECT provider, model, 'chat', until, status, reason, strikes, updated "
            f"FROM {legacy}"
        )
        self._conn.execute(f"DROP TABLE {legacy}")

    # -- reads ---------------------------------------------------------------

    def get(
        self,
        provider: str,
        model: str,
        now: float | None = None,
        *,
        wire: str = "chat",
    ) -> Limit | None:
        """The active lockout for one model on one wire, or ``None`` when it may run."""
        current = time.time() if now is None else now
        with self._lock:
            row = self._conn.execute(
                f"SELECT * FROM {_TABLE} WHERE provider = ? AND model = ? AND wire = ?",
                (provider, model, wire),
            ).fetchone()
        if row is None:
            return None
        if float(row["until"]) <= current:
            return None
        return Limit(
            provider=str(row["provider"]),
            model=str(row["model"]),
            wire=str(row["wire"]),
            until=float(row["until"]),
            status=int(row["status"]),
            reason=str(row["reason"]),
            strikes=int(row["strikes"]),
        )

    def is_limited(
        self,
        provider: str,
        model: str,
        now: float | None = None,
        *,
        wire: str = "chat",
    ) -> bool:
        return self.get(provider, model, now, wire=wire) is not None

    def provider_limited(
        self,
        provider: str,
        now: float | None = None,
        *,
        wire: str = "chat",
    ) -> Limit | None:
        """The provider-wide lockout (``model == "*"``) on one wire, if active."""
        return self.get(provider, "*", now, wire=wire)

    def active(
        self, now: float | None = None, *, wire: str | None = None
    ) -> tuple[Limit, ...]:
        """Every lockout still in force, soonest-expiring first."""
        current = time.time() if now is None else now
        if wire is None:
            query = f"SELECT * FROM {_TABLE} WHERE until > ? ORDER BY until"
            params: tuple[object, ...] = (current,)
        else:
            query = (
                f"SELECT * FROM {_TABLE} WHERE until > ? AND wire = ? ORDER BY until"
            )
            params = (current, wire)
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return tuple(
            Limit(
                provider=str(row["provider"]),
                model=str(row["model"]),
                wire=str(row["wire"]),
                until=float(row["until"]),
                status=int(row["status"]),
                reason=str(row["reason"]),
                strikes=int(row["strikes"]),
            )
            for row in rows
        )

    # -- writes --------------------------------------------------------------

    def remember_wire_unsupported(
        self,
        provider: str,
        wire: str,
        *,
        status: int = 404,
        now: float | None = None,
    ) -> None:
        """Remember that ``provider`` does not serve ``wire`` at all.

        A model-level 404 says one id is unavailable; this says the provider
        has no such endpoint, which is a fact about every model there.  It is
        kept for the same long window as a 404 so the gateway does not probe a
        missing endpoint on every request.
        """
        if not provider:
            return
        current = time.time() if now is None else now
        with self._lock:
            self._conn.execute(
                f"INSERT OR REPLACE INTO {_WIRE_TABLE} "
                "(provider, wire, until, status, updated) VALUES (?, ?, ?, ?, ?)",
                (provider, wire, current + UNAVAILABLE_SECONDS, status, current),
            )
            self._conn.commit()

    def wire_unsupported(
        self, provider: str, wire: str, now: float | None = None
    ) -> bool:
        """Whether ``provider`` is known not to serve ``wire`` right now."""
        if not provider:
            return False
        current = time.time() if now is None else now
        with self._lock:
            row = self._conn.execute(
                f"SELECT until FROM {_WIRE_TABLE} WHERE provider = ? AND wire = ?",
                (provider, wire),
            ).fetchone()
        return row is not None and float(row["until"]) > current

    def recent_404_models(
        self,
        provider: str,
        wire: str,
        *,
        now: float | None = None,
    ) -> tuple[str, ...]:
        """Distinct models that got a 404 on this provider and wire recently.

        The cooldown row itself is the evidence: a model-level 404 is remembered
        for twelve hours, and its ``updated`` timestamp says when the refusal
        was seen.  Two different models inside the window mean the endpoint is
        missing, not that both ids retired together.
        """
        current = time.time() if now is None else now
        with self._lock:
            rows = self._conn.execute(
                f"SELECT DISTINCT model FROM {_TABLE} "
                "WHERE provider = ? AND wire = ? AND status = 404 AND updated >= ? "
                "ORDER BY model",
                (provider, wire, current - WIRE_404_WINDOW_SECONDS),
            ).fetchall()
        return tuple(str(row["model"]) for row in rows)

    def record(
        self,
        provider: str,
        model: str,
        status: int,
        *,
        retry_after: float | None = None,
        now: float | None = None,
        wire: str = "chat",
    ) -> Limit | None:
        """Remember that ``provider`` refused ``model``; return the new lockout.

        Returns ``None`` for a status that says nothing about availability, so a
        caller can pass every non-2xx response without first classifying it.
        """
        if status in PROVIDER_STATUSES:
            target = "*"
            reason = f"credential rejected ({status})"
        elif status == TRANSPORT_FAILURE:
            target = model
            reason = "transport failure"
        elif status in UNAVAILABLE_STATUSES:
            target = model
            reason = f"not offered for this account ({status})"
        elif status in RETRYABLE_STATUSES:
            target = model
            reason = f"upstream {status}"
        else:
            return None

        current = time.time() if now is None else now
        with self._lock:
            row = self._conn.execute(
                f"SELECT strikes FROM {_TABLE} "
                "WHERE provider = ? AND model = ? AND wire = ?",
                (provider, target, wire),
            ).fetchone()
            strikes = int(row["strikes"]) if row is not None else 0
            strikes += 1
            if status in UNAVAILABLE_STATUSES:
                # A model that is not offered does not become available because
                # it was asked again: one long expiry, no escalating ladder.
                seconds = UNAVAILABLE_SECONDS
            else:
                ladder = BACKOFF_SECONDS[min(strikes - 1, len(BACKOFF_SECONDS) - 1)]
                if retry_after is not None and retry_after > 0:
                    # Clamped here as well as in ``parse_retry_after``: a caller
                    # that hands ``record`` a raw number must not be able to
                    # park a model for longer than the ceiling, whatever the
                    # header said.
                    seconds = max(ladder, min(retry_after, MAX_COOLDOWN_SECONDS))
                else:
                    seconds = ladder
            until = current + seconds
            self._conn.execute(
                f"INSERT OR REPLACE INTO {_TABLE} "
                "(provider, model, wire, until, status, reason, strikes, updated) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (provider, target, wire, until, status, reason, strikes, current),
            )
            self._conn.commit()
        return Limit(
            provider=provider,
            model=target,
            wire=wire,
            until=until,
            status=status,
            reason=reason,
            strikes=strikes,
        )

    def clear(
        self,
        provider: str,
        model: str | None = None,
        *,
        wire: str | None = None,
    ) -> int:
        """Forget lockouts -- a model answered, or the operator fixed the key.

        Without ``wire`` every wire is cleared, which is what the operator
        command means; a route that learned one wire answered passes the wire
        so it cannot erase another wire's evidence.
        """
        clauses = ["provider = ?"]
        params: list[object] = [provider]
        if model is not None:
            clauses.append("model = ?")
            params.append(model)
        if wire is not None:
            clauses.append("wire = ?")
            params.append(wire)
        wire_clauses = ["provider = ?"]
        wire_params: list[object] = [provider]
        if wire is not None:
            wire_clauses.append("wire = ?")
            wire_params.append(wire)
        with self._lock:
            cursor = self._conn.execute(
                f"DELETE FROM {_TABLE} WHERE {' AND '.join(clauses)}", tuple(params)
            )
            wires = self._conn.execute(
                f"DELETE FROM {_WIRE_TABLE} WHERE {' AND '.join(wire_clauses)}",
                tuple(wire_params),
            )
            self._conn.commit()
        return cursor.rowcount + wires.rowcount

    def quotas(self, now: float | None = None) -> tuple[Quota, ...]:
        """What each provider last published about its request quota.

        Nothing is invented: a provider that sends no quota headers has no row,
        and a row older than :data:`QUOTA_TTL_SECONDS` is dropped rather than
        shown, because a window that has since reset would make a stale count
        look like the truth.
        """
        current = time.time() if now is None else now
        with self._lock:
            rows = self._conn.execute(
                f"SELECT provider, remaining, resets_at, updated FROM {_QUOTA_TABLE} "
                "WHERE updated > ? ORDER BY provider",
                (current - QUOTA_TTL_SECONDS,),
            ).fetchall()
        return tuple(
            Quota(
                provider=str(row["provider"]),
                remaining=None if row["remaining"] is None else int(row["remaining"]),
                resets_in=(
                    None if row["resets_at"] is None else max(0.0, row["resets_at"] - current)
                ),
                seen=float(row["updated"]),
            )
            for row in rows
        )

    def record_quota(self, quota: Quota | None, now: float | None = None) -> None:
        """Remember what a provider published, or forget it if it said nothing."""
        if quota is None:
            return
        current = time.time() if now is None else now
        resets_at = None if quota.resets_in is None else current + quota.resets_in
        with self._lock:
            self._conn.execute(
                f"INSERT OR REPLACE INTO {_QUOTA_TABLE} "
                "(provider, remaining, resets_at, updated) VALUES (?, ?, ?, ?)",
                (quota.provider, quota.remaining, resets_at, current),
            )
            self._conn.commit()

    def prune(self, now: float | None = None) -> int:
        """Drop expired rows so the table does not grow without bound."""
        current = time.time() if now is None else now
        with self._lock:
            cursor = self._conn.execute(f"DELETE FROM {_TABLE} WHERE until <= ?", (current,))
            stale = self._conn.execute(
                f"DELETE FROM {_QUOTA_TABLE} WHERE updated <= ?",
                (current - QUOTA_TTL_SECONDS,),
            )
            self._conn.commit()
        return cursor.rowcount + stale.rowcount

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def empty_ledger() -> LimitLedger:
    return LimitLedger(":memory:")


def ledger_for(path: str | Path | None) -> LimitLedger:
    """The ledger for a serve run: beside the log, or in memory when there is none."""
    if path is None:
        return empty_ledger()
    return LimitLedger(path)
