"""The CLI surface: every subcommand answers, and the exit codes are honest."""

from __future__ import annotations

import json
import subprocess
import sys
import types
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest

from kyrx import __version__
from kyrx.cli import main
from kyrx.config import get_settings


@pytest.fixture(autouse=True)
def isolated_process_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    """Point the process-wide cached settings at a throwaway data dir."""
    monkeypatch.setenv("KYRX_DATA_DIR", str(tmp_path / "var"))
    monkeypatch.delenv("KYRX_AUTH_MODE", raising=False)
    monkeypatch.delenv("KYRX_AUTH_TOKEN", raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


# ------------------------------------------------------------------ trivial


def test_version_prints_the_package_version(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["version"]) == 0
    assert capsys.readouterr().out.strip() == __version__


def test_the_package_version_flag_exits_zero() -> None:
    with pytest.raises(SystemExit) as outcome:
        main(["--version"])
    assert outcome.value.code == 0


def test_info_prints_the_resolved_configuration(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["info"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["version"] == __version__
    assert payload["transport"] == "stdio"
    assert payload["endpoint"] == "stdio"
    assert payload["sandbox"]["fuel"] > 0


def test_stats_reads_the_ledger_and_names_the_data_dir(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["stats"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dataDir"] == str((tmp_path / "var").resolve())
    assert payload["calls"] == 0


def test_token_env_prints_exactly_the_two_lines(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["token", "--env"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "KYRX_AUTH_MODE=token"
    assert lines[1].startswith("KYRX_AUTH_TOKEN=")


def test_token_prints_the_env_and_the_shell_recipes(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["token"]) == 0
    out = capsys.readouterr().out
    assert "KYRX_AUTH_MODE=token" in out
    assert "$env:KYRX_AUTH_MODE='token'" in out
    assert "export KYRX_AUTH_MODE=token" in out


# --------------------------------------------------------------------- init


def test_init_print_only_lists_a_config_block_without_a_target(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["init", "zed", "--print"]) == 0
    out, err = capsys.readouterr()
    assert "target:" not in err
    block = json.loads(out)
    assert "kyrx" in block["context_servers"]


def test_init_lists_the_clients(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["init", "--list"]) == 0
    out = capsys.readouterr().out
    assert "cursor" in out
    assert "claude-code" in out


def test_init_a_client_without_a_default_location_refuses(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["init", "zed"]) == 2
    assert "--path" in capsys.readouterr().err


def test_init_creates_then_updates_a_file_with_a_backup(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "mcp.json"
    assert main(["init", "cursor", "--path", str(target)]) == 0
    assert "created" in capsys.readouterr().out

    assert main(["init", "cursor", "--path", str(target)]) == 0
    assert "unchanged" in capsys.readouterr().out

    target.write_text("{}", encoding="utf-8")
    assert main(["init", "cursor", "--path", str(target)]) == 0
    out = capsys.readouterr().out
    assert "updated" in out
    assert "backup:" in out


def test_init_claude_code_prints_the_command_and_can_refuse(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert main(["init", "claude-code", "--print", "--data-dir", str(tmp_path / "var")]) == 0
    assert "claude" in capsys.readouterr().out

    monkeypatch.setattr("kyrx.cli.shutil.which", lambda _name: None)
    assert main(["init", "claude-code"]) == 1
    assert "not found on PATH" in capsys.readouterr().err


# -------------------------------------------------------------------- bench


def test_bench_prints_the_report(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The dispatch is tested against a stand-in bench: the real one is slow
    and has its own acceptance criteria."""
    report = types.SimpleNamespace(
        to_markdown=lambda: "# stand-in report",
        to_json=lambda: '{"passed": true}',
        passed=True,
    )

    async def scenario(_directory: object) -> dict[str, object]:
        return {}

    package = ModuleType("bench")
    report_module = ModuleType("bench.report")
    report_module.build_report = lambda _measurements: report  # type: ignore[attr-defined]
    scenario_module = ModuleType("bench.scenario")
    scenario_module.run_scenario = scenario  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "bench", package)
    monkeypatch.setitem(sys.modules, "bench.report", report_module)
    monkeypatch.setitem(sys.modules, "bench.scenario", scenario_module)

    assert main(["bench"]) == 0
    assert "# stand-in report" in capsys.readouterr().out


# --------------------------------------------------------------------- tray


def test_tray_runs_and_can_install_a_shortcut(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from kyrx import tray  # noqa: PLC0415

    monkeypatch.setattr(tray, "run", lambda *_args, **_kwargs: 0, raising=False)
    assert main(["tray"]) == 0

    monkeypatch.setattr(
        tray,
        "install_shortcut",
        lambda _data_dir, _port: str(tmp_path / "KYRX.lnk"),
        raising=False,
    )
    assert main(["tray", "--install-shortcut"]) == 0
    assert "shortcut:" in capsys.readouterr().out


# -------------------------------------------------------------------- serve


def test_http_without_a_token_refuses_to_serve() -> None:
    assert main(["serve", "--transport", "http"]) == 2


# ----------------------------------------------------------------- __main__


def test_python_dash_m_kyrx_reaches_the_cli() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "kyrx", "version"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert result.stdout.strip() == __version__
