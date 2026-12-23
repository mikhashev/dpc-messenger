"""Auto-align of a generated vocal take runs while the card is still the job's: after `review`, with the
music engine stopped under the job's grant and Whisper granted beside it (`card_lease.ask_beside`), before
whoever waits for the card gets it. Fake engines, a fake llama-server child and a fake GPU Whisper.
"""

from __future__ import annotations

import asyncio
import contextvars
from types import SimpleNamespace

import pytest

from dpc_client_core.managers import card_lease
from dpc_client_core.managers import llama_server_supervisor as base_mod
from dpc_client_core.music.commands import MusicCommandsMixin
from dpc_client_core.settings import Settings

from tests._acestep_helpers import Rig, fake_flac, free_env, install_fake_engine, wait_until
from tests._card_lease_helpers import (  # noqa: F401
    BOUND, fast, hold_open, holding, music, nothing_left, until, waiting, whisper,
)
from tests._yue2_helpers import DualRig, install_both, yue2_env
from tests.test_a_flac_or_wav_gets_its_provenance_once_and_its_audio_is_unchanged import make_wav
from tests.test_music_lyrics_alignment_and_auto_align import _make_fake_gpu_whisper, _make_realistic_fake_flac
from tests.test_one_local_engine_holds_the_card import _llama, card  # noqa: F401

pytestmark = pytest.mark.usefixtures("fast")

LYRICS = "[verse]\nHello brave morning\nSing across the night\n"


class _Setup:
    """A rig with the real auto-align of the commands mixin over a fake GPU Whisper."""

    def __init__(self, tmp_path, monkeypatch, engine_name: str = "acestep"):
        self.name = engine_name
        home = tmp_path / f"dpc_{engine_name}"
        if engine_name == "acestep":
            free_env(monkeypatch)
            install_fake_engine(home)
            self.rig = Rig(home, converter=_make_realistic_fake_flac(20.0))
        else:
            yue2_env(monkeypatch)
            install_both(home)
            self.rig = DualRig(home)
        Settings(home)
        self.whisper = _make_fake_gpu_whisper(monkeypatch)
        setup = self

        class _Svc(MusicCommandsMixin):
            def __init__(self):
                self.settings = Settings(home)
                self.llm_manager = SimpleNamespace(providers={"wg": setup.whisper}, voice_provider="wg")

            async def _music(self):
                return setup.rig.library

        self.svc = _Svc()
        self.monkeypatch = monkeypatch

    async def __aenter__(self):
        await self.rig.__aenter__()
        if self.name == "yue2":
            self.rig.runner._convert = _make_realistic_fake_flac(20.0)
        self.engine = self.rig.engine if self.name == "acestep" else self.rig.yue2
        self.svc._music_runner_instance = self.rig.runner
        self.rig.runner._auto_align = self.svc._music_auto_align_take
        return self

    async def __aexit__(self, *exc):
        await self.rig.__aexit__(*exc)

    def job(self, *, seed: int = 42, lyrics=LYRICS, variants: int = 1) -> str:
        job = self.rig.store.create_job("generate_from_text", {
            "style": "indie rock", "lyrics": lyrics, "variants": variants, "seed": seed, "engine": self.name,
            "duration_s": 30 if self.name == "yue2" else 20,
        })
        self.rig.runner.wake()
        return job["id"]

    def hold_before_review(self) -> asyncio.Event:
        """Each job waits, its takes stored and the card its own, until the returned event is set."""
        gate = asyncio.Event()
        original = self.rig.runner._complete_generation

        async def gated(job_id):
            await gate.wait()
            await original(job_id)

        self.monkeypatch.setattr(self.rig.runner, "_complete_generation", gated)
        return gate

    def gate_whisper(self):
        """(entered, release): the fake transcription stops in the middle until released."""
        entered, release = asyncio.Event(), asyncio.Event()
        run = self.whisper._transcribe_loaded

        async def gated(path, **kw):
            entered.set()
            await release.wait()
            return await run(path, **kw)

        self.monkeypatch.setattr(self.whisper, "_transcribe_loaded", gated)
        return entered, release

    async def an_llm_queues_during(self, job_id: str, gate: asyncio.Event):
        """A llama-server start asked while the job holds the card; returns its task."""
        expected_engine = "audiocpp" if self.name == "acestep" else self.name
        await wait_until(
            lambda: (self.rig.runner.current_job_id == job_id
                     and self.rig.runner.current_engine == expected_engine
                     and self.engine.alive())
        )
        llm = _llama()
        start = asyncio.create_task(llm.ensure_running())
        await wait_until(lambda: any(row["alias"] == "qwen27" for row in base_mod.card_queue()))
        gate.set()
        return start

    def aligned(self, job_id: str) -> list:
        takes = self.rig.store.list_takes(job_id)
        return [self.rig.library.get_track_path(t["library_track_id"]).with_suffix(".lrc").is_file() for t in takes]


@pytest.mark.asyncio
@pytest.mark.parametrize("engine_name", ["acestep", "yue2"])
async def test_a_client_queued_for_the_card_gets_it_only_after_every_take_is_aligned(
    tmp_path, monkeypatch, engine_name,
):
    async with _Setup(tmp_path, monkeypatch, engine_name) as s:
        gate = s.hold_before_review()
        entered, release = s.gate_whisper()
        job_id = s.job(variants=2)
        llm_start = await s.an_llm_queues_during(job_id, gate)

        await asyncio.wait_for(entered.wait(), 30)
        assert s.rig.store.get_job(job_id)["state"] == "review", "listenable before the align ends"
        assert not s.engine.alive() and s.engine.card_lease.granted, "its memory is off the card, its grant kept"
        assert holding() == [s.engine.card_lease.alias, "whisper:wg"]
        assert base_mod.card_holders()[-1]["beside"] == s.engine.card_lease.alias
        assert not llm_start.done() and s.rig.runner.aligning_engine == s.engine.KEY

        release.set()
        await asyncio.wait_for(llm_start, 30)
        assert len(s.whisper.ran) == 2, "both takes before the card went on"
        assert s.aligned(job_id) == [True, True]
        assert holding() == ["qwen27"] and s.rig.runner.aligning_engine is None


@pytest.mark.asyncio
async def test_with_nobody_waiting_the_take_is_aligned_at_once_and_the_card_ends_free(tmp_path, monkeypatch):
    async with _Setup(tmp_path, monkeypatch) as s:
        job_id = s.job()
        await s.rig.wait_for(job_id, ("review",))
        await s.rig.runner.wait_auto_align()
        await wait_until(lambda: card_lease.queue_snapshot()["free"])
        assert s.aligned(job_id) == [True]
        assert (s.engine._last_exit or {}).get("why") == "swap"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["setting_off", "instrumental", "no_text_to_align", "no_whisper", "not_downloaded"])
async def test_where_whisper_will_not_run_the_engine_is_not_stopped(tmp_path, monkeypatch, case):
    from dpc_client_core.providers import model_sizes

    async with _Setup(tmp_path, monkeypatch) as s:
        lyrics = LYRICS
        if case == "setting_off":
            s.svc.settings._config.set("music", "auto_align_lyrics", "false")
        elif case == "instrumental":
            lyrics = None
        elif case == "no_text_to_align":
            lyrics = "[verse]\n[chorus]\n"
        elif case == "no_whisper":
            s.svc.llm_manager.providers = {}
        else:
            monkeypatch.setattr(model_sizes, "is_model_cached", lambda _model: False)
        job_id = s.job(lyrics=lyrics)
        await s.rig.wait_for(job_id, ("review",))
        await s.rig.runner.wait_auto_align()
        await wait_until(lambda: s.rig.runner.current_job_id is None)

        assert s.whisper.ran == [] and s.whisper.loads == 0
        assert s.engine.alive(), "the warm engine is left as it was"
        # The job's use is closed, so the idle engine yields to the next client at once.
        llm_start = asyncio.create_task(_llama().ensure_running())
        await asyncio.wait_for(llm_start, 30)
        assert holding() == ["qwen27"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["transcription", "aligner"])
async def test_a_failed_align_lets_the_card_go_and_keeps_the_job_in_review(tmp_path, monkeypatch, failure):
    async with _Setup(tmp_path, monkeypatch) as s:
        asked = []

        async def boom(*_a, **_kw):
            asked.append(True)
            raise RuntimeError("boom")

        if failure == "transcription":
            monkeypatch.setattr(s.whisper, "_transcribe_loaded", boom)
        else:
            s.rig.runner._auto_align = boom
            s.rig.runner._auto_align_needs_card = lambda: True
        gate = s.hold_before_review()
        job_id = s.job()
        llm_start = await s.an_llm_queues_during(job_id, gate)

        await asyncio.wait_for(llm_start, 30)
        assert asked and s.aligned(job_id) == [False]
        assert s.rig.store.get_job(job_id)["state"] == "review"
        assert holding() == ["qwen27"] and s.rig.runner.aligning_engine is None


@pytest.mark.asyncio
async def test_a_refused_card_ask_leaves_the_take_to_be_aligned_once_the_card_is_free(tmp_path, monkeypatch):
    async with _Setup(tmp_path, monkeypatch) as s:
        calls = []

        async def refused_once(**kw):
            calls.append(card_lease.asked_beside() is not None)
            return False if len(calls) == 1 else None

        s.rig.runner._auto_align = refused_once
        s.rig.runner._auto_align_needs_card = lambda: True
        job_id = s.job()
        await s.rig.wait_for(job_id, ("review",))
        await wait_until(lambda: len(calls) == 2)
        assert calls == [True, False], "first in the job's use, then from the parked takes"


@pytest.mark.asyncio
async def test_another_holder_beside_the_job_refuses_the_real_ask_and_the_take_waits_for_the_card(
    tmp_path, monkeypatch,
):
    async with _Setup(tmp_path, monkeypatch) as s:
        gate = s.hold_before_review()
        other = whisper("large")
        job_id = s.job()
        await wait_until(lambda: s.engine.alive())
        card_lease._proceed(card_lease._LeaseWaiter(other.lease, "dictation", 0, False, None))
        gate.set()
        await s.rig.wait_for(job_id, ("review",))
        await wait_until(lambda: s.rig.runner.current_job_id is None)
        assert s.whisper.ran == [] and s.rig.runner._idle_align, "refused, so parked"

        other.lease.release("done")
        await s.rig.runner.wait_auto_align()
        assert s.aligned(job_id) == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["runner_stop", "job_task_cancelled"])
async def test_a_stop_during_the_align_returns_and_lets_the_card_go(tmp_path, monkeypatch, how):
    async with _Setup(tmp_path, monkeypatch) as s:
        entered, _release = s.gate_whisper()
        if how == "runner_stop":
            job_id = s.job()
        else:
            await s.rig.runner.stop()
            s.rig.runner._stopping = False  # the job is run by hand below, not by the worker
            job_id = s.rig.store.create_job("generate_from_text", {
                "style": "indie rock", "lyrics": LYRICS, "variants": 1, "duration_s": 20, "seed": 42,
                "engine": "acestep"})["id"]
            running = asyncio.create_task(s.rig.runner.run_job(job_id))
        await asyncio.wait_for(entered.wait(), 30)

        if how == "runner_stop":
            await asyncio.wait_for(s.rig.runner.stop(), 10)
        else:
            running.cancel()
            await asyncio.wait_for(asyncio.gather(running, return_exceptions=True), 10)

        await wait_until(lambda: card_lease.queue_snapshot()["free"], timeout=10)
        assert s.rig.runner.aligning_engine is None
        assert s.rig.store.get_job(job_id)["state"] == "review"
        assert s.aligned(job_id) == [False]


@pytest.mark.asyncio
async def test_a_queued_job_with_nobody_else_waiting_takes_the_takes_along(tmp_path, monkeypatch):
    async with _Setup(tmp_path, monkeypatch) as s:
        gate = s.hold_before_review()
        first = s.job(seed=1)
        await wait_until(lambda: s.rig.runner.current_job_id == first and s.engine.alive())
        pid = s.engine._proc.pid
        pids_at_review = []
        second = s.job(seed=2)
        original = s.rig.runner._complete_generation

        async def noting(job_id):
            await original(job_id)
            pids_at_review.append(s.engine._proc.pid)

        monkeypatch.setattr(s.rig.runner, "_complete_generation", noting)
        gate.set()
        await s.rig.wait_for(second, ("review",))
        await s.rig.runner.wait_auto_align()

        assert pids_at_review == [pid, pid], "the engine was not stopped between the two jobs"
        assert s.aligned(first) == [True] and s.aligned(second) == [True]
        assert len(s.whisper.ran) == 2


@pytest.mark.asyncio
async def test_a_queued_job_does_not_put_the_align_off_while_another_client_waits(tmp_path, monkeypatch):
    async with _Setup(tmp_path, monkeypatch) as s:
        gate = s.hold_before_review()
        entered, release = s.gate_whisper()
        first = s.job(seed=1)
        await wait_until(lambda: s.rig.runner.current_job_id == first and s.engine.alive())
        second = s.job(seed=2, lyrics=None)
        llm_start = await s.an_llm_queues_during(first, gate)

        await asyncio.wait_for(entered.wait(), 30)
        assert s.rig.store.get_job(second)["state"] == "queued" and not llm_start.done()
        release.set()
        await asyncio.wait_for(llm_start, 30)
        assert s.aligned(first) == [True]


@pytest.mark.asyncio
async def test_a_start_by_hand_is_refused_while_the_engines_card_is_whispers(tmp_path, monkeypatch):
    async with _Setup(tmp_path, monkeypatch) as s:
        s.svc._music_engine = lambda _key=None: s.engine
        entered, release = s.gate_whisper()
        job_id = s.job()
        await asyncio.wait_for(entered.wait(), 30)

        refused = await s.svc.start_music_engine(engine="acestep")
        assert refused["status"] == "error" and refused["code"] == "engine_busy", refused
        assert not s.engine.alive()
        release.set()
        await s.rig.runner.wait_auto_align()
        assert s.aligned(job_id) == [True]


@pytest.mark.asyncio
async def test_a_song_jobs_take_is_aligned_in_the_jobs_use_too(tmp_path, monkeypatch):
    async with _Setup(tmp_path, monkeypatch, "yue2") as s:
        entered, release = s.gate_whisper()
        folder = tmp_path / "src_lib"
        folder.mkdir()
        source = folder / "source.flac"
        fake_flac(make_wav(tmp_path / "source.wav", seconds=0.5), source, {})
        added = await s.rig.library.add_folder(str(folder), watch=False, scan=False)
        await s.rig.library.rescan_folder(added["id"])
        await s.rig.library.wait_hashed()
        [entry] = s.rig.library.list_entries()
        job_id = s.rig.store.create_job(
            "generate_from_lyrics",
            {"engine": "yue2", "caption": "indie rock", "lyrics_mode": "reuse", "lyrics": LYRICS.splitlines(),
             "keep": {"bpm": 120}, "reference": "description", "variants": 1, "duration_s": 30, "seed": 42,
             "backbone": "stock"},
            track_id=entry["id"], base_version_id="orig",
            source={"kind": "local", "content_hash": entry["content_hash"], "duration_s": 20.0, "title": "Source"},
        )["id"]
        s.rig.runner.wake()

        await asyncio.wait_for(entered.wait(), 30)
        assert s.rig.store.get_job(job_id)["state"] == "review"
        assert not s.engine.alive() and holding() == [s.engine.card_lease.alias, "whisper:wg"]
        release.set()
        await s.rig.runner.wait_auto_align()
        assert s.aligned(job_id) == [True]


# -- the lease's side: `ask_beside` -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_request_asked_beside_goes_ahead_of_what_came_after_the_holders_use():
    m, w = music(), whisper()
    done = asyncio.Event()
    job = asyncio.create_task(hold_open(m.lease, "music job J", done))
    await until(lambda: m.lease._uses)
    place = base_mod._CardPlace("flash")
    base_mod._CARD_QUEUE.append(place)
    try:
        with card_lease.ask_beside(m.lease):
            async with w.lease.use("align", wait_s=0):
                assert holding() == ["music:yue2", "whisper:turbo"]
                assert w.lease.beside == "music:yue2"
                assert w.lease._uses[0].arrival < place.arrival, "busy to that place too"
        w.lease.release("done")
        # Outside the block the same request stands behind the place and the holder.
        with pytest.raises(card_lease.LeaseWaitedTooLong):
            await w.lease.acquire("dictation", wait_s=0)
    finally:
        base_mod._CARD_QUEUE.remove(place)
        done.set()
        await asyncio.wait_for(job, BOUND)
    await nothing_left()


@pytest.mark.asyncio
@pytest.mark.parametrize("ahead", ["earlier_place", "another_holder", "holder_has_no_use"])
async def test_a_request_asked_beside_still_waits_for_everything_else(ahead):
    m, w, other = music(), whisper(), whisper("large")
    done = asyncio.Event()
    place = base_mod._CardPlace("flash")
    if ahead == "earlier_place":
        await m.lease.acquire("music job J", wait_s=0)
        base_mod._CARD_QUEUE.append(place)
        m.lease._open("music job J", next(base_mod._CARD_ARRIVAL), None)
    elif ahead == "another_holder":
        job = asyncio.create_task(hold_open(m.lease, "music job J", done))
        await until(lambda: m.lease._uses)
        card_lease._proceed(card_lease._LeaseWaiter(other.lease, "dictation", 0, False, None))
    else:
        await m.lease.acquire("music job J", wait_s=0)
    try:
        with card_lease.ask_beside(m.lease):
            with pytest.raises(card_lease.LeaseWaitedTooLong):
                await w.lease.acquire("align", wait_s=0)
        assert not w.lease.granted
    finally:
        if place in base_mod._CARD_QUEUE:
            base_mod._CARD_QUEUE.remove(place)
        done.set()
        if ahead == "another_holder":
            await asyncio.wait_for(job, BOUND)


@pytest.mark.asyncio
async def test_a_context_copied_inside_the_block_asks_beside_nobody_after_it():
    m = music()
    done = asyncio.Event()
    job = asyncio.create_task(hold_open(m.lease, "music job J", done))
    await until(lambda: m.lease._uses)
    with card_lease.ask_beside(m.lease):
        copied = contextvars.copy_context()
        assert card_lease.asked_beside() is m.lease
    assert copied.run(card_lease.asked_beside) is None
    done.set()
    await asyncio.wait_for(job, BOUND)
