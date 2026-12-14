"""Isolated background model child processes (ADR-055)."""

from __future__ import annotations

import importlib
from typing import Any, Dict, Tuple

_LAZY_EXPORTS: Dict[str, Tuple[str, str]] = {
    "ChildCancelledError": (".errors", "ChildCancelledError"),
    "ChildCircuitOpenError": (".errors", "ChildCircuitOpenError"),
    "ChildDiedError": (".errors", "ChildDiedError"),
    "ChildError": (".errors", "ChildError"),
    "ChildInvalidRequestError": (".errors", "ChildInvalidRequestError"),
    "ChildLoadError": (".errors", "ChildLoadError"),
    "ChildMissingExtraError": (".errors", "ChildMissingExtraError"),
    "ChildNotCachedError": (".errors", "ChildNotCachedError"),
    "ChildOomError": (".errors", "ChildOomError"),
    "ChildTimeoutError": (".errors", "ChildTimeoutError"),
    "ERROR_CODES": (".errors", "ERROR_CODES"),
    "ProtocolError": (".errors", "ProtocolError"),
    "error_for_code": (".errors", "error_for_code"),
    "HEADER_STRUCT": (".protocol", "HEADER_STRUCT"),
    "MAX_JSON_BYTES": (".protocol", "MAX_JSON_BYTES"),
    "MAX_PAYLOAD_BYTES": (".protocol", "MAX_PAYLOAD_BYTES"),
    "read_frame": (".protocol", "read_frame"),
    "write_frame": (".protocol", "write_frame"),
    "ChildConfig": (".supervisor", "ChildConfig"),
    "ModelChild": (".supervisor", "ModelChild"),
}

__all__ = sorted(_LAZY_EXPORTS)


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    mod_name, attr_name = target
    mod = importlib.import_module(mod_name, __name__)
    value = getattr(mod, attr_name)
    globals()[name] = value
    return value
