"""Saving a profile that carries a username, on the real `KnowledgeService`.

The check asks CoreService which peer holds the name; the peers hear of the username also when the
profile holds no display name.
"""

import pytest

from dpc_client_core.knowledge_service import KnowledgeService
from dpc_client_core.service import CoreService
from dpc_protocol.pcm_core import PCMCore, PersonalContext, Profile

ME = "dpc-node-" + "a" * 32
PEER = "dpc-node-" + "b" * 32


class _Api:
    async def broadcast_event(self, name, payload):
        pass


class _P2P:
    node_id = ME
    username = None
    display_name = None

    def __init__(self):
        self.peers = {PEER: object()}
        self.sent = []

    async def send_message_to_peer(self, peer, message):
        self.sent.append((peer, message))

    def set_display_name(self, name):
        self.display_name = name

    def set_username(self, name):
        self.username = name


class _Names:
    username_taken_by = CoreService.username_taken_by
    set_peer_username = CoreService.set_peer_username
    set_peer_metadata = CoreService.set_peer_metadata

    def __init__(self, p2p=None):
        self.peer_metadata = {}
        self.p2p_manager = p2p


async def _nothing(*args, **kwargs):
    return None


@pytest.fixture
def made(tmp_path):
    pcm = PCMCore(tmp_path / "personal.json")
    pcm.save_context(PersonalContext(profile=Profile(name="", description="")))
    p2p = _P2P()
    names = _Names(p2p)
    service = KnowledgeService(
        pcm, None, _Api(), p2p, None, tmp_path, {}, names.peer_metadata, None, None,
        send_ai_query=_nothing, broadcast_to_peers=_nothing, broadcast_to_group=_nothing,
        compute_context_hash=lambda: "h", username_taken_by=names.username_taken_by)
    return service, p2p, names


def _hellos(p2p):
    return [m["payload"] for _, m in p2p.sent if m["command"] == "HELLO"]


@pytest.mark.asyncio
async def test_a_username_is_saved_and_told_beside_the_name(made):
    service, p2p, _ = made
    result = await service.save_personal_context({"profile": {"name": "Me", "username": "@Rosebud"}})
    assert result["status"] == "success", result
    assert (p2p.display_name, p2p.username) == ("Me", "Rosebud")
    assert _hellos(p2p)[0]["username"] == "Rosebud" and _hellos(p2p)[0]["name"] == "Me"


@pytest.mark.asyncio
async def test_a_username_without_a_name_is_told_and_so_is_its_removal(made):
    service, p2p, _ = made
    assert (await service.save_personal_context({"profile": {"username": "rosebud"}}))["status"] == "success"
    assert p2p.username == "rosebud" and _hellos(p2p)[-1]["username"] == "rosebud"

    assert (await service.save_personal_context({"profile": {"username": ""}}))["status"] == "success"
    assert p2p.username is None and len(_hellos(p2p)) == 2 and "username" not in _hellos(p2p)[-1]

    # nothing about a name changed: nobody is told
    assert (await service.save_personal_context({"profile": {"description": "x"}}))["status"] == "success"
    assert len(_hellos(p2p)) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("wanted, code", [("ROSEBUD", "USERNAME_OCCUPIED"), ("abc", "USERNAME_INVALID"),
                                          (5, "USERNAME_INVALID"), (["rosebud"], "USERNAME_INVALID")])
async def test_a_username_a_peer_holds_or_one_that_is_none_is_refused_and_not_kept(made, wanted, code):
    service, p2p, names = made
    names.set_peer_username(PEER, "rosebud")
    result = await service.save_personal_context({"profile": {"name": "Me", "username": wanted}})
    assert (result["status"], result["code"]) == ("error", code)
    assert p2p.username is None and not p2p.sent


@pytest.mark.parametrize("claimed", ["rosebud", "RoseBud", "@rosebud"])
def test_a_peer_cannot_take_this_nodes_own_username(claimed):
    p2p = _P2P()
    p2p.username = "Rosebud"
    names = _Names(p2p)
    names.set_peer_username(PEER, claimed)
    assert names.peer_metadata[PEER]["username"] is None
    names.set_peer_username(PEER, "rosebud2")
    assert names.peer_metadata[PEER]["username"] == "rosebud2"


@pytest.mark.parametrize("claimed", [5, 0, ["x"], {"a": 1}, True])
def test_a_username_that_is_not_text_is_dropped(claimed):
    names = _Names(_P2P())
    names.set_peer_username(PEER, claimed)
    assert names.peer_metadata[PEER]["username"] is None
