"""Hardening tests for privacy: nothing from a conversation may ever be written down.

The promise under test is the project's own: no prompt text, no response text and
no credentials are persisted, and a session is recorded as a digest rather than as
content.  These tests read the SQLite file as *bytes*, not just the columns the
code knows about, so anything smuggled into the file -- a stray column, a journal
entry, a blob -- is caught too.

``--verbose`` is checked as well, because "never stored" is not much of a promise
if the same text is printed to the terminal: whatever the user can see, someone
reading the log can keep.  Every defect this suite once recorded has been fixed
in ``src/``, so nothing is marked ``xfail`` and a failure here is a real
regression.
"""

from __future__ import annotations

import ipaddress
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from mock_upstream import StreamingASGITransport

from tamias import cli, proxy, store
from tamias.pricing import load_price_sheet
from tamias.router import EASY_TOOLS, RouterConfig
from tamias.store import Store

# Markers that must never turn up in the database file or in a log line.  Each is
# unique enough that a match means the text was written down, not a coincidence.
PROMPT_SECRET = "s3cr3t-user-prompt-7f2a91"
SYSTEM_SECRET = "s3cr3t-system-prompt-4c18b0"
REPLY_SECRET = "s3cr3t-assistant-reply-9de3f7"
API_KEY = "sk-live-abcdef0123456789-do-not-store"
SESSION_SECRET = "s3cr3t-explicit-session-b9d2c1"
ALL_SECRETS = (PROMPT_SECRET, SYSTEM_SECRET, REPLY_SECRET, API_KEY, SESSION_SECRET)

CHAT_PATH = proxy.CHAT_PATH
STRONG = "gpt-strong"
CHEAP = "gpt-cheap"
PROXY_URL = "http://proxy.test"

PRICES = f"""
date = "2026-10-04"

[{STRONG}]
input = 3.0
output = 15.0
cached_input = 0.3
cache_write = 3.75

[{CHEAP}]
input = 0.25
output = 1.25
cached_input = 0.025
cache_write = 0.3
"""

CONFIG = RouterConfig(easy_tools=EASY_TOOLS, cheap_model=CHEAP, strong_model=STRONG)

USAGE = {
    "prompt_tokens": 41,
    "completion_tokens": 13,
    "total_tokens": 54,
    "prompt_tokens_details": {"cached_tokens": 5},
}


# --- fixtures and helpers ----------------------------------------------------


@pytest.fixture
def prices_path(tmp_path: Path) -> Path:
    path = tmp_path / "prices.toml"
    path.write_text(PRICES, encoding="utf-8")
    return path


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "requests.db"


# An upstream that answers with text nobody is allowed to keep: both its own reply
# and the prompt it was sent come back inside the assistant message, so any code
# path that stores "what was said" is caught by the same search.
upstream = FastAPI()


@upstream.post(CHAT_PATH)
async def private_chat(request: Request) -> Response:
    await request.body()
    return JSONResponse(
        {
            "id": "chatcmpl-private",
            "object": "chat.completion",
            "model": STRONG,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": f"{REPLY_SECRET} {PROMPT_SECRET}"},
                }
            ],
            "usage": USAGE,
        }
    )


def secret_body(text: str = PROMPT_SECRET) -> bytes:
    return json.dumps(
        {
            "model": STRONG,
            "messages": [
                {"role": "system", "content": SYSTEM_SECRET},
                {"role": "user", "content": text},
            ],
            "stream": False,
        }
    ).encode()


def build_proxy(db_path: Path, prices_path: Path) -> tuple[FastAPI, Store]:
    store_ = Store(db_path)
    app = proxy.create_app(
        "http://upstream.invalid",
        store_,
        load_price_sheet(prices_path),
        "shadow",
        config=CONFIG,
        transport=StreamingASGITransport(upstream),
    )
    return app, store_


def upstream_answering(response_id: Any) -> FastAPI:
    """A mock upstream whose response carries ``response_id`` in its ``id`` field.

    The response id is the one part of a response body that reaches the log, so a
    test has to be able to choose it: a real id, an id with a space in it, or one
    past the length cap.
    """
    app = FastAPI()

    @app.post(CHAT_PATH)
    async def chat(request: Request) -> Response:
        await request.body()
        return JSONResponse(
            {
                "id": response_id,
                "object": "chat.completion",
                "model": STRONG,
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": f"{REPLY_SECRET} {PROMPT_SECRET}",
                        },
                    }
                ],
                "usage": USAGE,
            }
        )

    return app


def build_proxy_answering(
    db_path: Path, prices_path: Path, response_id: Any
) -> tuple[FastAPI, Store]:
    """The proxy in front of an upstream that answers with ``response_id``."""
    request_log = Store(db_path)
    app = proxy.create_app(
        "http://upstream.invalid",
        request_log,
        load_price_sheet(prices_path),
        "shadow",
        config=CONFIG,
        transport=StreamingASGITransport(upstream_answering(response_id)),
    )
    return app, request_log


@asynccontextmanager
async def proxy_client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=StreamingASGITransport(app), base_url=PROXY_URL, timeout=None
    ) as client:
        yield client


def send(secret: str = API_KEY) -> dict[str, str]:
    return {"content-type": "application/json", "authorization": f"Bearer {secret}"}


async def send_secret_request(
    app: FastAPI, *, key: str = API_KEY, text: str = PROMPT_SECRET
) -> dict[str, Any]:
    """One request whose every text field is a secret, answered by the mock upstream."""
    async with proxy_client(app) as client:
        response = await client.post(CHAT_PATH, content=secret_body(text), headers=send(key))
    assert response.status_code == 200, response.text
    return response.json()


def db_bytes(db_path: Path) -> bytes:
    # WAL keeps committed rows in the sidecar until a checkpoint, so the file
    # on disk is the main database plus whatever -wal holds.
    return b"".join(
        path.read_bytes()
        for path in [db_path, db_path.with_name(db_path.name + "-wal")]
        if path.exists()
    )


def row_text(row: Any) -> str:
    """Every stored value, flattened, so a secret anywhere in the row shows up."""
    return " | ".join("" if value is None else str(value) for value in tuple(row))


# --- the schema cannot hold text ---------------------------------------------


# The pinned schema, in order.  The three audit columns Steps 1-2 added are
# appended at the end rather than slotted into the middle, because that is the
# only place ALTER TABLE can put them: a fresh table and a migrated one must
# declare the same order.
EXPECTED_COLUMNS = (
    "ts",
    "session_id",
    "model_requested",
    "model_used",
    "input_tokens",
    "output_tokens",
    "cached_input_tokens",
    "cache_write_tokens",
    "cost_usd",
    "price_sheet_date",
    "latency_ms",
    "status",
    "decision_action",
    "decision_target_model",
    "decision_reason",
    "price_sheet",
    "price_simulated",
    "provider_cost_usd",
    "generation_id",
    "project",
    "effort_requested",
    "effort_used",
    "decision_target_effort",
    "computed_list_cost_usd",
    "cost_source",
    "failure_stage",
    "failure_type",
    "router_mode",
    "route",
    "path",
)

# Every column whose declared SQL type can hold text, and the single thing allowed
# to write it.  This is an allow-list, so a text column that is not justified here
# fails the test rather than being added quietly.  Nothing in it may be written
# from a request body, a response body or a header.
TEXT_COLUMN_ALLOW_LIST = {
    "ts": "the clock: datetime.now(UTC), formatted by the proxy",
    "session_id": (
        "a salted digest of the credential and the first messages, or of the "
        "client's explicit x-tamias-session id; never a verbatim header and "
        "never the digest's inputs"
    ),
    "model_requested": "the request body's `model` field, or the literal 'unknown'",
    "model_used": "the response's `model` field, or the requested one when absent",
    "price_sheet_date": "the `date` key of the price sheet, i.e. configuration",
    "status": "the upstream status code rendered as a string",
    "decision_action": "the router's own STAY or SWITCH",
    "decision_target_model": "the configured cheap model",
    "decision_reason": (
        "a literal the router builds, or a tool name that already matched "
        "RouterConfig.easy_tools, i.e. configuration"
    ),
    # price_sheet is the one column Steps 1-2 added that holds caller-supplied
    # text, and the only reason the allow-list above needed one: it is the id of
    # the price sheet the number came from.  Its value is written from
    # configuration alone -- proxy.record() passes `sheet.source`, the --prices
    # path the operator started the proxy with -- and never from a request or a
    # response.  test_request_text_never_lands_in_any_column is what holds it to
    # that: a prompt lands in no column at all, this one included.
    "price_sheet": "configuration: the --prices sheet path (store.Store log_request keyword)",
    # generation_id is the second column a value from outside reaches, and the
    # only one fed by a *response* body rather than by configuration: it is the
    # provider's own `id` field, kept so scripts/reconcile_live.py can look the
    # generation up.  It is allowed on shape, not on trust --
    # store.sanitize_generation_id keeps a bare id of at most 128 characters
    # matching [A-Za-z0-9_.:-]+ and stores NULL for anything else, an id with a
    # space in it included.  The tests below hold it to that: a valid id is
    # stored verbatim, an id with a space or over the length cap becomes NULL,
    # and "SECRET-PROMPT" from the request lands in no column at all.  Note the
    # limit of the guarantee: `-` is legal in a real id, so shape excludes
    # prose-with-spaces, it does not exclude every string that reads like text.
    "generation_id": (
        "the response's own `id`, only via store.sanitize_generation_id "
        "(bare identifier, <= 128 chars) or NULL"
    ),
    # Filled only from client configuration (/p/<name> or X-Tamias-Project),
    # never from a prompt or response, and sanitized to a bounded identifier.
    "project": "client configuration project label, [A-Za-z0-9_.-]+, <= 64 chars or NULL",
    # The three effort columns were added with the effort router and arrived
    # raw: effort_requested comes straight from the request body's
    # reasoning.effort / reasoning_effort with only an isinstance(str) check,
    # so as shipped an unsanitised column was a way to write a prompt, a key
    # or any other prose into the log.  store.sanitize_effort now admits the
    # six literals in store.EFFORT_VALUES and NULLs everything else, so the
    # column cannot hold arbitrary text by construction rather than by
    # shape -- a character class would have let `sk-or-v1-abc123` through,
    # since it has no space in it.  model_requested above sets the weaker
    # precedent; these three are held to the stronger one.
    "effort_requested": (
        "request body's reasoning.effort / reasoning_effort, "
        "store.sanitize_effort: one of store.EFFORT_VALUES or NULL"
    ),
    "effort_used": (
        "the effort actually applied: effort_requested or the router's choice, "
        "store.sanitize_effort: one of store.EFFORT_VALUES or NULL"
    ),
    "decision_target_effort": (
        "the router's own target, "
        "store.sanitize_effort: one of store.EFFORT_VALUES or NULL"
    ),
    # cost_source is the label that rides next to computed_list_cost_usd and
    # says which observation that dollar is: "computed" for the price-sheet
    # arithmetic, "unknown" when it could not be computed.  It is written from
    # the engine's own CostBreakdown.source alone -- never from any request or
    # response field -- so there is no caller input to sanitise; the closed
    # vocabulary is already enforced by the pricing module's type.  A value
    # that is neither literal would still never carry user text, because the
    # only writer is compute_cost itself.
    "cost_source": (
        "the pricing engine's own label, 'computed' or 'unknown', written from "
        "CostBreakdown.source and never from any request, response or header"
    ),
    # failure_stage and failure_type mark a request that never produced an
    # upstream response.  They are written by the route handlers from
    # tamias.upstream alone -- "setup" or "stream" for the stage, one of the
    # short coded types classify_http_error produces -- so only the engine
    # writes them and only coded literals are possible.  The raw exception
    # text that originally caused them is deliberately *not* stored: a ledger
    # row records where and how the upstream failed, never the reason string.
    "failure_stage": (
        "the route's own stage label, 'setup' or 'stream', written from "
        "tamias.upstream on a transport failure and never from any request or response"
    ),
    "failure_type": (
        "the route's own coded type (e.g. 'connect_error', 'read_timeout'), "
        "written from tamias.upstream's classify_http_error on a transport "
        "failure; never the exception text and never from any request or response"
    ),
    "router_mode": (
        "the proxy's router mode at record time, e.g. 'shadow', 'active' or 'off', "
        "written from the running configuration alone and never from a request or response"
    ),
    # The route a row arrived on, for the count-only passthrough (F-12) and the
    # coverage matrix.  Like the effort columns it is a closed vocabulary, not a
    # shape: store.sanitize_route admits the four literals in store.ROUTE_VALUES
    # ("chat", "messages", "responses", "passthrough") and NULLs everything else,
    # so it is written by the proxy's own route handlers and cannot carry a
    # request path, a prompt or a key.
    "route": (
        "the proxy's own route label, store.sanitize_route: one of "
        "store.ROUTE_VALUES or NULL, never a request path or header"
    ),
    # The relayed path of a passthrough row (and nothing else): admitted by
    # shape, store.sanitize_path keeps an absolute RFC 3986 path and NULLs
    # everything else, so a query string, header or body can never be stored.
    "path": (
        "the passthrough route's own relayed path, store.sanitize_path: a bare "
        "absolute path or NULL, never a query string, header or body"
    ),
}

TEXT_TYPES = ("CHAR", "CLOB", "TEXT")


def declared_text_columns() -> set[str]:
    """The columns of a fresh log whose declared type could hold arbitrary text."""
    opened = Store(":memory:")
    try:
        return {
            str(info[1])
            for info in opened._conn.execute("PRAGMA table_info(requests)")
            if any(kind in str(info[2]).upper() for kind in TEXT_TYPES)
        }
    finally:
        opened.close()


def test_request_log_schema_has_no_column_that_could_hold_text() -> None:
    """Pin the schema: if a column ever appears to hold prose, this test fails.

    Cheap to check and impossible to satisfy by accident, so it is the first line
    of defence against "we only started storing the prompt last week".

    Two pins, because the schema is now two promises.  The column list and its
    order are pinned outright, and every column whose declared type can hold text
    is on the allow-list above with the one thing allowed to write it -- so a new
    text column has to be justified rather than slipped in.
    """
    assert store.COLUMNS == EXPECTED_COLUMNS

    text_capable = declared_text_columns()
    unjustified = sorted(text_capable - set(TEXT_COLUMN_ALLOW_LIST))
    assert not unjustified, (
        f"{', '.join(unjustified)} can hold text and nothing is allowed to write them"
    )
    misdescribed = sorted(set(TEXT_COLUMN_ALLOW_LIST) - text_capable)
    assert not misdescribed, (
        f"{', '.join(misdescribed)} are allow-listed as text but no longer hold it"
    )


# --- prompts, replies and keys stay out of the database ----------------------


async def test_prompt_and_response_text_never_reach_the_database_file(
    db_path: Path, prices_path: Path
) -> None:
    """The whole file is searched, not just the known columns.

    Reading the bytes catches a secret hidden anywhere in the file: an extra
    table, a FTS side index, a WAL frame left behind.
    """
    app, request_log = build_proxy(db_path, prices_path)
    await send_secret_request(app)
    request_log.close()

    blob = db_bytes(db_path)
    assert blob, "the request log was never written, so nothing was proven"
    for secret in ALL_SECRETS:
        assert secret.encode() not in blob, f"{secret!r} was written to {db_path}"


async def test_stored_row_carries_counts_instead_of_text(db_path: Path, prices_path: Path) -> None:
    """The row must be worth having: counts and decision, no prose."""
    app, request_log = build_proxy(db_path, prices_path)
    await send_secret_request(app)

    rows = request_log.rows()
    request_log.close()
    assert len(rows) == 1
    row = rows[0]
    for secret in ALL_SECRETS:
        assert secret not in row_text(row), f"{secret!r} reached the stored row"

    assert row["input_tokens"] == USAGE["prompt_tokens"]
    assert row["output_tokens"] == USAGE["completion_tokens"]
    assert row["cached_input_tokens"] == USAGE["prompt_tokens_details"]["cached_tokens"]
    assert row["decision_action"] == "STAY"


async def test_request_text_never_lands_in_any_column(db_path: Path, prices_path: Path) -> None:
    """A prompt lands in no column at all, not even the ones allowed to hold text.

    ``price_sheet`` is on the schema allow-list because it holds a sheet id, so
    this is the test that earns it that place: its value comes from
    configuration, and every column of the stored row is checked by name rather
    than taken on trust.  The trailing assertions keep it honest -- the row has to
    exist and be worth having, so the check cannot pass because nothing was
    written at all.
    """
    app, request_log = build_proxy(db_path, prices_path)
    await send_secret_request(app, text="SECRET-PROMPT")
    rows = request_log.rows()
    request_log.close()

    assert len(rows) == 1, "the request was not logged, so nothing was proven"
    row = rows[0]
    for name, value in zip(row.keys(), row, strict=True):
        assert "SECRET-PROMPT" not in str(value), f"SECRET-PROMPT reached column {name!r}"
    assert b"SECRET-PROMPT" not in db_bytes(db_path), "the prompt is in the file somewhere"

    # The row is metadata, not a gap: counts are there...
    assert row["input_tokens"] == USAGE["prompt_tokens"]
    assert row["output_tokens"] == USAGE["completion_tokens"]
    assert row["decision_action"] == "STAY"
    # ...and the one text column allowed here holds the configured sheet, not the
    # conversation.
    assert row["price_sheet"] == str(prices_path)
    assert row["price_simulated"] == 0


# --- generation_id is an id or it is nothing ---------------------------------

# The characters OpenRouter's own documented examples use in a generation id, so
# the "valid" case is a real shape rather than one invented to fit the regex.
BARE_ID = "gen-2026_10.04:abcDEF123"
AT_THE_CAP = "g" * store.GENERATION_ID_MAX_CHARS
PAST_THE_CAP = "g" * (store.GENERATION_ID_MAX_CHARS + 1)


async def test_a_bare_provider_id_is_stored_as_the_generation_id(
    db_path: Path, prices_path: Path
) -> None:
    """A well-formed id is kept verbatim: it is what the reconciliation lookup needs.

    The rest of the row is asserted too, so this cannot pass because the request
    failed to be logged at all.
    """
    app, request_log = build_proxy_answering(db_path, prices_path, BARE_ID)
    await send_secret_request(app)
    rows = request_log.rows()
    request_log.close()

    assert len(rows) == 1, "the request was not logged, so nothing was proven"
    row = rows[0]
    assert row["generation_id"] == BARE_ID
    assert row["input_tokens"] == USAGE["prompt_tokens"]
    assert row["decision_action"] == "STAY"


async def test_an_id_at_the_length_cap_is_still_stored(db_path: Path, prices_path: Path) -> None:
    """The cap is inclusive, so the longest admissible id is not thrown away."""
    app, request_log = build_proxy_answering(db_path, prices_path, AT_THE_CAP)
    await send_secret_request(app)
    rows = request_log.rows()
    request_log.close()

    assert len(rows) == 1
    assert rows[0]["generation_id"] == AT_THE_CAP
    assert len(rows[0]["generation_id"]) == store.GENERATION_ID_MAX_CHARS


@pytest.mark.parametrize(
    "response_id",
    [
        "gen with spaces",
        "gen\tid",
        PAST_THE_CAP,
        "",
        12345,
        {"id": BARE_ID},
    ],
    ids=["spaces", "tab", "past-the-cap", "empty", "number", "object"],
)
async def test_anything_that_is_not_a_bare_id_is_stored_as_null(
    db_path: Path, prices_path: Path, response_id: Any
) -> None:
    """Whitespace, over-length and non-string ids all become NULL.

    UNKNOWN rather than a guess: a dropped id is a row that reconciliation skips,
    which is honest, whereas a mangled one would be looked up in the wrong place.
    The guarantee is the id's shape, so prose is excluded by its whitespace while
    a hyphen is kept -- real ids such as ``chatcmpl-...`` contain one.
    """
    app, request_log = build_proxy_answering(db_path, prices_path, response_id)
    await send_secret_request(app)
    rows = request_log.rows()
    request_log.close()

    assert len(rows) == 1, "the request was not logged, so nothing was proven"
    assert rows[0]["generation_id"] is None


async def test_a_request_containing_secret_prompt_lands_in_no_column(
    db_path: Path, prices_path: Path
) -> None:
    """SECRET-PROMPT stays out of every column, generation_id included.

    ``generation_id`` is the one column fed by a response body, so it is named
    explicitly here alongside the by-name sweep of the row: what lands there is
    the provider's bare id, never anything the client sent.
    """
    app, request_log = build_proxy(db_path, prices_path)
    await send_secret_request(app, text="SECRET-PROMPT")
    rows = request_log.rows()
    request_log.close()

    assert len(rows) == 1, "the request was not logged, so nothing was proven"
    row = rows[0]
    for name, value in zip(row.keys(), row, strict=True):
        assert "SECRET-PROMPT" not in str(value), f"SECRET-PROMPT reached column {name!r}"
    assert row["generation_id"] == "chatcmpl-private"
    assert b"SECRET-PROMPT" not in db_bytes(db_path), "the prompt is in the file somewhere"
    # The row is still a real row, so the check cannot pass by storing nothing.
    assert row["input_tokens"] == USAGE["prompt_tokens"]
    assert row["output_tokens"] == USAGE["completion_tokens"]


async def test_authorization_header_is_never_stored(db_path: Path, prices_path: Path) -> None:
    """A bearer token is forwarded upstream but must not survive in the log.

    The proxy logs the upstream's token counts and cost; keeping the credential
    that pays for them would turn a cost report into a credential store.
    """
    app, request_log = build_proxy(db_path, prices_path)
    await send_secret_request(app)
    rows = request_log.rows()
    request_log.close()

    assert len(rows) == 1
    assert API_KEY.encode() not in db_bytes(db_path)
    assert "Bearer" not in row_text(rows[0])


# --- sessions are digests, not conversations ---------------------------------


async def test_session_id_is_a_digest_rather_than_conversation_text(
    db_path: Path, prices_path: Path
) -> None:
    """With no explicit session header the id must be a fixed-shape digest.

    Twelve hex characters: long enough not to collide by accident, short enough
    to read in a report, and impossible to read a conversation back out of.
    """
    app, request_log = build_proxy(db_path, prices_path)
    await send_secret_request(app)
    rows = request_log.rows()
    request_log.close()

    assert len(rows) == 1
    session = rows[0]["session_id"]
    assert session.startswith(proxy.SESSION_ID_PREFIX), session
    digest = session.removeprefix(proxy.SESSION_ID_PREFIX)
    assert len(digest) == proxy.SESSION_ID_HEX_CHARS, session
    assert all(character in "0123456789abcdef" for character in digest), session
    for secret in (PROMPT_SECRET, SYSTEM_SECRET):
        assert secret not in session


async def test_same_conversation_keeps_one_session_and_a_new_one_forks_it(
    db_path: Path, prices_path: Path
) -> None:
    """Two steps of one conversation agree; a different question does not.

    Both halves matter: a session id that changed every turn would make the report
    useless, and one that ignored the conversation would merge unrelated work.
    """
    app, request_log = build_proxy(db_path, prices_path)
    await send_secret_request(app)
    await send_secret_request(app)
    await send_secret_request(app, text="a completely different question")
    rows = request_log.rows()
    request_log.close()

    first, second, other = (row["session_id"] for row in rows)
    assert first == second, "one conversation must land on one session"
    assert first != other, "a different conversation must not share the session"
    assert first.startswith(proxy.SESSION_ID_PREFIX)


async def test_a_different_api_key_is_a_different_session(db_path: Path, prices_path: Path) -> None:
    """The digest covers the credential, so one client's rows cannot be joined to another's.

    Identical prompts from two credentials stay apart, which is what keeps the
    session column from being a conversation fingerprint shared across accounts.
    """
    app, request_log = build_proxy(db_path, prices_path)
    await send_secret_request(app)
    await send_secret_request(app, key="sk-live-second-key-000000")
    rows = request_log.rows()
    request_log.close()

    first, second = (row["session_id"] for row in rows)
    assert first != second


async def test_explicit_session_value_is_stored_as_a_digest_never_verbatim(
    db_path: Path, prices_path: Path
) -> None:
    """A client-chosen session id is hashed, exactly like a derived one.

    The header is the one place a caller can control the value of a text column
    directly, so it is the most dangerous one to trust: a client that labels its
    session ``no-proxy`` could otherwise stamp that string into every row.  The
    promise is that the stored value is a digest and that the header text never
    survives anywhere in the file.
    """
    app, request_log = build_proxy(db_path, prices_path)
    async with proxy_client(app) as client:
        response = await client.post(
            CHAT_PATH,
            content=secret_body(PROMPT_SECRET),
            headers={**send(API_KEY), proxy.SESSION_HEADER: SESSION_SECRET},
        )
    assert response.status_code == 200
    rows = request_log.rows()
    request_log.close()

    assert len(rows) == 1
    session_id = rows[0]["session_id"]
    assert session_id.startswith(proxy.SESSION_ID_PREFIX), session_id
    digest = session_id.removeprefix(proxy.SESSION_ID_PREFIX)
    assert all(character in "0123456789abcdef" for character in digest), session_id
    assert SESSION_SECRET.encode() not in db_bytes(db_path)
    assert SESSION_SECRET not in row_text(rows[0])


# --- nothing is printed either -----------------------------------------------


async def test_verbose_logging_never_prints_conversation_text(
    db_path: Path, prices_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """``--verbose`` may narrate decisions, never quote the conversation.

    The assertion that a routing decision *was* logged keeps this honest: a test
    that captures no logs would pass for the wrong reason.
    """
    app, request_log = build_proxy(db_path, prices_path)
    with caplog.at_level(logging.DEBUG, logger="tamias"):
        await send_secret_request(app)
    request_log.close()

    tamias_records = [record for record in caplog.records if record.name.startswith("tamias")]
    assert tamias_records, "no tamias log records were captured, so nothing was proven"
    assert any("decision=" in record.getMessage() for record in tamias_records)

    transcript = "\n".join(record.getMessage() for record in tamias_records)
    for secret in ALL_SECRETS:
        assert secret not in transcript, f"{secret!r} was logged"


# --- the server is not reachable from off the machine by default -------------


def test_serve_binds_loopback_by_default() -> None:
    """A chat proxy holds bearer tokens; binding 0.0.0.0 would expose it.

    Checked on the parser default rather than by reading the source, so that
    changing the flag's default is what makes this test fail.
    """
    args = cli.build_parser().parse_args(
        ["serve", "--upstream", "http://x", "--prices", "p.toml", "--db", "d.db"]
    )
    assert ipaddress.ip_address(args.host).is_loopback, f"serve binds {args.host} by default"
    assert args.allow_non_loopback is False, "a wider bind must require an explicit acknowledgement"


@pytest.mark.parametrize(
    "service,host",
    [("serve", "127.0.0.1"), ("serve", "localhost"), ("serve", "::1")],
)
def test_loopback_hosts_never_need_the_acknowledgement_flag(service: str, host: str) -> None:
    """Loopback binds proceed without anyone opting out of security."""
    from tamias.security import refuse_non_loopback

    assert refuse_non_loopback(service, host, allow_non_loopback=False) == 0


def test_non_loopback_hosts_are_refused_without_acknowledgement() -> None:
    """0.0.0.0 is how a machine binds for the network; refuse it by default."""
    from tamias.security import refuse_non_loopback

    refused_serve = refuse_non_loopback("serve", "0.0.0.0", allow_non_loopback=False)
    assert refused_serve == 1


def test_the_acknowledgement_flag_is_what_unlocks_a_wider_bind() -> None:
    """With --allow-non-loopback the operator has said the host is trusted."""
    from tamias.security import refuse_non_loopback

    assert refuse_non_loopback("serve", "0.0.0.0", allow_non_loopback=True) == 0


@pytest.mark.parametrize(
    "authenticated,allow,expected",
    [
        (False, False, 1),  # no ack -> refused, and the message says "no authentication"
        (True, False, 1),   # auth but no ack -> still refused (ack is a separate key)
        (True, True, 0),    # auth and ack -> may proceed past this gate
    ],
)
def test_the_acknowledgement_gate_is_separate_from_authentication(
    authenticated: bool, allow: bool, expected: int
) -> None:
    """The acknowledgement flag is its own key, not a substitute for auth.

    ``refuse_non_loopback`` only owns the acknowledgement rule; the *auth*
    requirement for ``serve`` is a second, independent check in ``cli.serve``
    (``test_serve_refuses_a_non_loopback_host_before_building_anything`` and the
    matrix run 20261020-1500 pinned both: auth alone does not lift the refusal,
    and the ack alone does not either).
    """
    from tamias.security import refuse_non_loopback

    assert (
        refuse_non_loopback(
            "serve", "0.0.0.0", allow_non_loopback=allow, authenticated=authenticated
        )
        == expected
    )


def test_the_refusal_message_never_claims_no_auth_when_auth_is_configured(capsys) -> None:
    """The message must name only what is actually missing.

    The old message asserted "this service has no authentication" even when a
    token or keys were configured, which is false; and the docs said the flag
    alone was enough. Both are wrong: the message must not lie, and the two-key
    requirement is what the exit codes encode.
    """
    from tamias.security import refuse_non_loopback

    assert refuse_non_loopback("serve", "0.0.0.0", False, authenticated=True) == 1
    with_auth = capsys.readouterr().err
    assert "no authentication" not in with_auth
    assert "--allow-non-loopback" in with_auth

    assert refuse_non_loopback("serve", "0.0.0.0", False, authenticated=False) == 1
    without_auth = capsys.readouterr().err
    assert "no authentication" in without_auth


def test_serve_refuses_a_non_loopback_host_before_building_anything(monkeypatch) -> None:
    """serve must refuse a wider bind before any server-side work starts."""
    from tamias import cli

    built = False

    def boom(*args, **kwargs):
        nonlocal built
        built = True
        raise AssertionError("build_serve_app must not run for a refused bind")

    monkeypatch.setattr(cli, "build_serve_app", boom)
    args = cli.build_parser().parse_args(
        [
            "serve",
            "--upstream",
            "http://x",
            "--prices",
            "p.toml",
            "--db",
            "d.db",
            "--host",
            "0.0.0.0",
        ]
    )
    assert cli.serve(args) == 1
    assert built is False


def test_serve_refuses_the_acknowledgement_without_authentication(
    monkeypatch, tmp_path
) -> None:
    """--allow-non-loopback is not a substitute for authentication on serve.

    The second key: an operator who acknowledges a wider bind but configures no
    token and no keys is refused (this is the cell the docs used to get wrong).
    """
    from tamias import cli

    prices = tmp_path / "p.toml"
    prices.write_text('date = "2026-10-04"\nsimulated = true\n', encoding="utf-8")

    built = False

    def boom(*args, **kwargs):
        nonlocal built
        built = True
        raise AssertionError("a wider unauthenticated bind must not build an app")

    monkeypatch.setattr(cli, "build_serve_app", boom)
    monkeypatch.delenv("TAMIAS_AUTH_TOKEN", raising=False)
    args = cli.build_parser().parse_args(
        [
            "serve",
            "--upstream",
            "http://x",
            "--prices",
            str(prices),
            "--db",
            str(tmp_path / "d.db"),
            "--host",
            "0.0.0.0",
            "--allow-non-loopback",
        ]
    )
    assert cli.serve(args) == 1
    assert built is False
