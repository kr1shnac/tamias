"""B-08: one agent step is classified by every tool result it contains.

``_tool_result_view`` folds all result text into one canonical tool message but
takes the tool name only from the first resolvable result.  With parallel
Anthropic tool blocks, result order decides whether a read/edit step is cheap
or needs the strong model.
"""

from __future__ import annotations

from typing import Any

import pytest

from tamias.router import EASY_TOOLS, RouterConfig, decide
from tamias.types import SessionState

CHEAP = "cheap-model"
STRONG = "strong-model"
CONFIG = RouterConfig(
    easy_tools=EASY_TOOLS, cheap_model=CHEAP, strong_model=STRONG, min_gap=0
)


def parallel_tool_turn(
    names: list[str], *, error_index: int | None = None
) -> dict[str, Any]:
    uses = [
        {"type": "tool_use", "id": f"tu_{i}", "name": name, "input": {}}
        for i, name in enumerate(names)
    ]
    results = []
    for i in range(len(names)):
        result: dict[str, Any] = {
            "type": "tool_result",
            "tool_use_id": f"tu_{i}",
            "content": [{"type": "text", "text": "all good"}],
        }
        if error_index == i:
            result["is_error"] = True
        results.append(result)
    return {
        "model": STRONG,
        "messages": [
            {"role": "user", "content": "do the work"},
            {"role": "assistant", "content": uses},
            {"role": "user", "content": results},
        ],
    }


@pytest.mark.parametrize(
    "names",
    [["read", "edit"], ["edit", "read"], ["read", "mystery"], ["mystery", "read"]],
)
def test_b08_a_hard_tool_in_a_parallel_step_keeps_the_strong_model(
    names: list[str],
) -> None:
    decision = decide(
        parallel_tool_turn(names), SessionState("s", 9, STRONG), CONFIG
    )
    assert decision.action == "STAY", (names, decision.reason)
    assert decision.target_model is None


@pytest.mark.parametrize("error_index", [0, 1])
def test_b08_an_error_in_any_parallel_result_keeps_the_strong_model(
    error_index: int,
) -> None:
    decision = decide(
        parallel_tool_turn(["read", "edit"], error_index=error_index),
        SessionState("s", 9, STRONG),
        CONFIG,
    )
    assert decision.action == "STAY"
    assert decision.reason == "tool error: needs strong model"


def test_b08_all_easy_parallel_tools_may_switch() -> None:
    decision = decide(
        parallel_tool_turn(["read", "shell"]), SessionState("s", 9, STRONG), CONFIG
    )
    assert decision.action == "SWITCH"
    assert decision.target_model == CHEAP


def test_b08_single_result_control_is_unchanged() -> None:
    decision = decide(
        parallel_tool_turn(["read"]), SessionState("s", 9, STRONG), CONFIG
    )
    assert decision.action == "SWITCH"
    assert decision.reason == "easy tool: read"
