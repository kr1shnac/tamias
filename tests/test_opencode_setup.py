"""Tests for ``tamias opencode setup``.

The claim these tests defend: one command can point OpenCode at tamias without
destroying the config the user already has, and it says so when it cannot keep
something (JSONC comments) or cannot find the plugin.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from tamias import cli
from tamias.cli import main

PRICES = """
date = "2026-01-05"

["free-model"]
input = 0.0
output = 0.0
"""


def setup_args(config: Path, prices: Path, *extra: str) -> list[str]:
    return [
        "opencode",
        "setup",
        "--config",
        str(config),
        "--prices",
        str(prices),
        "--port",
        "8123",
        *extra,
    ]


def write_prices(tmp_path: Path) -> Path:
    path = tmp_path / "prices.toml"
    path.write_text(PRICES, encoding="utf-8")
    return path


def test_setup_creates_a_config_with_the_provider_block(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "opencode.json"

    assert main(setup_args(config, write_prices(tmp_path))) == 0

    document = json.loads(config.read_text())
    tamias = document["provider"]["tamias"]
    assert tamias["name"] == "tamias"
    assert tamias["options"]["baseURL"] == "http://127.0.0.1:8123/v1"
    assert tamias["options"]["apiKey"], "OpenCode hides a provider with no credential"
    assert "free-model" in tamias["models"]


def test_setup_keeps_every_other_key_in_the_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "opencode.json"
    config.write_text(
        json.dumps(
            {
                "$schema": "https://opencode.ai/config.json",
                "mcp": {"other": {"type": "remote", "url": "https://example.test"}},
                "provider": {"someone-else": {"npm": "x", "name": "other"}},
            }
        ),
        encoding="utf-8",
    )

    assert main(setup_args(config, write_prices(tmp_path))) == 0

    document = json.loads(config.read_text())
    assert document["$schema"] == "https://opencode.ai/config.json"
    assert "other" in document["mcp"]
    assert "someone-else" in document["provider"]
    assert "tamias" in document["provider"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_setup_strips_jsonc_comments_but_keeps_a_backup(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "opencode.jsonc"
    # A config that already holds a credential is usually readable by the
    # owner only, but nothing enforces that; the backup must not widen it.
    config.write_text(
        "{\n  // a comment that JSON does not allow\n  \"$schema\": \"https://opencode.ai/config.json\",\n}\n",
        encoding="utf-8",
    )
    config.chmod(0o644)

    assert main(setup_args(config, write_prices(tmp_path))) == 0

    assert json.loads(config.read_text())["$schema"] == "https://opencode.ai/config.json"
    backups = list(tmp_path.glob("opencode.jsonc.bak-*"))
    assert len(backups) == 1
    assert "// a comment" in backups[0].read_text()
    assert backups[0].stat().st_mode & 0o777 == 0o600, "a backup may hold a secret"
    error = capsys.readouterr().err
    assert "not preserved" in error
    assert "may contain provider credentials" in error


def test_a_dry_run_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "opencode.json"

    assert main(setup_args(config, write_prices(tmp_path), "--dry-run")) == 0

    assert not config.exists()
    assert "would write" in capsys.readouterr().out


def test_plugin_directory_prefers_the_copy_inside_the_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A wheel has no source checkout beside it; the bundled copy must win.

    `pip install tamias` puts the pop-up at ``tamias/plugin`` inside
    site-packages.  If lookup only walked parent directories it would find the
    interpreter's own tree, not the plugin, and setup would quietly skip it.
    """
    module = tmp_path / "site-packages" / "tamias"
    (module / "plugin" / "src").mkdir(parents=True)
    (module / "plugin" / "tui.tsx").write_text("export default {}\n", encoding="utf-8")
    monkeypatch.delenv("TAMIAS_PLUGIN_DIR", raising=False)
    monkeypatch.setattr(cli, "__file__", str(module / "cli.py"))

    assert cli._plugin_directory(None) == module / "plugin"


def test_an_explicit_plugin_path_beats_the_bundled_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = tmp_path / "site-packages" / "tamias"
    (module / "plugin").mkdir(parents=True)
    (module / "plugin" / "tui.tsx").write_text("export default {}\n", encoding="utf-8")
    monkeypatch.setattr(cli, "__file__", str(module / "cli.py"))
    chosen = tmp_path / "elsewhere"
    chosen.mkdir()

    assert cli._plugin_directory(str(chosen)) == chosen


def test_plugin_directory_is_none_when_no_copy_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = tmp_path / "site-packages" / "tamias"
    module.mkdir(parents=True)
    monkeypatch.delenv("TAMIAS_PLUGIN_DIR", raising=False)
    monkeypatch.setattr(cli, "__file__", str(module / "cli.py"))

    assert cli._plugin_directory(None) is None


def _bundled_plugin(tmp_path: Path) -> Path:
    module = tmp_path / "site-packages" / "tamias"
    plugin = module / "plugin"
    (plugin / "src").mkdir(parents=True)
    (plugin / "tui.tsx").write_text("export default {}\n", encoding="utf-8")
    (plugin / "package.json").write_text('{"name":"tamias-opencode-plugin"}')
    (plugin / "tsconfig.json").write_text("{}")
    (plugin / "bun.lock").write_text('{"lockfileVersion": 2}\n')
    (plugin / "src" / "index.ts").write_text("export const x = 1\n")
    return plugin


def test_a_bundled_copy_without_peers_is_installed_with_bun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`pip install tamias` ships TSX only; the host resolves peers beside it.

    OpenCode 2.2.5 refuses a plugin directory with no `node_modules` next to it
    ("Cannot find package 'solid-js'"), so registering the wheel copy as-is
    leaves a permanent `1 plugin failed` toast.  Setup must install the peers
    into a directory tamias owns and register that instead.
    """
    plugin = _bundled_plugin(tmp_path)
    monkeypatch.setattr(cli, "__file__", str(plugin.parent / "cli.py"))
    monkeypatch.delenv("TAMIAS_PLUGIN_DIR", raising=False)
    monkeypatch.setenv(cli.PLUGIN_ENV_HOME, str(tmp_path / "data"))
    install = tmp_path / "data" / "plugin"
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/bun")
    calls: list[list[str]] = []

    class Done:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(command, **kwargs):  # noqa: ANN001 - subprocess shape
        calls.append(list(command))
        staged = Path(command[command.index("--cwd") + 1])
        (staged / "node_modules" / cli.PLUGIN_RUNTIME_PEER).mkdir(
            parents=True, exist_ok=True
        )
        return Done()

    monkeypatch.setattr(cli.subprocess, "run", fake_run)

    resolved, note = cli._prepare_plugin(None)

    assert note is None
    assert resolved == install
    assert (resolved / "tui.tsx").is_file(), "the plugin source must be copied"
    assert (resolved / "package.json").is_file()
    assert (resolved / "bun.lock").is_file(), "the frozen lockfile must ship with the install"
    assert calls and calls[0][:2] == ["bun", "install"]
    assert "--frozen-lockfile" in calls[0]


def test_a_bundled_copy_without_bun_says_so_and_registers_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin = _bundled_plugin(tmp_path)
    monkeypatch.setattr(cli, "__file__", str(plugin.parent / "cli.py"))
    monkeypatch.delenv("TAMIAS_PLUGIN_DIR", raising=False)
    monkeypatch.setenv(cli.PLUGIN_ENV_HOME, str(tmp_path / "data"))
    install = tmp_path / "data" / "plugin"
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)

    resolved, note = cli._prepare_plugin(None)

    assert resolved is None
    assert "Bun" in note
    assert not install.exists(), "no half-installed plugin"


def test_a_bundled_copy_missing_the_lockfile_does_not_touch_an_existing_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A partial wheel must never delete a working plugin on the machine."""
    plugin = _bundled_plugin(tmp_path)
    (plugin / "bun.lock").unlink()
    monkeypatch.setattr(cli, "__file__", str(plugin.parent / "cli.py"))
    monkeypatch.delenv("TAMIAS_PLUGIN_DIR", raising=False)
    monkeypatch.setenv(cli.PLUGIN_ENV_HOME, str(tmp_path / "data"))
    existing = tmp_path / "data" / "plugin"
    existing.mkdir(parents=True)
    (existing / "SENTINEL").write_bytes(b"working install\n")
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/bun")

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("Bun must not run when the bundle is incomplete")

    monkeypatch.setattr(cli.subprocess, "run", refuse)

    resolved, note = cli._prepare_plugin(None)

    assert resolved is None
    assert "bun.lock" in note
    assert (existing / "SENTINEL").read_bytes() == b"working install\n"
    assert list(existing.iterdir()) == [existing / "SENTINEL"]


def test_a_failed_bun_install_keeps_the_previous_plugin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Staging is transactional: a failed install cannot replace a working one."""
    plugin = _bundled_plugin(tmp_path)
    monkeypatch.setattr(cli, "__file__", str(plugin.parent / "cli.py"))
    monkeypatch.delenv("TAMIAS_PLUGIN_DIR", raising=False)
    monkeypatch.setenv(cli.PLUGIN_ENV_HOME, str(tmp_path / "data"))
    existing = tmp_path / "data" / "plugin"
    existing.mkdir(parents=True)
    (existing / "SENTINEL").write_bytes(b"keep me\n")
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/bun")

    class Failed:
        returncode = 1
        stdout = ""
        stderr = "boom"

    monkeypatch.setattr(cli.subprocess, "run", lambda *args, **kwargs: Failed())

    resolved, note = cli._prepare_plugin(None)

    assert resolved is None
    assert "bun install failed: boom" in note
    assert (existing / "SENTINEL").read_bytes() == b"keep me\n"


def test_a_directory_that_already_has_peers_is_used_as_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin = _bundled_plugin(tmp_path)
    (plugin / "node_modules" / cli.PLUGIN_RUNTIME_PEER).mkdir(parents=True)
    monkeypatch.setattr(cli, "__file__", str(plugin.parent / "cli.py"))
    monkeypatch.delenv("TAMIAS_PLUGIN_DIR", raising=False)

    resolved, note = cli._prepare_plugin(None)

    assert resolved == plugin
    assert note is None


def test_an_explicit_plugin_without_peers_is_still_registered_but_said(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chosen = tmp_path / "tamias-opencode-plugin"
    chosen.mkdir()
    (chosen / "tui.tsx").write_text("export default {}\n", encoding="utf-8")
    monkeypatch.delenv("TAMIAS_PLUGIN_DIR", raising=False)

    resolved, note = cli._prepare_plugin(str(chosen))

    assert resolved == chosen, "the operator named it; honour it"
    assert "bun install" in note


def test_setup_registers_the_plugin_in_the_tui_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plugin = tmp_path / "tamias-opencode-plugin"
    plugin.mkdir()
    (plugin / "tui.tsx").write_text("export default {}\n", encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))

    config = tmp_path / "opencode.json"
    assert (
        main(setup_args(config, write_prices(tmp_path), "--plugin", str(plugin))) == 0
    )

    cli_path = tmp_path / "config" / "opencode" / "cli.json"
    assert json.loads(cli_path.read_text())["plugins"] == [str(plugin)]


def test_setup_does_not_add_the_same_plugin_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plugin = tmp_path / "tamias-opencode-plugin"
    plugin.mkdir()
    (plugin / "tui.tsx").write_text("export default {}\n", encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    cli_path = tmp_path / "config" / "opencode" / "cli.json"
    cli_path.parent.mkdir(parents=True)
    cli_path.write_text(json.dumps({"plugins": [str(plugin)]}), encoding="utf-8")
    config = tmp_path / "opencode.json"

    assert main(setup_args(config, write_prices(tmp_path), "--plugin", str(plugin))) == 0

    assert json.loads(cli_path.read_text())["plugins"] == [str(plugin)]


def test_install_keeps_tamias_for_the_plugin_and_names_the_report_separately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin = tmp_path / "tamias-opencode-plugin"
    plugin.mkdir()
    (plugin / "tui.tsx").write_text("export default {}\n", encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))

    assert (
        main(
            [
                "opencode",
                "install",
                "--db",
                str(tmp_path / "requests.db"),
                "--prices",
                str(write_prices(tmp_path)),
                "--plugin",
                str(plugin),
            ]
        )
        == 0
    )

    commands = tmp_path / "config" / "opencode" / "commands"
    assert (commands / "tamias-report.md").is_file()
    assert not (commands / "tamias.md").exists()


def test_install_without_the_plugin_keeps_the_tamias_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(cli, "_plugin_directory", lambda explicit: None)

    assert (
        main(
            [
                "opencode",
                "install",
                "--db",
                str(tmp_path / "requests.db"),
                "--prices",
                str(write_prices(tmp_path)),
            ]
        )
        == 0
    )

    commands = tmp_path / "config" / "opencode" / "commands"
    assert (commands / "tamias.md").is_file()
    assert not (commands / "tamias-report.md").exists()


def test_setup_warns_when_a_legacy_command_shadows_the_plugin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plugin = tmp_path / "tamias-opencode-plugin"
    plugin.mkdir()
    (plugin / "tui.tsx").write_text("export default {}\n", encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    legacy = tmp_path / "config" / "opencode" / "commands" / "tamias.md"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("old command\n", encoding="utf-8")

    assert (
        main(
            setup_args(
                tmp_path / "opencode.json",
                write_prices(tmp_path),
                "--plugin",
                str(plugin),
            )
        )
        == 0
    )

    assert "also registers /tamias" in capsys.readouterr().err


def test_setup_refuses_when_there_is_no_model_to_offer(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    prices = tmp_path / "prices.toml"
    prices.write_text('date = "2026-01-05"\n\n["paid"]\ninput = 1.0\noutput = 2.0\n')

    assert main(setup_args(tmp_path / "opencode.json", prices)) == 2
    assert not (tmp_path / "opencode.json").exists()


def test_the_serve_command_names_the_provider_catalogue(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """One endpoint in front of every provider is the v1 shape.

    The single-upstream `--provider opencode` preset points at Zen alone, which
    is not what a multi-provider setup is meant to serve.
    """
    providers = tmp_path / "providers.toml"
    providers.write_text('[[providers]]\nname = "nvidia"\n', encoding="utf-8")

    assert (
        main(
            setup_args(
                tmp_path / "opencode.json",
                write_prices(tmp_path),
                "--providers",
                str(providers),
            )
        )
        == 0
    )

    out = capsys.readouterr().out
    assert f"--providers {providers}" in out
    assert "--provider opencode" not in out


def test_without_a_catalogue_the_serve_command_falls_back_to_the_preset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    # Path.home() reads USERPROFILE on Windows and HOME on POSIX.
    monkeypatch.setenv("USERPROFILE", str(home))

    assert main(setup_args(tmp_path / "opencode.json", write_prices(tmp_path))) == 0

    assert "--provider opencode" in capsys.readouterr().out


def _isolated_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path, Path]:
    """Give a test its own HOME, XDG config and TAMIAS data dirs."""
    home = tmp_path / "home"
    xdg = tmp_path / "xdg"
    data = tmp_path / "tamias-home"
    for path in (home, xdg, data):
        path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    monkeypatch.setenv(cli.PLUGIN_ENV_HOME, str(data))
    monkeypatch.delenv("TAMIAS_PLUGIN_DIR", raising=False)
    return home, xdg, data


def _fake_bun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path]:
    """A fake Bun on PATH; its structured calls and installed peer are observable.

    A shell script named ``bun`` is not discoverable via PATHEXT on Windows, so
    that platform gets a ``bun.cmd`` wrapper around the same Python fixture.
    """
    bindir = tmp_path / "fake-bin"
    bindir.mkdir(exist_ok=True)
    marker = tmp_path / "bun-invocations"
    script = bindir / "fake_bun.py"
    script.write_text(
        "import json\n"
        "import os\n"
        "import sys\n"
        "from pathlib import Path\n"
        "\n"
        "arguments = sys.argv[1:]\n"
        "with open(os.environ['BUN_MARKER'], 'a', encoding='utf-8') as handle:\n"
        "    handle.write(json.dumps(arguments) + '\\n')\n"
        "cwd = None\n"
        "for index, argument in enumerate(arguments):\n"
        "    if argument == '--cwd' and index + 1 < len(arguments):\n"
        "        cwd = arguments[index + 1]\n"
        "if cwd is None:\n"
        "    raise SystemExit('fake bun requires --cwd')\n"
        f"(Path(cwd) / 'node_modules' / {cli.PLUGIN_RUNTIME_PEER!r}).mkdir(\n"
        "    parents=True, exist_ok=True\n"
        ")\n",
        encoding="utf-8",
    )
    if os.name == "nt":
        executable = bindir / "bun.cmd"
        executable.write_text(
            f'@echo off\n"{sys.executable}" "{script}" %*\n',
            encoding="utf-8",
        )
    else:
        executable = bindir / "bun"
        executable.write_text(
            f"#!/usr/bin/env python3\n{script.read_text(encoding='utf-8')}",
            encoding="utf-8",
        )
        executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("BUN_MARKER", str(marker))
    return executable, marker


def _snapshot(path: Path) -> dict[str, bytes | None]:
    """Byte-for-byte tree snapshot, including empty directories."""
    if not path.exists():
        return {}
    if path.is_file():
        return {".": path.read_bytes()}
    result: dict[str, bytes | None] = {}
    for child in sorted(path.rglob("*")):
        result[str(child.relative_to(path))] = (
            child.read_bytes() if child.is_file() else None
        )
    return result


def _dry_run_json(out: str, heading: str) -> dict[str, object]:
    """Read the JSON printed after one ``would write`` dry-run heading."""
    marker = f"would write {heading}:\n"
    payload = out.split(marker, 1)[1].lstrip()
    document, _ = json.JSONDecoder().raw_decode(payload)
    return document


def test_dry_run_never_calls_the_plugin_installer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plugin = _bundled_plugin(tmp_path / "wheel")
    monkeypatch.setattr(cli, "__file__", str(plugin.parent / "cli.py"))
    _isolated_paths(tmp_path, monkeypatch)

    def refuse() -> tuple[Path | None, str | None]:
        raise AssertionError("dry-run must never stage or install a bundled plugin")

    monkeypatch.setattr(cli, "_install_bundled_plugin", refuse)

    assert main(setup_args(tmp_path / "config.json", write_prices(tmp_path), "--dry-run")) == 0
    assert str(cli._plugin_install_dir()) in capsys.readouterr().err
    assert not cli._plugin_install_dir().exists()


def test_dry_run_never_runs_bun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plugin = _bundled_plugin(tmp_path / "wheel")
    monkeypatch.setattr(cli, "__file__", str(plugin.parent / "cli.py"))
    _isolated_paths(tmp_path, monkeypatch)
    _, marker = _fake_bun(tmp_path, monkeypatch)

    assert main(setup_args(tmp_path / "config.json", write_prices(tmp_path), "--dry-run")) == 0

    assert not marker.exists(), "a dry-run must not execute Bun"
    assert not (cli._plugin_install_dir() / "node_modules").exists()
    assert "Bun was not run" in capsys.readouterr().err


def test_dry_run_leaves_a_staged_plugin_byte_for_byte_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin = _bundled_plugin(tmp_path / "wheel")
    monkeypatch.setattr(cli, "__file__", str(plugin.parent / "cli.py"))
    _, _, data = _isolated_paths(tmp_path, monkeypatch)
    staged = data / "plugin"
    (staged / "nested").mkdir(parents=True)
    (staged / "SENTINEL").write_bytes(b"do not touch\x00\n")
    (staged / "nested" / "keep").write_bytes(b"keep me\n")
    before = _snapshot(staged)

    assert main(setup_args(tmp_path / "config.json", write_prices(tmp_path), "--dry-run")) == 0

    assert _snapshot(staged) == before


def test_dry_run_does_not_create_a_missing_plugin_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin = _bundled_plugin(tmp_path / "wheel")
    monkeypatch.setattr(cli, "__file__", str(plugin.parent / "cli.py"))
    _, _, data = _isolated_paths(tmp_path, monkeypatch)
    missing = data / "plugin"

    assert main(setup_args(tmp_path / "config.json", write_prices(tmp_path), "--dry-run")) == 0

    assert not missing.exists()


def test_dry_run_changes_no_configuration_files_or_backups(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin = _bundled_plugin(tmp_path / "wheel")
    (plugin / "node_modules" / cli.PLUGIN_RUNTIME_PEER).mkdir(parents=True)
    monkeypatch.setattr(cli, "__file__", str(plugin.parent / "cli.py"))
    _, xdg, _ = _isolated_paths(tmp_path, monkeypatch)
    config = tmp_path / "opencode.json"
    config.write_bytes(b'{"kept": true, "provider": {}}\n')
    cli_path = xdg / "opencode" / "cli.json"
    cli_path.parent.mkdir(parents=True)
    cli_path.write_bytes(b'{"plugins": ["existing"]}\n')
    before_config = config.read_bytes()
    before_cli = cli_path.read_bytes()

    assert main(setup_args(config, write_prices(tmp_path), "--dry-run")) == 0

    assert config.read_bytes() == before_config
    assert cli_path.read_bytes() == before_cli
    assert list(tmp_path.rglob("*.bak-*")) == []


def test_dry_run_does_not_create_missing_configuration_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin = _bundled_plugin(tmp_path / "wheel")
    (plugin / "node_modules" / cli.PLUGIN_RUNTIME_PEER).mkdir(parents=True)
    monkeypatch.setattr(cli, "__file__", str(plugin.parent / "cli.py"))
    _, xdg, _ = _isolated_paths(tmp_path, monkeypatch)
    config_dir = tmp_path / "missing-config"
    config = config_dir / "opencode.json"

    assert main(setup_args(config, write_prices(tmp_path), "--dry-run")) == 0

    assert not config_dir.exists()
    assert not (xdg / "opencode").exists()


def test_dry_run_does_not_modify_plugin_source_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin = _bundled_plugin(tmp_path / "wheel")
    monkeypatch.setattr(cli, "__file__", str(plugin.parent / "cli.py"))
    _isolated_paths(tmp_path, monkeypatch)
    before = _snapshot(plugin)

    assert main(setup_args(tmp_path / "config.json", write_prices(tmp_path), "--dry-run")) == 0

    assert _snapshot(plugin) == before


def test_dry_run_reports_the_intended_bundled_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plugin = _bundled_plugin(tmp_path / "wheel")
    monkeypatch.setattr(cli, "__file__", str(plugin.parent / "cli.py"))
    _, _, data = _isolated_paths(tmp_path, monkeypatch)
    _, marker = _fake_bun(tmp_path, monkeypatch)

    assert main(setup_args(tmp_path / "config.json", write_prices(tmp_path), "--dry-run")) == 0

    err = capsys.readouterr().err
    assert str(data / "plugin") in err
    assert "install its runtime dependencies with Bun" in err
    assert "loading" not in err or "not verified" in err
    assert not marker.exists()


def test_dry_run_reports_missing_bun_without_installing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plugin = _bundled_plugin(tmp_path / "wheel")
    monkeypatch.setattr(cli, "__file__", str(plugin.parent / "cli.py"))
    _, _, data = _isolated_paths(tmp_path, monkeypatch)
    monkeypatch.setattr(cli.shutil, "which", lambda name: None)

    assert main(setup_args(tmp_path / "config.json", write_prices(tmp_path), "--dry-run")) == 0

    err = capsys.readouterr().err
    assert "Install Bun" in err
    assert str(data / "plugin") in err
    assert "Bun was not run" in err
    assert not (data / "plugin").exists()


def test_dry_run_uses_a_bundled_copy_that_already_has_peers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plugin = _bundled_plugin(tmp_path / "wheel")
    (plugin / "node_modules" / cli.PLUGIN_RUNTIME_PEER).mkdir(parents=True)
    monkeypatch.setattr(cli, "__file__", str(plugin.parent / "cli.py"))
    _, xdg, _ = _isolated_paths(tmp_path, monkeypatch)

    resolved, note = cli._plan_plugin(None)
    assert resolved == plugin
    assert note is None
    assert main(setup_args(tmp_path / "config.json", write_prices(tmp_path), "--dry-run")) == 0
    cli_document = _dry_run_json(
        capsys.readouterr().out, str(xdg / "opencode" / "cli.json")
    )
    assert plugin in [Path(entry) for entry in cli_document["plugins"]]


def test_dry_run_uses_a_source_checkout_without_rewriting_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = tmp_path / "site-packages" / "tamias"
    module.mkdir(parents=True)
    monkeypatch.setattr(cli, "__file__", str(module / "cli.py"))
    checkout = tmp_path / "tamias-opencode-plugin"
    checkout.mkdir()
    (checkout / "tui.tsx").write_text("export default {}\n", encoding="utf-8")
    before = _snapshot(checkout)
    monkeypatch.delenv("TAMIAS_PLUGIN_DIR", raising=False)

    resolved, note = cli._plan_plugin(None)

    assert resolved == checkout
    assert "bun install" in note
    assert "Dry run" in note
    assert _snapshot(checkout) == before


def test_dry_run_reports_a_missing_plugin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = tmp_path / "site-packages" / "tamias"
    module.mkdir(parents=True)
    monkeypatch.setattr(cli, "__file__", str(module / "cli.py"))
    monkeypatch.delenv("TAMIAS_PLUGIN_DIR", raising=False)

    assert cli._plan_plugin(None) == (None, "the TUI plugin was not found")


def test_dry_run_still_supports_an_explicit_plugin_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    chosen = tmp_path / "chosen-plugin"
    (chosen / "node_modules" / cli.PLUGIN_RUNTIME_PEER).mkdir(parents=True)
    (chosen / "tui.tsx").write_text("export default {}\n", encoding="utf-8")
    _, xdg, _ = _isolated_paths(tmp_path, monkeypatch)

    assert (
        main(
            setup_args(
                tmp_path / "config.json",
                write_prices(tmp_path),
                "--plugin",
                str(chosen),
                "--dry-run",
            )
        )
        == 0
    )
    out = capsys.readouterr().out
    cli_document = _dry_run_json(out, str(xdg / "opencode" / "cli.json"))
    assert chosen in [Path(entry) for entry in cli_document["plugins"]]


def test_a_normal_setup_still_prepares_and_registers_the_bundled_plugin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plugin = _bundled_plugin(tmp_path / "wheel")
    monkeypatch.setattr(cli, "__file__", str(plugin.parent / "cli.py"))
    _, xdg, data = _isolated_paths(tmp_path, monkeypatch)
    _, marker = _fake_bun(tmp_path, monkeypatch)
    config = tmp_path / "opencode.json"

    assert main(setup_args(config, write_prices(tmp_path))) == 0

    staged = data / "plugin"
    assert (staged / "tui.tsx").is_file()
    assert (staged / "node_modules" / cli.PLUGIN_RUNTIME_PEER).is_dir()
    assert json.loads((xdg / "opencode" / "cli.json").read_text())["plugins"] == [str(staged)]
    assert marker.exists(), "normal setup is still expected to run Bun"
    calls = [json.loads(line) for line in marker.read_text(encoding="utf-8").splitlines()]
    assert len(calls) == 1
    install, frozen, cwd_flag, staging_path = calls[0]
    assert [install, frozen, cwd_flag] == ["install", "--frozen-lockfile", "--cwd"]
    staging = Path(staging_path)
    assert staging.parent == staged.parent
    assert staging.name.startswith(f".{staged.name}-staging-")
    assert "installed the plugin's runtime dependencies" in capsys.readouterr().err


def test_the_package_and_ci_inventories_ship_and_verify_the_pinned_lockfile() -> None:
    """The wheel, sdist and CI must all agree on the frozen lockfile."""
    repo = Path(__file__).resolve().parents[1]
    package = json.loads(
        (repo / "tamias-opencode-plugin" / "package.json").read_text(encoding="utf-8")
    )
    lock = (repo / "tamias-opencode-plugin" / "bun.lock").read_text(encoding="utf-8")
    workspace = lock.split('"workspaces"', 1)[1].split('"packages"', 1)[0]
    pyproject = (repo / "pyproject.toml").read_text(encoding="utf-8")
    ci = (repo / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")

    assert package["peerDependencies"]["solid-js"] == "^1.9.18"
    assert package["devDependencies"]["solid-js"] == "^1.9.18"
    assert workspace.count('"solid-js": "^1.9.18"') == 2
    assert '"solid-js": ">=1.9.0"' not in workspace
    assert '"tamias-opencode-plugin/bun.lock" = "tamias/plugin/bun.lock"' in pyproject
    assert '"/tamias-opencode-plugin/bun.lock"' in pyproject
    assert '"tamias/plugin/bun.lock"' in ci
    assert '"tamias-opencode-plugin/bun.lock"' in ci
