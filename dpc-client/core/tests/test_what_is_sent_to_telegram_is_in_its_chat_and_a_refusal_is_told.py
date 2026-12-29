"""A message sent to Telegram stays in its chat's history, and one that cannot be sent is refused in words.

`send_to_telegram` answered success with no bot running or a chat not allowed, and kept
nothing of what it sent: after a reload the person's own half of the chat was gone.
"""
import asyncio
import base64
import json
import shutil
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
    # the copy has a number in its name, and the person in Telegram sees the name it was sent by
    sent = _queued(node)
    assert [(item["file_path"].name, item["filename"]) for item in sent] == [("a.pdf", "a.pdf"), ("a_1.pdf", "a.pdf")]


@pytest.mark.asyncio
async def test_two_files_of_one_name_sent_at_once_are_two_files(node):
    paths = []
    for text in ("1", "2"):
        path = node.home / text / "a.pdf"
        path.parent.mkdir()
        path.write_text(text)
        paths.append(path)
    await asyncio.gather(*(node.service.send_to_telegram(CHAT, "", file_path=str(path)) for path in paths))
    kept = [Path(record["attachments"][0]["file_path"]) for record in _history(node)]
    assert len(set(kept)) == 2
    assert sorted(path.read_text() for path in kept) == ["1", "2"]


@pytest.mark.asyncio
@pytest.mark.parametrize("filename", ["a.pdf", None])
async def test_a_document_goes_to_the_bot_under_the_name_given(node, filename):
    path = node.home / "a_1.pdf"
    path.write_text("1")
    bot = SimpleNamespace(send_document=AsyncMock())
    node.manager.application = SimpleNamespace(bot=bot)
    assert await node.manager.send_document(CHAT_ID, path, filename=filename)
    await node.manager._send_document_message(_queued(node)[0])
    assert bot.send_document.await_args.kwargs["filename"] == filename


@pytest.mark.asyncio
@pytest.mark.parametrize("folder", [f"{CHAT}-ann", CHAT, f"{CHAT}0"])
@pytest.mark.parametrize("what", ["file", "voice"])
async def test_what_is_sent_is_kept_in_the_folder_the_chat_has(node, folder, what):
    base = node.home / "conversations"
    (base / folder).mkdir(parents=True)
    path = node.home / "a.pdf"
    path.write_text("1")
    more = {"file_path": str(path)} if what == "file" else {"voice_audio_base64": base64.b64encode(b"ogg").decode()}
    await node.service.send_to_telegram(CHAT, "", **more)
    [record] = _history(node)
    # a folder of another chat, whose id begins as this one's, is not this chat's
    own = CHAT if folder == f"{CHAT}0" else folder
    assert Path(record["attachments"][0]["file_path"]).parent == base / own / "files"
    assert {d.name for d in base.iterdir()} == {folder, own}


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
@pytest.mark.parametrize("length", [5, 1025])
async def test_a_file_that_cannot_be_copied_sends_no_words_and_leaves_no_piece(node, monkeypatch, length):
    path = node.home / "a.pdf"
    path.write_text("12345")

    def cut_off(_src, dst):
        Path(dst).write_text("12")
        raise OSError("no space left on device")

    monkeypatch.setattr(shutil, "copyfile", cut_off)
    answer = await node.service.send_to_telegram(CHAT, "x" * length, file_path=str(path))
    assert answer["status"] == "error" and "no space" in answer["message"]
    assert _queued(node) == [] and _history(node) == []
    assert list((node.home / "conversations" / CHAT / "files").iterdir()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("bot", [AsyncMock(return_value=False), AsyncMock(side_effect=RuntimeError("gone"))])
async def test_long_words_the_bot_did_not_take_leave_no_copy_of_the_file(node, bot):
    path = node.home / "a.pdf"
    path.write_text("1")
    node.manager.send_message = bot
    answer = await node.service.send_to_telegram(CHAT, "x" * 1025, file_path=str(path))
    assert answer["status"] == "error"
    assert list((node.home / "conversations" / CHAT / "files").iterdir()) == []
    assert path.exists()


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
@pytest.mark.parametrize("bot", [AsyncMock(return_value=False), AsyncMock(side_effect=RuntimeError("gone"))])
async def test_a_voice_the_bot_did_not_take_leaves_no_file(node, bot):
    node.manager.send_voice = bot
    answer = await node.service.send_to_telegram(CHAT, "", voice_audio_base64=base64.b64encode(b"ogg").decode())
    assert answer["status"] == "error"
    assert list((node.home / "conversations" / CHAT / "files").iterdir()) == []
    assert _history(node) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("size, status", [(10, "success"), (11, "error")])
async def test_a_voice_is_held_to_what_a_bot_sends(node, monkeypatch, size, status):
    monkeypatch.setattr(telegram_service, "TELEGRAM_FILE_MAX_BYTES", 10)
    answer = await node.service.send_to_telegram(CHAT, "", voice_audio_base64=base64.b64encode(b"x" * size).decode())
    assert answer["status"] == status
    assert len(_queued(node)) == len(_history(node)) == (1 if status == "success" else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("mime, suffix", [
    ("audio/ogg;codecs=opus", ".ogg"), ("audio/x-m4a", ".x-m4a"), (None, ".webm"),
    ("audio/x\\..\\..\\..\\evil", ".webm"), ("audio/..", ".webm"), ("audio/", ".webm"),
])
async def test_the_kind_of_a_voice_names_no_way_out_of_its_folder(node, mime, suffix):
    await node.service.send_to_telegram(
        CHAT, "", voice_audio_base64=base64.b64encode(b"ogg").decode(), voice_mime_type=mime)
    files = list((node.home / "conversations" / CHAT / "files").iterdir())
    [record] = _history(node)
    assert [str(path) for path in files] == [record["attachments"][0]["file_path"]]
    assert files[0].name.startswith("voice_") and files[0].name.endswith(suffix)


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
async def test_a_chat_with_no_link_is_deleted_and_that_is_no_error(node):
    await node.service.send_to_telegram(CHAT, "secret")
    node.service.telegram_bridge.conversation_map = {}
    answer = await node.service.delete_telegram_conversation_link(CHAT)
    assert answer["status"] == "success"
    assert not (node.home / "conversations" / CHAT).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("links, left", [
    ({CHAT_ID: CHAT, "-5": "telegram--5"}, {"-5": "telegram--5"}),
    ({"-5": "telegram--5"}, None),  # no link of this chat: config.ini is not written
])
async def test_a_chat_is_deleted_with_telegram_off_and_leaves_the_saved_links(node, links, left):
    ai_chats.write_record(CHAT, {"name": "Telegram (Bob)", "provider": "telegram"})
    saved, forgotten = {}, []
    node.service.telegram_bridge = node.service.telegram_manager = None
    node.service.settings = SimpleNamespace(
        get=lambda _section, key, _fallback=None: json.dumps(links) if key == "conversation_links" else _fallback,
        set=lambda section, key, value: saved.update({(section, key): json.loads(value)}),
        remove_telegram_last_update_id=forgotten.append)
    answer = await node.service.delete_telegram_conversation_link(CHAT)
    assert answer["status"] == "success"
    assert ai_chats.read_record(CHAT) is None
    assert saved == ({("telegram", "conversation_links"): left} if left else {})
    assert forgotten == ([CHAT_ID] if left else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", ["{broken", "[]", "null"])
async def test_a_chat_is_deleted_where_the_saved_links_cannot_be_read(node, raw):
    ai_chats.write_record(CHAT, {"name": "Telegram (Bob)", "provider": "telegram"})
    saved = []
    node.service.telegram_bridge = node.service.telegram_manager = None
    node.service.settings = SimpleNamespace(
        get=lambda _section, key, _fallback=None: raw if key == "conversation_links" else _fallback,
        set=lambda *args: saved.append(args), remove_telegram_last_update_id=saved.append)
    assert (await node.service.delete_telegram_conversation_link(CHAT))["status"] == "success"
    assert ai_chats.read_record(CHAT) is None and saved == []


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
@pytest.mark.parametrize("token", ["12:secret", "12%3Asecret", "12%3asecret"])
async def test_a_failure_to_send_later_is_told_without_the_token(node, token):
    node.manager.application = SimpleNamespace(bot=SimpleNamespace(
        send_message=AsyncMock(side_effect=RuntimeError(f"no route to https://api.telegram.org/bot{token}/x"))))
    await node.manager._send_text_message({"chat_id": CHAT_ID, "text": "hi", "parse_mode": None})
    (event, payload), = [call.args for call in node.core.local_api.broadcast_event.await_args_list]
    assert event == "telegram_error"
    assert "no route" in payload["message"] and "secret" not in payload["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["", "files", "gone.ogg"])
@pytest.mark.parametrize("send", ["send_voice", "send_photo", "send_document"])
async def test_what_is_no_file_is_not_taken_to_be_sent(node, monkeypatch, name, send):
    monkeypatch.chdir(node.home)
    (node.home / "files").mkdir()
    assert await getattr(node.manager, send)(CHAT_ID, Path(name)) is False
    assert _queued(node) == []
