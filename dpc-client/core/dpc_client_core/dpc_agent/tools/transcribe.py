"""
DPC Agent — Audio transcription tool.

Exposes the local Whisper provider (providers/whisper_provider.py) as an
agent tool so agents can transcribe arbitrary audio files on disk. The
voice-message and Telegram paths already use the same provider; this is
the "agent transcribes a file it found" surface.

Path access reuses the file-tool gates: relative → agent sandbox,
absolute → firewall extended-path check.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any, List, Optional

from ...managers import llama_server_supervisor as _sup
from ...providers.whisper_provider import card_ask, card_wait_words, is_cpu_twin, transcribe_with_route
from .core import _resolve_file_path
from .registry import ToolEntry, ToolContext

log = logging.getLogger(__name__)

_WHISPER_PROVIDER_TYPE = "local_whisper"
_PREVIEW_CHARS = 300
_FORMATS = ("txt", "srt", "json")
_FORMAT_SUFFIX = {"txt": ".txt", "srt": ".srt", "json": ".json"}
# The tool's own timeout, also the caller's deadline its wait for the card keeps under (ADR-052 L4).
_TOOL_TIMEOUT_S = 1800
# `queue_wait_s`'s default, for a context with no Settings to ask (the seed table's is the same 600).
_DEFAULT_QUEUE_WAIT_S = 600.0


def _turn_holds_wait_left() -> Optional[float]:
    """Seconds left of the turn hold's deadline (its acceptance plus its wait, the card queue's
    clock), or None outside a turn: an agent's tool waits no longer than its turn would (L4)."""
    hold = _sup.current_card_hold()
    if hold is None or not getattr(hold, "live", False):
        return None
    try:
        return max(0.0, float(hold.accepted_at) + float(hold.wait_s) - _sup._swap_clock())
    except (AttributeError, TypeError, ValueError):
        return None


def _card_wait_bound_s(ctx: ToolContext) -> float:
    """What the tool's wait for the card is bounded by (ADR-052 L4, Mike 2026-11-23): the turn
    hold's time left when there is one, never more than `[local_transcription] queue_wait_s`
    (600 by default); outside a turn, `queue_wait_s` alone. The smaller wins."""
    settings = getattr(getattr(ctx, "dpc_service", None), "settings", None)
    getter = getattr(settings, "get_local_transcription_queue_wait_s", None)
    try:
        cap = float(getter()) if callable(getter) else _DEFAULT_QUEUE_WAIT_S
    except (TypeError, ValueError):
        cap = _DEFAULT_QUEUE_WAIT_S
    held = _turn_holds_wait_left()
    return cap if held is None else min(cap, held)


def _whisper_providers(ctx: ToolContext) -> dict:
    dpc_service = getattr(ctx, "dpc_service", None)
    llm_manager = getattr(dpc_service, "llm_manager", None) if dpc_service else None
    providers = getattr(llm_manager, "providers", None) or {}
    return {
        alias: p
        for alias, p in providers.items()
        # A GPU alias's CPU twin is reached through its GPU alias (ADR-052 L12), never picked here.
        if getattr(p, "config", {}).get("type") == _WHISPER_PROVIDER_TYPE and not is_cpu_twin(p)
    }


def _pick_provider(ctx: ToolContext, model: Optional[str]) -> tuple[Optional[Any], Optional[str]]:
    candidates = _whisper_providers(ctx)
    if not candidates:
        return None, (
            "No local Whisper provider configured. Add a provider with "
            'type "local_whisper" in ~/.dpc/providers.json.'
        )
    if not model:
        # The agent's own Voice model (Agent Configuration, follow-up 13) when it
        # is one of the Whisper providers here; else the first one.
        own = getattr(getattr(ctx, "_agent", None), "voice_provider_alias", None)
        alias = own if own in candidates else sorted(candidates)[0]
        return candidates[alias], None

    for alias in sorted(candidates):
        provider = candidates[alias]
        if model in (alias, getattr(provider, "model_name", "")):
            return provider, None

    available = ", ".join(
        f"{alias} ({getattr(p, 'model_name', '?')})" for alias, p in sorted(candidates.items())
    )
    return None, f"No Whisper provider matches '{model}'. Available: {available}"


def _output_target(
    ctx: ToolContext,
    audio_path: Path,
    output_path: Optional[str],
    fmt: str = "txt",
) -> Path:
    if output_path:
        target = _resolve_file_path(ctx, output_path, require_write=True)
    else:
        suffix = _FORMAT_SUFFIX.get(fmt, ".txt")
        target = ctx.repo_path(f"transcripts/{audio_path.stem}{suffix}")
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


def _srt_time(seconds: float) -> str:
    """Format seconds as the SubRip stamp HH:MM:SS,mmm."""
    if seconds < 0:
        seconds = 0.0
    total_ms = int(round(seconds * 1000))
    hours, rest = divmod(total_ms, 3600_000)
    minutes, rest = divmod(rest, 60_000)
    secs, millis = divmod(rest, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def _render_srt(segments: List[dict], text: str, duration: float) -> str:
    """Render segments as SubRip. No segments — one cue holding the whole text."""
    cues = segments or [{"start": 0.0, "end": duration or 0.0, "text": text.strip()}]
    blocks = []
    for index, cue in enumerate(cues, start=1):
        start = _srt_time(float(cue.get("start", 0.0) or 0.0))
        end = _srt_time(float(cue.get("end", 0.0) or 0.0))
        cue_text = (cue.get("text") or "").strip()
        blocks.append(f"{index}\n{start} --> {end}\n{cue_text}\n")
    return "\n".join(blocks)


def _normalise_segments(raw: Any) -> List[dict]:
    """Keep only well-formed {start, end, text} segments from a provider result."""
    segments: List[dict] = []
    if not raw:
        return segments
    for item in raw:
        if not isinstance(item, dict):
            continue
        item_text = (item.get("text") or "").strip()
        if not item_text:
            continue
        segments.append({
            "start": float(item.get("start") or 0.0),
            "end": float(item.get("end") or 0.0),
            "text": item_text,
        })
    return segments


async def _offer_the_download(ctx: ToolContext, provider: Any, missing: Any) -> None:
    """The app's download dialog for what local Whisper lacks, as a voice message opens it; never raises."""
    downloads = getattr(getattr(ctx, "dpc_service", None), "model_download_service", None)
    if downloads is None:
        return
    try:
        await downloads.maybe_emit_required(
            missing.model_name, revision=missing.revision, purpose="Voice transcription",
            consequence_if_declined="Audio files will not be transcribed.",
            provider_alias=getattr(provider, "alias", None))
    except Exception:
        log.warning("Offering the download of %s failed", missing.model_name, exc_info=True)


async def transcribe_audio_file(
    ctx: ToolContext,
    audio_path: str,
    model: Optional[str] = None,
    language: Optional[str] = None,
    output_path: Optional[str] = None,
    format: str = "txt",
) -> str:
    """
    Transcribe an audio file with the local Whisper model.

    Writes the transcript to a .txt file and returns its path plus metadata.
    The text is not returned inline — a 30-minute recording is ~18 KB.

    Args:
        ctx: Tool context
        audio_path: Relative (sandbox) or absolute (firewall-checked) path
        model: Provider alias or model name. Default: first configured
               local_whisper provider.
        language: ISO code (e.g. "ru", "en"). Default: provider config,
                  usually auto-detect.
        output_path: Where to write the transcript. Default:
                     transcripts/<name>.<format> in the agent sandbox.
        format: "txt" (default, plain text), "srt" (SubRip cues built from the
                Whisper segment timestamps) or "json" (text plus segments).

    Returns:
        JSON string with output_path, language, duration_seconds, chars,
        format, segments (count) and preview
    """
    fmt = (format or "txt").lower()
    if fmt not in _FORMATS:
        return f"⚠️ Unknown format '{format}'. Use one of: {', '.join(_FORMATS)}."

    try:
        source = _resolve_file_path(ctx, audio_path, require_write=False)
    except PermissionError as e:
        return f"⚠️ Access denied: {e}"

    if not source.exists():
        from .core import chat_file_hint
        return f"⚠️ File not found: {audio_path}{chat_file_hint(audio_path)}"
    if not source.is_file():
        return f"⚠️ Not a file: {audio_path}"

    provider, error = _pick_provider(ctx, model)
    if provider is None:
        return f"⚠️ {error}"

    ctx.emit_progress(f"Transcribing {source.name}...")

    ask = await asyncio.to_thread(card_ask, provider, "agent tool", str(source),
                                  bound_s=_card_wait_bound_s(ctx), caller_left_s=_TOOL_TIMEOUT_S)
    # ADR-052 3.1: a wait for the card is told through the tool's progress.
    ask["on_wait"] = lambda estimate: ctx.emit_progress(f"Waiting for the card: {card_wait_words(estimate)}")
    try:
        result = await transcribe_with_route(provider, str(source),
                                             **({"language": language} if language else {}), **ask)
    except Exception as e:
        log.error("Transcription failed for %s: %s", source, e, exc_info=True)
        from ...providers.base import ModelNotCachedError
        if isinstance(e, ModelNotCachedError) or isinstance(e.__cause__, ModelNotCachedError):
            missing = e if isinstance(e, ModelNotCachedError) else e.__cause__
            await _offer_the_download(ctx, provider, missing)
            return (f"⚠️ Transcription failed: {getattr(missing, 'display_name', None) or missing.model_name} is not "
                    "downloaded yet. The person can confirm the download in the D-PC Messenger app.")
        return f"⚠️ Transcription failed: {e}"

    text = (result or {}).get("text", "") or ""
    if not text.strip():
        return "⚠️ Transcription produced no text — the file may contain no speech."

    segments = _normalise_segments((result or {}).get("segments"))
    duration = round((result or {}).get("duration", 0) or 0, 1)

    if fmt == "srt":
        payload = _render_srt(segments, text, duration)
    elif fmt == "json":
        payload = json.dumps({
            "text": text,
            "language": result.get("language", "unknown"),
            "duration_seconds": duration,
            "model": result.get("model") or getattr(provider, "model_name", "unknown"),
            "segments": segments,
        }, ensure_ascii=False, indent=2)
    else:
        payload = text

    try:
        target = _output_target(ctx, source, output_path, fmt)
        target.write_text(payload, encoding="utf-8")
    except PermissionError as e:
        return f"⚠️ Access denied writing transcript: {e}"
    except OSError as e:
        return f"⚠️ Failed to write transcript: {e}"

    return json.dumps({
        "output_path": str(target),
        "language": result.get("language", "unknown"),
        "duration_seconds": duration,
        "chars": len(text),
        "format": fmt,
        "segments": len(segments),
        "model": result.get("model") or getattr(provider, "model_name", "unknown"),
        "preview": text[:_PREVIEW_CHARS],
    }, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Tool Registry Export
# ---------------------------------------------------------------------------

def get_tools() -> List[ToolEntry]:
    """Export transcription tools for registry."""
    return [
        ToolEntry(
            name="transcribe_audio_file",
            schema={
                "name": "transcribe_audio_file",
                "description": (
                    "Transcribe an audio file (wav/mp3/ogg/webm/mp4/opus) to text "
                    "using the local Whisper large-v3-turbo (on audio.cpp). Runs offline, no API "
                    "cost. Writes the transcript to a .txt file and returns its path "
                    "plus a short preview — the full text is NOT returned inline "
                    "(a 30-minute recording is ~18 KB). Pass format='srt' or "
                    "format='json' to keep the per-segment timestamps instead of "
                    "plain text. Read the returned path with "
                    "read_file to work with the text. "
                    "Note: on non-speech stretches (pauses, silence, applause) Whisper "
                    "hallucinates filler — subtitle credits ('Субтитры создавал …') and "
                    "repeated 'АПЛОДИСМЕНТЫ'. Measured on a 30-min recording: 3 such "
                    "blocks, all mid-file at conversational pauses, not at the edges. "
                    "Treat these as artifacts, not content, wherever they appear."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "audio_path": {
                            "type": "string",
                            "description": (
                                "Path to the audio file. Relative paths resolve to the "
                                "agent sandbox; absolute paths require extended-path "
                                "read access in the firewall."
                            ),
                        },
                        "model": {
                            "type": "string",
                            "description": (
                                "Provider alias or model name to use. Defaults to the "
                                "first configured local Whisper provider."
                            ),
                        },
                        "language": {
                            "type": "string",
                            "description": (
                                "ISO language code such as 'ru' or 'en'. Omit to use "
                                "the provider default (usually auto-detect)."
                            ),
                        },
                        "output_path": {
                            "type": "string",
                            "description": (
                                "Where to write the transcript. Defaults to "
                                "transcripts/<name>.<format> in the agent sandbox. An "
                                "absolute path requires extended-path write access."
                            ),
                        },
                        "format": {
                            "type": "string",
                            "enum": ["txt", "srt", "json"],
                            "description": (
                                "Output format. 'txt' (default) writes plain text; "
                                "'srt' writes SubRip cues from the Whisper segment "
                                "timestamps; 'json' writes text, language, duration "
                                "and the segment list. When the provider returns no "
                                "segments, 'srt' falls back to one cue covering the "
                                "whole recording."
                            ),
                        },
                    },
                    "required": ["audio_path"]
                }
            },
            handler=transcribe_audio_file,
            timeout_sec=_TOOL_TIMEOUT_S,
            default_enabled=False,
        ),
    ]


# ADR-053 (Mike's answer to Q3, #138): transcribe_audio_file spends the GPU card, so it asks
# the owner when someone else asked for the turn, and the card states the cost.
def _transcribe_approval(ctx: ToolContext, args: dict):
    from ..owner_approval import Ask, GPU_CARD_COST_LINE, clip
    return Ask(clip(f"transcribe the audio file {args.get('audio_path') or '(none named)'}"),
               cost=GPU_CARD_COST_LINE)


_get_transcribe_tools_unflagged = get_tools


def get_tools() -> List[ToolEntry]:  # noqa: F811
    from .registry import mark_owner_approval
    return mark_owner_approval(_get_transcribe_tools_unflagged(),
                               {"transcribe_audio_file": _transcribe_approval})
