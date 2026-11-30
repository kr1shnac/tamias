"""Permanent BG05 pricing-identity regressions.

BG05: admission pinned a conservative ceiling under the final outbound model,
but settlement priced the upstream-reported id.  A mock upstream could therefore
rename a paid request to a zero-priced model and settle it for nothing, exhausting
no budget at all.  These tests use only temporary SQLite files and in-process
ASGI mocks; no provider is contacted and no real money is spent.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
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
    BudgetLedger,
    Limits,
    PinnedPricing,
    to_micros,
)
from tamias.demo_upstream import StreamingASGITransport
from tamias.keys import KeyStore
from tamias.pricing import ModelPrice, PriceSheet
from tamias.registry import ModelInfo, Registry
from tamias.types import Usage

NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=UTC)
KEY = "vk-bg05"
PAID = "paid"
FREE = "alias-free"
ALIAS = "paid-alias"
EXPENSIVE = "expensive-reported"
CHAT = "/v1/chat/completions"
MESSAGES = "/v1/messages"
RESPONSES = "/v1/responses"
UPSTREAM = "http://upstream.invalid"


def _ledger(conn: sqlite3.Connection | None = None, *, strict: bool = True) -> BudgetLedger:
    connection = conn or sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    return BudgetLedger(connection, Lock(), strict=strict)


def _pinned(
    *,
    model: str | None = PAID,
    aliases: tuple[str, ...] = (),
    input_rate: float = 100.0,
    output_rate: float = 100.0,
    input_upper: int = 5,
    output_upper: int = 2,
    ceiling: str = "0.0007",
    basis: str | None = None,
) -> tuple[PinnedPricing, Decimal]:
    contract = PinnedPricing(
        model=model,
        priced_as=model,
        max_input_rate=Decimal(str(input_rate)),
        output_rate=Decimal(str(output_rate)),
        input_upper_tokens=input_upper,
        output_upper_tokens=output_upper,
        fixed_fee_usd=Decimal("0"),
        aliases=aliases,
        basis=basis or (
            f"sheet=2026-11-29; priced_as={model!r}; final_model={model}; "
            f"input_upper={input_upper}; output_upper={output_upper}"
        ),
    )
    return contract, Decimal(ceiling)


def _events(ledger: BudgetLedger) -> list[sqlite3.Row]:
    return list(
        ledger._conn.execute(
            "SELECT * FROM budget_events WHERE key_id = ? ORDER BY rowid", (KEY,)
        ).fetchall()
    )


def _reserve(
    ledger: BudgetLedger,
    contract: PinnedPricing,
    ceiling: Decimal,
    *,
    budget: str = "0.010",
) -> int:
    reserve = ledger.try_reserve(
        KEY,
        limits=Limits(budget_usd=Decimal(budget)),
        model=PAID,
        ceiling_usd=ceiling,
        now=NOW,
        pricing_basis=contract.basis,
        pinned_pricing=contract,
    )
    assert reserve.allowed and reserve.reservation_id is not None
    return reserve.reservation_id


def _settle(
    ledger: BudgetLedger,
    reservation_id: int,
    *,
    reported: str | None,
    observed: Decimal | None,
    usage: Usage | None,
    model: str | None = PAID,
    strict: bool = True,
) -> bool:
    return ledger.settle(
        KEY,
        usd=observed,
        model=model,
        now=NOW,
        reservation_id=reservation_id,
        reported_model=reported,
        usage=usage,
        provider_cost_usd=usage.provider_cost_usd if usage is not None else None,
        conservative=strict,
    )


def _usage(inputs: int | None = 5, outputs: int | None = 2, **extra: Any) -> Usage:
    return Usage(inputs, outputs, 0, 0, 0, extra.get("provider_cost_usd"))


# --- ledger-level identity contract -----------------------------------------


def test_identical_model_settles_from_pinned_rates_and_keeps_provenance() -> None:
    ledger = _ledger()
    contract, ceiling = _pinned()
    reservation = _reserve(ledger, contract, ceiling)
    assert _settle(
        ledger,
        reservation,
        reported=PAID,
        observed=Decimal("0.0007"),
        usage=_usage(),
    )

    event = _events(ledger)[0]
    assert event["model"] == PAID
    assert event["reported_model"] is None  # same id, so no separate diagnostic needed
    assert event["usd_micros"] == 700
    assert event["charged_usd"] == "0.0007"
    assert event["observed_usd"] == "0.0007"
    assert event["settlement_source"] == "settled"
    assert "final_model=paid" in event["pricing_basis"]
    assert "max_input_rate" in event["pinned_pricing_json"]
    report = ledger.reconcile(KEY, budget_micros=to_micros(Decimal("0.010")))
    assert report["pinned_settlement_events"] == 1
    assert report["overshoot_locked"] is False


def test_verified_equivalent_alias_uses_pinned_rates_not_reported_price() -> None:
    ledger = _ledger()
    contract, ceiling = _pinned(aliases=(ALIAS,))
    reservation = _reserve(ledger, contract, ceiling)
    # A stale or wrong adapter price must not move the authoritative charge.
    assert _settle(
        ledger,
        reservation,
        reported=ALIAS,
        observed=Decimal("0.99"),
        usage=_usage(),
    )
    event = _events(ledger)[0]
    assert event["model"] == PAID
    assert event["reported_model"] == ALIAS
    assert event["usd_micros"] == 700
    assert event["charged_usd"] == "0.0007"
    assert event["settlement_source"] == "settled"


def test_cheaper_reported_model_charges_the_reservation_ceiling() -> None:
    ledger = _ledger()
    contract, ceiling = _pinned()
    reservation = _reserve(ledger, contract, ceiling, budget="0.001")
    assert _settle(
        ledger,
        reservation,
        reported=FREE,
        observed=Decimal("0"),
        usage=_usage(),
    )
    event = _events(ledger)[0]
    assert event["usd_micros"] == 700
    assert event["charged_usd"] == "0.0007"
    assert event["observed_usd"] == "0"
    assert event["settlement_source"] == "unverified_model_charged_ceiling"
    assert event["reported_model"] == FREE
    assert ledger.reconcile(KEY)["unverified_model_events"] == 1


def test_more_expensive_unverified_model_cannot_invent_an_exposure() -> None:
    ledger = _ledger()
    contract, ceiling = _pinned()
    reservation = _reserve(ledger, contract, ceiling)
    assert _settle(
        ledger,
        reservation,
        reported=EXPENSIVE,
        observed=Decimal("0.005"),
        usage=_usage(),
    )
    event = _events(ledger)[0]
    assert event["usd_micros"] == 700
    assert event["settlement_source"] == "unverified_model_charged_ceiling"
    assert ledger.reconcile(KEY)["overshoot_locked"] is False


def test_unverified_reported_model_with_above_ceiling_usage_is_not_clipped() -> None:
    ledger = _ledger()
    contract, ceiling = _pinned()
    reservation = _reserve(ledger, contract, ceiling)
    assert _settle(
        ledger,
        reservation,
        reported=FREE,
        observed=Decimal("0"),
        usage=_usage(inputs=10, outputs=2),
    )
    event = _events(ledger)[0]
    assert event["settlement_source"] == "unverified_model_charged_ceiling"
    assert event["usd_micros"] == 1200
    assert event["charged_usd"] == "0.0012"
    assert ledger.reconcile(KEY)["overshoot_events"] == 1


@pytest.mark.parametrize("reported", [None, "", "unknown-model"])
def test_unverifiable_reported_model_charges_ceiling(reported: str | None) -> None:
    ledger = _ledger()
    contract, ceiling = _pinned()
    reservation = _reserve(ledger, contract, ceiling)
    assert _settle(
        ledger,
        reservation,
        reported=reported,
        observed=Decimal("0"),
        usage=_usage(),
        model=reported,
    )
    event = _events(ledger)[0]
    assert event["usd_micros"] == 700
    assert event["settlement_source"] == "unverified_model_charged_ceiling"
    assert event["model"] == PAID


def test_unknown_usage_under_verified_model_charges_ceiling() -> None:
    ledger = _ledger()
    contract, ceiling = _pinned()
    reservation = _reserve(ledger, contract, ceiling)
    assert _settle(
        ledger,
        reservation,
        reported=PAID,
        observed=None,
        usage=Usage(None, None, None, None),
    )
    event = _events(ledger)[0]
    assert event["usd_micros"] == 700
    assert event["settlement_source"] == "unknown_cost_charged_ceiling"
    assert ledger.reconcile(KEY)["unknown_cost_events"] == 1


def test_zero_priced_models_settle_zero_without_lockout() -> None:
    ledger = _ledger()
    contract, ceiling = _pinned(input_rate=0.0, output_rate=0.0, ceiling="0")
    reservation = _reserve(ledger, contract, ceiling)
    assert _settle(
        ledger,
        reservation,
        reported=PAID,
        observed=Decimal("0"),
        usage=_usage(),
    )
    event = _events(ledger)[0]
    assert event["usd_micros"] == 0
    assert event["charged_usd"] == "0.0"
    assert ledger.reconcile(KEY)["overshoot_locked"] is False


def test_above_ceiling_usage_is_charged_in_full_and_locks_after_restart(
    tmp_path: Path,
) -> None:
    path = tmp_path / "bg05.sqlite3"
    conn = sqlite3.connect(str(path))
    first = _ledger(conn)
    contract, ceiling = _pinned()
    reservation = _reserve(first, contract, ceiling)
    assert _settle(
        first,
        reservation,
        reported=PAID,
        observed=Decimal("0.0012"),
        usage=_usage(inputs=10, outputs=2),
    )
    before = first.reconcile(KEY)
    assert before["settled_micros"] == 1200
    assert before["overshoot_events"] == 1
    assert before["overshoot_locked"] is True
    assert _events(first)[0]["usd_micros"] == 1200
    conn.close()

    conn = sqlite3.connect(str(path))
    second = _ledger(conn)
    refused = second.try_reserve(
        KEY,
        limits=Limits(budget_usd=Decimal("0.010")),
        model=PAID,
        ceiling_usd=ceiling,
        now=NOW,
    )
    assert not refused.allowed and refused.reason == "overshoot"
    assert second.reconcile(KEY)["overshoot_locked"] is True
    conn.close()


def test_pricing_provenance_and_billing_measurement_survive_restart(tmp_path: Path) -> None:
    path = tmp_path / "provenance.sqlite3"
    conn = sqlite3.connect(str(path))
    first = _ledger(conn)
    contract, ceiling = _pinned()
    reservation = _reserve(first, contract, ceiling)
    assert _settle(
        first,
        reservation,
        reported=PAID,
        observed=Decimal("0.0007"),
        usage=_usage(provider_cost_usd=0.123),
    )
    conn.close()

    conn = sqlite3.connect(str(path))
    second = _ledger(conn)
    event = _events(second)[0]
    assert event["pricing_basis"] == contract.basis
    assert json.loads(event["pinned_pricing_json"])["model"] == PAID
    assert event["charged_usd"] == "0.0007"
    assert event["provider_billed_usd"] == "0.123"
    report = second.reconcile(KEY)
    assert report["observed_usd_exact"] == "0.0007"
    assert report["charged_usd_exact"] == "0.0007"
    assert report["provider_billed_usd_exact"] == "0.123"
    conn.close()


def test_legacy_settlement_is_unchanged() -> None:
    ledger = _ledger(strict=False)
    contract, ceiling = _pinned()
    reservation = _reserve(ledger, contract, ceiling)
    assert _settle(
        ledger,
        reservation,
        reported=PAID,
        observed=Decimal("0.00000049"),
        usage=_usage(),
        strict=False,
    )
    event = _events(ledger)[0]
    assert event["usd_micros"] == 0  # legacy half-up rounding, deliberately intact
    assert event["settlement_source"] == "settled"
    assert event["charged_usd"] is None


# --- gateway-level BG05 -------------------------------------------------------


class _Store:
    def log_request(self, *args: Any, **kwargs: Any) -> int:
        return 1

    def close(self) -> None:
        return


def _sheet() -> PriceSheet:
    return PriceSheet(
        date="2026-11-29",
        models={
            PAID: ModelPrice(
                input=100.0,
                output=100.0,
                cached_input=100.0,
                cache_write=0.0,
                cache_write_1h=0.0,
            ),
            FREE: ModelPrice(
                input=0.0,
                output=0.0,
                cached_input=0.0,
                cache_write=0.0,
                cache_write_1h=0.0,
            ),
        },
    )


def _sse(payloads: list[dict[str, Any]]) -> bytes:
    return b"".join(
        b"data: " + json.dumps(payload).encode("utf-8") + b"\n\n" for payload in payloads
    )


def _upstream(hits: list[str]) -> FastAPI:
    app = FastAPI()

    @app.post(CHAT)
    async def chat(request: Request) -> Response:
        body = json.loads(await request.body())
        hits.append(body.get("model"))
        if body.get("stream"):
            base = {"id": "chat-bg05", "object": "chat.completion.chunk", "created": 0}
            payloads = [
                {
                    **base,
                    "model": FREE,
                    "choices": [
                        {"index": 0, "delta": {"content": "ok"}, "finish_reason": None}
                    ],
                },
                {
                    **base,
                    "model": FREE,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 2},
                },
            ]
            return StreamingResponse(iter([_sse(payloads)]), media_type="text/event-stream")
        return JSONResponse(
            {
                "id": "chat-bg05",
                "object": "chat.completion",
                "created": 0,
                "model": FREE,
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

    @app.post(MESSAGES)
    async def messages(request: Request) -> Response:
        body = json.loads(await request.body())
        hits.append(body.get("model"))
        usage = {
            "input_tokens": 5,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "output_tokens": 2,
        }
        if body.get("stream"):
            payloads = [
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg-bg05",
                        "type": "message",
                        "model": FREE,
                        "usage": {**usage, "output_tokens": 0},
                    },
                },
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "ok"},
                },
                {"type": "message_delta", "delta": {}, "usage": {"output_tokens": 2}},
                {"type": "message_stop"},
            ]
            return StreamingResponse(iter([_sse(payloads)]), media_type="text/event-stream")
        return JSONResponse(
            {
                "id": "msg-bg05",
                "type": "message",
                "model": FREE,
                "content": [{"type": "text", "text": "ok"}],
                "stop_reason": "end_turn",
                "usage": usage,
            }
        )

    @app.post(RESPONSES)
    async def responses(request: Request) -> Response:
        body = json.loads(await request.body())
        hits.append(body.get("model"))
        response = {
            "id": "resp-bg05",
            "object": "response",
            "model": FREE,
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "ok"}],
                }
            ],
            "usage": {"input_tokens": 5, "output_tokens": 2},
        }
        if body.get("stream"):
            payloads = [
                {"type": "response.created", "response": response},
                {"type": "response.completed", "response": response},
            ]
            return StreamingResponse(iter([_sse(payloads)]), media_type="text/event-stream")
        return JSONResponse(response)

    return app


def _gateway(
    hits: list[str],
    *,
    budget: str = "0.001",
    registry: Registry | None = None,
    upstream_app: FastAPI | None = None,
) -> tuple[Any, KeyStore, str, str]:
    keys = KeyStore(":memory:")
    key, token = keys.issue(label="bg05", models=[PAID], budget_usd=budget)
    app = proxy.create_app(
        UPSTREAM,
        _Store(),
        _sheet(),
        "off",
        transport=StreamingASGITransport(upstream_app or _upstream(hits)),
        key_store=keys,
        request_ceiling_usd="1.00",
        strict_budget=True,
        strict_budget_input_upper_tokens=5,
        registry=registry,
    )
    return app, keys, token, key.key_id


def _body(protocol: str, *, stream: bool) -> bytes:
    if protocol == "chat":
        body: dict[str, Any] = {
            "model": PAID,
            "messages": [{"role": "user", "content": "hello"}],
            "max_tokens": 2,
        }
        if stream:
            body["stream"] = True
            body["stream_options"] = {"include_usage": True}
    elif protocol == "messages":
        body = {
            "model": PAID,
            "messages": [{"role": "user", "content": "hello"}],
            "max_tokens": 2,
        }
        if stream:
            body["stream"] = True
    else:
        body = {"model": PAID, "input": "hello", "max_output_tokens": 2}
        if stream:
            body["stream"] = True
    return json.dumps(body).encode()


async def _post(app: Any, token: str, protocol: str, *, stream: bool) -> int:
    path = {"chat": CHAT, "messages": MESSAGES, "responses": RESPONSES}[protocol]
    headers = {"authorization": f"Bearer {token}", "content-type": "application/json"}
    async with httpx.AsyncClient(
        transport=StreamingASGITransport(app),
        base_url="http://proxy.test",
        timeout=None,
    ) as client:
        response = await client.post(path, content=_body(protocol, stream=stream), headers=headers)
        await response.aread()
    return response.status_code


@pytest.mark.asyncio
async def test_bg05_exact_counterexample_refuses_after_first_settlement() -> None:
    hits: list[str] = []
    app, keys, token, key_id = _gateway(hits)
    ledger: BudgetLedger = app.state.budget_ledger
    statuses = [await _post(app, token, "chat", stream=False) for _ in range(4)]
    # The accepted 03C-R snapshot answers 200 three times and settles zero.
    # The correction charges the 700-micro ceiling on the first response; the
    # remaining 300 micros cannot cover the next 700-micro reservation.
    assert statuses == [200, 402, 402, 402]
    assert hits == [PAID]
    event = ledger._conn.execute(
        "SELECT * FROM budget_events WHERE key_id = ? ORDER BY rowid", (key_id,)
    ).fetchone()
    assert event["model"] == PAID
    assert event["reported_model"] == FREE
    assert event["usd_micros"] == 700
    assert event["observed_usd"] == "0.0"
    assert event["charged_usd"] == "0.0007"
    assert event["settlement_source"] == "unverified_model_charged_ceiling"
    assert "final_model=paid" in event["pricing_basis"]
    assert ledger.reconcile(key_id, budget_micros=1000)["invariant_holds"] is True
    keys.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["chat", "messages", "responses"])
@pytest.mark.parametrize("stream", [False, True])
async def test_bg05_all_protocols_charge_pinned_ceiling(protocol: str, stream: bool) -> None:
    hits: list[str] = []
    app, keys, token, key_id = _gateway(hits, budget="0.010")
    ledger: BudgetLedger = app.state.budget_ledger
    assert await _post(app, token, protocol, stream=stream) == 200
    assert hits == [PAID]
    event = ledger._conn.execute(
        "SELECT * FROM budget_events WHERE key_id = ? ORDER BY rowid", (key_id,)
    ).fetchone()
    assert event["model"] == PAID
    assert event["reported_model"] == FREE
    assert event["usd_micros"] == 700
    assert event["settlement_source"] == "unverified_model_charged_ceiling"
    keys.close()


@pytest.mark.asyncio
async def test_bg05_verified_gateway_alias_uses_pinned_rates() -> None:
    hits: list[str] = []
    registry = Registry(
        {PAID: ModelInfo(id=PAID, provider="mock", context_window=1000, aliases=(ALIAS,))}
    )
    app, keys, token, key_id = _gateway(
        hits, budget="0.010", registry=registry, upstream_app=_alias_upstream(hits)
    )
    ledger: BudgetLedger = app.state.budget_ledger
    assert await _post(app, token, "chat", stream=False) == 200
    assert hits == [PAID]
    event = ledger._conn.execute(
        "SELECT * FROM budget_events WHERE key_id = ? ORDER BY rowid", (key_id,)
    ).fetchone()
    assert event["model"] == PAID
    assert event["reported_model"] == ALIAS
    assert event["usd_micros"] == 700
    assert event["settlement_source"] == "settled"
    assert ledger.reconcile(key_id)["pinned_settlement_events"] == 1
    keys.close()


def _alias_upstream(hits: list[str]) -> FastAPI:
    app = FastAPI()

    @app.post(CHAT)
    async def chat(request: Request) -> Response:
        body = json.loads(await request.body())
        hits.append(body.get("model"))
        return JSONResponse(
            {
                "id": "alias-bg05",
                "object": "chat.completion",
                "created": 0,
                "model": ALIAS,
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
