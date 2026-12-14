"""A peer's record stored under "You" is not the owner's "You" on this node.

An outgoing one-to-one record is stored as "You" (CoreService.send_p2p_message).
A history restore hands the peer's copy of it over as it is, so on the node that
asks it is a record of the OTHER node named "You". The chat draws it from the
record's name (UI side, messageMapper.foreignRecordName); here the extraction
buffers are checked: the peer's words must not be credited to "You". The stored
record keeps its name, because sender_name is inside the signed preimage.
"""

from dpc_client_core.conversation_monitor import ConversationMonitor

ME = "dpc-node-" + "a" * 32
PEER = "dpc-node-" + "b" * 32


def _monitor():
    participants = [{"node_id": ME, "name": "Me", "context": "local"},
                    {"node_id": PEER, "name": "Bob", "context": "peer"}]
    return ConversationMonitor(conversation_id=PEER, participants=participants, llm_manager=None)


def _rec(rid, node, name, ts):
    return {"id": rid, "role": "user", "content": f"text {rid}", "sender_node_id": node,
            "sender_name": name, "timestamp": f"2026-12-14T10:00:0{ts}+00:00"}


def _buffer_names(m):
    return {x.text: x.sender_name for x in m.message_buffer}


def test_the_peers_record_named_you_is_the_peers_in_the_buffers_and_kept_as_stored():
    m = _monitor()
    m.import_history([_rec("1", PEER, "You", 1)], transport_node_id=PEER)
    assert _buffer_names(m) == {"text 1": "Bob"}
    assert m.message_history[0]["sender_name"] == "You"


def test_this_nodes_own_record_keeps_you():
    m = _monitor()
    m.import_history([_rec("1", ME, "You", 1)], transport_node_id=PEER)
    assert _buffer_names(m) == {"text 1": "You"}


def test_a_peer_record_with_a_real_name_is_untouched_and_a_padded_you_is_still_you():
    m = _monitor()
    m.import_history([_rec("1", PEER, "Robert", 1), _rec("2", PEER, " YOU ", 2)],
                     transport_node_id=PEER)
    assert _buffer_names(m) == {"text 1": "Robert", "text 2": "Bob"}


def test_an_unknown_author_named_you_falls_back_to_its_node_id():
    other = "dpc-node-" + "c" * 32
    m = _monitor()
    m.import_history([_rec("1", other, "You", 1)], transport_node_id=PEER)
    assert _buffer_names(m) == {"text 1": other}


# --- after a restart: the buffers are rebuilt from history.json, not imported -----------

def _rebuilt_names(m):
    m.message_history = [dict(r) for r in m.message_history]
    m.full_conversation.clear()
    m.message_buffer.clear()
    m.rebuild_extraction_buffers_from_history()
    return {x.text: x.sender_name for x in m.message_buffer}, {x.text: x.sender_name for x in m.full_conversation}


def test_a_rebuild_names_the_peer_for_its_record_stored_as_you():
    m = _monitor()
    m.message_history = [_rec("1", PEER, "You", 1)]
    buf, full = _rebuilt_names(m)
    assert buf == full == {"text 1": "Bob"}
    assert m.message_history[0]["sender_name"] == "You"


def test_a_rebuild_keeps_you_on_this_nodes_own_record_and_leaves_real_names_alone():
    m = _monitor()
    m.message_history = [_rec("1", ME, "You", 1), _rec("2", PEER, "Robert", 2),
                         _rec("3", PEER, " YOU ", 3)]
    buf, _ = _rebuilt_names(m)
    assert buf == {"text 1": "You", "text 2": "Robert", "text 3": "Bob"}


def test_a_rebuild_keeps_you_on_a_record_with_no_node_id_and_falls_back_to_the_node_id():
    other = "dpc-node-" + "c" * 32
    m = _monitor()
    legacy = _rec("1", ME, "You", 1)
    del legacy["sender_node_id"]
    m.message_history = [legacy, _rec("2", other, "You", 2)]
    buf, _ = _rebuilt_names(m)
    assert buf == {"text 1": "You", "text 2": other}


def test_after_a_restart_the_file_loads_and_the_rebuild_names_the_peer(tmp_path, monkeypatch):
    import json
    monkeypatch.setattr(ConversationMonitor, "persist_history", property(lambda self: True))
    path = tmp_path / "chat" / "history.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"messages": [_rec("1", PEER, "You", 1), _rec("2", ME, "You", 2)]}),
                    encoding="utf-8")
    fresh = _monitor()
    fresh._get_history_path = lambda: path
    assert fresh.load_history() is True
    fresh.full_conversation.clear()
    fresh.message_buffer.clear()
    fresh.rebuild_extraction_buffers_from_history()
    assert _buffer_names(fresh) == {"text 1": "Bob", "text 2": "You"}
