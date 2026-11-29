"""Local read-only dashboard: one HTML page and two JSON endpoints over the data directory.

It binds to 127.0.0.1 only, exposes no write route and no secret. A request whose
``Host`` header is not this server's loopback address is refused, which closes
DNS rebinding from a web page. The page is served with a per-request CSP nonce.

A background sampler thread appends one snapshot every ``SAMPLE_INTERVAL`` seconds
to an in-memory ring buffer (``HISTORY_LEN`` points) so the page can draw live
sparklines for calls, cache hit rate and tool-call throughput without the client
having to reconstruct a time series from single snapshots itself.
"""

from __future__ import annotations

import contextlib
import json
import secrets
import sys
import threading
import time
import urllib.request
import webbrowser
from collections import deque
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import cast

from kyrx import __version__
from kyrx.config import Settings
from kyrx.economy.ledger import TokenLedger

HOST = "127.0.0.1"
DEFAULT_PORT = 8766
SAMPLE_INTERVAL = 2.0
HISTORY_LEN = 60
_PAGE = Path(__file__).resolve().parent / "static" / "dashboard.html"


def dashboard_url(port: int = DEFAULT_PORT) -> str:
    """The address of the dashboard."""
    return f"http://{HOST}:{port}/"


def _count_lines(path: Path) -> int:
    with contextlib.suppress(OSError), path.open("rb") as handle:
        return sum(chunk.count(b"\n") for chunk in iter(lambda: handle.read(1 << 20), b""))
    return 0


def _dir_stats(path: Path) -> tuple[int, int]:
    count = size = 0
    with contextlib.suppress(OSError):
        for item in path.rglob("*"):
            if item.is_file():
                count += 1
                size += item.stat().st_size
    return count, size


def _file_state(path: Path) -> tuple[int, int]:
    """(mtime, size) of a file, or (-1, -1) when it does not exist."""
    try:
        stat = path.stat()
        return (stat.st_mtime_ns, stat.st_size)
    except OSError:
        return (-1, -1)


def _entry_count(path: Path) -> int:
    """Number of entries in a directory, 0 when it cannot be read."""
    with contextlib.suppress(OSError):
        return sum(1 for _ in path.iterdir())
    return 0


class _SamplerCache:
    """Mtime-keyed cache of the metrics the sampler recomputes every 2 s.

    The journal and the audit file are re-counted only when their (mtime,
    size) changed; the blob tree only when one of its directories changed —
    directory mtime plus entry count, since an mtime update can lag on
    Windows. Blobs are content-addressed and immutable, so a directory
    state is enough: an added, replaced or collected blob changes its
    directory.
    """

    def __init__(self) -> None:
        self._files: dict[Path, tuple[tuple[int, int], int]] = {}
        self._dirs: dict[Path, tuple[tuple[tuple[str, int, int, int], ...], tuple[int, int]]] = {}

    def line_count(self, path: Path) -> int:
        state = _file_state(path)
        cached = self._files.get(path)
        if cached is not None and cached[0] == state:
            return cached[1]
        count = _count_lines(path)
        self._files[path] = (state, count)
        return count

    def dir_stats(self, path: Path) -> tuple[int, int]:
        states: tuple[tuple[str, int, int, int], ...] = (
            (path.name, *_file_state(path), _entry_count(path)),
        )
        with contextlib.suppress(OSError):
            for child in path.iterdir():
                if child.is_dir():
                    states += ((child.name, *_file_state(child), _entry_count(child)),)
        state = states
        cached = self._dirs.get(path)
        if cached is not None and cached[0] == state:
            return cached[1]
        stats = _dir_stats(path)
        self._dirs[path] = (state, stats)
        return stats


def snapshot(settings: Settings, cache: _SamplerCache | None = None) -> dict[str, object]:
    """Everything the page shows, read from the data directory.

    With a cache, the journal/audit line counts and the blob tree metrics
    are reused while the files and directories stay untouched.
    """
    if cache is None:
        blobs, blob_bytes = _dir_stats(settings.blob_dir)
        journal_entries = _count_lines(settings.journal_path)
        audit_records = _count_lines(settings.audit_path)
    else:
        blobs, blob_bytes = cache.dir_stats(settings.blob_dir)
        journal_entries = cache.line_count(settings.journal_path)
        audit_records = cache.line_count(settings.audit_path)
    return {
        "app": "kyrx",
        "version": __version__,
        "dataDir": str(settings.data_dir.resolve()),
        "mode": settings.effective_mode,
        "transport": settings.transport,
        "economy": TokenLedger.load(settings.economy_path).snapshot().to_dict(),
        "journalEntries": journal_entries,
        "auditRecords": audit_records,
        "blobs": blobs,
        "blobBytes": blob_bytes,
    }


def _economy_snapshot(settings: Settings) -> dict[str, object]:
    """The economy section alone, for the 2 s sampler (no disk metrics)."""
    return TokenLedger.load(settings.economy_path).snapshot().to_dict()


class _History:
    """Fixed-length ring buffer of (timestamp, calls, cacheHits, cacheMisses)."""

    def __init__(self, maxlen: int) -> None:
        self._points: deque[dict[str, float]] = deque(maxlen=maxlen)
        self._lock = threading.Lock()

    def append(self, economy: dict[str, object]) -> None:
        point = {
            "t": time.time(),
            "calls": float(cast("int", economy.get("calls", 0))),
            "cacheHits": float(cast("int", economy.get("cacheHits", 0))),
            "cacheMisses": float(cast("int", economy.get("cacheMisses", 0))),
        }
        with self._lock:
            self._points.append(point)

    def to_list(self) -> list[dict[str, float]]:
        with self._lock:
            return list(self._points)


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, settings: Settings, port: int) -> None:
        # Everything is in place before the bind: a failed bind calls
        # server_close, and a half-initialised server must still close.
        self.settings = settings
        self.cache = _SamplerCache()
        self.history = _History(HISTORY_LEN)
        self._stop = threading.Event()
        self._sampler = threading.Thread(
            target=self._sample_loop, name="kyrx-dashboard-sampler", daemon=True
        )
        super().__init__((HOST, port), _Handler)
        self._sampler.start()

    def _sample_loop(self) -> None:
        while not self._stop.wait(SAMPLE_INTERVAL):
            with contextlib.suppress(OSError, ValueError):
                self.history.append(_economy_snapshot(self.settings))

    def server_close(self) -> None:
        self._stop.set()
        super().server_close()


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: ARG002
        return

    def _send(
        self, status: HTTPStatus, body: bytes, content_type: str, csp: str | None = None
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if csp is not None:
            self.send_header("Content-Security-Policy", csp)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        server = cast("_Server", self.server)
        allowed = {f"{HOST}:{server.server_port}", f"localhost:{server.server_port}"}
        if self.headers.get("Host", "") not in allowed:
            self._send(HTTPStatus.FORBIDDEN, b"forbidden", "text/plain; charset=utf-8")
            return
        route = self.path.split("?", 1)[0]
        if route == "/api/state":
            try:
                body = json.dumps(snapshot(server.settings, cache=server.cache)).encode()
            except (OSError, ValueError) as exc:
                error = json.dumps({"error": type(exc).__name__}).encode()
                self._send(HTTPStatus.INTERNAL_SERVER_ERROR, error, "application/json")
                return
            self._send(HTTPStatus.OK, body, "application/json")
        elif route == "/api/history":
            payload = {"points": server.history.to_list(), "intervalSec": SAMPLE_INTERVAL}
            body = json.dumps(payload).encode()
            self._send(HTTPStatus.OK, body, "application/json")
        elif route == "/":
            nonce = secrets.token_urlsafe(16)
            page = _PAGE.read_text(encoding="utf-8").replace("__NONCE__", nonce)
            csp = (
                f"default-src 'none'; style-src 'nonce-{nonce}'; script-src 'nonce-{nonce}'; "
                "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'"
            )
            self._send(HTTPStatus.OK, page.encode(), "text/html; charset=utf-8", csp)
        else:
            self._send(HTTPStatus.NOT_FOUND, b"not found", "text/plain; charset=utf-8")


def make_server(settings: Settings, port: int = DEFAULT_PORT) -> ThreadingHTTPServer:
    """A dashboard server bound to loopback. ``port=0`` picks a free port."""
    return _Server(settings, port)


def start(server: ThreadingHTTPServer) -> threading.Thread:
    """Serve in a daemon thread."""
    thread = threading.Thread(target=server.serve_forever, name="kyrx-dashboard", daemon=True)
    thread.start()
    return thread


def probe(port: int = DEFAULT_PORT, timeout: float = 0.6) -> bool:
    """True when a KYRX dashboard already answers on ``port``."""
    try:
        with urllib.request.urlopen(f"http://{HOST}:{port}/api/state", timeout=timeout) as response:
            payload = json.load(response)
    except (OSError, ValueError):
        return False
    return isinstance(payload, dict) and payload.get("app") == "kyrx"


def run(settings: Settings, port: int = DEFAULT_PORT, *, open_browser: bool = True) -> int:
    """Serve the dashboard in the foreground (``kyrx dashboard``)."""
    if probe(port):
        if open_browser:
            webbrowser.open(dashboard_url(port))
        return 0
    try:
        server = make_server(settings, port)
    except OSError as exc:
        print(f"kyrx dashboard: port {port} is not available ({exc})", file=sys.stderr)
        return 2
    print(f"KYRX dashboard: {dashboard_url(port)}  (Ctrl+C to stop)")
    if open_browser:
        webbrowser.open(dashboard_url(port))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0
