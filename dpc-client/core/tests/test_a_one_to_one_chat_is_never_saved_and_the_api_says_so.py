"""A one-to-one chat with a peer is ephemeral by decision (Mike's call, 2026-12-25).

The API used to accept the switch for such a chat, answer success and write a file the next
start never read, so the first message after it replaced the older ones.
"""

import json
from types import SimpleNamespace

import pytest

from dpc_client_core.conversation_monitor import ConversationMonitor, _history_is_kept_in
from dpc_client_core.knowledge_service import KnowledgeService
from dpc_client_core.settings import Settings

PEER = "dpc-node-" + "b" * 32
KEPT = ["group-0a52389f2bb6", "ai_1", "telegram-1"]


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.setattr(ConversationMonitor, "_get_conversation_dir",
                        lambda self: tmp_path / self.conversation_id)
    monitors, events = {}, []

    def monitor(cid):
        if cid not in monitors:
            (tmp_path / cid).mkdir(exist_ok=True)
            monitors[cid] = ConversationMonitor(conversation_id=cid, participants=[], llm_manager=None)
        return monitors[cid]

    async def broadcast_event(name, payload):
        events.append((name, payload))

    return SimpleNamespace(_get_or_create_conversation_monitor=monitor, events=events, home=tmp_path,
                           local_api=SimpleNamespace(broadcast_event=broadcast_event))


@pytest.mark.asyncio
async def test_saving_a_one_to_one_chat_is_refused_and_a_group_is_named(service):
    answer = await KnowledgeService.set_conversation_persist_history(service, PEER, True)
    assert answer["status"] == "error" and answer["reason"] == "one_to_one_is_ephemeral"
    assert "group" in answer["message"]
    assert not service.events and not (service.home / PEER).exists()


@pytest.mark.asyncio
async def test_turning_it_off_for_a_one_to_one_chat_is_still_answered(service):
    answer = await KnowledgeService.set_conversation_persist_history(service, PEER, False)
    assert answer == {"status": "success", "persist_history": False}


@pytest.mark.asyncio
@pytest.mark.parametrize("cid", KEPT)
async def test_every_other_chat_keeps_the_switch(service, cid):
    for persist in (True, False):
        answer = await KnowledgeService.set_conversation_persist_history(service, cid, persist)
        assert answer["status"] == "success"
        assert service._get_or_create_conversation_monitor(cid).persist_history is persist


def test_a_switch_turned_on_before_no_longer_writes_over_the_saved_file(service):
    folder = service.home / PEER
    monitor = service._get_or_create_conversation_monitor(PEER)
    (folder / "settings.json").write_text(json.dumps({"persist_history": True}), encoding="utf-8")
    (folder / "history.json").write_text("the older messages", encoding="utf-8")
    monitor.add_message("user", "after a restart")
    monitor.save_history()
    assert monitor.persist_history is False
    assert (folder / "history.json").read_text(encoding="utf-8") == "the older messages"


@pytest.mark.asyncio
@pytest.mark.parametrize("cid,kept", [(PEER, False), (KEPT[0], True)])
async def test_the_settings_answer_what_the_chat_does_not_what_an_old_file_says(service, cid, kept):
    service._get_or_create_conversation_monitor(cid)
    folder = service.home / cid
    (folder / "settings.json").write_text(
        json.dumps({"persist_history": True, "peer_display_name": "Bea"}), encoding="utf-8")
    settings = (await KnowledgeService.get_conversation_settings(service, cid))["settings"]
    assert (settings["persist_history"], settings["peer_display_name"]) == (kept, "Bea")
    assert _history_is_kept_in(folder, cid) is kept


def test_a_config_that_still_holds_the_removed_key_opens(tmp_path):
    (tmp_path / "config.ini").write_text(
        "[conversations]\ndefault_persist_p2p_history = true\n", encoding="utf-8")
    Settings(tmp_path)
    fresh = tmp_path / "fresh"
    Settings(fresh)
    assert "default_persist_p2p_history" not in (fresh / "config.ini").read_text(encoding="utf-8")
