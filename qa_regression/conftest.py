"""Isolation for Task 07E-QA regression tests.

The defective candidate is the copy extracted from the reviewed archive into
this workspace.  Every test imports that copy in preference to any installed
``tamias`` distribution, so the primary repository is never exercised.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

QA_ROOT = Path(__file__).resolve().parents[1]
CANDIDATE_SRC = QA_ROOT / "src"
CANDIDATE_TESTS = QA_ROOT / "tests"

# Front-of-path insertion: an installed production package must not win.
for path in (str(CANDIDATE_TESTS), str(CANDIDATE_SRC)):
    if path in sys.path:
        sys.path.remove(path)
    sys.path.insert(0, path)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail loudly if a regression test accidentally attempts a real connection."""

    def blocked(*args: object, **kwargs: object) -> None:
        raise AssertionError("network access is not permitted in Task 07E-QA")

    monkeypatch.setattr("socket.socket.connect", blocked, raising=True)
    monkeypatch.setattr("socket.socket.connect_ex", blocked, raising=True)
