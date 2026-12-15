"""`build.py issue`: a board entry is drafted as a GitHub issue, and only a draft with
nothing internal left in it can be published.

The tool lives in tools/backlog/, which no package imports; the tests are here so CI
runs them. Nothing here calls `gh`: every refusal is reached before it.
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "tools" / "backlog"))

import issue_export as ix  # noqa: E402

BOARD = """# Backlog

## OPEN

### A-TEST-WRITES-INTO-THE-REAL-HOME: a test creates a folder in the person's real home (MEDIUM, open, 2026-12-14 — CC, full suite (after the tag), on a run)

- **Observed.** The folder appears during tests/test_a.py, written by a monitor.
- **First step:** Point the monitor at the patched home and add a guard in conftest.
- **Acceptance.** No folder appears in the real home after the suite.
- **axis:** honesty

### NO-FIRST-STEP: an entry with only an observation (LOW, open, 2026-12-14 — CC, review)

- **Observed.** Something.

## DONE — AWAITING OBSERVATION

### ALREADY-DONE: a fixed thing (HIGH, done-awaiting-observation, 2026-12-14 — CC, review)

- **Observed.** It was broken.
- **First step:** Fix it.
"""


def _board(tmp_path, text=BOARD):
    path = tmp_path / "backlog.md"
    path.write_text(text, encoding="utf-8")
    return path


def _draft_file(tmp_path, text):
    path = tmp_path / "draft.md"
    path.write_text(text, encoding="utf-8")
    return path


CLEAN = ("# A test creates a folder in the real home\n\n## What happens\n\n"
         "The folder appears during the test run.\n")


# --- reading the entry -------------------------------------------------------


def test_the_entry_its_section_and_its_fields_are_found():
    heading, section, body = ix.find_entry(BOARD, "A-TEST-WRITES-INTO-THE-REAL-HOME")
    assert section == "OPEN"
    got = ix.fields(body)
    assert got["Observed"].startswith("The folder appears")
    assert got["First step"].startswith("Point the monitor")


def test_a_name_that_is_the_prefix_of_another_is_not_confused_with_it():
    assert ix.find_entry(BOARD, "A-TEST-WRITES")[0] is None


def test_the_draft_drops_the_envelope_and_keeps_the_public_fields():
    heading, _, body = ix.find_entry(BOARD, "A-TEST-WRITES-INTO-THE-REAL-HOME")
    title, text = ix.draft("A-TEST-WRITES-INTO-THE-REAL-HOME", heading, body)
    assert title == "A test creates a folder in the person's real home"
    assert "## What happens" in text and "## What to do" in text and "## Done when" in text
    assert "axis" not in text


def test_a_title_that_starts_with_a_path_keeps_its_case():
    heading = "X: dpc-client/ui/package-lock.json still says 0.27.0 (LOW, open, 2026-12-14 — CC, bump)"
    title, _ = ix.draft("X", heading, ["- **First step:** Regenerate it."])
    assert title.startswith("dpc-client/ui/package-lock.json")


def test_an_entry_in_done_or_without_a_first_step_is_named_as_a_problem():
    _, section, body = ix.find_entry(BOARD, "ALREADY-DONE")
    assert any("not open work" in p for p in ix.entry_problems(section, body))
    _, section, body = ix.find_entry(BOARD, "NO-FIRST-STEP")
    assert any("no First step" in p for p in ix.entry_problems(section, body))


# --- what is found -----------------------------------------------------------


def _kinds(text, tracked=("docs/GLOSSARY.md", "tools/backlog/build.py")):
    return " | ".join(ix.findings(text, tracked=tracked))


def test_internal_references_are_each_found():
    found = _kinds("See backlog.md and ideas/notes, [[OTHER-ENTRY]], team chat 112, "
                   "DPC Project #40, session S2026-09-05.1, dpc-research.")
    for what in ("the private board", "a gitignored folder", "a link to another board entry",
                 "a team chat reference", "a session id", "a private repository"):
        assert what in found


def test_a_team_members_name_is_found_but_cc0_and_a_word_inside_are_not():
    assert "a team member's name: Mike" in _kinds("Mike's call on this.")
    assert "a team member's name: Anti_windows" in _kinds("Anti_windows reviewed it.")
    assert "team member" not in _kinds("Specs are CC0; an antique ArkTS file.")


def test_an_agents_folder_id_and_its_name_are_found_but_a_word_starting_agent_is_not():
    found = _kinds("The history of agent_giga_555659ee was moved aside; Giga noticed.")
    assert "an agent's folder id: agent_giga_555659ee" in found
    assert "a team member's name: Giga" in found
    assert "an agent's folder id: agent_001" in _kinds("Its folder is agent_001.")
    assert "folder id" not in _kinds("The agent_tools module and an agent's turn.")


def test_a_path_with_a_folder_must_be_in_the_repository_and_a_bare_file_name_passes():
    assert "a file not in the repository: docs/NOPE.md" in _kinds("Read docs/NOPE.md first.")
    assert "not in the repository" not in _kinds("Read docs/GLOSSARY.md:12 and build.py.")
    assert "not in the repository" not in _kinds("It writes history.json at run time.")


def test_absolute_paths_are_found_and_the_dpc_home_shorthand_is_not():
    assert "an absolute path" in _kinds(r"Open C:\Users\<user>\x and /home/<user>/y.")
    assert "absolute path" not in _kinds("It writes under ~/.dpc/conversations.")


def test_cyrillic_and_a_bare_issue_number_are_found_and_a_named_one_is_not():
    assert "Cyrillic" in _kinds("This line says привет.")
    assert "a bare issue number" in _kinds("# Title\n\nAs in #12.")
    assert "bare issue number" not in _kinds("# Title\n\nAs in issue #12.")


def test_guide_as_an_ordinary_word_is_not_a_name():
    assert "team member" not in _kinds("Follow the Quick Start Guide and the DPC Agent Guide.")


def test_a_bare_number_at_the_start_of_a_line_is_found_and_a_heading_mark_is_not_a_number():
    assert "a bare issue number" in _kinds("# Title\n\n#12 is the one.")
    assert "bare issue number" not in _kinds("# Title\n\n## What happens\n\nFine.")


def test_a_clean_draft_has_no_finding():
    assert ix.findings(CLEAN, tracked=["docs/GLOSSARY.md"]) == []


# --- the command -------------------------------------------------------------


def test_the_draft_mode_prints_the_draft_and_its_findings_and_writes_nothing(tmp_path, capsys):
    board = _board(tmp_path)
    before = board.read_text(encoding="utf-8")
    assert ix.main(["A-TEST-WRITES-INTO-THE-REAL-HOME"], board) == 0
    out = capsys.readouterr().out
    assert out.startswith("# A test creates a folder")
    assert "finding(s) to clean" in out and "a team member's name: CC" not in out.split("---")[0]
    assert board.read_text(encoding="utf-8") == before


def test_an_unknown_entry_is_refused(tmp_path, capsys):
    assert ix.main(["NO-SUCH-ENTRY"], _board(tmp_path)) == 1


def test_a_dirty_draft_is_refused_and_a_clean_one_passes(tmp_path, capsys):
    board = _board(tmp_path)
    dirty = _draft_file(tmp_path, CLEAN + "\nMike decided this in team chat 40.\n")
    assert ix.main(["A-TEST-WRITES-INTO-THE-REAL-HOME", f"--from-file={dirty}"], board) == 1
    clean = _draft_file(tmp_path, CLEAN)
    assert ix.main(["A-TEST-WRITES-INTO-THE-REAL-HOME", f"--from-file={clean}"], board) == 0


def test_a_draft_without_a_title_line_is_refused(tmp_path, capsys):
    draft = _draft_file(tmp_path, "No title here.\n")
    assert ix.main(["A-TEST-WRITES-INTO-THE-REAL-HOME", f"--from-file={draft}"], _board(tmp_path)) == 2


def test_an_empty_title_is_refused(tmp_path, capsys):
    draft = _draft_file(tmp_path, "#   \n\nBody.\n")
    assert ix.main(["A-TEST-WRITES-INTO-THE-REAL-HOME", f"--from-file={draft}"], _board(tmp_path)) == 2


def test_publish_is_refused_without_a_draft_file_or_without_by(tmp_path, capsys):
    board = _board(tmp_path)
    assert ix.main(["A-TEST-WRITES-INTO-THE-REAL-HOME", "--publish", "--by=CC"], board) == 2
    clean = _draft_file(tmp_path, CLEAN)
    assert ix.main(["A-TEST-WRITES-INTO-THE-REAL-HOME", f"--from-file={clean}", "--publish"], board) == 2


def test_publish_is_refused_when_the_entry_already_records_an_issue(tmp_path, capsys):
    board = _board(tmp_path, BOARD.replace(
        "- **axis:** honesty",
        "- **axis:** honesty\n- **2026-12-15, CC:** GitHub issue: https://example.org/issues/1"))
    clean = _draft_file(tmp_path, CLEAN)
    rc = ix.main(["A-TEST-WRITES-INTO-THE-REAL-HOME", f"--from-file={clean}", "--publish", "--by=CC"], board)
    assert rc == 1
    assert "already records" in capsys.readouterr().out


def test_an_entry_in_done_cannot_be_published_even_from_a_clean_draft(tmp_path, capsys):
    clean = _draft_file(tmp_path, CLEAN)
    assert ix.main(["ALREADY-DONE", f"--from-file={clean}"], _board(tmp_path)) == 1
