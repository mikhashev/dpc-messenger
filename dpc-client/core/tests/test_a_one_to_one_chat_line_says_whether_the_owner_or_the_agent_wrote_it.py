"""A 1:1 chat's lines say whether the owner or the agent wrote them.

The marker every history line carries names its writer's kind, but the writers
of a 1:1 agent chat never passed `sender_type` when they stored a record, so
the kind fell to the default: every line of the chat where the owner gives
instructions read `node` — his own message and the agent's answer alike (the
reviewer's measurement: all 92 stored records of the agent chats). The owner's
own message (typed in the chat, a picture pasted into it, an @CC line, or his
own Telegram door) is now stored `sender_type="human"`, and the agent's turn
record — answer or the reason it ended — `sender_type="agent"`, so
`history_prefix` says on each line which of the two wrote it.

What still reads `node`, on purpose (the owner has not chosen a word for
these): a scheduled task's prompt, which the scheduler wrote and no person
typed; the notices a turn's system endings write in the agent's name (stopped
while waiting, a guard's refusal); the morning briefs the sleep pipeline
posts; and a Telegram stranger's or a Discord user's message, where the node
cannot know who typed it. And every record already on disk: the kind is read
off the stored `sender_type` and never re-derived at render time, so an old
line keeps the word it was stored with.
"""

from __future__ import annotations

import base64
import io
import json
from datetime import datetime, timezone
from types import MethodType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from PIL import Image

from dpc_client_core.conversation_monitor import ConversationMonitor
from dpc_client_core.dpc_agent.agent import TELEGRAM_OWNER_MESSAGE_SOURCE
from dpc_client_core.dpc_agent.context import build_llm_messages, history_prefix
from dpc_client_core.dpc_agent.memory import Memory
from dpc_client_core.dpc_agent.run_gate import get_run_gate
from dpc_client_core.managers import agent_manager as am
from dpc_client_core.managers.agent_telegram_bridge import AgentTelegramBridge
from dpc_client_core.service import CoreService

CID = "agent_001"
NODE = "dpc-node-me"
OWNER = TELEGRAM_OWNER_MESSAGE_SOURCE


@pytest.fixture(autouse=True)
def _always_persist(monkeypatch):
    monkeypatch.setattr(ConversationMonitor, "persist_history", property(lambda self: True))


def _kind(record):
    """The kind part of the marker, on its own."""
    return history_prefix(record).rstrip("] ").split(" | ")[-2]


def _monitor(root, conversation_id=CID):
    m = ConversationMonitor(
        conversation_id=conversation_id,
        participants=[{"node_id": NODE, "name": "Mike", "context": "local"},
                      {"node_id": conversation_id, "name": "Ark", "context": "agent"}],
        llm_manager=None,
    )
    m._get_history_path = lambda: root / conversation_id / "history.json"
    return m


def _on_disk(root, conversation_id=CID):
    path = root / conversation_id / "history.json"
    if not path.exists():
        return []
    return json.loads(path.read_text(encoding="utf-8"))["messages"]


class _FakeAgent:
    """Ends its turn as the loop does: text returned, the reason on the trace."""

    def __init__(self, text="an answer", trace=None):
        self.text, self.trace = text, (trace or {})
        self._last_usage, self._last_trace = {}, {}

    async def process(self, **kwargs):
        self._last_usage, self._last_trace = {}, dict(
            self.trace, accumulated_tool_calls=[])
        return self.text


def _manager(root, agent=None, conversation_id=CID, config=None, monitor=None):
    monitor = monitor or _monitor(root, conversation_id)
    manager = am.DpcAgentManager.__new__(am.DpcAgentManager)
    manager.agent_id = CID
    manager.firewall = MagicMock()
    manager.config = config or {}
    manager._agent = agent or _FakeAgent()
    manager._agents = {}
    manager._memory_indexes_initialized = True
    manager._agent_display_name = "Ark"
    manager._interrupt_events = {}
    manager._kill_events = {}
    manager._run_gate = get_run_gate(conversation_id)
    manager._daily_tokens_used = 0
    manager._daily_tokens_date = ""
    manager.service = SimpleNamespace(
        p2p_manager=SimpleNamespace(node_id=NODE),
        local_api=SimpleNamespace(broadcast_event=AsyncMock()),
    )
    manager.ensure_started = AsyncMock(return_value=manager)
    manager._get_or_create_agent_monitor = lambda conv: monitor
    manager.get_session_state = lambda conv: {}
    manager._resolve_reasoning_effort = lambda conv, effort: (None, "none")
    manager._resolve_context_window = lambda: None
    return manager


# --- the falsifier: the real writers of one turn, read back through the marker ---


def _service_over(manager, monitor):
    manager.process_message = manager._process_message_guarded
    manager._agent_monitors = {CID: monitor}
    manager._get_or_create_agent_for_provider = lambda alias: manager._agent
    provider = SimpleNamespace(_ensure_manager=AsyncMock(), get_manager=lambda aid: manager)
    svc = CoreService.__new__(CoreService)
    svc.llm_manager = SimpleNamespace(providers={"dpc_agent": provider})
    svc.p2p_manager = SimpleNamespace(node_id=NODE, get_display_name=lambda: "Mike")
    svc.local_api = SimpleNamespace(send_response_to_all=AsyncMock(), broadcast_event=AsyncMock())
    svc.reset_cc_agent_chain = lambda cid: None
    svc.get_cc_display_name = lambda: "CC"
    svc._get_agent_display_name = lambda cid: "Ark"
    svc._check_agent_cc_mention = AsyncMock()
    return svc


@pytest.mark.asyncio
async def test_the_owners_line_says_human_and_the_agents_line_says_agent(
        tmp_path, signing_identity):
    """One turn through `_execute_agent_query` — the door a typed message takes —
    and both its records read back through `history_prefix`: the owner's line
    says a human wrote it, the agent's line says an agent did."""
    monitor = _monitor(tmp_path)
    svc = _service_over(_manager(tmp_path, _FakeAgent("shipped"), monitor=monitor), monitor)

    await svc._execute_agent_query("cmd-1", "ship it", CID, include_context=False,
                                   instruction_set_name="general", agent_llm_provider=None)

    user, answer = _on_disk(tmp_path)
    assert user["role"] == "user" and user["content"] == "ship it"
    assert answer["role"] == "assistant" and answer["content"] == "shipped"
    assert user["sender_type"] == "human" and _kind(user) == "human"
    assert answer["sender_type"] == "agent" and _kind(answer) == "agent"


@pytest.mark.asyncio
async def test_a_turn_that_ended_without_an_answer_is_still_the_agents_line(
        tmp_path, signing_identity):
    """`_record_answer` also writes the reason a run ended: the record is the
    agent's turn, whatever way it ended."""
    monitor = _monitor(tmp_path)
    manager = _manager(tmp_path, _FakeAgent("⚠️ LLM error: boom", {"turn_end": "failed"}),
                       monitor=monitor)

    await manager._process_message_guarded("ship it", CID, message_source="ui")

    _user, answer = _on_disk(tmp_path)
    assert answer["turn_end"] == "failed"
    assert answer["sender_type"] == "agent" and _kind(answer) == "agent"


# --- the owner's other doors, each writer with its stored sender_type ---------------


@pytest.mark.asyncio
@pytest.mark.parametrize("source, expected", [("ui", "human"), (OWNER, "human"),
                                              ("telegram", None), (None, None)],
                         ids=["ui", "own-telegram", "stranger-telegram", "nobody-s"])
async def test_a_message_through_process_message_carries_the_kind_of_its_door(
        tmp_path, signing_identity, source, expected):
    """`_record_prompt`, the writer every door that does not pre-write its record
    takes: the owner's own doors say a human wrote it; a Telegram stranger's and
    a sourceless turn keep `node` — the node cannot know who typed those."""
    manager = _manager(tmp_path)

    await manager._process_message_guarded("hello", CID, message_source=source)

    (user, _answer) = _on_disk(tmp_path)
    if expected:
        assert user["sender_type"] == expected
    else:
        assert "sender_type" not in user
    assert _kind(user) == (expected or "node")


def test_a_message_stopped_while_waiting_keeps_its_kind_and_its_notice_stays_a_node(
        tmp_path):
    """The user record of `_close_turn_stopped_while_waiting` is the owner's
    message; the notice that closes the turn is a system line and keeps `node`."""
    manager = _manager(tmp_path)

    manager._close_turn_stopped_while_waiting(
        message="wait", conversation_id=CID, message_source="ui")

    user, notice = _on_disk(tmp_path)
    assert user["sender_type"] == "human" and _kind(user) == "human"
    assert "sender_type" not in notice and _kind(notice) == "node"


@pytest.mark.asyncio
async def test_an_image_pasted_into_the_chat_is_the_owners_line(
        tmp_path, signing_identity, monkeypatch):
    temp = tmp_path / "tmp"
    temp.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(temp))
    conv_dir = tmp_path / CID
    monitor = _monitor(tmp_path)
    monitor._get_conversation_dir = lambda: conv_dir
    conv_dir.mkdir(parents=True)
    emitter = SimpleNamespace(emit=AsyncMock())
    monkeypatch.setattr(am, "get_event_emitter", lambda: emitter)
    manager = _manager(tmp_path, monitor=monitor)

    provider = SimpleNamespace(_ensure_manager=AsyncMock(return_value=manager))
    service = SimpleNamespace(
        settings=SimpleNamespace(get_vision_max_image_size_mb=lambda: 20),
        llm_manager=SimpleNamespace(providers={"dpc_agent": provider}),
        firewall=SimpleNamespace(rules={}),
        local_api=SimpleNamespace(broadcast_event=AsyncMock()),
        p2p_manager=SimpleNamespace(node_id=NODE),
    )
    service._keep_agent_chat_image = MethodType(CoreService._keep_agent_chat_image, service)

    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (9, 9, 9)).save(buf, format="PNG")
    await CoreService.send_image(
        service, CID, "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode(),
        "shot.png", "what is this?", chat_provider="dpc_agent")

    user = next(rec for rec in _on_disk(tmp_path) if rec["role"] == "user")
    assert user["content"] == "what is this?"
    assert user["sender_type"] == "human" and _kind(user) == "human"


@pytest.mark.asyncio
async def test_an_at_cc_line_typed_in_the_chat_is_the_owners_line(
        tmp_path, signing_identity):
    """The @CC-only branch stores the owner's words and hands them to the bridge:
    the record says a human wrote it."""
    monitor = _monitor(tmp_path)
    svc = _service_over(_manager(tmp_path, _FakeAgent("unused"), monitor=monitor), monitor)

    await svc._execute_agent_query("cmd-2", "@CC review this please", CID,
                                   include_context=False, instruction_set_name="general",
                                   agent_llm_provider=None)

    (user,) = _on_disk(tmp_path)
    assert user["content"] == "@CC review this please"
    assert user["sender_type"] == "human" and _kind(user) == "human"


# --- the owner's own Telegram door, written by the bridge itself --------------------


TG_OWNER_ID = 111111111
TG_OTHER_ID = 222222222


def _tg_bridge(root):
    bridge = AgentTelegramBridge(bot_token="t", allowed_chat_ids=[str(TG_OWNER_ID)],
                                 agent_id=CID, unified_conversation=True,
                                 owner_user_id=str(TG_OWNER_ID), burst_quiet_seconds=0)
    bridge.footer_enabled = False
    runs = []

    async def _process_message(**kw):
        runs.append(kw)
        return "ok"

    monitors = {}
    service = SimpleNamespace(
        p2p_manager=SimpleNamespace(node_id=NODE),
        local_api=SimpleNamespace(broadcast_event=AsyncMock()),
        reset_cc_agent_chain=lambda conv: None,
        _check_agent_cc_mention=AsyncMock(),
        _conversation_display_name=lambda c: "",
        propose_new_session=AsyncMock(return_value={"status": "success"}),
    )
    manager = SimpleNamespace(
        service=service, _agent_monitors=monitors, get_session_state=lambda c: None,
        agent=SimpleNamespace(_last_usage={}),
    )
    manager._get_or_create_agent_monitor = lambda conv: monitors.setdefault(
        conv, _monitor(root, conv))
    bridge.set_message_handler(_process_message, manager)
    bridge._bot = SimpleNamespace(
        get_file=AsyncMock(return_value=SimpleNamespace(
            download_as_bytearray=AsyncMock(return_value=bytearray(b"jpg")))),
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=1)),
    )
    bridge._enabled = True
    return bridge


def _tg_update(user_id, text="hello"):
    u = MagicMock()
    u.effective_user.id = user_id
    u.effective_user.first_name = "Mike" if user_id == TG_OWNER_ID else "Guest"
    u.effective_chat.id = user_id
    u.effective_chat.type = "private"
    u.message.message_id = 7
    u.message.text = text
    u.message.caption = None
    u.message.reply_text = AsyncMock()
    return u


def _tg_ctx():
    return SimpleNamespace(bot=SimpleNamespace(send_chat_action=AsyncMock()))


@pytest.mark.asyncio
async def test_the_owners_own_telegram_message_is_the_owners_line(tmp_path):
    """The bridge pre-writes the burst's message in unified mode: the owner's
    record carries the human kind there too. The answer comes back through the
    stubbed handler, so nothing is recorded for it."""
    bridge = _tg_bridge(tmp_path)

    await bridge._handle_message(_tg_update(TG_OWNER_ID), _tg_ctx())

    (user,) = _on_disk(tmp_path)
    assert user["message_source"] == OWNER
    assert user["sender_type"] == "human" and _kind(user) == "human"


@pytest.mark.asyncio
async def test_an_at_cc_telegram_line_from_the_owner_is_the_owners_line(tmp_path):
    bridge = _tg_bridge(tmp_path)

    await bridge._handle_message(_tg_update(TG_OWNER_ID, "@CC review this please"), _tg_ctx())

    (user,) = _on_disk(tmp_path)
    assert user["content"] == "@CC review this please"
    assert user["sender_type"] == "human" and _kind(user) == "human"


# --- the writers that stay `node` ----------------------------------------------------


@pytest.mark.asyncio
async def test_a_scheduled_tasks_prompt_still_reads_node_and_its_answer_agent(
        tmp_path):
    """The scheduler wrote the prompt, no person typed it: `node`. The run's
    answer is the agent's turn all the same: `agent`."""
    manager = _manager(tmp_path)
    manager._emit_progress = lambda *a, **k: None
    manager._emit_progress_clear = lambda *a, **k: None
    manager._broadcast_history_to_ui = AsyncMock()
    run = {"prompt": "look again", "task_type": "check_back", "message_source": "ui"}

    async with manager._task_progress_scope(CID, run):
        run["answer"] = "looked"

    prompt, answer = _on_disk(tmp_path)
    assert prompt["task_type"] == "check_back"
    assert "sender_type" not in prompt and _kind(prompt) == "node"
    assert answer["sender_type"] == "agent" and _kind(answer) == "agent"


@pytest.mark.asyncio
async def test_a_notice_a_guard_writes_in_the_agents_name_still_reads_node(tmp_path):
    """A quota guard ends the turn before any model call: the person's message
    (a sourceless turn here) and the guard's notice both keep `node`."""
    manager = _manager(tmp_path, config={"quota_tokens_per_day": 1})
    manager._daily_tokens_used = 5
    manager._daily_tokens_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    manager._complete_turn = AsyncMock()

    await manager._process_message_guarded("hi", CID)

    user, notice = _on_disk(tmp_path)
    assert "sender_type" not in user and _kind(user) == "node"
    assert notice["turn_end"] == "guard"
    assert "sender_type" not in notice and _kind(notice) == "node"


@pytest.mark.asyncio
async def test_a_telegram_strangers_at_cc_line_still_reads_node(tmp_path):
    """A stranger's Telegram message the bridge stores for CC: the node cannot
    know who typed it, so no kind is chosen for it."""
    bridge = _tg_bridge(tmp_path)
    bridge.allowed_chat_ids.append(str(TG_OTHER_ID))

    await bridge._handle_message(_tg_update(TG_OTHER_ID, "@CC review this please"), _tg_ctx())

    (user,) = _on_disk(tmp_path, f"telegram-{TG_OTHER_ID}")
    assert user["message_source"] == "telegram"
    assert "sender_type" not in user and _kind(user) == "node"


# --- the records already on disk ------------------------------------------------------


OLD_HISTORY = [
    {"id": "u1", "role": "user", "content": "a scheduled prompt stored as role user",
     "msg_index": 1, "timestamp": "2026-11-20T10:00:00+00:00", "sender_name": "User",
     "task_type": "check_back"},
    {"id": "a1", "role": "assistant", "content": "an answer stored before the kind",
     "msg_index": 2, "timestamp": "2026-11-20T10:00:05+00:00", "sender_name": "Ark"},
]


def test_an_old_record_without_sender_type_still_reads_node():
    """No relabel and no fallback at render time: a stored record with no
    `sender_type` reads `node` even where its `role` says user or assistant."""
    assert [_kind(rec) for rec in OLD_HISTORY] == ["node", "node"]


def test_an_old_history_replays_with_node_on_every_line(tmp_path):
    """Through the prompt assembly the same holds: nothing derives a kind from
    the record's role."""
    root = tmp_path / CID
    Memory(root).ensure_files()
    reader = {"agent_id": CID, "display_name": "Ark", "node_id": NODE}

    messages, _ = build_llm_messages(
        agent_root=root, memory=Memory(root),
        task={"id": CID, "type": "chat", "text": "and now?"},
        conversation_history=OLD_HISTORY, reader_identity=reader,
    )
    replayed = [m["content"] for m in messages if m["role"] != "system"]
    assert len(replayed) == 3
    assert all("| node |" in text for text in replayed[:2])
    assert "human" not in replayed[0] and "agent" not in replayed[0]
