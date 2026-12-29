"""
DPC Agent Task Queue - Persistent task scheduling and execution.

Adapted from Ouroboros supervisor/queue.py for single-process operation.
Key features:
- Priority-based scheduling
- Delayed execution
- Persistent storage (survives restarts)
- Retry logic with exponential backoff
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

from .utils import utc_now_iso

if TYPE_CHECKING:
    pass

log = logging.getLogger(__name__)

# First retry waits this long, each further one doubles it. Long enough for a
# rate limit or a flapping provider to clear, short enough that a transient
# failure does not park a task for the evening.
RETRY_BACKOFF_BASE_SEC = 30


def _task_type_def(task_type: str):
    """The registered definition for a type, or None if it is custom/unknown."""
    try:
        from .task_types import BUILTIN_TASK_TYPES
        return BUILTIN_TASK_TYPES.get(task_type)
    except Exception:  # pragma: no cover — import cycle guard
        return None


def _restart_safe(task_type: str) -> bool:
    """Whether a type may be repeated after a restart. Unknown types: no."""
    definition = _task_type_def(task_type)
    return bool(getattr(definition, "restart_safe", False))


def _task_timeout(task_type: str) -> int:
    definition = _task_type_def(task_type)
    return int(getattr(definition, "timeout_sec", 0) or DEFAULT_TASK_TIMEOUT_SEC)


# Ceiling for a task whose type declares none.
DEFAULT_TASK_TIMEOUT_SEC = 900

# A task with a time (`scheduled_at`) that was already later than this when the
# queue loaded it from disk is not run but skipped as overdue (Mike's decision,
# 2026-11-25: "an overdue reminder at startup"). Its time passed while the
# process was down: a check_back that wakes an hour after the moment it was for
# answers a situation that has moved on. A task that falls late in a running
# process (the processor was busy, a retry's backoff) still runs.
OVERDUE_SKIP_AFTER_SEC = 10 * 60


class TaskPriority(Enum):
    """Task priority levels."""
    CRITICAL = 0   # User-initiated, immediate
    HIGH = 1       # Scheduled tasks
    NORMAL = 2     # Background tasks
    LOW = 3        # Cleanup, maintenance


class TaskStatus(Enum):
    """Task status values."""
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


def queued_text(data: Optional[Dict[str, Any]]) -> str:
    """The description a task carries, whichever field holds it.

    `text` is the field the chat handler actually reads (`agent.py` `_execute_task`), so a
    task an agent deferred for itself had no preview at all and the board went blank on
    exactly the tasks it exists to show. `message` stays first: that is what the UI
    scheduling form writes.
    """
    data = data or {}
    return data.get("message") or data.get("text") or data.get("task") or data.get("prompt") or ""


def cancel_in_file(agent_root: Path, task_id: str) -> bool:
    """Take a task out of the queue of an agent that is not running; False when it is not there.

    Not through a `TaskQueue`: loading one settles what a crash left "running", and the task
    types that are safe to repeat are known only once their agent has started.
    """
    queue_file = agent_root / "state" / "task_queue.json"
    if not queue_file.exists():
        return False
    data = json.loads(queue_file.read_text(encoding="utf-8"))
    tasks = data.get("tasks", [])
    left = [t for t in tasks if t.get("id") != task_id]
    if len(left) == len(tasks):
        return False
    queue_file.write_text(json.dumps({**data, "tasks": left, "updated_at": utc_now_iso()}, indent=2), encoding="utf-8")
    return True


@dataclass
class Task:
    """A scheduled task for the agent."""
    id: str
    task_type: str
    data: Dict[str, Any]
    priority: str = "normal"  # Store as string for serialization
    status: str = "pending"
    scheduled_at: Optional[str] = None  # ISO timestamp, None = immediate
    created_at: str = field(default_factory=utc_now_iso)
    started_at: Optional[str] = None
    completed_at: Optional[str] = None
    result: Optional[str] = None
    error: Optional[str] = None
    retry_count: int = 0
    max_retries: int = 3

    def get_priority(self) -> TaskPriority:
        """Get priority enum value."""
        try:
            return TaskPriority[self.priority.upper()]
        except KeyError:
            return TaskPriority.NORMAL

    def get_status(self) -> TaskStatus:
        """Get status enum value."""
        try:
            return TaskStatus(self.status)
        except ValueError:
            return TaskStatus.PENDING


class TaskQueue:
    """
    Priority-based task queue with persistence.

    Features:
    - Priority scheduling (CRITICAL > HIGH > NORMAL > LOW)
    - Delayed execution (scheduled_at)
    - Persistent storage (survives restarts)
    - Retry logic with configurable max retries
    """

    # How many tasks may wait at once. Nothing bounded this until 2026-08-24:
    # `schedule` appended, sorted and saved, and no caller counted. The queue is
    # persisted and reloaded, so a runaway did not even need one long session to
    # accumulate — it survived restarts.
    #
    # The number is chosen from the logs rather than from taste. Across 382
    # process starts in the two most recent log files the line
    # «TaskQueue initialized with N pending tasks» read 0 three hundred and
    # seventy-seven times and 1 five times. It has never read more. Fifty is two
    # orders of magnitude above anything observed, which is the point: a ceiling
    # that ordinary use cannot reach, and a runaway cannot pass.
    DEFAULT_MAX_PENDING = 50

    def __init__(self, agent_root: Path, max_pending: Optional[int] = None):
        """
        Initialize task queue.

        Args:
            agent_root: Root directory for agent storage (~/.dpc/agent/)
            max_pending: Ceiling on tasks waiting to run. None takes
                DEFAULT_MAX_PENDING; a value <= 0 means no ceiling, which is what
                a test that wants the old behaviour asks for explicitly.
        """
        self.agent_root = agent_root
        self.max_pending = (
            self.DEFAULT_MAX_PENDING if max_pending is None else int(max_pending)
        )
        self.queue_file = agent_root / "state" / "task_queue.json"
        self.queue_file.parent.mkdir(parents=True, exist_ok=True)

        self._queue: List[Task] = []
        self._running: bool = False
        self._processor_task: Optional[asyncio.Task] = None
        # The task under way with its run, and the id a person asked to cancel.
        self._current: Optional[tuple] = None
        self._cancel_requested: Optional[str] = None
        self._stop_event = asyncio.Event()

        # Callbacks
        self._on_task_start: Optional[Callable[[Task], Any]] = None
        self._on_task_complete: Optional[Callable[[Task], Any]] = None
        self._on_task_failed: Optional[Callable[[Task], Any]] = None
        self._on_task_skipped: Optional[Callable[[Task], Any]] = None
        # Ids of the tasks that were more than OVERDUE_SKIP_AFTER_SEC late when
        # loaded from disk; only these are skipped as overdue at dispatch.
        self._overdue_at_load: set = set()

        self._load_queue()
        log.info(f"TaskQueue initialized with {len(self._queue)} pending tasks")

    def _load_queue(self) -> None:
        """Load persisted queue from disk."""
        if not self.queue_file.exists():
            return

        try:
            data = json.loads(self.queue_file.read_text(encoding="utf-8"))
            recovered = 0
            abandoned = 0
            for item in data.get("tasks", []):
                try:
                    task = Task(**item)
                    # A task caught mid-execution by a restart used to vanish:
                    # mark_running persists status="running", and only "pending"
                    # was re-admitted here — no retry, no failure record, no
                    # trace on the board. With check_back that means a restart
                    # between the person's approval and the wake-up silently
                    # eats a commitment they agreed to.
                    #
                    # Coming back is not a promise to run: a task re-queued here is
                    # pending like any other, and one whose time is already more than
                    # OVERDUE_SKIP_AFTER_SEC past is skipped as overdue at dispatch,
                    # with a line in its chat, not run.
                    if task.status == "running":
                        # Only a type that declared itself safe to repeat comes
                        # back. Everything else reached an unknown point before
                        # the crash — a message may already be posted, a command
                        # already run — so replaying it silently would trade a
                        # lost task for a duplicated side effect. Fail it loudly
                        # instead; that is a worse outcome to nobody and a
                        # visible one to everybody.
                        if _restart_safe(task.task_type):
                            task.status = "pending"
                            task.retry_count += 1
                            task.started_at = None
                            recovered += 1
                        else:
                            task.status = "failed"
                            task.error = (
                                "interrupted by a restart; this task type is not "
                                "declared restart_safe, so it was not repeated"
                            )
                            task.completed_at = utc_now_iso()
                            abandoned += 1
                    if task.status == "pending":
                        self._queue.append(task)
                        if self.overdue_seconds(task) > OVERDUE_SKIP_AFTER_SEC:
                            self._overdue_at_load.add(task.id)
                except Exception as e:
                    log.warning(f"Failed to load task: {e}")

            if abandoned:
                log.warning(
                    "%d task(s) were running when the process last stopped and "
                    "are not restart_safe — marked failed rather than repeated",
                    abandoned,
                )
            if recovered:
                log.warning(
                    "Re-queued %d task(s) that were running when the process last "
                    "stopped — they are retried, unless one is already overdue, which "
                    "is skipped as overdue rather than run", recovered,
                )
            log.info(f"Loaded {len(self._queue)} pending tasks from disk")
        except Exception as e:
            log.error(f"Failed to load task queue: {e}")

    def _save_queue(self) -> None:
        """Persist queue to disk."""
        try:
            data = {
                "tasks": [asdict(t) for t in self._queue],
                "updated_at": utc_now_iso(),
            }
            self.queue_file.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except Exception as e:
            log.error(f"Failed to save task queue: {e}")

    def set_callbacks(
        self,
        on_task_start: Optional[Callable[[Task], Any]] = None,
        on_task_complete: Optional[Callable[[Task], Any]] = None,
        on_task_failed: Optional[Callable[[Task], Any]] = None,
        on_task_skipped: Optional[Callable[[Task], Any]] = None,
    ) -> None:
        """
        Set callback functions for task lifecycle events.

        Args:
            on_task_start: Called when a task starts
            on_task_complete: Called when a task completes successfully
            on_task_failed: Called when a task fails
            on_task_skipped: Called when a task is skipped without running
                (overdue); falls back to on_task_failed when not given
        """
        self._on_task_start = on_task_start
        self._on_task_complete = on_task_complete
        self._on_task_failed = on_task_failed
        self._on_task_skipped = on_task_skipped

    def schedule(
        self,
        task_type: str,
        data: Dict[str, Any],
        priority: TaskPriority = TaskPriority.NORMAL,
        scheduled_at: Optional[datetime] = None,
        task_id: Optional[str] = None,
    ) -> Task:
        """
        Schedule a new task.

        Args:
            task_type: Type of task (e.g., 'chat', 'review', 'reminder')
            data: Task payload
            priority: Task priority
            scheduled_at: When to execute (None = immediate)
            task_id: Optional task ID (auto-generated if None)

        Returns:
            Created task

        Raises:
            RuntimeError: when the queue already holds `max_pending` waiting
                tasks. Refusing is the point: both callers turn an exception into
                a readable message — the tool answers «Error scheduling task: …»
                and the WebSocket command answers `{"status": "error"}` — so the
                agent that asked is told, rather than a task quietly joining a
                pile nobody is watching.
        """
        if self.max_pending > 0:
            pending = sum(1 for t in self._queue if t.status == "pending")
            if pending >= self.max_pending:
                raise RuntimeError(
                    f"Task queue is full: {pending} tasks already waiting "
                    f"(limit {self.max_pending}). Let some run or cancel a few "
                    f"before scheduling more."
                )

        task = Task(
            id=task_id or f"task-{uuid.uuid4().hex[:8]}",
            task_type=task_type,
            data=data,
            priority=priority.name.lower(),
            scheduled_at=scheduled_at.isoformat() if scheduled_at else None,
        )

        # Insert by priority
        self._queue.append(task)
        self._queue.sort(key=lambda t: TaskPriority[t.priority.upper()].value)
        self._save_queue()

        log.info(f"Scheduled task {task.id}: {task_type} (priority={priority.name})")
        return task

    def cancel(self, task_id: str) -> bool:
        """
        Cancel a pending task.

        Args:
            task_id: ID of task to cancel

        Returns:
            True if cancelled, False if not found or already running
        """
        for i, task in enumerate(self._queue):
            if task.id == task_id and task.status == "pending":
                task.status = "cancelled"
                self._queue.pop(i)
                self._save_queue()
                log.info(f"Cancelled task {task_id}")
                return True
        return False

    def cancel_running(self, task_id: str) -> bool:
        """Cancel the run of the task under way, and leave the processor to the next one.

        Cancelling the processor itself ended it for good: the tasks behind this one,
        and every later one, waited until the node was restarted.
        """
        if self._current is None or self._current[0] != task_id or self._current[1].done():
            return False
        self._cancel_requested = task_id
        self._current[1].cancel()
        return True

    def get_next(self) -> Optional[Task]:
        """
        Get next runnable task.

        Returns:
            Next task to execute, or None if no tasks are ready
        """
        now = datetime.utcnow()

        for task in self._queue:
            if task.status != "pending":
                continue

            # Check scheduled time
            if task.scheduled_at:
                try:
                    scheduled = datetime.fromisoformat(task.scheduled_at.replace("Z", "+00:00"))
                    # Remove timezone for comparison
                    if scheduled.tzinfo:
                        scheduled = scheduled.replace(tzinfo=None)
                    if scheduled > now:
                        continue  # Not yet time
                except Exception as e:
                    log.warning(f"Failed to parse scheduled_at for task {task.id}: {e}")

            return task

        return None

    def get_task(self, task_id: str) -> Optional[Task]:
        """Get a task by ID."""
        for task in self._queue:
            if task.id == task_id:
                return task
        return None

    def mark_running(self, task: Task) -> None:
        """Mark task as running."""
        task.status = "running"
        task.started_at = utc_now_iso()
        self._save_queue()

        if self._on_task_start:
            try:
                result = self._on_task_start(task)
                if asyncio.iscoroutine(result):
                    asyncio.create_task(result)
            except Exception as e:
                log.error(f"on_task_start callback error: {e}")

    def mark_complete(self, task: Task, result: str) -> None:
        """Mark task as completed."""
        task.status = "completed"
        task.completed_at = utc_now_iso()
        task.result = result[:10000] if result else None  # Truncate long results

        # Remove from queue
        self._queue = [t for t in self._queue if t.id != task.id]
        self._save_queue()

        log.info(f"Task {task.id} completed successfully")

        if self._on_task_complete:
            try:
                callback_result = self._on_task_complete(task)
                if asyncio.iscoroutine(callback_result):
                    asyncio.create_task(callback_result)
            except Exception as e:
                log.error(f"on_task_complete callback error: {e}")

    def mark_failed(self, task: Task, error: str, is_final: bool = False) -> None:
        """Mark task as failed, potentially retry; `is_final` is not retried."""
        task.retry_count += 1
        task.error = error[:2000] if error else None  # Truncate error message

        if not is_final and task.retry_count < task.max_retries:
            task.status = "pending"
            # The module docstring promised exponential backoff and there was
            # none: the one-second poll picked the task straight back up, three
            # times, then dropped it. A failure that needs a moment to clear
            # never got one.
            delay = RETRY_BACKOFF_BASE_SEC * (2 ** (task.retry_count - 1))
            task.scheduled_at = (
                datetime.now(timezone.utc) + timedelta(seconds=delay)
            ).isoformat()
            log.warning(
                f"Task {task.id} failed, retry {task.retry_count}/{task.max_retries} "
                f"in {delay}s: {error[:200]}"
            )
        else:
            task.status = "failed"
            task.completed_at = utc_now_iso()
            # Remove from queue
            self._queue = [t for t in self._queue if t.id != task.id]
            log.error(f"Task {task.id} failed permanently: {error[:200]}")

            if self._on_task_failed:
                try:
                    callback_result = self._on_task_failed(task)
                    if asyncio.iscoroutine(callback_result):
                        asyncio.create_task(callback_result)
                except Exception as e:
                    log.error(f"on_task_failed callback error: {e}")

        self._save_queue()

    @staticmethod
    def overdue_seconds(task: Task, now: Optional[datetime] = None) -> float:
        """How many seconds past its `scheduled_at` a task is; 0 for one with no
        time, one not yet due, or a time that cannot be read."""
        if not task.scheduled_at:
            return 0.0
        try:
            scheduled = datetime.fromisoformat(task.scheduled_at.replace("Z", "+00:00"))
        except Exception:
            return 0.0
        if scheduled.tzinfo is None:
            scheduled = scheduled.replace(tzinfo=timezone.utc)
        now = now or datetime.now(timezone.utc)
        return max(0.0, (now - scheduled).total_seconds())

    def mark_skipped(self, task: Task, reason: str) -> None:
        """End a task without running it: status `failed` with the reason as its
        error, no retry. The board and the UI already know a failed task; a new
        status would be one more they would have to learn."""
        task.status = "failed"
        task.error = reason[:2000] if reason else "skipped"
        task.completed_at = utc_now_iso()
        self._queue = [t for t in self._queue if t.id != task.id]
        self._save_queue()
        log.warning("Task %s (%s) skipped: %s", task.id, task.task_type, task.error)

        callback = self._on_task_skipped or self._on_task_failed
        if callback:
            try:
                callback_result = callback(task)
                if asyncio.iscoroutine(callback_result):
                    asyncio.create_task(callback_result)
            except Exception as e:
                log.error(f"on_task_skipped callback error: {e}")

    def _skip_if_overdue(self, task: Task) -> bool:
        """Skip `task` when it was already more than OVERDUE_SKIP_AFTER_SEC late when
        the queue loaded it from disk; whether it was. One that fell late since, in
        this process, is not skipped."""
        if task.id not in self._overdue_at_load:
            return False
        self._overdue_at_load.discard(task.id)
        late = self.overdue_seconds(task)
        self.mark_skipped(task, f"overdue: {int(late // 60)} min late, not run")
        return True

    async def start_processor(
        self,
        executor: Callable[[Task], Any],
        poll_interval: float = 1.0,
    ) -> None:
        """
        Start background task processor.

        Args:
            executor: Async function to execute tasks
            poll_interval: Seconds between polls
        """
        if self._running:
            log.warning("Task processor already running")
            return

        self._running = True
        self._stop_event.clear()

        async def _processor_loop():
            log.info("Task processor started")

            while self._running:
                try:
                    task = self.get_next()
                    if task and self._skip_if_overdue(task):
                        continue  # the next due task, if any, without waiting a poll
                    if task:
                        log.info(f"Executing task {task.id}: {task.task_type}")
                        self.mark_running(task)

                        try:
                            # Without a ceiling one stuck task holds the whole
                            # processor forever, and every wake-up behind it
                            # never fires — with nothing in the log to say so.
                            limit = _task_timeout(task.task_type)
                            run = asyncio.ensure_future(executor(task))
                            self._current = (task.id, run)
                            result = await asyncio.wait_for(run, timeout=limit)
                            self.mark_complete(task, str(result) if result else "")
                        except asyncio.TimeoutError:
                            log.error("Task %s exceeded %ds and was abandoned",
                                      task.id, limit)
                            self.mark_failed(task, f"timed out after {limit}s")
                        except asyncio.CancelledError:
                            log.info(f"Task {task.id} cancelled during execution")
                            if self._cancel_requested != task.id or not self._running:
                                self.mark_failed(task, "Cancelled")
                                break
                            self.mark_failed(task, "Cancelled", is_final=True)
                        except Exception as e:
                            self.mark_failed(task, str(e))
                        finally:
                            self._current = None
                            self._cancel_requested = None

                    # Wait for next poll or stop signal
                    try:
                        await asyncio.wait_for(
                            self._stop_event.wait(),
                            timeout=poll_interval
                        )
                        # Stop event was set
                        break
                    except asyncio.TimeoutError:
                        # Poll interval elapsed
                        pass

                except Exception as e:
                    log.error(f"Processor loop error: {e}", exc_info=True)
                    await asyncio.sleep(5)

            log.info("Task processor stopped")
            self._running = False

        self._processor_task = asyncio.create_task(_processor_loop())

    def stop_processor(self) -> None:
        """Stop background task processor."""
        if not self._running:
            return

        log.info("Stopping task processor...")
        self._running = False
        self._stop_event.set()

        if self._processor_task:
            self._processor_task.cancel()
            self._processor_task = None

    def is_running(self) -> bool:
        """Check if processor is running."""
        return self._running

    def get_stats(self) -> Dict[str, Any]:
        """Get queue statistics."""
        pending = [t for t in self._queue if t.status == "pending"]
        running = [t for t in self._queue if t.status == "running"]

        by_type: Dict[str, int] = {}
        for task in pending:
            by_type[task.task_type] = by_type.get(task.task_type, 0) + 1

        return {
            "total_pending": len(pending),
            "total_running": len(running),
            "processor_running": self._running,
            "by_type": by_type,
            "next_task_id": pending[0].id if pending else None,
        }

    def clear_completed(self) -> int:
        """Remove all completed/failed tasks from queue. Returns count removed."""
        initial_count = len(self._queue)
        self._queue = [t for t in self._queue if t.status in ("pending", "running")]
        removed = initial_count - len(self._queue)
        if removed > 0:
            self._save_queue()
            log.info(f"Cleared {removed} completed/failed tasks")
        return removed
