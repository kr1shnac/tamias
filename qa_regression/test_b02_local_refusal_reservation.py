"""B-02: a request proven never forwarded must not keep a money reservation."""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi import FastAPI
from helpers import (
    PAID,
    CountingTransport,
    FakeStore,
    build_app,
    chat_body,
    event_rows,
    messages_body,
    post_chat,
    post_messages,
    post_responses,
    reservation_rows,
    responses_body,
    strict_sheet,
)

from tamias.keys import KeyStore
from tamias.limits import LimitLedger
from tamias.providers import Credential, Provider, ProviderCatalogue
from tamias.registry import parse_registry


def _catalogue(*names: str) -> ProviderCatalogue:
    return ProviderCatalogue(
        providers={name: Provider(name=name, base_url=f"http://{name}.invalid") for name in names},
        credentials={name: Credential(f"{name}-secret") for name in names},
    )


def _strict_app(
    *, transport: CountingTransport, providers: ProviderCatalogue | None = None,
    limits: LimitLedger | None = None, registry: Any = None,
) -> tuple[FastAPI, KeyStore, str, str]:
    store = FakeStore()
    keys = KeyStore(":memory:")
    key, token = keys.issue(label="strict", models=[PAID], budget_usd="0.010")
    app = build_app(
        store,
        strict_sheet(),
        mode="off",
        transport=transport,
        key_store=keys,
        request_ceiling_usd="0.25",
        strict_budget=True,
        strict_budget_input_upper_tokens=4096,
        providers=providers,
        limits=limits,
        registry=registry,
    )
    return app, keys, token, key.key_id


def _assert_never_forwarded_without_hold(
    app: FastAPI, key_id: str, transport: CountingTransport
) -> None:
    ledger = app.state.budget_ledger
    assert transport.calls == [], "a locally refused request reached a provider"
    assert reservation_rows(ledger, key_id) == []
    assert event_rows(ledger, key_id) == []
    report = ledger.reconcile(key_id)
    assert report["reservation_count"] == 0
    assert report["reserved_micros"] == 0
    assert report["settled_micros"] == 0
    assert report["event_count"] == 0


@pytest.mark.asyncio
async def test_b02_chat_unknown_provider_leaves_no_hold() -> None:
    """Reproduces the documented P1 defect."""
    transport = CountingTransport(FastAPI())
    app, keys, token, key_id = _strict_app(
        transport=transport, providers=_catalogue("a", "b")
    )
    try:
        response = await post_chat(app, chat_body(PAID), token)
        assert response.status_code == 400
        assert "no configured provider serves" in response.json()["error"]["message"]
        _assert_never_forwarded_without_hold(app, key_id, transport)
    finally:
        keys.close()


@pytest.mark.asyncio
async def test_b02_messages_unknown_provider_leaves_no_hold() -> None:
    """Already-correct control: Messages checks support before reservation."""
    transport = CountingTransport(FastAPI())
    app, keys, token, key_id = _strict_app(
        transport=transport, providers=_catalogue("a", "b")
    )
    try:
        response = await post_messages(app, messages_body(PAID), token)
        assert response.status_code == 400
        _assert_never_forwarded_without_hold(app, key_id, transport)
    finally:
        keys.close()


@pytest.mark.asyncio
async def test_b02_responses_unknown_provider_leaves_no_hold() -> None:
    """Related P2: an unsupported/unroutable Responses request must not be charged."""
    transport = CountingTransport(FastAPI())
    app, keys, token, key_id = _strict_app(
        transport=transport, providers=_catalogue("a", "b")
    )
    try:
        response = await post_responses(app, responses_body(PAID), token)
        assert response.status_code == 400
        _assert_never_forwarded_without_hold(app, key_id, transport)
    finally:
        keys.close()


@pytest.mark.asyncio
async def test_b02_responses_unsupported_wire_leaves_no_hold() -> None:
    """A remembered wire refusal is local: it must not settle at the ceiling."""
    limits = LimitLedger(":memory:")
    limits.remember_wire_unsupported("a", "responses")
    transport = CountingTransport(FastAPI())
    registry = parse_registry(
        {
            "models": [
                {"id": PAID, "provider": "a", "context_window": 8192, "tools": True}
            ]
        }
    )
    app, keys, token, key_id = _strict_app(
        transport=transport, providers=_catalogue("a"), limits=limits, registry=registry
    )
    try:
        response = await post_responses(app, responses_body(PAID), token)
        assert response.status_code == 404
        _assert_never_forwarded_without_hold(app, key_id, transport)
    finally:
        keys.close()
        limits.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("post", "body"),
    [
        (post_chat, b"{not json"),
        (post_messages, b"{not json"),
        (post_responses, b"{not json"),
    ],
)
async def test_b02_locally_invalid_json_never_reserves(post: Any, body: bytes) -> None:
    """Already-correct control: invalid JSON is rejected before the budget gate."""
    transport = CountingTransport(FastAPI())
    app, keys, token, key_id = _strict_app(
        transport=transport, providers=_catalogue("a", "b")
    )
    try:
        response = await post(app, body, token)
        assert response.status_code == 400
        _assert_never_forwarded_without_hold(app, key_id, transport)
    finally:
        keys.close()


@pytest.mark.asyncio
async def test_b02_locally_invalid_body_object_never_reserves() -> None:
    """Already-correct control: a JSON array is not a request object."""
    transport = CountingTransport(FastAPI())
    app, keys, token, key_id = _strict_app(
        transport=transport, providers=_catalogue("a", "b")
    )
    try:
        response = await post_chat(app, json.dumps([1, 2, 3]).encode(), token)
        assert response.status_code == 400
        _assert_never_forwarded_without_hold(app, key_id, transport)
    finally:
        keys.close()
