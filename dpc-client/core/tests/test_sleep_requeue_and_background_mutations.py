"""Tests for Sleep Option C synthesis requeue and background agent mutation auditing."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List

import pytest

from dpc_client_core import action_ledger
from dpc_client_core.dpc_agent import events as agent_events
from dpc_client_core.dpc_agent import sleep_pipeline
from dpc_client_core.dpc_agent.consolidation import tier1_consolidate
from dpc_client_core.dpc_agent.skill_reflection import SkillReflector
from dpc_client_core.dpc_agent.sleep_pipeline import run_sleep
from dpc_client_core.dpc_agent.utils import get_agent_root
from dpc_client_core.managers.card_lease import LeaseSkipped, LeaseWouldWaitOnItself
from dpc_client_core.managers.llama_server_supervisor import (
    BackgroundCallSkipped,
    CardQueueRefusal,
    TakenOutOfTheCardQueue,
)
from dpc_client_core.providers.base import EngineCountError
from dpc_client_core.service import CoreService


def _read_jsonl(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _setup_agent_with_archive(
    tmp_path: Path,
    agent_id: str = "agent_sleep_test",
    *,
    filename: str = "2026-12-01T10-00-00_reset_session.json",
) -> tuple[Path, Path]:
    conv_dir = tmp_path / ".dpc" / "conversations" / agent_id
    archive_dir = conv_dir / "archive"
    archive_dir.mkdir(parents=True, exist_ok=True)
    archive_payload = {
        "conversation_id": agent_id,
        "reset_at": "2026-12-01T10:00:00+00:00",
        "messages": [
            {"role": "user", "content": "Hello", "timestamp": "2026-12-01T09:50:00+00:00"},
            {"role": "assistant", "content": "Hi there!", "timestamp": "2026-12-01T09:51:00+00:00"},
        ],
    }
    (archive_dir / filename).write_text(
        json.dumps(archive_payload), encoding="utf-8"
    )
    (conv_dir / "digest.jsonl").write_text(
        json.dumps(
            {
                "archive_file": filename,
                "date": "2026-12-01T10:00:00+00:00",
                "message_count": 2,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    agent_root = get_agent_root(agent_id)
    return conv_dir, agent_root


@pytest.fixture(autouse=True)
def _isolated_sleep_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from dpc_client_core.dpc_agent.knowledge_graph import KnowledgeGraph

    monkeypatch.setenv("DPC_HOME", str(tmp_path / ".dpc"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(KnowledgeGraph, "extract_entities_gliner", lambda self, texts: [])
    sleep_pipeline._SLEEP_PIPELINE_LOCK = asyncio.Lock()
    sleep_pipeline._SYNTHESIS_REQUEUE_MIN_DELAY_S = 0.0
    sleep_pipeline._CARD_FREE_POLL_S = 0.01
    monkeypatch.setattr(sleep_pipeline, "_export_graph_snapshot", lambda *a, **k: None)
    agent_events.reset_event_emitter()


def _valid_phase1_reply() -> str:
    return json.dumps(
        {
            "summary": "Discussed greetings.",
            "key_facts": ["User said hello"],
            "decisions": [],
            "open_questions": [],
            "user_traits": [],
            "emotional_tone": "neutral",
        }
    )


def _valid_synthesis_reply() -> str:
    return json.dumps(
        {
            "morning_brief": {
                "summary": "Brief ready after requeue.",
                "highlights": ["Checked greetings"],
            },
            "sleep_findings": {
                "themes": ["greeting"],
                "patterns": [],
            },
        }
    )


@pytest.mark.asyncio
async def test_synthesis_requeues_without_rerunning_phase1_or_holding_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    conv_dir, agent_root = _setup_agent_with_archive(tmp_path, "agent_optc")

    card_busy = {"busy": True}
    lock_observable_free_during_wait = False
    phases: List[str] = []
    requeued_event = asyncio.Event()

    class _FakeEngine:
        model = "local-qwen"

        def __init__(self):
            self.window_calls = 0

        def counts_on_its_engine(self) -> bool:
            return True

        async def engine_context_window(self) -> int:
            self.window_calls += 1
            if card_busy["busy"]:
                raise EngineCountError("count failed") from CardQueueRefusal(
                    "card held by turn", "chat_model", "llama"
                )
            return 32768

        async def engine_token_count(self, text: str, **kwargs) -> int:
            return max(1, len(text) // 4)

    class _TwoPhaseLLM:
        def __init__(self, engine: _FakeEngine):
            self.default_provider = "sleep_alias"
            self.providers = {"sleep_alias": engine}
            self.phase1_calls = 0
            self.synthesis_calls = 0

        async def query(self, prompt: str, provider_alias=None, **kwargs) -> str:
            if "Synthesize across" in prompt or "morning_brief" in prompt:
                self.synthesis_calls += 1
                return _valid_synthesis_reply()
            self.phase1_calls += 1
            return _valid_phase1_reply()

        def count_tokens(self, text: str, model: str) -> int:
            return max(1, len(text) // 4)

    engine = _FakeEngine()
    llm = _TwoPhaseLLM(engine)

    from dpc_client_core.managers import card_lease

    monkeypatch.setattr(
        card_lease,
        "queue_snapshot",
        lambda: {
            "closed": False,
            "free": False,
            "holders": [{"state": "running", "busy": card_busy["busy"]}],
            "waiters": [{"client": "chat_model"}] if card_busy["busy"] else [],
        },
    )

    async def _progress(current, total, phase, archive_file):
        phases.append(phase)
        if phase == "requeued":
            requeued_event.set()

    async def _release_card_after_lock_check():
        nonlocal lock_observable_free_during_wait
        await asyncio.wait_for(requeued_event.wait(), timeout=5.0)
        await asyncio.sleep(0.02)
        await sleep_pipeline._SLEEP_PIPELINE_LOCK.acquire()
        try:
            lock_observable_free_during_wait = True
        finally:
            sleep_pipeline._SLEEP_PIPELINE_LOCK.release()
        card_busy["busy"] = False
        card_lease._note_changed()

    releaser = asyncio.create_task(_release_card_after_lock_check())
    try:
        result = await asyncio.wait_for(
            run_sleep(
                conv_dir, llm, agent_id="agent_optc", progress_callback=_progress
            ),
            timeout=10.0,
        )
        await asyncio.wait_for(releaser, timeout=5.0)
    finally:
        if not releaser.done():
            releaser.cancel()
            try:
                await releaser
            except asyncio.CancelledError:
                pass

    assert result["status"] == "completed"
    assert llm.phase1_calls == 1, "Phase 1 must NOT re-run when synthesis requeues"
    assert engine.window_calls == 2
    assert llm.synthesis_calls == 1
    assert lock_observable_free_during_wait is True
    assert "requeued" in phases
    assert (conv_dir / "morning_brief.json").exists()
    assert (conv_dir / "sleep_findings.json").exists()
    assert not sleep_pipeline._SLEEP_PIPELINE_LOCK.locked()

    ev_rows = _read_jsonl(agent_root / "logs" / "events.jsonl")
    actions = [r["data"]["action"] for r in ev_rows]
    assert "sleep_synthesis_deferred" in actions
    assert "sleep_completed" in actions
    completed_ev = [r for r in ev_rows if r["data"]["action"] == "sleep_completed"][-1]
    assert completed_ev["data"]["agent_id"] == "agent_optc"
    assert any(
        f.endswith("morning_brief.json")
        for f in completed_ev["data"]["files_changed"]
    )

    ledger_rows = list(
        action_ledger.default_action_ledger().query(surface="agent_background")
    )
    ledger_actions = [r["action"] for r in ledger_rows]
    assert "sleep_synthesis_deferred" in ledger_actions
    assert "sleep_completed" in ledger_actions


@pytest.mark.asyncio
async def test_synthesis_direct_card_queue_refusal_requeues_and_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    conv_dir, _ = _setup_agent_with_archive(tmp_path, "agent_direct_refusal")

    class _QueryRefusingLLM:
        def __init__(self):
            self.default_provider = "local_sleep"
            self.providers = {"local_sleep": SimpleNamespace(model="local-qwen")}
            self.phase1_calls = 0
            self.synth_attempts = 0

        async def query(self, prompt: str, provider_alias=None, **kwargs) -> str:
            if "Synthesize across" in prompt or "morning_brief" in prompt:
                self.synth_attempts += 1
                if self.synth_attempts == 1:
                    raise CardQueueRefusal("card busy", "other_alias", "llama")
                return _valid_synthesis_reply()
            self.phase1_calls += 1
            return _valid_phase1_reply()

        def count_tokens(self, text: str, model: str) -> int:
            return max(1, len(text) // 4)

        def alias_context_window(self, alias: str) -> int:
            return 32768

    llm = _QueryRefusingLLM()
    result = await run_sleep(conv_dir, llm, agent_id="agent_direct_refusal")
    assert result["status"] == "completed"
    assert llm.phase1_calls == 1
    assert llm.synth_attempts == 2


@pytest.mark.asyncio
async def test_sleep_without_card_refusal_runs_once_with_zero_requeues(
    tmp_path: Path,
):
    conv_dir, agent_root = _setup_agent_with_archive(tmp_path, "agent_neighbor")
    phases: List[str] = []

    class _SimpleLLM:
        default_provider = "local_sleep"
        providers = {"local_sleep": SimpleNamespace(model="local-qwen")}

        def __init__(self):
            self.calls = 0

        async def query(self, prompt: str, provider_alias=None, **kwargs) -> str:
            self.calls += 1
            return _valid_phase1_reply() if self.calls == 1 else _valid_synthesis_reply()

        def count_tokens(self, text: str, model: str) -> int:
            return max(1, len(text) // 4)

        def alias_context_window(self, alias: str) -> int:
            return 32768

    async def _progress(c, t, phase, f):
        phases.append(phase)

    llm = _SimpleLLM()
    result = await run_sleep(
        conv_dir, llm, agent_id="agent_neighbor", progress_callback=_progress
    )
    assert result["status"] == "completed"
    assert "requeued" not in phases
    assert llm.calls == 2
    ev_rows = _read_jsonl(agent_root / "logs" / "events.jsonl")
    assert ev_rows[-1]["data"]["synthesis_requeues"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: TakenOutOfTheCardQueue("removed by stop", "alias", "llama"),
        lambda: BackgroundCallSkipped("bg skipped", "alias", "llama"),
        lambda: LeaseSkipped("bg lease skipped", "alias", "llama"),
        lambda: LeaseWouldWaitOnItself("self wait", "alias", "llama"),
    ],
)
async def test_explicit_cancel_and_skip_refusals_do_not_requeue(
    tmp_path: Path, exc_factory
):
    conv_dir, agent_root = _setup_agent_with_archive(tmp_path, "agent_no_requeue")

    class _CancelLLM:
        default_provider = "local_sleep"
        providers = {"local_sleep": SimpleNamespace(model="local-qwen")}

        def __init__(self):
            self.synth_attempts = 0

        async def query(self, prompt: str, provider_alias=None, **kwargs) -> str:
            if "Synthesize across" in prompt or "morning_brief" in prompt:
                self.synth_attempts += 1
                raise EngineCountError("cancelled") from exc_factory()
            return _valid_phase1_reply()

        def count_tokens(self, text: str, model: str) -> int:
            return max(1, len(text) // 4)

        def alias_context_window(self, alias: str) -> int:
            return 32768

    llm = _CancelLLM()
    result = await run_sleep(conv_dir, llm, agent_id="agent_no_requeue")
    assert result["status"] == "error"
    assert llm.synth_attempts == 1
    assert not sleep_pipeline._SLEEP_PIPELINE_LOCK.locked()
    ev_rows = _read_jsonl(agent_root / "logs" / "events.jsonl")
    assert [r["data"]["action"] for r in ev_rows] == ["sleep_failed"]
    assert ev_rows[0]["data"]["synthesis_requeues"] == 0
    ledger_rows = list(
        action_ledger.default_action_ledger().query(
            surface="agent_background", action="sleep_failed"
        )
    )
    assert len(ledger_rows) == 1
    assert ledger_rows[0]["outcome"] == "error"


def test_tier1_consolidation_records_background_mutation(tmp_path: Path):
    agent_root = get_agent_root("agent_consolidate")
    kdir = agent_root / "knowledge"
    kdir.mkdir(parents=True, exist_ok=True)
    old_ts = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat()
    (kdir / "notes.md").write_text("# Old note\nBody\n", encoding="utf-8")
    (kdir / "_meta.json").write_text(
        json.dumps(
            {
                "notes.md": {
                    "created_at": old_ts,
                    "last_accessed": old_ts,
                    "access_count": 1,
                }
            }
        ),
        encoding="utf-8",
    )

    res = tier1_consolidate(kdir)
    assert res["stale_marked"] == 1
    ev_rows = _read_jsonl(agent_root / "logs" / "events.jsonl")
    assert len(ev_rows) == 1
    assert ev_rows[0]["data"]["action"] == "tier1_consolidate"
    assert ev_rows[0]["data"]["agent_id"] == "agent_consolidate"
    assert any(p.endswith("_meta.json") for p in ev_rows[0]["data"]["files_changed"])

    ledger_rows = list(
        action_ledger.default_action_ledger().query(
            surface="agent_background", action="tier1_consolidate"
        )
    )
    assert len(ledger_rows) == 1
    assert ledger_rows[0]["agent_id"] == "agent_consolidate"


def test_skill_reflector_records_outcome_append_and_pending(tmp_path: Path):
    agent_root = get_agent_root("agent_skills")
    skills_dir = agent_root / "skills"
    (skills_dir / "my-skill").mkdir(parents=True, exist_ok=True)
    skill_md = skills_dir / "my-skill" / "SKILL.md"
    skill_md.write_text("# My Skill\n\nInstructions.", encoding="utf-8")
    stats_path = skills_dir / "_stats.json"
    stats_path.write_text("{}", encoding="utf-8")

    class _FakeSkillStore:
        def __init__(self):
            self.skills_dir = skills_dir
            self.stats_path = stats_path

        def record_outcome(self, skill_name: str, success: bool, rounds: int):
            stats = json.loads(stats_path.read_text(encoding="utf-8"))
            stats.setdefault(skill_name, {})["rounds"] = rounds
            stats_path.write_text(json.dumps(stats), encoding="utf-8")

        def load_skill_content(self, skill_name: str) -> str:
            return skill_md.read_text(encoding="utf-8")

        def save_skill(self, skill_name: str, content: str):
            skill_md.write_text(content, encoding="utf-8")

        def get_stats(self) -> Dict[str, Any]:
            return json.loads(stats_path.read_text(encoding="utf-8"))

        def load_manifest(self, skill_name: str):
            return SimpleNamespace(version=1)

    reflector = SkillReflector(
        _FakeSkillStore(), firewall_profile="agent_agent_skills"
    )
    used = reflector.record_outcome(
        {"tool_calls": [{"tool": "execute_skill", "args": {"skill_name": "my-skill"}}]},
        {"rounds": 6},
    )
    assert used == ["my-skill"]
    reflector._apply_append("my-skill", "Use deterministic check", "prevent flakiness")
    reflector._log_pending("my-skill", "Queued idea", "shadow mode")

    ev_rows = _read_jsonl(agent_root / "logs" / "events.jsonl")
    assert [r["data"]["action"] for r in ev_rows] == [
        "skill_outcome_recorded",
        "skill_improved",
        "skill_improvement_pending",
    ]
    assert all(r["data"]["agent_id"] == "agent_skills" for r in ev_rows)
    ledger_rows = list(
        action_ledger.default_action_ledger().query(surface="agent_background")
    )
    assert [r["action"] for r in ledger_rows] == [
        "skill_outcome_recorded",
        "skill_improved",
        "skill_improvement_pending",
    ]


@pytest.mark.asyncio
async def test_service_delete_briefs_and_emit_sleep_event_audit_without_legacy_dir(
    tmp_path: Path,
):
    agent_id = "agent_srv_audit"
    agent_root = get_agent_root(agent_id)
    dpc_home = tmp_path / ".dpc"
    history_path = dpc_home / "conversations" / "group-abc" / "history.json"

    class _FakeMonitor:
        def __init__(self):
            self.message_history = [
                {
                    "message_id": "m-old",
                    "sender_name": "Agent Display",
                    "content": "**Morning Brief (Sleep Consolidation)** old",
                },
                {
                    "message_id": "m-keep",
                    "sender_name": "User",
                    "content": "hello",
                },
            ]

        def rebuild_message_ids(self):
            pass

        def save_history(self):
            history_path.parent.mkdir(parents=True, exist_ok=True)
            history_path.write_text(json.dumps(self.message_history), encoding="utf-8")
            return True

        def _get_history_path(self) -> Path:
            return history_path

    fake_service = SimpleNamespace(
        _get_or_create_conversation_monitor=lambda gid: _FakeMonitor(),
        local_api=SimpleNamespace(broadcast_event=lambda *a, **k: asyncio.sleep(0)),
    )

    deleted = await CoreService._delete_group_briefs(
        fake_service, "group-abc", "Agent Display", agent_id=agent_id
    )
    assert deleted == 1

    await CoreService._emit_sleep_event(
        fake_service,
        agent_id,
        {
            "agent_id": agent_id,
            "status": "awake",
            "result": "completed",
            "sessions_analyzed": 2,
            "morning_brief": {"summary": "secret brief body"},
        },
    )

    assert not (dpc_home / "agent").exists(), "legacy ~/.dpc/agent/ must never be created"

    ev_rows = _read_jsonl(agent_root / "logs" / "events.jsonl")
    assert [r["data"]["action"] for r in ev_rows] == [
        "group_briefs_deleted",
        "sleep_state_changed",
    ]
    assert "morning_brief" not in ev_rows[1]["data"]
    assert ev_rows[0]["data"]["files_changed"] == [str(history_path)]

    ledger_rows = list(
        action_ledger.default_action_ledger().query(surface="agent_background")
    )
    assert [r["action"] for r in ledger_rows] == [
        "group_briefs_deleted",
        "sleep_state_changed",
    ]
    assert "morning_brief" not in (ledger_rows[1].get("meta") or {})


def test_card_is_free_for_sleep_real_holder_shapes(monkeypatch: pytest.MonkeyPatch):
    from dpc_client_core.managers import card_lease

    cases = [
        ({"closed": False, "holders": [{"state": "running", "busy": False}], "waiters": []}, True),
        ({"closed": False, "holders": [{"state": "running", "busy": True}], "waiters": []}, False),
        ({"closed": False, "holders": [], "waiters": []}, True),
        ({"closed": False, "holders": [{"state": "running", "busy": False}], "waiters": [{"client": "x"}]}, False),
        ({"closed": True, "holders": [], "waiters": []}, False),
    ]
    for snap, expected in cases:
        monkeypatch.setattr(card_lease, "queue_snapshot", lambda s=snap: s)
        assert sleep_pipeline._card_is_free_for_sleep() is expected


@pytest.mark.asyncio
async def test_wait_timeout_counts_as_attempt_and_succeeds_on_later_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    conv_dir, agent_root = _setup_agent_with_archive(tmp_path, "agent_timeout_ok")
    monkeypatch.setattr(sleep_pipeline, "_CARD_FREE_WAIT_MAX_S", 0.015)

    busy_state = {"busy": True}
    from dpc_client_core.managers import card_lease

    monkeypatch.setattr(
        card_lease,
        "queue_snapshot",
        lambda: {
            "closed": False,
            "free": False,
            "holders": [{"state": "running", "busy": busy_state["busy"]}],
            "waiters": [],
        },
    )

    outcomes: List[str] = []
    orig_wait = sleep_pipeline._wait_for_card_free

    async def _spy_wait(*a, **k):
        res = await orig_wait(*a, **k)
        outcomes.append(res)
        if len(outcomes) == 2:
            busy_state["busy"] = False
        return res

    monkeypatch.setattr(sleep_pipeline, "_wait_for_card_free", _spy_wait)

    class _LLM:
        default_provider = "local_sleep"
        providers = {"local_sleep": SimpleNamespace(model="local-qwen")}

        def __init__(self):
            self.phase1_calls = 0
            self.synth_attempts = 0

        async def query(self, prompt: str, provider_alias=None, **kwargs) -> str:
            if "Synthesize across" in prompt or "morning_brief" in prompt:
                self.synth_attempts += 1
                if self.synth_attempts == 1:
                    raise EngineCountError("busy") from CardQueueRefusal(
                        "card held by turn", "chat_model", "llama"
                    )
                return _valid_synthesis_reply()
            self.phase1_calls += 1
            return _valid_phase1_reply()

        def count_tokens(self, text: str, model: str) -> int:
            return max(1, len(text) // 4)

        def alias_context_window(self, alias: str) -> int:
            return 32768

    llm = _LLM()
    result = await run_sleep(conv_dir, llm, agent_id="agent_timeout_ok")
    assert result["status"] == "completed"
    assert llm.phase1_calls == 1
    assert llm.synth_attempts == 2
    assert outcomes == ["timeout", "timeout", "free"]
    ev_rows = _read_jsonl(agent_root / "logs" / "events.jsonl")
    completed = [r for r in ev_rows if r["data"]["action"] == "sleep_completed"][-1]
    assert completed["data"]["synthesis_requeues"] == 3


@pytest.mark.asyncio
async def test_wait_exhausts_all_requeue_windows_and_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    conv_dir, agent_root = _setup_agent_with_archive(tmp_path, "agent_timeout_fail")
    monkeypatch.setattr(sleep_pipeline, "_CARD_FREE_WAIT_MAX_S", 0.01)

    from dpc_client_core.managers import card_lease

    monkeypatch.setattr(
        card_lease,
        "queue_snapshot",
        lambda: {
            "closed": False,
            "free": False,
            "holders": [{"state": "running", "busy": True}],
            "waiters": [],
        },
    )

    class _AlwaysRefuseLLM:
        default_provider = "local_sleep"
        providers = {"local_sleep": SimpleNamespace(model="local-qwen")}

        async def query(self, prompt: str, provider_alias=None, **kwargs) -> str:
            if "Synthesize across" in prompt or "morning_brief" in prompt:
                raise EngineCountError("busy") from CardQueueRefusal(
                    "card held by turn", "chat_model", "llama"
                )
            return _valid_phase1_reply()

        def count_tokens(self, text: str, model: str) -> int:
            return max(1, len(text) // 4)

        def alias_context_window(self, alias: str) -> int:
            return 32768

    result = await run_sleep(
        conv_dir, _AlwaysRefuseLLM(), agent_id="agent_timeout_fail"
    )
    assert result["status"] == "error"
    assert not sleep_pipeline._SLEEP_PIPELINE_LOCK.locked()
    ev_rows = _read_jsonl(agent_root / "logs" / "events.jsonl")
    failed = [r for r in ev_rows if r["data"]["action"] == "sleep_failed"][-1]
    assert failed["data"]["synthesis_requeues"] == sleep_pipeline.SYNTHESIS_CARD_REQUEUE_MAX


@pytest.mark.asyncio
async def test_closed_card_queue_aborts_immediately_without_burning_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    conv_dir, agent_root = _setup_agent_with_archive(tmp_path, "agent_closed_abort")

    from dpc_client_core.managers import card_lease

    monkeypatch.setattr(
        card_lease,
        "queue_snapshot",
        lambda: {"closed": True, "free": False, "holders": [], "waiters": []},
    )

    class _RefuseOnceLLM:
        default_provider = "local_sleep"
        providers = {"local_sleep": SimpleNamespace(model="local-qwen")}

        def __init__(self):
            self.synth_attempts = 0

        async def query(self, prompt: str, provider_alias=None, **kwargs) -> str:
            if "Synthesize across" in prompt or "morning_brief" in prompt:
                self.synth_attempts += 1
                raise CardQueueRefusal("card busy", "chat_model", "llama")
            return _valid_phase1_reply()

        def count_tokens(self, text: str, model: str) -> int:
            return max(1, len(text) // 4)

        def alias_context_window(self, alias: str) -> int:
            return 32768

    llm = _RefuseOnceLLM()
    result = await run_sleep(conv_dir, llm, agent_id="agent_closed_abort")
    assert result["status"] == "error"
    assert llm.synth_attempts == 1
    assert not sleep_pipeline._SLEEP_PIPELINE_LOCK.locked()
    ev_rows = _read_jsonl(agent_root / "logs" / "events.jsonl")
    failed = [r for r in ev_rows if r["data"]["action"] == "sleep_failed"][-1]
    assert failed["data"]["synthesis_requeues"] == 1
