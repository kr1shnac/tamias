"""Anthropic Messages API support for the tamias proxy.

``POST /v1/messages`` is proxied exactly the way ``POST /v1/chat/completions``
is: the request body is forwarded byte for byte, every header is forwarded
unchanged apart from hop-by-hop headers and ``accept-encoding``, SSE responses
are relayed chunk by chunk without buffering, upstream status codes pass
straight through, and every request produces one row in the request log.  No
prompt or response text is ever stored.

Three things are Anthropic-specific:

* the credential arrives in ``x-api-key``, alongside ``anthropic-version`` and
  ``anthropic-beta``.  They are ordinary headers here, so all of them reach the
  upstream untouched;
* ``input_tokens`` EXCLUDES cache reads and cache writes, so
  :func:`usage_from_anthropic` adds the three counts together to produce the
  total that ``Usage.input_tokens`` means everywhere else in tamias.  A missing
  component leaves that total UNKNOWN (None): it is never read as zero, because
  zero would understate the prompt and the bill;
* a stream reports usage in two places.  ``message_start`` carries
  ``message.usage`` (the prompt, cache reads and cache writes) and later
  ``message_delta`` events carry ``usage`` with the cumulative
  ``output_tokens``, typically without repeating the prompt fields.
  :class:`AnthropicStreamUsage` merges them, keeping the last non-null value of
  every field.

This module does not import :mod:`tamias.proxy`, so that ``proxy`` can import
and call :func:`register_routes` without an import cycle.  The handful of
constants and the request-log Protocol it shares with ``proxy`` are restated
here for that reason.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, Protocol

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from tamias import limits as limits_mod
from tamias import misroute as misroute_mod
from tamias import pricing, router, session
from tamias import providers as providers_mod
from tamias import sse as sse_module
from tamias.budget import (
    mark_request_forwarded,
    release_unforwarded_reservation,
    retry_permitted,
)
from tamias.pricing import PriceSheet
from tamias.router import RouterConfig
from tamias.types import CostBreakdown, Decision, SessionState, Usage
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

logger = logging.getLogger("tamias.anthropic")

MESSAGES_PATH = "/v1/messages"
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
#: How many conversations the adapter remembers.  Like the chat route's table,
#: this is in-memory only and bounded: a proxy in front of many callers must not
#: grow one live object per conversation for as long as the process runs.
_SESSION_CAP = 1000

DATA_PREFIX = b"data:"

__all__ = [
    "AnthropicStreamUsage",
    "MESSAGES_PATH",
    "cost_for_anthropic",
    "forward_headers",
    "register_routes",
    "usage_from_anthropic",
]


class RequestLog(Protocol):
    """The slice of store.Store this route needs: one row per request."""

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
        project: object = None,
        route: str | None = None,
    ) -> int: ...


def _count(value: Any) -> int | None:
    """A token count, or None when the upstream did not report a usable one."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def usage_from_anthropic(raw: Any) -> Usage:
    """Build a Usage whose ``input_tokens`` is the whole prompt.

    Anthropic's ``input_tokens`` counts only the prompt tokens that missed the
    cache, so the prompt size tamias logs is
    ``input_tokens + cache_read_input_tokens + cache_creation_input_tokens``.
    If any of those three is missing the total is UNKNOWN: the sum cannot be
    finished, and reading the gap as zero would quietly understate the request.
    """
    if not isinstance(raw, dict):
        return Usage(
            input_tokens=None,
            output_tokens=None,
            cached_input_tokens=None,
            cache_write_tokens=None,
        )

    uncached = _count(raw.get("input_tokens"))
    reads = _count(raw.get("cache_read_input_tokens"))
    writes = _count(raw.get("cache_creation_input_tokens"))
    total: int | None = None
    if uncached is not None and reads is not None and writes is not None:
        total = uncached + reads + writes

    # `cache_creation` splits the writes by TTL; 1-hour writes are billed
    # differently from 5-minute ones, so the split is read separately.
    creation = raw.get("cache_creation")
    split = creation if isinstance(creation, dict) else {}
    one_hour = _count(split.get("ephemeral_1h_input_tokens"))

    return Usage(
        input_tokens=total,
        output_tokens=_count(raw.get("output_tokens")),
        cached_input_tokens=reads,
        cache_write_tokens=writes,
        cache_write_1h_tokens=one_hour,
    )


def cost_for_anthropic(
    model: str,
    usage: Usage,
    sheet: PriceSheet,
    *,
    aliases: tuple[str, ...] = (),
) -> CostBreakdown:
    """Price Anthropic cache usage only when its separate rates are quoted."""
    cost = pricing.compute_cost(model, usage, sheet, aliases=aliases)
    price, _ = pricing.price_for(sheet, model, aliases)
    if price is None:
        return cost

    missing_rates: list[str] = []
    if usage.cached_input_tokens not in (None, 0) and price.cached_input is None:
        missing_rates.append("cached_input_rate")
    if usage.cache_write_tokens not in (None, 0) and price.cache_write is None:
        missing_rates.append("cache_write_rate")
    if not missing_rates:
        return cost
    return CostBreakdown(
        usd=None,
        formula=f"{cost.formula}; unknown: {', '.join(missing_rates)}",
        price_sheet_date=sheet.date,
        source="unknown",
    )


class AnthropicStreamUsage:
    """Collects the token counts carried by an Anthropic SSE stream.

    Usage is spread across the stream rather than repeated in every frame:
    ``message_start`` reports the prompt, each later ``message_delta`` reports the
    output count so far, and frames such as ``content_block_delta`` and ``ping``
    report nothing at all.  Every field therefore keeps its last non-null value,
    which yields the most complete usage the stream ever offered.
    """

    def __init__(self) -> None:
        self.fields: dict[str, Any] = {}
        self.model: str | None = None
        self.generation_id: str | None = None
        self._buffer = b""

    def feed(self, data: bytes) -> None:
        """Absorb SSE bytes, tolerating chunk boundaries mid-line."""
        self._buffer += data
        *lines, self._buffer = self._buffer.split(b"\n")
        for line in lines:
            self.feed_line(line)

    def flush(self) -> None:
        """Absorb a final line that arrived without its trailing newline."""
        line, self._buffer = self._buffer, b""
        if line.strip():
            self.feed_line(line)

    def _process_anthropic_payload_v2(self, payload: dict[str, Any]) -> None:
        """Process a single JSON payload from an Anthropic SSE data field.

        Handles the three Anthropic usage frames:
        - message_start: sets model and prompt usage (cache reads/writes)
        - message_delta: updates cumulative output usage
        - anything else: ignored (e.g. ping, content_block_delta)
        """
        event_type = payload.get("type")
        if event_type == "message_start":
            msg = payload.get("message") or {}
            if isinstance(msg, dict):
                self.model = msg.get("model") or payload.get("model")
                self._remember_id(msg.get("id"), payload.get("id"))
                usage = msg.get("usage") or {}
                if isinstance(usage, dict):
                    self.fields = dict(usage)
        elif event_type == "message_delta":
            usage = payload.get("usage") or {}
            if isinstance(usage, dict):
                self._merge(usage)

    def feed_line(self, line: bytes) -> None:
        """Merge the usage of one SSE line; anything else is ignored.

        Anthropic sends an ``event:`` line before every ``data:`` line, so
        anything that is not a data frame (``event:``, comments, blank lines)
        is dropped without being parsed.
        """
        line = line.strip()
        if not line.startswith(DATA_PREFIX):
            return
        try:
            event = json.loads(line[len(DATA_PREFIX) :])
        except ValueError:
            return
        if not isinstance(event, dict):
            return

        self._remember(event.get("model"))
        kind = event.get("type")
        if kind == "message_start":
            message = event.get("message")
            if isinstance(message, dict):
                self._remember(message.get("model"))
                self._remember_id(message.get("id"), event.get("id"))
                self._merge(message.get("usage"))
        elif kind == "message_delta":
            self._merge(event.get("usage"))

    def usage(self) -> Usage:
        """The merged usage, after absorbing any unterminated final line."""
        self.flush()
        return usage_from_anthropic(self.fields)

    def _merge(self, usage: Any) -> None:
        """Keep the latest non-null value of every field the upstream reported."""
        if not isinstance(usage, dict):
            return
        for key, value in usage.items():
            if value is not None:
                self.fields[key] = value

    def _remember(self, model: Any) -> None:
        """Note the model the upstream said it used, the first time it says."""
        if self.model is None and isinstance(model, str) and model:
            self.model = model

    def _remember_id(self, message_id: Any, event_id: Any) -> None:
        """Note the response id carried by ``message_start``, if any."""
        if self.generation_id is not None:
            return
        for value in (message_id, event_id):
            if isinstance(value, str) and value:
                self.generation_id = value
                return


def forward_headers(request: Request) -> dict[str, str]:
    """Every request header except the hop-by-hop ones and ``accept-encoding``.

    ``x-api-key``, ``anthropic-version`` and ``anthropic-beta`` pass through
    here like any other header, which is what makes the credential and the API
    version reach Anthropic exactly as the client sent them -- for a client
    that reaches tamias unauthenticated, as a loopback relay is.

    A credential tamias itself authenticated is dropped: ``Authorization:
    Bearer <the shared token or company key>`` belongs to this gateway, not to
    the upstream it happens to relay to.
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
    """Copy end-to-end upstream response headers without proxy framing."""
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


def _bad_request(message: str) -> JSONResponse:
    """A 400 in Anthropic's error envelope, so clients parse it as they expect."""
    return JSONResponse(
        {"type": "error", "error": {"type": "invalid_request_error", "message": message}},
        status_code=400,
    )


def _upstream_failure_response() -> JSONResponse:
    """The deliberate 502-class answer for a request the upstream never served."""
    return JSONResponse(
        {
            "type": "error",
            "error": {"type": "upstream_error", "message": "upstream connection failed"},
        },
        status_code=502,
    )


def _unknown_provider(model: str, providers: tuple[str, ...]) -> JSONResponse:
    """A 400 in Anthropic's envelope for a model no configured provider serves."""
    return _bad_request(providers_mod.unknown_model_message(model, providers))


def _wire_not_served(provider: str, wire: str, path: str) -> JSONResponse:
    """A 404 naming the provider and wire, and the wire that will work."""
    return JSONResponse(
        {
            "type": "error",
            "error": {
                "type": "not_found_error",
                "message": (
                    f"provider {provider!r} does not serve the {wire} wire "
                    f"({path}); use /v1/chat/completions instead"
                ),
            },
        },
        status_code=404,
    )


def _promote_route(app: FastAPI, path: str) -> None:
    """Make sure ``path`` is matched before any catch-all route.

    ``proxy.create_app`` registers ``/{path:path}`` as a plain relay, so an app
    that calls :func:`register_routes` afterwards would otherwise have
    ``/v1/messages`` answered by that relay: relayed, but never logged.
    """

    routes = app.router.routes
    for index, route in enumerate(routes):
        if getattr(route, "path", None) != path:
            continue
        if index:
            routes.insert(0, routes.pop(index))
        return


def register_routes(
    app: FastAPI,
    upstream_url: str,
    store: RequestLog,
    sheet: PriceSheet,
    router_mode: str = "shadow",
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    config: RouterConfig | None = None,
    session_salt: bytes | None = None,
    authorize: Callable[..., Response | None] | None = None,
    allowed_models: Callable[[Request], tuple[str, ...] | None] | None = None,
) -> FastAPI:
    """Add the Anthropic Messages route to ``app`` and return it.

    The upstream is ``upstream_url`` + :data:`MESSAGES_PATH`, so
    ``upstream_url`` is the provider root, exactly as for chat completions.

    An ``httpx.AsyncClient`` already on ``app.state.upstream_client`` is reused,
    so an app built by ``proxy.create_app`` shares one client and one lifespan
    across both routes.  Otherwise a client is created here (with ``transport``,
    when given) and put on ``app.state.upstream_client`` for the app's own
    lifespan to close.

    The session counter feeding ``router.decide`` belongs to this route: it
    counts the Anthropic requests of a session, and the decision is recorded but
    only applied when ``router_mode`` is ``active``.

    Nothing is injected into the request.  Anthropic reports usage in every
    stream, so there is no equivalent of the OpenAI ``stream_options`` opt-in.
    """

    if router_mode not in ("shadow", "off", "active"):
        raise ValueError(
            f"unknown router mode: {router_mode} (allowed: shadow, off, active)"
        )

    base = upstream_url.rstrip("/")
    # Session state is in-memory only and LRU-bounded, exactly like the chat
    # route's: dropping the least recently used conversation resets it to
    # request 0 rather than letting a public gateway grow without bound.
    # ``proxy.create_app`` owns one bounded session table and one misroute
    # policy for every wire.  Reuse them when present: keeping a private
    # Anthropic-only table would let a downgrade-then-failure strike recorded on
    # chat be forgotten on Messages, making ``--misroute-penalty`` inert on this
    # route.  A standalone registration still gets its own table.
    sessions: OrderedDict[str, SessionState] = OrderedDict()
    shared_sessions = getattr(app.state, "sessions", None)
    if shared_sessions is not None and not hasattr(shared_sessions, "get_or_create"):
        shared_sessions = None
    misroute_policy = getattr(app.state, "misroute_policy", misroute_mod.DEFAULT_POLICY)
    advance_shared = getattr(app.state, "record_session_outcome", None)
    routing = router.DEFAULT_CONFIG if config is None else config
    catalogue = getattr(app.state, "providers", None)
    if router_mode == "active" and not routing.cheap_model and not len(catalogue or ()):
        # ``create_app`` checks the rest (registry membership, tool support,
        # priceability) once for the whole app; a target to switch to is the
        # one thing this route can check for itself and must not skip.  A
        # provider catalogue makes the pool dynamic, so there is no static
        # target to demand.
        raise ValueError(
            "active routing needs a cheap model: pass RouterConfig(cheap_model=...) "
            "or --cheap-model MODEL"
        )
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

    # Published by ``proxy.create_app`` so every route asks the same two
    # questions: what refused this model, and what may replace it.
    remember_limit = getattr(app.state, "remember_limit", None)
    remember_transport_failure = getattr(app.state, "remember_transport_failure", None)
    retry_target = getattr(app.state, "retry_target", None)
    capabilities = getattr(app.state, "registry", None)

    def failover_allowed(request: Request, pinned: bool) -> bool:
        """The shared one-attempt rule, also on the Messages wire.

        A retry is a second billable connection.  The proxy publishes the same
        guard it uses on chat so limited keys cannot obtain an unreserved
        fallback by choosing a different protocol.
        """
        guard = getattr(app.state, "budget_disallows_failover", None)
        limited = (
            guard(request)
            if guard is not None
            else getattr(request.state, "budget_pinned", False)
        )
        return retry_permitted(pinned=pinned, budget_pinned=limited)

    def current(session_id: str, model: str) -> SessionState:
        """The session's state, registering it on the session's first request.

        Registering here (rather than only reading) is what makes
        ``request_index`` count requests correctly: the first request of a
        session must leave the counter at 0 while it runs and at 1 afterwards,
        so ``advance`` always has a state to increment.
        """
        if shared_sessions is not None:
            return shared_sessions.get_or_create(session_id, model)
        state = sessions.get(session_id)
        if state is not None:
            sessions.move_to_end(session_id)
            return state
        if len(sessions) >= _SESSION_CAP:
            sessions.popitem(last=False)
        state = SessionState(session_id=session_id, request_index=0, current_model=model)
        sessions[session_id] = state
        return state

    def plan(
        session_id: str, body: dict[str, Any], model: str, *, pinned: bool = False
    ) -> Decision:
        """Ask the router what it would do with this request, and log it.

        The decision is always recorded, whatever the mode.  In shadow mode it is
        marked ``persisted_only`` so that nothing downstream can mistake a
        recorded SWITCH for one that was acted on.

        ``pinned`` keeps the caller's model in every mode, including ``active``:
        the router never sees the request, so no gate or hysteresis rule can
        override a caller that knows the step is a hard one.

        The gate inputs come from ``app.state.route_context``, the same helper
        the chat route uses: the capability, supply and health gates, the ranked
        pool, a locked-out requested model, and per-model quality all have to be
        identical on both routes or ``/v1/messages`` would route differently
        from ``/v1/chat/completions`` for the same request.
        """
        state = current(session_id, model)
        escalated_until = getattr(state, "escalated_until", 0)
        if router_mode == "off":
            decision = Decision(action="STAY", target_model=None, reason="router disabled")
        elif pinned:
            decision = Decision(
                action="STAY",
                target_model=None,
                reason=f"pinned by client: kept {model}",
            )
        elif (
            misroute_policy.enabled
            and escalated_until
            and state.request_index < escalated_until
        ):
            # The same policy and the same session record as chat: a strike from
            # either wire holds the model the caller named on both wires.
            decision = Decision(
                action="STAY",
                target_model=None,
                reason=misroute_mod.escalation_reason(
                    escalated_until - state.request_index
                ),
            )
        else:
            context = getattr(app.state, "route_context", None)
            router_state = (
                state.as_session_state() if hasattr(state, "as_session_state") else state
            )
            decision = router.decide(
                body,
                router_state,
                routing,
                **(context(body, model, "messages") if context is not None else {}),
            )
        if router_mode != "active":
            # Every non-active branch marks its decision, including off, pin and
            # escalation: a recorded SWITCH must never pass as an applied one.
            decision = replace(decision, persisted_only=True)
        logger.info(
            "session=%s prior_requests=%d model=%s mode=%s decision=%s target=%s reason=%s",
            session_id,
            state.request_index,
            model,
            router_mode,
            decision.action,
            decision.target_model or "-",
            decision.reason,
        )
        return decision

    def outbound(raw: bytes, body: dict[str, Any], routed_model: str | None) -> bytes:
        """The exact bytes to send upstream.

        ``routed_model`` is the model an active decision applies, or None when
        the request keeps the model it named -- every shadow and off request,
        and any switch that was suppressed -- in which case ``raw`` is
        returned unchanged.
        """
        if routed_model is None:
            return raw
        return json.dumps({**body, "model": routed_model}).encode()

    def advance(
        session_id: str,
        model_used: str,
        decision: Decision | None = None,
        model_requested: str = "",
    ) -> None:
        """Count this request, note the model it ran on, and restart the clock
        only when the model that ran is not the one the caller named."""
        if advance_shared is not None:
            # The proxy's recorder owns the misroute fields and the policy; this
            # wire must not reimplement them and drift.
            advance_shared(session_id, model_used, decision, model_requested)
            return
        state = current(session_id, model_used)
        last_switch = state.last_switch_index
        if (
            decision is not None
            and decision.action == "SWITCH"
            and model_used != model_requested
            and model_used
        ):
            last_switch = state.request_index
        sessions[session_id] = SessionState(
            session_id=session_id,
            request_index=state.request_index + 1,
            current_model=model_used,
            last_switch_index=last_switch,
        )
        sessions.move_to_end(session_id)

    def _log_request(
        session_id: str,
        model_requested: str,
        model_used: str,
        usage: Usage,
        started: float,
        status: int,
        decision: Decision,
        project: object,
        failure_stage: str | None,
        failure_type: str | None,
        generation_id: object,
    ) -> None:
        """The synchronous half of :func:`record`: price it, then append it."""
        aliases = capabilities.aliases(model_used) if capabilities is not None else ()
        cost = cost_for_anthropic(model_used, usage, sheet, aliases=aliases)
        store.log_request(
            datetime.now(UTC).isoformat(timespec="milliseconds"),
            session_id,
            model_requested,
            model_used,
            usage,
            cost,
            round((time.perf_counter() - started) * 1000.0),
            str(status),
            decision,
            price_sheet=sheet.source,
            price_simulated=sheet.simulated,
            generation_id=generation_id,
            project=project,
            failure_stage=failure_stage,
            failure_type=failure_type,
            route="messages",
            router_mode=router_mode,
        )

    async def record(
        session_id: str,
        model_requested: str,
        model_used: str,
        usage: Usage,
        started: float,
        status: int,
        decision: Decision,
        project: object = None,
        failure_stage: str | None = None,
        failure_type: str | None = None,
        generation_id: object = None,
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
                decision,
                project,
                failure_stage,
                failure_type,
                generation_id,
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
                report["decision"],
                report["project"],
                failure_stage=SETUP,
                failure_type=CLIENT_DISCONNECT,
            )
        )
        advance(awaited, model, report["decision"], model)

    async def _stream_messages(
        upstream: httpx.Response,
        session_id: str,
        model_requested: str,
        decision: Decision,
        started: float,
        project: object,
        first: bytes,
        chunks: AsyncIterator[bytes],
        timeout_failure: UpstreamFailure | None,
    ) -> AsyncIterator[bytes]:
        collector = AnthropicStreamUsage()
        failure: UpstreamFailure | None = None
        client_gone = False
        assembler = sse_module.SseAssembler()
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
                            collector._process_anthropic_payload_v2(payload)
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
            model_used = _model_name(collector.model)
            stage, kind = stream_failure(failure, client_gone)
            if stage is None and timeout_failure is not None:
                stage, kind = timeout_failure.stage, timeout_failure.failure_type
            await shielded(
                record(
                    session_id,
                    model_requested,
                    model_used,
                    collector.usage(),
                    started,
                    502 if failure is not None else upstream.status_code,
                    decision,
                    project,
                    failure_stage=stage,
                    failure_type=kind,
                    generation_id=collector.generation_id,
                )
            )
            advance(session_id, model_used, decision, model_requested)

    @app.post(MESSAGES_PATH)
    async def messages(request: Request) -> Response:
        """The metered Messages route: one row, however the request ends.

        A thin guard around :func:`_messages`, because a caller can walk away
        while the upstream is still being waited on; the cancellation lands
        inside the handler and the request would otherwise go unrecorded.
        """
        report: dict[str, Any] = {}
        try:
            return await _messages(request, report)
        except asyncio.CancelledError:
            await cancelled_row(report)
            raise

    async def _messages(request: Request, report: dict[str, Any]) -> Response:
        clear = getattr(app.state, "clear_budget_context", None)
        if clear is not None:
            clear()
        raw = await request.body()
        try:
            body = json.loads(raw)
        except ValueError:
            return _bad_request("request body is not valid JSON")
        if not isinstance(body, dict):
            return _bad_request("request body must be a JSON object")

        session_id = session.derive_session_id(
            dict(request.headers.items()), body, session_salt, wire=session.WIRE_ANTHROPIC
        )
        model_requested = _model_name(body.get("model"))
        # The decision comes before the gate so the gate can price and cap the
        # model that will actually run.
        pinned = router.pin_requested(dict(request.headers.items()))
        # ``budget_pinned`` is set by ``authorize`` below; read it lazily at the
        # retry sites so the post-gate value is observed.
        decision = plan(
            session_id,
            body,
            model_requested,
            pinned=pinned,
        )
        routed_model = router.applied_target(
            decision,
            requested=model_requested,
            enabled=router_mode == "active",
            allowed=None if allowed_models is None else allowed_models(request),
        )
        # A provider that answered 404 here is remembered as not serving this
        # wire.  Refuse the request before forwarding it, and never substitute
        # another model: the caller asked for a wire this provider does not
        # have, and the honest answer names the wire that does.
        unsupported_wire = getattr(app.state, "unsupported_wire", None)
        blocked = (
            unsupported_wire(model_requested, "messages")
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
                Decision(
                    action="STAY",
                    target_model=None,
                    reason=f"provider {blocked} does not serve the Messages wire",
                ),
                getattr(request.state, "project", None),
            )
            return _wire_not_served(blocked, "Anthropic Messages", MESSAGES_PATH)

        root_for = getattr(app.state, "upstream_root_for", None)
        headers_for = getattr(app.state, "upstream_headers_for", None)

        running_model = routed_model or model_requested
        root = root_for(running_model) if root_for is not None else base
        if not root:
            # A catalogue is configured and nothing serves this model.  Relaying
            # it would spend the last provider's credit under a model id that
            # provider does not offer.
            return _unknown_provider(
                running_model,
                catalogue.names() if catalogue is not None else (),
            )

        def build(target: str | None) -> httpx.Request:
            model = target or model_requested
            return client.build_request(
                "POST",
                (root_for(model) if root_for is not None else base) + MESSAGES_PATH,
                content=outbound(raw, body, target),
                headers=(
                    headers_for(model, request)
                    if headers_for is not None
                    else forward_headers(request)
                ),
            )

        outgoing = build(routed_model)
        started = time.perf_counter()
        # Publish the cancellation identity before admission: a cancellation
        # during reservation can then release the exact hold at zero.
        report.update(
            session_id=session_id,
            model_requested=model_requested,
            decision=decision,
            started=started,
            project=getattr(request.state, "project", None),
        )
        # Price the final outbound bytes and model, exactly as they will be
        # sent.  The allowlist still checks the caller's original model; the
        # budget gate prices the routing target.
        if authorize is not None:
            denied = await authorize(
                request, body.get("model"), outgoing.content, effective=routed_model
            )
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
                    decision,
                    getattr(request.state, "project", None),
                    failure_stage=exc.stage,
                    failure_type=exc.failure_type,
                )
                advance(session_id, model_requested, decision, model_requested)
                return _upstream_failure_response()
            if remember_limit is not None:
                await remember_limit(running_model, upstream, wire="messages")
            # A 429 or a 404 says nothing was generated, so the same turn can be
            # retried on a model that passed all three gates.  The refusal is
            # remembered first: that is what keeps the next request away too.
            if (
                failover_allowed(request, pinned)
                and retry_target is not None
                and limits_mod.retryable(upstream.status_code)
            ):
                fallback = retry_target(body, running_model, wire="messages")
                if fallback:
                    decision, applied = router.availability_switch(
                        decision,
                        requested=model_requested,
                        target=fallback,
                        reason=(
                            f"upstream {upstream.status_code} on {running_model}: "
                            f"retried on {fallback}"
                        ),
                        enabled=router_mode != "off",
                        allowed=(
                            None if allowed_models is None else allowed_models(request)
                        ),
                    )
                else:
                    applied = None
                if applied is not None:
                    await upstream.aclose()
                    routed_model = applied
                    running_model = applied
                    try:
                        mark_request_forwarded()
                        upstream = await upstream_send(client, build(applied))
                    except UpstreamFailure as exc:
                        await record(
                            session_id,
                            model_requested,
                            model_requested,
                            Usage(None, None, None, None),
                            started,
                            502,
                            decision,
                            getattr(request.state, "project", None),
                            failure_stage=exc.stage,
                            failure_type=exc.failure_type,
                        )
                        advance(session_id, model_requested, decision, model_requested)
                        return _upstream_failure_response()
                    if remember_limit is not None:
                        await remember_limit(running_model, upstream, wire="messages")
            payload: Any = None
            try:
                payload = upstream.json()
            except ValueError:
                payload = None
            details = payload if isinstance(payload, dict) else {}
            model_used = _model_name(details.get("model"))
            await record(
                session_id,
                model_requested,
                model_used,
                usage_from_anthropic(details.get("usage")),
                started,
                upstream.status_code,
                decision,
                getattr(request.state, "project", None),
                generation_id=details.get("id"),
            )
            advance(session_id, model_used, decision, model_requested)
            return Response(
                content=upstream.content,
                status_code=upstream.status_code,
                headers={
                    **forward_response_headers(upstream.headers),
                    # The same routing view the chat route publishes, so the
                    # two wire formats cannot disagree about what ran.
                    **router.routing_response_headers(
                        mode=router_mode,
                        decision=decision,
                        requested=model_requested,
                        used=running_model,
                    ),
                },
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
                decision,
                getattr(request.state, "project", None),
                failure_stage=exc.stage,
                failure_type=exc.failure_type,
            )
            advance(session_id, model_requested, decision, model_requested)
            return _upstream_failure_response()
        # The status is known before a byte is relayed, so a refusal can still
        # be retried on another gated model without the client seeing a
        # truncated stream.
        if remember_limit is not None:
            await remember_limit(running_model, upstream, wire="messages")
        if (
            failover_allowed(request, pinned)
            and retry_target is not None
            and limits_mod.retryable(upstream.status_code)
        ):
            fallback = retry_target(body, running_model, wire="messages")
            if fallback:
                decision, applied = router.availability_switch(
                    decision,
                    requested=model_requested,
                    target=fallback,
                    reason=(
                        f"upstream {upstream.status_code} on {running_model}: "
                        f"retried on {fallback}"
                    ),
                    enabled=router_mode != "off",
                    allowed=None if allowed_models is None else allowed_models(request),
                )
            else:
                applied = None
            if applied is not None:
                await upstream.aclose()
                routed_model = applied
                running_model = applied
                try:
                    mark_request_forwarded()
                    upstream = await upstream_send(client, build(applied), stream=True)
                except UpstreamFailure as exc:
                    await record(
                        session_id,
                        model_requested,
                        model_requested,
                        Usage(None, None, None, None),
                        started,
                        502,
                        decision,
                        getattr(request.state, "project", None),
                        failure_stage=exc.stage,
                        failure_type=exc.failure_type,
                    )
                    advance(session_id, model_requested, decision, model_requested)
                    return _upstream_failure_response()
                if remember_limit is not None:
                    await remember_limit(running_model, upstream, wire="messages")

        # No body byte has reached the caller yet, so a silent provider can
        # still be failed over exactly like a 504.
        timeout_failure: UpstreamFailure | None = None
        chunks: AsyncIterator[bytes]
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
                    decision,
                    getattr(request.state, "project", None),
                    failure_stage=failure.stage,
                    failure_type=failure.failure_type,
                )
                advance(session_id, model_requested, decision, model_requested)
                return _upstream_failure_response()
            except UpstreamFailure as exc:
                timeout_failure = exc
                await upstream.aclose()
                if remember_transport_failure is not None:
                    remember_transport_failure(running_model, wire="messages")
                fallback = (
                    retry_target(body, running_model, wire="messages")
                    if retry_target is not None and failover_allowed(request, pinned)
                    else ""
                )
                if fallback:
                    decision, applied = router.availability_switch(
                        decision,
                        requested=model_requested,
                        target=fallback,
                        reason=(
                            f"upstream timeout on {running_model}: retried on {fallback}"
                        ),
                        enabled=router_mode != "off",
                        allowed=None if allowed_models is None else allowed_models(request),
                    )
                else:
                    applied = None
                if applied is None:
                    await record(
                        session_id,
                        model_requested,
                        model_requested,
                        Usage(None, None, None, None),
                        started,
                        502,
                        decision,
                        getattr(request.state, "project", None),
                        failure_stage=exc.stage,
                        failure_type=exc.failure_type,
                    )
                    advance(session_id, model_requested, decision, model_requested)
                    return _upstream_failure_response()
                routed_model = applied
                running_model = applied
                try:
                    mark_request_forwarded()
                    upstream = await upstream_send(client, build(applied), stream=True)
                    first, chunks = await first_chunk(upstream, first_chunk_timeout)
                except UpstreamFailure as retry_exc:
                    await upstream.aclose()
                    if remember_transport_failure is not None:
                        remember_transport_failure(running_model, wire="messages")
                    await record(
                        session_id,
                        model_requested,
                        model_requested,
                        Usage(None, None, None, None),
                        started,
                        502,
                        decision,
                        getattr(request.state, "project", None),
                        failure_stage=retry_exc.stage,
                        failure_type=retry_exc.failure_type,
                    )
                    advance(session_id, model_requested, decision, model_requested)
                    return _upstream_failure_response()
                if remember_limit is not None:
                    await remember_limit(running_model, upstream, wire="messages")
        else:
            first, chunks = b"", upstream.aiter_bytes()
        return TrackedStreamingResponse(
            _stream_messages(
                upstream,
                session_id,
                model_requested,
                decision,
                started,
                getattr(request.state, "project", None),
                first,
                chunks,
                timeout_failure,
            ),
            status_code=upstream.status_code,
            headers={
                **forward_response_headers(upstream.headers),
                **router.routing_response_headers(
                    mode=router_mode,
                    decision=decision,
                    requested=model_requested,
                    used=running_model,
                ),
            },
        )

    _promote_route(app, MESSAGES_PATH)
    return app
