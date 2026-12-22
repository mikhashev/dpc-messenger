"""Tests for P2P disclosure, swapped refusal args, consensus, and remote transcription audits."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from dpc_client_core.managers.offer_answers import OfferAnswers
from dpc_client_core import firewall as firewall_mod
from dpc_client_core.action_ledger import FORBIDDEN_CONTENT_KEYS, ActionLedger
from dpc_client_core.consensus_manager import ConsensusManager
from dpc_client_core.context_coordinator import ContextCoordinator
from dpc_client_core.firewall import ContextFirewall
from dpc_client_core.managers.file_request import FileRequests
from dpc_client_core.managers.file_transfer_manager import (
    FILE_TRANSFER_ALLOW,
    FILE_TRANSFER_ASK,
    FILE_TRANSFER_DENY,
    FileTransferDecision,
)
from dpc_client_core.managers.group_manager import GroupManager
from dpc_client_core.message_handlers.file_offer_handler import FileOfferHandler
from dpc_client_core.message_router import MessageRouter
from dpc_client_core.node_ledger import NodeLedger
from dpc_client_core.p2p_coordinator import P2PCoordinator
from dpc_client_core.skill_coordinator import SkillCoordinator
from dpc_protocol.knowledge_commit import KnowledgeCommitProposal
from dpc_protocol.pcm_core import PersonalContext, Profile

PEER_FULL = "dpc-node-" + "a" * 32
SELF_NODE = "dpc-node-" + "b" * 32


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DPC_HOME", str(tmp_path))
    yield tmp_path


def _rows() -> list[dict]:
    return list(ActionLedger().rows())


def _assert_no_forbidden_keys(rows: list[dict]) -> None:
    for row in rows:
        meta = row.get("meta")
        if isinstance(meta, dict):
            assert not (set(meta.keys()) & FORBIDDEN_CONTENT_KEYS), row


def _make_firewall(tmp_path: Path) -> ContextFirewall:
    rules_path = tmp_path / "privacy_rules.json"
    rules_path.write_text("{}", encoding="utf-8")
    fw = ContextFirewall(rules_path)
    fw.rules = {
        "nodes": {PEER_FULL: {"personal.json:*": "allow"}},
        "groups": {"friends": {"device_context.json:*": "allow"}},
    }
    fw.node_groups = {"friends": [PEER_FULL]}
    fw.transcription_enabled = True
    fw.transcription_allowed_nodes = {PEER_FULL}
    fw.transcription_allowed_groups = set()
    fw.transcription_allowed_models = set()
    return fw


@pytest.mark.asyncio
async def test_refuse_unproved_peer_fixes_swapped_args_and_audits(caplog: pytest.LogCaptureFixture):
    caplog.set_level(logging.WARNING)
    p2p_mgr = SimpleNamespace(
        peers={PEER_FULL: SimpleNamespace(connection_type="relay")},
        send_message_to_peer=AsyncMock(),
    )
    service = SimpleNamespace(
        p2p_manager=p2p_mgr,
        hub_client=None,
        llm_manager=SimpleNamespace(),
    )
    coord = P2PCoordinator(service=service)

    refused = await coord._refuse_unproved_peer(
        PEER_FULL,
        "req-swapped-1",
        door="remote_inference",
        build_response=lambda **k: {"command": "ERR", "payload": k},
    )
    assert refused is True
    assert f"Peer {PEER_FULL} refused for remote_inference:" in caplog.text
    assert "Peer remote_inference refused for" not in caplog.text

    rows = _rows()
    assert len(rows) == 1
    assert rows[0]["surface"] == "p2p"
    assert rows[0]["who"] == PEER_FULL
    assert rows[0]["action"] == "refuse_unproved_remote_inference"
    assert rows[0]["outcome"] == "denied"
    assert rows[0]["reason"] == "identity_unproved"
    _assert_no_forbidden_keys(rows)


@pytest.mark.asyncio
async def test_context_and_device_context_disclosures_record_full_peer_and_rules(tmp_path: Path):
    fw = _make_firewall(tmp_path)
    p2p_mgr = SimpleNamespace(
        local_context=PersonalContext(profile=Profile(name="Mike", description="Test")),
        send_message_to_peer=AsyncMock(),
    )
    service = SimpleNamespace(
        firewall=fw,
        p2p_manager=p2p_mgr,
        device_context={"hardware": {"cpu": "Ryzen"}, "software": {"os": "Windows"}},
    )
    coord = ContextCoordinator(service)

    await coord.handle_context_request(PEER_FULL, "profile", "ctx-req-1")
    await coord.handle_device_context_request(PEER_FULL, "dctx-req-1")

    # Neighbor: unavailable device_context still audits with available=False
    service.device_context = None
    await coord.handle_device_context_request(PEER_FULL, "dctx-req-2")

    rows = _rows()
    assert [(r["action"], r["who"], r["outcome"]) for r in rows] == [
        ("context_disclosure", PEER_FULL, "ok"),
        ("device_context_disclosure", PEER_FULL, "ok"),
        ("device_context_disclosure", PEER_FULL, "ok"),
    ]
    assert f"node:{PEER_FULL}:personal.json:*" in rows[0]["meta"]["rules"]
    assert "group:friends:device_context.json:*" in rows[1]["meta"]["rules"]
    assert rows[1]["meta"]["sections"] == ["hardware", "software"]
    assert rows[2]["meta"]["available"] is False
    _assert_no_forbidden_keys(rows)


@pytest.mark.asyncio
async def test_skill_search_and_skill_request_disclosures_and_denials(tmp_path: Path):
    fw = _make_firewall(tmp_path)
    p2p_mgr = SimpleNamespace(send_message_to_peer=AsyncMock())

    class _SkillStore:
        def list_shareable_skills(self, tags=None):
            return [{"name": "shareable-skill", "description": "Useful"}]

        def load_manifest(self, skill_name: str):
            if skill_name == "shareable-skill":
                return SimpleNamespace(sharing=SimpleNamespace(shareable=True))
            return None

        def load_skill_content(self, skill_name: str):
            return "# Skill Body" if skill_name == "shareable-skill" else None

    mgr = SimpleNamespace(_agent=SimpleNamespace(skill_store=_SkillStore()))
    service = SimpleNamespace(
        firewall=fw,
        p2p_manager=p2p_mgr,
        llm_manager=SimpleNamespace(providers={"dpc_agent": SimpleNamespace(_managers={"a1": mgr})}),
    )
    coord = SkillCoordinator(service)

    await coord.handle_skill_search(PEER_FULL, "s-req-1", tags=["tools"], query="useful")
    await coord.handle_skill_request(PEER_FULL, "s-req-2", "shareable-skill")
    await coord.handle_skill_request(PEER_FULL, "s-req-3", "private-skill")

    rows = _rows()
    assert [(r["action"], r["who"], r["target"], r["outcome"]) for r in rows] == [
        ("skill_search_disclosure", PEER_FULL, "skills_catalog", "ok"),
        ("skill_disclosure", PEER_FULL, "shareable-skill", "ok"),
        ("skill_disclosure", PEER_FULL, "private-skill", "denied"),
    ]
    assert rows[0]["meta"]["rule"] == "skill.sharing.shareable"
    assert rows[1]["meta"]["rule"] == "skill.sharing.shareable"
    assert rows[2]["reason"] == "not_found_or_not_shareable"
    _assert_no_forbidden_keys(rows)


@pytest.mark.asyncio
async def test_file_offer_and_file_request_disclosures_keep_full_node_id(
    caplog: pytest.LogCaptureFixture, tmp_path: Path
):
    caplog.set_level(logging.INFO)
    decisions = iter([
        FileTransferDecision(FILE_TRANSFER_DENY, "Size exceeded", "node"),
        FileTransferDecision(FILE_TRANSFER_ASK, "Confirm", "proved_direct_connection"),
        FileTransferDecision(FILE_TRANSFER_ALLOW, "", "group"),
    ])

    ftm = SimpleNamespace(
        file_requests=None,
        offer_answers=OfferAnswers(),
        active_transfers={},
        _file_transfer_decision=AsyncMock(side_effect=lambda *a, **k: next(decisions)),
        holds_group_file=lambda *a, **k: False,
        offer_file_description=lambda *a, **k: (None, "none", None),
        accept_transfer=AsyncMock(),
        begin_waiting_for_answer=lambda *a, **k: None,
        begin_receiving=lambda *a, **k: None,
        handle_file_offer=AsyncMock(),
    )
    p2p_mgr = SimpleNamespace(send_message_to_peer=AsyncMock())
    svc = SimpleNamespace(
        file_transfer_manager=ftm,
        p2p_manager=p2p_mgr,
        peer_metadata={},
        group_manager=SimpleNamespace(get_group=lambda gid: None),
        local_api=SimpleNamespace(broadcast_event=AsyncMock()),
    )
    handler = FileOfferHandler(svc)

    base_payload = {
        "filename": "notes.txt",
        "size_bytes": 128,
        "hash": "abc123",
        "mime_type": "text/plain",
        "chunk_size": 65536,
    }
    await handler.handle(PEER_FULL, {**base_payload, "transfer_id": "t-deny"})
    await handler.handle(PEER_FULL, {**base_payload, "transfer_id": "t-ask"})
    await handler.handle(PEER_FULL, {**base_payload, "transfer_id": "t-allow", "filename": "allowed.txt"})

    # FILE_REQUEST: disclosure + rate limit neighbor with full node_id in INFO logs
    sample = tmp_path / "shared.txt"
    sample.write_bytes(b"hello")
    req_mgr = FileRequests(
        SimpleNamespace(
            p2p_manager=SimpleNamespace(node_id=SELF_NODE, send_message_to_peer=AsyncMock()),
            send_file=AsyncMock(),
        ),
    )
    req_mgr._too_many = lambda nid: False
    req_mgr._served_attachment = lambda nid, p: (
        {"id": "m1", "sender_node_id": SELF_NODE},
        {"filename": "shared.txt", "type": "file", "hash": "h1"},
        sample,
    )
    req_mgr._same_file_wait = lambda nid, path: None
    req_mgr._bytes_are_the_records = AsyncMock(return_value=True)
    req_mgr._served_description = lambda *a: None
    await req_mgr.handle_request(PEER_FULL, {"request_id": "freq-0001"})

    req_mgr._too_many = lambda nid: True
    await req_mgr.handle_request(PEER_FULL, {"request_id": "freq-0002"})

    assert PEER_FULL in caplog.text
    assert PEER_FULL[:20] + " " not in caplog.text

    rows = _rows()
    assert [(r["action"], r["who"], r["outcome"]) for r in rows] == [
        ("file_offer", PEER_FULL, "denied"),
        ("file_offer", PEER_FULL, "attempt"),
        ("file_offer", PEER_FULL, "ok"),
        ("file_request_disclosure", PEER_FULL, "ok"),
        ("file_request", PEER_FULL, "rate_limited"),
    ]
    assert rows[2]["meta"]["rule"] == "file_transfer.group"
    assert rows[3]["meta"]["rule"] == "direct_conversation"
    _assert_no_forbidden_keys(rows)


@pytest.mark.asyncio
async def test_remote_transcription_writes_node_ledger_and_action_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import base64
    from dpc_client_core.providers import whisper_provider

    fw = _make_firewall(tmp_path)
    p2p_mgr = SimpleNamespace(
        peers={PEER_FULL: SimpleNamespace(connection_type="direct_tls", peer_cert_verified=True)},
        send_message_to_peer=AsyncMock(),
    )
    whisper = SimpleNamespace(model="whisper-small", transcribe=AsyncMock())
    service = SimpleNamespace(
        firewall=fw,
        p2p_manager=p2p_mgr,
        hub_client=None,
        llm_manager=SimpleNamespace(
            providers={"local_whisper": whisper},
            config={"providers": [{"alias": "local_whisper", "type": "local_whisper"}]},
        ),
        conversation_monitors={},
    )
    monkeypatch.setattr(
        whisper_provider, "card_ask", lambda *a, **k: {}
    )
    monkeypatch.setattr(
        whisper_provider,
        "transcribe_with_route",
        AsyncMock(return_value={"text": "ok", "language": "en", "duration": 1.5, "provider": "local_whisper"}),
    )

    coord = P2PCoordinator(service=service)
    await coord.handle_transcription_request(
        PEER_FULL,
        "tr-ok-1",
        base64.b64encode(b"RIFFdata").decode("ascii"),
        "audio/wav",
        provider="local_whisper",
    )

    # Neighbor: denied by firewall
    other_peer = "dpc-node-" + "c" * 32
    p2p_mgr.peers[other_peer] = SimpleNamespace(connection_type="direct_tls", peer_cert_verified=True)
    await coord.handle_transcription_request(
        other_peer,
        "tr-deny-2",
        base64.b64encode(b"RIFFdata").decode("ascii"),
        "audio/wav",
        provider="local_whisper",
    )

    usage_rows = list(NodeLedger().rows())
    assert len(usage_rows) == 1
    assert usage_rows[0]["caller"] == PEER_FULL
    assert usage_rows[0]["caller_kind"] == "peer"
    assert usage_rows[0]["request_id"] == "tr-ok-1"

    act_rows = _rows()
    assert [(r["action"], r["who"], r["outcome"]) for r in act_rows] == [
        ("remote_transcription", PEER_FULL, "ok"),
        ("remote_transcription", other_peer, "denied"),
    ]
    assert act_rows[0]["meta"]["rule"] == "transcription.allowed_nodes"
    assert act_rows[1]["reason"] == "firewall_denied"
    _assert_no_forbidden_keys(act_rows)


@pytest.mark.asyncio
async def test_consensus_group_manager_and_unknown_command_audits(
    caplog: pytest.LogCaptureFixture, tmp_path: Path
):
    caplog.set_level(logging.WARNING)
    # 1. ConsensusManager
    pcm = SimpleNamespace(load_context=lambda: SimpleNamespace(last_commit_id="c0"))
    cm = ConsensusManager(pcm_core=pcm, node_id=SELF_NODE)
    proposal = KnowledgeCommitProposal(
        proposal_id="prop-audit-1",
        conversation_id="conv-1",
        topic="Test",
        summary="Summary",
        participants=[SELF_NODE, PEER_FULL],
    )
    await cm.propose_commit(proposal, AsyncMock())
    await cm.cast_vote("prop-audit-1", "approve", broadcast_func=AsyncMock())

    # 2. GroupManager
    gm = GroupManager(tmp_path, SELF_NODE)
    group = gm.create_group("Studio", "Topic", [SELF_NODE, PEER_FULL])
    gm.set_node_agents(group.group_id, PEER_FULL, ["agent_a"])
    gm.update_topic(group.group_id, "Updated topic")

    # 3. MessageRouter unknown command
    router = MessageRouter()
    assert await router.route_message(PEER_FULL, {"command": "WEIRD_CMD", "payload": {}}) is None
    assert f"Unknown P2P message command: WEIRD_CMD from {PEER_FULL}" in caplog.text

    rows = _rows()
    assert [(r["action"], r["who"], r["outcome"]) for r in rows] == [
        ("propose_commit", SELF_NODE, "ok"),
        ("cast_vote", SELF_NODE, "ok"),
        ("group_set_node_agents", PEER_FULL, "ok"),
        ("group_update_topic", "local", "ok"),
        ("unknown_command", PEER_FULL, "ignored"),
    ]
    assert rows[4]["target"] == "WEIRD_CMD"
    assert rows[4]["reason"] == "unregistered_command"
    _assert_no_forbidden_keys(rows)


@pytest.mark.asyncio
async def test_p2p_denials_collapse_per_peer_and_flush_on_stop(tmp_path: Path):
    import base64
    from dpc_client_core.signing import FILE_REJECTED

    peer_other = "dpc-node-" + "d" * 32

    # 1. MessageRouter: 5 unknown commands from one peer -> 2 rows after flush (repeats=4),
    # plus a separate peer keeps its own rows; also flushes registered FileOfferHandler.
    router = MessageRouter()
    for i in range(5):
        await router.route_message(PEER_FULL, {"command": f"SPAM_{i}", "payload": {}})
    for i in range(2):
        await router.route_message(peer_other, {"command": f"OTHER_{i}", "payload": {}})

    assert len(_rows()) == 2  # one opening row per peer before flush
    flushed = router.flush_denial_collapser()
    assert len(flushed) == 2
    rows = _rows()
    full_rows = [r for r in rows if r["who"] == PEER_FULL and r["action"] == "unknown_command"]
    other_rows = [r for r in rows if r["who"] == peer_other and r["action"] == "unknown_command"]
    assert len(full_rows) == 2
    assert full_rows[1]["meta"]["repeats"] == 4
    assert len(other_rows) == 2
    assert other_rows[1]["meta"]["repeats"] == 1

    # 2. P2PCoordinator: refuse_unproved_* and remote_transcription denied collapse & flush
    fw = _make_firewall(tmp_path)
    p2p_mgr = SimpleNamespace(peers={}, send_message_to_peer=AsyncMock())
    svc = SimpleNamespace(
        firewall=fw,
        p2p_manager=p2p_mgr,
        hub_client=None,
        llm_manager=SimpleNamespace(providers={}, config={}),
        conversation_monitors={},
    )
    coord = P2PCoordinator(service=svc)
    for idx in range(3):
        await coord._refuse_unproved_peer(
            PEER_FULL, f"req-unp-{idx}", door="inference", build_response=lambda **kw: kw
        )
    p2p_mgr.peers[peer_other] = SimpleNamespace(connection_type="direct_tls", peer_cert_verified=True)
    for idx in range(3):
        await coord.handle_transcription_request(
            peer_other, f"req-tr-{idx}", base64.b64encode(b"RIFFdata").decode("ascii"), "audio/wav"
        )
    coord.flush_denial_collapser()
    rows = _rows()
    unp_rows = [r for r in rows if r["action"] == "refuse_unproved_inference"]
    tr_rows = [r for r in rows if r["action"] == "remote_transcription" and r["outcome"] == "denied"]
    assert len(unp_rows) == 2 and unp_rows[1]["meta"]["repeats"] == 2
    assert len(tr_rows) == 2 and tr_rows[1]["meta"]["repeats"] == 2

    # 3. FileRequests: rate_limited collapses & flushes
    req_mgr = FileRequests(
        SimpleNamespace(
            p2p_manager=SimpleNamespace(node_id=SELF_NODE, send_message_to_peer=AsyncMock()),
            send_file=AsyncMock(),
        )
    )
    req_mgr._too_many = lambda nid: True
    for idx in range(4):
        await req_mgr.handle_request(PEER_FULL, {"request_id": f"rl-{idx}"})
    req_mgr.flush_denial_collapser()
    rl_rows = [r for r in _rows() if r["action"] == "file_request" and r["outcome"] == "rate_limited"]
    assert len(rl_rows) == 2 and rl_rows[1]["meta"]["repeats"] == 3

    # 4. FileOfferHandler: firewall-denied & rejected description collapse and flush via router
    ftm = SimpleNamespace(
        file_requests=None,
        active_transfers={},
        _file_transfer_decision=AsyncMock(return_value=FileTransferDecision(FILE_TRANSFER_DENY, "Blocked", "node")),
        _send_file_cancel=AsyncMock(),
        holds_group_file=lambda *a, **k: False,
        offer_file_description=lambda *a, **k: (None, FILE_REJECTED, "bad sig"),
    )
    offer_svc = SimpleNamespace(
        file_transfer_manager=ftm,
        p2p_manager=SimpleNamespace(send_message_to_peer=AsyncMock()),
        peer_metadata={},
        group_manager=SimpleNamespace(get_group=lambda gid: None),
        local_api=SimpleNamespace(broadcast_event=AsyncMock()),
    )
    offer_handler = FileOfferHandler(offer_svc)
    router.register_handler(offer_handler)
    for idx in range(3):
        await offer_handler.handle(
            PEER_FULL,
            {"transfer_id": f"fo-{idx}", "filename": "bad.bin", "size_bytes": 10, "hash": "h", "mime_type": "application/octet-stream", "chunk_size": 64},
        )
    router.flush_denial_collapser()
    fo_rows = [r for r in _rows() if r["action"] == "file_offer" and r["outcome"] == "denied"]
    assert len(fo_rows) == 2 and fo_rows[1]["meta"]["repeats"] == 2
    _assert_no_forbidden_keys(_rows())


@pytest.mark.asyncio
async def test_file_offer_already_received_and_rejected_description():
    from dpc_client_core.signing import FILE_REJECTED

    group_id = "group-1234567890ab"
    group_obj = SimpleNamespace(group_id=group_id, members=[SELF_NODE, PEER_FULL])
    already_held = True

    ftm = SimpleNamespace(
        file_requests=None,
        offer_answers=OfferAnswers(),
        active_transfers={},
        _file_transfer_decision=AsyncMock(return_value=FileTransferDecision(FILE_TRANSFER_ALLOW, "", "group")),
        _send_file_cancel=AsyncMock(),
        holds_group_file=lambda *a, **k: already_held,
        offer_file_description=lambda *a, **k: (None, "none", None),
        accept_transfer=AsyncMock(),
        begin_waiting_for_answer=lambda *a, **k: None,
        begin_receiving=lambda *a, **k: None,
    )
    svc = SimpleNamespace(
        file_transfer_manager=ftm,
        p2p_manager=SimpleNamespace(send_message_to_peer=AsyncMock()),
        peer_metadata={},
        group_manager=SimpleNamespace(get_group=lambda gid: group_obj if gid == group_id else None),
        local_api=SimpleNamespace(broadcast_event=AsyncMock()),
    )
    handler = FileOfferHandler(svc)
    payload = {
        "transfer_id": "t-dup-1",
        "filename": "photo.png",
        "size_bytes": 64,
        "hash": "h123",
        "mime_type": "text/plain",
        "chunk_size": 64,
        "group_id": group_id,
        "message_id": "msg-1",
        "sender_node_id": PEER_FULL,
    }

    # Already received group file -> FILE_CANCEL sent, zero ok rows
    await handler.handle(PEER_FULL, payload)
    ftm._send_file_cancel.assert_awaited_once()
    assert [r for r in _rows() if r["action"] == "file_offer" and r["outcome"] == "ok"] == []

    # Neighbor case: first arrival -> ok row written
    already_held = False
    await handler.handle(PEER_FULL, {**payload, "transfer_id": "t-first-1"})
    ok_rows = [r for r in _rows() if r["action"] == "file_offer" and r["outcome"] == "ok"]
    assert len(ok_rows) == 1
    assert ok_rows[0]["meta"]["rule"] == "file_transfer.group"

    # Rejected signed description -> 0 new ok rows, collapsed denied row with file_description_rejected
    ftm.offer_file_description = lambda *a, **k: (None, FILE_REJECTED, "signature invalid")
    await handler.handle(PEER_FULL, {**payload, "transfer_id": "t-rej-1", "filename": "rej1.txt"})
    await handler.handle(PEER_FULL, {**payload, "transfer_id": "t-rej-2", "filename": "rej2.txt"})
    handler.flush_denial_collapser()

    rows = _rows()
    assert len([r for r in rows if r["action"] == "file_offer" and r["outcome"] == "ok"]) == 1
    rej_rows = [r for r in rows if r["action"] == "file_offer" and r["outcome"] == "denied"]
    assert len(rej_rows) == 2
    assert rej_rows[0]["reason"] == "file_description_rejected"
    assert rej_rows[1]["meta"]["repeats"] == 1
    _assert_no_forbidden_keys(rows)


@pytest.mark.asyncio
async def test_file_offer_audit_tolerates_missing_basis_and_audit_errors(
    monkeypatch: pytest.MonkeyPatch,
):
    ftm = SimpleNamespace(
        file_requests=None,
        active_transfers={},
        _file_transfer_decision=AsyncMock(
            return_value=SimpleNamespace(outcome=FILE_TRANSFER_DENY, reason="blocked")
        ),
    )
    p2p_mgr = SimpleNamespace(send_message_to_peer=AsyncMock())
    svc = SimpleNamespace(
        file_transfer_manager=ftm,
        p2p_manager=p2p_mgr,
        peer_metadata={},
        group_manager=SimpleNamespace(get_group=lambda gid: None),
        local_api=SimpleNamespace(broadcast_event=AsyncMock()),
    )
    handler = FileOfferHandler(svc)
    payload = {
        "transfer_id": "t-nobasis-1",
        "filename": "secret.bin",
        "size_bytes": 32,
        "hash": "h",
        "mime_type": "application/octet-stream",
        "chunk_size": 32,
    }

    # 1. Decision object without `.basis` falls back to "file_transfer" and still sends FILE_CANCEL
    await handler.handle(PEER_FULL, payload)
    assert p2p_mgr.send_message_to_peer.await_count == 1
    rows = _rows()
    assert len(rows) == 1
    assert rows[0]["meta"]["rule"] == "file_transfer"

    # 2. Audit exception never aborts FILE_CANCEL reply to peer
    def _boom(*a, **k):
        raise RuntimeError("disk full")

    monkeypatch.setattr(handler._get_denial_collapser(), "record_and_log", _boom)
    await handler.handle(PEER_FULL, {**payload, "transfer_id": "t-auditerr-2"})
    assert p2p_mgr.send_message_to_peer.await_count == 2
    assert p2p_mgr.send_message_to_peer.await_args.args[1]["command"] == "FILE_CANCEL"
