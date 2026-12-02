"""Track 2 (Card 3 Backend): `thinking_source` reaches ledger readers and chat payloads.

Verifies that:
1. `node_ledger.summarize()` folds `thinking_source` ("engine", "estimated", and None/unknown -> "none")
   across `by_caller`, `by_alias`, and `by_month`.
2. `node_ledger.usage_by_role()` folds `thinking_source` across `served` (`by_caller`, `by_alias`),
   `consumed` (`by_source`), and `own` (`by_alias`).
3. `dpc_agent.loop.run_llm_loop()` tracks `last_thinking_tokens` and `thinking_source` alongside the
   last non-empty thinking round, and clears stale values if a later round has thinking without counts.
4. `InferenceOrchestrator._execute_remote_inference()` forwards `thinking_source` from peer results.
5. `CoreService._execute_agent_query()` and `CoreService.execute_ai_query()` forward `thinking_source`
   and preserve reported `thinking_tokens` instead of overwriting them with `len(thinking) // 4`.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from dpc_client_core.dpc_agent.loop import run_llm_loop
from dpc_client_core.inference_orchestrator import InferenceOrchestrator
from dpc_client_core.node_ledger import summarize, usage_by_role, usage_row
from dpc_client_core.service import CoreService

SEPT_1 = datetime(2026, 9, 1, 10, 0, tzinfo=timezone.utc)
ALICE = "dpc-node-" + "a" * 32
BOB = "dpc-node-" + "b" * 32


def _row(**overrides):
    fields = dict(
        request_id="req-1",
        caller="agent_001",
        caller_kind="agent",
        alias="strata_looped",
        model="qwen3-looped",
        route="local",
        prompt_tokens=100,
        completion_tokens=50,
        thinking_tokens=20,
        output_includes_thinking="excludes",
        counts_source="engine",
        started_at=SEPT_1,
        duration_s=1.0,
        billing="subscription",
        cost_amount=0.0,
        cost_currency=None,
        cost_basis=None,
    )
    fields.update(overrides)
    return usage_row(**fields)


# --- (1) node_ledger.summarize() -----------------------------------------------------


def test_summarize_folds_thinking_source_by_caller_alias_and_month():
    engine_row = _row(request_id="r1", caller="agent_001", alias="strata_looped", thinking_source="engine")
    estimated_row = _row(request_id="r2", caller="agent_001", alias="strata_stock", thinking_source="estimated")
    none_row = _row(request_id="r3", caller="agent_002", alias="strata_stock", thinking_tokens=None, thinking_source=None)
    # Hand-crafted row carrying an unknown thinking_source string (e.g. from disk) folds under "none".
    unknown_row = {**_row(request_id="r4", caller="agent_002", alias="strata_looped"), "thinking_source": "guessed"}

    result = summarize([engine_row, estimated_row, none_row, unknown_row])

    assert result["by_caller"]["agent_001"]["thinking_source"] == {"engine": 1, "estimated": 1, "none": 0}
    assert result["by_caller"]["agent_002"]["thinking_source"] == {"engine": 0, "estimated": 0, "none": 2}
    assert result["by_alias"]["strata_looped"]["thinking_source"] == {"engine": 1, "estimated": 0, "none": 1}
    assert result["by_alias"]["strata_stock"]["thinking_source"] == {"engine": 0, "estimated": 1, "none": 1}
    assert result["by_month"]["2026-09"]["thinking_source"] == {"engine": 1, "estimated": 1, "none": 2}


# --- (2) node_ledger.usage_by_role() -------------------------------------------------


def test_usage_by_role_folds_thinking_source_across_served_consumed_and_own():
    served_looped = _row(
        request_id="s1",
        caller=ALICE,
        caller_kind="peer",
        alias="strata_looped",
        route="local",
        thinking_source="engine",
        peer_proved=True,
        peer_connection_type="ipv4_direct",
    )
    served_stock = _row(
        request_id="s2",
        caller=ALICE,
        caller_kind="peer",
        alias="strata_stock",
        route="local",
        thinking_source="estimated",
        peer_proved=True,
        peer_connection_type="ipv4_direct",
    )
    consumed_engine = _row(
        request_id="c1",
        caller="agent_001",
        caller_kind="agent",
        alias="bob_glm",
        route="peer",
        served_by=BOB,
        cost_amount=None,
        thinking_source="engine",
    )
    consumed_none = _row(
        request_id="c2",
        caller="agent_001",
        caller_kind="agent",
        alias="bob_glm",
        route="peer",
        served_by=BOB,
        cost_amount=None,
        thinking_tokens=None,
        thinking_source=None,
    )
    own_estimated = _row(
        request_id="o1",
        caller="agent_001",
        caller_kind="agent",
        alias="local_stock",
        route="local",
        thinking_source="estimated",
    )
    own_engine = _row(
        request_id="o2",
        caller="agent_001",
        caller_kind="agent",
        alias="local_looped",
        route="local",
        thinking_source="engine",
    )

    result = usage_by_role([
        served_looped,
        served_stock,
        consumed_engine,
        consumed_none,
        own_estimated,
        own_engine,
    ])

    alice_served = result["served"]["by_caller"][ALICE]
    assert alice_served["thinking_source"] == {"engine": 1, "estimated": 1, "none": 0}
    assert alice_served["by_alias"]["strata_looped"]["thinking_source"] == {"engine": 1, "estimated": 0, "none": 0}
    assert alice_served["by_alias"]["strata_stock"]["thinking_source"] == {"engine": 0, "estimated": 1, "none": 0}
    assert result["served"]["by_alias"]["strata_looped"]["thinking_source"] == {"engine": 1, "estimated": 0, "none": 0}
    assert result["served"]["by_alias"]["strata_stock"]["thinking_source"] == {"engine": 0, "estimated": 1, "none": 0}

    assert result["consumed"]["by_source"][f"remote:{BOB}:bob_glm"]["thinking_source"] == {
        "engine": 1, "estimated": 0, "none": 1,
    }
    assert result["own"]["by_alias"]["local_stock"]["thinking_source"] == {"engine": 0, "estimated": 1, "none": 0}
    assert result["own"]["by_alias"]["local_looped"]["thinking_source"] == {"engine": 1, "estimated": 0, "none": 0}


# --- (3) dpc_agent/loop.py round tracking -------------------------------------------


class _MultiRoundLlm:
    def __init__(self, responses):
        self._responses = list(responses)

    async def chat(self, messages, **kwargs):
        return self._responses.pop(0)


class _NoopTools:
    _ctx = None

    def schemas(self, core_only=False, include_restricted=False):
        return [{"name": "noop"}]

    def get_timeout(self, name):
        return 5

    def execute(self, name, args, ctx=None):
        return "ok"


def test_run_llm_loop_tracks_last_thinking_tokens_and_thinking_source(tmp_path, monkeypatch):
    monkeypatch.setattr("dpc_client_core.dpc_agent.loop.load_agent_config", lambda _name: {})
    llm = _MultiRoundLlm([
        (
            {
                "content": "",
                "thinking": "round 1 thought",
                "tool_calls": [{"id": "call-1", "function": {"name": "noop", "arguments": "{}"}}],
            },
            {"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70, "reasoning_tokens": 11, "thinking_source": "engine"},
        ),
        (
            {"content": "done", "thinking": "round 2 final thought", "tool_calls": []},
            {"prompt_tokens": 80, "completion_tokens": 30, "total_tokens": 110, "reasoning_tokens": 42, "thinking_source": "engine"},
        ),
    ])

    answer, usage, _trace = asyncio.run(run_llm_loop(
        messages=[{"role": "user", "content": "hi"}],
        tools=_NoopTools(),
        llm=llm,
        agent_root=tmp_path,
        emit_progress=lambda *a, **k: None,
        task_id="task-ts-1",
    ))

    assert answer == "done"
    assert usage["thinking"] == "round 2 final thought"
    assert usage["last_thinking_tokens"] == 42
    assert usage["thinking_source"] == "engine"


def test_run_llm_loop_clears_stale_thinking_tokens_and_source_when_later_round_omits_them(tmp_path, monkeypatch):
    monkeypatch.setattr("dpc_client_core.dpc_agent.loop.load_agent_config", lambda _name: {})
    llm = _MultiRoundLlm([
        (
            {
                "content": "",
                "thinking": "round 1 thought",
                "tool_calls": [{"id": "call-1", "function": {"name": "noop", "arguments": "{}"}}],
            },
            {"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70, "reasoning_tokens": 11, "thinking_source": "engine"},
        ),
        (
            {"content": "done", "thinking": "round 2 uncounted thought", "tool_calls": []},
            {"prompt_tokens": 80, "completion_tokens": 30, "total_tokens": 110},
        ),
    ])

    _answer, usage, _trace = asyncio.run(run_llm_loop(
        messages=[{"role": "user", "content": "hi"}],
        tools=_NoopTools(),
        llm=llm,
        agent_root=tmp_path,
        emit_progress=lambda *a, **k: None,
        task_id="task-ts-2",
    ))

    assert usage["thinking"] == "round 2 uncounted thought"
    assert "last_thinking_tokens" not in usage
    assert "thinking_source" not in usage


# --- (4) InferenceOrchestrator._execute_remote_inference() ---------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("thinking_source", ["engine", "estimated", None])
async def test_execute_remote_inference_forwards_thinking_source(thinking_source):
    svc = SimpleNamespace(
        llm_manager=SimpleNamespace(),
        p2p_manager=None,
        _request_inference_from_peer=AsyncMock(return_value={
            "response": "ok",
            "tokens_used": 30,
            "model_max_tokens": 4096,
            "prompt_tokens": 10,
            "response_tokens": 20,
            "thinking": "peer reasoning",
            "thinking_tokens": 14,
            "thinking_source": thinking_source,
        }),
    )
    orch = InferenceOrchestrator(svc)

    res = await orch._execute_remote_inference(
        prompt="hi",
        compute_host="dpc-node-peer",
        model="qwen3",
        provider="peer_alias",
    )

    assert res["thinking"] == "peer reasoning"
    assert res["thinking_tokens"] == 14
    assert res["thinking_source"] == thinking_source


@pytest.mark.asyncio
async def test_execute_remote_inference_handles_non_dict_result_for_thinking_source():
    svc = SimpleNamespace(
        llm_manager=SimpleNamespace(),
        p2p_manager=None,
        _request_inference_from_peer=AsyncMock(return_value="plain text"),
    )
    orch = InferenceOrchestrator(svc)

    res = await orch._execute_remote_inference(
        prompt="hi",
        compute_host="dpc-node-peer",
        model=None,
        provider=None,
    )

    assert res["response"] == "plain text"
    assert res["thinking"] is None
    assert res["thinking_tokens"] is None
    assert res["thinking_source"] is None


# --- (5) CoreService live chat payloads (agent + non-agent) -------------------------


class _FakeMonitor:
    def __init__(self):
        self.message_history = []
        self.instruction_set_name = "general"
        self.token_limit = 0
        self.current_token_count = 0

    def add_message(self, role, content, **kwargs):
        idx = len(self.message_history) + 1
        self.message_history.append({"id": f"msg-{idx}", "msg_index": idx, "role": role, "content": content, **kwargs})

    def save_history(self):
        pass

    def get_last_msg_index(self):
        return len(self.message_history)

    def should_suggest_extraction(self):
        return False

    def get_message_history(self):
        return list(self.message_history)

    def set_token_limit(self, limit):
        self.token_limit = limit

    def set_inference_settings(self, *args, **kwargs):
        pass

    def process_conversation(self, *args, **kwargs):
        pass


def _agent_service(last_usage):
    monitor = _FakeMonitor()
    agent = SimpleNamespace(_last_usage=last_usage, _last_trace={})

    async def _process_message(**kwargs):
        monitor.add_message("assistant", "reply")
        return "reply"

    manager = SimpleNamespace(
        _agent_monitors={"agent_001": monitor},
        _get_or_create_agent_monitor=lambda cid: monitor,
        _get_or_create_agent_for_provider=lambda alias: agent,
        agent=agent,
        process_message=_process_message,
        get_session_state=lambda cid: {"history_tokens": 120, "tokens_limit": 8192},
    )
    provider = SimpleNamespace(_ensure_manager=AsyncMock(), get_manager=lambda aid: manager)
    svc = CoreService.__new__(CoreService)
    svc.llm_manager = SimpleNamespace(providers={"dpc_agent": provider})
    svc.p2p_manager = SimpleNamespace(node_id="dpc-node-me", get_display_name=lambda: "Mike")
    svc.local_api = SimpleNamespace(send_response_to_all=AsyncMock(), broadcast_event=AsyncMock())
    svc.reset_cc_agent_chain = lambda cid: None
    svc.get_cc_display_name = lambda: "CC"
    svc._get_agent_display_name = lambda cid: "Ark"
    svc._check_agent_cc_mention = AsyncMock()
    return svc


# Long enough that len(text) // 4 (30) differs cleanly from reported counts (17).
THINKING_120_CHARS = "x" * 120


@pytest.mark.asyncio
async def test_agent_execute_ai_query_preserves_reported_last_thinking_tokens_and_source():
    svc = _agent_service({
        "model": "qwen3-looped",
        "provider": "strata_looped",
        "thinking": THINKING_120_CHARS,
        "last_thinking_tokens": 17,
        "thinking_source": "engine",
    })

    await svc._execute_agent_query(
        "cmd-1", "hi", "agent_001", include_context=False,
        instruction_set_name="general", agent_llm_provider="strata_looped",
    )

    payload = svc.local_api.send_response_to_all.call_args.kwargs["payload"]
    assert payload["thinking"] == THINKING_120_CHARS
    assert payload["thinking_tokens"] == 17
    assert payload["thinking_source"] == "engine"


@pytest.mark.asyncio
async def test_agent_execute_ai_query_falls_back_to_reasoning_tokens_with_estimated_source():
    svc = _agent_service({
        "model": "qwen3",
        "provider": "strata_stock",
        "thinking": THINKING_120_CHARS,
        "reasoning_tokens": 19,
        "thinking_source": "estimated",
    })

    await svc._execute_agent_query(
        "cmd-2", "hi", "agent_001", include_context=False,
        instruction_set_name="general", agent_llm_provider="strata_stock",
    )

    payload = svc.local_api.send_response_to_all.call_args.kwargs["payload"]
    assert payload["thinking_tokens"] == 19
    assert payload["thinking_source"] == "estimated"


@pytest.mark.asyncio
async def test_agent_execute_ai_query_estimates_only_when_no_token_count_was_reported():
    svc = _agent_service({
        "model": "deepseek",
        "provider": "deepseek_flash",
        "thinking": THINKING_120_CHARS,
    })

    await svc._execute_agent_query(
        "cmd-3", "hi", "agent_001", include_context=False,
        instruction_set_name="general", agent_llm_provider="deepseek_flash",
    )

    payload = svc.local_api.send_response_to_all.call_args.kwargs["payload"]
    assert payload["thinking_tokens"] == len(THINKING_120_CHARS) // 4
    assert payload["thinking_source"] == "estimated"


@pytest.mark.asyncio
async def test_agent_execute_ai_query_leaves_thinking_source_none_without_thinking():
    svc = _agent_service({"model": "deepseek", "provider": "deepseek_flash"})

    await svc._execute_agent_query(
        "cmd-4", "hi", "agent_001", include_context=False,
        instruction_set_name="general", agent_llm_provider="deepseek_flash",
    )

    payload = svc.local_api.send_response_to_all.call_args.kwargs["payload"]
    assert payload["thinking"] is None
    assert payload["thinking_tokens"] is None
    assert payload["thinking_source"] is None


@pytest.mark.asyncio
async def test_non_agent_execute_ai_query_forwards_thinking_source():
    monitor = _FakeMonitor()
    svc = CoreService.__new__(CoreService)
    svc._get_or_create_conversation_monitor = lambda cid, instr=None: monitor
    svc.llm_manager = SimpleNamespace(
        default_provider="strata_looped",
        providers={},
        alias_context_window=lambda alias: 0,
        get_active_model_name=lambda: "qwen3-looped",
        token_count_manager=SimpleNamespace(),
    )
    svc.prompt_manager = SimpleNamespace(assemble_prompt=lambda **kwargs: kwargs["query"])
    svc.local_api = SimpleNamespace(send_response_to_all=AsyncMock(), broadcast_event=AsyncMock())
    svc.send_ai_query = AsyncMock(return_value={
        "response": "hello",
        "model": "qwen3-looped",
        "provider": "strata_looped",
        "compute_host": "local",
        "thinking": "looped reasoning",
        "thinking_tokens": 23,
        "thinking_source": "engine",
    })
    svc.settings = SimpleNamespace(get_auto_knowledge_detection=lambda: False)

    await svc.execute_ai_query(
        prompt="hi",
        command_id="cmd-non-agent",
        conversation_id="local_ai",
        include_context=False,
    )

    payload = svc.local_api.send_response_to_all.call_args.kwargs["payload"]
    assert payload["thinking"] == "looped reasoning"
    assert payload["thinking_tokens"] == 23
    assert payload["thinking_source"] == "engine"
