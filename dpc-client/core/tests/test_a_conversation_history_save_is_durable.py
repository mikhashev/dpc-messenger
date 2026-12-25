"""A replaced history needs both its contents and its name on disk."""

import os
import stat

import pytest

from dpc_client_core import conversation_monitor


@pytest.mark.parametrize("target_exists", [False, True])
def test_a_text_file_is_synced_before_replace_and_its_directory_after(
    tmp_path, monkeypatch, target_exists
):
    target = tmp_path / "history.json"
    if target_exists:
        target.write_text("old", encoding="utf-8")

    events = []
    real_fsync = os.fsync
    real_replace = os.replace

    def fsync(fd):
        events.append(("fsync", stat.S_ISDIR(os.fstat(fd).st_mode)))
        real_fsync(fd)

    def replace(source, destination):
        events.append(("replace", None))
        real_replace(source, destination)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "replace", replace)

    conversation_monitor.atomic_write_text(target, "new")

    expected = [("fsync", False), ("replace", None)]
    if os.name == "posix":
        expected.append(("fsync", True))
    assert events == expected
    assert target.read_text(encoding="utf-8") == "new"
    assert not list(tmp_path.glob("*.tmp"))
