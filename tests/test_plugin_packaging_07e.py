"""Regression tests for Task 07E packaging and publication corrections.

These tests are deliberately independent of the main CLI test module so the
packaging patch can be integrated without replacing a file owned by another
engineering session. They never touch the network or a real Bun install.
"""

from __future__ import annotations

import shutil
import tomllib
from pathlib import Path

import pytest

from tamias import cli

ROOT = Path(__file__).resolve().parents[1]
LOCKFILE = ROOT / "tamias-opencode-plugin" / "bun.lock"


def test_pyproject_ships_the_accepted_lockfile() -> None:
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    wheel = config["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
    sdist = config["tool"]["hatch"]["build"]["targets"]["sdist"]["include"]

    assert wheel["tamias-opencode-plugin/bun.lock"] == "tamias/plugin/bun.lock"
    assert "/tamias-opencode-plugin/bun.lock" in sdist

    lock_text = LOCKFILE.read_text(encoding="utf-8")
    assert '"solid-js": ["solid-js@1.9.18"' in lock_text, "accepted lockfile changed"
    assert '"version": "0.3.1"' in (
        ROOT / "tamias-opencode-plugin" / "package.json"
    ).read_text(encoding="utf-8")


def _bundled_plugin(tmp_path: Path, lock_text: bytes) -> Path:
    plugin = tmp_path / "site-packages" / "tamias" / "plugin"
    (plugin / "src").mkdir(parents=True)
    (plugin / "tui.tsx").write_text("export default {}\n", encoding="utf-8")
    (plugin / "package.json").write_text(
        '{"name":"tamias-opencode-plugin","version":"0.3.1"}', encoding="utf-8"
    )
    (plugin / "tsconfig.json").write_text("{}", encoding="utf-8")
    (plugin / "bun.lock").write_bytes(lock_text)
    return plugin


def _isolate(tmp_path: Path, plugin: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(cli, "__file__", str(plugin.parent / "cli.py"))
    monkeypatch.delenv("TAMIAS_PLUGIN_DIR", raising=False)
    monkeypatch.delenv(cli.PLUGIN_ENV_HOME, raising=False)
    monkeypatch.setenv(cli.PLUGIN_ENV_HOME, str(tmp_path / "data"))
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/bun")
    return tmp_path / "data" / "plugin"


def _working_target(target: Path) -> Path:
    target.mkdir(parents=True, exist_ok=False)
    marker = target / "working-plugin-marker"
    marker.write_text("keep me", encoding="utf-8")
    return marker


def _successful_bun(command: list[str], calls: list[list[str]]) -> _Done:
    calls.append(list(command))
    staging = Path(command[-1])
    (staging / "node_modules" / cli.PLUGIN_RUNTIME_PEER).mkdir(parents=True)
    return _Done()


class _Done:
    returncode = 0
    stdout = ""
    stderr = ""


def test_installer_stages_lockfile_and_runs_frozen_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock = LOCKFILE.read_bytes()
    plugin = _bundled_plugin(tmp_path, lock)
    target = _isolate(tmp_path, plugin, monkeypatch)
    calls: list[tuple[list[str], bytes]] = []

    def fake_run(command: list[str], **kwargs: object) -> _Done:
        staging = Path(command[-1])
        staged_lock = (staging / "bun.lock").read_bytes()
        calls.append((list(command), staged_lock))
        (staging / "node_modules" / cli.PLUGIN_RUNTIME_PEER).mkdir(parents=True)
        return _Done()

    monkeypatch.setattr(cli.subprocess, "run", fake_run)

    resolved, note = cli._install_bundled_plugin()

    assert note is None
    assert resolved == target
    assert calls, "Bun was not invoked"
    command, staged_lock = calls[0]
    assert command[:4] == ["bun", "install", "--frozen-lockfile", "--cwd"]
    assert "--frozen-lockfile" in command
    assert staged_lock == lock
    assert (target / "bun.lock").read_bytes() == lock
    assert not list(target.parent.glob(".plugin-staging-*"))


def test_failed_frozen_install_preserves_an_existing_installation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin = _bundled_plugin(tmp_path, LOCKFILE.read_bytes())
    target = _isolate(tmp_path, plugin, monkeypatch)
    marker = _working_target(target)
    commands: list[list[str]] = []

    class Failed(_Done):
        returncode = 1
        stderr = "lockfile would be modified\n"

    def fake_run(command: list[str], **kwargs: object) -> Failed:
        commands.append(list(command))
        return Failed()

    monkeypatch.setattr(cli.subprocess, "run", fake_run)

    resolved, note = cli._install_bundled_plugin()

    assert resolved is None
    assert note and "bun install failed" in note
    assert commands and "--frozen-lockfile" in commands[0]
    assert marker.read_text(encoding="utf-8") == "keep me"
    assert not list(target.parent.glob(".plugin-staging-*"))
    assert not list(target.parent.glob(".plugin-backup-*"))


def test_backup_rename_failure_preserves_original_installation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin = _bundled_plugin(tmp_path, LOCKFILE.read_bytes())
    target = _isolate(tmp_path, plugin, monkeypatch)
    marker = _working_target(target)
    calls: list[list[str]] = []
    original_rename = Path.rename

    def failing_rename(self: Path, destination: object) -> None:
        if self == target:
            raise OSError("backup rename refused")
        original_rename(self, destination)

    monkeypatch.setattr(cli.subprocess, "run", lambda c, **kw: _successful_bun(c, calls))
    monkeypatch.setattr(cli.Path, "rename", failing_rename)

    resolved, note = cli._install_bundled_plugin()

    assert resolved is None
    assert note and "could not activate the staged plugin" in note
    assert "backup rename refused" in note
    assert marker.read_text(encoding="utf-8") == "keep me"
    assert not list(target.parent.glob(".plugin-backup-*"))
    assert not list(target.parent.glob(".plugin-staging-*"))
    assert calls and "--frozen-lockfile" in calls[0]


def test_staging_activation_failure_restores_original_installation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin = _bundled_plugin(tmp_path, LOCKFILE.read_bytes())
    target = _isolate(tmp_path, plugin, monkeypatch)
    marker = _working_target(target)
    calls: list[list[str]] = []
    original_rename = Path.rename
    activation_attempts = 0

    def failing_rename(self: Path, destination: object) -> None:
        nonlocal activation_attempts
        if activation_attempts == 0 and Path(destination) == target:
            activation_attempts += 1
            raise OSError("activation rename refused")
        original_rename(self, destination)

    monkeypatch.setattr(cli.subprocess, "run", lambda c, **kw: _successful_bun(c, calls))
    monkeypatch.setattr(cli.Path, "rename", failing_rename)

    resolved, note = cli._install_bundled_plugin()

    assert resolved is None
    assert note and "activation rename refused" in note
    assert "recovery required" not in note
    assert activation_attempts == 1, "backup must be restored after activation fails"
    assert marker.read_text(encoding="utf-8") == "keep me"
    assert not list(target.parent.glob(".plugin-backup-*"))
    assert not list(target.parent.glob(".plugin-staging-*"))


def test_restoration_failure_preserves_backup_and_reports_its_location(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin = _bundled_plugin(tmp_path, LOCKFILE.read_bytes())
    target = _isolate(tmp_path, plugin, monkeypatch)
    _working_target(target)
    calls: list[list[str]] = []
    original_rename = Path.rename
    target_rename_attempts = 0

    def failing_rename(self: Path, destination: object) -> None:
        nonlocal target_rename_attempts
        if Path(destination) == target:
            target_rename_attempts += 1
            if target_rename_attempts in (1, 2):
                raise OSError(f"rename refusal {target_rename_attempts}")
        original_rename(self, destination)

    monkeypatch.setattr(cli.subprocess, "run", lambda c, **kw: _successful_bun(c, calls))
    monkeypatch.setattr(cli.Path, "rename", failing_rename)

    resolved, note = cli._install_bundled_plugin()

    backups = list(target.parent.glob(".plugin-backup-*"))
    assert resolved is None
    assert note and "recovery required at" in note
    assert len(backups) == 1, "a failed restoration must leave the backup intact"
    assert str(backups[0]) in note
    assert (backups[0] / "working-plugin-marker").read_text(encoding="utf-8") == "keep me"
    assert not target.exists()
    assert target_rename_attempts == 2
    assert not list(target.parent.glob(".plugin-staging-*"))


def test_successful_activation_removes_obsolete_backup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin = _bundled_plugin(tmp_path, LOCKFILE.read_bytes())
    target = _isolate(tmp_path, plugin, monkeypatch)
    _working_target(target)
    stale = target / "stale.tsx"
    stale.write_text("old", encoding="utf-8")
    calls: list[list[str]] = []

    monkeypatch.setattr(cli.subprocess, "run", lambda c, **kw: _successful_bun(c, calls))

    resolved, note = cli._install_bundled_plugin()

    assert note is None
    assert resolved == target
    assert not stale.exists()
    assert (target / "bun.lock").exists()
    assert not list(target.parent.glob(".plugin-staging-*"))
    assert not list(target.parent.glob(".plugin-backup-*"))


def test_missing_lockfile_fails_before_bun_and_preserves_existing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin = _bundled_plugin(tmp_path, LOCKFILE.read_bytes())
    (plugin / "bun.lock").unlink()
    target = _isolate(tmp_path, plugin, monkeypatch)
    marker = _working_target(target)
    calls: list[list[str]] = []

    def forbidden_run(command: list[str], **kwargs: object) -> _Done:
        calls.append(list(command))
        return _Done()

    monkeypatch.setattr(cli.subprocess, "run", forbidden_run)

    resolved, note = cli._install_bundled_plugin()

    assert resolved is None
    assert note and "bundled plugin is incomplete" in note
    assert "bun.lock" in note
    assert not calls, "Bun must never run against an incomplete bundle"
    assert marker.read_text(encoding="utf-8") == "keep me"
    assert not list(target.parent.glob(".plugin-staging-*"))


def test_non_regular_lockfile_fails_before_bun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin = _bundled_plugin(tmp_path, LOCKFILE.read_bytes())
    (plugin / "bun.lock").unlink()
    (plugin / "bun.lock").mkdir()
    _isolate(tmp_path, plugin, monkeypatch)
    calls: list[list[str]] = []

    def forbidden_run(command: list[str], **kwargs: object) -> _Done:
        calls.append(list(command))
        return _Done()

    monkeypatch.setattr(cli.subprocess, "run", forbidden_run)

    resolved, note = cli._install_bundled_plugin()

    assert resolved is None
    assert note and "bun.lock must be a regular file" in note
    assert not calls


def test_src_must_be_a_directory_before_bun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin = _bundled_plugin(tmp_path, LOCKFILE.read_bytes())
    shutil.rmtree(plugin / "src")
    (plugin / "src").write_text("not a directory\n", encoding="utf-8")
    _isolate(tmp_path, plugin, monkeypatch)
    calls: list[list[str]] = []

    def forbidden_run(command: list[str], **kwargs: object) -> _Done:
        calls.append(list(command))
        return _Done()

    monkeypatch.setattr(cli.subprocess, "run", forbidden_run)

    resolved, note = cli._install_bundled_plugin()

    assert resolved is None
    assert note and "src must be a directory" in note
    assert not calls


def test_dry_run_never_stages_or_installs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin = _bundled_plugin(tmp_path, LOCKFILE.read_bytes())
    target = _isolate(tmp_path, plugin, monkeypatch)
    called: list[list[str]] = []

    def forbidden_run(command: list[str], **kwargs: object) -> _Done:
        called.append(list(command))
        return _Done()

    monkeypatch.setattr(cli.subprocess, "run", forbidden_run)

    resolved, note = cli._plan_plugin(None)

    assert resolved == target
    assert note and "Dry run" in note
    assert not called
    assert not target.exists()
