"""audio.cpp's server reads every file a request names (`artifacts[].path`, `audio`, `source_audio`, the options called
`*_file`, `*_path`, `*_dir` ...) and, with no read folders, any file the process can open. The fork's build can limit that:
`--read-folder <directory>` or the config's `read_folders` (app/server/api.md); every such path must then be absolute and
inside one of the folders, else 400.

DPC lets the server read **its own input folder and nothing else** (`AudioCppServer.read_folders`: `<DPC home>/temp/
audio-cpp/` for the music server, `temp/audio-cpp-whisper-<alias>/` for a Whisper server). Every file DPC sends is made there
first: `run_task(source=...)` converts a person's track, a voice message or a stem into a WAV in that folder, and a caller
that cuts a file of its own (the same-style section) writes it into `engine.work_dir()`, which is inside it. Never the DPC
home (it holds `node.key`), a music library folder or a conversation folder. The key goes into the config only for a build
whose `--help` lists `--read-folder` (a build without it ignores the key and would be left open without anyone noticing).

The guard `request_path_problems` is the server's own rule, checked on DPC's side as well, so a request kind added later that
sends a path from anywhere else fails here, with the field named."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music import describe as mp_describe
from dpc_client_core.music import job_schemas as js
from dpc_client_core.music import similar
from dpc_client_core.music.audiocpp import ModelRegistration, request_path_problems
from dpc_client_core.music.engine_base import MusicEngineError
from dpc_client_core.music.runner import (
    build_ace_music_body, build_ace_step_body, build_ace_step_repaint_body, build_yue2_audiocpp_body,
)
from tests.test_a_transcription_server_of_its_own_runs_whisper_on_audio_cpp_beside_the_music_server import (  # noqa: F401
    a_voice, ffmpeg, make_transcriber, runs, voice_env, whisper_package,
)
from tests.test_the_audio_cpp_server_is_started_by_dpc_and_unloads_its_model_when_it_lets_go_of_the_card import (
    a_model, fake_env, install_binary, make_engine, starts,
)

HELP_WITH = b"audiocpp_server [--config <server.json>]\n  --read-folder <directory>  a folder a request may read\n"
HELP_WITHOUT = b"audiocpp_server [--config <server.json>]\n  --api-key <key>  require a bearer\n"


class HelpRunner:
    """The probe's stand-in: what `audiocpp_server --help` prints (or the way it fails), and how often it was asked."""

    def __init__(self, out=HELP_WITH, err=b"", rc=0, raises=None):
        self.out, self.err, self.rc, self.raises, self.calls = out, err, rc, raises, []

    def __call__(self, cmd, *, timeout):
        self.calls.append(list(cmd))
        if self.raises is not None:
            raise self.raises
        return subprocess.CompletedProcess(cmd, self.rc, self.out, self.err)


def _sep(tmp_path):
    return ModelRegistration("sep", a_model(tmp_path, "mel-band-roformer-f16.gguf"), "mel_band_roformer", "sep")


def _config_of(engine, port=9999):
    """The config a start would write, read back from the file."""
    engine._wanted = {"sep": _sep(engine.dpc_home.parent)}
    engine.build_command(port)
    return json.loads(engine.server_config_path.read_text(encoding="utf-8"))


def _engine(tmp_path, runner):
    home = tmp_path / "dpc"
    install_binary(home)
    engine = make_engine(home)
    engine._help_runner = runner
    return engine


# -- the config -------------------------------------------------------------------------------------------------


def test_a_build_that_lists_the_flag_gets_the_input_folder_as_its_only_read_folder_and_the_folder_exists(tmp_path):
    engine = _engine(tmp_path, HelpRunner())
    assert not engine.inputs_dir.exists()
    config = _config_of(engine)
    assert config["read_folders"] == [str(engine.inputs_dir)]
    assert engine.inputs_dir.is_dir()                     # the server fails to start on a folder that is not there
    assert Path(config["read_folders"][0]).is_absolute()
    assert engine.inputs_dir == tmp_path / "dpc" / "temp" / "audio-cpp"
    # never the DPC home or anything above the input folder
    assert str(tmp_path / "dpc") not in config["read_folders"] and len(config["read_folders"]) == 1
    # Not probed until the server has started and answered `/health`.
    assert engine.details()["server_args"]["read_folders_enforced"] is None


@pytest.mark.parametrize("runner", [
    HelpRunner(HELP_WITHOUT),                                           # an earlier build: the flag is not listed
    HelpRunner(b"", HELP_WITHOUT),                                      # the help on stderr, still no flag
    HelpRunner(HELP_WITH, rc=2),                                        # a binary that fails is not trusted to know it
    HelpRunner(raises=OSError("not an executable")),                    # does not run
    HelpRunner(raises=subprocess.TimeoutExpired("x", 10)),              # does not answer
], ids=["no flag", "no flag, stderr", "rc 2", "oserror", "timeout"])
def test_a_build_without_the_flag_or_that_cannot_be_asked_gets_no_read_folders_key(tmp_path, runner):
    engine = _engine(tmp_path, runner)
    config = _config_of(engine)
    assert "read_folders" not in config
    assert not engine.inputs_dir.exists()                 # nothing is made for a key that is not written
    assert engine.details()["server_args"]["read_folders_enforced"] is None


def test_the_flag_is_found_whichever_stream_lists_it(tmp_path):
    assert "read_folders" in _config_of(_engine(tmp_path, HelpRunner(b"", HELP_WITH)))


def test_the_binary_is_asked_once_and_again_when_it_is_another_file(tmp_path):
    runner = HelpRunner(HELP_WITHOUT)
    engine = _engine(tmp_path, runner)
    assert engine.supports_read_folders() is False and engine.supports_read_folders() is False
    assert len(runner.calls) == 1 and runner.calls[0][1:] == ["--help"]
    assert engine.read_folders_enforced is None
    # the person swaps in a newer build (another size and mtime): it is asked again
    engine.config.binary.write_bytes(b"a newer audiocpp_server, longer than the first one")
    runner.out = HELP_WITH
    assert engine.supports_read_folders() is True and len(runner.calls) == 2


def test_a_binary_not_yet_asked_has_no_answer_on_the_status(tmp_path):
    engine = _engine(tmp_path, HelpRunner())
    assert engine.read_folders_enforced is None
    assert engine.details()["server_args"]["read_folders_enforced"] is None


def test_a_build_without_the_flag_is_named_once_in_the_log(tmp_path, caplog):
    engine = _engine(tmp_path, HelpRunner(HELP_WITHOUT))
    with caplog.at_level("WARNING"):
        engine.supports_read_folders()
        engine._read_folders_probe = None                 # asked again, same binary
        engine.supports_read_folders()
    said = [r.getMessage() for r in caplog.records if "--read-folder" in r.getMessage()]
    assert len(said) == 1 and str(tmp_path) not in said[0]


@pytest.mark.asyncio
async def test_a_start_writes_the_folder_in_the_config_and_the_flag_is_not_on_the_command_line(tmp_path, monkeypatch):
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec)
    engine = _engine(tmp_path, HelpRunner())
    try:
        async with engine.in_use("a test"):
            await engine.start([_sep(tmp_path)])
        [start] = starts(rec)
        assert start["config"]["read_folders"] == [str(engine.inputs_dir)]
        assert "--read-folder" not in start["argv"]       # one way only: the config, as the other options
        assert engine.inputs_dir.is_dir()
        assert engine.read_folders_enforced is True
        assert engine.details()["server_args"]["read_folders_enforced"] is True
        probes = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(rec.glob("*-read-folders-probe.json"))]
        assert len(probes) == 1
        probe_path = Path(probes[0]["path"])
        assert probe_path.parent == engine.inputs_dir.parent and not probe_path.exists()
        assert not list(rec.glob("*-tasks-run.json"))      # refused before running or loading a model
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_a_start_on_a_build_without_the_flag_writes_none(tmp_path, monkeypatch):
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec)
    engine = _engine(tmp_path, HelpRunner(HELP_WITHOUT))
    try:
        async with engine.in_use("a test"):
            await engine.start([_sep(tmp_path)])
        [start] = starts(rec)
        assert "read_folders" not in start["config"] and "--read-folder" not in start["argv"]
        assert engine.read_folders_enforced is False
        assert not list(rec.glob("*-tasks-run.json"))      # never probed a build without --read-folder
        assert not list(rec.glob("*-read-folders-probe.json"))
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["no_read_folders", "read_folders_wrong_400"])
async def test_a_server_that_does_not_return_the_exact_refusal_is_not_enforced_and_warns_once(
        tmp_path, monkeypatch, caplog, mode):
    rec = tmp_path / "rec"
    fake_env(monkeypatch, rec, mode)
    engine = _engine(tmp_path, HelpRunner(HELP_WITH))
    try:
        with caplog.at_level("WARNING"):
            async with engine.in_use("a test"):
                await engine.start([_sep(tmp_path)])
            assert engine.read_folders_enforced is False
            assert engine.details()["server_args"]["read_folders_enforced"] is False
            await engine._probe_read_folders()            # second probe, same binary: warns only once
        said = [r.getMessage() for r in caplog.records if "did not reject a request naming a file outside" in r.getMessage()]
        assert len(said) == 1 and str(tmp_path) not in said[0]
    finally:
        await engine.shutdown()


def test_the_whisper_server_has_its_own_folder_and_the_music_servers_is_not_in_it(tmp_path, monkeypatch):
    home = tmp_path / "dpc"
    install_binary(home)
    whisper_package(home, monkeypatch)
    music = make_engine(home)
    voice = make_transcriber(home, "turbo")
    voice._help_runner = HelpRunner()
    voice.build_command(0)
    config = json.loads(voice.server_config_path.read_text(encoding="utf-8"))
    assert config["read_folders"] == [str(home / "temp" / "audio-cpp-whisper-turbo")]
    assert voice.read_folders() == [voice.inputs_dir] != music.read_folders()
    assert (home / "temp" / "audio-cpp-whisper-turbo").is_dir() and not (home / "temp" / "audio-cpp").exists()


def test_a_relative_dpc_home_still_gives_absolute_folders_and_paths(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    engine = make_engine(Path("dpc"))
    assert engine.inputs_dir.is_absolute() and engine.inputs_dir == tmp_path / "dpc" / "temp" / "audio-cpp"
    assert all(f.is_absolute() for f in engine.read_folders())
    assert engine._input_wav().is_absolute() and engine.work_dir().is_absolute()
    assert make_transcriber(Path("dpc")).inputs_dir.is_absolute()


# -- the guard: the server's own rule ----------------------------------------------------------------------------


def _folder(tmp_path) -> Path:
    folder = tmp_path / "temp" / "audio-cpp"
    folder.mkdir(parents=True)
    return folder


def test_a_path_inside_the_folder_passes_and_a_relative_or_outside_one_is_named(tmp_path):
    folder = _folder(tmp_path)
    inside = str(folder / "input-1.wav")
    assert request_path_problems({"audio": inside}, [folder]) == []
    assert request_path_problems({"audio": "input-1.wav"}, [folder]) == ["audio"]               # relative
    assert request_path_problems({"audio": str(tmp_path / "library" / "song.mp3")}, [folder]) == ["audio"]
    assert request_path_problems({"audio": str(folder)}, [folder]) == []                        # the folder itself
    for field in ("source_audio", "target_voice", "prosody_ref", "style_ref", "voice_ref"):
        assert request_path_problems({field: inside}, [folder]) == []
        assert request_path_problems({field: str(tmp_path / "x.wav")}, [folder]) == [field]


def test_a_dotdot_escape_and_a_sibling_with_the_same_prefix_are_outside(tmp_path):
    folder = _folder(tmp_path)
    sibling = tmp_path / "temp" / "audio-cpp-whisper-turbo"
    sibling.mkdir()
    assert request_path_problems({"audio": str(folder / ".." / "node.key")}, [folder]) == ["audio"]
    assert request_path_problems({"audio": str(sibling / "input-1.wav")}, [folder]) == ["audio"]
    assert request_path_problems({"audio": str(folder / ".." / "audio-cpp" / "a.wav")}, [folder]) == []


def test_a_voice_ref_object_and_an_artifact_path_are_checked_but_inline_payloads_are_not(tmp_path):
    folder = _folder(tmp_path)
    outside = str(tmp_path / "x.wav")
    assert request_path_problems({"voice_ref": {"type": "path", "path": outside}}, [folder]) == ["voice_ref.path"]
    assert request_path_problems({"voice_ref": {"type": "base64", "data": "AAAA"}}, [folder]) == []
    assert request_path_problems({"voice_ref": {"type": "path", "path": str(folder / "v.wav")}}, [folder]) == []
    request = {"artifacts": [{"id": "a", "path": str(folder / "a.bin")}, {"id": "b", "path": outside},
                             {"id": "c", "payload": "QUJD"}]}
    assert request_path_problems(request, [folder]) == ["artifacts[1].path"]


@pytest.mark.parametrize("key", ["style_file", "semantic_prefix_file", "yue2.audio_tokenizer_gguf", "model_dir",
                                 "voice_samples", "reference_audio", "semantic_prefix_audio", "lora"])
def test_a_path_option_is_checked_with_or_without_a_family_prefix_and_a_plain_option_is_not(tmp_path, key):
    folder = _folder(tmp_path)
    inside, outside = str(folder / "a.wav"), str(tmp_path / "a.wav")
    assert request_path_problems({"options": {key: inside}}, [folder]) == []
    assert request_path_problems({"options": {key: outside}}, [folder]) == [f"options.{key}"]
    assert request_path_problems({"options": {key: "a.wav"}}, [folder]) == [f"options.{key}"]
    # the same words under a name that is no path option are text: a caption that starts with a slash is not a file
    assert request_path_problems({"options": {"style": "/slow, dark", "cot": outside}}, [folder]) == []


def test_a_list_of_files_in_one_option_must_all_be_inside_as_the_server_reads_it(tmp_path):
    folder = _folder(tmp_path)
    one, two, out = str(folder / "a.wav"), str(folder / "b.wav"), str(tmp_path / "c.wav")
    assert request_path_problems({"options": {"voice_samples": f"{one},{two}"}}, [folder]) == []
    assert request_path_problems({"options": {"voice_samples": f"{one},{out}"}}, [folder]) == ["options.voice_samples"]
    assert request_path_problems({"options": {"x_files": json.dumps([one, out])}}, [folder]) == ["options.x_files"]
    assert request_path_problems({"options": {"x_files": json.dumps([one, two])}}, [folder]) == []
    assert request_path_problems({"options": {"x_files": [one, out]}}, [folder]) == ["options.x_files"]


def test_an_empty_value_and_a_request_with_no_path_pass(tmp_path):
    folder = _folder(tmp_path)
    assert request_path_problems({"options": {"style_file": "", "n_file": None, "x_path": 3}, "audio": ""}, [folder]) == []
    assert request_path_problems({"text": "a", "lyrics": "la", "options": {"sampler_mode": "x"}}, [folder]) == []
    assert request_path_problems({}, [folder]) == []


# -- every request DPC sends ---------------------------------------------------------------------------------------


def _is_a_path(value) -> bool:
    return isinstance(value, str) and (value.startswith(("/", "\\\\")) or (len(value) > 2 and value[1:3] in (":\\", ":/")))


def _path_strings(value, field="request"):
    """Every string in a request that looks like an absolute path, with where it sits: found whatever its field is called,
    so a request kind that puts a file under a name the guard's tables do not know still fails the containment test."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _path_strings(item, f"{field}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _path_strings(item, f"{field}[{index}]")
    elif _is_a_path(value):
        yield field, value


class Sent:
    """Stands in for the server's answer and keeps the body that went out."""

    def __init__(self):
        self.bodies = []

    async def __call__(self, path, body, timeout_s):
        assert path == "/v1/tasks/run"
        self.bodies.append(json.loads(json.dumps(body)))
        return {"text": "t", "named_audio_outputs": [], "artifacts": []}


def _a_run_of(engine, monkeypatch, tmp_path):
    """`engine.run_task` with the conversion stood in (it writes the WAV where it is told) and the post recorded; the
    person's source lies outside every folder, in a library, as a real one does."""
    sent = Sent()
    engine._post_json = sent
    converted = []

    def decode(source, dest, *, rate, channels, tools=None):
        converted.append((str(source), dest))
        dest.write_bytes(b"RIFF....WAVE")
    monkeypatch.setattr(ac, "decode_to_wav", decode)
    library = tmp_path / "Music" / "My Library"
    library.mkdir(parents=True)
    track = library / "song.flac"
    track.write_bytes(b"fLaC")
    return sent, converted, track


def _yue2_params(**over):
    return {"style": "x", "lyrics": "la", "backbone": ac.YUE2_STOCK, "cot": "melody", "duration_s": 30, **over}


def _kinds(track: Path, work: Path):
    """Every job kind that reaches the server, as its call site sends it: `(name, model, request, extra run_task kwargs)`.
    The requests come from the real builders; what a call site adds is copied from it and named."""
    from types import SimpleNamespace
    window = SimpleNamespace(sent_start_s=1.0, sent_end_s=3.0)
    ace = {"style": "s", "lyrics": "la", "duration_s": 10, "variants": 1, "seed": 1}
    on_a_source = dict(source=track, channels=2)
    out = []

    def add(name, model, request, **kw):
        out.append((name, model, request, kw))

    def body(raw):
        loaded = json.loads(raw)
        return loaded["model"], loaded["request"]

    add("separation (runner._separate_on_audiocpp, commands lyrics transcription)", ac.MEL_BAND_ROFORMER_MODEL_ID, {},
        source=track, rate=ac.MEL_BAND_ROFORMER_RATE, channels=ac.MEL_BAND_ROFORMER_CHANNELS, named_dir=work)
    add("ACE Music from text", *body(build_ace_music_body(ace, 1)))
    add("ACE Music cover or continuation", *body(build_ace_music_body(ace, 1)), rate=ac.ACE_STEP_RATE, **on_a_source)
    add("ACE-Step from text", *body(build_ace_step_body({**ace, "engine": js.ENGINE_ACESTEP}, 1)))
    add("ACE-Step cover", *body(build_ace_step_body({**ace, "engine": js.ENGINE_ACESTEP}, 1)), rate=ac.ACE_STEP_RATE,
        **on_a_source)
    add("ACE-Step repaint", *body(build_ace_step_repaint_body(caption="c", lyrics="l", window=window, seed=1)),
        rate=ac.ACE_STEP_RATE, **on_a_source)
    add("YuE2 from text", *body(build_yue2_audiocpp_body(_yue2_params(), 1)))
    add("YuE2 cover (score from SheetSage2)", *body(build_yue2_audiocpp_body(
        _yue2_params(), 1, abc="X:1\nK:C\n", min_tokens=150, max_tokens=175)))
    add("YuE2 same style", *body(build_yue2_audiocpp_body(
        _yue2_params(), 1, min_tokens=500, max_tokens=1000, prefix=[3, 1, 2], guidance_scale=1.5)))
    add("YuE2 same style, the section's codes (similar._section_codes_on_audiocpp)", ac.yue2_model_id(ac.YUE2_STOCK),
        similar.section_codes_request("x", 7, work / "section.wav"))
    add("SheetSage2 (similar._score_on_audiocpp)", ac.SHEETSAGE2_MODEL_ID, {}, rate=ac.SHEETSAGE2_INPUT_RATE,
        source=track, channels=1)
    add("ROSVOT (similar._rosvot_on_audiocpp)", ac.ROSVOT_MODEL_ID, {"options": {"output_format": "json"}},
        rate=ac.ROSVOT_INPUT_RATE, source=work / "rosvot-0.wav", channels=1)
    add("Music Flamingo describe (describe.audiocpp_request)", ac.MUSIC_FLAMINGO_MODEL_ID,
        mp_describe.audiocpp_request("describe it", max_tokens=100), rate=ac.MUSIC_FLAMINGO_INPUT_RATE, source=track,
        channels=1)
    add("Qwen3-ASR or GigaAM lyrics transcription (commands._music_transcribe_on_audiocpp)", ac.QWEN3_ASR_MODEL_ID,
        {"return_timestamps": True}, rate=16000, source=work / "vocals.wav", channels=1)
    add("the same, asked for the text alone", ac.GIGAAM_ASR_MODEL_ID, {}, rate=16000, source=work / "vocals.wav",
        channels=1)
    return out


@pytest.mark.asyncio
async def test_every_request_a_job_kind_sends_names_files_inside_the_input_folder_only(tmp_path, monkeypatch):
    engine = _engine(tmp_path, HelpRunner())
    sent, converted, track = _a_run_of(engine, monkeypatch, tmp_path)
    work = engine.work_dir()
    kinds = _kinds(track, work)
    seen_a_path = False
    try:
        for name, model, request, kw in kinds:
            kw = dict(kw)
            if "source" in kw:
                kw.setdefault("rate", 16000)
            before = len(sent.bodies)
            await engine.run_task(model, request, **kw)
            [body] = sent.bodies[before:]
            problems = request_path_problems(body["request"], engine.read_folders())
            assert problems == [], f"{name}: {problems}"
            for field, path in _path_strings(body["request"]):
                seen_a_path = True
                assert Path(path).is_absolute(), f"{name}: {field} is not absolute"
                assert Path(path).resolve().is_relative_to(engine.inputs_dir.resolve()), f"{name}: {field} is outside"
            # a person's file is never sent in place: the server is given the WAV DPC made of it
            assert str(track) not in json.dumps(body), name
            if "source" in kw:
                assert Path(body["request"]["audio"]).parent == engine.inputs_dir, name
        assert seen_a_path and len(converted) >= 9 and len(kinds) >= 14
        assert not list(engine.inputs_dir.glob(ac.INPUT_GLOB))          # each input was removed after its run
    finally:
        engine.release_work_dir(work)


@pytest.mark.asyncio
async def test_the_same_requests_go_on_a_build_without_the_flag_with_the_same_files(tmp_path, monkeypatch):
    engine = _engine(tmp_path, HelpRunner(HELP_WITHOUT))
    sent, _converted, track = _a_run_of(engine, monkeypatch, tmp_path)
    await engine.run_task(ac.SHEETSAGE2_MODEL_ID, {}, source=track, rate=ac.SHEETSAGE2_INPUT_RATE, channels=1)
    [body] = sent.bodies
    assert Path(body["request"]["audio"]).parent == engine.inputs_dir


@pytest.mark.asyncio
async def test_a_request_that_names_a_file_outside_the_folder_is_refused_before_it_goes_out(tmp_path, monkeypatch):
    engine = _engine(tmp_path, HelpRunner())
    sent, _converted, track = _a_run_of(engine, monkeypatch, tmp_path)
    for options in ({"semantic_prefix_audio": str(track)},                   # outside, absolute
                    {"semantic_prefix_audio": "section.wav"},                # relative
                    {"yue2.audio_tokenizer_gguf": str(track)},               # outside, family prefix
                    {"style_file": str(engine.inputs_dir / ".." / "node.key")}):
        with pytest.raises(MusicEngineError) as err:
            await engine.run_task(ac.yue2_model_id(ac.YUE2_STOCK), {"options": options})
        assert err.value.code == "invalid_params"
        assert next(iter(options)) in err.value.message and str(track.parent) not in err.value.message
    with pytest.raises(MusicEngineError):
        await engine.run_task("m", {"audio": str(track)})
    assert sent.bodies == []
    # a neighbour: the same field inside the folder goes
    engine.inputs_dir.mkdir(parents=True, exist_ok=True)
    await engine.run_task("m", {"options": {"semantic_prefix_audio": str(engine.inputs_dir / "section.wav")}})
    assert len(sent.bodies) == 1


@pytest.mark.asyncio
async def test_a_work_folder_lies_inside_the_input_folder_for_both_servers(tmp_path, monkeypatch):
    home = tmp_path / "dpc"
    install_binary(home)
    whisper_package(home, monkeypatch)
    for engine in (make_engine(home), make_transcriber(home, "turbo")):
        work = engine.work_dir()
        try:
            assert work.is_absolute() and work.parent == engine.inputs_dir
            assert request_path_problems({"options": {"semantic_prefix_audio": str(work / "section.wav")}},
                                         engine.read_folders()) == []
        finally:
            engine.release_work_dir(work)


@pytest.mark.asyncio
async def test_a_voice_message_reaches_the_whisper_server_as_a_wav_in_its_own_folder_and_the_config_says_so(
        tmp_path, monkeypatch):
    home, record = tmp_path / "dpc", tmp_path / "record"
    install_binary(home)
    whisper_package(home, monkeypatch)
    voice_env(monkeypatch, record)
    engine = make_transcriber(home)
    engine._help_runner = HelpRunner()
    voice = a_voice(tmp_path)                       # in a conversation's own folder, outside the DPC temp folders
    try:
        await engine.transcribe(voice, audio_s=4.0, purpose="voice message")
        [sent] = runs(record)
        [start] = starts(record)
        assert start["config"]["read_folders"] == [str(engine.inputs_dir)]
        assert request_path_problems(sent["request"], [Path(f) for f in start["config"]["read_folders"]]) == []
        assert str(voice) not in json.dumps(sent["request"])
    finally:
        await engine.shutdown()
