"""One answer for the files of one message (DPTP 1.23 `attachment_list`).

A sender keeps a few uploads open at a time, so the files of one message are
offered over minutes. The first offer lists them all, the person sees one
question with every name and size, and the answer covers the files still to come:
an offer of a file the person already answered is accepted or refused without
asking again.

What an answer covers, and nothing beyond it:

- this sender (the node the offer came over), this group or one-to-one chat, this
  `bundle_message_id` and this list: a `Send again` of some of the files is a list and
  a question of its own, and the answers given to the first one stand beside it;
- the files on the list that was shown, each once: the same index, name, size and
  MIME type. Anything else, a larger file under a listed name included, is asked
  about by itself;
- while the connection lasts (`forget_peer`), and only until the same file is
  offered again: that is the sender's `Send again`, a new question.

The firewall is asked about every offer before this is, so a file its rules
refuse (`blocked_nodes`, `file_transfer`) is refused whatever was answered.
A sender that sends no list has no files to answer for in advance: each of its
offers is asked about, and the UI says how many more were announced.
"""

import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

ACCEPTED = "accepted"
REJECTED = "rejected"

MAX_FILENAME_CHARS = 255
MAX_MIME_CHARS = 128
# Messages kept at once, the oldest dropped: the id is the sender's to choose.
MAX_MESSAGES = 256

# Sender, group or None, `bundle_message_id`, the list as text.
MessageKey = Tuple[str, Optional[str], str, str]


def read_attachment_list(value: Any, *, count: Optional[int], index: Optional[int],
                         filename: Any, size_bytes: Any, mime_type: Any) -> Optional[List[Dict[str, Any]]]:
    """A peer's `attachment_list` when it is well formed and names the very file it
    came with, else None: the offer is then read as one from a sender without it."""
    if not isinstance(value, list) or not count or not (1 <= len(value) <= count):
        return None
    files: Dict[int, Dict[str, Any]] = {}
    for item in value:
        if not isinstance(item, dict):
            return None
        at, name, size, mime = (item.get(k) for k in ("attachment_index", "filename", "size_bytes", "mime_type"))
        if (not isinstance(at, int) or isinstance(at, bool) or not 0 <= at < count or at in files
                or not isinstance(name, str) or not 0 < len(name) <= MAX_FILENAME_CHARS
                or not isinstance(size, int) or isinstance(size, bool) or size < 0
                or not isinstance(mime, str) or len(mime) > MAX_MIME_CHARS):
            return None
        files[at] = {"attachment_index": at, "filename": name, "size_bytes": size, "mime_type": mime}
    own = files.get(index) if index is not None else None
    if own is None or (own["filename"], own["size_bytes"], own["mime_type"]) != (filename, size_bytes, mime_type):
        return None
    return [files[at] for at in sorted(files)]


@dataclass
class _Message:
    shown: List[Dict[str, Any]]
    offered: set = field(default_factory=set)              # indexes offered since `shown` was put up
    answers: Dict[int, str] = field(default_factory=dict)  # for files not offered yet


class OfferAnswers:
    def __init__(self) -> None:
        self._messages: Dict[MessageKey, _Message] = {}

    def answer_for(self, transfer: Any) -> Optional[str]:
        """ACCEPTED or REJECTED when the person already answered this file, else None.

        Called once per arriving offer that would wait for a person.
        """
        key, index = self._key(transfer), transfer.attachment_index
        if key is None or index is None:
            return None
        message = self._messages.get(key)
        if message is None or index in message.offered:
            # The first offer of the message, or a new round of offers: a new question.
            self._messages.pop(key, None)
            message = self._messages[key] = _Message(shown=transfer.attachment_list)
            while len(self._messages) > MAX_MESSAGES:
                del self._messages[next(iter(self._messages))]
        message.offered.add(index)
        return message.answers.pop(index, None)

    def answer_listed(self, transfer: Any, indexes: List[int], answer: str) -> List[int]:
        """Keep the person's answer for files of `transfer`'s message not offered yet.

        Returns the indexes it was kept for: only files that were on the list shown.
        """
        message = self._messages.get(self._key(transfer))
        if message is None:
            return []  # the connection it was offered on is gone, or it carries no list
        listed = {f["attachment_index"] for f in message.shown}
        kept = [i for i in indexes if i in listed and i not in message.offered]
        for index in kept:
            message.answers[index] = answer
        return kept

    def forget_peer(self, node_id: str) -> None:
        for key in [k for k in self._messages if k[0] == node_id]:
            del self._messages[key]

    @staticmethod
    def _key(transfer: Any) -> Optional[MessageKey]:
        if not transfer.bundle_message_id or not transfer.attachment_list:
            return None
        return (transfer.node_id, transfer.group_id, transfer.bundle_message_id,
                json.dumps(transfer.attachment_list, sort_keys=True))
