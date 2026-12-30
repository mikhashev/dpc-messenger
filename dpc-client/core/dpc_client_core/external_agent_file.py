"""What an external agent may send into a chat as a file: one check for both bridges
(ADR-049 Amendment 3).

The bridge names a path; the backend opens it with its own rights, so the path is checked here
and not in the script. A file goes out only when it is a regular file, stands outside the DPC
home (keys, tokens, settings, other chats) or in the outbox folder there, is of a type on the
list by its name and by its first bytes, is within the size cap, and is the bytes the bridge
hashed. The type, the size and the hash come from one read, and the sender holds its copy to
that hash, so what is checked is what is sent.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional, Union

from dpc_protocol.paths import dpc_home

from .dpc_agent.tools.chat_files import (
    ALLOWED_SUFFIXES, ALLOWED_TYPES_TEXT, KIND_ARCHIVE, KIND_TEXT, _suffix_refusal, file_digest, head_refusal,
)

# The one folder of the DPC home a bridge sends from: where an external agent keeps the texts
# it is about to post (cc_cron_prompt_public.md).
OUTBOX_DIRNAME = ".cc_outbox"

# An agent's own list, the two text types a code change travels in, and archives, which a click
# opens and does not run; a `.gz` has to hold a tar. No script: the chat shows a file one click
# from opening it, and `.py` or `.js` runs there.
EXTERNAL_SUFFIXES: Dict[str, str] = {
    **ALLOWED_SUFFIXES, ".patch": KIND_TEXT, ".diff": KIND_TEXT,
    ".zip": KIND_ARCHIVE, ".gz": KIND_ARCHIVE, ".tgz": KIND_ARCHIVE,
}
EXTERNAL_TYPES_TEXT = f"{ALLOWED_TYPES_TEXT}, a code change (patch, diff), an archive (zip, tar.gz, tgz)"


class CheckedFile(NamedTuple):
    path: Path
    sha256: str
    size: int


def _stands_in(path: Path, folder: Path) -> bool:
    """Whether `path` is inside `folder`, told by the folders themselves and not by their
    spelling: a home reached by another case or a short name is the same home."""
    for parent in path.parents:
        try:
            if os.path.samefile(parent, folder):
                return True
        except OSError:
            continue
    return False


def _home_refusal(path: Path) -> Optional[str]:
    for home in {dpc_home(), Path.home() / ".dpc"}:
        if _stands_in(path, home) and not _stands_in(path, home / OUTBOX_DIRNAME):
            return (f"the file is inside the DPC home, where keys, tokens, settings and other chats "
                    f"are kept; put a copy outside it, or in {home / OUTBOX_DIRNAME}")
    return None


def check_external_agent_file(
    file_path: Any, max_mb: float, sha256: Optional[str] = None, size: Optional[int] = None,
) -> Union[CheckedFile, str]:
    """The file to send, or why it is not sent, in a sentence. Reads the whole file: run it in
    a thread. `sha256` and `size` are the bridge's own reading, when it gives them."""
    from .service import file_transfer_cap_refusal

    if not isinstance(file_path, str) or not file_path.strip():
        return "no file was named"
    if file_path.replace("\\", "/").startswith("//"):
        # Looking at such a path already signs in to the host it names.
        return f"a network or device path is not sent from; copy the file to a local folder: {file_path}"
    if not Path(file_path).is_absolute():
        return f"the path must be absolute: {file_path}"
    try:
        # A link is judged by the file behind it, and sent under that file's name.
        path = Path(file_path).resolve(strict=True)
        if str(path).replace("\\", "/").startswith("//"):
            return f"a link to a network or device path is not sent from; copy the file to a local folder: {file_path}"
        if not path.is_file():
            return f"not a file: {file_path}"
        if os.name == "nt" and ":" in path.name:
            return f"not a file but a stream inside one: {file_path}"
        refusal = (_home_refusal(path) or _suffix_refusal(path.name, EXTERNAL_SUFFIXES, EXTERNAL_TYPES_TEXT)
                   or file_transfer_cap_refusal(path.stat().st_size, max_mb))
        if refusal:
            return refusal
        found_sha256, found_size, head = file_digest(path)
    except (OSError, ValueError, RuntimeError) as e:
        return f"the file could not be read ({e.__class__.__name__}): {file_path}"
    refusal = (file_transfer_cap_refusal(found_size, max_mb)  # it may have grown while it was read
               or head_refusal(path.name, head, EXTERNAL_SUFFIXES, EXTERNAL_TYPES_TEXT))
    if refusal:
        return refusal
    if (sha256 is not None and sha256 != found_sha256) or (size is not None and size != found_size):
        return "the file changed after the bridge read it"
    return CheckedFile(path, found_sha256, found_size)


def check_external_agent_files(attachments: List[Any], max_mb: float) -> Union[List[CheckedFile], str]:
    """Every file of one message (`{kind: "file", file_path, sha256, size_bytes}`), or why the
    message is not sent: the first refusal, with the file it is about."""
    checked = []
    for item in attachments:
        if not isinstance(item, dict) or item.get("kind") != "file":
            return "an external agent attaches a file, nothing else"
        one = check_external_agent_file(item.get("file_path"), max_mb, item.get("sha256"), item.get("size_bytes"))
        if isinstance(one, str):
            name = Path(item["file_path"]).name if isinstance(item.get("file_path"), str) else ""
            return f"{name}: {one}" if name else one
        checked.append(one)
    return checked
