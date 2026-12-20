"""Align, Auto-align and same-style's section words follow `[music] lyrics_transcriber` (team chat 926-931,
2026-12-20): with `gigaam_asr` or `qwen3_asr` chosen and audio.cpp able to run it, each hears the separated vocals on
audio.cpp, with word times in the shape Whisper answers with, and no Whisper is loaded. With `whisper`, with a package
missing, or with a language GigaAM v4 does not hear, they ask Whisper exactly as before. The server is
`_fake_audiocpp_server.py` (mode `gigaam_words` answers word times); Whisper is a stand-in that records its calls.
"""

import asyncio
from pathlib import Path

import pytest

from dpc_client_core.managers import card_lease
from dpc_client_core.music import audiocpp as ac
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
