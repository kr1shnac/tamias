"""Permanent BudgetGuard regression tests.

These tests pin the accepted 03C contract against the implementation:
the exact variable-ceiling counterexample, exact lifecycle settlement, alias and
unknown-cost provenance, TTL/restart safety, administrative recovery, monetary
rounding, conservative price ceilings, retry-bypass prevention and in-process
gateway E2E behaviour.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from threading import Lock
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from tamias import proxy
from tamias.budget import (
    UNBOUNDED_CUTOFF,
    BudgetLedger,
    Limits,
    cap_micros,
    ceil_micros,
    retry_permitted,
    to_micros,
)
from tamias.demo_upstream import StreamingASGITransport
from tamias.keys import KeyStore
from tamias.pricing import ModelPrice, PriceSheet, conservative_ceiling_usd
from tamias.registry import parse_registry
from tamias.router import RouterConfig
from tamias.types import CostBreakdown, Decision, Usage

NOW = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)
KEY = "vk-03c"
OTHER_KEY = "vk-other"
MODEL = "vendor/model"
ALIAS = "vendor/alias"
UPSTREAM_URL = "http://upstream.invalid"
CHEAP = "m-cheap"
STRONG = "m-strong"
UNPRICED = "m-unpriced"
CHAT = "/v1/chat/completions"
JSON_HEADERS = {"content-type": "application/json"}


# --- ledger unit evidence ----------------------------------------------------


@pytest.fixture
def ledger() -> BudgetLedger:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    instance = BudgetLedger(conn, Lock(), strict=True)
    yield instance
    conn.close()


def _event_rows(ledger: BudgetLedger, key_id: str = KEY) -> list[sqlite3.Row]:
    return list(
        ledger._conn.execute(
            "SELECT event_id, model, usd_micros, tokens, reservation_id, ceiling_micros, "
            "reported_model, settlement_source FROM budget_events "
            "WHERE key_id = ? ORDER BY event_id",
            (key_id,),
        ).fetchall()
    )


def test_exact_variable_ceiling_counterexample_is_closed(ledger: BudgetLedger) -> None:
    """B must release B, so C cannot slip through A's hold."""
    limits = Limits(budget_usd=Decimal("0.010"))

    a = ledger.try_reserve(KEY, limits=limits, model=MODEL, ceiling_usd=Decimal("0.008"), now=NOW)
    b = ledger.try_reserve(KEY, limits=limits, model=MODEL, ceiling_usd=Decimal("0.002"), now=NOW)
    assert a.allowed and b.allowed
    assert a.reservation_id is not None and b.reservation_id is not None
    assert a.reservation_id != b.reservation_id

    assert ledger.settle(
        KEY,
        usd=Decimal("0.002"),
        model=MODEL,
        tokens=1,
        now=NOW,
        reservation_id=b.reservation_id,
    )
    c = ledger.try_reserve(KEY, limits=limits, model=MODEL, ceiling_usd=Decimal("0.006"), now=NOW)
    assert not c.allowed
    assert c.reason == "budget"

    assert ledger.settle(
        KEY,
        usd=Decimal("0.008"),
        model=MODEL,
        tokens=1,
        now=NOW,
        reservation_id=a.reservation_id,
    )
    before = ledger.spend_micros(KEY, None)
    assert before == 10000
    # The duplicate is a no-op: it neither releases another hold nor adds spend.
    assert not ledger.settle(
        KEY,
        usd=Decimal("0.001"),
        model=MODEL,
        tokens=1,
        now=NOW,
        reservation_id=b.reservation_id,
    )
    assert ledger.spend_micros(KEY, None) == before
    assert ledger.reconcile(KEY, budget_micros=10000)["invariant_holds"] is True


def test_out_of_order_unequal_ceilings_settle_the_right_rows(ledger: BudgetLedger) -> None:
    limits = Limits(budget_usd=Decimal("0.010"), model_caps=((MODEL, Decimal("0.010")),))
    first = ledger.try_reserve(
        KEY, limits=limits, model=MODEL, ceiling_usd=Decimal("0.008"), now=NOW
    )
    second = ledger.try_reserve(
        KEY, limits=limits, model=MODEL, ceiling_usd=Decimal("0.002"), now=NOW
    )
    assert first.allowed and second.allowed

    # Settle the younger, smaller hold first, with an even smaller actual cost.
    assert ledger.settle(
        KEY,
        usd=Decimal("0.000001"),
        model=MODEL,
        tokens=1,
        now=NOW,
        reservation_id=second.reservation_id,
    )
    assert ledger.reserved_micros(KEY, UNBOUNDED_CUTOFF, MODEL) == 8000
    assert ledger.settle(
        KEY,
        usd=Decimal("0.000001"),
        model=MODEL,
        tokens=1,
        now=NOW,
        reservation_id=first.reservation_id,
    )
    assert [(r["reservation_id"], r["usd_micros"]) for r in _event_rows(ledger)] == [
        (second.reservation_id, 1),
        (first.reservation_id, 1),
    ]
    assert ledger.reserved_micros(KEY, UNBOUNDED_CUTOFF) == 0


def test_alias_reported_by_upstream_does_not_move_the_charged_model(
    ledger: BudgetLedger,
) -> None:
    limits = Limits(budget_usd=Decimal("0.010"), model_caps=((MODEL, Decimal("0.010")),))
    reserve = ledger.try_reserve(
        KEY, limits=limits, model=MODEL, ceiling_usd=Decimal("0.004"), now=NOW
    )
    assert reserve.reservation_id is not None
    assert ledger.settle(
        KEY,
        usd=Decimal("0.000003"),
        model=ALIAS,
        reported_model=ALIAS,
        tokens=3,
        now=NOW,
        reservation_id=reserve.reservation_id,
    )
    row = _event_rows(ledger)[0]
    assert row["model"] == MODEL
    assert row["reported_model"] == ALIAS
    assert ledger.spend_micros(KEY, None, MODEL) == 3
    assert ledger.spend_micros(KEY, None, ALIAS) == 0


def test_duplicate_invalid_and_unidentifiable_settlements_are_no_ops(
    ledger: BudgetLedger,
) -> None:
    limits = Limits(budget_usd=Decimal("0.020"))
    one = ledger.try_reserve(KEY, limits=limits, model=MODEL, ceiling_usd=Decimal("0.004"), now=NOW)
    assert one.reservation_id is not None

    assert not ledger.settle(KEY, usd=Decimal("0"), model=MODEL, now=NOW)
    assert ledger.reserved_micros(KEY, UNBOUNDED_CUTOFF) == 4000
    assert not ledger.settle(
        OTHER_KEY, usd=Decimal("0"), model=MODEL, now=NOW, reservation_id=one.reservation_id
    )
    assert ledger.settle(
        KEY, usd=Decimal("0.001"), model=MODEL, tokens=1, now=NOW, reservation_id=one.reservation_id
    )
    assert not ledger.settle(
        KEY, usd=Decimal("0.001"), model=MODEL, now=NOW, reservation_id=one.reservation_id
    )
    assert not ledger.settle(
        KEY, usd=Decimal("0.001"), model=MODEL, now=NOW, reservation_id=one.reservation_id + 999
    )
    assert ledger.spend_micros(KEY, None) == 1000

    unknown = ledger.try_reserve(
        KEY, limits=limits, model=MODEL, ceiling_usd=Decimal("0.005"), now=NOW
    )
    assert unknown.reservation_id is not None
    assert ledger.settle(
        KEY, usd=None, model=MODEL, tokens=2, now=NOW, reservation_id=unknown.reservation_id
    )
    row = _event_rows(ledger)[-1]
    assert row["usd_micros"] == 5000
    assert row["tokens"] == 2
    assert row["settlement_source"] == "unknown_cost_charged_ceiling"
    assert ledger.reconcile(KEY)["unknown_cost_events"] == 1


def test_strict_holds_are_not_released_by_ttl_and_can_be_admin_resolved() -> None:
    strict_conn = sqlite3.connect(":memory:")
    strict_conn.row_factory = sqlite3.Row
    legacy_conn = sqlite3.connect(":memory:")
    legacy_conn.row_factory = sqlite3.Row
    strict = BudgetLedger(strict_conn, Lock(), strict=True, ttl_seconds=1)
    legacy = BudgetLedger(legacy_conn, Lock(), strict=False, ttl_seconds=1)
    limits = Limits(budget_usd=Decimal("0.005"))
    later = NOW + timedelta(hours=2)

    assert strict.try_reserve(
        KEY, limits=limits, model=MODEL, ceiling_usd=Decimal("0.005"), now=NOW
    ).allowed
    strict_again = strict.try_reserve(
        KEY, limits=limits, model=MODEL, ceiling_usd=Decimal("0.005"), now=later
    )
    assert not strict_again.allowed and strict_again.reason == "budget"

    assert legacy.try_reserve(
        KEY, limits=limits, model=MODEL, ceiling_usd=Decimal("0.005"), now=NOW
    ).allowed
    assert legacy.try_reserve(
        KEY, limits=limits, model=MODEL, ceiling_usd=Decimal("0.005"), now=later
    ).allowed

    hold = list(strict._conn.execute("SELECT reservation_id FROM budget_reservations"))[0][0]
    assert strict.resolve_uncertain(KEY, hold, usd=Decimal("0"), now=later)
    assert strict.reserved_micros(KEY, UNBOUNDED_CUTOFF) == 0
    assert _event_rows(strict)[-1]["settlement_source"] == "administrative_resolution"


def test_overshoot_lockout_persists_across_restart_and_has_attributed_recovery(
    tmp_path: Path,
) -> None:
    path = tmp_path / "budget.sqlite3"
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    first = BudgetLedger(conn, Lock(), strict=True)
    limits = Limits(budget_usd=Decimal("0.010"))
    reserve = first.try_reserve(
        KEY, limits=limits, model=MODEL, ceiling_usd=Decimal("0.003"), now=NOW
    )
    assert reserve.reservation_id is not None
    assert first.settle(
        KEY,
        usd=Decimal("0.004"),
        model=MODEL,
        tokens=1,
        now=NOW,
        reservation_id=reserve.reservation_id,
    )
    assert first.reconcile(KEY)["overshoot_locked"] is True
    conn.close()

    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    second = BudgetLedger(conn, Lock(), strict=True)
    blocked = second.try_reserve(
        KEY, limits=limits, model=MODEL, ceiling_usd=Decimal("0.003"), now=NOW
    )
    assert not blocked.allowed and blocked.reason == "overshoot"
    override_id = second.clear_overshoot_lockout(
        KEY, reason="sheet rate corrected by operator", now=NOW
    )
    assert override_id > 0
    assert second.try_reserve(
        KEY, limits=limits, model=MODEL, ceiling_usd=Decimal("0.003"), now=NOW
    ).allowed
    assert second.clear_overshoot_lockout(KEY, reason="no active lockout", now=NOW) == 0
    conn.close()


def test_monetary_conversion_is_conservative_in_both_directions(ledger: BudgetLedger) -> None:
    assert ceil_micros(Decimal("0.0000001")) == 1
    assert cap_micros(Decimal("0.0000009")) == 0
    assert to_micros(Decimal("0.0000005")) == 1
    limits = Limits(budget_usd=Decimal("0.0000009"))
    refused = ledger.try_reserve(
        KEY, limits=limits, model=MODEL, ceiling_usd=Decimal("0.0000001"), now=NOW
    )
    assert not refused.allowed and refused.reason == "budget"
    assert ledger.reserved_micros(KEY, UNBOUNDED_CUTOFF) == 0


def test_a_pre_03c_database_is_migrated_and_survives_restart(tmp_path: Path) -> None:
    path = tmp_path / "old.sqlite3"
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE budget_spend (
            spend_id INTEGER PRIMARY KEY AUTOINCREMENT,
            key_id TEXT NOT NULL,
            ts TEXT NOT NULL,
            usd_micros INTEGER NOT NULL
        );
        CREATE TABLE budget_reservations (
            reservation_id INTEGER PRIMARY KEY AUTOINCREMENT,
            key_id TEXT NOT NULL,
            ceiling_micros INTEGER NOT NULL,
            created_at TEXT NOT NULL
        );
        INSERT INTO budget_spend (key_id, ts, usd_micros)
            VALUES ('vk-old', '2026-10-01T00:00:00.000+00:00', 250000);
        """
    )
    conn.commit()
    conn.close()

    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    ledger = BudgetLedger(conn, Lock(), strict=True)
    columns = {str(r["name"]) for r in conn.execute("PRAGMA table_info(budget_events)")}
    assert {"reservation_id", "ceiling_micros", "reported_model", "settlement_source"} <= columns
    assert ledger.spend_micros("vk-old", None) == 250000
    limits = Limits(budget_usd=Decimal("1"))
    reserve = ledger.try_reserve(
        "vk-old", limits=limits, model=MODEL, ceiling_usd=Decimal("0.001"), now=NOW
    )
    assert reserve.reservation_id is not None
    assert ledger.settle(
        "vk-old",
        usd=Decimal("0.000002"),
        model=MODEL,
        reservation_id=reserve.reservation_id,
        now=NOW,
    )
    conn.close()

    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    reopened = BudgetLedger(conn, Lock(), strict=True)
    assert reopened.spend_micros("vk-old", None) == 250002
    assert reopened.reserved_micros("vk-old", UNBOUNDED_CUTOFF) == 0
    conn.close()


def test_retry_permission_is_suppressed_by_budget_pin() -> None:
    assert retry_permitted(pinned=False, budget_pinned=False)
    assert not retry_permitted(pinned=True, budget_pinned=False)
    assert not retry_permitted(pinned=False, budget_pinned=True)
    assert not retry_permitted(pinned=True, budget_pinned=True)


# --- conservative pricing evidence ------------------------------------------


def test_conservative_ceiling_uses_highest_quoted_rate_and_rounds_up() -> None:
    sheet = PriceSheet(
        date="2026-11-28",
        models={
            MODEL: ModelPrice(
                input=1.0,
                output=2.0,
                cached_input=0.25,
                cache_write=1.5,
                cache_write_1h=3.0,
            )
        },
    )
    ceiling = conservative_ceiling_usd(
        MODEL, sheet, input_upper_tokens=1000, output_upper_tokens=100
    )
    assert ceiling is not None
    # cache_write_1h=3 is the highest input-side rate:
    # 1000 prompt * 3 + 100 output * 2, all over 1e6.
    assert ceiling.usd == Decimal("0.003200")
    assert "input_upper=1000" in ceiling.basis
    assert ceiling.price_sheet_date == "2026-11-28"

    with_fee = conservative_ceiling_usd(
        MODEL,
        sheet,
        input_upper_tokens=1000,
        output_upper_tokens=100,
        fixed_fee_usd="0.0000001",
    )
    assert with_fee is not None
    assert with_fee.usd == Decimal("0.003201")


def test_conservative_ceiling_fails_closed_for_unbounded_pricing() -> None:
    sheet = PriceSheet(
        date="2026-11-28",
        models={
            "alias-only": ModelPrice(input=1.0, output=2.0),
            MODEL: ModelPrice(input=1.0, output=2.0, tiers=("long-context",)),
            "partial": ModelPrice(input=1.0),
        },
    )
    assert (
        conservative_ceiling_usd(MODEL, sheet, input_upper_tokens=10, output_upper_tokens=10)
        is None
    )
    assert (
        conservative_ceiling_usd("partial", sheet, input_upper_tokens=10, output_upper_tokens=10)
        is None
    )
    aliased = conservative_ceiling_usd(
        MODEL,
        sheet,
        aliases=(ALIAS, "alias-only"),
        input_upper_tokens=10,
        output_upper_tokens=10,
        fixed_fee_usd="0",
    )
    # MODEL has a tiered entry, which wins over aliases and must fail closed.
    assert aliased is None
    assert (
        conservative_ceiling_usd("unpriced", sheet, input_upper_tokens=10, output_upper_tokens=10)
        is None
    )
    assert (
        conservative_ceiling_usd("alias-only", sheet, input_upper_tokens=10, output_upper_tokens=-1)
        is None
    )


# --- in-process gateway E2E evidence -----------------------------------------


class FakeStore:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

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
        **provenance: Any,
    ) -> int:
        self.rows.append(
            {
                "model_requested": model_requested,
                "model_used": model_used,
                "usage": usage,
                "cost": cost,
                "status": status,
                "decision": decision,
                **provenance,
            }
        )
        return len(self.rows)


def _sheet() -> PriceSheet:
    # Keep the cached rate equal to input so ordinary requests are priceable;
    # omit_usage evidence still produces UNKNOWN because the counts are missing.
    price = ModelPrice(input=1.0, output=2.0, cached_input=1.0, cache_write=0.0, cache_write_1h=0.0)
    strong = ModelPrice(
        input=2.0, output=4.0, cached_input=1.0, cache_write=0.0, cache_write_1h=0.0
    )
    return PriceSheet(date="2026-11-28", models={CHEAP: price, STRONG: strong})


def _registry() -> Any:
    return parse_registry(
        {
            "models": [
                {
                    "id": CHEAP,
                    "provider": "test",
                    "context_window": 8192,
                    "tools": True,
                    "quality": 1.0,
                },
                {
                    "id": STRONG,
                    "provider": "test",
                    "context_window": 8192,
                    "tools": True,
                    "quality": 2.0,
                },
            ]
        }
    )


def _upstream(hits: list[str], *, omit_usage: bool = False) -> FastAPI:
    app = FastAPI()

    @app.post(CHAT)
    async def chat(request: Request) -> Response:
        body = json.loads(await request.body())
        hits.append(str(body.get("model")))
        details: dict[str, Any] = {
            "id": "chat-03c",
            "object": "chat.completion",
            "model": body.get("model"),
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "ok"},
                    "finish_reason": "stop",
                }
            ],
        }
        if not omit_usage:
            details["usage"] = {"prompt_tokens": 5, "completion_tokens": 2}
        return JSONResponse(details)

    return app


def _refusing_upstream(hits: list[str]) -> FastAPI:
    app = FastAPI()

    @app.post(CHAT)
    async def chat(request: Request) -> Response:
        body = json.loads(await request.body())
        model = str(body.get("model"))
        hits.append(model)
        if model == CHEAP:
            return JSONResponse(
                {"error": {"message": "rate limited"}},
                status_code=429,
                headers={"retry-after": "60"},
            )
        return JSONResponse(
            {
                "id": "chat-failover",
                "object": "chat.completion",
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2},
            }
        )

    return app


def _build_app(
    upstream: FastAPI,
    store: FakeStore,
    key_store: KeyStore,
    *,
    strict: bool = True,
    active: bool = False,
    failover: bool = False,
) -> FastAPI:
    # A failover pool must contain both models: with only ``cheap_model`` the
    # router allowlists that one id and a refusal has no successor to pick.
    config = None
    if active:
        config = (
            RouterConfig(cheap_pool=(CHEAP, STRONG), min_gap=0)
            if failover
            else RouterConfig(cheap_model=CHEAP, min_gap=0)
        )
    return proxy.create_app(
        UPSTREAM_URL,
        store,
        _sheet(),
        "active" if active else "off",
        config=config,
        registry=_registry() if active else None,
        transport=StreamingASGITransport(upstream),
        key_store=key_store,
        request_ceiling_usd="0.25",
        strict_budget=strict,
        strict_budget_input_upper_tokens=4096,
    )


def _client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=StreamingASGITransport(app), base_url="http://proxy.test", timeout=None
    )


def _body(model: str, **extra: Any) -> bytes:
    return json.dumps(
        {
            "model": model,
            "messages": [{"role": "user", "content": "plan the work"}],
            **extra,
        }
    ).encode()


async def _post(app: FastAPI, token: str, model: str, **extra: Any) -> httpx.Response:
    async with _client(app) as client:
        return await client.post(
            CHAT,
            content=_body(model, **extra),
            headers={**JSON_HEADERS, "authorization": f"Bearer {token}"},
        )


async def test_e2e_strict_request_settles_exactly_one_own_reservation() -> None:
    hits: list[str] = []
    store = FakeStore()
    keys = KeyStore(":memory:")
    try:
        key, token = keys.issue(label="alice", models=[CHEAP], budget_usd="0.010")
        app = _build_app(_upstream(hits), store, keys)
        response = await _post(app, token, CHEAP, max_tokens=100)
        assert response.status_code == 200
        assert hits == [CHEAP]
        assert len(store.rows) == 1
        ledger: BudgetLedger = app.state.budget_ledger
        assert ledger.strict
        report = ledger.reconcile(key.key_id, budget_micros=to_micros(Decimal("0.010")))
        assert report["event_count"] == 1
        assert report["reservation_count"] == 0
        assert report["unknown_cost_events"] == 0
        assert report["overshoot_events"] == 0
        assert report["invariant_holds"] is True
        row = _event_rows(ledger, key.key_id)[0]
        assert row["model"] == CHEAP
        assert row["usd_micros"] == 9  # 5 input @ $1/M + 2 output @ $2/M
        assert row["ceiling_micros"] > row["usd_micros"]
        assert row["settlement_source"] == "settled"
        basis = ledger._conn.execute(
            "SELECT pricing_basis FROM budget_reservations LIMIT 1"
        ).fetchall()
        assert basis == []  # released with the reservation; the event pins its ceiling
    finally:
        keys.close()


async def test_e2e_unbounded_request_is_refused_before_provider_call() -> None:
    hits: list[str] = []
    store = FakeStore()
    keys = KeyStore(":memory:")
    try:
        key, token = keys.issue(label="alice", models=[CHEAP], budget_usd="0.010")
        app = _build_app(_upstream(hits), store, keys)
        response = await _post(app, token, CHEAP)
        assert response.status_code == 403
        assert response.json()["error"]["type"] == "unsupported_budget_contract"
        assert hits == []
        assert store.rows == []
        ledger: BudgetLedger = app.state.budget_ledger
        assert ledger.reconcile(key.key_id)["event_count"] == 0
    finally:
        keys.close()


async def test_e2e_unpriced_model_is_refused_before_provider_call() -> None:
    hits: list[str] = []
    store = FakeStore()
    keys = KeyStore(":memory:")
    try:
        _, token = keys.issue(label="alice", models=[UNPRICED], budget_usd="0.010")
        app = _build_app(_upstream(hits), store, keys)
        response = await _post(app, token, UNPRICED, max_tokens=100)
        assert response.status_code == 403
        assert "price" in response.json()["error"]["message"].lower()
        assert hits == []
        assert store.rows == []
    finally:
        keys.close()


async def test_e2e_unknown_cost_charges_the_reservations_own_ceiling() -> None:
    hits: list[str] = []
    store = FakeStore()
    keys = KeyStore(":memory:")
    try:
        key, token = keys.issue(label="alice", models=[CHEAP], budget_usd="0.010")
        app = _build_app(_upstream(hits, omit_usage=True), store, keys)
        response = await _post(app, token, CHEAP, max_tokens=100)
        assert response.status_code == 200
        row = _event_rows(app.state.budget_ledger, key.key_id)[0]
        assert row["settlement_source"] == "unknown_cost_charged_ceiling"
        assert row["usd_micros"] == row["ceiling_micros"]
        assert row["usd_micros"] > 0
    finally:
        keys.close()


async def test_e2e_limited_keys_get_one_attempt_but_unlimited_keys_still_fail_over() -> None:
    """A retry is a second billable connection, for strict and legacy alike.

    The shared admission guard holds every limited key to the one request that
    was reserved.  An unmetered key has no reservation contract to break, so its
    authorised failover is unchanged.
    """
    strict_hits: list[str] = []
    legacy_hits: list[str] = []
    free_hits: list[str] = []
    strict_store = FakeStore()
    legacy_store = FakeStore()
    free_store = FakeStore()
    strict_keys = KeyStore(":memory:")
    legacy_keys = KeyStore(":memory:")
    free_keys = KeyStore(":memory:")
    try:
        strict_key, strict_token = strict_keys.issue(
            label="strict", models=[CHEAP, STRONG], budget_usd="1.00"
        )
        legacy_key, legacy_token = legacy_keys.issue(
            label="legacy", models=[CHEAP, STRONG], budget_usd="1.00"
        )
        free_key, free_token = free_keys.issue(label="free", models=[CHEAP, STRONG])
        strict_app = _build_app(
            _refusing_upstream(strict_hits),
            strict_store,
            strict_keys,
            active=True,
            failover=True,
        )
        legacy_app = _build_app(
            _refusing_upstream(legacy_hits),
            legacy_store,
            legacy_keys,
            strict=False,
            active=True,
            failover=True,
        )
        free_app = _build_app(
            _refusing_upstream(free_hits),
            free_store,
            free_keys,
            strict=False,
            active=True,
            failover=True,
        )

        strict_response = await _post(strict_app, strict_token, CHEAP, max_tokens=100)
        legacy_response = await _post(legacy_app, legacy_token, CHEAP, max_tokens=100)
        free_response = await _post(free_app, free_token, CHEAP, max_tokens=100)

        # The original upstream refusal is preserved; the gateway does not
        # manufacture a 402 for an attempt it never made.
        assert strict_response.status_code == 429
        assert strict_hits == [CHEAP]
        assert legacy_response.status_code == 429
        assert legacy_hits == [CHEAP]
        assert free_response.status_code == 200
        assert free_hits == [CHEAP, STRONG]
        strict_ledger: BudgetLedger = strict_app.state.budget_ledger
        legacy_ledger: BudgetLedger = legacy_app.state.budget_ledger
        for ledger, key in ((strict_ledger, strict_key), (legacy_ledger, legacy_key)):
            report = ledger.reconcile(key.key_id)
            assert report["reservation_count"] == 0
            assert report["event_count"] == 1
            assert ledger.spend_micros(key.key_id, None, STRONG) == 0
    finally:
        strict_keys.close()
        legacy_keys.close()
        free_keys.close()


async def test_e2e_streaming_request_settles_in_strict_mode() -> None:
    hits: list[str] = []
    app_upstream = FastAPI()

    @app_upstream.post(CHAT)
    async def chat(request: Request) -> Response:
        body = json.loads(await request.body())
        hits.append(str(body.get("model")))
        events = (
            'data: {"id":"s1","object":"chat.completion.chunk","choices":[]}\n\n'
            'data: {"id":"s1","object":"chat.completion.chunk","choices":[{"index":0,'
            '"delta":{"content":"ok"},"finish_reason":"stop"}],'
            '"usage":{"prompt_tokens":5,"completion_tokens":2}}\n\n'
            "data: [DONE]\n\n"
        )
        return StreamingResponse(iter([events.encode()]), media_type="text/event-stream")

    store = FakeStore()
    keys = KeyStore(":memory:")
    try:
        key, token = keys.issue(label="alice", models=[CHEAP], budget_usd="0.010")
        app = _build_app(app_upstream, store, keys)
        async with _client(app) as client:
            response = await client.post(
                CHAT,
                content=_body(CHEAP, stream=True, max_tokens=100),
                headers={**JSON_HEADERS, "authorization": f"Bearer {token}"},
            )
        assert response.status_code == 200
        assert hits == [CHEAP]
        ledger: BudgetLedger = app.state.budget_ledger
        report = ledger.reconcile(key.key_id)
        assert report["event_count"] == 1
        assert report["reservation_count"] == 0
    finally:
        keys.close()
