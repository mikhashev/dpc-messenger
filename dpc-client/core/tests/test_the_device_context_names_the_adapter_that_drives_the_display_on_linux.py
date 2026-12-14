"""`hardware.display` (Linux only): which DRM card has a connected connector,
its kernel driver and PCI ids, and nvidia-smi's `display_active` per GPU.

The desktop shell reads it before it creates the webview and renders on the
CPU when the screen is on an integrated Intel GPU beside an NVIDIA GPU
(DPC Project #406, #407). The trees here are fake `/sys/class/drm` trees;
the driver comes from `device/uevent`, because a `device/driver` link needs
symlink rights on Windows (one test covers the link where it can be made).
"""

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from dpc_client_core import device_context_collector as dcc
from dpc_client_core.device_context_collector import (
    DeviceContextCollector,
    parse_nvidia_display_active,
    read_drm_cards,
)


def _card(root: Path, name: str, *, vendor: str = None, device: str = None,
          driver: str = None, connectors: dict = None) -> None:
    """A fake `cardN` with its device files and `cardN-<connector>/status`."""
    dev = root / name / "device"
    dev.mkdir(parents=True)
    if vendor is not None:
        (dev / "vendor").write_text(vendor + "\n", encoding="ascii")
    if device is not None:
        (dev / "device").write_text(device + "\n", encoding="ascii")
    if driver is not None:
        (dev / "uevent").write_text(f"DRIVER={driver}\nPCI_CLASS=30000\n", encoding="ascii")
    for connector, status in (connectors or {}).items():
        conn = root / f"{name}-{connector}"
        conn.mkdir()
        (conn / "status").write_text(status + "\n", encoding="ascii")


def _mikes_tree(root: Path) -> None:
    """Intel HD 4000 drives the monitor; the NVIDIA card has no connected
    connector (nvidia-smi: Disp.A Off)."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "version").write_text("drm 1.1.0\n", encoding="ascii")
    (root / "renderD128").mkdir()
    _card(root, "card0", vendor="0x8086", device="0x0162", driver="i915",
          connectors={"HDMI-A-1": "connected", "VGA-1": "disconnected"})
    _card(root, "card1", vendor="0x10de", device="0x2504", driver="nvidia",
          connectors={"DP-1": "disconnected", "HDMI-A-2": "disconnected"})


@pytest.fixture
def linux_collector(tmp_path, monkeypatch):
    """A collector that believes it runs on Linux, reads a fake DRM tree and
    answers nvidia-smi's display_active with `Disabled`."""
    drm = tmp_path / "drm"
    monkeypatch.setattr(dcc, "_DRM_ROOT", drm)
    monkeypatch.setattr(dcc.platform, "system", lambda: "Linux")
    collector = DeviceContextCollector(settings=None)
    collector.device_file = tmp_path / "device_context.json"
    calls = []

    def fake_probe(cmd, **kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout="Disabled\n", stderr="")

    collector._probe = fake_probe
    collector.probe_calls = calls
    monkeypatch.setattr(dcc.shutil, "which", lambda name: "/usr/bin/nvidia-smi" if name == "nvidia-smi" else None)
    return collector, drm


def test_mikes_machine_records_the_intel_card_on_the_screen_and_the_nvidia_card_beside_it(linux_collector):
    collector, drm = linux_collector
    _mikes_tree(drm)

    display = collector._collect_display_info()

    assert display == {
        "cards": [
            {"card": "card0", "driver": "i915", "vendor": "intel",
             "pci_vendor_id": "0x8086", "pci_device_id": "0x0162", "drives_display": True},
            {"card": "card1", "driver": "nvidia", "vendor": "nvidia",
             "pci_vendor_id": "0x10de", "pci_device_id": "0x2504", "drives_display": False},
        ],
        "nvidia_display_active": [False],
    }
    assert collector.probe_calls == [
        ["nvidia-smi", "--query-gpu=display_active", "--format=csv,noheader"]
    ]


def test_the_field_lands_in_hardware_beside_gpu(linux_collector, monkeypatch):
    collector, drm = linux_collector
    _mikes_tree(drm)
    for name in ("_collect_cpu_info", "_collect_memory_info", "_collect_gpu_info", "_collect_storage_info"):
        monkeypatch.setattr(collector, name, lambda: None)

    hardware = collector._collect_hardware()

    assert list(hardware) == ["display"]
    assert hardware["display"]["cards"][0]["drives_display"] is True


def test_nvidia_on_the_screen_is_recorded_as_the_card_that_drives_it(linux_collector):
    collector, drm = linux_collector
    drm.mkdir()
    _card(drm, "card0", vendor="0x10DE", device="0x2504", driver="nvidia",
          connectors={"DP-1": "connected"})

    display = collector._collect_display_info()

    assert display["cards"] == [
        {"card": "card0", "driver": "nvidia", "vendor": "nvidia",
         "pci_vendor_id": "0x10de", "pci_device_id": "0x2504", "drives_display": True},
    ]


def test_amd_only_is_recorded_without_nvidia_smi(linux_collector, monkeypatch):
    collector, drm = linux_collector
    monkeypatch.setattr(dcc.shutil, "which", lambda name: None)
    drm.mkdir()
    _card(drm, "card0", vendor="0x1002", device="0x73bf", driver="amdgpu",
          connectors={"DP-1": "connected", "DP-2": "connected"})

    display = collector._collect_display_info()

    assert display == {"cards": [
        {"card": "card0", "driver": "amdgpu", "vendor": "amd",
         "pci_vendor_id": "0x1002", "pci_device_id": "0x73bf", "drives_display": True},
    ]}
    assert collector.probe_calls == []


@pytest.mark.parametrize("status", ["disconnected", "unknown", ""])
def test_nothing_connected_leaves_the_field_absent(linux_collector, status):
    collector, drm = linux_collector
    drm.mkdir()
    _card(drm, "card0", vendor="0x8086", device="0x0162", driver="i915",
          connectors={"HDMI-A-1": status})

    assert collector._collect_display_info() is None
    assert collector.probe_calls == []


def test_no_drm_tree_leaves_the_field_absent(linux_collector):
    collector, drm = linux_collector
    assert not drm.exists()

    assert collector._collect_display_info() is None
    assert read_drm_cards(drm) == []


def test_a_card_whose_files_are_missing_is_kept_without_those_keys(tmp_path):
    drm = tmp_path / "drm"
    drm.mkdir()
    _card(drm, "card0", connectors={"Virtual-1": "connected"})  # simpledrm-like

    assert read_drm_cards(drm) == [{"card": "card0", "drives_display": True}]


def test_cards_come_in_number_order_and_card1_does_not_take_card10s_connectors(tmp_path):
    drm = tmp_path / "drm"
    drm.mkdir()
    _card(drm, "card10", vendor="0x8086", connectors={"HDMI-A-1": "connected"})
    _card(drm, "card1", vendor="0x10de", connectors={"DP-1": "disconnected"})
    _card(drm, "card2", vendor="0x1002")

    cards = read_drm_cards(drm)

    assert [c["card"] for c in cards] == ["card1", "card2", "card10"]
    assert [c["drives_display"] for c in cards] == [False, False, True]


def test_an_unknown_pci_vendor_is_other(tmp_path):
    drm = tmp_path / "drm"
    drm.mkdir()
    _card(drm, "card0", vendor="0x1a03", driver="ast", connectors={"VGA-1": "connected"})

    assert read_drm_cards(drm)[0]["vendor"] == "other"


def test_the_driver_link_is_read_where_a_symlink_can_be_made(tmp_path):
    drm = tmp_path / "drm"
    drm.mkdir()
    _card(drm, "card0", vendor="0x8086", driver="from-uevent", connectors={"eDP-1": "connected"})
    target = tmp_path / "bus" / "pci" / "drivers" / "xe"
    target.mkdir(parents=True)
    try:
        os.symlink(target, drm / "card0" / "device" / "driver", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("this machine cannot make a symlink without extra rights")

    assert read_drm_cards(drm)[0]["driver"] == "xe"


@pytest.mark.parametrize("platform_name", ["Windows", "Darwin"])
def test_windows_and_macos_collect_nothing_new(tmp_path, monkeypatch, platform_name):
    drm = tmp_path / "drm"
    _mikes_tree(drm)
    monkeypatch.setattr(dcc, "_DRM_ROOT", drm)
    monkeypatch.setattr(dcc.platform, "system", lambda: platform_name)
    monkeypatch.setattr(dcc, "read_drm_cards", lambda *a, **k: pytest.fail("read on " + platform_name))
    collector = DeviceContextCollector(settings=None)
    collector.device_file = tmp_path / "device_context.json"
    collector._probe = lambda *a, **k: pytest.fail("probed on " + platform_name)
    for name in ("_collect_cpu_info", "_collect_memory_info", "_collect_gpu_info", "_collect_storage_info"):
        monkeypatch.setattr(collector, name, lambda: None)

    assert collector._collect_display_info() is None
    assert "display" not in collector._collect_hardware()


def test_a_failing_nvidia_smi_leaves_only_the_cards(linux_collector):
    collector, drm = linux_collector
    _mikes_tree(drm)

    def broken(cmd, **kwargs):
        raise OSError("nvidia-smi went away")

    collector._probe = broken

    display = collector._collect_display_info()

    assert "nvidia_display_active" not in display
    assert display["cards"][0]["drives_display"] is True


def test_nvidia_smi_exiting_non_zero_leaves_only_the_cards(linux_collector):
    collector, drm = linux_collector
    _mikes_tree(drm)
    collector._probe = lambda cmd, **kw: SimpleNamespace(returncode=9, stdout="Enabled\n", stderr="")

    assert "nvidia_display_active" not in collector._collect_display_info()


@pytest.mark.parametrize("stdout, expected", [
    ("Disabled\n", [False]),
    ("Enabled\n", [True]),
    ("Enabled\r\nDisabled\r\n", [True, False]),
    ("  disabled  \n\n[N/A]\n", [False, None]),
    ("", []),
])
def test_display_active_is_read_per_gpu_line(stdout, expected):
    assert parse_nvidia_display_active(stdout) == expected
