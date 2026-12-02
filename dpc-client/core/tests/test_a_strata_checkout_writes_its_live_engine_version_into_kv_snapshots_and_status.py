"""A Strata checkout alias uses its live running `engine_version` for KV snapshot identity and status.

In checkout mode (`strata_install_dir` set), DPC does not know the checkout's engine version until
`/metrics` (or `/props`) answers at launch:
- Before launch, `_kv_expected_identity()` omits `"engine_version"` so cold start preserves valid
  snapshots for that checkout.
- Once `_check_version()` reads the live version, `_expected_engine_version()`,
  `_kv_expected_identity()`, `_kv_entry_identity()`, and `strata_status()["version_matches"]`
  all use it, and `_sweep_kv_for_live_version()` removes stale-version snapshots before the smoke.
- An in-process restart clears the previous launch's `engine_version` before `_prepare_kv_snapshots()`
  so a rebuilt checkout does not pre-sweep against the prior run's stale version.
- In pin mode (`strata_install_dir` unset), `_expected_engine_version()` still names the pin
  marker's version (else `STRATA_ENGINE_VERSION`) before and after launch.
"""

import json
import time

import pytest

from dpc_client_core.managers import kv_snapshots
from dpc_client_core.managers import local_engine_pin_fetcher as pin
from dpc_client_core.managers import strata_fetcher as sf
from dpc_client_core.providers.strata_provider import strata_status

from tests.test_a_strata_alias_without_an_install_dir_runs_dpcs_pinned_install import _World
from tests.test_an_unplugged_kv_snapshots_disk_starts_strata_with_saving_off import (  # noqa: F401
    ALIAS,
    card,
    kv_state,
    saving_strata,
)
from tests.test_strata_supervisor import _started_through_the_real_launch

BASE_NATIVE = "D:/models/flash-next-00001-of-00002.gguf"


def _seed_snapshot(folder, name: str, engine_version: str, model: str = BASE_NATIVE) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_bytes(b"\0" * 16)
    entry = kv_snapshots.new_entry(
        file=name,
        alias=ALIAS,
        engine="strata",
        identity={"engine_version": engine_version, "model": model},
        record={"agent_id": "a1", "conversation_id": name},
        n_saved=10,
        nbytes=16,
        save_ms=1,
        now=time.time(),
    )
    assert kv_snapshots.add_entry(folder, entry, cap_bytes=1 << 30)


def _set_checkout_metrics(sup, version: str) -> None:
    async def get(path):
        if path == "/metrics":
            return {"engine": {"version": version}, "live": {"state": "loaded"}}
        return {"total_slots": 1}

    sup._get = get


class TestCheckoutLiveEngineVersion:
    @pytest.mark.asyncio
    async def test_cold_start_preserves_live_version_snapshots_and_populates_identity_and_status(self, tmp_path):
        live_version = "0.1.70"
        assert live_version != sf.STRATA_ENGINE_VERSION
        folder = tmp_path / "kv"
        _seed_snapshot(folder, "dpc-kv-01.bin", live_version)

        sup = saving_strata(tmp_path, folder)
        _set_checkout_metrics(sup, live_version)

        assert sup._expected_engine_version() is None
        assert "engine_version" not in sup._kv_expected_identity()

        await sup.ensure_running()
        try:
            assert sup._expected_engine_version() == live_version
            assert sup._kv_expected_identity()["engine_version"] == live_version
            assert sup._kv_entry_identity()["engine_version"] == live_version
            status = await strata_status(sup)
            assert status["engine_version"] == live_version
            assert status["version_matches"] is True
            assert [e["file"] for e in kv_snapshots.read_index(folder)["entries"]] == ["dpc-kv-01.bin"]
            assert (folder / "dpc-kv-01.bin").exists()
        finally:
            await sup.stop()

    @pytest.mark.asyncio
    async def test_post_check_version_sweep_deletes_stale_and_keeps_live(self, tmp_path):
        live_version = "0.1.70"
        folder = tmp_path / "kv"
        _seed_snapshot(folder, "dpc-kv-01.bin", "0.1.66")
        _seed_snapshot(folder, "dpc-kv-02.bin", live_version)

        sup = saving_strata(tmp_path, folder)
        _set_checkout_metrics(sup, live_version)

        await sup.ensure_running()
        try:
            assert [e["file"] for e in kv_snapshots.read_index(folder)["entries"]] == ["dpc-kv-02.bin"]
            assert not (folder / "dpc-kv-01.bin").exists()
            assert (folder / "dpc-kv-02.bin").exists()
        finally:
            await sup.stop()

    @pytest.mark.asyncio
    async def test_in_process_rebuild_clears_stale_version_before_prepare_and_sweeps_after_live_check(
        self, tmp_path
    ):
        folder = tmp_path / "kv"
        sup = saving_strata(tmp_path, folder)
        _set_checkout_metrics(sup, "0.1.70")

        await sup.ensure_running()
        assert sup._expected_engine_version() == "0.1.70"
        await sup.stop()

        _seed_snapshot(folder, "dpc-kv-01.bin", "0.1.70")
        _seed_snapshot(folder, "dpc-kv-02.bin", "0.1.71")

        seen_before_prepare = []
        real_prepare = sup._prepare_kv_snapshots

        def spy_prepare():
            seen_before_prepare.append(sup._kv_expected_identity())
            real_prepare()

        sup._prepare_kv_snapshots = spy_prepare
        _set_checkout_metrics(sup, "0.1.71")

        await sup.ensure_running()
        try:
            assert seen_before_prepare == [{"model": BASE_NATIVE}]
            assert sup._expected_engine_version() == "0.1.71"
            assert sup._kv_expected_identity()["engine_version"] == "0.1.71"
            assert [e["file"] for e in kv_snapshots.read_index(folder)["entries"]] == ["dpc-kv-02.bin"]
            assert not (folder / "dpc-kv-01.bin").exists()
            assert (folder / "dpc-kv-02.bin").exists()
        finally:
            await sup.stop()


class TestPinModeEngineVersion:
    @pytest.mark.asyncio
    async def test_pin_alias_uses_marker_version_before_and_after_launch_and_checks_status(
        self, tmp_path, monkeypatch
    ):
        world = _World(tmp_path, monkeypatch)
        root = world.control()
        monkeypatch.setattr(sf, "resolve_install", lambda config: root)

        pin_version = "0.1.65"
        marker = json.loads(pin.marker_path(root).read_text(encoding="utf-8"))
        marker["engine"]["version"] = pin_version
        pin.marker_path(root).write_text(json.dumps(marker), encoding="utf-8")

        folder = tmp_path / "kv"
        sup = world.sup(slot_save_path=str(folder))
        assert sup.install_is_the_pin() is True
        assert sup._expected_engine_version() == sf.STRATA_ENGINE_VERSION
        assert sup._kv_expected_identity()["engine_version"] == sf.STRATA_ENGINE_VERSION

        _started_through_the_real_launch(sup, monkeypatch, metrics={"engine": {"version": pin_version}})
        await sup.ensure_running()
        try:
            assert sup._expected_engine_version() == pin_version
            assert sup._kv_expected_identity()["engine_version"] == pin_version

            status = await strata_status(sup)
            assert status["version_matches"] is True

            sup.engine_version = "0.1.70"
            mismatched = await strata_status(sup)
            assert mismatched["version_matches"] is False
        finally:
            await sup.stop()
