"""The line parser of `commit_integrity` reads the blocks the writer puts under a bare `key:`.

The writer puts signatures, participants, approved_by and group as a block under a line
that ends with `:`. The parser had no branch for such a line, so `signatures` came back
empty and `verify_markdown_integrity` skipped CHECK 4 for every file: a replaced
signature passed the check.
"""

import hashlib
from datetime import datetime, timedelta, timezone

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

import dpc_protocol.commit_integrity as ci
from dpc_protocol.commit_integrity import (
    CommitSigner, parse_markdown_with_frontmatter, verify_markdown_integrity,
)
from dpc_protocol.crypto import generate_node_id
from dpc_protocol.markdown_manager import MarkdownKnowledgeManager

COMMIT_HASH = hashlib.sha256(b"hardware").hexdigest()
COMMIT_ID = f"commit-{COMMIT_HASH[:16]}"


def _identity(peers_dir=None):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    node_id = generate_node_id(key.public_key())
    if peers_dir is not None:
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, node_id)])
        now = datetime.now(timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
                .public_key(key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(days=1))
                .not_valid_after(now + timedelta(days=365))
                .sign(private_key=key, algorithm=hashes.SHA256()))
        peers_dir.mkdir(parents=True, exist_ok=True)
        (peers_dir / f"{node_id}.crt").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return node_id, key


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(ci, "DPC_HOME_DIR", tmp_path)
    return tmp_path


def _write(folder, signatures, **extra):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"hardware_{COMMIT_ID}.md"
    frontmatter = {"topic": "hardware", "commit_id": COMMIT_ID, "commit_hash": COMMIT_HASH,
                   "parent_commit": "", "timestamp": "2026-12-09T05:41:16+00:00",
                   "version": 1, "author": "dpc-node-" + "a" * 32,
                   "participants": list(signatures), "approved_by": list(signatures),
                   "rejected_by": [], "signatures": signatures, **extra}
    MarkdownKnowledgeManager(folder).write_markdown_with_frontmatter(
        path, frontmatter, "## Overview\n\nx\n")
    return path


def test_the_blocks_the_writer_puts_are_read_back(home):
    node_id, key = _identity(home / "peers")
    signature = CommitSigner(node_id, key).sign_commit(COMMIT_HASH)
    path = _write(home / "knowledge", {node_id: signature},
                  group={"group_id": "group-0a52389f2bb6", "members": [node_id], "version": 7})

    fm, _ = parse_markdown_with_frontmatter(path)

    assert fm["signatures"] == {node_id: signature}
    assert fm["participants"] == [node_id]
    assert fm["approved_by"] == [node_id]
    assert fm["rejected_by"] == []
    assert fm["parent_commit"] == ""
    assert fm["version"] == 1  # the commit's, not the roster's 7
    assert fm["commit_hash"] == COMMIT_HASH


def test_a_signature_the_check_can_prove_is_verified(home):
    node_id, key = _identity(home / "peers")
    path = _write(home / "knowledge", {node_id: CommitSigner(node_id, key).sign_commit(COMMIT_HASH)})

    result = verify_markdown_integrity(path, home / "knowledge")

    assert result["signatures_valid"] == {node_id: True}
    assert result["valid"] is True


def test_a_replaced_signature_fails_the_check(home):
    node_id, _ = _identity(home / "peers")
    _, other_key = _identity()
    forged = CommitSigner(node_id, other_key).sign_commit(COMMIT_HASH)
    path = _write(home / "knowledge", {node_id: forged})

    result = verify_markdown_integrity(path, home / "knowledge")

    assert result["signatures_valid"] == {node_id: False}
    assert result["valid"] is False
    assert "invalid_signature" in [w["type"] for w in result["warnings"]]


def test_a_signer_without_a_certificate_is_unverifiable_not_invalid(home):
    node_id, key = _identity()  # no certificate cached
    path = _write(home / "knowledge", {node_id: CommitSigner(node_id, key).sign_commit(COMMIT_HASH)})

    result = verify_markdown_integrity(path, home / "knowledge")

    assert result["signatures_valid"] == {node_id: None}
    assert result["valid"] is True
    assert "signature_unverifiable" in [w["type"] for w in result["warnings"]]


def _by_hand(tmp_path, frontmatter_text):
    path = tmp_path / f"hand_{COMMIT_ID}.md"
    path.write_text(f"---\n{frontmatter_text}\n---\n\n# hardware\n\nbody\n", encoding="utf-8")
    return parse_markdown_with_frontmatter(path)[0]


def test_a_block_as_the_last_key_and_an_empty_value_before_a_comment(tmp_path):
    fm = _by_hand(tmp_path, "\n".join([
        "topic: hardware",
        "parent_commit: ",
        "",
        "# Integrity Verification",
        'content_hash: "17dbcda36b5071c9"',
        "rejected_by:",
        "  []",
        "approved_by:",
        "  - dpc-node-" + "b" * 32,
        "signatures:",
        '  dpc-node-' + "b" * 32 + ': "c2ln"',
    ]))

    assert fm["parent_commit"] == ""
    assert fm["content_hash"] == "17dbcda36b5071c9"
    assert fm["rejected_by"] == []
    assert fm["approved_by"] == ["dpc-node-" + "b" * 32]
    assert fm["signatures"] == {"dpc-node-" + "b" * 32: "c2ln"}


def test_an_empty_value_as_the_last_line_is_an_empty_string(tmp_path):
    fm = _by_hand(tmp_path, "topic: hardware\nparent_commit:")

    assert fm == {"topic": "hardware", "parent_commit": ""}
