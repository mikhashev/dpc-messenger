"""Append-only node action ledger: one structural UTC row per action.

Rotating logs (`dpc-client.log`, `ui.log` at 60 MB local time; `tools.jsonl`,
`events.jsonl` at 10 MB) overwrite history under active traffic and use mixed
timezones. This module provides the long-lived, append-only `actions-YYYY-MM.jsonl`
stream modelled on `node_ledger.py` (`<DPC_HOME>/ledger/actions-YYYY-MM.jsonl`),
recording only structural metadata (`who`, `surface`, `action`, `target`,
`correlation_id`, `outcome`, UTC `ts`) without message bodies or secrets.

Append-only never truncates or renames a partition. A writer killed mid-line
leaves at most one torn tail; the next append writes a leading newline under
the `.lock` sibling and `rows()` skips any unparsable line with a warning.

Append-only holds within a month: the month is the unit of rotation. Month
partitions older than `ACTIONS_KEEP_MONTHS` (12) are removed at backend start by
`ActionLedger.sweep_old_partitions` (Mike's call, 2026-12-11). The usage ledger
`usage-*.jsonl` of `node_ledger.py` is never touched.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, Iterator, List, Optional, Set, Tuple

from . import node_ledger
from .secret_redaction import redact_secrets, redact_secrets_in_text

log = logging.getLogger(__name__)

CORE_FIELDS: Tuple[str, ...] = (
    "ts",
    "who",
    "surface",
    "action",
    "target",
    "correlation_id",
    "outcome",
)

SURFACES: Tuple[str, ...] = (
    "local_api",
    "http_gateway",
    "http_file_server",
    "http_music_stream",
    "ui",
    "cli_bridge",
    "agent_tool",
    "agent_background",
    "approval",
    "telegram",
    "discord",
    "p2p",
    "firewall",
    "system",
)

OUTCOMES: Tuple[str, ...] = (
    "ok",
    "error",
    "denied",
    "approved",
    "rejected",
    "expired",
    "cancelled",
    "rate_limited",
    "ignored",
    "attempt",
)

FORBIDDEN_CONTENT_KEYS: FrozenSet[str] = frozenset(
    {
        "text",
        "content",
        "body",
        "message",
        "messages",
        "prompt",
        "reply",
        "caption",
        "transcript",
        "transcription",
        "stdout",
        "stderr",
        "html",
        "payload",
    }
)

_MONTH_RE = re.compile(r"^\d{4}-\d{2}$")
_PARTITION_NAME_RE = re.compile(r"^actions-(\d{4})-(\d{2})\.jsonl$")

# Mike's call, 2026-12-11 (DPC Project #32): the current month and the 11 before it are
# kept; a partition 12 or more months before the current month is removed at start.
ACTIONS_KEEP_MONTHS = 12
_MAX_META_DEPTH = 8
_APPEND_LOCK = threading.Lock()
_APPROVAL_CALLER: ContextVar[Optional[Tuple[str, Optional[str]]]] = ContextVar(
    "_APPROVAL_CALLER", default=None
)


@contextmanager
def approval_caller(who: str, resolved_via: Optional[str] = None) -> Iterator[None]:
    """Propagate an external approval caller identity (e.g. `tg:<user_id>`) to service resolution."""
    token = _APPROVAL_CALLER.set((who, resolved_via))
    try:
        yield
    finally:
        _APPROVAL_CALLER.reset(token)


def current_approval_caller() -> Optional[Tuple[str, Optional[str]]]:
    """Return the active `(who, resolved_via)` caller tuple if set in this context."""
    return _APPROVAL_CALLER.get()


def action_ledger_dir() -> Path:
    """Where this node keeps its action ledger partitions; honours `DPC_HOME` and test sandboxes."""
    return node_ledger.ledger_dir()


def _require_non_empty_str(name: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name}={value!r} must be a non-empty string")
    return redact_secrets_in_text(value.strip())


def _optional_str(name: str, value: Any) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{name}={value!r} must be a string or None")
    cleaned = value.strip()
    if not cleaned:
        return None
    return redact_secrets_in_text(cleaned)


def _validate_meta_structure(value: Any, depth: int = 0) -> None:
    """Reject forbidden content keys anywhere inside `meta` (depth-bounded)."""
    if depth > _MAX_META_DEPTH:
        raise ValueError(f"action meta exceeds maximum nesting depth of {_MAX_META_DEPTH}")
    if isinstance(value, dict):
        for k, v in value.items():
            key_low = str(k).lower()
            if key_low in FORBIDDEN_CONTENT_KEYS:
                raise ValueError(
                    f"action meta must not carry content field {k!r}; record structural metadata only"
                )
            _validate_meta_structure(v, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _validate_meta_structure(item, depth + 1)


def _clean_meta(meta: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if meta is None:
        return None
    if not isinstance(meta, dict):
        raise ValueError(f"meta={meta!r} must be a dict or None")
    _validate_meta_structure(meta, depth=0)
    sanitized = redact_secrets(meta)
    try:
        json.dumps(sanitized, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"action meta is not JSON-serializable: {exc}") from exc
    return sanitized if sanitized else None


def action_row(
    *,
    who: str,
    surface: str,
    action: str,
    outcome: str,
    target: Optional[str] = None,
    correlation_id: Optional[str] = None,
    at: Optional[datetime] = None,
    agent_id: Optional[str] = None,
    asker: Optional[str] = None,
    reason: Optional[str] = None,
    meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build one validated, secret-free action row in canonical column order."""
    clean_who = _require_non_empty_str("who", who)
    if surface not in SURFACES:
        raise ValueError(f"surface={surface!r} is not one of {SURFACES}")
    clean_action = _require_non_empty_str("action", action)
    if outcome not in OUTCOMES:
        raise ValueError(f"outcome={outcome!r} is not one of {OUTCOMES}")

    if at is None:
        moment = datetime.now(timezone.utc)
    else:
        if not isinstance(at, datetime) or at.tzinfo is None:
            raise ValueError("at must carry a timezone; action rows are recorded in UTC")
        moment = at.astimezone(timezone.utc)

    clean_target = _optional_str("target", target)
    clean_cid = _optional_str("correlation_id", correlation_id)
    clean_agent = _optional_str("agent_id", agent_id)
    clean_asker = _optional_str("asker", asker)
    clean_reason = _optional_str("reason", reason)
    clean_meta = _clean_meta(meta)

    row: Dict[str, Any] = {
        "ts": moment.isoformat(),
        "who": clean_who,
        "surface": surface,
        "action": clean_action,
        "target": clean_target,
        "correlation_id": clean_cid,
        "outcome": outcome,
    }
    if clean_agent is not None:
        row["agent_id"] = clean_agent
    if clean_asker is not None:
        row["asker"] = clean_asker
    if clean_reason is not None:
        row["reason"] = clean_reason
    if clean_meta is not None:
        row["meta"] = clean_meta
    return row


def _single_line(value: Any) -> str:
    return " ".join(str(value).splitlines())


def format_action_line(row: Dict[str, Any]) -> str:
    """Format an action row as a single compact INFO log line without secret-suffix traps."""
    parts = [
        "[ACTION]",
        f"surface={_single_line(row.get('surface', ''))}",
        f"action={_single_line(row.get('action', ''))}",
        f"who={_single_line(row.get('who', ''))}",
        f"outcome={_single_line(row.get('outcome', ''))}",
    ]
    for src_key, label in (
        ("target", "target"),
        ("correlation_id", "cid"),
        ("agent_id", "agent"),
        ("asker", "asker"),
        ("reason", "reason"),
    ):
        val = row.get(src_key)
        if val is not None:
            parts.append(f"{label}={_single_line(val)}")
    return " ".join(parts)


class ActionLedger:
    """Append-only monthly action ledger store (`actions-YYYY-MM.jsonl`)."""

    def __init__(self, directory: Optional[Path] = None):
        self.directory = Path(directory) if directory is not None else action_ledger_dir()

    def partition_for(self, ts: str) -> Path:
        """`actions-YYYY-MM.jsonl` for an ISO-8601 `ts`."""
        if not isinstance(ts, str) or not _MONTH_RE.fullmatch(ts[:7]):
            raise ValueError(f"ts={ts!r} must start with YYYY-MM")
        return self.directory / f"actions-{ts[:7]}.jsonl"

    def partitions(self) -> List[Path]:
        return sorted(self.directory.glob("actions-????-??.jsonl"))

    def sweep_old_partitions(
        self, now: Optional[datetime] = None, keep_months: int = ACTIONS_KEEP_MONTHS
    ) -> List[str]:
        """Delete `actions-YYYY-MM.jsonl` (and its `.lock`) older than `keep_months`; never raises.

        Boundary: with `keep_months=12` the current month and the 11 before it stay;
        the month 12 before the current one is the first removed (now 2026-12 keeps
        2026-01..2026-12 and removes 2025-12 and earlier). Names that do not match
        `actions-YYYY-MM.jsonl` exactly (backups, `usage-*`) are never touched.
        Returns the removed months, oldest first.
        """
        removed: List[str] = []
        try:
            moment = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
            cutoff = moment.year * 12 + (moment.month - 1) - keep_months
            if not self.directory.is_dir():
                return removed
            candidates = sorted(self.directory.iterdir())
        except Exception:
            log.warning("Action ledger retention sweep could not list %s", self.directory, exc_info=True)
            return removed
        for path in candidates:
            m = _PARTITION_NAME_RE.fullmatch(path.name)
            if not m:
                continue
            year, month = int(m.group(1)), int(m.group(2))
            if not 1 <= month <= 12 or year * 12 + (month - 1) > cutoff:
                continue
            try:
                path.unlink()
                lock = path.with_name(path.name + ".lock")
                if lock.exists():
                    lock.unlink()
                removed.append(f"{year:04d}-{month:02d}")
            except Exception:
                log.warning("Action ledger retention sweep could not remove %s", path, exc_info=True)
        if removed:
            log.info(
                "Action ledger retention: removed %d partition(s) older than %d months: %s",
                len(removed), keep_months, ", ".join(removed),
            )
        return removed

    def append(self, row: Dict[str, Any]) -> Optional[Path]:
        """Append one row to its month's partition without ever truncating or raising."""
        try:
            path = self.partition_for(row["ts"])
            self.directory.mkdir(parents=True, exist_ok=True)
            data = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
            with _APPEND_LOCK:
                with node_ledger._partition_lock(path):
                    if node_ledger._ends_mid_line(path):
                        data = b"\n" + data
                    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0)
                    fd = os.open(str(path), flags, 0o644)
                    try:
                        os.write(fd, data)
                    finally:
                        os.close(fd)
            return path
        except Exception:
            log.error(
                "Action row action=%s cid=%s was not written to the action ledger",
                row.get("action"),
                row.get("correlation_id"),
                exc_info=True,
            )
            return None

    def record(self, **kwargs: Any) -> Optional[Dict[str, Any]]:
        """Validate `action_row(**kwargs)` and append it; never raises.

        Returns the written row dict if appended to disk, or `None` if validation
        or writing failed (both logged at ERROR). Callers needing strict validation
        should call `action_row(...)` directly.
        """
        try:
            row = action_row(**kwargs)
        except Exception:
            log.error(
                "Invalid action row (surface=%r action=%r cid=%r) was not written to the action ledger",
                kwargs.get("surface"),
                kwargs.get("action"),
                kwargs.get("correlation_id"),
                exc_info=True,
            )
            return None
        if self.append(row) is None:
            return None
        return row

    def rows(self, month: Optional[str] = None) -> Iterator[Dict[str, Any]]:
        """Yield rows oldest partition first (`month` is `YYYY-MM` to read one)."""
        if month is not None:
            if not isinstance(month, str) or not _MONTH_RE.fullmatch(month):
                raise ValueError(f"month={month!r} must be YYYY-MM")
            paths = [self.directory / f"actions-{month}.jsonl"]
        else:
            paths = self.partitions()
        for path in paths:
            try:
                with path.open("r", encoding="utf-8", errors="replace") as f:
                    for number, line in enumerate(f, 1):
                        if not line.strip():
                            continue
                        try:
                            row = json.loads(line)
                        except json.JSONDecodeError:
                            log.warning("%s:%d is not an action row and was skipped", path, number)
                            continue
                        if isinstance(row, dict):
                            yield row
            except FileNotFoundError:
                continue

    def rows_since(
        self, since: datetime, *, until: Optional[datetime] = None
    ) -> Iterator[Dict[str, Any]]:
        """Yield rows whose `ts` falls in `[since, until]` across month partitions."""
        if not isinstance(since, datetime) or since.tzinfo is None:
            raise ValueError("since must carry a timezone")
        if until is not None and (not isinstance(until, datetime) or until.tzinfo is None):
            raise ValueError("until must carry a timezone")
        since_utc = since.astimezone(timezone.utc)
        until_utc = (until or datetime.now(timezone.utc)).astimezone(timezone.utc)

        months: List[str] = []
        cur = since_utc.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        while cur <= until_utc:
            months.append(cur.strftime("%Y-%m"))
            cur = (cur.replace(day=28) + timedelta(days=4)).replace(day=1)

        for month in months:
            for row in self.rows(month=month):
                ts_val = row.get("ts")
                if not ts_val:
                    continue
                try:
                    row_dt = datetime.fromisoformat(str(ts_val).replace("Z", "+00:00"))
                except ValueError:
                    continue
                if row_dt.tzinfo is None:
                    row_dt = row_dt.replace(tzinfo=timezone.utc)
                if since_utc <= row_dt <= until_utc:
                    yield row

    def query(
        self,
        *,
        month: Optional[str] = None,
        since: Optional[datetime] = None,
        until: Optional[datetime] = None,
        who: Optional[str] = None,
        surface: Optional[str] = None,
        action: Optional[str] = None,
        target: Optional[str] = None,
        correlation_id: Optional[str] = None,
        outcome: Optional[str] = None,
        agent_id: Optional[str] = None,
    ) -> Iterator[Dict[str, Any]]:
        """Stream matching action rows filtered by any combination of fields."""
        stream = self.rows_since(since, until=until) if since is not None else self.rows(month=month)
        filters = (
            ("who", who),
            ("surface", surface),
            ("action", action),
            ("target", target),
            ("correlation_id", correlation_id),
            ("outcome", outcome),
            ("agent_id", agent_id),
        )
        active = [(k, v) for k, v in filters if v is not None]
        for row in stream:
            if all(row.get(k) == v for k, v in active):
                yield row


def default_action_ledger() -> ActionLedger:
    return ActionLedger(action_ledger_dir())


def record_action(*, ledger: Optional[ActionLedger] = None, **kwargs: Any) -> Optional[Dict[str, Any]]:
    return (ledger or default_action_ledger()).record(**kwargs)


def record_and_log(
    logger_obj: logging.Logger,
    *,
    level: int = logging.INFO,
    ledger: Optional[ActionLedger] = None,
    **kwargs: Any,
) -> Optional[Dict[str, Any]]:
    """Record one structural action row and emit its `[ACTION]` log line; never raises."""
    row = record_action(ledger=ledger, **kwargs)
    if row is not None:
        logger_obj.log(level, "%s", format_action_line(row))
    else:
        logger_obj.log(
            max(level, logging.WARNING),
            "[ACTION] surface=%s action=%s who=%s outcome=%s (ledger write skipped)",
            kwargs.get("surface", ""),
            kwargs.get("action", ""),
            kwargs.get("who", ""),
            kwargs.get("outcome", ""),
        )
    return row


DEFAULT_DENIAL_COLLAPSE_WINDOW_SECONDS: float = 60.0


@dataclass
class _RepeatBucket:
    opened_at: float
    logger_obj: logging.Logger
    level: int
    ledger: Optional[ActionLedger]
    base_kwargs: Dict[str, Any]
    repeats: int = 0
    actions: Set[str] = field(default_factory=set)


class RepeatCollapser:
    """Collapse repeated refusal/denial rows per `(surface, who, outcome, reason)` inside a fixed window.

    The first event inside a fixed window (starting at that opening event) is written
    and logged immediately; subsequent events matching `(surface, who, outcome, reason)`
    within `window_seconds` are counted in memory and emitted as one closing row with
    `meta.repeats = N` when the window expires, is evicted, or is flushed on bridge
    shutdown. Bounded by `max_keys` in memory.
    """

    def __init__(
        self,
        *,
        window_seconds: float = DEFAULT_DENIAL_COLLAPSE_WINDOW_SECONDS,
        max_keys: int = 4096,
        clock: Optional[Callable[[], float]] = None,
        schedule_loop_timer: bool = True,
    ) -> None:
        self.window_seconds = float(window_seconds)
        self.max_keys = max(1, int(max_keys))
        self._uses_custom_clock = clock is not None
        self._clock: Callable[[], float] = clock or time.monotonic
        self._schedule_loop_timer = bool(schedule_loop_timer and not self._uses_custom_clock)
        self._lock = threading.Lock()
        self._buckets: Dict[Tuple[str, str, str, str], _RepeatBucket] = {}
        self._timer_handle: Optional[Any] = None

    def _collect_expired_locked(self, now: float) -> List[_RepeatBucket]:
        expired_keys = [
            key
            for key, bucket in self._buckets.items()
            if (now - bucket.opened_at) >= self.window_seconds
        ]
        return [self._buckets.pop(key) for key in expired_keys]

    def _ensure_timer_locked(self, now: float) -> None:
        if not self._schedule_loop_timer:
            return
        if self._timer_handle is not None and not self._timer_handle.cancelled():
            return
        pending_ends = [
            bucket.opened_at + self.window_seconds
            for bucket in self._buckets.values()
            if bucket.repeats > 0
        ]
        if not pending_ends:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        delay = max(0.05, min(pending_ends) - now)
        self._timer_handle = loop.call_later(delay, self._on_timer)

    def _on_timer(self) -> None:
        with self._lock:
            self._timer_handle = None
        self.flush_expired()

    def _emit_summary(self, bucket: _RepeatBucket) -> Optional[Dict[str, Any]]:
        if bucket.repeats <= 0:
            return None
        meta = dict(bucket.base_kwargs.get("meta") or {})
        meta["repeats"] = bucket.repeats
        meta["window_seconds"] = int(round(self.window_seconds))
        if len(bucket.actions) > 1:
            meta["actions"] = sorted(bucket.actions)
        summary_kwargs = dict(bucket.base_kwargs)
        summary_kwargs["meta"] = meta
        return record_and_log(
            bucket.logger_obj,
            level=bucket.level,
            ledger=bucket.ledger,
            **summary_kwargs,
        )

    def record_and_log(
        self,
        logger_obj: logging.Logger,
        *,
        level: int = logging.WARNING,
        ledger: Optional[ActionLedger] = None,
        **kwargs: Any,
    ) -> Optional[Dict[str, Any]]:
        """Write opening row immediately, or fold repeat into the active `(surface, who, outcome, reason)` window."""
        if self.window_seconds <= 0:
            return record_and_log(logger_obj, level=level, ledger=ledger, **kwargs)

        now = self._clock()
        key = (
            str(kwargs.get("surface") or ""),
            str(kwargs.get("who") or ""),
            str(kwargs.get("outcome") or ""),
            str(kwargs.get("reason") or ""),
        )
        to_flush: List[_RepeatBucket] = []

        with self._lock:
            to_flush.extend(self._collect_expired_locked(now))
            bucket = self._buckets.get(key)
            if bucket is not None:
                bucket.repeats += 1
                action_name = kwargs.get("action")
                if action_name:
                    bucket.actions.add(str(action_name))
                self._ensure_timer_locked(now)
                write_opening = False
            else:
                while len(self._buckets) >= self.max_keys:
                    oldest_key = next(iter(self._buckets))
                    to_flush.append(self._buckets.pop(oldest_key))
                base_copy = dict(kwargs)
                if isinstance(base_copy.get("meta"), dict):
                    base_copy["meta"] = dict(base_copy["meta"])
                initial_actions: Set[str] = set()
                if kwargs.get("action"):
                    initial_actions.add(str(kwargs["action"]))
                self._buckets[key] = _RepeatBucket(
                    opened_at=now,
                    logger_obj=logger_obj,
                    level=level,
                    ledger=ledger,
                    base_kwargs=base_copy,
                    repeats=0,
                    actions=initial_actions,
                )
                write_opening = True

        for expired in to_flush:
            self._emit_summary(expired)

        if write_opening:
            return record_and_log(logger_obj, level=level, ledger=ledger, **kwargs)
        return None

    def flush_expired(self) -> List[Dict[str, Any]]:
        """Close any expired windows that accumulated repeats and emit their summary rows."""
        now = self._clock()
        with self._lock:
            expired = self._collect_expired_locked(now)
            self._ensure_timer_locked(now)
        emitted: List[Dict[str, Any]] = []
        for bucket in expired:
            row = self._emit_summary(bucket)
            if row is not None:
                emitted.append(row)
        return emitted

    def flush_all(self) -> List[Dict[str, Any]]:
        """Flush every open bucket with repeats (used on bridge shutdown)."""
        with self._lock:
            if self._timer_handle is not None:
                self._timer_handle.cancel()
                self._timer_handle = None
            buckets = list(self._buckets.values())
            self._buckets.clear()
        emitted: List[Dict[str, Any]] = []
        for bucket in buckets:
            row = self._emit_summary(bucket)
            if row is not None:
                emitted.append(row)
        return emitted
