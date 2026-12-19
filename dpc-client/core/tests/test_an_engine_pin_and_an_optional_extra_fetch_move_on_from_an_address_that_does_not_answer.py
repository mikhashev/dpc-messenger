"""An engine pin download and an optional extra's size probe do not wait a minute on an address that does not answer.

Both opened their request with plain urllib, which tries a host's addresses one by one with the whole
timeout (2026-12-18: 338 s for a 959-byte file against 6.8 s). They now go through
`music_model_fetcher.urlopen`, whose `_connect` alternates the families and gives each address a short connect
timeout (A-ENGINE-PIN-OR-OPTIONAL-EXTRA-FETCH-STILL-WAITS-A-MINUTE-ON-AN-ADDRESS-THAT-DOES-NOT-ANSWER).
"""

import hashlib
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from dpc_client_core.managers import local_engine_pin_fetcher as pin
from dpc_client_core.managers import music_model_fetcher as mmf
from dpc_client_core.managers import optional_extra_fetcher as extra

BODY = b"the pinned bytes" * 100


@pytest.fixture
def server(monkeypatch):
    for name in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    seen = {"head": [], "agents": []}

    class Handler(BaseHTTPRequestHandler):
        def _answer(self, with_body):
            if self.path == "/missing":
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(BODY)))
            self.end_headers()
            if with_body:
                self.wfile.write(BODY)

        def do_GET(self):
            self._answer(True)

        def do_HEAD(self):
            seen["head"].append(self.path)
            seen["agents"].append(self.headers.get("User-Agent"))
            self._answer(False)

        def log_message(self, *a):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    used = []
    real = mmf._connect
    monkeypatch.setattr(mmf, "_connect", lambda *a, **k: used.append(a[0]) or real(*a, **k))
    seen["used"] = used
    seen["base"] = f"http://127.0.0.1:{httpd.server_address[1]}"
    yield seen
    httpd.shutdown()


class TestTheEnginePinDownload:
    def test_it_connects_through_the_music_fetchers_connect_and_still_verifies(self, server, tmp_path):
        asset = {"name": "x.bin", "sha256": hashlib.sha256(BODY).hexdigest(), "size": len(BODY)}
        dest = tmp_path / "x.bin"
        got = []
        pin.download_asset(f"{server['base']}/x.bin", asset, dest, lambda done, total: got.append((done, total)))
        assert dest.read_bytes() == BODY
        assert got[-1] == (len(BODY), len(BODY))
        assert server["used"] == [("127.0.0.1", int(server["base"].rsplit(":", 1)[1]))]
        assert not list(tmp_path.glob("*.part"))

    def test_a_wrong_hash_still_leaves_nothing(self, server, tmp_path):
        asset = {"name": "x.bin", "sha256": hashlib.sha256(b"other").hexdigest(), "size": len(BODY)}
        dest = tmp_path / "x.bin"
        with pytest.raises(ValueError, match="sha256 mismatch"):
            pin.download_asset(f"{server['base']}/x.bin", asset, dest, None)
        assert not dest.exists() and not list(tmp_path.glob("*.part"))
        assert len(server["used"]) == 1

    def test_a_refusing_server_fails_and_leaves_nothing(self, server, tmp_path):
        asset = {"name": "x.bin", "sha256": "0" * 64, "size": 1}
        with pytest.raises(Exception):
            pin.download_asset(f"{server['base']}/missing", asset, tmp_path / "x.bin", None)
        assert not list(tmp_path.glob("*"))


class TestTheOptionalExtrasSizeProbe:
    def test_it_goes_through_the_music_fetchers_connect_with_a_head_and_the_agent(self, server):
        assert extra.head_bytes(f"{server['base']}/wheel.whl") == len(BODY)
        assert server["head"] == ["/wheel.whl"] and server["agents"] == ["dpc-client"]
        assert len(server["used"]) == 1

    def test_a_refusal_is_no_size(self, server):
        assert extra.head_bytes(f"{server['base']}/missing") is None

    def test_a_dead_address_is_no_size_and_not_an_error(self, monkeypatch):
        def boom(*a, **k):
            raise OSError("no route")

        monkeypatch.setattr(mmf, "_connect", boom)
        assert extra.head_bytes("http://127.0.0.1:9/x") is None
