"""Secret delivery for the shared token (council run 20261020-1500 item [15]).

``--auth-token VALUE`` is the convenient form and the leaky one: argv shows up
in ``ps``, the shell history and CI logs.  ``$TAMIAS_AUTH_TOKEN`` already
avoided argv; ``$TAMIAS_AUTH_TOKEN_FILE`` adds a ``chmod 600`` file for
deployments that would rather not put the secret in the environment either.
These tests pin the precedence and the fail-closed contract for a configured
token file: an unusable file is a configuration error, never permission to
start the proxy anonymously.
"""

from __future__ import annotations

import sys
import types
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from tamias import cli  # noqa: E402

TOKEN = "synthetic-token-value"


def _args(token: str | None = None):
    return cli.build_parser().parse_args(
        ["serve", "--upstream", "http://x", "--prices", "p.toml", "--db", "d.db"]
        + (["--auth-token", token] if token else [])
    )


def _set_token_file(monkeypatch, path: Path | None) -> None:
    """Isolate both token env vars so no host configuration leaks in."""
    monkeypatch.delenv(cli.AUTH_TOKEN_ENV, raising=False)
    if path is None:
        monkeypatch.delenv(cli.AUTH_TOKEN_FILE_ENV, raising=False)
    else:
        monkeypatch.setenv(cli.AUTH_TOKEN_FILE_ENV, str(path))


def _isolated_home(monkeypatch, tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))


def _serve_argv(tmp_path: Path, *extra: str) -> list[str]:
    prices = tmp_path / "prices.toml"
    prices.write_text(
        'date = "2026-01-05"\nsimulated = true\n\n["free-model"]\ninput = 0.0\noutput = 0.0\n',
        encoding="utf-8",
    )
    return [
        "serve",
        "--upstream",
        "http://127.0.0.1:9",
        "--prices",
        str(prices),
        "--db",
        str(tmp_path / "requests.db"),
        *extra,
    ]


class _FakeUvicorn(types.ModuleType):
    def __init__(self) -> None:
        super().__init__("uvicorn")
        self.calls: list[dict[str, object]] = []

    def run(self, app, host, port, log_level, **kwargs):  # noqa: ANN001, ARG002
        self.calls.append({"host": host, "port": port, "log_level": log_level})


@contextmanager
def _guarded_startup():
    """Record app/ledger/server work without doing any of it or binding a port."""
    uvicorn = _FakeUvicorn()
    app_calls: list[object] = []
    ledger_calls: list[object] = []

    def fake_build(*args, **kwargs):  # noqa: ANN002, ANN003, ARG001
        app_calls.append(kwargs.get("auth_token"))
        return types.SimpleNamespace(state=types.SimpleNamespace(store=None))

    def fake_ledger(path):  # noqa: ANN001
        ledger_calls.append(path)
        return object()

    probe = types.SimpleNamespace(
        uvicorn=uvicorn, app_calls=app_calls, ledger_calls=ledger_calls
    )
    with ExitStack() as stack:
        stack.enter_context(patch.dict(sys.modules, {"uvicorn": uvicorn}))
        stack.enter_context(patch.object(cli, "build_serve_app", fake_build))
        stack.enter_context(patch.object(cli, "ledger_for", fake_ledger))
        yield probe


def test_flag_wins(monkeypatch) -> None:
    monkeypatch.setenv("TAMIAS_AUTH_TOKEN", "from-env")
    monkeypatch.setenv("TAMIAS_AUTH_TOKEN_FILE", "/nonexistent")
    assert cli.resolve_auth_token(_args("from-flag")) == "from-flag"


def test_env_wins_over_file(monkeypatch, tmp_path) -> None:
    token_file = tmp_path / "tok"
    token_file.write_text("from-file\n", encoding="utf-8")
    monkeypatch.setenv("TAMIAS_AUTH_TOKEN", "from-env")
    monkeypatch.setenv("TAMIAS_AUTH_TOKEN_FILE", str(token_file))
    assert cli.resolve_auth_token(_args()) == "from-env"


def test_file_form_is_read_and_trimmed(monkeypatch, tmp_path) -> None:
    token_file = tmp_path / "tok"
    token_file.write_text("  from-file  \n", encoding="utf-8")
    _set_token_file(monkeypatch, token_file)
    assert cli.resolve_auth_token(_args()) == "from-file"


def test_an_empty_configured_file_is_a_configuration_error(monkeypatch, tmp_path) -> None:
    """An empty file was once returned as ``None``, which silently turned an
    explicitly configured authentication source into an anonymous server.  The
    selected source is now a configuration error instead of a missing token.
    """
    token_file = tmp_path / "tok"
    token_file.write_text("\n", encoding="utf-8")
    _set_token_file(monkeypatch, token_file)
    with pytest.raises(cli.AuthConfigError, match="empty or whitespace-only"):
        cli.resolve_auth_token(_args())


def test_a_whitespace_only_configured_file_is_rejected(monkeypatch, tmp_path) -> None:
    token_file = tmp_path / "tok"
    token_file.write_text(" \t\n ", encoding="utf-8")
    _set_token_file(monkeypatch, token_file)
    with pytest.raises(cli.AuthConfigError, match="empty or whitespace-only"):
        cli.resolve_auth_token(_args())


def test_a_missing_configured_file_is_a_configuration_error(
    monkeypatch, tmp_path, capsys
) -> None:
    """A missing file used to warn and resolve to ``None``; that fail-open
    behaviour let a typo in ``TAMIAS_AUTH_TOKEN_FILE`` start an anonymous
    server.  It now fails closed with the same clear configuration error.
    """
    missing = tmp_path / "absent"
    _set_token_file(monkeypatch, missing)
    with pytest.raises(cli.AuthConfigError) as caught:
        cli.resolve_auth_token(_args())
    assert cli.AUTH_TOKEN_FILE_ENV in str(caught.value)
    assert str(missing) in str(caught.value)
    assert capsys.readouterr().err == "", "the caller prints the error once"


def test_an_unreadable_configured_file_is_rejected(monkeypatch, tmp_path) -> None:
    token_file = tmp_path / "tok"
    token_file.write_text(TOKEN, encoding="utf-8")
    _set_token_file(monkeypatch, token_file)
    original = Path.read_text

    def unreadable(path, *args, **kwargs):  # noqa: ANN002, ANN003
        if Path(path) == token_file:
            raise PermissionError("simulated unreadable token file")
        return original(path, *args, **kwargs)

    with (
        patch.object(Path, "read_text", unreadable),
        pytest.raises(cli.AuthConfigError, match="could not read"),
    ):
        cli.resolve_auth_token(_args())


def test_a_directory_as_the_configured_file_is_rejected(monkeypatch, tmp_path) -> None:
    directory = tmp_path / "token-dir"
    directory.mkdir()
    _set_token_file(monkeypatch, directory)
    with pytest.raises(cli.AuthConfigError, match="is a directory"):
        cli.resolve_auth_token(_args())


def test_invalid_utf8_in_the_configured_file_is_rejected(monkeypatch, tmp_path) -> None:
    token_file = tmp_path / "tok"
    token_file.write_bytes(b"\xff\xfe")
    _set_token_file(monkeypatch, token_file)
    with pytest.raises(cli.AuthConfigError, match="not valid UTF-8"):
        cli.resolve_auth_token(_args())


def test_no_source_at_all_is_none(monkeypatch) -> None:
    _set_token_file(monkeypatch, None)
    assert cli.resolve_auth_token(_args()) is None


def test_a_valid_flag_does_not_touch_a_bad_configured_file(monkeypatch) -> None:
    args = _args("from-flag")
    monkeypatch.setenv(cli.AUTH_TOKEN_FILE_ENV, "/nonexistent")

    def forbidden_path(*args, **kwargs):  # noqa: ANN002, ANN003, ARG001
        raise AssertionError("a higher-priority token must not touch the token file")

    with patch.object(cli, "Path", forbidden_path):
        assert cli.resolve_auth_token(args) == "from-flag"


def test_a_valid_env_token_does_not_touch_a_bad_configured_file(monkeypatch) -> None:
    args = _args()
    monkeypatch.setenv(cli.AUTH_TOKEN_ENV, "from-env")
    monkeypatch.setenv(cli.AUTH_TOKEN_FILE_ENV, "/nonexistent")

    def forbidden_path(*args, **kwargs):  # noqa: ANN002, ANN003, ARG001
        raise AssertionError("a higher-priority token must not touch the token file")

    with patch.object(cli, "Path", forbidden_path):
        assert cli.resolve_auth_token(args) == "from-env"


def test_an_invalid_file_prevents_app_construction_and_server_startup(
    monkeypatch, tmp_path, capsys
) -> None:
    _isolated_home(monkeypatch, tmp_path)
    _set_token_file(monkeypatch, tmp_path / "absent")
    with _guarded_startup() as probe:
        code = cli.main(_serve_argv(tmp_path))

    assert code == 2
    assert probe.app_calls == []
    assert probe.uvicorn.calls == []
    assert probe.ledger_calls == []
    assert not (tmp_path / "requests.db").exists()
    assert not (tmp_path / "limits.db").exists()
    assert "TAMIAS_AUTH_TOKEN_FILE" in capsys.readouterr().err


def test_an_invalid_file_fails_closed_on_a_non_loopback_bind(
    monkeypatch, tmp_path, capsys
) -> None:
    _isolated_home(monkeypatch, tmp_path)
    _set_token_file(monkeypatch, tmp_path / "absent")
    with _guarded_startup() as probe:
        code = cli.main(
            _serve_argv(tmp_path, "--host", "0.0.0.0", "--allow-non-loopback")
        )

    assert code == 2
    assert probe.app_calls == []
    assert probe.uvicorn.calls == []
    assert not (tmp_path / "requests.db").exists()
    assert "TAMIAS_AUTH_TOKEN_FILE" in capsys.readouterr().err


def test_configuration_errors_do_not_echo_the_token_contents(
    monkeypatch, tmp_path, capsys
) -> None:
    token_file = tmp_path / "tok"
    token_file.write_text(TOKEN, encoding="utf-8")
    _set_token_file(monkeypatch, token_file)
    original = Path.read_text

    def unreadable(path, *args, **kwargs):  # noqa: ANN002, ANN003
        if Path(path) == token_file:
            raise PermissionError("simulated unreadable token file")
        return original(path, *args, **kwargs)

    with patch.object(Path, "read_text", unreadable):
        cli.main(_serve_argv(tmp_path))

    err = capsys.readouterr().err
    assert TOKEN not in err
    assert "TAMIAS_AUTH_TOKEN_FILE" in err


def test_no_authentication_preserves_ordinary_loopback_startup(
    monkeypatch, tmp_path, capsys
) -> None:
    _isolated_home(monkeypatch, tmp_path)
    _set_token_file(monkeypatch, None)
    with _guarded_startup() as probe:
        code = cli.main(_serve_argv(tmp_path))

    assert code == 0
    assert probe.app_calls == [None]
    assert len(probe.uvicorn.calls) == 1
    assert probe.uvicorn.calls[0]["host"] == "127.0.0.1"
    assert "bearer auth is ON" not in capsys.readouterr().err


def test_non_loopback_safeguards_still_apply(
    monkeypatch, tmp_path, capsys
) -> None:
    _isolated_home(monkeypatch, tmp_path)
    _set_token_file(monkeypatch, None)
    with _guarded_startup() as probe:
        code = cli.main(_serve_argv(tmp_path, "--host", "0.0.0.0"))

    assert code == 1
    assert "refusing to bind" in capsys.readouterr().err
    assert probe.app_calls == []
    assert probe.uvicorn.calls == []


def test_passing_the_token_on_argv_warns(monkeypatch, tmp_path, capsys) -> None:
    """serve must say the token is exposed before the shell history does."""
    prices = tmp_path / "p.toml"
    prices.write_text('date = "2026-10-04"\nsimulated = true\n', encoding="utf-8")

    class _FakeUvicorn:
        @staticmethod
        def run(app, host: str, port: int, log_level: str, **kwargs: object) -> None:
            return None

    monkeypatch.setitem(sys.modules, "uvicorn", _FakeUvicorn)
    code = cli.main(
        [
            "serve",
            "--upstream",
            "http://127.0.0.1:9",
            "--prices",
            str(prices),
            "--db",
            str(tmp_path / "d.db"),
            "--auth-token",
            "shh",
        ]
    )
    assert code == 0
    err = capsys.readouterr().err
    assert "command line" in err
    assert "TAMIAS_AUTH_TOKEN_FILE" in err
