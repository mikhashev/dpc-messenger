"""
BackgroundModelsService — the node-level device and backend keys of the background models.

Follows the VoiceService pattern (docs/decisions/001-service-split.md): no older service
owns these keys — KnowledgeService is PCM/consensus, VoiceService is voice — and the
config-parity audit (audit/config_ui_parity_2026-11-27.md) found none of them had a UI
writer (card A-NODE-HAS-NO-ONE-SWITCH-THAT-KEEPS-ITS-BACKGROUND-MODELS-OFF-THE-GPU).

Responsibilities:
- get/save of [memory] embedding_device — the only source since the per-profile
  `memory.embedding_device` copies were migrated into it once and retired
  (THE-AGENT-PROFILE-COPIES-OF-EMBEDDING-DEVICE-STILL-DECIDE-WHILE-THE-FORM-SAYS-AUTO)
- get/save of [knowledge_graph] gliner_device and backend
- get/save of [background_models] model_child, whisper_idle_s, gliner_idle_s and embedding_idle_s (ADR-055)
- the one-startup migration of those profile copies (migrate_profile_embedding_devices)

NOT in scope (stays where it is):
- the readers themselves (service start, knowledge_graph.KnowledgeGraph)
- [local_transcription] device — Whisper's key, covered by its own section
"""

import logging
import sys
import threading
from typing import Any, Dict

from .dpc_agent.memory import loaded_embedding_device

logger = logging.getLogger(__name__)

#: The devices a profile copy could name (the config.ini reader's own set).
_PROFILE_DEVICES = ("cpu", "cuda", "mps")


def migrate_profile_embedding_devices(settings: Any, firewall: Any) -> None:
    """Retire the per-profile `memory.embedding_device` copies, once, at startup.

    The copies were editable only by hand in JSON and still decided while the form
    said auto. In the spirit of the firewall's own `_migrate_tool_settings_out_of_tools`
    (firewall.py): values are moved, never rewritten. When the node setting is still
    auto, the first profile in file order that names a device is written to config.ini
    through the existing setter — a disagreement is one warning listing every name and
    value, and the first still wins; when the node setting already names a device, it
    stands. The key is then removed from every profile and the rules are saved through
    the firewall's own API. Other profile keys are untouched, and a start that finds no
    copy writes nothing, so a second start is a no-op. The caller hands the migrated
    value to the memory module right after (service start), so a moved device is in
    force in the same run.

    A start is never stopped by this migration: a config.ini or a rules file that
    cannot be written is one ERROR line, the copies stay as they are on disk, and
    the next start tries again.
    """
    rules = firewall.get_rules_as_dict()
    profiles = rules.get("agent_profiles")
    if not isinstance(profiles, dict):
        return
    holders = []  # (profile name, its memory block), in file order
    for name, profile in profiles.items():
        block = profile.get("memory") if isinstance(profile, dict) else None
        if isinstance(block, dict) and "embedding_device" in block:
            holders.append((name, block))
    if not holders:
        return

    named = [(name, block["embedding_device"]) for name, block in holders]
    devices = [(name, value.strip().lower()) for name, value in named
               if isinstance(value, str) and value.strip().lower() in _PROFILE_DEVICES]
    node = settings.get_embedding_device()
    if node == "auto" and devices:
        winner_name, winner = devices[0]
        if len({value for _, value in devices}) > 1:
            logger.warning(
                "Agent profiles disagree about memory.embedding_device (%s); "
                "the first in file order wins",
                ", ".join(f"{name}={value}" for name, value in devices),
            )
        try:
            settings.set_background_model_settings(embedding_device=winner)
        except (OSError, ValueError) as e:
            # The setter changes memory before it writes: this run uses the device
            # all the same. Not on disk, so not retired from the profiles.
            logger.error(
                "Could not move %s from profile %s into [memory] embedding_device "
                "(%s: %s); this run uses it all the same, config.ini on disk does not "
                "have it, and the copies stay for the next start",
                winner, winner_name, e.__class__.__name__, e,
            )
            return
        logger.info(
            "Moved %s from profile %s into [memory] embedding_device, "
            "and retired the key from %d profile(s)",
            winner, winner_name, len(holders),
        )
    elif node != "auto":
        logger.info(
            "The node setting %s stands, the key retired from %d profile(s)",
            node, len(holders),
        )
    else:
        logger.info(
            "No profile named a device; [memory] embedding_device stays auto, "
            "the key retired from %d profile(s)",
            len(holders),
        )

    for _name, block in holders:
        del block["embedding_device"]
    try:
        ok, message, errors = firewall.save_rules_from_dict(rules)
    except OSError as e:
        logger.error(
            "Could not retire memory.embedding_device from the agent profiles "
            "(%s: %s); config.ini keeps what was written above, the copies stay "
            "for the next start", e.__class__.__name__, e,
        )
        return
    if not ok:
        logger.error(
            "Could not retire memory.embedding_device from the agent profiles "
            "(%s: %s); config.ini keeps what was written above, the copies stay "
            "for the next start", message, "; ".join(errors),
        )


class BackgroundModelsService:
    """
    The node-level background-model keys of config.ini: where each background model
    runs and which store the agent graphs use.

    Dependencies injected at construction time (no EventBus):
    - settings: Settings — config read/write
    - local_api: LocalApiServer — UI event broadcasting
    """

    def __init__(self, settings: Any, local_api: Any):
        self.settings = settings
        self.local_api = local_api

    async def get_background_model_config(self) -> Dict[str, Any]:
        """Get the node-level background model configuration and active embedding device."""
        try:
            config = self.settings.get_background_model_settings()
            return {"status": "success",
                    "embedding_device_in_use": loaded_embedding_device(),
                    **config}
        except Exception as e:
            logger.error("Error getting background model config: %s", e, exc_info=True)
            return {
                "status": "error",
                "message": str(e)
            }

    async def save_background_model_config(self, config: Dict[str, Any]) -> Dict[str, Any]:
        """
        Save the background model configuration (the three node-level keys).

        UI Integration: Called when user saves the background models form. The config
        dict's keys are the config.ini keys; a key left out keeps its stored value. An
        invalid value is refused with its reason and nothing is written. When a saved
        value is in force is not the same for the three keys — the next backend start
        for embedding_device, the next graph open (or first model load) for the two
        [knowledge_graph] keys — and the form says so per key rather than here.

        Args:
            config: Background model configuration dict

        Returns:
            Dict with status and message
        """
        known = {"embedding_device", "gliner_device", "backend", "model_child", "whisper_idle_s",
                 "gliner_idle_s", "embedding_idle_s"}
        try:
            unknown = set(config) - known - {"status"}
            if unknown:
                return {
                    "status": "error",
                    "message": f"Unknown background model key(s): {', '.join(sorted(unknown))}"
                }
            self.settings.set_background_model_settings(
                **{k: v for k, v in config.items() if k != "status"})
            stored = self.settings.get_background_model_settings()
            if not stored.get("model_child"):
                # ADR-055 D2: a settings change that replaces the GLiNER and embedding model
                # children stops them (after any call in flight); each module is loaded only where
                # they can exist. The stop waits for the exits, so it runs beside the reply, never
                # on the read loop.
                for module_name, thread_name in (
                    ("dpc_client_core.dpc_agent.gliner_model_child", "gliner-model-child-stop"),
                    ("dpc_client_core.dpc_agent.embedding_model_child", "embedding-model-child-stop"),
                ):
                    child_mod = sys.modules.get(module_name)
                    if child_mod is not None and child_mod.has_children():
                        threading.Thread(
                            target=child_mod.stop_children_when_idle,
                            args=("[background_models] model_child turned off",),
                            name=thread_name, daemon=True,
                        ).start()
            await self.local_api.broadcast_event("background_model_config_updated", stored)
            return {
                "status": "success",
                "message": "Background model settings saved successfully"
            }
        except ValueError as e:
            return {
                "status": "error",
                "message": str(e)
            }
        except Exception as e:
            logger.error("Error saving background model config: %s", e, exc_info=True)
            return {
                "status": "error",
                "message": str(e)
            }
