"""A music model file fetch does not wait minutes on an address that takes the SYN and never answers.

On 2026-12-18 the YuE2 3B package spent 23 of its 36 minutes waiting: urllib's `socket.create_connection` tried
each IPv6 address of the CDN with the whole 60 s read timeout before any IPv4 one, once per file, so a 959-byte
file took 5.6 min. `music_model_fetcher._connect` alternates the families, gives each address
`_CONNECT_TIMEOUT_S` to accept, keeps the read timeout for the transfer, and tries first the family that
answered that host last (A-MODEL-FILE-FETCH-WAITS-A-MINUTE-ON-EVERY-ADDRESS-THAT-DOES-NOT-ANSWER-BEFORE-TRYING-THE-NEXT).
"""

import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from dpc_client_core.managers import music_model_fetcher as mmf

V6, V4 = socket.AF_INET6, socket.AF_INET


def _info(family, host):
    return (family, socket.SOCK_STREAM, 6, "", (host, 443) if family == V4 else (host, 443, 0, 0))


@pytest.fixture(autouse=True)
def _fresh_memory(monkeypatch):
    monkeypatch.setattr(mmf, "_family_that_answered", {})


class FakeSocket:
    """Connects to any address not in `dead`; a dead one times out, as a dropped SYN does."""
    made = []

    def __init__(self, family, kind, proto, dead):
        self.family, self.dead, self.timeouts, self.closed, self.peer = family, dead, [], False, None
        FakeSocket.made.append(self)

    def settimeout(self, value):
        self.timeouts.append(value)

    def bind(self, address):
        pass

    def connect(self, sockaddr):
        self.peer = sockaddr[0]
        if sockaddr[0] in self.dead:
            raise socket.timeout("timed out")

    def close(self):
        self.closed = True


def _world(monkeypatch, infos, dead):
    FakeSocket.made = []
    monkeypatch.setattr(mmf.socket, "getaddrinfo", lambda host, port, *a: list(infos))
    monkeypatch.setattr(mmf.socket, "socket", lambda family, kind, proto: FakeSocket(family, kind, proto, dead))


class TestTheOrder:
    def test_the_families_alternate(self, monkeypatch):
        _world(monkeypatch, [_info(V6, "a6"), _info(V6, "b6"), _info(V4, "a4"), _info(V4, "b4"), _info(V4, "c4")], ())
        assert [i[4][0] for i in mmf._addresses("cdn", 443)] == ["a6", "a4", "b6", "b4", "c4"]

    def test_the_family_that_answered_the_host_last_goes_first(self, monkeypatch):
        _world(monkeypatch, [_info(V6, "a6"), _info(V4, "a4")], ())
        mmf._family_that_answered["cdn"] = V4
        assert [i[4][0] for i in mmf._addresses("cdn", 443)] == ["a4", "a6"]
        # Another host keeps the resolver's order.
        assert [i[4][0] for i in mmf._addresses("other", 443)] == ["a6", "a4"]

    def test_one_family_only_is_kept_as_it_came(self, monkeypatch):
        _world(monkeypatch, [_info(V4, "a4"), _info(V4, "b4")], ())
        assert [i[4][0] for i in mmf._addresses("cdn", 443)] == ["a4", "b4"]


class TestTheConnect:
    def test_a_dead_ipv6_costs_one_short_connect_timeout_then_ipv4_answers(self, monkeypatch):
        _world(monkeypatch, [_info(V6, "a6"), _info(V6, "b6"), _info(V4, "a4")], dead={"a6", "b6"})
        sock = mmf._connect(("cdn", 443), timeout=60)
        assert sock.peer == "a4"
        dead, live = FakeSocket.made[0], FakeSocket.made[1]
        assert dead.peer == "a6" and dead.closed and dead.timeouts == [mmf._CONNECT_TIMEOUT_S]
        # The second IPv6 address is never tried: IPv4 came next and answered.
        assert len(FakeSocket.made) == 2
        # Connected with the short timeout, then the transfer gets the caller's read timeout.
        assert live.timeouts == [mmf._CONNECT_TIMEOUT_S, 60]
        assert mmf._family_that_answered == {"cdn": V4}

    def test_the_next_connection_to_that_host_starts_with_ipv4(self, monkeypatch):
        _world(monkeypatch, [_info(V6, "a6"), _info(V4, "a4")], dead={"a6"})
        mmf._connect(("cdn", 443), timeout=60)
        FakeSocket.made = []
        assert mmf._connect(("cdn", 443), timeout=60).peer == "a4"
        assert [s.peer for s in FakeSocket.made] == ["a4"]

    def test_a_working_ipv6_is_used_and_remembered(self, monkeypatch):
        _world(monkeypatch, [_info(V6, "a6"), _info(V4, "a4")], dead=())
        assert mmf._connect(("cdn", 443), timeout=60).peer == "a6"
        assert mmf._family_that_answered == {"cdn": V6}

    def test_no_timeout_given_means_none_for_the_transfer(self, monkeypatch):
        _world(monkeypatch, [_info(V4, "a4")], dead=())
        sock = mmf._connect(("cdn", 443))
        assert sock.timeouts == [mmf._CONNECT_TIMEOUT_S, None]

    def test_every_address_dead_raises_the_last_error(self, monkeypatch):
        _world(monkeypatch, [_info(V6, "a6"), _info(V4, "a4")], dead={"a6", "a4"})
        with pytest.raises(socket.timeout):
            mmf._connect(("cdn", 443), timeout=60)
        assert all(s.closed for s in FakeSocket.made) and "cdn" not in mmf._family_that_answered

    def test_no_address_at_all_raises(self, monkeypatch):
        _world(monkeypatch, [], dead=())
        with pytest.raises(OSError, match="no address found for cdn"):
            mmf._connect(("cdn", 443), timeout=60)


class TestThroughUrllib:
    def test_a_real_request_goes_through_the_connect_and_follows_a_redirect(self, monkeypatch):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/moved":
                    self.send_response(302)
                    self.send_header("Location", "/file")
                    self.end_headers()
                    return
                body = b"payload"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        used = []
        real = mmf._connect
        monkeypatch.setattr(mmf, "_connect", lambda *a, **k: used.append(a[0]) or real(*a, **k))
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}/moved"
            with mmf.urlopen(mmf.urllib.request.Request(url), timeout=10) as resp:
                assert resp.read() == b"payload"
        finally:
            server.shutdown()
        # Both the redirect and the file went through it.
        assert len(used) == 2 and all(host == "127.0.0.1" for host, _ in used)
