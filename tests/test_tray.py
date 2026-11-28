"""The tray's pure parts: commands, shortcut script, icon. The GUI loop is not run here."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from kyrx import tray
from kyrx.cli import main
from kyrx.config import Settings


def test_tray_command_carries_the_data_dir_and_port(tmp_path: Path) -> None:
    command = tray.tray_command(tmp_path / "var", 8766)
    assert command[1:4] == ["-m", "kyrx", "tray"]
    assert command[command.index("--data-dir") + 1] == str(tmp_path / "var")
    assert command[command.index("--port") + 1] == "8766"
    assert "--open" not in command


def test_shortcut_command_opens_the_dashboard(tmp_path: Path) -> None:
    assert "--open" in tray.tray_command(tmp_path, 8766, open_dashboard=True)


def test_shortcut_script_quotes_single_quotes() -> None:
    script = tray.shortcut_script(
        target=r"C:\Py's\pythonw.exe",
        arguments="-m kyrx tray",
        workdir=r"D:\KYRX",
        icon=r"C:\icons\kyrx.ico",
    )
    assert r"$s.TargetPath='C:\Py''s\pythonw.exe'" in script
    assert "$s.IconLocation='C:\\icons\\kyrx.ico,0'" in script
    assert "KYRX.lnk" in script
    assert script.endswith("Write-Output $lnk")
    assert "\n" not in script


def test_icon_is_square_rgba_at_every_size() -> None:
    pytest.importorskip("PIL")
    for size in (16, 32, 64):
        image = tray.tray_image(size)
        assert image.size == (size, size)
        assert image.mode == "RGBA"


def test_icon_has_content_and_a_transparent_corner() -> None:
    pytest.importorskip("PIL")
    image = tray.tray_image(64)
    assert image.getchannel("A").getpixel((0, 0)) == 0
    assert image.getchannel("A").getpixel((32, 32)) == 255


def test_write_icon_makes_a_multi_size_ico(tmp_path: Path) -> None:
    pytest.importorskip("PIL")
    from PIL import IcoImagePlugin, Image  # noqa: PLC0415  # noqa: PLC0415

    path = tray.write_icon(tmp_path / "sub" / "kyrx.ico")
    with Image.open(path) as ico:
        assert isinstance(ico, IcoImagePlugin.IcoImageFile)
        assert {(16, 16), (32, 32), (256, 256)} <= set(ico.info["sizes"])


def test_status_line_on_an_empty_ledger(settings: Settings) -> None:
    line = tray.status_line(settings)
    assert line.startswith("KYRX ")
    assert "0 calls" in line


def test_run_init_reports_usage_errors_without_raising(tmp_path: Path) -> None:
    code, output = tray.run_init("not-a-client", tmp_path)
    assert code != 0
    assert "not-a-client" in output


def test_run_init_preview_writes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "cursor.json"
    monkeypatch.setattr(tray, "server_command", lambda: "kyrx")
    code = main(["init", "cursor", "--print", "--path", str(target), "--command", "kyrx"])
    assert code == 0
    assert not target.exists()


@pytest.mark.skipif(not tray.IS_WINDOWS, reason="PowerShell shortcut is Windows only")
def test_shortcut_script_is_valid_powershell(tmp_path: Path) -> None:
    script = tray.shortcut_script(
        target="C:\\Windows\\notepad.exe", arguments="", workdir=str(tmp_path), icon="x,0"
    )
    parse = (
        "$e=$null;[void][System.Management.Automation.Language.Parser]::ParseInput("
        "$args[0],[ref]$null,[ref]$e);if($e.Count){exit 1}"
    )
    result = subprocess.run(  # noqa: S603
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", parse, script],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
