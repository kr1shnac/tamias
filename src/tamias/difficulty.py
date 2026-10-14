"""Coarse task-difficulty classification from a user's text.

The router's opt-in two-way prompt routing asks which model a new user turn
wants: the strong model for hard work, the cheap model for light work, or
UNKNOWN when the text says nothing either way.  Classification is a pure,
case-insensitive substring search over term sets; it returns only a label, so
no prompt text is ever stored in a decision or written to a log.
"""

from __future__ import annotations

from typing import Literal

__all__ = [
    "DifficultyClass",
    "TaskClass",
    "TierClass",
    "DEFAULT_STRONG_TERMS",
    "DEFAULT_WEAK_TERMS",
    "DEFAULT_MIDDLE_TERMS",
    "classify_task",
    "classify_difficulty",
    "classify_tier",
]

TaskClass = Literal["strong", "weak", "unknown"]
"""Which model a user turn is asking for.

``unknown`` never routes: the session keeps whatever model it is already on.
"""

DifficultyClass = Literal["strong", "weak"]
"""A forced two-way label: a turn is always either strong or weak work."""

TierClass = Literal["strong", "middle", "weak"]
"""A three-way label: strong (hard), middle (everyday) or weak (light) work."""

DEFAULT_STRONG_TERMS: frozenset[str] = frozenset(
    {
        "algorithm",
        "architecture",
        "concurrency",
        "deadlock",
        "debug",
        "design",
        "distributed",
        "investigate",
        "migrate",
        "optimize",
        "race",
        "refactor",
        "security",
    }
)
"""Terms that, by default, mark a turn as strong-model work."""

DEFAULT_WEAK_TERMS: frozenset[str] = frozenset(
    {
        "comment",
        "docstring",
        "format",
        "lint",
        "log",
        "readme",
        "rename",
        "typo",
        "variable",
        "whitespace",
    }
)
"""Terms that, by default, mark a turn as cheap-model work."""

DEFAULT_MIDDLE_TERMS: frozenset[str] = frozenset(
    {
        "summarize",
        "summarise",
        "summary",
        "describe",
        "outline",
        "overview",
        "rewrite",
        "convert",
        "draft",
        "paragraph",
        "example",
        "sample",
        "list",
        "short",
        "brief",
        "simple",
        "explain",
        "suggest",
        "ideas",
        "plan",
        "steps",
        "guide",
        "tips",
        "intro",
        "introduction",
    }
)
"""Terms that, by default, mark a turn as everyday (middle-model) work."""


def classify_task(
    text: str,
    strong_terms: frozenset[str] = DEFAULT_STRONG_TERMS,
    weak_terms: frozenset[str] = DEFAULT_WEAK_TERMS,
) -> TaskClass:
    """Label ``text`` as ``strong``, ``weak`` or ``unknown``.

    Matching is case-insensitive substring search, so a term may be a word
    (``typo``) or a phrase.  A strong term wins when both sets match, because on
    an ambiguous turn the strong model is the safe choice.  Empty term sets, or
    non-text input, always give ``unknown``.  Passing a term set replaces that
    side's defaults.
    """
    if not isinstance(text, str) or not text:
        return "unknown"
    lowered = text.lower()
    if any(term and term.lower() in lowered for term in strong_terms):
        return "strong"
    if any(term and term.lower() in lowered for term in weak_terms):
        return "weak"
    return "unknown"


# Hints used only by classify_difficulty, and only when the term search above
# matched nothing.  They are deliberately broad, overlapping phrasing: the point
# is to force a two-way answer, not to be clever.
_STRONG_HINTS: frozenset[str] = frozenset(
    {
        "why",
        "how",
        "explain",
        "analy",
        "compare",
        "trade-off",
        "tradeoff",
        "review",
        "design",
        "implement",
        "build",
        "integrate",
        "architect",
        "debug",
        "error",
        "exception",
        "traceback",
        "stack trace",
        "performance",
        "scalab",
        "scale",
        "pattern",
        "algorithm",
        "database",
        "schema",
        "query",
        "sql",
        "api",
        "endpoint",
        "secure",
        "encrypt",
        "auth",
        "concurren",
        "async",
        "thread",
        "distributed",
        "migrat",
        "test",
        "pytest",
        "step by step",
        "in detail",
        "prove",
        "proof",
        "derive",
        "calculate",
        "compute",
        "complex",
        "code",
        "function",
        "class",
        "module",
        "deploy",
        "server",
    }
)

_WEAK_HINTS: frozenset[str] = frozenset(
    {
        "what is",
        "who is",
        "when is",
        "where is",
        "which is",
        "capital of",
        "define",
        "meaning of",
        "translate",
        "spell",
        "hello",
        "hi ",
        "hey",
        "thanks",
        "thank you",
        "ok",
        "okay",
        "yes",
        "no",
        "good",
        "nice",
        "cool",
        "weather",
        "joke",
        "time",
        "date",
    }
)

# A code-looking turn is usually real work, whatever words it uses.
_CODE_MARKERS: tuple[str, ...] = (
    "```",
    "def ",
    "class ",
    "import ",
    "select ",
    "()",
    "->",
    "{",
    "}",
)


def classify_difficulty(
    text: str,
    strong_terms: frozenset[str] = DEFAULT_STRONG_TERMS,
    weak_terms: frozenset[str] = DEFAULT_WEAK_TERMS,
) -> DifficultyClass:
    """Force ``text`` into ``strong`` or ``weak`` -- never ``unknown``.

    The term search from :func:`classify_task` runs first, so configured and
    default vocabulary always wins.  When neither set matches, a small heuristic
    scores the turn: strong-looking words, longer and code-shaped text raise the
    score, casual and short factual questions lower it.  A tie falls to
    ``strong``, because over-serving an ambiguous turn is the safer mistake.
    """
    if not isinstance(text, str) or not text.strip():
        return "strong"
    matched = classify_task(text, strong_terms, weak_terms)
    if matched != "unknown":
        return matched

    return "weak" if _heuristic_score(text) < 0 else "strong"


def _heuristic_score(text: str) -> int:
    """The raw difficulty score used when no term matched. Higher is harder."""
    lowered = text.lower()
    score = 0
    score += sum(1 for hint in _STRONG_HINTS if hint in lowered)
    score -= sum(1 for hint in _WEAK_HINTS if hint in lowered)

    words = lowered.split()
    if len(words) >= 20:
        score += 2
    elif len(words) >= 12:
        score += 1
    elif len(words) <= 3:
        score -= 1

    if any(marker in lowered for marker in _CODE_MARKERS):
        score += 1

    if text.rstrip().endswith("?") and len(words) <= 8:
        score -= 1

    return score


def classify_tier(
    text: str,
    strong_terms: frozenset[str] = DEFAULT_STRONG_TERMS,
    weak_terms: frozenset[str] = DEFAULT_WEAK_TERMS,
    middle_terms: frozenset[str] = DEFAULT_MIDDLE_TERMS,
) -> TierClass:
    """Force ``text`` into ``strong``, ``middle`` or ``weak`` -- never unknown.

    The term searches run first, strongly before weakly and both before middle,
    so a configured or default keyword always wins.  With no keyword the
    heuristic score picks the band.  Middle is the default: text has to look
    clearly hard (a high score) to reach ``strong`` and clearly light to reach
    ``weak``.  A single "how"/"explain"-style hint is *not* enough to call a turn
    strong -- otherwise nearly every everyday request would skip the middle
    model.  Empty or non-text input is ``strong``, the safe default.
    """
    if not isinstance(text, str) or not text.strip():
        return "strong"
    lowered = text.lower()
    if any(term and term.lower() in lowered for term in strong_terms):
        return "strong"
    if any(term and term.lower() in lowered for term in weak_terms):
        return "weak"
    if any(term and term.lower() in lowered for term in middle_terms):
        return "middle"
    score = _heuristic_score(text)
    if score >= 3:
        return "strong"
    if score <= -2:
        return "weak"
    return "middle"
