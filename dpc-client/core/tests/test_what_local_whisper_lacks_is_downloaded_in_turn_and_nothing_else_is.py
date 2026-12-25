"""The download of what local Whisper runs on (ADR-058, the retirement amendment): the audio.cpp server, then its Whisper
package, each by the one download path (`ModelDownloadService.download_model`), each once.

- The settings' Download fetches what is missing and no more; a download that did not succeed is its answer, and one that
  succeeded and is still not seen is said instead of fetched again.
- The Hugging Face Whisper of earlier versions is no name DPC downloads, and is never deleted: the consent text says so.
- The preload offers the download of what is missing, for the alias it checked.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from dpc_client_core import model_download_service as mds
from dpc_client_core.managers import audiocpp_fetcher
from dpc_client_core.managers.music_model_fetcher import AUDIOCPP_WHISPER_LARGE_V3_TURBO_MODELS as PACKAGE
from dpc_client_core.model_download_service import ModelDownloadService
from dpc_client_core.providers.base import ModelNotCachedError
from dpc_client_core.settings import Settings
from dpc_client_core.voice_service import VoiceService

SERVER, WHISPER = audiocpp_fetcher.DOWNLOAD_NAME, PACKAGE.DOWNLOAD_NAME


class Whisper:
    """A `local_whisper` alias that lacks `missing`, in order, until each has been downloaded."""

    def __init__(self, *missing, alias="turbo", never_seen=False):
        self.alias, self.config, self.missing = alias, {"type": "local_whisper"}, list(missing)
        self.never_seen = never_seen
        self.is_model_loaded = lambda: False

    async def ensure_model_loaded(self):
        if self.missing:
            raise ModelNotCachedError(self.missing[0], "/cache")

    def arrived(self, name):
        if not self.never_seen:
            self.missing.remove(name)


def voice(whisper, answer=None):
    fetched = []

    async def download_model(name, provider_alias=None):
        fetched.append((name, provider_alias))
        if answer is not None:
            return answer
        whisper.arrived(name)
        return {"status": "success", "model_name": name}

    downloads = SimpleNamespace(download_model=download_model, maybe_emit_required=AsyncMock(return_value=True))
    with patch.object(VoiceService, "_load_voice_transcription_settings", lambda self: None):
        svc = VoiceService(llm_manager=SimpleNamespace(providers={whisper.alias: whisper}), settings=MagicMock(),
                           local_api=SimpleNamespace(broadcast_event=AsyncMock()))
    svc.model_download_service = downloads
    return svc, fetched


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [(SERVER, WHISPER), (WHISPER,), (SERVER,), ()])
async def test_the_server_and_the_package_are_downloaded_in_turn_and_only_what_is_missing(missing):
    svc, fetched = voice(Whisper(*missing))
    answer = await svc.download_whisper_model("turbo")
    assert answer["status"] == "success" and fetched == [(name, "turbo") for name in missing]
    assert answer["model_name"] == (missing[-1] if missing else None)


@pytest.mark.asyncio
async def test_a_download_that_did_not_succeed_ends_it_with_its_own_answer():
    running = {"status": "already_downloading", "model_name": SERVER}
    svc, fetched = voice(Whisper(SERVER, WHISPER), answer=running)
    assert await svc.download_whisper_model() == running
    assert [name for name, _ in fetched] == [SERVER]


@pytest.mark.asyncio
async def test_what_was_downloaded_and_is_still_not_seen_is_said_and_not_fetched_again():
    svc, fetched = voice(Whisper(WHISPER, never_seen=True))
    answer = await asyncio.wait_for(svc.download_whisper_model("turbo"), 5)
    assert answer["status"] == "error" and WHISPER in answer["error"]
    assert [name for name, _ in fetched] == [WHISPER]


@pytest.mark.asyncio
async def test_a_reason_no_download_cures_is_the_answer_and_nothing_is_fetched():
    whisper = Whisper()
    whisper.ensure_model_loaded = AsyncMock(side_effect=RuntimeError("ffmpeg is not on PATH"))
    svc, fetched = voice(whisper)
    answer = await svc.download_whisper_model("turbo")
    assert (answer["status"], answer["error"]) == ("error", "ffmpeg is not on PATH") and fetched == []


@pytest.mark.asyncio
async def test_the_preload_offers_the_download_of_what_is_missing_and_of_nothing_else():
    svc, _ = voice(Whisper(SERVER, WHISPER))
    assert (await svc.preload_whisper_model("turbo"))["status"] == "error"
    offer = svc.model_download_service.maybe_emit_required
    offer.assert_awaited_once()
    assert offer.await_args.args == (SERVER,) and offer.await_args.kwargs["provider_alias"] == "turbo"
    broken = Whisper()
    broken.ensure_model_loaded = AsyncMock(side_effect=RuntimeError("ffmpeg is not on PATH"))
    svc, _ = voice(broken)
    assert (await svc.preload_whisper_model("turbo"))["error"] == "ffmpeg is not on PATH"
    svc.model_download_service.maybe_emit_required.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["openai/whisper-large-v3-turbo", "openai/whisper-small", "org/whisper-x"])
async def test_a_hugging_face_whisper_is_no_name_dpc_downloads_even_when_an_alias_is_set_to_it(tmp_path, name):
    alias = SimpleNamespace(alias="turbo", config={"type": "local_whisper", "model": name})
    svc = ModelDownloadService(llm_manager=SimpleNamespace(providers={"turbo": alias}), settings=Settings(tmp_path),
                               local_api=SimpleNamespace(broadcast_event=AsyncMock()))
    svc.download_embedding_model = AsyncMock()
    answer = await svc.download_model(name, "turbo")
    assert answer["status"] == "error"
    svc.download_embedding_model.assert_not_awaited()


def test_both_are_names_the_dialog_can_ask_about_and_the_package_says_what_becomes_of_the_old_copy():
    assert {SERVER, WHISPER} <= set(mds._KNOWN_CONSENT_MODELS) and {SERVER, WHISPER} <= set(mds._OTHER_DOWNLOADS)
    words = " ".join(str(value) for value in mds._KNOWN_CONSENT_MODELS[WHISPER].values()) + str(PACKAGE.NOTE)
    assert "no longer" in words and "not delete" in words
