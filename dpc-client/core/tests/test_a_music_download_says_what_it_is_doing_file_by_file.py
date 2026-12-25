"""A music download says what it is doing, not only how many bytes: the notice read «Downloading…» for three
minutes on 2026-12-18 while no byte had arrived.

`fetch_file` reports its stage (`verifying` a .part it continues, `connecting` / `retrying` with the host and
the try, `receiving`); a set's `download` adds the file and its place among those fetched now; the service's
reporter sends that beside the counts at once (`detail`), keeps it on later reports, and puts it in the status.
A download that states none sends the event as before. Mike's call, team chat 751, with Anti's points in 750.
"""

import asyncio
import hashlib
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from dpc_client_core import model_download_service as mds
from dpc_client_core.managers import music_model_fetcher as mmf

REPO, REV = "Test/Music-GGUF", "0123456789abcdef0123456789abcdef01234567"


class _Site:
    def __init__(self):
        self.files, self.cut_once = {}, {}


def _handler(site):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            name = self.path.split(f"/{REV}/", 1)[1]
            data = site.files[name]
            rng = self.headers.get("Range")
            start = int(rng[6:].split("-", 1)[0]) if rng else 0
            if rng:
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
            else:
                self.send_response(200)
            body = data[start:]
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if site.cut_once.pop(name, None) is not None:
                self.wfile.write(body[:3])
                self.wfile.flush()
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            self.wfile.write(body)

    return Handler


@pytest.fixture
def site(monkeypatch):
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    s = _Site()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(s))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(mmf, "HF_BASE", f"http://127.0.0.1:{server.server_address[1]}")
    monkeypatch.setattr(mmf, "_RETRY_PAUSE_S", 0)
    yield s
    server.shutdown()
    server.server_close()


def _pin(site, name, data):
    site.files[name] = data
    return mmf.PinnedFile(REPO, REV, name, name, len(data), hashlib.sha256(data).hexdigest(), "x")


def _stages(calls):
    return [c[0] for c in calls]


class TestOneFile:
    def test_a_fresh_file_connects_then_receives(self, site, tmp_path):
        pinned = _pin(site, "a.gguf", b"0123456789")
        calls = []
        mmf.fetch_file(pinned, tmp_path / "a.gguf", stage=lambda name, **d: calls.append((name, d)))
        assert _stages(calls) == ["connecting", "receiving"]
        assert calls[0][1] == {"host": "127.0.0.1", "attempt": 1, "max_attempts": mmf._ATTEMPTS}
        assert (tmp_path / "a.gguf").read_bytes() == b"0123456789"

    def test_a_cut_connection_is_retried_and_says_so(self, site, tmp_path):
        pinned = _pin(site, "a.gguf", b"0123456789")
        site.cut_once["a.gguf"] = True
        calls = []
        mmf.fetch_file(pinned, tmp_path / "a.gguf", stage=lambda name, **d: calls.append((name, d)))
        assert _stages(calls) == ["connecting", "receiving", "retrying", "receiving"]
        assert calls[2][1] == {"host": "127.0.0.1", "attempt": 2, "max_attempts": mmf._ATTEMPTS}

    def test_a_part_left_from_before_is_verified_first(self, site, tmp_path):
        pinned = _pin(site, "a.gguf", b"0123456789")
        mmf._part_of(tmp_path / "a.gguf", pinned).write_bytes(b"0123")
        calls = []
        mmf.fetch_file(pinned, tmp_path / "a.gguf", stage=lambda name, **d: calls.append((name, d)))
        assert _stages(calls) == ["verifying", "connecting", "receiving"]

    def test_no_stage_callback_changes_nothing(self, site, tmp_path):
        pinned = _pin(site, "a.gguf", b"0123456789")
        mmf.fetch_file(pinned, tmp_path / "a.gguf")
        assert (tmp_path / "a.gguf").read_bytes() == b"0123456789"


def _set(site, names):
    files = [_pin(site, n, (n * 7).encode()) for n in names]
    return mmf.MusicModelSet(engine="t", download_name="t-models", purpose="p", consequence="c",
                             licence={"key": "mit", "url": "u", "note": "n"}, files=files, models_subdir=("t",))


class TestASet:
    def test_each_file_is_named_with_its_place_and_the_counts_never_go_back(self, site, tmp_path):
        models = _set(site, ["a.gguf", "b.json", "c.json"])
        (tmp_path / "b.json").write_bytes(b"b.json" * 7)          # already here: not fetched, not counted
        details, counts = [], []

        def report(done, total):
            counts.append((done, total))
        report.detail = lambda done, total, **d: (details.append(d), counts.append((done, total)))
        models.download(report, {"models_dir": str(tmp_path)})
        files = [(d["file"], d["file_index"], d["file_count"]) for d in details if d["stage"] == "connecting"]
        assert files == [("a.gguf", 1, 2), ("c.json", 2, 2)]
        assert [c[0] for c in counts] == sorted(c[0] for c in counts)
        assert counts[-1] == (42 + 42, 84)

    def test_a_plain_reporter_still_gets_the_counts(self, site, tmp_path):
        models = _set(site, ["a.gguf"])
        counts = []
        models.download(lambda done, total: counts.append((done, total)), {"models_dir": str(tmp_path)})
        assert counts[-1] == (42, 42)


class _Api:
    def __init__(self):
        self.events = []

    async def broadcast_event(self, name, payload):
        self.events.append((name, payload))


class TestTheReporter:
    @pytest.fixture
    def service(self, tmp_path):
        svc = mds.ModelDownloadService(llm_manager=None, settings=SimpleNamespace(), local_api=_Api())
        svc._status["m"] = {"state": "downloading"}
        clock = [100.0]
        svc._clock = lambda: clock[0]
        svc.clock = clock
        return svc

    @staticmethod
    async def _drain(svc):
        await asyncio.sleep(0)
        for _ in range(20):
            if not svc._progress_futures:
                break
            await asyncio.sleep(0.01)

    @pytest.mark.asyncio
    async def test_a_stage_is_sent_at_once_and_rides_on_the_reports_after_it(self, service):
        report = service.progress_reporter("m")
        report(10, 100)
        report.detail(10, 100, stage="connecting", host="h", file="a", file_index=1, file_count=2, extra="dropped")
        service.clock[0] += 1
        report(50, 100)
        await self._drain(service)
        sent = [p for n, p in service.local_api.events if n == "model_download_progress"]
        assert [p["bytes_done"] for p in sent] == [10, 10, 50]
        assert "stage" not in sent[0]
        assert sent[1]["stage"] == "connecting" and sent[1]["file"] == "a" and "extra" not in sent[1]
        assert sent[2]["stage"] == "connecting" and sent[2]["file_index"] == 1
        assert service._status["m"]["stage"] == "connecting" and service._status["m"]["bytes_done"] == 50

    @pytest.mark.asyncio
    async def test_the_next_stage_replaces_the_last_one_whole(self, service):
        report = service.progress_reporter("m")
        report.detail(0, 100, stage="retrying", attempt=2, max_attempts=4, file="a")
        report.detail(5, 100, stage="receiving", file="a")
        await self._drain(service)
        last = [p for n, p in service.local_api.events if n == "model_download_progress"][-1]
        assert last["stage"] == "receiving" and "attempt" not in last
        assert "attempt" not in service._status["m"]

    @pytest.mark.asyncio
    async def test_a_detail_is_not_held_back_by_the_interval(self, service):
        report = service.progress_reporter("m")
        report(10, 100)
        report(20, 100)                                  # inside the interval: dropped
        report.detail(20, 100, stage="receiving")        # a stage: sent anyway
        await self._drain(service)
        sent = [p for n, p in service.local_api.events if n == "model_download_progress"]
        assert [(p["bytes_done"], p.get("stage")) for p in sent] == [(10, None), (20, "receiving")]


class TestTheStatusFileCount:
    """The status of a package that lists its files carries `file_count`: the package's while nothing runs,
    the running download's own (the files fetched now) while it runs (Anti, team chat 759)."""

    @pytest.fixture
    def service(self, monkeypatch):
        package = SimpleNamespace(
            missing_files=lambda config=None: [{"name": "vae.json", "size_bytes": 1378}],
            file_count=lambda config=None: 6,
            download_config=lambda settings: {"models_dir": "x"},
        )
        monkeypatch.setitem(mds._OTHER_DOWNLOADS, "pkg", package)
        return mds.ModelDownloadService(llm_manager=None, settings=SimpleNamespace(), local_api=_Api())

    def test_a_running_download_keeps_its_own_file_count(self, service):
        service._status["pkg"] = {"state": "downloading", "file": "vae.json", "file_index": 1, "file_count": 1}
        entry = service.get_all_status()["pkg"]
        assert entry["file_count"] == 1
        assert entry["missing_files"] == [{"name": "vae.json", "size_bytes": 1378}]

    def test_a_package_not_downloading_shows_the_packages_count(self, service):
        service._status["pkg"] = {"state": "missing"}
        assert service.get_status("pkg")["file_count"] == 6

    def test_a_download_that_sent_no_file_detail_yet_shows_the_packages_count(self, service):
        service._status["pkg"] = {"state": "downloading"}
        assert service.get_all_status()["pkg"]["file_count"] == 6
