"""A reset moves the chat's refused records to the archive; text is kept only where history is.

Mike's calls, 2026-12-14. (1) An approved New Session clears a chat's history,
and the chat's red rows used to stay for ever: now `reset_conversation` moves
every live row of that chat to `rejected_records.archive.jsonl` (appended first,
then the live file is rewritten, as the caps do) and the header's `archived`
count grows, so the chat shows only the "N more are in the archive" line.
(2) A refusal is a security fact, not correspondence: a chat whose
`persist_history` is off stores the refused record WITHOUT its text.

Real store over a tmp folder, real monitors over a tmp conversation folder; the
group handler's keeper is driven directly with a minimal service.
"""

import asyncio
import json
from types import SimpleNamespace

import pytest

from dpc_client_core import rejected_records
from dpc_client_core.conversation_monitor import ConversationMonitor
from dpc_client_core.message_handlers.group_handler import GroupTextHandler
from dpc_client_core.rejected_records import RejectedRecordStore

X = "group-xxxx1111"
Y = "group-yyyy2222"
ONE_TO_ONE = "dpc-node-" + "e" * 32
SELF = "dpc-node-" + "d" * 32
BOB = "dpc-node-" + "b" * 32
PARTICIPANTS = [{"node_id": SELF, "name": "User", "context": "local"}]


@pytest.fixture
def store(tmp_path):
    installed = RejectedRecordStore(tmp_path / "state" / rejected_records.FILE_NAME)
    rejected_records.set_store(installed)
    yield installed
    rejected_records.set_store(None)


def _archive_lines(store):
    path = store.file_path.with_name(rejected_records.ARCHIVE_NAME)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _keep(store, conversation_id, record_id, text="refused words", **extra):
    return store.record(conversation_id=conversation_id, reason="invalid_signature",
                        arrived="live", transport_node_id=BOB, record_id=record_id,
                        text=text, **extra)[0]


def _monitor(tmp_path, cid, persist=None):
    m = ConversationMonitor(conversation_id=cid, participants=PARTICIPANTS,
                            llm_manager=None, settings=None)
    m._get_history_path = lambda: tmp_path / cid / "history.json"
    m._get_settings_path = lambda: tmp_path / cid / "settings.json"
    m._get_conversation_dir = lambda: tmp_path / cid
    if persist is not None:
        assert m.set_persist_history(persist)
    return m


# -- the store's move ---------------------------------------------------------


def test_the_move_takes_only_that_chats_rows_and_counts_them(store):
    _keep(store, X, "a")
    _keep(store, X, "b")
    _keep(store, Y, "c")

    moved = store.archive_conversation(X, drop_text=False)

    assert moved == 2
    assert store.for_conversation(X) == []
    assert [r["record_id"] for r in store.for_conversation(Y)] == ["c"]
    assert store.archived_count(X) == 2
    assert store.archived_count(Y) == 0
    lines = _archive_lines(store)
    assert sorted(line["record_id"] for line in lines) == ["a", "b"]
    assert all(line["text"] == "refused words" for line in lines), "text stays when kept"
    # The header on disk agrees, and a fresh store reads the same.
    again = RejectedRecordStore(store.file_path)
    assert again.archived_count(X) == 2
    assert [r["record_id"] for r in again.for_conversation(Y)] == ["c"]


def test_a_second_move_with_nothing_left_writes_nothing(store):
    _keep(store, X, "a")
    store.archive_conversation(X, drop_text=False)
    live_before = store.file_path.read_bytes()
    archive_before = store.file_path.with_name(rejected_records.ARCHIVE_NAME).read_bytes()

    assert store.archive_conversation(X, drop_text=False) == 0

    assert store.file_path.read_bytes() == live_before
    assert store.file_path.with_name(rejected_records.ARCHIVE_NAME).read_bytes() == archive_before
    assert store.archived_count(X) == 1


def test_a_chat_with_no_rows_creates_no_file_at_all(store):
    assert store.archive_conversation(X, drop_text=True) == 0
    assert not store.file_path.exists()
    assert not store.file_path.with_name(rejected_records.ARCHIVE_NAME).exists()


def test_the_count_adds_to_what_the_caps_already_moved(tmp_path):
    capped = RejectedRecordStore(tmp_path / "state" / rejected_records.FILE_NAME, total_cap=2)
    for index in range(3):
        _keep(capped, X, f"r{index}")
    assert capped.archived_count(X) == 1

    moved = capped.archive_conversation(X, drop_text=False)

    assert moved == 2
    assert capped.archived_count(X) == 3
    assert len(_archive_lines(capped)) == 3


def test_drop_text_strips_the_archived_copies_and_not_the_other_chats(store):
    _keep(store, X, "a", text="one-to-one words")
    _keep(store, Y, "c", text="group words")

    store.archive_conversation(X, drop_text=True)

    (line,) = _archive_lines(store)
    assert line["record_id"] == "a"
    assert line["text"] == "" and line["text_kept"] is False
    assert line["claimed_content_hash"] is None and line["reason"] == "invalid_signature"
    assert store.for_conversation(Y)[0]["text"] == "group words"


def test_the_archive_is_appended_before_the_live_file_is_rewritten(store, monkeypatch):
    _keep(store, X, "a")
    live_before = store.file_path.read_bytes()

    def boom(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(rejected_records, "_write_live_file", boom)
    with pytest.raises(OSError):
        store.archive_conversation(X, drop_text=False)

    assert len(_archive_lines(store)) == 1, "the archive line is already safe"
    assert store.file_path.read_bytes() == live_before
    assert [r["record_id"] for r in store.for_conversation(X)] == ["a"], "memory did not move"
    assert store.archived_count(X) == 0


# -- text only where history is kept ------------------------------------------


def test_a_row_stored_without_text_says_so_and_a_repeat_is_still_the_same_row(store):
    first = _keep(store, ONE_TO_ONE, "a", text="secret", keep_text=False)
    assert first["text"] == "" and first["text_kept"] is False
    assert first["text_truncated"] is False

    again, is_new = store.record(conversation_id=ONE_TO_ONE, reason="invalid_signature",
                                 arrived="live", transport_node_id=BOB, record_id="a",
                                 text="secret", keep_text=True)
    assert is_new is False and again["repeat_count"] == 2
    assert again["text"] == "", "the row is born with what it was born with"
    assert len(store.for_conversation(ONE_TO_ONE)) == 1


def test_a_row_with_text_carries_text_kept_true(store):
    entry = _keep(store, X, "a")
    assert entry["text"] == "refused words" and entry["text_kept"] is True


def _unsigned_merge(monitor, record_id="u-1"):
    class _Settings:
        def get_reject_unsigned_history(self):
            return True
    monitor.settings = _Settings()
    return monitor.merge_history(
        [{"id": record_id, "role": "peer", "content": "no signature"}],
        transport_node_id=BOB)


def test_a_one_to_one_with_history_off_keeps_no_text(tmp_path, store):
    monitor = _monitor(tmp_path, ONE_TO_ONE)
    assert monitor.persist_history is False  # the default of a person-to-person chat
    _unsigned_merge(monitor)

    (row,) = store.for_conversation(ONE_TO_ONE)
    assert row["reason"] == "unsigned"
    assert row["text"] == "" and row["text_kept"] is False


def test_a_one_to_one_whose_settings_file_turned_history_on_keeps_no_text_either(tmp_path, store):
    monitor = _monitor(tmp_path, ONE_TO_ONE, persist=True)
    _unsigned_merge(monitor)

    (row,) = store.for_conversation(ONE_TO_ONE)
    assert row["text"] == "" and row["text_kept"] is False


def test_a_group_keeps_the_text_by_default_and_loses_it_when_history_is_turned_off(
        tmp_path, store):
    kept = _monitor(tmp_path, X)
    assert kept.persist_history is True
    _unsigned_merge(kept, "g-1")

    off = _monitor(tmp_path, Y, persist=False)
    _unsigned_merge(off, "g-2")

    assert store.for_conversation(X)[0]["text"] == "no signature"
    (row,) = store.for_conversation(Y)
    assert row["text"] == "" and row["text_kept"] is False


class _Api:
    def __init__(self):
        self.events = []

    async def broadcast_event(self, name, payload):
        self.events.append((name, payload))


def _handler_over(monitor):
    service = SimpleNamespace(
        _get_or_create_conversation_monitor=lambda _cid: monitor,
        local_api=_Api(),
    )
    return GroupTextHandler(service=service), service


@pytest.mark.parametrize("persist,expected_text", [(True, "live words"), (False, "")])
def test_the_live_group_keeper_follows_the_groups_persist_history(
        tmp_path, store, persist, expected_text):
    monitor = _monitor(tmp_path, X, persist=persist)
    handler, service = _handler_over(monitor)
    payload = {"message_id": "live-1", "content_hash": "h", "timestamp": "2026-12-01T00:00:00+00:00"}

    asyncio.run(handler._keep_rejected_record(
        BOB, X, payload, "live words", {"reason": "invalid_signature"}))

    (row,) = store.for_conversation(X)
    assert row["text"] == expected_text
    assert row["text_kept"] is persist
    (event,) = service.local_api.events
    assert event[0] == rejected_records.UI_EVENT and event[1]["text_kept"] is persist


def test_the_repair_keeper_reads_the_folders_own_setting(tmp_path, store, monkeypatch):
    from dpc_client_core import conversation_monitor as cm

    for cid, persist in ((ONE_TO_ONE, None), (X, False), (Y, None)):
        folder = tmp_path / cid
        folder.mkdir()
        if persist is not None:
            (folder / "settings.json").write_text(
                json.dumps({"persist_history": persist}), encoding="utf-8")
    assert cm._history_is_kept_in(tmp_path / ONE_TO_ONE, ONE_TO_ONE) is False  # 1:1 default
    assert cm._history_is_kept_in(tmp_path / X, X) is False   # a group turned off
    assert cm._history_is_kept_in(tmp_path / Y, Y) is True    # a group by default
    assert cm._history_is_kept_in(tmp_path / "nowhere", "group-nowhere") is True
    (tmp_path / ONE_TO_ONE / "settings.json").write_text("{not json", encoding="utf-8")
    assert cm._history_is_kept_in(tmp_path / ONE_TO_ONE, ONE_TO_ONE) is False


# -- the reset ----------------------------------------------------------------


def test_reset_conversation_moves_the_chats_rows_and_keeps_the_text_of_a_group(
        tmp_path, store):
    _keep(store, X, "a")
    _keep(store, Y, "c")
    monitor = _monitor(tmp_path, X)

    monitor.reset_conversation(preserve=False)

    assert store.for_conversation(X) == []
    assert [r["record_id"] for r in store.for_conversation(Y)] == ["c"]
    assert store.archived_count(X) == 1
    (line,) = _archive_lines(store)
    assert line["text"] == "refused words"


def test_reset_conversation_drops_the_text_of_a_chat_that_keeps_no_history(tmp_path, store):
    _keep(store, ONE_TO_ONE, "a", text="old row from before the rule")
    monitor = _monitor(tmp_path, ONE_TO_ONE)

    monitor.reset_conversation(preserve=False)

    assert store.for_conversation(ONE_TO_ONE) == []
    (line,) = _archive_lines(store)
    assert line["text"] == "" and line["text_kept"] is False


def test_clear_history_moves_the_rows_too(tmp_path, store):
    _keep(store, X, "a")
    _monitor(tmp_path, X).clear_history(preserve=False)
    assert store.for_conversation(X) == []
    assert store.archived_count(X) == 1


def test_a_store_that_raises_does_not_make_the_reset_raise(tmp_path, store, monkeypatch):
    monitor = _monitor(tmp_path, X)

    def boom(*_args, **_kwargs):
        raise OSError("the archive is read-only")

    monkeypatch.setattr(RejectedRecordStore, "archive_conversation", boom)
    monkeypatch.setattr(rejected_records, "_last_failure", None)

    monitor.reset_conversation(preserve=False)  # must not raise

    failure = rejected_records.last_failure()
    assert failure is not None and "read-only" in failure["error"]
    monkeypatch.setattr(rejected_records, "_last_failure", None)
