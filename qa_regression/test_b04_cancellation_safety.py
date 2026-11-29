"""B-04: cancellation must never strand a never-forwarded money hold.

The independent QA version blocked ``ledger.try_reserve`` in a worker thread and
then waited three event-loop turns for a shielded finalizer.  The corrected
candidate deliberately performs admission synchronously in the request task, so
that lifecycle no longer exists.  These tests synchronise instead on the real
production boundary: ``own_request_reservation`` assigns the exact hold to the
request task at admission, and ``release_unforwarded_reservation`` is the
supervised cleanup that releases it when cancellation arrives before any bytes
are forwarded.
"""

from __future__ import annotations

import asyncio
import threading
from decimal import Decimal
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from helpers import (
    PAID,
    STRONG,
    CountingTransport,
    FakeStore,
    build_app,
    chat_body,
    event_rows,
    messages_body,
    reservation_rows,
    strict_sheet,
)

from tamias import anthropic_adapter, proxy
from tamias.budget import CURRENT_REQUEST_RESERVATION, UNBOUNDED_CUTOFF
from tamias.demo_upstream import asgi_scope
from tamias.keys import KeyStore


class ReleaseObserver:
    """Synchronously observe the exact hold the request task owns on cleanup."""

    def __init__(self) -> None:
        # Both route modules import the helper directly, so both symbols are
        # observed; neither production call site is changed.
        self.original = proxy.release_unforwarded_reservation
        self.adapter_original = anthropic_adapter.release_unforwarded_reservation
        self.done = asyncio.Event()
        self.snapshots: list[tuple[str, int | None, bool] | None] = []
        self.results: list[bool] = []

    def __call__(self, ledger: Any) -> bool:
        ownership = CURRENT_REQUEST_RESERVATION.get()
        self.snapshots.append(
            None
            if ownership is None
            else (ownership.key_id, ownership.reservation_id, ownership.forwarded)
        )
        result = self.original(ledger)
        self.results.append(result)
        self.done.set()
        return result


class AsgiCaller:
    """An ASGI caller that can tear down the request task deterministically."""

    def __init__(self, app: FastAPI, path: str, body: bytes, token: str) -> None:
        self.body = body
        self.request = httpx.Request(
            "POST",
            "http://proxy.test" + path,
            content=body,
            headers={
                "content-type": "application/json",
                "authorization": f"Bearer {token}",
                "x-api-key": "sk-ant-mock-key",
                "anthropic-version": "2023-06-01",
            },
        )
        self.gone = asyncio.Event()
        self._body_sent = False
        self._task = asyncio.create_task(app(asgi_scope(self.request), self.receive, self.send))

    async def receive(self) -> dict[str, Any]:
        if not self._body_sent:
            self._body_sent = True
            return {"type": "http.request", "body": self.body, "more_body": False}
        await self.gone.wait()
        return {"type": "http.disconnect"}  # pragma: no cover

    async def send(self, message: dict[str, Any]) -> None:
        return None

    async def cancel(self) -> None:
        self.gone.set()
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass


async def _wait_event(event: threading.Event) -> None:
    ready = await asyncio.to_thread(event.wait, 5)
    assert ready, "test barrier timed out"


async def _wait_for_event(ledger: Any, key_id: str) -> dict[str, Any]:
    """Wait on the real ledger event lifecycle, not a fixed number of turns."""
    for _ in range(200):
        report = ledger.reconcile(key_id)
        if report["event_count"]:
            return report
        await asyncio.sleep(0.01)
    return ledger.reconcile(key_id)


async def _cancel_before_forward(
    app: FastAPI, token: str, key_id: str, *, messages_wire: bool
) -> tuple[ReleaseObserver, dict[str, Any]]:
    """Cancel at the audited pre-forward boundary after admission has committed."""
    observer = ReleaseObserver()
    boundary = asyncio.Event()
    original_own = proxy.own_request_reservation
    at_boundary: list[tuple[str, int | None, bool] | None] = []

    def own_then_cancel(
        key_id: str, reservation_id: int | None
    ) -> tuple[str, int | None, bool]:
        # Ownership is assigned in the same synchronous step as admission and
        # before any provider bytes are sent.  Snapshot the exact identity the
        # handler now owns, then inject cancellation at that deterministic
        # boundary.  This hook is shared by the chat and Messages wires.
        ownership = original_own(key_id, reservation_id)
        at_boundary.append(
            (ownership.key_id, ownership.reservation_id, ownership.forwarded)
        )
        boundary.set()
        raise asyncio.CancelledError

    proxy.own_request_reservation = own_then_cancel  # type: ignore[assignment]
    proxy.release_unforwarded_reservation = observer  # type: ignore[assignment]
    anthropic_adapter.release_unforwarded_reservation = observer  # type: ignore[assignment]

    path = "/v1/messages" if messages_wire else "/v1/chat/completions"
    body = messages_body(STRONG) if messages_wire else chat_body(STRONG)
    caller = AsgiCaller(app, path, body, token)
    try:
        await asyncio.wait_for(boundary.wait(), timeout=5)
        assert len(at_boundary) == 1 and at_boundary[0] is not None, at_boundary
        assert at_boundary[0][0] == key_id
        assert at_boundary[0][1] is not None
        assert at_boundary[0][2] is False, "cancellation must precede forwarding"
        await asyncio.wait_for(observer.done.wait(), timeout=5)
        await caller.cancel()
    finally:
        proxy.own_request_reservation = original_own  # type: ignore[assignment]
        proxy.release_unforwarded_reservation = observer.original  # type: ignore[assignment]
        anthropic_adapter.release_unforwarded_reservation = (  # type: ignore[assignment]
            observer.adapter_original
        )
    return observer, {"reservation_id": at_boundary[0][1]}


def _assert_zero_release(
    ledger: Any,
    key_id: str,
    reservation_id: int | set[int],
    *,
    expected_events: int = 1,
) -> None:
    expected_ids = (
        {reservation_id} if isinstance(reservation_id, int) else set(reservation_id)
    )
    events = event_rows(ledger, key_id)
    assert len(events) == expected_events, events
    for event in events:
        assert event["reservation_id"] in expected_ids
        assert event["usd_micros"] == 0
        assert Decimal(str(event["charged_usd"] or 0)) == 0
        assert event["settlement_source"].startswith("administrative_resolution")


def _strict_app(transport: httpx.AsyncBaseTransport, db: object = ":memory:"):
    store = FakeStore()
    keys = KeyStore(db)
    key, token = keys.issue(label="strict", models=[STRONG], budget_usd="0.010")
    app = build_app(
        store,
        strict_sheet(),
        mode="off",
        transport=transport,
        key_store=keys,
        request_ceiling_usd="0.25",
        strict_budget=True,
        strict_budget_input_upper_tokens=4096,
    )
    return app, keys, token, key.key_id


@pytest.mark.asyncio
async def test_b04_chat_cancellation_during_reservation_leaves_no_hold() -> None:
    transport = CountingTransport(FastAPI())
    app, keys, token, key_id = _strict_app(transport)
    try:
        observer, held = await _cancel_before_forward(
            app, token, key_id, messages_wire=False
        )
        assert transport.calls == [], "a cancelled reservation must not be forwarded"
        assert observer.results == [True]
        assert observer.snapshots == [(key_id, held["reservation_id"], False)]
        ledger = app.state.budget_ledger
        assert reservation_rows(ledger, key_id) == []
        _assert_zero_release(ledger, key_id, held["reservation_id"])
        assert ledger.spend_micros(key_id, UNBOUNDED_CUTOFF) == 0
    finally:
        keys.close()


@pytest.mark.asyncio
async def test_b04_messages_cancellation_during_reservation_leaves_no_hold() -> None:
    transport = CountingTransport(FastAPI())
    app, keys, token, key_id = _strict_app(transport)
    try:
        observer, held = await _cancel_before_forward(
            app, token, key_id, messages_wire=True
        )
        assert transport.calls == []
        assert observer.results == [True]
        assert observer.snapshots == [(key_id, held["reservation_id"], False)]
        ledger = app.state.budget_ledger
        assert reservation_rows(ledger, key_id) == []
        _assert_zero_release(ledger, key_id, held["reservation_id"])
        assert ledger.spend_micros(key_id, UNBOUNDED_CUTOFF) == 0
    finally:
        keys.close()


@pytest.mark.asyncio
async def test_b04_repeated_cancellation_leaves_no_accumulated_holds() -> None:
    """Repeated cancellation must not lock one key or mutate another's hold."""
    transport = CountingTransport(FastAPI())
    app, keys, token, key_id = _strict_app(transport)
    try:
        ledger = app.state.budget_ledger
        sentinel_key, _ = keys.issue(
            label="sentinel", models=[STRONG], budget_usd="0.010"
        )
        sentinel = ledger.try_reserve(
            sentinel_key.key_id,
            limits=sentinel_key.limits,
            model=STRONG,
            ceiling_usd=Decimal("0.004224"),
        )
        assert sentinel.allowed and sentinel.reservation_id is not None
        sentinel_rows = reservation_rows(ledger, sentinel_key.key_id)

        held_ids: set[int] = set()
        for _ in range(2):
            observer, held = await _cancel_before_forward(
                app, token, key_id, messages_wire=False
            )
            assert observer.snapshots == [(key_id, held["reservation_id"], False)]
            held_ids.add(held["reservation_id"])

        assert transport.calls == []
        report = ledger.reconcile(key_id)
        assert report["reservation_count"] == 0
        assert report["reserved_micros"] == 0
        assert report["settled_micros"] == 0
        _assert_zero_release(ledger, key_id, held_ids, expected_events=2)
        assert ledger.spend_micros(key_id, UNBOUNDED_CUTOFF) == 0
        # Exact ownership: the sentinel's independent hold was never touched.
        assert reservation_rows(ledger, sentinel_key.key_id) == sentinel_rows
        assert event_rows(ledger, sentinel_key.key_id) == []
    finally:
        keys.close()


@pytest.mark.asyncio
async def test_b04_cancellation_cleanup_survives_shutdown(
    tmp_path: object,
) -> None:
    """The zero-cost release is persisted, not dependent on a live worker."""
    db = tmp_path / "keys.db"
    transport = CountingTransport(FastAPI())
    app, keys, token, key_id = _strict_app(transport, db=db)
    try:
        observer, held = await _cancel_before_forward(
            app, token, key_id, messages_wire=False
        )
        assert observer.results == [True]
        assert observer.snapshots == [(key_id, held["reservation_id"], False)]
    finally:
        keys.close()  # worker/database shutdown

    reopened = KeyStore(db)
    try:
        ledger = reopened.budget(strict=True)
        assert reservation_rows(ledger, key_id) == []
        _assert_zero_release(ledger, key_id, held["reservation_id"])
        assert ledger.spend_micros(key_id, UNBOUNDED_CUTOFF) == 0
    finally:
        reopened.close()


def test_b04_never_forwarded_hold_is_resolved_by_exact_identity() -> None:
    """Ledger-level acceptance: an operator proves non-forwarding and releases it."""
    keys = KeyStore(":memory:")
    try:
        key, _token = keys.issue(label="strict", models=[PAID], budget_usd="0.010")
        ledger = keys.budget(strict=True)
        reserve = ledger.try_reserve(
            key.key_id,
            limits=key.limits,
            model=PAID,
            ceiling_usd=Decimal("0.004224"),
        )
        assert reserve.allowed and reserve.reservation_id is not None
        rows = reservation_rows(ledger, key.key_id)
        assert [row["reservation_id"] for row in rows] == [reserve.reservation_id]

        assert ledger.resolve_uncertain(
            key.key_id, reserve.reservation_id, usd=Decimal("0")
        )
        assert reservation_rows(ledger, key.key_id) == []
        event = event_rows(ledger, key.key_id)[-1]
        assert event["reservation_id"] == reserve.reservation_id
        assert event["settlement_source"].startswith("administrative_resolution")
        assert event["usd_micros"] == 0
        assert ledger.spend_micros(key.key_id, UNBOUNDED_CUTOFF) == 0
    finally:
        keys.close()


def test_b04_wrong_reservation_identity_cannot_release_a_hold() -> None:
    keys = KeyStore(":memory:")
    try:
        key, _token = keys.issue(label="strict", models=[PAID], budget_usd="1.00")
        ledger = keys.budget(strict=True)
        first = ledger.try_reserve(
            key.key_id, limits=key.limits, model=PAID, ceiling_usd=Decimal("0.01")
        )
        second = ledger.try_reserve(
            key.key_id, limits=key.limits, model=PAID, ceiling_usd=Decimal("0.01")
        )
        assert first.allowed and second.allowed
        assert not ledger.resolve_uncertain(
            key.key_id, first.reservation_id + 999, usd=Decimal("0")
        )
        assert len(reservation_rows(ledger, key.key_id)) == 2
        assert ledger.resolve_uncertain(
            key.key_id, second.reservation_id, usd=Decimal("0")
        )
        assert [row["reservation_id"] for row in reservation_rows(ledger, key.key_id)] == [
            first.reservation_id
        ]
    finally:
        keys.close()


def test_b04_uncertain_upstream_outcome_is_never_released_at_zero() -> None:
    """Conservative control: a request that may bill must keep its ceiling."""
    keys = KeyStore(":memory:")
    try:
        key, _token = keys.issue(label="strict", models=[PAID], budget_usd="0.010")
        ledger = keys.budget(strict=True)
        reserve = ledger.try_reserve(
            key.key_id,
            limits=key.limits,
            model=PAID,
            ceiling_usd=Decimal("0.004224"),
        )
        assert reserve.allowed
        assert ledger.settle(key.key_id, usd=None, model=PAID) is False  # no identity
        assert len(reservation_rows(ledger, key.key_id)) == 1
        assert ledger.settle(
            key.key_id,
            usd=None,
            model=PAID,
            reservation_id=reserve.reservation_id,
            conservative=True,
        )
        event = event_rows(ledger, key.key_id)[-1]
        assert event["settlement_source"] == "unknown_cost_charged_ceiling"
        assert event["usd_micros"] > 0
    finally:
        keys.close()


class HangingTransport(httpx.AsyncBaseTransport):
    def __init__(self) -> None:
        self.entered = threading.Event()
        self.proceed = threading.Event()
        self.calls = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        self.entered.set()
        ready = await asyncio.to_thread(self.proceed.wait, 5)
        assert ready, "upstream barrier timed out"
        return httpx.Response(502, json={"error": {"message": "late"}})


@pytest.mark.asyncio
async def test_b04_uncertain_forwarded_request_is_not_zero_released() -> None:
    """A cancelled-but-forwarded request may settle at the ceiling, never at zero."""
    transport = HangingTransport()
    app, keys, token, key_id = _strict_app(transport)
    try:
        caller = AsgiCaller(
            app, "/v1/chat/completions", chat_body(STRONG), token
        )
        await _wait_event(transport.entered)
        await caller.cancel()
        transport.proceed.set()
        ledger = app.state.budget_ledger
        report = await _wait_for_event(ledger, key_id)
        assert report["settled_micros"] > 0 or report["reserved_micros"] > 0, (
            "an uncertain billable request must not vanish at zero cost"
        )
        assert transport.calls == 1, "this case must prove the request was forwarded"
    finally:
        keys.close()
