"""DPC installs its own pinned audio.cpp server after the owner's consent (ADR-058, amendment 2026-12-22).

The pin is a tag and, per platform, archives with their sha256 and size. A download is checked, unpacked
beside the folder and swapped in whole; only a folder whose marker names this tag and platform counts as the
pin; `[music] audiocpp_binary` always wins and is never replaced. A start refuses while the server is missing,
naming the button that downloads it, and the voice transcriber finds the same server. No test reaches the
network or the real ~/.dpc.
"""

import asyncio
import hashlib
import io
import json
import os
import tarfile
import threading
import zipfile
from pathlib import Path

import pytest

from dpc_client_core import model_download_service as mds
from dpc_client_core.managers import audiocpp_fetcher as fetcher
from dpc_client_core.managers import local_engine_pin_fetcher as pin
from dpc_client_core.managers import music_model_fetcher as mmf
from dpc_client_core.model_download_service import ModelDownloadService
from dpc_client_core.music import audiocpp
from dpc_client_core.music.audiocpp import AudioCppServer, AudioCppTranscriber, read_config, server_present
from dpc_client_core.music.commands import MusicCommandsMixin
from dpc_client_core.music.engine_base import MusicEngineError
from dpc_client_core.providers import whisper_provider as wp
from dpc_client_core.settings import Settings

NAME = "audio.cpp"


def on(monkeypatch, system, machine, glibc="glibc 2.39"):
    monkeypatch.setattr(fetcher.sys, "platform", system)
    monkeypatch.setattr(fetcher._platform, "machine", lambda: machine)
    monkeypatch.setattr(fetcher.os, "confstr", lambda name: glibc, raising=False)
    monkeypatch.setattr(audiocpp, "BINARY_NAME", fetcher.server_binary_name())   # read from the real host at import


def cards(monkeypatch, *answer):
    """What nvidia-smi says of the cards here: `(driver, compute capability)` each."""
    monkeypatch.setattr(fetcher, "_nvidia_cards", lambda: list(answer))
    fetcher.cuda_problem.cache_clear()


@pytest.fixture
def home(tmp_path, monkeypatch):
    dpc = tmp_path / "dpc-home"
    dpc.mkdir()
    monkeypatch.setattr(fetcher, "DPC_HOME", dpc)

    def _no_network(*a, **kw):
        raise AssertionError("the network was reached inside the test")

    monkeypatch.setattr(mmf, "urlopen", _no_network)
    monkeypatch.setattr(mmf, "_RETRY_PAUSE_S", 0)
    return dpc


@pytest.fixture
def windows(monkeypatch):
    """The machine the archives below are for; every other test names its own."""
    on(monkeypatch, "win32", "AMD64")


def _zip(members):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _tar(members, mode):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), mode
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class _Answer(io.BytesIO):
    """One HTTP answer: the whole file, or the rest of it for a Range request; `drop_at` ends it early."""

    def __init__(self, data, start, drop_at=None):
        super().__init__(data[start:drop_at])
        self.status = 206 if start else 200
        self.headers = ({"Content-Range": f"bytes {start}-{len(data) - 1}/{len(data)}"} if start
                        else {"Content-Length": str(len(data))})


def serve(monkeypatch, plat, archives, *, sha256=None, drop_at=None):
    """Pin `archives` (name -> bytes) for `plat` and serve them; the URLs asked for are returned, with the
    first byte asked for after a `#` when it is not 0. `drop_at` (name -> byte) ends each answer there."""
    monkeypatch.setitem(fetcher.PLATFORM_ASSETS, plat, [
        {"name": n, "sha256": sha256 or hashlib.sha256(b).hexdigest(), "size": len(b)} for n, b in archives.items()])
    asked = []

    def _urlopen(request, timeout):
        url, name = request.full_url, request.full_url.rsplit("/", 1)[1]
        start = int((request.get_header("Range") or "bytes=0-")[6:-1])
        asked.append(f"{url}#{start}" if start else url)
        return _Answer(archives[name], start, (drop_at or {}).get(name))

    monkeypatch.setattr(mmf, "urlopen", _urlopen)
    return asked


def windows_archives():
    return {"bin.zip": _zip({"audiocpp_server.exe": b"server", "ggml-cuda.dll": b"cuda"}),
            "cudart.zip": _zip({"cufft64_12.dll": b"fft"})}


def install_marker(root: Path, **changes):
    root.mkdir(parents=True, exist_ok=True)
    binary = root / fetcher.server_binary_name()
    binary.write_bytes(b"server")
    binary.chmod(0o755)
    pin.marker_path(root).write_text(
        json.dumps({"tag": root.parent.name, "platform": root.name, **changes}), encoding="utf-8")
    return binary


def config_of(home, **values):
    return read_config(lambda s, k, f=None: values.get(k, f), home)


def engine_of(home, **values):
    return AudioCppServer(config_of(home, **values), dpc_home=home, config_source=lambda: config_of(home, **values))


# -- the platform ------------------------------------------------------------------------


@pytest.mark.parametrize("system,machine,build,archives", [
    ("win32", "AMD64", "windows-x64-cuda13.3", ["bin-windows-x64-cuda13.3.zip", "cudart-windows-x64-cuda13.3.zip"]),
    ("darwin", "arm64", "macos-arm64-metal", ["bin-macos-arm64-metal.tar.gz"]),
    ("darwin", "x86_64", "macos-x64-cpu", ["bin-macos-x64-cpu.tar.gz"]),
    ("linux", "x86_64", "ubuntu-x64-vulkan-portable", ["bin-ubuntu-x64-vulkan-portable.tar.gz"]),
])
def test_each_platform_has_its_archives_of_the_pinned_tag(monkeypatch, system, machine, build, archives):
    on(monkeypatch, system, machine)
    assert fetcher.platform_problem() is None and fetcher.platform_tag() == build
    rows = fetcher.PLATFORM_ASSETS[build]
    assert [r["name"] for r in rows] == [f"audio-{fetcher.AUDIOCPP_RELEASE_TAG}-{a}" for a in archives]
    assert all(len(r["sha256"]) == 64 for r in rows)
    assert fetcher.size_bytes() == sum(r["size"] for r in rows) < fetcher.installed_bytes()


@pytest.mark.parametrize("system,machine,glibc,says", [
    ("linux", "aarch64", "glibc 2.39", "linux aarch64"),
    ("win32", "ARM64", None, "win32 ARM64"),
    ("freebsd14", "amd64", None, "freebsd14"),
    ("linux", "x86_64", "glibc 2.35", "this system has glibc 2.35"),
    ("linux", "x86_64", None, "none that DPC can read"),   # musl
])
def test_a_machine_with_no_build_gets_a_reason_and_no_offer(monkeypatch, home, system, machine, glibc, says):
    on(monkeypatch, system, machine, glibc)
    assert says in fetcher.platform_problem()
    with pytest.raises(ValueError, match="audio.cpp server"):
        fetcher.platform_tag()
    assert fetcher.is_present() is False
    config = config_of(home)   # reading the settings still works
    engine = AudioCppServer(config, dpc_home=home)
    assert says in engine.installed_problem() and "Download button" not in engine.installed_problem()
    info = engine.install_info()
    assert info["binary_present"] is False and info["download_name"] is None and info["size_bytes"] is None


def test_the_oldest_glibc_that_works_is_accepted(monkeypatch):
    on(monkeypatch, "linux", "x86_64", "glibc 2.38")
    assert fetcher.platform_problem() is None


@pytest.mark.parametrize("system,machine,card,backend", [
    ("win32", "AMD64", True, None),        # the server's own default, cuda
    ("win32", "AMD64", False, "cpu"),
    ("linux", "x86_64", True, "vulkan"),
    ("linux", "x86_64", False, "cpu"),
    ("darwin", "arm64", False, "metal"),
    ("darwin", "x86_64", False, "cpu"),
])
def test_the_pinned_build_is_started_on_the_backend_it_has(monkeypatch, home, system, machine, card, backend):
    on(monkeypatch, system, machine)
    monkeypatch.setattr(fetcher, "card_seen", lambda: card)
    assert fetcher.server_backend(card) == backend
    assert config_of(home).backend == backend
    # An override is a build DPC knows nothing of: no backend is passed, as before.
    assert config_of(home, audiocpp_binary=str(home / "own" / "srv")).backend is None


OLD_GTX, OLD_DRIVER, GOOD = ("596.86", "6.1"), ("579.99", "8.9"), ("580.65.06", "7.5")


@pytest.mark.parametrize("answer,backend", [
    ([OLD_GTX], "cpu"), ([OLD_DRIVER], "cpu"),
    ([GOOD], None),                           # the oldest card and driver that work
    ([("391.35", "")], "cpu"),                # a driver too old to know the compute_cap field
    ([("596.86", "")], None),                 # a new one that did not say the capability
    ([OLD_GTX, GOOD], None),                  # one good card is enough
    ([], None), ([("[N/A]", "7.5")], None),   # no answer, or one that cannot be read: tried on the card, as before
])
def test_a_card_or_driver_too_old_for_the_cuda_build_runs_it_on_the_cpu(monkeypatch, home, caplog, answer, backend):
    on(monkeypatch, "win32", "AMD64")
    monkeypatch.setattr(fetcher, "card_seen", lambda: True)
    cards(monkeypatch, *answer)
    assert config_of(home).backend == backend and config_of(home).backend == backend
    said = [r for r in caplog.records if "runs on the CPU" in r.getMessage()]
    assert len(said) == (1 if backend == "cpu" else 0), "said once, not at every read of the settings"
    # Whisper's `device: auto` follows: a CPU server that holds no card.
    monkeypatch.setattr(wp, "_audiocpp_source", lambda: config_of(home))
    monkeypatch.setattr(wp, "_card_seen", lambda: True)
    assert wp._audiocpp_auto_target() == (backend == "cpu", backend)


def test_an_old_card_does_not_move_the_vulkan_build_off_it(monkeypatch, home):
    on(monkeypatch, "linux", "x86_64")
    cards(monkeypatch, OLD_GTX)
    assert fetcher.server_backend(True) == "vulkan"


@pytest.mark.parametrize("code,out,answer", [
    (0, b"596.86, 12.0\r\n580.65.06, 7.5\r\n", [("596.86", "12.0"), GOOD]),
    (6, b"No devices were found", []), (0, b"", [])])
def test_nvidia_smi_is_read_card_by_card(monkeypatch, read_nvidia_smi, code, out, answer):
    from dpc_client_core.music import identity
    done = type("Done", (), {"returncode": code, "stdout": out})()
    monkeypatch.setattr(identity, "default_runner", lambda cmd, timeout: done)
    assert read_nvidia_smi() == answer


def test_a_driver_that_refuses_the_capability_field_is_asked_for_its_version_alone(monkeypatch, read_nvidia_smi):
    from dpc_client_core.music import identity

    def run(cmd, timeout):
        refused = "compute_cap" in cmd[1]
        return type("Done", (), {"returncode": 2 if refused else 0,
                                 "stdout": b"not a valid field to query." if refused else b"391.35\r\n"})()

    monkeypatch.setattr(identity, "default_runner", run)
    assert read_nvidia_smi() == [("391.35", "")]


@pytest.mark.parametrize("hidden,which,seen", [
    (None, "nvidia-smi", True), ("0", "nvidia-smi", True), ("-1", "nvidia-smi", False), ("", "nvidia-smi", False),
    (None, None, False)])
def test_a_card_is_seen_as_whispers_auto_device_sees_it(monkeypatch, hidden, which, seen):
    if hidden is None:
        monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    else:
        monkeypatch.setenv("CUDA_VISIBLE_DEVICES", hidden)
    monkeypatch.setattr(fetcher.shutil, "which", lambda name: which)
    assert fetcher.card_seen() is seen and wp._card_seen() is seen


# -- the install --------------------------------------------------------------------------


def test_the_archives_land_together_under_the_tag_and_platform_with_a_marker(monkeypatch, home, windows):
    archives = windows_archives()
    asked = serve(monkeypatch, fetcher.WINDOWS_X64, archives)
    assert not fetcher.is_present()
    seen = []
    binary = Path(fetcher.download(lambda done, total: seen.append((done, total))))

    root = home / "bin" / "audio.cpp" / fetcher.AUDIOCPP_RELEASE_TAG / "windows-x64-cuda13.3"
    assert binary == root / "audiocpp_server.exe" and fetcher.location() == str(root)
    assert (root / "cufft64_12.dll").is_file() and fetcher.is_present()
    base = "https://github.com/mikhashev/audio.cpp/releases/download/" + fetcher.AUDIOCPP_RELEASE_TAG
    assert asked == [f"{base}/bin.zip", f"{base}/cudart.zip"]
    total = sum(map(len, archives.values()))
    assert seen[-1] == (total, total)
    assert [p.name for p in root.parent.iterdir()] == [root.name]   # no staging, no archive left
    fetcher.download()
    assert len(asked) == 2   # installed: nothing is fetched again


@pytest.mark.parametrize("had_install", [False, True])
def test_a_wrong_sha256_leaves_no_install_and_keeps_what_was_there(monkeypatch, home, windows, had_install):
    root = fetcher.install_root()
    if had_install:   # a folder of this name that is not the pin (another tag in its marker)
        install_marker(root, tag="v0.0.1")
    serve(monkeypatch, fetcher.WINDOWS_X64, windows_archives(), sha256="0" * 64)
    with pytest.raises(ValueError, match="sha256 mismatch"):
        fetcher.install_pin()
    assert root.exists() is had_install and not fetcher.is_present()
    assert not [p for p in home.rglob("*") if p.suffix in (".part", ".zip") or p.name.endswith((".staging", ".download"))]


class _Reporter:
    """The download service's reporter, cancelling once `stop_at` bytes are here."""

    def __init__(self, stop_at=None):
        self.stop_at, self.seen, self.stages = stop_at, [], []

    def __call__(self, done, total):
        self.seen.append((done, total))

    def detail(self, done, total, **what):
        self.stages.append((what["stage"], what.get("file")))

    def cancelled(self):
        return self.stop_at is not None and bool(self.seen) and self.seen[-1][0] >= self.stop_at


@pytest.mark.parametrize("where", ["first archive", "second archive"])
def test_a_cancel_keeps_what_arrived_and_the_next_download_continues_there(monkeypatch, home, windows, where):
    archives = windows_archives()
    sizes = {n: len(b) for n, b in archives.items()}
    total = sum(sizes.values())
    asked = serve(monkeypatch, fetcher.WINDOWS_X64, archives)
    monkeypatch.setattr(mmf, "_CHUNK", 16)
    stop = 32 if where == "first archive" else sizes["bin.zip"] + 32
    with pytest.raises(mmf.DownloadCancelled):
        fetcher.download(_Reporter(stop))
    assert not fetcher.is_present() and not fetcher.install_root().exists()
    assert fetcher.size_bytes() == total - stop   # what the button and the free-space check say now

    asked.clear()
    again = _Reporter()
    fetcher.download(again)
    name = "bin.zip" if where == "first archive" else "cudart.zip"
    assert asked[0].endswith(f"/{name}#32") and len(asked) == (2 if where == "first archive" else 1)
    assert again.seen[0][0] <= stop + 16 and again.seen[-1] == (total, total)
    assert again.stages[-1] == ("unpacking", None)
    assert fetcher.is_present()
    assert [p.name for p in fetcher.install_root().parent.iterdir()] == ["windows-x64-cuda13.3"]


def test_a_connection_that_drops_for_good_keeps_what_arrived(monkeypatch, home, windows):
    archives = windows_archives()
    asked = serve(monkeypatch, fetcher.WINDOWS_X64, archives, drop_at={"bin.zip": 20})
    with pytest.raises(mmf.DownloadError, match="stopped at 20 of"):
        fetcher.download()
    assert len(asked) > 1   # tried again by itself first
    serve(monkeypatch, fetcher.WINDOWS_X64, archives)
    assert fetcher.size_bytes() == sum(map(len, archives.values())) - 20
    fetcher.download()
    assert fetcher.is_present()


@pytest.mark.parametrize("fails_at", ["bin.zip", "cudart.zip", "swap"])
def test_a_disk_that_fills_up_after_the_fetch_keeps_the_archives(monkeypatch, home, windows, fails_at):
    asked = serve(monkeypatch, fetcher.WINDOWS_X64, windows_archives())
    extract = pin.extract_archive

    def full(*a, **kw):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as m:
        if fails_at == "swap":
            m.setattr(pin, "_swap_in", full)
        else:
            m.setattr(pin, "extract_archive", lambda a, d: full() if a.name == fails_at else extract(a, d))
        with pytest.raises(OSError, match="No space left"):
            fetcher.download()
    assert not fetcher.is_present() and fetcher.size_bytes() == 0
    assert not list(home.rglob("*.staging"))
    asked.clear()
    fetcher.download()
    assert asked == [] and fetcher.is_present()
    assert [p.name for p in fetcher.install_root().parent.iterdir()] == ["windows-x64-cuda13.3"]


def test_a_whole_archive_damaged_since_the_cancel_is_fetched_again(monkeypatch, home, windows):
    archives = windows_archives()
    asked = serve(monkeypatch, fetcher.WINDOWS_X64, archives)
    with pytest.raises(mmf.DownloadCancelled):
        fetcher.download(_Reporter(len(archives["bin.zip"]) + 1))
    kept = next(home.rglob("bin.zip"))
    kept.write_bytes(b"x" * len(archives["bin.zip"]))
    asked.clear()
    fetcher.download()
    assert [u.rsplit("/", 1)[1] for u in asked][0] == "bin.zip" and fetcher.is_present()


def test_what_a_cancelled_download_of_another_pin_kept_goes_with_the_next_install(monkeypatch, home, windows):
    left = fetcher.pins_dir() / "v0.0.1" / "windows-x64-cuda13.3.download"
    left.mkdir(parents=True)
    pinned = fetcher.pins_dir() / "v0.0.1" / "windows-x64-cuda13.3"
    install_marker(pinned)
    serve(monkeypatch, fetcher.WINDOWS_X64, windows_archives())
    fetcher.download()
    assert not left.exists() and (pinned / "audiocpp_server.exe").is_file()


def test_archives_without_the_server_are_refused(monkeypatch, home, windows):
    serve(monkeypatch, fetcher.WINDOWS_X64, {"bin.zip": _zip({"readme.txt": b"no server"})})
    with pytest.raises(ValueError, match="contain no audiocpp_server.exe"):
        fetcher.install_pin()
    assert not fetcher.install_root().exists()


@pytest.mark.skipif(os.name == "nt", reason="Windows has no executable bit")
@pytest.mark.parametrize("mode", [0o755, 0o644])
def test_the_server_is_executable_whatever_mode_the_archive_gave_it(monkeypatch, home, mode):
    on(monkeypatch, "linux", "x86_64")
    serve(monkeypatch, fetcher.LINUX_X64, {"bin.tar.gz": _tar({"./audiocpp_server": b"#!/bin/sh\n"}, mode)})
    assert os.access(fetcher.install_pin(), os.X_OK)


@pytest.mark.parametrize("changes,counts", [
    ({}, True), ({"tag": "v0.9.8-mr3-acemusic"}, False), ({"platform": "windows-x64-cuda12.4"}, False)])
def test_only_a_folder_marked_as_this_tag_and_platform_is_the_pin(home, windows, changes, counts):
    install_marker(fetcher.install_root(home), **changes)
    assert fetcher.is_present() is counts and server_present(config_of(home)) is counts
    assert (engine_of(home).installed_problem() is None) is counts


def test_a_server_with_no_marker_is_not_the_pin(home, windows):
    root = fetcher.install_root(home)
    install_marker(root)
    pin.marker_path(root).unlink()
    assert not fetcher.is_present() and not server_present(config_of(home))


# -- the engine and the voice transcriber -------------------------------------------------


def test_a_configured_binary_wins_over_an_installed_pin_and_a_missing_one_is_named(home, windows):
    pinned = install_marker(fetcher.install_root(home))
    own = home / "own" / "audiocpp_server.exe"
    own.parent.mkdir()
    own.write_bytes(b"the person's build")
    own.chmod(0o755)
    assert config_of(home).binary == pinned
    config = config_of(home, audiocpp_binary=str(own))
    assert config.binary == own and config.default_binary == pinned and server_present(config)

    own.unlink()   # the neighbour: the pin is not run in its place, and is not offered
    engine = engine_of(home, audiocpp_binary=str(own))
    assert "audiocpp_binary names a file that is not there" in engine.installed_problem()
    assert str(home) not in engine.installed_problem()   # the reason reaches peers
    assert engine.install_info()["download_name"] is None


def test_a_start_refuses_with_the_install_hint_and_fetches_nothing(home, windows):
    engine = engine_of(home)
    with pytest.raises(MusicEngineError) as info:
        asyncio.run(engine.start())
    assert info.value.code == "not_installed"
    assert "Download button in the Music Player's engine settings" in info.value.message
    assert "0.86 GB" in info.value.message
    # Every model that runs on it gives the same reason.
    assert engine.ace_music_problem() == engine.whisper_problem() == engine.installed_problem() == info.value.message
    assert engine.install_info() == {"binary_present": False, "model_files_present": True, "download_name": NAME,
                                     "size_bytes": fetcher.size_bytes()}


def test_the_voice_transcriber_finds_the_pin_and_runs_it_on_its_backend(monkeypatch, home):
    on(monkeypatch, "linux", "x86_64")
    monkeypatch.setattr("platform.system", lambda: "Linux")
    monkeypatch.setattr(wp, "_audiocpp_source", lambda: config_of(home))
    package = audiocpp.WHISPER_PRECISIONS[audiocpp.WHISPER_PRECISION]
    for name in package.files:
        path = audiocpp.default_models_dir(home) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"GGUF")
    voice = AudioCppTranscriber(config_of(home), alias="turbo", dpc_home=home, config_source=lambda: config_of(home))
    assert "Download button" in voice.whisper_problem() and not wp._audiocpp_whisper_is_here()

    binary = install_marker(fetcher.install_root(home))   # downloaded while DPC runs
    assert voice.whisper_problem() is None and voice.config.binary == binary and wp._audiocpp_whisper_is_here()

    for seen, target in ((True, (False, "vulkan")), (False, (True, "cpu"))):
        monkeypatch.setattr(wp, "_card_seen", lambda seen=seen: seen)
        assert wp._audiocpp_auto_target() == target
    # The neighbour: a server of the person's own keeps the rule it had.
    monkeypatch.setattr(wp, "_audiocpp_source", lambda: config_of(home, audiocpp_binary=str(binary) + "2"))
    monkeypatch.setattr(wp, "_card_seen", lambda: True)
    assert wp._audiocpp_auto_target() == (False, None)


# -- the consent --------------------------------------------------------------------------


class _Api:
    def __init__(self):
        self.events = []

    async def broadcast_event(self, name, payload):
        self.events.append((name, payload))


class _Host(MusicCommandsMixin):
    def __init__(self, home, tmp_path, **values):
        self.settings = Settings(tmp_path)
        self.model_download_service = ModelDownloadService(llm_manager=None, settings=self.settings, local_api=_Api())
        self.engine = engine_of(home, **values)

    def _music_engine(self, engine=None):
        assert engine == "audiocpp"
        return self.engine


def test_the_press_asks_with_size_and_licence_and_the_confirm_installs(monkeypatch, home, windows, tmp_path):
    host = _Host(home, tmp_path)
    monkeypatch.setattr(mds, "_free_bytes", lambda path: 10 ** 13)

    async def run():
        first = await host.install_music_model_files("audiocpp")
        host.model_download_service.decline(NAME, remember=True)
        again = await host.install_music_model_files("audiocpp")   # the owner's own press asks again
        return first, again
    first, again = asyncio.run(run())
    assert first == again == {"status": "ok", "download_name": NAME, "asked": True}
    events = host.model_download_service.local_api.events
    assert [n for n, _ in events] == ["model_download_required"] * 2
    payload = events[0][1]
    assert payload["model_name"] == NAME and payload["size_bytes"] == 288_587_340 + 575_457_454
    assert payload["installed_bytes"] == fetcher.installed_bytes()
    assert payload["licence"]["key"] == "apache-2.0" and "NVIDIA" in payload["licence"]["note"]
    assert fetcher.AUDIOCPP_RELEASE_TAG in payload["display_name"] and fetcher.AUDIOCPP_RELEASE_TAG in payload["licence"]["url"]
    assert payload["source"] == "github.com/mikhashev/audio.cpp"
    assert not fetcher.is_present()   # asked, not fetched
    assert payload["purpose"].startswith("making songs") and "downloaded once" in payload["purpose"]

    serve(monkeypatch, fetcher.WINDOWS_X64, windows_archives())
    result = asyncio.run(host.model_download_service.download_model(NAME))
    assert result["status"] == "success", result
    assert fetcher.is_present() and host.engine.installed_problem() is None
    assert events[-1][0] == "model_download_completed"
    done = asyncio.run(host.install_music_model_files("audiocpp"))
    assert done["asked"] is False and "already here" in done["message"]


def test_the_running_download_can_be_cancelled_through_the_service(monkeypatch, home, windows, tmp_path):
    host = _Host(home, tmp_path)
    service, api = host.model_download_service, host.model_download_service.local_api
    monkeypatch.setattr(mds, "_free_bytes", lambda path: 10 ** 13)
    archives = windows_archives()
    asked = serve(monkeypatch, fetcher.WINDOWS_X64, archives)
    monkeypatch.setattr(mmf, "_CHUNK", 16)
    arrived, go = threading.Event(), threading.Event()
    read = _Answer.read

    def held(self, *a):
        arrived.set()
        assert go.wait(10)
        return read(self, *a)

    monkeypatch.setattr(_Answer, "read", held)

    async def run():
        task = asyncio.create_task(service.download_model(NAME))
        assert await asyncio.to_thread(arrived.wait, 10)
        assert service.get_status(NAME)["cancellable"] is True
        assert await service.cancel_download(NAME) == {"status": "success", "cancelled": True}
        go.set()
        return await task

    assert asyncio.run(run())["cancelled"] is True
    assert ("model_download_started", {"model_name": NAME, "cancellable": True}) in api.events
    failed = [p for n, p in api.events if n == "model_download_failed"]
    assert failed == [{"model_name": NAME, "error": mds.CANCELLED_TEXT, "cancelled": True}]
    assert service.get_status(NAME)["state"] == "missing"
    asked.clear()
    assert asyncio.run(service.download_model(NAME))["status"] == "success"
    assert asked[0].endswith("/bin.zip#16") and fetcher.is_present()


@pytest.mark.parametrize("free,refused", [("little", True), ("enough for the rest", False)])
def test_a_resumed_download_is_measured_by_what_is_left_not_by_what_was_asked(
        monkeypatch, home, windows, tmp_path, free, refused):
    host = _Host(home, tmp_path)
    service = host.model_download_service
    archives = windows_archives()
    whole = sum(map(len, archives.values()))
    serve(monkeypatch, fetcher.WINDOWS_X64, archives)
    monkeypatch.setattr(fetcher, "installed_bytes", lambda: 100)
    monkeypatch.setattr(mds, "_free_bytes", lambda path: 10 ** 13)
    asyncio.run(host.install_music_model_files("audiocpp"))   # the ask states the whole size
    with pytest.raises(mmf.DownloadCancelled):
        fetcher.download(_Reporter(len(archives["bin.zip"]) + 1))
    left = fetcher.size_bytes()
    assert left < whole
    room = int((left + 100) * 1.1)
    monkeypatch.setattr(mds, "_free_bytes", lambda path: room - 5 if free == "little" else room + 5)
    result = asyncio.run(service.download_model(NAME))
    assert (result["status"] == "error") is refused and fetcher.is_present() is not refused


@pytest.mark.parametrize("case", ["no build", "override"])
def test_the_press_says_why_when_the_pin_would_not_be_the_server(monkeypatch, home, tmp_path, case):
    on(monkeypatch, "linux", "aarch64" if case == "no build" else "x86_64")
    host = _Host(home, tmp_path, **({} if case == "no build" else {"audiocpp_binary": str(home / "gone")}))
    answer = asyncio.run(host.install_music_model_files("audiocpp"))
    assert answer["status"] == "error" and answer["code"] == "not_offered"
    assert ("no audio.cpp server for this machine" if case == "no build" else "audiocpp_binary") in answer["message"]
    assert host.model_download_service.local_api.events == []


def test_a_passed_start_is_recorded_in_the_pins_marker_and_not_beside_an_override(monkeypatch, home, windows):
    root = fetcher.install_root(home)
    install_marker(root)

    async def nothing(self):
        return None

    monkeypatch.setattr(AudioCppServer, "_probe_api_key", nothing)
    monkeypatch.setattr(AudioCppServer, "_probe_read_folders", nothing)
    own = root.parent / "own" / "audiocpp_server.exe"
    asyncio.run(engine_of(home, audiocpp_binary=str(own))._after_healthy())
    assert "start_passed_at" not in pin.read_marker(root)
    asyncio.run(engine_of(home)._after_healthy())
    assert "start_passed_at" in pin.read_marker(root) and fetcher.is_present()
