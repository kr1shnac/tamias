"""Task 03C-R financial-safety regressions.

These tests pin the four remaining BudgetGuard defects found by independent
review: fractional settlement loss, zero-ceiling overshoot blindness, the
strict-key passthrough bypass, and unsafe request bounds.  They use only
in-memory or temporary SQLite databases and in-process ASGI mocks; no provider
is contacted and no real budget is touched.
"""

from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from threading import Barrier, Lock
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from tamias import proxy
from tamias.budget import (
    CURRENT_KEY_ID,
    CURRENT_RESERVATION_ID,
    UNBOUNDED_CUTOFF,
    BudgetedLog,
    BudgetError,
    BudgetLedger,
    Limits,
    cap_micros,
    charged_micros,
    to_micros,
)
from tamias.demo_upstream import StreamingASGITransport
from tamias.keys import KeyStore
from tamias.pricing import ModelPrice, PriceSheet
from tamias.types import CostBreakdown, Decision, Usage

NOW = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)
KEY = "vk-03cr"
MODEL = "m-03cr"
CHAT = "/v1/chat/completions"
AUDIO = "/v1/audio/transcriptions"
UPSTREAM = "http://upstream.invalid"
INPUT_UPPER = 4096


def _ledger(conn: sqlite3.Connection | None = None, *, strict: bool = True) -> BudgetLedger:
    connection = conn or sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    return BudgetLedger(connection, Lock(), strict=strict)


def _limits(usd: str, model: str = MODEL) -> Limits:
    return Limits(budget_usd=Decimal(usd), model_caps=((model, Decimal(usd)),))


def _events(ledger: BudgetLedger) -> list[sqlite3.Row]:
    return list(
        ledger._conn.execute(
            "SELECT * FROM budget_events WHERE key_id = ? ORDER BY rowid", (KEY,)
        ).fetchall()
    )


# --- BG01: fractional expenditure ------------------------------------------


def test_bg01_strict_settlement_charges_every_sub_micro_fraction() -> None:
    ledger = _ledger()
    limits = Limits(budget_usd=Decimal("0.000010"))
    actual = Decimal("0.00000049")

    for _ in range(10):
        reserve = ledger.try_reserve(
            KEY, limits=limits, model=MODEL, ceiling_usd=Decimal("0.00000049"), now=NOW
        )
        assert reserve.allowed and reserve.reservation_id is not None
        assert ledger.settle(
            KEY, usd=actual, model=MODEL, now=NOW, reservation_id=reserve.reservation_id
        )

    report = ledger.reconcile(KEY, budget_micros=10)
    assert report["settled_micros"] == 10
    assert report["observed_events"] == 10
    assert report["observed_usd_exact"] == "0.00000490"
    assert report["invariant_holds"] is True
    # A budget that held ten fractions now refuses another request; the money
    # cannot silently reappear because rounding discarded it.
    refused = ledger.try_reserve(
        KEY, limits=limits, model=MODEL, ceiling_usd=Decimal("0.00000049"), now=NOW
    )
    assert not refused.allowed and refused.reason == "budget"


def test_bg01_legacy_rounding_is_preserved_but_strict_rounds_up() -> None:
    legacy = _ledger(strict=False)
    strict = _ledger()
    limits = _limits("0.01")
    for ledger in (legacy, strict):
        reserve = ledger.try_reserve(
            KEY, limits=limits, model=MODEL, ceiling_usd=Decimal("0.001"), now=NOW
        )
        assert reserve.reservation_id is not None
        assert ledger.settle(
            KEY,
            usd=Decimal("0.00000049"),
            model=MODEL,
            now=NOW,
            reservation_id=reserve.reservation_id,
        )
    assert to_micros(Decimal("0.00000049")) == 0  # legacy, deliberately unchanged
    assert charged_micros(Decimal("0.00000049")) == 1
    assert _events(legacy)[0]["usd_micros"] == 0
    assert _events(strict)[0]["usd_micros"] == 1


def test_bg01_zero_large_and_rounding_boundary_amounts() -> None:
    assert charged_micros(Decimal("0")) == 0
    assert charged_micros(Decimal("0.00000001")) == 1
    assert charged_micros(Decimal("0.00000049")) == 1
    assert charged_micros(Decimal("0.00000050")) == 1
    assert charged_micros(Decimal("0.000001")) == 1
    assert charged_micros(Decimal("0.00000100000001")) == 2
    assert charged_micros(Decimal("1234.56789049")) == 1_234_567_891
    # A fractional cap is rounded down; it cannot be enlarged by conversion.
    assert cap_micros(Decimal("0.0000009")) == 0
    assert cap_micros(Decimal("0.0000019")) == 1


# --- BG02: zero-ceiling overshoot -----------------------------------------


def test_bg02_zero_ceiling_violation_locks_persists_and_is_recoverable(tmp_path: Path) -> None:
    path = tmp_path / "zero.sqlite3"
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    first = _ledger(conn)
    reserve = first.try_reserve(
        KEY, limits=_limits("1.00"), model=MODEL, ceiling_usd=Decimal("0"), now=NOW
    )
    assert reserve.reservation_id is not None
    assert first.settle(
        KEY,
        usd=Decimal("0.001"),
        model=MODEL,
        now=NOW,
        reservation_id=reserve.reservation_id,
    )
    assert first.reconcile(KEY)["overshoot_locked"] is True
    assert first.reconcile(KEY)["zero_ceiling_violations"] == 1
    assert _events(first)[0]["usd_micros"] == 1000
    conn.close()

    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    second = _ledger(conn)
    blocked = second.try_reserve(
        KEY, limits=_limits("1.00"), model=MODEL, ceiling_usd=Decimal("0.001"), now=NOW
    )
    assert not blocked.allowed and blocked.reason == "overshoot"
    assert second.reconcile(KEY)["overshoot_events"] == 1
    override = second.clear_overshoot_lockout(
        KEY, reason="zero-ceiling misdeclaration corrected by operator", now=NOW
    )
    assert override > 0
    assert second.try_reserve(
        KEY, limits=_limits("1.00"), model=MODEL, ceiling_usd=Decimal("0.001"), now=NOW
    ).allowed
    conn.close()


def test_bg02_historical_events_without_reservation_provenance_do_not_lock() -> None:
    ledger = _ledger()
    ledger._conn.executemany(
        "INSERT INTO budget_events (key_id, ts, usd_micros, ceiling_micros, settlement_source) "
        "VALUES (?, ?, ?, ?, ?)",
        [
            (KEY, "2026-01-01T00:00:00.000+00:00", 1000, 0, "legacy_import"),
            (KEY, "2026-01-01T00:00:01.000+00:00", 2000, 1000, "legacy_import"),
        ],
    )
    ledger._conn.commit()
    assert ledger.reconcile(KEY)["overshoot_locked"] is False
    assert ledger.reconcile(KEY)["overshoot_events"] == 0
    assert ledger.try_reserve(
        KEY, limits=_limits("1.00"), model=MODEL, ceiling_usd=Decimal("0.01"), now=NOW
    ).allowed


# --- BG03/BG04: strict gateway contract -----------------------------------


class FakeStore:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def log_request(self, *args: Any, **kwargs: Any) -> int:
        self.rows.append({"args": args, "kwargs": kwargs})
        return len(self.rows)


def _sheet() -> PriceSheet:
    return PriceSheet(
        date="2026-11-28",
        models={
            MODEL: ModelPrice(
                input=1.0,
                output=2.0,
                cached_input=1.0,
                cache_write=0.0,
                cache_write_1h=0.0,
            )
        },
    )


def _upstream(hits: list[str]) -> FastAPI:
    app = FastAPI()

    @app.post(CHAT)
    async def chat(request: Request) -> Response:
        body = json.loads(await request.body())
        hits.append("chat:" + str(body.get("model")))
        return JSONResponse(
            {
                "id": "chat-03cr",
                "object": "chat.completion",
                "model": body.get("model"),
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

    @app.post(AUDIO)
    async def audio(request: Request) -> Response:
        hits.append("audio:" + request.url.path)
        return JSONResponse({"text": "ok"})

    @app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    async def catch_all(request: Request, path: str) -> Response:
        hits.append("passthrough:" + request.url.path)
        return JSONResponse({"ok": True})

    return app


def _build_app(
    *,
    hits: list[str],
    store: FakeStore | None = None,
    keys: KeyStore | None = None,
    input_upper: int | None = INPUT_UPPER,
    strict: bool = True,
) -> tuple[FastAPI, KeyStore, str]:
    store = store or FakeStore()
    keys = keys or KeyStore(":memory:")
    _, token = keys.issue(label="alice", models=[MODEL], budget_usd="1.00")
    app = proxy.create_app(
        UPSTREAM,
        store,
        _sheet(),
        "off",
        transport=StreamingASGITransport(_upstream(hits)),
        key_store=keys,
        request_ceiling_usd="1.00",
        strict_budget=strict,
        strict_budget_input_upper_tokens=input_upper,
    )
    return app, keys, token


def _client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=StreamingASGITransport(app), base_url="http://proxy.test", timeout=None
    )


def _body(model: str | None = MODEL, **extra: Any) -> bytes:
    payload: dict[str, Any] = {
        "messages": [{"role": "user", "content": "plan the work"}],
        **extra,
    }
    if model is not None:
        payload["model"] = model
    return json.dumps(payload).encode()


def _auth(token: str) -> dict[str, str]:
    return {"authorization": f"Bearer {token}", "content-type": "application/json"}


async def test_bg03_multipart_unsupported_route_never_reaches_upstream() -> None:
    hits: list[str] = []
    app, keys, token = _build_app(hits=hits)
    try:
        async with _client(app) as client:
            response = await client.post(
                AUDIO,
                files={"file": ("sample.wav", b"RIFFfake", "audio/wav")},
                data={"model": MODEL},
                headers={"authorization": f"Bearer {token}"},
            )
        assert response.status_code == 403
        assert response.json()["error"]["type"] == "unsupported_budget_contract"
        assert hits == []
        ledger: BudgetLedger = app.state.budget_ledger
        key_id = keys.list()[0].key_id
        assert ledger.reconcile(key_id)["event_count"] == 0
        assert ledger.reconcile(key_id)["reservation_count"] == 0
    finally:
        keys.close()


async def test_bg03_model_extraction_tricks_are_denied_without_upstream_calls() -> None:
    hits: list[str] = []
    store = FakeStore()
    app, keys, token = _build_app(hits=hits, store=store)
    try:
        async with _client(app) as client:
            cases = [
                (CHAT, b'{"messages": []}'),  # missing model
                (CHAT, _body(None, metadata={"model": MODEL})),  # nested model only
                (CHAT, b"not-json"),  # malformed JSON
                ("/v1/anything?model=" + MODEL, _body(MODEL)),  # arbitrary path
                (AUDIO + "?model=" + MODEL, _body(MODEL)),  # query-string model
            ]
            for path, content in cases:
                response = await client.post(
                    path, content=content, headers=_auth(token)
                )
                assert response.status_code in (400, 403), (path, response.status_code)
                assert response.json()["error"]["type"] in (
                    "unsupported_budget_contract",
                    "invalid_request_error",
                )
        assert hits == []
        assert store.rows == []
        ledger: BudgetLedger = app.state.budget_ledger
        for key in keys.list():
            report = ledger.reconcile(key.key_id)
            assert report["event_count"] == 0
            assert report["reservation_count"] == 0
    finally:
        keys.close()


async def test_bg04_conflicting_limits_and_multiple_completions_are_refused() -> None:
    hits: list[str] = []
    app, keys, token = _build_app(hits=hits)
    try:
        async with _client(app) as client:
            for extra in (
                {"max_tokens": 10, "max_completion_tokens": 20},
                {"max_tokens": 10, "n": 10},
                {"max_tokens": 10, "messages": [{"role": "user", "content": [
                    {"type": "image_url", "image_url": {"url": "http://example.invalid/x"}}
                ]}]},
                {"max_tokens": 10, "tools": [{"type": "function", "function": {}}]},
                {"max_tokens": 10, "reasoning_effort": "high"},
                {"max_output_tokens": 10},  # Responses field on a chat request
            ):
                response = await client.post(
                    CHAT, content=_body(MODEL, **extra), headers=_auth(token)
                )
                assert response.status_code == 403, extra
                assert response.json()["error"]["type"] == "unsupported_budget_contract"
        assert hits == []
    finally:
        keys.close()


async def test_bg04_no_admin_declared_input_bound_fails_closed() -> None:
    hits: list[str] = []
    app, keys, token = _build_app(hits=hits, input_upper=None)
    try:
        async with _client(app) as client:
            response = await client.post(
                CHAT, content=_body(MODEL, max_tokens=10), headers=_auth(token)
            )
        assert response.status_code == 403
        assert "administrator-declared" in response.json()["error"]["message"]
        assert hits == []
    finally:
        keys.close()


async def test_bg03_only_verified_local_reads_are_allowed() -> None:
    hits: list[str] = []
    app, keys, token = _build_app(hits=hits)
    try:
        async with _client(app) as client:
            health = await client.get("/health")
            limits = await client.get("/limits", headers=_auth(token))
            policy = await client.get("/policy", headers=_auth(token))
            models = await client.get("/v1/models", headers=_auth(token))
        assert health.status_code == 200
        assert limits.status_code == 200
        # /policy is local even when no signed manifest is configured; a 404
        # here is generated by the gateway, not by a provider.
        assert policy.status_code in (200, 404)
        # No catalogue was configured, so /v1/models is the unpriced catch-all
        # and must not be treated as a verified local read.
        assert models.status_code == 403
        assert models.json()["error"]["type"] == "unsupported_budget_contract"
        assert hits == []
    finally:
        keys.close()


async def test_bg04_reservation_basis_pins_final_request_and_admin_bound() -> None:
    hits: list[str] = []
    app, keys, token = _build_app(hits=hits)
    try:
        ledger: BudgetLedger = app.state.budget_ledger
        original = ledger.try_reserve
        bases: list[str] = []

        def spy(*args: Any, **kwargs: Any) -> Any:
            result = original(*args, **kwargs)
            bases.append(str(kwargs.get("pricing_basis")))
            return result

        ledger.try_reserve = spy  # type: ignore[method-assign]
        async with _client(app) as client:
            response = await client.post(
                CHAT, content=_body(MODEL, max_tokens=100), headers=_auth(token)
            )
        assert response.status_code == 200
        assert hits == ["chat:" + MODEL]
        assert len(bases) == 1
        basis = bases[0]
        assert "input_upper=4096" in basis
        assert "admin-declared global input-token bound" in basis
        assert f"final_model={MODEL}" in basis
        assert "final_request_sha256=" in basis
        assert "raw request bytes" not in basis.lower()
    finally:
        keys.close()


def test_bg04_output_limits_are_protocol_specific_and_model_must_be_final() -> None:
    from tamias.proxy import _strict_request_bounds

    ok, why = _strict_request_bounds(CHAT, _body(MODEL, max_tokens=10), MODEL, INPUT_UPPER)
    assert ok == 10 and why is None
    assert _strict_request_bounds(CHAT, _body(MODEL, max_output_tokens=10), MODEL, INPUT_UPPER)[1]
    responses = json.dumps(
        {"model": MODEL, "input": "plan the work", "max_output_tokens": 10}
    ).encode()
    assert _strict_request_bounds(
        "/v1/responses", responses, MODEL, INPUT_UPPER
    )[0] == 10
    wrong_field = json.dumps(
        {"model": MODEL, "input": "plan the work", "max_tokens": 10}
    ).encode()
    assert _strict_request_bounds(
        "/v1/responses", wrong_field, MODEL, INPUT_UPPER
    )[1]
    # The body that gets priced is the outbound one, not the caller's body.
    assert _strict_request_bounds(CHAT, _body(MODEL, max_tokens=10), "other-model", INPUT_UPPER)[1]
    assert _strict_request_bounds(CHAT, b"[]", MODEL, INPUT_UPPER)[1]
    # A non-empty prompt cannot be covered by a zero-token input bound.
    assert _strict_request_bounds(CHAT, _body(MODEL, max_tokens=10), MODEL, 0)[1]


# --- lifecycle, concurrency and mixed-mode safety -------------------------


def test_independent_sqlite_connections_share_atomic_money_state(tmp_path: Path) -> None:
    path = tmp_path / "shared.sqlite3"
    first = _ledger(sqlite3.connect(str(path)))
    limits = _limits("0.000002")
    a = first.try_reserve(
        KEY, limits=limits, model=MODEL, ceiling_usd=Decimal("0.000001"), now=NOW
    )
    assert a.reservation_id is not None
    conn1 = first._conn
    conn1.close()

    second = _ledger(sqlite3.connect(str(path)))
    assert second.reserved_micros(KEY, UNBOUNDED_CUTOFF) == 1
    b = second.try_reserve(
        KEY, limits=limits, model=MODEL, ceiling_usd=Decimal("0.000001"), now=NOW
    )
    assert b.reservation_id is not None
    assert not second.try_reserve(
        KEY, limits=limits, model=MODEL, ceiling_usd=Decimal("0.000001"), now=NOW
    ).allowed
    # Settle the older hold after the younger one: identity, not age, decides.
    assert second.settle(
        KEY, usd=Decimal("0.00000049"), model=MODEL, now=NOW, reservation_id=b.reservation_id
    )
    assert second.settle(
        KEY, usd=Decimal("0.00000049"), model=MODEL, now=NOW, reservation_id=a.reservation_id
    )
    assert second.reconcile(KEY, budget_micros=2)["settled_micros"] == 2
    second._conn.close()


def test_global_and_per_model_admissions_are_atomic_across_connections(tmp_path: Path) -> None:
    path = tmp_path / "race.sqlite3"
    ledgers = [
        _ledger(
            sqlite3.connect(str(path), timeout=30.0, check_same_thread=False)
        )
        for _ in range(2)
    ]
    limits = _limits("0.000004")
    ceiling = Decimal("0.000001")
    start = Barrier(12)

    def admit(index: int) -> bool:
        ledger = ledgers[index % 2]
        start.wait()
        result = ledger.try_reserve(
            KEY, limits=limits, model=MODEL, ceiling_usd=ceiling, now=NOW
        )
        return result.allowed

    with ThreadPoolExecutor(max_workers=12) as pool:
        outcomes = list(pool.map(admit, range(12)))
    assert sum(outcomes) == 4
    state = ledgers[0].reconcile(KEY, budget_micros=4)
    assert state["reserved_micros"] == 4
    assert state["reservation_count"] == 4
    assert state["invariant_holds"] is True
    for ledger in ledgers:
        ledger._conn.close()


def test_failed_persistence_rolls_back_and_keeps_the_uncertain_hold() -> None:
    ledger = _ledger()
    reserve = ledger.try_reserve(
        KEY, limits=_limits("1.00"), model=MODEL, ceiling_usd=Decimal("0.01"), now=NOW
    )
    assert reserve.reservation_id is not None
    ledger._conn.execute(
        "CREATE TRIGGER fail_event BEFORE INSERT ON budget_events "
        "BEGIN SELECT RAISE(ABORT, 'simulated persistence failure'); END"
    )
    ledger._conn.commit()
    with pytest.raises(sqlite3.IntegrityError):
        ledger.settle(
            KEY, usd=Decimal("0.001"), model=MODEL, now=NOW, reservation_id=reserve.reservation_id
        )
    assert ledger.reserved_micros(KEY, UNBOUNDED_CUTOFF) == 10_000
    assert ledger.spend_micros(KEY, None) == 0
    ledger._conn.execute("DROP TRIGGER fail_event")
    ledger._conn.commit()
    assert ledger.settle(
        KEY, usd=Decimal("0.001"), model=MODEL, now=NOW, reservation_id=reserve.reservation_id
    )


def test_log_failure_does_not_lose_an_already_billable_settlement() -> None:
    ledger = _ledger()
    reserve = ledger.try_reserve(
        KEY, limits=_limits("1.00"), model=MODEL, ceiling_usd=Decimal("0.01"), now=NOW
    )
    assert reserve.reservation_id is not None

    class BrokenLog:
        def log_request(self, *args: Any, **kwargs: Any) -> int:
            raise RuntimeError("local log write failed after the upstream was paid")

    key_token = CURRENT_KEY_ID.set(KEY)
    reservation_token = CURRENT_RESERVATION_ID.set(reserve.reservation_id)
    try:
        assert BudgetedLog(BrokenLog(), ledger).log_request(
            "2026-11-28T12:00:00.000+00:00",
            "session",
            MODEL,
            MODEL,
            Usage(5, 2, None, None),
            CostBreakdown(0.00000049, "synthetic", "2026-11-28"),
            1,
            200,
            Decision(action="STAY", target_model=None, reason="test"),
        ) == 0
    finally:
        CURRENT_RESERVATION_ID.reset(reservation_token)
        CURRENT_KEY_ID.reset(key_token)
    assert ledger.reconcile(KEY)["settled_micros"] == 1
    assert ledger.reconcile(KEY)["reservation_count"] == 0


def test_mixed_strict_and_legacy_access_to_one_database_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "mode.sqlite3"
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    _ledger(conn)
    conn.close()
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    with pytest.raises(BudgetError, match="refusing to open"):
        _ledger(conn, strict=False)
    conn.close()


def test_legacy_settlement_still_uses_its_original_rounding() -> None:
    legacy = _ledger(strict=False)
    reserve = legacy.try_reserve(
        KEY, limits=_limits("1.00"), model=MODEL, ceiling_usd=Decimal("0.01"), now=NOW
    )
    assert reserve.reservation_id is not None
    assert legacy.settle(
        KEY,
        usd=Decimal("0.00000049"),
        model=MODEL,
        now=NOW,
        reservation_id=reserve.reservation_id,
        require_reservation_id=True,
    )
    assert _events(legacy)[0]["usd_micros"] == 0
