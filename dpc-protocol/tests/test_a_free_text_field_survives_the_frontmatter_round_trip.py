"""A free-text frontmatter field is written quoted and read back as the same string.

`topic` (and the two hashes) were written bare. A topic such as `ADR-056: Group knowledge`
made the whole block unreadable to YAML, the parser answered {} and a colleague's signature
rewrote the file with nothing but `signatures:`. The writer now quotes them; a file written
before that is read again with the free-text lines quoted; the line parser of
`commit_integrity` decodes the writer's quoting.
"""

import pytest
import yaml

from dpc_protocol.commit_integrity import parse_markdown_with_frontmatter
from dpc_protocol.markdown_manager import MarkdownKnowledgeManager

COMMIT_ID = "commit-0123456789abcdef"
LEADING_ZERO_HASH = "0123456789012345678901234567890123456789012345678901234567890123"
OTHER_DIGITS = "1234567890123456789012345678901234567890123456789012345678901234"


def _write(tmp_path, **overrides):
    manager = MarkdownKnowledgeManager(tmp_path)
    path = tmp_path / f"t_{COMMIT_ID}.md"
    frontmatter = {"topic": "hardware", "commit_id": COMMIT_ID, "commit_hash": "ab" * 32,
                   "content_hash": "cd" * 32, "parent_commit": "",
                   "timestamp": "2026-12-08T10:00:00+00:00", "version": 1,
                   "signatures": {"dpc-node-" + "a" * 32: "c2ln"}, **overrides}
    manager.write_markdown_with_frontmatter(path, frontmatter, "## Overview\n\nx\n")
    return manager, path


TOPICS = [
    "ADR-056: Group knowledge",
    "tags # not a comment",
    "12345",
    'the "quoted" topic',
    "plain",
]


@pytest.mark.parametrize("topic", TOPICS)
def test_a_topic_reads_back_as_the_same_string_in_both_parsers(tmp_path, topic):
    manager, path = _write(tmp_path, topic=topic)

    by_yaml, _ = manager.parse_markdown_with_frontmatter(path)
    by_lines, _ = parse_markdown_with_frontmatter(path)

    assert by_yaml["topic"] == topic and isinstance(by_yaml["topic"], str)
    assert by_lines["topic"] == topic and isinstance(by_lines["topic"], str)
    assert by_yaml["commit_id"] == COMMIT_ID


@pytest.mark.parametrize("digits", [LEADING_ZERO_HASH, OTHER_DIGITS])
def test_an_all_digit_hash_keeps_its_leading_zero(tmp_path, digits):
    manager, path = _write(tmp_path, commit_hash=digits, content_hash=digits)

    by_yaml, _ = manager.parse_markdown_with_frontmatter(path)
    by_lines, _ = parse_markdown_with_frontmatter(path)

    for fm in (by_yaml, by_lines):
        assert fm["commit_hash"] == digits and isinstance(fm["commit_hash"], str)
        assert fm["content_hash"] == digits and isinstance(fm["content_hash"], str)


def test_a_second_render_keeps_a_colon_topic_and_the_signatures(tmp_path):
    manager, path = _write(tmp_path, topic="ADR-056: Group knowledge")
    fm, content = manager.parse_markdown_with_frontmatter(path)
    fm["signatures"]["dpc-node-" + "b" * 32] = "c2ln2"

    manager.write_markdown_with_frontmatter(path, fm, content)

    again, _ = manager.parse_markdown_with_frontmatter(path)
    assert again["topic"] == "ADR-056: Group knowledge"
    assert again["commit_id"] == COMMIT_ID
    assert len(again["signatures"]) == 2


# -- a file written before the free-text fields were quoted ----------------------


def _legacy(tmp_path, topic_line):
    path = tmp_path / f"t_{COMMIT_ID}.md"
    path.write_text(
        "---\n# Commit Identification\n"
        f"{topic_line}\n"
        f"commit_id: {COMMIT_ID}\n"
        f"commit_hash: {'ab' * 32}\n\n"
        "# Integrity Verification\n"
        f"content_hash: {'cd' * 32}\n\n"
        "# Metadata\ntimestamp: 2026-12-08T10:00:00+00:00\nversion: 1\n\n"
        "signatures:\n  dpc-node-aaaa: c2ln\n"
        "---\n\n# Title\n\n## Overview\n\nx\n", encoding="utf-8")
    return path


def test_the_legacy_text_really_is_unreadable_to_plain_yaml(tmp_path):
    # Guards the fixture: without this the next test would pass with or without the fallback.
    path = _legacy(tmp_path, "topic: ADR-056: Group knowledge")
    block = path.read_text(encoding="utf-8")[4:].split("\n---\n")[0]
    with pytest.raises(yaml.YAMLError):
        yaml.safe_load(block)


def test_a_legacy_unquoted_colon_topic_is_parsed_whole_not_as_nothing(tmp_path):
    path = _legacy(tmp_path, "topic: ADR-056: Group knowledge")

    fm, content = MarkdownKnowledgeManager(tmp_path).parse_markdown_with_frontmatter(path)

    assert fm != {}
    assert fm["topic"] == "ADR-056: Group knowledge"
    assert fm["commit_id"] == COMMIT_ID
    assert fm["commit_hash"] == "ab" * 32
    assert fm["signatures"] == {"dpc-node-aaaa": "c2ln"}
    assert "Overview" in content


def test_a_legacy_topic_with_a_second_colon_and_a_hash_is_parsed_too(tmp_path):
    path = _legacy(tmp_path, "topic: Plan: phase 1 # draft")

    fm, _ = MarkdownKnowledgeManager(tmp_path).parse_markdown_with_frontmatter(path)

    assert fm["commit_id"] == COMMIT_ID
    assert fm["topic"].startswith("Plan: phase 1")


def test_a_legacy_topic_without_a_colon_is_parsed_unchanged(tmp_path):
    path = _legacy(tmp_path, "topic: hardware")

    fm, _ = MarkdownKnowledgeManager(tmp_path).parse_markdown_with_frontmatter(path)

    assert fm["topic"] == "hardware"
    assert fm["commit_id"] == COMMIT_ID
    assert fm["signatures"] == {"dpc-node-aaaa": "c2ln"}
    assert fm["version"] == 1


def test_an_unreadable_block_the_fallback_cannot_mend_is_still_an_empty_dict(tmp_path):
    path = tmp_path / f"t_{COMMIT_ID}.md"
    path.write_text('---\ntopic: "unclosed\ncommit_id: [oops\n---\n\nbody\n', encoding="utf-8")

    fm, _ = MarkdownKnowledgeManager(tmp_path).parse_markdown_with_frontmatter(path)

    assert fm == {}


# -- the line parser of commit_integrity ---------------------------------------


def _line_file(tmp_path, topic_line):
    path = tmp_path / f"t_{COMMIT_ID}.md"
    path.write_text(f"---\n{topic_line}\ncommit_id: {COMMIT_ID}\n---\n\nbody\n", encoding="utf-8")
    return path


def test_the_line_parser_decodes_an_escaped_quote_in_a_quoted_topic(tmp_path):
    path = _line_file(tmp_path, r'topic: "the \"quoted\" topic"')

    fm, _ = parse_markdown_with_frontmatter(path)

    assert fm["topic"] == 'the "quoted" topic'


@pytest.mark.parametrize("line, expected", [
    ('topic: "plain"', "plain"),                      # quoted, nothing to decode
    ("topic: plain", "plain"),                        # unquoted, as before
    ('topic: "', '"'),                                # a lone quote is not a quoted value
    ('topic: "half', '"half'),                        # no closing quote: kept as written
    (r'topic: "back\\slash"', "back\\slash"),         # another JSON escape
])
def test_the_line_parser_neighbours_of_the_quote_decoding(tmp_path, line, expected):
    fm, _ = parse_markdown_with_frontmatter(_line_file(tmp_path, line))

    assert fm["topic"] == expected


# -- a legacy file whose unquoted text YAML 1.1 would read as another type ----------------


def _legacy_with(tmp_path, topic="hardware", commit_hash="ab" * 32, parent_line="parent_commit:"):
    path = tmp_path / f"t_{COMMIT_ID}.md"
    path.write_text(
        "---\n# Commit Identification\n"
        f"topic: {topic}\n"
        f"commit_id: {COMMIT_ID}\n"
        f"commit_hash: {commit_hash}\n"
        f"{parent_line}\n\n"
        "# Integrity Verification\n"
        f"content_hash: {'cd' * 32}\n\n"
        "# Metadata\ntimestamp: 2026-12-08T10:00:00+00:00\nversion: 1\n\n"
        "signatures:\n  dpc-node-aaaa: c2ln\n"
        "---\n\n# Title\n\n## Overview\n\nx\n", encoding="utf-8")
    return path


@pytest.mark.parametrize("topic", ["12345", "Yes", "Topic with # hash", "null", "1e3", "2026-12-08",
                                   "No", "on"])
def test_a_legacy_unquoted_topic_is_the_exact_string_written(tmp_path, topic):
    fm, _ = MarkdownKnowledgeManager(tmp_path).parse_markdown_with_frontmatter(
        _legacy_with(tmp_path, topic=topic))

    assert fm["topic"] == topic and isinstance(fm["topic"], str)
    assert fm["commit_id"] == COMMIT_ID
    assert fm["signatures"] == {"dpc-node-aaaa": "c2ln"}


def test_a_legacy_quoted_topic_is_unchanged_by_the_raw_reading(tmp_path):
    fm, _ = MarkdownKnowledgeManager(tmp_path).parse_markdown_with_frontmatter(
        _legacy_with(tmp_path, topic='"12345"'))

    assert fm["topic"] == "12345"


@pytest.mark.parametrize("digits", [LEADING_ZERO_HASH, OTHER_DIGITS])
def test_a_legacy_unquoted_all_digit_hash_is_the_exact_string(tmp_path, digits):
    fm, _ = MarkdownKnowledgeManager(tmp_path).parse_markdown_with_frontmatter(
        _legacy_with(tmp_path, commit_hash=digits))

    assert fm["commit_hash"] == digits and isinstance(fm["commit_hash"], str)


def test_a_legacy_unquoted_all_digit_content_hash_keeps_its_zero(tmp_path):
    path = _legacy_with(tmp_path)
    path.write_text(path.read_text(encoding="utf-8").replace("cd" * 32, LEADING_ZERO_HASH),
                    encoding="utf-8")

    fm, _ = MarkdownKnowledgeManager(tmp_path).parse_markdown_with_frontmatter(path)

    assert fm["content_hash"] == LEADING_ZERO_HASH


def test_an_empty_parent_stays_none_and_a_parent_with_a_value_stays_that_string(tmp_path):
    manager = MarkdownKnowledgeManager(tmp_path)

    empty, _ = manager.parse_markdown_with_frontmatter(_legacy_with(tmp_path))
    given, _ = manager.parse_markdown_with_frontmatter(
        _legacy_with(tmp_path, parent_line="parent_commit: commit-fedcba9876543210"))

    assert empty.get("parent_commit") is None
    assert given["parent_commit"] == "commit-fedcba9876543210"


def test_an_empty_parent_is_still_not_written_back_as_none_text(tmp_path):
    manager = MarkdownKnowledgeManager(tmp_path)
    path = _legacy_with(tmp_path, topic="12345")
    fm, content = manager.parse_markdown_with_frontmatter(path)

    manager.write_markdown_with_frontmatter(path, fm, content)

    assert "parent_commit: None" not in path.read_text(encoding="utf-8")
    again, _ = manager.parse_markdown_with_frontmatter(path)
    assert again["topic"] == "12345" and again.get("parent_commit") in (None, "")
