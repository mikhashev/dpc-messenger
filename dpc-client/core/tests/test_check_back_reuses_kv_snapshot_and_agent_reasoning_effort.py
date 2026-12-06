"""Scheduled check_back turns reuse pre-render KV snapshots and configured reasoning_effort.

Covers:
1. Real 1:1 KV snapshot save -> check_back wake -> restore without prefix_mismatch, plus
   post-wake ordinary turn restoring from the post-wake snapshot.
2. Real group KV snapshot save -> check_back wake -> restore without prefix_mismatch, with
   all stored group messages (including the last one) intact and group monitor kept read-only
   (ADR-031 §3).
3. reasoning_effort resolution on check_back: agent-config (xhigh), unset default (None), and
   group setting override (medium).
"""

from __future__ import annotations

import json
import logging
import pathlib
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from dpc_client_core.conversation_monitor import ConversationMonitor
from dpc_client_core.dpc_agent import llm_adapter as _llm_adapter
from dpc_client_core.dpc_agent import run_gate
from dpc_client_core.dpc_agent.utils import AgentRegistry, save_agent_config
from dpc_client_core.firewall import ContextFirewall
from dpc_client_core.llm_manager import LLMManager
from dpc_client_core.managers import agent_manager as am
from dpc_client_core.managers import kv_snapshots as kv
from dpc_client_core.managers import llama_server_supervisor as _sup_mod
from dpc_client_core.providers.llamacpp_server_provider import _ACTIVE_SUPERVISORS

from tests.test_a_kv_snapshot_is_restored_only_into_an_empty_engine_for_its_own_conversation import (
    RestoringSupervisor,
)
from tests.test_the_last_engine_call_names_owner_peer_or_gateway_from_the_calls_own_context import (
    ALIAS,
    FakeCompletions,
    llama,
    wire,
)

AGENT = "agent_wake_kv_0001"
GROUP = "group-b88b65076b85"
NODE = "dpc-node-0000000000000000000000000000cafe"


class _RecordingSupervisor(RestoringSupervisor):
    async def _restore_kv_snapshot(self, entry):
        result = await super()._restore_kv_snapshot(entry)
        kv.note_restore(self.alias, result)
        return result


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(pathlib.Path, "home", classmethod(lambda cls: tmp_path))
    _ACTIVE_SUPERVISORS.clear()
    kv.reset_state()
    run_gate._RUN_GATES.clear()
    yield
    _ACTIVE_SUPERVISORS.clear()
    kv.reset_state()
    run_gate._RUN_GATES.clear()


def _save_snapshot_for_last_call(folder: pathlib.Path, alias: str = ALIAS) -> str:
    record = kv.engine_call_of(alias)
    assert record is not None, f"expected engine call record for {alias}"
    staging, final = kv.new_snapshot_names(folder)
    (folder / final).write_bytes(b"\0" * 1024)
    kv.release_staging(folder, staging)
    entry = kv.new_entry(
        file=final,
        alias=alias,
        engine="llamacpp_server",
        identity={},
        record=record,
        n_saved=64,
        nbytes=1024,
        save_ms=5,
        now=time.time(),
    )
    assert kv.add_entry(folder, entry, cap_bytes=kv.GIB)
    return final


def _snapshot_files(folder: pathlib.Path) -> list[str]:
    return [e["file"] for e in kv.read_index(folder)["entries"]]


async def _build_stack(tmp_path, monkeypatch, *, reasoning_effort=None, group_reasoning_effort=None):
    AgentRegistry().register_agent(AGENT, "Forge")
    if reasoning_effort is not None:
        save_agent_config(AGENT, {"reasoning_effort": reasoning_effort})

    folder = tmp_path / "kv"
    folder.mkdir(exist_ok=True)
    kv.register_folder(ALIAS, folder, cap_bytes=kv.GIB)

    providers_json = tmp_path / "providers.json"
    providers_json.write_text(
        json.dumps({"providers": [{"alias": ALIAS, "type": "llamacpp_server", "gguf_path": "D:/m.gguf"}],
                    "default_provider": ALIAS}),
        encoding="utf-8",
    )
    llm_manager = LLMManager(providers_json)
    provider = llama(ALIAS)
    provider._template_efforts = ("low", "medium", "high", "xhigh")
    sup = _RecordingSupervisor(folder, engine="llama-server")
    completions = FakeCompletions(usage=(25, 9))
    wire(provider, sup=sup, completions=completions)
    provider.engine_context_window = AsyncMock(return_value=131072)
    provider.engine_token_count = AsyncMock(return_value=200)
    llm_manager.providers[ALIAS] = provider
    llm_manager.alias_context_window = lambda a: 131072 if a == ALIAS else None

    fw = ContextFirewall(tmp_path / "privacy_rules.json")
    monitors: dict[str, ConversationMonitor] = {}

    def get_monitor(conv_id: str) -> ConversationMonitor:
        if conv_id not in monitors:
            m = ConversationMonitor(
                conversation_id=conv_id,
                participants=[
                    {"node_id": NODE, "name": "Mike", "context": "local"},
                    {"node_id": AGENT, "name": "Forge", "context": "agent"},
                ],
                llm_manager=llm_manager,
                auto_detect=False,
            )
            m.load_history()
            monitors[conv_id] = m
        return monitors[conv_id]

    group_meta = SimpleNamespace(
        group_id=GROUP,
        name="DPC Project",
        topic="build",
        members=[NODE],
        agents=[AGENT],
        created_by=NODE,
        created_at="2026-12-01T00:00:00Z",
        session_started_at="2026-12-01T00:00:00Z",
        reasoning_effort=group_reasoning_effort,
        is_discord_bridge=False,
    )
    service = SimpleNamespace(
        llm_manager=llm_manager,
        settings=None,
        telegram_manager=None,
        firewall=fw,
        p2p_manager=SimpleNamespace(node_id=NODE, get_display_name=lambda: "Mike"),
        local_api=SimpleNamespace(broadcast_event=AsyncMock()),
        group_manager=SimpleNamespace(
            get_group=lambda gid: group_meta if gid == GROUP else None,
            get_all_groups=lambda: [group_meta],
        ),
        conversation_monitors=monitors,
        _get_or_create_conversation_monitor=get_monitor,
        _conversation_display_name=lambda cid: "Forge" if cid == AGENT else "DPC Project",
        _group_chat_context=lambda gid: {
            "chat_type": "group",
            "chat_name": "DPC Project",
            "chat_id": gid,
            "description": "build",
            "participants": ["Mike (User)", "Forge [agent on this node]"],
            **({"reasoning_effort": group_reasoning_effort} if group_reasoning_effort else {}),
        } if gid == GROUP else None,
        send_group_agent_message=AsyncMock(return_value="posted-1"),
        skip_knowledge_index=True,
    )

    monkeypatch.setattr(_llm_adapter, "runs_on_a_local_engine", lambda p: p is provider)
    monkeypatch.setattr(_sup_mod, "runs_on_a_local_engine", lambda p: p is provider)

    mgr = am.DpcAgentManager(service, {"provider_alias": ALIAS}, agent_id=AGENT)
    mgr._agent_display_name = "Forge"

    async def _noop_init():
        mgr._memory_indexes_initialized = True

    monkeypatch.setattr(mgr, "_init_memory_indexes", _noop_init)
    await mgr.start()
    return mgr, sup, completions, folder, get_monitor


@pytest_asyncio.fixture
async def make_stack(tmp_path, monkeypatch):
    managers = []

    async def _create(*, reasoning_effort=None, group_reasoning_effort=None):
        stack = await _build_stack(
            tmp_path,
            monkeypatch,
            reasoning_effort=reasoning_effort,
            group_reasoning_effort=group_reasoning_effort,
        )
        managers.append(stack[0])
        return stack

    yield _create
    for mgr in managers:
        await mgr.stop()


@pytest.mark.asyncio
async def test_1_to_1_check_back_reuses_kv_snapshot_and_agent_reasoning_effort(make_stack, caplog):
    mgr, sup, completions, folder, get_monitor = await make_stack(reasoning_effort="xhigh")
    mon = get_monitor(AGENT)
    mon.add_message("user", "earlier question", sender_node_id=NODE, sender_name="Mike", sender_type="human")
    mon.add_message("assistant", "earlier answer", sender_node_id=AGENT, sender_name="Forge")
    mon.save_history()

    await mgr.process_message("render a frame", conversation_id=AGENT, message_source="ui")
    final_pre = _save_snapshot_for_last_call(folder)
    pre_msg_count = len(completions.bodies[-1]["messages"])
    assert pre_msg_count == 4

    # Simulate swap-out to ComfyUI and fresh engine spin-up for check_back.
    sup._kv_engine_fresh = True
    kv.note_restore(ALIAS, {"outcome": "cleared"})

    task = SimpleNamespace(
        id="task-wake-1",
        task_type="check_back",
        data={
            "text": "ComfyUI render finished; inspect output",
            "_reply_conversation_id": AGENT,
            "_message_source": "ui",
            "_check_back_depth": 1,
        },
    )
    with caplog.at_level(logging.INFO, logger="dpc_client_core.managers.agent_manager"):
        await mgr._agent._execute_task(task)

    # Real KV restore matched without prefix_mismatch and kept the snapshot file.
    assert kv.status_of(ALIAS)["last_restore"]["outcome"] == kv.RESTORED
    assert [r["file"] for r in sup.restores] == [final_pre]
    assert final_pre in _snapshot_files(folder)

    wake_body = completions.bodies[-1]
    assert len(wake_body["messages"]) == 6
    assert any("earlier question" in str(m.get("content", "")) for m in wake_body["messages"])
    assert wake_body.get("extra_body", {}).get("chat_template_kwargs", {}).get("reasoning_effort") == "xhigh"
    assert any(
        "Reasoning effort for" in rec.getMessage() and "xhigh" in rec.getMessage()
        and "source=agent-config" in rec.getMessage()
        for rec in caplog.records
    )

    # Neighbour: a following ordinary turn restores from the post-wake snapshot too.
    final_post = _save_snapshot_for_last_call(folder)
    sup._kv_engine_fresh = True
    await mgr.process_message("looks good, tweak lighting", conversation_id=AGENT, message_source="ui")
    assert kv.status_of(ALIAS)["last_restore"]["outcome"] == kv.RESTORED
    assert sup.restores[-1]["file"] == final_post
    followup_msgs = completions.bodies[-1]["messages"]
    assert any("ComfyUI render finished" in str(m.get("content", "")) for m in followup_msgs)


@pytest.mark.asyncio
async def test_group_check_back_reuses_kv_snapshot_with_all_stored_messages_and_read_only_monitor(
    make_stack, monkeypatch
):
    mgr, sup, completions, folder, get_monitor = await make_stack(reasoning_effort="xhigh")
    grp_mon = get_monitor(GROUP)
    grp_mon.add_message("user", "group msg 1", sender_node_id=NODE, sender_name="Mike", sender_type="human",
                        message_id="g-1")
    grp_mon.add_message("assistant", "group reply 1", sender_node_id=AGENT, sender_name="Forge",
                        message_id="g-2")
    grp_mon.add_message("user", "group msg 2 (last before wake)", sender_node_id=NODE, sender_name="Mike",
                        sender_type="human", message_id="g-3")
    grp_mon.save_history()

    await mgr.process_message(
        "[Group chat — Mike says]: run render",
        conversation_id=GROUP,
        chat_context=mgr.service._group_chat_context(GROUP),
        _skip_history=True,
        trigger_message_id="g-3",
        message_source="group",
    )
    final_pre = _save_snapshot_for_last_call(folder)

    # Reload from disk independently later to verify ADR-031 §3 read-only group monitor.
    history_len_before = len(grp_mon.get_message_history())

    sup._kv_engine_fresh = True
    load_calls: list[bool] = []
    monkeypatch.setattr(grp_mon, "load_history", lambda: load_calls.append(True))
    task = SimpleNamespace(
        id="task-group-wake-1",
        task_type="check_back",
        data={
            "text": "ComfyUI render ready in group",
            "_reply_conversation_id": GROUP,
            "_message_source": "group",
            "_check_back_depth": 1,
        },
    )
    await mgr._agent._execute_task(task)

    assert load_calls == []
    assert kv.status_of(ALIAS)["last_restore"]["outcome"] == kv.RESTORED
    assert [r["file"] for r in sup.restores] == [final_pre]
    assert final_pre in _snapshot_files(folder)

    wake_msgs = completions.bodies[-1]["messages"]
    joined = "\n".join(str(m.get("content", "")) for m in wake_msgs)
    assert "group msg 1" in joined
    assert "group reply 1" in joined
    assert "group msg 2 (last before wake)" in joined

    # Group monitor remained read-only (post went via send_group_agent_message only).
    reloaded = get_monitor(GROUP)
    assert len(reloaded.get_message_history()) == history_len_before
    mgr.service.send_group_agent_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_group_check_back_uses_service_monitor_without_reloading_open_monitor(
    make_stack, monkeypatch
):
    mgr, _sup, completions, _folder, get_monitor = await make_stack(reasoning_effort="xhigh")
    grp_mon = get_monitor(GROUP)
    grp_mon.add_message("user", "saved group msg", sender_node_id=NODE, sender_name="Mike", sender_type="human",
                        message_id="g-saved")
    grp_mon.save_history()

    # Live incoming group message not yet flushed to disk must survive check_back.
    grp_mon.add_message("user", "live incoming group msg not yet flushed", sender_node_id=NODE,
                        sender_name="Mike", sender_type="human", message_id="g-live")

    def _fail_reload():
        raise AssertionError("check_back must not call load_history() on an already-open group monitor")

    monkeypatch.setattr(grp_mon, "load_history", _fail_reload)
    task = SimpleNamespace(
        id="task-group-wake-live",
        task_type="check_back",
        data={
            "text": "ComfyUI render finished while group chat kept talking",
            "_reply_conversation_id": GROUP,
            "_message_source": "group",
            "_check_back_depth": 1,
        },
    )
    await mgr._agent._execute_task(task)

    wake_msgs = completions.bodies[-1]["messages"]
    joined = "\n".join(str(m.get("content", "")) for m in wake_msgs)
    assert "saved group msg" in joined
    assert "live incoming group msg not yet flushed" in joined
    assert GROUP not in mgr._agent_monitors
    mgr.service.send_group_agent_message.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "agent_effort,group_effort,conv_id,msg_source,expected_effort",
    [
        ("xhigh", None, AGENT, "ui", "xhigh"),
        (None, None, AGENT, "ui", None),
        ("xhigh", "medium", GROUP, "group", "medium"),
    ],
    ids=["agent-config-xhigh", "unset-default", "group-overrides-agent"],
)
async def test_check_back_resolves_reasoning_effort_like_chat_turns(
    make_stack, agent_effort, group_effort, conv_id, msg_source, expected_effort
):
    mgr, _sup, completions, _folder, _get_monitor = await make_stack(
        reasoning_effort=agent_effort, group_reasoning_effort=group_effort
    )
    task = SimpleNamespace(
        id="task-effort-1",
        task_type="check_back",
        data={
            "text": "wake up",
            "_reply_conversation_id": conv_id,
            "_message_source": msg_source,
            "_check_back_depth": 1,
        },
    )
    await mgr._agent._execute_task(task)

    wire_kwargs = (completions.bodies[-1].get("extra_body") or {}).get("chat_template_kwargs")
    if expected_effort is None:
        assert not wire_kwargs or "reasoning_effort" not in wire_kwargs
    else:
        assert wire_kwargs == {"reasoning_effort": expected_effort}
