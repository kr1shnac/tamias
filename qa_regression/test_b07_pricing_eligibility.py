"""B-07: price-sheet eligibility must agree across candidate and cost paths.

``require_priced=True`` admits a tiered entry because ``blended_cost`` only
looks at the two base rates.  Every request-time path refuses that same entry:
``can_price``, ``conservative_ceiling_usd`` and ``compute_cost``.  A model can
therefore be selected in Active mode and then fail closed without a usable
reservation ceiling.
"""

from __future__ import annotations

import pytest

from tamias.candidates import build_pool, needs_from_body, pool_for_models
from tamias.pricing import ModelPrice, PriceSheet, can_price, compute_cost, conservative_ceiling_usd
from tamias.registry import ModelInfo, Registry
from tamias.types import Usage

TIERED = "tiered"
FLAT = "flat"
PARTIAL = "partial"


def _info(model_id: str) -> ModelInfo:
    return ModelInfo(
        id=model_id,
        provider="test",
        context_window=128_000,
        tools=True,
        reasoning=False,
        efforts=(),
    )


def _registry(*ids: str) -> Registry:
    return Registry({model_id: _info(model_id) for model_id in ids})


def _sheet() -> PriceSheet:
    return PriceSheet(
        date="2026-11-30",
        models={
            TIERED: ModelPrice(input=3.0, output=15.0, tiers=("tier_200k_input",)),
            FLAT: ModelPrice(input=3.0, output=15.0),
            PARTIAL: ModelPrice(input=3.0, output=None),
        },
    )


def test_b07_tiered_entry_is_unpriceable_at_request_time() -> None:
    """Already-correct control: the request-time gates refuse tiered rates."""
    sheet = _sheet()
    assert can_price(TIERED, sheet) is False
    assert (
        conservative_ceiling_usd(
            TIERED, sheet, input_upper_tokens=10, output_upper_tokens=10
        )
        is None
    )
    assert compute_cost(TIERED, Usage(10, 5, 0, 0), sheet).usd is None


def test_b07_tiered_entry_must_not_be_admitted_by_require_priced() -> None:
    """Reproduces B-07: eligibility disagrees with the request-time gates."""
    sheet = _sheet()
    pool = pool_for_models(
        [TIERED],
        registry=_registry(TIERED),
        sheet=sheet,
        require_priced=True,
    )
    assert [candidate.model for candidate in pool.candidates] == []
    assert [rejection.model for rejection in pool.rejected if rejection.reason == "unpriced"] == [
        TIERED
    ]


def test_b07_flat_entry_remains_eligible() -> None:
    pool = pool_for_models(
        [FLAT], registry=_registry(FLAT), sheet=_sheet(), require_priced=True
    )
    assert [candidate.model for candidate in pool.candidates] == [FLAT]


def test_b07_partial_rates_remain_ineligible() -> None:
    pool = pool_for_models(
        [PARTIAL], registry=_registry(PARTIAL), sheet=_sheet(), require_priced=True
    )
    assert [candidate.model for candidate in pool.candidates] == []


def test_b07_build_pool_and_pool_for_models_agree() -> None:
    sheet = _sheet()
    full = build_pool(
        registry=_registry(TIERED, FLAT), sheet=sheet, require_priced=True
    )
    restricted = pool_for_models(
        [TIERED, FLAT], registry=_registry(TIERED, FLAT), sheet=sheet, require_priced=True
    )
    assert [c.model for c in full.candidates] == [c.model for c in restricted.candidates]
    assert all(c.model != TIERED for c in full.candidates)


@pytest.mark.parametrize(
    "body",
    [
        {"system": "S" * 400, "messages": [{"role": "user", "content": "A" * 400}]},
        {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "A" * 400},
                        {
                            "type": "tool_result",
                            "tool_use_id": "tu_1",
                            "content": "B" * 400,
                        },
                    ],
                }
            ]
        },
        {
            "system": [{"type": "text", "text": "S" * 400}],
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "tu_1",
                            "content": [{"type": "text", "text": "B" * 400}],
                        }
                    ],
                }
            ],
        },
    ],
)
def test_b07_gate_estimate_counts_all_anthropic_text(body: dict[str, object]) -> None:
    """Related: a context-window gate must count system and tool-result text."""
    assert needs_from_body(body).tokens == 200
