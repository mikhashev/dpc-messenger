"""Child process entrypoint for ADR-055 model children.

Before importing any handler module, copies stdin/stdout to private descriptors
and redirects FD 1 and FD 2 to the child's log file so C/library writes to
stdout/stderr cannot corrupt framed replies (ADR-055 D3). Uses stdlib only.
"""

from __future__ import annotations

import argparse
import importlib
import io
import os
import sys
import traceback
from pathlib import Path
from typing import Any, BinaryIO, Callable, Dict, Optional, Sequence, Tuple

from .errors import ChildError, ProtocolError
from .protocol import MAX_JSON_BYTES, MAX_PAYLOAD_BYTES, read_frame, write_frame

HandlerFn = Callable[[str, Dict[str, Any], bytes], Tuple[Dict[str, Any], bytes]]


class _SafeTextStream:
    """Text stream wrapper that ignores log write/flush errors (e.g. ENOSPC)."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def write(self, s: str) -> int:
        try:
            return self._inner.write(s)
        except OSError:
            return len(s)

    def flush(self) -> None:
        try:
            self._inner.flush()
        except OSError:
            pass

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _open_log_fd(log_path: Optional[str], max_log_bytes: int) -> int:
    """Open the log file descriptor, rotating when over `max_log_bytes` and falling back to devnull."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    if log_path:
        try:
            target = Path(log_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            if max_log_bytes > 0 and target.is_file() and target.stat().st_size >= max_log_bytes:
                rotated = target.with_name(f"{target.name}.1")
                try:
                    os.replace(target, rotated)
                except OSError:
                    pass
            return os.open(str(target), flags, 0o600)
        except OSError:
            pass
    return os.open(os.devnull, os.O_WRONLY)


def redirect_stdio_to_log(
    log_path: Optional[str],
    max_log_bytes: int = 10 * 1024 * 1024,
) -> Tuple[BinaryIO, BinaryIO]:
    """Copy FDs 0/1 to private non-inheritable descriptors and redirect FDs 1/2 to the log."""
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:
            try:
                stream.flush()
            except Exception:
                pass

    in_fd = os.dup(0)
    out_fd = os.dup(1)
    os.set_inheritable(in_fd, False)
    os.set_inheritable(out_fd, False)

    log_fd = _open_log_fd(log_path, max_log_bytes)
    devnull_fd = os.open(os.devnull, os.O_RDONLY)
    try:
        os.dup2(devnull_fd, 0)
        os.dup2(log_fd, 1)
        os.dup2(log_fd, 2)
    finally:
        if devnull_fd > 2:
            os.close(devnull_fd)
        if log_fd > 2:
            os.close(log_fd)

    sys.stdin = io.TextIOWrapper(os.fdopen(os.dup(0), "rb"), encoding="utf-8", errors="replace")
    sys.stdout = _SafeTextStream(
        io.TextIOWrapper(os.fdopen(os.dup(1), "wb", buffering=0), encoding="utf-8", errors="replace", line_buffering=True)
    )
    sys.stderr = _SafeTextStream(
        io.TextIOWrapper(os.fdopen(os.dup(2), "wb", buffering=0), encoding="utf-8", errors="replace", line_buffering=True)
    )

    proto_in = os.fdopen(in_fd, "rb")
    proto_out = os.fdopen(out_fd, "wb")
    return proto_in, proto_out


def resolve_handler(spec: str) -> HandlerFn:
    """Resolve `'fake'` or `'pkg.module:callable'` after stdio redirection is in place."""
    if spec == "fake":
        from .fake_handler import handle
        return handle
    if ":" not in spec:
        raise ValueError(f"invalid handler spec {spec!r}: expected 'module:func' or 'fake'")
    mod_name, attr_name = spec.split(":", 1)
    mod = importlib.import_module(mod_name)
    fn = getattr(mod, attr_name)
    if not callable(fn):
        raise TypeError(f"handler {spec!r} is not callable")
    return fn


def serve(
    proto_in: BinaryIO,
    proto_out: BinaryIO,
    handler: HandlerFn,
    *,
    max_json_bytes: int = MAX_JSON_BYTES,
    max_payload_bytes: int = MAX_PAYLOAD_BYTES,
) -> int:
    """Serve framed requests from `proto_in` until `shutdown` or closed pipe (EOF)."""
    while True:
        try:
            req, payload = read_frame(
                proto_in,
                max_json_bytes=max_json_bytes,
                max_payload_bytes=max_payload_bytes,
            )
        except EOFError:
            return 0
        except ProtocolError as exc:
            sys.stderr.write(f"[model_child] protocol error: {exc.message}\n")
            sys.stderr.flush()
            return 2

        req_id = req.get("id")
        op = req.get("op")
        params = req.get("params")
        if not isinstance(params, dict):
            params = {}

        if op == "shutdown":
            try:
                write_frame(
                    proto_out,
                    {"id": req_id, "ok": True, "result": {"stopping": True}},
                    max_json_bytes=max_json_bytes,
                    max_payload_bytes=max_payload_bytes,
                )
            except OSError:
                pass
            return 0

        try:
            result, reply_payload = handler(str(op or ""), params, payload)
            write_frame(
                proto_out,
                {"id": req_id, "ok": True, "result": result},
                reply_payload,
                max_json_bytes=max_json_bytes,
                max_payload_bytes=max_payload_bytes,
            )
        except ChildError as exc:
            try:
                write_frame(
                    proto_out,
                    {
                        "id": req_id,
                        "ok": False,
                        "error": {"code": exc.code, "message": exc.message, "details": exc.details},
                    },
                    max_json_bytes=max_json_bytes,
                    max_payload_bytes=max_payload_bytes,
                )
            except OSError:
                return 0
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            sys.stderr.flush()
            try:
                write_frame(
                    proto_out,
                    {
                        "id": req_id,
                        "ok": False,
                        "error": {
                            "code": "internal_error",
                            "message": f"{type(exc).__name__}: {exc}",
                            "details": {},
                        },
                    },
                    max_json_bytes=max_json_bytes,
                    max_payload_bytes=max_payload_bytes,
                )
            except OSError:
                return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="model_child")
    parser.add_argument("--handler", default="fake")
    parser.add_argument("--log-file", default="")
    parser.add_argument("--max-log-bytes", type=int, default=10 * 1024 * 1024)
    parser.add_argument("--max-json-bytes", type=int, default=MAX_JSON_BYTES)
    parser.add_argument("--max-payload-bytes", type=int, default=MAX_PAYLOAD_BYTES)
    return parser


def _extract_log_args(argv: Sequence[str]) -> Tuple[Optional[str], int]:
    """Scan raw argv for `--log-file` and `--max-log-bytes` before stdio redirect."""
    log_file: Optional[str] = None
    max_log_bytes = 10 * 1024 * 1024
    idx = 0
    n = len(argv)
    while idx < n:
        tok = argv[idx]
        if tok == "--log-file" and idx + 1 < n:
            log_file = argv[idx + 1] or None
            idx += 2
            continue
        if tok.startswith("--log-file="):
            log_file = tok.split("=", 1)[1] or None
        elif tok == "--max-log-bytes" and idx + 1 < n:
            try:
                max_log_bytes = int(argv[idx + 1])
            except ValueError:
                pass
            idx += 2
            continue
        elif tok.startswith("--max-log-bytes="):
            try:
                max_log_bytes = int(tok.split("=", 1)[1])
            except ValueError:
                pass
        idx += 1
    return log_file, max_log_bytes


def main(argv: Optional[Sequence[str]] = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    log_file, max_log_bytes = _extract_log_args(raw)
    proto_in, proto_out = redirect_stdio_to_log(log_file, max_log_bytes)
    args = _build_parser().parse_args(raw)
    handler = resolve_handler(args.handler)
    return serve(
        proto_in,
        proto_out,
        handler,
        max_json_bytes=args.max_json_bytes,
        max_payload_bytes=args.max_payload_bytes,
    )


def maybe_run_model_child(argv: Optional[Sequence[str]] = None) -> bool:
    """Run worker and exit immediately when `--dpc-model-child` is passed (packaged builds)."""
    raw = list(sys.argv[1:] if argv is None else argv)
    if "--dpc-model-child" not in raw:
        return False
    filtered = [arg for arg in raw if arg != "--dpc-model-child"]
    sys.exit(main(filtered))


if __name__ == "__main__":
    sys.exit(main())
