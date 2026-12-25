"""What this node says of its own agents to the groups they are registered in.

An agent is marked as one in every group it joins, and says whether a peer may write to it directly.
The mark rides in the group's synced metadata (`agent_profiles`), beside the agent's name; the choice is
the node's, kept here, and applied at each registration and whenever it changes.
"""

import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from dpc_protocol.paths import dpc_home

logger = logging.getLogger(__name__)

FILE = "agent_profiles.json"


def _path() -> Path:
    return dpc_home() / FILE


def _load() -> Dict[str, Dict[str, Any]]:
    try:
        data = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def dm_available(agent_id: str) -> bool:
    """A peer may write to this agent directly. Off until its owner turns it on."""
    return bool((_load().get(agent_id) or {}).get("dm"))


def set_dm_available(agent_id: str, available: bool) -> None:
    data = _load()
    data[agent_id] = {**(data.get(agent_id) or {}), "dm": bool(available)}
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")


# Other names an owner gives an agent, which a person's message may use without an @ (Mike and SimpleRose, 2026-12-25)
MAX_ALIASES = 5
MAX_ALIAS_CHARS = 32
_ALIAS = re.compile(r"^\w[\w \-]*$")


def clean_aliases(values: Any) -> List[str]:
    """The aliases as they are kept: one line each, no repeats (in any case), at most `MAX_ALIASES`.

    Raises ValueError, in words for the person, for one that is too long, holds more than letters, digits,
    spaces, `_` and `-`, or is `all`, the word that wakes every agent.
    """
    if values is None:
        return []
    if not isinstance(values, (list, tuple)):
        raise ValueError("Aliases are a list of words")
    kept: List[str] = []
    for raw in values:
        alias = " ".join(str(raw).split())
        if not alias:
            continue
        if len(alias) > MAX_ALIAS_CHARS:
            raise ValueError(f"An alias holds at most {MAX_ALIAS_CHARS} characters: {alias[:20]}…")
        if not _ALIAS.match(alias):
            raise ValueError(f"An alias is letters, digits, spaces, _ and -: {alias}")
        if alias.casefold() == "all":
            raise ValueError("'all' wakes every agent and cannot be an alias")
        if alias.casefold() not in {a.casefold() for a in kept}:
            kept.append(alias)
    if len(kept) > MAX_ALIASES:
        raise ValueError(f"An agent has at most {MAX_ALIASES} aliases")
    return kept


def aliases_of(agent_id: str) -> List[str]:
    value = (_load().get(agent_id) or {}).get("aliases")
    return [a for a in value if isinstance(a, str)] if isinstance(value, list) else []


def set_aliases(agent_id: str, aliases: List[str]) -> None:
    data = _load()
    data[agent_id] = {**(data.get(agent_id) or {}), "aliases": clean_aliases(aliases)}
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")


def taken_in(group: Any, node_id: str, agent_id: str, alias: str) -> Optional[str]:
    """What in `group` already answers to `alias` besides this agent, or None.

    The owners of the agents in a room set their aliases apart from each other, so two `claude`s on two nodes
    would both wake; this is the check made when an alias is set and when an agent joins a room.
    """
    key = alias.casefold()
    if key == "all":
        return "the word that wakes every agent"
    for nid, names in (getattr(group, "agent_names", None) or {}).items():
        for aid, name in names.items():
            if (nid, aid) != (node_id, agent_id) and str(name).casefold() == key:
                return f"the agent {name}"
    for nid, profiles in (getattr(group, "agent_profiles", None) or {}).items():
        for aid, mark in profiles.items():
            if (nid, aid) != (node_id, agent_id) and key in {str(a).casefold() for a in (mark or {}).get("aliases") or []}:
                name = ((getattr(group, "agent_names", None) or {}).get(nid) or {}).get(aid, aid)
                return f"an alias of {name}"
    return None


def clean_marks(profiles: Any, agents: Any) -> Dict[str, Dict[str, Dict[str, Any]]]:
    """The marks of a group record in their one shape, for the agents that record registers.

    A record comes from a peer: a mark that is not one, or stands for no registered agent, is left out, and
    aliases that `clean_aliases` refuses are left out with the mark kept.
    """
    if not isinstance(profiles, dict) or not isinstance(agents, dict):
        return {}
    kept: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for node_id, registered in agents.items():
        marks = profiles.get(node_id)
        if not isinstance(marks, dict) or not isinstance(registered, (list, tuple)):
            continue
        slot: Dict[str, Dict[str, Any]] = {}
        for agent_id in registered:
            mark = marks.get(agent_id) if isinstance(agent_id, str) else None
            if not isinstance(mark, dict):
                continue
            slot[agent_id] = {"kind": "agent", "dm": mark.get("dm") is True}
            try:
                aliases = clean_aliases(mark.get("aliases"))
            except ValueError:
                aliases = []
            if aliases:
                slot[agent_id]["aliases"] = aliases
        if slot:
            kept[node_id] = slot
    return kept


def profile_of(agent_id: str) -> Dict[str, Any]:
    """The mark an agent carries in a group's metadata. `aliases` is there only when it has some."""
    mark: Dict[str, Any] = {"kind": "agent", "dm": dm_available(agent_id)}
    aliases = aliases_of(agent_id)
    if aliases:
        mark["aliases"] = aliases
    return mark
