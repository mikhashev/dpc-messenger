"""ADR-052, Confirmation test 4: **the Done-when** of the Whisper card ("a transcription during a
running YuE2 job waits and names the holder"), slices S1 + S3 + S4 together (section 3.3).

A YuE2 job runs on the real supervisor (`_fake_yue2_server.py`, its synth held until cancelled), so its
lease `music:yue2` is granted and busy. A dictation on the local Whisper provider, with the card's
reading faked to "does not fit" (L11), stands in the lease line before `_load_lock`: the log line and
`card_queue` name `yue2.cpp` busy with the music job, the door's `on_wait` is told, nothing loads. When
the job ends the engine is idle, the dictation asks it to let go (`stop("swap")`), is granted, loads and
transcribes. At its deadline the refusal names the engine and the job. With the reading faked to
"fits", L11's one shared cell is live: the dictation is granted beside the busy job at once.

The reverse: a music job asks an idle warm Whisper to let go and runs; it waits for a busy one, queued,
its `card_wait` naming `whisper:turbo` ("waiting for the card: whisper:turbo:audio.cpp holds it").
"""

import asyncio
import logging

import pytest

from dpc_client_core.managers import card_lease
from dpc_client_core.managers import llama_server_supervisor as base_mod
from dpc_client_core.managers.card_lease import LeaseWaitedTooLong

from dpc_client_core.music import audiocpp as ac
from dpc_client_core.music import job_schemas as js

from tests._acestep_helpers import wait_until
from tests._card_lease_helpers import BOUND, fast, holding, until, waiting  # noqa: F401
from tests._whisper_lease_helpers import gpu_whisper, lease_of
from tests._yue2_helpers import DualRig, install_both, yue2_env, yue2_params

pytestmark = pytest.mark.usefixtures("fast")

DONE = ("review", "failed", "cancelled")
WHISPER = "audio.cpp Whisper (turbo)"
YUE2_PEAK = ac.YUE2_PRECISIONS[js.YUE2_STOCK][ac.YUE2_DEFAULT_PRECISION].vram_mib


def reading(monkeypatch, free, total=32623):
    monkeypatch.setattr(card_lease, "_READ_THE_CARD", lambda: (free, total))


@pytest.fixture
def home(tmp_path):
    h = tmp_path / "dpc"
    install_both(h)
    return h


async def a_running_job(rig):
    job = rig.propose(yue2_params(variants=1))
    await wait_until(lambda: rig.store.get_job(job["id"])["state"] == "running" and rig.yue2.state == "running"
                     and rig.yue2.busy, timeout=30)
    assert holding() == ["music:audiocpp"] and rig.yue2.card_lease.who_uses() == f"music job {job['id']}"
    return job["id"]


def messages(caplog):
    return [r.getMessage() for r in caplog.records]


@pytest.mark.asyncio
async def test_a_dictation_waits_behind_the_running_job_names_it_and_goes_when_it_ends(home, monkeypatch, caplog):
    yue2_env(monkeypatch, "slow_synth")
    reading(monkeypatch, free=1000)
    p = gpu_whisper(monkeypatch)
    told = []
    async with DualRig(home) as rig:
        job_id = await a_running_job(rig)
        with caplog.at_level(logging.INFO):
            call = asyncio.create_task(p.transcribe("long", purpose="dictation", wait_s=20, on_wait=told.append))
            await until(lambda: waiting() == ["whisper:turbo:audio.cpp"])
            await asyncio.sleep(0.1)
            assert p.loads == 0 and holding() == ["music:audiocpp"]
            said = messages(caplog)
            assert any(m.startswith(f"card: L11 says does_not_fit for {WHISPER} beside audio.cpp") for m in said)
            assert any(m.startswith(f"card: {WHISPER} waits for audio.cpp (busy: music job {job_id}); wait unknown")
                       for m in said)
            row = next(r for r in base_mod.card_queue() if r.get("alias") == "whisper:turbo:audio.cpp")
            assert row["wait"]["behind"] == [f"audio.cpp (music job {job_id})"] and row["wait"]["wait_s"] is None
            assert told and told[-1]["behind"] == [f"audio.cpp (music job {job_id})"]

            rig.store.cancel_job(job_id)
            rig.runner.wake()
            assert (await asyncio.wait_for(call, 25))["text"] == "long"
        assert p.loads == 1
        assert not rig.yue2.alive() and rig.yue2._last_exit["why"] in ("cancelled", "swap")
        assert holding() == ["whisper:turbo:audio.cpp"]


@pytest.mark.asyncio
async def test_at_its_deadline_the_refusal_names_the_engine_and_the_job(home, monkeypatch):
    yue2_env(monkeypatch, "slow_synth")
    reading(monkeypatch, free=1000)
    p = gpu_whisper(monkeypatch)
    async with DualRig(home) as rig:
        job_id = await a_running_job(rig)
        with pytest.raises(LeaseWaitedTooLong) as err:
            await asyncio.wait_for(p.transcribe("x", purpose="dictation", wait_s=0.3), BOUND)
        assert "audio.cpp" in str(err.value) and f"busy: music job {job_id}" in str(err.value)
        assert err.value.holder_alias == "music:audiocpp"
        assert p.loads == 0 and waiting() == []
        rig.store.cancel_job(job_id)
        rig.runner.wake()


@pytest.mark.asyncio
async def test_when_it_fits_the_dictation_is_granted_beside_the_busy_job(home, monkeypatch, caplog):
    yue2_env(monkeypatch, "slow_synth")
    reading(monkeypatch, free=30000)
    p = gpu_whisper(monkeypatch)
    async with DualRig(home) as rig:
        job_id = await a_running_job(rig)
        with caplog.at_level(logging.INFO):
            assert (await asyncio.wait_for(p.transcribe("d", purpose="dictation", wait_s=20), BOUND))["text"] == "d"
        rows = {r["alias"]: r for r in base_mod.card_holders()}
        assert set(rows) == {"music:audiocpp", "whisper:turbo:audio.cpp"}
        assert rows["whisper:turbo:audio.cpp"]["beside"] == "music:audiocpp" and rows["music:audiocpp"]["busy"] is True
        assert rows["music:audiocpp"]["vram_mib"] == YUE2_PEAK and rows["music:audiocpp"]["eta_s"] is None
        need = 1400 + YUE2_PEAK + 2048
        assert any(m.startswith(f"card: {WHISPER} loaded beside audio.cpp (fits: {need} of 32623 MiB declared, "
                                "30000 MiB free") for m in messages(caplog))
        assert rig.yue2.alive() and rig.store.get_job(job_id)["state"] == "running", "the job is untouched"
        rig.store.cancel_job(job_id)
        rig.runner.wake()


@pytest.mark.asyncio
async def test_a_music_job_asks_an_idle_warm_whisper_to_let_go_and_runs(home, monkeypatch):
    yue2_env(monkeypatch)
    p = gpu_whisper(monkeypatch)
    await asyncio.wait_for(p.transcribe("warm"), BOUND)
    assert holding() == ["whisper:turbo:audio.cpp"]
    async with DualRig(home) as rig:
        job = rig.propose(yue2_params(variants=1))
        done = await rig.wait_for(job["id"], DONE)
        assert done["state"] == "review", done["state_reason"]
        assert p.unloads == 1 and not p.is_model_loaded() and not lease_of(p).granted
        assert holding() == ["music:audiocpp"]


@pytest.mark.asyncio
async def test_a_music_job_waits_queued_for_a_busy_whisper_and_names_it(home, monkeypatch):
    yue2_env(monkeypatch)
    gate = asyncio.Event()
    p = gpu_whisper(monkeypatch, gate=gate)
    call = asyncio.create_task(p.transcribe("x", purpose="dictation"))
    await until(lambda: p.ran == ["x"])
    async with DualRig(home) as rig:
        job = rig.propose(yue2_params(variants=1))
        await wait_until(lambda: rig.store.get_job(job["id"]).get("card_wait") is not None)
        waiting_job = rig.store.get_job(job["id"])
        assert waiting_job["state"] == "queued"
        assert waiting_job["card_wait"]["holders"] == [{"alias": "whisper:turbo:audio.cpp", "engine": "audio.cpp"}]
        assert waiting_job["state_reason"] == "waiting for the card: whisper:turbo:audio.cpp holds it"
        assert not rig.yue2.alive() and p.unloads == 0

        gate.set()
        await asyncio.wait_for(call, BOUND)
        done = await rig.wait_for(job["id"], DONE)
        assert done["state"] == "review", done["state_reason"]
        assert done["card_wait"] is None and p.unloads == 1
