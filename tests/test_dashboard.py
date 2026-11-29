"""The local dashboard: payload, routes, and the loopback-only Host check."""

from __future__ import annotations

import http.client
import json
import re
import socket
import time
from collections.abc import Iterator
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from kyrx import __version__
from kyrx.config import Settings
from kyrx.dashboard import (
    _SamplerCache,
    dashboard_url,
    make_server,
    probe,
    run,
    snapshot,
    start,
)
from kyrx.economy.ledger import TokenLedger


@pytest.fixture
def served(settings: Settings) -> Iterator[ThreadingHTTPServer]:
    server = make_server(settings, 0)
    start(server)
    yield server
    server.shutdown()
    server.server_close()


def _get(
    server: ThreadingHTTPServer, path: str, host: str | None = None
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
    headers = {"Host": host} if host is not None else {}
    conn.request("GET", path, headers=headers)
    response = conn.getresponse()
    body = response.read()
    result = (response.status, {k.lower(): v for k, v in response.getheaders()}, body)
    conn.close()
    return result


def test_snapshot_on_an_empty_data_dir(settings: Settings) -> None:
    payload = snapshot(settings)
    assert payload["app"] == "kyrx"
    assert payload["version"] == __version__
    assert payload["journalEntries"] == 0
    assert payload["auditRecords"] == 0
    assert payload["blobs"] == 0
    assert isinstance(payload["economy"], dict)
    assert payload["economy"]["calls"] == 0


def test_snapshot_reads_the_ledger_and_the_files(settings: Settings) -> None:
    settings.data_dir.mkdir(parents=True)
    settings.journal_path.write_text("{}\n{}\n{}\n", encoding="utf-8")
    settings.blob_dir.mkdir()
    (settings.blob_dir / "ab").write_bytes(b"x" * 10)
    ledger = TokenLedger(path=settings.economy_path)
    ledger.record("claim", served=40, avoided=160)
    ledger.flush()

    payload = snapshot(settings)
    assert payload["journalEntries"] == 3
    assert payload["blobs"] == 1
    assert payload["blobBytes"] == 10
    economy = payload["economy"]
    assert isinstance(economy, dict)
    assert economy["calls"] == 1
    assert economy["tokensAvoided"] == 160


def test_state_endpoint_is_json(served: ThreadingHTTPServer) -> None:
    status, headers, body = _get(served, "/api/state")
    assert status == 200
    assert headers["content-type"] == "application/json"
    assert headers["cache-control"] == "no-store"
    assert json.loads(body)["app"] == "kyrx"


def test_page_is_served_with_a_nonce_and_a_strict_csp(served: ThreadingHTTPServer) -> None:
    status, headers, body = _get(served, "/")
    assert status == 200
    html = body.decode()
    csp = headers["content-security-policy"]
    nonce = csp.split("script-src 'nonce-")[1].split("'")[0]
    assert f'<script nonce="{nonce}">' in html
    assert "__NONCE__" not in html
    assert "default-src 'none'" in csp
    # no remote resource is loaded (a plain outbound <a href> link is allowed)
    remote = r"https?://"
    patterns = (
        rf"""(?:src|srcset|data)=["']?{remote}""",
        rf"<link[^>]+{remote}",
        rf"""url\(\s*["']?{remote}""",
        rf"""@import\s+["']?{remote}""",
    )
    assert not any(re.search(p, html) for p in patterns)


def test_nonce_changes_per_request(served: ThreadingHTTPServer) -> None:
    first = _get(served, "/")[1]["content-security-policy"]
    second = _get(served, "/")[1]["content-security-policy"]
    assert first != second


def test_unknown_route_is_404(served: ThreadingHTTPServer) -> None:
    assert _get(served, "/nope")[0] == 404


@pytest.mark.parametrize("host", ["evil.example", "evil.example:80", "127.0.0.1:1"])
def test_foreign_host_header_is_refused(served: ThreadingHTTPServer, host: str) -> None:
    assert _get(served, "/api/state", host=host)[0] == 403
    assert _get(served, "/", host=host)[0] == 403


def test_localhost_host_header_is_accepted(served: ThreadingHTTPServer) -> None:
    host = f"localhost:{served.server_port}"
    assert _get(served, "/api/state", host=host)[0] == 200


def test_server_binds_loopback_only(served: ThreadingHTTPServer) -> None:
    assert served.server_address[0] == "127.0.0.1"


def test_probe_recognises_a_kyrx_dashboard_and_nothing_else(served: ThreadingHTTPServer) -> None:
    assert probe(served.server_port) is True
    served.shutdown()
    served.server_close()
    assert probe(served.server_port) is False


def test_dashboard_url() -> None:
    assert dashboard_url(8766) == "http://127.0.0.1:8766/"


# ------------------------------------------------------------------ sampler


def test_the_cache_recounts_a_file_only_when_it_changes(settings: Settings) -> None:
    cache = _SamplerCache()
    assert cache.line_count(settings.journal_path) == 0  # absent file
    settings.data_dir.mkdir(parents=True)
    settings.journal_path.write_text("{}\n{}\n", encoding="utf-8")
    assert cache.line_count(settings.journal_path) == 2

    with settings.journal_path.open("a", encoding="utf-8") as handle:
        handle.write("{}\n")
    assert cache.line_count(settings.journal_path) == 3
    assert cache.line_count(settings.journal_path) == 3  # untouched: served from the cache


def test_the_cache_restats_the_blob_tree_only_when_a_directory_changes(
    settings: Settings,
) -> None:
    cache = _SamplerCache()
    assert cache.dir_stats(settings.blob_dir) == (0, 0)
    settings.blob_dir.mkdir(parents=True)
    prefix = settings.blob_dir / "ab"
    prefix.mkdir()
    (prefix / ("a" * 62)).write_bytes(b"x" * 7)
    assert cache.dir_stats(settings.blob_dir) == (1, 7)

    (prefix / ("b" * 62)).write_bytes(b"y" * 3)  # a blob lands in an existing prefix
    assert cache.dir_stats(settings.blob_dir) == (2, 10)

    (prefix / ("a" * 62)).unlink()  # a blob is collected
    assert cache.dir_stats(settings.blob_dir) == (1, 3)


def test_snapshot_through_the_cache_matches_the_uncached_one(settings: Settings) -> None:
    settings.data_dir.mkdir(parents=True)
    settings.journal_path.write_text("{}\n", encoding="utf-8")

    assert snapshot(settings, cache=_SamplerCache()) == snapshot(settings)


def test_the_sampler_appends_history_points_and_the_history_serves_them(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("kyrx.dashboard.SAMPLE_INTERVAL", 0.05)
    server = make_server(settings, 0)
    start(server)
    try:
        time.sleep(0.3)
        status, _, body = _get(server, "/api/history")
        payload = json.loads(body)
        assert status == 200
        assert payload["intervalSec"] == 0.05
        assert len(payload["points"]) >= 2
        assert payload["points"][-1]["t"] > payload["points"][0]["t"]
    finally:
        server.shutdown()
        server.server_close()


def test_a_broken_snapshot_answers_500(
    served: ThreadingHTTPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_args: object, **_kwargs: object) -> dict[str, object]:
        raise ValueError("broken snapshot")

    monkeypatch.setattr("kyrx.dashboard.snapshot", broken)

    status, _, body = _get(served, "/api/state")
    assert status == 500
    assert json.loads(body) == {"error": "ValueError"}


# --------------------------------------------------------------- foreground


def test_run_opens_the_running_dashboard_without_a_second_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[str] = []

    def open_browser(url: str) -> None:
        opened.append(url)

    monkeypatch.setattr("kyrx.dashboard.probe", lambda _port, _timeout=0.6: True)
    monkeypatch.setattr("kyrx.dashboard.webbrowser", SimpleNamespace(open=open_browser))

    assert run(Settings(data_dir=tmp_path / "var")) == 0
    assert opened == [dashboard_url(8766)]


def test_run_reports_a_port_it_cannot_bind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("kyrx.dashboard.probe", lambda _port, _timeout=0.6: False)
    monkeypatch.setattr("kyrx.dashboard.webbrowser", SimpleNamespace(open=lambda _url: None))
    with closing(socket.socket()) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        port = int(sock.getsockname()[1])

        assert run(Settings(data_dir=tmp_path / "var"), port) == 2


def test_run_serves_until_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Interrupted:
        def serve_forever(self) -> None:
            raise KeyboardInterrupt

        def server_close(self) -> None:
            return

    monkeypatch.setattr("kyrx.dashboard.probe", lambda _port, _timeout=0.6: False)
    monkeypatch.setattr("kyrx.dashboard.make_server", lambda _settings, _port: _Interrupted())
    monkeypatch.setattr("kyrx.dashboard.webbrowser", SimpleNamespace(open=lambda _url: None))

    assert run(Settings(data_dir=tmp_path / "var")) == 0
