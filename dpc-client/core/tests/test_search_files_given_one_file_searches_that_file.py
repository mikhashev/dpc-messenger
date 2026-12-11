"""search_files given a file searches that file instead of answering "Not a directory".

Agents named one file as `path` in about 8 % of search_files calls (Ark, Johnny, Warren,
tools.jsonl 2026-12-11) and spent a round on the refusal; Mike chose to search the file
(DPC Project, 2026-12-11). The neighbours: a directory works as before, a file outside the
sandbox is refused as before, a large file points at search_in_file, a binary type is
named, and include_pattern does not hide the file the caller named.
"""

from pathlib import Path

from dpc_client_core.dpc_agent.tools import core as core_tools
from dpc_client_core.dpc_agent.tools.core import search_files
from dpc_client_core.dpc_agent.tools.registry import ToolContext


def _glossary(root: Path) -> Path:
    doc = root / "docs" / "GLOSSARY.md"
    doc.parent.mkdir(parents=True)
    doc.write_text("# Glossary\n\n## Model\n### torus\nplain text\n### step\n", encoding="utf-8")
    return doc


def test_a_relative_file_path_is_searched_as_itself(tmp_path):
    _glossary(tmp_path)

    out = search_files(ToolContext(agent_root=tmp_path), r"^### ", path="docs/GLOSSARY.md")

    assert "Not a directory" not in out
    assert "Found 2 matches in 1 files (searched 1 files)" in out
    assert "### torus" in out and "### step" in out
    assert "search_in_file" in out  # the hint for lines of context


def test_an_absolute_file_path_in_the_sandbox_is_searched_too(tmp_path):
    doc = _glossary(tmp_path)

    out = search_files(ToolContext(agent_root=tmp_path), "torus", path=str(doc))

    assert "Found 1 matches in 1 files (searched 1 files)" in out


def test_a_file_with_no_match_says_one_file_was_searched(tmp_path):
    _glossary(tmp_path)

    out = search_files(ToolContext(agent_root=tmp_path), "absent-word", path="docs/GLOSSARY.md")

    assert out.startswith("No matches found for pattern 'absent-word' in 1 files")


def test_include_pattern_does_not_hide_the_named_file(tmp_path):
    _glossary(tmp_path)

    out = search_files(ToolContext(agent_root=tmp_path), "torus", path="docs/GLOSSARY.md",
                       include_pattern="*.py")

    assert "Found 1 matches in 1 files" in out


def test_a_directory_is_searched_as_before(tmp_path):
    _glossary(tmp_path)
    (tmp_path / "docs" / "other.md").write_text("### torus again\n", encoding="utf-8")

    out = search_files(ToolContext(agent_root=tmp_path), "torus", path="docs")

    assert "Found 2 matches in 2 files (searched 2 files)" in out
    assert "search_in_file" not in out


def test_a_file_outside_the_sandbox_is_still_refused(tmp_path):
    root = tmp_path / "agent"
    root.mkdir()
    outside = _glossary(tmp_path / "elsewhere")

    out = search_files(ToolContext(agent_root=root), "torus", path=str(outside))

    assert out.startswith("⚠️ Access denied")
    assert "torus" not in out.split("Access denied", 1)[1].split("\n", 1)[-1]


def test_a_file_over_the_size_cap_points_at_search_in_file(tmp_path, monkeypatch):
    monkeypatch.setattr(core_tools, "SEARCH_MAX_FILE_BYTES", 16)
    _glossary(tmp_path)

    out = search_files(ToolContext(agent_root=tmp_path), "torus", path="docs/GLOSSARY.md")

    assert "1 large files skipped" in out and "search_in_file" in out


def test_a_binary_type_is_named_not_read(tmp_path):
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-1.7 torus")

    out = search_files(ToolContext(agent_root=tmp_path), "torus", path="paper.pdf")

    assert "binary type" in out and "read_document" in out


def test_a_missing_path_still_says_not_found(tmp_path):
    out = search_files(ToolContext(agent_root=tmp_path), "x", path="docs/NOPE.md")

    assert out.startswith("⚠️ Directory not found")
