"""Exactly one ledger row per metered request, however the request ends.

A caller that walks away has already been served upstream: the provider was
paid, the tokens were billed, and the turn was never delivered.  A ledger that
stays silent about that undercounts what was spent, so these tests pin one row
per request for the four endings a metered request can have:

* the caller leaves while the proxy is still waiting for the upstream;
* the caller leaves mid-stream;
* the upstream dies mid-stream;
* the request simply finishes.

Everything runs in-process, like ``test_hardening_proxy``: the upstream is an
ASGI app reached through ``StreamingASGITransport``, so no socket is ever
opened.  The proxy's own ASGI call is driven by :class:`Caller` here, because a
client that walks away has to be *told* to walk away, and a client-side
transport has no way to say so.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request, Response
from fastapi.responses import StreamingResponse
from mock_anthropic_upstream import (
    MODEL_NO_USAGE,
    create_mock_anthropic_upstream,
)
from mock_anthropic_upstream import sse as anthropic_sse
from mock_upstream import StreamingASGITransport, asgi_scope, create_mock_upstream, sse

from tamias import cli, proxy
from tamias.limits import LimitLedger
from tamias.pricing import PriceSheet
from tamias.providers import Credential, Provider, ProviderCatalogue
from tamias.registry import ModelInfo, Registry
from tamias.store import Store

UPSTREAM_URL = "http://upstream.invalid"
PROXY_URL = "http://proxy.test"
CHAT_PATH = proxy.CHAT_PATH
MESSAGES_PATH = "/v1/messages"
JSON_HEADERS = {"content-type": "application/json"}
MODEL = "gpt-mock"
#: An upstream that never answers: far longer than a test needs to be, and short
#: enough that a leaked one cannot outlive the event loop.
NEVER = 0.5

#: One wire, with the pieces that differ between them.  ``model`` is the model
#: each wire's mock is driven with: the OpenAI mock reports usage only when
#: asked, and the Anthropic mock only when asked for by model.
CHAT = ("chat", CHAT_PATH, MODEL, create_mock_upstream)
MESSAGES = ("messages", MESSAGES_PATH, MODEL_NO_USAGE, create_mock_anthropic_upstream)
WIRES = (CHAT, MESSAGES)

SLOW_MODEL = "test/slow-model"
FAST_MODEL = "test/fast-model"


def sheet() -> PriceSheet:
    return PriceSheet(date="2026-11-09", models={}, simulated=False, source="test")


def body_for(path: str, model: str, **extra: Any) -> bytes:
    """A request body on this wire, with ``extra`` merged in."""
    request: dict[str, Any] = {"model": model, "messages": [{"role": "user", "content": "hi"}]}
    if path == MESSAGES_PATH:
        request["max_tokens"] = 64
    request.update(extra)
    return json.dumps(request).encode()


# --- fixtures ---------------------------------------------------------------


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "requests.db"


def build_app(
    upstream: Any,
    db_path: Path,
    *,
    first_chunk_timeout: float | None = None,
    stream_idle_timeout: float | None = None,
) -> FastAPI:
    """The real proxy app, with ``upstream`` standing in for the provider."""
    store = Store(db_path)
    return proxy.create_app(
        UPSTREAM_URL,
        store,
        sheet(),
        "shadow",
        transport=StreamingASGITransport(upstream),
        first_chunk_timeout=first_chunk_timeout,
        stream_idle_timeout=stream_idle_timeout,
    )


def build_routed_app(
    transport: httpx.AsyncBaseTransport,
    db_path: Path,
    *,
    first_chunk_timeout: float,
    stream_idle_timeout: float,
) -> FastAPI:
    """A proxy with two routable models on one provider, for timeout failover."""
    provider = Provider(
        name="test",
        base_url=UPSTREAM_URL + "/v1",
        key_source="env:TEST_API_KEY",
    )
    catalogue = ProviderCatalogue(
        providers={"test": provider},
        credentials={"test": Credential("test-secret")},
    )
    registry = Registry(
        {
            SLOW_MODEL: ModelInfo(
                id=SLOW_MODEL,
                provider="test",
                context_window=128_000,
                tools=True,
                quality=50.0,
            ),
            FAST_MODEL: ModelInfo(
                id=FAST_MODEL,
                provider="test",
                context_window=128_000,
                tools=True,
                quality=50.0,
            ),
        }
    )
    return proxy.create_app(
        UPSTREAM_URL,
        Store(db_path),
        sheet(),
        "shadow",
        registry=registry,
        providers=catalogue,
        limits=LimitLedger(":memory:"),
        transport=transport,
        first_chunk_timeout=first_chunk_timeout,
        stream_idle_timeout=stream_idle_timeout,
    )


def replace_route(app: FastAPI, path: str, handler: Callable[[Request], Any]) -> FastAPI:
    """Swap one route out of a mock upstream, in the place the mock put it.

    The mock's catch-all is registered after its own routes, so a route merely
    appended would sit behind it and never match -- which quietly tests the
    echo route instead of the behaviour the test asked for.
    """
    for index, route in enumerate(app.router.routes):
        if getattr(route, "path", None) == path:
            app.router.routes.pop(index)
            app.add_api_route(path, handler, methods=["POST"])
            app.router.routes.insert(index, app.router.routes.pop())
            break
    return app


def upstream_on(wire: tuple[str, str, str, Callable[[], FastAPI]], path: str) -> FastAPI:
    """A mock upstream for this wire, with ``path`` taken over by the test."""
    return replace_route(wire[3](), path, _pending_handler(NEVER))


def _pending_handler(seconds: float) -> Callable[[Request], Any]:
    async def hang(request: Request) -> Response:
        raw = await request.body()
        if json.loads(raw).get("stream") is False:
            raise AssertionError("the hanging upstream was asked for a buffered response")
        await asyncio.sleep(seconds)
        raise AssertionError("the hanging upstream answered")

    return hang


def hanging_upstream(wire: tuple[str, str, str, Callable[[], FastAPI]]) -> FastAPI:
    """A mock upstream that accepts the request and never answers its headers.

    That is the shape of the provider that stopped talking.
    """
    return upstream_on(wire, wire[1])


def frames_for(
    wire: tuple[str, str, str, Callable[[], FastAPI]], model: str, chunks: int = 2
) -> list[bytes]:
    """Live chunks, in this wire's own frame shape, naming ``model``."""
    if wire[1] == MESSAGES_PATH:
        return [
            anthropic_sse(
                "message_start",
                {
                    "type": "message_start",
                    "message": {"id": "msg_dying", "model": model, "usage": {}},
                },
            ),
            anthropic_sse(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "survivor "},
                },
            ),
        ]
    return [
        sse(
            {
                "id": "chatcmpl-dying",
                "object": "chat.completion.chunk",
                "model": model,
                "choices": [
                    {"index": 0, "delta": {"content": f"chunk-{index} "}, "finish_reason": None}
                ],
            }
        )
        for index in range(chunks)
    ]


def dying_frames(wire: tuple[str, str, str, Callable[[], FastAPI]], chunks: int) -> list[bytes]:
    """Two live chunks, in this wire's own frame shape."""
    return frames_for(wire, wire[2], chunks)


def dying_upstream(
    wire: tuple[str, str, str, Callable[[], FastAPI]], chunks: int = 2
) -> FastAPI:
    """A mock upstream whose stream answers, then dies part-way through."""
    path = wire[1]
    frames = dying_frames(wire, chunks)

    async def chat(request: Request) -> Response:
        raw = await request.body()
        if not json.loads(raw).get("stream"):
            return Response(content=b"{}", media_type="application/json")

        async def body() -> AsyncIterator[bytes]:
            for frame in frames:
                yield frame
                await asyncio.sleep(0.01)
            raise httpx.ReadError("connection reset mid-stream")

        return StreamingResponse(body(), media_type="text/event-stream")

    return replace_route(wire[3](), path, chat)


def stalling_upstream(
    wire: tuple[str, str, str, Callable[[], FastAPI]], seen: list[str] | None = None
) -> FastAPI:
    """Answer with one chunk, then go silent forever."""
    path = wire[1]
    frames = frames_for(wire, wire[2], 1)

    async def chat(request: Request) -> Response:
        model = json.loads(await request.body()).get("model")
        if seen is not None:
            seen.append(str(model))

        async def body() -> AsyncIterator[bytes]:
            yield frames[0]
            await asyncio.sleep(NEVER)

        return StreamingResponse(body(), media_type="text/event-stream")

    return replace_route(wire[3](), path, chat)


def slow_upstream(
    wire: tuple[str, str, str, Callable[[], FastAPI]],
    *,
    chunks: int = 4,
    gap: float = 0.02,
) -> FastAPI:
    """Keep answering, with each gap shorter than the idle timeout."""
    path = wire[1]
    frames = frames_for(wire, wire[2], chunks)

    async def chat(request: Request) -> Response:
        await request.body()

        async def body() -> AsyncIterator[bytes]:
            for frame in frames:
                yield frame
                await asyncio.sleep(gap)

        return StreamingResponse(body(), media_type="text/event-stream")

    return replace_route(wire[3](), path, chat)


class HangingBody(httpx.AsyncByteStream):
    """A response that sends its headers and then never sends a body byte."""

    async def __aiter__(self) -> AsyncIterator[bytes]:
        await asyncio.sleep(NEVER)
        yield b""


def first_chunk_transport(
    wire: tuple[str, str, str, Callable[[], FastAPI]], seen: list[str]
) -> httpx.MockTransport:
    """A transport whose slow model hangs before its first body byte."""

    def handle(request: httpx.Request) -> httpx.Response:
        model = str(json.loads(request.content).get("model"))
        seen.append(model)
        if model == SLOW_MODEL:
            return httpx.Response(
                200,
                stream=HangingBody(),
                headers={"content-type": "text/event-stream"},
            )
        return httpx.Response(
            200,
            content=b"".join(frames_for(wire, FAST_MODEL)),
            headers={"content-type": "text/event-stream"},
        )

    return httpx.MockTransport(handle)


# --- the caller -------------------------------------------------------------


class Caller:
    """One ASGI call whose caller can be told to walk away.

    ``receive`` answers the request body once and then reports the caller as
    gone, which is what a server hears from a client that closed the socket.
    ``abandon`` goes one step further and tears the call down, which is what a
    server then does to the request it was still waiting on.
    """

    def __init__(self, app: FastAPI, path: str, body: bytes, *, leave_after: int = 0) -> None:
        self.app = app
        self.path = path
        self.body = body
        self.leave_after = leave_after
        self.gone = asyncio.Event()
        self.messages: list[dict[str, Any]] = []
        self.chunks: list[bytes] = []
        self.exc: BaseException | None = None
        self._body_sent = False
        self._task: asyncio.Task[None] | None = None

    async def receive(self) -> dict[str, Any]:
        if not self._body_sent:
            self._body_sent = True
            return {"type": "http.request", "body": self.body, "more_body": False}
        await self.gone.wait()
        return {"type": "http.disconnect"}

    async def send(self, message: dict[str, Any]) -> None:
        self.messages.append(message)
        if message["type"] == "http.response.body":
            self.chunks.append(message.get("body", b""))
            if self.leave_after and len(self.chunks) >= self.leave_after:
                self.gone.set()

    async def start(self) -> Caller:
        request = httpx.Request(
            "POST", PROXY_URL + self.path, content=self.body, headers=JSON_HEADERS
        )
        self._task = asyncio.create_task(self.app(asgi_scope(request), self.receive, self.send))
        return self

    async def abandon(self) -> None:
        """The caller goes away and the call is torn down around it."""
        self.gone.set()
        assert self._task is not None
        self._task.cancel()
        await self._settle()

    async def finish(self) -> None:
        """Wait for the call to end on its own."""
        assert self._task is not None
        await self._settle()

    async def _settle(self) -> None:
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        except BaseException as exc:  # noqa: BLE001 - reported to the caller
            self.exc = exc


def rows_of(db_path: Path) -> list[sqlite3.Row]:
    store = Store(db_path)
    try:
        return store.rows()
    finally:
        store.close()


def one_row(db_path: Path) -> sqlite3.Row:
    rows = rows_of(db_path)
    assert len(rows) == 1, f"expected exactly one row, got {len(rows)}: {[dict(r) for r in rows]}"
    return rows[0]


def assert_unknown_tokens(row: sqlite3.Row) -> None:
    """A cut-off stream reports no usage, so every count stays UNKNOWN."""
    for column in ("input_tokens", "output_tokens", "cached_input_tokens", "cache_write_tokens"):
        assert row[column] is None, f"{column} was invented as {row[column]!r}"


def assert_metered(row: sqlite3.Row, wire: tuple[str, str, str, Callable[[], FastAPI]]) -> None:
    """The identity a row carries whatever happened to the request."""
    assert row["route"] == wire[0]
    assert row["model_requested"] == wire[2]
    assert row["model_used"] == wire[2]
    assert row["latency_ms"] is not None and row["latency_ms"] >= 0


# --- (a) the caller leaves while the upstream is still being waited on -------


@pytest.mark.parametrize("wire", WIRES, ids=[wire[0] for wire in WIRES])
async def test_a_caller_that_leaves_while_the_upstream_hangs_still_gets_one_row(
    db_path: Path, wire: tuple[str, str, str, Callable[[], FastAPI]]
) -> None:
    """The request was forwarded, so it is metered, whoever ends it.

    The upstream never answers, so the row carries no status the caller was ever
    shown, no token count it was never told, and the coded pair that says how
    far the request got: ``setup`` -- no upstream response ever existed -- and
    the caller, not the provider, as the reason it stopped.
    """
    app = build_app(hanging_upstream(wire), db_path)
    caller = await Caller(
        app, wire[1], body_for(wire[1], wire[2], stream=True)
    ).start()
    # The caller waits for a first byte for as long as it is prepared to.
    await asyncio.sleep(0.05)
    await caller.abandon()

    row = one_row(db_path)
    assert_metered(row, wire)
    assert row["status"] == "502"
    assert row["failure_stage"] == "setup"
    assert row["failure_type"] == "client_disconnect"
    assert_unknown_tokens(row)


# --- (b) the caller leaves mid-stream ---------------------------------------


@pytest.mark.parametrize("wire", WIRES, ids=[wire[0] for wire in WIRES])
async def test_a_caller_that_leaves_mid_stream_still_gets_one_row(
    db_path: Path, wire: tuple[str, str, str, Callable[[], FastAPI]]
) -> None:
    """Bytes were already relayed, so the row keeps the status that produced them.

    The stream was cut off by the caller, not by the provider: the pair says
    ``stream`` and the caller's own code rather than any transport code, and the
    upstream's 200 stands rather than the proxy's 502, because a 200 is what the
    caller was shown.  Nothing is counted -- the truncated stream reported no
    usage.
    """
    app = build_app(wire[3](), db_path)
    caller = await Caller(
        app, wire[1], body_for(wire[1], wire[2], stream=True), leave_after=2
    ).start()
    await caller.finish()

    assert caller.exc is None, f"the call failed outright: {caller.exc!r}"
    row = one_row(db_path)
    assert_metered(row, wire)
    assert row["status"] == "200"
    assert row["failure_stage"] == "stream"
    assert row["failure_type"] == "client_disconnect"
    assert_unknown_tokens(row)


# --- (c) the upstream dies mid-stream ---------------------------------------


@pytest.mark.parametrize("wire", WIRES, ids=[wire[0] for wire in WIRES])
async def test_an_upstream_that_dies_mid_stream_gets_one_row(
    db_path: Path, wire: tuple[str, str, str, Callable[[], FastAPI]]
) -> None:
    """A provider that dies after two chunks: one coded row, never two.

    The caller read every chunk there was, so the stream ends on its own; the
    row still has to exist, and it still has to blame the provider (``stream``
    plus a transport code) rather than the caller who did nothing wrong.
    """
    app = build_app(dying_upstream(wire), db_path)
    caller = await Caller(app, wire[1], body_for(wire[1], wire[2], stream=True)).start()
    await caller.finish()

    row = one_row(db_path)
    assert_metered(row, wire)
    assert row["status"] == "502"
    assert row["failure_stage"] == "stream"
    assert row["failure_type"] == "read_error"
    assert_unknown_tokens(row)


# --- (d) the first body byte never arrives ----------------------------------


@pytest.mark.parametrize("wire", WIRES, ids=[wire[0] for wire in WIRES])
async def test_a_first_chunk_timeout_fails_over_and_records_the_timeout(
    db_path: Path, wire: tuple[str, str, str, Callable[[], FastAPI]]
) -> None:
    """A provider that sends headers and then goes silent is a 504-shaped miss.

    Nothing has reached the caller yet, so the request can still move to the
    next model.  The row names the timeout that caused the move and the model
    that actually served the turn.
    """
    seen: list[str] = []
    app = build_routed_app(
        first_chunk_transport(wire, seen),
        db_path,
        first_chunk_timeout=0.03,
        stream_idle_timeout=0.2,
    )
    caller = await Caller(app, wire[1], body_for(wire[1], SLOW_MODEL, stream=True)).start()
    await caller.finish()

    assert caller.exc is None, f"the call failed outright: {caller.exc!r}"
    assert seen == [SLOW_MODEL, FAST_MODEL]
    row = one_row(db_path)
    assert row["model_requested"] == SLOW_MODEL
    assert row["model_used"] == FAST_MODEL
    assert row["status"] == "200"
    assert row["failure_stage"] == "setup"
    assert row["failure_type"] == "timeout"


# --- (e) the stream stalls after its first byte ------------------------------


@pytest.mark.parametrize("wire", WIRES, ids=[wire[0] for wire in WIRES])
async def test_a_stream_that_stalls_after_its_first_byte_times_out_without_failover(
    db_path: Path, wire: tuple[str, str, str, Callable[[], FastAPI]]
) -> None:
    """The caller has already seen a byte, so the only honest ending is a row."""
    seen: list[str] = []
    app = build_app(
        stalling_upstream(wire, seen),
        db_path,
        first_chunk_timeout=0.05,
        stream_idle_timeout=0.03,
    )
    caller = await Caller(app, wire[1], body_for(wire[1], wire[2], stream=True)).start()
    await caller.finish()

    assert seen == [wire[2]], "a stream already started must not be failed over"
    row = one_row(db_path)
    assert row["model_used"] == wire[2]
    assert row["status"] == "502"
    assert row["failure_stage"] == "stream"
    assert row["failure_type"] == "timeout"


@pytest.mark.parametrize("wire", WIRES, ids=[wire[0] for wire in WIRES])
async def test_a_slow_but_alive_stream_is_not_cut_off(
    db_path: Path, wire: tuple[str, str, str, Callable[[], FastAPI]]
) -> None:
    """The idle deadline is per chunk, not a cap on the whole stream."""
    app = build_app(
        slow_upstream(wire, chunks=4, gap=0.02),
        db_path,
        first_chunk_timeout=0.05,
        stream_idle_timeout=0.05,
    )
    caller = await Caller(app, wire[1], body_for(wire[1], wire[2], stream=True)).start()
    await caller.finish()

    assert caller.exc is None, f"the call failed outright: {caller.exc!r}"
    body = b"".join(caller.chunks)
    assert (b"chunk-3" if wire[0] == "chat" else b"survivor") in body
    row = one_row(db_path)
    assert row["status"] == "200"
    assert row["failure_stage"] is None
    assert row["failure_type"] is None


# --- flags ------------------------------------------------------------------


def test_serve_timeout_flags_default_and_override() -> None:
    parser = cli.build_parser()
    defaults = parser.parse_args(["serve"])
    assert defaults.first_chunk_timeout == 60.0
    assert defaults.stream_idle_timeout == 120.0

    explicit = parser.parse_args(
        ["serve", "--first-chunk-timeout", "1.5", "--stream-idle-timeout", "2.5"]
    )
    assert explicit.first_chunk_timeout == 1.5
    assert explicit.stream_idle_timeout == 2.5


# --- normal completion ------------------------------------------------------


@pytest.mark.parametrize("wire", WIRES, ids=[wire[0] for wire in WIRES])
@pytest.mark.parametrize("streaming", [False, True], ids=["buffered", "streamed"])
async def test_a_completed_request_still_gets_exactly_one_row(
    db_path: Path,
    wire: tuple[str, str, str, Callable[[], FastAPI]],
    streaming: bool,
) -> None:
    """The row a finished request always had: one of them, and a success.

    A stream that runs to its end must not gain a second row from the teardown
    path the disconnect cases use, and a stream that ran to its end is not a
    failure: neither coded column is set.
    """
    app = build_app(wire[3](), db_path)
    caller = await Caller(
        app, wire[1], body_for(wire[1], wire[2], stream=streaming)
    ).start()
    await caller.finish()

    assert caller.exc is None, f"the call failed outright: {caller.exc!r}"
    row = one_row(db_path)
    assert_metered(row, wire)
    assert row["status"] == "200"
    assert row["failure_stage"] is None
    assert row["failure_type"] is None


async def test_teardown_after_a_disconnect_also_closes_the_upstream(
    db_path: Path,
) -> None:
    """A caller that leaves mid-stream must not leak the upstream response.

    The teardown does two things, and doing only the first would trade one
    silent gap for a connection leak: the upstream response is released *and*
    the row is written.
    """
    closed = {"done": False}

    async def chunks() -> AsyncIterator[bytes]:
        try:
            for index in range(6):
                yield sse(
                    {
                        "id": "chatcmpl-release",
                        "object": "chat.completion.chunk",
                        "model": MODEL,
                        "choices": [
                            {"index": 0, "delta": {"content": f"c{index} "}, "finish_reason": None}
                        ],
                    }
                )
                await asyncio.sleep(0.01)
        finally:
            closed["done"] = True

    async def chat(request: Request) -> Response:
        await request.body()
        return StreamingResponse(chunks(), media_type="text/event-stream")

    app = build_app(replace_route(create_mock_upstream(), CHAT_PATH, chat), db_path)
    caller = await Caller(
        app, CHAT_PATH, body_for(CHAT_PATH, MODEL, stream=True), leave_after=2
    ).start()
    await caller.finish()

    for _ in range(50):
        if closed["done"]:
            break
        await asyncio.sleep(0.02)
    assert closed["done"], "the upstream response was never closed after the caller left"
    row = one_row(db_path)
    assert row["failure_type"] == "client_disconnect"
    assert row["status"] == "200"