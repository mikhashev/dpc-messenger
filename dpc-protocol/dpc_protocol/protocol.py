# dpc/dpc/protocol.py

import asyncio
import json
import logging
from typing import Dict, Any, Optional

logger = logging.getLogger(__name__)

def create_hello_message(node_id: str, name: str = None, username: str = None, *,
                         reply_expected: bool = False) -> Dict[str, Any]:
    """Creates a HELLO message with optional display name and username."""
    payload: Dict[str, Any] = {"node_id": node_id, "file_bundles": 1}
    if name:
        payload["name"] = name
    if username:
        payload["username"] = username
    if reply_expected:
        payload["reply_expected"] = True
    return {"command": "HELLO", "payload": payload}

def create_get_context_message() -> Dict[str, Any]:
    return {"command": "GET_CONTEXT"}

def create_context_data_message(context_dict: dict) -> Dict[str, Any]:
    return {"command": "CONTEXT_DATA", "payload": context_dict}

def create_ok_response(message: str) -> Dict[str, Any]:
    return {"status": "OK", "message": message}

def create_error_response(message: str) -> Dict[str, Any]:
    return {"status": "ERROR", "message": message}

def create_send_text_message(text: str) -> Dict[str, Any]:
    """Creates a message for sending text to a peer."""
    # For now, we don't need a chat_id, the P2PManager knows the sender.
    return {"command": "SEND_TEXT", "payload": {"text": text}}

def _image_for_the_wire(img: Dict[str, Any]) -> Dict[str, Any]:
    """One image reduced to the two fields a receiver can act on (§3.4).

    `base64` is required there; without it the receiving provider falls back to
    opening `path`, which is the sender's own filesystem — missing on another
    machine, and on a like one possibly a different file that happens to sit at
    the same place. `path` is documented as the original filename and nothing
    on the far side reads it, so it does not travel and cannot be reached for.

    `mime_type` is required there too, and an absent one is not harmless: a
    receiver defaults it to PNG, so a JPEG would arrive announced as something
    it is not rather than announced as unknown.
    """
    missing = [f for f in ("base64", "mime_type") if not img.get(f)]
    if missing:
        raise ValueError(
            f"image carries no {' and no '.join(missing)}; DPTP 3.4 requires both "
            "for a remote inference request"
        )
    return {"base64": img["base64"], "mime_type": img["mime_type"]}


# --- REMOTE_INFERENCE_RESPONSE refusal codes (DPTP v1.7) ---------------------
#
# One machine-readable word beside the prose `error`, so that a refusal keeps
# its reason across the hop. Without it every host refusal arrives at a guest
# as the same failure, and a guest answering an HTTP client has to call its
# own bad request, a firewall rule and a broken model by one status.
#
# Each word is the one a refusing site already uses on this side of the wire,
# so nothing here is a second vocabulary: `invalid_value`, `model_not_found`
# and `tools_unsupported` are the gateway's own codes, and
# `onward_sharing_refused` is named after the firewall's
# `onward_sharing_refusal`. `insufficient_quota` is the word the gateway
# already refuses a spent vendor ceiling with on its own local route; the peer
# door refuses with the same word, so one ceiling has one name on both doors.
#
# A word is read as an instruction, so the three money-shaped refusals are
# three words: `insufficient_quota` refills at midnight and means «come back
# tomorrow»; `unrated` (the host has no rate for a vendor alias) and
# `misconfigured` (its serving lists cannot be classified) never recover by
# waiting, and a receiver that answered them 429 would set an auto-retrying
# client looping against a state only the host's owner can change.
REFUSAL_IDENTITY_UNPROVED = "identity_unproved"
REFUSAL_NOT_ALLOWED = "not_allowed"
REFUSAL_MODEL_NOT_FOUND = "model_not_found"
REFUSAL_ONWARD_SHARING_REFUSED = "onward_sharing_refused"
REFUSAL_INVALID_VALUE = "invalid_value"
REFUSAL_TOOLS_UNSUPPORTED = "tools_unsupported"
REFUSAL_INSUFFICIENT_QUOTA = "insufficient_quota"
REFUSAL_UNRATED = "unrated"
REFUSAL_MISCONFIGURED = "misconfigured"
# The host's local engine cannot take a peer now (ADR-044 points 4 and 9):
# the card is held by the other local engine, or (Strata) it is not running and
# a peer's request may not start it now, or it is stopping, or it was stopped
# after an engine failure. The word is the gateway's own for
# a listed alias whose provider is not there (`provider_unavailable`, 503).
# Retryable later: the state ends without the guest changing anything, but
# not soon, and not by waiting for it here - no wait of a guest's ends a card
# held by the other engine or a launcher its owner has to reset. Nothing on
# either node retries it by itself.
REFUSAL_PROVIDER_UNAVAILABLE = "provider_unavailable"
# The host's local engine is loading its model (DPTP v1.9, Mike's call
# 2026-10-20), including a start a peer's request has just begun. Its own
# word, not a flavour of `provider_unavailable`, because a code is read as an
# instruction (above) and this one's differs: a load ends by itself, soon, so
# a guest agent asks again every few seconds and tells its person it is
# waiting, where every `provider_unavailable` is told once and not retried.
# 503 at the guest's gateway, like `provider_unavailable`.
REFUSAL_PROVIDER_LOADING = "provider_loading"
# Host free RAM, Windows commit, or primed CPU cores fell below the host owner's
# `[local_engines]` pre-start threshold before loading/starting the engine. Unlike
# `provider_unavailable` / `provider_loading`, this is a host threshold setting
# that retrying will not clear on its own. 503 without `Retry-After` at gateway.
REFUSAL_INSUFFICIENT_HOST_RESOURCES = "insufficient_host_resources"

#: The words a host may send today. A receiver reads it to recognise, never to
#: refuse: a newer host may name a reason this one has no word for, and an
#: unknown code is read exactly like an absent one.
REFUSAL_CODES = frozenset({
    REFUSAL_IDENTITY_UNPROVED,
    REFUSAL_NOT_ALLOWED,
    REFUSAL_MODEL_NOT_FOUND,
    REFUSAL_ONWARD_SHARING_REFUSED,
    REFUSAL_INVALID_VALUE,
    REFUSAL_TOOLS_UNSUPPORTED,
    REFUSAL_INSUFFICIENT_QUOTA,
    REFUSAL_UNRATED,
    REFUSAL_MISCONFIGURED,
    REFUSAL_PROVIDER_UNAVAILABLE,
    REFUSAL_PROVIDER_LOADING,
    REFUSAL_INSUFFICIENT_HOST_RESOURCES,
})


class PeerRefused(RuntimeError):
    """A host refused a REMOTE_INFERENCE_REQUEST: its words, and its code.

    `RuntimeError` on purpose. That is what a refused remote inference has
    raised since before the code existed, and every caller in the tree — the
    gateway's peer route, `RemotePeerProvider`, an agent's round — is written
    against it. A caller that reads `.code` tells the reasons apart; a caller
    that does not keeps the behaviour it had.

    `code` is one word of `REFUSAL_CODES`, or `""` where the host sent none —
    an older host, or a refusal it has no word for. Empty is not a reason: a
    reader that cannot name the cause says so rather than guessing one.
    """

    def __init__(self, message: str, code: str = "", retry_after_sec: Optional[float] = None):
        super().__init__(message)
        self.code = code or ""
        # Carried from the wire's own `retry_after_sec` (v1.8) so a refusal
        # that names a reset time (a spent vendor window, a daily-capacity
        # gate) survives the hop from `PeerRefused` to the guest's own
        # `Retry-After` header, instead of dying at this exception's edge.
        self.retry_after_sec = retry_after_sec


def create_remote_inference_request(
    request_id: str,
    prompt: str,
    model: str = None,
    provider: str = None,
    images: list = None,
    reasoning_effort: str = None,
    messages: list = None,
    system: Any = None,
    tools: list = None,
    stream: bool = False,
    max_tokens: int = None,
) -> Dict[str, Any]:
    """
    Creates a remote inference request message.

    Args:
        request_id: Unique identifier for this request
        prompt: Text prompt for the model
        model: Optional model name to use
        provider: Optional provider alias to use
        images: Optional list of image dicts for vision models (Phase 2: Remote Vision).
                Each is reduced by _image_for_the_wire before it travels; see there
                for what a receiver is given and why a path is not part of it.
        reasoning_effort: How much thinking the caller wants (off/low/medium/high/max).
                A request, not an instruction: the host clamps it downwards to what
                it is willing to spend. Absent means the caller did not choose, and
                the host answers at its own default.
        messages: The conversation un-flattened, Anthropic-shaped (DPTP v1.7).
                `prompt` stays required beside it and carries the same turns
                flattened, so a host that ignores this field still answers.
        system: The system prompt beside `messages`; a string or a block list.
        tools: Anthropic tool definitions `{name, description, input_schema}`.
        stream: Whether to ask for REMOTE_INFERENCE_CHUNK frames; absent and
                False alike mean the whole answer in the response, as before.
        max_tokens: The longest answer the caller wants, in tokens (DPTP v1.14).
                A request, not an instruction, like `reasoning_effort`: the host
                lowers it to the ceiling its alias's menu row states. Absent
                means the host answers at its own ceiling, as before.

    The four v1.7 fields and `max_tokens` ride only when they carry something,
    so a request without them is byte-identical to the prompt-only one.
    """
    payload = {
        "request_id": request_id,
        "prompt": prompt
    }
    if model:
        payload["model"] = model
    if provider:
        payload["provider"] = provider
    if images:
        payload["images"] = [_image_for_the_wire(img) for img in images]
    if reasoning_effort:
        payload["reasoning_effort"] = reasoning_effort
    if messages:
        payload["messages"] = messages
    if system:
        payload["system"] = system
    if tools:
        payload["tools"] = tools
    if stream:
        payload["stream"] = True
    if max_tokens:
        payload["max_tokens"] = max_tokens
    return {"command": "REMOTE_INFERENCE_REQUEST", "payload": payload}


def create_remote_inference_chunk(request_id: str, seq: int, delta: str) -> Dict[str, Any]:
    """One piece of an answer being made, on its way to the caller (DPTP v1.7).

    Transport, not record: no count is born here and no usage row is built from
    these. The REMOTE_INFERENCE_RESPONSE that ends the stream carries the whole
    `response` and all the counts, and the deltas concatenated in `seq` order
    equal that `response`. Sent only for a request that asked `stream: true`,
    and only after the host's gates have passed.
    """
    return {
        "command": "REMOTE_INFERENCE_CHUNK",
        "payload": {"request_id": request_id, "seq": seq, "delta": delta},
    }

def create_remote_inference_response(
    request_id: str,
    response: str = None,
    error: str = None,
    tokens_used: int = None,
    prompt_tokens: int = None,
    response_tokens: int = None,
    model_max_tokens: int = None,
    model: str = None,
    provider: str = None,
    thinking: str = None,
    thinking_tokens: int = None,
    tariff_in: float = None,
    tariff_out: float = None,
    tariff_currency: str = None,
    tariff_at: str = None,
    tariff_amount: float = None,
    billing: str = None,
    output_includes_thinking: str = None,
    thinking_source: str = None,
    served_effort: str = None,
    tool_calls: list = None,
    finish_reason: str = None,
    code: str = None,
    retry_after_sec: float = None,
    speed: dict = None,
    cached_tokens: int = None,
) -> Dict[str, Any]:
    """Creates a remote inference response message with optional token, model, and thinking metadata.

    `code` names why a refusal was refused, one word of `REFUSAL_CODES`
    (DPTP v1.7). It rides on the error form only, beside the prose `error`
    that keeps saying the same thing in the host's own words — the code is
    what a machine reads, the text is what a person reads, and neither
    replaces the other. Absent means the host has no word for this refusal or
    predates the field, and a receiver then knows only that it was refused.

    `served_effort` is the effort word the host ran at after clamping the
    request's `reasoning_effort` (DPTP v1.7); absent means no effort control
    was applied, which is not `off`. Never on an error.

    The tariff group — `tariff_in`, `tariff_out`, `tariff_currency`,
    `tariff_at` — is the owner's price for this call: the applied rates per 1M
    tokens, their ISO 4217 unit and the dated entry they came from. It travels
    whole or not at all, because half of it is a price to one reader and a gift
    to another. Absent means no tariff was declared; zeros mean declared free.
    `tariff_amount` is what the rates came to on this call, in that currency,
    and rides only with the group: absent beside it means the call could not be
    priced (`output_includes_thinking` unknown), never that it was free.

    What the call cost the *host* does not travel at all (ADR-041 D3,
    amendment): that is the host's own economy and stays in the host's ledger.
    `billing` does — it names the meter the host reads, not the sum it paid.

    `output_includes_thinking` (`includes` | `excludes` | `unknown`) says
    whether `response_tokens` already holds `thinking_tokens`, as the node
    that counted knows it (DPTP v1.7). Optional; absent from an older host.
    Under `includes`, `thinking_tokens` is inside `response_tokens` and never
    exceeds it.

    `thinking_source` (`engine` | `estimated`) says where `thinking_tokens`
    came from — the vendor's own split, or an estimate the host made over the
    reasoning text, which is what a host serving a build that reports no split
    sends. Optional; absent means the host said nothing about provenance, which
    is not a claim that an engine counted.

    `tool_calls` are the calls the model made, as Anthropic `tool_use` blocks
    `{type, id, name, input}` — the shape the provider layer already returns
    them in. `finish_reason` is what the host's provider said it stopped on, in
    the providers' own vocabulary (`stop`, `length`, `tool_calls`); a receiver
    rendering the Messages form converts it. Both optional, both v1.7, and
    neither is sent on an error.

    `retry_after_sec` rides only on an error, and only where the host knows
    when the refusal clears -- the vendor own window reset, or seconds to
    UTC midnight for a daily gate (ADR-041 D5, amendment 2026-09-29). Absent
    means the host has no such time; a receiver that does not read the field
    is unaffected (additive, v1.8).

    `speed` is how fast the host's engine ran the call (`prefill_tok_s`,
    `decode_tok_s`, `total_tok_s`, `elapsed_s`) and `cached_tokens` how much of
    `prompt_tokens` its cache already held. Both optional (v1.25), never on an
    error; absent means the host did not state it, and a cached 0 is a real 0.
    """
    payload = {"request_id": request_id}
    if response is not None:
        payload["response"] = response
        payload["status"] = "success"
        # Add token metadata if provided
        if tokens_used is not None:
            payload["tokens_used"] = tokens_used
        if prompt_tokens is not None:
            payload["prompt_tokens"] = prompt_tokens
        if response_tokens is not None:
            payload["response_tokens"] = response_tokens
        if model_max_tokens is not None:
            payload["model_max_tokens"] = model_max_tokens
        # Add model and provider metadata if provided
        if model is not None:
            payload["model"] = model
        if provider is not None:
            payload["provider"] = provider
        # Add thinking metadata if provided (v1.4+)
        if thinking is not None:
            payload["thinking"] = thinking
        if thinking_tokens is not None:
            payload["thinking_tokens"] = thinking_tokens
        tariff = {
            "tariff_in": tariff_in, "tariff_out": tariff_out,
            "tariff_currency": tariff_currency, "tariff_at": tariff_at,
        }
        if all(value is not None for value in tariff.values()):
            payload.update(tariff)
            if tariff_amount is not None:
                payload["tariff_amount"] = tariff_amount
        if billing is not None:
            payload["billing"] = billing
        if output_includes_thinking is not None:
            payload["output_includes_thinking"] = output_includes_thinking
        if thinking_source is not None:
            payload["thinking_source"] = thinking_source
        if served_effort is not None:
            payload["served_effort"] = served_effort
        if tool_calls:
            payload["tool_calls"] = tool_calls
        if finish_reason is not None:
            payload["finish_reason"] = finish_reason
        if speed:
            payload["speed"] = speed
        if cached_tokens is not None:
            payload["cached_tokens"] = cached_tokens
    else:
        payload["error"] = error or "Unknown error"
        payload["status"] = "error"
        if code:
            payload["code"] = code
        if retry_after_sec is not None:
            payload["retry_after_sec"] = retry_after_sec
    return {"command": "REMOTE_INFERENCE_RESPONSE", "payload": payload}

def create_remote_transcription_request(
    request_id: str,
    audio_base64: str,
    mime_type: str,
    model: str = None,
    provider: str = None,
    language: str = "auto",
    task: str = "transcribe"
) -> Dict[str, Any]:
    """
    Creates a remote transcription request message.

    Args:
        request_id: Unique identifier for this request
        audio_base64: Base64-encoded audio data
        mime_type: Audio MIME type (e.g., audio/webm, audio/opus)
        model: Optional model name to use
        provider: Optional provider alias to use
        language: Language code or "auto" for detection
        task: "transcribe" (default) or "translate" (to English)
    """
    payload = {
        "request_id": request_id,
        "audio_base64": audio_base64,
        "mime_type": mime_type,
        "language": language,
        "task": task
    }
    if model:
        payload["model"] = model
    if provider:
        payload["provider"] = provider
    return {"command": "REMOTE_TRANSCRIPTION_REQUEST", "payload": payload}

def create_remote_transcription_response(
    request_id: str,
    text: str = None,
    error: str = None,
    language: str = None,
    duration_seconds: float = None,
    provider: str = None,
    code: str = None,
) -> Dict[str, Any]:
    """Creates a remote transcription response message with optional metadata."""
    payload = {"request_id": request_id}
    if text is not None:
        payload["text"] = text
        payload["status"] = "success"
        # Add metadata if provided
        if language is not None:
            payload["language"] = language
        if duration_seconds is not None:
            payload["duration_seconds"] = duration_seconds
        if provider is not None:
            payload["provider"] = provider
    else:
        payload["error"] = error or "Unknown error"
        payload["status"] = "error"
        if code:
            payload["code"] = code
    return {"command": "REMOTE_TRANSCRIPTION_RESPONSE", "payload": payload}

def create_get_providers_message() -> Dict[str, Any]:
    """Creates a request to get available AI providers from a peer."""
    return {"command": "GET_PROVIDERS"}

def create_providers_response(providers: list) -> Dict[str, Any]:
    """Creates a response containing available AI providers.

    Args:
        providers: Provider rows as specs/dptp_v1.md §3.5 describes them. The
            shape is owned by the sender's builder rather than by this helper,
            which is why it is not restated here — it has grown from three keys
            to eight, and a second list would be the one that goes stale.
    """
    return {"command": "PROVIDERS_RESPONSE", "payload": {"providers": providers}}

def create_music_capabilities_request(request_id: str) -> Dict[str, Any]:
    """Ask a peer which music steps it shares with this node (DPTP v1.19, ADR-054 S1)."""
    return {"command": "MUSIC_CAPABILITIES_REQUEST", "payload": {"request_id": request_id}}

def create_music_capabilities_response(
    request_id: str,
    steps: Optional[Dict[str, Any]] = None,
    adapters: Optional[list] = None,
    error: Optional[str] = None,
    code: Optional[str] = None,
) -> Dict[str, Any]:
    """The answer to MUSIC_CAPABILITIES_REQUEST: the per-step report, or a refusal.

    `steps` and `adapters` are built by the sender from a whitelist
    (`music/capabilities.py` `peer_report`); without `steps` this is the error form.
    """
    payload: Dict[str, Any] = {"request_id": request_id}
    if steps is not None:
        payload["status"] = "success"
        payload["steps"] = steps
        payload["adapters"] = list(adapters or [])
    else:
        payload["status"] = "error"
        payload["error"] = error or "Unknown error"
        if code:
            payload["code"] = code
    return {"command": "MUSIC_CAPABILITIES_RESPONSE", "payload": payload}

# -- one music call (DPTP v1.20, ADR-054 S2) -------------------------------------------------
# The statuses a MUSIC_CALL_STATUS carries; `refused` ones end the call before any work.
MUSIC_CALL_RUNNING = "running"
MUSIC_CALL_NOT_ALLOWED = "not_allowed"
MUSIC_CALL_BUSY = "busy"
MUSIC_CALL_FAILED = "failed"
MUSIC_CALL_STATUSES = (MUSIC_CALL_RUNNING, MUSIC_CALL_NOT_ALLOWED, MUSIC_CALL_BUSY, MUSIC_CALL_FAILED)
# What MUSIC_CALL_ACK says of the output: kept by the peer, or refused (its hash did not match).
MUSIC_ACK_RECEIVED = "received"
MUSIC_ACK_REJECTED = "rejected"

def create_music_call_request(request_id: str, kind: str, params: Dict[str, Any], seed: int,
                              variant: int) -> Dict[str, Any]:
    """One typed music call (ADR-054 D1, D3): the call kind (`yue2.synth`), the job's typed
    params as the owner checks them, the job's seed and the 1-based variant. Never an engine body."""
    return {"command": "MUSIC_CALL_REQUEST", "payload": {
        "request_id": request_id, "kind": kind, "params": params, "seed": seed, "variant": variant}}

def create_music_call_status(request_id: str, status: str = MUSIC_CALL_FAILED, error: Optional[str] = None,
                             code: Optional[str] = None, failure_class: Optional[str] = None) -> Dict[str, Any]:
    """Where a call stands: `running` once admitted, or the end of it before a result:
    `not_allowed` (with `code`), `busy`, `failed` (with its `class`). The default status lets
    `_refuse_unproved_peer` build the identity refusal (`code` identity_unproved) as `not_allowed`."""
    if code is not None and status == MUSIC_CALL_FAILED:
        status = MUSIC_CALL_NOT_ALLOWED
    payload: Dict[str, Any] = {"request_id": request_id, "status": status}
    if error:
        payload["error"] = error
    if code:
        payload["code"] = code
    if failure_class:
        payload["class"] = failure_class
    return {"command": "MUSIC_CALL_STATUS", "payload": payload}

def create_music_call_result(request_id: str, passport: Dict[str, Any], media: Dict[str, Any]) -> Dict[str, Any]:
    """A call's output is ready: its passport and the media it comes in (`media_id`, `format`,
    `bytes`, `sha256`, `chunk_bytes`, `chunks`); the chunks follow as MUSIC_MEDIA_CHUNK."""
    return {"command": "MUSIC_CALL_RESULT", "payload": {
        "request_id": request_id, "passport": passport, "media": media}}

def create_music_media_chunk(request_id: str, media_id: str, index: int, data_base64: str) -> Dict[str, Any]:
    """One piece of a call's media, base64, at `index` (0-based; each `chunk_bytes` long but the last)."""
    return {"command": "MUSIC_MEDIA_CHUNK", "payload": {
        "request_id": request_id, "media_id": media_id, "index": index, "data": data_base64}}

def create_music_call_ack(request_id: str, media_id: str, status: str = MUSIC_ACK_RECEIVED,
                          sha256: Optional[str] = None) -> Dict[str, Any]:
    """The peer has the output (`received`) or refused it (`rejected`); the owner deletes its copy either way."""
    payload: Dict[str, Any] = {"request_id": request_id, "media_id": media_id, "status": status}
    if sha256:
        payload["sha256"] = sha256
    return {"command": "MUSIC_CALL_ACK", "payload": payload}

def create_music_call_cancel(request_id: str) -> Dict[str, Any]:
    """The peer gives its call up (its job was cancelled, or its own bound passed): the owner stops the
    engine's work for it and sends nothing more (DPTP v1.21, ADR-054 S3)."""
    return {"command": "MUSIC_CALL_CANCEL", "payload": {"request_id": request_id}}

def create_send_image_message(
    request_id: str,
    prompt: str,
    images: list,
    model: str = None,
    provider: str = None
) -> Dict[str, Any]:
    """Creates a SEND_IMAGE message for remote vision inference.

    Args:
        request_id: Unique identifier for this request
        prompt: Text prompt for vision model
        images: List of image dicts with keys: path, base64, mime_type
        model: Optional vision model name
        provider: Optional provider alias

    Returns:
        SEND_IMAGE message dict
    """
    payload = {
        "request_id": request_id,
        "prompt": prompt,
        "images": images
    }
    if model:
        payload["model"] = model
    if provider:
        payload["provider"] = provider
    return {"command": "SEND_IMAGE", "payload": payload}


def create_propose_new_session_message(
    proposal_id: str,
    conversation_id: str,
    proposer_node_id: str
) -> Dict[str, Any]:
    """Creates a PROPOSE_NEW_SESSION message for collaborative session reset.

    Args:
        proposal_id: Unique proposal identifier
        conversation_id: Conversation to reset
        proposer_node_id: Node ID of proposer

    Returns:
        PROPOSE_NEW_SESSION message dict
    """
    from datetime import datetime, timezone
    return {
        "command": "PROPOSE_NEW_SESSION",
        "payload": {
            "proposal_id": proposal_id,
            "conversation_id": conversation_id,
            "proposer_node_id": proposer_node_id,
            "timestamp": datetime.now(timezone.utc).isoformat()
        }
    }


def create_vote_new_session_message(
    proposal_id: str,
    voter_node_id: str,
    vote: str
) -> Dict[str, Any]:
    """Creates a VOTE_NEW_SESSION message.

    Args:
        proposal_id: Proposal being voted on
        voter_node_id: Node ID of voter
        vote: "approve" or "reject"

    Returns:
        VOTE_NEW_SESSION message dict
    """
    from datetime import datetime, timezone
    return {
        "command": "VOTE_NEW_SESSION",
        "payload": {
            "proposal_id": proposal_id,
            "voter_node_id": voter_node_id,
            "vote": vote,
            "timestamp": datetime.now(timezone.utc).isoformat()
        }
    }


def create_new_session_result_message(
    proposal_id: str,
    status: str,
    votes: list
) -> Dict[str, Any]:
    """Creates a NEW_SESSION_RESULT message.

    Args:
        proposal_id: Proposal identifier
        status: "approved" or "rejected"
        votes: List of vote dicts with keys: node_id, vote

    Returns:
        NEW_SESSION_RESULT message dict
    """
    from datetime import datetime, timezone
    return {
        "command": "NEW_SESSION_RESULT",
        "payload": {
            "proposal_id": proposal_id,
            "status": status,
            "votes": votes,
            "timestamp": datetime.now(timezone.utc).isoformat()
        }
    }


def create_request_chat_history_message(
    conversation_id: str,
    since_timestamp: str = None
) -> Dict[str, Any]:
    """Creates a REQUEST_CHAT_HISTORY message.

    Args:
        conversation_id: Conversation ID to sync
        since_timestamp: Optional ISO 8601 timestamp to filter messages

    Returns:
        REQUEST_CHAT_HISTORY message dict
    """
    payload = {"conversation_id": conversation_id}
    if since_timestamp:
        payload["since_timestamp"] = since_timestamp
    return {"command": "REQUEST_CHAT_HISTORY", "payload": payload}


def create_chat_history_response_message(
    conversation_id: str,
    messages: list
) -> Dict[str, Any]:
    """Creates a CHAT_HISTORY_RESPONSE message.

    Args:
        conversation_id: Conversation ID
        messages: List of message dicts with keys: role, text, timestamp, sender_node_id (optional)

    Returns:
        CHAT_HISTORY_RESPONSE message dict
    """
    return {
        "command": "CHAT_HISTORY_RESPONSE",
        "payload": {
            "conversation_id": conversation_id,
            "messages": messages
        }
    }


def create_group_create_message(
    group_id: str,
    name: str,
    topic: str,
    created_by: str,
    members: list,
    version: int = 1
) -> Dict[str, Any]:
    """Creates a GROUP_CREATE message for inviting members to a new group.

    Args:
        group_id: Unique group identifier
        name: Group display name
        topic: Group topic/description
        created_by: Node ID of creator
        members: List of member node IDs
        version: Group metadata version

    Returns:
        GROUP_CREATE message dict
    """
    return {
        "command": "GROUP_CREATE",
        "payload": {
            "group_id": group_id,
            "name": name,
            "topic": topic,
            "created_by": created_by,
            "members": members,
            "version": version
        }
    }


def create_group_text_message(
    group_id: str,
    text: str,
    sender_node_id: str,
    sender_name: str = "",
    message_id: str = "",
    mentions: list = None
) -> Dict[str, Any]:
    """Creates a GROUP_TEXT message for group chat.

    Args:
        group_id: Group ID to send to
        text: Message text
        sender_node_id: Sender's node ID
        sender_name: Sender's display name
        message_id: Unique message ID for deduplication
        mentions: List of mention objects {"node_id", "name", "start", "end"}

    Returns:
        GROUP_TEXT message dict
    """
    payload = {
        "group_id": group_id,
        "text": text,
        "sender_node_id": sender_node_id,
        "sender_name": sender_name,
        "message_id": message_id
    }
    if mentions:
        payload["mentions"] = mentions
    return {"command": "GROUP_TEXT", "payload": payload}


# The most a frame may declare, read or written. Ten ASCII digits allow
# 9 999 999 999 bytes and readexactly() buffers whatever is declared — the
# 64 KiB StreamReader limit guards readline()/readuntil() only — so the cap is
# checked before the allocation. What it must clear, measured 2026-09-10:
#   CHAT_HISTORY_RESPONSE carries a whole history in one frame; the largest
#     seen is 3 885 616 bytes, and histories grow
#   an image in REMOTE_INFERENCE_REQUEST or a group image frame: capped at
#     vision.max_image_size_mb = 5, about 6.7 MB once base64-encoded
#   a FILE_CHUNK: 64 KiB raw, about 88 KB framed
# Stated in specs/dptp_v1.md §2 as well; move the two together.
MAX_FRAME_BYTES = 64 * 1024 * 1024

# The most a frame may declare before the far end has proved its key: the
# direct-TLS reads of HELLO_CHALLENGE, HELLO and HELLO_ACK. MAX_FRAME_BYTES is
# sized for a proved peer's history; a stranger's first frame needs none of
# it. Measured 2026-10-27, framed, as p2p_manager builds them (DPTP 1.11):
# HELLO 1 675 bytes (a 1 115-byte certificate PEM, a 2048-bit RSA-PSS
# signature, a four-letter name; a 200-character name makes it 1 871),
# HELLO_CHALLENGE 153, HELLO_ACK 122. Forty times the HELLO leaves room for a long display
# name, which nothing bounds. Stated in specs/dptp_v1.md §2 beside the other.
MAX_HELLO_FRAME_BYTES = 64 * 1024


async def read_message(
    reader: asyncio.StreamReader, *, max_frame_bytes: int = MAX_FRAME_BYTES
) -> dict | None:
    try:
        header = await reader.readexactly(10)
        payload_length = int(header.decode())

        # Refused before the allocation: the declared length is the stranger's.
        if payload_length > max_frame_bytes:
            logger.warning(
                "Refusing a frame declaring %d bytes: the cap is %d bytes - closing the connection",
                payload_length, max_frame_bytes,
            )
            return None

        payload = await reader.readexactly(payload_length)

        return json.loads(payload.decode())
    except asyncio.IncompleteReadError as e:
        # Graceful disconnect: 0 bytes read means connection closed cleanly
        if len(e.partial) == 0:
            logger.info("Connection closed by peer")
        else:
            logger.warning("Protocol error: incomplete message (%d bytes received)", len(e.partial))
        return None
    except (ConnectionResetError, BrokenPipeError) as e:
        logger.warning("Connection lost: %s", e)
        return None
    except ValueError as e:
        # Check if it looks like HTTP request (v0.14.0 - clearer error messages)
        try:
            header_str = header.decode(errors='ignore')
            if any(header_str.startswith(method) for method in ['GET ', 'POST', 'PUT', 'DELETE', 'HEAD', 'OPTIONS']):
                logger.warning(f"HTTP request received on DPC protocol port (first 10 bytes: {header_str!r}) - connection will be rejected")
            else:
                logger.warning("Protocol error: invalid message format (%s)", e)
        except:
            logger.warning("Protocol error: invalid message format (%s)", e)
        return None

def encode_message(data: dict, *, max_frame_bytes: int = MAX_FRAME_BYTES) -> bytes:
    """One DPTP frame: the 10-digit length header and the JSON payload.

    `write_message` frames with it; so does a writer that hands several frames
    to the transport before one drain (the data lane of a peer connection).
    """
    payload = json.dumps(data).encode()
    payload_length = len(payload)

    # Loud here, at the origin, rather than a silent close at the far end.
    if payload_length > max_frame_bytes:
        raise ValueError(
            f"Message of {payload_length} bytes exceeds the {max_frame_bytes}-byte frame cap"
        )

    return f"{payload_length:010d}".encode() + payload


async def write_message(
    writer: asyncio.StreamWriter, data: dict, *, max_frame_bytes: int = MAX_FRAME_BYTES
):
    try:
        writer.write(encode_message(data, max_frame_bytes=max_frame_bytes))
        await writer.drain()
    except (ConnectionResetError, BrokenPipeError) as e:
        logger.warning("Could not write message, connection closed: %s", e)