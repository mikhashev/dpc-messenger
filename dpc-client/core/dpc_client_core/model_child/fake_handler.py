"""Built-in fake model handler for ADR-055 S1 process/pipe/lifecycle tests."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from typing import Any, Dict, Tuple

from .errors import ChildInvalidRequestError, error_for_code


def handle(op: str, params: Dict[str, Any], payload: bytes) -> Tuple[Dict[str, Any], bytes]:
    """Handle one fake-model operation and return `(result_dict, reply_payload)`."""
    if op == "ping":
        return {"pong": True, "pid": os.getpid()}, b""

    if op == "echo":
        return {"echo": params, "payload_len": len(payload)}, payload

    if op == "noisy":
        print("STDOUT-PRINT-NOISE")
        sys.stdout.flush()
        print("STDERR-PRINT-NOISE", file=sys.stderr)
        sys.stderr.flush()
        os.write(1, b"RAW-FD1-NOISE\n")
        os.write(2, b"RAW-FD2-NOISE\n")
        return {"clean": True}, payload

    if op == "hang":
        duration = float(params.get("seconds", 60.0))
        deadline = time.monotonic() + duration
        while time.monotonic() < deadline:
            time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
        return {"slept": True}, b""

    if op == "crash":
        marker = str(params.get("marker", "CRASH_LOG_MARKER"))
        sys.stderr.write(f"{marker}\n")
        sys.stderr.flush()
        os.write(2, f"{marker}-FD2\n".encode("utf-8", errors="replace"))
        os._exit(int(params.get("code", 137)))

    if op == "error":
        code = str(params.get("code", "internal_error"))
        message = str(params.get("message", f"fake {code}"))
        details = params.get("details") if isinstance(params.get("details"), dict) else None
        raise error_for_code(code, message, details)

    if op == "spawn_grandchild":
        seconds = float(params.get("seconds", 60.0))
        kwargs: Dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        child = subprocess.Popen(
            [sys.executable, "-c", f"import time; time.sleep({seconds!r})"],
            **kwargs,
        )
        return {"grandchild_pid": child.pid, "pid": os.getpid()}, b""

    if op == "flood_log":
        lines = int(params.get("lines", 5000))
        marker = str(params.get("marker", "FLOOD_TAIL_MARKER"))
        pad = "X" * 180
        for idx in range(lines):
            os.write(2, f"line-{idx}-{pad}\n".encode("ascii"))
        os.write(2, f"{marker}\n".encode("utf-8"))
        return {"flooded": True, "lines": lines}, b""

    if op == "check_imports":
        forbidden = [
            name for name in sorted(sys.modules)
            if name in {
                "torch",
                "transformers",
                "dpc_client_core.model_child.supervisor",
                "dpc_client_core.process_registry",
                "dpc_client_core.job_object",
            }
            or name.startswith(("torch.", "transformers.", "dpc_client_core.providers", "dpc_client_core.dpc_agent"))
        ]
        return {"forbidden": forbidden}, b""

    if op == "check_env":
        key = str(params.get("key", ""))
        return {"key": key, "value": os.environ.get(key)}, b""

    if op == "sleep_and_echo":
        delay = float(params.get("seconds", 0.05))
        if delay > 0:
            time.sleep(delay)
        return {"tag": params.get("tag")}, payload

    raise ChildInvalidRequestError(f"unknown fake_handler op: {op!r}")
