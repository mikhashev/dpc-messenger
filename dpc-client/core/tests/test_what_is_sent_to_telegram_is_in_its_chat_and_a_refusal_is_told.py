"""A message sent to Telegram stays in its chat's history, and one that cannot be sent is refused in words.

`send_to_telegram` answered success with no bot running or a chat not allowed, and kept
nothing of what it sent: after a reload the person's own half of the chat was gone.
"""
import base64
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from dpc_client_core import ai_chats, telegram_service
from dpc_client_core.conversation_monitor import ConversationMonitor
from dpc_client_core.coordinators.telegram_coordinator import TelegramBridge
from dpc_client_core.knowledge_service import KnowledgeService
from dpc_client_core.managers.telegram_manager import TelegramBotManager
from dpc_client_core.telegram_service import TelegramService

CHAT_ID = "429727247"
CHAT = f"telegram-{CHAT_ID}"
ME = "dpc-node-" + "a" * 32
PEER = "dpc-node-" + "b" * 32


@pytest.fixture
def node(tmp_path, monkeypatch):
    monkeypatch.setenv("DPC_HOME", str(tmp_path))
    core = MagicMock()
    core.settings.get.side_effect = lambda section, key, default=None, fallback=None: default or fallback or "{}"
    core.local_api.broadcast_event = AsyncMock()
    core.conversation_monitors = {}

    knowledge = KnowledgeService.__new__(KnowledgeService)
    knowledge.p2p_manager = SimpleNamespace(node_id=ME, get_display_name=lambda: "Ann <3")
    knowledge.peer_metadata = {}
    knowledge.conversation_monitors = core.conversation_monitors
    knowledge.local_api = core.local_api

    def monitor_of(conversation_id):
        if conversation_id not in core.conversation_monitors:
            core.conversation_monitors[conversation_id] = ConversationMonitor(
                conversation_id=conversation_id, participants=knowledge._build_participants(conversation_id),
                llm_manager=MagicMock(), auto_detect=False)
        return core.conversation_monitors[conversation_id]

    core._get_or_create_conversation_monitor = monitor_of
    core.delete_conversation = knowledge.delete_conversation

    manager = TelegramBotManager(core, {"bot_token": "12:secret", "allowed_chat_ids": [CHAT_ID]})
    manager._running = True
    service = TelegramService(core, SimpleNamespace(get_telegram_config=lambda: {}, get=lambda _s, _k, default: default),
                              MagicMock(), knowledge.p2p_manager, tmp_path)
    service.telegram_manager = manager
    service.telegram_bridge = TelegramBridge(core, manager)
    service.telegram_bridge.conversation_map = {CHAT_ID: CHAT}
    return SimpleNamespace(core=core, service=service, manager=manager, home=tmp_path)


def _queued(node):
    queue, items = node.manager._outgoing_queue, []
    while not queue.empty():
        items.append(queue.get_nowait())
    return items


def _history(node, conversation_id=CHAT):
    monitor = node.core.conversation_monitors.get(conversation_id)
    return monitor.get_message_history() if monitor else []


@pytest.mark.asyncio
async def test_a_text_is_sent_and_kept_as_this_nodes_own(node):
    answer = await node.service.send_to_telegram(CHAT, "**if** a < b")
    [sent] = _queued(node)
    assert sent["text"] == "👤 <b>Ann &lt;3</b> (DPC):\n<b>if</b> a &lt; b"
    [record] = _history(node)
    assert (record["content"], record["sender_node_id"], record["sender_name"]) == ("**if** a < b", ME, "Ann <3")
    assert answer["status"] == "success"
    assert answer["message_id"] == record["id"]
    assert answer["msg_index"] == record["msg_index"] == 1


@pytest.mark.asyncio
async def test_a_message_of_a_persons_chat_joined_to_telegram_is_not_kept_twice(node):
    node.service.telegram_bridge.conversation_map = {CHAT_ID: PEER}
    answer = await node.service.send_to_telegram(PEER, "hello")
    assert len(_queued(node)) == 1
    assert _history(node, PEER) == []
    assert answer == {"status": "success", "message": "Sent to Telegram"}


@pytest.mark.asyncio
@pytest.mark.parametrize("break_it, said", [
    (lambda node: setattr(node.manager, "_running", False), "not running"),
    (lambda node: node.manager.allowed_chat_ids.clear(), "allowed chats"),
])
@pytest.mark.parametrize("what", ["text", "file", "voice"])
async def test_what_cannot_be_sent_is_refused_and_not_kept(node, break_it, said, what):
    break_it(node)
    path = node.home / "a.txt"
    path.write_text("x")
    more = {"file": {"file_path": str(path)}, "voice": {"voice_audio_base64": base64.b64encode(b"ogg").decode()}}.get(what, {})
    answer = await node.service.send_to_telegram(CHAT, "hello", **more)
    assert answer["status"] == "error" and said in answer["message"]
    assert _queued(node) == [] and _history(node) == []
    assert not (node.home / "conversations" / CHAT / "files").exists()


@pytest.mark.asyncio
async def test_a_chat_nobody_linked_is_refused(node):
    answer = await node.service.send_to_telegram(PEER, "hello")
    assert answer["status"] == "error" and "No linked Telegram chat" in answer["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("name, kind, sent_as", [
    ("a.png", "image", "photo"), ("a.jpg", "image", "photo"),
    ("a.svg", "image", "document"), ("a.gif", "image", "document"), ("a.pdf", "file", "document"),
])
async def test_a_file_is_sent_as_telegram_takes_it_and_kept_with_its_place(node, name, kind, sent_as):
    path = node.home / name
    path.write_bytes(b"12345")
    answer = await node.service.send_to_telegram(CHAT, "see *this*", file_path=str(path))
    [sent] = _queued(node)
    assert (sent["type"], sent["caption"]) == (sent_as, "see this")
    [record] = _history(node)
    [attachment] = record["attachments"]
    assert (attachment["type"], attachment["filename"], attachment["size_bytes"]) == (kind, name, 5)
    # what was chosen may be temporary: the chat has a file of its own, and the bot sends that one
    path.unlink()
    kept = Path(attachment["file_path"])
    assert kept == sent["file_path"] == node.home / "conversations" / CHAT / "files" / name
    assert kept.read_bytes() == b"12345"
    assert record["content"] == "see *this*"
    assert answer["attachments"] == [attachment]


@pytest.mark.asyncio
async def test_two_files_of_one_name_are_two_files(node):
    path = node.home / "a.pdf"
    for text in ("1", "2"):
        path.write_text(text)
        await node.service.send_to_telegram(CHAT, "", file_path=str(path))
    attachments = [record["attachments"][0] for record in _history(node)]
    assert [a["filename"] for a in attachments] == ["a.pdf", "a.pdf"]
    assert [Path(a["file_path"]).read_text() for a in attachments] == ["1", "2"]


@pytest.mark.asyncio
async def test_a_file_the_bot_did_not_take_leaves_no_copy(node):
    path = node.home / "a.pdf"
    path.write_text("1")
    node.manager.send_document = AsyncMock(return_value=False)
    answer = await node.service.send_to_telegram(CHAT, "", file_path=str(path))
    assert answer["status"] == "error"
    assert list((node.home / "conversations" / CHAT / "files").iterdir()) == []
    assert _history(node) == []


@pytest.mark.asyncio
async def test_a_file_with_no_words_is_kept_under_its_name(node):
    path = node.home / "a.pdf"
    path.write_bytes(b"1")
    await node.service.send_to_telegram(CHAT, "", file_path=str(path))
    assert _queued(node)[0]["caption"] is None
    assert _history(node)[0]["content"] == "a.pdf"


@pytest.mark.asyncio
@pytest.mark.parametrize("length, kinds", [(1024, ["document"]), (1025, ["message", "document"])])
async def test_words_too_long_for_a_caption_go_whole_before_the_file(node, length, kinds):
    path = node.home / "a.pdf"
    path.write_bytes(b"1")
    await node.service.send_to_telegram(CHAT, "x" * length, file_path=str(path))
    sent = _queued(node)
    assert [item["type"] for item in sent] == kinds
    assert "x" * length in (sent[0].get("caption") or sent[0].get("text"))
    assert len(_history(node)) == 1


@pytest.mark.asyncio
async def test_a_file_too_big_for_a_bot_is_refused_and_a_big_picture_goes_as_a_file(node, monkeypatch):
    monkeypatch.setattr(telegram_service, "TELEGRAM_FILE_MAX_BYTES", 10)
    monkeypatch.setattr(telegram_service, "TELEGRAM_PHOTO_MAX_BYTES", 5)
    path = node.home / "a.png"
    for size, sent_as in ((5, "photo"), (6, "document"), (10, "document"), (11, None)):
        path.write_bytes(b"x" * size)
        answer = await node.service.send_to_telegram(CHAT, "", file_path=str(path))
        assert [item["type"] for item in _queued(node)] == ([sent_as] if sent_as else [])
        assert answer["status"] == ("success" if sent_as else "error")
    assert "too big" in answer["message"]
    assert len(_history(node)) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("text, kinds", [("", ["voice"]), ("listen", ["message", "voice"])])
async def test_a_voice_message_brings_a_text_only_where_there_is_one(node, text, kinds):
    answer = await node.service.send_to_telegram(
        CHAT, text, voice_audio_base64=base64.b64encode(b"ogg").decode(), voice_duration_seconds=3, voice_mime_type="audio/ogg")
    assert [item["type"] for item in _queued(node)] == kinds
    [record] = _history(node)
    assert record["content"] == (text or "Voice message")
    [attachment] = record["attachments"]
    assert (attachment["type"], attachment["mime_type"], attachment["voice_metadata"]["duration_seconds"]) == ("voice", "audio/ogg", 3)
    assert answer["attachments"][0]["file_path"] == attachment["file_path"]


@pytest.mark.asyncio
async def test_two_voices_of_one_second_are_two_files_under_their_own_names(node, monkeypatch):
    voice = {"voice_audio_base64": base64.b64encode(b"ogg").decode(), "voice_mime_type": "audio/ogg"}
    frozen = MagicMock(wraps=telegram_service.datetime)
    frozen.now.return_value = telegram_service.datetime(2026, 12, 29, tzinfo=telegram_service.timezone.utc)
    monkeypatch.setattr(telegram_service, "datetime", frozen)
    for _ in range(2):
        await node.service.send_to_telegram(CHAT, "", **voice)
    names = [record["attachments"][0]["filename"] for record in _history(node)]
    paths = [record["attachments"][0]["file_path"] for record in _history(node)]
    assert len(set(names)) == 2
    assert all(path.endswith(name) for path, name in zip(paths, names))


@pytest.mark.asyncio
@pytest.mark.parametrize("make", [False, True])
async def test_a_deleted_chat_does_not_bring_its_messages_back(node, make):
    ai_chats.write_record(CHAT, {"name": "Telegram (Bob)", "provider": "telegram"})
    if make:
        await node.service.send_to_telegram(CHAT, "secret")
    answer = await node.service.delete_telegram_conversation_link(CHAT)
    assert answer["status"] == "success"
    assert node.core.conversation_monitors == {}
    assert ai_chats.read_record(CHAT) is None
    node.core.local_api.broadcast_event.assert_awaited_once_with("conversation_deleted", {"conversation_id": CHAT})


@pytest.mark.asyncio
@pytest.mark.parametrize("conversation_id", ["telegram-../../x", PEER, "telegram-"])
async def test_only_a_telegram_chat_is_deleted_this_way(node, conversation_id):
    answer = await node.service.delete_telegram_conversation_link(conversation_id)
    assert answer["status"] == "error"
    node.core.local_api.broadcast_event.assert_not_awaited()


def test_a_telegram_chat_begun_from_here_has_the_participants_the_bridge_gives_one(node):
    ai_chats.write_record(CHAT, {"name": "Telegram (Bob)", "provider": "telegram"})
    monitor = node.core._get_or_create_conversation_monitor(CHAT)
    assert monitor.participants == [{"node_id": f"telegram-bot-{CHAT_ID}", "name": "Telegram (Bob)"}]
    # a peer's chat keeps both
    assert len(node.core._get_or_create_conversation_monitor(PEER).participants) == 2


@pytest.mark.asyncio
async def test_a_failure_to_send_later_is_told_without_the_token(node):
    node.manager.application = SimpleNamespace(bot=SimpleNamespace(
        send_message=AsyncMock(side_effect=RuntimeError("no route to https://api.telegram.org/bot12:secret/x"))))
    await node.manager._send_text_message({"chat_id": CHAT_ID, "text": "hi", "parse_mode": None})
    (event, payload), = [call.args for call in node.core.local_api.broadcast_event.await_args_list]
    assert event == "telegram_error"
    assert "no route" in payload["message"] and "secret" not in payload["message"]
