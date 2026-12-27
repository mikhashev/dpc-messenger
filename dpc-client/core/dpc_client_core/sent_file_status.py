"""What became of each file of a message this node sent.

The sender's record carries, per attachment, one of four words in `status`
(one-to-one) or in `member_status[<node id>].status` (a group, per member):

- `waiting`: not accepted yet (offered, or held back until an upload slot is free);
- `sending`: the receiver accepted it and it is on its way;
- `delivered`: the receiver sent FILE_COMPLETE, or answered `already_received`;
- `not_delivered`, with `reason` (the FILE_CANCEL word, or one of the local ones
  below) and the receiver's `denial_reason` when it sent one.

Records written before these words carry `completed`, which said nothing about
delivery on a message of several files; they are left as they are.

The words are this node's own. They sit outside the signed preimage and the
chain hash (as every attachment field does), history sync strips them on the way
out (`without_sent_status`) and drops any that arrive.

Which files are still open is kept in memory (`FileTransferManager.open_sent_files`),
so `waiting` or `sending` read off a record of an earlier run is shown as not
delivered (`settled_attachment`): the node stopped with the offer open.
"""

import asyncio
import logging
import os
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

WAITING = "waiting"
SENDING = "sending"
DELIVERED = "delivered"
NOT_DELIVERED = "not_delivered"
OPEN_STATUSES = (WAITING, SENDING)
SENT_STATUSES = (WAITING, SENDING, DELIVERED, NOT_DELIVERED)

# Reasons this node gives by itself, beside the FILE_CANCEL words.
PEER_DISCONNECTED_REASON = "peer_disconnected"  # the word the UI event already uses
OFFLINE_REASON = "offline"                      # a group member that was not connected
NOT_A_MEMBER_REASON = "not_a_member"            # it left the group before the offer
NODE_STOPPED_REASON = "node_stopped"            # this node stopped with the offer open

_STATUS_FIELDS = ("status", "reason", "denial_reason", "transfer_id")


def new_status(status: str, reason: Optional[str] = None) -> Dict[str, Any]:
    return {"status": status, **({"reason": reason} if reason else {})}


def group_member_status(members: List[str], me: str, connected) -> Dict[str, Dict[str, Any]]:
    """`member_status` of a file about to be offered to a group's other members."""
    return {m: new_status(WAITING) if m in connected else new_status(NOT_DELIVERED, OFFLINE_REASON)
            for m in members if m != me}


def note_recorded(manager: Any, conversation_id: str, message_id: str, attachments: List[Dict[str, Any]]) -> None:
    """The message was just recorded: its `waiting` files are this run's to finish from now on, the ones
    still being hashed or held back for an upload slot included (`settled_attachment` reads this)."""
    for index, attachment in enumerate(attachments):
        rows = attachment.get("member_status") or {conversation_id: attachment}
        manager.open_sent_files.update(
            (conversation_id, message_id, index, node) for node, row in rows.items()
            if row.get("status") in OPEN_STATUSES)


def _monitor(manager: Any, conversation_id: Optional[str]) -> Any:
    get = getattr(getattr(manager, "service", None), "_get_or_create_conversation_monitor", None)
    return get(conversation_id) if conversation_id and callable(get) else None


def own_record(manager: Any, monitor: Any, message_id: Optional[str]) -> Optional[Dict[str, Any]]:
    """This node's own record of that id, or None."""
    history = getattr(monitor, "message_history", None)
    if not message_id or not isinstance(history, list):
        return None
    me = manager.p2p_manager.node_id
    return next((r for r in reversed(history)
                 if r.get("id") == message_id and r.get("sender_node_id") == me), None)


def _attachment_at(record: Dict[str, Any], index: Optional[int], filename: Optional[str]) -> Optional[int]:
    attachments = record.get("attachments") or []

    def fits(att: Any) -> bool:
        return isinstance(att, dict) and (filename is None or att.get("filename") == filename)

    if isinstance(index, int) and 0 <= index < len(attachments) and fits(attachments[index]):
        return index
    if filename is None:
        return None
    found = next((i for i, att in enumerate(attachments) if fits(att)), None)
    if found is None and len(attachments) == 1 and isinstance(attachments[0], dict):
        # A group screenshot is recorded under the pasted name and offered under
        # the name on disk, which may carry `_N`.
        return 0
    return found


def _entry(attachment: Dict[str, Any], member: Optional[str]) -> Dict[str, Any]:
    """Where the words are kept: the attachment itself, or the member's row."""
    if member is None:
        return attachment
    return attachment.setdefault("member_status", {}).setdefault(member, {})


def note_status(
    manager: Any, *, conversation_id: Optional[str], message_id: Optional[str], node_id: str,
    status: str, reason: Optional[str] = None, denial_reason: Optional[str] = None,
    transfer_id: Optional[str] = None, attachment_index: Optional[int] = None,
    filename: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Write one file's status on this node's record and tell the UI.

    Returns the `attachment_status` event, or None when no record of ours holds
    the file or the word belongs to an earlier offer of it (`Send again` started
    a new one meanwhile). Everything but `sending` is saved at once; a crash
    while sending leaves `waiting` on disk, which reads as not delivered too.
    """
    monitor = _monitor(manager, conversation_id)
    record = own_record(manager, monitor, message_id)
    if record is None:
        return None
    index = _attachment_at(record, attachment_index, filename)
    if index is None:
        return None
    member = node_id if str(conversation_id).startswith("group-") else None
    entry = _entry(record["attachments"][index], member)
    held = entry.get("transfer_id")
    if status != WAITING and transfer_id and held and held != transfer_id:
        return None
    for field in _STATUS_FIELDS[:3]:
        entry.pop(field, None)
    entry["status"] = status
    if reason:
        entry["reason"] = reason
    if denial_reason:
        entry["denial_reason"] = denial_reason
    if transfer_id:
        entry["transfer_id"] = transfer_id
    elif status == WAITING:
        entry.pop("transfer_id", None)

    key = (conversation_id, message_id, index, node_id)
    if status in OPEN_STATUSES:
        manager.open_sent_files.add(key)
    else:
        manager.open_sent_files.discard(key)

    monitor._history_dirty = True
    if status != SENDING and monitor.save_history() is False:
        logger.warning("Status %s of %s noted on record %s but the history was not saved yet",
                       status, filename or index, message_id)

    event = {"conversation_id": conversation_id, "message_id": message_id, "attachment_index": index,
             **{f: entry[f] for f in _STATUS_FIELDS if entry.get(f)}}
    if member:
        event["node_id"] = member
    _broadcast(manager, event)
    return event


def _broadcast(manager: Any, event: Dict[str, Any]) -> None:
    api = getattr(manager, "local_api", None) or getattr(manager.service, "local_api", None)
    if api is None:
        return
    try:
        # Its own task: the writers include a dict removal, which cannot await.
        task = asyncio.get_running_loop().create_task(api.broadcast_event("attachment_status", event))
    except RuntimeError:
        return  # no loop: the record holds the word, the UI reads it with the history
    manager.background_tasks.add(task)
    task.add_done_callback(manager.background_tasks.discard)


def note_transfer(manager: Any, transfer: Any, status: str, reason: Optional[str] = None,
                  denial_reason: Optional[str] = None) -> bool:
    """`note_status` for an upload of this node's own message; False when it has no record."""
    if transfer.direction != "upload" or transfer.group_relay:
        return False
    conversation_id = transfer.group_id or transfer.node_id
    message_id = transfer.message_id or transfer.bundle_message_id
    if transfer.request_id:
        # The peer fetched the file by itself (FILE_REQUEST). Only its success
        # says something about the message: a file not delivered then is now.
        if status != DELIVERED:
            return False
        message_id = message_id or _undelivered_record_of(manager, transfer)
    noted = note_status(
        manager, conversation_id=conversation_id, message_id=message_id, node_id=transfer.node_id,
        status=status, reason=reason, denial_reason=denial_reason,
        transfer_id=None if transfer.request_id else transfer.transfer_id,
        attachment_index=transfer.attachment_index, filename=transfer.filename)
    return noted is not None


def _undelivered_record_of(manager: Any, transfer: Any) -> Optional[str]:
    """The id of the one-to-one record holding this file, by name and size, as not delivered."""
    history = getattr(_monitor(manager, transfer.node_id), "message_history", None)
    for record in reversed(history if isinstance(history, list) else []):
        if record.get("sender_node_id") != manager.p2p_manager.node_id:
            continue
        for att in record.get("attachments") or ():
            if (isinstance(att, dict) and att.get("status") in SENT_STATUSES
                    and att["status"] != DELIVERED and att.get("filename") == transfer.filename
                    and att.get("size_bytes") == transfer.size_bytes):
                return record.get("id")
    return None


def _settled(entry: Dict[str, Any], is_open: bool) -> Dict[str, Any]:
    if entry.get("status") not in OPEN_STATUSES or is_open:
        return entry
    return dict(entry, status=NOT_DELIVERED, reason=NODE_STOPPED_REASON)


def settled_attachment(manager: Any, conversation_id: str, record: Dict[str, Any],
                       index: int, attachment: Dict[str, Any]) -> Dict[str, Any]:
    """`attachment` as it is shown: an offer left open by an earlier run is not delivered."""
    open_files = getattr(manager, "open_sent_files", None)
    if not isinstance(open_files, set) or not isinstance(attachment, dict):
        return attachment
    message_id = record.get("id")
    members = attachment.get("member_status")
    if isinstance(members, dict):
        return dict(attachment, member_status={
            m: _settled(e, (conversation_id, message_id, index, m) in open_files)
            for m, e in members.items() if isinstance(e, dict)})
    return _settled(attachment, (conversation_id, message_id, index, conversation_id) in open_files)


def without_sent_status(attachment: Any) -> Any:
    """`attachment` with none of this module's words; itself when it carries none."""
    if not isinstance(attachment, dict):
        return attachment
    drop = {k for k in ("member_status", "reason", "denial_reason") if k in attachment}
    if attachment.get("status") in SENT_STATUSES:
        drop.add("status")
    return {k: v for k, v in attachment.items() if k not in drop} if drop else attachment


def without_local_path(attachment: Any) -> Any:
    """`attachment` naming its file by the name alone, never by where it lies on this disk.

    The name is kept under `file_path` because that key is what tells a receiver,
    older ones included, that the record has a file it may ask for (FILE_REQUEST).
    """
    path = attachment.get("file_path") if isinstance(attachment, dict) else None
    if not path or not isinstance(path, (str, os.PathLike)):
        return attachment
    return dict(attachment, file_path=str(path).replace("\\", "/").rsplit("/", 1)[-1])
