"""The wired sandbox: the shipped doom.wasm contract, quotas, and a real run.

The guests of the contract tests are written in WAT and compiled in-process
with the wasmtime toolchain: no binary blob, the contract stays readable.
The real module test activates when the prebuilt doom.wasm is available
(export KYRX_DOOM_WASM=<path to doom-v0.1.0.wasm>).
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from wasmtime import wat2wasm

from kyrx.cli import main
from kyrx.errors import SandboxError, SandboxTimeoutError
from kyrx.sandbox.isolate import SandboxLimits, SandboxSession
from kyrx.sandbox.runtime import DoomBridge, SandboxRuntime

# The full shipped contract, exercised by one guest: dimensions, console
# message, clock, a blit, a save round trip, and the WAD size exchange.
FULL_GUEST = """
(module
  (import "loading" "onGameInit" (func $oninit (param i32 i32)))
  (import "ui" "drawFrame" (func $draw (param i32)))
  (import "runtimeControl" "timeInMilliseconds" (func $now (result i64)))
  (import "gameSaving" "sizeOfSaveGame" (func $saveSize (param i32) (result i32)))
  (import "gameSaving" "writeSaveGame" (func $saveWrite (param i32 i32 i32) (result i32)))
  (import "gameSaving" "readSaveGame" (func $saveRead (param i32 i32) (result i32)))
  (import "console" "onInfoMessage" (func $log (param i32 i32)))
  (import "loading" "wadSizes" (func $wadSizes (param i32 i32)))
  (memory (export "memory") 1)
  (func (export "initGame")
    (call $oninit (i32.const 4) (i32.const 4))
    (i32.store8 (i32.const 100) (i32.const 98))
    (i32.store8 (i32.const 101) (i32.const 111))
    (i32.store8 (i32.const 102) (i32.const 111))
    (i32.store8 (i32.const 103) (i32.const 116))
    (call $log (i32.const 100) (i32.const 4))
    (drop (call $now)))
  (func (export "tickGame")
    (i32.store8 (i32.const 0) (i32.const 90))
    (call $draw (i32.const 0))
    (drop (call $saveSize (i32.const 0)))
    (drop (call $saveWrite (i32.const 1) (i32.const 200) (i32.const 4)))
    (drop (call $saveRead (i32.const 1) (i32.const 300)))
    (call $wadSizes (i32.const 400) (i32.const 404))))
"""

# A guest that blits without exporting any memory: the host must refuse it.
NO_MEMORY_GUEST = """
(module
  (import "loading" "onGameInit" (func $oninit (param i32 i32)))
  (import "ui" "drawFrame" (func $draw (param i32)))
  (func (export "initGame") (call $oninit (i32.const 4) (i32.const 4)))
  (func (export "tickGame") (call $draw (i32.const 0))))
"""

# A guest that never returns from tickGame: a real timeout.
FOREVER_GUEST = """
(module
  (func (export "initGame"))
  (func (export "tickGame")
    (loop $spin (br $spin))))
"""

# A guest whose tickGame returns without ever drawing.
QUIET_GUEST = """
(module
  (func (export "initGame"))
  (func (export "tickGame")))
"""


def _guest(wat: str) -> bytes:
    """Compile a WAT guest to the bytes the isolate consumes."""
    return bytes(wat2wasm(wat))


def test_a_guest_runs_the_full_shipped_contract() -> None:
    runtime = SandboxRuntime(SandboxLimits(fuel=100_000_000))

    run = runtime.run_doom(_guest(FULL_GUEST), ticks=3, wads=(b"AB", b"C"), max_frames=3)

    assert run.ticks == 3
    assert run.fuel_used > 0
    assert (run.width, run.height) == (4, 4)
    assert run.frame_count == 3
    assert run.last_frame is not None
    assert run.last_frame[0] == 90
    assert "boot" in run.console_messages
    assert run.calls["loading.onGameInit"] == 1
    assert run.calls["ui.drawFrame"] == 3
    assert run.calls["gameSaving.writeSaveGame"] == 3
    assert run.calls["runtimeControl.timeInMilliseconds"] >= 1
    assert run.key_codes == {}


def test_the_host_hands_its_wads_to_the_guest_in_memory() -> None:
    runtime = SandboxRuntime(SandboxLimits(fuel=100_000_000))
    bridge = DoomBridge(wads=(b"AB", b"C"))
    session = runtime.session(_guest(FULL_GUEST), bridge=bridge, on_instance=bridge.attach)
    assert isinstance(session, SandboxSession)
    try:
        session.call("initGame")
        session.call("tickGame")
        count = int.from_bytes(bridge.guest_memory(400, 4), "little", signed=True)
        total = int.from_bytes(bridge.guest_memory(404, 4), "little", signed=True)
    finally:
        session.close()

    assert (count, total) == (2, 3)


def test_save_games_round_trip_through_host_memory() -> None:
    runtime = SandboxRuntime(SandboxLimits(fuel=100_000_000))

    run = runtime.run_doom(_guest(FULL_GUEST), ticks=1, max_frames=1)

    assert run.calls["gameSaving.sizeOfSaveGame"] == 1
    assert run.calls["gameSaving.writeSaveGame"] == 1
    assert run.calls["gameSaving.readSaveGame"] == 1


def test_a_blit_without_exported_memory_is_refused() -> None:
    runtime = SandboxRuntime(SandboxLimits(fuel=100_000_000))

    with pytest.raises(SandboxError, match="linear memory"):
        runtime.run_doom(_guest(NO_MEMORY_GUEST), ticks=1)


def test_a_guest_that_never_exits_stays_a_timeout() -> None:
    runtime = SandboxRuntime(SandboxLimits(fuel=500_000_000, timeout_ms=300))

    with pytest.raises(SandboxTimeoutError):
        runtime.run_doom(_guest(FOREVER_GUEST), ticks=2)


def test_exhausted_fuel_stays_a_timeout() -> None:
    runtime = SandboxRuntime(SandboxLimits(fuel=1_000, timeout_ms=30_000))

    with pytest.raises(SandboxTimeoutError):
        runtime.run_doom(_guest(FOREVER_GUEST), ticks=2)


def test_a_quiet_guest_reports_no_frames() -> None:
    runtime = SandboxRuntime(SandboxLimits(fuel=100_000_000))

    run = runtime.run_doom(_guest(QUIET_GUEST), ticks=2)

    assert run.frame_count == 0
    assert run.last_frame is None
    assert (run.width, run.height) == (0, 0)


def test_the_cli_runs_a_guest_and_reports_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KYRX_DATA_DIR", str(tmp_path / "var"))
    wasm = tmp_path / "guest.wasm"
    wasm.write_bytes(_guest(FULL_GUEST))

    assert main(["sandbox", "run", str(wasm), "--call", "initGame", "--fuel", "1000000"]) == 0


def test_the_cli_runs_the_doom_contract_and_reports_the_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    wasm = tmp_path / "doom.wasm"
    wasm.write_bytes(_guest(FULL_GUEST))

    assert main(["sandbox", "doom", str(wasm), "--ticks", "2", "--fuel", "100000000"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ticks"] == 2
    assert payload["frameCount"] == 2
    assert payload["frameSize"] == [4, 4]
    assert payload["calls"]["ui.drawFrame"] == 2
    assert "boot" in payload["consoleMessages"]

    assert main(["sandbox", "doom", str(tmp_path / "nope.wasm"), "--ticks", "1"]) == 1
    assert "kyrx sandbox" in capsys.readouterr().err


def test_the_cli_reports_an_unknown_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["sandbox", "run", str(tmp_path / "nope.wasm")]) == 1
    assert "kyrx sandbox" in capsys.readouterr().err


# ------------------------------------------------------------ the real DOOM

DOOM_PATH = os.environ.get("KYRX_DOOM_WASM", "")


@pytest.mark.skipif(not DOOM_PATH, reason="set KYRX_DOOM_WASM to the prebuilt doom-v0.1.0.wasm")
def test_the_real_doom_boots_renders_and_fires_under_the_quotas() -> None:
    """The shareware module carries its WAD inside: no external WAD needed.

    The clock is the bridge's own monotonic one: the module spins on it to
    schedule its frames, so a frozen clock would spin forever. Frame counts
    are therefore wall-clock dependent and the assertions stay ranges.
    """
    wasm = Path(DOOM_PATH).read_bytes()
    runtime = SandboxRuntime(
        SandboxLimits(fuel=30_000_000_000, timeout_ms=180_000, memory_bytes=512 * 1024 * 1024)
    )

    probe = runtime.run_doom(wasm, ticks=0)
    assert "KEY_FIRE" in probe.key_codes
    assert probe.calls.get("loading.wadSizes") == 1

    fire = probe.key_codes["KEY_FIRE"]
    run = runtime.run_doom(wasm, ticks=12, key_events=((fire, True), (fire, False)))

    assert (run.width, run.height) == (640, 400)
    assert run.frame_count >= 5
    assert any("Doom" in message for message in run.console_messages)
    assert run.last_frame is not None
    assert len(run.last_frame) == 640 * 400 * 4
    per_frame = run.fuel_used // max(1, run.frame_count)
    assert 0 < per_frame < 500_000_000  # every frame is paid for, and cheaply
