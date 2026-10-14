"""Tests for the pure task-difficulty classifier."""

from __future__ import annotations

import pytest

from tamias.difficulty import (
    DEFAULT_MIDDLE_TERMS,
    DEFAULT_STRONG_TERMS,
    DEFAULT_WEAK_TERMS,
    classify_difficulty,
    classify_task,
    classify_tier,
)


@pytest.fixture
def strong_text() -> str:
    return "Investigate the concurrency deadlock, then refactor the cache architecture."


@pytest.fixture
def weak_text() -> str:
    return "Rename this variable, fix the typo, and tidy the docstring."


@pytest.fixture
def unknown_text() -> str:
    return "The quick brown fox jumps over the lazy dog."


def test_strong_text_classifies_strong(strong_text: str) -> None:
    assert classify_task(strong_text) == "strong"


def test_weak_text_classifies_weak(weak_text: str) -> None:
    assert classify_task(weak_text) == "weak"


def test_unknown_text_classifies_unknown(unknown_text: str) -> None:
    assert classify_task(unknown_text) == "unknown"


def test_empty_text_classifies_unknown() -> None:
    assert classify_task("") == "unknown"


def test_non_text_classifies_unknown() -> None:
    assert classify_task(None) == "unknown"  # type: ignore[arg-type]


def test_a_strong_term_wins_when_both_sets_match() -> None:
    assert classify_task("refactor and rename") == "strong"


def test_matching_is_case_insensitive() -> None:
    assert classify_task("REFACTOR and DEBUG the ARCHITECTURE") == "strong"


def test_matching_is_substring_not_whole_word() -> None:
    # The classifier is documented as a substring search, so a term matches
    # inside a longer word.
    assert classify_task("preformatted code") == "weak"


def test_custom_terms_replace_the_defaults() -> None:
    assert (
        classify_task("debug this", strong_terms=frozenset({"_nope"}), weak_terms=frozenset())
        == "unknown"
    )
    assert (
        classify_task(
            "frobnicate the widget",
            strong_terms=frozenset({"frobnicate"}),
            weak_terms=frozenset(),
        )
        == "strong"
    )


def test_empty_term_sets_never_route() -> None:
    assert classify_task("refactor", strong_terms=frozenset(), weak_terms=frozenset()) == "unknown"


def test_default_term_sets_are_populated() -> None:
    assert DEFAULT_STRONG_TERMS and DEFAULT_WEAK_TERMS
    assert DEFAULT_STRONG_TERMS.isdisjoint(DEFAULT_WEAK_TERMS)


def test_returns_a_known_label_for_assorted_inputs(
    strong_text: str, weak_text: str, unknown_text: str
) -> None:
    for text in (strong_text, weak_text, unknown_text, ""):
        assert classify_task(text) in {"strong", "weak", "unknown"}


def test_repeated_calls_are_stable(strong_text: str) -> None:
    assert classify_task(strong_text) == classify_task(strong_text)


def test_binary_strong_text_classifies_strong(strong_text: str) -> None:
    assert classify_difficulty(strong_text) == "strong"


def test_binary_weak_text_classifies_weak(weak_text: str) -> None:
    assert classify_difficulty(weak_text) == "weak"


def test_binary_never_returns_unknown(unknown_text: str) -> None:
    for text in (unknown_text, "", "hello", "what is the capital of France?"):
        assert classify_difficulty(text) in {"strong", "weak"}


def test_binary_treats_empty_and_non_text_as_strong() -> None:
    assert classify_difficulty("") == "strong"
    assert classify_difficulty("   ") == "strong"
    assert classify_difficulty(None) == "strong"  # type: ignore[arg-type]


def test_binary_short_factual_question_is_weak() -> None:
    assert classify_difficulty("what is the capital of France?") == "weak"


def test_binary_short_casual_turn_is_weak() -> None:
    assert classify_difficulty("hello") == "weak"


def test_binary_long_code_shaped_turn_is_strong() -> None:
    text = "could you redesign this database schema so it scales across many regions"
    assert classify_difficulty(text) == "strong"


def test_binary_still_honours_custom_terms() -> None:
    assert (
        classify_difficulty(
            "frobnicate the widget",
            strong_terms=frozenset({"frobnicate"}),
            weak_terms=frozenset(),
        )
        == "strong"
    )


def test_binary_with_empty_term_sets_still_forces_a_label(unknown_text: str) -> None:
    label = classify_difficulty(unknown_text, frozenset(), frozenset())
    assert label in {"strong", "weak"}


def test_tier_strong_text_is_strong(strong_text: str) -> None:
    assert classify_tier(strong_text) == "strong"


def test_tier_weak_text_is_weak(weak_text: str) -> None:
    assert classify_tier(weak_text) == "weak"


def test_tier_neutral_sentence_is_middle(unknown_text: str) -> None:
    assert classify_tier(unknown_text) == "middle"


def test_tier_middle_term_is_middle() -> None:
    assert classify_tier("please summarize this") == "middle"


def test_tier_casual_turn_is_weak() -> None:
    assert classify_tier("hello") == "weak"


def test_tier_never_returns_unknown(unknown_text: str) -> None:
    for text in (unknown_text, "", "hello", "what is the capital of France?", "summarize this"):
        assert classify_tier(text) in {"strong", "middle", "weak"}


def test_tier_empty_and_non_text_are_strong() -> None:
    assert classify_tier("") == "strong"
    assert classify_tier("   ") == "strong"
    assert classify_tier(None) == "strong"  # type: ignore[arg-type]


def test_tier_strong_term_beats_middle_term() -> None:
    assert classify_tier("refactor and summarize") == "strong"


def test_tier_weak_term_beats_middle_term() -> None:
    assert classify_tier("fix a typo and summarize") == "weak"


def test_tier_everyday_how_to_prompt_is_middle() -> None:
    assert classify_tier("Explain how to set up a home wifi router.") == "middle"


def test_tier_short_writing_prompt_is_middle() -> None:
    assert classify_tier("Write a short paragraph about climate change.") == "middle"


def test_tier_planning_prompt_is_middle() -> None:
    assert classify_tier("Give me a plan with a few tips for saving money.") == "middle"


def test_tier_a_single_strong_hint_is_not_enough_to_route_to_strong() -> None:
    # "how" alone is a strong hint, but an everyday "how do I" request should
    # still reach the middle model rather than skipping to the strong one.
    assert classify_tier("How do I change my password") == "middle"


def test_tier_very_hard_prompt_without_a_strong_term_is_strong() -> None:
    text = (
        "Deploy a Node api endpoint, then test the server and review the code "
        "function by function in detail, step by step."
    )
    assert classify_tier(text) == "strong"


def test_tier_custom_terms_choose_each_band() -> None:
    empty = frozenset()
    assert (
        classify_tier(
            "frobnicate",
            strong_terms=frozenset({"frobnicate"}),
            weak_terms=empty,
            middle_terms=empty,
        )
        == "strong"
    )
    assert (
        classify_tier(
            "twiddle", strong_terms=empty, weak_terms=empty, middle_terms=frozenset({"twiddle"})
        )
        == "middle"
    )
    assert (
        classify_tier(
            "zap", strong_terms=empty, weak_terms=frozenset({"zap"}), middle_terms=empty
        )
        == "weak"
    )


def test_middle_term_set_is_populated_and_disjoint_from_the_others() -> None:
    assert DEFAULT_MIDDLE_TERMS
    assert DEFAULT_MIDDLE_TERMS.isdisjoint(DEFAULT_STRONG_TERMS)
    assert DEFAULT_MIDDLE_TERMS.isdisjoint(DEFAULT_WEAK_TERMS)
