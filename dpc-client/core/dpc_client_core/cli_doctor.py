"""`doctor`: whether this node is healthy, in one command a supervisor can run.

It reads the disk itself and asks a running backend for the rest, so it still says something
when the backend is down. It never prints a key, a token or an address.
"""
import importlib.metadata
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from dpc_client_core.__version__ import __version__
from dpc_client_core.cli_api import Api, CliError, dump, ok, setting


def log_file(home: Path) -> Path:
    from dpc_client_core.settings import DEFAULT_LOG_FILE
    path = setting(home, "logging", "file", DEFAULT_LOG_FILE).strip()
    # As Settings.get_log_file: the default lies in this node's home, wherever that is.
    return home / "logs" / "dpc-client.log" if path in ("", DEFAULT_LOG_FILE) else Path(path).expanduser()


def extras() -> Optional[Dict[str, bool]]:
    """The install extras and whether everything each one needs on this machine is installed;
    None where that cannot be read."""
    try:
        from packaging.requirements import Requirement
        project = importlib.metadata.distribution("dpc-client-core")
    except (ImportError, importlib.metadata.PackageNotFoundError):
        return None
    installed: Dict[str, bool] = {}
    needs = [Requirement(line) for line in project.requires or []]
    for extra in project.metadata.get_all("Provides-Extra") or []:
        installed[extra] = True
        for need in needs:
            if need.marker is None or not need.marker.evaluate({"extra": extra}) \
                    or need.marker.evaluate({"extra": ""}):
                continue
            try:
                importlib.metadata.distribution(need.name)
            except importlib.metadata.PackageNotFoundError:
                installed[extra] = False
    return dict(sorted(installed.items()))


async def examine(home: Path) -> Dict[str, Any]:
    checks: List[Dict[str, Any]] = []

    def check(name: str, passed: bool, detail: str) -> None:
        checks.append({"check": name, "ok": bool(passed), "detail": detail})

    report: Dict[str, Any] = {
        "ok": False, "version": __version__, "running_version": None, "node_id": None,
        "home": str(home), "log_file": str(log_file(home)), "checks": checks, "extras": extras(),
    }
    writable = home.is_dir() and os.access(home, os.W_OK)
    check("home", writable, "found and writable" if writable else
          "not writable by this user" if home.is_dir() else
          "not there: the first start of the backend makes it, or DPC_HOME names another")
    try:
        async with Api(home) as api:
            status = await ok(api, "get_status")
            gateway = await ok(api, "get_gateway_state")
    except CliError as e:
        check("backend", False, str(e))
        return report
    # Not a check: an update that waits for a restart does not make the node ill.
    report["node_id"], report["running_version"] = status.get("node_id"), status.get("version")
    check("backend", True, "answers on the local API")
    features = status.get("available_features") or {}
    listening = bool(features.get("ipv4_direct") or features.get("ipv6_direct"))
    port = setting(home, "p2p", "listen_port", "8888")
    check("p2p listener", listening, f"listens on port {port}" if listening else
          f"port {port} is not open: peers cannot dial this node; the log says why")
    check("gateway", gateway.get("running") or not gateway.get("enabled"),
          f"listens on port {gateway.get('port')}" if gateway.get("running") else
          "enabled, but no listener holds the port; the log says why" if gateway.get("enabled") else "off")
    if gateway.get("serving_error"):
        check("serving lists", False, str(gateway["serving_error"]))
    report["ok"] = all(row["ok"] for row in checks)
    return report


async def cmd_doctor(args, home: Path, emit) -> int:
    report = await examine(home)
    if args.json:
        emit(dump(report, indent=2))
        return 0 if report["ok"] else 1
    emit(f"home: {report['home']}")
    emit(f"log file: {report['log_file']}")
    emit(f"installed version: {report['version']}")
    if report["node_id"]:
        emit(f"running version: {report['running_version'] or 'older than this command, it does not say'}")
        emit(f"node id: {report['node_id']}")
    for row in report["checks"]:
        emit(f"[{'ok' if row['ok'] else 'FAILED'}] {row['check']}: {row['detail']}")
    if report["extras"] is not None:
        emit("extras: " + (", ".join(f"{name} {'yes' if there else 'no'}"
                                     for name, there in report["extras"].items()) or "none"))
    emit("healthy" if report["ok"] else "not healthy")
    return 0 if report["ok"] else 1
