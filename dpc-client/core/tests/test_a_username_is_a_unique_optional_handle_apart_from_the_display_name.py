"""A username is its own field: unique, optional and distinct from the display name.

The display name is free text that two nodes may share. The username is the
`@handle` a mention resolves to, so it is checked for shape (Telegram's rules)
and, with no registry to ask, for being taken among the peers this node knows.

The tests bind the real methods to a stub service: the collaborators are fake,
the code under test is not.
"""

import pytest

from dpc_client_core.service import CoreService
from dpc_protocol.protocol import create_hello_message
from dpc_protocol.username import username_error


MIKE = "dpc-node-86cdcd262c7f81bb58f48adbccdc86e3"
OTHER = "dpc-node-3e56e282233d013ca80ca9f4dfd0ea1e"


class _Service:
    parse_mentions = CoreService.parse_mentions
    set_peer_metadata = CoreService.set_peer_metadata
    set_peer_username = CoreService.set_peer_username
    username_taken_by = CoreService.username_taken_by

    def __init__(self):
        self.peer_metadata = {}


@pytest.mark.parametrize("name", ["mike_w11", "Mike", "abcde", "a" * 32, "@mike_w11", ""])
def test_a_well_formed_username_or_none_is_accepted(name):
    if name == "Mike":
        assert username_error(name)  # four characters, under the minimum
        return
    assert username_error(name) is None


@pytest.mark.parametrize("name", ["abcd", "a" * 33, "1abcde", "_abcde", "abcde_", "ab__cde", "ab-cde", "ab cde", "абвгде"])
def test_a_malformed_username_is_refused(name):
    assert username_error(name)


def test_the_first_peer_to_announce_a_username_keeps_it():
    service = _Service()
    service.set_peer_username(MIKE, "Mike_W11")
    service.set_peer_username(OTHER, "mike_w11")
    assert service.peer_metadata[MIKE]["username"] == "Mike_W11"
    assert service.peer_metadata[OTHER]["username"] is None
    assert service.username_taken_by("MIKE_w11") == MIKE
    assert service.username_taken_by("MIKE_w11", except_node_id=MIKE) is None


def test_an_invalid_announced_username_is_dropped():
    service = _Service()
    service.set_peer_username(MIKE, "no")
    assert service.peer_metadata[MIKE]["username"] is None


def test_a_mention_resolves_by_username_and_a_display_name_with_spaces_still_needs_one():
    service = _Service()
    service.set_peer_metadata(MIKE, name="Mike Windows 11")
    service.set_peer_username(MIKE, "mike_w11")
    service.set_peer_metadata(OTHER, name="Rose")

    mentions = service.parse_mentions("@mike_w11 and @Rose and @nobody", [MIKE, OTHER])
    assert [(m["node_id"], m["name"]) for m in mentions] == [(MIKE, "Mike Windows 11"), (OTHER, "Rose")]


def test_a_username_beats_a_display_name_that_spells_the_same():
    service = _Service()
    service.set_peer_metadata(MIKE, name="rosebud")
    service.set_peer_metadata(OTHER, name="Rose")
    service.set_peer_username(OTHER, "rosebud")

    (mention,) = service.parse_mentions("@rosebud", [MIKE, OTHER])
    assert mention["node_id"] == OTHER


def test_hello_carries_the_username_only_when_there_is_one():
    assert "username" not in create_hello_message(MIKE, "Mike")["payload"]
    assert create_hello_message(MIKE, "Mike", "mike_w11")["payload"]["username"] == "mike_w11"


def test_a_display_name_with_spaces_is_mentioned_with_underscores_and_a_username_still_wins():
    service = _Service()
    service.set_peer_metadata(MIKE, name="Mike Windows 11")
    service.set_peer_metadata(OTHER, name="Rose")

    (mention,) = service.parse_mentions("hi @Mike_Windows_11 and @mike_windows", [MIKE, OTHER])
    assert (mention["node_id"], mention["name"]) == (MIKE, "Mike Windows 11")

    service.set_peer_username(OTHER, "mike_windows_11")
    (mention,) = service.parse_mentions("@Mike_Windows_11", [MIKE, OTHER])
    assert mention["node_id"] == OTHER
