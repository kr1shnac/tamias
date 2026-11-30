"""Shared helpers for the independent Task 07E-QA regression suite.

Everything is in-process.  The only upstream is a FastAPI app served through
``tamias.demo_upstream.StreamingASGITransport``; no provider credential is used
and no socket is opened.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from mock_anthropic_upstream import sse as anthropic_sse
from mock_upstream import StreamingASGITransport

from tamias import proxy
from tamias.demo_upstream import sse as openai_sse
from tamias.pricing import ModelPrice, PriceSheet
from tamias.registry import ModelInfo, parse_registry
from tamias.router import RouterConfig
from tamias.types import CostBreakdown, Decision, Usage

UPSTREAM_URL = "http://upstream.invalid"
CHEAP = "gpt-cheap"
STRONG = "gpt-strong"
PAID = "paid-model"

JSON_HEADERS = {"content-type": "application/json"}
ANTHROPIC_HEADERS = {
    "content-type": "application/json",
    "x-api-key": "sk-ant-mock-key",
    "anthropic-version": "2023-06-01",
}


class FakeStore:
    """The request-log interface, collecting rows in memory."""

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
                "ts": ts,
                "session_id": session_id,
                "model_requested": model_requested,
                "model_used": model_used,
                "usage": usage,
                "cost": cost,
                "latency_ms": latency_ms,
                "status": status,
                "decision": decision,
                **provenance,
            }
        )
        return len(self.rows)

    @property
    def last(self) -> dict[str, Any]:
        assert self.rows, "expected a logged row"
        return self.rows[-1]


def sheet(**models: ModelPrice) -> PriceSheet:
    return PriceSheet(date="2026-11-30", models=models)


def standard_sheet() -> PriceSheet:
    return sheet(
        **{
            CHEAP: ModelPrice(input=0.5, output=1.0),
            STRONG: ModelPrice(input=1.0, output=2.0),
            PAID: ModelPrice(input=1.0, output=2.0),
        }
    )


def strict_sheet() -> PriceSheet:
    """Fully quoted rates needed by the strict-budget ceiling calculation."""
    return sheet(
        **{
            name: ModelPrice(
                input=1.0,
                output=2.0,
                cached_input=1.0,
                cache_write=0.0,
                cache_write_1h=0.0,
            )
            for name in (CHEAP, STRONG, PAID)
        }
    )


def registry(*entries: ModelInfo) -> Any:
    """Build a real Registry through the production parser."""
    raw_models: list[dict[str, Any]] = []
    for entry in entries:
        item: dict[str, Any] = {
            "id": entry.id,
            "provider": entry.provider,
            "context_window": entry.context_window,
            "tools": entry.tools,
            "reasoning": entry.reasoning,
            "efforts": list(entry.efforts),
        }
        if entry.quality is not None:
            item["quality"] = entry.quality
        raw_models.append(item)
    return parse_registry({"models": raw_models})


def capable_models() -> Any:
    return registry(
        ModelInfo(id=CHEAP, provider="test", context_window=8192, tools=True, quality=0.9),
        ModelInfo(id=STRONG, provider="test", context_window=8192, tools=True, quality=0.9),
        ModelInfo(id=PAID, provider="test", context_window=8192, tools=True, quality=0.9),
    )


def config(**extra: Any) -> RouterConfig:
    return RouterConfig(cheap_model=CHEAP, min_gap=0, **extra)


def build_app(
    store: FakeStore,
    price_sheet: PriceSheet,
    *,
    mode: str = "shadow",
    upstream: FastAPI | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    **extra: Any,
) -> FastAPI:
    if transport is None:
        transport = StreamingASGITransport(upstream or FastAPI())
    return proxy.create_app(
        UPSTREAM_URL,
        store,
        price_sheet,
        mode,
        transport=transport,
        **extra,
    )


class CountingTransport(StreamingASGITransport):
    """ASGI transport that records every request the proxy tried to forward."""

    def __init__(self, app: FastAPI) -> None:
        super().__init__(app)
        self.calls: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        return await super().handle_async_request(request)


def as_client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=StreamingASGITransport(app), base_url="http://proxy.test", timeout=None
    )


async def post_chat(
    app: FastAPI, raw: bytes, token: str | None = None, **headers: str
) -> httpx.Response:
    all_headers = dict(JSON_HEADERS)
    if token is not None:
        all_headers["authorization"] = f"Bearer {token}"
    all_headers.update(headers)
    async with as_client(app) as client:
        return await client.post("/v1/chat/completions", content=raw, headers=all_headers)


async def post_messages(
    app: FastAPI, raw: bytes, token: str | None = None, **headers: str
) -> httpx.Response:
    all_headers = dict(ANTHROPIC_HEADERS)
    if token is not None:
        all_headers["authorization"] = f"Bearer {token}"
    all_headers.update(headers)
    async with as_client(app) as client:
        return await client.post("/v1/messages", content=raw, headers=all_headers)


async def post_responses(
    app: FastAPI, raw: bytes, token: str | None = None, **headers: str
) -> httpx.Response:
    all_headers = dict(JSON_HEADERS)
    if token is not None:
        all_headers["authorization"] = f"Bearer {token}"
    all_headers.update(headers)
    async with as_client(app) as client:
        return await client.post("/v1/responses", content=raw, headers=all_headers)


def chat_body(
    model: str,
    *,
    stream: bool = False,
    messages: list[dict[str, Any]] | None = None,
) -> bytes:
    return json.dumps(
        {
            "model": model,
            "messages": messages or [{"role": "user", "content": "plan the work"}],
            "max_tokens": 64,
            "stream": stream,
        }
    ).encode()


def messages_body(
    model: str, *, stream: bool = False, messages: list[dict[str, Any]] | None = None
) -> bytes:
    return json.dumps(
        {
            "model": model,
            "max_tokens": 64,
            "messages": messages or [{"role": "user", "content": "plan the work"}],
            "stream": stream,
        }
    ).encode()


def responses_body(model: str, *, stream: bool = False) -> bytes:
    return json.dumps(
        {
            "model": model,
            "input": "plan the work",
            "max_output_tokens": 64,
            "stream": stream,
        }
    ).encode()


def refusing_chat_upstream(sent: list[str], refused: str) -> FastAPI:
    """429 one model; serve the other in either buffered or SSE form."""
    app = FastAPI()

    @app.post("/v1/chat/completions")
    async def chat(request: Request) -> Response:
        body = json.loads(await request.body())
        model = body.get("model")
        sent.append(str(model))
        if model == refused:
            return JSONResponse(
                {"error": {"message": "rate limited"}},
                status_code=429,
                headers={"retry-after": "60"},
            )
        if body.get("stream"):
            usage = {"prompt_tokens": 11, "completion_tokens": 7000, "total_tokens": 7011}

            async def frames() -> AsyncIterator[bytes]:
                base = {"id": "chat-1", "object": "chat.completion.chunk", "model": model}
                first = dict(base)
                first["choices"] = [
                    {"index": 0, "delta": {"content": "hi"}, "finish_reason": None}
                ]
                yield openai_sse(first)
                final = dict(base)
                final["choices"] = [{"index": 0, "delta": {}, "finish_reason": "stop"}]
                yield openai_sse(final)
                usage_chunk = dict(base)
                usage_chunk["choices"] = []
                usage_chunk["usage"] = usage
                yield openai_sse(usage_chunk)
                yield b"data: [DONE]\n\n"

            return StreamingResponse(frames(), media_type="text/event-stream")
        return JSONResponse(
            {
                "id": "chat-1",
                "object": "chat.completion",
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "hi"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 11, "completion_tokens": 7000},
            }
        )

    return app


def refusing_messages_upstream(sent: list[str], refused: str) -> FastAPI:
    """Overload one Messages model and serve the other (buffered or SSE)."""
    app = FastAPI()

    @app.post("/v1/messages")
    async def messages(request: Request) -> Response:
        body = json.loads(await request.body())
        model = body.get("model")
        sent.append(str(model))
        if model == refused:
            return JSONResponse(
                {"type": "error", "error": {"type": "overloaded_error", "message": "busy"}},
                status_code=529,
            )
        usage = {
            "input_tokens": 11,
            "output_tokens": 7000,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
        }
        if body.get("stream"):
            async def frames() -> AsyncIterator[bytes]:
                yield anthropic_sse(
                    "message_start",
                    {
                        "type": "message_start",
                        "message": {
                            "id": "msg-1",
                            "type": "message",
                            "role": "assistant",
                            "model": model,
                            "content": [],
                            "usage": dict(usage),
                        },
                    },
                )
                yield anthropic_sse(
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "text_delta", "text": "hi"},
                    },
                )
                yield anthropic_sse(
                    "message_delta",
                    {
                        "type": "message_delta",
                        "delta": {"stop_reason": "end_turn"},
                        "usage": {"output_tokens": 7000},
                    },
                )
                yield anthropic_sse("message_stop", {"type": "message_stop"})

            return StreamingResponse(frames(), media_type="text/event-stream")
        return JSONResponse(
            {
                "id": "msg-1",
                "type": "message",
                "role": "assistant",
                "model": model,
                "content": [{"type": "text", "text": "hi"}],
                "stop_reason": "end_turn",
                "usage": usage,
            }
        )

    return app


def reservation_rows(ledger: Any, key_id: str) -> list[dict[str, Any]]:
    """Raw outstanding reservations, including their exact identity."""
    with ledger._lock:
        rows = ledger._conn.execute(
            "SELECT reservation_id, model, ceiling_micros, token_estimate, pricing_basis "
            "FROM budget_reservations WHERE key_id = ? ORDER BY reservation_id",
            (key_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def event_rows(ledger: Any, key_id: str) -> list[dict[str, Any]]:
    with ledger._lock:
        rows = ledger._conn.execute(
            "SELECT event_id, key_id, model, usd_micros, ceiling_micros, reservation_id, "
            "reported_model, settlement_source, charged_usd, observed_usd "
            "FROM budget_events WHERE key_id = ? ORDER BY event_id",
            (key_id,),
        ).fetchall()
    return [dict(row) for row in rows]
