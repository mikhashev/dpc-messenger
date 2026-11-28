"""Every refusal names its reason, and a nameless one is still kept.

A refusal is a fact about the wire, and the row that keeps it is only as good
as the word saying why. Two seams guard that:

The AST walk below reads the source, not a running service (the approach of
test_a_command_that_waits_is_dispatched_off_the_read_loop.py). A refusal site
that answers directly — `return transport_node_id, "rejected", None` in
`GroupTextHandler._authenticate_author`, `return None, verdict` in
`ConversationMonitor._verify_incoming` — instead of going through the local
`reject(...)` / `refuse(...)` call leaves the caller's `refused` dict empty.
The keepers used to read that dict with `refused["reason"]` and raise KeyError
inside their own `except Exception`: the refusal was neither kept nor shown,
lost for want of a name.

The behavioural half: the keepers now read `refused.get("reason") or
"unnamed"`, so a refusal dict without a reason still keeps a row — reason
`unnamed`, «refused, and this build did not name why» — and still emits its
event. The harnesses are the neighbouring files' (the merge file's monitor,
the live file's receiver).
"""

import ast
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from dpc_protocol import commit_integrity
from dpc_protocol.crypto import generate_node_id
from dpc_client_core import rejected_records
from dpc_client_core.conversation_monitor import ConversationMonitor
from dpc_client_core.message_handlers.group_handler import GroupTextHandler

PKG = Path(__file__).resolve().parent.parent / "dpc_client_core"

GROUP = "group-1234"
RELAY = "dpc-node-86cdcd262c7f81bb58f48adbccdc86e3"
SELF = "dpc-node-" + "5" * 32
BOB = "dpc-node-" + "b" * 32
FuncDef = (ast.FunctionDef, ast.AsyncFunctionDef)


# ---------------------------------------------------------------------------
# The AST guard
# ---------------------------------------------------------------------------

def _method_of(source: str, class_name: str, method_name: str) -> ast.FunctionDef:
    """One method's def, straight from the file it lives in."""
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            for item in node.body:
                if isinstance(item, FuncDef) and item.name == method_name:
                    return item
    raise AssertionError(f"{class_name}.{method_name} is not in the source")


def _returns_outside_helper(fn: ast.AST, helper_name: str):
    """The `return` statements of `fn` that are not inside the nested function
    `helper_name` defines. The helper's own returns are the sanctioned way
    out; anything outside it that builds the refusal tuple by hand bypasses
    the dict the caller reads."""
    outside = []

    def visit(node, in_helper):
        if isinstance(node, FuncDef) and node is not fn and node.name == helper_name:
            for child in ast.iter_child_nodes(node):
                visit(child, True)
            return
        if isinstance(node, ast.Return) and not in_helper:
            outside.append(node)
        for child in ast.iter_child_nodes(node):
            visit(child, in_helper)

    visit(fn, False)
    return outside


def test_every_rejected_return_in_authenticate_author_goes_through_reject():
    """A tuple carrying the constant "rejected" is the verdict of a refusal;
    built by hand it leaves `refused` empty, and the refusal is kept nowhere."""
    source = (PKG / "message_handlers" / "group_handler.py").read_text(encoding="utf-8")
    fn = _method_of(source, "GroupTextHandler", "_authenticate_author")
    offenders = []
    for ret in _returns_outside_helper(fn, "reject"):
        value = ret.value
        if not isinstance(value, ast.Tuple):
            continue
        if any(isinstance(e, ast.Constant) and e.value == "rejected" for e in value.elts):
            offenders.append(ast.unparse(value))
    assert not offenders, (
        "these returns refuse without the local reject(...) call, so the refusal "
        "carries no reason and no row keeps it:\n  " + "\n  ".join(offenders)
    )


def test_every_refusing_return_in_verify_incoming_goes_through_refuse():
    """A 2-tuple whose first element is None is `_verify_incoming`'s refusal
    shape; built by hand it leaves `refused` empty, and the refusal is kept
    nowhere."""
    source = (PKG / "conversation_monitor.py").read_text(encoding="utf-8")
    fn = _method_of(source, "ConversationMonitor", "_verify_incoming")
    offenders = []
    for ret in _returns_outside_helper(fn, "refuse"):
        value = ret.value
        if not (isinstance(value, ast.Tuple) and len(value.elts) == 2):
            continue
        first = value.elts[0]
        if isinstance(first, ast.Constant) and first.value is None:
            offenders.append(ast.unparse(value))
    assert not offenders, (
        "these returns refuse without the local refuse(...) call, so the refusal "
        "carries no reason and no row keeps it:\n  " + "\n  ".join(offenders)
    )


# ---------------------------------------------------------------------------
# One behavioural test per keeper: a nameless refusal is still kept
# ---------------------------------------------------------------------------

@pytest.fixture
def store(tmp_path):
    """The process-wide store, on the test's own folder, for this test only."""
    installed = rejected_records.RejectedRecordStore(
        tmp_path / "rejected-records" / rejected_records.FILE_NAME)
    rejected_records.set_store(installed)
    yield installed
    rejected_records.set_store(None)


PARTICIPANTS = [{"node_id": SELF, "name": "User", "context": "local"}]


def _monitor(tmp_path, cid=GROUP):
    m = ConversationMonitor(conversation_id=cid, participants=PARTICIPANTS, llm_manager=None)
    m._get_history_path = lambda: tmp_path / cid / "history.json"
    return m


def test_the_merge_keeper_keeps_a_nameless_refusal_as_unnamed(tmp_path, monkeypatch, store):
    """A check that answers `(None, verdict)` without naming a reason — the
    hole the walk above guards against — still leaves a row, and the row
    reaches `last_merge_recorded`, which is what the handler broadcasts."""
    monitor = _monitor(tmp_path)
    monkeypatch.setattr(
        ConversationMonitor, "_verify_incoming",
        lambda self, message, refused=None: (None, "refused without a word"),
    )

    added = monitor.merge_history(
        [{"id": "m-quiet", "role": "peer", "content": "the refused text"}],
        transport_node_id=BOB,
    )

    assert added == 0
    rows = store.for_conversation(GROUP)
    assert len(rows) == 1
    assert rows[0]["reason"] == "unnamed"
    assert rows[0]["record_id"] == "m-quiet"
    assert rows[0]["text"] == "the refused text"
    assert monitor.last_merge_recorded == rows, "the row reaches the UI event route"


class _Api:
    def __init__(self):
        self.events = []

    async def broadcast_event(self, name, payload):
        self.events.append((name, payload))


class _P2P:
    def __init__(self, node_id):
        self.node_id = node_id
        self.peers = {}
        self.sent = []

    async def send_message_to_peer(self, node_id, message):
        self.sent.append((node_id, message))


class _Receiver:
    """The far side: a real monitor, a real handler; stubbed collaborators."""

    def __init__(self, node_id, author_node_id, monkeypatch):
        self.node_id = node_id
        self.p2p_manager = _P2P(node_id)
        self.group_manager = self
        self.members = [node_id, author_node_id]
        self.local_api = _Api()
        self.conversation_monitors = {}
        self._processed_message_ids = set()
        self._max_processed_ids = 1000
        monkeypatch.setattr(ConversationMonitor, "save_history", lambda self: True)
        monkeypatch.setattr(ConversationMonitor, "_get_signer", lambda self: None)

    def get_group(self, group_id):
        if group_id != GROUP:
            return None
        return type("Group", (), {"group_id": GROUP, "members": self.members,
                                  "agents": {}})()

    def _get_or_create_conversation_monitor(self, conversation_id):
        if conversation_id not in self.conversation_monitors:
            self.conversation_monitors[conversation_id] = ConversationMonitor(
                conversation_id=conversation_id,
                participants=[{"node_id": self.node_id, "name": "self", "context": "local"}],
                llm_manager=None,
            )
        return self.conversation_monitors[conversation_id]


@pytest.mark.asyncio
async def test_the_live_keeper_keeps_a_nameless_refusal_as_unnamed_and_shows_it(
        tmp_path, monkeypatch, store):
    """The live twin: an authenticate step that answers `rejected` without
    naming a reason still keeps a row and still emits the UI event."""
    author_node_id, key = _author_key()
    monkeypatch.setattr(
        GroupTextHandler, "_authenticate_author",
        lambda self, transport, payload, refused=None: (transport, "rejected", None),
    )
    monkeypatch.setattr(commit_integrity, "DPC_HOME_DIR", tmp_path)
    receiver = _Receiver(RELAY, author_node_id, monkeypatch)
    receiver._get_or_create_conversation_monitor(GROUP)
    payload = {"group_id": GROUP, "text": "the refused text", "sender_name": "Mike (linux)",
               "sender_node_id": author_node_id, "message_id": "m-quiet",
               "timestamp": "2026-11-28T00:00:00+00:00", "mentions": []}

    await GroupTextHandler(service=receiver).handle(RELAY, payload)

    rows = store.for_conversation(GROUP)
    assert len(rows) == 1
    assert rows[0]["reason"] == "unnamed"
    assert rows[0]["record_id"] == "m-quiet"
    assert rows[0]["text"] == "the refused text"
    events = [p for name, p in receiver.local_api.events if name == rejected_records.UI_EVENT]
    assert events == [rows[0]], "the red row is shown, not lost for want of a name"
    assert receiver.conversation_monitors[GROUP].message_history == []


def _author_key():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    node_id = generate_node_id(key.public_key())
    return node_id, key
