"""Offline BG05 reproduction against a supplied package root.

No sockets, no provider calls, no money.  The script drives the gateway through
an in-process ASGI transport and a mock upstream that reports a different,
zero-priced model id.

Usage::

    .venv/bin/python benchmark/scripts/bg05_repro.py \
        --package-root <source-root> --out <result.json>
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import sys
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse


def _load(root: Path) -> dict[str, Any]:
    sys.path.insert(0, str(root.resolve()))
    from tamias import proxy
    from tamias.budget import BudgetLedger
    from tamias.demo_upstream import StreamingASGITransport
    from tamias.keys import KeyStore
    from tamias.pricing import ModelPrice, PriceSheet

    return {
        "proxy": proxy,
        "BudgetLedger": BudgetLedger,
        "StreamingASGITransport": StreamingASGITransport,
        "KeyStore": KeyStore,
        "ModelPrice": ModelPrice,
        "PriceSheet": PriceSheet,
    }


class _Store:
    def log_request(self, *args: Any, **kwargs: Any) -> int:
        return 1

    def close(self) -> None:
        return


def _upstream(hits: list[str]) -> FastAPI:
    app = FastAPI()

    @app.post("/v1/chat/completions")
    async def chat(request: Request) -> Response:
        raw = await request.body()
        body = json.loads(raw)
        hits.append(body.get("model"))
        return JSONResponse(
            {
                "id": "bg05",
                "object": "chat.completion",
                "created": 0,
                "model": "alias-free",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 5,
                    "completion_tokens": 2,
                    "total_tokens": 7,
                },
            }
        )

    @app.api_route("/{path:path}", methods=["POST"])
    async def catch_all(request: Request, path: str) -> Response:
        raw = await request.body()
        try:
            body = json.loads(raw)
        except ValueError:
            body = {}
        hits.append(body.get("model"))
        return JSONResponse({"echo": path})

    return app


def _build(mods: dict[str, Any], hits: list[str]) -> tuple[Any, Any, str, str]:
    keys = mods["KeyStore"](":memory:")
    key, token = keys.issue(label="bg05", models=["paid"], budget_usd="0.001")
    sheet = mods["PriceSheet"](
        date="2026-11-29",
        models={
            "paid": mods["ModelPrice"](
                input=100.0,
                output=100.0,
                cached_input=100.0,
                cache_write=0.0,
                cache_write_1h=0.0,
            ),
            "alias-free": mods["ModelPrice"](
                input=0.0,
                output=0.0,
                cached_input=0.0,
                cache_write=0.0,
                cache_write_1h=0.0,
            ),
        },
    )
    kwargs: dict[str, Any] = {
        "transport": mods["StreamingASGITransport"](_upstream(hits)),
        "key_store": keys,
        "request_ceiling_usd": "1.00",
        "strict_budget": True,
    }
    if "strict_budget_input_upper_tokens" in inspect.signature(
        mods["proxy"].create_app
    ).parameters:
        kwargs["strict_budget_input_upper_tokens"] = 5
    app = mods["proxy"].create_app("http://upstream.invalid", _Store(), sheet, "off", **kwargs)
    return app, keys, token, key.key_id


async def _run(root: Path) -> dict[str, Any]:
    mods = _load(root)
    hits: list[str] = []
    app, keys, token, key_id = _build(mods, hits)
    ledger: Any = app.state.budget_ledger
    headers = {"authorization": f"Bearer {token}", "content-type": "application/json"}
    body = json.dumps(
        {
            "model": "paid",
            "messages": [{"role": "user", "content": "hello"}],
            "max_tokens": 2,
        }
    ).encode()
    statuses: list[int] = []
    async with httpx.AsyncClient(
        transport=mods["StreamingASGITransport"](app),
        base_url="http://proxy.test",
        timeout=None,
    ) as client:
        for _ in range(4):
            response = await client.post(
                "/v1/chat/completions", content=body, headers=headers
            )
            statuses.append(response.status_code)
            await response.aread()

    available = {
        str(row[1]) for row in ledger._conn.execute("PRAGMA table_info(budget_events)")
    }
    fields = [
        field
        for field in (
            "usd_micros",
            "ceiling_micros",
            "model",
            "reported_model",
            "settlement_source",
            "observed_usd",
            "charged_usd",
            "provider_billed_usd",
            "pricing_basis",
        )
        if field in available
    ]
    rows = ledger._conn.execute(
        f"SELECT {', '.join(fields)} FROM budget_events WHERE key_id = ? ORDER BY rowid",
        (key_id,),
    ).fetchall()
    events = [dict(row) for row in rows]
    report = ledger.reconcile(key_id, budget_micros=1000)
    keys.close()
    return {
        "package_root": str(root.resolve()),
        "network_calls": 0,
        "paid_inference_usd": 0.0,
        "declared_input_upper_tokens": 5,
        "reported_usage": {"input_tokens": 5, "output_tokens": 2},
        "statuses": statuses,
        "upstream_models": hits,
        "events": events,
        "report": report,
        "first_three_statuses": statuses[:3],
        "follow_up_status": statuses[3],
        "verdict": (
            "FAIL"
            if statuses[:3] == [200, 200, 200]
            and len(hits) == 4
            and all(int(e["usd_micros"]) == 0 for e in events)
            and not report["overshoot_locked"]
            else "PASS"
        ),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package-root", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    result = asyncio.run(_run(Path(args.package_root)))
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
