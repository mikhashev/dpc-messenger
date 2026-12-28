"""A build that does not know `username` refuses a profile that carries it, so neither the file
of a node without one nor the context sent to a peer may name the field."""
import json
from types import SimpleNamespace

import pytest

from dpc_client_core.context_coordinator import ContextCoordinator
from dpc_protocol.pcm_core import PCMCore, PersonalContext, Profile


def context(username=""):
    return PersonalContext(profile=Profile(name="N", description="D", username=username))


@pytest.mark.parametrize("username", ["", "mike_node"])
def test_the_file_names_a_username_only_when_there_is_one(tmp_path, username):
    core = PCMCore(tmp_path / "personal.json")
    core.save_context(context(username))
    profile = json.loads((tmp_path / "personal.json").read_text(encoding="utf-8"))["profile"]
    assert ("username" in profile) is bool(username)
    assert core.load_context().profile.username == username


@pytest.mark.parametrize("profile", [
    {"name": "N", "description": "D", "username": "mike_node", "of_a_newer_build": 1},
    {"name": "N", "description": "D"},
])
def test_a_profile_field_of_a_newer_build_is_left_out(profile):
    read = PersonalContext.from_dict({"profile": profile}).profile
    assert (read.name, read.username) == ("N", profile.get("username", ""))


@pytest.mark.asyncio
@pytest.mark.parametrize("username", ["", "mike_node"])
@pytest.mark.parametrize("has_profile", [True, False])
async def test_a_context_sent_to_a_peer_never_names_it(username, has_profile):
    sent, own = [], context(username)
    if not has_profile:
        own.profile = None

    async def send(peer_id, message):
        sent.append(message)

    service = SimpleNamespace(
        firewall=SimpleNamespace(filter_context_for_peer=lambda context, peer_id, query: context),
        p2p_manager=SimpleNamespace(local_context=own, send_message_to_peer=send, node_id="dpc-node-a"))
    await ContextCoordinator(service).handle_context_request("dpc-node-b", "q", "r")
    profile = sent[0]["payload"]["context"]["profile"]
    assert profile is None if not has_profile else (profile["name"] == "N" and "username" not in profile)
    assert own.profile is None or own.profile.username == username
