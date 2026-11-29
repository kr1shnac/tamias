"""Metered relay for the OpenAI Responses API.

The Responses route deliberately never asks the router to rewrite a model.  It
only relays requests and records the usage reported by the API.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Callable, Mapping
from datetime import UTC, datetime
from typing import Any, Protocol

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from tamias import pricing, router, session
from tamias import providers as providers_mod
from tamias import sse as sse_module
from tamias.budget import mark_request_forwarded, release_unforwarded_reservation
from tamias.pricing import PriceSheet
from tamias.types import CostBreakdown, Decision, Usage
from tamias.upstream import (
    CLIENT_DISCONNECT,
    DEFAULT_FIRST_CHUNK_TIMEOUT_SECONDS,
    DEFAULT_STREAM_IDLE_TIMEOUT_SECONDS,
    SETUP,
    STREAM,
    TrackedStreamingResponse,
    UpstreamFailure,
    classify_http_error,
    first_chunk,
    shielded,
    stream_failure,
    timed_chunks,
)
from tamias.upstream import send as upstream_send

logger = logging.getLogger("tamias.responses")

RESPONSES_PATH = "/v1/responses"
SESSION_HEADER = session.SESSION_HEADER
UNKNOWN_MODEL = "unknown"

HOP_BY_HOP = frozenset(
    {
        "connection",
        "content-length",
        "host",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)

# Headers describing the byte stream the upstream produced. httpx has already
# decoded it, so forwarding these would tell the client to decode again -- a
# client that honours `content-encoding: gzip` then gunzips plain text and
# fails the read, which surfaces as a connection error rather than a 502.
DECODED_BODY_HEADERS = frozenset({"content-encoding"})
PROJECT_HEADER = "x-tamias-project"
DROPPED_REQUEST_HEADERS = HOP_BY_HOP | {
    "accept-encoding",
    PROJECT_HEADER,
    SESSION_HEADER,
    router.PIN_HEADER,
}


class RequestLog(Protocol):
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
        *,
        price_sheet: str | None = None,
        price_simulated: bool | None = None,
        generation_id: object = None,
        project: object = None,
        route: str | None = None,
    ) -> int: ...


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def usage_from_responses(raw: Any) -> Usage:
    """Read Responses usage without counting reasoning tokens twice."""
    if not isinstance(raw, dict):
        return Usage(None, None, None, None)
    input_details = raw.get("input_tokens_details")
    cached = input_details.get("cached_tokens") if isinstance(input_details, dict) else None
    # output_tokens already includes output_tokens_details.reasoning_tokens.
    return Usage(
        _count(raw.get("input_tokens")), _count(raw.get("output_tokens")), _count(cached), None
    )


def forward_headers(request: Request) -> dict[str, str]:
    """Copy end-to-end request headers, minus tamias's own and its credential.

    ``Authorization`` is dropped when tamias itself authenticated the request:
    the shared token or the company key belongs to this gateway, not to the
    upstream it relays to.  An unauthenticated loopback relay keeps it.
    """
    headers = {
        key: value
        for key, value in request.headers.items()
        if key.lower() not in DROPPED_REQUEST_HEADERS
    }
    state = getattr(request, "state", None)
    key = getattr(state, "key", None) if state is not None else None
    key_id = getattr(key, "key_id", None) if key is not None else None
    if (
        (state is not None and getattr(state, "identity", None) is not None)
        or (isinstance(key_id, str) and key_id.startswith("vk-"))
    ):
        headers.pop("authorization", None)
        headers.pop("Authorization", None)
    return headers


def forward_response_headers(headers: httpx.Headers) -> dict[str, str]:
    connection_named = {
        token.strip().lower()
        for value in headers.get_list("connection")
        for token in value.split(",")
        if token.strip()
    }
    dropped = HOP_BY_HOP | DECODED_BODY_HEADERS | connection_named
    return {key: value for key, value in headers.items() if key.lower() not in dropped}


def _model_name(value: Any) -> str:
    return value if isinstance(value, str) and value else UNKNOWN_MODEL


def _event_payload(line: bytes) -> dict[str, Any] | None:
    if not line.startswith(b"data:"):
        return None
    try:
        parsed = json.loads(line[5:].strip())
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _upstream_failure_response() -> JSONResponse:
    """The deliberate 502-class answer for a request the upstream never served."""
    return JSONResponse(
        {"error": {"message": "upstream connection failed", "type": "upstream_error"}},
        status_code=502,
    )


def _unknown_provider(model: str, providers: tuple[str, ...]) -> JSONResponse:
    """A 400 for a model no configured provider serves."""
    return JSONResponse(
        {
            "error": {
                "message": providers_mod.unknown_model_message(model, providers),
                "type": "invalid_request_error",
            }
        },
        status_code=400,
    )


def _wire_not_served(provider: str, wire: str, path: str) -> JSONResponse:
    """A 404 naming the provider and wire, and the wire that will work."""
    return JSONResponse(
        {
            "error": {
                "message": (
                    f"provider {provider!r} does not serve the {wire} wire "
                    f"({path}); use /v1/chat/completions instead"
                ),
                "type": "not_found_error",
            }
        },
        status_code=404,
    )


def _promote_route(app: FastAPI, path: str) -> None:
    for index, route in enumerate(app.router.routes):
        if getattr(route, "path", None) == path:
            if index:
                app.router.routes.insert(0, app.router.routes.pop(index))
            return


def register_routes(
    app: FastAPI,
    upstream_url: str,
    store: RequestLog,
    sheet: PriceSheet,
    *,
    router_mode: str = "shadow",
    transport: httpx.AsyncBaseTransport | None = None,
    session_salt: bytes | None = None,
    authorize: Callable[[Request, object], Response | None] | None = None,
) -> FastAPI:
    """Add the meter-only ``POST /v1/responses`` route to ``app``.

    ``router_mode`` is recorded with each row so a report can tell a shadow
    gateway's booking from an active one's, even though this route never
    rewrites the model it is given.
    """
    base = upstream_url.rstrip("/")
    session_salt = session_salt or getattr(store, "session_salt", None)
    client = getattr(app.state, "upstream_client", None)
    if not isinstance(client, httpx.AsyncClient):
        timeout = getattr(app.state, "upstream_timeout_seconds", 600.0)
        client = httpx.AsyncClient(timeout=timeout, transport=transport)
        app.state.upstream_client = client
    first_chunk_timeout = getattr(
        app.state, "first_chunk_timeout_seconds", DEFAULT_FIRST_CHUNK_TIMEOUT_SECONDS
    )
    stream_idle_timeout = getattr(
        app.state, "stream_idle_timeout_seconds", DEFAULT_STREAM_IDLE_TIMEOUT_SECONDS
    )

    # This route never rewrites a model, but a refusal it sees must still be
    # remembered for the routes that do route, and for ``/limits``.
    remember_limit = getattr(app.state, "remember_limit", None)
    catalogue = getattr(app.state, "providers", None)
    capabilities = getattr(app.state, "registry", None)

    def _log_request(
        session_id: str,
        model_requested: str,
        model_used: str,
        usage: Usage,
        started: float,
        status: int,
        generation_id: object,
        project: object,
        failure_stage: str | None,
        failure_type: str | None,
    ) -> None:
        """The synchronous half of :func:`record`: append it, meter-only."""
        aliases = capabilities.aliases(model_used) if capabilities is not None else ()
        store.log_request(
            datetime.now(UTC).isoformat(timespec="milliseconds"),
            session_id,
            model_requested,
            model_used,
            usage,
            pricing.compute_cost(model_used, usage, sheet, aliases=aliases),
            round((time.perf_counter() - started) * 1000.0),
            str(status),
            Decision(action="STAY", target_model=None, reason="responses route is meter-only"),
            price_sheet=sheet.source,
            price_simulated=sheet.simulated,
            generation_id=generation_id,
            project=project,
            failure_stage=failure_stage,
            failure_type=failure_type,
            route="responses",
            router_mode=router_mode,
        )

    async def record(
        session_id: str,
        model_requested: str,
        model_used: str,
        usage: Usage,
        started: float,
        status: int,
        generation_id: object = None,
        project: object = None,
        failure_stage: str | None = None,
        failure_type: str | None = None,
    ) -> None:
        """Append this request's ledger row, off the event loop.

        The append is a synchronous SQLite commit -- an fsync -- and it runs on
        a worker thread so metering one request cannot stall every other
        in-flight stream.

        A failed write never fails the request: the upstream has already been
        paid by the time this runs, so a full disk must not discard a response
        the caller cannot otherwise see.  The row is lost and logged instead.
        """
        try:
            await asyncio.to_thread(
                _log_request,
                session_id,
                model_requested,
                model_used,
                usage,
                started,
                status,
                generation_id,
                project,
                failure_stage,
                failure_type,
            )
        except Exception:
            logger.exception(
                "request log write failed; the row is lost and the response stands "
                "(session=%s requested=%s used=%s status=%s)",
                session_id,
                model_requested,
                model_used,
                status,
            )

    async def cancelled_row(report: Mapping[str, Any]) -> None:
        """The one row a request whose caller walked away mid-flight gets.

        The chat route's row of the same name, on this route's ``record``: the
        caller left while the upstream was still being waited on, the upstream
        was paid, so the request is metered rather than dropped.  Token counts
        are UNKNOWN and the status is the proxy's own 502-class answer.
        """
        ledger = getattr(app.state, "budget_ledger", None)
        if ledger is not None and release_unforwarded_reservation(ledger):
            return
        awaited = report.get("session_id")
        if awaited is None:
            return
        model = report["model_requested"]
        await shielded(
            record(
                awaited,
                model,
                model,
                Usage(None, None, None, None),
                report["started"],
                502,
                None,
                report["project"],
                failure_stage=SETUP,
                failure_type=CLIENT_DISCONNECT,
            )
        )

    async def stream_response(
        upstream: httpx.Response,
        session_id: str,
        model_requested: str,
        started: float,
        project: object,
        first: bytes,
        chunks: AsyncIterator[bytes],
    ) -> AsyncIterator[bytes]:
        model_used: Any = None
        completed_usage: Any = None
        generation_id: Any = None


        def absorb(payload: dict[str, Any]) -> None:
            nonlocal model_used, completed_usage, generation_id
            response = payload.get("response")
            if not isinstance(response, dict):
                return
            if isinstance(response.get("model"), str):
                model_used = response["model"]
            if isinstance(response.get("id"), str):
                generation_id = response["id"]
            if payload.get("type") == "response.completed" and response.get("usage") is not None:
                completed_usage = response["usage"]

        assembler = sse_module.SseAssembler()
        failure: UpstreamFailure | None = None
        client_gone = False
        try:
            async for chunk in timed_chunks(chunks, first, stream_idle_timeout):
                yield chunk
                events = list(assembler.feed(chunk))
                for event in events:
                    data = event.data
                    if isinstance(data, bytes):
                        try:
                            payload = json.loads(data.decode("utf-8"))
                        except (json.JSONDecodeError, UnicodeDecodeError):
                            payload = None
                        if payload is not None:
                            absorb(payload)
        except UpstreamFailure as exc:
            failure = exc
            raise
        except httpx.HTTPError as exc:
            # The response had already started; the meter still records the
            # cancellation as one coded row rather than a silent gap.
            failure = UpstreamFailure(STREAM, classify_http_error(exc))
            raise
        except (asyncio.CancelledError, GeneratorExit):
            # Bytes were already relayed, so a caller that leaves is its own kind
            # of ending: the row says who walked away rather than blaming the
            # provider, and it keeps the status the provider did answer with.
            client_gone = True
            raise
        finally:
            # Both awaits have to finish even though the caller has gone: the
            # upstream release, and the row recording what it did report.
            await shielded(upstream.aclose())
            stage, kind = stream_failure(failure, client_gone)
            await shielded(
                record(
                    session_id,
                    model_requested,
                    _model_name(model_used) if model_used is not None else model_requested,
                    usage_from_responses(completed_usage),
                    started,
                    502 if failure is not None else upstream.status_code,
                    generation_id,
                    project,
                    failure_stage=stage,
                    failure_type=kind,
                )
            )

    @app.post(RESPONSES_PATH)
    async def responses(request: Request) -> Response:
        """The meter-only Responses route: one row, however the request ends.

        A thin guard around :func:`_responses`, because a caller can walk away
        while the upstream is still being waited on; the cancellation lands
        inside the handler and the request would otherwise go unrecorded.
        """
        report: dict[str, Any] = {}
        try:
            return await _responses(request, report)
        except asyncio.CancelledError:
            await cancelled_row(report)
            raise

    async def _responses(request: Request, report: dict[str, Any]) -> Response:
        clear = getattr(app.state, "clear_budget_context", None)
        if clear is not None:
            clear()
        raw = await request.body()
        try:
            body = json.loads(raw)
        except ValueError:
            return JSONResponse({"error": {"message": "request body is not valid JSON"}}, 400)
        if not isinstance(body, dict):
            return JSONResponse({"error": {"message": "request body must be a JSON object"}}, 400)

        session_id = session.derive_session_id(
            dict(request.headers.items()), body, session_salt, wire=session.WIRE_RESPONSES
        )
        model_requested = _model_name(body.get("model"))
        # Resolve the wire and build the exact outbound request before reserving.
        # A local refusal below has never reached a provider and must not settle
        # a budget hold at the reservation ceiling.
        unsupported_wire = getattr(app.state, "unsupported_wire", None)
        blocked = (
            unsupported_wire(model_requested, "responses")
            if unsupported_wire is not None
            else None
        )
        if blocked is not None:
            started = time.perf_counter()
            await record(
                session_id,
                model_requested,
                model_requested,
                Usage(None, None, None, None),
                started,
                404,
                None,
                getattr(request.state, "project", None),
            )
            return _wire_not_served(blocked, "Responses", RESPONSES_PATH)
        root_for = getattr(app.state, "upstream_root_for", None)
        headers_for = getattr(app.state, "upstream_headers_for", None)
        root = root_for(model_requested) if root_for is not None else base
        if not root:
            # Meter-only does not mean relay anything anywhere: a model no
            # configured provider serves is refused rather than billed to the
            # last provider that answered.
            return _unknown_provider(
                model_requested,
                catalogue.names() if catalogue is not None else (),
            )
        outgoing = client.build_request(
            "POST",
            root + RESPONSES_PATH,
            content=raw,
            headers=(
                headers_for(model_requested, request)
                if headers_for is not None
                else forward_headers(request)
            ),
        )
        started = time.perf_counter()
        # Publish the cancellation identity before admission so an interrupted
        # reservation can be released by its exact id.
        report.update(
            session_id=session_id,
            model_requested=model_requested,
            started=started,
            project=getattr(request.state, "project", None),
        )
        if authorize is not None:
            denied = await authorize(request, body.get("model"), outgoing.content)
            if denied is not None:
                return denied
        if not body.get("stream"):
            try:
                mark_request_forwarded()
                upstream = await upstream_send(client, outgoing)
            except UpstreamFailure as exc:
                await record(
                    session_id,
                    model_requested,
                    model_requested,
                    Usage(None, None, None, None),
                    started,
                    502,
                    None,
                    getattr(request.state, "project", None),
                    failure_stage=exc.stage,
                    failure_type=exc.failure_type,
                )
                return _upstream_failure_response()
            if remember_limit is not None:
                await remember_limit(model_requested, upstream, wire="responses")
            try:
                payload: Any = upstream.json()
            except ValueError:
                payload = {}
            details = payload if isinstance(payload, dict) else {}
            model_used = _model_name(details.get("model"))
            await record(
                session_id,
                model_requested,
                model_used,
                usage_from_responses(details.get("usage")),
                started,
                upstream.status_code,
                details.get("id"),
                getattr(request.state, "project", None),
            )
            return Response(
                content=upstream.content,
                status_code=upstream.status_code,
                headers=forward_response_headers(upstream.headers),
            )

        try:
            mark_request_forwarded()
            upstream = await upstream_send(client, outgoing, stream=True)
        except UpstreamFailure as exc:
            await record(
                session_id,
                model_requested,
                model_requested,
                Usage(None, None, None, None),
                started,
                502,
                None,
                getattr(request.state, "project", None),
                failure_stage=exc.stage,
                failure_type=exc.failure_type,
            )
            return _upstream_failure_response()
        if remember_limit is not None:
            await remember_limit(model_requested, upstream, wire="responses")
        if upstream.status_code < 400:
            try:
                first, chunks = await first_chunk(upstream, first_chunk_timeout)
            except httpx.HTTPError as exc:
                await upstream.aclose()
                failure = UpstreamFailure(STREAM, classify_http_error(exc))
                await record(
                    session_id,
                    model_requested,
                    model_requested,
                    Usage(None, None, None, None),
                    started,
                    502,
                    None,
                    getattr(request.state, "project", None),
                    failure_stage=failure.stage,
                    failure_type=failure.failure_type,
                )
                return _upstream_failure_response()
            except UpstreamFailure as exc:
                await upstream.aclose()
                await record(
                    session_id,
                    model_requested,
                    model_requested,
                    Usage(None, None, None, None),
                    started,
                    502,
                    None,
                    getattr(request.state, "project", None),
                    failure_stage=exc.stage,
                    failure_type=exc.failure_type,
                )
                return _upstream_failure_response()
        else:
            first, chunks = b"", upstream.aiter_bytes()
        return TrackedStreamingResponse(
            stream_response(
                upstream,
                session_id,
                model_requested,
                started,
                getattr(request.state, "project", None),
                first,
                chunks,
            ),
            status_code=upstream.status_code,
            headers=forward_response_headers(upstream.headers),
        )

    _promote_route(app, RESPONSES_PATH)
    return app
