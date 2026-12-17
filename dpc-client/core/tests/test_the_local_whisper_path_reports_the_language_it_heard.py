"""The local transformers Whisper path asks the pipeline for the language it heard (`return_language`), so a
transcription of sung vocals carries one instead of "unknown" (Mike's call (a), team chat 434: ask Whisper, do not
guess it from the script).

transformers 4.57.6 answers it per chunk as the full name ("russian", `tokenization_whisper._decode_asr` and
`_collate_word_timestamps`), in word mode on every word too; DPC passes on the code ("ru") that mlx_whisper answers
and `music.vocal_language.code_of` reads. A language the call fixed needs no detection and is reported as given.

The pipeline, librosa and torch are fakes; no model is loaded.
"""

import sys
import types

import pytest

from dpc_client_core.model_child import whisper_handler
from dpc_client_core.music import lyrics, vocal_language
from dpc_client_core.providers import whisper_provider
from dpc_client_core.providers.whisper_provider import LocalWhisperProvider


@pytest.fixture(autouse=True)
def fakes(monkeypatch):
    librosa = types.ModuleType("librosa")
    librosa.load = lambda path, sr=16000: ([0.0] * (sr * 2), sr)
    torch = types.ModuleType("torch")
    torch.cuda = types.SimpleNamespace(is_available=lambda: False, empty_cache=lambda: None)
    torch.backends = types.SimpleNamespace(mps=types.SimpleNamespace(is_available=lambda: False))
    monkeypatch.setitem(sys.modules, "librosa", librosa)
    monkeypatch.setitem(sys.modules, "torch", torch)
    monkeypatch.setattr(whisper_provider, "_idle_unload_source", None)


def _chunks(language, word_mode=False):
    """The pipeline's own output shape: a `language` on each chunk, only when `return_language` was asked."""
    first = {"text": " Привет", "timestamp": (0.0, 1.0)}
    second = {"text": " мир", "timestamp": (1.0, 2.0)}
    return [dict(first, language=language), dict(second, language=language)] if language else [first, second]


def _provider(answer_language="russian", fail_word_mode=False, **config):
    config = {"type": "local_whisper", "device": "cpu", **config}
    p = LocalWhisperProvider("w", config)
    p.calls = []

    def pipe(audio, batch_size=None, return_timestamps=None, **kwargs):
        p.calls.append({"return_timestamps": return_timestamps, **kwargs})
        if fail_word_mode and return_timestamps == "word":
            raise RuntimeError("word timestamps are not supported")
        asked = kwargs.get("return_language")
        return {"text": " Привет мир", "chunks": _chunks(answer_language if asked else None)}

    p.pipeline = pipe
    p.model_loaded = True
    return p


@pytest.mark.asyncio
async def test_an_auto_call_asks_the_pipeline_for_the_language_and_reports_its_code():
    p = _provider()
    result = await p.transcribe("a.wav", language="auto")
    assert p.calls[0]["return_language"] is True
    assert result["language"] == "ru"


@pytest.mark.asyncio
async def test_a_provider_configured_auto_asks_when_the_call_names_no_language():
    p = _provider(language="auto")
    result = await p.transcribe("a.wav")
    assert p.calls[0]["return_language"] is True
    assert result["language"] == "ru"


@pytest.mark.asyncio
async def test_a_fixed_language_is_not_asked_for_and_is_reported_as_given():
    p = _provider(answer_language="german")
    result = await p.transcribe("a.wav", language="ru")
    assert "return_language" not in p.calls[0]
    assert result["language"] == "ru"
    named = await p.transcribe("a.wav", language="Russian")   # a name as well as a code
    assert named["language"] == "ru"


@pytest.mark.asyncio
async def test_a_configured_fixed_language_is_reported_without_asking():
    p = _provider(language="de")
    result = await p.transcribe("a.wav")
    assert "return_language" not in p.calls[0]
    assert result["language"] == "de"


@pytest.mark.asyncio
@pytest.mark.parametrize("heard, code", [("english", "en"), ("german", "de"), ("ukrainian", "uk"),
                                         ("valencian", "ca"), ("ru", "ru")])
async def test_transformers_names_come_out_as_codes_and_a_code_stays(heard, code):
    result = await _provider(answer_language=heard).transcribe("a.wav", language="auto")
    assert result["language"] == code


@pytest.mark.asyncio
@pytest.mark.parametrize("heard", [None, "", "unknown"])
async def test_a_pipeline_that_names_no_language_leaves_it_unknown(heard):
    result = await _provider(answer_language=heard).transcribe("a.wav", language="auto")
    assert result["language"] == "unknown"


@pytest.mark.asyncio
async def test_the_word_timestamp_run_asks_too():
    p = _provider()
    result = await p.transcribe("a.wav", language="auto", with_detail=True)
    assert p.calls[0]["return_timestamps"] == "word" and p.calls[0]["return_language"] is True
    assert result["language"] == "ru"


@pytest.mark.asyncio
async def test_the_fallback_to_segment_timestamps_still_asks_and_reports():
    p = _provider(fail_word_mode=True)
    result = await p.transcribe("a.wav", language="auto", with_detail=True)
    assert [c["return_timestamps"] for c in p.calls] == ["word", True]
    assert all(c["return_language"] is True for c in p.calls)
    assert result["words_unavailable"] is True
    assert result["language"] == "ru"


@pytest.fixture
def child(monkeypatch):
    seen = []

    def pipe(audio, batch_size=None, return_timestamps=None, **kwargs):
        seen.append(kwargs)
        return {"text": " Привет мир", "chunks": _chunks("russian" if kwargs.get("return_language") else None)}

    state = whisper_handler._WhisperState()
    state.pipeline, state.loaded, state.model_name, state.device = pipe, True, "m", "cpu"
    state.batch_size, state.language, state.task = 4, "auto", "transcribe"
    monkeypatch.setattr(whisper_handler, "_STATE", state)
    return seen


def test_the_model_child_asks_and_reports_the_same_way(child):
    assert whisper_handler._handle_transcribe({"audio_path": "a.wav", "language": "auto"})["language"] == "ru"
    assert child[-1]["return_language"] is True
    fixed = whisper_handler._handle_transcribe({"audio_path": "a.wav", "language": "de"})
    assert "return_language" not in child[-1] and fixed["language"] == "de"


def _record(text, language):
    result = {"text": text, "language": language, "provider": "local_whisper",
              "segments": [{"start": 0.0, "end": 2.0, "text": text}]}
    record, info = lyrics.transcript_lyrics("h" * 64, result)
    assert record["language"] == info["language"] == vocal_language.code_of(language)
    return record


def test_a_russian_hearing_reaches_the_record_and_names_a_short_text_with_no_language_clue():
    record = _record("ла ла ла", "ru")
    assert vocal_language.of_text("ла ла ла") is None          # the text alone says nothing
    assert vocal_language.of_record(record) == "ru"            # the heard language does


def test_a_text_that_names_a_language_keeps_its_own_and_a_foreign_script_drops_the_heard_one():
    assert vocal_language.of_record(_record("Я не знаю, что ты хочешь, когда говоришь мне это", "ru")) == "ru"
    assert vocal_language.of_text("Я не знаю, что ты хочешь, когда говоришь мне это") == "ru"
    # Whisper heard Russian but the line is Latin letters: the script rules the language out.
    assert vocal_language.of_record(_record("la la la", "ru")) is None


def test_an_unknown_hearing_stores_no_language():
    result = {"text": "ла ла ла", "language": "unknown", "provider": "local_whisper",
              "segments": [{"start": 0.0, "end": 2.0, "text": "ла ла ла"}]}
    record, info = lyrics.transcript_lyrics("h" * 64, result)
    assert record["language"] is None and info["language"] is None
