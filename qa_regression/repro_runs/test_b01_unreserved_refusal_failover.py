"""Temporary reproducer for reviewer P1: unreserved refusal failover."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

# Resolve helpers from this candidate tree; no original QA workspace path is
# hard-coded.  conftest.py has already placed candidate src/ and tests/ first.
QA_DIR = Path(__file__).resolve().parents[1]
if str(QA_DIR) not in sys.path:
    sys.path.insert(0, str(QA_DIR))

from helpers import reservation_rows  # noqa: E402
from mock_upstream import StreamingASGITransport  # noqa: E402
from test_active_routing import (  # noqa: E402
    CHEAP,
    STRONG,
    FakeStore,
    planning_body_of,
    post,
    registry,
)

from tamias import proxy  # noqa: E402
from tamias.keys import KeyStore  # noqa: E402
from tamias.pricing import ModelPrice, PriceSheet  # noqa: E402
from tamias.registry import ModelInfo  # noqa: E402
from tamias.router import RouterConfig  # noqa: E402


def refusing_upstream(sent: list[str]) -> FastAPI:
    app = FastAPI()

    @app.post("/v1/chat/completions")
    async def chat(request: Request) -> Response:
        body = json.loads(await request.body())
        sent.append(body.get("model"))
        if body.get("model") == STRONG:
            return JSONResponse(
                {"error": {"message": "rate limited"}},
                status_code=429,
                headers={"retry-after": "60"},
            )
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
                "usage": {"prompt_tokens": 11, "completion_tokens": 7000},
            }
        )

    return app


@pytest.mark.asyncio
async def test_refusal_failover_respects_the_new_model_sub_cap() -> None:
    sent: list[str] = []
    store = FakeStore()
    sheet = PriceSheet(
        date="2026-10-15",
        models={
            CHEAP: ModelPrice(input=0.5, output=1.0),
            STRONG: ModelPrice(input=1.0, output=2.0),
        },
    )
    caps = registry(
        ModelInfo(id=CHEAP, provider="test", context_window=8192, tools=True, quality=0.9),
        ModelInfo(id=STRONG, provider="test", context_window=8192, tools=True, quality=0.9),
    )
    keys = KeyStore(":memory:")
    try:
        key, token = keys.issue(
            label="alice",
            models=[STRONG, CHEAP],
            budget_usd="50.00",
            model_caps=[(CHEAP, "0.000001")],
        )
        app = proxy.create_app(
            "http://upstream.invalid",
            store,
            sheet,
            "active",
            config=RouterConfig(cheap_model=CHEAP, cheap_pool=(CHEAP,), min_gap=0),
            registry=caps,
            key_store=keys,
            transport=StreamingASGITransport(refusing_upstream(sent)),
        )

        direct = await post(
            app,
            json.dumps({"model": CHEAP, "messages": [{"role": "user", "content": "x"}]}).encode(),
            token,
        )
        failover = await post(app, planning_body_of(STRONG), token)

        ledger = app.state.budget_ledger
        print("DIRECT_STATUS", direct.status_code, direct.json())
        print("FAILOVER_STATUS", failover.status_code, failover.json())
        print("UPSTREAM_ATTEMPTS", sent)
        print("MODEL_USED", [row["model_used"] for row in store.rows])
        print("RESERVATIONS", reservation_rows(ledger, key.key_id))
        print("SPEND_CHEAP", ledger.spend_micros(key.key_id, None, CHEAP))
        print("SPEND_STRONG", ledger.spend_micros(key.key_id, None, STRONG))
        assert direct.status_code == 402
        # The corrected contract suppresses retry for a money-limited caller.
        # The original upstream 429 is an acceptable conservative answer; the
        # forbidden outcome is a second, unreserved billable attempt.
        assert failover.status_code in (402, 403, 429)
        assert sent == [STRONG], "the exhausted cheap cap must not be retried"
        assert all(row["model_used"] != CHEAP for row in store.rows)
        assert reservation_rows(ledger, key.key_id) == []
        assert ledger.spend_micros(key.key_id, None, CHEAP) == 0
    finally:
        keys.close()
