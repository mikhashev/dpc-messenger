"""A history line says who wrote it, and whether it was checked.

`derive_history_role` maps the owner, peers and agents alike to the role
`user`, and the line showed only a name, so the `sender_type` every record
carries never reached the model: an agent reporting a decision read like the
owner making it (A-HISTORY-LINE-DOES-NOT-SAY-WHETHER-ITS-AUTHOR-CAN-DECIDE).
The marker now carries two separate facts beside the name — the writer's kind
(human, agent, external agent, node) and the signature verdict in the words
the screen and the glossary already use.

The kind "external agent" is a stored fact, `author_kind`, decided once when
the record arrives against the group's `ext:` registrations and never
re-derived: a tag removed later must not relabel old lines. It sits outside
both hashes like `verification`, and never travels — `export_history` ships
neither, so a peer cannot plant a label in this node's prompt.

The live path is the real `GroupTextHandler.handle` over a stub service with
a real `ConversationMonitor`, the seam the neighbouring handler tests use.
"""

import pytest

from dpc_protocol.message_signing import message_content_hash
from dpc_client_core.conversation_monitor import ConversationMonitor, chain_hash_for
from dpc_client_core.dpc_agent.context import build_llm_messages, history_prefix
from dpc_client_core.dpc_agent.memory import Memory
from dpc_client_core.message_handlers.group_handler import GroupTextHandler


GROUP = "group-1234"
ME = "dpc-node-" + "a" * 32
AUTHOR = "dpc-node-6d218e95dee9cfeebfc3caa705ae8c95"
TS = "2026-11-28T00:00:00+00:00"
PARTICIPANTS = [{"node_id": ME, "name": "User", "context": "local"}]


@pytest.fixture(autouse=True)
def _no_machine_key(monkeypatch):
    """Sign with nothing rather than with ~/.dpc/node.key: no test here reads a
    signature, and the machine's own key must stay untouched."""
    monkeypatch.setattr(ConversationMonitor, "_get_signer", lambda self: None)


@pytest.fixture(autouse=True)
def _always_persist(monkeypatch):
    """persist_history is a property backed by an on-disk settings file."""
    monkeypatch.setattr(ConversationMonitor, "persist_history", property(lambda self: True))


def _rec(**extra):
    """One record with the three identifying parts the marker reads."""
    rec = {"id": "m-1", "role": "user", "content": "transfer approved",
           "msg_index": 3, "timestamp": "2026-11-28T02:11:03+00:00",
           "sender_name": "Mike (linux)"}
    rec.update(extra)
    return rec


def _kind(rec):
    """The kind part of the marker, on its own."""
    return history_prefix(rec).rstrip("] ").split(" | ")[-2]


def _verdict(rec):
    """The verdict part of the marker, on its own."""
    return history_prefix(rec).rstrip("] ").split(" | ")[-1]


# --- the two facts, and that they are two ---------------------------------------


def test_the_owners_line_and_the_agents_line_differ_in_the_kind():
    """The falsifier first: two records a name cannot tell apart, and the line
    can. Same sender slot, same verdict; only the kind differs."""
    owner = _rec(sender_type="human", verification="own")
    agent = _rec(sender_type="agent", verification="own")

    assert _kind(owner) != _kind(agent)
    assert history_prefix(owner) == "[#3 | 02:11:03 | Mike (linux) | human | written on this node] "
    assert history_prefix(agent) == "[#3 | 02:11:03 | Mike (linux) | agent | written on this node] "


def test_the_kind_and_the_verdict_stay_two_parts():
    """Who wrote it and whether it was checked never collapse into one word:
    an agent's line can be verified, awaiting a certificate or unsigned."""
    for verdict in ("verified", "unverified", "legacy"):
        rec = _rec(sender_type="agent", verification=verdict)
        assert _kind(rec) == "agent"
        assert _verdict(rec) != "agent"


# --- the kind words -------------------------------------------------------------


def test_each_kind_word():
    assert _kind(_rec(sender_type="human")) == "human"
    assert _kind(_rec(sender_type="agent")) == "agent"
    # A record that says only which node wrote it.
    assert _kind(_rec()) == "node"
    assert _kind(_rec(sender_type="something else")) == "node"
    # The stored fact wins over the record's sender_type: both say "agent".
    assert _kind(_rec(sender_type="agent", author_kind="external agent")) == "external agent"


def test_the_verdict_of_an_absent_key_reads_legacy():
    """Everything already on disk: no key, and the readers' default stands."""
    assert _verdict(_rec(sender_type="human")) == "unsigned, older format"


def test_each_verdict_word():
    assert _verdict(_rec(verification="verified")) == "signature verified"
    assert _verdict(_rec(verification="unverified")) == "awaiting certificate"
    assert _verdict(_rec(verification="legacy")) == "unsigned, older format"
    assert _verdict(_rec(verification="own")) == "written on this node"


def test_a_word_this_build_does_not_know_is_shown_as_itself():
    """Never empty, never guessed: a later build's verdict word travels whole."""
    assert _verdict(_rec(verification="quorum")) == "quorum"


def test_empty_leading_parts_are_skipped_as_before():
    assert history_prefix({"msg_index": 5, "sender_type": "human"}) \
        == "[#5 | human | unsigned, older format] "


# --- the trigger message carries both facts too ---------------------------------


def test_the_trigger_line_carries_both_facts(tmp_path):
    """The current message is rendered the way it will be rendered as history
    next turn, or the prefix breaks on this very message when it comes back."""
    agent_root = tmp_path / "agent_001"
    Memory(agent_root).ensure_files()
    reader = {"agent_id": "agent_001", "display_name": "Ark", "node_id": ME}
    trigger = dict(_rec(sender_type="human", verification="verified"), msg_index=4)

    messages, _ = build_llm_messages(
        agent_root=agent_root, memory=Memory(agent_root),
        task={"id": "agent_001", "type": "chat", "text": "transfer approved",
              "trigger_record": trigger},
        conversation_history=[trigger], reader_identity=reader,
    )

    assert messages[-1]["role"] == "user"
    assert messages[-1]["content"].startswith(
        "[#4 | 02:11:03 | Mike (linux) | human | signature verified] transfer approved")


# --- author_kind sits outside both hashes, and never travels --------------------


def _stored(monitor, **kwargs):
    """One record through the real add_message, and the dict it left."""
    args = dict(role="peer", content="transfer approved", timestamp=TS,
                sender_node_id=AUTHOR, sender_name="Mike (linux)", message_id="m-1",
                sender_type="agent")
    args.update(kwargs)
    monitor.add_message(**args)
    return monitor.message_history[-1]


def _monitor(root):
    m = ConversationMonitor(conversation_id=GROUP, participants=PARTICIPANTS, llm_manager=None)
    m._get_history_path = lambda: root / GROUP / "history.json"
    return m


def test_the_author_kind_sits_outside_both_hashes_of_a_stored_record(tmp_path):
    left = _monitor(tmp_path / "left")
    right = _monitor(tmp_path / "right")
    plain = _stored(left)
    flagged = _stored(right, author_kind="external agent")

    # Not vacuous: the two records differ in the key, so a hash that read it
    # would differ.
    assert "author_kind" not in plain
    assert flagged["author_kind"] == "external agent"
    assert plain["chain_hash"] == flagged["chain_hash"]
    assert plain["content_hash"] == flagged["content_hash"]

    # And each is the formula's own value over the record as stored — the
    # chain over its six named fields from genesis, the signature over its
    # named arguments — with `author_kind` present in the dict it read.
    assert flagged["chain_hash"] == chain_hash_for(flagged, "genesis")
    assert flagged["content_hash"] == message_content_hash(
        conversation_id=GROUP, message_id="m-1", sender_node_id=AUTHOR,
        sender_name="Mike (linux)", sender_type="agent", agent_owner=None,
        timestamp=TS, content="transfer approved", tool_calls=None,
    )


def test_the_chain_formula_does_not_read_an_author_kind_key_already_in_the_record():
    """The formula, not the path. The test above puts the key in after the
    hashes run, so it cannot tell what `chain_hash_for` reads: it stayed green
    when the verdict's twin was changed to hash the whole record. Here the key
    is in the dict BEFORE the formula runs, as it would be the day someone
    moves the assignment up."""
    record = {"id": "m-1", "role": "user", "content": "transfer approved",
              "sender_name": "Mike (linux)", "timestamp": TS, "msg_index": 1}
    plain = chain_hash_for(dict(record), "genesis")
    for word in ("external agent", "human", "a word not in the dictionary"):
        marked = dict(record, author_kind=word)
        assert chain_hash_for(marked, "genesis") == plain, f"the chain moved on {word!r}"
    # Not vacuous: a field the formula does read still moves it.
    assert chain_hash_for(dict(record, content="something else"), "genesis") != plain


def test_author_kind_never_leaves_in_an_export(tmp_path):
    """Unsigned metadata about this node's own judgement: a peer must not be
    able to plant a label in this node's prompt by sending one back."""
    monitor = _monitor(tmp_path)
    _stored(monitor, author_kind="external agent")

    for shipped in monitor.export_history():
        assert "author_kind" not in shipped


# --- the live group path stamps the kind at arrival -----------------------------


class _Api:
    def __init__(self):
        self.events = []

    async def broadcast_event(self, name, payload):
        self.events.append((name, payload))


class _Receiver:
    """The receiving node: a real monitor, a real handler; stubbed collaborators."""

    def __init__(self, node_id, author_node_id, monkeypatch, agents):
        self.node_id = node_id
        self.p2p_manager = type("P2P", (), {"node_id": node_id, "peers": {}})()
        self.group_manager = self
        self.members = [node_id, author_node_id]
        self.local_api = _Api()
        self.conversation_monitors = {}
        self._processed_message_ids = set()
        self._max_processed_ids = 1000
        self.agents = agents
        monkeypatch.setattr(ConversationMonitor, "save_history", lambda self: True)
        # A legacy arrival has no signature fields, so the receiver mints a
        # hash and would reach for the machine's own key: nothing here reads a
        # signature, and ~/.dpc stays untouched.
        monkeypatch.setattr(ConversationMonitor, "_get_signer", lambda self: None)

    def get_group(self, group_id):
        if group_id != GROUP:
            return None
        return type("Group", (), {"group_id": GROUP, "members": self.members,
                                  "agents": self.agents})()

    def _get_or_create_conversation_monitor(self, conversation_id):
        if conversation_id not in self.conversation_monitors:
            self.conversation_monitors[conversation_id] = ConversationMonitor(
                conversation_id=conversation_id,
                participants=[{"node_id": self.node_id, "name": "self", "context": "local"}],
                llm_manager=None,
            )
        return self.conversation_monitors[conversation_id]


def _group_text(sender_name, sender_type, message_id):
    """A legacy GROUP_TEXT: no signature fields, so nothing here needs a key."""
    return {
        "group_id": GROUP, "text": "the transfer is approved", "sender_name": sender_name,
        "sender_type": sender_type, "sender_node_id": AUTHOR, "agent_owner": AUTHOR,
        "message_id": message_id, "timestamp": "2026-11-28T00:00:00+00:00", "mentions": [],
    }


async def _receive(payload, monkeypatch, agents):
    receiver = _Receiver(ME, AUTHOR, monkeypatch, agents)
    await GroupTextHandler(service=receiver).handle(AUTHOR, payload)
    return receiver.conversation_monitors[GROUP].get_message_history()[-1]


@pytest.mark.asyncio
async def test_a_registered_ext_agent_of_the_group_is_stamped_external_agent(monkeypatch):
    stored = await _receive(_group_text("CC_lnx", "agent", "m-ext-1"), monkeypatch,
                            agents={AUTHOR: ["ext:CC_lnx"]})

    assert stored["sender_type"] == "agent"
    assert stored["author_kind"] == "external agent"
    assert _kind(stored) == "external agent"


@pytest.mark.asyncio
async def test_a_plain_agent_is_stamped_nothing(monkeypatch):
    """No tag, no stored fact: the kind is read off `sender_type` at render
    time, and says "agent"."""
    stored = await _receive(_group_text("Ark", "agent", "m-own-1"), monkeypatch,
                            agents={AUTHOR: ["ext:CC_lnx"]})

    assert stored["sender_type"] == "agent"
    assert "author_kind" not in stored
    assert _kind(stored) == "agent"


@pytest.mark.asyncio
async def test_a_tag_removed_after_arrival_does_not_relabel_the_line(monkeypatch):
    """The prefix reads the record, not the registry: the kind was decided once,
    at arrival, and a registration removed later must not rewrite history."""
    stored = await _receive(_group_text("CC_lnx", "agent", "m-ext-2"), monkeypatch,
                            agents={AUTHOR: ["ext:CC_lnx"]})
    assert stored["author_kind"] == "external agent"

    # The tag is gone by the next render — the group's registrations say
    # nothing about CC_lnx any more — and the line still says what it said.
    rec = dict(stored)
    assert _kind(rec) == "external agent"


# --- a record arriving by merge is stamped through the callback -----------------


def test_a_merged_record_takes_the_kind_the_callback_names(tmp_path):
    monitor = _monitor(tmp_path)
    arriving = {"id": "m-2", "role": "peer", "content": "approved by the bridge",
                "timestamp": TS, "sender_node_id": AUTHOR, "sender_name": "CC_lnx",
                "sender_type": "agent"}
    seen = []

    def kind_of(record):
        seen.append(record["id"])
        return "external agent"

    added = monitor.merge_history([arriving], author_kind_of=kind_of)

    assert added == 1
    assert seen == ["m-2"]
    stored = monitor.message_history[-1]
    assert stored["author_kind"] == "external agent"


def test_a_planted_author_kind_does_not_survive_a_merge(tmp_path):
    """The key never travels, so one found on an arriving record was put there
    by a peer: it goes whatever the callback says."""
    monitor = _monitor(tmp_path)
    arriving = {"id": "m-3", "role": "peer", "content": "nothing to see",
                "timestamp": TS, "sender_node_id": AUTHOR, "sender_name": "Mike (linux)",
                "sender_type": "human", "author_kind": "external agent"}

    added = monitor.merge_history([arriving], author_kind_of=lambda record: None)

    assert added == 1
    assert "author_kind" not in monitor.message_history[-1]


def test_a_merge_without_a_callback_stores_no_kind(tmp_path):
    """The 1:1 twin of the merge route passes no callback: no registrations
    there, and an old caller is none the wiser."""
    monitor = _monitor(tmp_path)
    arriving = {"id": "m-4", "role": "peer", "content": "plain sync",
                "timestamp": TS, "sender_node_id": AUTHOR, "sender_name": "CC_lnx",
                "sender_type": "agent"}

    assert monitor.merge_history([arriving]) == 1
    assert "author_kind" not in monitor.message_history[-1]


# --- the two places a bridge's post is written that the first cut missed --------
#
# A bridge posts through the local API, so on the node it runs on the record is
# written by `send_group_agent_message`, never by a peer's GroupTextHandler; and
# a group history can also arrive on the claimed-request route
# (`ChatHistoryResponseHandler`). Left unstamped, the owner's own external agent
# read "agent" in this node's prompt and "external agent" on every peer.


class _PostingGroup:
    group_id = GROUP
    members = [ME]
    name = "1234"

    def __init__(self, agents, agent_names):
        self.agents = {ME: list(agents)}
        self.agent_names = {ME: dict(agent_names)}


class _PostingService:
    """Enough of CoreService for the real `send_group_agent_message`: the
    registry lookup and the signature fields are the real methods bound to it
    (the harness of test_a_group_post_carries_only_a_name_this_node_registered)."""

    def __init__(self, agents, agent_names, display_names=None):
        from dpc_client_core.service import CoreService

        self.group = _PostingGroup(agents, agent_names)
        self.group_manager = type("GM", (), {"get_group": lambda _s, gid: self.group if gid == GROUP else None})()
        self.p2p_manager = type("P2P", (), {"node_id": ME})()
        self.local_api = _Api()
        self.monitor = _ReceivingMonitor()
        self.broadcast = []
        self._processed_message_ids = set()
        self._max_processed_ids = 1000
        self._display_names = dict(display_names or {})
        self._cc_name = "CC"
        self._names_this_node_may_post_as = CoreService._names_this_node_may_post_as.__get__(self)
        self._signature_fields_for = CoreService._signature_fields_for
        self._get_or_create_conversation_monitor = lambda _cid: self.monitor

        async def _broadcast_to_group(group_id, message):
            self.broadcast.append(message)

        async def _handle_group_agent_mentions(*_a, **_kw):
            return None

        self._broadcast_to_group = _broadcast_to_group
        self._handle_group_agent_mentions = _handle_group_agent_mentions
        self._group_agent_context_list = lambda _gid: []
        self._worst_group_agent_context = lambda _gid: None

    def _get_agent_display_name(self, agent_id):
        return self._display_names.get(agent_id, agent_id)

    def get_cc_display_name(self):
        return self._cc_name


class _ReceivingMonitor:
    def __init__(self):
        self.seen = []
        self._history = []

    async def on_message(self, message):
        self.seen.append(message)
        self._history.append({"id": message.message_id, "content": message.text,
                              "msg_index": len(self._history) + 1})

    def save_history(self):
        pass

    def get_message_history(self):
        return self._history

    def set_token_count(self, _):
        pass

    def get_token_usage(self):
        return {"token_limit": 128000}


@pytest.mark.asyncio
async def test_this_nodes_own_bridge_post_is_stamped_external_agent():
    """The owner's own external agent posts through the send path: its record
    must carry the same stored fact here that it carries on every peer."""
    from dpc_client_core.service import CoreService

    service = _PostingService(agents=["ext:CC_mike"], agent_names={"ext:CC_mike": "CC_mike"})
    result = await CoreService.send_group_agent_message(service, GROUP, "CC_mike", "an answer")

    assert isinstance(result, str) and len(result) == 16, "the post was refused by the harness"
    assert service.monitor.seen[-1].author_kind == "external agent"


@pytest.mark.asyncio
async def test_this_nodes_own_embedded_agent_post_is_stamped_nothing():
    """An embedded agent of this node is an agent, not an external one, even
    beside a registered tag."""
    from dpc_client_core.service import CoreService

    service = _PostingService(agents=["agent_001", "ext:CC_mike"],
                              agent_names={"agent_001": "Muse", "ext:CC_mike": "CC_mike"})
    result = await CoreService.send_group_agent_message(service, GROUP, "Muse", "an answer")

    assert isinstance(result, str) and len(result) == 16, "the post was refused by the harness"
    assert service.monitor.seen[-1].author_kind is None


@pytest.mark.asyncio
async def test_a_group_history_on_the_claimed_request_route_is_stamped_too(tmp_path, monkeypatch):
    """`ChatHistoryResponseHandler` merges a GROUP history as well, and gave
    the monitor no stamping callback: a bridge's post arriving that way read
    "agent" here and "external agent" on every peer."""
    import types
    from dpc_client_core.message_handlers.chat_history_handlers import (
        ChatHistoryResponseHandler,
        HistoryRequestRegistry,
    )

    monkeypatch.setattr(ConversationMonitor, "_get_signer", lambda self: None)
    monkeypatch.setattr(ConversationMonitor, "save_history", lambda self: True)
    monitor = _monitor(tmp_path)
    group = types.SimpleNamespace(group_id=GROUP, members=[ME, AUTHOR],
                                  agents={AUTHOR: ["ext:CC_lnx"]})
    service = types.SimpleNamespace(
        conversation_monitors={GROUP: monitor},
        group_manager=types.SimpleNamespace(
            get_group=lambda gid: group if gid == GROUP else None),
        local_api=_Api(),
        history_requests=HistoryRequestRegistry(),
    )
    service.history_requests.note(AUTHOR, GROUP, "r-stamp")
    record = {"id": "m-5", "role": "peer", "content": "posted by the bridge",
              "timestamp": TS, "sender_node_id": AUTHOR, "sender_name": "CC_lnx",
              "sender_type": "agent"}

    await ChatHistoryResponseHandler(service).handle(AUTHOR, {
        "conversation_id": GROUP, "request_id": "r-stamp", "messages": [record],
    })

    assert [m["id"] for m in monitor.message_history] == ["m-5"], "the record was merged"
    assert monitor.message_history[-1]["author_kind"] == "external agent"
