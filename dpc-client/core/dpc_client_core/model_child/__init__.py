"""Isolated background model child processes (ADR-055)."""

from .errors import (
    ERROR_CODES,
    ChildCancelledError,
    ChildCircuitOpenError,
    ChildDiedError,
    ChildError,
    ChildInvalidRequestError,
    ChildLoadError,
    ChildMissingExtraError,
    ChildNotCachedError,
    ChildOomError,
    ChildTimeoutError,
    ProtocolError,
    error_for_code,
)
from .protocol import HEADER_STRUCT, MAX_JSON_BYTES, MAX_PAYLOAD_BYTES, read_frame, write_frame
from .supervisor import ChildConfig, ModelChild

__all__ = [
    "ChildCancelledError",
    "ChildCircuitOpenError",
    "ChildConfig",
    "ChildDiedError",
    "ChildError",
    "ChildInvalidRequestError",
    "ChildLoadError",
    "ChildMissingExtraError",
    "ChildNotCachedError",
    "ChildOomError",
    "ChildTimeoutError",
    "ERROR_CODES",
    "HEADER_STRUCT",
    "MAX_JSON_BYTES",
    "MAX_PAYLOAD_BYTES",
    "ModelChild",
    "ProtocolError",
    "error_for_code",
    "read_frame",
    "write_frame",
]
