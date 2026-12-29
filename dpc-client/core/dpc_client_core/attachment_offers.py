"""Offering the files of one message: now, when an upload slot frees, or again.

A message's files are offered in order. When `max_concurrent_transfers` uploads
are open, the rest are held back and offered from a task of their own as slots
free, so the send answers at once and the person keeps their chat. Every file
ends in a status the person sees on the message (`sent_file_status`): a file
held back is offered, or says why it was not.

An unanswered offer keeps its slot until it lapses (120 s at the receiver,
180 s here), so a file held back outlives it; the wait has no fixed length. It
ends on its own only when nothing open has moved for HELD_BACK_QUIET_S, which is
longer than any unanswered offer lives: an upload that never ends (card
AN-UPLOAD-THAT-NEVER-ENDS-KEEPS-ITS-SLOT-UNTIL-RESTART-...) must not hold a
message forever.

An `offer` here is the keyword arguments of `FileTransferManager.send_file`.
"""

import asyncio
import contextlib
import logging
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import conversation_paths
from .managers.file_transfer_manager import (
    MaxConcurrentTransfersExceeded, NO_ANSWER_REASON, NOT_OFFERED_SEND_ERROR,
    NOT_OFFERED_UPLOAD_LIMIT, UNANSWERED_UPLOAD_RELEASE_S,
)
from .sent_files import is_sent_file
from .sent_file_status import (
    DELIVERED, NOT_A_MEMBER_REASON, NOT_DELIVERED, PEER_DISCONNECTED_REASON, SENDING, WAITING,
    note_status, own_record, settled_attachment,
)
from .signing import sign_file_sender

logger = logging.getLogger(__name__)

HELD_BACK_POLL_S = 0.2
HELD_BACK_QUIET_S = UNANSWERED_UPLOAD_RELEASE_S + 60.0
_monotonic = time.monotonic  # Indirection so a test can drive the clock


class _NotOffered(Exception):
    """A held-back file that will not be offered; `reason` is its status word."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


def _left_the_group(service: Any, group_id: Optional[str], node_id: str) -> bool:
    if not group_id:
        return False
    group = service.group_manager.get_group(group_id)
    return group is None or node_id not in group.members


def require_member(service: Any, group_id: str, node_id: str) -> None:
    """Raise when the node left the group while its file was being hashed: it gets no offer."""
    if _left_the_group(service, group_id, node_id):
        raise _NotOffered(NOT_A_MEMBER_REASON)


def note_sent_from(manager: Any, conversation_id: str, message_id: str, index: int, path: Path) -> None:
    """Note in memory which file this one-to-one attachment is, as it is on disk now."""
    stat = path.stat()
    manager.sent_from[(conversation_id, message_id, index)] = (path, stat.st_size, stat.st_mtime_ns)


def attachment_list_of(attachments: List[Dict[str, Any]],
                       indexes: Optional[List[int]] = None) -> List[Dict[str, Any]]:
    """FILE_OFFER `attachment_list`: the files this message is about to offer."""
    return [{"attachment_index": i, "filename": a["filename"], "size_bytes": a["size_bytes"],
             "mime_type": a.get("mime_type") or "application/octet-stream"}
            for i, a in enumerate(attachments) if indexes is None or i in indexes]


def record_text(attachments: List[Dict[str, Any]], caption: str) -> str:
    """The text of the sender's record: what the person wrote, or a line naming the files."""
    if caption:
        return caption
    if len(attachments) == 1:
        a0 = attachments[0]
        noun = "screenshot" if a0.get("type") == "image" else "file"
        # An image's attachment carries `size_bytes` only.
        size_mb = a0["size_mb"] if "size_mb" in a0 else round(a0["size_bytes"] / (1024 * 1024), 2)
        return f"Sent {noun}: {a0['filename']} ({size_mb} MB)"
    return f"Sent {len(attachments)} attachments"


def _conversation(offer: Dict[str, Any]) -> str:
    return offer.get("group_id") or offer["node_id"]


def _message_id(offer: Dict[str, Any]) -> Optional[str]:
    return offer.get("bundle_message_id") or offer.get("message_id")


def note_not_offered(service: Any, offer: Dict[str, Any], error: BaseException) -> str:
    """The status of a file whose offer could not be made; returns the reason."""
    if isinstance(error, _NotOffered):
        reason = error.reason
    elif isinstance(error, MaxConcurrentTransfersExceeded):
        reason = NOT_OFFERED_UPLOAD_LIMIT
    elif offer["node_id"] not in service.p2p_coordinator.get_connected_peers():
        reason = PEER_DISCONNECTED_REASON
    else:
        reason = NOT_OFFERED_SEND_ERROR
    note_status(
        service.file_transfer_manager, conversation_id=_conversation(offer),
        message_id=_message_id(offer), node_id=offer["node_id"], status=NOT_DELIVERED,
        reason=reason, attachment_index=offer.get("attachment_index"),
        filename=offer["file_path"].name)
    return reason


def start_held_back(service: Any, offers: List[Dict[str, Any]]) -> None:
    """Offer `offers` as slots free, in a task; their files are held meanwhile."""
    if not offers:
        return
    manager = service.file_transfer_manager
    files = contextlib.ExitStack()
    for path in {offer["file_path"] for offer in offers}:
        # Entered here, before the caller lets go of a screenshot that is not kept.
        files.enter_context(manager.using_file(path))
    logger.info("%d file(s) are offered as upload slots free", len(offers))
    task = asyncio.get_running_loop().create_task(_offer_held_back(service, offers, files))
    manager.background_tasks.add(task)
    task.add_done_callback(manager.background_tasks.discard)


async def _offer_held_back(service: Any, offers: List[Dict[str, Any]],
                           files: contextlib.ExitStack) -> None:
    manager = service.file_transfer_manager
    with files:
        for offer in offers:
            try:
                await _send_when_free(service, offer)
            except Exception as e:  # noqa: BLE001 - said on the message, and the next is tried
                logger.warning("File %s held back for %s was not offered: %s",
                               offer["file_path"].name, offer["node_id"][:20], e)
                note_not_offered(service, offer, e)
    for offer in offers:
        if manager.is_unsaved_screenshot(offer.get("image_metadata")):
            manager.delete_unsaved_screenshot(offer["file_path"])


async def _send_when_free(service: Any, offer: Dict[str, Any]) -> str:
    manager = service.file_transfer_manager
    seen, since = None, _monotonic()
    while True:
        why_not = _no_longer_wanted(service, offer)
        if why_not:
            raise _NotOffered(why_not)
        try:
            return await manager.send_file(**offer)
        except MaxConcurrentTransfersExceeded:
            activity = manager.upload_activity()
            if activity != seen:
                seen, since = activity, _monotonic()
            elif _monotonic() - since >= HELD_BACK_QUIET_S:
                raise
            await asyncio.sleep(HELD_BACK_POLL_S)


def _no_longer_wanted(service: Any, offer: Dict[str, Any]) -> Optional[str]:
    """Why a held-back file is not to be offered any more, or None.

    The peer has gone, or is not in the group any more; or it let an offer of this very message lapse and took
    none of its files: the question listed them all and nobody was there, so
    asking about the rest would only start another two minutes of the same.
    """
    node_id = offer["node_id"]
    if node_id not in service.p2p_coordinator.get_connected_peers():
        return PEER_DISCONNECTED_REASON
    if _left_the_group(service, offer.get("group_id"), node_id):
        return NOT_A_MEMBER_REASON
    conversation_id = _conversation(offer)
    monitor = service._get_or_create_conversation_monitor(conversation_id)
    record = own_record(service.file_transfer_manager, monitor, _message_id(offer))
    # Only the files offered in this round: `Send again` of one file must not be
    # stopped by what an earlier offer of another came to.
    this_round = {f["attachment_index"] for f in offer.get("attachment_list") or ()}
    rows = [(att.get("member_status") or {}).get(node_id) or {} if offer.get("group_id") else att
            for i, att in enumerate((record or {}).get("attachments") or ())
            if i in this_round and isinstance(att, dict)]
    if (any(r.get("reason") == NO_ANSWER_REASON for r in rows)
            and not any(r.get("status") in (SENDING, DELIVERED) for r in rows)):
        return NO_ANSWER_REASON
    return None


# --- Send again ----------------------------------------------------------------


def _caption_of(record: Dict[str, Any]) -> str:
    """What the person wrote with the files, taken back out of the record's text."""
    attachments = [a for a in record.get("attachments") or () if isinstance(a, dict)]
    text = str(record.get("content") or "")
    text = text.split("[VL] image description", 1)[0].strip()
    try:
        return "" if text == record_text(attachments, "") else text
    except KeyError:  # an attachment without the fields the line is made of
        return text


def _image_metadata(attachment: Dict[str, Any], caption: str, timestamp: Any) -> Optional[Dict[str, Any]]:
    if attachment.get("type") != "image":
        return None
    return {"dimensions": attachment.get("dimensions") or {},
            "thumbnail_base64": attachment.get("thumbnail") or "",
            "source": "clipboard", "captured_at": timestamp or "", "text": caption}


def _lies_where_it_was_sent_from(manager: Any, conversation_id: str, message_id: str,
                                 index: int, attachment: Dict[str, Any]) -> bool:
    """Whether the attachment's path is one this node sent that file from, unchanged since.

    Asked of what the send noted, never of the record alone: a record can come from a peer.
    """
    path = attachment.get("file_path")
    if not path:
        return False
    noted = manager.sent_from.get((conversation_id, message_id, index))
    if noted is None or str(noted[0]) != str(path):
        return is_sent_file(conversation_id, attachment)
    try:
        stat = noted[0].stat()
        return noted[0].is_file() and (stat.st_size, stat.st_mtime_ns) == noted[1:]
    except OSError:
        return False


def send_again(service: Any, conversation_id: str, message_id: str,
               attachment_indexes: Optional[List[int]] = None) -> Dict[str, Any]:
    """Offer again the files of a sent message that were not delivered.

    From the copy kept in the conversation's files, or, for a one-to-one file that
    has none, from where it was sent, under the message's own id,
    so a receiver files them with the ones it already has. The receiver is asked
    again: an earlier answer was about the earlier offer. In a group only the
    members who did not get a file are offered it, those connected now.
    """
    manager = service.file_transfer_manager
    group_id = conversation_id if str(conversation_id).startswith("group-") else None
    monitor = service._get_or_create_conversation_monitor(conversation_id)
    record = own_record(manager, monitor, message_id)
    if record is None:
        return {"status": "error", "message": "This message is not in the chat's history any more"}

    connected = service.p2p_coordinator.get_connected_peers()
    if group_id:
        group = service.group_manager.get_group(group_id)
        if not group:
            return {"status": "error", "message": f"Group {group_id} not found"}
        recipients = [m for m in group.members if m in connected]
    else:
        recipients = [conversation_id] if conversation_id in connected else []
    if not recipients:
        return {"status": "error", "message": "Not connected: nobody to send the file to now"}

    attachments = record.get("attachments") or []
    folder = monitor._get_conversation_dir()
    kept_in = [folder / "files"]
    kept_in += conversation_paths.store_files_dirs(folder.parent, conversation_id)
    wanted: Dict[str, List[int]] = {}
    gone: List[str] = []
    for index, attachment in enumerate(attachments):
        if attachment_indexes is not None and index not in attachment_indexes:
            continue
        shown = settled_attachment(manager, conversation_id, record, index, attachment)
        rows = shown.get("member_status") or {} if group_id else {conversation_id: shown}
        missing = [m for m in recipients if (rows.get(m) or {}).get("status") == NOT_DELIVERED]
        if not missing:
            continue
        if not (conversation_paths.is_file_inside(attachment.get("file_path"), kept_in)
                or (not group_id and _lies_where_it_was_sent_from(
                    manager, conversation_id, message_id, index, attachment))):
            gone.append(str(attachment.get("filename")))
            continue
        for member in missing:
            wanted.setdefault(member, []).append(index)
    if not wanted:
        return {"status": "error", "message": (
            f"The file is not on this node any more, or has changed: {', '.join(gone)}" if gone
            else "Nothing to send again to anyone connected now")}

    caption = _caption_of(record)
    # A message sent file by file (`send_group_file`, a voice message) was never a bundle.
    bundled = not group_id or record.get("bundle_attachment_count") is not None
    offers = []
    for member, indexes in wanted.items():
        listed = attachment_list_of(attachments, indexes)
        for index in indexes:
            attachment = attachments[index]
            image_metadata = _image_metadata(attachment, caption, record.get("timestamp"))
            voice_metadata = attachment.get("voice_metadata") if attachment.get("type") == "voice" else None
            offer = {
                "node_id": member, "file_path": Path(attachment["file_path"]),
                "image_metadata": image_metadata, "voice_metadata": voice_metadata,
                "text": None if image_metadata or voice_metadata else caption,
                "reply_to_message_id": record.get("reply_to_message_id"),
            }
            if group_id:
                offer.update(group_id=group_id, message_id=message_id,
                             file_description=attachment.get("file_description"))
                if record.get("sender_type") == "agent":
                    offer["file_sender"] = sign_file_sender(
                        attachment.get("file_description"), conversation_id=group_id,
                        agent_name=record.get("sender_name"), text=caption) or None
            else:
                offer["sign_description"] = True
            if bundled:
                offer.update(bundle_message_id=message_id, attachment_index=index,
                             attachment_count=len(attachments), attachment_list=listed)
            offers.append(offer)
            note_status(manager, conversation_id=conversation_id, message_id=message_id,
                        node_id=member, status=WAITING, attachment_index=index)

    # In a task: each file is hashed again before its offer, and the message says
    # what becomes of each.
    start_held_back(service, offers)
    result: Dict[str, Any] = {"status": "sending", "message_id": message_id}
    if gone:
        result["warnings"] = [f"{name}: the file is not on this node any more, or has changed" for name in gone]
    return result
