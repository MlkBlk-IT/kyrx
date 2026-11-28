"""KYRX in the system tray.

A double-click opens the dashboard. The menu runs the bench, writes the MCP
configuration of a client, opens the data folder and toggles start with Windows.
The tray hosts the dashboard server itself: the icon is the only process to run.

``pystray`` and ``Pillow`` (extra ``tray``) are imported at the time of use, so
the package stays importable without a GUI.
"""

from __future__ import annotations

import contextlib
import io
import os
import shutil
import subprocess
import sys
import threading
import webbrowser
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from kyrx import __version__
from kyrx.config import Settings
from kyrx.dashboard import DEFAULT_PORT, dashboard_url, make_server, probe, start
from kyrx.economy.ledger import TokenLedger
from kyrx.integrate import CLIENTS

if TYPE_CHECKING:
    from PIL.Image import Image as PILImage

APP_NAME = "KYRX"
REPO_URL = "https://github.com/MlkBlk-IT/kyrx"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
IS_WINDOWS = sys.platform == "win32"
REFRESH_S = 5.0
_EXIT_USAGE = 2


class _Icon(Protocol):
    title: str
    visible: bool

    def notify(self, message: str, title: str = ...) -> None: ...
    def update_menu(self) -> None: ...
    def stop(self) -> None: ...


def app_dir() -> Path:
    """Where the tray keeps its icon file."""
    base = os.environ.get("LOCALAPPDATA")
    return (Path(base) if base else Path.home() / ".local" / "share") / "kyrx"


def _sibling(name: str) -> Path:
    exe = Path(sys.executable)
    candidate = exe.with_name(name)
    return candidate if IS_WINDOWS and candidate.exists() else exe


def gui_python() -> Path:
    """The interpreter without a console window (``pythonw``) when there is one."""
    return _sibling("pythonw.exe")


def console_python() -> Path:
    """The interpreter with a console, for the bench window."""
    return _sibling("python.exe")


def server_command() -> str:
    """The ``kyrx`` executable written into MCP client configurations."""
    candidate = Path(sys.executable).with_name("kyrx.exe" if IS_WINDOWS else "kyrx")
    if candidate.exists():
        return str(candidate)
    return shutil.which("kyrx") or "kyrx"


def tray_command(data_dir: Path, port: int, *, open_dashboard: bool = False) -> list[str]:
    """The command line that starts the tray, for the shortcut and for autostart."""
    argv = [
        str(gui_python()),
        "-m",
        "kyrx",
        "tray",
        "--data-dir",
        str(data_dir),
        "--port",
        str(port),
    ]
    if open_dashboard:
        argv.append("--open")
    return argv


def tray_image(size: int = 64) -> PILImage:
    """The KYRX mark: a K on the project's navy, drawn at 4x and scaled down."""
    from PIL import Image, ImageDraw  # noqa: PLC0415

    s = size * 4
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    navy, blue, white = (11, 31, 77, 255), (66, 133, 244, 255), (255, 255, 255, 255)
    draw.rounded_rectangle(
        (0, 0, s - 1, s - 1), radius=int(s * 0.22), fill=navy, outline=blue, width=max(2, s // 28)
    )
    stroke = int(s * 0.12)
    x0, top, bottom = s * 0.31, s * 0.22, s * 0.78
    mid = (top + bottom) / 2
    draw.line([(x0, top), (x0, bottom)], fill=white, width=stroke)
    draw.line([(s * 0.72, top), (x0, mid)], fill=blue, width=stroke)
    draw.line([(x0 + s * 0.03, mid + s * 0.02), (s * 0.72, bottom)], fill=blue, width=stroke)
    return img.resize((size, size), Image.Resampling.LANCZOS)


def write_icon(path: Path) -> Path:
    """Write the multi-size ``.ico`` used by the desktop shortcut."""
    path.parent.mkdir(parents=True, exist_ok=True)
    sizes = [(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
    tray_image(256).save(path, format="ICO", sizes=sizes)
    return path


def _ps_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def shortcut_script(*, target: str, arguments: str, workdir: str, icon: str) -> str:
    """PowerShell that creates ``KYRX.lnk`` on the user's desktop and prints its path."""
    return "; ".join(
        [
            "$ErrorActionPreference='Stop'",
            "$desktop=[Environment]::GetFolderPath('Desktop')",
            f"$lnk=Join-Path $desktop {_ps_quote(APP_NAME + '.lnk')}",
            "$s=(New-Object -ComObject WScript.Shell).CreateShortcut($lnk)",
            f"$s.TargetPath={_ps_quote(target)}",
            f"$s.Arguments={_ps_quote(arguments)}",
            f"$s.WorkingDirectory={_ps_quote(workdir)}",
            f"$s.IconLocation={_ps_quote(icon + ',0')}",
            "$s.Description='KYRX: system tray and dashboard'",
            "$s.Save()",
            "Write-Output $lnk",
        ]
    )


def install_shortcut(data_dir: Path, port: int = DEFAULT_PORT) -> Path:
    """Create the desktop shortcut (with its icon) that launches the tray."""
    if not IS_WINDOWS:
        msg = "the desktop shortcut is Windows only"
        raise RuntimeError(msg)
    icon = write_icon(app_dir() / "kyrx.ico")
    command = tray_command(data_dir, port, open_dashboard=True)
    script = shortcut_script(
        target=command[0],
        arguments=subprocess.list2cmdline(command[1:]),
        workdir=str(data_dir.parent),
        icon=str(icon),
    )
    result = subprocess.run(  # noqa: S603
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if result.returncode != 0 or not result.stdout.strip():
        msg = result.stderr.strip() or "powershell could not create the shortcut"
        raise RuntimeError(msg)
    return Path(result.stdout.strip().splitlines()[-1])


def autostart_enabled() -> bool:
    """Whether the tray starts with Windows (HKCU Run key)."""
    if not IS_WINDOWS:
        return False
    import winreg  # noqa: PLC0415

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            winreg.QueryValueEx(key, APP_NAME)
    except OSError:
        return False
    return True


def set_autostart(enabled: bool, data_dir: Path, port: int = DEFAULT_PORT) -> None:
    """Turn start-with-Windows on or off."""
    if not IS_WINDOWS:
        return
    import winreg  # noqa: PLC0415

    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if enabled:
            line = subprocess.list2cmdline(tray_command(data_dir, port))
            winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, line)
        else:
            with contextlib.suppress(FileNotFoundError):
                winreg.DeleteValue(key, APP_NAME)


def run_init(client: str, data_dir: Path) -> tuple[int, str]:
    """Run ``kyrx init <client>`` in-process; return its exit code and output."""
    from kyrx.cli import main as cli_main  # noqa: PLC0415

    out = io.StringIO()
    argv = ["init", client, "--data-dir", str(data_dir), "--command", server_command()]
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        try:
            code = cli_main(argv)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else _EXIT_USAGE
    return code, out.getvalue().strip()


def status_line(settings: Settings) -> str:
    """One line for the menu: version, calls and token saving."""
    try:
        economy = TokenLedger.load(settings.economy_path).snapshot()
    except (OSError, ValueError):
        return f"{APP_NAME} {__version__}"
    saved = economy.saving_ratio * 100
    return f"{APP_NAME} {__version__} - {economy.calls} calls - {saved:.1f} % saved"


def _last_line(text: str) -> str:
    lines = [line for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else "done"


def run(settings: Settings, port: int = DEFAULT_PORT, *, open_dashboard: bool = False) -> int:
    """Show the tray icon and serve the dashboard until Quit."""
    try:
        import pystray  # noqa: PLC0415
    except ImportError:
        print(
            'kyrx tray: pystray and Pillow are required: pip install "kyrx[tray]"', file=sys.stderr
        )
        return 2
    if probe(port):
        if open_dashboard:
            webbrowser.open(dashboard_url(port))
        return 0
    try:
        server = make_server(settings, port)
    except OSError as exc:
        print(f"kyrx tray: port {port} is not available ({exc})", file=sys.stderr)
        return 2
    start(server)

    data_dir = settings.data_dir.resolve()
    status = {"text": status_line(settings)}

    def notify(icon: _Icon | None, message: str) -> None:
        if icon is not None:
            with contextlib.suppress(Exception):
                icon.notify(message, APP_NAME)

    def open_dash(_icon: _Icon | None = None, _item: object = None) -> None:
        webbrowser.open(dashboard_url(port))

    def run_bench(_icon: _Icon | None = None, _item: object = None) -> None:
        subprocess.Popen(  # noqa: S603
            ["cmd.exe", "/k", str(console_python()), "-m", "kyrx", "bench"],  # noqa: S607
            creationflags=subprocess.CREATE_NEW_CONSOLE,
        )

    def open_data(_icon: _Icon | None = None, _item: object = None) -> None:
        data_dir.mkdir(parents=True, exist_ok=True)
        os.startfile(data_dir)  # noqa: S606

    def open_repo(_icon: _Icon | None = None, _item: object = None) -> None:
        webbrowser.open(REPO_URL)

    def toggle_autostart(icon: _Icon | None = None, _item: object = None) -> None:
        set_autostart(not autostart_enabled(), data_dir, port)
        if icon is not None:
            icon.update_menu()

    def init_handler(client: str) -> Callable[[_Icon | None, object], None]:
        def handler(icon: _Icon | None = None, _item: object = None) -> None:
            code, output = run_init(client, data_dir)
            prefix = "KYRX added to" if code == 0 else "kyrx init failed for"
            notify(icon, f"{prefix} {client}: {_last_line(output)}")

        return handler

    def quit_app(icon: _Icon | None = None, _item: object = None) -> None:
        server.shutdown()
        if icon is not None:
            icon.stop()

    def status_text(_item: object = None) -> str:
        return status["text"]

    def autostart_checked(_item: object = None) -> bool:
        return autostart_enabled()

    clients = pystray.Menu(
        *[pystray.MenuItem(f"Add to {client}", init_handler(client)) for client in CLIENTS]
    )
    items = [pystray.MenuItem("Open dashboard", open_dash, default=True)]
    if IS_WINDOWS:
        items.append(pystray.MenuItem("Run bench", run_bench))
    items.append(pystray.MenuItem("MCP clients", clients))
    if IS_WINDOWS:
        items.append(pystray.MenuItem("Open data folder", open_data))
    items.append(pystray.MenuItem("KYRX on GitHub", open_repo))
    if IS_WINDOWS:
        items.append(pystray.Menu.SEPARATOR)
        items.append(
            pystray.MenuItem("Start with Windows", toggle_autostart, checked=autostart_checked)
        )
    items += [
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(status_text, None, enabled=False),
        pystray.MenuItem(dashboard_url(port), None, enabled=False),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit KYRX", quit_app),
    ]
    icon = pystray.Icon("kyrx", tray_image(64), f"{APP_NAME} {__version__}", pystray.Menu(*items))

    def setup(tray_icon: _Icon) -> None:
        tray_icon.visible = True
        if open_dashboard:
            webbrowser.open(dashboard_url(port))

        def refresh() -> None:
            while True:
                threading.Event().wait(REFRESH_S)
                status["text"] = status_line(settings)
                tray_icon.title = status["text"]
                tray_icon.update_menu()

        threading.Thread(target=refresh, name="kyrx-tray-refresh", daemon=True).start()

    try:
        icon.run(setup)
    finally:
        server.server_close()
    return 0
