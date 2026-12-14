"""Length-prefixed JSON + optional raw bytes framing over private pipes (ADR-055 D3)."""

from __future__ import annotations

import json
import struct
from typing import Any, BinaryIO, Dict, Tuple

from .errors import ProtocolError

HEADER_STRUCT = struct.Struct("!II")  # (json_len, payload_len)
MAX_JSON_BYTES = 16 * 1024 * 1024
MAX_PAYLOAD_BYTES = 128 * 1024 * 1024


def _read_exact(stream: BinaryIO, count: int) -> bytes:
    """Read `count` bytes or raise `EOFError` on clean EOF / truncated stream."""
    if count == 0:
        return b""
    chunks = []
    remaining = count
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            raise EOFError("pipe closed")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def write_frame(
    stream: BinaryIO,
    message: Dict[str, Any],
    payload: bytes = b"",
    *,
    max_json_bytes: int = MAX_JSON_BYTES,
    max_payload_bytes: int = MAX_PAYLOAD_BYTES,
) -> None:
    """Write `[json_len:uint32][payload_len:uint32][utf8_json][payload]` and flush."""
    if not isinstance(payload, (bytes, bytearray, memoryview)):
        raise ProtocolError(f"payload must be bytes-like, not {type(payload).__name__}")
    raw_payload = bytes(payload)
    if len(raw_payload) > max_payload_bytes:
        raise ProtocolError(
            f"payload length {len(raw_payload)} exceeds limit {max_payload_bytes}"
        )
    try:
        json_bytes = json.dumps(
            message, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ProtocolError(f"message is not valid JSON: {exc}") from exc
    if len(json_bytes) > max_json_bytes:
        raise ProtocolError(
            f"JSON header length {len(json_bytes)} exceeds limit {max_json_bytes}"
        )
    header = HEADER_STRUCT.pack(len(json_bytes), len(raw_payload))
    stream.write(header)
    stream.write(json_bytes)
    if raw_payload:
        stream.write(raw_payload)
    stream.flush()


def read_frame(
    stream: BinaryIO,
    *,
    max_json_bytes: int = MAX_JSON_BYTES,
    max_payload_bytes: int = MAX_PAYLOAD_BYTES,
) -> Tuple[Dict[str, Any], bytes]:
    """Read one framed message + payload; raises `EOFError` on closed pipe, `ProtocolError` on bad frame."""
    header = _read_exact(stream, HEADER_STRUCT.size)
    json_len, payload_len = HEADER_STRUCT.unpack(header)
    if json_len == 0 or json_len > max_json_bytes:
        raise ProtocolError(
            f"invalid JSON frame length {json_len} (max {max_json_bytes})"
        )
    if payload_len > max_payload_bytes:
        raise ProtocolError(
            f"invalid payload frame length {payload_len} (max {max_payload_bytes})"
        )
    json_bytes = _read_exact(stream, json_len)
    payload = _read_exact(stream, payload_len)
    try:
        message = json.loads(json_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProtocolError(f"corrupt JSON frame: {exc}") from exc
    if not isinstance(message, dict):
        raise ProtocolError(f"frame body must be JSON object, got {type(message).__name__}")
    return message, payload
