"""A reaction, read mark, edit or deletion is an event laid over an immutable record.

Whether one counts is decided in one place: only a member's, an edit only by the
record's author, a deletion by its author or the group's creator, nothing dated
ahead of the clock. Per key the latest wins whatever order the events arrive in, so
two nodes holding the same events show the same state, and a node that restarts
replays its file to the state it had.
"""

import itertools
import json
from datetime import datetime, timedelta, timezone

import pytest

from dpc_client_core.message_events import (
    APPLIED, DELETE, DUPLICATE, EDIT, READ, REACTION, STALE,
    EventRefused, EventStore,
)

GROUP = "group-1234"
ME = "dpc-node-" + "a" * 32
FRIEND = "dpc-node-" + "b" * 32
STRANGER = "dpc-node-" + "c" * 32
AUTHORS = {"m1": FRIEND, "m2": ME}


# A day back, so no test depends on the date it runs and nothing is dated ahead of the clock
BASE = datetime.now(timezone.utc) - timedelta(days=1)


def at(seconds):
    return (BASE + timedelta(seconds=seconds)).isoformat()


def event(kind, actor, target="m1", data=None, seconds=0, event_id=None, conversation=GROUP):
    return {
        "event_id": event_id or f"{kind}-{actor[-2:]}-{target}-{seconds}",
        "conversation_id": conversation,
        "event_type": kind,
        "target_message_id": target,
        "actor_node_id": actor,
        "timestamp": at(seconds),
        "data": data if data is not None else {},
    }


def react(actor, emojis, seconds=0, target="m1"):
    return event(REACTION, actor, target, {"emojis": emojis}, seconds)


def read(actor, index, seconds=0):
    return event(READ, actor, "", {"up_to_msg_index": index}, seconds)


RULES = dict(
    is_member=lambda actor: actor in (ME, FRIEND),
    author_of=lambda message_id: AUTHORS.get(message_id),
    can_moderate=lambda actor: actor == ME,
)


def store(tmp_path=None):
    return EventStore(GROUP, tmp_path)


def test_a_members_reaction_is_applied_and_shown_per_message_and_actor():
    s = store()
    assert s.apply(react(FRIEND, ["👍"]), **RULES) == APPLIED
    assert s.state()["reactions"] == {"m1": {FRIEND: {"emojis": ["👍"], "at": at(0)}}}


def test_a_stranger_cannot_react_read_edit_or_delete():
    s = store()
    for e in (react(STRANGER, ["👍"]), read(STRANGER, 5),
              event(EDIT, STRANGER, "m1", {"text": "x"}), event(DELETE, STRANGER, "m1")):
        with pytest.raises(EventRefused):
            s.apply(e, **RULES)
    assert s.state() == {"reactions": {}, "reads": {}, "edits": {}, "deleted": {}}


def test_only_the_author_edits():
    s = store()
    with pytest.raises(EventRefused):
        s.apply(event(EDIT, ME, "m1", {"text": "not yours"}), **RULES)
    assert s.apply(event(EDIT, FRIEND, "m1", {"text": "mine"}), **RULES) == APPLIED
    assert s.state()["edits"]["m1"]["text"] == "mine"


def test_the_author_or_the_creator_deletes_and_no_one_else():
    s = store()
    assert s.apply(event(DELETE, ME, "m1"), **RULES) == APPLIED  # the creator moderates
    other = EventStore(GROUP)
    with pytest.raises(EventRefused):
        other.apply(event(DELETE, FRIEND, "m2"), **RULES)  # a member deleting another's record
    assert other.apply(event(DELETE, ME, "m2"), **RULES) == APPLIED  # the author


def test_an_edit_or_deletion_of_a_record_not_held_here_is_refused():
    s = store()
    with pytest.raises(EventRefused):
        s.apply(event(EDIT, FRIEND, "unknown", {"text": "x"}), **RULES)


def test_an_event_for_another_conversation_is_refused():
    with pytest.raises(EventRefused):
        store().apply(event(REACTION, FRIEND, data={"emojis": ["👍"]}, conversation="group-other"), **RULES)


def test_an_event_dated_ahead_of_the_clock_is_refused_but_a_little_skew_is_not():
    now = datetime.now(timezone.utc)
    ahead = react(FRIEND, ["👍"])
    ahead["timestamp"] = (now + timedelta(days=1)).isoformat()
    with pytest.raises(EventRefused):
        store().apply(ahead, **RULES)
    skew = react(FRIEND, ["👍"])
    skew["timestamp"] = (now + timedelta(minutes=1)).isoformat()
    assert store().apply(skew, **RULES) == APPLIED


@pytest.mark.parametrize("emojis", [["a", "b", "c", "d"], [""], ["x" * 33], "👍", [1]])
def test_a_malformed_reaction_is_refused(emojis):
    with pytest.raises(EventRefused):
        store().apply(react(FRIEND, emojis), **RULES)


@pytest.mark.parametrize("index", [-1, True, "5", None, 1.5])
def test_a_malformed_read_mark_is_refused(index):
    with pytest.raises(EventRefused):
        store().apply(read(FRIEND, index), **RULES)


@pytest.mark.parametrize("text", ["", "   ", "x" * 65537, 5], ids=["empty", "spaces", "overlong", "not-text"])
def test_an_empty_or_overlong_edit_is_refused(text):
    with pytest.raises(EventRefused):
        store().apply(event(EDIT, FRIEND, "m1", {"text": text}), **RULES)


def test_the_same_event_twice_is_a_duplicate():
    s = store()
    e = react(FRIEND, ["👍"])
    assert s.apply(e, **RULES) == APPLIED
    assert s.apply(e, **RULES) == DUPLICATE


def test_a_later_reaction_replaces_the_earlier_and_an_empty_one_removes_it():
    s = store()
    s.apply(react(FRIEND, ["👍"], seconds=0), **RULES)
    s.apply(react(FRIEND, ["❤", "🔥"], seconds=5), **RULES)
    assert s.state()["reactions"]["m1"][FRIEND]["emojis"] == ["❤", "🔥"]
    s.apply(react(FRIEND, [], seconds=9), **RULES)
    assert s.state()["reactions"] == {}


def test_every_arrival_order_ends_in_the_same_state():
    events = [
        react(FRIEND, ["👍"], seconds=1),
        react(FRIEND, ["❤"], seconds=2),
        react(ME, ["🔥"], seconds=3),
        read(FRIEND, 4, seconds=4),
        read(FRIEND, 9, seconds=5),
        event(EDIT, FRIEND, "m1", {"text": "v1"}, seconds=6),
        event(EDIT, FRIEND, "m1", {"text": "v2"}, seconds=7),
    ]
    states = set()
    for order in itertools.permutations(events):
        s = store()
        for e in order:
            s.apply(e, **RULES)
        states.add(json.dumps(s.state(), sort_keys=True))
    assert len(states) == 1


def test_a_tie_in_time_is_broken_by_event_id_the_same_way_on_every_node():
    a = event(REACTION, FRIEND, data={"emojis": ["a"]}, seconds=1, event_id="aaa")
    b = event(REACTION, FRIEND, data={"emojis": ["b"]}, seconds=1, event_id="bbb")
    first, second = store(), store()
    for e in (a, b):
        first.apply(e, **RULES)
    for e in (b, a):
        second.apply(e, **RULES)
    assert first.state() == second.state()
    assert first.state()["reactions"]["m1"][FRIEND]["emojis"] == ["b"]


def test_a_read_position_never_moves_back_even_when_the_clock_says_so():
    s = store()
    s.apply(read(FRIEND, 9, seconds=1), **RULES)
    assert s.apply(read(FRIEND, 4, seconds=50), **RULES) == STALE
    assert s.state()["reads"][FRIEND]["up_to_msg_index"] == 9


def test_a_restart_replays_the_file_to_the_same_state(tmp_path):
    s = store(tmp_path)
    s.apply(react(FRIEND, ["👍"], seconds=1), **RULES)
    s.apply(read(FRIEND, 3, seconds=2), **RULES)
    s.apply(event(EDIT, FRIEND, "m1", {"text": "v2"}, seconds=3), **RULES)
    s.apply(react(FRIEND, ["👍"], seconds=0), **RULES)  # older, never reaches the file

    again = store(tmp_path)
    assert again.state() == s.state()
    assert len(again.all_events()) == 3


def test_a_torn_line_in_the_file_is_skipped_not_fatal(tmp_path):
    s = store(tmp_path)
    s.apply(react(FRIEND, ["👍"]), **RULES)
    with open(tmp_path / "message_events.jsonl", "a", encoding="utf-8") as f:
        f.write('{"event_id": "torn\n')
    assert store(tmp_path).state()["reactions"]["m1"][FRIEND]["emojis"] == ["👍"]
