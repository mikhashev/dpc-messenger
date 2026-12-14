"""The review fixes of ADR-056 (groups' approved knowledge kept beside the group history).

One test group per fix, each on the input of the finding and on a neighbouring input:
signature recording on an unreadable file, the apply gate (roster of a 1:1 name, commit id
from the hash), the judged chat, the owner's walks over closed group knowledge (list_dir,
search_files, git, shell), the startup chain check, a half-failed group delete, unreadable
files and metadata, the index pass with no node id, an empty topic's file name, the
COMMIT_SIGNED relay after a restart and `open_groups` when the flag cannot be read.
"""

from __future__ import annotations

import asyncio
import json
import logging
import pathlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from dpc_client_core import consensus_manager as consensus_mod
from dpc_client_core.consensus_manager import ConsensusManager, group_block, group_knowledge_dir
from dpc_client_core.dpc_agent import group_knowledge
from dpc_client_core.dpc_agent.agent import DpcAgent
from dpc_client_core.dpc_agent.index_keys import group_key
from dpc_client_core.dpc_agent.memory import Memory
from dpc_client_core.dpc_agent.tools import shell
from dpc_client_core.dpc_agent.tools.core import list_dir, search_files
from dpc_client_core.dpc_agent.tools.git import _closed_git_read
from dpc_client_core.dpc_agent.tools.registry import ToolContext
from dpc_client_core.firewall import ContextFirewall
from dpc_client_core.knowledge_service import KnowledgeService
from dpc_client_core.managers import group_manager as group_manager_mod
from dpc_client_core.managers.group_manager import GroupManager, GroupMetadata
from dpc_client_core.message_handlers.knowledge_handler import (
    ApplyKnowledgeCommitHandler,
    CommitSignedHandler,
)
from dpc_protocol.crypto import generate_node_id
from dpc_protocol.knowledge_commit import CommitProvenance, KnowledgeCommit
from dpc_protocol.markdown_manager import MarkdownKnowledgeManager
from dpc_protocol.pcm_core import KnowledgeEntry, KnowledgeSource, PCMCore

ME = "dpc-node-" + "a" * 32
PEER = "dpc-node-" + "b" * 32
OTHER = "dpc-node-" + "c" * 32
GROUP = "group-0a52389f2bb6"
GROUP_2 = "group-77e1c0d4a9f3"


# -- shared set-up ------------------------------------------------------------------


@pytest.fixture
def proto_home(tmp_path, monkeypatch):
    """A DPC home of our own for the commit writer, the integrity check and the key."""
    import dpc_protocol.commit_integrity as integrity
    import dpc_protocol.crypto as crypto
    import dpc_protocol.markdown_manager as markdown

    monkeypatch.setattr(integrity, "DPC_HOME_DIR", tmp_path)
    monkeypatch.setattr(markdown, "DPC_HOME_DIR", tmp_path)
    monkeypatch.setattr(crypto, "DPC_HOME_DIR", tmp_path)
    return tmp_path


@pytest.fixture
def env_home(tmp_path, monkeypatch):
    """A DPC home named by DPC_HOME, for the code that resolves it from the environment."""
    home = tmp_path / "dpc_home"
    home.mkdir()
    monkeypatch.setenv("DPC_HOME", str(home))
    return home


def _group(home, group_id, members=(ME, PEER), version=3):
    folder = home / "conversations" / group_id
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "metadata.json").write_text(json.dumps({
        "group_id": group_id, "name": "Team", "members": list(members),
        "version": version, "agents": {},
    }), encoding="utf-8")
    return folder


def _manager(home, monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    key_path = home / "node.key"
    key_path.write_bytes(key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ))
    import dpc_protocol.crypto as crypto
    monkeypatch.setattr(crypto, "load_identity", lambda: (ME, key_path, home / "node.crt"))
    pcm = PCMCore(home / "personal.json")
    pcm.ensure_context_file_exists()
    manager = ConsensusManager(node_id=ME, pcm_core=pcm)
    manager.on_commit_apply_failed = AsyncMock()
    return manager


def _commit(chat=GROUP, topic="hardware", content="12 GB VRAM", parent=None,
            timestamp="2026-12-08T10:00:00+00:00", participants=(ME, PEER)):
    return KnowledgeCommit(
        topic=topic, summary=content, conversation_id=chat,
        entries=[KnowledgeEntry(content=content, tags=["gpu"],
                                source=KnowledgeSource(type="ai_summary"))],
        participants=list(participants), approved_by=list(participants), proposed_by=ME,
        parent_commit_id=parent, timestamp=timestamp,
    )


def _frontmatter(path):
    text = path.read_text(encoding="utf-8")
    return yaml.safe_load(text[4:text.find("\n---\n", 3)])


def _identity(peers_dir):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    node_id = generate_node_id(key.public_key())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, node_id)])
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=365))
            .sign(private_key=key, algorithm=hashes.SHA256()))
    peers_dir.mkdir(parents=True, exist_ok=True)
    (peers_dir / f"{node_id}.crt").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return node_id, key


def _signature(commit, home):
    from dpc_protocol.commit_integrity import CommitSigner
    signer, key = _identity(home / "peers")
    return signer, CommitSigner(signer, key).sign_commit(commit.commit_hash)


# -- 4. record_commit_signature ---------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["unparseable", "no_commit_hash_key", "empty_commit_hash"])
async def test_a_signature_is_not_recorded_on_a_file_with_no_readable_commit_hash(
        damage, proto_home, monkeypatch):
    _group(proto_home, GROUP)
    manager = _manager(proto_home, monkeypatch)
    commit = _commit()
    assert await manager._apply_commit(commit) is True
    card = next(group_knowledge_dir(GROUP).glob("*.md"))
    lines = card.read_text(encoding="utf-8").split("\n")
    if damage == "unparseable":
        lines = ['topic: "unclosed' if ln.startswith("topic:") else ln for ln in lines]
    elif damage == "no_commit_hash_key":
        lines = [ln for ln in lines if not ln.startswith("commit_hash:")]
    else:
        lines = ["commit_hash:" if ln.startswith("commit_hash:") else ln for ln in lines]
    card.write_text("\n".join(lines), encoding="utf-8")
    before = card.read_bytes()
    signer, signature = _signature(commit, proto_home)

    recorded = await manager.record_commit_signature(
        commit.commit_id, commit.commit_hash, signer, signature, conversation_id=GROUP)

    assert recorded is False
    assert card.read_bytes() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("topic", ["ADR-056: Group knowledge", "plain", "a # b", "12345"])
async def test_a_signature_is_recorded_and_the_commit_keeps_its_identity_whatever_the_topic(
        topic, proto_home, monkeypatch):
    _group(proto_home, GROUP)
    manager = _manager(proto_home, monkeypatch)
    commit = _commit(topic=topic)
    assert await manager._apply_commit(commit) is True
    signer, signature = _signature(commit, proto_home)

    assert await manager.record_commit_signature(
        commit.commit_id, commit.commit_hash, signer, signature, conversation_id=GROUP) is True

    card = next(group_knowledge_dir(GROUP).glob("*.md"))
    fm = _frontmatter(card)
    assert fm["topic"] == topic
    assert fm["commit_id"] == commit.commit_id
    assert fm["commit_hash"] == commit.commit_hash
    assert set(fm["signatures"]) == {ME, signer}


@pytest.mark.asyncio
async def test_a_legacy_file_with_an_unquoted_colon_topic_still_takes_a_signature(
        proto_home, monkeypatch):
    _group(proto_home, GROUP)
    manager = _manager(proto_home, monkeypatch)
    commit = _commit(topic="ADR-056: Group knowledge")
    assert await manager._apply_commit(commit) is True
    card = next(group_knowledge_dir(GROUP).glob("*.md"))
    text = card.read_text(encoding="utf-8").replace(
        'topic: "ADR-056: Group knowledge"', "topic: ADR-056: Group knowledge")
    assert "topic: ADR-056: Group knowledge" in text
    card.write_text(text, encoding="utf-8")
    signer, signature = _signature(commit, proto_home)

    assert await manager.record_commit_signature(
        commit.commit_id, commit.commit_hash, signer, signature, conversation_id=GROUP) is True

    fm = _frontmatter(card)  # rewritten quoted: plain YAML reads it now
    assert fm["topic"] == "ADR-056: Group knowledge"
    assert fm["commit_id"] == commit.commit_id and fm["commit_hash"] == commit.commit_hash
    assert signer in fm["signatures"]


# -- 5. APPLY_KNOWLEDGE_COMMIT ----------------------------------------------------


@pytest.fixture
def every_commit_verifies(monkeypatch):
    monkeypatch.setattr(KnowledgeCommit, "verify_provenance",
                        lambda self, peers_dir=None: CommitProvenance("verified", "test"))


def _apply_setup(home, monkeypatch, rosters):
    """The real consensus manager on a temp home, behind the real handler."""
    manager = _manager(home, monkeypatch)

    def _roster(conversation_id, sender):
        members = rosters.get(conversation_id)
        return list(members) if members and ME in members and sender in members else None

    manager.peer_proposal_roster = _roster
    service = SimpleNamespace(
        consensus_manager=manager,
        knowledge_service=SimpleNamespace(
            judged_proposal=lambda proposal_id, conversation_id=None: True),
        pcm_core=manager.pcm_core,
        pending_certificate_requests=set(),
        p2p_manager=SimpleNamespace(node_id=ME, peers={PEER: object()},
                                    send_message_to_peer=AsyncMock()),
    )
    return ApplyKnowledgeCommitHandler(service), manager


def _hashed(chat, participants=(ME, PEER), topic="hardware"):
    commit = _commit(chat, participants=participants, topic=topic)
    commit.compute_hash()
    return commit


def _history_ids(manager):
    return [e["commit_id"] for e in manager.pcm_core.load_context().commit_history]


@pytest.mark.asyncio
async def test_a_group_commit_sent_under_the_one_to_one_name_is_refused_not_filed_in_personal_json(
        proto_home, monkeypatch, every_commit_verifies, caplog):
    # This node's id is the conversation id of the 1:1 with PEER; the commit carries three
    # nodes, a group's roster, which the hash does not bind to the name.
    handler, manager = _apply_setup(proto_home, monkeypatch, {ME: [ME, PEER]})
    before = (proto_home / "personal.json").read_bytes()
    commit = _hashed(ME, participants=(ME, PEER, OTHER))

    with caplog.at_level(logging.WARNING):
        await handler.handle(PEER, commit.to_dict())

    assert (proto_home / "personal.json").read_bytes() == before
    assert not (proto_home / "knowledge").exists()
    assert not (proto_home / "conversations").exists()
    assert _history_ids(manager) == []
    assert any("roster" in r.getMessage() for r in caplog.records if r.levelname == "WARNING")


@pytest.mark.asyncio
@pytest.mark.parametrize("participants", [(ME, PEER), (PEER, ME)])
async def test_a_genuine_one_to_one_commit_with_its_two_nodes_is_still_applied(
        participants, proto_home, monkeypatch, every_commit_verifies):
    handler, manager = _apply_setup(proto_home, monkeypatch, {ME: [ME, PEER]})
    commit = _hashed(ME, participants=participants)

    await handler.handle(PEER, commit.to_dict())

    assert _history_ids(manager) == [commit.commit_id]
    assert len(list((proto_home / "knowledge").glob("*.md"))) == 1


@pytest.mark.asyncio
async def test_a_one_to_one_commit_naming_a_node_the_chat_does_not_hold_is_refused(
        proto_home, monkeypatch, every_commit_verifies):
    handler, manager = _apply_setup(proto_home, monkeypatch, {ME: [ME, PEER]})
    commit = _hashed(ME, participants=(ME, PEER, OTHER))

    await handler.handle(PEER, commit.to_dict())

    assert _history_ids(manager) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("chat, where", [(GROUP, "group"), (PEER, "personal")])
async def test_a_commit_whose_id_is_not_the_one_its_hash_gives_is_refused(
        chat, where, proto_home, monkeypatch, every_commit_verifies, caplog):
    _group(proto_home, GROUP)
    handler, manager = _apply_setup(proto_home, monkeypatch, {GROUP: [ME, PEER], PEER: [ME, PEER]})
    commit = _hashed(chat)
    assert commit.commit_id == f"commit-{commit.commit_hash[:16]}"
    payload = commit.to_dict()
    payload["commit_id"] = "commit-" + "f" * 16
    before = (proto_home / "personal.json").read_bytes()

    with caplog.at_level(logging.WARNING):
        await handler.handle(PEER, payload)

    assert list(proto_home.rglob("*_commit-*.md")) == []
    assert (proto_home / "personal.json").read_bytes() == before
    assert any("commit id is not the one" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
@pytest.mark.parametrize("chat", [GROUP, PEER])
async def test_a_commit_whose_id_is_the_one_its_hash_gives_is_applied(
        chat, proto_home, monkeypatch, every_commit_verifies):
    _group(proto_home, GROUP)
    handler, manager = _apply_setup(proto_home, monkeypatch, {GROUP: [ME, PEER], PEER: [ME, PEER]})
    commit = _hashed(chat)

    await handler.handle(PEER, commit.to_dict())

    assert len(list(proto_home.rglob(f"*_{commit.commit_id}.md"))) == 1


@pytest.mark.asyncio
async def test_a_commit_id_one_character_off_its_hash_is_refused(
        proto_home, monkeypatch, every_commit_verifies):
    handler, manager = _apply_setup(proto_home, monkeypatch, {PEER: [ME, PEER]})
    commit = _hashed(PEER)
    payload = commit.to_dict()
    payload["commit_id"] = f"commit-{commit.commit_hash[:15]}" + (
        "0" if commit.commit_hash[15] != "0" else "1")

    await handler.handle(PEER, payload)

    assert list(proto_home.rglob("*_commit-*.md")) == []


# -- 6. judged_proposal -------------------------------------------------------------


def _knowledge_service(judged, chats=None):
    svc = KnowledgeService.__new__(KnowledgeService)
    svc._judged_proposals = dict(judged)
    svc._judged_chats().update(chats or {})
    return svc


def test_a_proposal_judged_in_group_a_counts_for_a_and_not_for_b():
    svc = _knowledge_service({"p1": True}, {"p1": GROUP})

    assert svc.judged_proposal("p1", GROUP) is True
    assert svc.judged_proposal("p1", GROUP_2) is False
    assert svc.judged_proposal("p1", PEER) is False   # a 1:1 relabel is no other
    assert svc.judged_proposal("p1", None) is True    # no chat asked: the plain answer
    assert svc.judged_proposal("p1") is True


def test_a_proposal_never_voted_or_abstained_on_counts_in_no_chat():
    svc = _knowledge_service({"abstained": False}, {"abstained": GROUP})

    for chat in (GROUP, GROUP_2, None):
        assert svc.judged_proposal("never-voted", chat) is False
        assert svc.judged_proposal("abstained", chat) is False


def test_a_judged_proposal_with_no_recorded_chat_counts_only_when_no_chat_is_asked():
    svc = _knowledge_service({"p1": True})  # judged, but the chat was never recorded

    assert svc.judged_proposal("p1") is True
    assert svc.judged_proposal("p1", None) is True
    assert svc.judged_proposal("p1", GROUP) is False
    assert svc.judged_proposal("p1", PEER) is False


def test_two_proposals_keep_their_own_chats():
    svc = _knowledge_service({"p1": True, "p2": True}, {"p1": GROUP, "p2": GROUP_2})

    assert svc.judged_proposal("p1", GROUP) and not svc.judged_proposal("p1", GROUP_2)
    assert svc.judged_proposal("p2", GROUP_2) and not svc.judged_proposal("p2", GROUP)


@pytest.mark.asyncio
@pytest.mark.parametrize("judged_chat, commit_chat, applied", [
    (GROUP, GROUP, True),
    (GROUP_2, GROUP, False),   # judged in another chat: the commit waits for the owner
])
async def test_the_apply_handler_asks_judged_proposal_with_the_commit_s_chat(
        judged_chat, commit_chat, applied, proto_home, monkeypatch, every_commit_verifies):
    _group(proto_home, GROUP)
    handler, manager = _apply_setup(proto_home, monkeypatch, {GROUP: [ME, PEER]})
    commit = _hashed(commit_chat)
    commit.proposal_id = "p1"
    handler.service.knowledge_service = _knowledge_service({"p1": True}, {"p1": judged_chat})
    asked = []

    async def _no_owner(self, commit, sender):
        asked.append(commit.commit_id)
        return False

    monkeypatch.setattr(ApplyKnowledgeCommitHandler, "_owner_approves_unjudged_commit", _no_owner)

    await handler.handle(PEER, commit.to_dict())

    assert (list(proto_home.rglob(f"*_{commit.commit_id}.md")) != []) is applied
    assert (asked == []) is applied


# -- 7. the owner's walks over closed group knowledge ----------------------------------

PROFILE = "agent_x"
THIS = ME
THIRD = "dpc-node-" + "d" * 32
QUERY = "harbour inventory ledger"
OPEN_MARK = "OPEN-GROUP-MARK-4e1"
CLOSED_MARK = "CLOSED-GROUP-MARK-9b2"
OPEN_GROUP, CLOSED_GROUP = "group-mixed", "group-elsewhere"


class _Groups:
    def __init__(self, metas):
        self.node_id = THIS
        self._g = {m["group_id"]: SimpleNamespace(
            group_id=m["group_id"], name=m["group_id"], members=list(m["members"]),
            is_discord_bridge=False) for m in metas}

    def get_group(self, gid):
        return self._g.get(gid)

    def get_all_groups(self):
        return list(self._g.values())


def _write_group(home, gid, members, agents, mark):
    store = home / "conversations" / gid
    (store / "knowledge").mkdir(parents=True)
    meta = {"group_id": gid, "members": list(members), "agents": agents,
            "is_discord_bridge": False, "version": 1}
    (store / "metadata.json").write_text(json.dumps(meta), encoding="utf-8")
    path = store / "knowledge" / f"harbour_commit-{gid[-4:]}.md"
    path.write_text(f"---\ntopic: harbour\nconversation_id: {gid}\n---\n"
                    f"# Harbour decisions\n{QUERY} {mark}\n", encoding="utf-8")
    return meta, path


def _rules(tmp_path, home):
    rules = tmp_path / "privacy_rules.json"
    rules.write_text(json.dumps({
        "dpc_agent": {"enabled": True},
        "agent_profiles": {PROFILE: {
            "human_knowledge_access": True,
            "memory": {"enabled": True, "active_recall": True},
            "sandbox_extensions": {"read_only": [str(home)], "extended_read_enabled": True},
        }},
    }), encoding="utf-8")
    return ContextFirewall(rules)


class _World:
    """A DPC home with one group that lists the agent (open to the owner's turn) and, once
    `close_one()` runs, one that does not (closed to it)."""

    def __init__(self, tmp_path, monkeypatch):
        self.tmp = tmp_path
        self.home = tmp_path / "home" / ".dpc"
        self.home.mkdir(parents=True)
        monkeypatch.setattr(pathlib.Path, "home", classmethod(lambda cls: self.home.parent))
        monkeypatch.setenv("DPC_HOME", str(self.home))
        self.root = self.home / "agents" / PROFILE
        (self.root / "knowledge").mkdir(parents=True)
        Memory(self.root).ensure_files()
        self.metas = []
        meta, self.open_file = _write_group(self.home, OPEN_GROUP, [THIS, OTHER],
                                            {THIS: [PROFILE]}, OPEN_MARK)
        self.metas.append(meta)
        self.closed_file = None
        self.conversations = self.home / "conversations"

    def close_one(self):
        meta, self.closed_file = _write_group(self.home, CLOSED_GROUP, [THIS, THIRD],
                                              {THIS: ["agent_other"]}, CLOSED_MARK)
        self.metas.append(meta)

    def owner(self):
        fw = _rules(self.tmp, self.home)
        agent = DpcAgent.__new__(DpcAgent)
        agent.agent_root = self.root
        agent.memory = Memory(self.root)
        agent.skill_store = agent._embedding_provider = None
        agent._firewall = fw
        agent._firewall_profile = PROFILE
        agent._service = SimpleNamespace(group_manager=_Groups(self.metas))
        agent._get_allowed_tools = lambda **kw: set()
        agent._runtime_billing_model = lambda: None
        agent._provider_facts = lambda: {}
        cls, layers = agent.turn_audience("ui", PROFILE)
        ctx = ToolContext(agent_root=self.root, firewall=fw, message_source="ui", turn_class=cls,
                          open_layers=layers, open_groups=agent.open_groups("ui", PROFILE))
        ctx._agent = agent
        return ctx


@pytest.fixture
def world(tmp_path, monkeypatch):
    return _World(tmp_path, monkeypatch)


def test_the_owner_s_open_groups_are_the_listing_one_only(world):
    world.close_one()
    assert world.owner().open_groups == frozenset({OPEN_GROUP})


def test_a_recursive_list_dir_on_the_owner_s_turn_skips_a_closed_group_s_knowledge(world):
    world.close_one()

    out = list_dir(world.owner(), str(world.conversations), recursive=True)

    assert world.open_file.name in out
    assert world.closed_file.name not in out
    assert "entries not listed" in out


def test_a_recursive_list_dir_with_every_group_open_lists_everything(world):
    out = list_dir(world.owner(), str(world.conversations), recursive=True)

    assert world.open_file.name in out
    assert "not listed" not in out  # the open group's knowledge folder itself is named
    assert "knowledge" in out


def test_search_files_on_the_owner_s_turn_skips_a_closed_group_s_knowledge(world):
    world.close_one()

    out = search_files(world.owner(), "harbour", path=str(world.conversations))

    assert OPEN_MARK in out
    assert CLOSED_MARK not in out and world.closed_file.name not in out


def test_search_files_with_every_group_open_finds_both_files(world):
    out = search_files(world.owner(), "harbour", path=str(world.conversations))

    assert OPEN_MARK in out


@pytest.mark.parametrize("target", ["conversations", "home"])
def test_a_git_read_over_a_folder_holding_a_closed_group_s_knowledge_is_refused(world, target):
    world.close_one()
    repo = world.conversations if target == "conversations" else world.home

    refused = _closed_git_read(world.owner(), ".", str(repo))

    assert refused is not None and refused.startswith("⚠️ Access denied")
    assert "group knowledge" in refused


@pytest.mark.parametrize("target", ["conversations", "home", "above_home"])
def test_a_git_read_is_allowed_when_every_group_under_the_folder_is_open(world, target):
    repo = {"conversations": world.conversations, "home": world.home,
            "above_home": world.home.parent}[target]

    assert _closed_git_read(world.owner(), ".", str(repo)) is None


def test_a_git_read_of_a_work_folder_elsewhere_is_allowed_with_a_closed_group_present(world):
    world.close_one()
    work = world.tmp / "some-project"
    work.mkdir()

    assert _closed_git_read(world.owner(), ".", str(work)) is None


def test_the_shell_refuses_the_conversations_folder_when_a_closed_group_lies_under_it(world):
    world.close_one()
    ctx = world.owner()

    for command in (f'dir "{world.conversations}"', f'dir "{world.conversations}/"'):
        why = shell._closed_shell_path(ctx, command)
        assert "holds the group knowledge" in why, command


def test_the_shell_lets_the_conversations_folder_through_when_every_group_is_open(world):
    ctx = world.owner()

    assert shell._closed_shell_path(ctx, f'dir "{world.conversations}"') == ""


def test_the_shell_refuses_a_path_in_an_open_group_s_knowledge_folder_and_points_at_read_file(world):
    world.close_one()
    ctx = world.owner()

    why_open = shell._closed_shell_path(ctx, f'type "{world.open_file}"')
    why_closed = shell._closed_shell_path(ctx, f'type "{world.closed_file}"')

    assert "read_file" in why_open
    assert why_closed != "" and "group knowledge" in why_closed


def test_the_shell_does_not_refuse_the_user_s_home_above_the_dpc_home(world):
    world.close_one()
    ctx = world.owner()

    assert shell._closed_shell_path(ctx, f'dir "{world.home.parent}"') == ""
    assert shell._closed_shell_path(ctx, f'dir "{world.tmp}"') == ""
    # The neighbour: the DPC home itself does hold the closed group's knowledge.
    assert shell._closed_shell_path(ctx, f'dir "{world.home}"') != ""


def test_a_group_folder_whose_group_id_cannot_be_read_counts_as_closed(world):
    (world.conversations / OPEN_GROUP / "metadata.json").write_text("[]", encoding="utf-8")

    assert group_knowledge.holds_closed_group_knowledge(
        world.conversations.resolve(), frozenset({OPEN_GROUP}), world.conversations) is True
    assert group_knowledge.holds_closed_group_knowledge(
        world.tmp.resolve(), frozenset(), world.conversations) is False


# -- 8. the startup integrity check ------------------------------------------------


@pytest.mark.asyncio
async def test_the_startup_check_reports_a_group_commit_whose_parent_is_absent(
        proto_home, monkeypatch):
    from dpc_client_core.service import CoreService
    from dpc_protocol.commit_integrity import verify_markdown_integrity
    _group(proto_home, GROUP)
    manager = _manager(proto_home, monkeypatch)
    orphan = _commit(parent="commit-0123456789abcdef")
    assert await manager._apply_commit(orphan) is True
    folder = group_knowledge_dir(GROUP)
    card = next(folder.glob(f"*_{orphan.commit_id}.md"))
    result = verify_markdown_integrity(card, folder)
    assert result["valid"] is True, result  # the file verifies; only its chain is broken
    broadcast = AsyncMock()
    fake = SimpleNamespace(pcm_core=manager.pcm_core,
                           local_api=SimpleNamespace(broadcast_event=broadcast))

    await CoreService._startup_integrity_check(fake)

    broadcast.assert_awaited_once()
    event, data = broadcast.await_args.args
    assert event == "integrity_warnings"
    assert [w["type"] for w in data["warnings"]] == ["missing_parent"]
    assert data["warnings"][0]["folder"] == f"conversations/{GROUP}/knowledge"


@pytest.mark.asyncio
async def test_the_startup_check_stays_quiet_for_an_intact_chain(proto_home, monkeypatch):
    from dpc_client_core.service import CoreService
    _group(proto_home, GROUP)
    manager = _manager(proto_home, monkeypatch)
    parent = _commit()
    assert await manager._apply_commit(parent) is True
    child = _commit(content="child", parent=parent.commit_id, timestamp="2026-12-08T11:00:00+00:00")
    assert await manager._apply_commit(child) is True
    broadcast = AsyncMock()
    fake = SimpleNamespace(pcm_core=manager.pcm_core,
                           local_api=SimpleNamespace(broadcast_event=broadcast))

    await CoreService._startup_integrity_check(fake)

    broadcast.assert_not_awaited()


# -- 9. a delete that fails half-way still drops the rows ---------------------------


@pytest.mark.parametrize("failure", [PermissionError("locked"), OSError("busy")])
def test_a_failed_folder_delete_still_forgets_the_group_s_rows(env_home, monkeypatch, failure):
    from tests.test_leaving_or_deleting_a_group_retires_its_knowledge import (
        AGENT, GA, THIS as GM_THIS, hold, write_commit,
    )
    manager = GroupManager(env_home, node_id=GM_THIS)
    store = hold(manager, GA)
    write_commit(store, GA, "commit-1111")
    write_commit(store, GA, "commit-2222", topic="dock")
    calls = []
    monkeypatch.setattr(manager, "_forget_group_rows",
                        lambda gid, agents, names: calls.append((gid, set(agents), sorted(names))))

    def _locked(*args, **kwargs):
        raise failure

    monkeypatch.setattr(group_manager_mod.shutil, "rmtree", _locked)

    manager._delete_group_file(GA)  # must not raise

    assert calls == [(GA, {AGENT}, ["dock_commit-2222.md", "harbour_commit-1111.md"])]


def test_a_delete_that_succeeds_forgets_the_same_rows(env_home, monkeypatch):
    from tests.test_leaving_or_deleting_a_group_retires_its_knowledge import (
        AGENT, GA, THIS as GM_THIS, hold, write_commit,
    )
    manager = GroupManager(env_home, node_id=GM_THIS)
    store = hold(manager, GA)
    write_commit(store, GA, "commit-1111")
    calls = []
    monkeypatch.setattr(manager, "_forget_group_rows",
                        lambda gid, agents, names: calls.append((gid, set(agents), sorted(names))))

    manager._delete_group_file(GA)

    assert calls == [(GA, {AGENT}, ["harbour_commit-1111.md"])]


# -- 10. unreadable files and metadata ----------------------------------------------


@pytest.mark.parametrize("raw", [b"\xff\xfe\x00bad bytes \xc3\x28", b"\x80\x81\x82"])
def test_read_commit_returns_none_for_a_file_that_is_not_utf8(tmp_path, raw):
    folder = tmp_path / "knowledge"
    folder.mkdir()
    (folder / "t_commit-0123456789abcdef.md").write_bytes(raw)

    assert group_knowledge.read_commit(folder, "commit-0123456789abcdef") is None


def test_read_commit_still_reads_a_utf8_file(tmp_path):
    folder = tmp_path / "knowledge"
    folder.mkdir()
    (folder / "t_commit-0123456789abcdef.md").write_text(
        "---\ntopic: t\n---\n# Body\nsome text\n", encoding="utf-8")

    got = group_knowledge.read_commit(folder, "commit-0123456789abcdef")

    assert got is not None and "some text" in got["content"]


@pytest.mark.parametrize("text", ["null", "[]", '"a string"', "7"])
def test_group_block_is_none_when_metadata_is_not_an_object(tmp_path, text):
    (tmp_path / "metadata.json").write_text(text, encoding="utf-8")

    assert group_block(tmp_path, GROUP) is None


@pytest.mark.parametrize("members", ['"dpc-node-x"', "7", "null", '{"a": 1}'])
def test_group_block_keeps_a_dict_whose_members_is_not_a_list_with_no_members(tmp_path, members):
    (tmp_path / "metadata.json").write_text(
        f'{{"group_id": "{GROUP}", "members": {members}, "version": 4}}', encoding="utf-8")

    assert group_block(tmp_path, GROUP) == {"group_id": GROUP, "members": [], "version": 4}


def test_group_block_reads_a_normal_roster(tmp_path):
    (tmp_path / "metadata.json").write_text(
        json.dumps({"group_id": GROUP, "members": [ME, PEER], "version": 2}), encoding="utf-8")

    assert group_block(tmp_path, GROUP) == {"group_id": GROUP, "members": [ME, PEER], "version": 2}


# -- 11. the index pass with no node id ----------------------------------------------


def test_the_startup_pass_keeps_group_rows_while_this_node_s_id_is_unknown(env_home, monkeypatch):
    from dpc_client_core.managers.agent_manager import DpcAgentManager
    from tests.test_group_knowledge_rows_are_written_into_the_agents_the_group_lists import (
        AGENT as ROWS_AGENT, GROUP as ROWS_GROUP, THIS as ROWS_THIS, OTHER as ROWS_OTHER,
        _commit_file, _keys, _metadata, _run_sync,
    )
    from tests.test_sync_index_defers_embedding_model_load_until_files_change import (
        SpyEmbeddingProvider,
    )

    def provider():
        return SpyEmbeddingProvider(model_name="custom/unknown-16", dim=16, device="cpu")

    root = env_home / "agents" / ROWS_AGENT
    (root / "knowledge").mkdir(parents=True)
    (root / "state" / "memory_index").mkdir(parents=True)
    (env_home / "knowledge").mkdir()
    (env_home / "knowledge" / "shared_commit-0.md").write_text("# Shared\nx\n", encoding="utf-8")
    store = _metadata(env_home, ROWS_GROUP, {ROWS_THIS: [ROWS_AGENT]})
    path = _commit_file(env_home, ROWS_GROUP)
    key = group_key(ROWS_GROUP, path.name)

    _run_sync(root, provider(), monkeypatch)
    assert key in _keys(root)

    with monkeypatch.context() as unknown:
        unknown.setattr(DpcAgentManager, "_this_node_for_group_knowledge", lambda self: None)
        _run_sync(root, provider(), monkeypatch)
        assert key in _keys(root), "the rows went while the node id was unknown"
        _run_sync(root, provider(), monkeypatch)  # and again: still kept
        assert key in _keys(root)

    # The neighbour: the id is known and the agent is no longer in the group's agents map.
    (store / "metadata.json").write_text(json.dumps(
        {"group_id": ROWS_GROUP, "members": [ROWS_THIS, ROWS_OTHER],
         "agents": {ROWS_THIS: ["agent_other"]}}), encoding="utf-8")
    _run_sync(root, provider(), monkeypatch)
    assert key not in _keys(root)


# -- 12. an empty topic's file is found by its id ---------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("topic", ["", "hardware", "ADR-056: Group knowledge"])
async def test_start_group_reindex_finds_the_file_the_writer_made_whatever_the_topic(
        topic, proto_home, monkeypatch):
    _group(proto_home, GROUP)
    manager = _manager(proto_home, monkeypatch)
    commit = _commit(topic=topic)
    assert await manager._apply_commit(commit) is True
    [written] = list(group_knowledge_dir(GROUP).glob("*.md"))
    svc = KnowledgeService.__new__(KnowledgeService)
    svc._reindex_tasks = set()
    seen = []

    async def _capture(group_id, path):
        seen.append((group_id, path))

    monkeypatch.setattr(svc, "_reindex_group_commit_into_agents", _capture)

    svc.start_group_reindex(commit)
    await asyncio.gather(*list(svc._reindex_tasks))

    assert seen == [(GROUP, written)]
    assert seen[0][1].is_file()


# -- 13. COMMIT_SIGNED is relayed by the group it names ------------------------------


def _signed_handler(groups, sessions=None):
    relayed = []

    async def _record(*args, **kwargs):
        return True

    service = SimpleNamespace(
        consensus_manager=SimpleNamespace(record_commit_signature=_record,
                                          sessions=sessions or {}),
        _processed_message_ids=set(),
        group_manager=SimpleNamespace(get_group=lambda gid: groups.get(gid)),
        p2p_manager=SimpleNamespace(node_id=ME),
    )
    handler = CommitSignedHandler(service)

    async def _relay(command, payload, sender, conversation_id):
        relayed.append((command, sender, conversation_id))

    handler._relay_to_group = _relay
    return handler, relayed


def _signed_payload(chat=GROUP):
    payload = {"commit_id": "commit-1", "commit_hash": "h", "node_id": PEER, "signature": "s"}
    if chat is not None:
        payload["conversation_id"] = chat
    return payload


@pytest.mark.asyncio
async def test_commit_signed_naming_a_group_is_relayed_with_no_live_session():
    handler, relayed = _signed_handler({GROUP: SimpleNamespace(members=[ME, PEER, OTHER])})

    await handler.handle(PEER, _signed_payload())

    assert relayed == [("COMMIT_SIGNED", PEER, GROUP)]


@pytest.mark.asyncio
@pytest.mark.parametrize("members", [[ME, OTHER], [PEER, OTHER], []])
async def test_commit_signed_naming_a_group_that_does_not_list_the_sender_and_this_node_relays_nothing(
        members):
    handler, relayed = _signed_handler({GROUP: SimpleNamespace(members=members)})

    await handler.handle(PEER, _signed_payload())

    assert relayed == []


@pytest.mark.asyncio
@pytest.mark.parametrize("chat", [None, GROUP_2, PEER])
async def test_commit_signed_naming_no_known_group_relays_nothing_without_a_session(chat):
    handler, relayed = _signed_handler({GROUP: SimpleNamespace(members=[ME, PEER])})

    await handler.handle(PEER, _signed_payload(chat))

    assert relayed == []


@pytest.mark.asyncio
async def test_the_relay_through_a_live_session_still_works_for_a_sender_naming_no_group():
    session = SimpleNamespace(proposal=SimpleNamespace(conversation_id=GROUP,
                                                       participants=[ME, PEER]))
    handler, relayed = _signed_handler({}, sessions={"p": session})

    await handler.handle(PEER, _signed_payload(None))

    assert relayed == [("COMMIT_SIGNED", PEER, GROUP)]


@pytest.mark.asyncio
async def test_a_repeated_commit_signed_is_relayed_once():
    handler, relayed = _signed_handler({GROUP: SimpleNamespace(members=[ME, PEER])})

    await handler.handle(PEER, _signed_payload())
    await handler.handle(PEER, _signed_payload())

    assert len(relayed) == 1


# -- 14. open_groups when the flag cannot be read -------------------------------------


def _agent_with_flag(world, flag):
    ctx = world.owner()
    agent = ctx._agent
    if isinstance(flag, Exception):
        def _flag(profile):
            raise flag
    else:
        def _flag(profile):
            return flag
    agent._firewall.get_include_group_knowledge = _flag
    return agent


def test_an_owner_turn_opens_no_group_when_the_flag_cannot_be_read(world, caplog):
    agent = _agent_with_flag(world, RuntimeError("rules unreadable"))

    with caplog.at_level(logging.WARNING):
        assert agent.open_groups("ui", PROFILE) == frozenset()
        assert agent.open_groups("telegram_owner", None) == frozenset()

    assert any("include_group_knowledge not readable" in r.getMessage() for r in caplog.records)


def test_a_group_turn_still_opens_its_own_group_when_the_flag_cannot_be_read(world):
    agent = _agent_with_flag(world, RuntimeError("rules unreadable"))

    assert agent.open_groups("group", OPEN_GROUP) == frozenset({OPEN_GROUP})


@pytest.mark.parametrize("flag, expected", [(True, frozenset({OPEN_GROUP})), (False, frozenset())])
def test_an_owner_turn_follows_the_flag_when_it_can_be_read(world, flag, expected):
    agent = _agent_with_flag(world, flag)

    assert agent.open_groups("ui", PROFILE) == expected


# -- A (core). legacy files holding text YAML 1.1 would turn into another type --------


@pytest.mark.asyncio
@pytest.mark.parametrize("topic", ["12345", "Yes", "Topic with # hash", "null", "1e3"])
async def test_a_signature_is_recorded_on_a_legacy_file_and_the_topic_stays_a_string(
        topic, proto_home, monkeypatch):
    _group(proto_home, GROUP)
    manager = _manager(proto_home, monkeypatch)
    commit = _commit(topic=topic)
    assert await manager._apply_commit(commit) is True
    card = next(group_knowledge_dir(GROUP).glob("*.md"))
    quoted = json.dumps(topic)
    text = card.read_text(encoding="utf-8")
    assert f"topic: {quoted}" in text
    card.write_text(text.replace(f"topic: {quoted}", f"topic: {topic}"), encoding="utf-8")
    signer, signature = _signature(commit, proto_home)

    assert await manager.record_commit_signature(
        commit.commit_id, commit.commit_hash, signer, signature, conversation_id=GROUP) is True

    fm = _frontmatter(card)
    assert fm["topic"] == topic and isinstance(fm["topic"], str)
    assert fm["commit_id"] == commit.commit_id
    assert signer in fm["signatures"]


@pytest.mark.asyncio
@pytest.mark.parametrize("digits", [
    "0123456789012345678901234567890123456789012345678901234567890123",
    "9123456789012345678901234567890123456789012345678901234567890123",
])
async def test_a_signature_is_recorded_on_a_legacy_file_with_an_unquoted_all_digit_hash(
        digits, proto_home, monkeypatch):
    from dpc_protocol.commit_integrity import CommitSigner
    _group(proto_home, GROUP)
    manager = _manager(proto_home, monkeypatch)
    commit = _commit()
    assert await manager._apply_commit(commit) is True
    card = next(group_knowledge_dir(GROUP).glob("*.md"))
    lines = [f"commit_hash: {digits}" if ln.startswith("commit_hash:") else ln
             for ln in card.read_text(encoding="utf-8").split("\n")]
    card.write_text("\n".join(lines), encoding="utf-8")
    signer, key = _identity(proto_home / "peers")
    signature = CommitSigner(signer, key).sign_commit(digits)

    assert await manager.record_commit_signature(
        commit.commit_id, digits, signer, signature, conversation_id=GROUP) is True

    fm = _frontmatter(card)
    assert fm["commit_hash"] == digits and isinstance(fm["commit_hash"], str)


# -- B. the channels fill their quota with rows the turn may see ------------------------

from dpc_client_core.dpc_agent import context as context_mod  # noqa: E402
from dpc_client_core.dpc_agent import retrieval as retrieval_mod  # noqa: E402
from dpc_client_core.dpc_agent.active_recall import may_see_row  # noqa: E402
from dpc_client_core.dpc_agent.context import search_visible  # noqa: E402
from dpc_client_core.dpc_agent.index_keys import GROUP_LAYER  # noqa: E402
from dpc_client_core.dpc_agent.indexing_pipeline import document_meta  # noqa: E402
from dpc_client_core.dpc_agent.retrieval.base import TextAddItem  # noqa: E402
from dpc_client_core.dpc_agent.tools.core import memory_search  # noqa: E402

OWN_ROW_MARK = "OWN-ROW-MARK-77a"
CLOSED_ROW_MARK = "CLOSED-ROW-MARK-12f"


def _rows_index(w, closed_rows=10):
    """`closed_rows` rows of a closed group that match the query far better than the one
    row of the turn's own group."""
    backend = retrieval_mod.make_backend_for_agent(w.root, dimensions=8)
    items = []
    for i in range(closed_rows):
        name = f"harbour_commit-c{i:03d}.md"
        text = f"# Harbour {i}\n" + (f"{QUERY} " * 6) + CLOSED_ROW_MARK
        doc, meta = document_meta(group_key(CLOSED_GROUP, name), w.closed_file.parent / name,
                                  text, GROUP_LAYER)
        items.append(TextAddItem(text=doc, meta=meta))
    # Words in over 80% of the rows are dropped from the keyword index as noise: rows
    # without the query's words keep it searchable.
    for i in range(14):
        name = f"filler_commit-f{i:03d}.md"
        doc, meta = document_meta(group_key(CLOSED_GROUP, name), w.closed_file.parent / name,
                                  f"# Filler {i}\ngearbox torque flange {i} spindle", GROUP_LAYER)
        items.append(TextAddItem(text=doc, meta=meta))
    own_text = f"# Harbour own\n{QUERY} {OWN_ROW_MARK}"
    doc, meta = document_meta(group_key(OPEN_GROUP, w.open_file.name), w.open_file,
                              own_text, GROUP_LAYER)
    items.append(TextAddItem(text=doc, meta=meta))
    backend.text.add(items)
    backend.text.save()


def _real_backend(monkeypatch):
    real = retrieval_mod.make_backend_for_agent
    monkeypatch.setattr(retrieval_mod, "make_backend_for_agent",
                        lambda root, **kw: real(root, dimensions=8))


def test_memory_search_finds_the_own_group_s_row_below_ten_rows_of_a_closed_group(
        world, monkeypatch):
    world.close_one()
    _rows_index(world)
    _real_backend(monkeypatch)

    found = memory_search(world.owner(), QUERY, top_k=5)

    assert f"group/{OPEN_GROUP}/" in found, found
    assert "group/" + CLOSED_GROUP not in found


def test_memory_search_neighbour_a_closed_row_is_never_shown_and_an_open_only_index_answers(
        world, monkeypatch):
    world.close_one()
    _rows_index(world, closed_rows=0)
    _real_backend(monkeypatch)

    found = memory_search(world.owner(), QUERY, top_k=5)

    assert f"group/{OPEN_GROUP}/" in found and CLOSED_ROW_MARK not in found


def _candidate_files(results):
    return {(getattr(r, "chunk_meta", None) or r[0]).get("source_file") for r in results}


def test_the_recall_channel_finds_the_own_group_s_row_below_ten_rows_of_a_closed_group(
        world, monkeypatch):
    world.close_one()
    _rows_index(world)
    _real_backend(monkeypatch)
    monkeypatch.setattr(context_mod, "_get_knowledge_graph", lambda root: None)
    own_key = group_key(OPEN_GROUP, world.open_file.name)

    seen = context_mod._recall_candidates(
        world.root, QUERY, "", None,
        visible=lambda meta: may_see_row(meta, frozenset(), frozenset({OPEN_GROUP})))
    unfiltered = context_mod._recall_candidates(world.root, QUERY, "", None)

    assert own_key in _candidate_files(seen)
    assert all(f is None or f.startswith(f"group/{OPEN_GROUP}/") for f in _candidate_files(seen))
    # The control: without the predicate the ten closed rows fill the quota and the own
    # row is cut, so the test would not pass by accident.
    assert own_key not in _candidate_files(unfiltered)


def _rows(n):
    return [({"i": i}, 1.0 - i / 1000) for i in range(n)]


def _recorder(rows):
    calls = []

    def search(n):
        calls.append(n)
        return rows[:n]

    return search, calls


def test_search_visible_widens_four_times_until_k_visible_rows_are_kept():
    search, calls = _recorder(_rows(100))

    kept = search_visible(search, 5, lambda m: m["i"] % 20 == 0)

    assert [m["i"] for m, _ in kept] == [0, 20, 40, 60, 80]
    assert calls == [5, 20, 80, 320]


def test_search_visible_stops_when_the_channel_returned_fewer_than_asked():
    search, calls = _recorder(_rows(12))

    kept = search_visible(search, 5, lambda m: m["i"] == 3)

    assert [m["i"] for m, _ in kept] == [3]
    assert calls == [5, 20]  # 20 asked, 12 returned: exhausted


def test_search_visible_stops_at_the_cap_and_a_smaller_cap_is_honoured():
    search, calls = _recorder(_rows(10_000))
    assert search_visible(search, 5, lambda m: False) == []
    assert calls == [5, 20, 80, 320, 400]

    search, calls = _recorder(_rows(10_000))
    assert search_visible(search, 5, lambda m: False, cap=50) == []
    assert calls == [5, 20, 50]


def test_search_visible_without_a_predicate_searches_once_with_k():
    search, calls = _recorder(_rows(100))

    kept = search_visible(search, 5)

    assert calls == [5] and len(kept) == 5


def test_search_visible_with_everything_visible_searches_once_and_returns_k():
    search, calls = _recorder(_rows(100))

    kept = search_visible(search, 5, lambda m: True)

    assert calls == [5] and [m["i"] for m, _ in kept] == [0, 1, 2, 3, 4]


def test_search_visible_never_returns_more_than_k():
    search, calls = _recorder(_rows(100))

    kept = search_visible(search, 5, lambda m: m["i"] >= 3)

    assert len(kept) == 5 and [m["i"] for m, _ in kept] == [3, 4, 5, 6, 7]


# -- C. the index startup pass when groups cannot all be read ----------------------------


def _three_groups(env_home):
    from tests.test_group_knowledge_rows_are_written_into_the_agents_the_group_lists import (
        AGENT as A, THIS as T, OTHER as O, _commit_file, _metadata,
    )
    root = env_home / "agents" / A
    (root / "knowledge").mkdir(parents=True)
    (root / "state" / "memory_index").mkdir(parents=True)
    (env_home / "knowledge").mkdir()
    (env_home / "knowledge" / "shared_commit-0.md").write_text("# Shared\nx\n", encoding="utf-8")
    ids = ["group-one", "group-two", "group-three"]
    stores, keys = {}, {}
    for gid in ids:
        stores[gid] = _metadata(env_home, gid, {T: [A]})
        keys[gid] = group_key(gid, _commit_file(env_home, gid).name)
    return root, ids, stores, keys, (T, O)


def _spy():
    from tests.test_sync_index_defers_embedding_model_load_until_files_change import (
        SpyEmbeddingProvider,
    )
    return SpyEmbeddingProvider(model_name="custom/unknown-16", dim=16, device="cpu")


def test_an_error_in_the_middle_of_group_collection_keeps_the_rows_already_held(
        env_home, monkeypatch):
    from tests.test_group_knowledge_rows_are_written_into_the_agents_the_group_lists import (
        _keys, _run_sync,
    )
    root, ids, _stores, keys, _ = _three_groups(env_home)
    _run_sync(root, _spy(), monkeypatch)
    assert set(keys.values()) <= _keys(root)
    real = group_knowledge.group_knowledge_files

    def _failing(folder):
        if folder.parent.name == "group-two":
            raise OSError("disk hiccup")
        return real(folder)

    with monkeypatch.context() as broken:
        broken.setattr(group_knowledge, "group_knowledge_files", _failing)
        _run_sync(root, _spy(), monkeypatch)
        assert set(keys.values()) <= _keys(root), "a row went with the half-read pass"

    # The neighbour: the next pass reads everything again and changes nothing.
    _run_sync(root, _spy(), monkeypatch)
    assert set(keys.values()) <= _keys(root)


def test_an_unreadable_group_keeps_its_rows_and_a_readable_one_that_dropped_the_agent_loses_them(
        env_home, monkeypatch):
    from tests.test_group_knowledge_rows_are_written_into_the_agents_the_group_lists import (
        _keys, _run_sync,
    )
    root, ids, stores, keys, (this_node, other) = _three_groups(env_home)
    _run_sync(root, _spy(), monkeypatch)
    assert set(keys.values()) <= _keys(root)

    (stores["group-two"] / "metadata.json").write_text("{ not json", encoding="utf-8")
    (stores["group-three"] / "metadata.json").write_text(json.dumps(
        {"group_id": "group-three", "members": [this_node, other],
         "agents": {this_node: ["agent_other"]}}), encoding="utf-8")
    _run_sync(root, _spy(), monkeypatch)

    held = _keys(root)
    assert keys["group-one"] in held          # read, still listing the agent
    assert keys["group-two"] in held          # unreadable: kept, not taken for deleted
    assert keys["group-three"] not in held    # readable and no longer listing: gone


def test_the_unreadable_group_s_rows_go_once_its_metadata_is_readable_and_drops_the_agent(
        env_home, monkeypatch):
    from tests.test_group_knowledge_rows_are_written_into_the_agents_the_group_lists import (
        _keys, _run_sync,
    )
    root, ids, stores, keys, (this_node, other) = _three_groups(env_home)
    _run_sync(root, _spy(), monkeypatch)
    (stores["group-two"] / "metadata.json").write_text("garbage", encoding="utf-8")
    _run_sync(root, _spy(), monkeypatch)
    assert keys["group-two"] in _keys(root)

    (stores["group-two"] / "metadata.json").write_text(json.dumps(
        {"group_id": "group-two", "members": [this_node, other],
         "agents": {this_node: ["agent_other"]}}), encoding="utf-8")
    _run_sync(root, _spy(), monkeypatch)

    assert keys["group-two"] not in _keys(root) and keys["group-one"] in _keys(root)
