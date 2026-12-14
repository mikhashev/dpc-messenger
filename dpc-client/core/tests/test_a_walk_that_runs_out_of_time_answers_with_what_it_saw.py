"""search_files, list_dir and search_in_file stop themselves before the loop gives up on the call.

The loop abandons a call at its timeout and cannot stop the worker thread: search_files over
a folder of ~375k files ran 92 s against a 60 s timeout, and the agent read "outcome UNKNOWN"
instead of the 6395 files it had searched (2026-12-11). Now a walk has a time budget taken
from the call's deadline and answers with counts, the reason it stopped and what is left.

No test here waits: the walk's clock is a fake that moves when a file is read or when it is
read itself (CLAUDE.md, Testing).
"""

import re
import time
from pathlib import Path

import pytest

from dpc_client_core.dpc_agent import owner_approval
from dpc_client_core.dpc_agent.tools import core as core_tools
from dpc_client_core.dpc_agent.tools.core import list_dir, search_files
from dpc_client_core.dpc_agent.tools.registry import ToolContext

NEEDLE = "_WALK_BUDGET_NEEDLE"


class _Clock:
    """A walk clock that moves only when told to, or by `step` on every reading."""

    def __init__(self, step: float = 0.0):
        self.t = 0.0
        self.step = step

    def __call__(self) -> float:
        self.t += self.step
        return self.t


@pytest.fixture
def clock(monkeypatch):
    c = _Clock()
    monkeypatch.setattr(core_tools, "_walk_clock", c)
    return c


@pytest.fixture
def reading_costs_a_second(monkeypatch, clock):
    """Every file read moves the walk clock by 1 s."""
    original = Path.read_text

    def read_text(self, *args, **kwargs):
        clock.t += 1.0
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    return clock


def _budget(monkeypatch, budget: float, call_secs: float) -> None:
    monkeypatch.setattr(core_tools, "walk_time_budget", lambda timeout: (budget, call_secs))


def _tree(root: Path, folders: dict, text: str = "nothing here\n", suffix: str = ".txt") -> None:
    for folder, count in folders.items():
        d = root / folder
        d.mkdir(parents=True, exist_ok=True)
        for i in range(count):
            (d / f"f{i:03d}{suffix}").write_text(text, encoding="utf-8")


# ---------------------------------------------------------------------------
# search_files
# ---------------------------------------------------------------------------

def test_a_search_out_of_time_says_what_it_searched_and_that_more_is_left(
        tmp_path, monkeypatch, reading_costs_a_second):
    _budget(monkeypatch, 15.0, 60.0)
    _tree(tmp_path, {"big": 30, "small": 5})

    out = search_files(ToolContext(agent_root=tmp_path), NEEDLE)

    assert out.startswith(f"No matches for pattern '{NEEDLE}' in the 15 files searched; ")
    assert "the walk stopped at its 15 s time budget (this call is given up on at 60 s" in out
    assert "before at least 1 more files (first unread: " in out
    assert "narrow `path` or `include_pattern`" in out
    assert "files seen per folder: big/ (16)" in out
    assert "No matches found" not in out  # never absence over files it did not read


def test_matches_found_before_the_time_ran_out_are_returned(
        tmp_path, monkeypatch, reading_costs_a_second):
    _budget(monkeypatch, 3.0, 60.0)
    _tree(tmp_path, {"a": 10}, text=f"{NEEDLE}\n")

    out = search_files(ToolContext(agent_root=tmp_path), NEEDLE)

    assert "Found 3 matches in 3 files (searched 3 files)" in out
    assert "_Note: the walk stopped at its 3 s time budget" in out
    assert re.search(r"a[\\/]f000\.txt", out)


def test_a_deadline_that_passes_while_a_folder_is_listed_still_answers(tmp_path, monkeypatch):
    monkeypatch.setattr(core_tools, "_walk_clock", _Clock(step=1.0))
    _budget(monkeypatch, 0.0, 5.0)
    _tree(tmp_path, {"a": 3})

    out = search_files(ToolContext(agent_root=tmp_path), NEEDLE)

    assert out.startswith(f"No matches for pattern '{NEEDLE}' in the 0 files searched; ")
    assert "before files it had no time to count" in out


def test_a_stop_on_a_file_closed_to_this_turn_does_not_name_it(
        tmp_path, monkeypatch, reading_costs_a_second):
    _budget(monkeypatch, 2.0, 60.0)
    _tree(tmp_path, {"a": 2, "secret": 5})
    monkeypatch.setattr(core_tools, "closed_to_this_turn",
                        lambda ctx, p: "closed" if "secret" in p.parts else None)
    ctx = ToolContext(agent_root=tmp_path)
    ctx.open_groups = frozenset()  # a gated turn

    out = search_files(ctx, NEEDLE)

    assert "in the 2 files searched" in out
    assert "before files it had no time to count" in out
    assert "secret" not in out and "files seen per folder: a/ (2)" in out


def test_the_read_limit_counts_the_rest_exactly_when_there_is_time(tmp_path, monkeypatch, clock):
    _budget(monkeypatch, 45.0, 60.0)
    monkeypatch.setattr(core_tools, "SEARCH_MAX_TOTAL_BYTES", 10 * 1024)
    _tree(tmp_path, {"a": 4, "b": 6}, text="x" * 4000)

    out = search_files(ToolContext(agent_root=tmp_path), NEEDLE)

    # 4000 bytes a file under a 10 KB cap: two files read, eight left.
    assert "in the 2 files searched; the walk stopped at the 0 MB read limit" in out
    assert "before 8 more files (first unread: " in out
    assert "at least" not in out
    assert "files seen per folder: b/ (6), a/ (4)" in out


def test_the_count_after_the_read_limit_stops_when_its_time_runs_out(tmp_path, monkeypatch, clock):
    _budget(monkeypatch, 45.0, 60.0)
    monkeypatch.setattr(core_tools, "SEARCH_MAX_TOTAL_BYTES", 10 * 1024)
    monkeypatch.setattr(core_tools, "SEARCH_COUNT_MAX_SEC", 0.0)
    _tree(tmp_path, {"a": 10}, text="x" * 4000)

    out = search_files(ToolContext(agent_root=tmp_path), NEEDLE)

    assert re.search(r"before at least 1 more files \(first unread: a.f002\.txt; "
                     r"counting the rest stopped when its time ran out\)", out)


def test_the_result_limit_names_the_rest_without_the_narrowing_hint(tmp_path, monkeypatch, clock):
    _budget(monkeypatch, 45.0, 60.0)
    _tree(tmp_path, {"a": 5}, text=f"{NEEDLE}\n")

    out = search_files(ToolContext(agent_root=tmp_path), NEEDLE, max_results=2)

    assert "Found 2 matches in 2 files (searched 2 files)" in out
    assert "the walk stopped at 2 results" in out and "before 3 more files" in out
    assert "narrow `path`" not in out


def test_include_pattern_counts_only_its_own_files_when_the_time_runs_out(
        tmp_path, monkeypatch, reading_costs_a_second):
    _budget(monkeypatch, 4.0, 60.0)
    _tree(tmp_path, {"code": 10}, suffix=".py")
    _tree(tmp_path, {"code": 10}, suffix=".md")

    out = search_files(ToolContext(agent_root=tmp_path), NEEDLE, include_pattern="*.py")

    assert "in the 4 files searched" in out
    assert "files seen per folder: code/ (5)" in out  # four read, the fifth first unread
    assert ".md" not in out


def test_an_empty_folder_and_a_wide_tree_of_small_files_finish_without_a_note(tmp_path, monkeypatch, clock):
    _budget(monkeypatch, 45.0, 60.0)
    (tmp_path / "empty").mkdir()
    ctx = ToolContext(agent_root=tmp_path)

    assert search_files(ctx, NEEDLE, path="empty") == f"No matches found for pattern '{NEEDLE}' in 0 files"

    _tree(tmp_path / "wide", {f"d{i:02d}": 40 for i in range(25)}, text="tiny\n")
    out = search_files(ctx, NEEDLE, path="wide")
    assert out == f"No matches found for pattern '{NEEDLE}' in 1000 files"


def test_the_loops_deadline_sets_the_budget(tmp_path, monkeypatch, reading_costs_a_second):
    # The real derivation, through the deadline the loop sets on the worker thread.
    _tree(tmp_path, {"a": 40})

    out = owner_approval.run_with_call_deadline(
        time.monotonic() + 20, search_files, ToolContext(agent_root=tmp_path), NEEDLE)

    # 20 s left, a quarter of it (at least 5 s) kept for the answer.
    assert re.search(r"the walk stopped at its (14\.9|15) s time budget "
                     r"\(this call is given up on at (19\.9|20) s", out)
    assert "in the 15 files searched" in out


def test_the_budget_keeps_a_margin_below_the_calls_deadline(monkeypatch):
    budget, secs = core_tools.walk_time_budget(60)
    assert (budget, secs) == (45.0, 60.0)  # outside a loop: the tool's own timeout
    assert core_tools.walk_time_budget(16)[0] == 11.0  # the 5 s floor wins under 20 s

    # A frozen clock (CLAUDE.md): `now + 100 - now` on the real one came out one ulp over
    # 100 in a full-suite run.
    monkeypatch.setattr(time, "monotonic", lambda: 1000.0)
    budget, secs = owner_approval.run_with_call_deadline(
        1100.0, core_tools.walk_time_budget, 60)
    assert (budget, secs) == (75.0, 100.0)  # the deadline, not 60

    budget, secs = owner_approval.run_with_call_deadline(
        1003.0, core_tools.walk_time_budget, 60)
    assert (budget, secs) == (0.0, 3.0)

    budget, secs = owner_approval.run_with_call_deadline(
        999.0, core_tools.walk_time_budget, 60)
    assert (budget, secs) == (0.0, 0.0)  # a deadline already gone


def test_the_search_tool_is_registered_with_the_timeout_its_budget_reads():
    entries = {e.name: e for e in core_tools.get_tools()}
    assert entries["search_files"].timeout_sec == core_tools.SEARCH_FILES_TIMEOUT_SEC
    assert entries["list_dir"].timeout_sec == core_tools.LIST_DIR_TIMEOUT_SEC


# ---------------------------------------------------------------------------
# list_dir
# ---------------------------------------------------------------------------

def test_a_recursive_listing_out_of_time_says_it_is_a_lower_bound(tmp_path, monkeypatch):
    monkeypatch.setattr(core_tools, "_walk_clock", _Clock(step=1.0))
    _budget(monkeypatch, 120.0, 30.0)
    _tree(tmp_path, {"a": 50, "b": 50, "c": 50})

    out = list_dir(ToolContext(agent_root=tmp_path), ".", recursive=True)

    m = re.search(r"\.\.\. \(at least (\d+) items; the listing stopped at its 120 s time budget", out)
    assert m and 3 < int(m.group(1)) < 153
    assert "list a subfolder or drop recursive" in out
    assert "items seen per folder: a/ (50)" in out


def test_a_recursive_listing_with_time_left_counts_everything(tmp_path, monkeypatch, clock):
    _budget(monkeypatch, 22.5, 30.0)
    _tree(tmp_path, {"a": 150, "b": 100})

    out = list_dir(ToolContext(agent_root=tmp_path), ".", recursive=True)

    lines = out.split("\n\n")[0].splitlines()
    assert len(lines) == core_tools.LIST_DIR_SHOWN
    assert out.endswith("... (252 total items)")  # two folders and 250 files
    assert "time budget" not in out


def test_a_flat_listing_keeps_its_case_blind_order_and_sizes(tmp_path, monkeypatch, clock):
    _budget(monkeypatch, 22.5, 30.0)
    (tmp_path / "b.txt").write_bytes(b"12345")
    (tmp_path / "A.txt").write_bytes(b"1")
    (tmp_path / "c").mkdir()

    out = list_dir(ToolContext(agent_root=tmp_path), ".")

    assert out.splitlines() == ["📄 A.txt (1 bytes)", "📄 b.txt (5 bytes)", "📁 c/"]


def test_a_flat_listing_out_of_time_does_not_suggest_recursive(tmp_path, monkeypatch):
    monkeypatch.setattr(core_tools, "_walk_clock", _Clock(step=1.0))
    _budget(monkeypatch, 5.0, 30.0)
    _tree(tmp_path, {".": 20})

    out = list_dir(ToolContext(agent_root=tmp_path), ".")

    assert "the listing stopped at its 5 s time budget" in out
    assert "list a subfolder" in out and "recursive" not in out


# ---------------------------------------------------------------------------
# search_in_file: streamed, so a file of any size answers within the call's time
# ---------------------------------------------------------------------------

def _old_search_in_file(text: str, pattern: str, context_lines: int) -> list:
    """The pre-streaming body (whole file, splitlines), kept here as the reference."""
    lines = text.splitlines()
    out = []
    for i, line in enumerate(lines):
        if re.search(pattern, line, re.IGNORECASE):
            for j in range(max(0, i - context_lines), min(len(lines), i + context_lines + 1)):
                prefix = ">>>" if j == i else "   "
                out.append(f"{prefix} {j + 1:4d}: {lines[j][:300]}" + ("..." if len(lines[j]) > 300 else ""))
    return out


@pytest.mark.parametrize("context_lines", [0, 1, 2, 5])
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_a_streamed_search_in_file_answers_as_the_whole_file_read_did(
        tmp_path, monkeypatch, clock, context_lines, newline):
    _budget(monkeypatch, 22.5, 30.0)
    rows = [f"row {i}" for i in range(40)]
    for i in (0, 3, 4, 9, 20, 22, 39):  # first line, neighbours, overlaps, last line
        rows[i] += f" {NEEDLE}"
    rows[30] = "y" * 400 + NEEDLE  # a long line is cut at 300 characters
    text = newline.join(rows) + newline
    (tmp_path / "f.txt").write_bytes(text.encode("utf-8"))

    out = core_tools.search_in_file(ToolContext(agent_root=tmp_path), NEEDLE, "f.txt",
                                    context_lines=context_lines)

    assert out == "## Search in f.txt\n" + "\n".join(_old_search_in_file(text, NEEDLE, context_lines))


def test_search_in_file_out_of_time_returns_what_it_found_and_where_it_stopped(tmp_path, monkeypatch):
    monkeypatch.setattr(core_tools, "_walk_clock", _Clock(step=1.0))
    monkeypatch.setattr(core_tools, "SEARCH_IN_FILE_CHECK_EVERY", 100)
    _budget(monkeypatch, 2.0, 30.0)
    rows = [f"row {i}" + (f" {NEEDLE}" if i in (5, 150, 250) else "") for i in range(1000)]
    (tmp_path / "big.log").write_text("\n".join(rows) + "\n", encoding="utf-8")
    ctx = ToolContext(agent_root=tmp_path)

    out = core_tools.search_in_file(ctx, NEEDLE, "big.log", context_lines=0)

    # The clock is read at the start (1), at line 0 (2) and at line 100 (3 = 1 + 2): stop.
    assert ">>>    6: row 5" in out and "row 150" not in out
    assert "_Note: the search stopped at its 2 s time budget (this call is given up on at 30 s)" in out
    assert "100 lines of a 0.0 MB file; the rest was not searched_" in out

    empty = core_tools.search_in_file(ctx, "nowhere-to-be-found", "big.log")
    assert empty.startswith("No matches for pattern 'nowhere-to-be-found' in the first 100 lines of big.log; ")
