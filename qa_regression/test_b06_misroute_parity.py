"""B-06: --misroute-penalty must apply to every supported completion wire.

The flag is accepted by the CLI and wired into ``create_app``'s chat route.
``/v1/messages`` keeps a separate session record and never sees the policy, so
an identical tool-error sequence escalates on Chat but not on Messages.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from helpers import (
    CHEAP,
    STRONG,
    FakeStore,
    build_app,
    capable_models,
    config,
    post_chat,
    post_messages,
    standard_sheet,
)

from tamias.misroute import MisroutePolicy

SESSION_HEADER = "x-tamias-session"
SESSION_ID = "b06-session"

CHAT_EASY = [
    {"role": "assistant", "tool_calls": [{"id": "1", "function": {"name": "read"}}]},
    {"role": "tool", "tool_call_id": "1", "content": "file body"},
]
CHAT_ERROR = [
    {"role": "assistant", "tool_calls": [{"id": "1", "function": {"name": "read"}}]},
    {"role": "tool", "tool_call_id": "1", "content": "Traceback: ValueError: bad"},
]


def anthropic_turn(text: str) -> list[dict[str, Any]]:
    return [
        {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "1", "name": "read", "input": {}}],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "1", "content": text}
            ],
        },
    ]


def recording_upstream() -> tuple[FastAPI, list[str]]:
    app = FastAPI()
    sent: list[str] = []

    @app.post("/v1/chat/completions")
    async def chat(request: Request) -> Response:
        body = json.loads(await request.body())
        sent.append(str(body.get("model")))
        return JSONResponse(
            {
                "id": "chat-1",
                "object": "chat.completion",
                "model": body.get("model"),
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "hi"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 11, "completion_tokens": 7},
            }
        )

    @app.post("/v1/messages")
    async def messages(request: Request) -> Response:
        body = json.loads(await request.body())
        sent.append(str(body.get("model")))
        return JSONResponse(
            {
                "id": "msg-1",
                "type": "message",
                "role": "assistant",
                "model": body.get("model"),
                "content": [{"type": "text", "text": "hi"}],
                "stop_reason": "end_turn",
                "usage": {
                    "input_tokens": 11,
                    "output_tokens": 7,
                    "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 0,
                },
            }
        )

    return app, sent


def _app() -> tuple[FastAPI, FakeStore, list[str]]:
    upstream, sent = recording_upstream()
    store = FakeStore()
    app = build_app(
        store,
        standard_sheet(),
        mode="active",
        upstream=upstream,
        config=config(),
        registry=capable_models(),
        misroute=MisroutePolicy(enabled=True, escalate_turns=3),
    )
    return app, store, sent


async def _chat_sequence(app: FastAPI, messages: list[dict[str, Any]]) -> Any:
    return await post_chat(
        app,
        json.dumps({"model": STRONG, "messages": messages}).encode(),
        **{SESSION_HEADER: SESSION_ID},
    )


async def _messages_sequence(app: FastAPI, messages: list[dict[str, Any]]) -> Any:
    return await post_messages(
        app,
        json.dumps(
            {"model": STRONG, "max_tokens": 64, "messages": messages}
        ).encode(),
        **{SESSION_HEADER: SESSION_ID},
    )


@pytest.mark.asyncio
async def test_b06_chat_escalation_is_the_parity_reference() -> None:
    """Already-correct control: the flag works on the Chat wire."""
    app, store, sent = _app()
    assert (await _chat_sequence(app, CHAT_EASY)).status_code == 200
    assert sent[-1] == CHEAP
    assert (await _chat_sequence(app, CHAT_ERROR)).status_code == 200
    assert sent[-1] == STRONG
    for _ in range(3):
        assert (await _chat_sequence(app, CHAT_EASY)).status_code == 200
        assert sent[-1] == STRONG
        assert "misroute escalation" in store.last["decision"].reason


@pytest.mark.asyncio
async def test_b06_messages_honours_the_same_misroute_policy() -> None:
    """Reproduces B-06: identical sequence, no escalation on Messages."""
    app, _store, sent = _app()
    assert (await _messages_sequence(app, anthropic_turn("file body"))).status_code == 200
    assert sent[-1] == CHEAP
    error_response = await _messages_sequence(app, anthropic_turn("Traceback: ValueError"))
    assert error_response.status_code == 200
    assert sent[-1] == STRONG
    for turn in range(3):
        assert (
            await _messages_sequence(app, anthropic_turn("file body"))
        ).status_code == 200
        assert sent[-1] == STRONG, f"turn {turn} escaped the escalation on /v1/messages"


@pytest.mark.asyncio
async def test_b06_messages_escalation_reason_is_visible_in_the_log() -> None:
    app, store, _sent = _app()
    await _messages_sequence(app, anthropic_turn("file body"))
    await _messages_sequence(app, anthropic_turn("Traceback: ValueError"))
    await _messages_sequence(app, anthropic_turn("file body"))
    assert "misroute escalation" in store.last["decision"].reason


@pytest.mark.asyncio
async def test_b06_policy_is_inert_when_not_enabled_on_either_wire() -> None:
    """Control: no strikes when the policy is off."""
    for post, turn in ((_chat_sequence, CHAT_EASY), (_messages_sequence, anthropic_turn("ok"))):
        upstream, sent = recording_upstream()
        app = build_app(
            FakeStore(),
            standard_sheet(),
            mode="active",
            upstream=upstream,
            config=config(),
            registry=capable_models(),
            misroute=MisroutePolicy(enabled=False, escalate_turns=3),
        )
        assert (await post(app, turn)).status_code == 200
        assert sent[-1] == CHEAP
