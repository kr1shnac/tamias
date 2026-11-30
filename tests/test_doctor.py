from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from tamias import cli
from tamias.cli import doctor


class _Response:
    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *_: object) -> None:
        return None


class _JsonResponse(_Response):
    def __init__(self, payload: object) -> None:
        self._body = json.dumps(payload).encode()

    def read(self) -> bytes:
        return self._body


def _refuses(*_: object, **__: object) -> _Response:
    raise OSError("connection refused")


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path: Path, monkeypatch) -> None:
    """No test may pick up the developer's real ~/.tamias files."""
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    # Path.home() honours USERPROFILE before HOME on Windows.  Isolate both so
    # no test can read the runner's real ~/.tamias files on any platform.
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("TAMIAS_PROVIDERS", raising=False)
    monkeypatch.delenv("TAMIAS_REGISTRY", raising=False)


def _prices(path: Path, sheet_date: str) -> None:
    path.write_text(f'date = "{sheet_date}"\n[example]\ninput = 1\noutput = 1\n')


def test_doctor_port_defaults_to_serve_and_can_be_overridden() -> None:
    parser = cli.build_parser()
    serve_port = parser.parse_args(
        ["serve", "--upstream", "http://upstream.test", "--prices", "prices.toml", "--db", "log.db"]
    ).port

    assert parser.parse_args(["doctor"]).port == serve_port
    assert parser.parse_args(["doctor", "--port", "8788"]).port == 8788


def test_doctor_reports_offline_checks_with_tmp_paths(tmp_path: Path, capsys, monkeypatch) -> None:
    prices = tmp_path / "prices.toml"
    _prices(prices, "2026-10-06")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    code = doctor(
        prices=prices,
        db=tmp_path / "requests.db",
        port=0,
        online=False,
        upstream="https://example.invalid",
        today=date(2026, 10, 6),
        port_checker=lambda _: True,
    )

    assert code == 0
    assert capsys.readouterr().out.splitlines() == [
        f"OK Python: {sys.version_info.major}.{sys.version_info.minor}",
        f"OK Price sheet: {prices} (0 days old)",
        "WARN Price sheet cache: 1 of 1 lack cached_input/cache_write; "
        "a cache-token report prices UNKNOWN",
        f"OK DB directory: {tmp_path} writable",
        f"OK DB: {tmp_path / 'requests.db'} not present yet (created on first request)",
        "OK Port: 0 free",
        "WARN OPENROUTER_API_KEY: missing",
    ]


def test_doctor_names_a_sheet_that_can_price_cached_tokens(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    """A fully specified sheet must not carry a cache warning."""
    prices = tmp_path / "prices.toml"
    prices.write_text(
        'date = "2026-10-06"\n'
        "[example]\ninput = 1\noutput = 1\ncached_input = 0.1\ncache_write = 1.25\n"
    )
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    code = doctor(
        prices=prices,
        db=tmp_path / "requests.db",
        port=0,
        online=False,
        upstream="https://example.invalid",
        today=date(2026, 10, 6),
        port_checker=lambda _: True,
    )

    assert code == 0
    out = capsys.readouterr().out
    assert "WARN Price sheet cache:" not in out
    assert "WARN Price sheet models:" not in out


def test_doctor_warns_when_a_model_has_no_complete_rate(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    """A model with only one side quoted can never produce a USD."""
    prices = tmp_path / "prices.toml"
    prices.write_text('date = "2026-10-06"\n[example]\ninput = 1\n')
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    code = doctor(
        prices=prices,
        db=tmp_path / "requests.db",
        port=0,
        online=False,
        upstream="https://example.invalid",
        today=date(2026, 10, 6),
        port_checker=lambda _: True,
    )

    assert code == 0
    out = capsys.readouterr().out
    assert "WARN Price sheet models: 1 of 1" in out
    assert "price UNKNOWN" in out


def test_doctor_warns_for_stale_prices_and_checks_online_with_injected_opener(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    prices = tmp_path / "prices.toml"
    _prices(prices, "2026-08-01")
    monkeypatch.setenv("OPENROUTER_API_KEY", "set-for-test")
    calls: list[tuple[str, float]] = []

    def opener(url: str, *, timeout: float) -> _Response:
        calls.append((url, timeout))
        return _Response()

    code = doctor(
        prices=prices,
        db=tmp_path / "requests.db",
        port=0,
        online=True,
        upstream="https://upstream.test/health",
        today=date(2026, 10, 6),
        opener=opener,
        port_checker=lambda _: True,
    )

    assert code == 0
    assert "WARN Price sheet:" in capsys.readouterr().out
    assert calls == [("https://upstream.test/health", 2.0)]


def test_doctor_returns_nonzero_for_a_busy_port(tmp_path: Path, capsys, monkeypatch) -> None:
    prices = tmp_path / "prices.toml"
    _prices(prices, "2026-10-06")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    port = 8000
    code = doctor(
        prices=prices,
        db=tmp_path / "requests.db",
        port=port,
        online=False,
        upstream="https://example.invalid",
        today=date(2026, 10, 6),
        opener=_refuses,
        port_checker=lambda _: False,
    )

    assert code == 1
    assert f"FAIL Port: {port} in use" in capsys.readouterr().out


def test_doctor_accepts_tamias_already_on_the_port(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    """The gateway listening on its own port is healthy, not a collision."""
    prices = tmp_path / "prices.toml"
    _prices(prices, "2026-10-06")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    limits = {"providers": [], "unconfigured": [], "pool": {"considered": 0}}
    port = 8000
    code = doctor(
        prices=prices,
        db=tmp_path / "requests.db",
        port=port,
        online=False,
        upstream="https://example.invalid",
        today=date(2026, 10, 6),
        opener=lambda *_, **__: _JsonResponse(limits),
        port_checker=lambda _: False,
    )

    assert code == 0
    out = capsys.readouterr().out
    assert f"OK Port: {port} in use; Tamias is already running on this port" in out
    assert "FAIL" not in out


def test_doctor_fails_when_another_service_holds_the_port(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    prices = tmp_path / "prices.toml"
    _prices(prices, "2026-10-06")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    port = 8000
    code = doctor(
        prices=prices,
        db=tmp_path / "requests.db",
        port=port,
        online=False,
        upstream="https://example.invalid",
        today=date(2026, 10, 6),
        opener=lambda *_, **__: _JsonResponse({"hello": "world"}),
        port_checker=lambda _: False,
    )

    assert code == 1
    assert f"FAIL Port: {port} in use by another process" in capsys.readouterr().out


def test_doctor_reports_a_large_db_and_suggests_prune(tmp_path: Path, capsys, monkeypatch) -> None:
    prices = tmp_path / "prices.toml"
    _prices(prices, "2026-10-06")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    db = tmp_path / "requests.db"
    db.write_bytes(b"\x00" * (cli.DOCTOR_DB_SIZE_WARN_MB * 1024 * 1024 + 1))

    code = doctor(
        prices=prices,
        db=db,
        port=0,
        online=False,
        upstream="https://example.invalid",
        today=date(2026, 10, 6),
        port_checker=lambda _: True,
    )

    assert code == 0
    out = capsys.readouterr().out
    assert "WARN DB size:" in out
    assert "tamias prune --db" in out


def test_doctor_uses_the_bundled_snapshot_when_no_sheet_is_named(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    # No --prices given and no local sheet: the resolver prices with the bundled
    # snapshot, so doctor must not warn (F-20 first-run trap).
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setattr(cli, "_bundled_prices_path", lambda: Path("/bundled/prices.default.toml"))

    code = doctor(
        prices=tmp_path / "prices.toml",
        db=tmp_path / "requests.db",
        port=0,
        online=False,
        upstream="https://example.invalid",
        explicit=False,
        today=date(2026, 10, 6),
        port_checker=lambda _: True,
    )

    assert code == 0
    out = capsys.readouterr().out
    assert "OK Price sheet: no local sheet; will use the bundled snapshot" in out
    assert "WARN Price sheet:" not in out


def test_doctor_still_warns_when_an_explicit_sheet_is_missing(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    # An explicitly named file that does not exist is a real problem: the caller
    # named it, and silently pricing with another would be worse than stopping.
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    code = doctor(
        prices=tmp_path / "missing.toml",
        db=tmp_path / "requests.db",
        port=0,
        online=False,
        upstream="https://example.invalid",
        explicit=True,
        today=date(2026, 10, 6),
        port_checker=lambda _: True,
    )

    assert code == 0
    assert "WARN Price sheet:" in capsys.readouterr().out


def test_doctor_reports_ports_and_can_be_pointed_at_a_registry(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    prices = tmp_path / "prices.toml"
    _prices(prices, "2026-10-06")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    registry = tmp_path / "models.toml"
    registry.write_text(
        '[[models]]\nid = "a"\nprovider = "openrouter"\ncontext_window = 1000\n\n'
        '[[models]]\nid = "b"\nprovider = "openrouter"\ncontext_window = 1000\n'
    )

    code = doctor(
        prices=prices,
        db=tmp_path / "requests.db",
        port=0,
        online=False,
        upstream="https://example.invalid",
        registry=registry,
        today=date(2026, 10, 6),
        port_checker=lambda _: True,
    )

    assert code == 0
    assert f"OK Registry: {registry} (2 models)" in capsys.readouterr().out


def test_doctor_names_each_providers_key_source_never_its_value(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    """A command-sourced key is a configured key; the secret never prints."""
    prices = tmp_path / "prices.toml"
    _prices(prices, "2026-10-06")
    providers = tmp_path / "providers.toml"
    providers.write_text(
        '[[providers]]\nname = "openrouter"\napi_key_command = "print-openrouter"\n\n'
        '[[providers]]\nname = "nvidia"\napi_key_env = "NVIDIA_API_KEY"\n\n'
        '[[providers]]\nname = "ollama"\n'
    )
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    code = doctor(
        prices=prices,
        db=tmp_path / "requests.db",
        port=0,
        online=False,
        upstream="https://example.invalid",
        providers=providers,
        today=date(2026, 10, 6),
        opener=_refuses,
        port_checker=lambda _: True,
        provider_runner=lambda command: "command-secret",
    )

    assert code == 0
    out = capsys.readouterr().out
    assert "OK Provider openrouter: key source command, resolves" in out
    assert "WARN Provider nvidia: key source env:NVIDIA_API_KEY, does not resolve" in out
    assert "OK Provider ollama: no credential needed" in out
    # The secret is never part of the report, and the legacy env check is gone
    # once a provider catalogue exists (the key may come from a command).
    assert "command-secret" not in out
    assert "OPENROUTER_API_KEY:" not in out
    assert "FAIL" not in out


def test_doctor_uses_the_default_provider_and_registry_files_when_present(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    prices = tmp_path / "prices.toml"
    _prices(prices, "2026-10-06")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    home = tmp_path / "home"
    (home / ".tamias").mkdir(parents=True)
    (home / ".tamias" / "providers.toml").write_text(
        '[[providers]]\nname = "ollama"\n'
    )
    (home / ".tamias" / "models.toml").write_text(
        '[[models]]\nid = "m"\nprovider = "ollama"\ncontext_window = 1000\n'
    )

    code = doctor(
        prices=prices,
        db=tmp_path / "requests.db",
        port=0,
        online=False,
        upstream="https://example.invalid",
        today=date(2026, 10, 6),
        port_checker=lambda _: True,
    )

    assert code == 0
    out = capsys.readouterr().out
    assert "OK Provider ollama: no credential needed" in out
    assert f"OK Registry: {home / '.tamias' / 'models.toml'} (1 models)" in out


def test_doctor_accepts_provider_and_registry_paths() -> None:
    parser = cli.build_parser()
    default = parser.parse_args(["doctor"])
    explicit = parser.parse_args(
        ["doctor", "--providers", "p.toml", "--registry", "m.toml"]
    )

    assert default.providers is None
    assert default.registry is None
    assert explicit.providers == "p.toml"
    assert explicit.registry == "m.toml"


def test_doctor_defaults_to_the_home_log_and_sheet_when_present(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    """A developer who already served from ~/.tamias must not be told there is nothing."""
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    home = tmp_path / "home"
    (home / ".tamias").mkdir(parents=True)
    home_sheet = home / ".tamias" / "prices.toml"
    _prices(home_sheet, date.today().isoformat())
    home_db = home / ".tamias" / "requests.db"
    home_db.write_bytes(b"")
    monkeypatch.chdir(tmp_path)

    code = cli.main(["doctor", "--port", "0"])

    out = capsys.readouterr().out
    assert code == 0
    assert f"OK Price sheet: {home_sheet}" in out
    assert f"OK DB size: {home_db}" in out
    assert "no local sheet" not in out


def test_doctor_explicit_paths_win_over_the_home_files(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    home = tmp_path / "home"
    (home / ".tamias").mkdir(parents=True)
    _prices(home / ".tamias" / "prices.toml", date.today().isoformat())
    (home / ".tamias" / "requests.db").write_bytes(b"")

    local_sheet = tmp_path / "mine.toml"
    _prices(local_sheet, date.today().isoformat())
    local_db = tmp_path / "mine.db"
    local_db.write_bytes(b"")

    code = cli.main(
        [
            "doctor",
            "--port",
            "0",
            "--prices",
            str(local_sheet),
            "--db",
            str(local_db),
        ]
    )

    out = capsys.readouterr().out
    assert code == 0
    assert f"OK Price sheet: {local_sheet}" in out
    assert f"OK DB size: {local_db}" in out

