"""WASM execution isolate (I8).

The isolate runs a WebAssembly module with host functions as its only
capability: no filesystem, no sockets, no environment. A module that imports
anything else fails to instantiate, so network egress is structurally
impossible rather than merely forbidden.

The CPU budget is metered with wasmtime fuel, the memory budget with a store
limit, and the wall-clock budget with an epoch deadline driven by a watchdog
thread.

The host-function bridge is the only place where the module talks to the
outside. Its typing is delegated to the wasmtime SDK, which is dynamically
typed at that boundary; the rest of the package stays strictly typed.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from wasmtime import Config, Engine, Func, FuncType, Global, Instance, Linker, Module, Store, Trap

from kyrx.errors import SandboxError, SandboxTimeoutError

__all__ = [
    "HostBridge",
    "HostCapability",
    "RecordingBridge",
    "SandboxLimits",
    "SandboxResult",
    "SandboxSession",
    "WasmIsolate",
]

WATCHDOG_TICK_S = 0.01


@dataclass(frozen=True, slots=True)
class SandboxLimits:
    """The quotas of one node."""

    timeout_ms: int = 30_000
    memory_bytes: int = 64 * 1024 * 1024
    fuel: int = 200_000_000


@dataclass(frozen=True, slots=True)
class SandboxResult:
    """Outcome of a sandboxed execution."""

    result: object = None
    fuel_used: int = 0
    host_calls: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class HostCapability:
    """One function the sandboxed module may call."""

    name: str
    signature: FuncType
    function: Callable[..., object]


class HostBridge:
    """The capabilities a sandboxed module may call."""

    def capabilities(self) -> Mapping[str, HostCapability]:
        """Capabilities, keyed by ``module.name``."""
        raise NotImplementedError

    def calls(self) -> tuple[str, ...]:
        """Names of the host functions that were called."""
        raise NotImplementedError


@dataclass
class RecordingBridge(HostBridge):
    """A bridge that records every call it receives."""

    _capabilities: dict[str, HostCapability] = field(default_factory=dict)
    _calls: list[str] = field(default_factory=list)

    def register(
        self,
        name: str,
        signature: FuncType,
        function: Callable[..., object],
    ) -> None:
        """Expose a host function under ``module.name``."""
        self._capabilities[name] = HostCapability(
            name=name,
            signature=signature,
            function=function,
        )

    def capabilities(self) -> Mapping[str, HostCapability]:
        return dict(self._capabilities)

    def calls(self) -> tuple[str, ...]:
        return tuple(self._calls)

    def record(self, name: str) -> None:
        """Note that a host function was called."""
        self._calls.append(name)


class SandboxSession:
    """One instantiated module, metered: fuel, memory limit, epoch deadline.

    A session lets a host call several exports under the same store — the
    budgets are shared, so a module that burns its fuel on the first calls
    cannot be re-armed by calling another export. ``close`` stops the
    watchdog and releases the module.
    """

    def __init__(
        self,
        *,
        limits: SandboxLimits,
        engine: Engine,
        module_bytes: bytes,
        bridge: HostBridge | None,
        on_instance: Callable[[Store, Instance], None] | None,
    ) -> None:
        self._limits = limits
        self._fuel = limits.fuel
        store = Store(engine)
        store.set_fuel(limits.fuel)
        store.set_limits(memory_size=limits.memory_bytes)
        store.set_epoch_deadline(max(1, int(limits.timeout_ms / 1000 / WATCHDOG_TICK_S)))
        self._store = store

        linker = Linker(engine)
        if bridge is not None:
            for name, capability in bridge.capabilities().items():
                module_name, _, function_name = name.partition(".")
                linker.define_func(
                    module_name,
                    function_name,
                    capability.signature,
                    capability.function,
                )
        self._bridge = bridge

        self._stop = threading.Event()
        watchdog = threading.Thread(target=_tick, args=(engine, self._stop), daemon=True)
        watchdog.start()
        try:
            module = Module(engine, module_bytes)
            self._instance = linker.instantiate(store, module)
        except Exception:
            self._stop.set()
            raise
        if on_instance is not None:
            on_instance(store, self._instance)

    def call(self, name: str, *args: object) -> object:
        """Call one exported function under the shared budgets."""
        exports = self._instance.exports(self._store)
        target = exports[name]
        if not isinstance(target, Func):
            raise SandboxError(f"export {name!r} is not a function")
        try:
            return target(self._store, *args)
        except Trap as exc:
            raise self._timeout(exc) from exc

    def global_value(self, name: str) -> int:
        """Read one exported immutable global (DOOM's key constants)."""
        target = self._instance.exports(self._store)[name]
        if not isinstance(target, Global):
            raise SandboxError(f"export {name!r} is not a global")
        return int(target.value(self._store))

    def export_names(self) -> tuple[str, ...]:
        """The module's export names, for introspection by the host."""
        return tuple(self._instance.exports(self._store))

    def fuel_used(self) -> int:
        """Fuel burned so far in this session."""
        try:
            return self._fuel - self._store.get_fuel()
        except Exception:
            return self._fuel

    def host_calls(self) -> tuple[str, ...]:
        """Every host function the module called so far."""
        return self._bridge.calls() if self._bridge is not None else ()

    def close(self) -> None:
        """Stop the watchdog. The session is unusable afterwards."""
        self._stop.set()

    def _timeout(self, trap: Trap) -> SandboxTimeoutError:
        try:
            fuel_used = self._fuel - self._store.get_fuel()
        except Exception:
            fuel_used = self._fuel
        return SandboxTimeoutError(
            f"the sandbox stopped the module: {trap}",
            fuel=self._limits.fuel,
            timeout_ms=self._limits.timeout_ms,
            fuel_used=fuel_used,
        )


class WasmIsolate:
    """Runs a WASM module under fuel, memory and deadline quotas."""

    def __init__(self, limits: SandboxLimits | None = None) -> None:
        self._limits = limits or SandboxLimits()
        config = Config()
        config.consume_fuel = True
        config.epoch_interruption = True
        self._engine = Engine(config)

    @property
    def limits(self) -> SandboxLimits:
        return self._limits

    def session(
        self,
        module_bytes: bytes,
        *,
        bridge: HostBridge | None = None,
        on_instance: Callable[[Store, Instance], None] | None = None,
    ) -> SandboxSession:
        """Instantiate a module once; the caller drives its exports.

        ``on_instance`` runs once the module is instantiated and before the
        first export call: it is how a bridge gets a view of the guest
        memory (this wasmtime build passes no caller to host functions).
        """
        try:
            return SandboxSession(
                limits=self._limits,
                engine=self._engine,
                module_bytes=module_bytes,
                bridge=bridge,
                on_instance=on_instance,
            )
        except SandboxError:
            raise
        except Exception as exc:
            raise SandboxError(f"the sandbox refused the module: {exc}") from exc

    def run(
        self,
        module_bytes: bytes,
        *,
        bridge: HostBridge | None = None,
        call: str | None = None,
        args: tuple[object, ...] = (),
        on_instance: Callable[[Store, Instance], None] | None = None,
    ) -> SandboxResult:
        """Instantiate, call one export once, and release the module."""
        session = self.session(module_bytes, bridge=bridge, on_instance=on_instance)
        try:
            result: object = session.call(call, *args) if call is not None else None
            return SandboxResult(
                result=result,
                fuel_used=session.fuel_used(),
                host_calls=session.host_calls(),
            )
        except SandboxTimeoutError:
            raise
        finally:
            session.close()


def _tick(engine: Engine, stop: threading.Event) -> None:
    while not stop.wait(WATCHDOG_TICK_S):
        engine.increment_epoch()
