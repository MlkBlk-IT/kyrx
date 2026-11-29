"""The wired sandbox: the DOOM host contract, quotas, and a guest that runs.

The guests are written in WAT and compiled in-process with the wasmtime
toolchain: no binary blob, the contract stays readable.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from wasmtime import wat2wasm

from kyrx.cli import main
from kyrx.errors import SandboxError, SandboxTimeoutError
from kyrx.sandbox.isolate import SandboxLimits
from kyrx.sandbox.runtime import KEY_FIRE, SandboxRuntime

# The full DOOM contract: clock, input, one blit from its own memory, exit.
FULL_GUEST = """
(module
  (import "doom" "now" (func $now (result i64)))
  (import "doom" "input" (func $input (result i32)))
  (import "doom" "framebuffer" (func $blit (param i32 i32)))
  (import "doom" "exit" (func $exit (param i32)))
  (memory (export "memory") 1)
  (func (export "run")
    (drop (call $now))
    (drop (call $input))
    (i32.store8 (i32.const 0) (i32.const 65))
    (call $blit (i32.const 0) (i32.const 4))
    (call $exit (i32.const 0))))
"""

# A guest that echoes the key bitfield back through a framebuffer blit.
INPUT_GUEST = """
(module
  (import "doom" "input" (func $input (result i32)))
  (import "doom" "framebuffer" (func $blit (param i32 i32)))
  (import "doom" "exit" (func $exit (param i32)))
  (memory (export "memory") 1)
  (func (export "run")
    (i32.store8 (i32.const 0) (call $input))
    (call $blit (i32.const 0) (i32.const 1))
    (call $exit (i32.const 0))))
"""

# A guest that blits without exporting any memory: the host must refuse it.
NO_MEMORY_GUEST = """
(module
  (import "doom" "framebuffer" (func $blit (param i32 i32)))
  (func (export "run")
    (call $blit (i32.const 0) (i32.const 4))))
"""

# A guest that returns from run without calling doom.exit: a clean exit 0.
NO_EXIT_GUEST = """
(module
  (import "doom" "input" (func $input (result i32)))
  (func (export "run") (drop (call $input))))
"""

# A guest that never returns, and never exits: a real timeout.
FOREVER_GUEST = """
(module
  (func (export "run")
    (loop $spin (br $spin))))
"""


def _guest(wat: str) -> bytes:
    """Compile a WAT guest to the bytes the isolate consumes."""
    return bytes(wat2wasm(wat))


def test_a_guest_runs_the_full_doom_contract() -> None:
    runtime = SandboxRuntime(SandboxLimits(fuel=1_000_000))

    run = runtime.run(_guest(FULL_GUEST), keys=KEY_FIRE)

    assert run.exit_code == 0
    assert run.fuel_used > 0
    assert run.host_calls == ("doom.now", "doom.input", "doom.framebuffer", "doom.exit")
    assert run.frames == (b"A\x00\x00\x00",)


def test_the_key_bitfield_reaches_the_guest() -> None:
    runtime = SandboxRuntime(SandboxLimits(fuel=1_000_000))

    run = runtime.run(_guest(INPUT_GUEST), keys=KEY_FIRE)

    assert run.frames == (bytes([KEY_FIRE]),)


def test_a_guest_exits_with_a_nonzero_code() -> None:
    guest = FULL_GUEST.replace("(call $exit (i32.const 0))", "(call $exit (i32.const 3))")
    runtime = SandboxRuntime(SandboxLimits(fuel=1_000_000))

    run = runtime.run(_guest(guest))

    assert run.exit_code == 3


def test_a_guest_that_returns_without_exiting_is_a_clean_run() -> None:
    runtime = SandboxRuntime(SandboxLimits(fuel=1_000_000))

    run = runtime.run(_guest(NO_EXIT_GUEST))

    assert run.exit_code == 0
    assert run.frames == ()


def test_a_blit_without_exported_memory_is_refused() -> None:
    runtime = SandboxRuntime(SandboxLimits(fuel=1_000_000))

    with pytest.raises(SandboxError, match="linear memory"):
        runtime.run(_guest(NO_MEMORY_GUEST))


def test_a_guest_that_never_exits_stays_a_timeout() -> None:
    runtime = SandboxRuntime(SandboxLimits(fuel=50_000_000, timeout_ms=200))

    with pytest.raises(SandboxTimeoutError):
        runtime.run(_guest(FOREVER_GUEST))


def test_exhausted_fuel_stays_a_timeout() -> None:
    runtime = SandboxRuntime(SandboxLimits(fuel=1_000, timeout_ms=30_000))

    with pytest.raises(SandboxTimeoutError):
        runtime.run(_guest(FOREVER_GUEST))


def test_the_cli_runs_a_guest_and_reports_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("KYRX_DATA_DIR", str(tmp_path / "var"))
    wasm = tmp_path / "guest.wasm"
    wasm.write_bytes(_guest(FULL_GUEST))

    code = main(["sandbox", "run", str(wasm), "--fuel", "1000000"])

    assert code == 0


def test_the_cli_reports_a_nonzero_exit_and_an_unknown_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    guest = FULL_GUEST.replace("(call $exit (i32.const 0))", "(call $exit (i32.const 3))")
    wasm = tmp_path / "guest.wasm"
    wasm.write_bytes(_guest(guest))

    assert main(["sandbox", "run", str(wasm), "--fuel", "1000000"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["exitCode"] == 3
    assert payload["hostCalls"][-1] == "doom.exit"
    assert payload["frames"] == 1

    assert main(["sandbox", "run", str(tmp_path / "nope.wasm")]) == 1
    assert "kyrx sandbox" in capsys.readouterr().err
