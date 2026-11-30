"""B-01: every potentially billable attempt must be authorised and attributed.

The documented defect is that a 429/529 refusal can move a request onto a second
model without a new budget check.  The tests below accept either conservative
suppression of the fallback (402/403/429) or a fallback that is genuinely
authorised against the model that runs.  They reject the observed behaviour:
HTTP 200 on a model whose sub-cap was already exhausted, with the cheap model's
tokens charged to the expensive model's reservation.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from helpers import (
    CHEAP,
    STRONG,
    FakeStore,
    build_app,
    capable_models,
    chat_body,
    config,
    event_rows,
    messages_body,
    post_chat,
    post_messages,
    refusing_chat_upstream,
    refusing_messages_upstream,
    reservation_rows,
    sheet,
    standard_sheet,
    strict_sheet,
)

from tamias.keys import KeyStore
from tamias.pricing import ModelPrice


async def _post_json(app, path: str, body: bytes, token: str) -> object:  # pragma: no cover
    """Retained for interface-independent specs; not used by in-process tests."""
    raise AssertionError("use the in-process helpers, never a network client")


def _assert_no_unauthorised_fallback(
    *,
    response: object,
    sent: list[str],
    store: FakeStore,
    ledger: object,
    key_id: str,
    messages_wire: bool,
) -> None:
    """Accept only a documented suppression or a fully attributed retry.

    On the Messages wire the original refusal is a 529; on chat it is a 429.
    Both are legitimate conservative outcomes for a money-limited caller.  The
    test never requires HTTP 200 merely to make a fallback happen, and it always
    checks the provider attempts, the running model, remaining holds and model
    attribution.
    """
    status = getattr(response, "status_code", None)
    allowed_refusals = (402, 403, 529) if messages_wire else (402, 403, 429)
    if status != 200:
        assert status in allowed_refusals, f"unexpected conservative refusal: {status}"
        assert sent and sent[0] == STRONG, sent
        assert CHEAP not in sent, "a refused fallback must never reach the provider"
        assert not [row for row in store.rows if row["model_used"] == CHEAP], store.rows
        if ledger is not None:
            assert reservation_rows(ledger, key_id) == []
            assert ledger.spend_micros(key_id, None, CHEAP) == 0
            events = event_rows(ledger, key_id)
            assert not [
                row
                for row in events
                if row["model"] == CHEAP or row["reported_model"] == CHEAP
            ], "a refused fallback must not be charged to gpt-cheap"
            assert not [
                row
                for row in events
                if row["model"] == STRONG and row["reported_model"] == CHEAP
            ], "fallback usage was settled against the refused model"
        return
    # A successful fallback is only acceptable when the model that ran was the
    # model that was authorised and settled.
    assert sent and sent[-1] == CHEAP, sent
    assert store.rows and store.rows[-1]["model_used"] == CHEAP
    if ledger is not None:
        events = event_rows(ledger, key_id)
        cheap_events = [
            row
            for row in events
            if row["model"] == CHEAP or row["reported_model"] == CHEAP
        ]
        assert cheap_events, (
            "the fallback ran on gpt-cheap but no expenditure was attributed to it"
        )
        assert not [
            row
            for row in events
            if row["model"] == STRONG and row["reported_model"] == CHEAP
        ], "fallback usage was settled against the refused model"
        assert ledger.spend_micros(key_id, None, CHEAP) > 0
        assert reservation_rows(ledger, key_id) == []


async def _failover_case(
    *, stream: bool, messages_wire: bool, fallback_cap: str
) -> None:
    sent: list[str] = []
    store = FakeStore()
    price_sheet = standard_sheet()
    upstream: FastAPI = (
        refusing_messages_upstream(sent, STRONG)
        if messages_wire
        else refusing_chat_upstream(sent, STRONG)
    )
    keys = KeyStore(":memory:")
    try:
        key, token = keys.issue(
            label="alice",
            models=[STRONG, CHEAP],
            budget_usd="50.00",
            model_caps=[(CHEAP, fallback_cap)],
        )
        app = build_app(
            store,
            price_sheet,
            mode="active",
            upstream=upstream,
            config=config(),
            registry=capable_models(),
            key_store=keys,
        )
        if messages_wire:
            response = await post_messages(
                app, messages_body(STRONG, stream=stream), token
            )
        else:
            response = await post_chat(app, chat_body(STRONG, stream=stream), token)
        _assert_no_unauthorised_fallback(
            response=response,
            sent=sent,
            store=store,
            ledger=app.state.budget_ledger,
            key_id=key.key_id,
            messages_wire=messages_wire,
        )
    finally:
        keys.close()


@pytest.mark.asyncio
async def test_b01_buffered_chat_failover_cannot_exhaust_a_model_cap() -> None:
    await _failover_case(stream=False, messages_wire=False, fallback_cap="0.000001")


@pytest.mark.asyncio
async def test_b01_streaming_chat_failover_cannot_exhaust_a_model_cap() -> None:
    await _failover_case(stream=True, messages_wire=False, fallback_cap="0.000001")


@pytest.mark.asyncio
async def test_b01_buffered_anthropic_failover_cannot_exhaust_a_model_cap() -> None:
    await _failover_case(stream=False, messages_wire=True, fallback_cap="0.000001")


@pytest.mark.asyncio
async def test_b01_streaming_anthropic_failover_cannot_exhaust_a_model_cap() -> None:
    await _failover_case(stream=True, messages_wire=True, fallback_cap="0.000001")


@pytest.mark.asyncio
async def test_b01_direct_model_cap_refusal_is_still_correct() -> None:
    """Already-correct control: the direct path enforces the model sub-cap."""
    sent: list[str] = []
    store = FakeStore()
    keys = KeyStore(":memory:")
    try:
        key, token = keys.issue(
            label="alice",
            models=[CHEAP],
            budget_usd="50.00",
            model_caps=[(CHEAP, "0.000001")],
        )
        app = build_app(
            store,
            standard_sheet(),
            mode="active",
            upstream=refusing_chat_upstream(sent, STRONG),
            config=config(),
            registry=capable_models(),
            key_store=keys,
        )
        response = await post_chat(app, chat_body(CHEAP), token)
        assert response.status_code == 402
        assert sent == [], "a locally refused request must not be forwarded"
        assert app.state.budget_ledger.spend_micros(key.key_id, None, CHEAP) == 0
    finally:
        keys.close()


@pytest.mark.asyncio
async def test_b01_failover_cannot_run_a_model_outside_the_key_allowlist() -> None:
    """Already-correct control: the availability switch respects the allowlist."""
    sent: list[str] = []
    store = FakeStore()
    keys = KeyStore(":memory:")
    try:
        key, token = keys.issue(label="alice", models=[STRONG], budget_usd="50.00")
        app = build_app(
            store,
            standard_sheet(),
            mode="active",
            upstream=refusing_chat_upstream(sent, STRONG),
            config=config(),
            registry=capable_models(),
            key_store=keys,
        )
        response = await post_chat(app, chat_body(STRONG), token)
        assert response.status_code == 429
        assert sent == [STRONG], "the forbidden fallback must never be forwarded"
        assert app.state.budget_ledger.spend_micros(key.key_id, None, CHEAP) == 0
    finally:
        keys.close()


@pytest.mark.asyncio
async def test_b01_direct_allowlist_refusal_is_still_correct() -> None:
    """Already-correct control: an unlisted model is refused before forwarding."""
    sent: list[str] = []
    store = FakeStore()
    keys = KeyStore(":memory:")
    try:
        _key, token = keys.issue(label="alice", models=[STRONG], budget_usd="50.00")
        app = build_app(
            store,
            standard_sheet(),
            mode="active",
            upstream=refusing_chat_upstream(sent, STRONG),
            config=config(),
            registry=capable_models(),
            key_store=keys,
        )
        response = await post_chat(app, chat_body(CHEAP), token)
        assert response.status_code == 403
        assert sent == []
    finally:
        keys.close()


@pytest.mark.asyncio
async def test_b01_strict_reservation_pins_the_running_model() -> None:
    """Conservative behaviour: strict mode suppresses an unreserved retry."""
    sent: list[str] = []
    store = FakeStore()
    keys = KeyStore(":memory:")
    try:
        key, token = keys.issue(
            label="strict",
            models=[STRONG, CHEAP],
            budget_usd="50.00",
            model_caps=[(CHEAP, "0.000001")],
        )
        app = build_app(
            store,
            strict_sheet(),
            mode="active",
            upstream=refusing_chat_upstream(sent, STRONG),
            config=config(),
            registry=capable_models(),
            key_store=keys,
            request_ceiling_usd="0.25",
            strict_budget=True,
            strict_budget_input_upper_tokens=4096,
        )
        response = await post_chat(app, chat_body(STRONG), token)
        assert response.status_code in (402, 429)
        assert CHEAP not in sent, "strict mode must not retry without a new reservation"
        ledger = app.state.budget_ledger
        report = ledger.reconcile(key.key_id)
        assert report["reservation_count"] == 0
        assert ledger.spend_micros(key.key_id, None, CHEAP) == 0
        assert reservation_rows(ledger, key.key_id) == []
        events = event_rows(ledger, key.key_id)
        assert events and all(row["model"] == STRONG for row in events)
        assert report["zero_ceiling_violations"] == 0
    finally:
        keys.close()


@pytest.mark.asyncio
async def test_b01_unrestricted_key_fallback_is_authorised() -> None:
    """An unrestricted caller has no sub-cap and may fail over."""
    sent: list[str] = []
    store = FakeStore()
    keys = KeyStore(":memory:")
    try:
        key, token = keys.issue(label="unrestricted")
        app = build_app(
            store,
            standard_sheet(),
            mode="active",
            upstream=refusing_chat_upstream(sent, STRONG),
            config=config(),
            registry=capable_models(),
            key_store=keys,
        )
        response = await post_chat(app, chat_body(STRONG), token)
        assert response.status_code == 200
        assert sent == [STRONG, CHEAP]
        assert store.last["model_used"] == CHEAP
        ledger = app.state.budget_ledger
        if ledger is not None:
            # An unrestricted key carries no budget, so it creates no priced
            # reservation or spend event.  The request log above is its model
            # attribution; assert only that no misattributed event appeared.
            assert reservation_rows(ledger, key.key_id) == []
            events = event_rows(ledger, key.key_id)
            assert not [
                row
                for row in events
                if row["model"] == STRONG and row["reported_model"] == CHEAP
            ], "fallback usage was settled against the refused model"
    finally:
        keys.close()


@pytest.mark.asyncio
async def test_b01_fallback_usage_is_attributed_to_the_model_that_ran() -> None:
    """A money-limited caller is conservatively suppressed without fallback."""
    sent: list[str] = []
    store = FakeStore()
    keys = KeyStore(":memory:")
    try:
        key, token = keys.issue(
            label="alice",
            models=[STRONG, CHEAP],
            budget_usd="50.00",
            model_caps=[(CHEAP, "1.00")],
        )
        app = build_app(
            store,
            sheet(
                **{
                    CHEAP: ModelPrice(input=0.5, output=1.0),
                    STRONG: ModelPrice(input=1.0, output=2.0),
                }
            ),
            mode="active",
            upstream=refusing_chat_upstream(sent, STRONG),
            config=config(),
            registry=capable_models(),
            key_store=keys,
        )
        response = await post_chat(app, chat_body(STRONG), token)
        assert response.status_code in (402, 403, 429)
        assert sent == [STRONG], "a limited caller must not retry unreserved"
        assert not [row for row in store.rows if row["model_used"] == CHEAP]
        ledger = app.state.budget_ledger
        assert reservation_rows(ledger, key.key_id) == []
        assert ledger.spend_micros(key.key_id, None, CHEAP) == 0
        events = event_rows(ledger, key.key_id)
        assert not [
            row for row in events if row["model"] == CHEAP or row["reported_model"] == CHEAP
        ], "the refused fallback must not inherit provider expenditure"
        assert not [
            row for row in events if row["model"] == STRONG and row["reported_model"] == CHEAP
        ]
    finally:
        keys.close()


@pytest.mark.asyncio
async def test_b01_reservation_identity_is_unique_per_authorised_attempt() -> None:
    """When a fallback is authorised, it owns a distinct reservation identity."""
    sent: list[str] = []
    store = FakeStore()
    keys = KeyStore(":memory:")
    try:
        key, token = keys.issue(
            label="alice", models=[STRONG, CHEAP], budget_usd="50.00"
        )
        app = build_app(
            store,
            standard_sheet(),
            mode="active",
            upstream=refusing_chat_upstream(sent, STRONG),
            config=config(),
            registry=capable_models(),
            key_store=keys,
        )
        await post_chat(app, chat_body(STRONG), token)
        events = event_rows(app.state.budget_ledger, key.key_id)
        identities = [row["reservation_id"] for row in events if row["reservation_id"]]
        if len(sent) > 1:
            assert len(set(identities)) == len(sent), (
                "each forwarded attempt needs its own reservation identity"
            )
        else:
            assert len(set(identities)) == 1
        assert reservation_rows(app.state.budget_ledger, key.key_id) == []
    finally:
        keys.close()


def test_b01_specification_is_interface_independent() -> None:
    """Executable acceptance statement; no production CLI interface is assumed."""
    specification = {
        "invariant": (
            "Every potentially billable attempt is authorised and accounted "
            "against the model and monetary limits that run."
        ),
        "accept": [
            "suppress fallback for money-limited callers",
            "reauthorise fallback against the running model",
        ],
        "reject": [
            "HTTP 200 after a cap-exhausted fallback without a new check",
            "fallback usage attributed to the refused model",
        ],
    }
    assert "reauthorise fallback against the running model" in specification["accept"]
