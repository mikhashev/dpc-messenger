"""A bridge read never drops messages silently, and the group block reaches a plain read.

GROUP-BRIDGE-HAS-NO-READ-CURSOR-SO-A-FIXED-LAST-10-SILENTLY-DROPS-MESSAGES: every read
remembers, per group and tag, the newest message up to which the tag has seen everything;
--unread prints what came after it, a --last window that skips messages says so. And the
group block (its description, where the room's rules live) is printed on a plain read
when it changed, on a new agent session, or after a long gap without a session id.
"""

import json

import pytest

from tests.test_a_bridge_answers_to_the_tag_it_registered import GROUP, bridge  # noqa: F401

CTX = {"chat_type": "group", "chat_name": "1234", "chat_id": GROUP,
       "description": "Any question to Mike comes with an example and pros/cons.",
       "participants": ["Mike (User)"]}


def _msgs(first: int, last: int) -> list:
    return [{"id": f"m{n}", "msg_index": n, "sender_name": "Mike", "content": f"post {n}",
             "timestamp": "2026-12-09T03:00:00+00:00"} for n in range(first, last + 1)]


def _write_history(bridge, messages: list) -> None:  # noqa: F811
    path = bridge.DPC_HOME / "conversations" / f"{GROUP}-1234" / "history.json"
    path.write_text(json.dumps({"messages": messages}), encoding="utf-8")


@pytest.fixture
def read(bridge, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setenv("DPC_BRIDGE_SESSION", "session-1")
    monkeypatch.setattr(bridge, "_fetch_chat_replies",
                        lambda ids: {GROUP: {"chat_context": dict(CTX)}})

    def run(*argv):
        bridge.main(["--group", GROUP, *argv])
        return capsys.readouterr().out
    return run


def _numbers(out: str) -> list:
    import re
    return [int(n) for n in re.findall(r"^  \[\d+\] #(\d+) ", out, re.M)]


# -- the window ------------------------------------------------------------------


def test_a_last_window_that_starts_after_the_cursor_says_how_many_it_skipped(bridge):  # noqa: F811
    msgs = _msgs(1, 25)
    w = bridge.select_window(msgs, {"id": "m10"}, "last", 10)
    assert (w["start"], w["end"]) == (15, 25) and w["advance"] is False
    assert w["notes"] == ["[UNREAD] 5 message(s) between your last read (#10) and this window "
                          "are not shown; read them with --unread"]


def test_a_last_window_that_reaches_back_to_the_cursor_says_nothing(bridge):  # noqa: F811
    msgs = _msgs(1, 25)
    for cursor in ({"id": "m15"}, {"id": "m20"}, None):
        w = bridge.select_window(msgs, cursor, "last", 10)
        assert w["notes"] == [] and w["advance"] is True


def test_unread_pages_oldest_first_and_says_how_many_remain(bridge):  # noqa: F811
    msgs = _msgs(1, 25)
    w = bridge.select_window(msgs, {"id": "m10"}, "unread", 10)
    assert (w["start"], w["end"]) == (10, 20) and w["advance"] is True
    assert w["notes"] == ["[UNREAD] 5 newer message(s) not shown in this read (up to #25); "
                          "run --unread again"]
    # Without --last the default cap takes all fifteen.
    w = bridge.select_window(msgs, {"id": "m10"}, "unread")
    assert (w["start"], w["end"]) == (10, 25) and w["notes"] == []


def test_unread_with_nothing_new_says_so(bridge):  # noqa: F811
    w = bridge.select_window(_msgs(1, 5), {"id": "m5"}, "unread")
    assert w["start"] == w["end"] == 5
    assert w["notes"] == ["[UNREAD] nothing new since your last read (#5)"]


def test_a_cursor_no_longer_in_the_live_history_is_named_and_the_tail_shown(bridge):  # noqa: F811
    w = bridge.select_window(_msgs(1, 5), {"id": "gone", "msg_index": 99}, "unread")
    assert (w["start"], w["end"]) == (0, 5)
    assert "your last read (#99) is no longer in the live history" in w["notes"][0]
    w = bridge.select_window(_msgs(1, 5), None, "unread")
    assert "no read recorded for this tag" in w["notes"][0]


def test_the_cursor_is_found_by_id_not_by_a_number_a_reset_reuses(bridge):  # noqa: F811
    after_reset = _msgs(1, 5)          # numbers restart, ids are new
    w = bridge.select_window(after_reset, {"id": "old-m3", "msg_index": 3}, "unread")
    assert w["start"] == 0 and "no longer in the live history" in w["notes"][0]


def test_since_shows_the_numbers_above_n_and_moves_no_cursor_past_a_gap(bridge):  # noqa: F811
    msgs = _msgs(1, 25)
    w = bridge.select_window(msgs, {"id": "m5"}, "since", since=20)
    assert (w["start"], w["end"]) == (20, 25) and w["advance"] is False
    w = bridge.select_window(msgs, {"id": "m5"}, "since", since=3)
    assert w["start"] == 3 and w["advance"] is True


# -- end to end ------------------------------------------------------------------


def test_fifteen_posts_between_two_reads_are_all_reached(bridge, read):  # noqa: F811
    _write_history(bridge, _msgs(1, 10))
    read()                                    # --last 10: sees #1-#10, cursor at #10
    _write_history(bridge, _msgs(1, 25))
    out = read()                              # --last 10 again: #16-#25, says 5 skipped
    assert _numbers(out) == list(range(16, 26))
    assert "[UNREAD] 5 message(s) between your last read (#10)" in out
    out = read("--unread")                    # the cursor stayed at #10
    assert _numbers(out) == list(range(11, 26))
    out = read("--unread")
    assert _numbers(out) == [] and "nothing new since your last read (#25)" in out


def test_unread_and_since_together_are_refused(bridge, read):  # noqa: F811
    with pytest.raises(SystemExit) as e:
        read("--unread", "--since", "3")
    assert e.value.code == 2


def test_a_mentions_read_moves_no_cursor(bridge, read):  # noqa: F811
    _write_history(bridge, _msgs(1, 3))
    read("--unread")
    _write_history(bridge, _msgs(1, 6))
    read("--mentions")
    assert _numbers(read("--unread")) == [4, 5, 6]


def test_the_cursor_is_kept_per_tag(bridge, read):  # noqa: F811
    _write_history(bridge, _msgs(1, 4))
    read("--unread", "--as", "CC_mike")
    assert _numbers(read("--unread", "--as", "Other")) == [1, 2, 3, 4]
    assert _numbers(read("--unread", "--as", "CC_mike")) == []


# -- the group block ---------------------------------------------------------------


def test_the_block_is_shown_on_the_first_read_and_not_again_in_the_session(bridge, read):  # noqa: F811
    first = read()
    assert first.startswith("[CHAT_CONTEXT] (first read) ")
    assert json.loads(first.splitlines()[0].split(") ", 1)[1]) == CTX
    assert "[CHAT_CONTEXT]" not in read()


def test_a_changed_description_is_shown_on_the_next_read(bridge, read, monkeypatch):  # noqa: F811
    read()
    changed = dict(CTX, description="New rule.")
    monkeypatch.setattr(bridge, "_fetch_chat_replies",
                        lambda ids: {GROUP: {"chat_context": changed}})
    assert read().startswith("[CHAT_CONTEXT] (changed since your last read) ")
    assert "[CHAT_CONTEXT]" not in read()


def test_a_new_session_sees_the_block_once(bridge, read, monkeypatch):  # noqa: F811
    read()
    monkeypatch.setenv("DPC_BRIDGE_SESSION", "session-2")
    assert read().startswith("[CHAT_CONTEXT] (first read of this session) ")
    assert "[CHAT_CONTEXT]" not in read()


def test_without_a_session_id_the_gap_decides(bridge):  # noqa: F811
    entry = {}
    bridge.note_chat_context_shown(entry, CTX, now=1000.0, session="")
    assert bridge.chat_context_reason(entry, CTX, now=1000.0 + 3600, session="") is None
    assert bridge.chat_context_reason(entry, CTX, now=1000.0 + 5 * 3600, session="") == \
        "not shown for over 4 h"


def test_the_claude_code_session_id_counts_when_no_bridge_session_is_set(bridge, read, monkeypatch):  # noqa: F811
    monkeypatch.delenv("DPC_BRIDGE_SESSION")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "cc-1")
    read()
    assert "[CHAT_CONTEXT]" not in read()
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "cc-2")
    assert read().startswith("[CHAT_CONTEXT] (first read of this session) ")


def test_no_block_from_the_backend_prints_nothing_and_breaks_nothing(bridge, read, monkeypatch):  # noqa: F811
    monkeypatch.setattr(bridge, "_fetch_chat_replies", lambda ids: {GROUP: {}})
    assert read().startswith("[CC Group Bridge] 0 messages (last 10)")


def test_an_explicit_chat_context_counts_as_shown(bridge, read):  # noqa: F811
    read("--chat-context")
    assert "[CHAT_CONTEXT]" not in read()


# -- several tags on one node ---------------------------------------------------------


def _two_tags(bridge):  # noqa: F811
    from tests.test_a_bridge_answers_to_the_tag_it_registered import NODE, OTHER, _write_home
    _write_home(bridge.DPC_HOME, NODE,
                {NODE: ["ext:CC_mike", "ext:Zcode"], OTHER: ["ext:CC_linux"]},
                {NODE: {"ext:CC_mike": "CC_mike", "ext:Zcode": "Zcode"},
                 OTHER: {"ext:CC_linux": "CC_linux"}})


def test_a_plain_read_with_several_tags_prints_and_says_it_kept_no_cursor(bridge, read):  # noqa: F811
    _two_tags(bridge)
    _write_history(bridge, _msgs(1, 3))
    out = read()
    assert "[UNREAD] no read cursor kept: several tags are registered here (CC_mike, Zcode)" in out
    assert _numbers(out) == [1, 2, 3]
    assert not (bridge.DPC_HOME / bridge.READ_STATE_FILE).exists()


def test_unread_with_several_tags_asks_for_as_and_works_with_it(bridge, read):  # noqa: F811
    _two_tags(bridge)
    _write_history(bridge, _msgs(1, 3))
    with pytest.raises(SystemExit) as e:
        read("--unread")
    assert e.value.code == 2
    assert _numbers(read("--unread", "--as", "Zcode")) == [1, 2, 3]
    assert _numbers(read("--unread", "--as", "Zcode")) == []
