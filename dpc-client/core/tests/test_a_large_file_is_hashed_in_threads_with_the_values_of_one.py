"""A file longer than one read block is hashed in threads, with the values of one thread.

On 2026-12-27 a 28 GB file was hashed at 860 MB/s from a disk that reads 3300: the
file's SHA-256, the chunk CRCs and the description's digests took turns on one
thread. Each has its own now. The values go over the wire and into a signature,
so they are checked here against a plain computation, not against the old code.
"""

import hashlib
import os
import threading
import zlib

import pytest

from dpc_client_core.managers import file_transfer_manager as ftm

BLOCK = 4096


@pytest.fixture(autouse=True)
def small_blocks(monkeypatch):
    monkeypatch.setattr(ftm, "HASH_READ_BLOCK_BYTES", BLOCK)


def _plain(data, chunk, slice_size):
    def parts(size):
        return [data[i:i + size] for i in range(0, len(data), size)]
    return (hashlib.sha256(data).hexdigest(),
            [f"{zlib.crc32(p):08x}" for p in parts(chunk)],
            hashlib.sha256(b"".join(hashlib.sha256(p).digest() for p in parts(slice_size))).hexdigest())


@pytest.mark.parametrize("size", [0, 1, BLOCK - 1, BLOCK, BLOCK + 1, BLOCK * 9, BLOCK * 40 + 77])
@pytest.mark.parametrize("chunk, slice_size", [
    (1024, 2048),        # both line up with the block
    (1025, 1024),        # a pinned odd chunk: the blocks do not line up with the slices
    (1024, BLOCK * 3),   # a slice longer than a block
    (BLOCK * 2 + 1, 700),
])
def test_the_values_are_those_of_a_plain_computation(tmp_path, size, chunk, slice_size):
    data = os.urandom(size)
    path = tmp_path / "f.bin"
    path.write_bytes(data)
    assert ftm.hash_file_in_one_pass(path, chunk, description_chunk_size=slice_size) == \
        _plain(data, chunk, slice_size)


@pytest.mark.parametrize("size", [BLOCK, BLOCK * 9 + 5])
def test_a_value_nobody_asked_for_is_left_out(tmp_path, size):
    data = os.urandom(size)
    path = tmp_path / "f.bin"
    path.write_bytes(data)
    sha, crcs, _ = _plain(data, 1024, 1024)
    assert ftm.hash_file_in_one_pass(path, 1024, with_chunk_crcs=False) == (sha, [])
    assert ftm.hash_file_in_one_pass(path, 1024, with_sha256=False) == (None, crcs)
    # What a receiver asks for after the last chunk
    assert ftm.hash_file_in_one_pass(path, 1024, with_chunk_crcs=False, description_chunk_size=700) == \
        (sha, [], _plain(data, 1024, 700)[2])
    assert ftm.hash_file_in_one_pass(path, 1024, with_sha256=False, with_chunk_crcs=False) == (None, [])


def _file_that_counts(monkeypatch, reads, fail_at=None):
    real_open = open

    class _File:
        def __init__(self, f):
            self.f = f

        def read(self, n):
            reads.append(n)
            if fail_at is not None and len(reads) == fail_at:
                raise OSError("the disk went away")
            return self.f.read(n)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.f.close()

    monkeypatch.setattr(ftm, "open", lambda p, mode="r": _File(real_open(p, mode)), raising=False)


def test_the_file_is_not_read_far_ahead_of_a_slow_hash(tmp_path, monkeypatch):
    """The memory is the blocks read and not yet hashed: a disk faster than the
    hash must wait for it, whatever the size of the file."""
    path = tmp_path / "f.bin"
    path.write_bytes(os.urandom(BLOCK * 50))
    reads = []
    _file_that_counts(monkeypatch, reads)
    let_go = threading.Event()
    feed = ftm._ChunkCrcs.feed

    def held(self, block):
        assert let_go.wait(20)
        feed(self, block)

    monkeypatch.setattr(ftm._ChunkCrcs, "feed", held)
    result = []
    hashing = threading.Thread(target=lambda: result.append(ftm.hash_file_in_one_pass(path, 1024)))
    hashing.start()
    try:
        hashing.join(0.3)
        assert hashing.is_alive() and len(reads) == ftm.HASH_READ_AHEAD_BLOCKS
    finally:
        let_go.set()
        hashing.join(20)
    assert len(result) == 1 and len(reads) == 51  # and the end of the file


@pytest.mark.parametrize("fail_at", [1, 7])
def test_a_read_that_fails_is_the_callers_error_and_leaves_no_thread(tmp_path, monkeypatch, fail_at):
    path = tmp_path / "f.bin"
    path.write_bytes(os.urandom(BLOCK * 20))
    _file_that_counts(monkeypatch, [], fail_at=fail_at)
    with pytest.raises(OSError, match="went away"):
        ftm.hash_file_in_one_pass(path, 1024, description_chunk_size=1024)
    assert not [t for t in threading.enumerate() if t.name.startswith("file-hash")]


def test_an_error_in_a_thread_is_the_callers_error(tmp_path, monkeypatch):
    """Never a hash of part of the file."""
    path = tmp_path / "f.bin"
    path.write_bytes(os.urandom(BLOCK * 20))

    def broken(self, block):
        raise MemoryError("no room")

    monkeypatch.setattr(ftm._SliceDigests, "feed", broken)
    with pytest.raises(MemoryError):
        ftm.hash_file_in_one_pass(path, 1024, description_chunk_size=1024)


def test_progress_comes_from_the_calling_thread_and_counts_whole_blocks(tmp_path):
    path = tmp_path / "f.bin"
    path.write_bytes(os.urandom(BLOCK * 6 + 10))
    seen = []
    ftm.hash_file_in_one_pass(
        path, 1024, min_interval_s=0.0,
        on_progress=lambda done, total: seen.append((done, total, threading.current_thread())))
    total = BLOCK * 6 + 10
    assert [d for d, _, _ in seen] == [BLOCK * n for n in range(1, 7)] + [total]
    assert {(t, th) for _, t, th in seen} == {(total, threading.current_thread())}


def test_a_file_of_one_block_starts_no_thread(tmp_path, monkeypatch):
    path = tmp_path / "f.bin"
    path.write_bytes(os.urandom(BLOCK))

    def none_here(*args, **kwargs):
        raise AssertionError("a thread for a small file")

    monkeypatch.setattr(ftm, "ThreadPoolExecutor", none_here)
    assert ftm.hash_file_in_one_pass(path, 1024)[0] == hashlib.sha256(path.read_bytes()).hexdigest()
