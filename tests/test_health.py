"""GET /health is answered by tamias itself, in every mode.

A monitor polls this path every 30 s.  Without a local route it fell through to
the passthrough, which in multi-provider mode has no single upstream to relay
to: each probe became a 502 ``connect_error`` ledger row with path ``/health``.
The route here is local, unauthenticated, and writes no row.
"""

from __future__ import annotations

from typing import Any

import httpx

from tamias import __version__, proxy
from tamias.pricing import PriceSheet
from tamias.providers import Credential, Provider, ProviderCatalogue
from tamias.types import CostBreakdown, Decision, Usage

UPSTREAM_URL = "http://single-upstream.invalid"
AUTH_TOKEN = "s3cret-token"
PROVIDER_SECRET = "provider-secret-123"


class FakeStore:
    """Collects ledger rows with Store's signature."""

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
        self.rows.append({"status": status, **provenance})
        return len(self.rows)


class Recorder:
    """Remembers whether anything was relayed upstream."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(200, json={"ok": True})


def catalogue() -> ProviderCatalogue:
    return ProviderCatalogue(
        providers={
            "nvidia": Provider(
                name="nvidia",
                base_url="https://integrate.api.nvidia.com/v1",
                key_source=f"env:{PROVIDER_SECRET}",
            )
        },
        credentials={"nvidia": Credential(PROVIDER_SECRET)},
    )


def build(
    store: FakeStore,
    recorder: Recorder,
    *,
    providers: ProviderCatalogue | None = None,
    auth_token: str | None = None,
) -> Any:
    return proxy.create_app(
        UPSTREAM_URL,
        store,
        PriceSheet(date="2026-11-01", models={}),
        "shadow",
        providers=providers,
        auth_token=auth_token,
        transport=httpx.MockTransport(recorder),
    )


async def get(app: Any, path: str = "/health") -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://tamias.local") as client:
        return await client.get(path)


async def test_health_is_200_with_exact_json_keys():
    response = await get(build(FakeStore(), Recorder()))

    assert response.status_code == 200
    document = response.json()
    assert sorted(document) == ["status", "version"]
    assert document["status"] == "ok"
    assert document["version"] == __version__


async def test_health_writes_no_ledger_row_and_is_not_relayed():
    store = FakeStore()
    recorder = Recorder()
    app = build(store, recorder)

    # The catch-all still logs and relays another path, which is what makes the
    # assertions about /health meaningful.
    await get(app, "/v1/anything")
    assert len(store.rows) == 1
    assert len(recorder.requests) == 1

    await get(app)

    assert len(store.rows) == 1
    assert len(recorder.requests) == 1


async def test_health_works_without_a_catalogue():
    response = await get(build(FakeStore(), Recorder()))

    assert response.status_code == 200
    assert response.json()["status"] == "ok"


async def test_health_works_with_a_catalogue():
    response = await get(build(FakeStore(), Recorder(), providers=catalogue()))

    assert response.status_code == 200
    assert response.json()["status"] == "ok"


async def test_health_body_carries_no_secret_or_provider_detail():
    response = await get(
        build(FakeStore(), Recorder(), providers=catalogue(), auth_token=AUTH_TOKEN)
    )

    text = response.text
    assert AUTH_TOKEN not in text
    assert PROVIDER_SECRET not in text
    assert set(response.json()) == {"status", "version"}


async def test_an_authenticated_gateway_answers_health_without_a_token():
    app = build(FakeStore(), Recorder(), auth_token=AUTH_TOKEN)

    response = await get(app)

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": __version__}

    # The exemption is narrow: another path still demands the token.
    protected = await get(app, "/v1/models")
    assert protected.status_code == 401
