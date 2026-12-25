"""A batch of takes that hears one on audio.cpp (GigaAM) and the next on Whisper (review of e22606ca, Anti #957):
audio.cpp is off the card before Whisper loads, inside the job's own lease and outside it, and a cancel leaves no
orphan inference on the server. Server: `_fake_audiocpp_server.py`; Whisper is the stand-in of the sibling test."""

import asyncio
from pathlib import Path

import pytest

from dpc_client_core.managers import card_lease
from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music import commands as mc
from dpc_client_core.music.engine_base import MusicEngineError
from dpc_client_core.music.library import MusicLibraryError

from tests._card_lease_helpers import BOUND, fast, hold_open, nothing_left, until  # noqa: F401
from tests.test_align_auto_align_and_section_words_hear_on_audio_cpp_when_it_is_the_chosen_transcriber import (
    DE, RU, UK, WORDS, _rig, _spy_whisper, _track_path,
)


async def _same_style(svc, tid, language):
    return await asyncio.wait_for(
        svc._music_transcribe_for_same_style(await _track_path(svc, tid), language), BOUND * 4)


# -- P1: a batch inside the job's own audio.cpp lease -----------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
@pytest.mark.parametrize("languages, whisper_after, alive_at", [
    (("ru", "de"), 1, [False]),          # take 2 is German: audio.cpp goes off the card before Whisper loads
    (("en", "uk"), 1, [False]),          # another language it does not hear
    (("ru", "ru"), 0, []),               # neighbour: both Russian, audio.cpp stays and no Whisper loads
    (("ru", "en"), 0, []),               # neighbour: Russian then English, both on GigaAM
])
async def test_a_second_take_that_goes_to_whisper_stops_audio_cpp_first_inside_the_jobs_own_lease(
        tmp_path, monkeypatch, languages, whisper_after, alive_at):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS)
    seen = _spy_whisper(svc, engine, monkeypatch)
    done = asyncio.Event()
    holder = asyncio.create_task(hold_open(engine.card_lease, "music job J", done))
    try:
        await until(lambda: engine.card_lease._uses)
        with card_lease.ask_beside(engine.card_lease):
            for language in languages:
                await _same_style(svc, tid, language)
        assert len(svc.whisper_runs) == whisper_after and seen == alive_at
        assert engine.alive() is (whisper_after == 0)
        assert engine.card_lease.granted and engine.card_lease._uses, "the job's grant and use are kept"
    finally:
        done.set()
        await asyncio.wait_for(holder, BOUND)
        await engine.shutdown()
    await nothing_left()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
async def test_the_setting_changing_between_takes_stops_audio_cpp_before_whisper_too(tmp_path, monkeypatch):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS)
    seen = _spy_whisper(svc, engine, monkeypatch)
    done = asyncio.Event()
    holder = asyncio.create_task(hold_open(engine.card_lease, "music job J", done))
    try:
        await until(lambda: engine.card_lease._uses)
        with card_lease.ask_beside(engine.card_lease):
            await _same_style(svc, tid, "ru")
            assert engine.alive()
            svc.settings.values["lyrics_transcriber"] = "whisper"
            await _same_style(svc, tid, "ru")
        assert seen == [False] and engine.card_lease.granted and engine.card_lease._uses
    finally:
        done.set()
        await asyncio.wait_for(holder, BOUND)
        await engine.shutdown()
    await nothing_left()


# -- P2-1: outside a lease, a warm free audio.cpp is stopped before the Whisper fallback --------------------

@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
async def test_a_background_take_on_whisper_stops_a_warm_free_audio_cpp_and_the_batch_is_not_busy(tmp_path, monkeypatch):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS)
    path = await _track_path(svc, tid)
    try:
        first = await svc._music_words_on_audiocpp(path, purpose="music Auto-align", language="ru", wait_s=0.0)
        assert first is not None and engine.alive() and engine.card_lease.granted and not engine.card_lease._uses
        again = await svc._music_words_on_audiocpp(path, purpose="music Auto-align", language="de", wait_s=0.0)
        assert again is None
        await until(lambda: not engine.card_lease.granted)
        assert not engine.alive() and card_lease.queue_snapshot()["holders"] == [], "nothing of ours is in Whisper's way"
    finally:
        await engine.shutdown()
    await nothing_left()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
async def test_a_background_take_on_whisper_leaves_an_audio_cpp_with_an_open_use_alone(tmp_path, monkeypatch):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS)
    path = await _track_path(svc, tid)
    done = asyncio.Event()
    try:
        await svc._music_words_on_audiocpp(path, purpose="music Auto-align", language="ru", wait_s=0.0)
        holder = asyncio.create_task(hold_open(engine.card_lease, "someone else's run", done))
        await until(lambda: engine.card_lease._uses)
        assert await svc._music_words_on_audiocpp(path, purpose="music Auto-align", language="de", wait_s=0.0) is None
        assert engine.alive() and engine.card_lease.granted, "a server somebody uses is not ours to stop"
    finally:
        done.set()
        await asyncio.wait_for(holder, BOUND)
        await engine.shutdown()
    await nothing_left()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
async def test_an_explicit_take_on_whisper_leaves_a_warm_audio_cpp_to_the_lease(tmp_path, monkeypatch):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS)
    path = await _track_path(svc, tid)
    try:
        await svc._music_words_on_audiocpp(path, purpose="music Align", language="ru")
        assert await svc._music_words_on_audiocpp(path, purpose="music Align", language="de") is None
        assert engine.alive(), "an explicit call waits on the lease, which asks the idle engine to yield"
    finally:
        await engine.shutdown()


# -- P2-2: a language that is none ------------------------------------------------------------------------------

@pytest.mark.parametrize("language", ["unknown", "Unknown", "auto", "AUTO", "und", " und ", "xx", "mul", "zxx"])
def test_a_language_that_names_none_is_none(language):
    assert mc._primary_language(language) is None


@pytest.mark.parametrize("language, expected", [("ru-RU", "ru"), ("EN", "en"), ("rus", "ru"), ("de", "de"),
                                                ("uk_UA", "uk")])
def test_a_language_that_names_one_keeps_its_primary_code(language, expected):
    assert mc._primary_language(language) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("language", ["unknown", "auto", "und", "de"])
async def test_gigaam_is_refused_only_for_a_language_that_is_named(tmp_path, monkeypatch, language):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS)
    try:
        assert (svc._music_audiocpp_for_words(language) == "gigaam_asr") is (language != "de")
    finally:
        await engine.shutdown()


# -- P2-3: the language of what the Align will use, saved or not -----------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("text, on_audiocpp", [(UK, False), (DE, False), (RU, True)])
async def test_a_manual_align_reads_the_language_of_a_sidecar_that_is_not_stored(tmp_path, monkeypatch, text, on_audiocpp):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS)
    try:
        track = await _track_path(svc, tid)
        lines = [f"[00:{i:02d}.00]{line}" for i, line in enumerate(text.splitlines())]
        track.with_suffix(".lrc").write_text("\n".join(lines) + "\n", encoding="utf-8")
        lyrics = await svc._music_lyrics()
        assert await lyrics.load_stored(tid) is None, "nothing is stored: the chain finds the sidecar"
        try:
            await svc.align_music_lyrics(track_id=tid, overwrite_manual=True)
        except Exception:
            pass
        from tests.test_lyrics_transcribe_uses_the_chosen_transcriber_on_the_separated_vocals import _runs
        assert bool(_runs(record)) is on_audiocpp and len(svc.whisper_runs) == (0 if on_audiocpp else 1)
    finally:
        await engine.shutdown()


# -- P2-4: a cancel leaves no orphan inference ---------------------------------------------------------------------

def _record_stops(engine, monkeypatch):
    why = []
    real = engine.stop

    async def stop(reason="ui_stop", **kw):
        why.append((reason, kw.get("keep_the_card", False)))
        return await real(reason, **kw)
    monkeypatch.setattr(engine, "stop", stop)

    async def run_task(*a, **kw):
        kw["on_sent"]()   # the request reached the server, and the cancel comes while it runs
        raise asyncio.CancelledError()
    monkeypatch.setattr(engine, "run_task", run_task)
    return why


@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
async def test_a_cancelled_plain_transcribe_stops_the_server_it_started_without_the_unload(tmp_path, monkeypatch):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS, whisper=False)
    why = _record_stops(engine, monkeypatch)
    try:
        with pytest.raises(asyncio.CancelledError):
            await svc._music_transcribe_on_audiocpp("gigaam_asr", await _track_path(svc, tid), words=True)
        assert why == [(ac.CANCEL_STOP, False)] and not engine.alive()
    finally:
        await engine.shutdown()
    await nothing_left()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
@pytest.mark.parametrize("failure", [
    lambda: MusicLibraryError("transcription_failed", "stand-in"),   # the call's own error
    lambda: MusicEngineError("engine_refused", "stand-in"),          # the server's, made `transcription_failed`
    lambda: RuntimeError("stand-in"),                                # anything else
])
async def test_a_failed_plain_transcribe_keeps_the_server_warm_for_the_idle_stop(tmp_path, monkeypatch, failure):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS, whisper=False)
    why = []
    real = engine.stop

    async def stop(reason="ui_stop", **kw):
        why.append((reason, kw.get("keep_the_card", False)))
        return await real(reason, **kw)
    monkeypatch.setattr(engine, "stop", stop)

    async def run_task(*a, **kw):
        raise failure()
    monkeypatch.setattr(engine, "run_task", run_task)
    try:
        with pytest.raises(Exception):
            await svc._music_transcribe_on_audiocpp("gigaam_asr", await _track_path(svc, tid), words=True)
        assert why == [], "no stop of ours: the idle stop frees the card in time"
        assert engine.alive() and engine.card_lease.granted and not engine.card_lease._uses
    finally:
        await engine.shutdown()
    await nothing_left()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
async def test_a_cancel_inside_the_jobs_own_audio_cpp_lease_stops_the_server_and_keeps_the_grant(tmp_path, monkeypatch):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS, whisper=False)
    why = _record_stops(engine, monkeypatch)
    done = asyncio.Event()
    holder = asyncio.create_task(hold_open(engine.card_lease, "music job J", done))
    try:
        await until(lambda: engine.card_lease._uses)
        with card_lease.ask_beside(engine.card_lease):
            with pytest.raises(asyncio.CancelledError):
                await svc._music_transcribe_for_align(await _track_path(svc, tid))
        assert why == [(ac.CANCEL_STOP, True)] and not engine.alive()
        assert engine.card_lease.granted and engine.card_lease._uses, "the job's grant and use are kept"
    finally:
        done.set()
        await asyncio.wait_for(holder, BOUND)
        await engine.shutdown()
    await nothing_left()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
async def test_a_cancel_leaves_a_server_another_use_still_holds_running(tmp_path, monkeypatch):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS, whisper=False)
    path = await _track_path(svc, tid)
    done = asyncio.Event()
    try:
        await svc._music_transcribe_on_audiocpp("gigaam_asr", path, words=True)   # warm
        holder = asyncio.create_task(hold_open(engine.card_lease, "someone else's run", done))
        await until(lambda: engine.card_lease._uses)
        why = _record_stops(engine, monkeypatch)
        with pytest.raises(asyncio.CancelledError):
            await svc._music_transcribe_on_audiocpp("gigaam_asr", path, words=True)
        assert why == [] and engine.alive()
    finally:
        done.set()
        await asyncio.wait_for(holder, BOUND)
        await engine.shutdown()
    await nothing_left()


# -- P3: audio.cpp's check is made once on a refusal -----------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("call", ["align", "same_style"])
async def test_a_refusal_without_whisper_makes_the_audio_cpp_check_once(tmp_path, monkeypatch, call):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS, whisper=False)
    calls = []
    real = svc._music_audiocpp_words_check

    def counted(language=None):
        calls.append(language)
        return real(language)
    monkeypatch.setattr(svc, "_music_audiocpp_words_check", counted)
    try:
        path = await _track_path(svc, tid)
        with pytest.raises(MusicLibraryError) as err:
            await (svc._music_transcribe_for_align(path, "de") if call == "align"
                   else svc._music_transcribe_for_same_style(path, "de"))
        assert err.value.code == "transcription_unavailable" and "Russian and English" in err.value.message
        assert len(calls) == 1
    finally:
        await engine.shutdown()
