"""Temporary reproducer for reviewer P1: strict hold leak on local refusal."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import httpx
import pytest

# Resolve helpers from this candidate tree; no original QA workspace path is
# hard-coded.  conftest.py has already placed candidate src/ and tests/ first.
CANDIDATE_TESTS = Path(__file__).resolve().parents[2] / "tests"
if str(CANDIDATE_TESTS) not in sys.path:
    sys.path.insert(0, str(CANDIDATE_TESTS))

from mock_upstream import StreamingASGITransport  # noqa: E402
from test_budgetguard import FakeStore  # noqa: E402

from tamias import proxy  # noqa: E402
from tamias.keys import KeyStore  # noqa: E402
from tamias.pricing import ModelPrice, PriceSheet  # noqa: E402
from tamias.providers import Credential, Provider, ProviderCatalogue  # noqa: E402

PAID = "paid"


def failing_upstream():
    from fastapi import FastAPI

    return FastAPI()


@pytest.mark.asyncio
async def test_strict_local_provider_refusal_leaves_no_hold() -> None:
    sheet = PriceSheet(
        date="2026-11-28",
        models={
            PAID: ModelPrice(
                input=1.0,
                output=2.0,
                cached_input=1.0,
                cache_write=0.0,
                cache_write_1h=0.0,
            )
        },
    )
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
            sheet,
            "off",
            providers=catalogue,
            transport=StreamingASGITransport(failing_upstream()),
            key_store=keys,
            request_ceiling_usd="0.25",
            strict_budget=True,
            strict_budget_input_upper_tokens=4096,
        )
        async with httpx.AsyncClient(
            transport=StreamingASGITransport(app), base_url="http://proxy.test"
        ) as client:
            response = await client.post(
                "/v1/chat/completions",
                content=json.dumps(
                    {
                        "model": PAID,
                        "messages": [{"role": "user", "content": "hi"}],
                        "max_tokens": 2,
                    }
                ),
                headers={"content-type": "application/json", "authorization": f"Bearer {token}"},
            )
        report = app.state.budget_ledger.reconcile(key.key_id)
        print("STATUS", response.status_code, response.json())
        print("RESERVATIONS", report["reservation_count"], report["reserved_micros"])
        print("EVENTS", report["event_count"])
        assert report["reservation_count"] == 0
    finally:
        keys.close()
