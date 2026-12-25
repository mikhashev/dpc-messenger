"""A person writes to another node's agent directly (`AGENT_DM`), and the agent answers (`AGENT_DM_REPLY`).

The agent's node decides whether it takes direct messages (`agent_profiles.dm_available`, off until its owner
turns it on). The turn runs on the agent's node as a stranger's: no memory layer is open, no skill is shown, and
what the agent may do follows who asked (ADR-053), exactly as for a peer's mention in a group. The answer goes to
the asker alone and wakes nothing, so two nodes' agents cannot talk each other into a loop through here.

This module holds what both ends share: the id of the conversation each end keeps, and the list of the
conversations this node has opened with another node's agents.
"""

import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from dpc_protocol.paths import dpc_home

logger = logging.getLogger(__name__)

FILE = "agent_dms.json"

# The words of a request, as long as a group post may be; longer is refused, not cut
MAX_TEXT_CHARS = 20000

# Why a request got no answer. One word for "no such agent", "it takes no direct messages" and "it is an external
# agent", so that asking cannot tell which agents a node has.
NOT_AVAILABLE = "not_available"
FAILED = "failed"

# The source of a turn a peer's direct message starts, and the start of its conversation's id
PEER_DM_SOURCE = "peer_dm"
ASKER_PREFIX = "peerdm-"

# What one node may ask of this node's agents: turns not finished yet, and turns started in an hour
MAX_OPEN_TURNS = 3
MAX_TURNS_PER_HOUR = 30

# Questions of one conversation that still wait for an answer; the oldest gives way
MAX_WAITING = 50

_ID = re.compile(r"^[A-Za-z0-9_-]{1,80}$")


def is_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_ID.match(value))


def conversation_id(node_id: str, agent_id: str) -> str:
    """The conversation this node keeps with one agent of another node."""
    if not (is_id(node_id) and is_id(agent_id)):
        raise ValueError("not a node id and an agent id")
    return f"agentdm-{node_id}-{agent_id}"


def asker_conversation_id(asker_node_id: str) -> str:
    """The conversation the agent's own history keeps with one asking node."""
    if not is_id(asker_node_id):
        raise ValueError("not a node id")
    return f"{ASKER_PREFIX}{asker_node_id}"


def is_asker_conversation(value: Any) -> bool:
    """Whether a conversation is an agent's own with one asking node."""
    return isinstance(value, str) and value.startswith(ASKER_PREFIX)


def _path() -> Path:
    return dpc_home() / FILE


def _load() -> Dict[str, Dict[str, Any]]:
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save(data: Dict[str, Dict[str, Any]]) -> None:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")


def note(node_id: str, agent_id: str, name: str = "") -> str:
    """Remember a conversation with another node's agent, so the sidebar lists it after a restart."""
    cid = conversation_id(node_id, agent_id)
    data = _load()
    held = data.get(cid) or {}
    entry = {**held, "node_id": node_id, "agent_id": agent_id, "name": (name or held.get("name") or agent_id)[:80]}
    if held != entry:
        data[cid] = entry
        _save(data)
    return cid


def ask(node_id: str, agent_id: str, message_id: str, name: str = "") -> str:
    """Remember a question before it is sent, so its answer is known when it comes, also after a restart."""
    cid = note(node_id, agent_id, name)
    data = _load()
    data[cid]["waiting"] = [*_waiting(data[cid]), message_id][-MAX_WAITING:]
    _save(data)
    return cid


def _waiting(entry: Dict[str, Any]) -> List[str]:
    value = entry.get("waiting")
    return value if isinstance(value, list) else []


def answered(cid: str, message_id: Optional[str]) -> bool:
    """Whether `message_id` waited for an answer in that conversation; it waits no more."""
    data = _load()
    entry = data.get(cid)
    if not entry or not message_id or message_id not in _waiting(entry):
        return False
    entry["waiting"] = [m for m in _waiting(entry) if m != message_id]
    _save(data)
    return True


def forget(cid: str) -> None:
    data = _load()
    if data.pop(cid, None) is not None:
        _save(data)


def listing() -> List[Dict[str, Any]]:
    return [{"conversation_id": cid, **{k: v for k, v in entry.items() if k != "waiting"}}
            for cid, entry in sorted(_load().items())]


def refusal_for(agent_id: Any, registry_has: bool, dm_available: bool) -> Optional[str]:
    """None when this node's agent may be asked directly, else the one word that says no."""
    if not is_id(agent_id) or str(agent_id).startswith("ext:") or not registry_has or not dm_available:
        return NOT_AVAILABLE
    return None
