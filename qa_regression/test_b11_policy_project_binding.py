"""B-11: a client must not relabel itself into another project's policy.

A shared gateway token or a projectless key may not choose a project with a
header or a ``/p/<project>/`` prefix.  The key's bound project is authoritative.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from mock_upstream import StreamingASGITransport

pytest.importorskip("cryptography")

from helpers import FakeStore  # noqa: E402

from tamias import manifest as manifest_mod  # noqa: E402
from tamias import proxy  # noqa: E402
from tamias.keys import KeyStore  # noqa: E402
from tamias.pricing import ModelPrice, PriceSheet  # noqa: E402

POLICY = {"version": "1", "use_case": {"name": "codefix"}}
EXPIRES = "2099-12-31T00:00:00Z"


def _signed_with_keypair() -> tuple[dict[str, Any], Any, Any]:
    private, public = manifest_mod.generate_keypair()
    signed = manifest_mod.sign_manifest(POLICY, "acme", private, expires=EXPIRES)
    return signed, private, public


def _upstream() -> FastAPI:
    app = FastAPI()

    @app.api_route("/{path:path}", methods=["GET", "POST"])
    async def catch_all(path: str) -> JSONResponse:  # pragma: no cover - never reached
        return JSONResponse({"ok": True, "path": path})

    return app


def _app(
    signed: dict[str, Any],
    public: Any,
    *,
    tmp_path: Path,
    key_project: str | None,
    shared_token: str | None = None,
) -> tuple[FastAPI, KeyStore | None, str]:
    keys = None
    if shared_token is not None:
        token = shared_token
    else:
        keys = KeyStore(str(tmp_path / "keys.db"))
        _key, token = keys.issue(label="alice", project=key_project)
    app = proxy.create_app(
        "http://upstream.invalid",
        FakeStore(),
        PriceSheet(date="2026-11-30", models={"m": ModelPrice(input=1.0, output=2.0)}),
        "off",
        transport=StreamingASGITransport(_upstream()),
        key_store=keys,
        auth_token=shared_token,
        manifest=signed,
        manifest_key=public,
    )
    return app, keys, token


async def _get(
    app: FastAPI,
    token: str,
    path: str = "/policy",
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    all_headers = {"authorization": f"Bearer {token}", **(headers or {})}
    async with httpx.AsyncClient(
        transport=StreamingASGITransport(app), base_url="http://proxy.test", timeout=None
    ) as client:
        return await client.get(path, headers=all_headers)


@pytest.mark.asyncio
async def test_b11_shared_token_cannot_claim_a_project_by_header(
    tmp_path: Path,
) -> None:
    """Reproduces B-11: the shared token is projectless but the header is trusted."""
    signed, _private, public = _signed_with_keypair()
    app, keys, token = _app(
        signed, public, tmp_path=tmp_path, key_project=None, shared_token="shared"
    )
    try:
        response = await _get(app, token, headers={"x-tamias-project": "acme"})
        assert response.status_code == 403
    finally:
        if keys is not None:
            keys.close()


@pytest.mark.asyncio
async def test_b11_projectless_key_cannot_claim_a_project_by_path(
    tmp_path: Path,
) -> None:
    signed, _private, public = _signed_with_keypair()
    app, keys, token = _app(
        signed, public, tmp_path=tmp_path, key_project=None
    )
    try:
        response = await _get(app, token, path="/p/acme/policy")
        assert response.status_code == 403
    finally:
        if keys is not None:
            keys.close()


@pytest.mark.asyncio
async def test_b11_bound_key_project_overrides_a_conflicting_header(
    tmp_path: Path,
) -> None:
    signed, _private, public = _signed_with_keypair()
    app, keys, token = _app(
        signed, public, tmp_path=tmp_path, key_project="other"
    )
    try:
        response = await _get(app, token, headers={"x-tamias-project": "acme"})
        assert response.status_code == 403
    finally:
        if keys is not None:
            keys.close()


@pytest.mark.asyncio
async def test_b11_matching_bound_key_is_allowed(tmp_path: Path) -> None:
    """Control: a key genuinely bound to the manifest project is served."""
    signed, _private, public = _signed_with_keypair()
    app, keys, token = _app(
        signed, public, tmp_path=tmp_path, key_project="acme"
    )
    try:
        response = await _get(app, token)
        assert response.status_code == 200
        assert response.json()["project"] == "acme"
    finally:
        if keys is not None:
            keys.close()
