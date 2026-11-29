"""The sandbox wired to the plane: a guest module meets its host capabilities.

The isolate itself is capability-agnostic (:mod:`kyrx.sandbox.isolate`). This
module is the seam where a real guest runs. The DOOM contract implemented
here is the one of the shipped ``doom.wasm`` module (see TODO.md, Easter
egg): ten custom imports — ``loading.*``, ``runtimeControl.*``, ``ui.*``,
``gameSaving.*``, ``console.*`` — and no WASI preopen, no filesystem, no
socket (D3, I8). Every capability is a host function we own, every call is
recorded, and the WAD data a guest receives is data the host chose to hand
it: the module carries the shareware WAD inside, and extra WADs are
provided in memory by the host, never read from the guest.

The save games live in the host's memory, keyed by save-game id: the guest
has no path to touch, only the numbers the host lets it use. The clock is
injectable, so a run can be driven deterministically. ``run_doom`` calls
``initGame`` once then ``tickGame`` a fixed number of times under one
shared fuel budget; a module that burns its fuel cannot be re-armed.

Not exposed as an MCP tool on purpose: the ten coordination tools are the
agent surface, arbitrary WASM execution is a developer surface, served by
``kyrx sandbox run`` and ``kyrx sandbox doom``.

The host-function bridge sits at the wasmtime FFI, which is dynamically
typed by the SDK (D18); the rest stays strictly typed.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from wasmtime import FuncType, Instance, Memory, Store, ValType

from kyrx.errors import SandboxError
from kyrx.sandbox.isolate import (
    HostBridge,
    RecordingBridge,
    SandboxLimits,
    SandboxResult,
    SandboxSession,
    WasmIsolate,
)

__all__ = ["DoomBridge", "DoomRun", "SandboxRuntime"]


@dataclass(frozen=True, slots=True)
class DoomRun:
    """Outcome of one DOOM run."""

    ticks: int
    fuel_used: int
    frame_count: int
    width: int
    height: int
    last_frame: bytes | None
    console_messages: tuple[str, ...]
    calls: Mapping[str, int]
    key_codes: Mapping[str, int]


class DoomBridge(RecordingBridge):
    """The shipped doom.wasm contract: loading, clock, ui, saves, console.

    The guest exports its linear memory under the standard name ``memory``
    and every string, WAD buffer or framebuffer lives in it: this wasmtime
    build passes no caller to host functions, so the runtime attaches the
    store and the instance to the bridge before the guest starts.
    """

    def __init__(
        self,
        *,
        wads: tuple[bytes, ...] = (),
        time_ms: Callable[[], int] | None = None,
        max_frames: int = 2,
    ) -> None:
        super().__init__()
        self._wads = wads
        self._time_ms = time_ms or _monotonic_ms_since(time.monotonic())
        self._saves: dict[int, bytes] = {}
        self._width = 0
        self._height = 0
        self._frames: list[bytes] = []
        self._max_frames = max_frames
        self._console: list[str] = []
        self._call_counts: dict[str, int] = {}
        self._store: Store | None = None
        self._memory: Memory | None = None
        self._register()

    def attach(self, store: Store, instance: Instance) -> None:
        """Take the view of the guest memory every buffer exchange needs."""
        self._store = store
        memory = instance.exports(store).get("memory")
        if isinstance(memory, Memory):
            self._memory = memory

    def console(self) -> tuple[str, ...]:
        """Every message the module reported, info and error alike."""
        return tuple(self._console)

    def call_counts(self) -> Mapping[str, int]:
        """How many times each host capability was called."""
        return dict(self._call_counts)

    def frames(self) -> tuple[bytes, ...]:
        """The last frames the module blitted (the head is the oldest)."""
        return tuple(self._frames)

    def dimensions(self) -> tuple[int, int]:
        """Framebuffer dimensions the module announced at init."""
        return self._width, self._height

    def saves(self) -> Mapping[int, bytes]:
        """The save games the module wrote, keyed by save-game id."""
        return dict(self._saves)

    def guest_memory(self, start: int, length: int) -> bytes:
        """Read the guest's own linear memory, for audits of an exchange."""
        return self._read(start, length)

    def _read(self, start: int, length: int) -> bytes:
        if self._store is None or self._memory is None:
            raise SandboxError(
                "the guest must export its linear memory as 'memory'",
                start=start,
                length=length,
            )
        return bytes(self._memory.read(self._store, start, start + length))

    def _write(self, data: bytes, start: int) -> None:
        if self._store is None or self._memory is None:
            raise SandboxError(
                "the guest must export its linear memory as 'memory'",
                start=start,
                length=len(data),
            )
        self._memory.write(self._store, data, start)

    def _register(self) -> None:
        i32, i64 = ValType.i32(), ValType.i64()
        for name, signature, function in (
            ("loading.onGameInit", FuncType([i32, i32], []), self._on_game_init),
            ("loading.wadSizes", FuncType([i32, i32], []), self._wad_sizes),
            ("loading.readWads", FuncType([i32, i32], []), self._read_wads),
            ("runtimeControl.timeInMilliseconds", FuncType([], [i64]), self._now),
            ("ui.drawFrame", FuncType([i32], []), self._draw_frame),
            ("gameSaving.sizeOfSaveGame", FuncType([i32], [i32]), self._save_size),
            ("gameSaving.readSaveGame", FuncType([i32, i32], [i32]), self._save_read),
            ("gameSaving.writeSaveGame", FuncType([i32, i32, i32], [i32]), self._save_write),
            ("console.onInfoMessage", FuncType([i32, i32], []), self._console_info),
            ("console.onErrorMessage", FuncType([i32, i32], []), self._console_error),
        ):
            self.register(name, signature, function)

    def _count(self, name: str) -> None:
        self.record(name)
        self._call_counts[name] = self._call_counts.get(name, 0) + 1

    def _on_game_init(self, width: int, height: int) -> None:
        self._count("loading.onGameInit")
        self._width = width
        self._height = height

    def _wad_sizes(self, wads_offset: int, total_offset: int) -> None:
        """Tell the module how many WADs the host hands over, and their size.

        Zero WADs means: load the shareware WAD the module carries inside.
        """
        self._count("loading.wadSizes")
        total = sum(len(wad) for wad in self._wads)
        self._write(int.to_bytes(len(self._wads), 4, "little", signed=True), wads_offset)
        self._write(int.to_bytes(total, 4, "little", signed=True), total_offset)

    def _read_wads(self, data_offset: int, lengths_offset: int) -> None:
        self._count("loading.readWads")
        cursor = data_offset
        for index, wad in enumerate(self._wads):
            self._write(wad, cursor)
            self._write(
                int.to_bytes(len(wad), 4, "little", signed=True),
                lengths_offset + 4 * index,
            )
            cursor += len(wad)

    def _now(self) -> int:
        self._count("runtimeControl.timeInMilliseconds")
        return self._time_ms()

    def _draw_frame(self, offset: int) -> None:
        self._count("ui.drawFrame")
        if self._width <= 0 or self._height <= 0:
            raise SandboxError("the module drew a frame before announcing its dimensions")
        size = self._width * self._height * 4
        frame = self._read(offset, size)
        if len(self._frames) >= self._max_frames:
            self._frames.pop(0)
        self._frames.append(frame)

    def _save_size(self, save_id: int) -> int:
        self._count("gameSaving.sizeOfSaveGame")
        return len(self._saves.get(save_id, b""))

    def _save_read(self, save_id: int, destination: int) -> int:
        self._count("gameSaving.readSaveGame")
        data = self._saves.get(save_id, b"")
        self._write(data, destination)
        return len(data)

    def _save_write(self, save_id: int, offset: int, length: int) -> int:
        self._count("gameSaving.writeSaveGame")
        self._saves[save_id] = self._read(offset, length)
        return length

    def _console_info(self, offset: int, length: int) -> None:
        self._count("console.onInfoMessage")
        self._console.append(self._read(offset, length).decode("utf-8", errors="replace"))

    def _console_error(self, offset: int, length: int) -> None:
        self._count("console.onErrorMessage")
        self._console.append(self._read(offset, length).decode("utf-8", errors="replace"))


def _monotonic_ms_since(start: float) -> Callable[[], int]:
    """A clock that counts milliseconds from a fixed start point."""

    def clock() -> int:
        return int((time.monotonic() - start) * 1000)

    return clock


class SandboxRuntime:
    """Runs guest modules under the isolate quotas."""

    def __init__(self, limits: SandboxLimits | None = None) -> None:
        self._isolate = WasmIsolate(limits)

    def session(
        self,
        wasm: bytes,
        *,
        bridge: HostBridge | None = None,
        on_instance: Callable[[Store, Instance], None] | None = None,
    ) -> SandboxSession:
        """Instantiate a module once; the host drives its exports."""
        return self._isolate.session(wasm, bridge=bridge, on_instance=on_instance)

    def run(
        self,
        wasm: bytes,
        *,
        call: str = "run",
        args: tuple[object, ...] = (),
        bridge: HostBridge | None = None,
        on_instance: Callable[[Store, Instance], None] | None = None,
    ) -> SandboxResult:
        """Instantiate, call one export once, and release the module."""
        return self._isolate.run(wasm, call=call, args=args, bridge=bridge, on_instance=on_instance)

    def run_doom(
        self,
        wasm: bytes,
        *,
        ticks: int = 35,
        wads: tuple[bytes, ...] = (),
        time_ms: Callable[[], int] | None = None,
        max_frames: int = 2,
        key_events: tuple[tuple[int, bool], ...] = (),
    ) -> DoomRun:
        """Start the game, tick it a fixed number of times, and report.

        One shared fuel budget covers the init, the keys and every tick: a
        module that burns it cannot be re-armed by calling another export.
        Key event ``i`` is delivered just before tick ``i``: ``(key, True)``
        presses it, ``(key, False)`` releases it, and the key codes come
        from the module's own ``KEY_*`` exports.
        """
        bridge = DoomBridge(wads=wads, time_ms=time_ms, max_frames=max_frames)
        session = self._isolate.session(wasm, bridge=bridge, on_instance=bridge.attach)
        try:
            session.call("initGame")
            key_codes = {
                name: session.global_value(name)
                for name in session.export_names()
                if name.startswith("KEY_")
            }
            for tick in range(ticks):
                if tick < len(key_events):
                    key, pressed = key_events[tick]
                    session.call("reportKeyDown" if pressed else "reportKeyUp", key)
                session.call("tickGame")
        finally:
            session.close()
        width, height = bridge.dimensions()
        frames = bridge.frames()
        return DoomRun(
            ticks=ticks,
            fuel_used=session.fuel_used(),
            frame_count=bridge.call_counts().get("ui.drawFrame", 0),
            width=width,
            height=height,
            last_frame=frames[-1] if frames else None,
            console_messages=bridge.console(),
            calls=bridge.call_counts(),
            key_codes=key_codes,
        )
