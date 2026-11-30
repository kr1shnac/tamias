"""Per-key limits: the company credit ceiling and the rates around it.

:mod:`tamias.keys` answers *who* is calling.  This module answers *how much they
may spend, on what, and how fast*, and it is what makes a company credit real
rather than a convention: the limits live in the gateway, the arithmetic happens
before the caller reaches a provider, and there is no request a caller can send
to lift them.

Four limits are enforced, each optional and independent:

* a **USD budget** per key, optionally measured over a rolling period;
* a **per-model sub-cap**, so one expensive model cannot consume a budget meant
  for all of them;
* **requests per minute** (``rpm``);
* **tokens per minute** (``tpm``).

The money limits use reserve-then-settle:

* **Reserve.**  Before a request is forwarded, the gateway reserves a fixed
  ceiling (``request_ceiling_usd``) against the key and against the named model.
  If settled spend plus outstanding reservations plus this ceiling would exceed
  the key's budget -- or the model's sub-cap -- the request is refused with
  ``402`` and never reaches the provider.
* **Settle.**  When the request is logged -- the one point where its real cost is
  known -- the reservation is released and the *actual* computed cost is
  recorded.  A budget is therefore spent by what was used, not by what was
  guessed.

The rate limits use the same shape for tokens: admission reserves an estimate of
the prompt's size, and settlement replaces it with the token count the upstream
reported.  ``rpm`` counts requests already logged plus requests still in flight,
so a burst cannot slip past it; ``tpm`` counts recorded tokens plus the estimates
held by requests still in flight.

Every settled request becomes one row in ``budget_events`` -- key, model, time,
USD and tokens -- so spend, sub-caps and both windows are aggregates over one
append-only table.  Reservations are rows in ``budget_reservations``; since every
request reserves the same money ceiling, a key's outstanding rows are
interchangeable for the money arithmetic, and one is released per settlement.  A
row a crashed or unfinished request never settles is ignored, and dropped, after
:data:`DEFAULT_RESERVATION_TTL_SECONDS`: it stops counting against the key the
moment it is stale, and the key's next request deletes it, so a leak cannot
lock a key out and cannot grow the table without bound.

Limits are stated here rather than hidden:

* **Money is reserved as a flat ceiling, not a token estimate.**  A request that
  costs more than ``request_ceiling_usd`` can overshoot a money limit once, by
  the difference, at the moment it is exhausted.  The operator sets the ceiling
  to their largest plausible request.  The test is
  ``spent + reserved + ceiling <= limit``, so a limit smaller than one ceiling
  admits nothing -- the honest reading of "you cannot afford a request this
  large" -- rather than admitting everything.
* **Tokens are reserved as an estimate** of ``len(body) / 4``; only prompt bytes
  are counted, so a request asking for a very large completion can overshoot
  ``tpm`` by its output.  When the upstream reports no usage at all, the
  estimate is recorded in place of a zero, so an unmeasured request is never
  free of the counter.
* **The USD limits require a priced model.**  A model the price sheet cannot
  price (:func:`tamias.pricing.can_price`) produces a cost of UNKNOWN, which a
  budget cannot spend against, so a key with a USD limit may not reach it.
* **An unmeasured cost is charged the ceiling.**  When the price sheet cannot
  finish the arithmetic for a request's usage -- a partial usage object, or cache
  rates the sheet does not quote -- the request settles at the ceiling it
  reserved, not at zero, because a budget that reads an unmeasured request as
  free is not a ceiling at all.  This is deliberately conservative: an operator
  whose sheet lacks a rate will see the budget move faster than their true spend
  until they quote it.
* **Only the metered routes are counted.**  A key carrying any limit may not use
  the unlogged passthrough route when its body names a model: the gateway will
  not claim to bound what it does not measure.

:class:`BudgetLedger` also implements an opt-in strict mode (``strict=True``,
selected by ``tamias serve --strict-budget``).  That mode is the BudgetGuard
contract: every admission carries a uniquely identified reservation, settlement
releases exactly that row, unknown costs charge that row's ceiling, no clock
expires an uncertain hold, and a ceiling violation locks the key until an
explicit, attributed operator override.  The gateway computes its per-request
ceiling from declared request bounds and quoted flat rates, and refuses requests
it cannot bound.  See `docs/BUDGET.md` for the full contract.  The default mode
retains the legacy behaviour described above.

Spend and reservations share the key store's SQLite file and connection.  They
are mutable per-key control state, exactly like the keys themselves, and one
connection keeps a single writer.
"""

from __future__ import annotations

import contextvars
import inspect
import json
import logging
import math
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal, InvalidOperation
from threading import Lock
from typing import Any

from tamias.types import CostBreakdown, Usage

logger = logging.getLogger("tamias.budget")

__all__ = [
    "DEFAULT_REQUEST_CEILING_USD",
    "DEFAULT_RESERVATION_TTL_SECONDS",
    "RATE_WINDOW_SECONDS",
    "BudgetError",
    "BudgetLedger",
    "BudgetedLog",
    "CURRENT_KEY_ID",
    "CURRENT_RESERVATION_ID",
    "Limits",
    "PinnedPricing",
    "Reserve",
    "ceil_micros",
    "cap_micros",
    "charged_micros",
    "estimate_tokens",
    "from_micros",
    "parse_usd",
    "retry_permitted",
    "to_micros",
]

MICROS_PER_USD = Decimal(1_000_000)
DEFAULT_REQUEST_CEILING_USD = Decimal("0.25")
DEFAULT_RESERVATION_TTL_SECONDS = 1800
RATE_WINDOW_SECONDS = 60
BYTES_PER_TOKEN = 4
# Strict-budget mode never frees a hold merely because time passed.  A sentinel
# earlier than any real stamp keeps every row in the money aggregate until an
# explicit settlement or an operator's documented resolution.
UNBOUNDED_CUTOFF = "0001-01-01T00:00:00.000+00:00"

EVENTS_TABLE = "budget_events"
RESERVATION_TABLE = "budget_reservations"
# A single-row marker: a database cannot be opened once in strict mode and once
# in legacy mode.  Mixed mode would let a TTL sweep release a hold another
# process still treats as permanent, so the mismatch is refused at open time.
MODE_TABLE = "budget_mode"
# The table's first name, used for one commit before it carried tokens as well
# as money.  A database written then is renamed in place rather than abandoned.
LEGACY_SPEND_TABLE = "budget_spend"

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {EVENTS_TABLE} (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    key_id TEXT NOT NULL,
    model TEXT,
    ts TEXT NOT NULL,
    usd_micros INTEGER NOT NULL DEFAULT 0,
    tokens INTEGER NOT NULL DEFAULT 0,
    reservation_id INTEGER,
    ceiling_micros INTEGER NOT NULL DEFAULT 0,
    reported_model TEXT,
    settlement_source TEXT NOT NULL DEFAULT 'settled',
    pricing_basis TEXT,
    pinned_pricing_json TEXT,
    charged_usd TEXT,
    provider_billed_usd TEXT
);
CREATE INDEX IF NOT EXISTS {EVENTS_TABLE}_by_key ON {EVENTS_TABLE} (key_id, ts);
CREATE TABLE IF NOT EXISTS {RESERVATION_TABLE} (
    reservation_id INTEGER PRIMARY KEY AUTOINCREMENT,
    key_id TEXT NOT NULL,
    model TEXT,
    ceiling_micros INTEGER NOT NULL DEFAULT 0,
    token_estimate INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    pricing_basis TEXT,
    pinned_pricing_json TEXT
);
CREATE INDEX IF NOT EXISTS {RESERVATION_TABLE}_by_key ON {RESERVATION_TABLE} (key_id);
CREATE TABLE IF NOT EXISTS {MODE_TABLE} (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    strict INTEGER NOT NULL
);
"""

# Columns added after the tables first existed.  ``CREATE TABLE IF NOT EXISTS``
# does not touch a table that already exists, so an older database is upgraded
# in place.  ``ceiling_micros`` on an event pins the reservation that was
# released; it is what makes an out-of-contract overshoot visible after restart.
_EVENT_COLUMNS = {
    "model": "TEXT",
    "tokens": "INTEGER NOT NULL DEFAULT 0",
    "reservation_id": "INTEGER",
    "ceiling_micros": "INTEGER NOT NULL DEFAULT 0",
    "reported_model": "TEXT",
    "settlement_source": "TEXT NOT NULL DEFAULT 'settled'",
    # Exact observed USD (Decimal text) for strict settlements.  ``usd_micros``
    # is the charged exposure; this is the list-price measurement itself.
    "observed_usd": "TEXT",
    # The exact pinned charge, the reservation's audit basis, and the provider's
    # own reported amount.  These are three different measurements and are never
    # substituted for one another.
    "charged_usd": "TEXT",
    "pricing_basis": "TEXT",
    "pinned_pricing_json": "TEXT",
    "provider_billed_usd": "TEXT",
}
_RESERVATION_COLUMNS = {
    "model": "TEXT",
    "token_estimate": "INTEGER NOT NULL DEFAULT 0",
    "pricing_basis": "TEXT",
    "pinned_pricing_json": "TEXT",
}

# The key a request is being settled against.  ``proxy.authorize`` sets it from
# the authenticated request; ``BudgetedLog`` reads it when the request is logged.
# A context variable is what lets a streamed request settle: the streaming
# generator runs in the same request task, after the handler has returned, so it
# still sees the value -- ``tests/test_gateway_budget.py`` pins this.
CURRENT_KEY_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "tamias_budget_key_id", default=None
)
# The exact hold an admitted request owns.  It travels with the request task (and
# with ``asyncio.to_thread``'s copied context) so settlement can never fall back
# to "some reservation on this key".
CURRENT_RESERVATION_ID: contextvars.ContextVar[int | None] = contextvars.ContextVar(
    "tamias_budget_reservation_id", default=None
)


@dataclass(slots=True)
class RequestReservation:
    """The exact hold this request task owns, and whether it was forwarded.

    A strict reservation has no TTL and cannot be settled without its id.  The
    ``forwarded`` bit distinguishes a cancellation that happened before any
    bytes reached a provider (release the hold at zero) from one during a stream
    (the upstream may already have been paid, so settlement charges the ceiling
    through the normal request log).
    """

    key_id: str
    reservation_id: int | None
    forwarded: bool = False


CURRENT_REQUEST_RESERVATION: contextvars.ContextVar[RequestReservation | None] = (
    contextvars.ContextVar("tamias_request_reservation", default=None)
)


def clear_request_reservation() -> None:
    """Forget every budget identity held by this task."""
    CURRENT_KEY_ID.set(None)
    CURRENT_RESERVATION_ID.set(None)
    CURRENT_REQUEST_RESERVATION.set(None)


def own_request_reservation(key_id: str, reservation_id: int | None) -> RequestReservation:
    """Record the exact hold just admitted for this request task."""
    ownership = RequestReservation(key_id=key_id, reservation_id=reservation_id)
    CURRENT_REQUEST_RESERVATION.set(ownership)
    CURRENT_KEY_ID.set(key_id)
    CURRENT_RESERVATION_ID.set(reservation_id)
    return ownership


def mark_request_forwarded() -> None:
    """Record that bytes were sent, so cancellation may no longer release at zero."""
    ownership = CURRENT_REQUEST_RESERVATION.get()
    if ownership is not None:
        ownership.forwarded = True


def release_unforwarded_reservation(ledger: BudgetLedger) -> bool:
    """Release this task's hold when the caller left before the upstream saw it.

    This is deliberately synchronous.  A cancellation handler runs while the
    task is unwinding; an ``await`` there could itself be cancelled and strand a
    strict hold forever.  The administrative settlement is one short SQLite
    transaction, so doing it inline is safer and loses no money: only a hold
    that never bought an upstream call is released at zero.
    """
    ownership = CURRENT_REQUEST_RESERVATION.get()
    if (
        ownership is None
        or ownership.forwarded
        or ownership.reservation_id is None
    ):
        return False
    try:
        return ledger.resolve_uncertain(
            ownership.key_id,
            ownership.reservation_id,
            usd=Decimal("0"),
            reason="client cancelled before upstream send",
        )
    except Exception:
        logger.exception(
            "could not release unforwarded hold key=%s reservation=%s",
            ownership.key_id,
            ownership.reservation_id,
        )
        return False
    finally:
        clear_request_reservation()


class BudgetError(ValueError):
    """A limit could not be parsed."""


@dataclass(frozen=True, slots=True)
class Limits:
    """The limits a key carries.  Every field is optional and independent."""

    budget_usd: Decimal | None = None
    period_days: int | None = None
    rpm: int | None = None
    tpm: int | None = None
    model_caps: tuple[tuple[str, Decimal], ...] = ()

    @property
    def enforced(self) -> bool:
        """True when any limit applies, so the gateway must meter the key."""
        return (
            self.budget_usd is not None
            or self.rpm is not None
            or self.tpm is not None
            or bool(self.model_caps)
        )

    @property
    def priced(self) -> bool:
        """True when enforcing the limits needs a price for the model."""
        return self.budget_usd is not None or bool(self.model_caps)

    def model_cap(self, model: str | None) -> Decimal | None:
        if model is None:
            return None
        for name, cap in self.model_caps:
            if name == model:
                return cap
        return None


@dataclass(frozen=True, slots=True)
class Reserve:
    """The outcome of asking to reserve one request against a key's limits.

    ``reason`` is ``"ok"`` or the first limit that refused the request, and the
    numbers beside it are what that limit compared, so a caller can state the
    refusal as arithmetic rather than as a bare "denied".
    """

    allowed: bool
    reason: str = "ok"
    model: str | None = None
    reservation_id: int | None = None
    spent_usd: Decimal = Decimal("0")
    reserved_usd: Decimal = Decimal("0")
    cap_usd: Decimal | None = None
    used: int = 0
    limit: int | None = None

    @property
    def remaining_usd(self) -> Decimal | None:
        if self.cap_usd is None:
            return None
        return self.cap_usd - self.spent_usd - self.reserved_usd


@dataclass(frozen=True, slots=True)
class PinnedPricing:
    """The pricing contract fixed on the reservation at admission.

    Strict settlement may spend against this contract and the usage the upstream
    reported.  It may never switch to a price found under a different, unverified
    model id: a cheaper reported model would erase the hold, and a more expensive
    one would invent a charge the reservation never authorised.
    """

    model: str | None
    priced_as: str | None
    max_input_rate: Decimal
    output_rate: Decimal
    input_upper_tokens: int
    output_upper_tokens: int
    fixed_fee_usd: Decimal
    aliases: tuple[str, ...] = ()
    basis: str | None = None

    def to_json(self) -> str:
        """Persist the contract beside the reservation so settlement can audit it."""
        return json.dumps(
            {
                "model": self.model,
                "priced_as": self.priced_as,
                "max_input_rate": str(self.max_input_rate),
                "output_rate": str(self.output_rate),
                "input_upper_tokens": self.input_upper_tokens,
                "output_upper_tokens": self.output_upper_tokens,
                "fixed_fee_usd": str(self.fixed_fee_usd),
                "aliases": list(self.aliases),
                "basis": self.basis,
            },
            sort_keys=True,
        )

    @classmethod
    def from_json(cls, raw: str | None) -> PinnedPricing | None:
        """Read a pinned contract, returning None for old/unknown reservations."""
        if not raw:
            return None
        try:
            data = json.loads(raw)
            if not isinstance(data, dict):
                return None
            return cls(
                model=data.get("model") if isinstance(data.get("model"), str) else None,
                priced_as=(
                    data.get("priced_as") if isinstance(data.get("priced_as"), str) else None
                ),
                max_input_rate=Decimal(str(data["max_input_rate"])),
                output_rate=Decimal(str(data["output_rate"])),
                input_upper_tokens=int(data["input_upper_tokens"]),
                output_upper_tokens=int(data["output_upper_tokens"]),
                fixed_fee_usd=Decimal(str(data["fixed_fee_usd"])),
                aliases=tuple(
                    alias for alias in data.get("aliases", ()) if isinstance(alias, str)
                ),
                basis=data.get("basis") if isinstance(data.get("basis"), str) else None,
            )
        except (KeyError, TypeError, ValueError, InvalidOperation, json.JSONDecodeError):
            return None

    def equivalent_model(self, reported: str | None) -> bool:
        """Whether the upstream's id is provably the same model we reserved.

        Equality with the final outbound id, with the sheet id that supplied the
        rates, or with a capability-registry alias is equivalence.  Anything else
        -- including a missing id -- is deliberately not authorised to release
        the reservation at a different price.
        """
        if not isinstance(reported, str) or not reported:
            return False
        return reported in (self.model, self.priced_as) or reported in self.aliases


def now_stamp(when: datetime | None = None) -> str:
    """An ISO-8601 UTC stamp that sorts as text, matching the rest of the store."""
    moment = datetime.now(UTC) if when is None else when
    return moment.isoformat(timespec="milliseconds")


def to_micros(usd: Decimal) -> int:
    """USD as integer micro-dollars with *legacy* half-up rounding.

    This is kept for the default, pre-BudgetGuard settlement path.  It is not
    conservative for sub-micro amounts: a charge of $0.00000049 records zero.
    Strict settlements use :func:`charged_micros` instead.
    """
    return int((usd * MICROS_PER_USD).to_integral_value(rounding=ROUND_HALF_UP))


def ceil_micros(usd: Decimal) -> int:
    """Round a ceiling *up* to whole micro-dollars, never down."""
    return int((usd * MICROS_PER_USD).to_integral_value(rounding=ROUND_CEILING))


def charged_micros(usd: Decimal) -> int:
    """Conservatively charge an observed strict-mode cost.

    Any non-zero fraction of a micro-dollar is rounded *up*, so ten requests at
    $0.00000049 record ten micros rather than disappearing through repeated
    half-up rounding.  The exact observed amount is stored separately; this is
    the charged exposure used by the budget invariant.
    """
    return ceil_micros(usd)


def cap_micros(usd: Decimal) -> int:
    """Round a configured cap *down*, so conversion cannot enlarge a budget."""
    return int((usd * MICROS_PER_USD).to_integral_value(rounding=ROUND_FLOOR))


def from_micros(micros: int) -> Decimal:
    return (Decimal(micros) / MICROS_PER_USD).quantize(Decimal("0.000001"))


def parse_usd(value: object) -> Decimal | None:
    """A non-negative USD amount, or None for an absent one.

    Accepts what a CLI argument or a stored column carries.  Negative, NaN and
    infinite amounts are refused: a limit is not a debt, and a NaN would poison
    every comparison it reached.
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, bool):
        raise BudgetError("a USD amount must be a number, not a boolean")
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise BudgetError(f"{value!r} is not a USD amount") from exc
    if not amount.is_finite():
        raise BudgetError(f"{value!r} is not a finite USD amount")
    if amount < 0:
        raise BudgetError(f"{value!r} is not a non-negative USD amount")
    return amount


def retry_permitted(*, pinned: bool, budget_pinned: bool) -> bool:
    """Whether a handler may make another billable upstream attempt.

    ``budget_pinned`` is set by strict-budget admission: each additional
    attempt would need its own reservation, and this gateway does not create
    one mid-request, so retrying is disabled rather than allowed unmetered.
    """
    return not pinned and not budget_pinned


def estimate_tokens(body: bytes | None) -> int:
    """A prompt's size in tokens, estimated from its bytes.

    Text is roughly four bytes per token for the mixed prose and JSON a
    completion request carries.  This is an estimate the reservation is settled
    against, not a measurement; a request with no body reserves nothing.
    """
    if not body:
        return 0
    return max(1, math.ceil(len(body) / BYTES_PER_TOKEN))


def _tokens_of(usage: Usage | None) -> int | None:
    """Prompt plus completion tokens, or None when the upstream reported none."""
    if usage is None:
        return None
    parts = [
        count
        for count in (usage.input_tokens, usage.output_tokens)
        if isinstance(count, int) and not isinstance(count, bool)
    ]
    return sum(parts) if parts else None


def _usd_of(cost: CostBreakdown | None) -> Decimal | None:
    """The cost's USD, or None when it could not be computed.

    A ``CostBreakdown`` whose ``usd`` is None is not a free request: it is one the
    price sheet could not finish the arithmetic for.  Returning None keeps that
    distinction, so settlement can charge the ceiling instead of pretending the
    request cost nothing.
    """
    if cost is None or cost.usd is None:
        return None
    return Decimal(str(cost.usd))


def _pinned_cost(pinned: PinnedPricing, usage: Usage | None) -> Decimal | None:
    """Price verified usage under the reservation's pinned contract.

    Every input token is charged at the highest input-side rate quoted at
    admission, exactly as the ceiling was built.  Incomplete usage is UNKNOWN,
    never zero; an amount above the ceiling is returned in full so the existing
    overshoot recording and lockout still see it.
    """
    if usage is None:
        return None
    inputs, outputs = usage.input_tokens, usage.output_tokens
    for count in (inputs, outputs):
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            return None
    assert inputs is not None and outputs is not None
    return (
        (Decimal(inputs) * pinned.max_input_rate + Decimal(outputs) * pinned.output_rate)
        / MICROS_PER_USD
        + pinned.fixed_fee_usd
    )


def _provider_billed_usd(value: object) -> Decimal | None:
    """A provider-reported amount kept only for diagnostics, never charged."""
    if value is None or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return amount if amount.is_finite() and amount >= 0 else None


class BudgetLedger:
    """Events and reservations in the key store's SQLite file.

    Every check-then-write happens under the store's lock, so two concurrent
    requests cannot both settle against the same remaining budget on the same
    connection.  A second process writing the same file is serialised by SQLite
    itself.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        lock: Lock,
        *,
        ttl_seconds: int = DEFAULT_RESERVATION_TTL_SECONDS,
        strict: bool = False,
    ) -> None:
        if ttl_seconds <= 0:
            raise BudgetError("the reservation TTL must be a positive number of seconds")
        self._conn = conn
        self._lock = lock
        self._ttl = ttl_seconds
        self._strict = strict
        with self._lock:
            self._rename_legacy_table()
            self._conn.executescript(SCHEMA)
            self._ensure_columns(EVENTS_TABLE, _EVENT_COLUMNS)
            self._ensure_columns(RESERVATION_TABLE, _RESERVATION_COLUMNS)
            # Created after the migration, because a pre-03C events table has no
            # reservation_id column until the step above adds it.
            self._conn.execute(
                f"CREATE INDEX IF NOT EXISTS {EVENTS_TABLE}_by_reservation "
                f"ON {EVENTS_TABLE} (reservation_id)"
            )
            mode = self._conn.execute(
                f"SELECT strict FROM {MODE_TABLE} WHERE id = 1"
            ).fetchone()
            if mode is None:
                self._conn.execute(
                    f"INSERT INTO {MODE_TABLE} (id, strict) VALUES (1, ?)", (int(self._strict),)
                )
            elif int(mode["strict"]) != int(self._strict):
                self._conn.rollback()
                raise BudgetError(
                    "this budget database was opened in "
                    f"{'strict' if int(mode['strict']) else 'legacy'} mode; "
                    f"refusing to open it in {'strict' if self._strict else 'legacy'} mode"
                )
            self._conn.commit()

    def _rename_legacy_table(self) -> None:
        tables = {
            str(row["name"])
            for row in self._conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        if LEGACY_SPEND_TABLE in tables and EVENTS_TABLE not in tables:
            self._conn.execute(
                f"ALTER TABLE {LEGACY_SPEND_TABLE} RENAME TO {EVENTS_TABLE}"
            )

    def _ensure_columns(self, table: str, columns: dict[str, str]) -> None:
        present = {
            str(row["name"]) for row in self._conn.execute(f"PRAGMA table_info({table})")
        }
        for name, declaration in columns.items():
            if name not in present:
                self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")

    @property
    def strict(self) -> bool:
        """Whether this ledger uses the deterministic budget safety contract."""
        return self._strict

    def _money_cutoff(self, moment: datetime) -> str:
        """The oldest reservation that still counts against money.

        Non-strict operation keeps the original TTL-based expiry.  Strict
        operation deliberately has none: a request that may still be billable
        does not stop holding its ceiling because a clock passed.
        """
        if self._strict:
            return UNBOUNDED_CUTOFF
        return now_stamp(moment - timedelta(seconds=self._ttl))

    # --- reads ----------------------------------------------------------------

    def spend_micros(self, key_id: str, since: str | None, model: str | None = None) -> int:
        sql = f"SELECT COALESCE(SUM(usd_micros), 0) FROM {EVENTS_TABLE} WHERE key_id = ?"
        args: list[object] = [key_id]
        if since is not None:
            sql += " AND ts >= ?"
            args.append(since)
        if model is not None:
            sql += " AND model = ?"
            args.append(model)
        return int(self._conn.execute(sql, args).fetchone()[0])

    def reserved_micros(self, key_id: str, cutoff: str, model: str | None = None) -> int:
        sql = (
            f"SELECT COALESCE(SUM(ceiling_micros), 0) FROM {RESERVATION_TABLE} "
            "WHERE key_id = ? AND created_at >= ?"
        )
        args: list[object] = [key_id, cutoff]
        if model is not None:
            sql += " AND model = ?"
            args.append(model)
        return int(self._conn.execute(sql, args).fetchone()[0])

    def requests_in_window(self, key_id: str, cutoff: str) -> int:
        """Requests logged plus requests still in flight, inside the window."""
        logged = self._conn.execute(
            f"SELECT COUNT(*) FROM {EVENTS_TABLE} WHERE key_id = ? AND ts >= ?",
            (key_id, cutoff),
        ).fetchone()[0]
        in_flight = self._conn.execute(
            f"SELECT COUNT(*) FROM {RESERVATION_TABLE} WHERE key_id = ? AND created_at >= ?",
            (key_id, cutoff),
        ).fetchone()[0]
        return int(logged) + int(in_flight)

    def tokens_in_window(self, key_id: str, cutoff: str) -> int:
        """Tokens logged plus the estimates held by requests still in flight."""
        logged = self._conn.execute(
            f"SELECT COALESCE(SUM(tokens), 0) FROM {EVENTS_TABLE} "
            "WHERE key_id = ? AND ts >= ?",
            (key_id, cutoff),
        ).fetchone()[0]
        in_flight = self._conn.execute(
            f"SELECT COALESCE(SUM(token_estimate), 0) FROM {RESERVATION_TABLE} "
            "WHERE key_id = ? AND created_at >= ?",
            (key_id, cutoff),
        ).fetchone()[0]
        return int(logged) + int(in_flight)

    @staticmethod
    def _violation_where() -> str:
        """SQL predicate for a genuine declared-ceiling violation.

        A zero ``ceiling_micros`` is ambiguous on its own: it also describes a
        historical event written before reservations carried a pinned ceiling.
        A row with a ``reservation_id`` proves the ceiling was *declared* at
        admission time, so a genuine zero ceiling counts; a row without one is
        only historical spend and never locks a key.
        """
        return (
            "usd_micros > ceiling_micros AND reservation_id IS NOT NULL "
            "AND settlement_source NOT LIKE 'overshoot_override%'"
        )

    def _overshoot_blocked(self, key_id: str) -> bool:
        """Whether a prior observed cost exceeded its declared ceiling.

        The condition is persisted on the event row, so it survives a restart:
        once a provider has shown the contract was broken, no further unsafe
        admission is allowed for that key until an operator intervenes.
        """
        # ``rowid`` works on both the current table (where it aliases event_id)
        # and a renamed pre-03C table (where the primary key was spend_id).
        bad = self._conn.execute(
            f"SELECT MAX(rowid) FROM {EVENTS_TABLE} WHERE key_id = ? "
            f"AND {self._violation_where()}",
            (key_id,),
        ).fetchone()[0]
        if bad is None:
            return False
        # An operator's explicit override is recorded as an event too.  It only
        # clears the overshoots that came before it; a later broken ceiling
        # locks the key again.
        override = self._conn.execute(
            f"SELECT MAX(rowid) FROM {EVENTS_TABLE} WHERE key_id = ? "
            "AND settlement_source LIKE 'overshoot_override%'",
            (key_id,),
        ).fetchone()[0]
        return override is None or int(override) < int(bad)

    # --- writes ---------------------------------------------------------------

    def try_reserve(
        self,
        key_id: str,
        *,
        limits: Limits,
        model: str | None,
        ceiling_usd: Decimal,
        token_estimate: int = 0,
        now: datetime | None = None,
        pricing_basis: str | None = None,
        pinned_pricing: PinnedPricing | None = None,
    ) -> Reserve:
        """Reserve one request against ``limits``, or explain the refusal.

        Limits are applied in order of specificity: the rate limits first (they
        are retryable and distinct from running out of money), then a model's
        sub-cap, then the key's total budget.  The reservation's own identity is
        returned so settlement can release *exactly* this hold.

        ``ceiling_usd`` is a ceiling, so it is rounded up.  Caps are rounded
        down.  Neither conversion can turn arithmetic into a larger permission.
        """
        valid_ceiling = parse_usd(ceiling_usd)
        if valid_ceiling is None or valid_ceiling < 0:
            raise BudgetError("a reservation ceiling must be a non-negative USD amount")
        moment = now or datetime.now(UTC)
        # Two cutoffs, because they answer two different questions: a money
        # reservation is held until it is settled (or the TTL expires outside
        # strict mode), while a rate window asks what happened last minute.
        window = now_stamp(moment - timedelta(seconds=RATE_WINDOW_SECONDS))
        held = self._money_cutoff(moment)
        since = None if limits.period_days is None else now_stamp(
            moment - timedelta(days=limits.period_days)
        )
        ceiling = ceil_micros(valid_ceiling)
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                if self._strict and self._overshoot_blocked(key_id):
                    self._conn.commit()
                    return Reserve(allowed=False, reason="overshoot", model=model)
                if not self._strict:
                    # Non-strict operation keeps the original self-healing sweep.
                    # Strict operation retains every uncertain hold until it is
                    # explicitly settled or an operator resolves it.
                    self._conn.execute(
                        f"DELETE FROM {RESERVATION_TABLE} WHERE key_id = ? AND created_at < ?",
                        (key_id, held),
                    )
                if limits.rpm is not None:
                    used = self.requests_in_window(key_id, window)
                    if used >= limits.rpm:
                        self._conn.commit()
                        return Reserve(
                            allowed=False, reason="rpm", model=model, used=used, limit=limits.rpm
                        )
                if limits.tpm is not None:
                    used_tokens = self.tokens_in_window(key_id, window)
                    if used_tokens + token_estimate > limits.tpm:
                        self._conn.commit()
                        return Reserve(
                            allowed=False,
                            reason="tpm",
                            model=model,
                            used=used_tokens,
                            limit=limits.tpm,
                        )
                cap = limits.model_cap(model)
                if cap is not None:
                    spent = self.spend_micros(key_id, since, model)
                    reserved = self.reserved_micros(key_id, held, model)
                    if spent + reserved + ceiling > cap_micros(cap):
                        self._conn.commit()
                        return Reserve(
                            allowed=False,
                            reason="model_cap",
                            model=model,
                            spent_usd=from_micros(spent),
                            reserved_usd=from_micros(reserved),
                            cap_usd=cap,
                        )
                if limits.budget_usd is not None:
                    spent = self.spend_micros(key_id, since)
                    reserved = self.reserved_micros(key_id, held)
                    if spent + reserved + ceiling > cap_micros(limits.budget_usd):
                        self._conn.commit()
                        return Reserve(
                            allowed=False,
                            reason="budget",
                            model=model,
                            spent_usd=from_micros(spent),
                            reserved_usd=from_micros(reserved),
                            cap_usd=limits.budget_usd,
                        )
                cursor = self._conn.execute(
                    f"INSERT INTO {RESERVATION_TABLE} "
                    "(key_id, model, ceiling_micros, token_estimate, created_at, pricing_basis, "
                    "pinned_pricing_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        key_id,
                        model,
                        ceiling,
                        token_estimate,
                        now_stamp(moment),
                        pricing_basis,
                        pinned_pricing.to_json() if pinned_pricing is not None else None,
                    ),
                )
                self._conn.commit()
                return Reserve(
                    allowed=True, model=model, reservation_id=int(cursor.lastrowid or 0)
                )
            except Exception:
                self._conn.rollback()
                raise

    def settle(
        self,
        key_id: str,
        *,
        usd: Decimal | None,
        model: str | None = None,
        tokens: int | None = None,
        now: datetime | None = None,
        reservation_id: int | None = None,
        require_reservation_id: bool | None = None,
        reported_model: str | None = None,
        source: str | None = None,
        conservative: bool | None = None,
        usage: Usage | None = None,
        provider_cost_usd: object = None,
    ) -> bool:
        """Release the request's own reservation and record what was spent.

        With ``reservation_id`` -- the strict-budget path -- only that exact row
        can be released.  A duplicate or invalid identifier is a no-op, not a
        chance to charge another request or to invent a free request.  The event
        is attributed to the reservation's model, never to a model alias an
        upstream happened to report.

        A strict reservation with pinned pricing spends against *that* contract
        and the usage the upstream reported, not against a price recomputed from
        the reported id.  A reported id that is not provably equivalent to the
        reserved id cannot release the hold at a different price: the ceiling is
        charged instead.  A known cost above the ceiling is never clipped, so
        overshoot recording and lockout keep working.

        ``usd`` is the observed list-price cost from the adapter; it is stored
        separately from the charged exposure and from ``provider_cost_usd``.
        An explicit administrative ``source`` keeps its own amount.  Returns
        whether a reservation was actually released.
        """
        must_identify = self._strict if require_reservation_id is None else require_reservation_id
        strict_charge = self._strict if conservative is None else conservative
        if must_identify and reservation_id is None:
            logger.warning(
                "strict budget: settlement for key %s refused without a reservation id", key_id
            )
            return False
        valid_usd = parse_usd(usd) if usd is not None else None
        if tokens is not None and (
            isinstance(tokens, bool) or not isinstance(tokens, int) or tokens < 0
        ):
            raise BudgetError("a settled token count must be a non-negative integer")
        moment = now or datetime.now(UTC)
        billed = _provider_billed_usd(provider_cost_usd)
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                if reservation_id is not None:
                    row = self._conn.execute(
                        f"SELECT reservation_id, model, ceiling_micros, token_estimate, "
                        f"pricing_basis, pinned_pricing_json "
                        f"FROM {RESERVATION_TABLE} WHERE reservation_id = ? AND key_id = ?",
                        (reservation_id, key_id),
                    ).fetchone()
                    if row is None:
                        # Duplicate settlement or an id belonging to another key.
                        self._conn.rollback()
                        return False
                    self._conn.execute(
                        f"DELETE FROM {RESERVATION_TABLE} WHERE reservation_id = ?",
                        (reservation_id,),
                    )
                else:
                    row = self._take_reservation(key_id, model)
                ceiling = (
                    Decimal(int(row["ceiling_micros"])) / MICROS_PER_USD
                    if row is not None
                    else Decimal(0)
                )
                observed_usd: str | None = None
                charged_usd: Decimal | None = None
                pinned = (
                    PinnedPricing.from_json(row["pinned_pricing_json"])
                    if strict_charge and row is not None
                    else None
                )
                administrative = source is not None and (
                    source.startswith("administrative_resolution")
                    or source.startswith("overshoot_override")
                )
                if pinned is not None and not administrative:
                    reported_for_check = reported_model if reported_model is not None else model
                    pinned_cost = _pinned_cost(pinned, usage)
                    if not pinned.equivalent_model(reported_for_check):
                        # An unverified id cannot release the hold.  Usage priced
                        # above the reserved ceiling is still charged in full.
                        charge = (
                            pinned_cost
                            if pinned_cost is not None and pinned_cost > ceiling
                            else ceiling
                        )
                        provenance = "unverified_model_charged_ceiling"
                    elif pinned_cost is None:
                        charge = ceiling
                        provenance = "unknown_cost_charged_ceiling"
                    else:
                        charge = pinned_cost
                        # The established label stays "settled"; the pinned
                        # JSON and charged_usd column carry the new detail.
                        provenance = "settled"
                    charged_usd = charge
                    micros = charged_micros(charge)
                elif valid_usd is None:
                    micros = int(row["ceiling_micros"]) if row is not None else 0
                    charged_usd = ceiling if row is not None else None
                    provenance = (
                        "unknown_cost_no_reservation"
                        if row is None
                        else "unknown_cost_charged_ceiling"
                    )
                else:
                    micros = charged_micros(valid_usd) if strict_charge else to_micros(valid_usd)
                    charged_usd = valid_usd if strict_charge else None
                    if strict_charge:
                        observed_usd = str(valid_usd)
                    provenance = "settled"
                if strict_charge and valid_usd is not None:
                    observed_usd = str(valid_usd)
                if source is not None:
                    provenance = source
                if tokens is None:
                    tokens = int(row["token_estimate"]) if row is not None else 0
                event_model = row["model"] if row is not None else model
                reported = reported_model if reported_model is not None else model
                if reported == event_model:
                    reported = None
                self._conn.execute(
                    f"INSERT INTO {EVENTS_TABLE} "
                    "(key_id, model, ts, usd_micros, tokens, reservation_id, "
                    "ceiling_micros, reported_model, settlement_source, observed_usd, "
                    "charged_usd, pricing_basis, pinned_pricing_json, provider_billed_usd) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        key_id,
                        event_model,
                        now_stamp(moment),
                        micros,
                        tokens,
                        int(row["reservation_id"]) if row is not None else None,
                        int(row["ceiling_micros"]) if row is not None else 0,
                        reported,
                        provenance,
                        observed_usd,
                        str(charged_usd) if charged_usd is not None else None,
                        row["pricing_basis"] if row is not None else None,
                        row["pinned_pricing_json"] if row is not None else None,
                        str(billed) if billed is not None else None,
                    ),
                )
                self._conn.commit()
                return True
            except Exception:
                self._conn.rollback()
                raise

    def resolve_uncertain(
        self,
        key_id: str,
        reservation_id: int,
        *,
        usd: Decimal,
        tokens: int | None = None,
        now: datetime | None = None,
        reason: str | None = None,
    ) -> bool:
        """Administrative recovery of one uncertain hold.

        An operator who can prove a request was not billable may resolve its
        hold at ``usd=0``; one who cannot should charge at least the ceiling.
        This is the deliberate manual escape hatch for strict-mode holds: no
        clock ever performs it automatically.  ``reason`` is persisted in the
        settlement source without changing its operator-resolution prefix.
        """
        source = "administrative_resolution"
        if reason is not None:
            note = reason.strip()
            if not note:
                raise BudgetError("an administrative resolution reason cannot be empty")
            source = f"{source}: {note}"
        return self.settle(
            key_id,
            usd=usd,
            tokens=tokens,
            now=now,
            reservation_id=reservation_id,
            require_reservation_id=True,
            source=source,
        )

    def clear_overshoot_lockout(
        self, key_id: str, *, reason: str, now: datetime | None = None
    ) -> int:
        """Record an operator decision to lift an overshoot lockout.

        ``reason`` is mandatory and is stored in the event's provenance: a
        financial safety override must be attributable, not an invisible toggle.
        Returns the id of the override event, or 0 when no lockout was active.
        """
        if not isinstance(reason, str) or not reason.strip():
            raise BudgetError("an overshoot override needs a non-empty reason")
        moment = now or datetime.now(UTC)
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                if not self._overshoot_blocked(key_id):
                    self._conn.commit()
                    return 0
                cursor = self._conn.execute(
                    f"INSERT INTO {EVENTS_TABLE} "
                    "(key_id, model, ts, usd_micros, tokens, settlement_source) "
                    "VALUES (?, NULL, ?, 0, 0, ?)",
                    (key_id, now_stamp(moment), f"overshoot_override: {reason.strip()}"),
                )
                self._conn.commit()
                return int(cursor.lastrowid or 0)
            except Exception:
                self._conn.rollback()
                raise

    def reconcile(
        self,
        key_id: str,
        *,
        since: str | None = None,
        budget_micros: int | None = None,
    ) -> dict[str, object]:
        """Observable state for one key, with the invariant made explicit."""
        sql = f"SELECT COALESCE(SUM(usd_micros), 0), COUNT(*) FROM {EVENTS_TABLE} WHERE key_id = ?"
        args: list[object] = [key_id]
        if since is not None:
            sql += " AND ts >= ?"
            args.append(since)
        spent, event_count = self._conn.execute(sql, args).fetchone()
        held, reservation_count = self._conn.execute(
            f"SELECT COALESCE(SUM(ceiling_micros), 0), COUNT(*) "
            f"FROM {RESERVATION_TABLE} WHERE key_id = ?",
            (key_id,),
        ).fetchone()
        unknown = self._conn.execute(
            f"SELECT COUNT(*) FROM {EVENTS_TABLE} "
            "WHERE key_id = ? AND settlement_source LIKE 'unknown%'",
            (key_id,),
        ).fetchone()[0]
        overshoot = self._conn.execute(
            f"SELECT COUNT(*) FROM {EVENTS_TABLE} WHERE key_id = ? "
            f"AND {self._violation_where()}",
            (key_id,),
        ).fetchone()[0]
        zero_ceiling = self._conn.execute(
            f"SELECT COUNT(*) FROM {EVENTS_TABLE} WHERE key_id = ? "
            f"AND ceiling_micros = 0 AND reservation_id IS NOT NULL "
            "AND settlement_source NOT LIKE 'overshoot_override%' "
            "AND usd_micros > 0",
            (key_id,),
        ).fetchone()[0]
        observed = self._conn.execute(
            f"SELECT observed_usd FROM {EVENTS_TABLE} "
            "WHERE key_id = ? AND observed_usd IS NOT NULL ORDER BY rowid",
            (key_id,),
        ).fetchall()
        exact_total = sum((Decimal(str(row["observed_usd"])) for row in observed), Decimal("0"))
        charged = self._conn.execute(
            f"SELECT charged_usd FROM {EVENTS_TABLE} "
            "WHERE key_id = ? AND charged_usd IS NOT NULL ORDER BY rowid",
            (key_id,),
        ).fetchall()
        charged_total = sum((Decimal(str(row["charged_usd"])) for row in charged), Decimal("0"))
        billed = self._conn.execute(
            f"SELECT provider_billed_usd FROM {EVENTS_TABLE} "
            "WHERE key_id = ? AND provider_billed_usd IS NOT NULL ORDER BY rowid",
            (key_id,),
        ).fetchall()
        billed_total = sum(
            (Decimal(str(row["provider_billed_usd"])) for row in billed), Decimal("0")
        )
        unverified = self._conn.execute(
            f"SELECT COUNT(*) FROM {EVENTS_TABLE} WHERE key_id = ? "
            "AND settlement_source = 'unverified_model_charged_ceiling'",
            (key_id,),
        ).fetchone()[0]
        pinned = self._conn.execute(
            f"SELECT COUNT(*) FROM {EVENTS_TABLE} WHERE key_id = ? "
            "AND pinned_pricing_json IS NOT NULL AND settlement_source = 'settled'",
            (key_id,),
        ).fetchone()[0]
        exposure = int(spent) + int(held)
        return {
            "key_id": key_id,
            "settled_micros": int(spent),
            "reserved_micros": int(held),
            "exposure_micros": exposure,
            "event_count": int(event_count),
            "reservation_count": int(reservation_count),
            "unknown_cost_events": int(unknown),
            "observed_events": len(observed),
            "observed_usd_exact": str(exact_total),
            "charged_usd_exact": str(charged_total),
            "provider_billed_usd_exact": str(billed_total),
            "unverified_model_events": int(unverified),
            "pinned_settlement_events": int(pinned),
            "overshoot_events": int(overshoot),
            "zero_ceiling_violations": int(zero_ceiling),
            "overshoot_locked": self._overshoot_blocked(key_id),
            "invariant_holds": None if budget_micros is None else exposure <= budget_micros,
        }

    def _take_reservation(self, key_id: str, model: str | None) -> sqlite3.Row | None:
        """Legacy, identity-free release used only by pre-03C callers.

        Kept so existing tests and callers keep working.  Strict-mode operation
        never reaches this method: it always supplies a reservation id.
        """
        columns = (
            "reservation_id, token_estimate, ceiling_micros, model, "
            "pricing_basis, pinned_pricing_json"
        )
        if model is None:
            row = self._conn.execute(
                f"SELECT {columns} FROM {RESERVATION_TABLE} "
                "WHERE key_id = ? AND model IS NULL ORDER BY reservation_id LIMIT 1",
                (key_id,),
            ).fetchone()
        else:
            row = self._conn.execute(
                f"SELECT {columns} FROM {RESERVATION_TABLE} "
                "WHERE key_id = ? AND model = ? ORDER BY reservation_id LIMIT 1",
                (key_id, model),
            ).fetchone()
        if row is None:
            row = self._conn.execute(
                f"SELECT {columns} FROM {RESERVATION_TABLE} "
                "WHERE key_id = ? ORDER BY reservation_id LIMIT 1",
                (key_id,),
            ).fetchone()
        if row is not None:
            self._conn.execute(
                f"DELETE FROM {RESERVATION_TABLE} WHERE reservation_id = ?",
                (row["reservation_id"],),
            )
        return row


def _measurement(
    args: tuple[Any, ...], kwargs: dict[str, Any]
) -> tuple[Decimal | None, str, int | None, Usage | None]:
    """The USD, model, token count and usage a ``log_request`` row carries.

    ``log_request`` takes usage, cost and model positionally in every caller this
    gateway has, but a keyword call is accepted too, and the two objects are
    found by type rather than by position so a signature change cannot silently
    settle zero.  The model is the only string of the three that cannot be told
    from its neighbours by type, so it is read positionally, guarded by an
    ``isinstance`` check.  A USD of None means the cost was UNKNOWN.
    """
    cost = kwargs.get("cost")
    if not isinstance(cost, CostBreakdown):
        cost = next((arg for arg in args if isinstance(arg, CostBreakdown)), None)
    usage = kwargs.get("usage")
    if not isinstance(usage, Usage):
        usage = next((arg for arg in args if isinstance(arg, Usage)), None)
    model = kwargs.get("model_used")
    if not isinstance(model, str):
        model = args[3] if len(args) > 3 and isinstance(args[3], str) else ""
    return _usd_of(cost), model, _tokens_of(usage), usage


class BudgetedLog:
    """A request log that also settles the caller's budget reservation.

    Every metered route already funnels through one ``log_request`` call at the
    point where the response's real cost and usage are known, so settlement is
    placed there rather than duplicated beside three handlers.  The key and the
    exact reservation are read from :data:`CURRENT_KEY_ID` and
    :data:`CURRENT_RESERVATION_ID`.
    """

    def __init__(self, log: Any, ledger: BudgetLedger) -> None:
        self._log = log
        self._ledger = ledger
        # Ledgers written before reservation identities existed may be supplied
        # by embedders (and by older tests).  Their ``settle`` takes only the
        # original arguments; call it that way instead of breaking them.
        self._settle_params = inspect.signature(ledger.settle).parameters

    def log_request(self, *args: Any, **kwargs: Any) -> int:
        """Log the row, then settle the reservation it resolves.

        Settlement runs even when the log write fails: the upstream has already
        been paid, so a failed local write must not leave a possibly billable
        hold unaccounted for.  In strict mode a failed settlement *keeps* the
        hold; in legacy mode it retains the original TTL behaviour.
        """
        try:
            rowid = self._log.log_request(*args, **kwargs)
        except Exception:
            logger.exception(
                "request log write failed; the row is lost and the response stands"
            )
            rowid = 0
        finally:
            key_id = CURRENT_KEY_ID.get()
            reservation_id = CURRENT_RESERVATION_ID.get()
            if key_id is not None:
                try:
                    usd, model, tokens, usage = _measurement(args, kwargs)
                    settle_kwargs: dict[str, Any] = {
                        "usd": usd,
                        "model": model,
                        "tokens": tokens,
                    }
                    if "reservation_id" in self._settle_params:
                        settle_kwargs["reservation_id"] = reservation_id
                    if "reported_model" in self._settle_params:
                        settle_kwargs["reported_model"] = model
                    if "usage" in self._settle_params:
                        settle_kwargs["usage"] = usage
                    if "provider_cost_usd" in self._settle_params:
                        settle_kwargs["provider_cost_usd"] = (
                            usage.provider_cost_usd if usage is not None else None
                        )
                    released = self._ledger.settle(key_id, **settle_kwargs)
                    if released:
                        # One request owns one hold.  Clearing it makes a second
                        # log for the same request an explicit duplicate rather
                        # than a chance to settle another reservation.
                        CURRENT_RESERVATION_ID.set(None)
                except Exception:
                    logger.exception(
                        "budget settlement failed for key %s reservation %s; "
                        "the hold is retained for financial safety",
                        key_id,
                        reservation_id,
                    )
        return rowid

    def __getattr__(self, name: str) -> Any:
        # Anything the log does besides metering -- the session salt, the price
        # sheet, a close -- still belongs to the wrapped log.
        return getattr(self._log, name)
