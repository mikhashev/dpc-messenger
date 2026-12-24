"""The music engines' model files through the model download consent flow (step 1 of the install card).

`managers/music_model_fetcher.py` gives two download modules, `yue2-models` and `acestep-models`,
each a set of pinned Hugging Face files (repo, revision, sha256, size). `install_music_model_files`
raises the consent dialog with the weights' licence; the confirm downloads the missing files into
the folder the engine reads, continuing a cut file from its `.part` with a Range request and
checking the sha256 over the whole file.

No internet and nothing under `~/.dpc`: a local HTTP server on 127.0.0.1 serves small files (with
or without Range support, cutting connections on demand), `HF_BASE` points at it, and the sets'
pins are swapped for small ones where a download runs.
"""

import asyncio
import hashlib
import os
import socket
import stat
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from dpc_client_core import model_download_service as mds
from dpc_client_core.local_api import ALLOWED_COMMANDS
from dpc_client_core.managers import music_model_fetcher as mmf
from dpc_client_core.model_download_service import ModelDownloadService
from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music.capabilities import MusicCapabilities
from dpc_client_core.music.commands import MUSIC_COMMANDS
from dpc_client_core.service import CoreService
from dpc_client_core.settings import Settings

REPO = "Test/Music-GGUF"
REV = "0123456789abcdef0123456789abcdef01234567"


# -- a local Hugging Face stand-in ---------------------------------------------------------------


class _Site:
    def __init__(self):
        self.files = {}           # name -> bytes
        self.ranges = True        # honours a Range request (206)
        self.cut = {}             # name -> bytes to send before dropping, for the next `cuts[name]` requests
        self.cuts = {}
        self.requests = []        # (name, Range header or None)


def _handler(site: _Site):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            prefix = f"/{REPO}/resolve/{REV}/"
            name = self.path[len(prefix):] if self.path.startswith(prefix) else None
            rng = self.headers.get("Range")
            site.requests.append((name, rng))
            data = site.files.get(name) if name else None
            if data is None:
                self.send_error(404)
                return
            start = 0
            if site.ranges and rng and rng.startswith("bytes="):
                start = int(rng[6:].split("-", 1)[0])
                if start >= len(data):
                    self.send_error(416)
                    return
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
            else:
                self.send_response(200)
            body = data[start:]
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if site.cuts.get(name, 0) > 0:
                site.cuts[name] -= 1
                self.wfile.write(body[:site.cut[name]])
                self.wfile.flush()
                self.close_connection = True
                try:
                    self.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                return
            self.wfile.write(body)

    return Handler


@pytest.fixture
def site(monkeypatch):
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    s = _Site()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(s))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(mmf, "HF_BASE", f"http://127.0.0.1:{server.server_address[1]}")
    monkeypatch.setattr(mmf, "_RETRY_PAUSE_S", 0)
    yield s
    server.shutdown()
    server.server_close()


def _pin(site: _Site, name: str, data: bytes, target: str = None, role: str = "x", sha: str = None):
    site.files[name] = data
    return mmf.PinnedFile(REPO, REV, name, target or name, len(data),
                          sha or hashlib.sha256(data).hexdigest(), role)


def _small_set(files, engine="yue2"):
    return mmf.MusicModelSet(engine=engine, download_name=f"test-{engine}-models", purpose="p", consequence="c",
                             licence={"key": "mit", "url": "u", "note": "n"}, files=files,
                             models_subdir=("x",))


def _blob(n: int, seed: int = 1) -> bytes:
    return bytes((i * 31 + seed) % 251 for i in range(n))


# -- the pins -----------------------------------------------------------------------------------


class TestThePins:
    def test_each_file_goes_where_its_engine_reads_first(self):
        from pathlib import Path
        from dpc_client_core.music import audiocpp as ac

        models = mmf.AUDIOCPP_YUE2_STOCK_MODELS
        prec = ac.YUE2_PRECISIONS[ac.YUE2_STOCK][ac.YUE2_DEFAULT_PRECISION]
        assert {Path(f.target) for f in models.files()} == {Path(p) for p in (prec.package, *prec.companions)}

    def test_every_file_is_pinned_by_repo_commit_sha256_and_size(self):
        for f in mmf.AUDIOCPP_YUE2_STOCK_MODELS.FILES:
            assert len(f.revision) == 40 and int(f.revision, 16) >= 0
            assert len(f.sha256) == 64 and int(f.sha256, 16) >= 0
            assert f.size > 0
            assert f.url() == f"https://huggingface.co/{f.repo}/resolve/{f.revision}/{f.name}"

    def test_the_download_is_registered_in_both_tables(self):
        models = mmf.AUDIOCPP_YUE2_STOCK_MODELS
        assert mds._OTHER_DOWNLOADS[models.DOWNLOAD_NAME] is models
        assert mds._KNOWN_CONSENT_MODELS[models.DOWNLOAD_NAME]["purpose"] == models.PURPOSE
        assert models.DOWNLOAD_NAME == "audiocpp-yue2-stock-models"
        assert models.ENGINE == "yue2-stock"
        assert "yue2-models" not in mds._OTHER_DOWNLOADS
        assert "acestep-models" not in mds._OTHER_DOWNLOADS
        assert models.LICENCE["key"] == "cc-by-nc-4.0" and "non-commercial" in models.LICENCE["note"]


# -- one file: full, resumed, restarted, refused ------------------------------------------------


class TestOneFile:
    def test_a_full_download_reports_progress_and_lands_under_its_name(self, site, tmp_path):
        data = _blob(300_000)
        models = _small_set([_pin(site, "a.gguf", data), _pin(site, "b.gguf", _blob(1000, 7))])
        seen = []
        models.download(lambda done, total: seen.append((done, total)), {"models_dir": str(tmp_path)})
        assert (tmp_path / "a.gguf").read_bytes() == data
        assert (tmp_path / "b.gguf").read_bytes() == _blob(1000, 7)
        assert not list(tmp_path.glob("*.part"))
        assert seen[-1] == (301_000, 301_000)
        assert [d for d, _ in seen] == sorted(d for d, _ in seen)
        assert [r for _, r in site.requests] == [None, None]

    def test_a_cut_connection_is_continued_with_a_range_from_what_arrived(self, site, tmp_path):
        data = _blob(300_000)
        pinned = _pin(site, "a.gguf", data)
        site.cut["a.gguf"], site.cuts["a.gguf"] = 120_000, 1
        mmf.fetch_file(pinned, tmp_path / "a.gguf")
        assert (tmp_path / "a.gguf").read_bytes() == data
        assert site.requests == [("a.gguf", None), ("a.gguf", "bytes=120000-")]

    def test_a_part_left_by_an_earlier_install_is_continued_not_fetched_again(self, site, tmp_path):
        data = _blob(300_000)
        pinned = _pin(site, "a.gguf", data)
        mmf._part_of(tmp_path / "a.gguf", pinned).write_bytes(data[:50_000])
        mmf.fetch_file(pinned, tmp_path / "a.gguf")
        assert (tmp_path / "a.gguf").read_bytes() == data
        assert site.requests == [("a.gguf", "bytes=50000-")]

    def test_a_server_without_range_support_is_read_again_from_zero(self, site, tmp_path):
        data = _blob(300_000)
        pinned = _pin(site, "a.gguf", data)
        site.ranges = False
        mmf._part_of(tmp_path / "a.gguf", pinned).write_bytes(b"\0" * 50_000)   # not even the right bytes
        mmf.fetch_file(pinned, tmp_path / "a.gguf")
        assert (tmp_path / "a.gguf").read_bytes() == data
        assert site.requests == [("a.gguf", "bytes=50000-")]

    def test_a_sha256_mismatch_deletes_the_part_and_says_so(self, site, tmp_path):
        data = _blob(300_000)
        pinned = _pin(site, "a.gguf", data, sha="0" * 64)
        with pytest.raises(ValueError, match="sha256 mismatch"):
            mmf.fetch_file(pinned, tmp_path / "a.gguf")
        assert not mmf._part_of(tmp_path / "a.gguf", pinned).exists() and not (tmp_path / "a.gguf").exists()

    def test_a_resumed_part_with_wrong_early_bytes_fails_the_whole_file_hash(self, site, tmp_path):
        data = _blob(300_000)
        pinned = _pin(site, "a.gguf", data)
        mmf._part_of(tmp_path / "a.gguf", pinned).write_bytes(b"\xff" * 50_000)
        with pytest.raises(ValueError, match="sha256 mismatch"):
            mmf.fetch_file(pinned, tmp_path / "a.gguf")
        assert site.requests == [("a.gguf", "bytes=50000-")]
        assert not mmf._part_of(tmp_path / "a.gguf", pinned).exists() and not (tmp_path / "a.gguf").exists()

    def test_a_connection_that_keeps_dropping_keeps_the_part_and_says_install_again(self, site, tmp_path):
        data = _blob(300_000)
        pinned = _pin(site, "a.gguf", data)
        site.cut["a.gguf"], site.cuts["a.gguf"] = 10_000, 99
        with pytest.raises(mmf.DownloadError, match="install again to continue"):
            mmf.fetch_file(pinned, tmp_path / "a.gguf", attempts=3)
        assert mmf._part_of(tmp_path / "a.gguf", pinned).stat().st_size == 30_000
        assert not (tmp_path / "a.gguf").exists()
        site.cuts["a.gguf"] = 0
        mmf.fetch_file(pinned, tmp_path / "a.gguf")
        assert (tmp_path / "a.gguf").read_bytes() == data

    def test_a_server_offering_another_size_is_refused(self, site, tmp_path):
        data = _blob(300_000)
        pinned = mmf.PinnedFile(REPO, REV, "a.gguf", "a.gguf", 299_999, hashlib.sha256(data).hexdigest(), "x")
        site.files["a.gguf"] = data
        with pytest.raises(ValueError, match="not the file we pinned"):
            mmf.fetch_file(pinned, tmp_path / "a.gguf")
        assert not mmf._part_of(tmp_path / "a.gguf", pinned).exists()


    def test_a_range_answered_from_another_byte_starts_the_file_again(self, site, tmp_path, monkeypatch):
        # Zcode #177, 2: the .part is dropped as on a 416, not asked for again with the same range.
        data = _blob(300_000)
        pinned = _pin(site, "a.gguf", data)
        mmf._part_of(tmp_path / "a.gguf", pinned).write_bytes(data[:50_000])
        real = mmf._range_start
        answers = iter([7])                      # the first 206 claims byte 7, the next ones are right
        monkeypatch.setattr(mmf, "_range_start", lambda header: next(answers, None) or real(header))
        mmf.fetch_file(pinned, tmp_path / "a.gguf")
        assert (tmp_path / "a.gguf").read_bytes() == data
        assert site.requests == [("a.gguf", "bytes=50000-"), ("a.gguf", None)]

    def test_a_part_of_an_older_pin_is_dropped_not_continued(self, site, tmp_path):
        # Zcode #177, 3: a .part another pin left (and the unnamed one an earlier version wrote).
        data = _blob(300_000)
        pinned = _pin(site, "a.gguf", data)
        older = tmp_path / ("a.gguf." + "f" * 12 + ".part")
        older.write_bytes(data[:50_000])
        (tmp_path / "a.gguf.part").write_bytes(data[:60_000])
        mmf.fetch_file(pinned, tmp_path / "a.gguf")
        assert (tmp_path / "a.gguf").read_bytes() == data
        assert site.requests == [("a.gguf", None)]
        assert not older.exists() and not (tmp_path / "a.gguf.part").exists()


class TestWhatIsPresent:
    def test_a_file_already_in_place_is_not_downloaded_again(self, site, tmp_path):
        a, b = _blob(1000), _blob(2000, 3)
        models = _small_set([_pin(site, "a.gguf", a), _pin(site, "b.gguf", b)])
        (tmp_path / "a.gguf").write_bytes(a)
        config = {"models_dir": str(tmp_path)}
        assert [f.name for f in models.missing(config)] == ["b.gguf"]
        assert models.size_bytes(config) == 2000 and not models.is_present(config)
        models.download(None, config)
        assert [n for n, _ in site.requests] == ["b.gguf"]
        assert models.is_present(config) and models.size_bytes(config) == 0

    def test_the_size_still_to_fetch_counts_what_a_part_of_this_pin_holds(self, site, tmp_path):
        # Zcode #177, 1: the dialog's size and the free-space check are what is left to fetch.
        a, b = _blob(300_000), _blob(1000, 3)
        pa, pb = _pin(site, "a.gguf", a), _pin(site, "b.gguf", b)
        models = _small_set([pa, pb])
        config = {"models_dir": str(tmp_path)}
        assert models.size_bytes(config) == 301_000
        mmf._part_of(tmp_path / "a.gguf", pa).write_bytes(a[:200_000])
        assert models.size_bytes(config) == 101_000
        # A .part of another pin is not counted: it will be dropped.
        (tmp_path / ("b.gguf." + "0" * 12 + ".part")).write_bytes(b[:500])
        assert models.size_bytes(config) == 101_000

    def test_a_part_beside_a_file_that_came_another_way_is_removed(self, site, tmp_path):
        # Zcode #177, 4: the file was copied in by hand; its .part continues nothing.
        a, b = _blob(1000), _blob(2000, 3)
        pa, pb = _pin(site, "a.gguf", a), _pin(site, "b.gguf", b)
        (tmp_path / "a.gguf").write_bytes(a)
        mmf._part_of(tmp_path / "a.gguf", pa).write_bytes(a[:400])
        _small_set([pa, pb]).download(None, {"models_dir": str(tmp_path)})
        assert sorted(p.name for p in tmp_path.iterdir()) == ["a.gguf", "b.gguf"]
        assert site.requests == [("b.gguf", None)]

    def test_a_file_of_another_size_in_place_is_not_present(self, site, tmp_path):
        a = _blob(1000)
        models = _small_set([_pin(site, "a.gguf", a)])
        (tmp_path / "a.gguf").write_bytes(a[:999])
        assert not models.is_present({"models_dir": str(tmp_path)})

    def test_yue2_counts_a_role_file_found_where_the_engine_also_reads(self, tmp_path, monkeypatch):
        models = mmf.AUDIOCPP_YUE2_STOCK_MODELS
        config = {"models_dir": str(tmp_path)}
        chosen = models.files(config)
        assert len(models.missing(config)) == len(chosen)
        first = chosen[0]
        dest = tmp_path / first.target
        dest.parent.mkdir(parents=True, exist_ok=True)
        data = b"present"
        dest.write_bytes(data)
        monkeypatch.setattr(models, "PRECISIONS", {**models.PRECISIONS, models.DEFAULT_PRECISION: mmf.PinnedFile(
            repo=first.repo, revision=first.revision, name=first.name, target=first.target,
            size=len(data), sha256=hashlib.sha256(data).hexdigest(), role=first.role)})
        assert len(models.missing(config)) == len(chosen) - 1
        assert models.size_bytes(config) == sum(f.size for f in chosen[1:])


# -- through the service: consent, licence, free space, the folder -------------------------------


class FakeApi:
    def __init__(self):
        self.events = []

    async def broadcast_event(self, name, payload):
        self.events.append((name, payload))

    def named(self, name):
        return [p for n, p in self.events if n == name]


class _Engine(SimpleNamespace):
    binary_present = True

    def installed_problem(self):
        return None if self.binary_present else "the audio.cpp program is missing"

    def install_info(self):
        return {"binary_present": self.binary_present, "model_files_present": False,
                "download_name": "audiocpp-yue2-stock-models"}


@pytest.fixture
def host(tmp_path):
    settings = Settings(tmp_path / "home")
    api = FakeApi()
    service = ModelDownloadService(llm_manager=None, settings=settings, local_api=api)
    engines = {ac.KEY: _Engine(KEY=ac.KEY, DISPLAY="audio.cpp")}

    def pick(engine=None):
        if engine in ("yue2", "acestep"):
            from dpc_client_core.music.engine_base import MusicEngineError
            raise MusicEngineError("retired_engine", f"{engine} is retired; use yue2-stock or ace_step")
        if engine not in (None, ac.KEY):
            from dpc_client_core.music.engine_base import MusicEngineError
            raise MusicEngineError("invalid_engine", "unknown engine")
        return engines[ac.KEY]
    return SimpleNamespace(settings=settings, model_download_service=service, api=api, _music_engine=pick,
                           home=tmp_path / "home")


async def _install(host, engine="yue2-stock"):
    return await CoreService.install_music_model_files(host, engine)


class TestTheCommand:
    def test_the_command_is_allowed_slow_and_a_music_command(self):
        assert "install_music_model_files" in ALLOWED_COMMANDS
        assert "install_music_model_files" in MUSIC_COMMANDS
        assert getattr(CoreService.install_music_model_files, "dpc_slow", False)

    @pytest.mark.asyncio
    async def test_it_asks_with_the_licence_and_downloads_nothing(self, host):
        models = mmf.AUDIOCPP_YUE2_STOCK_MODELS
        chosen = models.files(models.download_config(host.settings))
        out = await _install(host)
        assert out == {"status": "ok", "download_name": "audiocpp-yue2-stock-models", "asked": True}
        [payload] = host.api.named("model_download_required")
        assert payload["model_name"] == "audiocpp-yue2-stock-models"
        assert payload["licence"] == models.LICENCE
        assert payload["size_bytes"] == sum(f.size for f in chosen) and payload["size_source"] is None
        assert payload["cache_path"] == str(ac.default_models_dir(host.home))
        assert payload["installed_bytes"] is None
        assert host.api.named("model_download_started") == []
        assert not (host.home / "models" / "music").exists()

    @pytest.mark.asyncio
    async def test_yue2_and_acestep_are_retired(self, host):
        for retired, hint in (("yue2", "yue2-stock"), ("acestep", "ace_step")):
            out = await _install(host, retired)
            assert out["status"] == "error" and out["code"] == "retired_engine" and hint in out["message"]
        assert host.api.named("model_download_required") == []

    @pytest.mark.asyncio
    async def test_a_models_folder_set_in_music_settings_is_the_one_filled(self, host, tmp_path):
        own = tmp_path / "elsewhere"
        host.settings.set("music", "audiocpp_models_dir", str(own))
        await _install(host)
        [payload] = host.api.named("model_download_required")
        assert payload["cache_path"] == str(own)

    @pytest.mark.asyncio
    async def test_a_download_without_a_licence_carries_no_licence_key(self, host, monkeypatch, tmp_path):
        plain = SimpleNamespace(is_present=lambda: False, size_bytes=lambda: 10, location=lambda: str(tmp_path),
                                download=lambda on_progress=None: None)
        monkeypatch.setitem(mds._OTHER_DOWNLOADS, "plain-download", plain)
        await host.model_download_service.maybe_emit_required("plain-download", purpose="p", consequence_if_declined="c")
        [payload] = host.api.named("model_download_required")
        assert "licence" not in payload

    @pytest.mark.asyncio
    async def test_every_press_asks_again_even_after_dont_remind_me(self, host):
        host.settings.set_model_download_declined("audiocpp-yue2-stock-models")
        await _install(host)
        await _install(host)
        assert len(host.api.named("model_download_required")) == 2
        assert not host.settings.get_model_download_declined("audiocpp-yue2-stock-models")

    @pytest.mark.asyncio
    async def test_files_already_present_are_answered_with_no_dialog(self, host, monkeypatch):
        monkeypatch.setattr(mmf.AUDIOCPP_YUE2_STOCK_MODELS, "is_present", lambda config=None: True)
        out = await _install(host)
        assert out["status"] == "ok" and out["asked"] is False and "already" in out["message"]
        assert host.api.named("model_download_required") == []

    @pytest.mark.asyncio
    async def test_all_present_also_removes_a_part_left_beside_a_file(self, host, site, monkeypatch):
        data = _blob(2000)
        f0 = _pin(site, "yue2-stock.bin", data, "yue2/yue2-stock.bin", "backbone")
        monkeypatch.setattr(mmf.AUDIOCPP_YUE2_STOCK_MODELS, "files", lambda config=None: (f0,))
        dest = ac.default_models_dir(host.home) / "yue2" / "yue2-stock.bin"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        part = mmf._part_of(dest, f0)
        part.write_bytes(data[:500])
        out = await _install(host)
        assert out["status"] == "ok" and out["asked"] is False
        assert not part.exists() and dest.read_bytes() == data and site.requests == []

    @pytest.mark.asyncio
    async def test_a_second_press_while_it_downloads_gets_the_already_downloading_answer(self, host):
        assert host.model_download_service.claim("audiocpp-yue2-stock-models")
        out = await _install(host)
        assert out["status"] == "error" and out["code"] == "already_downloading"
        assert host.api.named("model_download_required") == []

    @pytest.mark.asyncio
    async def test_no_program_no_dialog_and_the_answer_says_why(self, host):
        host._music_engine(ac.KEY).binary_present = False
        out = await _install(host, "yue2-stock")
        assert out["status"] == "error" and out["code"] == "program_missing" and "program" in out["message"]
        assert host.api.named("model_download_required") == []

    @pytest.mark.asyncio
    async def test_an_unknown_engine_is_refused(self, host):
        out = await _install(host, "nope")
        assert out["status"] == "error" and out["code"] == "invalid_engine"


class TestTheConfirm:
    @pytest.mark.asyncio
    async def test_too_little_free_space_refuses_before_any_request(self, host, site, monkeypatch):
        monkeypatch.setattr(mds, "_free_bytes", lambda path: 1_000_000)
        await _install(host)
        out = await host.model_download_service.download_model("audiocpp-yue2-stock-models")
        assert out["status"] == "error" and "not enough free disk space" in out["error"]
        assert site.requests == [] and host.api.named("model_download_started") == []
        [failed] = host.api.named("model_download_failed")
        assert failed["model_name"] == "audiocpp-yue2-stock-models"

    @pytest.mark.asyncio
    async def test_the_confirm_downloads_the_set_with_progress_into_the_engine_folder(self, host, site, monkeypatch):
        backbone, vae = _blob(200_000), _blob(50_000, 5)
        files = (_pin(site, "yue2-stock.bin", backbone, "yue2/yue2-stock.bin", "backbone"),
                 _pin(site, "yue2-vae.bin", vae, "yue2/yue2-vae.bin", "vae"))
        monkeypatch.setattr(mmf.AUDIOCPP_YUE2_STOCK_MODELS, "files", lambda config=None: files)
        await _install(host)
        [payload] = host.api.named("model_download_required")
        assert payload["size_bytes"] == 250_000
        out = await host.model_download_service.download_model("audiocpp-yue2-stock-models")
        assert out == {"status": "success", "model_name": "audiocpp-yue2-stock-models"}
        await asyncio.sleep(0.05)
        folder = ac.default_models_dir(host.home) / "yue2"
        assert (folder / "yue2-stock.bin").read_bytes() == backbone
        assert (folder / "yue2-vae.bin").read_bytes() == vae
        assert [p["model_name"] for p in host.api.named("model_download_completed")] == ["audiocpp-yue2-stock-models"]
        assert host.api.named("model_download_progress")[-1]["bytes_done"] == 250_000
        assert host.model_download_service.get_status("audiocpp-yue2-stock-models")["state"] == "cached"
        again = await _install(host)
        assert again["asked"] is False

    @pytest.mark.asyncio
    async def test_a_failed_download_is_reported_and_keeps_its_part(self, host, site, monkeypatch):
        data = _blob(200_000)
        f0 = _pin(site, "yue2-stock.bin", data, "yue2/yue2-stock.bin", "backbone")
        monkeypatch.setattr(mmf.AUDIOCPP_YUE2_STOCK_MODELS, "files", lambda config=None: (f0,))
        site.cut["yue2-stock.bin"], site.cuts["yue2-stock.bin"] = 1000, 99
        await _install(host)
        out = await host.model_download_service.download_model("audiocpp-yue2-stock-models")
        assert out["status"] == "error" and "install again" in out["error"]
        part = mmf._part_of(ac.default_models_dir(host.home) / "yue2" / "yue2-stock.bin", f0)
        assert part.stat().st_size == 1000 * mmf._ATTEMPTS


# -- the Create panel's install line: what the capability report says ------------------------------


def _binary(home: Path) -> Path:
    from dpc_client_core.managers.local_engine_pin_fetcher import marker_path
    import json

    exe = ac.default_binary(home)
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(b"fake")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    marker_path(exe.parent).write_text(
        json.dumps({"tag": exe.parent.parent.name, "platform": exe.parent.name}),
        encoding="utf-8",
    )
    return exe


def _report(home: Path):
    get = lambda section, key, fallback=None: fallback  # noqa: E731
    engines = {ac.KEY: ac.AudioCppServer(ac.read_config(get, home), dpc_home=home)}
    return MusicCapabilities(engines=engines).report()["engines"]


class TestTheReport:
    def test_program_here_and_model_files_missing_is_what_the_button_needs(self, tmp_path):
        _binary(tmp_path)
        engines = _report(tmp_path)
        assert engines["yue2"]["install"] == {
            "binary_present": True,
            "model_files_present": False,
            "download_name": "audiocpp-yue2-stock-models",
            "install_key": "yue2-stock",
        }

    def test_program_missing_is_said_whatever_the_model_files(self, tmp_path):
        engines = _report(tmp_path)
        assert engines["yue2"]["install"]["binary_present"] is False
        assert engines["yue2"]["install"]["model_files_present"] is False

    def test_yue2_model_files_are_present_when_stock_package_and_companions_exist(self, tmp_path, monkeypatch):
        _binary(tmp_path)
        models = ac.default_models_dir(tmp_path)
        prec = ac.YUE2_PRECISIONS["stock"][ac.YUE2_DEFAULT_PRECISION]
        pkg = models / prec.package
        pkg.parent.mkdir(parents=True, exist_ok=True)
        pkg.write_bytes(b"b")
        mset = mmf.AUDIOCPP_YUE2_STOCK_MODELS
        main_pin = mset.PRECISIONS[mset.DEFAULT_PRECISION]
        monkeypatch.setattr(mset, "PRECISIONS", {**mset.PRECISIONS, mset.DEFAULT_PRECISION: mmf.PinnedFile(
            repo=main_pin.repo, revision=main_pin.revision, name=main_pin.name, target=main_pin.target,
            size=1, sha256=hashlib.sha256(b"b").hexdigest(), role=main_pin.role)})
        assert _report(tmp_path)["yue2"]["install"]["model_files_present"] is False
        new_comps = {}
        for comp in prec.companions:
            cp = models / comp
            cp.parent.mkdir(parents=True, exist_ok=True)
            cp.write_bytes(b"v")
            key = comp.as_posix()
            old = mset.COMPANIONS[key]
            new_comps[key] = mmf.PinnedFile(
                repo=old.repo, revision=old.revision, name=old.name, target=old.target,
                size=1, sha256=hashlib.sha256(b"v").hexdigest(), role=old.role)
        monkeypatch.setattr(mset, "COMPANIONS", new_comps)
        assert _report(tmp_path)["yue2"]["install"]["model_files_present"] is True

    @pytest.mark.skipif(os.name == "nt", reason="the execute bit is a POSIX matter")
    def test_a_program_without_the_execute_bit_is_not_present(self, tmp_path):
        exe = _binary(tmp_path)
        exe.chmod(0o644)
        assert _report(tmp_path)["yue2"]["install"]["binary_present"] is False
