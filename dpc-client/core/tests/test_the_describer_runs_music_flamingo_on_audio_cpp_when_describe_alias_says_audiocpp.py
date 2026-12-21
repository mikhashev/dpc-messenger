"""The describer on audio.cpp (ADR-058; card THE-MUSIC-DESCRIBER-RUNS-ON-A-SEPARATE-LLAMA-SERVER-WHERE-AUDIO-CPP-RUNS-
MUSIC-FLAMINGO-2601): `[music] describe_alias audiocpp` runs Describe source and same style on Music Flamingo 2601, the
audio.cpp package `music_flamingo_2601`, through `POST /v1/tasks/run` with a 16 kHz mono WAV and `options.instruct` and
`options.max_tokens` (src/models/audio_flamingo/session.cpp); the answer is `text` only. Every other value keeps the
llama-server alias as it was; audio.cpp is never a silent fallback and the alias is never one for a missing package.

The server is `_fake_audiocpp_server.py`, a real child process answering as Music Flamingo does; ffmpeg is a recorded
stand-in; no model is read.
"""

import json
import subprocess
from pathlib import Path

import pytest

from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music import describe
from dpc_client_core.music.commands import MusicCommandsMixin
from dpc_client_core.music.engines import MusicEngines
from dpc_client_core.music.identity import MediaTools
from tests._fake_audiocpp_server import wav16, wav_frames
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import (
    a_package, fake_env, install_binary, make_engine, pin_stand_in,
)

FLAMINGO = (ac.MUSIC_FLAMINGO_PACKAGE, ac.MUSIC_FLAMINGO_PACKAGE_KEY, ac.MUSIC_FLAMINGO_PRECISION)
HASH = "md5:" + "d" * 32
TRACK = "trk_0123456789abcdef"
ANSWER = {"genre": "folk", "tags": ["acoustic", "ballad"], "instruments": ["guitar", "voice"], "vocals": "female",
          "bpm": 92, "key": "A minor", "time_signature": "4/4", "mood": "calm",
          "style": "folk ballad, acoustic guitar, female vocals, calm, 92 BPM"}


# -- the request, as the C++ code reads it ----------------------------------------------------------------------


def test_a_request_is_the_instruction_and_the_ceiling_as_options_and_decodes_greedily():
    assert describe.audiocpp_request("Describe it.", max_tokens=512) == {
        "options": {"instruct": "Describe it.", "max_tokens": 512}}
    # a temperature of 0 is the greedy default (`do_sample` false): nothing about sampling is sent
    assert "do_sample" not in describe.audiocpp_request("Q", max_tokens=8, temperature=0.0)["options"]
    # the neighbour: above 0 it samples at that temperature
    sampled = describe.audiocpp_request("Q", max_tokens=8, temperature=0.7)["options"]
    assert sampled["do_sample"] is True and sampled["temperature"] == 0.7
    assert describe.audiocpp_request("Q", max_tokens=512.0)["options"]["max_tokens"] == 512        # a whole number


def test_the_earlier_turn_is_written_into_the_instruction_and_the_schema_into_words():
    earlier = {"prompt": describe.describe_free_prompt(), "answer": "  A slow ballad.  "}
    text = describe.audiocpp_instruction("Give the JSON.", response_format=describe.describe_response_format(),
                                         earlier_turn=earlier)
    assert "A slow ballad." in text and describe.describe_free_prompt() in text and "Give the JSON." in text
    assert text.index("A slow ballad.") < text.index("Give the JSON.")           # the earlier turn comes first
    assert "no text before or after it" in text and "JSON object only" in text and text.endswith(".")
    # the neighbours: no response format, no JSON words; a blank earlier answer is no earlier turn
    assert "JSON object only" not in describe.audiocpp_instruction("Give it.", earlier_turn=earlier)
    for blank in ("", "   \n"):
        assert describe.audiocpp_instruction("Give it.", earlier_turn={"prompt": "p", "answer": blank}) == "Give it."


def test_the_whole_audio_limit_is_the_models_twenty_minutes_and_a_longer_source_is_heard_in_windows():
    assert ac.MUSIC_FLAMINGO_MAX_AUDIO_S == 1200.0
    assert describe.AUDIOCPP_MARGIN_S >= 1.0
    assert describe.AUDIOCPP_CONTEXT == 1199 * describe.AUDIO_TOKENS_PER_S + describe.PROMPT_RESERVE_TOKENS \
        + describe.DESCRIBE_FREE_MAX_TOKENS + describe.DESCRIBE_MAX_TOKENS
    assert describe.AUDIOCPP_CONTEXT < 32768                                     # the checkpoint's positions
    assert describe.plan_windows(1199.0, describe.AUDIOCPP_CONTEXT) == [(0.0, 1199.0)]
    # A source at the model's own limit (an MP3 decodes with padding past it) is heard in windows, not refused whole.
    on_the_limit = describe.plan_windows(1200.0, describe.AUDIOCPP_CONTEXT)
    assert len(on_the_limit) == 3 and all(end - start <= describe.WINDOW_S for start, end in on_the_limit)
    assert describe.plan_windows(600.0, describe.AUDIOCPP_CONTEXT) == [(0.0, 600.0)]
    longer = describe.plan_windows(1200.5, describe.AUDIOCPP_CONTEXT)
    assert len(longer) == 3 and all(end - start <= describe.WINDOW_S for start, end in longer)


@pytest.mark.asyncio
async def test_the_adapter_answers_the_text_notes_the_time_and_refuses_an_answer_without_text():
    seen = []

    async def ask(wav, request):
        seen.append((wav, request))
        return {"text": "hello", "timing": {"wall_ms": 2500.0}}
    model = describe.AudioCppDescriber(ask)
    assert model.supports_audio() is True and model.server_window() == describe.AUDIOCPP_CONTEXT
    assert await model.generate_with_audio("Q", Path("a.wav"), max_tokens=64) == "hello"
    assert model.get_last_usage() == {"elapsed_s": 2.5} and seen[0][1]["options"]["max_tokens"] == 64

    async def no_timing(_wav, _request):
        return {"text": ""}
    quiet = describe.AudioCppDescriber(no_timing)
    assert await quiet.generate_with_audio("Q", Path("a.wav")) == "" and quiet.get_last_usage() == {}

    async def no_text(_wav, _request):
        return {"timing": {"wall_ms": 1.0}}
    with pytest.raises(ValueError, match="no text"):
        await describe.AudioCppDescriber(no_text).generate_with_audio("Q", Path("a.wav"))


# -- the service ----------------------------------------------------------------------------------------------


class _Settings:
    def __init__(self, home, values):
        self.dpc_home_dir = home
        self.values = values

    def get(self, section, key, fallback=None):
        if section != "music":
            return fallback
        return "0.05" if key == "poll_interval_s" else self.values.get(key, fallback)


class _Library:
    def __init__(self, path, entry):
        self.path, self.entry = path, entry

    def get_entry(self, tid):
        return self.entry

    def get_track_path(self, tid):
        return self.path


class _Llama:
    """A llama-server alias as the describer reads it; it only counts its asks."""

    def __init__(self):
        self.calls = []

    def supports_audio(self):
        return True

    def server_window(self):
        return 16384

    def get_last_usage(self):
        return {}

    async def generate_with_audio(self, prompt, audio, **kwargs):
        self.calls.append(prompt)
        return json.dumps(ANSWER) if kwargs.get("response_format") else "a free description"


class _Service(MusicCommandsMixin):
    def __init__(self, home, values, providers, library, engine):
        self.settings = _Settings(home, values)
        self.llm_manager = type("M", (), {"providers": providers})()
        self._lib = library
        self._music_engines_instance = MusicEngines({ac.KEY: engine}, default=ac.KEY)

    async def _music(self):
        return self._lib


class _Ffmpeg:
    """ffmpeg's stand-in: a WAV at the `-ar` and `-ac` it was given and the length of its input when that is a WAV."""

    def __init__(self):
        self.calls = []

    def __call__(self, cmd, *, timeout):
        self.calls.append(list(cmd))
        source, dest = Path(cmd[cmd.index("-i") + 1]), Path(cmd[-1])
        rate, channels = int(cmd[cmd.index("-ar") + 1]), int(cmd[cmd.index("-ac") + 1])
        frames = wav_frames(source) or rate
        dest.write_bytes(wav16(n=frames, rate=rate, channels=channels, sample=3))
        return subprocess.CompletedProcess(cmd, 0, b"", b"")


def _a_decoder(decoded):
    """`describe.ffmpeg_window_decoder`'s stand-in: a 16 kHz mono WAV as long as the window, one second of it per
    audio second, so the fake server can tell a window from the whole."""
    def decode(src, dest, start, length):
        decoded.append((start, length))
        seconds = 2.0 if length is None else length
        Path(dest).write_bytes(wav16(n=int(16000 * seconds), rate=16000, channels=1, sample=5))
    return decode


def _setup(tmp_path, monkeypatch, *, values=None, modes="", packages=(FLAMINGO,), binary=True, pin=True,
           providers=None, duration=237.4):
    home = tmp_path / "dpc"
    record = tmp_path / "record"
    fake_env(monkeypatch, record, modes)
    ffmpeg = _Ffmpeg()
    monkeypatch.setattr(ac.MediaTools, "discover", staticmethod(lambda: MediaTools(ffmpeg="ffmpeg", runner=ffmpeg)))
    decoded = []
    monkeypatch.setattr(describe, "ffmpeg_window_decoder", lambda *a, **k: _a_decoder(decoded))
    if binary:
        install_binary(home)
    for package, family, precision in packages:
        path = a_package(home, package, data=f"stand-in {family}".encode())
        if pin:
            pin_stand_in(monkeypatch, path, family, precision)
    engine = make_engine(home)
    src = tmp_path / "Two Strings.wav"
    src.write_bytes(wav16(n=1600))
    entry = {"id": TRACK, "content_hash": HASH, "duration_s": duration, "title": "Two Strings"}
    service = _Service(home, {"describe_alias": "audiocpp", **(values or {})}, providers or {}, _Library(src, entry),
                       engine)
    return service, engine, record, ffmpeg, decoded


def _runs(record: Path):
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(record.glob("[0-9][0-9][0-9]-tasks-run.json"))]


def _starts(record: Path):
    log = record / "starts.jsonl"
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.is_file() else []


# -- audiocpp chosen and here ---------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_describe_on_audio_cpp_asks_twice_on_one_start_and_the_answer_is_the_schemas(tmp_path, monkeypatch):
    service, engine, record, ffmpeg, decoded = _setup(tmp_path, monkeypatch)
    try:
        assert service._music_describe_alias()[0] == "audiocpp"
        status = service._music_describer_status()
        assert status["status"] == "supported" and status["alias"] is None and status["runs_on"] == "audio.cpp"
        assert "Music Flamingo 2601 on audio.cpp" in status["reason"]
        out = await service.describe_music_track(track_id=TRACK)
        assert out["status"] == "ok", out
        assert out["suggestion"]["caption"] == ANSWER["style"]
        assert out["suggestion"]["keep"]["bpm"] == 92 and out["suggestion"]["keep"]["vocals"] == "vocals"
        doc = out["description"]
        assert doc["alias"] == "audiocpp" and doc["model"] == "music-flamingo-2601-q8_0"
        assert doc["whole"] is True and doc["answer"] == ANSWER and doc["cached"] is False
        assert doc["usage"][0]["free"] == {"elapsed_s": 0.001} and doc["usage"][0]["json"] == {"elapsed_s": 0.001}

        free, asked = _runs(record)
        for body in (free, asked):
            assert body["model"] == "music_flamingo_2601"
            assert body["_input_wav"] == {"rate": 16000, "channels": 1}      # the model's own rate, mono
            assert body["request"].keys() == {"audio", "options"}
            assert body["request"]["options"].keys() == {"instruct", "max_tokens"}        # greedy: nothing sampled
        assert free["request"]["options"]["instruct"] == describe.describe_free_prompt()
        assert free["request"]["options"]["max_tokens"] == describe.DESCRIBE_FREE_MAX_TOKENS
        instruct = asked["request"]["options"]["instruct"]
        assert "FREE-DESCRIPTION" in instruct                                # the free answer, written into the second ask
        assert describe.describe_prompt(None) in instruct and "JSON object only" in instruct
        assert asked["request"]["options"]["max_tokens"] == describe.DESCRIBE_MAX_TOKENS
        assert Path(free["request"]["audio"]) != Path(asked["request"]["audio"])   # each run has its own input, removed after
        # one start, with the package registered lazily under its own id and nothing else asked of the server
        [start] = _starts(record)
        models = {m["id"]: m for m in start["config"]["models"]}
        assert models["music_flamingo_2601"]["family"] == "audio_flamingo" and models["music_flamingo_2601"]["task"] == "asr"
        assert decoded == [(None, None)]                                      # the whole source, once
        assert not list((tmp_path / "dpc" / "temp" / "audio-cpp").glob(ac.INPUT_GLOB))
        # the answer is kept by the audio hash: the second describe asks nothing
        again = await service.describe_music_track(track_id=TRACK)
        assert again["description"]["cached"] is True and len(_runs(record)) == 2
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_a_code_fence_around_the_json_is_stripped_and_prose_is_a_failed_description(tmp_path, monkeypatch):
    # the neighbour inputs of the answer: fenced JSON parses, a sentence does not and says why
    service, engine, record, *_ = _setup(tmp_path, monkeypatch, modes="flamingo_fenced")
    try:
        out = await service.describe_music_track(track_id=TRACK)
        assert out["status"] == "ok" and out["description"]["answer"] == ANSWER
    finally:
        await engine.shutdown()
    service, engine, record, *_ = _setup(tmp_path / "prose", monkeypatch, modes="flamingo_prose")
    try:
        out = await service.describe_music_track(track_id=TRACK)
        assert out["status"] == "error" and out["code"] == "failed" and "does not parse" in out["message"]
        assert not list((tmp_path / "prose" / "dpc" / "music" / "describe").glob("*.json"))    # nothing kept
        record = await service._music_describe_for_job(Path(service._lib.path), HASH, 237.4, tmp_path / "w")
        assert record["status"] == "failed" and record["alias"] == "audiocpp"
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_a_blank_free_answer_asks_the_json_alone_and_the_description_is_not_kept(tmp_path, monkeypatch):
    service, engine, record, *_ = _setup(tmp_path, monkeypatch, modes="flamingo_blank_free")
    try:
        out = await service.describe_music_track(track_id=TRACK)
        assert out["status"] == "ok" and out["description"]["free_answer_blank"] is True
        free, asked = _runs(record)
        assert "FREE-DESCRIPTION" not in asked["request"]["options"]["instruct"]     # no earlier turn to write in
        assert not list((tmp_path / "dpc" / "music" / "describe").glob("*.json"))
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_a_source_longer_than_twenty_minutes_is_heard_in_windows_and_one_of_twenty_is_heard_whole(tmp_path, monkeypatch):
    service, engine, record, ffmpeg, decoded = _setup(tmp_path, monkeypatch, duration=1300.0)
    try:
        out = await service.describe_music_track(track_id=TRACK)
        assert out["status"] == "ok" and out["description"]["whole"] is False
        assert [(s, l) for s, l in decoded] == [(0.0, 120.0), (590.0, 120.0), (1180.0, 120.0)]
        assert len(_runs(record)) == 6 and len(_starts(record)) == 1           # both turns in each window, one start
    finally:
        await engine.shutdown()
    whole, engine, record, ffmpeg, decoded = _setup(tmp_path / "whole", monkeypatch, duration=1199.0)
    try:
        out = await whole.describe_music_track(track_id=TRACK)
        assert out["description"]["whole"] is True and decoded == [(None, None)] and len(_runs(record)) == 2
    finally:
        await engine.shutdown()


# -- audiocpp chosen and not here: said, never another engine --------------------------------------------------


@pytest.mark.asyncio
async def test_without_the_package_the_describer_is_off_and_says_what_is_missing_even_with_a_llama_alias(tmp_path, monkeypatch):
    llama = _Llama()
    service, engine, record, *_ = _setup(tmp_path, monkeypatch, packages=(), providers={"music_flamingo": llama})
    try:
        alias, why = service._music_describe_alias()
        assert alias is None and "no Music Flamingo 2601 package" in why and "audio.cpp" in why
        assert str(tmp_path) not in why                                       # no path
        status = service._music_describer_status()
        assert status["status"] == "unsupported" and status["alias"] is None and status["runs_on"] is None
        out = await service.describe_music_track(track_id=TRACK)
        assert out["status"] == "error" and out["code"] == "no_describer" and "Music Flamingo 2601" in out["message"]
        assert llama.calls == []                                              # never the alias behind the person's back
        job = await service._music_describe_for_job(Path(service._lib.path), HASH, 237.4, tmp_path / "w")
        assert job["status"] == "skipped" and "Music Flamingo 2601" in job["reason"]
        assert not record.exists() or _runs(record) == []
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_without_the_server_binary_it_is_off_and_the_reason_is_the_servers(tmp_path, monkeypatch):
    service, engine, record, *_ = _setup(tmp_path, monkeypatch, binary=False)
    try:
        alias, why = service._music_describe_alias()
        assert alias is None and "audio.cpp is not installed" in why
        out = await service.describe_music_track(track_id=TRACK)
        assert out["code"] == "no_describer"
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_a_package_that_is_not_the_pinned_file_is_refused_at_the_run_with_the_file_to_delete(tmp_path, monkeypatch):
    service, engine, record, *_ = _setup(tmp_path, monkeypatch, pin=False)
    try:
        # present by name and routed to (the status only looks), refused at the run when its hash is not the pin's
        assert service._music_describer_status()["status"] == "supported"
        out = await service.describe_music_track(track_id=TRACK)
        assert out["status"] == "error" and out["code"] == "no_describer"
        assert "differs from the one DPC pins" in out["message"] and "music-flamingo-2601-q8_0.gguf" in out["message"]
        assert not record.exists() or _runs(record) == []
    finally:
        await engine.shutdown()


# -- the other values keep the alias ----------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_named_alias_keeps_the_llama_server_alias_even_when_audio_cpp_is_ready(tmp_path, monkeypatch):
    llama = _Llama()
    service, engine, record, *_ = _setup(tmp_path, monkeypatch, values={"describe_alias": "music_flamingo"},
                                         providers={"music_flamingo": llama})
    try:
        assert engine.music_flamingo_problem() is None                       # audio.cpp is ready, and not chosen
        status = service._music_describer_status()
        assert status["alias"] == "music_flamingo" and status["runs_on"] == "llama-server"
        assert "audio.cpp" not in status["reason"]
        out = await service.describe_music_track(track_id=TRACK)
        assert out["status"] == "ok" and out["description"]["alias"] == "music_flamingo"
        assert len(llama.calls) == 2 and not record.exists()                 # audio.cpp was never started
    finally:
        await engine.shutdown()


# -- auto chooses audio.cpp where it can, and says why where it does not (Mike's call, team chat 1010) -----------------


@pytest.mark.asyncio
async def test_auto_chooses_audio_cpp_when_the_server_and_the_package_are_here_even_with_a_llama_alias(tmp_path, monkeypatch):
    llama = _Llama()
    service, engine, record, *_ = _setup(tmp_path, monkeypatch, values={"describe_alias": "auto"},
                                         providers={"music_flamingo": llama})
    try:
        assert service._music_describe_alias()[0] == "audiocpp" and "describe_alias auto" in service._music_describe_alias()[1]
        status = service._music_describer_status()
        assert status["status"] == "supported" and status["alias"] is None and status["runs_on"] == "audio.cpp"
        out = await service.describe_music_track(track_id=TRACK)
        assert out["status"] == "ok" and out["description"]["model"] == "music-flamingo-2601-q8_0"
        assert llama.calls == [] and len(_runs(record)) == 2                 # audio.cpp ran it, the alias was never asked
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("what,said", [("package", "no Music Flamingo 2601 package"),
                                       ("binary", "audio.cpp is not installed")], ids=["no package", "no server"])
async def test_auto_falls_back_to_the_alias_and_the_report_says_why_audio_cpp_was_not_used(tmp_path, monkeypatch, what, said):
    llama = _Llama()
    service, engine, record, *_ = _setup(
        tmp_path, monkeypatch, values={"describe_alias": "auto"}, providers={"music_flamingo": llama},
        packages=() if what == "package" else (FLAMINGO,), binary=what != "binary")
    try:
        alias, why = service._music_describe_alias()
        assert alias == "music_flamingo" and said in why and str(tmp_path) not in why
        status = service._music_describer_status()
        assert status["status"] == "supported" and status["alias"] == "music_flamingo" and status["runs_on"] == "llama-server"
        assert "audio.cpp" in status["reason"] and said in status["reason"] and str(tmp_path) not in status["reason"]
        out = await service.describe_music_track(track_id=TRACK)
        assert out["status"] == "ok" and out["description"]["alias"] == "music_flamingo" and len(llama.calls) == 2
        assert not record.exists() or _runs(record) == []                    # audio.cpp was never started
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_auto_with_neither_audio_cpp_nor_an_alias_has_no_describer_and_names_both_gaps(tmp_path, monkeypatch):
    service, engine, record, *_ = _setup(tmp_path, monkeypatch, values={"describe_alias": "auto"}, packages=())
    try:
        alias, why = service._music_describe_alias()
        assert alias is None and "no music_flamingo provider is loaded" in why and "no Music Flamingo 2601 package" in why
        status = service._music_describer_status()
        assert status["status"] == "unsupported" and status["alias"] is None and status["runs_on"] is None
        assert (await service.describe_music_track(track_id=TRACK))["code"] == "no_describer"
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_auto_describes_with_the_alias_when_the_run_refuses_the_package_and_the_report_keeps_the_reason(
        tmp_path, monkeypatch, caplog):
    llama = _Llama()
    service, engine, record, *_ = _setup(tmp_path, monkeypatch, values={"describe_alias": "auto"}, pin=False,
                                         providers={"music_flamingo": llama})
    try:
        assert service._music_describe_alias()[0] == "audiocpp"             # present by name: the hash is read at the run
        with caplog.at_level("WARNING", logger="dpc_client_core.music.commands"):
            out = await service.describe_music_track(track_id=TRACK)
        assert out["status"] == "ok" and out["description"]["alias"] == "music_flamingo" and len(llama.calls) == 2
        assert not record.exists() or _runs(record) == []
        assert sum("refused under describe_alias auto" in r.getMessage() for r in caplog.records) == 1
        status = service._music_describer_status()                          # the refusal stays until the file changes
        assert status["alias"] == "music_flamingo" and "differs from the one DPC pins" in status["reason"]
        assert str(tmp_path) not in status["reason"].replace("music-flamingo-2601-q8_0.gguf", "")
        # Replaced by another file, the package is asked again.
        path = engine.package_path(ac.MUSIC_FLAMINGO_PRECISIONS[ac.MUSIC_FLAMINGO_PRECISION].package)
        path.write_bytes(b"another file")
        assert service._music_describe_alias()[0] == "audiocpp"
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_auto_with_a_refused_package_and_no_alias_is_the_refusal_not_a_silent_nothing(tmp_path, monkeypatch):
    service, engine, record, *_ = _setup(tmp_path, monkeypatch, values={"describe_alias": "auto"}, pin=False)
    try:
        out = await service.describe_music_track(track_id=TRACK)
        assert out["status"] == "error" and out["code"] == "no_describer"
        assert "differs from the one DPC pins" in out["message"]
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_audiocpp_stays_strict_with_a_refused_package_and_a_llama_alias_loaded(tmp_path, monkeypatch):
    llama = _Llama()
    service, engine, record, *_ = _setup(tmp_path, monkeypatch, values={"describe_alias": "audiocpp"}, pin=False,
                                         providers={"music_flamingo": llama})
    try:
        out = await service.describe_music_track(track_id=TRACK)
        assert out["status"] == "error" and out["code"] == "no_describer" and "differs from the one DPC pins" in out["message"]
        assert llama.calls == []
        assert service._music_describe_alias()[0] == "audiocpp"             # still named, the refusal is the run's
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_the_word_is_read_in_any_case_and_none_turns_the_describer_off(tmp_path, monkeypatch):
    service, engine, record, *_ = _setup(tmp_path, monkeypatch, values={"describe_alias": " AudioCpp "})
    try:
        assert service._music_describe_alias()[0] == "audiocpp"
        off = _Service(tmp_path / "dpc", {"describe_alias": "none"}, {}, service._lib, engine)
        assert off._music_describe_alias()[0] is None and "turned off" in off._music_describe_alias()[1]
    finally:
        await engine.shutdown()


def test_the_settings_form_accepts_audiocpp_and_still_refuses_a_ghost():
    host = _Service(Path("C:/Users/<user>/dpc"), {}, {"music_flamingo": object()}, None, None)
    host._music_settings_check_describe_alias({"describe_alias": "audiocpp"})
    host._music_settings_check_describe_alias({"describe_alias": "AUDIOCPP"})
    host._music_settings_check_describe_alias({"describe_alias": "music_flamingo"})
    with pytest.raises(Exception, match="auto, none or audiocpp"):
        host._music_settings_check_describe_alias({"describe_alias": "ghost"})


def test_a_report_without_a_where_it_runs_says_none_and_a_llama_alias_says_llama_server():
    from dpc_client_core.music.capabilities import MusicCapabilities
    caps = MusicCapabilities.__new__(MusicCapabilities)
    caps._describer_probe = lambda: {"status": "supported", "alias": "music_flamingo", "reason": "x"}
    assert caps.describer_status() == {"status": "supported", "alias": "music_flamingo", "runs_on": None, "reason": "x"}
    caps._describer_probe = lambda: {"status": "supported", "alias": None, "runs_on": "audio.cpp", "reason": "y"}
    assert caps.describer_status()["runs_on"] == "audio.cpp"
    caps._describer_probe = lambda: {"status": "supported", "alias": "a", "runs_on": 7, "reason": "z"}
    assert caps.describer_status()["runs_on"] is None                       # only a word counts


# -- what Music Flamingo 2601 on audio.cpp answered live (2026-12-20): the object in Python's spelling ----------------


GOOD = {"genre": "synth-pop", "tags": ["synth-pop", "melancholic"], "instruments": ["synth bass", "drums"],
        "vocals": "male", "bpm": 136, "key": "E minor", "time_signature": "4/4", "mood": "melancholic",
        "style": "synth-pop, electronic"}


@pytest.mark.parametrize("text", [
    json.dumps(GOOD),                                   # JSON, as a grammar gives it
    repr(GOOD),                                         # single quotes: what the live model answered
    "```json\n" + repr(GOOD) + "\n```",                 # the same inside a fence
])
def test_an_answer_in_json_or_in_pythons_spelling_parses_to_the_same_description(text):
    assert describe.parse_describe_answer(text)["bpm"] == 136
    assert describe.parse_describe_answer(text)["vocals"] == "male"


@pytest.mark.parametrize("text", [
    "{'genre': 'pop', 'tags': [",                       # cut off
    "__import__('os').getcwd()",                        # code is never run: literals only
    "['not', 'an', 'object']",                          # a literal, but not an object
])
def test_an_answer_that_is_neither_json_nor_a_literal_object_is_still_refused(text):
    with pytest.raises(describe.DescribeError):
        describe.parse_describe_answer(text)


@pytest.mark.parametrize("text", [
    "```python\n" + repr(GOOD) + "\n```",              # a fence naming the language the answer is spelled in
    "```py\n" + repr(GOOD) + "\n```",
    "```JSON\n" + json.dumps(GOOD) + "\n```",
])
def test_a_fence_may_name_python_or_json_in_any_case(text):
    assert describe.parse_describe_answer(text)["bpm"] == 136


@pytest.mark.parametrize("text", [
    "{[]: 1}",                                          # literal_eval: TypeError, an unhashable key
    "{1: 'a', 'b': 2}",                                 # a number for a key: no mixed keys reach the sort
    "{(1, 2): 'a', 'genre': 'x'}",
    "{{}: 1}",
])
def test_an_answer_whose_keys_are_not_all_text_fails_as_a_description_error_not_a_crash(text):
    with pytest.raises(describe.DescribeError):
        describe.parse_describe_answer(text)


def test_an_answer_longer_than_a_description_can_be_is_refused_before_it_is_read():
    padded = describe.ANSWER_MAX_CHARS
    with pytest.raises(describe.DescribeError) as err:
        describe.parse_describe_answer(repr({**GOOD, "style": "x" * padded}))
    assert "characters" in err.value.message
    # the neighbour: a long but allowed answer still parses (its strings are cut to their bounds)
    assert len(describe.parse_describe_answer(repr({**GOOD, "style": "x" * 5000}))["style"]) == describe.STYLE_MAX_CHARS


@pytest.mark.asyncio
async def test_an_engine_error_that_names_the_files_reaches_the_description_error_without_their_folders(tmp_path):
    from dpc_client_core.music.engine_base import MusicEngineError
    src = tmp_path / "Music" / "song.wav"
    src.parent.mkdir()
    src.write_bytes(b"RIFF")
    work = tmp_path / "work"

    class Failing:
        def supports_audio(self):
            return True

        async def generate_with_audio(self, prompt, audio, **kw):
            raise MusicEngineError("engine_refused", f"cannot read {audio} nor {src}")

    def decode(a, dest, start, length):
        Path(dest).write_bytes(b"RIFF")
    with pytest.raises(describe.DescribeError) as err:
        await describe.describe_audio(Failing(), "audiocpp", src, source_s=10, content_hash=None, work_dir=work,
                                      decode=decode)
    assert err.value.code == "failed" and "song.wav" in err.value.message
    assert str(tmp_path) not in err.value.message and str(tmp_path).replace("\\", "/") not in err.value.message


def test_the_instruction_for_a_model_without_a_grammar_names_every_key_and_the_vocals_list():
    words = describe.audiocpp_instruction("Fill in the description.", response_format=describe.describe_response_format())
    for key in describe.describe_schema()["required"]:
        assert key in words
    assert "exactly one of: none, male, female, mixed, choir, unknown" in words
    assert "double quotes" in words
    assert "Its keys" not in describe.audiocpp_instruction("Describe it.")    # the free turn carries no schema


# -- Zcode's review of 604e4d75: every bad answer ends in DescribeError, and no error keeps a folder -----------------


@pytest.mark.parametrize("text", [
    '{"bpm": ' + "1" * 5000 + "}",                     # json: ValueError, more than 4300 digits
    "[" * 30000 + "]" * 30000,                          # json: RecursionError, within the size bound
    "{'a': " + "[" * 30000 + "]" * 30000 + "}",         # neither JSON nor a literal Python can nest that deep
    "{'bpm': " + "1" * 5000 + "}",                      # Python's spelling of the long number
], ids=["json-long-number", "json-deep", "python-deep", "python-long-number"])
def test_a_long_number_or_a_deep_nesting_is_a_description_error_not_a_crash(text):
    assert len(text) <= describe.ANSWER_MAX_CHARS
    with pytest.raises(describe.DescribeError) as err:
        describe.parse_describe_answer(text)
    assert err.value.code == "failed"


def test_the_neighbours_of_the_long_number_are_read_as_before():
    # a number at the limit parses and is refused as a tempo, not as a parse failure
    with pytest.raises(describe.DescribeError) as err:
        describe.parse_describe_answer(json.dumps({**GOOD, "bpm": int("9" * 4300)}))
    assert "bpm" in err.value.message
    nested = {**GOOD, "tags": ["a"]}
    assert describe.parse_describe_answer(json.dumps(nested))["tags"] == ["a"]


class _Result:
    def __init__(self, stderr: bytes, returncode: int = 1):
        self.stderr, self.returncode, self.stdout = stderr, returncode, b""


def _decoder_failing_with(monkeypatch, stderr=None, raised=None):
    from dpc_client_core.dpc_agent.tools import process

    def run_probe(cmd, **kw):
        if raised is not None:
            raise raised
        return _Result(stderr)
    monkeypatch.setattr(process, "run_probe", run_probe)


@pytest.mark.parametrize("cut_inside", [True, False])
def test_an_ffmpeg_error_is_cleaned_of_its_paths_before_it_is_cut(tmp_path, monkeypatch, cut_inside):
    src = tmp_path / "someowner" / "Music" / "song.flac"
    dest = tmp_path / "work" / "w.wav"
    path = str(src)
    tail = " : Invalid data found when processing input"
    # the 300-character tail starts inside the path, three characters into its owner's folder (`cut_inside`), or the
    # path is wholly inside it
    kept = len(path) - (path.index("someowner") + 3) if cut_inside else len(path) + 10
    stderr = "x" * 500 + " " + path + " " + "z" * (300 - len(tail) - 1 - kept) + tail
    assert ("owner" in stderr[-300:]) and (("someowner" in stderr[-300:]) is not cut_inside)
    _decoder_failing_with(monkeypatch, stderr=stderr.encode("utf-8"))
    with pytest.raises(describe.DescribeError) as err:
        describe.ffmpeg_window_decoder("ffmpeg")(src, dest, None, None)
    assert err.value.code == "decode_failed"
    assert "owner" not in err.value.message and "Music" not in err.value.message
    assert str(tmp_path) not in err.value.message and "song.flac" in err.value.message
    assert "Invalid data found" in err.value.message


@pytest.mark.parametrize("exe_in_a_folder", [True, False])
def test_an_ffmpeg_that_cannot_be_run_is_said_without_its_folder(tmp_path, monkeypatch, exe_in_a_folder):
    exe = str(tmp_path / "someowner" / "bin" / "ffmpeg.exe") if exe_in_a_folder else "ffmpeg"
    src = tmp_path / "someowner" / "song.flac"
    _decoder_failing_with(monkeypatch, raised=FileNotFoundError(2, "No such file or directory", exe))
    with pytest.raises(describe.DescribeError) as err:
        describe.ffmpeg_window_decoder(exe)(src, tmp_path / "w.wav", None, None)
    assert err.value.code == "decode_failed" and "FileNotFoundError" in err.value.message
    assert "someowner" not in err.value.message and str(tmp_path) not in err.value.message


class _ErrorAnswer:
    def __init__(self, status, body):
        self.status_code, self._body = status, body
        self.text = json.dumps(body)

    def json(self):
        return self._body


@pytest.mark.parametrize("where", ["message", "text"])
def test_a_servers_error_reaches_the_reason_without_the_folders_it_names(tmp_path, where):
    path = tmp_path / "someowner" / "input-1.wav"
    said = f"cannot open {path}: no such file"
    body = {"error": {"message": said, "type": "invalid_request"}} if where == "message" else {"detail": said}
    resp = _ErrorAnswer(400, body)
    if where == "text":
        resp.text = said
        resp.json = lambda: {}
    err = ac.AudioCppServer._error_of(None, "/v1/tasks/run", resp)
    assert "input-1.wav" in err.message and "someowner" not in err.message and str(tmp_path) not in err.message
