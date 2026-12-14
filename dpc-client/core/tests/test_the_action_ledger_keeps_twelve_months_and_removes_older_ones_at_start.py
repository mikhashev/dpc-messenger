"""Retention sweep of `actions-YYYY-MM.jsonl` (Mike's call, 2026-12-11): 12 months kept."""

import logging
from datetime import datetime, timezone
from pathlib import Path

from dpc_client_core import action_ledger
from dpc_client_core.action_ledger import ActionLedger

NOW = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)


def _make(directory: Path, *names: str) -> None:
    for name in names:
        (directory / name).write_text("{}\n", encoding="utf-8")


def _names(directory: Path) -> set:
    return {p.name for p in directory.iterdir()}


def test_exactly_twelve_months_are_kept_and_the_thirteenth_is_removed(tmp_path):
    _make(tmp_path, "actions-2025-11.jsonl", "actions-2025-12.jsonl",
          "actions-2026-01.jsonl", "actions-2026-12.jsonl")
    removed = ActionLedger(tmp_path).sweep_old_partitions(NOW)
    assert removed == ["2025-11", "2025-12"]
    assert _names(tmp_path) == {"actions-2026-01.jsonl", "actions-2026-12.jsonl"}


def test_year_wrap_in_january_keeps_back_to_february_of_last_year(tmp_path):
    jan = datetime(2027, 1, 5, tzinfo=timezone.utc)
    _make(tmp_path, "actions-2026-01.jsonl", "actions-2026-02.jsonl",
          "actions-2026-12.jsonl", "actions-2027-01.jsonl")
    removed = ActionLedger(tmp_path).sweep_old_partitions(jan)
    assert removed == ["2026-01"]
    assert "actions-2026-02.jsonl" in _names(tmp_path)
    assert "actions-2026-12.jsonl" in _names(tmp_path)


def test_lock_sibling_goes_with_its_partition_and_a_lone_lock_of_a_kept_one_stays(tmp_path):
    _make(tmp_path, "actions-2020-01.jsonl", "actions-2020-01.jsonl.lock",
          "actions-2026-12.jsonl", "actions-2026-12.jsonl.lock")
    ActionLedger(tmp_path).sweep_old_partitions(NOW)
    assert _names(tmp_path) == {"actions-2026-12.jsonl", "actions-2026-12.jsonl.lock"}


def test_other_names_and_the_usage_ledger_are_never_touched(tmp_path):
    keep = ["usage-2020-01.jsonl", "actions-2020-01.jsonl.before-fix", "actions-2020-1.jsonl",
            "actions-2020-13.jsonl", "notes-2020-01.jsonl", "actions-2020-01.jsonl.bak"]
    _make(tmp_path, *keep, "actions-2020-01.jsonl")
    removed = ActionLedger(tmp_path).sweep_old_partitions(NOW)
    assert removed == ["2020-01"]
    assert _names(tmp_path) == set(keep)


def test_a_failed_delete_is_logged_and_the_sweep_goes_on(tmp_path, monkeypatch, caplog):
    _make(tmp_path, "actions-2020-01.jsonl", "actions-2020-02.jsonl")
    real_unlink = Path.unlink

    def flaky(self, *a, **kw):
        if self.name == "actions-2020-01.jsonl":
            raise PermissionError("locked")
        return real_unlink(self, *a, **kw)

    monkeypatch.setattr(Path, "unlink", flaky)
    with caplog.at_level(logging.INFO, logger=action_ledger.log.name):
        removed = ActionLedger(tmp_path).sweep_old_partitions(NOW)
    assert removed == ["2020-02"]
    assert "actions-2020-01.jsonl" in _names(tmp_path)
    assert any(r.levelno == logging.WARNING for r in caplog.records)
    assert any(r.levelno == logging.INFO and "2020-02" in r.getMessage() for r in caplog.records)


def test_missing_or_empty_directory_does_nothing_and_logs_nothing(tmp_path, caplog):
    with caplog.at_level(logging.INFO, logger=action_ledger.log.name):
        assert ActionLedger(tmp_path / "absent").sweep_old_partitions(NOW) == []
        assert ActionLedger(tmp_path).sweep_old_partitions(NOW) == []
    assert not caplog.records


def test_nothing_old_means_no_info_line(tmp_path, caplog):
    _make(tmp_path, "actions-2026-06.jsonl")
    with caplog.at_level(logging.INFO, logger=action_ledger.log.name):
        assert ActionLedger(tmp_path).sweep_old_partitions(NOW) == []
    assert not caplog.records
