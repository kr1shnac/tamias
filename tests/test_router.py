"""Tests for the rule-based router."""

import copy
import sys
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))  # noqa: E402

from tamias.router import RouterConfig, SessionState, decide  # noqa: E402

CONFIG = RouterConfig(
    easy_tools={"shell", "bash", "read", "grep", "ls", "glob"},
    cheap_model="cheap-1",
    strong_model="strong-1",
    min_gap=3,
)

TOKENS = {
    "input_tokens": 1000,
    "output_tokens": 100,
    "cached_input_tokens": 0,
    "cache_write_tokens": 0,
}


def state(index: int = 5, model: str = "strong-1", session: str = "s1") -> SessionState:
    return SessionState(session_id=session, request_index=index, current_model=model)


def body_with_tool(tool_name: str, content: str, call_id: str = "call_1") -> dict:
    return {
        "model": "strong-1",
        "messages": [
            {"role": "user", "content": "run the tests"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {"name": tool_name, "arguments": "{}"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": call_id, "content": content},
        ],
    }


def test_user_turn_stays_for_planning() -> None:
    body = {"model": "strong-1", "messages": [{"role": "user", "content": "add a test"}]}
    decision = decide(body, state(), CONFIG)
    assert decision.action == "STAY"
    assert decision.target_model is None
    assert decision.reason == "user turn: planning"


def test_user_turn_stays_even_with_tools_in_history() -> None:
    body = body_with_tool("shell", "ok")
    body["messages"].append({"role": "user", "content": "now refactor it"})
    decision = decide(body, state(), CONFIG)
    assert decision.action == "STAY"
    assert decision.reason == "user turn: planning"


@pytest.mark.parametrize(
    "content",
    [
        "Traceback (most recent call last):\n  KeyError: 'x'",
        "FAILED tests/test_cli.py::test_one",
        "error: command not found",
        "ok\nthen FAILED at the end",
    ],
)
def test_tool_error_markers_stay_on_strong_model(content: str) -> None:
    decision = decide(body_with_tool("shell", content), state(), CONFIG)
    assert decision.action == "STAY"
    assert decision.target_model is None
    assert decision.reason == "tool error: needs strong model"


def test_tool_error_rule_precedes_easy_tool_rule() -> None:
    # "read" is an easy tool, but the output is an error, so rule 2 wins.
    decision = decide(body_with_tool("read", "error: nope"), state(), CONFIG)
    assert decision.action == "STAY"
    assert decision.reason == "tool error: needs strong model"


def test_error_markers_are_case_sensitive() -> None:
    # Only the exact markers count; "Error:" must not trip the rule.
    decision = decide(body_with_tool("shell", "Error: nope"), state(), CONFIG)
    assert decision.action == "SWITCH"


def test_easy_tool_switches_to_cheap_model_after_gap() -> None:
    decision = decide(body_with_tool("grep", "3 matches"), state(index=5), CONFIG)
    assert decision.action == "SWITCH"
    assert decision.target_model == "cheap-1"
    assert "grep" in decision.reason


def test_tool_name_resolved_from_preceding_assistant_tool_calls() -> None:
    body = body_with_tool("bash", "ok", call_id="call_x")
    # The tool message itself carries no name: only the tool_call_id does.
    assert "name" not in body["messages"][-1]
    decision = decide(body, state(), CONFIG)
    assert decision.action == "SWITCH"
    assert decision.target_model == "cheap-1"
    assert "bash" in decision.reason


def test_tool_name_falls_back_to_message_name() -> None:
    body = body_with_tool("glob", "ok")
    del body["messages"][1]  # no preceding assistant message at all
    body["messages"][-1]["name"] = "glob"
    decision = decide(body, state(), CONFIG)
    assert decision.action == "SWITCH"
    assert "glob" in decision.reason


def test_unmatched_tool_call_id_does_not_match_other_calls() -> None:
    body = body_with_tool("read", "ok", call_id="call_1")
    body["messages"][-1]["tool_call_id"] = "call_missing"
    body["messages"][-1]["name"] = "read"
    decision = decide(body, state(), CONFIG)
    # The id does not match, so the name field is the fallback and it still routes.
    assert decision.action == "SWITCH"
    assert "read" in decision.reason


def test_hysteresis_keeps_cheap_model_in_place() -> None:
    body = body_with_tool("ls", "a.txt")
    on_cheap = state(index=99, model="cheap-1")
    decision = decide(body, on_cheap, CONFIG)
    assert decision.action == "STAY"
    assert decision.target_model is None
    assert "hysteresis" in decision.reason


@pytest.mark.parametrize(
    ("index", "expected"),
    [(0, "STAY"), (2, "STAY"), (3, "SWITCH"), (4, "SWITCH")],
)
def test_min_gap_boundary(index: int, expected: str) -> None:
    decision = decide(body_with_tool("shell", "ok"), state(index=index), CONFIG)
    assert decision.action == expected


def test_hard_tool_stays_on_strong_model() -> None:
    decision = decide(body_with_tool("edit_file", "wrote 1 file"), state(), CONFIG)
    assert decision.action == "STAY"
    assert decision.target_model is None


def test_default_rule_stays_for_assistant_turn() -> None:
    body = {"model": "strong-1", "messages": [{"role": "assistant", "content": "done"}]}
    decision = decide(body, state(), CONFIG)
    assert decision.action == "STAY"
    assert "strong-1" in decision.reason


def test_empty_messages_default_stay() -> None:
    decision = decide({"model": "strong-1", "messages": []}, state(), CONFIG)
    assert decision.action == "STAY"
    assert decision.target_model is None


def test_decide_does_not_mutate_body() -> None:
    body = body_with_tool("read", "file contents")
    before = copy.deepcopy(body)
    first = decide(body, state(), CONFIG)
    second = decide(body, state(), CONFIG)
    assert body == before
    assert first == second


def test_decide_does_not_mutate_body_on_every_branch() -> None:
    bodies = [
        {"model": "strong-1", "messages": [{"role": "user", "content": "hi"}]},
        body_with_tool("shell", "Traceback (most recent call last):"),
        body_with_tool("read", "contents"),
        {"model": "strong-1", "messages": [{"role": "assistant", "content": "ok"}]},
    ]
    for body in bodies:
        before = copy.deepcopy(body)
        for index in (0, 1, 3, 10):
            for model in ("strong-1", "cheap-1"):
                decide(body, state(index=index, model=model), CONFIG)
        assert body == before


def test_config_defaults() -> None:
    default = RouterConfig()
    assert default.easy_tools == frozenset({"shell", "bash", "read", "grep", "ls", "glob"})
    assert default.min_gap == 3


def test_positional_config_order_matches_contract() -> None:
    config = RouterConfig({"grep"}, "c", "s", 5)
    assert config.easy_tools == frozenset({"grep"})
    assert config.cheap_model == "c"
    assert config.strong_model == "s"
    assert config.min_gap == 5


def test_decide_uses_default_config_when_omitted() -> None:
    body = body_with_tool("read", "contents")
    assert decide(body, state(), RouterConfig(cheap_model="cheap-1", min_gap=1)).action == (
        "SWITCH"
    )


TASK_CONFIG = RouterConfig(
    cheap_model="cheap-1",
    strong_model="strong-1",
    min_gap=3,
    task_routing=True,
    strong_terms=frozenset({"refactor"}),
    weak_terms=frozenset({"typo"}),
)


def task_state(
    index: int = 5, model: str = "strong-1", last_switch: int | None = None
) -> SessionState:
    return SessionState(
        session_id="s1",
        request_index=index,
        current_model=model,
        last_switch_index=last_switch,
    )


def test_task_routing_weak_user_turn_switches_to_cheap() -> None:
    body = {"model": "strong-1", "messages": [{"role": "user", "content": "fix a typo"}]}
    decision = decide(body, task_state(model="strong-1"), TASK_CONFIG)
    assert decision.action == "SWITCH"
    assert decision.target_model == "cheap-1"
    assert "typo" not in decision.reason


def test_task_routing_strong_user_turn_switches_to_strong() -> None:
    body = {
        "model": "cheap-1",
        "messages": [{"role": "user", "content": "refactor the parser"}],
    }
    decision = decide(body, task_state(model="cheap-1"), TASK_CONFIG)
    assert decision.action == "SWITCH"
    assert decision.target_model == "strong-1"
    assert "refactor" not in decision.reason


def test_task_routing_strong_turn_without_a_strong_model_stays() -> None:
    config = RouterConfig(
        cheap_model="cheap-1",
        strong_model="",
        min_gap=0,
        task_routing=True,
        strong_terms=frozenset({"refactor"}),
    )
    body = {
        "model": "cheap-1",
        "messages": [{"role": "user", "content": "refactor the parser"}],
    }
    decision = decide(body, task_state(model="cheap-1"), config)
    assert decision.action == "STAY"
    assert decision.target_model is None


def test_task_routing_already_on_target_stays() -> None:
    body = {"model": "cheap-1", "messages": [{"role": "user", "content": "fix a typo"}]}
    decision = decide(body, task_state(model="cheap-1"), TASK_CONFIG)
    assert decision.action == "STAY"
    assert decision.target_model is None
    assert "already on cheap-1" in decision.reason


def test_task_routing_disabled_keeps_the_planning_stay() -> None:
    config = RouterConfig(
        cheap_model="cheap-1",
        strong_model="strong-1",
        min_gap=0,
        task_routing=False,
        strong_terms=frozenset({"refactor"}),
        weak_terms=frozenset({"typo"}),
    )
    body = {"model": "strong-1", "messages": [{"role": "user", "content": "fix a typo"}]}
    decision = decide(body, task_state(model="strong-1"), config)
    assert decision.action == "STAY"
    assert decision.reason == "user turn: planning"


def test_tool_error_on_cheap_switches_back_to_strong() -> None:
    decision = decide(
        body_with_tool("bash", "Traceback: boom"),
        task_state(index=5, model="cheap-1"),
        TASK_CONFIG,
    )
    assert decision.action == "SWITCH"
    assert decision.target_model == "strong-1"
    assert decision.reason == "tool error: needs strong model"


@pytest.mark.parametrize("tool", ["edit_file", "read_shell", "todo_write"])
def test_hard_tool_on_cheap_switches_back_to_strong(tool: str) -> None:
    decision = decide(
        body_with_tool(tool, "did something"),
        task_state(index=5, model="cheap-1"),
        TASK_CONFIG,
    )
    assert decision.action == "SWITCH"
    assert decision.target_model == "strong-1"
    assert tool in decision.reason


def test_return_to_strong_honours_min_gap() -> None:
    body = body_with_tool("edit_file", "wrote 1 file")
    decision = decide(body, task_state(index=2, model="cheap-1"), TASK_CONFIG)
    assert decision.action == "STAY"
    assert decision.target_model is None
    assert "hysteresis" in decision.reason


def test_return_to_strong_measures_the_gap_since_the_last_switch() -> None:
    body = body_with_tool("edit_file", "wrote 1 file")
    # The session joined the cheap model at index 4, so at index 6 the gap is 2.
    stayed = decide(body, task_state(index=6, model="cheap-1", last_switch=4), TASK_CONFIG)
    assert stayed.action == "STAY"
    # At index 7 the gap clears min_gap of 3.
    switched = decide(body, task_state(index=7, model="cheap-1", last_switch=4), TASK_CONFIG)
    assert switched.action == "SWITCH"
    assert switched.target_model == "strong-1"


def test_tool_error_on_cheap_stays_without_task_routing() -> None:
    decision = decide(
        body_with_tool("bash", "Traceback: boom"),
        task_state(index=99, model="cheap-1"),
        CONFIG,
    )
    assert decision.action == "STAY"
    assert decision.reason == "tool error: needs strong model"


def test_tool_error_on_strong_stays_under_task_routing() -> None:
    decision = decide(
        body_with_tool("bash", "Traceback: boom"),
        task_state(index=99, model="strong-1"),
        TASK_CONFIG,
    )
    assert decision.action == "STAY"
    assert decision.reason == "tool error: needs strong model"


def test_hard_tool_on_strong_stays_under_task_routing() -> None:
    decision = decide(
        body_with_tool("edit_file", "wrote 1 file"),
        task_state(index=99, model="strong-1"),
        TASK_CONFIG,
    )
    assert decision.action == "STAY"
    assert decision.target_model is None


def test_easy_tool_on_cheap_stays_under_task_routing() -> None:
    decision = decide(
        body_with_tool("ls", "a.txt"),
        task_state(index=99, model="cheap-1"),
        TASK_CONFIG,
    )
    assert decision.action == "STAY"


BINARY_CONFIG = RouterConfig(
    cheap_model="cheap-1",
    strong_model="strong-1",
    min_gap=0,
    task_routing=True,
    binary_task_routing=True,
    strong_terms=frozenset({"refactor"}),
    weak_terms=frozenset({"typo"}),
)


def binary_body(text: str, model: str) -> dict:
    return {"model": model, "messages": [{"role": "user", "content": text}]}


def test_binary_routing_sends_a_neutral_strong_looking_turn_to_strong() -> None:
    body = binary_body("explain how this database schema scales across regions", "cheap-1")
    decision = decide(body, task_state(index=99, model="cheap-1"), BINARY_CONFIG)
    assert decision.action == "SWITCH"
    assert decision.target_model == "strong-1"


def test_binary_routing_sends_a_neutral_casual_turn_to_cheap() -> None:
    body = binary_body("what is the capital of France?", "strong-1")
    decision = decide(body, task_state(index=99, model="strong-1"), BINARY_CONFIG)
    assert decision.action == "SWITCH"
    assert decision.target_model == "cheap-1"


def test_binary_routing_never_stays_on_unknown() -> None:
    # The same neutral text stays put without binary mode...
    neutral = "the quick brown fox jumps over the lazy dog"
    plain = decide(
        binary_body(neutral, "cheap-1"),
        task_state(index=99, model="cheap-1"),
        TASK_CONFIG,
    )
    assert plain.action == "STAY"
    # ...but binary mode forces a two-way answer, so it switches to strong.
    forced = decide(
        binary_body(neutral, "cheap-1"),
        task_state(index=99, model="cheap-1"),
        BINARY_CONFIG,
    )
    assert forced.action == "SWITCH"
    assert forced.target_model == "strong-1"


def test_binary_routing_still_honours_custom_terms() -> None:
    body = binary_body("fix a typo", "strong-1")
    decision = decide(body, task_state(index=99, model="strong-1"), BINARY_CONFIG)
    assert decision.action == "SWITCH"
    assert decision.target_model == "cheap-1"


THREE_CONFIG = RouterConfig(
    cheap_model="cheap-1",
    middle_model="middle-1",
    strong_model="strong-1",
    min_gap=0,
    task_routing=True,
    strong_terms=frozenset({"refactor"}),
    weak_terms=frozenset({"typo"}),
    middle_terms=frozenset({"summarize"}),
)


def test_three_way_strong_term_targets_strong() -> None:
    body = binary_body("refactor the parser", "cheap-1")
    decision = decide(body, task_state(index=99, model="cheap-1"), THREE_CONFIG)
    assert decision.action == "SWITCH"
    assert decision.target_model == "strong-1"


def test_three_way_weak_term_targets_cheap() -> None:
    body = binary_body("fix a typo", "strong-1")
    decision = decide(body, task_state(index=99, model="strong-1"), THREE_CONFIG)
    assert decision.action == "SWITCH"
    assert decision.target_model == "cheap-1"


def test_three_way_middle_term_targets_middle() -> None:
    body = binary_body("summarize the document", "strong-1")
    decision = decide(body, task_state(index=99, model="strong-1"), THREE_CONFIG)
    assert decision.action == "SWITCH"
    assert decision.target_model == "middle-1"


def test_three_way_neutral_turn_targets_middle() -> None:
    body = binary_body("the quick brown fox jumps over the lazy dog", "strong-1")
    decision = decide(body, task_state(index=99, model="strong-1"), THREE_CONFIG)
    assert decision.action == "SWITCH"
    assert decision.target_model == "middle-1"


def test_three_way_already_on_the_middle_model_stays() -> None:
    body = binary_body("summarize the document", "middle-1")
    decision = decide(body, task_state(index=99, model="middle-1"), THREE_CONFIG)
    assert decision.action == "STAY"


def test_three_way_takes_precedence_over_binary() -> None:
    config = replace(THREE_CONFIG, binary_task_routing=True)
    body = binary_body("the quick brown fox jumps over the lazy dog", "strong-1")
    decision = decide(body, task_state(index=99, model="strong-1"), config)
    assert decision.action == "SWITCH"
    assert decision.target_model == "middle-1"


DEFAULT_TERMS_CONFIG = RouterConfig(
    cheap_model="cheap-1",
    middle_model="middle-1",
    strong_model="strong-1",
    min_gap=0,
    task_routing=True,
)


def test_three_way_defaults_route_an_everyday_prompt_to_middle() -> None:
    body = binary_body("Explain how to set up a home wifi router.", "strong-1")
    decision = decide(body, task_state(index=99, model="strong-1"), DEFAULT_TERMS_CONFIG)
    assert decision.action == "SWITCH"
    assert decision.target_model == "middle-1"


def test_three_way_defaults_route_a_hard_prompt_to_strong() -> None:
    body = binary_body("Refactor the authentication module.", "cheap-1")
    decision = decide(body, task_state(index=99, model="cheap-1"), DEFAULT_TERMS_CONFIG)
    assert decision.action == "SWITCH"
    assert decision.target_model == "strong-1"


def test_three_way_defaults_route_a_light_prompt_to_cheap() -> None:
    body = binary_body("Fix the typo in the readme.", "strong-1")
    decision = decide(body, task_state(index=99, model="strong-1"), DEFAULT_TERMS_CONFIG)
    assert decision.action == "SWITCH"
    assert decision.target_model == "cheap-1"
