"""Permanent regressions for release blockers B-07 and B-08.

B-07 kept tiered price-sheet entries out of active preflight.  B-08 keeps a
parallel Anthropic tool-result turn on the strong model unless every result in
it is easy, whatever order the result blocks arrived in.
"""

from __future__ import annotations

from typing import Any

import pytest

from tamias.candidates import SUPPLY, build_pool, needs_from_body, pool_for_models
from tamias.pricing import ModelPrice, PriceSheet
from tamias.registry import ModelInfo, Registry
from tamias.router import RouterConfig, SessionState, _tool_result_view, decide

# ------------------------------------------------------------------------ B-07


TIERED = ModelPrice(input=1.0, output=2.0, tiers=("tier_200k_input",))
FLAT = ModelPrice(input=1.0, output=2.0)


def _model(model_id: str, aliases: tuple[str, ...] = ()) -> ModelInfo:
    return ModelInfo(
        id=model_id,
        provider="openrouter",
        context_window=128_000,
        tools=True,
        reasoning=False,
        efforts=(),
        modality="text",
        quality=None,
        aliases=aliases,
    )


def test_b07_require_priced_rejects_a_tiered_entry_that_has_a_blended_cost() -> None:
    """Base rates must not make an unpriceable tiered model look preflighted."""
    prices = PriceSheet(date="2026-11-30", models={"tiered": TIERED, "flat": FLAT})
    registry = Registry(
        {"tiered": _model("tiered"), "flat": _model("flat")}
    )

    lenient = build_pool(registry=registry, sheet=prices)
    strict = build_pool(registry=registry, sheet=prices, require_priced=True)

    assert lenient.get("tiered") is not None
    assert lenient.get("tiered").cost == pytest.approx(1.25)
    assert "tiered" not in strict.ids()
    rejection = next(rejection for rejection in strict.rejected if rejection.model == "tiered")
    assert rejection.gate == SUPPLY
    assert rejection.reason == "unpriced"


def test_b07_require_priced_uses_the_same_alias_rule_as_admission() -> None:
    """A tier reached through an alias is rejected just like a direct id."""
    prices = PriceSheet(date="2026-11-30", models={"priced-as": TIERED})
    registry = Registry({"aliased": _model("aliased", ("priced-as",))})

    assert build_pool(registry=registry, sheet=prices).ids() == ("aliased",)
    strict = build_pool(registry=registry, sheet=prices, require_priced=True)
    assert strict.ids() == ()
    assert strict.rejected[0].reason == "unpriced"


def test_b07_pool_for_models_does_not_admit_a_tiered_target() -> None:
    """The active pool restriction inherits the canonical supply gate."""
    prices = PriceSheet(date="2026-11-30", models={"tiered": TIERED, "flat": FLAT})
    registry = Registry({"tiered": _model("tiered"), "flat": _model("flat")})

    strict = pool_for_models(
        ["tiered", "flat"], registry=registry, sheet=prices, require_priced=True
    )

    assert strict.ids() == ("flat",)
    assert [rejection.model for rejection in strict.rejected] == ["tiered"]


# ------------------------------------------------------------------------ B-08


ROUTER = RouterConfig(cheap_model="cheap-1", strong_model="strong-1", min_gap=0)


def _state() -> SessionState:
    return SessionState(session_id="s1", request_index=5, current_model="strong-1")


def _anthropic_body(blocks: list[tuple[str | None, str]]) -> dict[str, Any]:
    """Build one assistant turn plus one parallel Anthropic tool-result turn.

    ``(tool_use_id, name)`` declares an assistant ``tool_use``.  A ``None`` id
    produces a result block with no id at all, so no name can be inferred.
    """
    tool_uses: list[dict[str, Any]] = []
    results: list[dict[str, Any]] = []
    for tool_use_id, name in blocks:
        if tool_use_id is not None:
            tool_uses.append(
                {"type": "tool_use", "id": tool_use_id, "name": name, "input": {}}
            )
            results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": tool_use_id,
                    "content": [{"type": "text", "text": "ok"}],
                }
            )
        else:
            results.append(
                {"type": "tool_result", "content": [{"type": "text", "text": "ok"}]}
            )
    return {
        "model": "strong-1",
        "messages": [
            {"role": "user", "content": "do the work"},
            {"role": "assistant", "content": tool_uses},
            {"role": "user", "content": results},
        ],
    }


def _view(body: dict[str, Any]) -> dict[str, Any]:
    return _tool_result_view(body["messages"], body["messages"][-1])


@pytest.mark.parametrize("order", [("read", "edit"), ("edit", "read")])
def test_b08_mixed_read_edit_results_never_switch_regardless_of_order(
    order: tuple[str, str],
) -> None:
    """One edit in a parallel step keeps it on the strong model."""
    body = _anthropic_body([(f"tu_{name}", name) for name in order])

    decision = decide(body, _state(), ROUTER)

    assert decision.action == "STAY"
    assert decision.target_model is None


def test_b08_view_keeps_all_result_names_and_a_stable_representative() -> None:
    """The view aggregates names; it does not keep only the first result."""
    body = _anthropic_body([("tu_read", "read"), ("tu_edit", "edit")])

    view = _view(body)

    assert view["role"] == "tool"
    assert view["names"] == ("read", "edit")
    assert view["name"] == "edit"
    assert view.get("unresolved_tool") is not True


@pytest.mark.parametrize("order", [("read", "edit"), ("edit", "read")])
def test_b08_duplicate_tool_use_id_exposes_both_names_and_stays(
    order: tuple[str, str],
) -> None:
    """A duplicated id with conflicting names must not be picked by position."""
    body = _anthropic_body([("tu_duplicate", name) for name in order])

    view = _view(body)

    assert set(view["names"]) == {"read", "edit"}
    assert decide(body, _state(), ROUTER).action == "STAY"


def test_b08_duplicate_id_with_one_known_name_stays_easy() -> None:
    """Aggregation must not turn a repeated, unambiguous id into a hard step."""
    body = _anthropic_body([("tu_read", "read"), ("tu_read", "read")])

    decision = decide(body, _state(), ROUTER)

    assert decision.action == "SWITCH"
    assert decision.target_model == "cheap-1"
    assert decision.reason == "easy tool: read"


@pytest.mark.parametrize("missing_first", [True, False])
def test_b08_missing_tool_use_id_is_recorded_and_never_downgrades_the_step(
    missing_first: bool,
) -> None:
    """No id means no fabricated name; an unclassifiable result blocks easy."""
    blocks: list[tuple[str | None, str]] = [("tu_read", "read"), (None, "edit")]
    if missing_first:
        blocks.reverse()
    body = _anthropic_body(blocks)

    view = _view(body)

    assert view["names"] == ("read",)
    assert "name" not in view or view["name"] == "read"
    assert view["unresolved_tool"] is True
    assert decide(body, _state(), ROUTER).action == "STAY"


def test_b08_unknown_tool_use_id_is_recorded_and_never_downgrades_the_step() -> None:
    """An id with no matching assistant block is unresolved, not a guess."""
    body = _anthropic_body([("tu_read", "read")])
    body["messages"][-1]["content"].append(
        {
            "type": "tool_result",
            "tool_use_id": "tu_unknown",
            "content": [{"type": "text", "text": "ok"}],
        }
    )

    view = _view(body)

    assert view["names"] == ("read",)
    assert view["unresolved_tool"] is True
    assert decide(body, _state(), ROUTER).action == "STAY"


def test_b08_a_single_easy_result_still_switches() -> None:
    """The aggregation fix must not disable ordinary Anthropic tool routing."""
    body = _anthropic_body([("tu_read", "read")])

    decision = decide(body, _state(), ROUTER)

    assert decision.action == "SWITCH"
    assert decision.target_model == "cheap-1"
    assert decision.reason == "easy tool: read"


# ------------------------------------------------- context gate text accounting


def test_context_gate_counts_top_level_system_and_nested_tool_result_text() -> None:
    """Anthropic prompt text outside message.text still consumes the window."""
    body = {
        "system": "S" * 4000,
        "messages": [
            {"role": "user", "content": "hello"},
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "tu_1",
                        "content": [{"type": "text", "text": "R" * 4000}],
                    }
                ],
            },
        ],
    }

    needs = needs_from_body(body)

    assert needs.tokens == (4000 + 5 + 4000 + 3) // 4
    assert needs.tokens > 2000


def test_context_gate_sees_an_image_inside_a_nested_tool_result() -> None:
    """A nested tool-result image must not be classified as text-only."""
    body = {
        "system": [{"type": "text", "text": "look at this"}],
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "content": [
                            {"type": "image", "source": {"type": "base64", "data": "AAA"}}
                        ],
                    }
                ],
            }
        ],
    }

    assert needs_from_body(body).modality == "image"
