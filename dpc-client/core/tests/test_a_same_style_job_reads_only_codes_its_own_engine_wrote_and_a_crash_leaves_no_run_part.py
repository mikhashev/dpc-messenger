"""Zcode's review (team chat 1035, P3-1) and Anti's (team chat 1031, P2): `tokenize.result.json` is read by two engines
(yue2.cpp's `/tokenize`, audio.cpp's audio tokenizer). A route change between runs of one job (a restart) must not hand
one engine's codes to the other's path, whose record would name the wrong engine; the section's code count is checked
against the WAV `write_section` wrote; the sweep also clears `run.v<n>.wav.part`."""

import asyncio
import json
import types

import pytest

from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music import similar
from dpc_client_core.music.runner import _JobFailure


def _runner(stored: bytes):
    names = [{"name": similar.TOKENIZE_PAYLOAD}]

    async def get(job_id):
        return {"payloads": names}

    async def call(fn, *a, **k):
        return fn(*a, **k)
    return types.SimpleNamespace(
        _get=get, _call=call, store=types.SimpleNamespace(read_payload=lambda job_id, name: stored))


def _pinned():
    from dpc_client_core.managers import music_model_fetcher as mmf
    return mmf.for_package(ac.YUE2_AUDIO_TOKENIZER_FAMILY).PRECISIONS[ac.YUE2_AUDIO_TOKENIZER_PRECISION].sha256


def _audiocpp_payload(**over):
    return json.dumps({"codes": "1,2,3", "engine": ac.ENGINE_ID,
                       "tokenizer": {"file": "t.gguf", "sha256": "sha256:" + _pinned()}, **over}).encode()


JOB = {"id": "j1", "params": {"source_section": {"start_s": 0.0, "end_s": 1.0}}}


@pytest.mark.parametrize("stored, ok", [
    (b'{"codes": "1,2,3"}', True),                                    # yue2.cpp's answer before the payload said so
    (b'{"codes": "1,2,3", "engine": "yue2.cpp"}', True),
    (_audiocpp_payload(), False),
    (b'{"codes": "1,2,3", "engine": "something else"}', False),
])
def test_the_yue2_cpp_path_takes_its_own_codes_and_refuses_another_engines(stored, ok):
    run = _source_codes_of(stored)
    if ok:
        assert run == (stored, True)
    else:
        assert isinstance(run, _JobFailure) and "propose the job again" in str(run)


def _source_codes_of(stored):
    try:
        return asyncio.run(similar._source_codes(_runner(stored), JOB, None, None, [None]))
    except _JobFailure as exc:
        return exc


@pytest.mark.parametrize("stored, ok", [
    (_audiocpp_payload(), True),
    (b'{"codes": "1,2,3"}', False),                                   # a yue2.cpp payload
    (b'{"codes": "1,2,3", "engine": "yue2.cpp"}', False),
    (_audiocpp_payload(tokenizer={"file": "t.gguf", "sha256": "sha256:" + "0" * 64}), False),   # another pin
    (json.dumps({"codes": "1", "engine": ac.ENGINE_ID}).encode(), False),                      # no pin recorded
])
def test_the_audio_cpp_path_takes_codes_its_tokenizer_wrote_under_the_pin_now_and_refuses_the_rest(stored, ok):
    try:
        got = asyncio.run(similar._section_codes_on_audiocpp(_runner(stored), JOB, None, None, "style", "stock"))
    except _JobFailure as exc:
        got = exc
    if ok:
        assert got == (stored, True)
    else:
        assert isinstance(got, _JobFailure)


def test_the_engine_word_is_read_and_written_beside_the_codes():
    assert similar._codes_engine(b'{"codes": "1"}') is None
    assert similar._codes_engine(b"not json") is None and similar._codes_engine(b"[1]") is None
    assert similar._codes_engine(b'{"engine": "audio.cpp"}') == "audio.cpp"
    tagged = similar._with_engine(b'{"codes": "1,2"}', "yue2.cpp")
    assert json.loads(tagged) == {"codes": "1,2", "engine": "yue2.cpp"} and similar.parse_codes(tagged) == [1, 2]
    assert similar._with_engine(b"[1]", "yue2.cpp") == b"[1]" and similar._with_engine(b"x", "y") == b"x"


@pytest.mark.parametrize("raw, requested, expected", [
    (json.dumps({"section": {"written_s": 8.5}}).encode(), 12.0, 8.5),     # a source shorter than the section's end
    (json.dumps({"section": {"written_s": 12.0}}).encode(), 12.0, 12.0),
    (json.dumps({"section": {}}).encode(), 12.0, 12.0),                     # an older payload names none
    (json.dumps({"section": {"written_s": True}}).encode(), 12.0, 12.0),
    (json.dumps({"section": {"written_s": 0}}).encode(), 12.0, 12.0),
    (b"not json", 12.0, 12.0),
])
def test_the_section_length_is_the_one_the_wav_was_written_with(raw, requested, expected):
    assert similar._written_section_s(raw, requested) == expected


def test_the_sweep_removes_a_crashed_runs_wav_part_and_nothing_with_a_near_name(tmp_path):
    folder = tmp_path / "job1"
    folder.mkdir()
    gone = ["run.v1.wav.part", "run.v12.wav.part", similar.SOURCE_PART]
    kept = ["run.v1.wav", "run.vx.wav.part", "run.v1.wav.part.bak", "take.v1.flac", "run.wav.part"]
    for name in gone + kept:
        (folder / name).write_bytes(b"x")
    removed = {p.name for p in similar.sweep_temp_parts(tmp_path)}
    assert removed == set(gone)
    assert sorted(p.name for p in folder.iterdir()) == sorted(kept)
