"""What the review of the local Whisper retirement found (Anti and Zcode, 2026-12-24), each with a neighbouring input:

- `task: translate` is a setting to change: its refusal sends the audio to no cloud and no peer; any other failure still
  goes on, and its reason is in the last error;
- a cancelled download is not followed by the next one, and the audio.cpp server's own is followed by the question about
  the Whisper package;
- a receiver whose server is not up yet hears a message itself when the program and the package are on disk;
- a song's word times stay inside their window; an unload asked for during a call is carried out after the last one;
- a kill from the Agent map, the shutdown and a providers reload reach the Whisper server's own engine.
"""

import asyncio
import json
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from dpc_client_core import process_registry
from dpc_client_core.llm_manager import LLMManager
from dpc_client_core.managers import audiocpp_fetcher
from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music import job_schemas as js
from dpc_client_core.process_commands import ProcessCommandsMixin
from dpc_client_core.providers import whisper_provider as wp
from dpc_client_core.service import CoreService
from dpc_client_core.settings import Settings
from dpc_client_core.voice_service import VoiceService

from tests._card_lease_helpers import BOUND, fast, nothing_left, until  # noqa: F401
from tests._voice_cascade_helpers import cloud_provider, received, speaking, voice_service
from tests._whisper_lease_helpers import audiocpp_stand_in, gpu_whisper, lease_of, server_of
from tests.test_a_cover_runs_on_audio_cpp_with_the_cover_route_when_acestep_is_there import LINES, CoverRig, _rig_at
from tests.test_what_local_whisper_lacks_is_downloaded_in_turn_and_nothing_else_is import SERVER, WHISPER, Whisper, voice

pytestmark = pytest.mark.usefixtures("fast")


async def bounded(call):
    return await asyncio.wait_for(call, BOUND)


# -- the refusal of a translation ----------------------------------------------------------------------------------


@pytest.fixture
def audio(tmp_path):
    path = tmp_path / "voice.wav"
    path.write_bytes(b"RIFF....WAVE")
    return path


@pytest.mark.asyncio
@pytest.mark.parametrize("task", ["translate", " Translate "])
async def test_a_translate_alias_sends_the_audio_to_no_cloud_and_no_peer(monkeypatch, audio, task):
    p = gpu_whisper(monkeypatch)
    p.task = task
    svc = voice_service({"turbo": p, "openai": cloud_provider()}, ["turbo", "openai"], bound=1.0, fallback=True)
    answer = await bounded(svc.transcribe_audio(file_path=str(audio), provider_alias="turbo"))
    assert answer["status"] == "error" and "does not translate" in answer["error"]
    # a received voice message: the next alias of the list is not asked either, and the person is told why
    await bounded(received(svc, audio))
    svc._transcribe_with_openai.assert_not_awaited()
    svc._transcribe_with_peer.assert_not_awaited()
    toasts = [c.args[1]["message"] for c in svc.local_api.broadcast_event.await_args_list if c.args[0] == "error_toast"]
    assert len(toasts) == 2 and all("does not translate" in t for t in toasts)
    with pytest.raises(wp.TranslationRefused):
        await bounded(p.ensure_model_loaded())       # and no download is offered for it


@pytest.mark.asyncio
async def test_any_other_failure_still_goes_to_the_cloud_and_its_reason_is_in_the_last_error(monkeypatch, audio):
    p = gpu_whisper(monkeypatch, load_fails=True)
    svc = voice_service({"turbo": p, "openai": cloud_provider()}, ["turbo"], bound=1.0, fallback=True)
    answer = await bounded(svc.transcribe_audio(file_path=str(audio), provider_alias="turbo"))
    assert (answer["status"], answer["provider"]) == ("success", "openai")
    svc.llm_manager.providers.pop("openai")
    answer = await bounded(svc.transcribe_audio(file_path=str(audio), provider_alias="turbo"))
    assert answer["status"] == "error" and "fake" in answer["error"] and "no OpenAI provider" in answer["error"]
    await until(lambda: not lease_of(p).granted)


# -- the downloads ---------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_cancelled_download_ends_the_walk():
    cancelled = {"status": "success", "cancelled": True, "model_name": SERVER}
    svc, fetched = voice(Whisper(SERVER, WHISPER, never_seen=True), answer=cancelled)
    assert await svc.download_whisper_model("turbo") == cancelled
    assert [name for name, _ in fetched] == [SERVER]


@pytest.mark.asyncio
@pytest.mark.parametrize("name, alias, answer, asks", [
    (SERVER, "turbo", {"status": "success"}, True),
    (SERVER, "turbo", {"status": "success", "cancelled": True}, False),
    (SERVER, "turbo", {"status": "error", "error": "x"}, False),
    (SERVER, None, {"status": "success"}, False),            # asked for by the music engine's settings
    (SERVER, "openai", {"status": "success"}, False),
    (WHISPER, "turbo", {"status": "success"}, False),
])
async def test_the_servers_download_for_a_whisper_alias_is_followed_by_the_question_about_the_package(
        name, alias, answer, asks):
    svc = CoreService.__new__(CoreService)
    svc.model_download_service = SimpleNamespace(download_model=AsyncMock(return_value=answer))
    svc.llm_manager = SimpleNamespace(providers={"turbo": Whisper(), "openai": cloud_provider()})
    svc.voice_service = SimpleNamespace(preload_whisper_model=AsyncMock(return_value={"status": "error"}))
    assert await svc.download_model(name, alias) == answer
    assert svc.voice_service.preload_whisper_model.await_args_list == ([((alias,),)] if asks else [])


def test_the_dialog_says_what_audio_cpp_is_for_whoever_asked():
    assert audiocpp_fetcher.purpose_of() == audiocpp_fetcher.PURPOSE


# -- a receiver ------------------------------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("warm, here, ready", [(True, False, True), (False, True, True), (False, False, False)])
async def test_a_receiver_hears_a_message_itself_when_whisper_is_on_disk_and_waits_when_it_is_not(
        monkeypatch, warm, here, ready):
    svc, _ = voice(Whisper())
    svc.llm_manager.providers["turbo"].is_model_loaded = lambda: warm
    svc.settings = MagicMock(get_voice_transcription_provider_priority=lambda: ["gone", "turbo"])
    monkeypatch.setattr(wp, "audiocpp_whisper_is_here", lambda: here)
    assert await VoiceService._check_transcription_capability(svc, True) is ready
    assert await VoiceService._check_transcription_capability(svc, False) is True      # a sender: it exists


# -- word times ------------------------------------------------------------------------------------------------------


def _word(word, a, b):
    return {"word": word, "start_sample": a, "end_sample": b}


def test_a_windows_word_times_are_finite_and_inside_it_and_a_whole_recording_is_not_cut_by_a_declared_length():
    raw = {"text": "a b c d e", "language": "en", "words": [
        _word("a", -800, 1600), _word("b", float("nan"), 3200), _word("c", 3200, float("inf")),
        _word("d", 14400, 48000), _word("e", 32000, 48000)]}
    window = ac.AudioCppTranscriber._answer(raw, "auto", 1.0, ends_at=1.0)
    assert [(w["word"], w["start"], w["end"]) for w in window["words"]] == [("a", 0.0, 0.1), ("d", 0.9, 1.0), ("e", 1.0, 1.0)]
    assert window["segments"][-1]["end"] == 1.0
    whole = ac.AudioCppTranscriber._answer(raw, "auto", 1.0)
    assert [w["end"] for w in whole["words"]] == [0.1, 3.0, 3.0]


# -- an unload during a call -----------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_unload_during_a_call_is_carried_out_when_the_last_call_ends(monkeypatch):
    gate = asyncio.Event()
    p = gpu_whisper(monkeypatch, gate=gate, idle_s=0)          # 0: no idle stop would ever do it
    first = asyncio.create_task(p.transcribe("a"))
    await until(lambda: p.ran == ["a"])
    second = asyncio.create_task(p.transcribe("b"))
    await until(lambda: p._audiocpp_slot().pending == 2)
    await bounded(p.unload_model_async("switched_provider"))
    assert p.unloads == 0 and p.is_model_loaded()
    gate.set()
    assert [(await bounded(call))["text"] for call in (first, second)] == ["a", "b"]
    await until(lambda: p.unloads == 1 and not lease_of(p).granted)
    # done once: the next call starts a server that stays
    await bounded(p.transcribe("c"))
    await asyncio.sleep(0.1)
    assert p.unloads == 1 and p.loads == 2 and p.is_model_loaded()
    await bounded(p.shutdown_unload(timeout=2))
    await nothing_left()


@pytest.mark.asyncio
async def test_an_unload_asked_for_while_the_server_is_still_starting_is_carried_out_after_the_call(monkeypatch):
    p = gpu_whisper(monkeypatch, idle_s=0)
    go = threading.Event()
    monkeypatch.setattr(wp, "_cannot_hear", lambda _engine: None if go.wait(BOUND) else RuntimeError("never let go"))
    call = asyncio.create_task(p.transcribe("a"))
    try:
        await until(lambda: p._audiocpp_slot().pending == 1)
        await bounded(p.unload_model_async("requested"))
        assert p.loads == 0
    finally:
        go.set()
    assert (await bounded(call))["text"] == "a"
    await until(lambda: p.unloads == 1 and not lease_of(p).granted)
    await until(lambda: p._audiocpp_slot().stop_asked is None)
    # the neighbour: with no call on its way an unload of a server that is not up is nothing to remember
    await bounded(p.unload_model_async("requested"))
    assert p._audiocpp_slot().stop_asked is None


@pytest.mark.asyncio
async def test_a_call_with_no_unload_asked_leaves_its_server_up(monkeypatch):
    p = gpu_whisper(monkeypatch, idle_s=0)
    await bounded(p.transcribe("a"))
    await asyncio.sleep(0.1)
    assert p.unloads == 0 and p.is_model_loaded()
    await bounded(p.shutdown_unload(timeout=2))


# -- who else stops the server ----------------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("twin", [False, True])
async def test_a_kill_from_the_agent_map_goes_through_the_whisper_servers_engine(monkeypatch, twin):
    p = gpu_whisper(monkeypatch)
    if twin:
        p = p._the_cpu_twin()
    engine = server_of(p)
    engine._proc = SimpleNamespace(returncode=None, pid=4242)
    engine._set_state("running")
    engine.stop = AsyncMock(return_value=True)
    registry = SimpleNamespace(kill_by_hand=MagicMock(return_value=(None, "", "not here")))
    monkeypatch.setattr(process_registry, "get_registry", lambda: registry)
    svc = ProcessCommandsMixin()
    row = dict(launcher_kind="subsystem", launcher=engine.PROCESS_LAUNCHER, started_at="t")
    through, done, _said = await svc._kill_through_its_owner(SimpleNamespace(pid=4242, **row))
    assert (through, done) == ("local_whisper", True)
    engine.stop.assert_awaited_once_with("ui_stop")
    # another audio.cpp child (the music server's) is not Whisper's
    assert (await svc._kill_through_its_owner(SimpleNamespace(pid=4243, **row)))[0] == "process_registry"
    engine.stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_call_on_its_way_counts_as_the_aliass_call_before_anything_is_loaded(monkeypatch):
    p, other = gpu_whisper(monkeypatch), gpu_whisper(monkeypatch, "other")
    slot = p._audiocpp_slot()
    assert not p.has_calls()
    slot.pending = 1
    assert p.has_calls() and not p.is_model_loaded() and not other.has_calls()
    slot.pending = 0


@pytest.mark.asyncio
@pytest.mark.parametrize("on_twin", [False, True])
async def test_the_shutdown_drains_an_alias_whose_call_has_loaded_nothing_yet_and_leaves_an_idle_one(monkeypatch, on_twin):
    p, idle = gpu_whisper(monkeypatch), gpu_whisper(monkeypatch, "other")
    for provider in (p, idle):
        provider.shutdown_unload = AsyncMock()
    slot = (p._the_cpu_twin() if on_twin else p)._audiocpp_slot()
    slot.pending = 1
    svc = CoreService.__new__(CoreService)
    svc.llm_manager = SimpleNamespace(providers={"turbo": p, "other": idle})
    await svc._stop_local_whisper()
    p.shutdown_unload.assert_awaited_once_with()
    idle.shutdown_unload.assert_not_awaited()
    slot.pending = 0


def test_a_reload_with_no_event_loop_keeps_a_live_server_listed_and_drops_a_dead_one(monkeypatch):
    audiocpp_stand_in(monkeypatch)
    p, q = gpu_whisper(monkeypatch), gpu_whisper(monkeypatch, "other")
    q._audiocpp_slot()
    engine = server_of(p)
    engine._proc = SimpleNamespace(returncode=None, pid=4242)
    engine._set_state("running")
    wp.retire_audiocpp_slots([])
    assert [key[0] for key in wp._AUDIOCPP_SLOTS] == ["turbo"]
    assert [m["name"] for m in wp.loaded_whisper_models()] == ["turbo"]


def test_a_running_twins_server_takes_the_idle_seconds_of_an_alias_that_came_back(monkeypatch):
    old = gpu_whisper(monkeypatch)
    old.config["cpu_idle_unload_s"] = 5
    slot = old._the_cpu_twin()._audiocpp_slot()
    assert slot.idle_fn() == 5
    new = gpu_whisper(monkeypatch)
    new.config["cpu_idle_unload_s"] = 90
    slot.engine._proc = SimpleNamespace(returncode=None, pid=1)
    wp.retire_audiocpp_slots([new])
    assert slot.idle_fn() == 90 and slot.engine.config.idle_stop_s == 90


# -- the rest --------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("asked, found", [
    ("openai/whisper-large-v3-turbo", "voice"), ("llama3", "chat"), ("openai/whisper-medium", "voice"), ("nothing", None)])
def test_a_peer_asking_for_turbo_finds_the_whisper_alias_whatever_model_it_names(asked, found):
    llm = LLMManager.__new__(LLMManager)
    llm.providers = {"chat": SimpleNamespace(model="llama3", config={"type": "ollama"}),
                     "voice": SimpleNamespace(model="openai/whisper-medium", config={"type": "local_whisper"})}
    assert llm.find_provider_by_model(asked) == found


@pytest.mark.parametrize("text", ["[background_models]\nwhisper_idle_s = 30\n", "[background_models]\n", ""])
def test_a_config_from_before_the_retirement_still_loads(tmp_path, text):
    (tmp_path / "config.ini").write_text(text, encoding="utf-8")
    assert Settings(tmp_path).get_local_transcription_enabled() in (True, False)


@pytest.mark.asyncio
@pytest.mark.parametrize("stays, outcome", [(True, "could_not_let_go"), (False, "let_go")])
async def test_a_server_that_outlives_its_stop_did_not_let_go_of_the_card(monkeypatch, stays, outcome):
    engine = server_of(gpu_whisper(monkeypatch))
    engine._proc = SimpleNamespace(returncode=None, pid=None)

    async def stop(why, **_kw):
        if not stays:
            engine._proc = None
    monkeypatch.setattr(engine, "stop", stop)
    assert await engine._yield_card("music") == outcome


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [None, b"{not json", b"\xff\xfe", b"[]", b'{"source_audio": {}}', b'{"seed": "x"}',
                                     b'{"seed": Infinity}'])
async def test_a_song_job_resumed_on_a_damaged_record_is_refused_with_a_reason_and_no_path(tmp_path, monkeypatch, content):
    _rec, home, server = _rig_at(tmp_path, monkeypatch)
    async with CoverRig(home, server, monkeypatch) as rig:
        entry, _base = await rig.source()
        job = rig.propose("cover", entry, {"caption": "bossa nova", "lyrics": LINES, "engine": "acestep"})
        rig.store.write_payload(job["id"], "song.request.json", json.dumps({"seed": 1}).encode(), endpoint=None)
        path = rig.store.payload_path(job["id"], "song.request.json")
        path.unlink() if content is None else path.write_bytes(content)
        await rig.runner.run_job(job["id"])
        ended = rig.store.get_job(job["id"])
        assert ended["state"] in (js.FAILED, js.UNSUPPORTED)
        why = ended["state_reason"]
        assert "invalid_payload" in why and str(tmp_path) not in why and "internal error" not in why.lower()
