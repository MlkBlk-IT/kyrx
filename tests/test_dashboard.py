"""The local dashboard: payload, routes, and the loopback-only Host check."""

from __future__ import annotations

import http.client
import json
import re
from collections.abc import Iterator
from http.server import ThreadingHTTPServer

import pytest

from kyrx import __version__
from kyrx.config import Settings
from kyrx.dashboard import dashboard_url, make_server, probe, snapshot, start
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
