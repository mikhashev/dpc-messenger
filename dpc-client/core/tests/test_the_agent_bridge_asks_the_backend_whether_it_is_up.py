"""`cc_agent_bridge.py --status` asks the local API, and the log follows DPC_HOME.

The bridge called a backend stopped when dpc-client.log under DPC_HOME was older than a
minute, while the backend wrote that log to ~/.dpc: a live node was reported as off, and
so was one that had nothing to log for a minute.
"""

import asyncio
import importlib.util
import os
import socket
import threading
import time
from pathlib import Path

import pytest

from dpc_client_core.local_api import LocalApiServer
from dpc_client_core.settings import DEFAULT_LOG_FILE, Settings

BRIDGE = Path(__file__).resolve().parents[1] / "cc_agent_bridge.py"
AGENT = "agent_001"


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "node home"
    (home / "logs").mkdir(parents=True)
    monkeypatch.setenv("DPC_HOME", str(home))
    return home


@pytest.fixture
def bridge(home):
    spec = importlib.util.spec_from_file_location("cc_agent_bridge_status_test", BRIDGE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def port(home):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        number = s.getsockname()[1]
    (home / "config.ini").write_text(f"[api]\nport = {number}\n", encoding="utf-8")
    return number


@pytest.fixture
def backend(home, port):
    """The real local API on a loop of its own, as the backend is another process."""
    loop = asyncio.new_event_loop()
    server = LocalApiServer(object(), port=port)
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    asyncio.run_coroutine_threadsafe(server.start(), loop).result(timeout=10)
    yield server
    asyncio.run_coroutine_threadsafe(server.stop(), loop).result(timeout=20)
    loop.call_soon_threadsafe(loop.stop)
    thread.join(timeout=10)
    loop.close()


def test_a_live_backend_with_a_quiet_log_is_up(home, bridge, backend):
    log = home / "logs" / "dpc-client.log"
    log.write_text("old line\n", encoding="utf-8")
    an_hour_ago = time.time() - 3600
    os.utime(log, (an_hour_ago, an_hour_ago))
    assert bridge.check_backend_status(AGENT)["backend"] is True


def test_a_live_backend_without_a_log_is_up(bridge, backend):
    assert bridge.check_backend_status(AGENT)["backend"] is True


def test_a_stopped_backend_with_a_fresh_log_is_down_and_says_why(home, bridge, port):
    (home / "logs" / "dpc-client.log").write_text("just now\n", encoding="utf-8")
    (home / ".ws_token").write_text("left by the last run", encoding="utf-8")
    status = bridge.check_backend_status(AGENT)
    assert status["backend"] is False
    assert str(port) in status["reason"]


def test_another_nodes_backend_on_the_port_is_not_this_one(home, bridge, backend):
    (home / ".ws_token").write_text("a token of another node", encoding="utf-8")
    status = bridge.check_backend_status(AGENT)
    assert status["backend"] is False
    assert "refused" in status["reason"]


# --- the default log path --------------------------------------------------------


@pytest.mark.parametrize("written", [None, DEFAULT_LOG_FILE, "", "  "])
def test_the_default_log_lies_in_the_nodes_home(home, written):
    if written is not None:
        (home / "config.ini").write_text(f"[logging]\nfile = {written}\n", encoding="utf-8")
    assert Settings(home).get_log_file() == home / "logs" / "dpc-client.log"


def test_without_dpc_home_the_log_stays_where_it_was(tmp_path, monkeypatch):
    monkeypatch.delenv("DPC_HOME", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    dot_dpc = tmp_path / ".dpc"
    dot_dpc.mkdir()
    assert Settings(dot_dpc).get_log_file() == dot_dpc / "logs" / "dpc-client.log"


def test_a_path_the_owner_wrote_is_taken_as_written(home, tmp_path):
    chosen = tmp_path / "elsewhere" / "node.log"
    (home / "config.ini").write_text(f"[logging]\nfile = {chosen}\n", encoding="utf-8")
    assert Settings(home).get_log_file() == chosen
