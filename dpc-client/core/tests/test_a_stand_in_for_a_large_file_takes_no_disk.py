"""A stand-in for a model file states the pinned size and takes no disk, and no test makes one without the
helper: on Windows a bare `truncate` writes the zeros out, and one full run took 81 GB (2026-12-28)."""

import re
from pathlib import Path

import pytest

from tests._stand_in_files import bytes_on_disk, put_stand_in

TESTS = Path(__file__).parent
MiB = 1024 * 1024


@pytest.mark.parametrize("size", [0, 1, 50 * MiB, 9312778080])  # the largest pinned package, and its neighbours
def test_the_size_is_stated_and_the_disk_is_not_taken(tmp_path, size):
    path = tmp_path / "model.gguf"
    put_stand_in(path, size)
    assert path.stat().st_size == size
    assert bytes_on_disk(path) <= MiB


def test_it_reads_as_zeros(tmp_path):
    path = tmp_path / "model.gguf"
    put_stand_in(path, 3 * MiB + 5)
    assert path.read_bytes() == bytes(3 * MiB + 5)


def test_a_second_size_over_the_first_takes_no_disk_either(tmp_path):
    path = tmp_path / "model.gguf"
    path.write_bytes(b"x" * 1000)
    for size in (4 * 1024 * MiB, 4 * 1024 * MiB - 1):
        put_stand_in(path, size)
        assert path.stat().st_size == size and bytes_on_disk(path) <= MiB


def test_no_test_extends_a_file_without_the_helper():
    bare = [f"{p.name}:{n}" for p in sorted(TESTS.rglob("*.py"))
            if p.name not in ("_stand_in_files.py", Path(__file__).name)
            for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1)
            if re.search(r"\.f?truncate\((?!\s*\))", line)]
    assert bare == [], "use put_stand_in from tests/_stand_in_files.py"


def test_the_folder_of_a_passed_test_is_not_kept(pytestconfig):
    """The folder of a passed test goes at once; pytest's default keeps the last three runs whole."""
    assert pytestconfig.getini("tmp_path_retention_policy") == "failed"
    assert pytestconfig.getini("tmp_path_retention_count") == "1"
