"""
DPC Agent — Image description tool (pull-based vision).

Lets an agent "look at" an image file on disk on demand — the pull-side
counterpart to a human pasting a screenshot into chat (push, wired via
send_group_image). Mirrors the transcribe_audio tool: reuses the file-access
gates and the configured vision provider (LLMManager.query with images=...).

Use cases: an agent inspects its own output — a rendered ComfyUI preview, an
exported chart, a rasterized SVG, a screenshot — and reasons over what it
actually sees ("does this icon match the prompt?", "what's the error here?").

Path access reuses the file-tool gates: relative → agent sandbox,
absolute → firewall extended-path check.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import mimetypes
from pathlib import Path
from typing import List, Optional

from ...managers.llama_server_supervisor import (
    a_card_borrow,
    current_card_hold,
    description_key,
    keep_turn_description,
    turn_description,
    waiting_for_the_card_at_most,
)
from .core import _resolve_file_path, shown_path as _shown_path
from .registry import ToolEntry, ToolContext

log = logging.getLogger(__name__)

# The most bytes describe_image reads from disk and sends to the provider. It does
# NOT guard decode memory (a 60 MP JPEG can weigh ~1 MB): that is guarded by pixels
# in utils/image_utils.py (MAX_DECODE_PIXELS).
_MAX_READ_AND_SEND_MB = 20
_MAX_BATCH_IMAGES = 20
_TOOL_TIMEOUT_S = 300
_SUPPORTED_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}


def _resolve_vision_alias(ctx: ToolContext, llm_manager) -> Optional[str]:
    """Which provider gets the picture when the caller named no model.

    Mike's rule, 2026-09-18: if the model the agent runs can see, the image goes
    to it; otherwise to the global vision_provider. None means "global".
    A remote agent (compute_host or a dpc_agent peer) also returns None — this
    tool reads a local file and calls locally, and a peer's alias is not in the
    local registry.
    """
    adapter = getattr(getattr(ctx, "_agent", None), "llm", None)
    if adapter is None:
        return None

    dpc_agent_provider = getattr(llm_manager, "providers", {}).get("dpc_agent")
    if getattr(adapter, "_compute_host", None) or (
        dpc_agent_provider is not None and getattr(dpc_agent_provider, "peer_id", None)
    ):
        log.info("describe_image: agent runs on a remote peer, using the global vision provider")
        return None

    try:
        alias = adapter._get_agent_provider_alias()
        provider = llm_manager.providers.get(alias) if alias else None
        can_see = bool(provider and hasattr(provider, "supports_vision") and provider.supports_vision())
    except Exception as e:
        log.warning("describe_image: cannot read the agent's provider (%s); using the global one", e)
        return None

    if can_see:
        log.info("describe_image: agent provider '%s' supports vision, sending the image to it", alias)
        return alias
    log.info(
        "describe_image: agent provider '%s' has no vision, using the global vision provider",
        alias or "(none)",
    )
    return None


def _guess_mime(path: Path) -> str:
    mime, _ = mimetypes.guess_type(str(path))
    if mime and mime.startswith("image/"):
        return mime
    return {
        ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp",
    }.get(path.suffix.lower(), "image/png")


def _turn_stopped(ctx: ToolContext) -> bool:
    """Whether the user pressed Stop/Kill on this turn or a Stop pulled the hold from the queue."""
    hold = current_card_hold()
    if hold is not None and hold.taken_out:
        return True
    for name in ("turn_stop_event", "turn_kill_event"):
        event = getattr(ctx, name, None)
        try:
            if event is not None and event.is_set():
                return True
        except Exception:
            continue
    return False


def _build_vision_prompt(question: Optional[str]) -> str:
    if question and question.strip():
        return (
            "Look at this image and answer the question precisely, grounding your "
            f"answer in what is actually visible.\n\nQuestion: {question.strip()}"
        )
    return (
        "Analyze this image in detail. Provide a comprehensive description:\n"
        "- What objects, text, or UI elements are visible\n"
        "- Any error messages or important text\n"
        "- Layout and structure if it's a screenshot\n"
        "- Any other relevant details for understanding the image"
    )


def _prepare_image(ctx: ToolContext, raw_path: str):
    """Validate, resolve, and base64-encode an image file without touching the GPU.

    Blocking (a stat, a read of up to 20 MB and its base64): callers on the event
    loop run it through `asyncio.to_thread`."""
    try:
        source = _resolve_file_path(ctx, raw_path, require_write=False)
    except PermissionError as e:
        return None, None, None, f"⚠️ Access denied: {e}"

    if not source.exists():
        from .core import chat_file_hint
        return None, None, None, f"⚠️ File not found: {raw_path}{chat_file_hint(raw_path)}"
    if not source.is_file():
        return None, None, None, f"⚠️ Not a file: {raw_path}"
    if source.suffix.lower() not in _SUPPORTED_EXT:
        return (
            None,
            None,
            None,
            f"⚠️ Unsupported image type '{source.suffix}'. Supported: {', '.join(sorted(_SUPPORTED_EXT))}",
        )

    size_mb = source.stat().st_size / (1024 * 1024)
    if size_mb > _MAX_READ_AND_SEND_MB:
        return None, None, None, f"⚠️ Image too large ({size_mb:.1f} MB > {_MAX_READ_AND_SEND_MB} MB)."

    try:
        image_b64 = base64.b64encode(source.read_bytes()).decode("ascii")
    except OSError as e:
        return None, None, None, f"⚠️ Failed to read image: {e}"

    return source, image_b64, _guess_mime(source), None


async def _query_one_prepared(
    llm_manager,
    alias: Optional[str],
    source: Path,
    image_b64: str,
    mime_type: str,
    question: Optional[str],
    prompt: str,
    *,
    with_borrow: bool,
    shown: Optional[str] = None,
) -> str:
    """Query `llm_manager` (or return turn-cached result) for one prepared image."""
    images = [{"base64": image_b64, "mime_type": mime_type}]
    # A sha256 over the whole base64 (up to ~27 MB): off the event loop.
    key = await asyncio.to_thread(
        description_key, images, "describe_image", alias, str(source), prompt
    )
    kept = turn_description(key)
    if kept is not None:
        log.info("describe_image: %s already answered in this turn", source)
        return kept

    try:
        if with_borrow:
            with a_card_borrow(), waiting_for_the_card_at_most(_TOOL_TIMEOUT_S, "the tool's own timeout"):
                meta = await llm_manager.query(
                    prompt=prompt,
                    provider_alias=alias,
                    images=images,
                    return_metadata=True,
                )
        else:
            meta = await llm_manager.query(
                prompt=prompt,
                provider_alias=alias,
                images=images,
                return_metadata=True,
            )
    except Exception as e:
        log.error("describe_image failed for %s: %s", source, e, exc_info=True)
        failed = f"⚠️ Vision query failed: {e}"
        keep_turn_description(key, failed, failure=e)
        return failed

    if isinstance(meta, dict):
        description = meta.get("response", "") or ""
        used_model = meta.get("model", "unknown")
    else:
        description = str(meta)
        used_model = "unknown"

    if not description.strip():
        nothing = "⚠️ Vision model returned no description."
        keep_turn_description(key, nothing)
        return nothing

    answer = {
        "image_path": shown or str(source),
        "model": used_model,
        "question": question or None,
        "description": description,
    }
    image_notes = meta.get("image_notes") if isinstance(meta, dict) else None
    if image_notes:
        # What was done to the picture before the model saw it: the answer is
        # about that picture, not about the file on disk.
        answer["image_notes"] = [str(n) for n in image_notes]
    described = json.dumps(answer, ensure_ascii=False)
    keep_turn_description(key, described)
    return described


async def describe_image(
    ctx: ToolContext,
    image_path: Optional[str] = None,
    question: Optional[str] = None,
    model: Optional[str] = None,
    image_paths: Optional[List[str]] = None,
) -> str:
    """
    Look at one or more images and return descriptions, or answer a question about them.

    Runs the configured local vision model over the image(s) (offline, GPU, no
    API cost) and returns the result inline. Pass `image_paths` when inspecting
    several images so all of them run in a single GPU swap.

    Args:
        ctx: Tool context
        image_path: Relative (sandbox) or absolute (firewall-checked) path
        question: Optional specific question. Omit for a full description.
        model: Vision provider alias. Default: the agent's own model if it
            supports vision, else the global vision provider.
        image_paths: List of paths to describe in one GPU borrow (at most 20).

    Returns:
        JSON string with description(s)
    """
    if image_path is not None and image_paths is not None:
        return "⚠️ describe_image: give either image_path or image_paths, not both."

    dpc_service = getattr(ctx, "dpc_service", None)
    llm_manager = getattr(dpc_service, "llm_manager", None) if dpc_service else None
    if llm_manager is None:
        return "⚠️ Vision unavailable: no LLM manager in this context."

    prompt = _build_vision_prompt(question)
    # An explicit `model` is the caller's override; without one, 2026-09-18's rule applies.
    alias = model if model else _resolve_vision_alias(ctx, llm_manager)

    if image_paths is None:
        if not isinstance(image_path, str) or not image_path.strip():
            return "⚠️ describe_image: give image_path or image_paths."
        source, image_b64, mime_type, err = await asyncio.to_thread(_prepare_image, ctx, image_path)
        if err:
            return err
        ctx.emit_progress(f"Looking at {source.name}...")
        return await _query_one_prepared(
            llm_manager, alias, source, image_b64, mime_type, question, prompt, with_borrow=True,
            shown=_shown_path(ctx, image_path, source),
        )

    if not isinstance(image_paths, list) or not image_paths:
        return "⚠️ describe_image: image_paths must be a non-empty list of paths."
    if len(image_paths) > _MAX_BATCH_IMAGES:
        return f"⚠️ describe_image: at most {_MAX_BATCH_IMAGES} images can be described in one call (got {len(image_paths)})."
    cleaned_paths: List[str] = []
    for raw in image_paths:
        if not isinstance(raw, str) or not raw.strip():
            return "⚠️ describe_image: every entry in image_paths must be a non-empty string."
        cleaned_paths.append(raw)

    prepared: List[tuple] = []
    valid_indices: List[int] = []
    for i, raw in enumerate(cleaned_paths):
        source, image_b64, mime_type, err = await asyncio.to_thread(_prepare_image, ctx, raw)
        prepared.append((raw, source, image_b64, mime_type, err))
        if err is None:
            valid_indices.append(i)

    outcomes: List[Optional[dict]] = [None] * len(cleaned_paths)
    for i, (raw, _s, _b, _m, err) in enumerate(prepared):
        if err is not None:
            outcomes[i] = {"image_path": raw, "error": err}

    stopped = False
    skipped = 0
    total_valid = len(valid_indices)
    if valid_indices:
        with a_card_borrow(), waiting_for_the_card_at_most(_TOOL_TIMEOUT_S, "the tool's own timeout"):
            for pos, i in enumerate(valid_indices, 1):
                if _turn_stopped(ctx):
                    stopped = True
                    skipped = total_valid - pos + 1
                    break
                raw, source, image_b64, mime_type, _err = prepared[i]
                ctx.emit_progress(f"Looking at {source.name} ({pos}/{total_valid})...")
                shown = _shown_path(ctx, raw, source)
                text = await _query_one_prepared(
                    llm_manager, alias, source, image_b64, mime_type, question, prompt, with_borrow=False,
                    shown=shown,
                )
                if text.startswith("⚠️ "):
                    outcomes[i] = {"image_path": shown, "error": text}
                else:
                    outcomes[i] = json.loads(text)
                if pos < total_valid and _turn_stopped(ctx):
                    stopped = True
                    skipped = total_valid - pos
                    break

    results = [item for item in outcomes if item is not None]
    payload: dict = {"results": results}
    if stopped:
        payload["stopped"] = True
        payload["skipped"] = skipped
    return json.dumps(payload, ensure_ascii=False)


# ---------------------------------------------------------------------------
# Tool Registry Export
# ---------------------------------------------------------------------------

def get_tools() -> List[ToolEntry]:
    """Export vision tools for registry."""
    return [
        ToolEntry(
            name="describe_image",
            schema={
                "name": "describe_image",
                "description": (
                    "Look at one or more image files (png/jpg/jpeg/webp/gif/bmp) and get text "
                    "descriptions, or answer a specific question about them, using the local "
                    "vision model (offline, GPU, no API cost). Prefer passing `image_paths` when "
                    "inspecting multiple images so all of them run in a single GPU swap. Use this "
                    "to inspect your own output — rendered ComfyUI previews, exported charts, "
                    "rasterized SVGs, screenshots — and reason over what is actually visible."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "image_path": {
                            "type": "string",
                            "description": (
                                "Path to a single image. Relative paths resolve to the agent "
                                "sandbox, except a `conversations/<chat>/files/...` path from "
                                "an [image: ...] marker, which opens as written; absolute "
                                "paths require extended-path read access in the firewall. "
                                "Give either `image_path` or `image_paths`."
                            ),
                        },
                        "image_paths": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": (
                                "List of image paths to describe in one GPU borrow (at most 20). "
                                "Give either `image_path` or `image_paths`."
                            ),
                        },
                        "question": {
                            "type": "string",
                            "description": (
                                "Optional specific question to answer about the image(s) "
                                "(e.g. 'does this icon match a brain-with-circuits motif?'). "
                                "Omit for a full general description."
                            ),
                        },
                        "model": {
                            "type": "string",
                            "description": (
                                "Optional vision provider alias override. By default the "
                                "image goes to your own model if it supports vision, "
                                "otherwise to the globally configured vision provider."
                            ),
                        },
                    },
                    "required": [],
                },
            },
            handler=describe_image,
            timeout_sec=_TOOL_TIMEOUT_S,
            default_enabled=False,
        ),
    ]


# ADR-053 (Mike's answer to Q3, #138): describe_image spends the GPU card, so it asks the
# owner when someone else asked for the turn, and the card states the cost.
def _describe_image_approval(ctx: ToolContext, args: dict):
    from ..owner_approval import Ask, GPU_CARD_COST_LINE, Refuse, clip
    image_path = args.get("image_path")
    image_paths = args.get("image_paths")
    if image_path is not None and image_paths is not None:
        return Refuse("⚠️ describe_image: give either image_path or image_paths, not both.")
    question = str(args.get("question") or "")
    q_suffix = f", asking: {question}" if question else ""
    if image_paths is not None:
        if not isinstance(image_paths, list) or not image_paths:
            return Refuse("⚠️ describe_image: image_paths must be a non-empty list of paths.")
        if len(image_paths) > _MAX_BATCH_IMAGES:
            return Refuse(
                f"⚠️ describe_image: at most {_MAX_BATCH_IMAGES} images can be described in one call "
                f"(got {len(image_paths)})."
            )
        if any(not isinstance(p, str) or not p.strip() for p in image_paths):
            return Refuse("⚠️ describe_image: every entry in image_paths must be a non-empty string.")
        cleaned = [p.strip() for p in image_paths]
        return Ask(
            clip(f"describe {len(cleaned)} images ({', '.join(cleaned)}){q_suffix}"),
            cost=GPU_CARD_COST_LINE,
        )
    return Ask(
        clip(f"describe the image {image_path or '(none named)'}{q_suffix}"),
        cost=GPU_CARD_COST_LINE,
    )


_get_vision_tools_unflagged = get_tools


def get_tools() -> List[ToolEntry]:  # noqa: F811
    from .registry import mark_owner_approval
    return mark_owner_approval(_get_vision_tools_unflagged(),
                               {"describe_image": _describe_image_approval})
