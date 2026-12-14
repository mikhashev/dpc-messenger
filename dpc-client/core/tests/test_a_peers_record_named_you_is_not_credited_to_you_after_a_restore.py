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
