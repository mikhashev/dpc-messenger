"""
VoiceService — Whisper model lifecycle and voice transcription configuration.

Extracted from service.py as part of the Grand Refactoring (Phase 1a).
See docs/decisions/001-service-split.md for rationale.

Responsibilities:
- Whisper model preloading and downloading
- Voice transcription provider selection
- Per-conversation transcription settings (persist to disk)
- Transcription capability checking

NOT in scope (stays in service.py or handlers):
- send_voice_message / send_group_voice_message (P2P + file transfer)
- _maybe_transcribe_voice_message (triggered by file transfer completion)
- _retroactively_transcribe_conversation (uses conversation_monitors/KnowledgeService)
- _broadcast_voice_transcription (uses p2p_manager)
- transcribe_audio (remote P2P transcription path)
- _handle_transcription_request (P2P handler)
"""

import asyncio
import json
import logging
from pathlib import Path
from typing import Any, Callable, Coroutine, Dict, Optional

from dpc_protocol.paths import dpc_home, resolve_module_home

logger = logging.getLogger(__name__)

_INITIAL_DPC_HOME = dpc_home()
DPC_HOME_DIR = _INITIAL_DPC_HOME


def _dpc_home() -> Path:
    return resolve_module_home(DPC_HOME_DIR, _INITIAL_DPC_HOME)


class VoiceService:
    """
    Whisper model lifecycle and voice transcription configuration.

    Dependencies injected at construction time (no EventBus):
    - llm_manager: LLMManager — provider access
    - settings: Settings — voice config read/write
    - local_api: LocalApiServer — UI event broadcasting
    - on_transcription_enabled: Optional callback for retroactive transcription
      (called when user enables auto-transcribe; implemented in service.py
      as _retroactively_transcribe_conversation which needs conversation_monitors)
    """

    def __init__(
        self,
        llm_manager: Any,
        settings: Any,
        local_api: Any,
        on_transcription_enabled: Optional[Callable[[str], Coroutine]] = None,
        model_download_service: Any = None,
    ):
        self.llm_manager = llm_manager
        self.settings = settings
        self.local_api = local_api
        self._on_transcription_enabled = on_transcription_enabled
        self.model_download_service = model_download_service

        # Voice transcription state (owned by VoiceService)
        self._voice_transcriptions: Dict[str, Dict[str, Any]] = {}
        self._transcription_locks: Dict[str, asyncio.Lock] = {}
        self._voice_transcription_settings: Dict[str, bool] = {}
        self._load_voice_transcription_settings()

    def get_state(self) -> dict:
        """Agent-readable snapshot of VoiceService state."""
        loaded_providers = []
        for alias, p in self.llm_manager.providers.items():
            if p.config.get("type") == "local_whisper":
                if hasattr(p, "is_model_loaded") and p.is_model_loaded():
                    loaded_providers.append(alias)
        return {
            "whisper_providers_loaded": loaded_providers,
            "active_transcriptions": len(self._voice_transcriptions),
            "transcription_enabled_conversations": sum(
                1 for v in self._voice_transcription_settings.values() if v
            ),
        }

    def _provider_supports_voice(self, provider: Any) -> bool:
        """
        Check if a provider supports voice transcription (Whisper).

        v0.13.1+: Updated to support LocalWhisperProvider.

        Args:
            provider: AIProvider instance

        Returns:
            True if provider supports voice transcription, False otherwise
        """
        provider_type = provider.__class__.__name__.replace("Provider", "")

        # Local Whisper provider (offline transcription)
        if provider_type == "LocalWhisper":
            return True

        # OpenAI/OpenAI-compatible providers (cloud-based transcription)
        if provider_type == "OpenAICompatible":
            return True

        # Other providers (Ollama, Anthropic, Z.AI) do not support voice transcription
        return False

    async def set_voice_provider(self, provider_alias: str) -> Dict[str, Any]:
        """
        Set the default voice provider for transcription.

        v0.13.0+: Sets the voice_provider field in providers.json.

        Args:
            provider_alias: Alias of the provider to set as default for voice transcription

        Returns:
            Dictionary with status and message
        """
        import json

        # Validate provider exists and supports voice
        if provider_alias not in self.llm_manager.providers:
            return {
                "status": "error",
                "message": f"Provider '{provider_alias}' not found"
            }

        provider = self.llm_manager.providers[provider_alias]
        if not self._provider_supports_voice(provider):
            return {
                "status": "error",
                "message": f"Provider '{provider_alias}' does not support voice transcription"
            }

        try:
            # Read current config
            config_path = self.llm_manager.config_path
            with open(config_path, 'r') as f:
                config = json.load(f)

            # Update voice_provider
            config["voice_provider"] = provider_alias

            # Save updated config
            with open(config_path, 'w') as f:
                json.dump(config, f, indent=2)

            # Reload providers
            self.llm_manager.reload_providers()

            # Broadcast event
            await self.local_api.broadcast_event("default_providers_updated", {
                "voice_provider": provider_alias
            })

            logger.info(f"Voice provider set to '{provider_alias}'")
            return {
                "status": "success",
                "message": f"Voice provider set to '{provider_alias}'"
            }
        except Exception as e:
            logger.error(f"Failed to set voice provider: {e}", exc_info=True)
            return {
                "status": "error",
                "message": f"Failed to set voice provider: {e}"
            }

    async def preload_whisper_model(self, provider_alias: str | None = None) -> dict:
        """
        Pre-load Whisper model into memory/GPU for faster first transcription.

        Called by UI when user enables auto-transcribe to avoid delays on first voice message.

        Args:
            provider_alias: Optional provider alias (default: first local_whisper provider)

        Returns:
            dict with status and info
        """
        try:
            # Find Whisper provider
            provider_obj = None

            if provider_alias:
                provider_obj = self.llm_manager.providers.get(provider_alias)
                if not provider_obj or provider_obj.config.get("type") != "local_whisper":
                    return {
                        "status": "error",
                        "error": f"Provider '{provider_alias}' is not a local Whisper provider"
                    }
            else:
                # Find first local_whisper provider; a GPU alias's CPU twin is never preloaded as if
                # it were the main alias (ADR-052 L12: never loaded speculatively).
                from .providers.whisper_provider import is_cpu_twin
                for provider in self.llm_manager.providers.values():
                    if provider.config.get("type") == "local_whisper" and not is_cpu_twin(provider):
                        provider_obj = provider
                        provider_alias = provider.alias
                        break

                if not provider_obj:
                    return {
                        "status": "error",
                        "error": "No local Whisper provider configured"
                    }

            # Check if already loaded
            if hasattr(provider_obj, 'is_model_loaded') and provider_obj.is_model_loaded():
                logger.info(f"Whisper model already loaded for provider '{provider_alias}'")
                return {
                    "status": "success",
                    "provider": provider_alias,
                    "already_loaded": True
                }

            # Broadcast loading started event
            await self.local_api.broadcast_event("whisper_model_loading_started", {
                "provider": provider_alias
            })

            # Unload any other loaded Whisper providers to free VRAM before loading
            for alias, p in self.llm_manager.providers.items():
                if alias != provider_alias and p.config.get("type") == "local_whisper":
                    if hasattr(p, 'is_model_loaded') and p.is_model_loaded():
                        logger.info(f"Unloading Whisper provider '{alias}' before loading '{provider_alias}'")
                        await p.unload_model_async(reason="switched_provider")

            # Load model (this runs in thread pool, so it won't block)
            logger.info(f"Pre-loading Whisper model for provider '{provider_alias}'...")

            if hasattr(provider_obj, 'ensure_model_loaded'):
                await provider_obj.ensure_model_loaded()
            else:
                # Fallback: trigger loading via a dummy transcription (silent audio)
                logger.warning(f"Provider '{provider_alias}' doesn't support ensure_model_loaded(), using fallback")
                return {
                    "status": "error",
                    "error": "Provider doesn't support pre-loading"
                }

            # Broadcast loading completed event
            await self.local_api.broadcast_event("whisper_model_loaded", {
                "provider": provider_alias
            })

            logger.info(f"Successfully pre-loaded Whisper model for provider '{provider_alias}'")

            return {
                "status": "success",
                "provider": provider_alias,
                "already_loaded": False
            }

        except Exception as e:
            from .managers.card_lease import LeaseSkipped
            if isinstance(e, LeaseSkipped):
                # ADR-052 3.1: the preload never waits for the card; the model stays lazy.
                logger.info("Whisper preload skipped for '%s': %s", provider_alias, e)
            else:
                logger.error(f"Failed to pre-load Whisper model: {e}", exc_info=True)

            # Broadcast loading failed event
            await self.local_api.broadcast_event("whisper_model_loading_failed", {
                "provider": provider_alias if provider_alias else "unknown",
                "error": str(e)
            })

            return {
                "status": "error",
                "error": str(e)
            }

    async def download_whisper_model(self, provider_alias: str | None = None) -> dict:
        """
        Download Whisper model from HuggingFace to local cache.

        Called by UI when user confirms download in the dialog.

        Args:
            provider_alias: Optional provider alias (default: first local_whisper provider)

        Returns:
            dict with status and info
        """
        claimed = None
        try:
            # Find Whisper provider
            provider_obj = None

            if provider_alias:
                provider_obj = self.llm_manager.providers.get(provider_alias)
                if not provider_obj or provider_obj.config.get("type") != "local_whisper":
                    return {
                        "status": "error",
                        "error": f"Provider '{provider_alias}' is not a local Whisper provider"
                    }
            else:
                # Find first local_whisper provider
                for provider in self.llm_manager.providers.values():
                    if provider.config.get("type") == "local_whisper":
                        provider_obj = provider
                        provider_alias = provider.alias
                        break

                if not provider_obj:
                    return {
                        "status": "error",
                        "error": "No local Whisper provider configured"
                    }

            # Check if provider supports download
            if not hasattr(provider_obj, 'download_model_async'):
                return {
                    "status": "error",
                    "error": f"Provider '{provider_alias}' doesn't support model download"
                }

            model_name = provider_obj.config.get("model", "unknown")

            # The same one-at-a-time guard `download_model` uses, so the two
            # commands cannot fetch one model twice side by side.
            if self.model_download_service:
                if not self.model_download_service.claim(model_name):
                    return self.model_download_service.already_downloading(model_name)
                claimed = model_name

            # Broadcast download started event — model_download_* family (2026-09-24),
            # shared with the embedding model rather than a Whisper-only name.
            if self.model_download_service:
                await self.model_download_service.emit_started(model_name)

            logger.info(f"Starting Whisper model download for provider '{provider_alias}'...")

            if self.model_download_service:
                async with self.model_download_service.hf_progress(model_name):
                    result = await provider_obj.download_model_async()
            else:
                result = await provider_obj.download_model_async()

            if result.get("success"):
                if self.model_download_service:
                    await self.model_download_service.emit_completed(model_name)

                logger.info(f"Successfully downloaded Whisper model for provider '{provider_alias}'")

                return {
                    "status": "success",
                    "provider": provider_alias,
                    "model_name": result.get("model_name"),
                    "message": result.get("message")
                }
            else:
                if self.model_download_service:
                    await self.model_download_service.emit_failed(model_name, result.get("message", "download failed"))

                return {
                    "status": "error",
                    "error": result.get("message")
                }

        except Exception as e:
            logger.error(f"Failed to download Whisper model: {e}", exc_info=True)

            if self.model_download_service and provider_obj is not None:
                await self.model_download_service.emit_failed(
                    provider_obj.config.get("model", "unknown"), str(e)
                )

            return {
                "status": "error",
                "error": str(e)
            }
        finally:
            if claimed is not None:
                self.model_download_service.release(claimed)

    def _load_voice_transcription_settings(self) -> None:
        """
        Load per-conversation voice transcription settings from disk.

        Settings stored in ~/.dpc/voice_transcription_settings.json:
        {
            "node_id_1": true,
            "node_id_2": false,
            ...
        }
        """
        settings_file = _dpc_home() / "voice_transcription_settings.json"
        if settings_file.exists():
            try:
                import json
                with open(settings_file, 'r') as f:
                    self._voice_transcription_settings = json.load(f)
                logger.debug(f"Loaded voice transcription settings for {len(self._voice_transcription_settings)} conversations")
            except Exception as e:
                logger.warning(f"Failed to load voice transcription settings: {e}")
                self._voice_transcription_settings = {}
        else:
            logger.debug("No voice transcription settings file found, using empty settings")
            self._voice_transcription_settings = {}

    def _save_voice_transcription_settings(self) -> None:
        """Save per-conversation voice transcription settings to disk."""
        settings_file = _dpc_home() / "voice_transcription_settings.json"
        try:
            import json
            with open(settings_file, 'w') as f:
                json.dump(self._voice_transcription_settings, f, indent=2)
            logger.debug(f"Saved voice transcription settings for {len(self._voice_transcription_settings)} conversations")
        except Exception as e:
            logger.error(f"Failed to save voice transcription settings: {e}")

    def _is_transcription_needed(self) -> bool:
        """
        Check if any active conversation has auto-transcribe enabled.

        Returns:
            True if at least one conversation needs transcription, False otherwise.

        Used to determine if Whisper model can be safely unloaded.
        """
        # Check if global auto-transcribe is enabled
        value = self.settings.get('voice_messages', 'auto_transcribe', fallback='true')
        global_enabled = value.lower() in ('true', '1', 'yes')

        if not global_enabled:
            return False  # Global disable overrides all

        # Check per-conversation settings
        for node_id, enabled in self._voice_transcription_settings.items():
            if enabled:
                return True  # At least one conversation needs it

        return False  # No conversations need transcription

    async def _check_transcription_capability(self, check_model_loaded: bool = True) -> bool:
        """
        Check if this node has transcription capability (provider available AND ready).

        Args:
            check_model_loaded: If True, check if local_whisper model is loaded in memory.
                               If False, only check if provider exists (allow lazy loading).
                               Use False for senders, True for receivers.

        For local_whisper providers, optionally checks if model is actually loaded in memory.
        This prevents failed transcription attempts when model is not ready.

        Returns:
            True if at least one transcription provider is available (and loaded if check_model_loaded=True)
        """
        provider_priority = self.settings.get_voice_transcription_provider_priority()
        logger.debug(f"Checking transcription capability with provider priority: {provider_priority} (check_loaded={check_model_loaded})")
        logger.debug(f"Available LLM providers: {list(self.llm_manager.providers.keys())}")

        for provider_alias in provider_priority:
            # Check if provider exists in LLM manager
            if provider_alias in self.llm_manager.providers:
                provider = self.llm_manager.providers[provider_alias]
                # Check if provider supports voice (has whisper or audio capabilities)
                provider_type = provider.config.get("type", "")
                logger.debug(f"Provider '{provider_alias}' has type '{provider_type}'")

                if provider_type in ["local_whisper", "openai", "openai_compatible"]:
                    # For local_whisper, optionally check if model is actually loaded
                    if check_model_loaded and provider_type == "local_whisper":
                        if hasattr(provider, 'is_model_loaded') and not provider.is_model_loaded():
                            logger.info(f"Provider '{provider_alias}' exists but model not loaded yet, skipping")
                            continue  # Try next provider

                    logger.info(f"Found transcription capability: {provider_alias} ({provider_type})")
                    return True
            else:
                logger.debug(f"Provider '{provider_alias}' not found in LLM manager")

        logger.warning(f"No transcription providers found in priority list: {provider_priority}")
        return False

    def _audiocpp_fallbacks(self) -> list:
        """Each local Whisper alias whose voice messages the transformers Whisper hears though audio.cpp's Whisper is
        here, with why (`audiocpp_fallbacks`); the voice settings show it. Two file stats at most, so it runs inline.
        Never fails the settings read."""
        try:
            from .providers.whisper_provider import audiocpp_fallbacks
            return audiocpp_fallbacks(dict(self.llm_manager.providers))
        except Exception:
            logger.warning("Reading why audio.cpp's Whisper does not hear a voice provider failed", exc_info=True)
            return []

    async def get_voice_transcription_config(self) -> Dict[str, Any]:
        """
        Get voice transcription configuration.

        UI Integration: Called when user opens voice transcription settings.

        Returns:
            Dict with voice transcription settings
        """
        try:
            return {
                "status": "success",
                "audiocpp_fallbacks": self._audiocpp_fallbacks(),
                "enabled": self.settings.get_voice_transcription_enabled(),
                "sender_transcribes": self.settings.get_voice_transcription_sender_transcribes(),
                "recipient_delay_seconds": self.settings.get_voice_transcription_recipient_delay_seconds(),
                "timeout_seconds": self.settings.get_voice_transcription_timeout_seconds(),
                "provider_priority": self.settings.get_voice_transcription_provider_priority(),
                "show_transcriber_name": self.settings.get_voice_transcription_show_transcriber_name(),
                "cache_enabled": self.settings.get_voice_transcription_cache_enabled(),
                "fallback_to_openai": self.settings.get_voice_transcription_fallback_to_openai()
            }
        except Exception as e:
            logger.error("Error getting voice transcription config: %s", e, exc_info=True)
            return {
                "status": "error",
                "message": str(e)
            }

    async def save_voice_transcription_config(self, config: Dict[str, Any]) -> Dict[str, Any]:
        """
        Save voice transcription configuration.

        UI Integration: Called when user saves voice transcription settings.

        Args:
            config: Voice transcription configuration dict

        Returns:
            Dict with status and message
        """
        try:
            # Update settings
            for key, value in config.items():
                if key == "status":  # Skip status field from request
                    continue
                config_value = str(value) if not isinstance(value, list) else ",".join(value)
                self.settings.set('voice_transcription', key, config_value)

            # Broadcast update event to UI
            await self.local_api.broadcast_event("voice_transcription_config_updated", config)

            return {
                "status": "success",
                "message": "Voice transcription settings saved successfully"
            }

        except Exception as e:
            logger.error("Error saving voice transcription config: %s", e, exc_info=True)
            return {
                "status": "error",
                "message": str(e)
            }

    async def get_local_transcription_config(self) -> Dict[str, Any]:
        """
        Get local transcription configuration (the nine live [local_transcription] keys).

        UI Integration: Called when user opens the local transcription section of the
        voice settings form. Every key is read live, so a value just saved is in force.

        Returns:
            Dict with the local transcription settings
        """
        try:
            config = self.settings.get_local_transcription_settings()
            return {"status": "success", **config}
        except Exception as e:
            logger.error("Error getting local transcription config: %s", e, exc_info=True)
            return {
                "status": "error",
                "message": str(e)
            }

    async def save_local_transcription_config(self, config: Dict[str, Any]) -> Dict[str, Any]:
        """
        Save local transcription configuration (the nine live [local_transcription] keys).

        UI Integration: Called when user saves the local transcription section of the
        voice settings form. The config dict's keys are the config.ini keys; a key left
        out keeps its stored value. An invalid value is refused with its reason and
        nothing is written; the readers pick a saved value up without a restart.

        Args:
            config: Local transcription configuration dict

        Returns:
            Dict with status and message
        """
        known = {"enabled", "fallback_to_openai", "max_file_size_mb", "max_duration_seconds",
                 "idle_unload_s", "queue_wait_s", "cpu_max_s", "cpu_max_audio_s",
                 "cpu_contention_factor"}
        try:
            unknown = set(config) - known - {"status"}
            if unknown:
                return {
                    "status": "error",
                    "message": f"Unknown local transcription key(s): {', '.join(sorted(unknown))}"
                }
            self.settings.set_local_transcription_settings(**{k: v for k, v in config.items() if k != "status"})
            stored = self.settings.get_local_transcription_settings()
            await self.local_api.broadcast_event("local_transcription_config_updated", stored)
            return {
                "status": "success",
                "message": "Local transcription settings saved successfully"
            }
        except ValueError as e:
            return {
                "status": "error",
                "message": str(e)
            }
        except Exception as e:
            logger.error("Error saving local transcription config: %s", e, exc_info=True)
            return {
                "status": "error",
                "message": str(e)
            }

    async def get_voice_messages_config(self) -> Dict[str, Any]:
        """
        Get voice message configuration (the seven live [voice_messages] keys).

        UI Integration: Called when user opens the voice messages section of the
        voice settings form. Every key is read live at each record and send.

        Returns:
            Dict with the voice message settings
        """
        try:
            config = self.settings.get_voice_messages_settings()
            return {"status": "success", **config}
        except Exception as e:
            logger.error("Error getting voice messages config: %s", e, exc_info=True)
            return {
                "status": "error",
                "message": str(e)
            }

    async def save_voice_messages_config(self, config: Dict[str, Any]) -> Dict[str, Any]:
        """
        Save voice message configuration (the seven live [voice_messages] keys).

        UI Integration: Called when user saves the voice messages section of the
        voice settings form. The config dict's keys are the config.ini keys; a key left
        out keeps its stored value. An invalid value is refused with its reason and
        nothing is written; the readers pick a saved value up without a restart.

        Args:
            config: Voice message configuration dict

        Returns:
            Dict with status and message
        """
        known = {"max_duration_seconds", "max_size_mb", "mime_types", "default_sample_rate",
                 "default_channels", "default_codec", "auto_transcribe"}
        try:
            unknown = set(config) - known - {"status"}
            if unknown:
                return {
                    "status": "error",
                    "message": f"Unknown voice message key(s): {', '.join(sorted(unknown))}"
                }
            self.settings.set_voice_messages_settings(**{k: v for k, v in config.items() if k != "status"})
            stored = self.settings.get_voice_messages_settings()
            await self.local_api.broadcast_event("voice_messages_config_updated", stored)
            return {
                "status": "success",
                "message": "Voice message settings saved successfully"
            }
        except ValueError as e:
            return {
                "status": "error",
                "message": str(e)
            }
        except Exception as e:
            logger.error("Error saving voice messages config: %s", e, exc_info=True)
            return {
                "status": "error",
                "message": str(e)
            }

    async def set_conversation_transcription(self, node_id: str, enabled: bool) -> Dict[str, Any]:
        """
        Set per-conversation auto-transcription setting (v0.13.2+ UI checkbox control).

        UI Integration: Called when user toggles "Auto Transcribe" checkbox in chat header.

        Args:
            node_id: Peer node ID for the conversation
            enabled: True to enable auto-transcription, False to disable

        Returns:
            Dict with status and message
        """
        try:
            # Update in-memory setting
            self._voice_transcription_settings[node_id] = enabled

            # Persist to disk
            self._save_voice_transcription_settings()

            logger.info(f"Set auto-transcription for {node_id}: {enabled}")

            # If enabling auto-transcribe, retroactively transcribe previous untranscribed voice messages
            if enabled:
                if self._on_transcription_enabled:
                    asyncio.create_task(self._on_transcription_enabled(node_id))

            # Check if we should unload the model
            if not enabled:
                # Check if any other conversation still needs transcription
                if not self._is_transcription_needed():
                    logger.info("Auto-transcribe disabled for all conversations, unloading Whisper model...")

                    # Find the local_whisper provider
                    whisper_provider = None
                    for alias, provider in self.llm_manager.providers.items():
                        if provider.config.get('type') == 'local_whisper':
                            if hasattr(provider, 'unload_model_async'):
                                whisper_provider = provider
                                break

                    # Unload the model
                    if whisper_provider:
                        try:
                            await whisper_provider.unload_model_async(reason="auto_transcribe_disabled")

                            logger.info("Whisper model unload requested")
                        except Exception as e:
                            logger.error(f"Failed to unload Whisper model: {e}", exc_info=True)
                    else:
                        logger.debug("No local_whisper provider found to unload")

            return {
                "status": "success",
                "message": f"Auto-transcription {'enabled' if enabled else 'disabled'} for conversation"
            }

        except Exception as e:
            logger.error(f"Error setting conversation transcription for {node_id}: {e}", exc_info=True)
            return {
                "status": "error",
                "message": str(e)
            }

    async def get_conversation_transcription(self, node_id: str) -> Dict[str, Any]:
        """
        Get per-conversation auto-transcription setting (v0.13.2+ UI checkbox state).

        UI Integration: Called when chat loads to restore checkbox state.

        Args:
            node_id: Peer node ID for the conversation

        Returns:
            Dict with status and enabled flag
        """
        try:
            # Default to True if not set (backward compatibility)
            enabled = self._voice_transcription_settings.get(node_id, True)

            return {
                "status": "success",
                "enabled": enabled
            }

        except Exception as e:
            logger.error(f"Error getting conversation transcription for {node_id}: {e}", exc_info=True)
            return {
                "status": "error",
                "message": str(e),
                "enabled": True  # Default to enabled on error
            }
