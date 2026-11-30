"""Offline regression tests for the final publication workflow.

B-09 was a workflow-logic defect: GitHub matches ``workflow_run.workflows`` by
display name, so a same-named workflow could authorize a release. The corrected
workflow is dispatch-only, separates build and publish privileges, and proves
CI provenance through the canonical ``ci.yml`` Actions API before publication.
These tests read the shipped YAML and execute its shell guards against fakes;
they never call GitHub, install dependencies or trigger a publication.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
PUBLISH = REPO / ".github" / "workflows" / "publish.yml"
CANONICAL = ".github/workflows/ci.yml"
CI_GUARD_NAME = "Require successful canonical CI workflow and gates for the release commit"
HASH_NAME = "Verify artifact hashes and exclude the manifest from publication"
DOWNLOAD_NAME = "Download the artifact from this workflow run"
REQUIRED_GATES = [
    "test (3.11)",
    "test (3.12)",
    "test (3.13)",
    "test (3.14)",
    "platform (macos-latest)",
    "platform (windows-latest)",
    "plugin",
    "package",
    "audit",
    "smoke",
]
SHA = "a" * 40


def _publish_text() -> str:
    return PUBLISH.read_text(encoding="utf-8")


def _steps(text: str) -> list[tuple[str, str]]:
    """Return each step's name and literal ``run: |`` script."""
    lines = text.splitlines()
    steps: list[tuple[str, str]] = []
    index = 0
    while index < len(lines):
        raw = lines[index]
        stripped = raw.strip()
        if not (stripped.startswith("- name:") or stripped.startswith("- uses:")):
            index += 1
            continue
        step_indent = len(raw) - len(raw.lstrip())
        name = (
            stripped.split(":", 1)[1].strip()
            if stripped.startswith("- name:")
            else stripped
        )
        script_lines: list[str] = []
        cursor = index + 1
        while cursor < len(lines):
            line = lines[cursor]
            current = line.strip()
            indent = len(line) - len(line.lstrip())
            if current and indent <= step_indent and current.startswith("- "):
                break
            if current == "run: |":
                for body in lines[cursor + 1 :]:
                    if not body.strip():
                        continue
                    body_indent = len(body) - len(body.lstrip())
                    if body_indent <= indent:
                        break
                    script_lines.append(body[indent + 2 :])
                break
            cursor += 1
        steps.append((name, "\n".join(script_lines)))
        index = cursor
    return steps


def _step_script(text: str, name: str) -> str:
    return next(script for step_name, script in _steps(text) if step_name == name)


def _job_block(text: str, name: str) -> str:
    start = text.index(f"  {name}:")
    return text[start:].split("\n  publish:", 1)[0] if name != "publish" else text[start:]


def _msys_path(path: Path) -> str:
    """A Windows path expressed the way Git Bash expects it."""
    resolved = path.resolve()
    raw = str(resolved)
    if os.name != "nt":
        return raw
    drive, tail = os.path.splitdrive(raw)
    if len(drive) == 2 and drive[1] == ":":
        return f"/{drive[0].lower()}{tail.replace(os.sep, '/')}"
    if tail.startswith("\\\\"):
        parts = [part for part in tail.split(os.sep) if part]
        if len(parts) >= 2:
            remainder = "/" + "/".join(parts[2:]) if len(parts) > 2 else ""
            return f"//{parts[0]}/{parts[1]}{remainder}"
    return tail.replace(os.sep, "/")


def _bash_executable() -> str:
    """Find the real Git Bash, not Windows' WSL ``bash.exe`` shim."""
    if os.name != "nt":
        found = shutil.which("bash")
        assert found is not None, "bash is required to exercise the workflow guards"
        return found
    roots: list[Path] = []
    for variable in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        base = os.environ.get(variable)
        if base:
            roots.append(Path(base) / "Git")
    git = shutil.which("git")
    if git:
        git_path = Path(git).resolve()
        roots.extend((git_path.parent.parent, git_path.parent.parent.parent))
    seen: set[str] = set()
    for root in roots:
        for relative in ("bin/bash.exe", "usr/bin/bash.exe"):
            candidate = root / relative
            key = str(candidate).lower()
            if key not in seen and candidate.is_file():
                seen.add(key)
                return str(candidate)
    raise AssertionError("Git Bash was not found; Windows CI must provide it")


def _bash_environment(env: dict[str, str]) -> dict[str, str]:
    """Make inherited Windows paths usable inside Git Bash."""
    result = dict(env)
    if os.name != "nt":
        return result
    entries = [entry for entry in result.get("PATH", "").split(os.pathsep) if entry]
    result["PATH"] = ":".join(_msys_path(Path(entry)) for entry in entries)
    if result.get("RUNNER_TEMP"):
        result["RUNNER_TEMP"] = _msys_path(Path(result["RUNNER_TEMP"]))
    # Either variable can stop MSYS from handing POSIX arguments to python.exe.
    result.pop("MSYS_NO_PATHCONV", None)
    result.pop("MSYS2_ARG_CONV_EXCL", None)
    return result


def _install_fake_python3(bindir: Path) -> None:
    """Windows has no reliable ``python3`` on PATH; route it to this test."""
    shim = bindir / "python3"
    shim.write_text(
        f'#!/bin/sh\nexec "{_msys_path(Path(sys.executable))}" "$@"\n',
        encoding="utf-8",
    )
    shim.chmod(0o755)


def _run_bash(
    script: Path,
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [_bash_executable(), _msys_path(script)],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        env=_bash_environment(env if env is not None else os.environ.copy()),
    )


def _successful_runs(
    *,
    head_sha: str = SHA,
    conclusion: str = "success",
    workflow_path: str = CANONICAL,
) -> dict[str, object]:
    return {
        "total_count": 1,
        "workflow_runs": [
            {
                "id": 42,
                "workflow_id": 7,
                "path": workflow_path + "@master",
                "head_branch": "master",
                "head_sha": head_sha,
                "event": "push",
                "status": "completed",
                "conclusion": conclusion,
                "run_started_at": "2026-11-30T00:00:00Z",
                "head_repository": {"full_name": "owner/repo"},
            }
        ],
    }


def _successful_jobs(*, run_id: int = 42, head_sha: str = SHA) -> dict[str, object]:
    return {
        "total_count": len(REQUIRED_GATES),
        "jobs": [
            {
                "id": index,
                "run_id": run_id,
                "head_sha": head_sha,
                "name": name,
                "status": "completed",
                "conclusion": "success",
                "started_at": "2026-11-30T00:00:00Z",
            }
            for index, name in enumerate(REQUIRED_GATES, start=1)
        ],
    }


def _run_ci_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    runs: dict[str, object],
    jobs: dict[str, object],
    workflow_path: str = CANONICAL,
) -> subprocess.CompletedProcess[str]:
    case_dir = tmp_path / f"case-{len(list(tmp_path.iterdir()))}"
    case_dir.mkdir()
    bindir = case_dir / "fake-bin"
    bindir.mkdir()
    runner_temp = case_dir / "runner"
    runner_temp.mkdir()
    fake_gh = bindir / "gh"
    fake_gh.write_text(
        '''#!/bin/sh
case "$*" in
  *"actions/workflows/7/runs?"*) printf '%s\\n' "$FAKE_RUNS" ;;
  *"actions/workflows/ci.yml") printf '%s\\n' "$FAKE_WORKFLOW" ;;
  *"actions/runs/"*"/jobs"*) printf '%s\\n' "$FAKE_JOBS" ;;
  *) echo "unexpected gh API call: $*" >&2; exit 1 ;;
esac
''',
        encoding="utf-8",
    )
    fake_gh.chmod(0o755)
    if os.name == "nt":
        _install_fake_python3(bindir)
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("FAKE_RUNS", json.dumps(runs))
    monkeypatch.setenv("FAKE_JOBS", json.dumps(jobs))
    monkeypatch.setenv("FAKE_WORKFLOW", json.dumps({"id": 7, "path": workflow_path}))
    monkeypatch.setenv("GH_TOKEN", "test-token")
    monkeypatch.setenv("SHA", SHA)
    monkeypatch.setenv("REPOSITORY", "owner/repo")
    monkeypatch.setenv("CANONICAL_WORKFLOW", CANONICAL)
    monkeypatch.setenv("DEFAULT_BRANCH", "master")
    monkeypatch.setenv("RUNNER_TEMP", str(runner_temp))

    guard = case_dir / "guard.sh"
    guard.write_text(
        "#!/usr/bin/env bash\nset -eu\n"
        + _step_script(_publish_text(), CI_GUARD_NAME)
        + "\n",
        encoding="utf-8",
    )
    guard.chmod(0o755)
    return _run_bash(guard)


def test_publication_is_dispatch_only_with_explicit_inputs() -> None:
    text = _publish_text()
    trigger_block = text.split("\npermissions:", 1)[0]

    assert "on:\n  workflow_dispatch:" in trigger_block
    assert "      tag:" in trigger_block
    assert "      sha:" in trigger_block
    assert trigger_block.count("required: true") == 2
    for trigger in ("  workflow_run:", "  push:", "  release:", "  schedule:"):
        assert trigger not in trigger_block


def test_build_and_publish_jobs_have_separated_read_only_permissions() -> None:
    text = _publish_text()
    build = _job_block(text, "build_and_verify")
    publish = _job_block(text, "publish")

    assert "    permissions:\n      contents: read\n      actions: read\n" in build
    assert "checks:" not in build
    assert "id-token: write" not in build
    assert "    permissions:\n      contents: read\n      id-token: write\n" in publish
    assert "needs: build_and_verify" in publish
    assert "      name: pypi" in publish


def test_all_workflow_actions_are_pinned() -> None:
    uses = re.findall(r"uses:\s*(\S+)", _publish_text())

    assert uses
    for action in uses:
        assert re.fullmatch(r"[^@\s]+@[0-9a-f]{40}(?: # .+)?", action), action


def test_canonical_ci_guard_uses_workflow_specific_actions_api() -> None:
    script = _step_script(_publish_text(), CI_GUARD_NAME)

    assert "actions/workflows/ci.yml" in script
    assert "actions/workflows/$workflow_id/runs" in script
    assert 'run.get("workflow_id") == int(workflow_id)' in script
    assert 'run.get("head_branch") == default_branch' in script
    assert "head_sha=$SHA&status=success&event=push" in script
    assert 'workflow.get("path") != canonical' in script
    assert 'run.get("head_sha") == sha' in script
    assert 'head_repository == repository' in script
    assert 'run.get("conclusion") == "success"' in script
    assert "actions/runs/$run_id/jobs" in script
    assert 'job.get("head_sha") != sha' in script
    assert 'job.get("run_id")) != str(run_id)' in script
    for gate in REQUIRED_GATES:
        assert f'"{gate}"' in script


def test_ci_guard_accepts_canonical_ci_and_rejects_wrong_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    accepted = _run_ci_guard(tmp_path, monkeypatch, _successful_runs(), _successful_jobs())
    assert accepted.returncode == 0, accepted.stderr

    wrong_path = _run_ci_guard(
        tmp_path,
        monkeypatch,
        _successful_runs(),
        _successful_jobs(),
        workflow_path=".github/workflows/not-ci.yml",
    )
    assert wrong_path.returncode != 0
    assert "is not .github/workflows/ci.yml" in wrong_path.stderr

    wrong_commit = _run_ci_guard(
        tmp_path,
        monkeypatch,
        _successful_runs(head_sha="b" * 40),
        _successful_jobs(),
    )
    assert wrong_commit.returncode != 0

    failed_run = _run_ci_guard(
        tmp_path,
        monkeypatch,
        _successful_runs(conclusion="failure"),
        _successful_jobs(),
    )
    assert failed_run.returncode != 0

    wrong_workflow_payload = _run_ci_guard(
        tmp_path,
        monkeypatch,
        _successful_runs(workflow_path=".github/workflows/not-ci.yml"),
        _successful_jobs(),
    )
    assert wrong_workflow_payload.returncode != 0

    wrong_id = _successful_runs()
    wrong_id["workflow_runs"][0]["workflow_id"] = 8
    assert _run_ci_guard(tmp_path, monkeypatch, wrong_id, _successful_jobs()).returncode != 0

    wrong_branch = _successful_runs()
    wrong_branch["workflow_runs"][0]["head_branch"] = "feature"
    assert (
        _run_ci_guard(tmp_path, monkeypatch, wrong_branch, _successful_jobs()).returncode != 0
    )

    wrong_job_run = _run_ci_guard(
        tmp_path, monkeypatch, _successful_runs(), _successful_jobs(run_id=999)
    )
    assert wrong_job_run.returncode != 0

    wrong_job_commit = _run_ci_guard(
        tmp_path, monkeypatch, _successful_runs(), _successful_jobs(head_sha="c" * 40)
    )
    assert wrong_job_commit.returncode != 0

    jobs = _successful_jobs()
    assert isinstance(jobs["jobs"], list)
    jobs["jobs"] = [job for job in jobs["jobs"] if job["name"] != "smoke"]
    jobs["total_count"] = len(jobs["jobs"])
    missing_gate = _run_ci_guard(tmp_path, monkeypatch, _successful_runs(), jobs)
    assert missing_gate.returncode != 0
    assert "missing required CI gates: smoke" in missing_gate.stderr


def test_release_source_checks_and_frozen_dependency_order() -> None:
    text = _publish_text()
    build = _job_block(text, "build_and_verify")

    for token in (
        'refs/tags/$TAG^{commit}',
        "git merge-base --is-ancestor",
        ".github/workflows/publish.yml .github/workflows/ci.yml",
        "pyproject_version",
        "module_version",
        "plugin_version",
        "tamias/plugin/bun.lock",
        "sha256sum *.whl *.tar.gz > SHA256SUMS.txt",
    ):
        assert token in build, token

    names = [name for name, _ in _steps(text)]
    bun_setup = names.index("Install frozen Bun dependencies before Python tests")
    frozen_install = names.index("Install frozen plugin dependencies")
    python_gate = names.index("Run the Python gate on the release source")
    assert bun_setup < frozen_install < python_gate


def test_download_uses_the_current_run_without_extra_inputs() -> None:
    publish = _job_block(_publish_text(), "publish")
    block = publish.split(f"- name: {DOWNLOAD_NAME}", 1)[1].split("- name:", 1)[0]

    assert "actions/download-artifact@d3f86a106a0bac45b974a628896c90dbdf5c8093" in block
    assert "name: validated-distributions" in block
    assert "run-id:" not in block
    assert "github-token:" not in block


def test_privileged_job_runs_no_repository_code() -> None:
    publish = _job_block(_publish_text(), "publish")
    publish_scripts = "\n".join(script for _, script in _steps(publish) if script)

    for forbidden in (
        "actions/checkout@",
        "actions/setup-python@",
        "oven-sh/setup-bun@",
        "python -m pytest",
        "python -m ruff",
        "python -m build",
        "python -m pip",
        "bun install",
        "git ",
    ):
        assert forbidden not in publish_scripts, forbidden
    assert "pypa/gh-action-pypi-publish@7245906fb61fa33a13554f9d5fb856fe61758086" in publish
    assert "packages-dir: dist" in publish


def test_hash_gate_moves_the_manifest_out_of_the_publish_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    runner = tmp_path / "runner"
    runner.mkdir()
    files = {
        "tamias-2.0.0-py3-none-any.whl": b"wheel bytes",
        "tamias-2.0.0.tar.gz": b"sdist bytes",
    }
    lines = [
        f"{hashlib.sha256(content).hexdigest()}  {name}\n"
        for name, content in files.items()
    ]
    for name, content in files.items():
        (dist / name).write_bytes(content)
    (dist / "SHA256SUMS.txt").write_text("".join(lines), encoding="utf-8", newline="\n")
    monkeypatch.setenv("RUNNER_TEMP", str(runner))

    script = tmp_path / "hash.sh"
    script.write_text(
        "#!/usr/bin/env bash\nset -eu\n"
        + _step_script(_publish_text(), HASH_NAME)
        + "\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    result = _run_bash(script, cwd=tmp_path)

    assert result.returncode == 0, result.stderr
    assert sorted(path.name for path in dist.iterdir()) == sorted(files)
    manifest = runner / "tamias-publish-SHA256SUMS.txt"
    assert manifest.exists()
    assert manifest.read_text(encoding="utf-8") == "".join(lines)


def test_hash_gate_rejects_a_corrupted_distribution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    runner = tmp_path / "runner"
    runner.mkdir()
    name = "tamias-2.0.0-py3-none-any.whl"
    (dist / name).write_bytes(b"good")
    (dist / "tamias-2.0.0.tar.gz").write_bytes(b"sdist")
    digest = hashlib.sha256(b"good").hexdigest()
    (dist / "SHA256SUMS.txt").write_text(
        f"{digest}  {name}\n{digest}  tamias-2.0.0.tar.gz\n",
        encoding="utf-8",
        newline="\n",
    )
    (dist / name).write_bytes(b"tampered")
    monkeypatch.setenv("RUNNER_TEMP", str(runner))

    script = tmp_path / "hash.sh"
    script.write_text(
        "#!/usr/bin/env bash\nset -eu\n"
        + _step_script(_publish_text(), HASH_NAME)
        + "\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    result = _run_bash(script, cwd=tmp_path)

    assert result.returncode != 0
    assert (dist / "SHA256SUMS.txt").exists()


def test_independent_qa_is_in_ci_and_release_gates() -> None:
    ci = (REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    command = "python -m pytest -q -p no:cacheprovider qa_regression"
    assert command in ci
    assert command in _step_script(_publish_text(), "Run the Python gate on the release source")
