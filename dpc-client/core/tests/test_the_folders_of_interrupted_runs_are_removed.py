"""A killed run leaves its folder with a lock, and pytest keeps such a folder for three days; the next run
removes it when the process is gone, and touches nothing else (Mike's call, team chat 353, 2026-12-28)."""

import os
import subprocess
import sys
import time

import pytest

from tests import _run_folders
from tests._run_folders import remove_abandoned_runs


@pytest.fixture
def gone():
    """The number of a process that has ended."""
    child = subprocess.Popen([sys.executable, "-c", ""])
    child.wait()
    return child.pid


@pytest.fixture
def root(tmp_path):
    folder = tmp_path / "pytest-of-someone"
    folder.mkdir()
    return folder


def run_folder(root, name, lock=None, age=0.0):
    folder = root / name
    (folder / "test_x0").mkdir(parents=True)
    (folder / "test_x0" / "model.gguf").write_bytes(b"x")
    if lock is not None:
        (folder / ".lock").write_text(lock, encoding="ascii")
        then = time.time() - age
        os.utime(folder / ".lock", (then, then))
    return folder


def test_a_folder_whose_process_is_gone_is_removed(root, gone):
    own = run_folder(root, "pytest-9", str(os.getpid()))
    dead = run_folder(root, "pytest-3", str(gone))
    assert remove_abandoned_runs(own) == ["pytest-3"]
    assert own.exists() and not dead.exists()


def test_a_folder_that_cannot_be_removed_fails_nothing_and_the_others_go(root, gone, monkeypatch):
    """Windows refuses while a file of the folder is open."""
    own = run_folder(root, "pytest-9", str(os.getpid()))
    held = run_folder(root, "pytest-3", str(gone))
    run_folder(root, "pytest-4", str(gone))
    rename = type(held).rename

    def refuse(self, target):
        if self == held:
            raise PermissionError(13, "in use", str(self))
        return rename(self, target)

    monkeypatch.setattr(type(held), "rename", refuse)
    assert remove_abandoned_runs(own) == ["pytest-4"]
    assert (held / "test_x0" / "model.gguf").exists()


def test_a_removal_that_stops_halfway_fails_nothing_and_leaves_pytest_a_folder_without_a_lock(root, gone, monkeypatch):
    own = run_folder(root, "pytest-9", str(os.getpid()))
    run_folder(root, "pytest-3", str(gone))

    def stop(path):
        raise PermissionError(13, "in use", str(path))

    monkeypatch.setattr(_run_folders, "rm_rf", stop)
    assert remove_abandoned_runs(own) == []
    [left] = root.glob("garbage-*")
    assert not (left / ".lock").exists()


@pytest.mark.parametrize("lock,goes", [("gone", True), ("alive", False), (None, False)])
def test_a_removal_that_stopped_before_the_lock_went_is_finished(root, gone, lock, goes):
    """pytest itself keeps a locked `garbage-` folder for three days, and sweeps one without a lock."""
    own = run_folder(root, "pytest-9", str(os.getpid()))
    text = {"alive": str(os.getpid()), "gone": str(gone)}.get(lock)
    left = run_folder(root, "garbage-1", text)
    assert remove_abandoned_runs(own) == (["garbage-1"] if goes else [])
    assert left.exists() is not goes


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows refuses to move a folder with an open file")
def test_an_open_file_keeps_its_folder_until_a_later_run(root, gone):
    own = run_folder(root, "pytest-9", str(os.getpid()))
    dead = run_folder(root, "pytest-3", str(gone))
    with open(dead / "test_x0" / "model.gguf", "rb"):
        assert remove_abandoned_runs(own) == [] and dead.exists()
    assert remove_abandoned_runs(own) == ["pytest-3"] and not list(root.glob("garbage-*"))


def test_a_number_another_process_has_now_does_not_keep_the_folder(root):
    own = run_folder(root, "pytest-9", str(os.getpid()))
    run_folder(root, "pytest-3", str(os.getpid()), age=30 * 86400)
    assert remove_abandoned_runs(own) == ["pytest-3"]


@pytest.mark.parametrize("name,lock", [
    ("pytest-10", "alive"),       # a run going on beside this one
    ("pytest-10", ""),            # a run that has made its lock and not written it yet
    ("pytest-10", None),          # a finished run: pytest's own retention decides
    ("notes-3", "gone"),          # not a run's folder
    ("pytest-3-copy", "gone"),
])
def test_every_other_folder_stays(root, gone, name, lock):
    own = run_folder(root, "pytest-9", str(os.getpid()))
    text = {"alive": str(os.getpid()), "gone": str(gone)}.get(lock, lock)
    other = run_folder(root, name, text)
    assert remove_abandoned_runs(own) == [] and other.exists()


@pytest.mark.parametrize("own", ["mine", "pytest-9"])
def test_beside_a_folder_named_by_hand_nothing_is_touched(tmp_path, gone, own):
    dead = run_folder(tmp_path, "pytest-3", str(gone))
    assert remove_abandoned_runs(run_folder(tmp_path, own)) == [] and dead.exists()


def test_this_run_did_it_at_its_start(request):
    assert "_no_folder_of_an_interrupted_run_is_kept" in request.fixturenames
