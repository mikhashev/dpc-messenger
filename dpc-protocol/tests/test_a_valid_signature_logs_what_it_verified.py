"""A valid signature's DEBUG line names the hash it covered, and a bulk caller can silence it.

The start-up check verified ~440 commits and wrote one identical
`Signature verified for <node>` line each. The per-call line now carries the
hash prefix (the phrase stays, so a grep on it still works); `log_success=False`
leaves the counting to the caller. Failures log as before.
"""

import logging
from datetime import datetime, timedelta, timezone

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

import dpc_protocol.commit_integrity as ci
from dpc_protocol.commit_integrity import CommitSigner, verify_markdown_integrity
from dpc_protocol.crypto import generate_node_id
from dpc_protocol.markdown_manager import MarkdownKnowledgeManager

HASH = "ab" * 32
COMMIT_ID = f"commit-{HASH[:16]}"


def _identity(peers_dir):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    node_id = generate_node_id(key.public_key())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, node_id)])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=30))
            .sign(private_key=key, algorithm=hashes.SHA256()))
    peers_dir.mkdir(parents=True, exist_ok=True)
    (peers_dir / f"{node_id}.crt").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return node_id, key


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(ci, "DPC_HOME_DIR", tmp_path)
    return tmp_path


def _verified(caplog):
    return [r.getMessage() for r in caplog.records if "Signature verified" in r.getMessage()]


def test_a_live_verification_names_the_signer_and_the_hash(home, caplog):
    node_id, key = _identity(home / "peers")
    sig = CommitSigner(node_id, key).sign_commit(HASH)
    with caplog.at_level(logging.DEBUG):
        assert CommitSigner.verify_signature(node_id, HASH, sig) is True
    assert _verified(caplog) == [f"Signature verified for {node_id} over {HASH[:16]}"]


def test_log_success_false_is_silent_but_returns_the_same(home, caplog):
    node_id, key = _identity(home / "peers")
    sig = CommitSigner(node_id, key).sign_commit(HASH)
    with caplog.at_level(logging.DEBUG):
        assert CommitSigner.verify_signature(node_id, HASH, sig, log_success=False) is True
    assert _verified(caplog) == []


def test_log_success_false_keeps_the_failure_warning(home, caplog):
    node_id, _ = _identity(home / "peers")
    _, other = _identity(home / "other")
    forged = CommitSigner(node_id, other).sign_commit(HASH)
    with caplog.at_level(logging.DEBUG):
        assert CommitSigner.verify_signature(node_id, HASH, forged, log_success=False) is False
    assert any(r.levelno == logging.WARNING and "Invalid signature" in r.getMessage()
               for r in caplog.records)


def _write(folder, signatures):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"hardware_{COMMIT_ID}.md"
    fm = {"topic": "hardware", "commit_id": COMMIT_ID, "commit_hash": HASH, "parent_commit": "",
          "timestamp": "2026-12-09T05:41:16+00:00", "version": 1, "author": "dpc-node-" + "a" * 32,
          "participants": list(signatures), "approved_by": list(signatures),
          "rejected_by": [], "signatures": signatures}
    MarkdownKnowledgeManager(folder).write_markdown_with_frontmatter(path, fm, "## Overview\n\nx\n")
    return path


@pytest.mark.parametrize("quiet", [True, False])
def test_the_markdown_check_passes_the_switch_on(home, caplog, quiet):
    node_id, key = _identity(home / "peers")
    path = _write(home / "knowledge", {node_id: CommitSigner(node_id, key).sign_commit(HASH)})
    with caplog.at_level(logging.DEBUG):
        result = verify_markdown_integrity(path, home / "knowledge", log_success=not quiet)
    assert result["signatures_valid"] == {node_id: True}
    assert len(_verified(caplog)) == (0 if quiet else 1)
