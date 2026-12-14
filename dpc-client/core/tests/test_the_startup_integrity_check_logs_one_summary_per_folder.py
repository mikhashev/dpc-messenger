"""The start-up knowledge check writes one summary per folder, not a line per commit.

Each commit used to leave `Signature verified for <node>`, ~440 identical lines
a start. Now the folder's line carries the breakdown: valid (by signer),
invalid, unverifiable, unsigned commits.
"""

import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

import dpc_protocol.commit_integrity as ci
import dpc_protocol.crypto as crypto
from dpc_protocol.commit_integrity import CommitSigner
from dpc_protocol.crypto import generate_node_id
from dpc_protocol.markdown_manager import MarkdownKnowledgeManager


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
    monkeypatch.setattr(crypto, "dpc_home_dir", lambda: tmp_path)
    return tmp_path


def _write(folder, n, signatures):
    folder.mkdir(parents=True, exist_ok=True)
    commit_hash = f"{n:02x}" * 32
    commit_id = f"commit-{commit_hash[:16]}"
    path = folder / f"t{n}_{commit_id}.md"
    fm = {"topic": f"t{n}", "commit_id": commit_id, "commit_hash": commit_hash, "parent_commit": "",
          "timestamp": "2026-12-09T05:41:16+00:00", "version": 1, "author": "dpc-node-" + "a" * 32,
          "participants": list(signatures), "approved_by": list(signatures),
          "rejected_by": [], "signatures": signatures}
    MarkdownKnowledgeManager(folder).write_markdown_with_frontmatter(path, fm, "## Overview\n\nx\n")
    return commit_hash


async def _run(caplog):
    from dpc_client_core.service import CoreService
    ctx = SimpleNamespace(knowledge={}, commit_history=[])
    fake = SimpleNamespace(pcm_core=SimpleNamespace(load_context=lambda: ctx), local_api=None)
    with caplog.at_level(logging.DEBUG):
        await CoreService._startup_integrity_check(fake)
    return [r.getMessage() for r in caplog.records]


@pytest.mark.asyncio
async def test_signed_commits_give_no_per_commit_line_and_one_summary(home, caplog):
    node_id, key = _identity(home / "peers")
    for n in range(5):
        h = _write(home / "knowledge", n, {})
        # re-write with the signature over its own hash
        _write(home / "knowledge", n, {node_id: CommitSigner(node_id, key).sign_commit(h)})

    msgs = await _run(caplog)

    assert not [m for m in msgs if "Signature verified" in m]
    summary = [m for m in msgs if m.startswith("Knowledge integrity, knowledge:")]
    assert len(summary) == 1
    assert "5 commits, 5 verified, 0 issues" in summary[0]
    assert f"signatures 5 valid (5 by {node_id[:17]}\u2026), 0 invalid, 0 unverifiable" in summary[0]
    assert "0 commits unsigned" in summary[0]


@pytest.mark.asyncio
async def test_invalid_unverifiable_and_unsigned_show_in_the_breakdown(home, caplog):
    good, gkey = _identity(home / "peers")
    bad, _ = _identity(home / "peers")
    _, other = _identity(home / "elsewhere")
    nocert = generate_node_id(rsa.generate_private_key(public_exponent=65537, key_size=2048).public_key())
    folder = home / "knowledge"
    h0 = f"{0:02x}" * 32
    _write(folder, 0, {good: CommitSigner(good, gkey).sign_commit(h0)})
    h1 = f"{1:02x}" * 32
    _write(folder, 1, {bad: CommitSigner(bad, other).sign_commit(h1)})
    _write(folder, 2, {nocert: "c2ln"})
    _write(folder, 3, {})

    msgs = await _run(caplog)

    summary = [m for m in msgs if m.startswith("Knowledge integrity, knowledge:")][0]
    assert "4 commits" in summary
    assert f"signatures 1 valid (1 by {good[:17]}\u2026), 1 invalid, 1 unverifiable" in summary
    assert "1 commits unsigned" in summary
    assert any("Invalid signature from" in m for m in msgs)
