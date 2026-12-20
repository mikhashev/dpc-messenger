"""Review of 2026-12-20 (Anti, P3): a call that audio.cpp failed on and the transformers Whisper took over writes a note
for the voice settings (`_AUDIOCPP_FALLBACKS`) once it has heard the call. A providers reload that comes while the fallback
runs (a GPU alias switched to the CPU, so its `<alias>@cpu` twin is no longer routed; an alias removed) clears the notes of
every alias that no longer routes to audio.cpp (`retire_audiocpp_slots`); the note must not come back after it. It is
written only while the alias's slot is still routed, by the fact the reload itself decides by. Neighbours: a reload that
keeps the alias, and no reload, still write it."""

import asyncio

import pytest

from dpc_client_core.providers import whisper_provider as wp
from tests.test_a_transcription_server_of_its_own_runs_whisper_on_audio_cpp_beside_the_music_server import (
    a_voice, until,
)
from tests.test_a_voice_message_is_heard_by_whisper_on_audio_cpp_when_it_is_here_and_by_transformers_otherwise import (
    audiocpp_here, ffmpeg, provider, stop_all,   # noqa: F401  (the autouse fixture)
)
from tests.test_whisper_on_audio_cpp_is_stopped_at_shutdown_and_at_a_providers_reload_and_follows_the_host import (  # noqa: F401
    manager, save, world,
)


@pytest.fixture(autouse=True)
def no_notes(monkeypatch):
    monkeypatch.setattr(wp, "_AUDIOCPP_FALLBACKS", {})


def _hold_the_fallback(monkeypatch, p):
    """Hold `p`'s transformers fallback until `go` is set; `reached` says it is there."""
    reached, go = asyncio.Event(), asyncio.Event()

    async def fallback(*a, **kw):
        reached.set()
        await go.wait()
        return {"text": "heard", "provider": "local_whisper"}

    monkeypatch.setattr(p, "_transcribe_on_transformers", fallback)
    return reached, go


@pytest.mark.asyncio
@pytest.mark.parametrize("alias,device,reload_with,note_stays", [
    # a GPU alias switched to the CPU: its twin `turbo@cpu` is no longer wanted
    ("turbo@cpu", "cpu", lambda mk: [mk(alias="turbo", device="cpu")], False),
    # the alias is gone altogether
    ("turbo", "cuda", lambda mk: [], False),
    # neighbours: a reload that keeps what the call used writes the note; and so does no reload at all
    ("turbo@cpu", "cpu", lambda mk: [mk(alias="turbo", device="cuda")], True),
    ("turbo", "cuda", lambda mk: [mk(alias="turbo", device="cuda")], True),
    ("turbo", "cuda", None, True),
], ids=["twin: GPU alias to the CPU", "alias removed", "twin kept by a GPU alias", "alias kept", "no reload"])
async def test_a_reload_during_the_fallback_decides_whether_the_note_is_written(
        tmp_path, monkeypatch, alias, device, reload_with, note_stays):
    audiocpp_here(tmp_path, monkeypatch, modes="fail_run")
    p = provider(monkeypatch, alias=alias, device=device)
    reached, go = _hold_the_fallback(monkeypatch, p)
    call = asyncio.ensure_future(p.transcribe(str(a_voice(tmp_path))))
    try:
        await asyncio.wait_for(reached.wait(), 30)                         # audio.cpp failed, the fallback is running
        if reload_with is not None:
            keep = []

            def mk(**kw):
                other = provider(monkeypatch, **kw)
                keep.append(other)
                return other
            wp.retire_audiocpp_slots(reload_with(mk))                      # the reload clears what it routes no more
        assert wp._AUDIOCPP_FALLBACKS == {} or note_stays                  # nothing for the alias yet either way
        go.set()
        assert (await asyncio.wait_for(call, 30))["provider"] == "local_whisper"
        assert (alias in wp._AUDIOCPP_FALLBACKS) is note_stays
        assert (wp._AUDIOCPP_FALLBACKS.get(alias, "").startswith("audio.cpp failed on the last call")) is note_stays
    finally:
        go.set()
        await asyncio.gather(call, return_exceptions=True)
        await stop_all()
