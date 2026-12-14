"""Memory provider config slot (ADR-010, MEM-3.11).

Per-agent memory configuration: embedding model, active recall toggle,
memory provider for episodic extraction.
"""

from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Optional


@dataclass
class MemoryConfig:
    enabled: bool = False
    embedding_model: str = "BAAI/bge-m3"
    active_recall: bool = True
    max_recall_results: int = 3
    memory_provider: Optional[str] = None
    auto_index: bool = True
    # Texts per embedding call. Kept modest on purpose: indexing shares the GPU with
    # whatever else the client has resident (a Whisper model, a local LLM), and a
    # batch large enough to spill into shared memory turns a fast pass into paging.
    batch_size: int = 16
    # Where a document is cut before embedding. The other half of peak memory —
    # cost is batch_size times this — and the half batch_size cannot reach, since one
    # long file fills the window alone. Below bge-m3's own 8192 so a 400 KB file does
    # not decide how much memory an indexing pass needs. Changing it moves the vectors
    # of every document longer than the limit, so it wants a reindex, not a restart.
    max_tokens: int = 4096
    # Where the embedding model runs is NOT here: the model is one per process, so
    # its device belongs to the node — `[memory] embedding_device` in config.ini
    # (memory.py, _resolve_embedding_device). The per-profile copies this field
    # once held were migrated into config.ini once and retired; a hand-written
    # `memory.embedding_device` left in a profile is dropped by from_dict and
    # decides nothing.
    # Who sees each layer, {"L5"|"L6"|"EXT": "private"|"shared"}; None or a missing key
    # keeps agent.DEFAULT_LAYER_AUDIENCE. And the node_groups entry naming the owner's
    # own nodes; None takes the node's (ADR-048 Amendment 2). ADR-048; read live by
    # agent.DpcAgent.turn_audience and firewall.get_own_node_group.
    layer_audience: Optional[dict] = None
    own_node_group: Optional[str] = None
    # The owner's turns see the group knowledge of the groups that list this agent
    # (ADR-056 Decision 5); firewall.get_include_group_knowledge reads it live.
    include_group_knowledge: bool = True

    @classmethod
    def from_dict(cls, data: dict) -> "MemoryConfig":
        known = {k for k in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in known})

    def to_dict(self) -> dict:
        return asdict(self)


def get_memory_config(agent_config: dict) -> MemoryConfig:
    """Extract memory config from agent's config.json."""
    mem_data = agent_config.get("memory", {})
    return MemoryConfig.from_dict(mem_data)
