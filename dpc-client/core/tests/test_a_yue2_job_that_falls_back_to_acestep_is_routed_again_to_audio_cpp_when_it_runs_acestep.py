"""Anti's review (team chat 1031), P1: `runs_on_by_job` says where a job's ACE-Step runs, and a YuE2 job that falls
back to ACE-Step (the instrumental adapter did not load) is decided again for the engine it now names. Before, the
runner's loop went on to `engines.find("acestep")`: without acestep.cpp the job failed `not_installed`, with both
installed it ran on acestep.cpp against the capability report."""


import pytest

from tests._yue2_helpers import DualRig, yue2_env
from tests.test_an_instrumental_yue2_job_runs_with_the_instrumental_adapter_or_falls_back_to_acestep import (
    install_both, install_instrumental, instrumental,
)


@pytest.mark.asyncio
async def test_a_job_fallen_back_to_acestep_runs_on_audio_cpp(tmp_path, monkeypatch):
    yue2_env(monkeypatch)
    monkeypatch.setenv("FAKE_AUDIOCPP_BAD_LORA", "yue2.ar_lora")
    home = tmp_path / "dpc"
    install_both(home)
    install_instrumental(home)
    async with DualRig(home, start_runner=False) as rig:
        routed = []

        async def audiocpp_run(job, *, ace_step=False, started=False):
            routed.append((job["params"]["engine"], ace_step, started, job["state"]))
            await rig.runner._fail(job["id"], "audio.cpp ran it")

        monkeypatch.setattr(rig.runner, "_run_ace_music", audiocpp_run)
        job = rig.propose(instrumental())
        rig.runner.start()
        assert job["params"]["engine"] == "yue2"
        job = await rig.wait_for(job["id"], ("review", "failed"))
        assert job["engine_choice"]["fell_back"]["from"] == "yue2" and job["params"]["engine"] == "acestep"
        # Routed to audio.cpp's runner with the job already running.
        assert routed == [("acestep", True, True, "running")]
        assert job["state"] == "failed" and job["state_reason"] == "audio.cpp ran it"
        assert rig.store.list_takes(job["id"]) == []


@pytest.mark.asyncio
async def test_a_fallen_back_job_is_failed_not_refused_when_audio_cpp_is_not_set_up(tmp_path, monkeypatch):
    """The real `_run_ace_music(started=True)`: a running job cannot be refused, so it ends `failed` with the reason,
    and `start_job` is not called a second time."""
    yue2_env(monkeypatch)
    monkeypatch.setenv("FAKE_AUDIOCPP_BAD_LORA", "yue2.ar_lora")
    home = tmp_path / "dpc"
    install_both(home)
    install_instrumental(home)
    async with DualRig(home, start_runner=False) as rig:
        starts = []
        real_start = rig.store.start_job
        real_find = rig.runner.engines.find
        job = rig.propose(instrumental())

        def find_without_audiocpp_after_fallback(key):
            current = rig.store.get_job(job["id"])
            if key == "audiocpp" and current and current["params"]["engine"] == "acestep":
                return None
            return real_find(key)

        monkeypatch.setattr(rig.runner.engines, "find", find_without_audiocpp_after_fallback)
        monkeypatch.setattr(rig.store, "start_job", lambda job_id: (starts.append(job_id), real_start(job_id))[1])
        rig.runner.start()
        job = await rig.wait_for(job["id"], ("review", "failed"))
        assert job["state"] == "failed", job["state_reason"]
        assert "audio.cpp is not set up" in job["state_reason"]
        assert starts == [job["id"]]
        assert job["engine_choice"]["fell_back"]["from"] == "yue2"
