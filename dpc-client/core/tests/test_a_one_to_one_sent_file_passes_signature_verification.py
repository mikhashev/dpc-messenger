"""One-to-one sent file records carry the sender's identity and verify on sync.

Every record `ConversationMonitor.add_message` signs carries the local node's
`signer_node_id`, and `ConversationMonitor._verify_message` refuses any record
where `signer_node_id != sender_node_id` as `signer_mismatch`. Both 1:1
sender-side branches in `FileCompleteHandler` previously omitted
`sender_node_id` and `timestamp`, breaking sync with every peer.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from dpc_client_core.conversation_monitor import ConversationMonitor
from dpc_client_core.message_handlers.file_complete_handler import FileCompleteHandler
from dpc_client_core.service import CoreService
from dpc_protocol.commit_integrity import CommitSigner


def _real_monitor(tmp_path, cid: str, local_node_id: str) -> ConversationMonitor:
    m = ConversationMonitor(
        conversation_id=cid,
        participants=[{"node_id": local_node_id, "name": "Sender", "context": "local"}],
        llm_manager=None,
    )
    m._get_history_path = lambda: tmp_path / cid / "history.json"
    return m


@pytest.mark.asyncio
@pytest.mark.parametrize("with_own_description", [False, True])
async def test_a_one_to_one_sent_file_carries_sender_node_id_and_verifies_on_sync(
    tmp_path, signing_identity, monkeypatch, with_own_description
):
    sender_id = signing_identity.node_id
    peer_id = "dpc-node-" + "b" * 32

    monkeypatch.setattr(ConversationMonitor, "persist_history", property(lambda self: True))
    public_key = signing_identity.private_key.public_key()
    monkeypatch.setattr(
        CommitSigner,
        "verify_signature",
        staticmethod(lambda _node_id, h, s: CommitSigner.verify_with_public_key(public_key, h, s)),
    )

    sender_monitor = _real_monitor(tmp_path / "sender", peer_id, sender_id)

    transfer_id = "xfer-1to1-" + ("desc" if with_own_description else "plain")
    desc_msg_id = "msg-own-desc-1" if with_own_description else None
    own_description = (
        {"sender_node_id": sender_id, "message_id": desc_msg_id, "description": "track notes"}
        if with_own_description
        else None
    )

    transfer = SimpleNamespace(
        filename="song.mp3",
        size_bytes=2048,
        hash="a" * 64,
        mime_type="audio/mpeg",
        direction="upload",
        group_id=None,
        group_relay=False,
        request_id=None,
        image_metadata=None,
        voice_metadata=None,
        save_to_disk=True,
        file_path=None,
        text="listen to this" if with_own_description else "",
        file_description=own_description,
        message_id=None,
        reply_to_message_id=None,
    )

    ftm = SimpleNamespace(
        active_transfers={transfer_id: transfer},
        handle_file_complete=AsyncMock(return_value=None),
    )
    local_api = SimpleNamespace(broadcast_event=AsyncMock(return_value=None))
    p2p_manager = SimpleNamespace(node_id=sender_id)
    service = SimpleNamespace(
        file_transfer_manager=ftm,
        local_api=local_api,
        p2p_manager=p2p_manager,
        _get_or_create_conversation_monitor=lambda cid: sender_monitor if cid == peer_id else None,
        _maybe_transcribe_voice_message=AsyncMock(return_value=None),
    )

    await FileCompleteHandler(service).handle(peer_id, {"transfer_id": transfer_id, "hash": transfer.hash})

    assert len(sender_monitor.message_history) == 1
    rec = sender_monitor.message_history[0]
    assert rec["sender_node_id"] == sender_id
    assert rec["signer_node_id"] == sender_id
    assert isinstance(rec.get("timestamp"), str) and rec["timestamp"]
    if with_own_description:
        assert rec["id"] == desc_msg_id
        assert rec["content"] == "listen to this"
        assert rec["attachments"][0]["file_description"] == own_description
    else:
        assert rec["content"].startswith("Sent file: song.mp3")

    # Sync the 1:1 record from sender to peer (keyed by sender_id on peer side, local peer_id participant)
    peer_monitor = _real_monitor(tmp_path / "peer", sender_id, peer_id)
    added = peer_monitor.merge_history(sender_monitor.export_history())

    assert added == 1
    assert peer_monitor.last_merge_rejected == []
    assert peer_monitor.message_history[0]["verification"] == "verified"


def test_ai_chat_image_exchange_user_turn_stamps_sender_node_id(tmp_path):
    conv_id = "ai_chat_test_1"
    conv_dir = tmp_path / conv_id
    conv_dir.mkdir(parents=True, exist_ok=True)
    ai_monitor = ConversationMonitor(conversation_id=conv_id, participants=[], llm_manager=None)
    ai_monitor._get_conversation_dir = lambda: conv_dir
    ai_monitor._get_history_path = lambda: conv_dir / "history.json"
    img = tmp_path / "missing.png"
    img.write_bytes(b"PNG")
    svc = CoreService.__new__(CoreService)
    svc.p2p_manager = SimpleNamespace(node_id="dpc-node-" + "1" * 32)
    CoreService._record_ai_chat_image_exchange(
        svc,
        ai_monitor,
        query="what is this?",
        response_metadata={"response": "a cat", "model": "vision-model"},
        tmp_path=img,
        filename="img.png",
        mime_type="image/png",
        size_bytes=3,
        dimensions={"width": 10, "height": 10},
    )
    assert ai_monitor.message_history[0]["role"] == "user"
    assert ai_monitor.message_history[0]["sender_node_id"] == "dpc-node-" + "1" * 32
