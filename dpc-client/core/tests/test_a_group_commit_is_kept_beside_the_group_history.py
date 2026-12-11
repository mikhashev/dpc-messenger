"""A knowledge commit approved in a group is written beside the group's history (ADR-056).

Until this change every commit went to ~/.dpc/knowledge with a Topic and a commit_history
entry in personal.json, and took its parent from personal.json, so one group's commit
became another group's parent and nothing in the file said which chat it came from.
Slice A, the write path: the folder, the chain, the version, idempotency, the frontmatter
keys, COMMIT_SIGNED's conversation_id, the apply roster check and the integrity check.
"""

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from dpc_client_core.consensus_manager import (
    ConsensusManager,
    group_knowledge_dir,
    newest_commit_id,
)
from dpc_client_core.knowledge_service import KnowledgeService
from dpc_client_core.message_handlers.knowledge_handler import (
    ApplyKnowledgeCommitHandler,
    CommitSignedHandler,
)
from dpc_protocol.commit_integrity import compute_canonical_json, compute_commit_hash
from dpc_protocol.crypto import generate_node_id
from dpc_protocol.knowledge_commit import (
    CommitProvenance,
    KnowledgeCommit,
    KnowledgeCommitProposal,
)
from dpc_protocol.markdown_manager import MarkdownKnowledgeManager
from dpc_protocol.pcm_core import KnowledgeEntry, KnowledgeSource, PCMCore

ME = "dpc-node-" + "a" * 32
PEER = "dpc-node-" + "b" * 32
OTHER = "dpc-node-" + "c" * 32
GROUP = "group-0a52389f2bb6"
GROUP_2 = "group-77e1c0d4a9f3"


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A DPC home of our own: knowledge, conversations, peers and the key all under it."""
    import dpc_protocol.commit_integrity as integrity
    import dpc_protocol.crypto as crypto
    import dpc_protocol.markdown_manager as markdown

    monkeypatch.setattr(integrity, "DPC_HOME_DIR", tmp_path)
    monkeypatch.setattr(markdown, "DPC_HOME_DIR", tmp_path)
    monkeypatch.setattr(crypto, "DPC_HOME_DIR", tmp_path)
    return tmp_path


def _group(home, group_id, members=(ME, PEER), version=3, name=None):
    folder = home / "conversations" / (f"{group_id}-{name}" if name else group_id)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "metadata.json").write_text(json.dumps({
        "group_id": group_id, "name": name or "Team", "members": list(members),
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
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=365))
            .sign(private_key=key, algorithm=hashes.SHA256()))
    peers_dir.mkdir(parents=True, exist_ok=True)
    (peers_dir / f"{node_id}.crt").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return node_id, key


# --- Decision 1 and 2: where, and not in personal.json ------------------------

@pytest.mark.asyncio
async def test_a_group_commit_lands_in_the_group_folder_and_leaves_personal_json_and_the_knowledge_folder_alone(
        home, monkeypatch):
    folder = _group(home, GROUP, name="dpc-project")
    manager = _manager(home, monkeypatch)
    before = (home / "personal.json").read_bytes()
    commit = _commit()

    assert await manager._apply_commit(commit) is True

    [card] = list((folder / "knowledge").glob("*.md"))
    assert card.name == f"hardware_{commit.commit_id}.md"
    assert (home / "personal.json").read_bytes() == before
    assert not (home / "knowledge").exists()
    fm = _frontmatter(card)
    assert fm["conversation_id"] == GROUP
    assert fm["group"] == {"group_id": GROUP, "members": [ME, PEER], "version": 3}
    assert fm["version"] == 1
    assert not fm["parent_commit"]


@pytest.mark.asyncio
@pytest.mark.parametrize("chat", [PEER, "local_ai", "agent_001", "telegram-42"])
async def test_a_commit_of_any_other_chat_still_lands_in_the_knowledge_folder(chat, home, monkeypatch):
    manager = _manager(home, monkeypatch)
    commit = _commit(chat)

    assert await manager._apply_commit(commit) is True

    [card] = list((home / "knowledge").glob("*.md"))
    fm = _frontmatter(card)
    assert fm["conversation_id"] == chat
    assert "group" not in fm
    assert [e["commit_id"] for e in manager.pcm_core.load_context().commit_history] == [commit.commit_id]
    assert not (home / "conversations").exists()


@pytest.mark.asyncio
async def test_two_groups_each_keep_their_own_chain(home, monkeypatch):
    _group(home, GROUP)
    _group(home, GROUP_2)
    manager = _manager(home, monkeypatch)
    context = manager.pcm_core.load_context()
    context.last_commit_id = "commit-00000000personal"
    manager.pcm_core.save_context(context)

    first = _commit(GROUP)
    assert await manager._apply_commit(first) is True

    proposals = {}
    try:
        for chat in (GROUP, GROUP_2):
            proposals[chat] = KnowledgeCommitProposal(
                proposal_id=f"proposal-{chat}", conversation_id=chat, topic="t", summary="s",
                entries=[KnowledgeEntry(content="a fact", tags=["x"])],
                participants=[ME, PEER], proposed_by=ME)
            await manager.propose_commit(proposals[chat], AsyncMock())
    finally:
        for task in asyncio.all_tasks() - {asyncio.current_task()}:
            task.cancel()

    assert proposals[GROUP].parent_commit_id == first.commit_id
    assert proposals[GROUP_2].parent_commit_id is None  # not GROUP's, not personal.json's

    second = _commit(GROUP_2, content="other group", parent=proposals[GROUP_2].parent_commit_id)
    third = _commit(GROUP, content="same group", parent=proposals[GROUP].parent_commit_id,
                    timestamp="2026-12-08T11:00:00+00:00")
    assert await manager._apply_commit(second) is True
    assert await manager._apply_commit(third) is True
    assert newest_commit_id(group_knowledge_dir(GROUP)) == third.commit_id
    assert newest_commit_id(group_knowledge_dir(GROUP_2)) == second.commit_id
    card = next(group_knowledge_dir(GROUP).glob(f"*_{third.commit_id}.md"))
    assert _frontmatter(card)["parent_commit"] == first.commit_id


@pytest.mark.asyncio
async def test_a_second_commit_of_the_same_topic_in_a_group_gets_version_two(home, monkeypatch):
    _group(home, GROUP)
    _group(home, GROUP_2)
    manager = _manager(home, monkeypatch)

    one = _commit(GROUP, content="first")
    two = _commit(GROUP, content="second", timestamp="2026-12-08T11:00:00+00:00")
    other_topic = _commit(GROUP, topic="software", content="third")
    other_group = _commit(GROUP_2, content="elsewhere")
    for c in (one, two, other_topic, other_group):
        assert await manager._apply_commit(c) is True

    def version(chat, c):
        return _frontmatter(next(group_knowledge_dir(chat).glob(f"*_{c.commit_id}.md")))["version"]

    assert version(GROUP, one) == 1
    assert version(GROUP, two) == 2
    assert version(GROUP, other_topic) == 1
    assert version(GROUP_2, other_group) == 1


def _write_card(folder, topic, commit_id, timestamp):
    MarkdownKnowledgeManager(folder).write_markdown_with_frontmatter(
        folder / f"{topic}_{commit_id}.md",
        {"topic": topic, "commit_id": commit_id, "parent_commit": "", "timestamp": timestamp,
         "version": 1, "group": {"group_id": GROUP, "members": [ME], "version": 9}},
        "## Overview\n\nx\n",
    )


@pytest.mark.parametrize("later_format", ["2026-12-08T10:00:00+00:00", "2026-12-08 10:00:00+00:00"])
def test_a_timestamp_tie_is_decided_by_commit_id(home, later_format):
    folder = home / "conversations" / GROUP / "knowledge"
    # File names sort the other way round, so the listing order cannot decide.
    _write_card(folder, "z_topic", "commit-aaaaaaaaaaaaaaaa", "2026-12-08T10:00:00+00:00")
    _write_card(folder, "a_topic", "commit-bbbbbbbbbbbbbbbb", later_format)

    assert newest_commit_id(folder) == "commit-bbbbbbbbbbbbbbbb"


def test_a_later_timestamp_wins_over_a_larger_commit_id(home):
    folder = home / "conversations" / GROUP / "knowledge"
    _write_card(folder, "t", "commit-ffffffffffffffff", "2026-12-08T10:00:00+00:00")
    _write_card(folder, "t", "commit-0000000000000000", "2026-12-08 10:00:01+00:00")

    assert newest_commit_id(folder) == "commit-0000000000000000"


# --- the unsafe id -----------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("chat", ["group-../../escaped", "group-a\\b", "group-x.", "group-x/y"])
async def test_an_unsafe_group_id_writes_no_file_anywhere(chat, home, monkeypatch, caplog):
    manager = _manager(home, monkeypatch)
    before = (home / "personal.json").read_bytes()

    with caplog.at_level(logging.WARNING, logger="dpc_client_core.consensus_manager"):
        assert await manager._apply_commit(_commit(chat)) is False

    assert list(home.rglob("*_commit-*.md")) == []
    assert not (home.parent / "escaped").exists()
    assert (home / "personal.json").read_bytes() == before
    manager.on_commit_apply_failed.assert_awaited_once()
    warnings = [r for r in caplog.records
                if r.levelname == "WARNING" and r.name == "dpc_client_core.consensus_manager"]
    assert len(warnings) == 1 and "unsafe" in warnings[0].getMessage()


# --- Decision 3: the frontmatter keys survive a colleague's signature --------------

@pytest.mark.asyncio
async def test_conversation_id_and_group_survive_record_commit_signature(home, monkeypatch):
    _group(home, GROUP)
    manager = _manager(home, monkeypatch)
    commit = _commit()
    assert await manager._apply_commit(commit) is True
    card = next(group_knowledge_dir(GROUP).glob("*.md"))
    before = _frontmatter(card)

    signer, key = _identity(home / "peers")
    from dpc_protocol.commit_integrity import CommitSigner
    signature = CommitSigner(signer, key).sign_commit(commit.commit_hash)
    assert await manager.record_commit_signature(
        commit.commit_id, commit.commit_hash, signer, signature, conversation_id=GROUP) is True

    after = _frontmatter(card)
    assert after["conversation_id"] == GROUP
    assert after["group"] == before["group"] == {"group_id": GROUP, "members": [ME, PEER], "version": 3}
    assert after["version"] == 1  # the topic's, not the roster's
    assert set(after["signatures"]) == {ME, signer}
    assert not after["parent_commit"]  # an empty parent is not re-rendered as "None"


@pytest.mark.asyncio
async def test_commit_signed_without_conversation_id_still_records_for_an_l6_commit(home, monkeypatch):
    manager = _manager(home, monkeypatch)
    commit = _commit(PEER)
    assert await manager._apply_commit(commit) is True

    signer, key = _identity(home / "peers")
    from dpc_protocol.commit_integrity import CommitSigner
    signature = CommitSigner(signer, key).sign_commit(commit.commit_hash)
    assert await manager.record_commit_signature(
        commit.commit_id, commit.commit_hash, signer, signature) is True

    after = _frontmatter(next((home / "knowledge").glob("*.md")))
    assert signer in after["signatures"]
    assert after["conversation_id"] == PEER


@pytest.mark.asyncio
async def test_a_group_commit_signed_without_conversation_id_is_not_found_in_the_knowledge_folder(
        home, monkeypatch):
    """What an older peer's COMMIT_SIGNED does for a group commit: nothing, and no stray file."""
    _group(home, GROUP)
    manager = _manager(home, monkeypatch)
    commit = _commit()
    assert await manager._apply_commit(commit) is True
    signer, key = _identity(home / "peers")
    from dpc_protocol.commit_integrity import CommitSigner
    signature = CommitSigner(signer, key).sign_commit(commit.commit_hash)

    assert await manager.record_commit_signature(
        commit.commit_id, commit.commit_hash, signer, signature) is False
    assert signer not in _frontmatter(next(group_knowledge_dir(GROUP).glob("*.md")))["signatures"]


@pytest.mark.asyncio
async def test_a_lost_signature_from_an_older_node_is_a_warning_and_a_named_group_miss_is_not(
        home, monkeypatch, caplog):
    """Mike's call 2026-12-09 (Q2 A): the owner is told a node needs updating."""
    _group(home, GROUP)
    manager = _manager(home, monkeypatch)
    commit = _commit()
    assert await manager._apply_commit(commit) is True
    signer, key = _identity(home / "peers")
    from dpc_protocol.commit_integrity import CommitSigner
    signature = CommitSigner(signer, key).sign_commit(commit.commit_hash)
    with caplog.at_level(logging.DEBUG, logger="dpc_client_core.consensus_manager"):
        await manager.record_commit_signature(commit.commit_id, commit.commit_hash, signer, signature)
    warned = [r for r in caplog.records if r.levelno == logging.WARNING and "names no chat" in r.getMessage()]
    assert len(warned) == 1 and "update every node of the group" in warned[0].getMessage()
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger="dpc_client_core.consensus_manager"):
        await manager.record_commit_signature("commit-ffffffffffffffff", commit.commit_hash,
                                              signer, signature, conversation_id=GROUP)
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.asyncio
@pytest.mark.parametrize("sent, passed", [(GROUP, GROUP), (None, None), (12, None)])
async def test_the_commit_signed_handler_passes_the_conversation_id_on(sent, passed):
    calls = []

    async def _record(*args, **kwargs):
        calls.append(kwargs.get("conversation_id"))
        return True

    service = SimpleNamespace(
        consensus_manager=SimpleNamespace(record_commit_signature=_record, sessions={}),
        _processed_message_ids=set(),
    )
    payload = {"commit_id": "commit-1", "commit_hash": "h", "node_id": PEER, "signature": "s"}
    if sent is not None:
        payload["conversation_id"] = sent

    await CommitSignedHandler(service).handle(PEER, payload)

    assert calls == [passed]


@pytest.mark.asyncio
@pytest.mark.parametrize("chat, carried", [(GROUP, True), (None, False)])
async def test_commit_signed_carries_the_conversation_id(chat, carried, home):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    (home / "node.key").write_bytes(key.private_bytes(
        encoding=serialization.Encoding.PEM, format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption()))
    sent = []

    async def _send(peer, message):
        sent.append((peer, message))

    svc = SimpleNamespace(dpc_home_dir=home,
                          p2p_manager=SimpleNamespace(node_id=ME, send_message_to_peer=_send))
    commit = _commit(chat)
    commit.compute_hash()

    await KnowledgeService._on_commit_signed(svc, commit)

    [(peer, message)] = sent
    assert peer == PEER and message["command"] == "COMMIT_SIGNED"
    assert ("conversation_id" in message["payload"]) is carried
    if carried:
        assert message["payload"]["conversation_id"] == GROUP


# --- the integrity check ----------------------------------------------------

@pytest.mark.asyncio
async def test_verify_markdown_integrity_passes_check_5_for_a_group_child_of_a_group_parent(
        home, monkeypatch):
    from dpc_protocol.commit_integrity import verify_markdown_integrity
    _group(home, GROUP)
    manager = _manager(home, monkeypatch)
    parent = _commit()
    assert await manager._apply_commit(parent) is True
    child = _commit(content="child", parent=parent.commit_id, timestamp="2026-12-08T11:00:00+00:00")
    assert await manager._apply_commit(child) is True
    folder = group_knowledge_dir(GROUP)
    card = next(folder.glob(f"*_{child.commit_id}.md"))

    in_group = verify_markdown_integrity(card, folder)
    in_knowledge = verify_markdown_integrity(card, home / "knowledge")

    assert not [w for w in in_group["warnings"] if w["type"] == "missing_parent"]
    assert in_group["content_hash_valid"] and in_group["commit_hash_valid"]
    # The neighbour: the folder decides, so the old call would have reported it missing.
    assert [w["type"] for w in in_knowledge["warnings"]].count("missing_parent") == 1


@pytest.mark.asyncio
async def test_the_startup_integrity_check_reads_each_group_folder_on_its_own(home, monkeypatch, caplog):
    import dpc_protocol.commit_integrity as integrity
    from dpc_client_core.service import CoreService
    _group(home, GROUP)
    _group(home, GROUP_2)
    manager = _manager(home, monkeypatch)
    for c in (_commit(), _commit(GROUP_2, content="other"), _commit(PEER, content="mine")):
        assert await manager._apply_commit(c) is True
    # Neighbours that are not a group's knowledge: a retired copy, a merged one, a 1:1 store.
    for name in (f"{GROUP}.retired-20261208", f"{GROUP}.merged-20261208", PEER):
        _write_card(home / "conversations" / name / "knowledge", "t", "commit-1111111111111111",
                    "2026-12-08T10:00:00+00:00")
    real = integrity.verify_markdown_integrity
    seen = []

    def _recording(path, knowledge_dir=None, **kwargs):
        seen.append((path.parent, knowledge_dir))
        return real(path, knowledge_dir, **kwargs)

    monkeypatch.setattr(integrity, "verify_markdown_integrity", _recording)
    fake = SimpleNamespace(pcm_core=manager.pcm_core,
                           local_api=SimpleNamespace(broadcast_event=AsyncMock()))

    with caplog.at_level(logging.INFO, logger="dpc_client_core.service"):
        await CoreService._startup_integrity_check(fake)

    assert all(parent == folder for parent, folder in seen)
    assert sorted({str(folder.relative_to(home)) for _, folder in seen}) == sorted([
        "knowledge",
        str((home / "conversations" / GROUP / "knowledge").relative_to(home)),
        str((home / "conversations" / GROUP_2 / "knowledge").relative_to(home)),
    ])
    assert f"conversations/{GROUP}/knowledge: 1 commits, 1 verified" in caplog.text
    assert f"conversations/{GROUP_2}/knowledge: 1 commits, 1 verified" in caplog.text


# --- the hash ---------------------------------------------------------------

def test_compute_commit_hash_is_unchanged_by_the_new_frontmatter_keys():
    commit = _commit(parent="commit-0123456789abcdef")
    pinned = compute_commit_hash(commit)
    canonical = compute_canonical_json(commit)

    commit.conversation_id = GROUP_2
    assert compute_commit_hash(commit) == pinned
    assert "conversation_id" not in canonical and '"group"' not in canonical
    # What commit_integrity at ce39a360 (before ADR-056) computes for the same commit.
    assert pinned == "4f1fd8c9fd91bf472f6c33369eb0381c4084175d23c9187723a3f786d067f47e"
    commit.topic = "software"  # the control: content still moves it
    assert compute_commit_hash(commit) != pinned


# --- APPLY_KNOWLEDGE_COMMIT -------------------------------------------------

@pytest.fixture
def every_commit_verifies(monkeypatch):
    monkeypatch.setattr(KnowledgeCommit, "verify_provenance",
                        lambda self, peers_dir=None: CommitProvenance("verified", "test"))


def _apply_handler(rosters):
    applied, acked = [], []

    async def _apply(commit, origin="local", judged_here=True):
        applied.append(commit.commit_id)
        return True

    async def _ack(commit):
        acked.append(commit.commit_id)

    def _roster(conversation_id, sender):
        members = rosters.get(conversation_id)
        return list(members) if members and ME in members and sender in members else None

    service = SimpleNamespace(
        consensus_manager=SimpleNamespace(_apply_commit=_apply, peer_proposal_roster=_roster,
                                          on_commit_ack=_ack),
        knowledge_service=SimpleNamespace(judged_proposal=lambda proposal_id, conversation_id=None: True),
        pcm_core=SimpleNamespace(load_context=lambda: SimpleNamespace(commit_history=[])),
        pending_certificate_requests=set(),
        p2p_manager=SimpleNamespace(node_id=ME, peers={PEER: object()},
                                    send_message_to_peer=AsyncMock()),
    )
    return ApplyKnowledgeCommitHandler(service), applied, acked


def _hashed(chat=GROUP, participants=(ME, PEER)):
    commit = _commit(chat, participants=participants)
    commit.compute_hash()
    return commit


@pytest.mark.asyncio
async def test_a_second_apply_of_the_same_group_commit_is_not_written_again(home, every_commit_verifies):
    commit = _hashed()
    _write_card(home / "conversations" / GROUP / "knowledge", "hardware", commit.commit_id,
                commit.timestamp)
    handler, applied, acked = _apply_handler({GROUP: [ME, PEER]})

    await handler.handle(PEER, commit.to_dict())

    assert applied == []
    assert acked == [commit.commit_id]


@pytest.mark.asyncio
async def test_a_file_of_the_same_commit_in_another_group_does_not_count_as_applied(
        home, every_commit_verifies):
    commit = _hashed()
    _write_card(home / "conversations" / GROUP_2 / "knowledge", "hardware", commit.commit_id,
                commit.timestamp)
    _write_card(home / "knowledge", "hardware", commit.commit_id, commit.timestamp)
    handler, applied, acked = _apply_handler({GROUP: [ME, PEER]})

    await handler.handle(PEER, commit.to_dict())

    assert applied == [commit.commit_id]
    assert acked == []


@pytest.mark.asyncio
@pytest.mark.parametrize("participants, refused", [
    ((ME, PEER, OTHER), True),   # another group's roster, filed under GROUP
    ((ME, PEER), False),
    ((PEER, ME), False),         # the same roster in another order
])
async def test_an_apply_naming_a_group_whose_roster_does_not_match_is_refused(
        participants, refused, home, every_commit_verifies, caplog):
    handler, applied, _acked = _apply_handler({GROUP: [ME, PEER], GROUP_2: [ME, PEER, OTHER]})
    commit = _hashed(GROUP, participants)

    with caplog.at_level(logging.WARNING):
        await handler.handle(PEER, commit.to_dict())

    assert (applied == []) is refused
    assert any("roster" in r.getMessage() and GROUP in r.getMessage()
               for r in caplog.records if r.levelname == "WARNING") is refused


# --- the service callbacks -------------------------------------------------

def _service_for_callbacks(home):
    monitor = SimpleNamespace(message_buffer=["m1", "m2"], knowledge_score=0.8)
    local_api = SimpleNamespace(broadcast_event=AsyncMock())
    svc = SimpleNamespace(
        local_api=local_api,
        pcm_core=SimpleNamespace(load_context=lambda: "ctx"),
        p2p_manager=SimpleNamespace(local_context=None),
        _get_or_create_conversation_monitor=lambda cid: monitor,
        _compute_context_hash=lambda: "hash",
        _broadcast_context_updated_to_peers=AsyncMock(),
        pending_results={},
        _get_agent_telegram_bridge=lambda cid: None,
        _start_reindex=lambda markdown_file, commit_id: svc.reindexed.append(markdown_file),
        reindexed=[],
        start_group_reindex=lambda commit: svc.group_reindexed.append(commit.commit_id),
        group_reindexed=[],
    )
    return svc, monitor, local_api


@pytest.mark.asyncio
@pytest.mark.parametrize("chat", [GROUP, PEER])
async def test_a_group_commit_resets_the_buffer_and_announces_no_personal_context(chat, home):
    svc, monitor, local_api = _service_for_callbacks(home)

    await KnowledgeService._on_commit_applied(svc, _commit(chat))

    assert monitor.message_buffer == [] and monitor.knowledge_score == 0.0
    events = [c.args[0] for c in local_api.broadcast_event.await_args_list]
    if chat == GROUP:
        svc._broadcast_context_updated_to_peers.assert_not_awaited()
        assert "personal_context_updated" not in events
        assert svc.p2p_manager.local_context is None
    else:
        svc._broadcast_context_updated_to_peers.assert_awaited_once()
        assert "personal_context_updated" in events


@pytest.mark.asyncio
@pytest.mark.parametrize("chat", [GROUP, PEER])
async def test_the_approved_event_names_the_chat_and_a_group_commit_is_indexed_as_its_group_not_l6(chat, home):
    _group(home, GROUP)
    svc, _monitor, local_api = _service_for_callbacks(home)
    commit = _hashed(chat)
    commit.proposal_id = "proposal-1"

    await KnowledgeService._on_commit_approved(svc, commit)

    [(event, data)] = [c.args for c in local_api.broadcast_event.await_args_list]
    assert event == "knowledge_commit_approved" and data["conversation_id"] == chat
    markdown_file = svc.pending_results["proposal-1"]["markdown_file"]
    if chat == GROUP:
        assert markdown_file == f"conversations/{GROUP}/knowledge/hardware_{commit.commit_id}.md"
        assert svc.reindexed == []
        # ADR-056 slice B: indexed into the group's agents under its own key.
        assert svc.group_reindexed == [commit.commit_id]
    else:
        assert markdown_file == f"knowledge/hardware_{commit.commit_id}.md"
        assert svc.reindexed == [markdown_file]
        assert svc.group_reindexed == []
