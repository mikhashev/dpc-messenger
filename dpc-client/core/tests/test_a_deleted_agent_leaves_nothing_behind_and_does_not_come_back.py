"""Deleting an agent removed its folder and nothing else.

On the stand, 2026-12-28: the live manager went on answering in the chat of the deleted
agent and wrote its folder back; its chat, its rules and the cookies it was signed in with
stayed on disk. On Windows a graph file held open made `rmtree` stop half way, after it had
removed everything before that file.
"""
import asyncio
import json
import sys
import threading
from types import SimpleNamespace

import pytest

from dpc_client_core import agent_profiles, web_auth
from dpc_client_core.agent_service import AgentService
from dpc_client_core.dpc_agent import context, run_gate, sleep_pipeline, utils
from dpc_client_core.firewall import ContextFirewall
from dpc_client_core.providers.dpc_agent_provider import DpcAgentProvider
from dpc_client_core.service import CoreService

pytestmark = pytest.mark.asyncio

ME = "dpc-node-" + "1" * 32


class Api:
    def __init__(self):
        self.events = []

    async def broadcast_event(self, name, payload):
        self.events.append((name, payload))


class Manager:
    def __init__(self):
        self.stopped = self.starting = False
        self._agents = {"other": object()}

    def is_starting(self):
        return self.starting

    async def stop(self):
        self.stopped = True


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("DPC_HOME", str(tmp_path))
    monkeypatch.setattr(utils, "MOVE_PAUSE_S", 0)
    monkeypatch.setattr(utils, "_deleted_agents", set())
    monkeypatch.setattr(web_auth.keyring, "delete_password", lambda *a: None)
    return tmp_path


@pytest.fixture
def node(home):
    """A node with two agents, Keeper and Goner, both in one group."""
    firewall = ContextFirewall(home / "privacy_rules.json")
    provider = DpcAgentProvider("dpc_agent", {"type": "dpc_agent"})
    provider._service = object()
    api = Api()
    service = AgentService(SimpleNamespace(providers={"dpc_agent": provider}), api, firewall, {})
    for agent_id, name in (("agent_goner_1", "Goner"), ("agent_keeper_1", "Keeper")):
        utils.create_agent_storage(agent_id=agent_id, name=name, provider_alias="x", profile_name=agent_id)
        firewall.create_agent_profile(agent_id)
        provider._managers[agent_id] = Manager()
        chat = home / "conversations" / agent_id
        chat.mkdir(parents=True)
        (chat / "history.json").write_text("{}")
        vault = web_auth._vault_path(agent_id)
        vault.parent.mkdir(exist_ok=True)
        vault.write_bytes(b"cookies")
        agent_profiles.set_aliases(agent_id, [name + "chik"])

    group = SimpleNamespace(group_id="group-1", name="Room", agents={ME: ["agent_goner_1", "agent_keeper_1", "ext:CC"]})
    elsewhere = SimpleNamespace(group_id="group-2", name="Other", agents={ME: ["agent_keeper_1"]})
    core = SimpleNamespace(
        agent_service=service, firewall=firewall, provider=provider, api=api, home=home, group=group,
        p2p_manager=SimpleNamespace(node_id=ME), set_groups=[],
        group_manager=SimpleNamespace(get_all_groups=lambda: [group, elsewhere]),
        _get_agent_display_name=lambda agent_id: "Goner",
        _chat_agent_is_busy_in=CoreService._chat_agent_is_busy_in,
    )

    async def set_group_agents(group_id, agent_ids):
        core.set_groups.append((group_id, agent_ids))
        return {"status": "success"}

    async def delete_conversation(conversation_id):
        import shutil
        shutil.rmtree(home / "conversations" / conversation_id)
        return {"status": "success"}

    core.set_group_agents, core.delete_conversation = set_group_agents, delete_conversation
    core._why_agent_is_busy = lambda agent_id: CoreService._why_agent_is_busy(core, agent_id)
    core.delete = lambda agent_id: CoreService.delete_agent(core, agent_id)
    return core


def left_of(home, agent_id):
    return [str(p.relative_to(home)) for p in home.rglob("*") if agent_id in str(p.relative_to(home))]


async def test_all_that_was_the_agents_own_is_gone(node, home):
    manager = node.provider._managers["agent_goner_1"]
    assert (await node.delete("agent_goner_1"))["status"] == "success"

    assert left_of(home, "agent_goner_1") == []
    assert manager.stopped and not manager._agents
    assert "agent_goner_1" not in json.loads((home / "privacy_rules.json").read_text())["agent_profiles"]
    assert agent_profiles.aliases_of("agent_goner_1") == []
    assert node.set_groups == [("group-1", ["agent_keeper_1", "ext:CC"])]
    assert ("agent_deleted", {"agent_id": "agent_goner_1"}) in node.api.events


async def test_the_agent_beside_it_keeps_everything(node, home):
    await node.delete("agent_goner_1")

    assert (home / "agents" / "agent_keeper_1" / "config.json").is_file()
    assert (home / "conversations" / "agent_keeper_1" / "history.json").is_file()
    assert web_auth._vault_path("agent_keeper_1").is_file()
    assert agent_profiles.aliases_of("agent_keeper_1") == ["Keeperchik"]
    assert "agent_keeper_1" in node.firewall.rules["agent_profiles"]
    assert not node.provider._managers["agent_keeper_1"].stopped


async def test_a_deleted_agent_is_not_made_again_by_its_id(node, home):
    await node.delete("agent_goner_1")

    with pytest.raises(RuntimeError, match="deleted"):
        node.provider.get_manager("agent_goner_1")
    with pytest.raises(ValueError, match="deleted"):
        utils.get_agent_root("agent_goner_1")
    assert not (home / "agents" / "agent_goner_1").exists()
    assert utils.get_agent_root("agent_keeper_1").is_dir()


@pytest.mark.parametrize("backend", ["grafeo", "sqlite"])
async def test_an_open_graph_does_not_stop_the_deletion(node, home, backend, monkeypatch):
    if backend == "grafeo":
        pytest.importorskip("grafeo")
    from dpc_client_core.dpc_agent import knowledge_graph
    from dpc_client_core.dpc_agent.retrieval import grafeo as retrieval
    root = home / "agents" / "agent_goner_1"
    if backend == "grafeo":
        knowledge_graph.GrafeoGraphBackend(root / "state" / "g.grafeo")
        retrieval._open_grafeo(root / "state" / "r.grafeo")
    else:
        assert context._get_knowledge_graph(root) is not None

    assert (await node.delete("agent_goner_1"))["status"] == "success"
    assert left_of(home, "agent_goner_1") == []


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows keeps a folder with an open file in its place")
async def test_a_file_in_use_loses_nothing(node, home):
    node.provider._managers.pop("agent_goner_1")  # it was not running
    before = sorted(left_of(home, "agent_goner_1"))
    with open(home / "agents" / "agent_goner_1" / "config.json"):
        answer = await node.delete("agent_goner_1")

    assert answer["status"] == "error" and "Nothing was deleted" in answer["message"]
    assert sorted(left_of(home, "agent_goner_1")) == before
    assert not utils.is_agent_deleted("agent_goner_1")
    assert node.set_groups == []
    assert "agent_goner_1" in node.firewall.rules["agent_profiles"]
    # and the next try, with the file closed, goes through
    assert (await node.delete("agent_goner_1"))["status"] == "success"


async def test_a_refused_move_loses_nothing_on_any_platform(node, home, monkeypatch):
    before = sorted(left_of(home, "agent_goner_1"))

    def refuse(*_):
        raise PermissionError("in use")
    monkeypatch.setattr(utils.os, "rename", refuse)
    started = []

    async def ensure(agent_id):
        started.append(agent_id)
    node.provider._ensure_manager = ensure

    assert (await node.delete("agent_goner_1"))["status"] == "error"
    assert sorted(left_of(home, "agent_goner_1")) == before
    assert not utils.is_agent_deleted("agent_goner_1")
    assert started == ["agent_goner_1"]  # it was running, so it runs on


async def test_an_agent_at_work_is_not_deleted(node, home, monkeypatch):
    turn = {"turn": {"conversation_id": "group-1", "conversation_title": "Room"}, "waiting": []}
    monkeypatch.setattr(run_gate, "agent_turn_snapshot", lambda agent_id: turn)
    answer = await node.delete("agent_goner_1")
    assert answer == {"status": "error", "message": "Goner is busy in Room: delete it after that ends"}
    assert (home / "agents" / "agent_goner_1" / "config.json").is_file()


async def test_an_agent_that_sleeps_for_a_group_is_not_deleted(node, monkeypatch):
    monkeypatch.setattr(sleep_pipeline, "_PENDING_SLEEPS", {("agent_goner_1", "group-1")})
    assert "asleep" in (await node.delete("agent_goner_1"))["message"]


async def test_a_sleep_a_crash_left_on_disk_does_not_keep_the_agent(node, home):
    (home / "conversations" / "agent_goner_1" / sleep_pipeline.SLEEP_STATE_FILE).write_text('{"status": "sleeping"}')
    assert (await node.delete("agent_goner_1"))["status"] == "success"


async def test_rules_another_agent_goes_by_are_kept(node):
    utils.AgentRegistry().update_agent("agent_keeper_1", {"profile_name": "agent_goner_1"})
    await node.delete("agent_goner_1")
    assert "agent_goner_1" in node.firewall.rules["agent_profiles"]


async def test_what_could_not_be_cleaned_up_is_said(node):
    async def refuse(*_):
        return {"status": "error", "message": "disk"}
    node.set_group_agents = refuse
    answer = await node.delete("agent_goner_1")
    assert answer["status"] == "success"
    assert answer["warnings"] == ["it is still listed in Room: disk"]


async def test_a_second_delete_does_not_take_back_the_first_ones_mark(node, home, monkeypatch):
    moving, go = threading.Event(), threading.Event()
    real = utils.delete_agent_storage

    def slow(agent_id):
        moving.set()
        assert go.wait(10)
        return real(agent_id)
    monkeypatch.setattr(utils, "delete_agent_storage", slow)

    first = asyncio.create_task(node.delete("agent_goner_1"))
    assert await asyncio.to_thread(moving.wait, 10)
    second = await node.delete("agent_goner_1")
    go.set()

    assert second["status"] == "error" and "already" in second["message"]
    assert (await first)["status"] == "success"
    assert utils.is_agent_deleted("agent_goner_1")
    with pytest.raises(ValueError, match="deleted"):
        utils.get_agent_root("agent_goner_1")
    # and one that comes after the first has ended
    assert "not found" in (await node.delete("agent_goner_1"))["message"]
    assert utils.is_agent_deleted("agent_goner_1")


async def test_an_agent_that_is_starting_is_deleted_once_it_has_started(node, home):
    manager = node.provider._managers["agent_goner_1"]
    manager.starting = True
    answer = await node.delete("agent_goner_1")
    assert answer["status"] == "error" and "starting" in answer["message"]
    assert not manager.stopped and not utils.is_agent_deleted("agent_goner_1")
    assert (home / "agents" / "agent_goner_1" / "config.json").is_file()

    manager.starting = False
    assert (await node.delete("agent_goner_1"))["status"] == "success"


async def test_an_agent_whose_folder_is_gone_already_can_be_taken_off_the_list(node, home):
    (home / "agents" / "agent_goner_1").rename(home / "elsewhere")
    assert (await node.delete("agent_goner_1"))["status"] == "success"
    assert left_of(home, "agent_goner_1") == []
    assert [a["agent_id"] for a in utils.AgentRegistry().list_agents()] == ["agent_keeper_1"]
    assert utils.delete_agent_storage("agent_nobody_1") is False


@pytest.mark.parametrize("agent_id", ["default", "../conversations", "", "agent_nobody"])
async def test_what_is_no_agent_is_refused(node, home, agent_id):
    before = sorted(str(p) for p in home.rglob("*"))
    assert (await node.delete(agent_id))["status"] == "error"
    assert sorted(str(p) for p in home.rglob("*")) == before
