"""Align, Auto-align and same-style's section words follow `[music] lyrics_transcriber` (team chat 926-931,
2026-12-20): with `gigaam_asr` or `qwen3_asr` chosen and audio.cpp able to run it, each hears the separated vocals on
audio.cpp, with word times in the shape Whisper answers with, and no Whisper is loaded. With `whisper`, with a package
missing, or with a language GigaAM v4 does not hear, they ask Whisper exactly as before. The server is
`_fake_audiocpp_server.py` (mode `gigaam_words` answers word times); Whisper is a stand-in that records its calls.
"""

import asyncio
import contextlib
from pathlib import Path

import pytest

from dpc_client_core.managers import card_lease
from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music.engine_base import MusicEngineError
from dpc_client_core.music.library import MusicLibraryError
from dpc_client_core.music.lyrics_align import extract_whisper_words

from tests._card_lease_helpers import BOUND, fast, hold_open, music, nothing_left, until  # noqa: F401
from tests.test_lyrics_transcribe_uses_the_chosen_transcriber_on_the_separated_vocals import (
    GIGAAM, QWEN, SEP, _Service, _leftovers, _runs, _setup,
)

LYRICS = "first line\nsecond line"
WORDS = "separation,gigaam_words"
WHISPER_RESULT = {"text": "from whisper", "language": "ru", "duration": 10.0, "provider": "local_whisper", "model": "w",
                  "words": [{"word": "first", "start": 0.5, "end": 0.9}, {"word": "line", "start": 1.0, "end": 1.4}],
                  "segments": []}


class _Svc(_Service):
    """The mixin with a Whisper stand-in (`whisper` is None for a machine without one) that records its calls."""

    def __init__(self, home, values, whisper=True):
        super().__init__(home, values)
        self.whisper_here = whisper
        self.whisper_runs = []

    def _music_pick_local_whisper(self):
        return object() if self.whisper_here else None

    async def _music_run_local_whisper(self, provider, path, **kwargs):
        self.whisper_runs.append({"path": path, **kwargs})
        return dict(WHISPER_RESULT)


async def _rig(tmp_path, monkeypatch, *, whisper=True, **kw):
    svc, tid, record, engine = await _setup(tmp_path, monkeypatch, **kw)
    svc.__class__ = _Svc
    svc.whisper_here, svc.whisper_runs = whisper, []
    return svc, tid, record, engine, None


async def _track_path(svc, tid) -> Path:
    return Path((await svc._music()).get_track_path(tid))


def _models(record):
    return [r["model"] for r in _runs(record)]


# -- Align ---------------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_align_hears_the_separated_vocals_on_audio_cpp_and_answers_whispers_word_shape(tmp_path, monkeypatch):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS)
    try:
        result = await svc._music_transcribe_for_align(await _track_path(svc, tid))
        sep, asr = _runs(record)
        assert sep["model"] == "mel_band_roformer" and asr["model"] == "gigaam_asr"
        assert asr["request"]["return_timestamps"] is True
        # The shape Whisper answers with: [{word, start, end}] in seconds, read by the alignment as it is.
        assert result["words"] == [{"word": "first", "start": 1.0, "end": 1.4}, {"word": "line", "start": 1.5, "end": 2.4},
                                   {"word": "second", "start": 3.0, "end": 3.4}, {"word": "line", "start": 3.5, "end": 4.4}]
        assert [w["word"] for w in extract_whisper_words(result)] == ["first", "line", "second", "line"]
        assert result["provider"] == "audio.cpp" and result["duration"] == 10.0
        assert svc.whisper_runs == [] and _leftovers(tmp_path / "dpc") == []
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_a_whole_align_with_gigaam_stores_the_lyrics_with_the_models_times(tmp_path, monkeypatch):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS)
    try:
        lyrics = await svc._music_lyrics()
        res = await lyrics.align(tid, lyrics_text=LYRICS, transcriber=svc._music_transcribe_for_align)
        assert res["alignment"]["matched_words"] == 4 and svc.whisper_runs == []
        stored = lyrics.lyrics_path(tid).read_text(encoding="utf-8")
        assert '"aligned"' in stored
        assert _models(record) == ["mel_band_roformer", "gigaam_asr"]
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("setting", [None, "whisper"])
async def test_align_with_whisper_chosen_asks_whisper_as_before_and_starts_no_engine(tmp_path, monkeypatch, setting):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber=setting, modes=WORDS)
    try:
        result = await svc._music_transcribe_for_align(await _track_path(svc, tid))
        assert result["text"] == "from whisper" and len(svc.whisper_runs) == 1
        assert svc.whisper_runs[0]["purpose"] == "music Align" and svc.whisper_runs[0]["bound_s"] is None
        assert not engine.alive() and not (record / "starts.jsonl").exists()
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_align_with_gigaam_chosen_but_its_package_missing_asks_whisper_as_before(tmp_path, monkeypatch):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS,
                                             packages=(SEP, QWEN))
    try:
        result = await svc._music_transcribe_for_align(await _track_path(svc, tid))
        assert result["text"] == "from whisper" and len(svc.whisper_runs) == 1
        assert not engine.alive() and not (record / "starts.jsonl").exists()
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_align_with_the_separator_missing_asks_whisper_too(tmp_path, monkeypatch):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS,
                                             packages=(GIGAAM, QWEN))
    try:
        assert (await svc._music_transcribe_for_align(await _track_path(svc, tid)))["text"] == "from whisper"
        assert not (record / "starts.jsonl").exists()
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_align_with_gigaam_and_no_whisper_at_all_still_runs_on_audio_cpp(tmp_path, monkeypatch):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS, whisper=False)
    try:
        result = await svc._music_transcribe_for_align(await _track_path(svc, tid))
        assert len(result["words"]) == 4
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_align_without_whisper_and_without_audio_cpp_is_refused_as_before(tmp_path, monkeypatch):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="whisper", whisper=False)
    try:
        with pytest.raises(MusicLibraryError) as err:
            await svc._music_transcribe_for_align(await _track_path(svc, tid))
        assert err.value.code == "transcription_unavailable"
    finally:
        await engine.shutdown()


# -- qwen3_asr: never used for word times (they need a forced aligner DPC does not register) ---------------

@pytest.mark.asyncio
@pytest.mark.parametrize("modes", ["separation", "separation,qwen_segments"])
async def test_qwen3_chosen_gives_align_to_whisper_and_runs_nothing_on_audio_cpp(tmp_path, monkeypatch, modes):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="qwen3_asr", modes=modes)
    try:
        result = await svc._music_transcribe_for_align(await _track_path(svc, tid))
        assert result["text"] == "from whisper" and len(svc.whisper_runs) == 1
        assert not engine.alive() and not (record / "starts.jsonl").exists() and _runs(record) == []
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_qwen3_chosen_and_no_whisper_is_align_refused_as_before(tmp_path, monkeypatch):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="qwen3_asr", whisper=False)
    try:
        with pytest.raises(MusicLibraryError) as err:
            await svc._music_transcribe_for_align(await _track_path(svc, tid))
        assert err.value.code == "transcription_unavailable"
        assert _runs(record) == [] and not (record / "starts.jsonl").exists()
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_qwen3_chosen_auto_align_and_the_probes_use_whisper_only(tmp_path, monkeypatch):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="qwen3_asr")
    try:
        await svc._music_auto_align_take(track_id=tid, path=await _track_path(svc, tid), lyrics=LYRICS, duration_s=10.0)
        assert len(svc.whisper_runs) == 1 and svc.whisper_runs[0]["purpose"] == "music Auto-align"
        assert _runs(record) == [] and not (record / "starts.jsonl").exists()
    finally:
        await engine.shutdown()
    svc.whisper_here = False
    assert svc._music_transcribe_needs_card() is False and svc._music_auto_align_needs_card() is False


# -- same-style's section words -------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("language", [None, "ru", "RU", "en"])
async def test_same_style_hears_a_russian_or_english_section_on_audio_cpp_with_gigaam(tmp_path, monkeypatch, language):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS)
    try:
        result = await svc._music_transcribe_for_same_style(await _track_path(svc, tid), language)
        assert len(result["words"]) == 4 and result["provider"] == "audio.cpp"
        assert _models(record) == ["mel_band_roformer", "gigaam_asr"] and svc.whisper_runs == []
        assert "language" not in _runs(record)[1]["request"]       # GigaAM v4 is given no language, as Transcribe
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("language", ["de", "ja", "es"])
async def test_same_style_asks_whisper_for_a_language_gigaam_does_not_hear(tmp_path, monkeypatch, language):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS)
    try:
        result = await svc._music_transcribe_for_same_style(await _track_path(svc, tid), language)
        assert result["text"] == "from whisper"
        assert svc.whisper_runs[0]["language"] == language and svc.whisper_runs[0]["purpose"] == "music Same style"
        assert not (record / "starts.jsonl").exists()
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("language", [None, "ru", "de"])
async def test_same_style_with_qwen3_asks_whisper_whatever_the_language(tmp_path, monkeypatch, language):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="qwen3_asr",
                                             modes="separation,qwen_segments")
    try:
        result = await svc._music_transcribe_for_same_style(await _track_path(svc, tid), language)
        assert result["text"] == "from whisper" and _runs(record) == []
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_same_style_with_whisper_chosen_asks_whisper_as_before(tmp_path, monkeypatch):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="whisper", modes=WORDS)
    try:
        result = await svc._music_transcribe_for_same_style(await _track_path(svc, tid), "ru")
        assert result["text"] == "from whisper" and not (record / "starts.jsonl").exists()
    finally:
        await engine.shutdown()


# -- Auto-align -----------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_auto_align_with_gigaam_aligns_on_audio_cpp_without_loading_whisper(tmp_path, monkeypatch):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS, whisper=False)
    try:
        assert await asyncio.to_thread(svc._music_auto_align_needs_card) is True
        await svc._music_auto_align_take(track_id=tid, path=await _track_path(svc, tid), lyrics=LYRICS, duration_s=10.0)
        assert _models(record) == ["mel_band_roformer", "gigaam_asr"] and svc.whisper_runs == []
        stored = (await svc._music_lyrics()).lyrics_path(tid).read_text(encoding="utf-8")
        assert '"aligned"' in stored
        assert _leftovers(tmp_path / "dpc") == []
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_auto_align_with_whisper_chosen_runs_the_non_evicting_whisper_as_before(tmp_path, monkeypatch):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="whisper", modes=WORDS)
    try:
        await svc._music_auto_align_take(track_id=tid, path=await _track_path(svc, tid), lyrics=LYRICS, duration_s=10.0)
        assert len(svc.whisper_runs) == 1
        run = svc.whisper_runs[0]
        assert run["purpose"] == "music Auto-align" and run["non_evicting"] is True and run["bound_s"] == 0.0
        assert not (record / "starts.jsonl").exists()
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_auto_align_with_gigaam_chosen_but_a_package_missing_runs_whisper_as_before(tmp_path, monkeypatch):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS,
                                             packages=(SEP, QWEN))
    try:
        await svc._music_auto_align_take(track_id=tid, path=await _track_path(svc, tid), lyrics=LYRICS, duration_s=10.0)
        assert len(svc.whisper_runs) == 1 and not (record / "starts.jsonl").exists()
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_auto_align_skips_when_neither_whisper_nor_audio_cpp_can_hear(tmp_path, monkeypatch):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS,
                                             packages=(SEP, QWEN), whisper=False)
    try:
        assert await svc._music_auto_align_take(track_id=tid, path=await _track_path(svc, tid), lyrics=LYRICS) is None
        assert not (record / "starts.jsonl").exists() and svc.whisper_runs == []
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_auto_align_on_audio_cpp_never_waits_for_a_busy_card_and_says_it_was_refused(tmp_path, monkeypatch):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS, whisper=False)
    seen = []
    real = engine.in_use

    def in_use(what, **kw):
        seen.append((what, kw.get("wait_s")))
        raise card_lease.LeaseSkipped("the card is not free right now", "music:audiocpp", "audio.cpp")
    monkeypatch.setattr(engine, "in_use", in_use)
    try:
        assert await svc._music_auto_align_take(track_id=tid, path=await _track_path(svc, tid), lyrics=LYRICS) is False
        assert seen == [("music Auto-align", 0.0)] and not (record / "starts.jsonl").exists()
        # An explicit Align waits as Transcribe does: no wait_s=0.
        monkeypatch.setattr(engine, "in_use", real)
        await svc._music_transcribe_for_align(await _track_path(svc, tid))
    finally:
        await engine.shutdown()


# -- the probes the runner asks before it stops its engine --------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("setting, packages, whisper, expected", [
    ("gigaam_asr", (SEP, QWEN, GIGAAM), False, True),          # audio.cpp asks for the card, Whisper or not
    ("gigaam_asr", (SEP, QWEN), False, False),                 # its package missing and no Whisper: nothing asks
    ("whisper", (SEP, QWEN, GIGAAM), False, False),            # Whisper chosen and none here
])
async def test_the_probes_say_the_card_is_asked_for_when_audio_cpp_will_hear(tmp_path, monkeypatch, setting, packages,
                                                                            whisper, expected):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber=setting, packages=packages,
                                             whisper=whisper)
    try:
        assert await asyncio.to_thread(svc._music_transcribe_needs_card) is expected
        assert await asyncio.to_thread(svc._music_auto_align_needs_card) is expected
    finally:
        await engine.shutdown()


# -- the card: inside a job's own use of it ---------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
async def test_beside_a_job_on_another_engine_audio_cpp_runs_and_is_stopped_so_the_card_goes_back(tmp_path, monkeypatch):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS, whisper=False)
    job = music("yue2")                       # the job's engine: stopped, its grant kept, its use open
    done = asyncio.Event()
    holder = asyncio.create_task(hold_open(job.lease, "music job J", done))
    try:
        await until(lambda: job.lease._uses)
        with card_lease.ask_beside(job.lease):
            result = await asyncio.wait_for(
                svc._music_transcribe_for_same_style(await _track_path(svc, tid), "ru"), BOUND * 4)
        assert len(result["words"]) == 4 and _models(record) == ["mel_band_roformer", "gigaam_asr"]
        assert not engine.alive() and not engine.card_lease.granted, "the card is the job's again"
        assert job.lease.granted and job.lease._uses
    finally:
        done.set()
        await asyncio.wait_for(holder, BOUND)
        await engine.shutdown()
    await nothing_left()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
async def test_a_job_already_on_audio_cpp_opens_one_more_use_of_its_own_lease(tmp_path, monkeypatch):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS, whisper=False)
    done = asyncio.Event()
    holder = asyncio.create_task(hold_open(engine.card_lease, "music job J", done))
    try:
        await until(lambda: engine.card_lease._uses)
        with card_lease.ask_beside(engine.card_lease):
            result = await asyncio.wait_for(svc._music_transcribe_for_align(await _track_path(svc, tid)), BOUND * 4)
        assert len(result["words"]) == 4
        assert engine.card_lease.granted and len(engine.card_lease._uses) == 1, "its own use is the one left"
    finally:
        done.set()
        await asyncio.wait_for(holder, BOUND)
        await engine.shutdown()
    await nothing_left()


# -- review fixes (Anti #938, Zcode #939, 2026-12-20) ------------------------------------------------------

RU = "Я иду по улице\nИ вижу как ты смотришь на меня\nЭто всё что было с нами"
UK = "Я йду по вулиці\nІ бачу як ти дивишся на мене\nЦе все що було з нами їхнє"
EN = "I walk down the street and I see you\nYou look at me and I know that the night is long\nThis is all we had"
DE = ("Ich gehe durch die Straße und ich sehe dich\nDu schaust mich an und ich weiß nicht was das ist\n"
      "Das ist alles was wir hatten")
NOTHING = "la la la\nla la"


def _spy_whisper(svc, engine, monkeypatch):
    """Whisper's stand-in also records whether audio.cpp was still running when it was reached."""
    alive_at = []
    real = svc._music_run_local_whisper

    async def spy(provider, path, **kwargs):
        alive_at.append(engine.alive())
        return await real(provider, path, **kwargs)
    monkeypatch.setattr(svc, "_music_run_local_whisper", spy)
    return alive_at


@pytest.mark.asyncio
@pytest.mark.parametrize("whisper", [True, False])
async def test_an_empty_gigaam_answer_is_no_speech_and_never_loads_whisper(tmp_path, monkeypatch, whisper):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr",
                                             modes="separation,gigaam_empty", whisper=whisper)
    try:
        lyrics = await svc._music_lyrics()
        with pytest.raises(MusicLibraryError) as err:
            await lyrics.align(tid, lyrics_text=LYRICS, transcriber=svc._music_transcribe_for_align)
        assert err.value.code == "no_speech" and svc.whisper_runs == []
        assert _models(record) == ["mel_band_roformer", "gigaam_asr"]
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_an_empty_gigaam_answer_in_same_style_hears_nothing_and_asks_no_whisper(tmp_path, monkeypatch):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr",
                                             modes="separation,gigaam_empty")
    try:
        result = await svc._music_transcribe_for_same_style(await _track_path(svc, tid), "ru")
        assert result["words"] == [] and result["segments"] == [] and result["text"] == ""
        assert svc.whisper_runs == []
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
@pytest.mark.parametrize("modes", ["separation,gigaam_text_only", "separation"])
async def test_a_gigaam_answer_with_text_but_no_word_times_goes_to_whisper_with_audio_cpp_stopped_first(
        tmp_path, monkeypatch, modes):
    # `separation` alone: the fake answers segments and no words (the neighbour: times of lines, not of words)
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=modes)
    alive_at = _spy_whisper(svc, engine, monkeypatch)
    done = asyncio.Event()
    holder = asyncio.create_task(hold_open(engine.card_lease, "music job J", done))
    try:
        await until(lambda: engine.card_lease._uses)
        with card_lease.ask_beside(engine.card_lease):
            result = await asyncio.wait_for(svc._music_transcribe_for_align(await _track_path(svc, tid)), BOUND * 4)
        assert result["text"] == "from whisper" and alive_at == [False], "audio.cpp is off the card before Whisper"
        assert engine.card_lease.granted and engine.card_lease._uses, "the job's grant and use are kept"
    finally:
        done.set()
        await asyncio.wait_for(holder, BOUND)
        await engine.shutdown()
    await nothing_left()


@pytest.mark.asyncio
async def test_a_gigaam_answer_with_no_word_times_and_no_whisper_is_returned_for_the_lines_it_has(tmp_path, monkeypatch):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr",
                                             modes="separation,gigaam_text_only", whisper=False)
    try:
        result = await svc._music_transcribe_for_same_style(await _track_path(svc, tid), "ru")
        assert result["words"] == [] and result["text"] == "first line second line" and svc.whisper_runs == []
    finally:
        await engine.shutdown()


# -- P1-3: a grant that opened a use and brought no engine up is let go --------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("wait_s, code", [(None, "transcription_failed"), (0.0, "card_busy")])
async def test_a_run_refused_before_the_engine_started_leaves_no_grant_on_the_card(tmp_path, monkeypatch, wait_s, code):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS)
    engines = svc._music_engine_set()

    @contextlib.asynccontextmanager
    async def busy(key, wait=True):
        raise MusicEngineError("engine_busy", "another engine is starting")
        yield
    monkeypatch.setattr(engines, "exclusive", busy)
    try:
        with pytest.raises(MusicLibraryError) as err:
            await svc._music_transcribe_on_audiocpp("gigaam_asr", await _track_path(svc, tid), wait_s=wait_s, words=True)
        assert err.value.code == code
        await until(lambda: not engine.card_lease.granted)
        assert not engine.alive()
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_a_run_that_started_the_engine_keeps_the_warm_grant_for_the_idle_stop(tmp_path, monkeypatch):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS)
    try:
        await svc._music_transcribe_on_audiocpp("gigaam_asr", await _track_path(svc, tid), words=True)
        await asyncio.sleep(0.05)
        assert engine.alive() and engine.card_lease.granted and not engine.card_lease._uses
    finally:
        await engine.shutdown()


# -- P2: a cancel stops without the unload ----------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
@pytest.mark.parametrize("fail", [asyncio.CancelledError, MusicLibraryError])
async def test_a_cancel_beside_a_job_stops_audio_cpp_without_waiting_for_the_unload(tmp_path, monkeypatch, fail):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS, whisper=False)
    job = music("yue2")
    done = asyncio.Event()
    holder = asyncio.create_task(hold_open(job.lease, "music job J", done))
    why = []
    real_stop = engine.stop

    async def stop(reason="ui_stop", **kw):
        why.append(reason)
        return await real_stop(reason, **kw)
    monkeypatch.setattr(engine, "stop", stop)

    async def run_task(*a, **kw):
        raise MusicLibraryError("transcription_failed", "stand-in") if fail is MusicLibraryError else fail()
    monkeypatch.setattr(engine, "run_task", run_task)
    try:
        await until(lambda: job.lease._uses)
        with card_lease.ask_beside(job.lease):
            with pytest.raises((asyncio.CancelledError, MusicLibraryError)):
                await asyncio.wait_for(svc._music_transcribe_for_align(await _track_path(svc, tid)), BOUND * 4)
        # a cancel stops at once (`CANCEL_STOP`); an ordinary failure keeps the stop that unloads first
        assert why == [ac.CANCEL_STOP if fail is asyncio.CancelledError else "swap"]
    finally:
        done.set()
        await asyncio.wait_for(holder, BOUND)
        await engine.shutdown()
    await nothing_left()


# -- P2: the refusal names audio.cpp's reason when it was the chosen transcriber ---------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("call", ["align", "same_style"])
async def test_without_whisper_the_refusal_names_why_audio_cpp_could_not_hear_it_either(tmp_path, monkeypatch, call):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS,
                                             packages=(SEP, QWEN), whisper=False)
    try:
        path = await _track_path(svc, tid)
        with pytest.raises(MusicLibraryError) as err:
            await (svc._music_transcribe_for_align(path) if call == "align"
                   else svc._music_transcribe_for_same_style(path, "ru"))
        reason = svc._music_audiocpp_problem("gigaam_asr", engine)
        assert err.value.code == "transcription_unavailable" and reason and reason in err.value.message
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_without_whisper_a_language_gigaam_does_not_hear_is_said_in_the_refusal(tmp_path, monkeypatch):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS, whisper=False)
    try:
        with pytest.raises(MusicLibraryError) as err:
            await svc._music_transcribe_for_same_style(await _track_path(svc, tid), "de")
        assert err.value.code == "transcription_unavailable" and "Russian and English" in err.value.message
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("setting", ["whisper", "qwen3_asr"])
async def test_without_whisper_and_another_transcriber_chosen_the_refusal_is_as_before(tmp_path, monkeypatch, setting):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber=setting, modes=WORDS,
                                             packages=(SEP, QWEN), whisper=False)
    try:
        with pytest.raises(MusicLibraryError) as err:
            await svc._music_transcribe_for_align(await _track_path(svc, tid))
        assert "audio.cpp" not in err.value.message
    finally:
        await engine.shutdown()


# -- P2: the language is normalised before it is compared ----------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("language, hears", [("ru-RU", True), ("EN", True), ("en_US", True), ("  ru  ", True),
                                             ("   ", True), (None, True), ("", True),
                                             ("de", False), ("uk-UA", False), ("nl", False)])
async def test_the_language_gigaam_is_asked_for_is_normalised(tmp_path, monkeypatch, language, hears):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS)
    try:
        assert (svc._music_audiocpp_for_words(language) == "gigaam_asr") is hears
    finally:
        await engine.shutdown()


# -- P1-4: the language of Auto-align's lyrics and of the stored lyrics of a manual Align ------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("text, on_audiocpp", [(RU, True), (EN, True), (UK, False), (DE, False), (NOTHING, True)])
async def test_auto_align_hears_only_a_russian_or_english_text_on_gigaam(tmp_path, monkeypatch, text, on_audiocpp):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS)
    try:
        await svc._music_auto_align_take(track_id=tid, path=await _track_path(svc, tid), lyrics=text, duration_s=10.0)
        assert bool(_runs(record)) is on_audiocpp and len(svc.whisper_runs) == (0 if on_audiocpp else 1)
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_auto_align_of_a_foreign_text_without_whisper_is_skipped_and_starts_no_engine(tmp_path, monkeypatch):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS, whisper=False)
    try:
        assert await svc._music_auto_align_take(track_id=tid, path=await _track_path(svc, tid), lyrics=UK) is None
        assert not (record / "starts.jsonl").exists() and svc.whisper_runs == []
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("text, on_audiocpp", [(RU, True), (EN, True), (UK, False), (DE, False), (NOTHING, True)])
async def test_a_manual_align_takes_the_language_from_the_stored_lyrics(tmp_path, monkeypatch, text, on_audiocpp):
    svc, tid, record, engine, _ = await _rig(tmp_path, monkeypatch, transcriber="gigaam_asr", modes=WORDS)
    try:
        lyrics = await svc._music_lyrics()
        await lyrics.save_manual(tid, "\n".join(f"[00:{i:02d}.00]{line}" for i, line in enumerate(text.splitlines())))
        try:
            await svc.align_music_lyrics(track_id=tid, overwrite_manual=True)
        except Exception:
            pass
        assert bool(_runs(record)) is on_audiocpp and len(svc.whisper_runs) == (0 if on_audiocpp else 1)
    finally:
        await engine.shutdown()


# -- P1-4: the section of a same-style job is heard in the source track's language ---------------------------------

class _SectionRunner:
    _transcribe = object()   # a runner with a Whisper

    def __init__(self, tmp_path, record):
        self.generated_root, self.record, self.languages = tmp_path, record, []

    async def _lyrics_get(self, track_id):
        return self.record

    async def _library(self):
        return type("Lib", (), {"get_track_path": staticmethod(lambda track_id: None)})()

    async def _get(self, job_id):
        return {"track_id": "t1"}

    async def _transcribe_in_the_jobs_use(self, job_id, engine, paths, language=None):
        self.languages.append(language)
        return [{"text": "x", "words": [], "segments": []} for _ in paths]


@pytest.mark.asyncio
@pytest.mark.parametrize("text, expected", [(RU, "ru"), (EN, "en"), (UK, "uk"), (DE, "de"), (NOTHING, None)])
async def test_a_same_style_section_is_heard_with_the_source_tracks_language(tmp_path, monkeypatch, text, expected):
    from dpc_client_core.music import similar
    monkeypatch.setattr(similar, "_write_mono", lambda *a, **k: [1.0])
    runner = _SectionRunner(tmp_path, {"lines": [{"text": line} for line in text.splitlines()]})
    prepared = similar._Prepared(seed=1, dress=None, files=[], source_wav=tmp_path / "s.wav")
    params = {"source_section": {"start_s": 0.0, "end_s": 10.0}}
    await similar._hear_section(runner, "j1", params, prepared, None)
    assert runner.languages == [expected]


@pytest.mark.asyncio
async def test_a_same_style_section_of_a_track_with_no_stored_lyrics_is_heard_with_no_language(tmp_path, monkeypatch):
    from dpc_client_core.music import similar
    monkeypatch.setattr(similar, "_write_mono", lambda *a, **k: [1.0])
    runner = _SectionRunner(tmp_path, None)
    prepared = similar._Prepared(seed=1, dress=None, files=[], source_wav=tmp_path / "s.wav")
    await similar._hear_section(runner, "j1", {"source_section": {"start_s": 0.0, "end_s": 10.0}}, prepared, None)
    assert runner.languages == [None]
