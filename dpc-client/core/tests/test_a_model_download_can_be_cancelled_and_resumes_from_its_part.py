"""A model download DPC fetches itself can be cancelled, and the next Download continues from its .part.

Mike's call, team chat 795-796 (card A-MODEL-DOWNLOAD-CANNOT-BE-CANCELLED-ONCE-IT-STARTS). The music model sets
read a cancel check the service's reporter carries; the fetch stops at the next chunk, keeps the .part, the status
goes back to `missing`, and `model_download_failed` says `cancelled`. A Hugging Face download reports
carries no `cancellable` and cannot be stopped.
"""

import asyncio
import hashlib
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from dpc_client_core import model_download_service as mds
from dpc_client_core.managers import music_model_fetcher as mmf

REPO, REV = "Test/Music-GGUF", "0123456789abcdef0123456789abcdef01234567"
BODY = bytes(range(65, 65 + 40))   # 40 bytes, read 4 at a time


class _Site:
    def __init__(self):
        self.files = {}
        self.requests = []          # (name, range start)
        self.hold = None            # a name whose body stops after `hold_at` bytes until `release` is set
        self.hold_at = 8
        self.arrived = threading.Event()
        self.release = threading.Event()


def _handler(site):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            name = self.path.split(f"/{REV}/", 1)[1]
            data = site.files[name]
            rng = self.headers.get("Range")
            start = int(rng[6:].split("-", 1)[0]) if rng else 0
            site.requests.append((name, start))
            if rng:
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
            else:
                self.send_response(200)
            body = data[start:]
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if site.hold == name and not site.release.is_set():
                self.wfile.write(body[:site.hold_at])
                self.wfile.flush()
                site.arrived.set()
                site.release.wait(10)
                body = body[site.hold_at:]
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
    monkeypatch.setattr(mmf, "_CHUNK", 4)
    yield s
    s.release.set()
    server.shutdown()
    server.server_close()


def _pin(site, name, data):
    site.files[name] = data
    return mmf.PinnedFile(REPO, REV, name, name, len(data), hashlib.sha256(data).hexdigest(), "x")


class _Api:
    def __init__(self):
        self.events = []

    async def broadcast_event(self, name, payload):
        self.events.append((name, payload))

    def named(self, name):
        return [p for n, p in self.events if n == name]


def _set(site, tmp_path, names):
    files = [_pin(site, n, BODY) for n in names]
    models = mmf.MusicModelSet(engine="t", download_name="t-models", purpose="p", consequence="c",
                               licence={"key": "mit", "url": "u", "note": "n"}, files=files,
                               models_subdir=("t",))
    models.download_config = lambda settings: {"models_dir": str(tmp_path)}
    return models


@pytest.fixture
def service(monkeypatch):
    return mds.ModelDownloadService(llm_manager=None, settings=SimpleNamespace(), local_api=_Api())


def _register(monkeypatch, models):
    monkeypatch.setitem(mds._OTHER_DOWNLOADS, "t-models", models)


def _part(tmp_path, name="a.gguf"):
    return [p for p in tmp_path.rglob("*") if p.is_file() and p.name.startswith(name) and p.name != name]


async def _wait(event, seconds=5):
    assert await asyncio.to_thread(event.wait, seconds), "the server never saw the request"


async def _wait_for_part(tmp_path, seconds=5):
    """The client has the answer and opened the .part. `site.arrived` only says the server sent bytes:
    a cancel before the client reads them rightly leaves no .part."""
    for _ in range(seconds * 100):
        if _part(tmp_path):
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the client never opened the .part")


class TestCancelMidFile:
    @pytest.mark.asyncio
    async def test_a_cancel_stops_at_the_next_chunk_keeps_the_part_and_says_cancelled(
            self, site, service, tmp_path, monkeypatch):
        models = _set(site, tmp_path, ["a.gguf"])
        _register(monkeypatch, models)
        site.hold = "a.gguf"
        task = asyncio.create_task(service.download_model("t-models"))
        await _wait(site.arrived)
        await _wait_for_part(tmp_path)

        started = service.local_api.named("model_download_started")
        assert started == [{"model_name": "t-models", "cancellable": True}]
        assert service.get_status("t-models")["cancellable"] is True

        assert await service.cancel_download("t-models") == {"status": "success", "cancelled": True}
        site.release.set()
        result = await task

        assert result["cancelled"] is True
        parts = _part(tmp_path)
        assert len(parts) == 1 and 4 <= parts[0].stat().st_size < len(BODY)
        assert not list(tmp_path.rglob("a.gguf"))
        assert service.get_status("t-models")["state"] == "missing"
        failed = service.local_api.named("model_download_failed")
        assert failed == [{"model_name": "t-models", "error": "Cancelled by the person", "cancelled": True}]
        assert service.local_api.named("model_download_completed") == []
        assert service._cancel_flags == {} and "t-models" not in service._in_flight
        assert [r for r in site.requests if r[0] == "a.gguf"] == [("a.gguf", 0)]   # not retried

    @pytest.mark.asyncio
    async def test_the_next_download_resumes_from_the_part_and_lands_the_right_bytes(
            self, site, service, tmp_path, monkeypatch):
        models = _set(site, tmp_path, ["a.gguf"])
        _register(monkeypatch, models)
        site.hold = "a.gguf"
        task = asyncio.create_task(service.download_model("t-models"))
        await _wait(site.arrived)
        await _wait_for_part(tmp_path)
        await service.cancel_download("t-models")
        site.release.set()
        await task
        kept = _part(tmp_path)[0].stat().st_size

        again = await service.download_model("t-models")      # the flag of the first run does not leak

        assert again == {"status": "success", "model_name": "t-models"}
        assert site.requests[-1] == ("a.gguf", kept)
        landed = next(tmp_path.rglob("a.gguf"))
        assert hashlib.sha256(landed.read_bytes()).hexdigest() == hashlib.sha256(BODY).hexdigest()
        assert _part(tmp_path) == []
        assert service.get_status("t-models")["state"] == "cached"

    @pytest.mark.asyncio
    async def test_a_cancel_before_the_first_chunk_lands_is_honoured_too(
            self, site, service, tmp_path, monkeypatch):
        # A neighbouring input: nothing held, the flag set before the thread runs its first try.
        models = _set(site, tmp_path, ["a.gguf"])
        _register(monkeypatch, models)
        original = service.emit_started

        async def started_then_cancel(name, cancellable=False):
            await original(name, cancellable=cancellable)
            await service.cancel_download(name)
        service.emit_started = started_then_cancel
        result = await service.download_model("t-models")
        assert result["cancelled"] is True
        assert site.requests == []                                # no request was made
        assert service.get_status("t-models")["state"] == "missing"


class TestCancelBetweenFiles:
    def test_the_second_file_is_not_started(self, site, tmp_path):
        models = _set(site, tmp_path, ["a.gguf", "b.gguf"])
        report = lambda done, total: None                          # noqa: E731
        report.cancelled = lambda: bool(list(tmp_path.rglob("a.gguf")))   # true once the first file landed
        with pytest.raises(mmf.DownloadCancelled):
            models.download(report, {"models_dir": str(tmp_path)})
        assert [r[0] for r in site.requests] == ["a.gguf"]
        assert next(tmp_path.rglob("a.gguf")).read_bytes() == BODY
        assert _part(tmp_path, "b.gguf") == []


class TestNothingToCancel:
    @pytest.mark.asyncio
    async def test_nothing_running_says_so(self, service):
        answer = await service.cancel_download("t-models")
        assert answer["status"] == "success" and answer["cancelled"] is False
        assert "nothing is downloading" in answer["reason"]

    @pytest.mark.asyncio
    async def test_a_download_with_no_flag_cannot_be_cancelled(self, service):
        # A neighbouring input: running, but a Hugging Face one (no flag).
        service.claim("BAAI/bge-m3")
        answer = await service.cancel_download("BAAI/bge-m3")
        assert answer["cancelled"] is False and "cannot be cancelled" in answer["reason"]
        assert "BAAI/bge-m3" in service._in_flight                  # untouched

    @pytest.mark.asyncio
    async def test_a_name_that_ended_is_not_cancelled_by_a_late_press(self, site, service, tmp_path, monkeypatch):
        _register(monkeypatch, _set(site, tmp_path, ["a.gguf"]))
        assert (await service.download_model("t-models"))["status"] == "success"
        assert (await service.cancel_download("t-models"))["cancelled"] is False


class TestHuggingFaceIsNotCancellable:
    @pytest.mark.asyncio
    async def test_started_and_status_say_cancellable_false(self, service):
        await service.emit_started("BAAI/bge-m3")
        assert service.local_api.named("model_download_started") == [
            {"model_name": "BAAI/bge-m3"}]          # the key is absent unless true
        assert "cancellable" not in service.get_status("BAAI/bge-m3")

    @pytest.mark.asyncio
    async def test_a_finished_download_carries_no_cancellable(self, service):
        await service.emit_started("BAAI/bge-m3")
        await service.emit_completed("BAAI/bge-m3")
        assert "cancellable" not in service.get_status("BAAI/bge-m3")

    @pytest.mark.asyncio
    async def test_a_module_that_does_not_state_it_is_not_cancellable(self, service, tmp_path, monkeypatch):
        seen = []
        other = SimpleNamespace(
            download=lambda on_progress=None, config=None: seen.append(hasattr(on_progress, "cancelled")),
            size_bytes=lambda config=None: 1, location=lambda config=None: str(tmp_path),
            is_present=lambda config=None: False)
        monkeypatch.setitem(mds._OTHER_DOWNLOADS, "other-dl", other)
        await service.download_model("other-dl")
        assert "cancellable" not in service.local_api.named("model_download_started")[0]
        assert seen == [False]                                      # the reporter has no cancel check


class TestAFailureIsStillAFailure:
    def test_emit_failed_without_cancelled_keeps_failed_status_and_no_flag(self, service):
        asyncio.run(service.emit_failed("m", "boom"))
        assert service.get_status("m")["state"] == "failed"
        assert service.local_api.named("model_download_failed") == [{"model_name": "m", "error": "boom"}]


class _Resp:
    """A response that answers 200 with a body, as a server that ignored the Range."""
    status = 200
    headers = {"Content-Length": str(len(BODY))}

    def __init__(self):
        self._body = BODY

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, n):
        chunk, self._body = self._body[:n], self._body[n:]
        return chunk


class TestCancelInTheFetchLoop:
    def _pin_and_dest(self, tmp_path):
        pinned = mmf.PinnedFile(REPO, REV, "a.gguf", "a.gguf", len(BODY), hashlib.sha256(BODY).hexdigest(), "x")
        return pinned, tmp_path / "a.gguf"

    def test_a_cancel_during_the_retry_pause_ends_the_wait_and_makes_no_new_request(self, tmp_path, monkeypatch):
        import time
        pinned, dest = self._pin_and_dest(tmp_path)
        flag, calls = threading.Event(), []
        monkeypatch.setattr(mmf, "_RETRY_PAUSE_S", 30)

        def fake(request, timeout):
            calls.append(1)
            if len(calls) == 1:
                threading.Timer(0.2, flag.set).start()      # the person presses Cancel during the pause
            raise ConnectionError("dropped")
        monkeypatch.setattr(mmf, "urlopen", fake)
        started = time.monotonic()
        with pytest.raises(mmf.DownloadCancelled):
            mmf.fetch_file(pinned, dest, cancelled=flag.is_set)
        assert time.monotonic() - started < 5                # not the 30 s pause
        assert calls == [1]

    def test_a_cancel_then_a_200_answer_leaves_the_part_alone(self, tmp_path, monkeypatch):
        pinned, dest = self._pin_and_dest(tmp_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = mmf._part_of(dest, pinned)
        part.write_bytes(BODY[:12])
        flag = threading.Event()

        def fake(request, timeout):
            flag.set()                                       # the cancel lands while connecting
            return _Resp()
        monkeypatch.setattr(mmf, "urlopen", fake)
        with pytest.raises(mmf.DownloadCancelled):
            mmf.fetch_file(pinned, dest, cancelled=flag.is_set)
        assert part.read_bytes() == BODY[:12]                # not truncated by a restart

    def test_a_cancel_then_a_network_error_on_the_last_try_ends_cancelled(self, tmp_path, monkeypatch):
        pinned, dest = self._pin_and_dest(tmp_path)
        flag = threading.Event()

        def fake(request, timeout):
            flag.set()
            raise ConnectionError("dropped")
        monkeypatch.setattr(mmf, "urlopen", fake)
        with pytest.raises(mmf.DownloadCancelled):
            mmf.fetch_file(pinned, dest, attempts=1, cancelled=flag.is_set)

    def test_the_same_error_without_a_cancel_is_still_a_failure(self, tmp_path, monkeypatch):
        pinned, dest = self._pin_and_dest(tmp_path)

        def fake(request, timeout):
            raise ConnectionError("dropped")
        monkeypatch.setattr(mmf, "urlopen", fake)
        with pytest.raises(mmf.DownloadError):
            mmf.fetch_file(pinned, dest, attempts=1, cancelled=lambda: False)
