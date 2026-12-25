"""Saving a profile that carries a username, on the real `KnowledgeService`.

The check asks CoreService which peer holds the name; the peers hear of the username also when the
profile holds no display name.
"""

from types import SimpleNamespace

import pytest

from dpc_client_core.knowledge_service import KnowledgeService
from dpc_client_core.message_handlers.hello_handler import HelloHandler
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


@pytest.mark.parametrize("claimed, kept", [("@RoseBud", "RoseBud"), ("  rosebud ", "rosebud"), (" @rosebud", "rosebud"),
                                           ("", None), ("   ", None), ("@", None), (None, None), ("@ro", None)])
def test_a_peers_username_is_kept_without_its_at_sign_and_spaces_in_the_case_it_was_typed(claimed, kept):
    names = _Names(_P2P())
    names.set_peer_username(PEER, claimed)
    assert names.peer_metadata[PEER]["username"] == kept


class _HelloService(_Names):
    def __init__(self):
        super().__init__(_P2P())
        self.p2p_manager.peers = {PEER: SimpleNamespace()}
        self.lists_sent = 0

    async def on_peer_list_change(self):
        self.lists_sent += 1


@pytest.mark.asyncio
async def test_the_peer_list_is_sent_when_only_the_username_of_a_peer_changed():
    service = _HelloService()
    hello = HelloHandler(service)

    async def told(**payload):
        before = service.lists_sent
        await hello.handle(PEER, payload)
        return service.lists_sent - before

    assert await told() == 0
    assert await told(username="rosebud") == 1
    assert await told(username="rosebud") == 0
    assert await told(username="@rosebud") == 0  # the same one, spelled with its sign
    assert await told(username="RoseBud") == 1  # the case is shown, so it is a change
    assert await told() == 1  # removed
    assert service.peer_metadata[PEER]["username"] is None
    assert await told(username="no") == 0  # an unusable one was never shown
    assert await told(name="Rose") == 1


def _write_profile(service, **profile):
    service.pcm_core.save_context(PersonalContext(profile=Profile(**{"name": "Me", "description": "", **profile})))


@pytest.mark.asyncio
@pytest.mark.parametrize("wanted, code", [("ROSEBUD", "USERNAME_OCCUPIED"), ("@rosebud", "USERNAME_OCCUPIED"),
                                          ("abc", "USERNAME_INVALID"), ("rose bud", "USERNAME_INVALID")])
async def test_a_reloaded_file_with_a_username_saving_refuses_is_refused_too(made, wanted, code):
    service, p2p, names = made
    names.set_peer_username(PEER, "rosebud")
    _write_profile(service, username=wanted)
    result = await service.reload_personal_context()
    assert (result["status"], result["code"]) == ("error", code)
    assert (p2p.username, p2p.display_name) == (None, None) and not p2p.sent


@pytest.mark.asyncio
@pytest.mark.parametrize("written, told", [("@Rosebud", "Rosebud"), (" rosebud ", "rosebud"), ("  ", None), ("", None)])
async def test_a_reloaded_username_is_told_in_the_form_a_saved_one_has(made, written, told):
    service, p2p, _ = made
    _write_profile(service, username=written)
    assert (await service.reload_personal_context())["status"] == "success"
    assert p2p.username == told and _hellos(p2p)[-1].get("username") == told
