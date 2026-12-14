"""A batch of refusals costs one write, and an unnamed one is kept.

`record` wrote the live file once per refusal: a merge or import that refused
N records rewrote it N times, each with an fsync, on the event loop. Now the
routes hand the whole batch to `record_many` — every row validated first, then
one load, one upsert per row, the caps run once with every victim appended to
the archive in ONE open (flushed and fsynced like the live file, which always
was), and the live file written once.

The same file pins the two softer rules the batch brought with it: a row
loaded from a hand-edited live file without its counters takes a repeat
without losing the refusal (the counters are read as ints, and `_load` gives
every row its four), and the reason `unnamed` — the keeper's word for «the
record was refused, and this build did not name why» — is a reason like any
other. The harness is the store file's own
(test_a_refused_record_is_kept_in_a_store_of_its_own_and_nothing_is_deleted.py).
"""

import json
from datetime import datetime, timezone

import pytest

from dpc_client_core import rejected_records
from dpc_client_core.rejected_records import RejectedRecordStore

GROUP = "group-abc123"
NODE_A = "dpc-node-" + "a" * 32

ENTRY_KEYS = [
    "key", "conversation_id", "record_id", "reason", "transport_node_id",
    "claimed_sender_node_id", "claimed_sender_name", "claimed_sender_type",
    "claimed_agent_owner", "signer_node_id", "claimed_content_hash",
    "computed_content_hash", "signature", "preimage_version", "record_timestamp",
    "first_seen", "last_seen", "repeat_count", "live_count", "sync_count",
    "repair_count", "text", "text_truncated", "text_kept",
]


class Clock:
    """An injectable `now` the test moves by hand, so `last_seen` is exact."""

    def __init__(self, start: datetime):
        self.now = start.astimezone(timezone.utc)

    def __call__(self) -> datetime:
        return self.now


def _a_refusal(**overrides):
    """The keyword arguments of one plain refusal, overridable per test."""
    kwargs = dict(
        conversation_id=GROUP,
        reason="signer_mismatch",
        arrived="live",
        transport_node_id=NODE_A,
        record_id="m-1",
        text="the refused text",
    )
    kwargs.update(overrides)
    return kwargs


def _live_rows(store):
    with open(store.file_path, encoding="utf-8") as handle:
        return json.load(handle)["records"]


def _archive_lines(store):
    archive = store.file_path.with_name(rejected_records.ARCHIVE_NAME)
    if not archive.exists():
        return []
    return [json.loads(line) for line in archive.read_text(encoding="utf-8").splitlines() if line]


def _store(tmp_path, **kwargs):
    return RejectedRecordStore(tmp_path / "state" / rejected_records.FILE_NAME, **kwargs)


def test_a_batch_of_five_refusals_writes_the_live_file_once(tmp_path, monkeypatch):
    store = _store(tmp_path)
    writes = []
    original = rejected_records._write_live_file
    monkeypatch.setattr(
        rejected_records, "_write_live_file",
        lambda path, records, archived=None: (writes.append(path), original(path, records, archived))[1],
    )
    clock = Clock(datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc))
    rows = [_a_refusal(record_id=f"m-{i}", now=clock) for i in range(5)]

    kept = store.record_many(rows)

    assert [is_new for _entry, is_new in kept] == [True] * 5
    assert len(writes) == 1, f"one write for the whole batch, not {len(writes)}"
    assert writes == [store.file_path]
    assert [row["record_id"] for row in _live_rows(store)] == [f"m-{i}" for i in range(5)]


def test_an_overflowing_batch_opens_the_archive_once_for_all_its_victims(
        tmp_path, monkeypatch):
    store = _store(tmp_path, total_cap=3)
    opens = []
    real_open = rejected_records.os.open
    archive = str(store.file_path.with_name(rejected_records.ARCHIVE_NAME))

    def counting_open(path, flags, *args, **kwargs):
        if str(path) == archive:
            opens.append(1)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(rejected_records.os, "open", counting_open)
    clock = Clock(datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc))

    store.record_many([_a_refusal(record_id=f"m-{i}", now=clock) for i in range(5)])

    assert len(opens) == 1, f"all victims in one open of the archive, not {len(opens)}"
    assert [row["record_id"] for row in _archive_lines(store)] == ["m-0", "m-1"]
    assert [row["record_id"] for row in _live_rows(store)] == ["m-2", "m-3", "m-4"]


def test_an_overflowing_batch_fsyncs_the_archive_as_well_as_the_live_file(
        tmp_path, monkeypatch):
    """The live file was always fsynced; the archive's handle was closed
    without it, so after a power loss an archived line could still sit in the
    OS cache while the live file no longer held the row — a refusal lost by
    the very move meant to keep it."""
    store = _store(tmp_path, total_cap=1)
    paths_of_fds = {}
    fsynced = []
    real_open = rejected_records.os.open
    real_fsync = rejected_records.os.fsync

    def recording_open(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        paths_of_fds[fd] = str(path)
        return fd

    def recording_fsync(fd):
        fsynced.append(paths_of_fds.get(fd, f"fd {fd}"))
        return real_fsync(fd)

    monkeypatch.setattr(rejected_records.os, "open", recording_open)
    monkeypatch.setattr(rejected_records.os, "fsync", recording_fsync)
    clock = Clock(datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc))

    store.record_many([_a_refusal(record_id="m-0", now=clock),
                       _a_refusal(record_id="m-1", now=clock)])

    archive = str(store.file_path.with_name(rejected_records.ARCHIVE_NAME))
    assert archive in fsynced, "the archive's handle is fsynced before it closes"
    # The live file is replaced through a temp file of its own name: its write
    # is fsynced under that handle, then renamed into place.
    assert any(rejected_records.FILE_NAME in path for path in fsynced), (
        "the live file's write is fsynced as it always was"
    )


def test_a_repeat_inside_one_batch_behaves_as_n_single_records(tmp_path):
    store = _store(tmp_path)
    clock = Clock(datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc))
    rows = [_a_refusal(now=clock), _a_refusal(now=clock), _a_refusal(now=clock)]

    kept = store.record_many(rows)
    again = store.record_many([_a_refusal(now=clock)])

    assert [is_new for _entry, is_new in kept] == [True, False, False]
    assert again[0][1] is False
    rows_on_disk = _live_rows(store)
    assert len(rows_on_disk) == 1, "a repeat never makes a second row"
    assert rows_on_disk[0]["repeat_count"] == 4
    assert rows_on_disk[0]["live_count"] == 4
    assert rows_on_disk[0]["first_seen"] == clock().isoformat()


def test_a_row_written_by_hand_without_its_counters_takes_a_repeat(tmp_path):
    """A hand-edited live file can hold a row with no counters, or something
    that is not a number: the repeat used to raise inside the keeper's `except
    Exception` and the refusal vanished. Now `_load` gives every row its four,
    and a repeat counts on whatever they say."""
    store = _store(tmp_path)
    clock = Clock(datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc))
    store.record(**_a_refusal(record_id="m-plain", now=clock))
    store.record(**_a_refusal(record_id="m-dirty", now=clock))

    rows = _live_rows(store)
    for name in ("repeat_count", "live_count", "sync_count", "repair_count"):
        del next(r for r in rows if r["record_id"] == "m-plain")[name]
    next(r for r in rows if r["record_id"] == "m-dirty")["repeat_count"] = "many"
    store.file_path.write_text(
        json.dumps({"version": 1, "records": rows}, ensure_ascii=False, indent=2),
        encoding="utf-8")

    fresh = _store(tmp_path)  # loads from disk, not from the other store's memory
    later = Clock(datetime(2026, 11, 28, 12, 1, tzinfo=timezone.utc))
    plain, plain_is_new = fresh.record(**_a_refusal(record_id="m-plain", now=later))
    dirty, _dirty_is_new = fresh.record(**_a_refusal(record_id="m-dirty", now=later))

    assert plain_is_new is False and plain["repeat_count"] == 1
    assert plain["live_count"] == 1 and plain["sync_count"] == 0
    assert dirty["repeat_count"] == 1, "a non-int counter reads as 0, not as a lost refusal"
    assert sorted(r["record_id"] for r in _live_rows(fresh)) == ["m-dirty", "m-plain"]


def test_reason_unnamed_is_a_reason_like_any_other(tmp_path):
    """`unnamed` is the keeper's last resort — refused, and this build did not
    name why — and the row it makes is the row the UI knows, key order
    included."""
    store = _store(tmp_path)

    entry, is_new = store.record(
        **_a_refusal(reason="unnamed", record_id="m-quiet",
                     now=Clock(datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc))))

    assert is_new is True
    assert entry["reason"] == "unnamed"
    assert list(entry) == ENTRY_KEYS, "no field moved and none was added"
    assert _live_rows(store)[0]["reason"] == "unnamed"
    # And the batch door takes it too.
    kept = store.record_many([_a_refusal(reason="unnamed", record_id="m-quiet-2")])
    assert kept[0][0]["reason"] == "unnamed"


def test_a_batch_with_one_bad_row_writes_nothing(tmp_path):
    store = _store(tmp_path)
    clock = Clock(datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc))

    with pytest.raises(ValueError):
        store.record_many([_a_refusal(record_id="m-1", now=clock),
                           _a_refusal(record_id="m-2", reason="because", now=clock)])
    with pytest.raises(ValueError):
        store.record_many([_a_refusal(record_id="m-1", arrived="yesterday", now=clock)])

    assert not store.file_path.exists(), "a bad batch wrote nothing at all"
    assert list(tmp_path.rglob("*")) == [], "nor created any folder"


def test_the_caps_name_their_victim_by_position_not_by_value(tmp_path):
    """`_row_past_the_caps` answers an index. `list.remove` compares dicts by
    value, and a value-equal look-alike — the same refusal twice in a
    hand-edited file — is not the same row: the position is the only honest
    handle, and `records.pop(index)` is the only removal the store makes."""
    store = _store(tmp_path, per_node_cap=2)
    oldest = {"key": "k-0", "transport_node_id": NODE_A, "last_seen": "2026-11-28T10:00:00+00:00"}
    newest = {"key": "k-1", "transport_node_id": NODE_A, "last_seen": "2026-11-28T11:00:00+00:00"}
    records = [oldest, dict(oldest), newest]  # a hand-edited duplicate of the oldest

    index = store._row_past_the_caps(records)

    assert isinstance(index, int), "the cap answers a position, never a row"
    assert 0 <= index < len(records)
    assert records[index] is oldest, "the oldest row of the overflowing bucket"
