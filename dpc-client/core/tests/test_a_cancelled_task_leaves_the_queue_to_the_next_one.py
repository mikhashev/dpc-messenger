"""Cancelling the task under way ended the agent's task processor for good.

`cancel_agent_task` cancelled the processor itself, whose loop then stopped: every task behind
the cancelled one, and every later one, waited until the node was restarted, and the cancelled
one was queued to be tried again. The cancel now ends the run of that task alone.
"""

import asyncio
import json
from types import SimpleNamespace

import pytest
import pytest_asyncio

from dpc_client_core.agent_service import AgentService
from dpc_client_core.dpc_agent.task_queue import TaskQueue

pytestmark = pytest.mark.asyncio

AGENT = "agent_board_1"


async def _until(check, tries=400):
    for _ in range(tries):
        if check():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("it did not happen")


class _Run:
    """An executor that holds a task whose text is `hold` and answers the others."""

    def __init__(self):
        self.begun = []

    async def __call__(self, task):
        self.begun.append(task.data["text"])
        if task.data["text"] == "hold":
            await asyncio.Event().wait()
        return "done"


@pytest_asyncio.fixture
async def queue(tmp_path):
    queue = TaskQueue(tmp_path)
    ended = []
    queue.set_callbacks(on_task_complete=lambda t: ended.append((t.id, t.status, t.error)),
                        on_task_failed=lambda t: ended.append((t.id, t.status, t.error)))
    run = _Run()
    await queue.start_processor(run, poll_interval=0.01)
    yield SimpleNamespace(queue=queue, run=run, ended=ended)
    queue.stop_processor()


async def test_the_next_task_runs_and_the_cancelled_one_is_not_tried_again(queue):
    held = queue.queue.schedule("chat", {"text": "hold"})
    await _until(lambda: queue.run.begun == ["hold"])
    behind = queue.queue.schedule("chat", {"text": "behind"})

    assert queue.queue.cancel_running(held.id) is True
    await _until(lambda: len(queue.ended) == 2)

    assert queue.ended == [(held.id, "failed", "Cancelled"), (behind.id, "completed", None)]
    assert queue.queue.is_running()
    # a later one too, not only the one that waited already
    queue.queue.schedule("chat", {"text": "later"})
    await _until(lambda: queue.run.begun == ["hold", "behind", "later"])


async def test_only_the_task_under_way_can_be_cancelled_so(queue):
    held = queue.queue.schedule("chat", {"text": "hold"})
    waiting = queue.queue.schedule("chat", {"text": "behind"})
    await _until(lambda: queue.run.begun == ["hold"])

    assert queue.queue.cancel_running(waiting.id) is False
    assert queue.queue.cancel_running("no-such-task") is False
    assert queue.ended == []

    queue.queue.cancel_running(held.id)
    await _until(lambda: len(queue.ended) == 2)
    assert queue.queue.cancel_running(held.id) is False, "it has ended"


async def test_stopping_the_queue_is_no_cancel_of_a_person(queue):
    """The node going down leaves the task to be tried again, as before."""
    held = queue.queue.schedule("chat", {"text": "hold"})
    await _until(lambda: queue.run.begun == ["hold"])

    queue.queue.stop_processor()
    await _until(lambda: held.status == "pending")

    assert held.retry_count == 1 and queue.ended == []


# -- the board's commands ----------------------------------------------------

def _service(monkeypatch, home_agents, managers, made):
    class Registry:
        def get_agent(self, agent_id):
            return {"agent_id": agent_id} if agent_id in home_agents else None

    monkeypatch.setattr("dpc_client_core.dpc_agent.utils.AgentRegistry", Registry)

    def get_manager(agent_id):
        managers[agent_id] = made
        return made

    provider = SimpleNamespace(_managers=managers, get_manager=get_manager)
    service = AgentService.__new__(AgentService)
    service.llm_manager = SimpleNamespace(providers={"dpc_agent": provider})
    return service


def _manager(does_start=True):
    manager = SimpleNamespace(_agent=None, starts=0)
    given = []

    async def ensure_started():
        manager.starts += 1
        if does_start:
            manager._agent = SimpleNamespace(
                schedule_task=lambda **kw: given.append(kw) or SimpleNamespace(id="t1", scheduled_at=None))
    manager.ensure_started = ensure_started
    manager.is_starting = lambda: False
    manager.given = given
    return manager


async def test_a_task_given_after_a_restart_starts_the_agent(monkeypatch):
    manager = _manager()
    service = _service(monkeypatch, {AGENT}, {}, manager)

    answer = await service.schedule_agent_task(AGENT, "chat", {"text": "look"})

    assert answer["status"] == "success" and manager.starts == 1
    assert manager.given[0]["data"]["text"] == "look"


async def test_a_task_makes_no_agent_of_a_name_the_node_does_not_know(monkeypatch):
    managers = {}
    service = _service(monkeypatch, {AGENT}, managers, _manager())

    for name in ("agent_gone_1", ""):
        answer = await service.schedule_agent_task(name, "chat", {"text": "look"})
        assert answer["status"] == "error" and "not found" in answer["message"]
    assert managers == {}


async def test_an_agent_that_is_turned_off_says_so(monkeypatch):
    service = _service(monkeypatch, {AGENT}, {}, _manager(does_start=False))

    answer = await service.schedule_agent_task(AGENT, "chat", {"text": "look"})

    assert answer["status"] == "error" and "turned off" in answer["message"]


def _queue_file(tmp_path, monkeypatch, *tasks):
    path = tmp_path / "state" / "task_queue.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"tasks": list(tasks), "updated_at": "x"}), encoding="utf-8")
    monkeypatch.setattr("dpc_client_core.dpc_agent.utils.get_agent_root", lambda _id=None: tmp_path)
    return lambda: json.loads(path.read_text(encoding="utf-8"))["tasks"]


@pytest.mark.parametrize("loaded", [False, True], ids=["not loaded", "loaded and turned off"])
async def test_a_task_of_an_agent_that_is_not_running_is_cancelled_without_starting_it(tmp_path, monkeypatch, loaded):
    manager = _manager()
    managers = {AGENT: manager} if loaded else {}
    service = _service(monkeypatch, {AGENT}, managers, manager)
    due = {"id": "t1", "task_type": "chat", "data": {"text": "look"}, "status": "pending"}
    # a crash left it so; whether it may be repeated is known only to the started agent
    cut = {"id": "t2", "task_type": "own_type", "data": {}, "status": "running"}
    left = _queue_file(tmp_path, monkeypatch, due, cut)

    assert (await service.cancel_agent_task(AGENT, "t1"))["status"] == "success"
    assert left() == [cut]
    again = await service.cancel_agent_task(AGENT, "t1")
    assert again["status"] == "error" and "already completed" in again["message"]
    assert (await service.cancel_agent_task(AGENT, "t2"))["status"] == "success"
    assert left() == []
    assert manager.starts == 0 and managers == ({AGENT: manager} if loaded else {})


async def test_a_cancel_while_the_agent_starts_waits_for_its_queue(tmp_path, monkeypatch):
    manager = _manager()
    service = _service(monkeypatch, {AGENT}, {AGENT: manager}, manager)
    due = {"id": "t1", "task_type": "chat", "data": {"text": "look"}, "status": "pending"}
    left = _queue_file(tmp_path, monkeypatch, due)
    cancelled = []

    async def start_ends():
        manager._agent = SimpleNamespace(queue=SimpleNamespace(cancel=lambda task_id: cancelled.append(task_id) or True))
    manager.is_starting = lambda: manager._agent is None
    manager.ensure_started = start_ends

    assert (await service.cancel_agent_task(AGENT, "t1"))["status"] == "success"
    # through the queue that will run it, and not behind its back
    assert cancelled == ["t1"] and left() == [due]


async def test_a_cancel_does_not_wait_for_the_rest_of_a_start_once_the_agent_is_there(monkeypatch):
    manager = _manager()
    service = _service(monkeypatch, {AGENT}, {AGENT: manager}, manager)
    stopped = []
    manager._agent = SimpleNamespace(queue=SimpleNamespace(
        cancel=lambda task_id: False, cancel_running=lambda task_id: stopped.append(task_id) or True))
    manager.is_starting = lambda: True  # its indexes are still being built

    assert (await service.cancel_agent_task(AGENT, "t1"))["status"] == "success"
    assert stopped == ["t1"] and manager.starts == 0


async def test_a_cancel_after_a_start_that_made_no_agent_takes_the_task_from_the_file(tmp_path, monkeypatch):
    manager = _manager(does_start=False)
    service = _service(monkeypatch, {AGENT}, {AGENT: manager}, manager)
    left = _queue_file(tmp_path, monkeypatch,
                       {"id": "t1", "task_type": "chat", "data": {"text": "look"}, "status": "pending"})
    manager.is_starting = lambda: manager.starts == 0

    assert (await service.cancel_agent_task(AGENT, "t1"))["status"] == "success"
    assert manager.starts == 1 and left() == []


async def test_a_cancel_for_an_agent_with_no_queue_or_of_no_name_makes_nothing(tmp_path, monkeypatch):
    service = _service(monkeypatch, {AGENT}, {}, _manager())
    monkeypatch.setattr("dpc_client_core.dpc_agent.utils.get_agent_root", lambda _id=None: tmp_path)

    assert (await service.cancel_agent_task(AGENT, "t1"))["message"] == "Task not found or already completed"
    for name in ("agent_gone_1", ""):
        assert "not found" in (await service.cancel_agent_task(name, "t1"))["message"]
    assert list(tmp_path.iterdir()) == []


# -- what the board shows ----------------------------------------------------

def _records(tmp_path, monkeypatch, *records):
    (tmp_path / "task_results").mkdir()
    for record in records:
        (tmp_path / "task_results" / f"{record['task_id']}.json").write_text(json.dumps(record), encoding="utf-8")
    monkeypatch.setattr("dpc_client_core.dpc_agent.utils.get_agent_root", lambda _id=None: tmp_path)
    return AgentService.__new__(AgentService)


def _record(task_id, **fields):
    return {"task_id": task_id, "task_type": "chat", "prompt": "look", "response": "seen",
            "started_at": "2026-12-28T12:00:00+00:00", "completed_at": "2026-12-28T12:01:00+00:00", **fields}


async def test_one_run_is_one_row(tmp_path, monkeypatch):
    service = _records(
        tmp_path, monkeypatch,
        _record("t1"), _record("chat-1", conversation_id="t1"),       # the task and its turn
        _record("chat-2", conversation_id=AGENT),                     # a turn of a chat
        _record("chat-3", conversation_id="t9"),                      # a turn whose task left no record
        _record("t4", conversation_id="t4"),                          # a record that names itself
        _record("t5"),
    )

    board = await service.get_agent_tasks(AGENT)

    assert sorted(row["id"] for row in board["completed"]) == ["chat-2", "chat-3", "t1", "t4", "t5"]
    assert board["failed"] == []


async def test_a_task_that_failed_is_shown_as_failed_with_its_reason(tmp_path, monkeypatch):
    service = _records(tmp_path, monkeypatch,
                       _record("t1", status="failed", error="Cancelled", response=""),
                       _record("chat-1", conversation_id="t1"),
                       _record("t2"))

    board = await service.get_agent_tasks(AGENT)

    assert [(row["id"], row["status"], row["result_preview"]) for row in board["failed"]] == [("t1", "failed", "Cancelled")]
    assert [row["id"] for row in board["completed"]] == ["t2"]
    assert board["total_completed"] == 1

    # the whole record: its own status is not the command's
    whole = await service.get_agent_task_result(AGENT, "t1")
    assert (whole["status"], whole["error"], whole["response"]) == ("success", "Cancelled", "")
    whole = await service.get_agent_task_result(AGENT, "t2")
    assert (whole["status"], whole["response"], "error" in whole) == ("success", "seen", False)
    assert (await service.get_agent_task_result(AGENT, "t9"))["status"] == "error"


async def test_the_failure_the_event_log_tells_of_is_one_row_with_its_record(tmp_path, monkeypatch):
    service = _records(tmp_path, monkeypatch, _record("t1", status="failed", error="Cancelled"))
    (tmp_path / "logs").mkdir()
    lines = []
    for task_id in ("t1", "t0"):  # t0 failed before such tasks left a record
        lines += [{"type": "task_start", "ts": "2026-12-28T12:00:00+00:00", "task_id": "chat-1", "text_preview": "look"},
                  {"type": "task_failed", "timestamp": "2026-12-28T12:01:00+00:00",
                   "data": {"task_id": task_id, "task_type": "review", "error": "no model"}}]
    (tmp_path / "logs" / "events.jsonl").write_text("\n".join(map(json.dumps, lines)), encoding="utf-8")

    board = await service.get_agent_tasks(AGENT)

    assert sorted((row["id"], row["type"], row["result_preview"], bool(row["completed_at"])) for row in board["failed"]) == [
        ("t0", "review", "no model", True), ("t1", "chat", "Cancelled", True)]
