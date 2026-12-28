"""What a window is told of this node's own voice message, and which switch rules its transcription.

The event of a file delivered one-to-one named no chat, and its record had an id of its own: a
window put the message into whichever chat was open, and held it twice after reading the history.
The auto-transcribe switch of a group is kept under the group's id and was read under the peer's,
so turning it off for a group changed nothing.
"""

from unittest.mock import AsyncMock

import pytest

from dpc_client_core import service as service_mod
from dpc_client_core.p2p_coordinator import P2PCoordinator
from dpc_client_core.service import CoreService
from tests._voice_cascade_helpers import PEER, voice_service
from tests.test_a_file_and_the_words_sent_with_it_are_one_message import _p2p_records, _picked
from tests.test_a_group_file_crosses_a_full_mesh_once import _Network, full_mesh

GROUP = "group-1"
VOICE = {"duration_seconds": 3.5, "codec": "opus"}


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setattr(service_mod, "DPC_HOME_DIR", tmp_path / "home")
    return tmp_path


@pytest.mark.asyncio
@pytest.mark.parametrize("voice", [VOICE, None], ids=["a voice message", "a plain file"])
async def test_the_event_names_the_chat_and_the_record(root, voice):
    net = _Network()
    author, peer = full_mesh(net, root, 2)
    author.service._maybe_transcribe_voice_message = AsyncMock()
    peer.service._maybe_transcribe_voice_message = AsyncMock()

    await author.manager.send_file(node_id=peer.me, file_path=_picked(root, "voice_1.ogg"), voice_metadata=voice)
    await net.settle()
    peer.service.hub_client = None
    for offer in peer.api.named("file_transfer_offered"):  # a small voice message is taken unasked here
        await P2PCoordinator(peer.service).accept_file_transfer(offer["transfer_id"])
    await net.settle()

    (record,) = _p2p_records(author, peer)
    (told,) = author.api.named("new_p2p_message")
    assert told["conversation_id"] == peer.me
    assert told["message_id"] == record["id"]
    assert told["msg_index"] == 1
    assert told["attachments"][0]["type"] == ("voice" if voice else "file")


async def _hear(settings, *, group_id, audio):
    svc = voice_service({}, ["whisper"], bound=0)
    svc._voice_transcription_settings = settings
    svc.transcribe_audio = AsyncMock(return_value={"text": "hello", "provider": "whisper"})
    svc.conversation_monitors = {}
    await CoreService._maybe_transcribe_voice_message(
        svc, transfer_id="t-1", node_id=PEER, file_path=audio, voice_metadata=VOICE,
        is_sender=True, group_id=group_id)
    return "t-1" in svc._voice_transcriptions


@pytest.mark.asyncio
@pytest.mark.parametrize("settings, group_id, heard", [
    ({GROUP: False}, GROUP, False),
    ({PEER: False}, GROUP, True),
    ({GROUP: False}, None, True),
    ({PEER: False}, None, False),
    ({}, GROUP, True),
])
async def test_a_chats_own_switch_rules_its_voice_messages(tmp_path, monkeypatch, settings, group_id, heard):
    monkeypatch.setattr(service_mod, "settle_parked_transcriptions", AsyncMock())
    audio = tmp_path / "voice_1.ogg"
    audio.write_bytes(b"OggS")
    assert await _hear(settings, group_id=group_id, audio=audio) is heard
