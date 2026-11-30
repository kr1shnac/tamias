"""Frozen records shared by every part of tamias.

A None in any field of these records always means UNKNOWN.  It never means
zero: an upstream API that does not report a token count has not told us the
count was zero, and inventing a zero would silently understate cost.
"""

from dataclasses import dataclass
from typing import Literal

__all__ = ["Usage", "CostBreakdown", "Decision", "SessionState", "ToolClass"]

ToolClass = Literal["read", "edit", "shell", "unknown"]
"""Which family a tool name belongs to.

``unknown`` is also the answer for neutral names (todo, plan, task, think) and
for anything ambiguous or unrecognised: UNKNOWN never routes.
"""


@dataclass(frozen=True, slots=True)
class Usage:
    """Token counts reported by the upstream API for one request.

    Any field may be None, which means the upstream did not report it.
    """

    input_tokens: int | None
    output_tokens: int | None
    cached_input_tokens: int | None
    cache_write_tokens: int | None
    cache_write_1h_tokens: int | None = None
    provider_cost_usd: float | None = None


@dataclass(frozen=True, slots=True)
class CostBreakdown:
    """Cost of one request plus enough detail to audit it later.

    usd is None when the cost is UNKNOWN: either the model was missing from
    the price sheet or a needed token count or rate was missing.  formula
    always states the arithmetic in readable form, even when it cannot be
    evaluated.

    source says which observation usd is: ``computed`` for a list-price
    arithmetic over logged token counts, ``unknown`` when it could not be
    computed.  A provider-billed amount is never folded in here -- it is a
    separate measurement carried by ``Usage.provider_cost_usd`` and stored in
    its own column -- so a computed number is never labelled with money the
    provider actually charged.
    """

    usd: float | None
    formula: str
    price_sheet_date: str
    source: Literal["computed", "unknown"] = "computed"


@dataclass(frozen=True, slots=True)
class Decision:
    """A routing decision.

    persisted_only marks a decision that was recorded but not acted on, i.e. a
    shadow-mode decision: target_model then names the model that WOULD have
    been used, and action says nothing about what actually happened.

    availability marks a switch that exists because the requested model cannot
    answer right now (a provider limit), not because a cheaper model would do.
    It is recorded in every mode, but only active mode applies it pre-flight:
    shadow still sends the requested model and may fail over after the provider
    refuses it.
    """

    action: Literal["STAY", "SWITCH"]
    target_model: str | None
    reason: str
    target_effort: str | None = None
    persisted_only: bool = False
    availability: bool = False


@dataclass(frozen=True, slots=True)
class SessionState:
    """Where one session currently sits in its routing sequence.

    Holds no conversation content: only the session identity, how many
    requests have been seen, and the model currently in use.

    ``last_switch_index`` is the ``request_index`` of the last request whose
    routing was actually *applied* -- the one that moved the conversation off
    the model the caller named.  It is what makes ``min_gap`` mean "requests
    since the last switch" rather than "requests since the session started":
    without it a long conversation that keeps coming back to the requested
    model (every planning turn does) switches again the moment one easy tool
    arrives, rebuilding the prompt cache on every step.
    """

    session_id: str
    request_index: int
    current_model: str
    last_switch_index: int | None = None
