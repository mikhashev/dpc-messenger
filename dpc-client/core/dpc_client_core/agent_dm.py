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
    return f"peerdm-{asker_node_id}"


def _path() -> Path:
    return dpc_home() / FILE


def _load() -> Dict[str, Dict[str, Any]]:
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def note(node_id: str, agent_id: str, name: str = "") -> str:
    """Remember a conversation with another node's agent, so the sidebar lists it after a restart."""
    cid = conversation_id(node_id, agent_id)
    data = _load()
    entry = {"node_id": node_id, "agent_id": agent_id, "name": (name or data.get(cid, {}).get("name") or agent_id)[:80]}
    if data.get(cid) != entry:
        data[cid] = entry
        path = _path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    return cid


def forget(cid: str) -> None:
    data = _load()
    if data.pop(cid, None) is not None:
        _path().write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")


def listing() -> List[Dict[str, Any]]:
    return [{"conversation_id": cid, **entry} for cid, entry in sorted(_load().items())]


def refusal_for(agent_id: Any, registry_has: bool, dm_available: bool) -> Optional[str]:
    """None when this node's agent may be asked directly, else the one word that says no."""
    if not is_id(agent_id) or str(agent_id).startswith("ext:") or not registry_has or not dm_available:
        return NOT_AVAILABLE
    return None
