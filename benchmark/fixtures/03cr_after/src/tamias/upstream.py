"""Shared upstream request handling for the metered routes.

All three metered routes (chat completions, responses, messages) call the
upstream in the same two ways -- a plain send, and a send that streams the
response body -- and fail in the same ways.  Classifying those failures here,
instead of in each route, gives every route the same coded ``stage``/``type``
pair for its failure-ledger row and the same deliberate 502-class response.

A ledger row is metadata only: ``stage`` is ``setup`` or ``stream`` and
``type`` is one of the short codes :func:`classify_http_error` produces.  The
original exception text, response bodies and credentials never reach the row.

The module also carries the two pieces of shared plumbing those routes need to
keep the row when the request around it is being torn down: :func:`shielded`
runs a piece of teardown work past a cancellation, and
:class:`TrackedStreamingResponse` closes a streaming body at a deterministic
moment instead of whenever the garbage collector reaches it.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable
from typing import Any

import httpx
from fastapi.responses import StreamingResponse

logger = logging.getLogger("tamias.upstream")

# The stage at which the failure happened.  ``setup`` means the send itself
# failed, so there is no upstream response to relay and the proxy answers with
# a 502 of its own.  ``stream`` means the response started but died while its
# body was being read.
SETUP = "setup"
STREAM = "stream"

# Failure types, ordered so the most specific class is tested first: httpx's
# hierarchy is shallow, and `ConnectTimeout` is not a `ConnectError`.
_CLASSIFICATIONS = (
    (httpx.ConnectTimeout, "connect_timeout"),
    (httpx.ReadTimeout, "read_timeout"),
    (httpx.ConnectError, "connect_error"),
    (httpx.ReadError, "read_error"),
    (httpx.ProtocolError, "protocol_error"),
    (httpx.TimeoutException, "timeout"),
    (httpx.HTTPError, "transport"),
)


def classify_http_error(exc: Exception) -> str:
    """A short coded failure type for an upstream transport exception.

    ``exc`` needs not be an ``httpx.HTTPError``: a non-httpx exception still
    yields ``"transport"``, so a route that catches broadly can name it without
    storing any of its text.
    """
    for error_type, code in _CLASSIFICATIONS:
        if isinstance(exc, error_type):
            return code
    return "transport"


class UpstreamFailure(Exception):
    """A transport-level upstream failure, coded and never carrying raw text.

    ``stage`` is :data:`SETUP` or :data:`STREAM`; ``failure_type`` is one of
    the codes from :func:`classify_http_error`.  The original exception is
    chained for logging, but nothing derived from it is written to the ledger.
    """

    def __init__(self, stage: str, failure_type: str) -> None:
        super().__init__(stage, failure_type)
        self.stage = stage
        self.failure_type = failure_type


async def send(
    client: httpx.AsyncClient, request: httpx.Request, *, stream: bool = False
) -> httpx.Response:
    """Send ``request`` through ``client``, turning transport errors into a coded failure.

    A failure here means the request never produced an upstream response body,
    so the caller answers the client with a 502 and records one ledger row
    carrying ``UpstreamFailure.stage`` and ``.failure_type``.
    """
    try:
        return await client.send(request, stream=stream)
    except httpx.HTTPError as exc:
        raise UpstreamFailure(SETUP, classify_http_error(exc)) from exc


#: The failure type for a request whose *client* walked away.  Nothing in
#: :func:`classify_http_error` fits it: every one of those codes names what the
#: provider did, and a disconnect is the one case where the provider was fine
#: and the caller stopped listening.  It is still a failure row rather than a
#: success one, because the upstream was paid for a turn never received.
CLIENT_DISCONNECT = "client_disconnect"

#: The two deadlines a streamed upstream response has to meet.  The first is
#: time-to-first-body-byte: a provider that accepts the request and then goes
#: quiet has not served anything yet, so the request can still fail over.  The
#: second is the longest silence *between* chunks after the stream has started;
#: it is a per-chunk deadline, not a cap on total duration, so a slow but live
#: answer is never cut off merely for taking a long time.
DEFAULT_FIRST_CHUNK_TIMEOUT_SECONDS = 60.0
DEFAULT_STREAM_IDLE_TIMEOUT_SECONDS = 120.0


def _timeout_failure(stage: str) -> UpstreamFailure:
    """The coded failure for a deadline that elapsed before the next chunk."""
    return UpstreamFailure(stage, "timeout")


async def first_chunk(
    upstream: httpx.Response, timeout: float
) -> tuple[bytes, AsyncIterator[bytes]]:
    """Read the first body chunk within ``timeout`` seconds.

    The response headers have arrived, but no byte has been relayed to the
    caller yet, so a timeout here is still a ``setup`` failure: the request can
    be retried on another model before the client sees a response.  The
    iterator is returned with the chunk already consumed, so the streaming
    generator can relay it without a second read.
    """
    iterator = upstream.aiter_bytes()
    try:
        chunk = await asyncio.wait_for(iterator.__anext__(), timeout)
    except TimeoutError as exc:
        raise _timeout_failure(SETUP) from exc
    except StopAsyncIteration:
        return b"", iterator
    return chunk, iterator


async def timed_chunks(
    iterator: AsyncIterator[bytes],
    first: bytes,
    idle_timeout: float,
) -> AsyncIterator[bytes]:
    """Relay ``first`` and then every later chunk under a per-chunk deadline.

    A timeout here happens after at least one byte has reached the caller, so
    it is a ``stream`` failure and cannot be failed over; the row is the only
    place the caller can learn why the answer stopped.
    """
    if first:
        yield first
    while True:
        try:
            chunk = await asyncio.wait_for(iterator.__anext__(), idle_timeout)
        except TimeoutError as exc:
            raise _timeout_failure(STREAM) from exc
        except StopAsyncIteration:
            return
        yield chunk


def stream_failure(
    failure: UpstreamFailure | None, client_gone: bool
) -> tuple[str | None, str | None]:
    """The coded pair a streamed row carries, given how its stream ended.

    Three endings, three rows.  The upstream itself failing keeps its own pair,
    because that is a fact about the provider.  A client that walked away gets
    ``stream``/:data:`CLIENT_DISCONNECT`: the provider was fine, the caller
    stopped listening, and the two must never be confused afterwards.  A stream
    that simply finished has neither, and its row is a success.
    """
    if failure is not None:
        return failure.stage, failure.failure_type
    if client_gone:
        return STREAM, CLIENT_DISCONNECT
    return None, None


async def shielded(coro: Awaitable[Any]) -> None:
    """Await a piece of teardown work even though this request is being cancelled.

    A cancellation is delivered at the next ``await``, so the ordinary way of
    finishing up -- an ``await`` inside a ``finally`` -- is precisely the code
    that gets interrupted, and the row recording the interrupted request is the
    one thing that still has to reach the disk.  Shielding hands the work to a
    task of its own, which the cancellation of the request does not reach, and
    returns as soon as the shield is interrupted.

    A cancellation arriving here is swallowed rather than propagated: the caller
    is in a ``finally`` (or already unwinding), so delivering it again would
    abandon the very write it was trying to make.  The original cancellation
    still propagates from wherever it was raised.
    """
    try:
        await asyncio.shield(coro)
    except asyncio.CancelledError:
        pass
    except Exception:
        # Teardown work must not turn into a second failure on top of the one
        # being unwound; losing the write is already logged by the writer.
        logger.exception("shielded teardown work failed; the request stands")


class TrackedStreamingResponse(StreamingResponse):
    """A streaming response that closes its body iterator when it is cancelled.

    Starlette cancels the streaming task when a client disconnects and leaves
    the body iterator suspended at its last ``yield``; it is closed later, when
    the collector gets to it.  An async generator runs its ``finally`` -- where
    every metered route writes the ledger row -- only when it is closed, so a
    request whose caller walked away would be metered whenever the collector
    ran, if it ran at all.  Closing it here makes that moment deterministic.
    """

    async def stream_response(self, send: Any) -> None:
        try:
            await super().stream_response(send)
        except BaseException:
            # Cancelled, or dead for another reason: the client is gone either
            # way, and the body still has to be closed for its own ``finally``.
            # Shielded, so a second delivery of the cancellation cannot stop the
            # close before it has thrown GeneratorExit into the body.
            await shielded(self.body_iterator.aclose())
            raise