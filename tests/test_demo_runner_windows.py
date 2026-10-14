"""The Windows demo runner (demo/run_arm.ps1) must mirror run_arm.sh.

Same boundary and same non-destructive guarantee as the POSIX runner, and the
same two cheap checks: read the script statically and run its --help.  These
tests only run on Windows, where PowerShell is available.
"""

from __future__ import annotations

import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
RUN_ARM_PS1 = REPO / "demo" / "run_arm.ps1"

POWERSHELL = shutil.which("powershell") or shutil.which("pwsh")

pytestmark = pytest.mark.skipif(
    sys.platform != "win32" or POWERSHELL is None,
    reason="Windows-only demo runner; needs powershell.exe",
)


def _run(*extra: str, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(RUN_ARM_PS1), *extra],
        capture_output=True,
        text=True,
        cwd=REPO,
        timeout=timeout,
    )


def test_ps_runner_never_requests_active_routing() -> None:
    text = RUN_ARM_PS1.read_text(encoding="utf-8")
    assert "--router-mode active" not in text
    assert "router-mode active" not in text


def test_ps_runner_documents_the_alpha_boundary() -> None:
    text = RUN_ARM_PS1.read_text(encoding="utf-8")
    assert "shadow" in text
    assert "--force" in text


def test_ps_runner_help_exits_zero() -> None:
    completed = _run("--help")
    assert completed.returncode == 0
    assert "usage:" in (completed.stdout + completed.stderr)


def test_ps_runner_fails_fast_when_proxy_port_is_busy() -> None:
    """A stale listener on the proxy port must abort before any real work."""
    held = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    held.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        held.bind(("127.0.0.1", 8000))
        held.listen(1)
        we_hold = True
    except OSError:
        held.close()
        we_hold = False
    try:
        completed = _run("routed", "99", "--dry-run", timeout=60)
    finally:
        if we_hold:
            held.close()
    out = completed.stdout + completed.stderr
    assert completed.returncode != 0
    assert "already in use" in out
