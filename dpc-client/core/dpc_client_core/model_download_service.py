# dpc_client_core/model_download_service.py
"""ModelDownloadService: the generic model-download consent flow (2026-09-24).
One event family for any model; `required` fires at most once per (session,
model); only "don't remind me" persists, to config.ini [model_downloads].
The Camoufox browser binary rides the same flow (2026-10-21): it is not on
Hugging Face, so `_OTHER_DOWNLOADS` answers its presence, size, location and
download instead of the HF helpers.
`model_download_progress` (Mike's word, 2026-10-21) carries the bytes of any
running download, at most one event per PROGRESS_MIN_INTERVAL_S.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import inspect
import logging
import os
import shutil
import threading
import time
from typing import Any, Callable, Dict, Optional

from . import camoufox_binary
from .managers import (
    audiocpp_fetcher,
    llama_server_fetcher,
    music_model_fetcher,
    optional_extra_fetcher,
    strata_fetcher,
    strata_model_fetcher,
)
from .providers.model_sizes import (
    hf_cache_path,
    is_model_cached,
    known_model_names,
    model_size_bytes,
    model_size_measured_on,
)

logger = logging.getLogger(__name__)

# Progress reaches the UI over its local websocket. The file-transfer screen
# lost that socket at ~13 events a second (file_transfer_manager.py,
# PREPARATION_PROGRESS_MIN_INTERVAL_S), so the same time limit applies here.
PROGRESS_MIN_INTERVAL_S = 0.5
# What a download module may add to model_download_progress beside the counts, all optional (a download
# that states none sends the event as before): the stage (`connecting`, `receiving`, `retrying`,
# `verifying`), the host it connects to, the try and how many there are, and the file with its place among
# those fetched now. Mike's call, team chat 751, with Anti's points in 750.
PROGRESS_DETAIL_KEYS = ("stage", "host", "attempt", "max_attempts", "file", "file_index", "file_count")

# The error text of a download the person cancelled (`emit_failed(..., cancelled=True)`); the .part is kept.
CANCELLED_TEXT = "Cancelled by the person"

# A non-Hugging-Face download starts only with this much more free space than the
# archives plus their unpacked tree, both on the destination's volume (team
# consensus, 2026-11-01).
_FREE_SPACE_MARGIN = 1.1


def _free_bytes(path: str) -> Optional[int]:
    """Free bytes on the volume `path` is (or will be) on: asked of its nearest
    existing ancestor. None when nothing can be asked."""
    if not path:
        return None
    probe = os.path.abspath(path)
    while not os.path.exists(probe):
        parent = os.path.dirname(probe)
        if parent == probe:
            return None
        probe = parent
    try:
        return shutil.disk_usage(probe).free
    except OSError:
        return None


def _for_alias(read: Callable[..., Any], config: Optional[Dict[str, Any]]) -> Any:
    """`read(config)` when the module's answer depends on the alias that asked (a read
    that takes `config`: Strata's chosen engine backend), else `read()`."""
    if config is not None and "config" in inspect.signature(read).parameters:
        return read(config)
    return read()


def _stated_installed_bytes(other: Any, config: Optional[Dict[str, Any]] = None) -> Optional[int]:
    """The unpacked size a download module states; None when it states none (camoufox)."""
    read = getattr(other, "installed_bytes", None)
    return _for_alias(read, config) if read else None


def _stated_minima(other: Any, config: Optional[Dict[str, Any]] = None) -> tuple:
    """(size, installed) of the smallest variant a download module may fetch when its
    size is a range (Strata's engine package); (None, None) when it is one size."""
    size, installed = getattr(other, "size_bytes_min", None), getattr(other, "installed_bytes_min", None)
    return (_for_alias(size, config) if size else None, _for_alias(installed, config) if installed else None)


def _stated_size_source(other: Any, config: Optional[Dict[str, Any]] = None) -> Optional[str]:
    """How a download module's size is meant: its `size_source(config)` when it has one
    (Strata: "package" for an alias whose engine choice is one package), else SIZE_SOURCE."""
    read = getattr(other, "size_source", None)
    return _for_alias(read, config) if read else getattr(other, "SIZE_SOURCE", None)


def _needed_bytes(size_bytes: Optional[int], installed_bytes: Optional[int]) -> Optional[float]:
    """Free space a download needs; None when its size is unknown. An unstated
    installed size adds nothing, it is not read as a known 0. A size of 0 is known:
    everything has arrived, and unpacking it still needs its room."""
    if size_bytes is None:
        return None
    return (size_bytes + (installed_bytes or 0)) * _FREE_SPACE_MARGIN


def _short_of_space(
    size_bytes: Optional[int], installed_bytes: Optional[int], free_bytes: Optional[int]
) -> bool:
    """Unknown free space is not refused here (the dialog does not call it enough)."""
    needed = _needed_bytes(size_bytes, installed_bytes)
    return needed is not None and free_bytes is not None and free_bytes < needed


def _hf_repo_bytes(folder: str) -> int:
    """Bytes on disk for one Hugging Face repo cache folder, partial
    `blobs/*.incomplete` files included - what grows while it downloads.
    A snapshot entry that is a symlink points into blobs and is skipped; on a
    filesystem without symlinks the file itself sits in snapshots and counts."""
    total = 0
    for root, _dirs, files in os.walk(folder):
        for name in files:
            path = os.path.join(root, name)
            try:
                if not os.path.islink(path):
                    total += os.path.getsize(path)
            except OSError:
                pass
    return total

# Re-exported for callers that used to import these from here.
__all__ = ["ModelDownloadService", "hf_cache_path", "is_model_cached"]


# A model this service already knows how to ask for again after a restart, when
# the caller that first asked (agent.py, service.py's transcribe_audio) is not
# around to ask a second time — reset_decline below builds the re-ask payload
# from here rather than from `_last_required_payload`, which is process memory
# and is empty on a fresh process (owner-accepted finding B, 2026-09-24). The
# Whisper row carries no provider_alias: it is filled in per lookup, because the
# alias is a fact about the configured provider, not about the model name.
_KNOWN_CONSENT_MODELS: Dict[str, Dict[str, str]] = {
    "BAAI/bge-m3": {
        "purpose": "Agent memory search (Active Recall, memory_search)",
        "consequence_if_declined": "Memory search stays unavailable until downloaded.",
        "on_decline": "degrade",
    },
    "openai/whisper-large-v3-turbo": {
        "purpose": "Voice transcription",
        "consequence_if_declined": "Voice messages will not be transcribed.",
        "on_decline": "degrade",
    },
    "urchade/gliner_multi-v2.1": {
        "purpose": "Knowledge Graph entity extraction during Sleep (GLiNER NER)",
        "consequence_if_declined": "Automatic entity extraction during Sleep stays skipped until downloaded.",
        "on_decline": "degrade",
    },
    camoufox_binary.DOWNLOAD_NAME: {
        "purpose": camoufox_binary.PURPOSE,
        "consequence_if_declined": camoufox_binary.CONSEQUENCE_IF_DECLINED,
        "on_decline": "degrade",
    },
    # The engine pin is missing only for a start that then refuses: "block".
    llama_server_fetcher.DOWNLOAD_NAME: {
        "purpose": llama_server_fetcher.PURPOSE,
        "consequence_if_declined": llama_server_fetcher.CONSEQUENCE_IF_DECLINED,
        "on_decline": "block",
    },
    strata_fetcher.DOWNLOAD_NAME: {
        "purpose": strata_fetcher.PURPOSE,
        "consequence_if_declined": strata_fetcher.CONSEQUENCE_IF_DECLINED,
        "on_decline": "block",
    },
    # The audio.cpp server: asked for by the engine settings' Download, never by a job or a voice message.
    audiocpp_fetcher.DOWNLOAD_NAME: {
        "purpose": audiocpp_fetcher.PURPOSE,
        "consequence_if_declined": audiocpp_fetcher.CONSEQUENCE_IF_DECLINED,
        "on_decline": "degrade",
    },
    # The music engines' model files (music_model_fetcher.py): asked for by the Create panel's
    # "Install model files", never by a job; declining leaves that engine not installed.
    **{
        models.DOWNLOAD_NAME: {
            "purpose": models.PURPOSE,
            "consequence_if_declined": models.CONSEQUENCE_IF_DECLINED,
            "on_decline": "degrade",
        }
        for models in music_model_fetcher.SETS.values()
    },
    # An optional extra (optional_extra_fetcher.py), under the extra's own name: asked for by the
    # owner's Install press (`install_optional_extra`), never by a feature; declining keeps it off.
    **{
        extra.DOWNLOAD_NAME: {
            "purpose": extra.PURPOSE,
            "consequence_if_declined": extra.CONSEQUENCE_IF_DECLINED,
            "on_decline": "degrade",
        }
        for extra in optional_extra_fetcher.EXTRAS.values()
    },
}

# Downloads that are not Hugging Face repositories, by the name the events
# carry. Each answers is_present(), size_bytes(), location() and download()
# (blocking; run in a thread) in place of is_model_cached / model_size_bytes /
# hf_cache_path and the Whisper or embedding executor. One whose size is not
# exact states how in SIZE_SOURCE, sent as the payload's size_source.
_OTHER_DOWNLOADS: Dict[str, Any] = {
    camoufox_binary.DOWNLOAD_NAME: camoufox_binary,
    llama_server_fetcher.DOWNLOAD_NAME: llama_server_fetcher,
    strata_fetcher.DOWNLOAD_NAME: strata_fetcher,
    audiocpp_fetcher.DOWNLOAD_NAME: audiocpp_fetcher,
    strata_model_fetcher.DOWNLOAD_NAME: strata_model_fetcher,
    **{models.DOWNLOAD_NAME: models for models in music_model_fetcher.SETS.values()},
    **{extra.DOWNLOAD_NAME: extra for extra in optional_extra_fetcher.EXTRAS.values()},
}


# The Python package that loads each model, which is in the optional
# `voice-memory` extra. A model not listed is not checked.
_VOICE_MEMORY_PACKAGE: Dict[str, str] = {
    "BAAI/bge-m3": "sentence_transformers",
    "openai/whisper-large-v3-turbo": "transformers",
}

_HF_EMBEDDING_IGNORE_PATTERNS = (
    "onnx/*",
    "*.onnx",
    "*.onnx_data",
    "openvino/*",
    "*.msgpack",
    "*.h5",
    "*.ot",
    "*.tflite",
    "flax_model*",
    "tf_model*",
    "rust_model*",
    "imgs/*",
    "colbert_linear.pt",
    "sparse_linear.pt",
)

# What adds an optional extra by hand, from dpc-client/core (the extra's own `COMMAND`).
VOICE_MEMORY_COMMAND = optional_extra_fetcher.VOICE_MEMORY.COMMAND

_VOICE_MEMORY_MISSING = (
    "needs the voice-memory extra (not installed); from dpc-client/core run: "
    + VOICE_MEMORY_COMMAND
)

GRAPH_NER_COMMAND = optional_extra_fetcher.GRAPH_NER.COMMAND

_GRAPH_NER_MISSING = (
    "needs the graph-ner extra (not installed); from dpc-client/core run: "
    + GRAPH_NER_COMMAND
)

_GRAPH_NER_PACKAGE: Dict[str, str] = {
    "urchade/gliner_multi-v2.1": "gliner",
}

_HF_GLINER_IGNORE_PATTERNS = (
    "onnx/*",
    "*.onnx",
    "*.onnx_data",
    "openvino/*",
    "*.msgpack",
    "*.h5",
    "*.ot",
    "*.tflite",
    "flax_model*",
    "tf_model*",
    "rust_model*",
    "pytorch_model.bin",
)

_HF_TOKENIZER_CONFIG_PATTERNS = (
    "config.json",
    "tokenizer*",
    "special_tokens_map.json",
    "spm.model",
    "sentencepiece*",
    "added_tokens.json",
    "vocab*",
    "merges.txt",
)

# What the two features import (optional_extra_fetcher.py says which imports what).
VOICE_MEMORY_IMPORTS = optional_extra_fetcher.VOICE_MEMORY_IMPORTS


def voice_memory_installed() -> bool:
    """True when every package the voice and memory paths import can be found and no install of an
    extra was cut off here (`OptionalExtra.is_present`: the `origin` rule and the marker).

    `find_spec` looks without importing, so this does not load torch.
    """
    return optional_extra_fetcher.VOICE_MEMORY.is_present()


class ModelDownloadService:
    def __init__(self, llm_manager: Any, settings: Any, local_api: Any, firewall: Any = None):
        self.llm_manager = llm_manager
        self.settings = settings
        self.local_api = local_api
        # Optional: only used to read agent_profiles.*.memory.embedding_model for
        # the download allow-list (finding A). None in tests that build this
        # service without a firewall — the allow-list then falls back to the
        # measured-size table, configured Whisper models, and the default
        # embedding model, which is every model a firewall-less caller can name.
        self.firewall = firewall
        self._emitted_this_session: set = set()
        self._status: Dict[str, Dict[str, Any]] = {}
        self._last_required_payload: Dict[str, Dict[str, Any]] = {}
        # Names whose download is running now: a second `download_model` for
        # one of them is refused rather than started beside the first.
        self._in_flight: set = set()
        self._progress_futures: set = set()
        # One flag per running download whose module can stop (`CANCELLABLE`); the download thread reads it.
        self._cancel_flags: Dict[str, threading.Event] = {}
        self._clock = time.monotonic  # a test drives the throttle through this

    def _allowed_model_names(self) -> set:
        """Every model name `download_model` may fetch: the measured-size
        table, the Whisper model of every configured `local_whisper` provider,
        the default embedding model, every agent profile's configured
        embedding model, and — the backstop for a name this session already
        asked the user about by some other path — everything `required` has
        already been broadcast for. Anything else is refused before any
        network call (owner-accepted finding A, 2026-09-24): `download_model`
        used to fall through to a SentenceTransformer fetch of any HF repo id
        a caller named over the local API.
        """
        from .dpc_agent.knowledge_graph import GLINER_MODEL_NAME
        from .dpc_agent.memory import DEFAULT_EMBEDDING_MODEL

        allowed = set(known_model_names())
        allowed.add(DEFAULT_EMBEDDING_MODEL)
        allowed.add(GLINER_MODEL_NAME)
        allowed |= set(_OTHER_DOWNLOADS)
        allowed |= self._emitted_this_session

        if self.llm_manager is not None:
            for p in self.llm_manager.providers.values():
                if p.config.get("type") == "local_whisper":
                    model = p.config.get("model")
                    if model:
                        allowed.add(model)

        if self.firewall is not None:
            try:
                from .dpc_agent.memory_config import get_memory_config

                for profile_name in self.firewall.list_agent_profiles():
                    profile = self.firewall.get_agent_profile_settings(profile_name) or {}
                    mem_cfg = get_memory_config(profile)
                    if mem_cfg.embedding_model:
                        allowed.add(mem_cfg.embedding_model)
            except Exception:
                logger.debug("Could not enumerate agent profiles for the download allow-list", exc_info=True)

        return allowed

    def get_status(self, model_name: str) -> Dict[str, Any]:
        return self._with_display_name(model_name, self._status.get(model_name) or {"state": "missing"})

    def get_all_status(self) -> Dict[str, Dict[str, Any]]:
        return {k: self._with_display_name(k, v) for k, v in self._status.items()}

    def display_name(self, model_name: str, config: Optional[Dict[str, Any]] = None) -> Optional[str]:
        """The name people see for a download module that states one (`display_name_of`, a music
        engine's model files), else None and the key is shown (Mike's call, team chat 742)."""
        read = getattr(_OTHER_DOWNLOADS.get(model_name), "display_name_of", None)
        if read is None:
            return None
        try:
            if config is None:
                config = self._download_config(model_name, None)
            return _for_alias(read, config) or None
        except Exception:
            logger.debug("Could not read the shown name of %s", model_name, exc_info=True)
            return None

    def _with_display_name(self, model_name: str, entry: Dict[str, Any]) -> Dict[str, Any]:
        """A status entry with `display_name`, so a notice drawn from the status alone (after a reconnect)
        shows the name and not the key; and, for a module that lists its files, `missing_files` and
        `file_count`, so a package missing one file reads as such and not as never downloaded. A running
        download's own `file_count` (the files fetched now, from its progress) is kept (Anti, team chat 759)."""
        out = dict(entry)
        shown = self.display_name(model_name)
        if shown:
            out["display_name"] = shown
        for key, value in self._files_of(model_name).items():
            out.setdefault(key, value)
        return out

    def _files_of(self, model_name: str, config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """`{missing_files, file_count}` for a module that lists its files (a music engine's), else {}."""
        other = _OTHER_DOWNLOADS.get(model_name)
        missing, count = getattr(other, "missing_files", None), getattr(other, "file_count", None)
        if missing is None or count is None:
            return {}
        try:
            if config is None:
                config = self._download_config(model_name, None)
            return {"missing_files": _for_alias(missing, config), "file_count": _for_alias(count, config)}
        except Exception:
            logger.debug("Could not list the files of %s", model_name, exc_info=True)
            return {}

    def _set_status(self, model_name: str, state: str, error: Optional[str] = None,
                    cancellable: Optional[bool] = None) -> None:
        entry: Dict[str, Any] = {"state": state}
        if error is not None:
            entry["error"] = error
        if cancellable and state == "downloading":   # absent unless true, as the progress detail fields
            entry["cancellable"] = True
        self._status[model_name] = entry

    def _missing_package(self, model_name: str) -> Optional[str]:
        """The import name of the package that loads `model_name` when it is
        not installed, else None (installed, or a model this does not check). Not installed
        includes a folder without its `__init__.py` and any extra whose install was cut off
        (`optional_extra_fetcher.package_missing` and its marker)."""
        package = _GRAPH_NER_PACKAGE.get(model_name)
        owner = optional_extra_fetcher.GRAPH_NER
        if package is None:
            # `transformers` is owned by voice-memory, which graph-ner includes: a cut graph-ner
            # leaves it whole (a plan only adds), so only voice-memory's marker holds it back here.
            package, owner = _VOICE_MEMORY_PACKAGE.get(model_name), optional_extra_fetcher.VOICE_MEMORY
        if package is None and self._provider_alias_for(model_name) is not None:
            package = "transformers"
        if package is None:
            return None
        if owner.unfinished_install() or optional_extra_fetcher.package_missing(package):
            return package
        return None

    def _missing_package_error(self, model_name: str) -> Optional[str]:
        """Human-readable missing-extra message when `model_name`'s loader package is absent."""
        package = self._missing_package(model_name)
        if package is None:
            return None
        if model_name in _GRAPH_NER_PACKAGE:
            return f"{model_name} {_GRAPH_NER_MISSING}"
        return f"{model_name} {_VOICE_MEMORY_MISSING}"

    async def maybe_emit_required(
        self,
        model_name: str,
        *,
        revision: Optional[str] = None,
        purpose: str,
        consequence_if_declined: str,
        on_decline: str = "degrade",
        provider_alias: Optional[str] = None,
        strata_model: Optional[Dict[str, Any]] = None,
    ) -> bool:
        # Before any size read and before the dialog: nobody is asked to consent
        # to gigabytes that the missing package then cannot load. The reason
        # reaches the UI as the existing model_download_failed event.
        error = self._missing_package_error(model_name)
        if error is not None:
            if self.settings.get_model_download_declined(model_name):
                self._set_status(model_name, "declined")
                return False
            self._set_status(model_name, "failed", error=error)
            if model_name not in self._emitted_this_session:
                self._emitted_this_session.add(model_name)
                logger.warning("Not offering the %s download: %s", model_name, error)
                if model_name in _GRAPH_NER_PACKAGE:
                    await self.emit_failed(model_name, error, extra="graph-ner", command=GRAPH_NER_COMMAND)
                else:
                    await self.emit_failed(model_name, error, extra="voice-memory", command=VOICE_MEMORY_COMMAND)
            return False
        other = _OTHER_DOWNLOADS.get(model_name)
        if other is not None:
            # The size is the one GitHub lists for the asset the package
            # would fetch: a network read, kept off the event loop.
            # The alias that asked carries its own sizes (Strata's chosen engine).
            config = self._download_config(model_name, provider_alias, strata_model)
            # A module whose download depends on a choice names it (an audio.cpp package's precision).
            stated_purpose = getattr(other, "purpose_of", None)
            if stated_purpose is not None:
                purpose = _for_alias(stated_purpose, config) or purpose
            try:
                size_bytes, installed_bytes, (size_min, installed_min), size_source = await asyncio.to_thread(
                    lambda: (_for_alias(other.size_bytes, config), _stated_installed_bytes(other, config),
                             _stated_minima(other, config), _stated_size_source(other, config))
                )
            except ValueError as e:
                # The alias asks for what this machine cannot take (a config carried from
                # another one): no dialog, the reason as the failed event.
                await self._refuse_alias(model_name, str(e))
                return False
            measured_on = None
            cache_path = _for_alias(other.location, config)
            free_bytes = await asyncio.to_thread(_free_bytes, cache_path)
        else:
            # A model with no measured row is sized by a Hugging Face API read:
            # off the event loop too, as the download's own size read is.
            size_bytes, size_source = await asyncio.to_thread(model_size_bytes, model_name, revision)
            measured_on = model_size_measured_on(model_name, revision)
            cache_path = hf_cache_path()
            installed_bytes = None
            free_bytes = None
            size_min = installed_min = None
        payload = {
            "model_name": model_name,
            "revision": revision,
            "purpose": purpose,
            "consequence_if_declined": consequence_if_declined,
            "on_decline": on_decline,
            "size_bytes": size_bytes,
            # "measured" / "hf_api" for a model; for a download module its
            # SIZE_SOURCE (Strata's "package_max": an upper bound, or "package":
            # the one package the alias chose, exact), else null = exact.
            "size_source": size_source,
            # ISO date the size row was measured, or null — a UI that does not
            # read this field is unaffected, it only gains one (finding F).
            # Always null for a download module: its size_bytes is the pinned
            # assets' own, held with the pin, not a measurement. A module's
            # measured installed_bytes keeps its date in code (INSTALLED_BYTES_MEASURED_ON).
            "size_measured_on": measured_on,
            "cache_path": cache_path,
            # Bytes the download occupies once unpacked, or null = not stated
            # (never 0). Free bytes on cache_path's volume, or null = not checked.
            # A download needs (size_bytes + installed_bytes) x _FREE_SPACE_MARGIN
            # of it; download_other refuses less. For a size that is a range
            # (package_max) the check takes the smallest variant, *_min; else null.
            "installed_bytes": installed_bytes,
            "free_bytes": free_bytes,
            "size_bytes_min": size_min,
            "installed_bytes_min": installed_min,
            "provider_alias": provider_alias,
        }
        if other is not None:
            # The name people see instead of the key, and where the files come from (Mike's call,
            # team chat 742): stated by a music engine's model files; absent otherwise.
            shown = self.display_name(model_name, config)
            if shown:
                payload["display_name"] = shown
            read_source = getattr(other, "source_of", None)
            source = _for_alias(read_source, config) if read_source is not None else None
            if source:
                payload["source"] = source
            payload.update(self._files_of(model_name, config))
        licence = getattr(other, "LICENCE", None) if other is not None else None
        if licence:
            # The weights' licence ({key, url, note}), shown before the person agrees; a download
            # module that states none adds no key, so its payload is as it was.
            payload["licence"] = dict(licence)
        if strata_model is not None:
            # What the owner asked for; the confirm carries only model_name and provider_alias,
            # so download_other reads the choice back from _last_required_payload.
            payload["strata_model"] = dict(strata_model)
        self._last_required_payload[model_name] = payload

        # A strata_model request is the owner's own command, asked again for every choice:
        # neither "once per session" nor an earlier "don't remind me" applies to it.
        if strata_model is None:
            if self.settings.get_model_download_declined(model_name):
                self._set_status(model_name, "declined")
                return False
            if model_name in self._emitted_this_session:
                return False

        self._emitted_this_session.add(model_name)
        self._set_status(model_name, "missing")
        try:
            await self.local_api.broadcast_event("model_download_required", payload)
        except Exception:
            logger.debug("broadcast_event(model_download_required) failed", exc_info=True)
        return True

    def decline(self, model_name: str, remember: bool) -> None:
        if remember:
            self.settings.set_model_download_declined(model_name)
        self._set_status(model_name, "declined")

    def _provider_alias_for(self, model_name: str) -> Optional[str]:
        """The alias of the configured `local_whisper` provider serving
        `model_name`, or None — mirrors the lookup `download_model` does."""
        if self.llm_manager is None:
            return None
        for alias, p in self.llm_manager.providers.items():
            if p.config.get("type") == "local_whisper" and p.config.get("model") == model_name:
                return alias
        return None

    async def _refuse_alias(self, model_name: str, reason: str) -> None:
        logger.warning("Not offering the %s download: %s", model_name, reason)
        await self.emit_failed(model_name, reason)

    def _alias_config(self, provider_alias: Optional[str]) -> Optional[Dict[str, Any]]:
        """The config of the provider `provider_alias` names, or None."""
        if not provider_alias or self.llm_manager is None:
            return None
        providers = getattr(self.llm_manager, "providers", None)
        provider = providers.get(provider_alias) if isinstance(providers, dict) else None
        config = getattr(provider, "config", None)
        return config if isinstance(config, dict) else None

    def _download_config(
        self, model_name: str, provider_alias: Optional[str], strata_model: Optional[Dict[str, Any]] = None
    ) -> Optional[Dict[str, Any]]:
        """What a download module's reads and its download get as `config`: the alias's provider
        config, and for `strata-model` the owner's choice (the one asked for now, else the one the
        last consent payload carried) with the model files folder it goes to. A download module
        with `download_config(settings)` (a music engine's model files) gets that: its folder."""
        build = getattr(_OTHER_DOWNLOADS.get(model_name), "download_config", None)
        if build is not None:
            return build(self.settings)
        if model_name != strata_model_fetcher.DOWNLOAD_NAME:
            return self._alias_config(provider_alias)
        choice = strata_model or (self._last_required_payload.get(model_name) or {}).get("strata_model")
        return {"strata_model": choice, "model_files_dir": str(self.settings.get_model_files_dir())}

    def _known_payload(self, model_name: str) -> Optional[Dict[str, Any]]:
        """The re-ask payload for `model_name` from the registry of models this
        service knows how to ask about, rather than from `_last_required_payload`
        (which is empty on a fresh process — finding B, 2026-09-24: a decline
        persisted to config.ini survives a restart, but the in-memory payload it
        was built from does not, so `reset_decline` used to return False and emit
        nothing for a model nobody had asked about yet this session)."""
        entry = _KNOWN_CONSENT_MODELS.get(model_name)
        if entry is None:
            return None
        return {
            "revision": None,
            "purpose": entry["purpose"],
            "consequence_if_declined": entry["consequence_if_declined"],
            "on_decline": entry.get("on_decline", "degrade"),
            "provider_alias": self._provider_alias_for(model_name),
        }

    async def reset_decline(self, model_name: str) -> bool:
        self.settings.clear_model_download_declined(model_name)
        self._emitted_this_session.discard(model_name)
        payload = self._last_required_payload.get(model_name) or self._known_payload(model_name)
        config = self._download_config(
            model_name, (payload or {}).get("provider_alias"), (payload or {}).get("strata_model"))
        if self._is_present(model_name, config):
            self._set_status(model_name, "cached")
            return False
        self._set_status(model_name, "missing")
        if payload is None:
            return False
        return await self.maybe_emit_required(
            model_name,
            revision=payload.get("revision"),
            purpose=payload.get("purpose", ""),
            consequence_if_declined=payload.get("consequence_if_declined", ""),
            on_decline=payload.get("on_decline", "degrade"),
            provider_alias=payload.get("provider_alias"),
            strata_model=payload.get("strata_model"),
        )

    @staticmethod
    def _is_present(model_name: str, config: Optional[Dict[str, Any]] = None) -> bool:
        other = _OTHER_DOWNLOADS.get(model_name)
        if other is not None:
            return _for_alias(other.is_present, config)
        return is_model_cached(model_name)

    def progress_reporter(self, model_name: str) -> Callable[[int, Optional[int]], None]:
        """A `report(bytes_done, total_bytes)` callable for one download, safe
        to call from the download's own thread as often as it likes: it sends
        `model_download_progress` at most once per PROGRESS_MIN_INTERVAL_S,
        plus the call that reaches the total. Create it on the event loop."""
        loop = asyncio.get_running_loop()
        lock = threading.Lock()
        last: Dict[str, Any] = {"at": None, "sent": None, "detail": {}}

        def report(bytes_done: int, total_bytes: Optional[int]) -> None:
            now = self._clock()
            # Only the first report at the total skips the interval; a count
            # that stays past it (a cache that was not empty) is throttled too.
            final = (bool(total_bytes) and bytes_done >= total_bytes
                     and not (last["sent"] and last["sent"][0] >= total_bytes))
            with lock:
                if last["sent"] == (bytes_done, total_bytes):
                    return
                if last["at"] is not None and now - last["at"] < PROGRESS_MIN_INTERVAL_S and not final:
                    return
                last["at"], last["sent"] = now, (bytes_done, total_bytes)
                shown = dict(last["detail"])
            send(bytes_done, total_bytes, shown)

        def detail(bytes_done: int, total_bytes: Optional[int], **what: Any) -> None:
            """What the download is doing (`PROGRESS_DETAIL_KEYS`), sent at once: a new file or stage is
            never held back by the interval. It stays on every report until the next call replaces it."""
            with lock:
                last["detail"] = {k: v for k, v in what.items() if k in PROGRESS_DETAIL_KEYS}
                last["at"], last["sent"] = self._clock(), (bytes_done, total_bytes)
                shown = dict(last["detail"])
            send(bytes_done, total_bytes, shown)

        def send(bytes_done: int, total_bytes: Optional[int], shown: Dict[str, Any]) -> None:
            fut = asyncio.run_coroutine_threadsafe(
                self.emit_progress(model_name, bytes_done, total_bytes, shown), loop
            )
            self._progress_futures.add(fut)
            fut.add_done_callback(self._progress_futures.discard)

        report.detail = detail  # type: ignore[attr-defined]
        flag = self._cancel_flags.get(model_name)
        if flag is not None:
            report.cancelled = flag.is_set  # type: ignore[attr-defined]
        return report

    async def cancel_download(self, model_name: str) -> Dict[str, Any]:
        """Ask the running download of `model_name` to stop at its next chunk; the .part stays for the next
        Download. The outcome arrives as `model_download_failed` with `cancelled: true` when the thread stops.
        Nothing running, or a download that cannot stop (Hugging Face), says so and does nothing."""
        flag = self._cancel_flags.get(model_name)
        if flag is None:
            running = model_name in self._in_flight
            reason = "this download cannot be cancelled" if running else "nothing is downloading under that name"
            return {"status": "success", "cancelled": False, "reason": reason}
        flag.set()
        return {"status": "success", "cancelled": True}

    async def emit_progress(self, model_name: str, bytes_done: int, total_bytes: Optional[int],
                            detail: Optional[Dict[str, Any]] = None) -> None:
        entry = self._status.get(model_name)
        # A late report after completed/failed must not turn the state back.
        if not entry or entry.get("state") != "downloading":
            return
        percent = min(100.0, round(bytes_done * 100 / total_bytes, 1)) if total_bytes else None
        shown = {k: v for k, v in (detail or {}).items() if k in PROGRESS_DETAIL_KEYS}
        for key in PROGRESS_DETAIL_KEYS:
            entry.pop(key, None)
        entry.update(bytes_done=bytes_done, total_bytes=total_bytes, progress_percent=percent, **shown)
        try:
            await self.local_api.broadcast_event("model_download_progress", {
                "model_name": model_name,
                "bytes_done": bytes_done,
                "total_bytes": total_bytes,
                "progress_percent": percent,
                **shown,
            })
        except Exception:
            logger.debug("broadcast_event(model_download_progress) failed", exc_info=True)

    @contextlib.asynccontextmanager
    async def hf_progress(self, model_name: str):
        """Report a Hugging Face download's progress while the block runs.

        huggingface_hub 0.36 gives no public per-byte hook into a
        `from_pretrained` or `SentenceTransformer` fetch (`snapshot_download`'s
        `tqdm_class` counts files, the byte bars are built privately), so this
        reads the repo's cache folder, where the partial file grows, every
        PROGRESS_MIN_INTERVAL_S. The total is the size the consent dialog
        showed, None when nobody knows it."""
        total, _source = await asyncio.to_thread(model_size_bytes, model_name)
        folder = os.path.join(hf_cache_path(), "models--" + model_name.replace("/", "--"))
        report = self.progress_reporter(model_name)
        # The folder may already hold other revisions (bge-m3 here: two, 4.6 GB
        # against a 2.3 GB total), so only what grows from now on is progress.
        baseline = await asyncio.to_thread(_hf_repo_bytes, folder)

        async def _poll() -> None:
            while True:
                grown = await asyncio.to_thread(_hf_repo_bytes, folder) - baseline
                report(max(0, grown), total)
                await asyncio.sleep(PROGRESS_MIN_INTERVAL_S)

        task = asyncio.create_task(_poll())
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def download_other(self, model_name: str, provider_alias: Optional[str] = None) -> Dict[str, Any]:
        """Run a non-Hugging-Face download in a thread, with the same
        started/completed/failed events the model executors send. The alias the
        dialog carried, else the one that asked, chooses what a per-alias download
        fetches (Strata's engine backend)."""
        other = _OTHER_DOWNLOADS[model_name]
        # The sizes the owner was shown: a second size_bytes() can be a network
        # read (camoufox's sets its offline-retry timer). Free space is read anew.
        asked = self._last_required_payload.get(model_name)
        alias = provider_alias or (asked or {}).get("provider_alias")
        config = self._download_config(model_name, alias)
        if asked is not None and asked.get("provider_alias") == alias:
            size, installed = asked.get("size_bytes"), asked.get("installed_bytes")
            size_min, installed_min = asked.get("size_bytes_min"), asked.get("installed_bytes_min")
            free = await asyncio.to_thread(_free_bytes, _for_alias(other.location, config))
            if getattr(other, "missing_files", None) is not None or getattr(other, "CANCELLABLE", False):
                # A module that keeps a .part reads its size from the folder (no network), and the .part has
                # grown, or been left, since the ask: the free space is read now, so is what is still to fetch.
                size = await asyncio.to_thread(_for_alias, other.size_bytes, config)
        else:
            try:
                size, installed, (size_min, installed_min), free = await asyncio.to_thread(
                    lambda: (_for_alias(other.size_bytes, config), _stated_installed_bytes(other, config),
                             _stated_minima(other, config), _free_bytes(_for_alias(other.location, config)))
                )
            except ValueError as e:
                await self._refuse_alias(model_name, str(e))
                return {"status": "error", "error": str(e)}
        # A range is refused only when even its smallest variant cannot fit; the
        # install checks again once the updater names the exact one.
        if size_min:
            size, installed = size_min, installed_min
        if _short_of_space(size, installed, free):
            error = (
                f"not enough free disk space for {model_name}: it needs about "
                f"{_needed_bytes(size, installed) / 1e9:.1f} GB and {free / 1e9:.1f} GB is free "
                f"where it goes ({_for_alias(other.location, config)})"
            )
            logger.warning("Download of %s refused: %s", model_name, error)
            await self.emit_failed(model_name, error, command=getattr(other, "COMMAND", None))
            return {"status": "error", "error": error}
        logger.info("Download of %s confirmed by the owner, starting", model_name)
        cancellable = bool(getattr(other, "CANCELLABLE", False))
        if cancellable:
            self._cancel_flags[model_name] = threading.Event()
        await self.emit_started(model_name, cancellable=cancellable)
        try:
            fetch = functools.partial(other.download, self.progress_reporter(model_name))
            result = await asyncio.to_thread(_for_alias, fetch, config)
        except music_model_fetcher.DownloadCancelled:
            logger.info("Download of %s cancelled by the person; its .part is kept", model_name)
            await self.emit_failed(model_name, CANCELLED_TEXT, cancelled=True)
            return {"status": "success", "cancelled": True, "model_name": model_name}
        except Exception as e:
            logger.error("Download of %s failed: %s", model_name, e, exc_info=True)
            # An optional extra names the terminal command that adds it, for the notice that offers it again.
            await self.emit_failed(model_name, str(e), command=getattr(other, "COMMAND", None))
            return {"status": "error", "error": str(e)}
        finally:
            self._cancel_flags.pop(model_name, None)
        if model_name == strata_model_fetcher.DOWNLOAD_NAME:
            await self.emit_completed(model_name, run_config=result)
        else:
            await self.emit_completed(model_name)
        return {"status": "success", "model_name": model_name}

    async def emit_started(self, model_name: str, cancellable: bool = False) -> None:
        self._set_status(model_name, "downloading", cancellable=cancellable)
        try:
            payload: Dict[str, Any] = {"model_name": model_name}
            if cancellable:
                payload["cancellable"] = True
            await self.local_api.broadcast_event("model_download_started", payload)
        except Exception:
            logger.debug("broadcast_event(model_download_started) failed", exc_info=True)

    async def emit_completed(self, model_name: str, **extra: Any) -> None:
        self._set_status(model_name, "cached")
        try:
            await self.local_api.broadcast_event("model_download_completed", {"model_name": model_name, **extra})
        except Exception:
            logger.debug("broadcast_event(model_download_completed) failed", exc_info=True)

    async def emit_failed(
        self, model_name: str, error: str, *, extra: Optional[str] = None, command: Optional[str] = None,
        cancelled: bool = False,
    ) -> None:
        # `extra` and `command` say "nothing failed, an optional extra is not installed":
        # the UI shows a notice with the command instead of the red error. `command` alone is
        # an optional extra's own install that failed: the notice offers it again.
        # A cancel is no failure: the status goes back to `missing`, so the ask-again notice shows.
        if cancelled:
            self._set_status(model_name, "missing")
        else:
            self._set_status(model_name, "failed", error=error)
        payload: Dict[str, Any] = {"model_name": model_name, "error": error}
        if cancelled:
            payload["cancelled"] = True
        if extra is not None:
            payload["extra"] = extra
        if command is not None:
            payload["command"] = command
        try:
            await self.local_api.broadcast_event("model_download_failed", payload)
        except Exception:
            logger.debug("broadcast_event(model_download_failed) failed", exc_info=True)

    async def download_embedding_model(self, model_name: Optional[str] = None) -> Dict[str, Any]:
        """Mirrors voice_service.download_whisper_model: download in a thread.
        The live provider keeps its instance and loads on its next call — a
        reset would leave agents holding the old one and load the model twice."""
        from .dpc_agent.memory import DEFAULT_EMBEDDING_MODEL

        model_name = model_name or DEFAULT_EMBEDDING_MODEL
        await self.emit_started(model_name)

        def _download():
            os.environ.setdefault("DISABLE_SAFETENSORS_CONVERSION", "true")
            package = self._missing_package(model_name)
            if package is not None:
                raise ImportError(f"{model_name} {_VOICE_MEMORY_MISSING} ({package})")
            from huggingface_hub import snapshot_download
            cache_dir = hf_cache_path()
            os.makedirs(cache_dir, exist_ok=True)
            # Fetch model files only — never instantiate SentenceTransformer or
            # allocate weights into RAM/VRAM just to populate the cache (ADR-055 S0.3).
            snapshot_download(
                repo_id=model_name,
                cache_dir=cache_dir,
                local_files_only=False,
                ignore_patterns=list(_HF_EMBEDDING_IGNORE_PATTERNS),
            )

        try:
            async with self.hf_progress(model_name):
                await asyncio.to_thread(_download)
        except Exception as e:
            logger.error("Embedding model download failed: %s", e, exc_info=True)
            await self.emit_failed(model_name, str(e))
            return {"status": "error", "error": str(e)}

        await self.emit_completed(model_name)
        return {"status": "success", "model_name": model_name}

    async def download_gliner_model(self, model_name: Optional[str] = None) -> Dict[str, Any]:
        """Fetch GLiNER model files (and backbone tokenizer/config) without loading weights into RAM."""
        from .dpc_agent.knowledge_graph import GLINER_MODEL_NAME

        model_name = model_name or GLINER_MODEL_NAME
        await self.emit_started(model_name)

        def _download():
            missing_error = self._missing_package_error(model_name)
            if missing_error is not None:
                raise ImportError(missing_error)
            import json
            from huggingface_hub import snapshot_download

            cache_dir = hf_cache_path()
            os.makedirs(cache_dir, exist_ok=True)
            local_dir = snapshot_download(
                repo_id=model_name,
                cache_dir=cache_dir,
                local_files_only=False,
                ignore_patterns=list(_HF_GLINER_IGNORE_PATTERNS),
            )
            if local_dir and os.path.isdir(local_dir):
                has_weights = any(
                    fname.endswith((".safetensors", ".bin"))
                    for fname in os.listdir(local_dir)
                )
                if not has_weights:
                    local_dir = snapshot_download(
                        repo_id=model_name,
                        cache_dir=cache_dir,
                        local_files_only=False,
                        ignore_patterns=[
                            p for p in _HF_GLINER_IGNORE_PATTERNS if p != "pytorch_model.bin"
                        ],
                    )
                gliner_cfg_path = os.path.join(local_dir, "gliner_config.json")
                has_tokenizer = os.path.isfile(os.path.join(local_dir, "tokenizer_config.json"))
                if os.path.isfile(gliner_cfg_path) and not has_tokenizer:
                    with open(gliner_cfg_path, encoding="utf-8") as fh:
                        backbone = (json.load(fh) or {}).get("model_name")
                    if isinstance(backbone, str) and backbone and not os.path.exists(backbone):
                        snapshot_download(
                            repo_id=backbone,
                            cache_dir=cache_dir,
                            local_files_only=False,
                            allow_patterns=list(_HF_TOKENIZER_CONFIG_PATTERNS),
                        )

        try:
            async with self.hf_progress(model_name):
                await asyncio.to_thread(_download)
        except Exception as e:
            logger.error("GLiNER model download failed: %s", e, exc_info=True)
            await self.emit_failed(model_name, str(e))
            return {"status": "error", "error": str(e)}

        await self.emit_completed(model_name)
        return {"status": "success", "model_name": model_name}

    async def download_model(self, model_name: str, provider_alias: Optional[str] = None) -> Dict[str, Any]:
        """Dispatch: a named Whisper provider downloads through itself,
        anything else goes through the embedding executor.

        Refuses first, before any network call, for a name that is not on the
        allow-list (finding A, 2026-09-24): this method used to fall through to
        `download_embedding_model` for any name at all, which made it a
        SentenceTransformer fetch of any HF repo id a caller could send over
        the local API.
        """
        if model_name not in self._allowed_model_names():
            logger.warning("download_model refused: %r is not an allowed model", model_name)
            return {"status": "error", "error": f"model '{model_name}' is not one this app downloads"}

        if not self.claim(model_name):
            return self.already_downloading(model_name)
        try:
            return await self._download_model(model_name, provider_alias)
        finally:
            self.release(model_name)

    def claim(self, model_name: str) -> bool:
        """Mark `model_name` as downloading; False when it already is. Every
        door that downloads — `download_model` and the older
        `download_whisper_model` — goes through here, so one name is fetched
        once at a time whichever command the UI sent."""
        if model_name in self._in_flight:
            logger.info("Download of %s is already running, not starting a second", model_name)
            return False
        self._in_flight.add(model_name)
        return True

    def release(self, model_name: str) -> None:
        self._in_flight.discard(model_name)

    @staticmethod
    def already_downloading(model_name: str) -> Dict[str, Any]:
        return {"status": "error", "error": f"'{model_name}' is already being downloaded"}

    async def _download_model(self, model_name: str, provider_alias: Optional[str]) -> Dict[str, Any]:
        if model_name in _OTHER_DOWNLOADS:
            return await self.download_other(model_name, provider_alias)

        from .dpc_agent.knowledge_graph import GLINER_MODEL_NAME
        if model_name == GLINER_MODEL_NAME or model_name in _GRAPH_NER_PACKAGE:
            return await self.download_gliner_model(model_name)

        target_provider = None
        if provider_alias and self.llm_manager and provider_alias in self.llm_manager.providers:
            target_provider = self.llm_manager.providers[provider_alias]
        elif self.llm_manager:
            for p in self.llm_manager.providers.values():
                if p.config.get("type") == "local_whisper" and p.config.get("model") == model_name:
                    target_provider = p
                    break

        if target_provider is not None and target_provider.config.get("type") == "local_whisper":
            if not hasattr(target_provider, "download_model_async"):
                return {"status": "error", "error": f"Provider '{target_provider.alias}' doesn't support model download"}
            await self.emit_started(model_name)
            async with self.hf_progress(model_name):
                result = await target_provider.download_model_async()
            if result.get("success"):
                await self.emit_completed(model_name)
                return {"status": "success", "model_name": model_name}
            await self.emit_failed(model_name, result.get("message", "download failed"))
            return {"status": "error", "error": result.get("message")}

        return await self.download_embedding_model(model_name)
