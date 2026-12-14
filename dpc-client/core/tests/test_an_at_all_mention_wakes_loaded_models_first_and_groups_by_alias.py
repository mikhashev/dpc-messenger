"""Tests for @all agent wake ordering by loaded model/alias and explicit mention order preservation."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from dpc_client_core.dpc_agent import utils as agent_utils
from dpc_client_core.service import (
    CoreService,
    mentions_in_order,
    order_group_agents_to_wake,
)


def _model_table_key(table):
    def _lookup(aid: str):
        return table[aid]

    return _lookup


def test_order_group_agents_loaded_first_and_grouped_by_alias():
    table = {
        "a1": (False, "", "model_cold_b"),
        "a2": (True, "", "model_warm"),
        "a3": (False, "", "model_cold_a"),
        "a4": (False, "", "model_cold_b"),
        "a5": (True, "", "model_warm"),
    }
    candidates = [("a1", "a1", "all"), ("a2", "a2", "all"), ("a3", "a3", "all"), ("a4", "a4", "all"), ("a5", "a5", "all")]
    ordered = order_group_agents_to_wake(
        candidates,
        mention_all=True,
        ordered_mentions=["all"],
        model_key_of=_model_table_key(table),
    )
    assert [aid for aid, _, _ in ordered] == ["a2", "a5", "a3", "a1", "a4"]

    # When nothing is loaded, still deterministically grouped by (host, alias)
    cold_table = {aid: (False, host, alias) for aid, (_loaded, host, alias) in table.items()}
    ordered_cold = order_group_agents_to_wake(
        list(reversed(candidates)),
        mention_all=True,
        ordered_mentions=["all"],
        model_key_of=_model_table_key(cold_table),
    )
    assert [aid for aid, _, _ in ordered_cold] == ["a3", "a1", "a4", "a2", "a5"]

    # Multiple loaded local models stay first and grouped by alias
    multi_warm = {
        "b1": (True, "", "warm_z"),
        "b2": (False, "", "cold_a"),
        "b3": (True, "", "warm_a"),
        "b4": (True, "", "warm_z"),
    }
    ordered_multi = order_group_agents_to_wake(
        [(k, k, "all") for k in ("b1", "b2", "b3", "b4")],
        mention_all=True,
        ordered_mentions=["all"],
        model_key_of=_model_table_key(multi_warm),
    )
    assert [aid for aid, _, _ in ordered_multi] == ["b3", "b1", "b4", "b2"]


def test_explicit_mentions_keep_written_order_and_ignore_code_blocks():
    text = "ignore `@warm_agent` please: @cold_second then @warm_agent and finally @cold_first @COLD_SECOND"
    assert mentions_in_order(text) == ["cold_second", "warm_agent", "cold_first"]

    table = {
        "warm_agent": (True, "", "model_warm"),
        "cold_first": (False, "", "model_cold"),
        "cold_second": (False, "", "model_cold"),
    }
    candidates = [
        ("warm_agent", "warm_agent", "warm_agent"),
        ("cold_first", "cold_first", "cold_first"),
        ("cold_second", "cold_second", "cold_second"),
    ]
    ordered = order_group_agents_to_wake(
        candidates,
        mention_all=False,
        ordered_mentions=mentions_in_order(text),
        model_key_of=_model_table_key(table),
    )
    assert [aid for aid, _, _ in ordered] == ["cold_second", "warm_agent", "cold_first"]


def _make_group_service(agent_cfgs, *, live_provider_aliases=(), card_holder_rows=()):
    svc = object.__new__(CoreService)
    svc.p2p_manager = SimpleNamespace(node_id="node-self")
    svc.group_manager = SimpleNamespace(
        get_group=lambda gid: SimpleNamespace(
            agents={"node-self": list(agent_cfgs.keys())},
            subject="Test Group",
        )
    )
    svc.local_api = SimpleNamespace(broadcast_event=AsyncMock())
    svc._group_agent_locks = {}
    svc._get_agent_display_name = lambda aid: aid
    svc.get_cc_display_name = lambda: "CC"
    svc._group_chat_context = lambda gid: {}
    svc._group_token_usage_for_bridge = lambda gid: None

    providers = {}
    for alias in set(cfg["provider_alias"] for cfg in agent_cfgs.values()):
        proc = SimpleNamespace(returncode=None) if alias in live_provider_aliases else None
        providers[alias] = SimpleNamespace(supervisor=SimpleNamespace(_proc=proc))

    dpc_provider = SimpleNamespace(_managers={})
    providers["dpc_agent"] = dpc_provider
    svc.llm_manager = SimpleNamespace(
        providers=providers,
        agent_provider="default_model",
        default_provider="default_model",
    )
    return svc


def test_handle_group_mentions_all_and_explicit_execute_in_expected_rungate_order(monkeypatch):
    agent_cfgs = {
        "agent_cold2": {"provider_alias": "model_cold_2", "compute_host": ""},
        "agent_c1_a": {"provider_alias": "model_cold_1", "compute_host": ""},
        "agent_warm_b": {"provider_alias": "model_warm", "compute_host": ""},
        "agent_c1_b": {"provider_alias": "model_cold_1", "compute_host": ""},
        "agent_warm_a": {"provider_alias": "model_warm", "compute_host": ""},
    }
    monkeypatch.setattr(agent_utils, "load_agent_config", lambda aid: agent_cfgs.get(aid, {}))

    svc = _make_group_service(agent_cfgs, live_provider_aliases={"model_warm"})
    executed = []

    async def _fake_invoke(group_id, text, sender_name, aid, trigger_message_id=None, mention_depth=0, asker=None,
                           sender_node_id=None):
        executed.append(aid)
        await asyncio.sleep(0.01)

    svc._invoke_agent_in_group = _fake_invoke

    async def _run():
        await svc._handle_group_agent_mentions("group-1", "@all status check", "Mike")
        pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        if pending:
            await asyncio.gather(*pending)

    asyncio.run(_run())
    assert executed == ["agent_warm_a", "agent_warm_b", "agent_c1_a", "agent_c1_b", "agent_cold2"]

    # Adjacent: explicit mention order wins over loaded status
    executed.clear()
    svc._group_agent_locks.clear()

    async def _run_explicit():
        await svc._handle_group_agent_mentions(
            "group-1",
            "@agent_cold2 @agent_c1_a @agent_warm_b reply",
            "Mike",
        )
        pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        if pending:
            await asyncio.gather(*pending)

    asyncio.run(_run_explicit())
    assert executed == ["agent_cold2", "agent_c1_a", "agent_warm_b"]


def test_card_holders_detection_and_remote_compute_host_is_not_local_loaded(monkeypatch):
    from dpc_client_core.managers import llama_server_supervisor as lss

    agent_cfgs = {
        "agent_remote": {"provider_alias": "model_warm", "compute_host": "peer-node-1"},
        "agent_cold": {"provider_alias": "model_cold", "compute_host": ""},
        "agent_local": {"provider_alias": "model_warm", "compute_host": ""},
    }
    monkeypatch.setattr(agent_utils, "load_agent_config", lambda aid: agent_cfgs.get(aid, {}))
    monkeypatch.setattr(
        lss,
        "card_holders",
        lambda: [{"alias": "model_warm", "kind": "inference", "engine": "llama-server"}],
    )

    svc = _make_group_service(agent_cfgs, live_provider_aliases=())
    # Strip `.supervisor` from provider so card_holders() is the sole source of loaded status
    svc.llm_manager.providers["model_warm"] = SimpleNamespace()
    executed = []

    async def _fake_invoke(group_id, text, sender_name, aid, trigger_message_id=None, mention_depth=0, asker=None,
                           sender_node_id=None):
        executed.append(aid)

    svc._invoke_agent_in_group = _fake_invoke

    async def _run():
        await svc._handle_group_agent_mentions("group-1", "@all check", "Mike")
        pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        if pending:
            await asyncio.gather(*pending)

    asyncio.run(_run())
    # agent_local uses local loaded model_warm -> first; agent_cold & agent_remote are not locally loaded
    assert executed[0] == "agent_local"
    assert set(executed[1:]) == {"agent_cold", "agent_remote"}
