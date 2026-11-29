"""The sandbox wired to the plane: a guest module meets its host capabilities.

The isolate itself is capability-agnostic (:mod:`kyrx.sandbox.isolate`). This
module is the seam where a real guest runs, with the DOOM host contract
(TODO.md, Easter egg): ``doom.input``, ``doom.framebuffer``, ``doom.now``,
``doom.exit``. No WASI preopen, no filesystem, no socket (D3, I8): every
capability is a host function we own, and every call is recorded so the run
can be accounted for.

The guest drives, the host only observes: input is a bitfield the operator
sets between runs, a framebuffer is read out of the guest's own exported
linear memory, the clock is monotonic and relative to the run, and
``doom.exit`` ends the run cleanly with its code — a finished game is not a
timeout. Not exposed as an MCP tool on purpose: the ten coordination tools
are the agent surface, arbitrary WASM execution is a developer surface,
served by ``kyrx sandbox run``.

The host-function bridge sits at the wasmtime FFI, which is dynamically
typed by the SDK (D18); the rest stays strictly typed.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from wasmtime import FuncType, Instance, Memory, Store, Trap, ValType

from kyrx.errors import SandboxError, SandboxTimeoutError
from kyrx.sandbox.isolate import RecordingBridge, SandboxLimits, WasmIsolate

__all__ = ["DoomBridge", "DoomRun", "SandboxRuntime"]

DOOM_MODULE = "doom"

# WASD + fire, one bit each; the guest reads them with one doom.input call.
KEY_FORWARD = 0b00001
KEY_BACKWARD = 0b00010
KEY_LEFT = 0b00100
KEY_RIGHT = 0b01000
KEY_FIRE = 0b10000


@dataclass(frozen=True, slots=True)
class DoomRun:
    """Outcome of one guest run under the DOOM contract."""

    exit_code: int
    fuel_used: int
    host_calls: tuple[str, ...]
    frames: tuple[bytes, ...]


class DoomBridge(RecordingBridge):
    """The DOOM host contract, recorded like every capability must be.

    The guest exports its linear memory under the standard name ``memory``,
    so a framebuffer blit reads the guest's own bytes; this wasmtime build
    passes no caller to host functions, so the runtime attaches the store
    and the instance to the bridge before the guest starts.
    """

    def __init__(self, keys: int = 0) -> None:
        super().__init__()
        self._keys = keys
        self._frames: list[bytes] = []
        self._start = time.monotonic()
        self._exit_code: int | None = None
        self._store: Store | None = None
        self._memory: Memory | None = None
        self._register()

    def set_keys(self, keys: int) -> None:
        """Set the key bitfield the guest reads at its next ``doom.input``."""
        self._keys = keys

    def exit_code(self) -> int | None:
        """The code the guest exited with, or None while it is running."""
        return self._exit_code

    def frames(self) -> tuple[bytes, ...]:
        """Every framebuffer the guest blitted, oldest first."""
        return tuple(self._frames)

    def attach(self, store: Store, instance: Instance) -> None:
        """Take the view of the guest memory the blits need."""
        self._store = store
        memory = instance.exports(store).get("memory")
        if isinstance(memory, Memory):
            self._memory = memory

    def _read_frame(self, ptr: int, length: int) -> bytes:
        if self._store is None or self._memory is None:
            raise SandboxError(
                "the guest must export its linear memory as 'memory' to blit a framebuffer",
                ptr=ptr,
                length=length,
            )
        return bytes(self._memory.read(self._store, ptr, ptr + length))

    def _register(self) -> None:
        self.register(f"{DOOM_MODULE}.input", FuncType([], [ValType.i32()]), self._input)
        self.register(
            f"{DOOM_MODULE}.framebuffer",
            FuncType([ValType.i32(), ValType.i32()], []),
            self._framebuffer,
        )
        self.register(f"{DOOM_MODULE}.now", FuncType([], [ValType.i64()]), self._now)
        self.register(f"{DOOM_MODULE}.exit", FuncType([ValType.i32()], []), self._exit)

    def _input(self) -> int:
        self.record(f"{DOOM_MODULE}.input")
        return self._keys

    def _framebuffer(self, ptr: int, length: int) -> None:
        self.record(f"{DOOM_MODULE}.framebuffer")
        self._frames.append(self._read_frame(ptr, length))

    def _now(self) -> int:
        self.record(f"{DOOM_MODULE}.now")
        return int((time.monotonic() - self._start) * 1000)

    def _exit(self, code: int) -> None:
        self.record(f"{DOOM_MODULE}.exit")
        self._exit_code = code
        raise Trap(f"doom exited with code {code}")


class SandboxRuntime:
    """Runs a guest module under the DOOM contract and the isolate quotas."""

    def __init__(self, limits: SandboxLimits | None = None) -> None:
        self._isolate = WasmIsolate(limits)

    def run(self, wasm: bytes, *, keys: int = 0) -> DoomRun:
        """Instantiate, run, and report. A guest that never exits stays a timeout."""
        bridge = DoomBridge(keys=keys)
        try:
            result = self._isolate.run(wasm, bridge=bridge, call="run", on_instance=bridge.attach)
        except SandboxTimeoutError as exc:
            code = bridge.exit_code()
            if code is None:
                raise
            fuel = exc.details.get("fuel_used")
            return DoomRun(
                exit_code=code,
                fuel_used=fuel if isinstance(fuel, int) else 0,
                host_calls=bridge.calls(),
                frames=bridge.frames(),
            )
        code = bridge.exit_code()
        return DoomRun(
            exit_code=code if code is not None else 0,
            fuel_used=result.fuel_used,
            host_calls=result.host_calls,
            frames=bridge.frames(),
        )
