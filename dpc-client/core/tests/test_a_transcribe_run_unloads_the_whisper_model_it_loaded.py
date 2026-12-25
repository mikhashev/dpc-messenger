"""A lyrics Transcribe run unloads the local Whisper model when the run loaded it
(Mike, 2026-11-20): with success or an error. A model already loaded before the run
(voice auto-transcribe keeps it warm) stays loaded, and so does one that another
transcription is using when the run ends.

The command layer is tested against a fake provider; the provider's own release after a run
against the real provider over a stand-in for its audio.cpp server. No model is loaded.
"""

import asyncio

import pytest

from dpc_client_core.music.commands import MusicCommandsMixin
from dpc_client_core.music.library import MusicLibraryError

from tests._whisper_lease_helpers import gpu_whisper


# -- the command layer -------------------------------------------------------------------

class _Settings:
    def __init__(self, home):
        self.dpc_home_dir = home

    def get(self, section, key, fallback=None):
        return fallback

    def get_local_transcription_enabled(self):
        return True

    def get_local_transcription_max_file_size_mb(self):
        return 25


class FakeWhisper:
    """A local_whisper provider: `transcribe` loads the model when it is not loaded."""

    def __init__(self, loaded=False, error=None, busy=False):
        self.alias = "w"
        self.config = {"type": "local_whisper"}
        self.model_name = "openai/whisper-large-v3-turbo"
        self.loaded = loaded
        self.error = error
        self.busy = busy  # another transcription is using the model when the run ends
        self.unload_calls = 0

    def is_model_loaded(self):
        return self.loaded

    async def transcribe(self, path, release_if_loaded_here=False, **card_ask):
        loaded_here = not self.loaded
        self.loaded = True
        try:
            if self.error is not None:
                raise self.error
            return {"text": "a", "language": "en", "duration": 1.0, "provider": "local_whisper",
                    "segments": [{"start": 0.0, "end": 1.0, "text": "a"}]}
        finally:
            if release_if_loaded_here and loaded_here:
                try:
                    await self.unload_if_idle()
                except Exception:
                    pass  # the real provider logs it

    async def unload_if_idle(self):
        self.unload_calls += 1
        if self.busy:
            return False
        self.loaded = False
        return True


class FakeLlm:
    def __init__(self, providers):
        self.providers = providers
        self.voice_provider = None


class _Service(MusicCommandsMixin):
    def __init__(self, home, provider):
        self.settings = _Settings(home)
        self.llm_manager = FakeLlm({"w": provider})
        self.model_download_service = None


@pytest.fixture
def audio(tmp_path):
    path = tmp_path / "song.mp3"
    path.write_bytes(b"ID3" + b"\x00" * 64)
    return path


@pytest.mark.asyncio
async def test_a_run_that_loaded_the_model_unloads_it(tmp_path, audio):
    whisper = FakeWhisper(loaded=False)
    result = await _Service(tmp_path, whisper)._music_transcribe_audio(audio)
    assert result["text"] == "a"
    assert whisper.unload_calls == 1 and whisper.loaded is False


@pytest.mark.asyncio
async def test_a_failed_run_that_loaded_the_model_unloads_it_too(tmp_path, audio):
    whisper = FakeWhisper(loaded=False, error=RuntimeError("boom"))
    with pytest.raises(MusicLibraryError) as e:
        await _Service(tmp_path, whisper)._music_transcribe_audio(audio)
    assert e.value.code == "transcription_failed"
    assert whisper.unload_calls == 1 and whisper.loaded is False


@pytest.mark.asyncio
async def test_a_model_loaded_before_the_run_stays_loaded(tmp_path, audio):
    whisper = FakeWhisper(loaded=True)
    await _Service(tmp_path, whisper)._music_transcribe_audio(audio)
    assert whisper.unload_calls == 0 and whisper.loaded is True


@pytest.mark.asyncio
async def test_a_model_in_use_by_another_transcription_stays_loaded(tmp_path, audio):
    whisper = FakeWhisper(loaded=False, busy=True)
    await _Service(tmp_path, whisper)._music_transcribe_audio(audio)
    assert whisper.unload_calls == 1 and whisper.loaded is True


@pytest.mark.asyncio
async def test_a_failing_unload_does_not_change_the_answer(tmp_path, audio):
    whisper = FakeWhisper(loaded=False)

    async def broken():
        raise RuntimeError("unload broke")
    whisper.unload_if_idle = broken
    result = await _Service(tmp_path, whisper)._music_transcribe_audio(audio)
    assert result["text"] == "a"


@pytest.mark.asyncio
async def test_the_real_provider_releases_only_a_server_its_own_call_started(monkeypatch):
    p = gpu_whisper(monkeypatch, device="cpu")
    await p.transcribe("a", release_if_loaded_here=True)
    assert p.unloads == 1 and not p.is_model_loaded()
    await p.transcribe("warm")  # starts it, stays up
    await p.transcribe("b", release_if_loaded_here=True)  # was up already
    assert p.unloads == 1 and p.is_model_loaded()
    await p.shutdown_unload(timeout=2)


@pytest.mark.asyncio
async def test_a_release_leaves_the_server_another_call_is_on(monkeypatch):
    gate = asyncio.Event()
    p = gpu_whisper(monkeypatch, device="cpu", gate=gate)
    mine = asyncio.create_task(p.transcribe("mine", release_if_loaded_here=True))
    while p.ran != ["mine"]:
        await asyncio.sleep(0.001)
    other = asyncio.create_task(p.transcribe("other"))
    while p._active_transcriptions != 2:
        await asyncio.sleep(0.001)
    gate.set()
    assert [(await call)["text"] for call in (mine, other)] == ["mine", "other"]
    assert p.unloads == 0 and p.is_model_loaded() and p._active_transcriptions == 0
    await p.shutdown_unload(timeout=2)


@pytest.mark.asyncio
async def test_a_failed_call_releases_its_use_and_its_server(monkeypatch):
    p = gpu_whisper(monkeypatch, device="cpu", load_fails=True)
    with pytest.raises(RuntimeError):
        await p.transcribe("x", release_if_loaded_here=True)
    assert p._active_transcriptions == 0 and p._drained.is_set() and not p.is_model_loaded()
