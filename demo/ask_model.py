"""Ask any prompt and see the routing, the answer, the tokens and the cost.

Nothing here is tied to a fixed prompt. Type whatever you like; the script
classifies it (strong / middle / weak, never unknown), sends it through the real
tamias routing app, prints the answer the model produced, and reports the token
usage and the price of that single request -- plus a running total with the
saving versus running everything on the strong model.

Two modes:

* **offline (default)** -- a mock OpenAI-compatible upstream runs inside this
  process.  No network, no account, no key.  It answers any prompt and reports
  token counts estimated from the text length.  Use it to watch the routing and
  the arithmetic.
* **live** (`--live`) -- the upstream is the real OpenRouter.  Provide the key
  without pasting it into a shared log, either from the environment:

      $env:OPENROUTER_API_KEY = "sk-or-..."
      .venv\\Scripts\\python.exe demo\\ask_model.py --live

  or from a file that stays out of your shell history:

      .venv\\Scripts\\python.exe demo\\ask_model.py --live --key-file C:\\path\\to\\openrouter.key

  The answer, the token counts and the provider-reported cost are then real.
  The default models are OpenRouter free models, so their real rates are $0.00;
  the printed price comes from the simulated sheet unless you pass
  ``--prices prices.openrouter.toml``.

Run it from the repo root with the project venv.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO))

import httpx  # noqa: E402
from fastapi import FastAPI, Request  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402

from tamias import cli  # noqa: E402
from tamias.difficulty import classify_tier  # noqa: E402
from tamias.pricing import compute_cost, load_price_sheet  # noqa: E402
from tamias.router import RouterConfig  # noqa: E402
from tamias.types import Usage  # noqa: E402
from tests.mock_upstream import StreamingASGITransport  # noqa: E402

DEFAULT_STRONG = "nvidia/nemotron-3-ultra-550b-a55b:free"
DEFAULT_MIDDLE = "nvidia/nemotron-3-super-120b-a12b:free"
DEFAULT_CHEAP = "nvidia/nemotron-3.5-lightning:free"
CHAT_PATH = "/v1/chat/completions"


def approx_tokens(text: str) -> int:
    """A rough token count, ~4 characters per token, never below 1."""
    return max(1, math.ceil(len(text) / 4))


def _last_user_text(messages: list) -> str:
    for message in reversed(messages):
        if isinstance(message, dict) and message.get("role") == "user":
            content = message.get("content")
            if isinstance(content, str):
                return content
            return json.dumps(content)
    return ""


def make_mock_upstream() -> FastAPI:
    """A tiny OpenAI-compatible upstream that answers any prompt offline."""
    app = FastAPI()

    @app.post(CHAT_PATH)
    async def chat_completions(request: Request) -> JSONResponse:
        body = json.loads(await request.body())
        model = body.get("model")
        messages = body.get("messages") or []
        prompt_text = " ".join(
            str(m.get("content", "")) for m in messages if isinstance(m, dict)
        )
        answer = (
            f"[offline mock -> {model}] "
            f"You said: {_last_user_text(messages)!r}. "
            "This is the built-in mock; run with --live for a real model answer."
        )
        prompt_tokens = approx_tokens(prompt_text)
        completion_tokens = approx_tokens(answer)
        return JSONResponse(
            {
                "id": "chatcmpl-mock",
                "object": "chat.completion",
                "created": 0,
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": answer},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": prompt_tokens + completion_tokens,
                    # The sim sheet prices a cached rate that differs from the
                    # input rate, so a missing cached count would make every cost
                    # UNKNOWN.  The mock reports zero cached tokens explicitly.
                    "prompt_tokens_details": {"cached_tokens": 0},
                },
            }
        )

    return app


def build_app(args: argparse.Namespace, db_path: str):
    offline = not args.live
    upstream = "http://mock" if offline else args.upstream
    transport = StreamingASGITransport(make_mock_upstream()) if offline else None
    routing = RouterConfig(
        cheap_model=args.cheap_model,
        strong_model=args.strong_model,
        middle_model=args.middle_model,
        min_gap=args.min_gap,
        task_routing=True,
    )
    return cli.build_serve_app(
        upstream,
        args.prices,
        db_path,
        "active",
        cheap_model=args.cheap_model,
        strong_model=args.strong_model,
        min_gap=args.min_gap,
        router_config=routing,
        transport=transport,
    )


def short(model: str | None, strong: str, middle: str, cheap: str) -> str:
    if model == strong:
        return "STRONG"
    if model == middle:
        return "MIDDLE"
    if model == cheap:
        return "CHEAP "
    return model or "?"


def money(value: float | None) -> str:
    return "UNKNOWN" if value is None else f"${value:.8f}"


async def one_prompt(app, client, sheet, args, prompt: str, index: int) -> dict:
    task = classify_tier(prompt)
    by_tier = {
        "strong": args.strong_model,
        "middle": args.middle_model,
        "weak": args.cheap_model,
    }
    target = by_tier[task]
    # Ask for a different model on purpose, so a working switch is always visible.
    requested = args.strong_model if target != args.strong_model else args.cheap_model
    body = {
        "model": requested,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": args.max_tokens,
    }
    headers = {"content-type": "application/json", "x-tamias-session": "ask-model"}
    if args.key:
        headers["authorization"] = f"Bearer {args.key}"

    where = short(target, args.strong_model, args.middle_model, args.cheap_model).strip()
    wait = "  (live: a big free model can take a while)" if args.live else ""
    print(f"\n  asking {where}{wait} ...", flush=True)

    response = await client.post(
        "http://proxy" + CHAT_PATH,
        content=json.dumps(body).encode(),
        headers=headers,
    )
    row = [dict(r) for r in app.state.store.rows()][-1]

    answer = ""
    if response.status_code == 200:
        payload = response.json()
        choices = payload.get("choices") or []
        if choices and isinstance(choices[0].get("message"), dict):
            answer = choices[0]["message"].get("content") or ""
    else:
        answer = f"[upstream returned HTTP {response.status_code}] {response.text[:300]}"

    usage = Usage(
        input_tokens=row["input_tokens"],
        output_tokens=row["output_tokens"],
        cached_input_tokens=row["cached_input_tokens"],
        cache_write_tokens=row["cache_write_tokens"],
    )
    cost_used = compute_cost(row["model_used"], usage, sheet).usd
    cost_strong = compute_cost(args.strong_model, usage, sheet).usd

    switched = row["model_used"] != requested

    def label(model: str | None) -> str:
        return short(model, args.strong_model, args.middle_model, args.cheap_model).strip()

    bar = "=" * 68
    print(bar)
    print(f"PROMPT {index}   task: {task.upper()}   ->   routed to {label(target)}")
    print(f"  requested : {label(requested)}")
    print(f"  used      : {label(row['model_used'])}   "
          f"(switched: {'YES' if switched else 'no'})")
    print(f"  tokens    : input={row['input_tokens']}  "
          f"cached={row['cached_input_tokens']}  output={row['output_tokens']}")
    print(f"  cost      : {money(cost_used)}   "
          f"(if always STRONG: {money(cost_strong)})")
    print(f"  decision  : {row['decision_action']}  ({row['decision_reason']})")
    print("-" * 68)
    print("  answer:")
    for line in (answer or "(no content)").splitlines() or [""]:
        print(f"    {line}")
    print(bar)
    return {"usage": usage, "cost_used": cost_used, "cost_strong": cost_strong,
            "switched": switched, "task": task}


def summary(history: list[dict]) -> None:
    if not history:
        print("nothing to summarise")
        return
    total_in = sum((h["usage"].input_tokens or 0) for h in history)
    total_out = sum((h["usage"].output_tokens or 0) for h in history)
    actual = sum((h["cost_used"] or 0.0) for h in history)
    baseline = sum((h["cost_strong"] or 0.0) for h in history)
    switches = sum(1 for h in history if h["switched"])
    kinds = {"strong": 0, "middle": 0, "weak": 0}
    for h in history:
        kinds[h["task"]] = kinds.get(h["task"], 0) + 1
    print("=" * 60)
    print("SESSION TOTAL")
    print(f"  prompts            : {len(history)}"
          f"  (strong={kinds['strong']} middle={kinds['middle']} weak={kinds['weak']})")
    print(f"  model switches     : {switches}")
    print(f"  input tokens       : {total_in}")
    print(f"  output tokens      : {total_out}")
    print(f"  cost actually used : {money(actual)}")
    print(f"  cost if all STRONG : {money(baseline)}")
    print(f"  saved by routing   : {money(baseline - actual)}")
    print("=" * 60)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Ask any prompt; see routing, answer, tokens, cost."
    )
    parser.add_argument("--live", action="store_true",
                        help="use the real upstream instead of the offline mock")
    parser.add_argument("--key", default=os.getenv("OPENROUTER_API_KEY", ""),
                        help="bearer token forwarded upstream (default $OPENROUTER_API_KEY)")
    parser.add_argument("--key-file", default="",
                        help="read the bearer token from this file (takes precedence over --key); "
                        "useful so the key never appears on the command line")
    parser.add_argument("--upstream", default="https://openrouter.ai/api",
                        help="upstream base URL (live mode)")
    parser.add_argument("--prices", default=str(REPO / "prices.openrouter-sim.toml"),
                        help="price sheet used for the cost arithmetic")
    parser.add_argument("--strong-model", default=DEFAULT_STRONG)
    parser.add_argument("--middle-model", default=DEFAULT_MIDDLE)
    parser.add_argument("--cheap-model", default=DEFAULT_CHEAP)
    parser.add_argument("--min-gap", type=int, default=0,
                        help="requests held between switches (0 = switch at once)")
    parser.add_argument("--timeout", type=float, default=120.0,
                        help="seconds to wait for one answer before giving up (live mode); "
                             "large free models can be slow, so raise this if they time out")
    parser.add_argument("--max-tokens", type=int, default=512,
                        help="cap on the answer length; a smaller cap makes an answer come "
                             "back faster")
    return parser.parse_args(argv)


async def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError):
            pass
    args = parse_args(argv)
    if args.key_file:
        try:
            args.key = Path(args.key_file).read_text(encoding="utf-8").strip()
        except OSError as exc:
            print(f"could not read --key-file {args.key_file!r}: {exc}. Nothing was sent.")
            return 2
    if args.live and not args.key:
        print("live mode needs an OpenRouter key: set $env:OPENROUTER_API_KEY "
              "or pass --key. Nothing was sent.")
        return 2
    sheet = load_price_sheet(args.prices)
    with tempfile.TemporaryDirectory() as tmp:
        app = build_app(args, str(Path(tmp) / "ask.db"))
        print("=" * 68)
        print("Tamias checker: any prompt -> routing + answer + tokens + cost")
        print(f"mode: {'LIVE (real OpenRouter)' if args.live else 'OFFLINE (mock upstream)'}"
              f"   prices: {Path(args.prices).name}"
              f"{'  [SIMULATED]' if sheet.simulated else ''}")
        print("Type any prompt and press Enter. Type 'quit' to stop.")
        print("=" * 68)
        history: list[dict] = []
        try:
            async with httpx.AsyncClient(
                transport=StreamingASGITransport(app),
                base_url="http://proxy",
                timeout=args.timeout,
            ) as client:
                while True:
                    try:
                        prompt = await asyncio.to_thread(input, "your prompt> ")
                    except EOFError:
                        break
                    except (KeyboardInterrupt, asyncio.CancelledError):
                        print()
                        break
                    prompt = prompt.strip()
                    if not prompt:
                        continue
                    if prompt.lower() in {"quit", "exit", "q"}:
                        break
                    try:
                        history.append(
                            await one_prompt(app, client, sheet, args, prompt, len(history) + 1)
                        )
                    except httpx.TimeoutException:
                        print(f"  request timed out after {args.timeout:g}s -- the model was too "
                              "slow to answer. Try a smaller --strong-model, or raise --timeout "
                              "(e.g. --timeout 300), then type the prompt again.")
                    except httpx.HTTPError as exc:
                        print(f"  request failed: {exc!r}")
        except (KeyboardInterrupt, asyncio.CancelledError):
            print()
        finally:
            app.state.store.close()
        print()
        summary(history)
        if not args.live:
            print("note: offline mode answers with the mock and estimates tokens; "
                  "run with --live for real answers and real token counts.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(main()))
    except KeyboardInterrupt:
        print("\nstopped.")
        raise SystemExit(130) from None
