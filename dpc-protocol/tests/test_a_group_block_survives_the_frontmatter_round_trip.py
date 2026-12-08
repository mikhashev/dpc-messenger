"""A commit's `conversation_id` and nested `group` block are written and read back (ADR-056).

The frontmatter renderer writes a fixed list of keys and dropped anything else, and it had
no branch for a nested dict. Both parsers must read the new keys back: YAML, which
`record_commit_signature` uses before it writes the file again, and the line parser of
`commit_integrity`, which must not let the roster's `version` overwrite the topic's.
"""

import pytest
import yaml

from dpc_protocol.commit_integrity import parse_markdown_with_frontmatter
from dpc_protocol.markdown_manager import MarkdownKnowledgeManager

GROUP = {"group_id": "group-0a52389f2bb6",
         "members": ["dpc-node-" + "a" * 32, "dpc-node-" + "b" * 32], "version": 7}


def _write(tmp_path, **extra):
    manager = MarkdownKnowledgeManager(tmp_path)
    path = tmp_path / "hardware_commit-0123456789abcdef.md"
    frontmatter = {"topic": "hardware", "commit_id": "commit-0123456789abcdef",
                   "parent_commit": "", "timestamp": "2026-12-08T10:00:00+00:00",
                   "version": 2, "provenance": "local", **extra}
    manager.write_markdown_with_frontmatter(path, frontmatter, "## Overview\n\nx\n")
    return manager, path


def _yaml(path):
    text = path.read_text(encoding="utf-8")
    return yaml.safe_load(text[4:text.find("\n---\n", 3)])


@pytest.mark.parametrize("conversation_id", ["group-0a52389f2bb6", "12345", "a: b", ""])
def test_conversation_id_reads_back_as_the_same_string(tmp_path, conversation_id):
    _, path = _write(tmp_path, conversation_id=conversation_id, group=GROUP)

    fm = _yaml(path)

    assert fm["conversation_id"] == conversation_id
    assert fm["group"] == GROUP
    assert fm["version"] == 2


def test_a_group_block_survives_a_second_render(tmp_path):
    manager, path = _write(tmp_path, conversation_id=GROUP["group_id"], group=GROUP)
    fm, content = manager.parse_markdown_with_frontmatter(path)
    fm["signatures"] = {"dpc-node-" + "c" * 32: "c2ln"}

    manager.write_markdown_with_frontmatter(path, fm, content)

    again = _yaml(path)
    assert again["group"] == GROUP
    assert again["conversation_id"] == GROUP["group_id"]
    assert again["parent_commit"] in (None, "")
    assert "parent_commit: None" not in path.read_text(encoding="utf-8")


def test_an_empty_roster_is_written_as_an_empty_list(tmp_path):
    _, path = _write(tmp_path, group={**GROUP, "members": []})

    assert _yaml(path)["group"]["members"] == []


def test_a_file_without_the_new_keys_is_rendered_as_before(tmp_path):
    _, path = _write(tmp_path)
    text = path.read_text(encoding="utf-8")

    assert "conversation_id" not in text and "# Group" not in text


def test_the_line_parser_keeps_the_topic_version_and_ignores_the_nested_keys(tmp_path):
    _, path = _write(tmp_path, conversation_id=GROUP["group_id"], group=GROUP)

    fm, _ = parse_markdown_with_frontmatter(path)

    assert fm["version"] == 2  # the topic's, not the roster's 7
    assert "group_id" not in fm and "members" not in fm
    assert fm["conversation_id"] == GROUP["group_id"]
    assert fm["commit_id"] == "commit-0123456789abcdef"
