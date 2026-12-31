"""The chat window reads a closed session (SCROLLING-UP-A-CHAT-STOPS-AT-THE-SESSION-BOUNDARY-…).

`get_session_archive_info` lists a conversation's session archives from the start of each
file, slugged stores included, and `get_conversation_history` with `session_archive` pages
one of them. Neither touches the live history or a monitor.
"""

import asyncio
import json
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from dpc_client_core import history_page, service, session_archive
from dpc_client_core.agent_service import AgentService
from dpc_client_core.service import CoreService

GROUP = "group-abc"
OLD = "2026-10-01T10-00-00_reset_session.json"
NEW = "2026-11-02T10-00-00_reset_session.json"


def records(n, content="hello"):
    return [{"id": f"m{i}", "role": "user", "content": f"{content} {i}", "sender_name": "Bob",
             "timestamp": f"2026-10-01T09:{i:02d}:00+00:00"} for i in range(n)]


def archive(home, name, messages, conversation=GROUP, folder=None, **extra):
    year, month = name[:4], name[5:7]
    path = home / "conversations" / (folder or conversation) / "archive" / year / month / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "conversation_id": conversation, "version": 1, "message_count": len(messages),
        "messages": messages, "archived_at": "2026-10-01T10:00:00.5+00:00",
        "session_reason": "reset", **extra}, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(session_archive, "dpc_home", lambda: tmp_path)
    return tmp_path


def core():
    svc = CoreService.__new__(CoreService)
    svc.conversation_monitors = {}
    svc._voice_transcriptions = {}
    return svc


def agents():
    firewall = MagicMock()
    firewall.get_history_settings.return_value = (True, 0)
    return SimpleNamespace(firewall=firewall)


def info(conversation=GROUP, **kw):
    return asyncio.run(AgentService.get_session_archive_info(agents(), conversation, **kw))


def page(conversation=GROUP, **kw):
    return asyncio.run(core().get_conversation_history(conversation, **kw))


# --- the list ---

@pytest.mark.parametrize("folder", [GROUP, GROUP + "-music-room"])
def test_the_list_finds_the_store_with_and_without_a_name_in_it(home, folder):
    archive(home, OLD, records(2), folder=folder)
    archive(home, NEW, records(3), folder=folder)
    answer = info()
    assert (answer["count"], [s["filename"] for s in answer["sessions"]]) == (2, [OLD, NEW])
    assert answer["sessions"][0]["first_message"] == {"sender_name": "Bob", "content": "hello 0"}


def test_limit_keeps_the_newest_and_counts_all(home):
    archive(home, OLD, records(2))
    archive(home, NEW, records(3))
    answer = info(limit=1)
    assert (answer["count"], [s["filename"] for s in answer["sessions"]]) == (2, [NEW])


@pytest.mark.parametrize("limit", [0, -1, True, "1"])
def test_a_limit_that_is_no_number_of_sessions_is_refused(home, limit):
    archive(home, OLD, records(2))
    assert info(limit=limit)["status"] == "error"


def test_a_large_archive_is_described_from_its_start(home, monkeypatch):
    messages = records(1, content="   ") + records(3, content="x" * session_archive.HEAD_BYTES)
    messages[0]["content"] = "  "
    messages[1]["content"] = "первое\nслово"
    archive(home, OLD, messages)
    monkeypatch.setattr(session_archive.json, "loads",
                        lambda *a: pytest.fail("the whole file was read"))
    row = info()["sessions"][0]
    assert row["message_count"] == 4
    assert row["first_message"]["content"] == "первое слово"
    assert row["archived_at"] == "2026-10-01T10:00:00+00:00"
    assert row["reason"] == "reset"


def test_a_first_message_longer_than_the_start_leaves_the_row_without_one(home):
    archive(home, OLD, records(2, content="x" * session_archive.HEAD_BYTES))
    row = info()["sessions"][0]
    assert (row["message_count"], row["first_message"]) == (2, None)


def test_a_broken_archive_keeps_its_row(home):
    archive(home, OLD, records(2)).write_text("{not json", encoding="utf-8")
    archive(home, NEW, records(1))
    rows = info()["sessions"]
    assert [(r["filename"], r["message_count"]) for r in rows] == [(OLD, 0), (NEW, 1)]


def test_an_archive_from_before_the_year_folders_sorts_by_its_name(home):
    flat = archive(home, NEW, records(1))
    flat.rename(home / "conversations" / GROUP / "archive" / "2026-12-01T10-00-00_reset_session.json")
    archive(home, OLD, records(1))
    assert [r["filename"][:7] for r in info()["sessions"]] == ["2026-10", "2026-12"]


def test_clear_empties_a_store_with_a_name_in_it(home):
    archive(home, OLD, records(1), folder=GROUP + "-music-room")
    answer = asyncio.run(AgentService.clear_session_archives(agents(), GROUP))
    assert (answer["deleted_count"], info()["count"]) == (1, 0)


# --- one session ---

def test_a_closed_session_is_paged_like_the_live_history(home):
    archive(home, OLD, records(5), folder=GROUP + "-music-room")
    newest = page(session_archive=OLD, limit=2)
    assert [m["message_id"] for m in newest["messages"]] == ["m3", "m4"]
    assert (newest["message_count"], newest["has_older"], newest["session_archive"]) == (5, True, OLD)
    older = page(session_archive=OLD, limit=5, before_message_id="m3")
    assert [m["message_id"] for m in older["messages"]] == ["m0", "m1", "m2"]
    assert older["has_older"] is False


def test_the_live_history_is_not_read_or_changed(home):
    archive(home, OLD, records(2))
    svc = core()
    live = MagicMock()
    svc.conversation_monitors = {GROUP: live}
    asyncio.run(svc.get_conversation_history(GROUP, session_archive=OLD))
    assert live.mock_calls == []


def test_the_file_is_read_off_the_loop_and_its_records_are_drawn_on_it(home, monkeypatch):
    # Drawing a voice record walks the service's transcriptions, which the loop changes.
    archive(home, OLD, records(2))
    seen = {}
    read, draw = session_archive.read, service._disk_record_for_ui
    monkeypatch.setattr(session_archive, "read", lambda *a: (
        seen.update(read=threading.current_thread()), read(*a))[1])
    monkeypatch.setattr(service, "_disk_record_for_ui", lambda *a: (
        seen.update(draw=threading.current_thread()), draw(*a))[1])
    assert page(session_archive=OLD)["status"] == "success"
    assert seen["draw"] is threading.main_thread()
    assert seen["read"] is not threading.main_thread()


@pytest.mark.parametrize("name", [
    "2026-01-01T00-00-00_reset_session.json", "", "../history.json", "history.json", "*", 7])
def test_a_name_that_is_not_an_archive_is_refused(home, name):
    archive(home, OLD, records(2))
    (home / "conversations" / GROUP / "history.json").write_text('{"messages": []}', encoding="utf-8")
    answer = page(session_archive=name)
    assert (answer["status"], answer["messages"]) == ("error", [])


def test_an_archive_of_another_conversation_is_refused(home):
    archive(home, OLD, records(2), conversation="agent_001")
    archive(home, NEW, records(2))
    assert page(session_archive=OLD)["status"] == "error"
    assert page("../agent_001", session_archive=OLD)["status"] == "error"


def test_a_cursor_from_elsewhere_and_a_bad_limit_are_refused(home):
    archive(home, OLD, records(2))
    answer = page(session_archive=OLD, before_message_id="m99")
    assert answer["status"] == "error" and "session archive" in answer["message"]
    assert page(session_archive=OLD, limit=0)["status"] == "error"


@pytest.mark.parametrize("text", ["{not json", '{"messages": 5}', "[]"])
def test_an_unreadable_archive_is_an_error_and_not_an_empty_session(home, text):
    archive(home, OLD, records(1)).write_text(text, encoding="utf-8")
    assert page(session_archive=OLD)["status"] == "error"


@pytest.mark.parametrize("conversation, judged", [(GROUP, True), ("agent_001", False)])
def test_a_file_that_is_gone_is_marked_where_a_peer_could_hold_it(home, conversation, judged):
    message = {**records(1)[0], "attachments": [
        {"type": "file", "filename": "a.txt", "file_path": str(home / "gone.txt"), "size_bytes": 1}]}
    archive(home, OLD, [message], conversation=conversation)
    attachment = page(conversation, session_archive=OLD)["messages"][0]["attachments"][0]
    assert (attachment.get("available") is False) is judged


def test_a_page_of_a_heavy_session_stays_within_the_byte_budget(home):
    archive(home, OLD, records(10, content="y" * (history_page.PAGE_BYTES // 4)))
    answer = page(session_archive=OLD)
    assert 0 < len(answer["messages"]) < 10 and answer["has_older"] is True
