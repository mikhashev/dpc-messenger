"""An agent can have a library track or a generated take (including unpromoted / failed-QA
takes) described by Music Flamingo via `music_describe_track` (description only, never
exposing `judge_music_take` / `music/qc.py`).

Covers:
1. Card falsifier: unpromoted / failed-QA `take_id` returns Music Flamingo's description
   (vocals, genre, instruments, mood, bpm, key, time_signature, style) without exposing QC.
2. Library `track_id` path + shared content-hash disk cache (`refresh=False` hits cache with
   `cached: yes` without calling Flamingo; `refresh=True` re-runs Flamingo).
3. Input validation: neither `track_id` nor `take_id`, both provided, or non-bool `refresh`
   refused cleanly before calling the service.
4. Card-borrow & self-wait check (CC #79):
   - `_CARD_HOLD`, `_CARD_BORROW`, and `_CARD_WAIT_LIMIT` propagate across `_service_call`
     (`asyncio.run_coroutine_threadsafe`) onto the event loop where `describe_music_track` /
     `describe_music_take` runs.
   - Real `LlamaServerSupervisor` / `StrataSupervisor` card-queue test: under a `llama-server`
     hold with swap ON, `music_describe_track` borrows the card cleanly without `CardHeldError`
     self-wait; under a `StrataSupervisor` hold (`DROPS_PARKED_ON_STOP = True`), a cache hit
     succeeds immediately while a cache miss refuses cleanly with `CardHeldError` / `failed`
     without deadlocking and without `LeaseWouldWaitOnItself`.
5. ADR-053 & cross-chat isolation:
   - `default_enabled is False`, `owner_approval_for_others is True`, `owner_only is False`.
   - Foreign turn: `_describe_approval` returns `Ask(..., cost=GPU_CARD_COST_LINE)` for
     in-chat track/take, and neutral `Refuse` (no existence oracle) for out-of-chat or
     nonexistent track/take before raising a card.
   - Multi-node group even on owner turn: refuses out-of-chat `track_id` and `take_id`
     neutrally.
6. Agent-only service helper boundary: `describe_music_take` is NOT in `MUSIC_COMMANDS` or
   `local_api.ALLOWED_COMMANDS`, and `judge_music_take` is not exposed as an agent tool.
"""

from __future__ import annotations

import asyncio
import json
import wave
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from dpc_client_core import local_api
from dpc_client_core.dpc_agent import owner_approval
from dpc_client_core.dpc_agent.agent import ASKER_HUMAN, OTHER_NODE_TURN, OWNER_TURN, Asker
from dpc_client_core.dpc_agent.loop import _execute_with_timeout
from dpc_client_core.dpc_agent.owner_approval import Ask, GPU_CARD_COST_LINE, Refuse
from dpc_client_core.dpc_agent.tools import music as music_tools
from dpc_client_core.dpc_agent.tools.registry import ToolContext, ToolRegistry
from dpc_client_core.managers import llama_server_supervisor as base_mod
from dpc_client_core.managers.llama_server_supervisor import (
    LlamaServerSupervisor,
    card_held_for,
    current_card_hold,
)
from dpc_client_core.music import describe as mp_describe
from dpc_client_core.music import job_schemas as js
from dpc_client_core.music import qa as mp_qa
from dpc_client_core.music.commands import MUSIC_COMMANDS
from dpc_client_core.providers.llamacpp_server_provider import _ACTIVE_SUPERVISORS
from tests._acestep_helpers import Rig, free_env, from_text, install_fake_engine
from tests.test_music_cross_chat_gates import (
    FRIEND,
    FRIENDS_GROUP,
    ONE_TO_ONE,
    OWNER_ASKER,
    _MultiChatService,
    _exec,
    _multi_ctx,
    _populate_world,
    _seed_world,
)
from tests.test_one_local_engine_holds_the_card import _llama, _strata
from tests.test_the_owners_agent_makes_music_through_the_music_tools_with_approval_limits_and_the_self_wait_rule import (  # noqa: E501
    AGENT,
    BOUND,
    CHAT,
    MusicService,
    Person,
    _clean,
    call,
    home,
    make_ctx,
    registry_for,
)

__all__ = ["_clean", "home"]

ANSWER = {
    "genre": "synthwave",
    "tags": ["retro", "analog", "night drive"],
    "instruments": ["synth bass", "drum machine", "female voice"],
    "vocals": "female",
    "bpm": 118,
    "key": "A minor",
    "time_signature": "4/4",
    "mood": "driving",
    "style": "synthwave, analog synth bass, drum machine, female vocals, 118 bpm",
}


class _FakeDescriber:
    """Fake Music Flamingo provider with optional real supervisor gate."""

    def __init__(self, answer=None, *, supervisor=None):
        self.answer = dict(answer or ANSWER)
        self.supervisor = supervisor
        self.calls = []
        self.model = "music-flamingo-hf"
        self.config = {"type": "llamacpp_server"}
        self._usage = {"prompt_tokens": 1200, "completion_tokens": 90, "finish_reason": "stop"}

    def supports_audio(self):
        return True

    def server_window(self):
        return 16384

    def get_last_usage(self):
        return dict(self._usage)

    async def generate_with_audio(self, prompt, audio, **kwargs):
        self.calls.append((prompt, Path(audio).name, kwargs))
        if self.supervisor is not None:
            await self.supervisor.ensure_running()
        if "response_format" in kwargs:
            return json.dumps(self.answer)
        return "A driving retro synthwave track with clear female vocals over analog bass."


def _copy_decoder():
    def decode(src, dest, start, length):
        Path(dest).write_bytes(Path(src).read_bytes())
    return decode


def _write_wav(path: Path, seconds: float = 2.0, freq: float = 440.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    sr = 16000
    n = int(sr * seconds)
    pcm = (0.2 * np.sin(2 * np.pi * freq * np.arange(n) / sr) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())
    return path


class _FakeAudioCppEngine:
    """Fake audio.cpp engine running Music Flamingo 2601 under a real `CardLease`."""

    KEY = "audiocpp"

    def __init__(self, answer=None):
        import contextlib
        from dpc_client_core.managers import card_lease
        self.answer = dict(answer or ANSWER)
        self.calls = []
        self._alive = False
        self._cm = contextlib.asynccontextmanager
        self.card_lease = card_lease.CardLease(
            "music:audiocpp", kind="music", engine="audio.cpp", display="audio.cpp",
            vram_mib=10500, yield_cost="engine", on_yield=self._on_yield,
            waits_for_engines=True,
        )

    async def _on_yield(self, reason="swap"):
        if not self._alive:
            return "nothing_to_give"
        await self.stop(reason)
        return "let_go"

    def music_flamingo_problem(self):
        return None

    def package_pin_problem(self, *_a, **_kw):
        return None

    def music_flamingo_registration(self):
        return {"id": "music_flamingo_2601"}

    def alive(self):
        return self._alive

    def in_use(self, what="music Describe source", **acquire_kw):
        @self._cm
        async def _use():
            acquire_kw.setdefault("wait_s", None)
            async with self.card_lease.use(what, **acquire_kw):
                yield
        return _use()

    async def start(self, models=None):
        self._alive = True

    async def stop(self, reason="ui_stop", keep_the_card=False):
        self._alive = False
        if not keep_the_card:
            self.card_lease.release_when_empty(f"fake audio.cpp stop ({reason})", holds=self.alive)

    async def run_task(self, _model_id, request, **_kw):
        instruct = (request.get("options") or {}).get("instruct", "")
        self.calls.append((instruct, request))
        if "JSON object only" in instruct:
            return {"text": json.dumps(self.answer), "timing": {"wall_ms": 1.0}}
        return {"text": "A driving retro synthwave track with clear female vocals over analog bass.",
                "timing": {"wall_ms": 1.0}}


def _install_audiocpp_engine(service, engine):
    from dpc_client_core.music import audiocpp as ac
    from dpc_client_core.music.engines import MusicEngines
    base = service._music_engine_set() if hasattr(service, "_music_engine_set") else None
    existing = dict(base._engines) if base is not None else {}
    default = base.default if base is not None else ac.KEY
    service._music_engines_instance = MusicEngines({**existing, ac.KEY: engine}, default=default)
    return engine


class _DescribingService(MusicService):
    def __init__(self, home_dir, rig, person, engine=None):
        super().__init__(home_dir, rig, person)
        self.llm_manager = SimpleNamespace(providers={})
        if engine is not None:
            _install_audiocpp_engine(self, engine)


def _create_failed_qa_unpromoted_take(rig, wav_path: Path, *, content_hash: str,
                                      duration_s: float = 12.0, conversation_id: str = CHAT):
    """Create a job in review with one unpromoted, failed-QA take (library_track_id=None)."""
    job = rig.store.create_job(
        js.GENERATE_FROM_TEXT,
        from_text(variants=1),
        requested_by={"kind": js.REQUESTER_AGENT, "agent_id": AGENT,
                      "conversation_id": conversation_id, "turn_id": "turn-qa"},
    )
    rig.store.write_payload(job["id"], "lm.request.json", b'{"prompt": "test"}', endpoint="/lm")
    rig.store.start_job(job["id"])
    gates = {
        "length": mp_qa.length_gate(duration_s, duration_s, mp_qa.LENGTH_EXACT),
        "clipping": mp_qa.clipping_gate({"peak_db": 0.0, "peak_count": 12})[0],
        "true_peak": mp_qa.true_peak_gate(0.0),
        "silence": mp_qa.silence_gate({"whole": True, "leading_s": 0.0, "tail_s": 0.0,
                                       "longest_internal_s": duration_s, "runs": []}),
    }
    record = mp_qa.build_record(
        gates=gates, measurements={"duration_s": duration_s},
        integrated_lufs=-14.0, true_peak_dbtp=0.0, clipped_samples=12, measured_by="test ffmpeg",
    )
    take = rig.store.add_take(
        job["id"],
        variant=1,
        file_uri=wav_path.resolve().as_uri(),
        content_hash=content_hash,
        title="Unpromoted QA Fail",
        seed=99,
        synth_batch_size=1,
        synth_batch_index=0,
        payload="lm.request.json",
        sample_rate=16000,
        channels=1,
        duration_s=duration_s,
        library_track_id=None,
        qa=record["qa"],
        qa_report=record["qa_report"],
    )
    rig.store.finish_job(job["id"])
    return job, take


@pytest.mark.asyncio
async def test_unpromoted_failed_qa_take_is_described_without_exposing_qc(home, monkeypatch):
    monkeypatch.setattr(mp_describe, "ffmpeg_window_decoder", lambda *a, **k: _copy_decoder())
    describer = _FakeAudioCppEngine()
    async with Rig(home, start_runner=False) as rig:
        wav = _write_wav(home / "music" / "generated" / "unpromoted.wav")
        _job, take = _create_failed_qa_unpromoted_take(
            rig, wav, content_hash="sha256:" + "a" * 64, duration_s=14.0,
        )
        assert take["library_track_id"] is None

        svc = _DescribingService(home, rig, Person(True), describer)
        ctx = make_ctx(home, svc)
        reg = registry_for(ctx)

        out = await call(reg, ctx, "music_describe_track", take_id=take["id"])
        assert f"take {take['id']}" in out
        assert "cached: no" in out
        assert "coverage: whole" in out
        assert "vocals: female" in out
        assert "genre: synthwave" in out
        assert "mood: driving" in out
        assert "bpm: 118" in out
        assert "key: A minor" in out
        assert "time_signature: 4/4" in out
        assert "instruments: synth bass, drum machine, female voice" in out
        assert "tags: retro, analog, night drive" in out
        assert f"style: {ANSWER['style']}" in out
        assert mp_describe.CAVEAT in out
        assert len(describer.calls) == 2

        # Description-only boundary: no QC/judge tool or score exposed
        assert "judge_music_take" not in music_tools.MUSIC_TOOL_NAMES
        assert "judge_music_take" not in set(reg.available_tools())
        assert "quality score" not in out.lower()


@pytest.mark.asyncio
async def test_library_track_and_shared_content_hash_cache_and_refresh(home, monkeypatch):
    monkeypatch.setattr(mp_describe, "ffmpeg_window_decoder", lambda *a, **k: _copy_decoder())
    describer = _FakeAudioCppEngine()
    async with Rig(home, start_runner=False) as rig:
        audio_hash = "sha256:" + "b" * 64
        wav = _write_wav(home / "music" / "generated" / "shared.wav")
        entry = await rig.library.register_generated(str(wav), job_id="job_" + "1" * 16, lineage={"variant": 1})
        rig.library._entries[entry["id"]]["duration_s"] = 25.0
        rig.library._entries[entry["id"]]["content_hash"] = audio_hash
        _job, take = _create_failed_qa_unpromoted_take(rig, wav, content_hash=audio_hash, duration_s=25.0)

        svc = _DescribingService(home, rig, Person(True), describer)
        ctx = make_ctx(home, svc)
        reg = registry_for(ctx)

        # First call on track_id runs Flamingo (cache miss)
        first = await call(reg, ctx, "music_describe_track", track_id=entry["id"])
        assert f"track {entry['id']}" in first
        assert "cached: no" in first
        assert "vocals: female" in first
        assert len(describer.calls) == 2

        # Second call on track_id hits disk cache (no Flamingo call)
        second = await call(reg, ctx, "music_describe_track", track_id=entry["id"])
        assert "cached: yes" in second
        assert len(describer.calls) == 2

        # Take with the same content_hash shares the same disk cache!
        take_cached = await call(reg, ctx, "music_describe_track", take_id=take["id"])
        assert f"take {take['id']}" in take_cached
        assert "cached: yes" in take_cached
        assert "vocals: female" in take_cached
        assert len(describer.calls) == 2

        # refresh=True bypasses the cache and re-runs Flamingo
        refreshed = await call(reg, ctx, "music_describe_track", track_id=entry["id"], refresh=True)
        assert "cached: no" in refreshed
        assert len(describer.calls) == 4


@pytest.mark.asyncio
async def test_input_validation_refuses_cleanly_before_calling_service(home):
    calls = []

    class _SpyService:
        async def describe_music_track(self, **kw):
            calls.append(("track", kw))
            return {"status": "ok"}

        async def describe_music_take(self, **kw):
            calls.append(("take", kw))
            return {"status": "ok"}

    ctx = make_ctx(home, _SpyService())
    reg = registry_for(ctx)

    for bad_args in (
        {},
        {"track_id": "", "take_id": "   "},
        {"track_id": "trk_1", "take_id": "take_1"},
        {"track_id": "trk_1", "refresh": "yes"},
        {"take_id": "take_1", "refresh": 1},
    ):
        out = await call(reg, ctx, "music_describe_track", **bad_args)
        assert out.startswith("⚠️ music_describe_track:") or out.startswith("⚠️ TOOL_ARG_ERROR (music_describe_track):"), (bad_args, out)
        direct = music_tools.music_describe_track.__wrapped__(ctx, **bad_args)
        assert direct.startswith("⚠️ music_describe_track:"), (bad_args, direct)
    for bad_type_args in ({"track_id": 123}, {"take_id": ["take_1"]}):
        direct = music_tools.music_describe_track.__wrapped__(ctx, **bad_type_args)
        assert direct.startswith("⚠️ music_describe_track:"), (bad_type_args, direct)
    assert calls == []


@pytest.mark.asyncio
async def test_card_borrow_and_wait_limit_propagate_across_service_call(home):
    observed = {}

    class _ContextProbeService:
        async def describe_music_take(self, take_id=None, refresh=False):
            observed["hold"] = current_card_hold()
            observed["borrow"] = base_mod._CARD_BORROW.get()
            observed["limit"] = base_mod._CARD_WAIT_LIMIT.get()
            return {
                "status": "ok",
                "take_id": take_id,
                "description": {
                    "cached": False, "model": "music-flamingo", "alias": "music_flamingo",
                    "whole": True, "windows": [{"start_s": 0.0, "end_s": 10.0}],
                    "answer": ANSWER, "caveat": mp_describe.CAVEAT,
                },
            }

    ctx = make_ctx(home, _ContextProbeService())
    reg = registry_for(ctx)

    async with card_held_for("qwen27", "accepted_request", agent_id=AGENT, conversation_id=CHAT) as hold:
        out = await call(reg, ctx, "music_describe_track", take_id="take_probe")
    assert "vocals: female" in out
    assert observed["hold"] is hold
    assert observed["borrow"] is True
    assert observed["limit"] == (music_tools.DESCRIBE_TOOL_TIMEOUT_S, "the tool's own timeout")


@pytest.mark.asyncio
async def test_card_borrow_with_real_supervisors_llama_swaps_and_strata_refuses_miss_only(tmp_path, monkeypatch):
    dpc_home = tmp_path / "dpc-card"
    install_fake_engine(dpc_home)
    monkeypatch.setattr(base_mod, "DPC_HOME", dpc_home)
    monkeypatch.setattr(base_mod, "resolve_binary", lambda config: dpc_home / "llama-server.exe")
    monkeypatch.setattr(base_mod, "_total_vram_mib", lambda: None)
    monkeypatch.setattr(base_mod, "_free_vram_mib", lambda **_: 30000)
    monkeypatch.setattr(base_mod, "_LAST_SWAP", None)
    monkeypatch.setattr(base_mod, "_SWAP_POLL_S", 0.005)
    monkeypatch.setattr(mp_describe, "ffmpeg_window_decoder", lambda *a, **k: _copy_decoder())
    free_env(monkeypatch)

    from dpc_client_core.settings import Settings
    settings = Settings(tmp_path / "settings")
    settings.set_local_engine_swap(True, 60, 0)
    base_mod.bind_local_engine_settings(settings)
    _ACTIVE_SUPERVISORS.clear()

    try:
        async with Rig(dpc_home, start_runner=False) as rig:
            wav = _write_wav(dpc_home / "music" / "generated" / "card.wav")
            _job, take = _create_failed_qa_unpromoted_take(
                rig, wav, content_hash="sha256:" + "c" * 64, duration_s=10.0,
            )

            # 1. Under a llama-server hold with swap ON, audio.cpp's Music Flamingo lease
            #    enters card-borrow cleanly without CardHeldError self-wait or LeaseWouldWaitOnItself.
            a = _llama("qwen27")
            _ACTIVE_SUPERVISORS["qwen27"] = a
            await a.ensure_running()

            describer = _FakeAudioCppEngine()
            svc = _DescribingService(dpc_home, rig, Person(True), describer)
            ctx = make_ctx(dpc_home, svc)
            reg = registry_for(ctx)

            async with card_held_for("qwen27", "accepted_request", agent_id=AGENT, conversation_id=CHAT):
                out = await call(reg, ctx, "music_describe_track", take_id=take["id"])
                assert "vocals: female" in out
                assert "cached: no" in out
                assert "CardHeldError" not in out and "LeaseWouldWaitOnItself" not in out
                # The turn can take the way back to its own alias afterwards
                await asyncio.wait_for(a.ensure_running(), 5)
            await describer.stop()
            await a.stop()
            _ACTIVE_SUPERVISORS.clear()

            # 2. Under a StrataSupervisor hold (DROPS_PARKED_ON_STOP = True):
            #    - Cache hit succeeds immediately without touching the GPU.
            #    - Cache miss (refresh=True) borrows the card cleanly (flash -> music:audiocpp -> flash)
            #      reporting parked_dropped honestly, without CardHeldError or LeaseWouldWaitOnItself.
            holder = _strata(tmp_path / "strata-holder", "flash")
            _ACTIVE_SUPERVISORS["flash"] = holder
            await holder.ensure_running()

            describer2 = _FakeAudioCppEngine()
            svc2 = _DescribingService(dpc_home, rig, Person(True), describer2)
            ctx2 = make_ctx(dpc_home, svc2)
            reg2 = registry_for(ctx2)

            async with card_held_for("flash", "accepted_request", agent_id=AGENT, conversation_id=CHAT) as hold2:
                cached_out = await call(reg2, ctx2, "music_describe_track", take_id=take["id"])
                assert "vocals: female" in cached_out
                assert "cached: yes" in cached_out
                assert describer2.calls == []

                miss_out = await call(reg2, ctx2, "music_describe_track", take_id=take["id"], refresh=True)
                assert "vocals: female" in miss_out
                assert "cached: no" in miss_out
                assert "CardHeldError" not in miss_out and "LeaseWouldWaitOnItself" not in miss_out
                assert len(describer2.calls) == 2
                assert base_mod.last_swap()["parked_dropped"] is True
                assert hold2.borrows_used == 1
                await asyncio.wait_for(holder.ensure_running(), 5)
            await describer2.stop()
            await holder.stop()
    finally:
        _ACTIVE_SUPERVISORS.clear()
        base_mod.bind_local_engine_settings(None)
        assert base_mod._CARD_QUEUE == []
        assert base_mod._CARD_HOLDS == {}


@pytest.mark.asyncio
async def test_music_describe_batch_runs_in_single_borrow_with_progress_and_dedup(tmp_path, monkeypatch):
    dpc_home = tmp_path / "dpc-batch"
    install_fake_engine(dpc_home)
    monkeypatch.setattr(base_mod, "DPC_HOME", dpc_home)
    monkeypatch.setattr(base_mod, "resolve_binary", lambda config: dpc_home / "llama-server.exe")
    monkeypatch.setattr(base_mod, "_total_vram_mib", lambda: None)
    monkeypatch.setattr(base_mod, "_free_vram_mib", lambda **_: 30000)
    monkeypatch.setattr(base_mod, "_LAST_SWAP", None)
    monkeypatch.setattr(base_mod, "_SWAP_POLL_S", 0.005)
    monkeypatch.setattr(mp_describe, "ffmpeg_window_decoder", lambda *a, **k: _copy_decoder())
    free_env(monkeypatch)

    from dpc_client_core.settings import Settings
    settings = Settings(tmp_path / "settings")
    settings.set_local_engine_swap(True, 60, 0)
    base_mod.bind_local_engine_settings(settings)
    _ACTIVE_SUPERVISORS.clear()

    try:
        async with Rig(dpc_home, start_runner=False) as rig:
            wav1 = _write_wav(dpc_home / "music" / "generated" / "b1.wav", freq=440.0)
            wav2 = _write_wav(dpc_home / "music" / "generated" / "b2.wav", freq=520.0)
            wav3 = _write_wav(dpc_home / "music" / "generated" / "b3.wav", freq=660.0)
            t1 = await rig.library.register_generated(str(wav1), job_id="job_" + "1" * 16, lineage={"variant": 1})
            t2 = await rig.library.register_generated(str(wav2), job_id="job_" + "2" * 16, lineage={"variant": 1})
            rig.library._entries[t1["id"]]["content_hash"] = "sha256:" + "1" * 64
            rig.library._entries[t1["id"]]["duration_s"] = 10.0
            rig.library._entries[t2["id"]]["content_hash"] = "sha256:" + "2" * 64
            rig.library._entries[t2["id"]]["duration_s"] = 10.0
            _job, take = _create_failed_qa_unpromoted_take(
                rig, wav3, content_hash="sha256:" + "3" * 64, duration_s=10.0,
            )

            holder = _strata(tmp_path / "strata-batch", "flash")
            _ACTIVE_SUPERVISORS["flash"] = holder
            await holder.ensure_running()

            describer = _FakeAudioCppEngine()
            svc = _DescribingService(dpc_home, rig, Person(True), describer)
            progress = []
            ctx = make_ctx(dpc_home, svc)
            ctx.emit_progress_fn = progress.append
            reg = registry_for(ctx)

            async with card_held_for("flash", "accepted_request", agent_id=AGENT, conversation_id=CHAT) as hold:
                # Duplicate t1 in track_ids is deduplicated; all 3 items run inside 1 card borrow.
                out = await call(
                    reg, ctx, "music_describe_track",
                    track_ids=[t1["id"], t1["id"], t2["id"]],
                    take_ids=[take["id"]],
                )
                assert f"track {t1['id']}" in out
                assert f"track {t2['id']}" in out
                assert f"take {take['id']}" in out
                assert out.count("vocals: female") == 3
                assert out.count("---") == 2
                assert len(describer.calls) == 6  # 2 prompts per item x 3 unique items
                assert hold.borrows_used == 1
                await asyncio.wait_for(holder.ensure_running(), 5)

            assert any("(1/3)" in p for p in progress)
            assert any("(2/3)" in p for p in progress)
            assert any("(3/3)" in p for p in progress)
            await describer.stop()
            await holder.stop()
    finally:
        _ACTIVE_SUPERVISORS.clear()
        base_mod.bind_local_engine_settings(None)
        assert base_mod._CARD_QUEUE == []
        assert base_mod._CARD_HOLDS == {}


@pytest.mark.asyncio
async def test_music_describe_batch_validation_and_stop_mid_batch(home):
    calls = []
    stop_event = asyncio.Event()

    class _BatchSpyService:
        async def describe_music_track(self, track_id=None, refresh=False):
            calls.append(track_id)
            stop_event.set()
            return {
                "status": "ok",
                "track_id": track_id,
                "description": {
                    "cached": False, "model": "music-flamingo", "alias": "music_flamingo",
                    "whole": True, "windows": [], "answer": ANSWER, "caveat": mp_describe.CAVEAT,
                },
            }

        async def describe_music_take(self, take_id=None, refresh=False):
            calls.append(take_id)
            return {"status": "ok"}

    ctx = make_ctx(home, _BatchSpyService())
    ctx.turn_stop_event = stop_event
    reg = registry_for(ctx)

    for bad_args in (
        {"track_ids": []},
        {"track_ids": "trk_1"},
        {"track_ids": ["trk_1", ""]},
        {"track_id": "trk_1", "track_ids": ["trk_2"]},
        {"take_id": "take_1", "take_ids": ["take_2"]},
        {"track_ids": [f"trk_{i}" for i in range(music_tools._DESCRIBE_BATCH_MAX + 1)]},
    ):
        direct = music_tools.music_describe_track.__wrapped__(ctx, **bad_args)
        assert direct.startswith("⚠️ music_describe_track:"), (bad_args, direct)
    assert calls == []

    # Stop pressed during first item skips remaining items in the batch cleanly.
    out = await call(reg, ctx, "music_describe_track", track_ids=["trk_a", "trk_b", "trk_c"])
    assert calls == ["trk_a"]
    assert "Stopped by user — skipped remaining 2 item(s)." in out


@pytest.mark.asyncio
async def test_adr053_flags_and_cross_chat_isolation(tmp_path, monkeypatch):
    _user_home, dpc_home = await _seed_world(tmp_path, monkeypatch)
    monkeypatch.setattr(mp_describe, "ffmpeg_window_decoder", lambda *a, **k: _copy_decoder())
    describer = _FakeAudioCppEngine()

    async with Rig(dpc_home) as rig:
        person = Person(True)
        service = _MultiChatService(dpc_home, rig, person)
        service.llm_manager = SimpleNamespace(providers={})
        _install_audiocpp_engine(service, describer)
        data = await _populate_world(rig, dpc_home, service)
        take_dm, trk_dm = data["take_dm"], data["trk_dm"]
        trk_folder = data["trk_folder"]
        take_group, trk_group = data["take_group"], data["trk_group"]

        # ADR-053 registration flags
        ctx_owner_dm = _multi_ctx(dpc_home, service, ONE_TO_ONE, asker=OWNER_ASKER, turn_class=OWNER_TURN)
        reg_owner = registry_for(ctx_owner_dm)
        entry = reg_owner._entries["music_describe_track"]
        assert entry.default_enabled is False
        assert entry.owner_approval_for_others is True
        assert entry.owner_only is False
        assert entry.timeout_sec == 300

        # 1. Foreign turn in multi-node group:
        ctx_foreign = _multi_ctx(dpc_home, service, FRIENDS_GROUP, asker=FRIEND, turn_class=OTHER_NODE_TURN)
        reg_foreign = registry_for(ctx_foreign)

        # Approval check raises Ask with GPU_CARD_COST_LINE for in-chat track and take
        ask_trk = await asyncio.to_thread(
            music_tools._describe_approval, ctx_foreign, {"track_id": trk_group},
        )
        assert isinstance(ask_trk, Ask) and ask_trk.cost == GPU_CARD_COST_LINE
        assert FRIENDS_GROUP in ask_trk.details and trk_group in ask_trk.details

        ask_take = await asyncio.to_thread(
            music_tools._describe_approval, ctx_foreign, {"take_id": take_group["id"], "refresh": True},
        )
        assert isinstance(ask_take, Ask) and ask_take.cost == GPU_CARD_COST_LINE
        assert "[refresh]" in ask_take.details and take_group["id"] in ask_take.details

        # Out-of-chat and nonexistent track/take refuse neutrally BEFORE any card is raised
        refuse_dm_trk = await asyncio.to_thread(
            music_tools._describe_approval, ctx_foreign, {"track_id": trk_dm},
        )
        refuse_folder_trk = await asyncio.to_thread(
            music_tools._describe_approval, ctx_foreign, {"track_id": trk_folder},
        )
        refuse_missing_trk = await asyncio.to_thread(
            music_tools._describe_approval, ctx_foreign, {"track_id": "trk_0000000000000000"},
        )
        for r in (refuse_dm_trk, refuse_folder_trk, refuse_missing_trk):
            assert isinstance(r, Refuse) and "not_your_job" in r.text
        assert refuse_dm_trk.text.replace(trk_dm, "X") == refuse_missing_trk.text.replace(
            "trk_0000000000000000", "X",
        )

        refuse_dm_take = await asyncio.to_thread(
            music_tools._describe_approval, ctx_foreign, {"take_id": take_dm["id"]},
        )
        refuse_missing_take = await asyncio.to_thread(
            music_tools._describe_approval, ctx_foreign, {"take_id": "take_0000000000000000"},
        )
        assert isinstance(refuse_dm_take, Refuse) and "not_your_job" in refuse_dm_take.text
        assert isinstance(refuse_missing_take, Refuse) and "not_your_job" in refuse_missing_take.text
        assert refuse_dm_take.text.replace(take_dm["id"], "X") == refuse_missing_take.text.replace(
            "take_0000000000000000", "X",
        )

        # Through the full registry/dispatcher, out-of-chat probes raise zero cards
        for tool_args in (
            {"track_id": trk_dm},
            {"track_id": trk_folder},
            {"track_id": "trk_0000000000000000"},
            {"take_id": take_dm["id"]},
            {"take_id": "take_0000000000000000"},
        ):
            out = await _exec(reg_foreign, ctx_foreign, "music_describe_track", **tool_args)
            assert "not_your_job" in out and "not_found" not in out
        assert person.asked == []

        # Approved foreign call on the group's own take raises 1 card and succeeds
        out_group = await _exec(reg_foreign, ctx_foreign, "music_describe_track", take_id=take_group["id"])
        assert len(person.asked) == 1
        assert "vocals: female" in out_group

        # Batch ADR-053 isolation: mixing in-chat and out-of-chat track refuses neutrally with 0 cards
        person.asked.clear()
        mixed_refuse = await asyncio.to_thread(
            music_tools._describe_approval, ctx_foreign, {"track_ids": [trk_group, trk_dm]},
        )
        assert isinstance(mixed_refuse, Refuse) and "not_your_job" in mixed_refuse.text
        out_mixed = await _exec(reg_foreign, ctx_foreign, "music_describe_track",
                                track_ids=[trk_group, trk_dm])
        assert "not_your_job" in out_mixed and person.asked == []

        # Batch of multiple in-chat items raises 1 Ask card with GPU cost and runs all items
        batch_ask = await asyncio.to_thread(
            music_tools._describe_approval, ctx_foreign,
            {"track_ids": [trk_group], "take_ids": [take_group["id"]]},
        )
        assert isinstance(batch_ask, Ask) and batch_ask.cost == GPU_CARD_COST_LINE
        assert "2 music items" in batch_ask.details
        out_batch = await _exec(reg_foreign, ctx_foreign, "music_describe_track",
                                track_ids=[trk_group], take_ids=[take_group["id"]])
        assert len(person.asked) == 1
        assert f"track {trk_group}" in out_batch and f"take {take_group['id']}" in out_batch

        # 2. Multi-node group on OWNER turn: still refuses out-of-chat track & take neutrally
        person.asked.clear()
        ctx_owner_grp = _multi_ctx(
            dpc_home, service, FRIENDS_GROUP, asker=OWNER_ASKER, turn_class=OTHER_NODE_TURN,
        )
        reg_owner_grp = registry_for(ctx_owner_grp)
        for tool_args in ({"track_id": trk_dm}, {"track_id": trk_folder}, {"take_id": take_dm["id"]}):
            out = await _exec(reg_owner_grp, ctx_owner_grp, "music_describe_track", **tool_args)
            assert "not_your_job" in out, (tool_args, out)
        # In-chat track and take succeed without an approval card
        assert "vocals: female" in await _exec(reg_owner_grp, ctx_owner_grp, "music_describe_track",
                                               track_id=trk_group)
        assert "vocals: female" in await _exec(reg_owner_grp, ctx_owner_grp, "music_describe_track",
                                               take_id=take_group["id"])
        assert person.asked == []


def test_describe_music_take_is_agent_only_and_not_in_ui_allowlists():
    assert "describe_music_take" not in MUSIC_COMMANDS
    assert "describe_music_take" not in local_api.ALLOWED_COMMANDS
    assert "describe_music_track" in local_api.ALLOWED_COMMANDS
    assert "judge_music_take" not in music_tools.MUSIC_TOOL_NAMES
