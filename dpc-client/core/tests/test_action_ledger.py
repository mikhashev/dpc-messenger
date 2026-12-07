"""Append-only node action ledger tests (`actions-YYYY-MM.jsonl`).

Covers schema enforcement, UTC monthly partitioning, no-content guard +
unified secret redaction, crash-torn tail recovery, non-rotating >5 MB writes,
O_BINARY byte identity, stale locks & concurrent appends, cross-month queries,
coexistence with `NodeLedger`, `DPC_HOME`/tmp isolation, non-raising `record()`
return contract on schema or disk failures, and `_SecretRedactingFilter`
compatibility of `format_action_line`.
"""

from __future__ import annotations

import logging
import os
import pathlib
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

import run_service
from dpc_client_core import action_ledger, node_ledger, secret_redaction
from dpc_client_core.action_ledger import (
    ActionLedger,
    FORBIDDEN_CONTENT_KEYS,
    action_row,
    default_action_ledger,
    format_action_line,
    record_action,
)
from dpc_client_core.node_ledger import NodeLedger, usage_row

_LEDGER_DIR_UNPATCHED = node_ledger.ledger_dir

AUGUST = datetime(2026, 8, 31, 23, 59, 59, tzinfo=timezone.utc)
SEPTEMBER = datetime(2026, 9, 1, 0, 0, 1, tzinfo=timezone.utc)
PLUS_SEVEN = timezone(timedelta(hours=7))


@pytest.fixture(autouse=True)
def _clean_runtime_secrets():
    secret_redaction.clear_runtime_secrets()
    yield
    secret_redaction.clear_runtime_secrets()


def test_monthly_partitioning_and_utc_normalization(tmp_path):
    ledger = ActionLedger(tmp_path / "ledger")

    # 2026-09-01 02:00:00+07:00 == 2026-08-31 19:00:00+00:00 -> August partition in UTC!
    utc_aug_from_plus7 = datetime(2026, 9, 1, 2, 0, 0, tzinfo=PLUS_SEVEN)
    r_aug = ledger.record(
        who="ui:mike",
        surface="local_api",
        action="save_firewall_rules",
        target="privacy_rules.json",
        correlation_id="cmd-aug-1",
        outcome="ok",
        at=AUGUST,
    )
    r_aug_plus7 = ledger.record(
        who="ui:mike",
        surface="ui",
        action="click_save",
        target="privacy_rules.json",
        correlation_id="cmd-aug-2",
        outcome="ok",
        at=utc_aug_from_plus7,
    )
    r_sep = ledger.record(
        who="agent_001",
        surface="agent_tool",
        action="run_shell",
        target="pytest",
        correlation_id="cmd-sep-1",
        outcome="ok",
        at=SEPTEMBER,
    )

    assert r_aug is not None and r_aug_plus7 is not None and r_sep is not None
    assert [p.name for p in ledger.partitions()] == [
        "actions-2026-08.jsonl",
        "actions-2026-09.jsonl",
    ]
    assert r_aug_plus7["ts"] == "2026-08-31T19:00:00+00:00"
    assert r_aug["ts"] == "2026-08-31T23:59:59+00:00"
    assert r_sep["ts"] == "2026-09-01T00:00:01+00:00"
    assert [r["correlation_id"] for r in ledger.rows()] == [
        "cmd-aug-1",
        "cmd-aug-2",
        "cmd-sep-1",
    ]
    assert [r["correlation_id"] for r in ledger.rows(month="2026-08")] == [
        "cmd-aug-1",
        "cmd-aug-2",
    ]

    with pytest.raises(ValueError, match="timezone"):
        action_row(
            who="ui:mike",
            surface="local_api",
            action="save_config",
            outcome="ok",
            at=datetime(2026, 9, 1, 12, 0, 0),
        )


def test_column_order_and_schema_enforcement():
    minimal = action_row(
        who="ui:mike",
        surface="local_api",
        action="toggle_sleep",
        outcome="ok",
        at=SEPTEMBER,
    )
    assert list(minimal) == [
        "ts",
        "who",
        "surface",
        "action",
        "target",
        "correlation_id",
        "outcome",
    ]
    assert minimal["target"] is None
    assert minimal["correlation_id"] is None

    full = action_row(
        who="ui:mike",
        surface="approval",
        action="resolve_schedule_approval",
        target="sched-7",
        correlation_id="cid-7",
        outcome="approved",
        at=SEPTEMBER,
        agent_id="agent_001",
        asker="cli:CC",
        reason="owner approved in UI",
        meta={"tool_count": 2},
    )
    assert list(full) == [
        "ts",
        "who",
        "surface",
        "action",
        "target",
        "correlation_id",
        "outcome",
        "agent_id",
        "asker",
        "reason",
        "meta",
    ]

    for bad in (
        dict(who="", surface="local_api", action="x", outcome="ok"),
        dict(who="   ", surface="local_api", action="x", outcome="ok"),
        dict(who="mike", surface="nope", action="x", outcome="ok"),
        dict(who="mike", surface="local_api", action="", outcome="ok"),
        dict(who="mike", surface="local_api", action="x", outcome="bogus"),
        dict(who="mike", surface="local_api", action="x", outcome="ok", target=123),
        dict(who="mike", surface="local_api", action="x", outcome="ok", correlation_id=["bad"]),
        dict(who="mike", surface="local_api", action="x", outcome="ok", agent_id=42),
    ):
        with pytest.raises(ValueError):
            action_row(**bad)


def test_no_content_guard_and_unified_secret_redaction(tmp_path):
    # Every forbidden content key rejected at top level, nested dicts, and lists.
    for key in sorted(FORBIDDEN_CONTENT_KEYS):
        with pytest.raises(ValueError, match="structural metadata only"):
            action_row(who="u", surface="local_api", action="send", outcome="ok", meta={key: "hi"})

    with pytest.raises(ValueError, match="structural metadata only"):
        action_row(
            who="u",
            surface="local_api",
            action="send",
            outcome="ok",
            meta={"details": {"body": "private message"}},
        )
    with pytest.raises(ValueError, match="structural metadata only"):
        action_row(
            who="u",
            surface="local_api",
            action="send",
            outcome="ok",
            meta={"items": [{"transcript": "secret voice"}]},
        )

    # Structural metadata and non-secret keys pass cleanly.
    structural = {
        "text_length": 42,
        "content_chars": 128,
        "status_code": 200,
        "files_changed": ["a.py", "b.py"],
        "idempotency_key": "turn:agent_001:t1",
        "set_key": "general",
    }
    row_ok = action_row(
        who="u",
        surface="agent_tool",
        action="music_propose_job",
        outcome="ok",
        at=SEPTEMBER,
        meta=structural,
    )
    assert row_ok["meta"] == structural

    # Secrets in target, reason, and meta (vendor, Discord O..., Bearer, field name, runtime ws_token)
    ws_tok = "ws_runtime_" + "secret_token_987654"
    secret_redaction.register_runtime_secret(ws_tok)
    sk_secret = "sk-FAKEfake" + "FAKEfakeFAKE0123"
    discord_o = "OTAxMjM0NTY3ODkwMTIzNDU2" + ".AbCdEf." + ("GhIj" * 8)

    ledger = ActionLedger(tmp_path / "ledger")
    row = ledger.record(
        who="cli_bridge:CC",
        surface="http_gateway",
        action="auth_check",
        target=f"https://u:{ws_tok}" + "@host.invalid/v1",
        correlation_id="cid-sec-1",
        outcome="denied",
        at=SEPTEMBER,
        reason=f"Authorization: Bearer {discord_o}",
        meta={
            "api_key": sk_secret,
            "nested": [{"note": f"leaked {sk_secret} and {ws_tok}"}],
        },
    )
    assert row is not None
    raw_disk = ledger.partition_for(row["ts"]).read_text(encoding="utf-8")
    for leak in (ws_tok, sk_secret, discord_o):
        assert leak not in raw_disk
    assert row["meta"]["api_key"] == "<redacted>"


def test_a_torn_last_line_is_skipped_and_never_swallows_next_row(tmp_path, caplog):
    ledger = ActionLedger(tmp_path / "ledger")
    ledger.record(
        who="ui:mike",
        surface="local_api",
        action="cmd_before",
        correlation_id="before-crash",
        outcome="ok",
        at=SEPTEMBER,
    )
    partition = ledger.partition_for(SEPTEMBER.isoformat())
    with partition.open("ab") as f:
        f.write(b'{"ts": "2026-09-01T00:00:02+00:00", "who": "trun')

    ledger.record(
        who="ui:mike",
        surface="local_api",
        action="cmd_after",
        correlation_id="after-restart",
        outcome="ok",
        at=SEPTEMBER,
    )
    with caplog.at_level(logging.WARNING, logger="dpc_client_core.action_ledger"):
        survivors = [r["correlation_id"] for r in ledger.rows()]

    assert survivors == ["before-crash", "after-restart"]
    assert partition.read_bytes().count(b"\n") == 3
    skipped = [r.getMessage() for r in caplog.records if "skipped" in r.getMessage()]
    assert len(skipped) == 1 and ":2 " in skipped[0]


def test_nothing_is_ever_renamed_or_deleted_past_5mb(tmp_path, monkeypatch):
    touched = []

    def _spy(name, original):
        def wrapper(path, *args, **kwargs):
            touched.append((name, pathlib.Path(path).name))
            return original(path, *args, **kwargs)

        return wrapper

    for name in ("rename", "replace", "unlink", "remove"):
        monkeypatch.setattr(os, name, _spy(f"os.{name}", getattr(os, name)))
    for name in ("rename", "replace", "unlink"):
        monkeypatch.setattr(pathlib.Path, name, _spy(f"Path.{name}", getattr(pathlib.Path, name)))

    ledger = ActionLedger(tmp_path / "ledger")
    one_mb = "x" * (1024 * 1024)
    for i in range(6):
        ledger.record(
            who="system",
            surface="agent_background",
            action="bulk_meta_test",
            correlation_id=f"big-{i}",
            outcome="ok",
            at=SEPTEMBER,
            reason=one_mb,
        )

    (partition,) = ledger.partitions()
    assert partition.stat().st_size > 5 * 1024 * 1024
    assert [r["correlation_id"] for r in ledger.rows()] == [f"big-{i}" for i in range(6)]
    assert sorted(p.name for p in (tmp_path / "ledger").iterdir()) == ["actions-2026-09.jsonl"]
    assert [t for t in touched if t[1].endswith(".jsonl")] == []


def test_partition_is_byte_identical_lf_only(tmp_path):
    ledger = ActionLedger(tmp_path / "ledger")
    row = action_row(who="ui:mike", surface="ui", action="stop", outcome="ok", at=SEPTEMBER)
    path = ledger.append(row)
    ledger.append(row)
    raw = path.read_bytes()
    assert b"\r" not in raw
    assert raw.count(b"\n") == 2 and raw.endswith(b"\n")


def test_stale_lock_cleanup_and_concurrent_appends(tmp_path):
    ledger = ActionLedger(tmp_path / "ledger")
    partition = ledger.partition_for(SEPTEMBER.isoformat())
    partition.parent.mkdir(parents=True, exist_ok=True)
    stale = partition.with_name(partition.name + ".lock")
    stale.write_text("", encoding="utf-8")
    old = time.time() - node_ledger.LOCK_STALE_S - 1
    os.utime(stale, (old, old))

    ledger.record(
        who="ui:mike",
        surface="ui",
        action="unlock",
        correlation_id="stale-0",
        outcome="ok",
        at=SEPTEMBER,
    )
    assert not stale.exists()

    errors = []

    def worker(tid: int):
        try:
            for idx in range(25):
                ledger.record(
                    who=f"worker-{tid}",
                    surface="agent_tool",
                    action="tick",
                    correlation_id=f"t{tid}-{idx}",
                    outcome="ok",
                    at=SEPTEMBER,
                )
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(tid,)) for tid in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)
    assert not errors

    cids = [r["correlation_id"] for r in ledger.rows()]
    assert len(cids) == 101
    assert len(set(cids)) == 101


def test_cross_month_rows_since_and_query_correlation_trace(tmp_path):
    ledger = ActionLedger(tmp_path / "ledger")
    t1 = datetime(2026, 8, 31, 23, 59, 50, tzinfo=timezone.utc)
    t2 = datetime(2026, 8, 31, 23, 59, 55, tzinfo=timezone.utc)
    t3 = datetime(2026, 9, 1, 0, 0, 5, tzinfo=timezone.utc)
    t4 = datetime(2026, 9, 1, 0, 0, 10, tzinfo=timezone.utc)

    ledger.record(who="ui:mike", surface="ui", action="click_send", target="agent_001", correlation_id="cid-chain", outcome="ok", at=t1)
    ledger.record(who="ui:mike", surface="local_api", action="send_agent_msg", target="agent_001", correlation_id="cid-chain", outcome="ok", at=t2, agent_id="agent_001")
    ledger.record(who="owner:mike", surface="approval", action="approve_tool", target="run_shell", correlation_id="cid-chain", outcome="approved", at=t3, agent_id="agent_001")
    ledger.record(who="agent_001", surface="agent_tool", action="run_shell", target="pytest", correlation_id="cid-chain", outcome="ok", at=t4, agent_id="agent_001")
    ledger.record(who="cli:CC", surface="cli_bridge", action="send_group", target="group-1", correlation_id="cid-other", outcome="ok", at=t3)

    chain = list(ledger.query(since=t1, until=t4, correlation_id="cid-chain"))
    assert [r["surface"] for r in chain] == ["ui", "local_api", "approval", "agent_tool"]
    assert len(list(ledger.query(agent_id="agent_001"))) == 3
    assert len(list(ledger.query(who="cli:CC", surface="cli_bridge"))) == 1

    with pytest.raises(ValueError, match="timezone"):
        list(ledger.rows_since(datetime(2026, 8, 31, 0, 0, 0)))


def test_coexists_with_node_ledger_and_follows_dpc_home(tmp_path, monkeypatch):
    # Under pytest conftest._node_ledger_in_tmp, default_action_ledger lands in tmp_path
    assert tmp_path in default_action_ledger().directory.parents
    row = record_action(
        who="ui:mike",
        surface="system",
        action="startup_check",
        outcome="ok",
        at=SEPTEMBER,
    )
    assert row is not None
    assert [r["action"] for r in default_action_ledger().rows()] == ["startup_check"]
    assert row["ts"] == "2026-09-01T00:00:01+00:00"

    # Coexistence in the exact same ledger dir: usage-* vs actions-*.
    shared = tmp_path / "shared-ledger"
    a_ledger = ActionLedger(shared)
    n_ledger = NodeLedger(shared)
    a_ledger.record(who="ui:mike", surface="ui", action="click", outcome="ok", at=SEPTEMBER)
    n_ledger.append(
        usage_row(
            request_id="req-coexist",
            caller="agent_001",
            caller_kind="agent",
            alias="ds_flash",
            model="deepseek-chat",
            route="local",
            prompt_tokens=10,
            completion_tokens=5,
            thinking_tokens=None,
            counts_source="engine",
            started_at=SEPTEMBER,
            duration_s=0.1,
            billing="subscription",
            cost_amount=0.0,
        )
    )
    assert [p.name for p in a_ledger.partitions()] == ["actions-2026-09.jsonl"]
    assert [p.name for p in n_ledger.partitions()] == ["usage-2026-09.jsonl"]
    assert len(list(a_ledger.rows())) == 1
    assert len(list(n_ledger.rows())) == 1

    # With node_ledger.ledger_dir unpatched, action_ledger_dir() respects DPC_HOME.
    custom_home = tmp_path / "custom_dpc_home"
    monkeypatch.setenv("DPC_HOME", str(custom_home))
    monkeypatch.setattr(node_ledger, "ledger_dir", _LEDGER_DIR_UNPATCHED)
    assert action_ledger.action_ledger_dir() == custom_home / "ledger"


def test_record_never_raises_and_format_action_line_survives_backstop(tmp_path, caplog):
    ledger = ActionLedger(tmp_path / "ledger")

    # Schema violations via record() log ERROR and return None without raising.
    with caplog.at_level(logging.ERROR, logger="dpc_client_core.action_ledger"):
        bad_surface = ledger.record(
            who="ui:mike", surface="nope", action="x", correlation_id="cid-bad-1", outcome="ok"
        )
        bad_meta = ledger.record(
            who="ui:mike",
            surface="local_api",
            action="x",
            correlation_id="cid-bad-2",
            outcome="ok",
            meta={"text": "private"},
        )
    assert bad_surface is None
    assert bad_meta is None
    assert ledger.partitions() == []
    err_text = "\n".join(r.getMessage() for r in caplog.records if r.levelno == logging.ERROR)
    assert "cid-bad-1" in err_text and "cid-bad-2" in err_text
    caplog.clear()

    # Strict action_row() still raises on invalid schema.
    with pytest.raises(ValueError):
        action_row(who="ui:mike", surface="nope", action="x", outcome="ok")

    # Disk fault via both append() and record(): log ERROR and return None.
    blocking_file = tmp_path / "not-a-dir"
    blocking_file.write_text("x", encoding="utf-8")
    broken_ledger = ActionLedger(blocking_file / "ledger")
    with caplog.at_level(logging.ERROR, logger="dpc_client_core.action_ledger"):
        assert (
            broken_ledger.record(
                who="ui:mike",
                surface="local_api",
                action="save_config",
                correlation_id="cid-disk-err",
                outcome="ok",
                at=SEPTEMBER,
            )
            is None
        )
    assert any("cid-disk-err" in r.getMessage() for r in caplog.records)

    # format_action_line produces a clean single-line string surviving _SecretRedactingFilter intact.
    row_multiline = action_row(
        who="ui:mike",
        surface="approval",
        action="approve_shell",
        target="pytest",
        correlation_id="cid-line-1",
        outcome="approved",
        at=SEPTEMBER,
        agent_id="agent_001",
        asker="CC",
        reason="line1\nline2",
    )
    line = format_action_line(row_multiline)
    assert line.startswith("[ACTION] ")
    assert "\n" not in line and "\r" not in line
    rec = logging.LogRecord("dpc_client_core.action_ledger", logging.INFO, __file__, 1, "%s", (line,), None)
    assert run_service._SecretRedactingFilter().filter(rec) is True
    formatted = logging.Formatter("%(message)s").format(rec)
    assert formatted == line
    assert "<redacted>" not in formatted
    assert "cid=cid-line-1" in formatted


def test_action_ledger_retries_transient_permission_error_on_lock(tmp_path, monkeypatch):
    real_open = os.open
    hits = 0

    def flaky_lock_open(path, flags, mode=0o777, *args, **kwargs):
        nonlocal hits
        if str(path).endswith(".lock") and hits == 0:
            hits += 1
            raise PermissionError(13, "Permission denied")
        return real_open(path, flags, mode, *args, **kwargs)

    monkeypatch.setattr(os, "open", flaky_lock_open)
    ledger = ActionLedger(tmp_path / "ledger")
    row = ledger.record(
        who="ui:mike",
        surface="local_api",
        action="save_config",
        correlation_id="after-perm-retry",
        outcome="ok",
        at=SEPTEMBER,
    )

    assert hits == 1
    assert row is not None
    assert [r["correlation_id"] for r in ledger.rows()] == ["after-perm-retry"]
