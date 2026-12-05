"""Closed error taxonomy for background model child processes (ADR-055 D4)."""

from __future__ import annotations

from typing import Any, Dict, Optional

ERROR_CODES = frozenset({
    "model_not_cached",
    "out_of_memory",
    "load_failed",
    "missing_extra",
    "cancelled",
    "child_died",
    "timeout",
    "circuit_open",
    "invalid_request",
    "protocol_error",
    "internal_error",
})


class ChildError(RuntimeError):
    """Base error raised by ModelChild and its worker for closed error codes."""

    code: str = "internal_error"

    def __init__(
        self,
        message: str,
        *,
        code: Optional[str] = None,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code
        self.message = message
        self.details: Dict[str, Any] = dict(details or {})


class ChildNotCachedError(ChildError):
    code = "model_not_cached"

    def __init__(
        self,
        message: str,
        *,
        model_name: str = "",
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        merged = dict(details or {})
        if model_name:
            merged.setdefault("model_name", model_name)
        super().__init__(message, code=self.code, details=merged)
        self.model_name = merged.get("model_name", model_name)


class ChildOomError(ChildError):
    code = "out_of_memory"


class ChildLoadError(ChildError):
    code = "load_failed"


class ChildMissingExtraError(ChildError):
    code = "missing_extra"


class ChildCancelledError(ChildError):
    code = "cancelled"


class ChildDiedError(ChildError):
    code = "child_died"

    def __init__(
        self,
        message: str,
        *,
        exit_code: Optional[int] = None,
        log_tail: str = "",
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        merged = dict(details or {})
        if exit_code is not None:
            merged.setdefault("exit_code", exit_code)
        if log_tail:
            merged.setdefault("log_tail", log_tail)
        super().__init__(message, code=self.code, details=merged)
        self.exit_code = merged.get("exit_code")
        self.log_tail = merged.get("log_tail", "")


class ChildTimeoutError(ChildError):
    code = "timeout"

    def __init__(
        self,
        message: str,
        *,
        timeout_s: Optional[float] = None,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        merged = dict(details or {})
        if timeout_s is not None:
            merged.setdefault("timeout_s", timeout_s)
        super().__init__(message, code=self.code, details=merged)
        self.timeout_s = merged.get("timeout_s")


class ChildCircuitOpenError(ChildError):
    code = "circuit_open"

    def __init__(
        self,
        message: str,
        *,
        retry_after_s: float = 0.0,
        death_count: int = 0,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        merged = dict(details or {})
        merged.setdefault("retry_after_s", retry_after_s)
        merged.setdefault("death_count", death_count)
        super().__init__(message, code=self.code, details=merged)
        self.retry_after_s = float(merged["retry_after_s"])
        self.death_count = int(merged["death_count"])


class ChildInvalidRequestError(ChildError):
    code = "invalid_request"


class ProtocolError(ChildError):
    code = "protocol_error"


_ERROR_MAP = {
    "model_not_cached": ChildNotCachedError,
    "out_of_memory": ChildOomError,
    "load_failed": ChildLoadError,
    "missing_extra": ChildMissingExtraError,
    "cancelled": ChildCancelledError,
    "child_died": ChildDiedError,
    "timeout": ChildTimeoutError,
    "circuit_open": ChildCircuitOpenError,
    "invalid_request": ChildInvalidRequestError,
    "protocol_error": ProtocolError,
}


def error_for_code(
    code: str,
    message: str,
    details: Optional[Dict[str, Any]] = None,
) -> ChildError:
    """Instantiate the specific `ChildError` subclass for a closed error code."""
    cls = _ERROR_MAP.get(code)
    if cls is not None:
        return cls(message, details=details)
    safe_code = code if code in ERROR_CODES else "internal_error"
    return ChildError(message, code=safe_code, details=details)
