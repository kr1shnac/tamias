"""Permanent regressions for the Task 07E release blockers.

The original reproductions remain under ``release-review/repros`` as historical
evidence.  These tests keep the corrected contracts in the normal gate suite:
one reserved attempt, no pre-forward holds, cancellation-safe ownership,
wire-independent misroute policy, authenticated policy projects, and a refusal
to mix strict and legacy ledger modes through one key store.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from mock_upstream import StreamingASGITransport

from tamias import proxy, session
from tamias.budget import BudgetError
from tamias.keys import KeyStore
from tamias.misroute import MisroutePolicy
from tamias.pricing import ModelPrice, PriceSheet
from tamias.providers import Credential, Provider, ProviderCatalogue
from tamias.registry import ModelInfo, Registry
from tamias.router import RouterConfig
from tamias.types import CostBreakdown, Decision, Usage

PAID = "paid"
STRONG = "gpt-strong"
ALT = "gpt-alt"
CHEAP = "gpt-cheap"
JSON_HEADERS = {"content-type": "application/json"}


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
                "session_id": session_id,
                "model_requested": model_requested,
                "model_used": model_used,
                "status": status,
                "decision": decision,
                **provenance,
            }
        )
        return len(self.rows)


def _sheet() -> PriceSheet:
    return PriceSheet(
        date="2026-11-30",
        models={
            PAID: ModelPrice(
                input=1.0,
                output=2.0,
                cached_input=1.0,
                cache_write=0.0,
                cache_write_1h=0.0,
            ),
            CHEAP: ModelPrice(input=0.5, output=1.0),
            STRONG: ModelPrice(input=1.0, output=2.0),
            ALT: ModelPrice(input=1.5, output=3.0),
        },
    )


def _registry() -> Registry:
    return Registry(
        {
            STRONG: ModelInfo(id=STRONG, provider="test", context_window=8192, tools=True),
            CHEAP: ModelInfo(id=CHEAP, provider="test", context_window=8192, tools=True),
            ALT: ModelInfo(id=ALT, provider="test", context_window=8192, tools=True),
            PAID: ModelInfo(id=PAID, provider="test", context_window=8192, tools=True),
        }
    )


async def _post(
    app: FastAPI,
    path: str,
    body: dict[str, Any],
    token: str,
    *,
    extra_headers: dict[str, str] | None = None,
) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=StreamingASGITransport(app), base_url="http://proxy.test", timeout=None
    ) as client:
        return await client.post(
            path,
            content=json.dumps(body).encode(),
            headers={
                **JSON_HEADERS,
                "authorization": f"Bearer {token}",
                **(extra_headers or {}),
            },
        )


# --- B-02: local refusals must never reserve ---------------------------------


@pytest.mark.parametrize("strict", [False, True])
async def test_local_provider_refusal_never_creates_a_hold(strict: bool) -> None:
    catalogue = ProviderCatalogue(
        providers={
            "a": Provider(name="a", base_url="http://a.invalid"),
            "b": Provider(name="b", base_url="http://b.invalid"),
        },
        credentials={"a": Credential("a-secret"), "b": Credential("b-secret")},
    )
    keys = KeyStore(":memory:")
    try:
        key, token = keys.issue(label="strict", models=[PAID], budget_usd="0.010")
        app = proxy.create_app(
            "http://upstream.invalid",
            FakeStore(),
            _sheet(),
            "off",
            providers=catalogue,
            strict_budget=strict,
            strict_budget_input_upper_tokens=4096,
            key_store=keys,
        )
        response = await _post(
            app,
            "/v1/chat/completions",
            {"model": PAID, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 2},
            token,
        )
        report = app.state.budget_ledger.reconcile(key.key_id)
        assert response.status_code == 400
        assert report["reservation_count"] == 0
        assert report["reserved_micros"] == 0
        assert report["event_count"] == 0
    finally:
        keys.close()


async def test_malformed_body_never_creates_a_strict_hold() -> None:
    keys = KeyStore(":memory:")
    try:
        key, token = keys.issue(label="strict", models=[PAID], budget_usd="0.010")
        app = proxy.create_app(
            "http://upstream.invalid",
            FakeStore(),
            _sheet(),
            "off",
            registry=_registry(),
            key_store=keys,
            strict_budget=True,
            strict_budget_input_upper_tokens=4096,
            request_ceiling_usd="0.25",
        )
        async with httpx.AsyncClient(
            transport=StreamingASGITransport(app), base_url="http://proxy.test", timeout=None
        ) as client:
            response = await client.post(
                "/v1/chat/completions",
                content=b"{not json",
                headers={**JSON_HEADERS, "authorization": f"Bearer {token}"},
            )
        assert response.status_code == 400
        report = app.state.budget_ledger.reconcile(key.key_id)
        assert report["reservation_count"] == 0
        assert report["event_count"] == 0
    finally:
        keys.close()


async def test_responses_unsupported_wire_never_creates_a_strict_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keys = KeyStore(":memory:")
    try:
        key, token = keys.issue(label="strict", models=[PAID], budget_usd="0.010")
        app = proxy.create_app(
            "http://upstream.invalid",
            FakeStore(),
            _sheet(),
            "off",
            registry=_registry(),
            key_store=keys,
            strict_budget=True,
            strict_budget_input_upper_tokens=4096,
            request_ceiling_usd="0.25",
        )
        # The catalogue normally learns this from a provider's 404.  Setting the
        # remembered state directly isolates the admission-order contract.
        monkeypatch.setattr(
            app.state, "unsupported_wire", lambda model, wire: "a" if wire == "responses" else None
        )
        response = await _post(app, "/v1/responses", {"model": PAID, "input": "hi"}, token)
        report = app.state.budget_ledger.reconcile(key.key_id)
        assert response.status_code == 404
        assert report["reservation_count"] == 0
        assert report["reserved_micros"] == 0
        assert report["event_count"] == 0
    finally:
        keys.close()


# --- B-04: cancellation owns the exact hold ----------------------------------


class _BlockingTransport(httpx.AsyncBaseTransport):
    """An upstream connection that parks before returning any bytes."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.started.set()
        await self.release.wait()
        return httpx.Response(
            200,
            json={
                "id": "chat-1",
                "object": "chat.completion",
                "model": PAID,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2},
            },
        )


async def _cancel_when_upstream_starts(
    app: FastAPI, token: str, blocker: _BlockingTransport
) -> None:
    """Cancel the ASGI handler itself once the upstream connection is parked."""
    body = json.dumps(
        {
            "model": PAID,
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 2,
        }
    ).encode()
    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/chat/completions",
        "raw_path": b"/v1/chat/completions",
        "root_path": "",
        "query_string": b"",
        "headers": [
            (b"host", b"proxy.test"),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
            (b"authorization", f"Bearer {token}".encode()),
        ],
        "client": ("127.0.0.1", 1234),
        "server": ("proxy.test", 80),
    }

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        return None

    # Calling the ASGI app directly makes cancellation reach the request handler
    # itself; cancelling an HTTP client would only abandon the client's wait.
    task = asyncio.create_task(app(scope, receive, send))
    try:
        await asyncio.wait_for(blocker.started.wait(), timeout=2)
    except TimeoutError:
        detail = "upstream was never reached"
        if task.done():
            detail = f"request ended early: {task.exception()!r}"
        pytest.fail(detail)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_cancellation_before_forward_releases_the_exact_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keys = KeyStore(":memory:")
    try:
        key, token = keys.issue(label="strict", models=[PAID], budget_usd="1.00")
        blocker = _BlockingTransport()
        app = proxy.create_app(
            "http://upstream.invalid",
            FakeStore(),
            _sheet(),
            "off",
            registry=_registry(),
            key_store=keys,
            transport=blocker,
            strict_budget=True,
            strict_budget_input_upper_tokens=32,
            request_ceiling_usd="0.25",
        )
        # Park the test exactly between admission and the first upstream byte.
        # The production handler marks a request forwarded at that boundary; a
        # no-op here models a cancellation delivered before it runs.
        monkeypatch.setattr(proxy, "mark_request_forwarded", lambda: None)
        await _cancel_when_upstream_starts(app, token, blocker)
        report = app.state.budget_ledger.reconcile(key.key_id)
        assert report["reservation_count"] == 0
        assert report["reserved_micros"] == 0
        # A pre-forward cancellation bought nothing.  The zero-dollar
        # administrative resolution is logged for attribution, but no ceiling
        # is charged and no hold remains.
        assert report["event_count"] == 1
        assert report["charged_usd_exact"] == "0"
    finally:
        keys.close()


async def _wait_for_ledger_event(ledger: Any, key_id: str) -> dict[str, Any]:
    """The shield records after cancellation; give the writer a moment to land."""
    for _ in range(200):
        report = ledger.reconcile(key_id)
        if report["event_count"]:
            return report
        await asyncio.sleep(0.01)
    return ledger.reconcile(key_id)


async def test_cancellation_after_forward_settles_at_the_ceiling() -> None:
    keys = KeyStore(":memory:")
    try:
        key, token = keys.issue(label="strict", models=[PAID], budget_usd="1.00")
        blocker = _BlockingTransport()
        app = proxy.create_app(
            "http://upstream.invalid",
            FakeStore(),
            _sheet(),
            "off",
            registry=_registry(),
            key_store=keys,
            transport=blocker,
            strict_budget=True,
            strict_budget_input_upper_tokens=32,
            request_ceiling_usd="0.25",
        )
        await _cancel_when_upstream_starts(app, token, blocker)
        report = await _wait_for_ledger_event(app.state.budget_ledger, key.key_id)
        assert report["reservation_count"] == 0
        assert report["reserved_micros"] == 0
        # Bytes were sent, so the provider may have been billed.  The normal
        # cancellation row settles the pinned ceiling instead of releasing it.
        assert report["event_count"] == 1
        assert report["settled_micros"] > 0
        assert report["charged_usd_exact"] != "0"
    finally:
        keys.close()


# --- B-01: one reserved attempt on every wire --------------------------------


def _refusing_messages_upstream(sent: list[str]) -> FastAPI:
    upstream = FastAPI()

    @upstream.post("/v1/messages")
    async def messages(request: Request) -> Response:
        body = json.loads(await request.body())
        model = str(body.get("model"))
        sent.append(model)
        if model == CHEAP:
            return JSONResponse({"error": {"message": "rate limited"}}, status_code=429)
        return JSONResponse(
            {
                "id": "msg-ok",
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": [{"type": "text", "text": "ok"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 11, "output_tokens": 7},
            }
        )

    return upstream


async def test_limited_messages_key_gets_one_attempt_unlimited_still_fails_over() -> None:
    limited_sent: list[str] = []
    free_sent: list[str] = []
    limited_keys = KeyStore(":memory:")
    free_keys = KeyStore(":memory:")
    try:
        limited_key, limited_token = limited_keys.issue(
            label="limited", models=[ALT, STRONG, CHEAP], budget_usd="1.00"
        )
        _, free_token = free_keys.issue(label="free", models=[ALT, STRONG, CHEAP])
        config = RouterConfig(cheap_pool=(CHEAP, STRONG), min_gap=0)

        def build(keys: KeyStore, sent: list[str]) -> FastAPI:
            return proxy.create_app(
                "http://upstream.invalid",
                FakeStore(),
                _sheet(),
                "active",
                config=config,
                registry=_registry(),
                transport=StreamingASGITransport(_refusing_messages_upstream(sent)),
                key_store=keys,
                request_ceiling_usd="0.25",
                strict_budget_input_upper_tokens=4096,
            )

        limited_app = build(limited_keys, limited_sent)
        free_app = build(free_keys, free_sent)
        # ALT is the caller's model; CHEAP is the routing target.  A free key may
        # retry on STRONG, which differs from both, while a limited key may not.
        body = {**_messages_body(_easy_messages()), "model": ALT}
        limited = await _post(limited_app, "/v1/messages", body, limited_token)
        free = await _post(free_app, "/v1/messages", body, free_token)

        assert limited.status_code == 429
        assert limited_sent == [CHEAP]
        assert free.status_code == 200
        assert free_sent == [CHEAP, STRONG]
        report = limited_app.state.budget_ledger.reconcile(limited_key.key_id)
        assert report["reservation_count"] == 0
        assert report["event_count"] == 1
    finally:
        limited_keys.close()
        free_keys.close()


# --- B-06: the misroute policy is wire-independent ---------------------------


def _messages_body(messages: list[dict[str, Any]]) -> dict[str, Any]:
    return {"model": STRONG, "max_tokens": 32, "messages": messages}


def _easy_messages() -> list[dict[str, Any]]:
    return [
        {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "1", "name": "read", "input": {}}],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "1", "content": "file body"}
            ],
        },
    ]


def _failed_messages() -> list[dict[str, Any]]:
    return [
        {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "1", "name": "read", "input": {}}],
        },
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "1",
                    "content": "Traceback: ValueError: bad",
                }
            ],
        },
    ]


async def test_messages_wire_honours_the_misroute_policy() -> None:
    sent: list[str] = []

    async def messages(request: Request) -> Response:
        body = json.loads(await request.body())
        sent.append(str(body.get("model")))
        return JSONResponse(
            {
                "id": "msg-1",
                "type": "message",
                "role": "assistant",
                "model": body.get("model"),
                "content": [{"type": "text", "text": "ok"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 11, "output_tokens": 7},
            }
        )

    upstream = FastAPI()
    upstream.add_api_route("/v1/messages", messages, methods=["POST"])
    store = FakeStore()
    app = proxy.create_app(
        "http://upstream.invalid",
        store,
        _sheet(),
        "active",
        config=RouterConfig(cheap_model=CHEAP, min_gap=0),
        registry=_registry(),
        transport=StreamingASGITransport(upstream),
        misroute=MisroutePolicy(enabled=True, escalate_turns=3),
    )
    headers = {**JSON_HEADERS, session.SESSION_HEADER: "messages-session"}

    async def send(body: dict[str, Any]) -> httpx.Response:
        async with httpx.AsyncClient(
            transport=StreamingASGITransport(app), base_url="http://proxy.test", timeout=None
        ) as client:
            return await client.post(
                "/v1/messages", content=json.dumps(body).encode(), headers=headers
            )

    assert (await send(_messages_body(_easy_messages()))).status_code == 200
    assert sent[-1] == CHEAP
    assert (await send(_messages_body(_failed_messages()))).status_code == 200
    assert sent[-1] == STRONG
    for _ in range(3):
        assert (await send(_messages_body(_easy_messages()))).status_code == 200
        assert sent[-1] == STRONG
        assert "misroute escalation" in store.rows[-1]["decision"].reason
    assert (await send(_messages_body(_easy_messages()))).status_code == 200
    assert sent[-1] == CHEAP


async def test_a_chat_misroute_strike_holds_the_messages_wire() -> None:
    sent: list[str] = []

    async def chat(request: Request) -> Response:
        body = json.loads(await request.body())
        sent.append(str(body.get("model")))
        return JSONResponse(
            {
                "id": "chat-ok",
                "object": "chat.completion",
                "model": body.get("model"),
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 11, "completion_tokens": 7},
            }
        )

    async def messages(request: Request) -> Response:
        body = json.loads(await request.body())
        sent.append(str(body.get("model")))
        return JSONResponse(
            {
                "id": "msg-ok",
                "type": "message",
                "role": "assistant",
                "model": body.get("model"),
                "content": [{"type": "text", "text": "ok"}],
                "stop_reason": "end_turn",
                "usage": {"input_tokens": 11, "output_tokens": 7},
            }
        )

    upstream = FastAPI()
    upstream.add_api_route("/v1/chat/completions", chat, methods=["POST"])
    upstream.add_api_route("/v1/messages", messages, methods=["POST"])
    store = FakeStore()
    app = proxy.create_app(
        "http://upstream.invalid",
        store,
        _sheet(),
        "active",
        config=RouterConfig(cheap_model=CHEAP, min_gap=0),
        registry=_registry(),
        transport=StreamingASGITransport(upstream),
        misroute=MisroutePolicy(enabled=True, escalate_turns=3),
    )
    headers = {**JSON_HEADERS, session.SESSION_HEADER: "cross-wire-session"}

    async def send(path: str, body: dict[str, Any]) -> httpx.Response:
        async with httpx.AsyncClient(
            transport=StreamingASGITransport(app), base_url="http://proxy.test", timeout=None
        ) as client:
            return await client.post(
                path, content=json.dumps(body).encode(), headers=headers
            )

    easy_chat = {
        "model": STRONG,
        "messages": [
            {"role": "assistant", "tool_calls": [{"id": "1", "function": {"name": "read"}}]},
            {"role": "tool", "tool_call_id": "1", "content": "file body"},
        ],
        "max_tokens": 32,
    }
    failed_chat = {
        **easy_chat,
        "messages": [
            easy_chat["messages"][0],
            {"role": "tool", "tool_call_id": "1", "content": "Traceback: ValueError: bad"},
        ],
    }

    assert (await send("/v1/chat/completions", easy_chat)).status_code == 200
    assert sent[-1] == CHEAP
    assert (await send("/v1/chat/completions", failed_chat)).status_code == 200
    assert (await send("/v1/messages", _messages_body(_easy_messages()))).status_code == 200
    assert sent[-1] == STRONG
    assert "misroute escalation" in store.rows[-1]["decision"].reason


# --- B-11: policy authorization uses the key's project -----------------------


async def test_client_project_label_cannot_read_a_bound_policy(tmp_path: Path) -> None:
    pytest.importorskip("cryptography")
    from tamias import manifest as manifest_mod

    policy = {"version": "1", "use_case": {"name": "codefix"}}
    private, public = manifest_mod.generate_keypair()
    signed = manifest_mod.sign_manifest(policy, "acme", private, expires="2099-12-31T00:00:00Z")
    keys = KeyStore(str(tmp_path / "keys.db"))
    try:
        _, projectless = keys.issue(label="no-project")
        app = proxy.create_app(
            "http://upstream.invalid",
            FakeStore(),
            _sheet(),
            "off",
            key_store=keys,
            auth_token="shared-token",
            manifest=signed,
            manifest_key=public,
        )
        for headers in (
            {"authorization": f"Bearer {projectless}", "x-tamias-project": "acme"},
            {"authorization": f"Bearer {projectless}"},
            {"authorization": "Bearer shared-token", "x-tamias-project": "acme"},
        ):
            async with httpx.AsyncClient(
                transport=StreamingASGITransport(app), base_url="http://proxy.test"
            ) as client:
                assert (await client.get("/p/acme/policy", headers=headers)).status_code == 403
    finally:
        keys.close()


# --- P3: a cached ledger may not change mode ---------------------------------


def test_key_store_refuses_a_strict_legacy_mode_switch(tmp_path: Path) -> None:
    path = str(tmp_path / "keys.db")
    strict_store = KeyStore(path)
    try:
        strict_store.budget(strict=True)
    finally:
        strict_store.close()
    legacy_store = KeyStore(path)
    try:
        with pytest.raises(BudgetError, match="strict mode"):
            legacy_store.budget(strict=False)
    finally:
        legacy_store.close()
