# dpc-client/core/dpc-client_core/llm_manager.py

import os
import json
import asyncio
import inspect
import logging
from pathlib import Path
from typing import Dict, Any, Optional, List, Callable, NamedTuple, Tuple

from .providers import (
    AIProvider, ModelNotCachedError, parse_thinking_tags,
    OPENAI_THINKING_MODELS, ANTHROPIC_THINKING_MODELS,
    OllamaProvider, OLLAMA_VISION_MODELS, OLLAMA_THINKING_MODELS,
    OpenAICompatibleProvider, AnthropicProvider, ZaiProvider,
    DeepSeekProvider, NeuralDeepProvider,
    LlamaServerProvider, StrataProvider,
    LocalWhisperProvider, RemotePeerProvider, DpcAgentProvider,
    GeminiProvider, GitHubModelsProvider, GigaChatProvider,
)
from .node_ledger import (
    ENGINE_FIELDS, OUTPUT_INCLUDES_THINKING, THINKING_SOURCES, prompt_cache_split, stated_speed,
)
from .dpc_agent.pricing import COST_FIELDS
from .providers.base import image_blocks_in_turns, image_pixel_limit_of, normalize_reasoning_effort
from .managers.llama_server_supervisor import runs_on_a_local_engine
from .utils.image_utils import normalise_flat_images, normalise_turn_images

logger = logging.getLogger(__name__)

# Token counting
try:
    import tiktoken
    TIKTOKEN_AVAILABLE = True
except ImportError:
    TIKTOKEN_AVAILABLE = False
    logger.warning("tiktoken not available - token counting will use estimation for all models")

# --- Provider classes are now in dpc_client_core/providers/ ---
# The following names are re-exported here for backward compatibility:
# ModelNotCachedError, AIProvider, parse_thinking_tags,
# OLLAMA_VISION_MODELS, OLLAMA_THINKING_MODELS, OPENAI_THINKING_MODELS, ANTHROPIC_THINKING_MODELS,
# OllamaProvider, OpenAICompatibleProvider, AnthropicProvider, ZaiProvider,
# LocalWhisperProvider, RemotePeerProvider, DpcAgentProvider,
# GeminiProvider, GitHubModelsProvider, GigaChatProvider

# --- The Manager Class ---

PROVIDER_MAP = {
    "ollama": OllamaProvider,
    "openai_compatible": OpenAICompatibleProvider,
    "anthropic": AnthropicProvider,
    # One Z.AI type, on the prepaid platform API (api/paas/v4). The two it replaces
    # both drew the GLM Coding Plan subscription — `zai` through api/anthropic and
    # `zai_coding` through api/coding/paas/v4 — which the vendor licenses only to its
    # own list of supported tools, and this product is not on it. A config still
    # naming `zai_coding` fails to load loudly rather than silently falling back,
    # which is the behaviour we want: the alias has to be repointed, not inherited.
    "zai": ZaiProvider,
    "deepseek": DeepSeekProvider,  # DeepSeek pay-per-token (OpenAI-compatible, V4 thinking)
    "neuraldeep": NeuralDeepProvider,  # NeuralDeep gateway (OpenAI-compatible, RUB-priced)
    "llamacpp_server": LlamaServerProvider,  # DPC-owned llama-server child (ADR-040 route b2)
    "strata": StrataProvider,  # DPC-owned Strata launcher child (ADR-044)
    "local_whisper": LocalWhisperProvider,  # v0.13.1+: Local Whisper transcription
    "dpc_agent": DpcAgentProvider,  # Embedded autonomous AI agent
    "remote_peer": RemotePeerProvider,  # v0.18.0+: Remote peer inference
    # Subscription plan providers (v0.21.0+)
    "gemini": GeminiProvider,          # Google Gemini / AI Studio
    "github_models": GitHubModelsProvider,  # GitHub Models (free/Pro)
    "gigachat": GigaChatProvider,      # GigaChat by Sberbank
}

# Default context window sizes for common models (in tokens)
MODEL_CONTEXT_WINDOWS = {
    # Ollama models
    "llama3.1:8b": 131072,  # 128K tokens
    "llama3.1:13b": 131072,
    "llama3.1:70b": 131072,
    "llama3.2:1b": 131072,
    "llama3.2:3b": 131072,
    "mistral:7b": 8192,
    "mixtral:8x7b": 32768,
    "qwen2.5:7b": 32768,
    "deepseek-coder-v2:16b": 131072,
    "codellama:7b": 16384,

    # Ollama vision models
    "qwen3-vl:2b": 262144,     # 256K tokens
    "qwen3-vl:4b": 262144,
    "qwen3-vl:8b": 262144,
    "qwen3-vl:30b": 262144,
    "qwen3-vl:32b": 262144,
    "llama3.2-vision:11b": 131072,  # 128K tokens
    "llama3.2-vision:90b": 131072,
    "ministral-3:3b": 262144,   # 256K tokens
    "ministral-3:8b": 262144,
    "ministral-3:14b": 262144,
    "llava:7b": 4096,
    "llava:13b": 4096,
    "llava:34b": 4096,

    # OpenAI models
    "gpt-4": 8192,
    "gpt-4-32k": 32768,
    "gpt-4-turbo": 128000,
    "gpt-4o": 128000,
    "gpt-3.5-turbo": 16384,
    "gpt-3.5-turbo-16k": 16384,

    # Anthropic models
    "claude-3-opus-20240229": 200000,
    "claude-3-sonnet-20240229": 200000,
    "claude-3-haiku-20240307": 200000,
    "claude-3-5-sonnet-20240620": 200000,
    "claude-sonnet-4-5-20250929": 200000,
    "claude-haiku-4-5": 200000,  # Claude Haiku 4.5 (shorthand model name)
    "claude-opus-4-1": 200000,   # Claude Opus 4.1 (200K context)
    "claude-opus-4-5": 200000,   # Claude Opus 4.5 (shorthand model name)

    # Z.AI models (GLM series) - from docs.z.ai
    "glm-4.7": 128000,  # 128K tokens (estimated)
    "glm-4.6": 128000,  # 128K tokens (estimated)
    "glm-4.6v-flash": 128000,  # Vision model
    "glm-4.5": 128000,  # 128K tokens (estimated)
    "glm-4.5v": 128000,  # Vision model
    "glm-4.5-air": 128000,
    "glm-4.5-airx": 128000,
    "glm-4.5-flash": 128000,
    "glm-4-plus": 128000,
    "glm-4.0v": 128000,  # Vision model
    "glm-4-128-0414-128k": 131072,  # 128K explicit in name
    "autoglm-phone-multilingal": 32768,  # Conservative estimate

    # GLM-5 series (standalone-API window unconfirmed; [1m] 1M variant is Coding-Plan-only.
    # Conservative fallback — set context_window in providers.json to override per provider.)
    "glm-5": 200000,
    "glm-5.1": 204800,
    "glm-5.2": 200000,
    "glm-5-turbo": 200000,
}

def flatten_messages(messages: List[Dict[str, Any]], system: Any = "") -> str:
    """The Anthropic-shaped conversation as the one prompt string a provider
    whose only entry point is a prompt can be given.

    The two existing pieces, composed rather than reimplemented: the
    providers' `system`-and-blocks converter, then the agent adapter's
    role-marker rendering. The imports are deferred because
    `dpc_agent.llm_adapter` names `LLMManager`.
    """
    from .dpc_agent.llm_adapter import messages_to_prompt
    from .providers.ollama_provider import OllamaProvider

    return messages_to_prompt(OllamaProvider._anthropic_to_openai_messages(system, messages))


def entry_point_for(provider: Any, *, tools: bool, streaming: bool, images: bool = False) -> Tuple[str, Any]:
    """`(name, bound method or None)`: the one provider entry point
    `query_messages` calls for a request shaped like this.

    The three-way choice lives here rather than in the `if` below so that a
    caller standing in front of the door — the gateway, which refuses by name
    what it cannot carry — asks about the same path that will actually run.
    None is «this provider has no entry point for this request»: for tools that
    is the refusal `query_messages` already raised.

    `images` is image blocks inside the turns. Only `generate_with_tools` takes
    the turns un-flattened, so only it can carry them, and only for a provider
    whose `supports_vision()` says yes; the two prompt paths render text and
    would lose the picture, so with images they answer None as well.
    """
    if tools:
        method = getattr(provider, "generate_with_tools", None)
        if images and method is not None and not provider.supports_vision():
            method = None
        return "generate_with_tools", method
    if streaming and hasattr(provider, "generate_response_stream"):
        return "generate_response_stream", None if images else provider.generate_response_stream
    return "generate_response", None if images else getattr(provider, "generate_response", None)


def _log_image_notes(alias: str, notes: List[str]) -> None:
    """What was done to a picture is told to the caller where the caller has a
    field for it (`image_notes` in the metadata); the gateway's Completion has
    none, so there it stays in this log line."""
    for note in notes:
        logger.info("Image for provider '%s': %s", alias, note)


class ImageEntryPoint(NamedTuple):
    """One function through which an image meets a model provider, or asks to.

    `kind` is how the function touches the picture: `provider_call` calls
    `generate_with_vision` / `generate_with_tools` itself; `chat_entry` calls
    the entry point `entry_point_for` chose; `wire` puts `images` into the DPTP
    request a peer will serve; `gate` only asks `entry_point_for` and hands
    nothing over. `file` is relative to this package, `function` is
    `Class.method` or the bare function name.
    """
    id: str
    kind: str
    file: str
    function: str
    path: str


# Every place an image reaches a provider, listed so that a normaliser
# (AN-IMAGE-REACHES-THE-VISION-MODEL-THROUGH-FOUR-DOORS-..., step 3) is hung on
# all of them and a new one cannot appear unseen: the test beside this list
# (tests/test_every_path_that_hands_an_image_to_a_provider_is_on_the_list.py)
# finds them in the source and fails on a difference either way. The doors above
# (describe_image, read_document, the two pre-analysers) all reach
# `LLMManager.query`, so they stand under IMG-QUERY and are not listed again.
IMAGE_ENTRY_POINTS: Tuple[ImageEntryPoint, ...] = (
    ImageEntryPoint("IMG-QUERY", "provider_call", "llm_manager.py", "LLMManager.query",
                    "flat `images` to the provider's generate_with_vision"),
    ImageEntryPoint("IMG-QUERY-STREAM", "chat_entry", "llm_manager.py", "LLMManager.query",
                    "no image: a prompt without one, streamed by the entry point entry_point_for chose"),
    ImageEntryPoint("IMG-CHAT", "chat_entry", "llm_manager.py", "LLMManager.query_messages",
                    "image blocks in the turns to the entry point entry_point_for chose"),
    ImageEntryPoint("IMG-AGENT-TOOLS", "provider_call", "dpc_agent/llm_adapter.py",
                    "DpcLlmAdapter._chat_native_tools",
                    "the agent's turns, image blocks and all, straight to generate_with_tools"),
    ImageEntryPoint("IMG-GATE-AGENT", "gate", "dpc_agent/llm_adapter.py",
                    "DpcLlmAdapter._agent_provider_serves_images_with_tools",
                    "the agent's choice between the image in its tools turn and a description"),
    ImageEntryPoint("IMG-PEER-SEND", "wire", "p2p_coordinator.py",
                    "P2PCoordinator.request_inference_from_peer",
                    "the sender's one place that writes `images` into a REMOTE_INFERENCE_REQUEST; "
                    "not normalised here, the serving peer owns its limit and applies it in its own LLMManager.query"),
    ImageEntryPoint("IMG-GATE-GATEWAY-IMAGES", "gate", "gateway.py",
                    "Gateway._refuse_images_the_alias_cannot_take",
                    "the gateway's refusal of images beside tools"),
    ImageEntryPoint("IMG-GATE-GATEWAY-EFFORT", "gate", "gateway.py",
                    "Gateway._refuse_effort_the_path_cannot_take",
                    "the gateway's effort check against the path images take"),
    ImageEntryPoint("IMG-GATE-PEER-HOST", "gate", "p2p_coordinator.py",
                    "P2PCoordinator.handle_inference_request",
                    "the host's refusal before serving a peer's images through its serving alias"),
    ImageEntryPoint("IMG-GATE-MENU", "gate", "service.py", "CoreService.build_p2p_provider_info",
                    "the menu row's serves_images_with_tools"),
)


def accepts_reasoning_effort(entry_point: Any) -> bool:
    """Whether one provider entry point takes the shared effort word.

    Asked of the signature, not of a table of provider names: the three entry
    points were written at different times and only some of them grew the
    parameter — `ZaiProvider.generate_with_tools` has neither it nor `**kwargs`,
    so handing it the word raises `TypeError` deep inside the call. A path that
    cannot take the word must be refused by name before the call, never sent
    the request with the word dropped (ADR-041 D4).
    """
    if entry_point is None:
        return False
    try:
        parameters = inspect.signature(entry_point).parameters
    except (TypeError, ValueError):  # a builtin or a C callable: assume not
        return False
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values()):
        return True
    return "reasoning_effort" in parameters


def takes_on_reasoning(entry_point: Any) -> bool:
    """Whether one provider entry point names `on_reasoning`. By name alone: a
    `**kwargs` of a provider that forwards what it is given would carry the
    callback towards a vendor's request."""
    if entry_point is None:
        return False
    try:
        return "on_reasoning" in inspect.signature(entry_point).parameters
    except (TypeError, ValueError):
        return False


def reported_served_effort(provider: Any) -> Optional[str]:
    """The rung the provider says its last call ran on, or None.

    The provider is the only party that knows: a door derives the word from
    what it passed or from the alias's configuration, and an entry point may
    run another rung — llama-server's vision path runs with thinking off where
    no rung was named, whatever the alias configures for its text turns.

    None is «no word came back», which is every provider with no effort channel
    and every call whose usage the vendor did not report. The door's own
    derivation stands there, unchanged.
    """
    word = (provider.get_last_usage() or {}).get("served_effort")
    return word if isinstance(word, str) and word else None


def reported_thinking_source(usage: Dict[str, Any]) -> Optional[str]:
    """The provenance word from a provider's usage dict, or None where it has
    none: a reasoning count with no word behind it is left unattributed rather
    than credited to the engine that may not have made it."""
    word = usage.get("thinking_source")
    return word if word in THINKING_SOURCES else None


def reported_counts(provider: Any) -> Optional[Tuple[int, int, str]]:
    """`(prompt, completion, output_includes_thinking)` as the engine reported
    them, or None where it reported nothing countable.

    The recount this stands in front of is an estimate over the visible text: it
    never sees the system prompt, the chat template or an image's tokens, and it
    counts an answer the thinking was already taken out of — the numbers a
    tariff would be charged on. The convention travels with the counts, because
    a number made under `includes` and billed as `excludes` pays for the
    reasoning twice.
    """
    usage = provider.get_last_usage() or {}
    prompt, completion = usage.get("prompt_tokens"), usage.get("completion_tokens")
    if not isinstance(prompt, int) or not isinstance(completion, int):
        return None
    convention = usage.get("output_includes_thinking")
    return prompt, completion, convention if convention in OUTPUT_INCLUDES_THINKING else "unknown"


def reported_cost(provider: Any) -> Dict[str, Any]:
    """The price the provider put on its last call, or {} where it put none.

    Copied only when its usage dict carries the key `cost_amount`, even as
    None: that is a provider pricing its own calls (NeuralDeep, in roubles),
    and a None there is its word that it could not, which no writer may
    replace with a price of its own (`pricing.price_call`)."""
    usage = provider.get_last_usage() or {}
    if "cost_amount" not in usage:
        return {}
    return {name: usage.get(name) for name in COST_FIELDS}


def reported_engine(provider: Any) -> Dict[str, Any]:
    """The engine's word on the provider's last call (`node_ledger.ENGINE_FIELDS`),
    with a vendor's prompt cache split in the two prompt columns, read from
    the provider's own usage dict so the split is never mixed with a recount
    made here. None where the provider reported nothing."""
    usage = provider.get_last_usage() or {}
    return {**{name: usage.get(name) for name in ENGINE_FIELDS}, **prompt_cache_split(usage)}


def reported_speed(provider: Any) -> Dict[str, Any]:
    """`{"speed": rates}` of the provider's last call, or nothing where it measured
    none (every vendor today): a peer's agent shows it as a local round's."""
    speed = stated_speed((provider.get_last_usage() or {}).get("speed"))
    return {"speed": speed} if speed else {}


def _tool_use_block(call: Any) -> Dict[str, Any]:
    """One returned tool call as an Anthropic `tool_use` block. Providers hand
    these back as `SimpleNamespace(id, name, input)`; a mapping is read too."""
    return {"type": "tool_use", "id": _read_of(call, "id"), "name": _read_of(call, "name"),
            "input": _read_of(call, "input") or {}}


def _read_of(call: Any, key: str) -> Any:
    return call.get(key) if isinstance(call, dict) else getattr(call, key, None)


from dpc_protocol.paths import dpc_home, resolve_module_home

_INITIAL_PROVIDERS_CONFIG = dpc_home() / "providers.json"


class LLMManager:
    """
    Manages all configured AI providers.
    """
    def __init__(self, config_path: Path = _INITIAL_PROVIDERS_CONFIG):
        self.config_path = resolve_module_home(
            config_path, _INITIAL_PROVIDERS_CONFIG, child="providers.json"
        )
        self.providers: Dict[str, AIProvider] = {}
        self.default_provider: str | None = None
        self.vision_provider: str | None = None  # Vision-specific provider for auto-selection
        self.voice_provider: str | None = None  # v0.13.0+: Voice transcription provider for auto-selection
        self.knowledge_provider: str | None = None  # Extracts knowledge; unset means the conversation's own model

        # Callback for re-injecting CoreService after providers reload (v0.18.0+)
        self._on_providers_reload_callback: Optional[Callable[[], None]] = None

        # Token counting manager (Phase 4 refactor - v0.12.1)
        from dpc_client_core.managers.token_count_manager import TokenCountManager
        self.token_count_manager = TokenCountManager()

        self._load_providers_from_config()

    def set_on_providers_reload(self, callback: Callable[[], None]) -> None:
        """
        Register a callback to be called after providers are reloaded.

        Used by CoreService to re-inject itself into dpc_agent and remote_peer
        providers after configuration changes.

        Args:
            callback: Function to call after providers reload
        """
        self._on_providers_reload_callback = callback

    def _ensure_config_exists(self):
        """Creates a default providers.json file if one doesn't exist."""
        if not self.config_path.exists():
            logger.warning("Provider config file not found at %s", self.config_path)
            logger.info("Creating a default template with a local Ollama provider")

            self.config_path.parent.mkdir(parents=True, exist_ok=True)

            default_config = {
                "_comment": "AI Provider Configuration - Manage your local and cloud AI providers",
                "default_provider": "ollama_text",
                "vision_provider": "ollama_vision",
                "voice_provider": "local_whisper_large",  # v0.13.0+: Local Whisper or OpenAI-compatible
                "agent_provider": "dpc_agent",  # v0.18.0+: AI Agent provider (dpc_agent or any other provider)
                "providers": [
                    {
                        "alias": "ollama_text",
                        "type": "ollama",
                        "model": "llama3.1:8b",
                        "host": "http://127.0.0.1:11434",
                        "context_window": 16384,
                        "_note": "Fast text model for regular chat queries"
                    },
                    {
                        "alias": "ollama_vision",
                        "type": "ollama",
                        "model": "qwen3-vl:8b",
                        "host": "http://127.0.0.1:11434",
                        "context_window": 16384,
                        "_note": "Vision model for image analysis"
                    },
                    {
                        "alias": "local_whisper_large",
                        "type": "local_whisper",
                        "model": "openai/whisper-large-v3-turbo",
                        "device": "auto",
                        "language": "auto",
                        "_note": "Local Whisper transcription on audio.cpp (device: auto, cuda, mps or cpu)"
                    },
                    {
                        "alias": "dpc_agent",
                        "type": "dpc_agent",
                        "_note": "Embedded autonomous AI agent for task automation - uses default AI provider"
                    }
                ],
                "_examples": {
                    "_comment": "Example configurations - uncomment and add to providers array above",
                    "ollama_vision_alternatives": [
                        {
                            "alias": "ollama_qwen_vision",
                            "type": "ollama",
                            "model": "qwen3-vl:8b",
                            "host": "http://127.0.0.1:11434",
                            "context_window": 262144,
                            "_note": "Qwen3-VL 8B - excellent vision model (256K context)"
                        },
                        {
                            "alias": "ollama_ministral_vision",
                            "type": "ollama",
                            "model": "ministral-3:8b",
                            "host": "http://127.0.0.1:11434",
                            "context_window": 262144,
                            "_note": "Ministral 3 8B - fast vision model (256K context)"
                        }
                    ],
                    "ollama_small_models": [
                        {
                            "alias": "ollama_small",
                            "type": "ollama",
                            "model": "llama3.2:3b",
                            "host": "http://127.0.0.1:11434",
                            "context_window": 131072,
                            "_note": "Small model for resource-constrained systems (~2GB RAM)"
                        },
                        {
                            "alias": "ollama_tiny",
                            "type": "ollama",
                            "model": "llama3.2:1b",
                            "host": "http://127.0.0.1:11434",
                            "context_window": 131072,
                            "_note": "Tiny model for embedded devices (~1GB RAM)"
                        }
                    ],
                    "lm_studio": {
                        "alias": "lm_studio",
                        "type": "openai_compatible",
                        "model": "lmstudio-community/Meta-Llama-3-8B-Instruct-GGUF",
                        "base_url": "http://127.0.0.1:1234/v1",
                        "api_key": "lm-studio",
                        "_note": "Local LM Studio - OpenAI-compatible API"
                    },
                    "openai": {
                        "alias": "gpt4o",
                        "type": "openai_compatible",
                        "model": "gpt-4o",
                        "base_url": "https://api.openai.com/v1",
                        "api_key_env": "OPENAI_API_KEY",
                        "context_window": 128000,
                        "_note": "OpenAI GPT-4o - powerful vision-capable model",
                        "_setup": "Set environment variable: export OPENAI_API_KEY='sk-...'"
                    },
                    "anthropic": [
                        {
                            "alias": "claude_sonnet",
                            "type": "anthropic",
                            "model": "claude-sonnet-4-5",
                            "api_key_env": "ANTHROPIC_API_KEY",
                            "context_window": 200000,
                            "_note": "Claude Sonnet 4.5 - most capable (vision-capable, 200K context)",
                            "_setup": "Set environment variable: export ANTHROPIC_API_KEY='sk-ant-...'"
                        },
                        {
                            "alias": "claude_haiku",
                            "type": "anthropic",
                            "model": "claude-haiku-4-5",
                            "api_key_env": "ANTHROPIC_API_KEY",
                            "context_window": 200000,
                            "_note": "Claude Haiku 4.5 - fast and affordable (vision-capable, 200K context)"
                        }
                    ]
                },
                "_instructions": {
                    "default_provider": "Provider used for all text-only queries (no images)",
                    "vision_provider": "Provider used for image analysis queries (screenshots, photos, diagrams)",
                    "voice_provider": "v0.13.0+: Provider used for voice transcription (local_whisper or OpenAI-compatible)",
                    "model_installation": {
                        "ollama": "Install models: ollama pull llama3.1:8b && ollama pull qwen3-vl:8b",
                        "alternative_vision": "Other vision models: ollama pull qwen3-vl:8b OR ollama pull ministral-3:8b",
                        "small_models": "For low RAM: ollama pull llama3.2:3b (2GB) OR ollama pull llama3.2:1b (1GB)"
                    },
                    "supported_types": "ollama (local, free), openai_compatible (GPT, LM Studio), anthropic (Claude)",
                    "vision_capable_models": {
                        "ollama": "llama3.2-vision, qwen3-vl, ministral-3, llava (all sizes)",
                        "openai": "gpt-4o, gpt-4-turbo, gpt-4o-mini",
                        "anthropic": "claude-3+, claude-opus-4-5, claude-sonnet-4-5, claude-haiku-4-5"
                    },
                    "context_windows": {
                        "128K": "llama3.1, llama3.2-vision, gpt-4o (efficient for most use cases)",
                        "256K": "qwen3-vl, ministral-3 (excellent for long documents)",
                        "200K": "claude-3+, claude-4.5 (best for complex analysis)"
                    },
                    "vram_requirements": {
                        "1GB": "llama3.2:1b (tiny, embedded GPUs)",
                        "2GB": "llama3.2:3b (small, budget GPUs)",
                        "8GB": "llama3.1:8b, qwen3-vl:8b, ministral-3:8b (recommended - RTX 3060)",
                        "12GB": "llama3.1:13b (RTX 3060 12GB, RTX 4060 Ti)",
                        "16GB": "llama3.2-vision:11b (RTX 4060 Ti 16GB, RTX 4080)",
                        "24GB+": "llama3.1:70b, llama3.2-vision:90b (RTX 4090, A5000, professional)"
                    },
                    "api_key_setup": {
                        "linux_mac": "Add to ~/.bashrc: export OPENAI_API_KEY='sk-...' && export ANTHROPIC_API_KEY='sk-ant-...'",
                        "windows_cmd": "setx OPENAI_API_KEY \"sk-...\" && setx ANTHROPIC_API_KEY \"sk-ant-...\"",
                        "windows_powershell": "$env:OPENAI_API_KEY='sk-...'; [Environment]::SetEnvironmentVariable('OPENAI_API_KEY', 'sk-...', 'User')"
                    }
                }
            }

            with open(self.config_path, 'w') as f:
                json.dump(default_config, f, indent=2)
            logger.info("Default provider config created at %s", self.config_path)

    def _load_providers_from_config(self):
        """Reads the config file and initializes all defined providers."""
        self._ensure_config_exists()
        logger.info("Loading AI providers from %s", self.config_path)
        if not self.config_path.exists():
            logger.warning("Provider config file not found at %s - no providers loaded", self.config_path)
            return

        try:
            with open(self.config_path, 'r') as f:
                config = json.load(f)

            self.default_provider = config.get("default_provider")
            self.vision_provider = config.get("vision_provider")  # Load vision provider for auto-selection
            self.voice_provider = config.get("voice_provider")  # v0.13.0+: Load voice provider for auto-selection
            self.agent_provider = config.get("agent_provider")  # v0.18.0+: Load agent provider for AI agent
            # Absent means «walk the chain», not «use the text default» —
            # the extraction prompt carries the whole conversation.
            self.knowledge_provider = config.get("knowledge_provider")

            for provider_config in config.get("providers", []):
                alias = provider_config.get("alias")
                provider_type = provider_config.get("type")

                if not alias or not provider_type:
                    # Field names only: the entry may hold a plaintext api_key.
                    logger.warning("Skipping provider config without alias or type; fields: %s",
                                   sorted(provider_config))
                    continue

                if provider_type in PROVIDER_MAP:
                    provider_class = PROVIDER_MAP[provider_type]
                    try:
                        self.providers[alias] = provider_class(alias, provider_config)
                        logger.info("Successfully loaded provider '%s' of type '%s'", alias, provider_type)
                    except (ValueError, KeyError) as e:
                        logger.error("Error loading provider '%s': %s", alias, e)
                else:
                    logger.warning("Unknown provider type '%s' for alias '%s'", provider_type, alias)

            if self.default_provider and self.default_provider not in self.providers:
                logger.warning("Default provider '%s' not found in loaded providers", self.default_provider)
                self.default_provider = None

            if self.agent_provider and self.agent_provider not in self.providers:
                logger.warning("Agent provider '%s' not found in loaded providers", self.agent_provider)
                self.agent_provider = None

            if self.knowledge_provider and self.knowledge_provider not in self.providers:
                logger.warning("Knowledge provider '%s' not found in loaded providers", self.knowledge_provider)
                self.knowledge_provider = None

        except Exception as e:
            logger.error("Error parsing provider config file: %s", e, exc_info=True)

    def save_config(self, config_dict: Dict[str, Any]):
        """Save provider configuration to the JSON file and reload providers."""
        try:
            with open(self.config_path, 'w') as f:
                json.dump(config_dict, f, indent=2)
            logger.info("Provider configuration saved to %s", self.config_path)
            self.reload_providers()
        except Exception as e:
            logger.error("Error saving provider config: %s", e, exc_info=True)
            raise

    def reload_providers(self):
        """Rebuild `self.providers` from the config file, keeping agent managers and each
        local Whisper alias's running transcriptions, CPU twin and audio.cpp server. The one
        reload path (config save, voice-provider switch). It awaits nothing."""
        old_whisper = {alias: provider for alias, provider in self.providers.items()
                       if provider.config.get('type') == 'local_whisper'}

        preserved_managers = {
            alias: provider._managers
            for alias, provider in list(self.providers.items())
            if getattr(provider, "_managers", None)
        }

        self.providers.clear()
        self._load_providers_from_config()

        from .providers.llamacpp_server_provider import retire_absent
        retire_absent(self.providers.keys())

        for alias, managers in preserved_managers.items():
            new_provider = self.providers.get(alias)
            if new_provider is not None and hasattr(new_provider, "_managers"):
                new_provider._managers.update(managers)
                logger.info("Preserved %d agent manager(s) for '%s' across providers reload", len(managers), alias)

        for alias, old in old_whisper.items():
            new = self.providers.get(alias)
            if isinstance(new, LocalWhisperProvider) and hasattr(old, 'hand_over_to'):
                old.hand_over_to(new)
            elif hasattr(old, 'retire'):
                old.retire()

        # An audio.cpp Whisper server of an alias that is gone, or whose provider no longer sends its calls there.
        try:
            from .providers.whisper_provider import retire_audiocpp_slots
            retire_audiocpp_slots(self.providers.values())
        except Exception as audiocpp_err:
            logger.warning("Retiring audio.cpp Whisper servers after a providers reload failed: %s", audiocpp_err)

        if self._on_providers_reload_callback:
            try:
                self._on_providers_reload_callback()
                logger.debug("Providers reload callback executed")
            except Exception as cb_err:
                logger.warning("Error in providers reload callback: %s", cb_err)

        for managers in preserved_managers.values():
            for manager in managers.values():
                refresh = getattr(manager, "refresh_context_window", None)
                if callable(refresh):
                    try:
                        refresh()
                    except Exception as refresh_err:
                        logger.warning("Window refresh failed after a providers reload: %s", refresh_err)

    def get_active_model_name(self) -> str:
        """
        Returns the name of the currently active AI model.
        
        Returns:
            String like "llama3.1:8b" or None if no model is loaded
        """
        # Use default_provider (not active_provider)
        if not self.default_provider:
            return None
        
        # Get the provider object (not a dict, but an AIProvider instance)
        provider = self.providers.get(self.default_provider)
        if not provider:
            return None
        
        # Get the model name from the provider object
        model = provider.model
        if not model:
            return None
        
        # Get provider type from config
        provider_type = provider.config.get('type', '')
        
        # Format based on provider type
        if provider_type == 'ollama':
            return model  # e.g., "llama3.1:8b"
        elif provider_type == 'openai_compatible':
            return f"OpenAI {model}"
        elif provider_type == 'anthropic':
            return f"Claude {model}"
        else:
            return model

    def find_provider_by_model(self, model_name: str) -> str | None:
        """
        Find a provider alias by model name.

        Args:
            model_name: The model name to search for (e.g., "claude-haiku-4-5")

        Returns:
            Provider alias if found, None otherwise
        """
        for alias, provider in self.providers.items():
            if provider.model == model_name:
                return alias
        # Every local Whisper alias is heard by large-v3-turbo, whatever its `model` says or if it says nothing.
        from .providers.whisper_provider import WHISPER_CHECKPOINT
        if model_name == WHISPER_CHECKPOINT:
            for alias, provider in self.providers.items():
                if provider.config.get("type") == "local_whisper":
                    return alias
        return None

    def count_tokens(self, text: str, model: str) -> int:
        """Count tokens in text for a given model.

        REFACTORED (Phase 4 - v0.12.1): Delegates to TokenCountManager
        for better separation of concerns and centralized token counting logic.

        Uses:
        - tiktoken for OpenAI/Anthropic (accurate BPE)
        - HuggingFace transformers for Ollama (accurate model-specific)
        - Character estimation fallback (4 chars ≈ 1 token)

        Args:
            text: The text to count tokens for
            model: The model name (e.g., "gpt-4", "llama3.1:8b")

        Returns:
            Token count
        """
        return self.token_count_manager.count_tokens(text, model)

    def alias_context_window(self, alias: str) -> Optional[int]:
        """
        What one conversation may occupy on this alias, or None when nobody knows.

        A caller that holds an alias asks here: two aliases may serve one model
        name, and `lookup_context_window` goes by the name.

        Priority:
        1. The alias's own context_window
        2. The engine behind it (`server_window`): a running child's report, else
           the start it would make
        3. MODEL_CONTEXT_WINDOWS, for an alias with no engine of its own. A local
           engine's window is what its child was started with, which no table of
           model names knows, so such an alias stops at None
        """
        provider = self.providers.get(alias)
        if provider is None:
            return None
        window = self._configured_window(alias, provider) or self._server_window_of(provider)
        if window or runs_on_a_local_engine(provider):
            return window or None
        return self._table_window(provider.model)

    @staticmethod
    def _configured_window(alias: str, provider: AIProvider) -> Optional[int]:
        """The alias's own `context_window`; a value that is not a number is reported and skipped."""
        configured = provider.config.get('context_window')
        if not configured:
            return None
        try:
            return int(configured)
        except (ValueError, TypeError):
            logger.warning("Invalid context_window value in provider '%s' config: %s", alias, configured)
            return None

    @staticmethod
    def _server_window_of(provider: AIProvider) -> Optional[int]:
        read = getattr(provider, "server_window", None)
        return read() if callable(read) else None

    @staticmethod
    def _table_window(model: str) -> Optional[int]:
        """MODEL_CONTEXT_WINDOWS: exact, then partial match."""
        if not model:
            return None
        if model in MODEL_CONTEXT_WINDOWS:
            return MODEL_CONTEXT_WINDOWS[model]

        # Check for partial matches (e.g., "gpt-4" matches "gpt-4-0613")
        for known_model, window_size in MODEL_CONTEXT_WINDOWS.items():
            if known_model in model or model in known_model:
                return window_size

        return None

    def _aliases_of_model(self, model: str) -> List[Tuple[str, AIProvider]]:
        return [(alias, provider) for alias, provider in self.providers.items() if provider.model == model]

    def lookup_context_window(self, model: str) -> Optional[int]:
        """
        Strict context window lookup by model name: returns None when the model
        is unknown, so callers can distinguish "unknown" from a real window size.
        With two aliases of one model the first that knows answers, whichever
        alias the caller meant: a caller holding an alias uses `alias_context_window`.

        Priority:
        1. Check provider config (providers.toml) for context_window field
        2. The engine behind an alias of this model (`server_window`)
        3. Check hardcoded MODEL_CONTEXT_WINDOWS dict (exact, then partial match),
           unless a local engine serves the name: see `alias_context_window`
        """
        aliases = self._aliases_of_model(model)
        for alias, provider in aliases:
            window = self._configured_window(alias, provider)
            if window:
                return window
        for _alias, provider in aliases:
            window = self._server_window_of(provider)
            if window:
                return window
        if any(runs_on_a_local_engine(provider) for _alias, provider in aliases):
            return None
        return self._table_window(model)

    def _alias_for_query(self, provider_alias: str | None, images: bool) -> str:
        """The alias `query` will use: the one named, else the vision provider or the
        first vision-capable one for images, else the default. Raises as `query` does."""
        # Auto-select provider based on query type
        if provider_alias is None:
            if images:
                # Vision query: prefer vision_provider, fallback to first vision-capable
                if self.vision_provider and self.vision_provider in self.providers:
                    alias_to_use = self.vision_provider
                    logger.info("Auto-selected vision provider '%s' for image query", alias_to_use)
                else:
                    # Find first vision-capable provider
                    alias_to_use = None
                    for alias, provider in self.providers.items():
                        if provider.supports_vision():
                            alias_to_use = alias
                            logger.info("Auto-selected vision-capable provider '%s' (no vision_provider configured)", alias_to_use)
                            break

                    if not alias_to_use:
                        raise ValueError("No vision-capable provider found. Please configure a vision_provider or add a vision-capable model.")
            else:
                # Text-only query: use default provider
                alias_to_use = self.default_provider
        else:
            # Explicit provider specified
            alias_to_use = provider_alias

        if not alias_to_use:
            raise ValueError("No provider specified and no default provider is set.")

        if alias_to_use not in self.providers:
            raise ValueError(f"Provider '{alias_to_use}' is not configured or failed to load.")
        return alias_to_use

    def image_pixel_limit_for(self, provider_alias: str | None) -> Optional[int]:
        """The pixel limit of the model an image `query` to `provider_alias` reaches,
        or None when it is unknown or no provider can take the image."""
        try:
            return image_pixel_limit_of(self.providers[self._alias_for_query(provider_alias, True)])
        except (ValueError, KeyError):
            return None

    async def query(self, prompt: str, provider_alias: str | None = None, return_metadata: bool = False,
                    images: Optional[List[Dict[str, Any]]] = None, on_chunk: Optional[Callable] = None,
                    on_reasoning: Optional[Callable] = None, **kwargs):
        """
        Routes a query to the specified provider, or auto-selects based on query type.

        Auto-selection logic (when provider_alias is None):
        - If images present and vision_provider configured → use vision_provider
        - If images present and no vision_provider → find first vision-capable provider
        - If no images → use default_provider

        Args:
            prompt: The prompt to send to the LLM
            provider_alias: Optional provider alias to use (overrides auto-selection)
            return_metadata: If True, returns dict with 'response', 'provider', 'model', 'tokens_used', 'model_max_tokens'. If False, returns just the response string.
            images: Optional list of image dicts for vision API (multimodal queries). Each dict should contain:
                - path: str (absolute path to image file)
                - mime_type: str (e.g., "image/png")
                - base64: str (optional, if already encoded)
            on_chunk, on_reasoning: called with the parts of the answer and of the reasoning, as
                `(text, conversation_id)`, where the provider streams a prompt. Any other
                provider, and a query with images, answers whole and calls neither.
            **kwargs: Additional parameters passed to vision API (temperature, max_tokens, etc.)

        Returns:
            str if return_metadata=False, dict if return_metadata=True
        """
        alias_to_use = self._alias_for_query(provider_alias, bool(images))
        provider = self.providers[alias_to_use]
        image_notes: List[str] = []

        # Check if vision is requested but provider doesn't support it
        if images:
            if not provider.supports_vision():
                raise ValueError(f"Provider '{alias_to_use}' (model: {provider.model}) does not support vision API. "
                               f"Use a vision-capable model like gpt-4o, gpt-4-turbo, or claude-3+.")
            logger.info("Routing vision query to provider '%s' with model '%s' (%d images)",
                       alias_to_use, provider.model, len(images))
            images, image_notes = await normalise_flat_images(images, image_pixel_limit_of(provider))
            _log_image_notes(alias_to_use, image_notes)
            response = await provider.generate_with_vision(prompt, images, **kwargs)
        else:
            logger.info("Routing query to provider '%s' with model '%s'", alias_to_use, provider.model)
            path, entry_point = entry_point_for(provider, tools=False, streaming=on_chunk is not None)
            # An agent asked for a model of its own is not told of it on that road.
            if path == "generate_response_stream" and not kwargs.get("agent_llm_provider") and (
                kwargs.get("reasoning_effort") is None or accepts_reasoning_effort(entry_point)
            ):
                stream_kwargs = {
                    **({"reasoning_effort": kwargs["reasoning_effort"]} if kwargs.get("reasoning_effort") else {}),
                    **({"on_reasoning": on_reasoning} if on_reasoning and takes_on_reasoning(entry_point) else {}),
                }
                response = await entry_point(prompt, on_chunk, kwargs.get("conversation_id"), **stream_kwargs)
            else:
                response = await provider.generate_response(prompt, **kwargs)

        # Check if this is a thinking model and extract thinking content
        thinking_content = None
        thinking_tokens = None
        thinking_source = None
        if provider.supports_thinking():
            logger.info("Provider '%s' supports thinking mode", provider.model)

            # First, check if provider stores thinking separately (e.g., Claude extended thinking)
            if hasattr(provider, 'get_last_thinking'):
                thinking_content = provider.get_last_thinking()
                if thinking_content:
                    logger.info("Retrieved stored thinking content (%d chars)", len(thinking_content))

            # If no stored thinking, try parsing <think\> tags from response (e.g., DeepSeek R1)
            if not thinking_content:
                response, thinking_content = parse_thinking_tags(response)
                if thinking_content:
                    logger.info("Parsed thinking tags from response (%d chars)", len(thinking_content))

            if thinking_content:
                # Prefer the number the provider was given by the API over one we
                # compute again from the text. DeepSeek reports
                # `completion_tokens_details.reasoning_tokens` — the count it bills
                # — and this used to ignore it and re-count with `count_tokens`,
                # which for a model name carrying no `gpt`/`claude` and no colon
                # falls through to `len(text) // 4`. On a measured call that read
                # 190 on screen where the API had said 168: an estimate displayed
                # beside a measurement we already held.
                #
                # `get_last_usage()` is on `AIProvider`, so this needs no guard and
                # no knowledge of which provider answered. Providers that estimate
                # the split themselves (llama-server, when the server reports none)
                # put their estimate in the same field — still their own number over
                # the same text, and better than a second opinion computed here.
                usage = provider.get_last_usage() or {}
                reported = usage.get("reasoning_tokens")
                if isinstance(reported, int) and reported > 0:
                    thinking_tokens = reported
                    thinking_source = reported_thinking_source(usage)
                else:
                    thinking_tokens = self.count_tokens(thinking_content, provider.model)
                    thinking_source = "estimated"
        else:
            logger.debug("Provider '%s' does not support thinking mode", provider.model)

        if return_metadata:
            counted = reported_counts(provider)
            if counted is None:
                prompt_tokens = self.count_tokens(prompt, provider.model)
                response_tokens = self.count_tokens(response, provider.model)
                counts_source, output_includes_thinking = "ours", "excludes"
            else:
                prompt_tokens, response_tokens, output_includes_thinking = counted
                counts_source = "engine"
            total_tokens = prompt_tokens + response_tokens

            # 0 when nobody knows it: the limit nothing measures against
            context_window = self.alias_context_window(alias_to_use) or 0

            return {
                "response": response,
                "provider": alias_to_use,
                "model": provider.model,
                "tokens_used": total_tokens,
                "prompt_tokens": prompt_tokens,
                "response_tokens": response_tokens,
                "model_max_tokens": context_window,
                "vision_used": bool(images),  # Indicate if vision API was used
                "image_notes": image_notes,  # what was done to the pictures before the model saw them
                "thinking": thinking_content,  # Thinking/reasoning content (if any)
                "thinking_tokens": thinking_tokens,  # Tokens used for thinking
                # ... and who made that number: the engine where it reported the
                # split, this door or the provider where one estimated it, None
                # where nothing said. A row copies the word; it never infers one.
                "thinking_source": thinking_source,
                # Whose numbers those are, and what is inside them: the engine's
                # where it reported any, and the recount over the visible text —
                # which the thinking is already out of — only where it did not.
                "counts_source": counts_source,
                "output_includes_thinking": output_includes_thinking,
                # The effort word this door passed to the provider, normalised
                # as the provider will read it; None is «none was applied»,
                # which is not `off`. What the provider's own configuration
                # then does is the provider's, and is not claimed here.
                "served_effort": normalize_reasoning_effort(kwargs.get("reasoning_effort")),
                # ... and the rung the provider says it ran on, which is the
                # word a usage row wants and the only one that cannot be wrong.
                "provider_served_effort": reported_served_effort(provider),
                # The engine's word on the call, for the usage row; on this path
                # `finish_reason` is the provider's last usage, or None.
                **reported_engine(provider),
                **reported_speed(provider),
                # The provider's own price, where it prices its calls.
                **reported_cost(provider),
            }
        return response

    async def query_messages(
        self,
        messages: List[Dict[str, Any]],
        *,
        system: Any = "",
        tools: Optional[List[Dict[str, Any]]] = None,
        on_chunk: Optional[Callable] = None,
        conversation_id: Optional[str] = None,
        provider_alias: str | None = None,
        return_metadata: bool = False,
        reasoning_effort: Optional[str] = None,
        on_reasoning: Optional[Callable] = None,
    ):
        """A conversation, optional tools and an optional chunk callback in;
        `query(return_metadata=True)`'s dict plus four keys out.

        Beside `query`, not instead of it: `query` takes a flat prompt, so a
        caller above it must flatten `messages`, and a provider that streams
        or calls tools natively is unreachable from there. `messages` is the
        Anthropic Messages shape `generate_with_tools` already accepts, which
        is also the only provider entry point taking the list un-flattened.
        `finish_reason` stays in the vocabulary the providers report it in.

        `reasoning_effort` is the word from `REASONING_EFFORTS` (or `off`) the
        caller asks the model to think at: it travels to whichever of the three
        entry points this request takes and comes back as `served_effort`,
        exactly as the same kwarg does through `query`. A path whose signature
        cannot take the word raises rather than dropping it — an answer that
        thought less than it was asked to must not come back looking like one
        that did. `None` asks for nothing and reaches no provider, which is
        what every caller written before this parameter existed keeps doing.

        `on_reasoning(text, conversation_id)` is `on_chunk` for the reasoning,
        before the content it precedes; the two doors pass it, and a
        caller that does not pass it gets what it always got, the text on
        `on_chunk` and the reasoning in `thinking`. A provider with none sends
        none. Nothing here cleans it (ADR-041 D4, amendment 2026-11-04).
        """
        if not isinstance(messages, list) or not messages:
            raise ValueError("query_messages needs a non-empty list of messages.")

        alias_to_use = provider_alias or self.default_provider
        if not alias_to_use:
            raise ValueError("No provider specified and no default provider is set.")
        if alias_to_use not in self.providers:
            raise ValueError(f"Provider '{alias_to_use}' is not configured or failed to load.")
        provider = self.providers[alias_to_use]

        # Rendered on every route, not only the ones that send it: the counts
        # below are then `query`'s counts over `query`'s prompt, so a usage row
        # built from this dict is the row the conversation left before.
        prompt_text = flatten_messages(messages, system)

        tool_calls: List[Dict[str, Any]] = []
        unreadable: Dict[int, str] = {}
        path_usage: Dict[str, Any] = {}
        # Image blocks in the turns, including those a tool returned inside its
        # result: the same count the host's gate in front of this call reads.
        image_count = image_blocks_in_turns(messages)
        path, entry_point = entry_point_for(
            provider, tools=bool(tools), streaming=on_chunk is not None, images=image_count > 0,
        )
        if tools and getattr(provider, "generate_with_tools", None) is None:
            raise ValueError(
                f"Provider '{alias_to_use}' (model: {provider.model}) has no native "
                f"tool-calling path, and {len(tools)} tool(s) were asked for. Use an "
                "alias whose provider implements generate_with_tools."
            )
        if image_count and entry_point is None:
            raise ValueError(
                f"Provider '{alias_to_use}' (model: {provider.model}) cannot take the "
                f"{image_count} image(s) in this conversation on its {path} path: images "
                "travel in the turns only through generate_with_tools, to a provider "
                "whose supports_vision() is true. Use a vision-capable alias with tools, "
                "or send the conversation without images."
            )
        effort_kwargs: Dict[str, Any] = {}
        if reasoning_effort is not None:
            if not accepts_reasoning_effort(entry_point):
                raise ValueError(
                    f"Provider '{alias_to_use}' (model: {provider.model}) takes no reasoning "
                    f"effort on its {path} path, and '{reasoning_effort}' was asked for. Send "
                    "the request without an effort, or to an alias whose provider takes one "
                    "on this path."
                )
            effort_kwargs["reasoning_effort"] = reasoning_effort
        reasoning_kwargs: Dict[str, Any] = (
            {"on_reasoning": on_reasoning}
            if on_reasoning is not None and takes_on_reasoning(entry_point) else {}
        )
        image_notes: List[str] = []
        if image_count:
            messages, image_notes = await normalise_turn_images(messages, image_pixel_limit_of(provider))
            _log_image_notes(alias_to_use, image_notes)
        if path == "generate_with_tools":
            logger.info("Routing tool query to provider '%s' with model '%s' (%d tools)",
                        alias_to_use, provider.model, len(tools))
            raw = await entry_point(
                messages, tools, system=system, on_chunk=on_chunk, conversation_id=conversation_id,
                **effort_kwargs, **reasoning_kwargs,
            ) or {}
            response = raw.get("content") or ""
            returned = raw.get("tool_calls_raw") or []
            tool_calls = [_tool_use_block(call) for call in returned]
            # Beside the blocks, not in them: the blocks go to a peer on the wire as they are.
            unreadable = {
                position: written for position, call in enumerate(returned)
                if isinstance(written := _read_of(call, "unreadable_arguments"), str)
            }
            path_usage = raw.get("usage") or {}
            streamed, flattened, tools_used = False, False, True
        elif path == "generate_response_stream":
            logger.info("Routing streaming query to provider '%s' with model '%s'",
                        alias_to_use, provider.model)
            response = await entry_point(prompt_text, on_chunk, conversation_id, **effort_kwargs, **reasoning_kwargs)
            streamed, flattened, tools_used = True, True, False
        else:
            logger.info("Routing query to provider '%s' with model '%s'", alias_to_use, provider.model)
            response = await entry_point(prompt_text, **effort_kwargs)
            streamed, flattened, tools_used = False, True, False
            # A prompt door has it on the instance by now, and nothing has been written.
            if on_reasoning is not None and provider.supports_thinking() and hasattr(provider, 'get_last_thinking'):
                stored = provider.get_last_thinking()
                # Equal to the answer: a provider gave it as the answer, as Ollama
                # does when the model answered nothing, and it is said once.
                if stored and stored != response:
                    await on_reasoning(stored, conversation_id)
            if on_chunk is not None:
                logger.info("Provider '%s' has no generate_response_stream: the answer is "
                            "delivered whole and 'streamed' says so", alias_to_use)
                await on_chunk(response, conversation_id)

        # None means the provider reported nothing, and stays None: a constant
        # here is what leaves a tool round indistinguishable from a finished
        # sentence, which is the defect this door exists to end.
        finish_reason = (provider.get_last_usage() or {}).get("finish_reason")
        if finish_reason is None:
            finish_reason = path_usage.get("finish_reason")

        # The rule `query` applies, including the part that matters: the
        # reasoning-token count is the one the vendor reported, never one
        # recomputed from the text. The two copies must move together.
        thinking_content = None
        thinking_tokens = None
        thinking_source = None
        if provider.supports_thinking():
            if hasattr(provider, 'get_last_thinking'):
                thinking_content = provider.get_last_thinking()
            if not thinking_content:
                response, thinking_content = parse_thinking_tags(response)
            if thinking_content:
                usage = provider.get_last_usage() or {}
                reported = usage.get("reasoning_tokens")
                if isinstance(reported, int) and reported > 0:
                    thinking_tokens = reported
                    thinking_source = reported_thinking_source(usage)
                else:
                    thinking_tokens = self.count_tokens(thinking_content, provider.model)
                    thinking_source = "estimated"

        if return_metadata:
            counted = reported_counts(provider)
            if counted is None:
                prompt_tokens = self.count_tokens(prompt_text, provider.model)
                response_tokens = self.count_tokens(response, provider.model)
                counts_source, output_includes_thinking = "ours", "excludes"
            else:
                prompt_tokens, response_tokens, output_includes_thinking = counted
                counts_source = "engine"
            return {
                # `query`'s ten keys, because a usage row is built from them.
                "response": response,
                "provider": alias_to_use,
                "model": provider.model,
                "tokens_used": prompt_tokens + response_tokens,
                "prompt_tokens": prompt_tokens,
                "response_tokens": response_tokens,
                "model_max_tokens": self.alias_context_window(alias_to_use) or 0,
                "vision_used": image_count > 0,  # a refusal above leaves no other way here
                "image_notes": image_notes,
                "thinking": thinking_content,
                "thinking_tokens": thinking_tokens,
                "thinking_source": thinking_source,  # `query`'s rule, same two copies
                "counts_source": counts_source,  # same rule as `query`
                "output_includes_thinking": output_includes_thinking,
                # The effort word this door passed to the provider, normalised
                # as the provider will read it — `query`'s rule, and the two
                # copies must move together. None is «no effort control was
                # applied», which is not `off`.
                "served_effort": normalize_reasoning_effort(reasoning_effort),
                "provider_served_effort": reported_served_effort(provider),
                # ... and what the provider was given, did, and stopped on.
                "streamed": streamed,
                "flattened": flattened,
                "tools_used": tools_used,
                "tool_calls": tool_calls,
                # Only a call cut at the output limit has one: position -> what its arguments
                # held. Not on the peer wire; the gateway door reads it (ADR-041, 2026-11-05).
                **({"unreadable_arguments": unreadable} if unreadable else {}),
                # The engine's word on the call, for the usage row; the
                # `finish_reason` below, with its path fallback, wins over it.
                **reported_engine(provider),
                **reported_speed(provider),
                "finish_reason": finish_reason,
                # The provider's own price, where it prices its calls.
                **reported_cost(provider),
            }
        return response

    async def estimated_usage(self, alias: str, prompt: str, text: str = "", reasoning: str = "") -> Dict[str, Any]:
        """`query_messages`' dict for a call that ended before its usage arrived: this
        node's own count over the prompt and over what came back, reasoning included.

        An engine reports usage on its last frame, so a call cut short has only this.
        `counts_source` says so, and it is low: what was made and never came back is in
        nobody's count. A provider that prices its own calls prices these numbers.
        """
        provider = self.providers[alias]
        # A llama-server alias may name a gguf and no model; the counter wants a name.
        counted_as = provider.model or alias
        thinking_tokens = self.count_tokens(reasoning, counted_as) if reasoning else None
        response_tokens = (self.count_tokens(text, counted_as) if text else 0) + (thinking_tokens or 0)
        usage: Dict[str, Any] = {
            "response": text,
            "provider": alias,
            "model": provider.model,
            "prompt_tokens": self.count_tokens(prompt, counted_as) if prompt else 0,
            "response_tokens": response_tokens,
            "thinking_tokens": thinking_tokens,
            "thinking_source": "estimated" if thinking_tokens else None,
            "counts_source": "ours",
            "output_includes_thinking": "includes",
        }
        price = getattr(provider, "price_estimated_usage", None)
        if price is not None:
            usage.update(await price(usage["prompt_tokens"], response_tokens))
        return usage

    async def shutdown(self) -> None:
        """
        Shutdown all providers gracefully.

        Closes async HTTP clients to prevent 'Event loop is closed' errors
        during application shutdown.
        """
        logger.info("Shutting down LLMManager...")
        # Every stop below is the backend's own stop whoever signals (ADR-046
        # point 4, precedence). Idempotent: the service has normally said so already.
        from .process_registry import get_registry
        get_registry().begin_shutdown()
        for alias, provider in self.providers.items():
            if hasattr(provider, 'close'):
                try:
                    await provider.close()
                except Exception as e:
                    logger.warning(f"Error closing provider '{alias}': {e}")
            if hasattr(provider, 'shutdown'):
                try:
                    await provider.shutdown()
                except Exception as e:
                    logger.warning(f"Error shutting down provider '{alias}': {e}")

        # The audio.cpp Whisper servers (one per alias, a CPU twin's too) are children no provider object owns once a
        # reload dropped it, and the provider's own shutdown only retires it: the last word is the slots' (as below).
        try:
            from .providers.whisper_provider import shutdown_audiocpp_transcribers
            await shutdown_audiocpp_transcribers()
        except Exception as e:
            logger.warning(f"Error stopping the audio.cpp Whisper servers: {e}")

        # A llama-server child can outlive the provider that started it — a config
        # reload drops provider objects without closing them — so the last word on
        # what is still running belongs to the supervisor registry, not to this dict.
        from .providers.llamacpp_server_provider import stop_all_supervisors
        orphaned = await stop_all_supervisors()
        if orphaned:
            logger.warning(
                "Stopped %d llama-server child(ren) no provider was holding any more: %s",
                len(orphaned), ", ".join(orphaned),
            )
        logger.info("LLMManager shutdown complete")

# --- Self-testing block ---
async def main_test():
    logger.info("--- Testing LLMManager ---")

    # Create a dummy providers.json for testing
    dummy_config = {
        "default_provider": "local_ollama",
        "providers": [
            {
                "alias": "local_ollama",
                "type": "ollama",
                "model": "llama3.1:8b",
                "host": "http://127.0.0.1:11434"
            }
        ]
    }

    dpc_dir = dpc_home()
    dpc_dir.mkdir(exist_ok=True)
    test_config_path = dpc_dir / "providers.json"
    with open(test_config_path, 'w') as f:
        json.dump(dummy_config, f, indent=2)

    try:
        manager = LLMManager(config_path=test_config_path)

        if not manager.providers:
            logger.warning("No providers were loaded - cannot run test query")
            return

        logger.info("Testing query with default provider")
        response = await manager.query("What is the capital of France?")
        logger.info("Response: %s", response)

        logger.info("Testing query with specified provider")
        response = await manager.query("What is the capital of Germany?", provider_alias="local_ollama")
        logger.info("Response: %s", response)

    except Exception as e:
        logger.error("An error occurred during testing: %s", e, exc_info=True)
    finally:
        # Clean up the dummy config
        if test_config_path.exists():
            test_config_path.unlink()
        logger.info("--- Test finished ---")

if __name__ == '__main__':
    # To run this test:
    # 1. Make sure Ollama is running.
    # 2. Navigate to `dpc-client/core/`
    # 3. Run: `poetry run python dpc_client_core/llm_manager.py`
    asyncio.run(main_test())