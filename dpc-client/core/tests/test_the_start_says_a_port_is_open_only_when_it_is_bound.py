"""The backend reports a listener as started only after its port is bound.

The P2P server and the local API ran as background tasks, and after half a second the
log said both were up, whatever had happened to them. The listeners are real here; the
service around them holds only what the two start steps read.
"""

import asyncio
import logging
import socket
from types import SimpleNamespace as NS

import pytest

from dpc_client_core.connection_status import ConnectionStatus
from dpc_client_core.local_api import LocalApiServer
from dpc_client_core.p2p_manager import P2PManager
from dpc_client_core.service import CoreService
from tests.test_an_outbound_connection_proves_the_far_ends_key import _identity

HOST = "127.0.0.1"


@pytest.fixture
def taken_port():
    with socket.socket() as s:
        s.bind((HOST, 0))
        s.listen()
        yield s.getsockname()[1]


@pytest.fixture
def free_port():
    with socket.socket() as s:
        s.bind((HOST, 0))
        return s.getsockname()[1]


def _p2p_manager(tmp_path):
    node_id, _, cert_pem, key_pem = _identity()
    manager = P2PManager.__new__(P2PManager)
    manager.node_id = node_id
    manager.cert_file, manager.key_file = tmp_path / "node.crt", tmp_path / "node.key"
    manager.cert_file.write_text(cert_pem)
    manager.key_file.write_text(key_pem)
    manager._hello_timeout = 5
    manager._server_task = None
    manager.dht_manager = None
    manager.own_addresses = NS(learn_local_interfaces=lambda: None)
    manager.settings = NS(get_dht_enabled=lambda: False)
    return manager


def _service(port, p2p_manager=None):
    service = CoreService.__new__(CoreService)
    service.settings = NS(get_p2p_listen_host=lambda: HOST, get_p2p_listen_port=lambda: port)
    service.connection_status = ConnectionStatus()
    service._background_tasks = set()
    service.p2p_manager = p2p_manager
    service.local_api = LocalApiServer(service, host=HOST, port=port)
    return service


def _answers(port):
    with socket.socket() as s:
        s.settimeout(2)
        return s.connect_ex((HOST, port)) == 0


async def _end(task):
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_the_p2p_port_is_open_when_the_step_returns(tmp_path, free_port):
    service = _service(free_port, _p2p_manager(tmp_path))
    await service._start_p2p_listener()
    try:
        assert service.connection_status.direct_tls_available is True
        assert await asyncio.to_thread(_answers, free_port)
        assert service.p2p_manager._listen_port == free_port
    finally:
        await _end(service.p2p_manager._server_task)


@pytest.mark.asyncio
async def test_a_taken_p2p_port_is_named_and_the_messenger_goes_on(tmp_path, taken_port, caplog):
    service = _service(taken_port, _p2p_manager(tmp_path))
    service.connection_status.update_direct_tls_status(available=True, port=taken_port)
    with caplog.at_level(logging.INFO):
        await service._start_p2p_listener()
    assert service.connection_status.direct_tls_available is False
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert any(str(taken_port) in e for e in errors)
    assert "Direct TLS server started" not in caplog.text
    # An address nobody listens on is not advertised to peers.
    assert not hasattr(service.p2p_manager, "_listen_port")


@pytest.mark.asyncio
async def test_a_slow_dht_bootstrap_does_not_hold_the_start(tmp_path, free_port):
    manager = _p2p_manager(tmp_path)
    never = asyncio.Event()
    manager.bootstrap_dht = never.wait
    service = _service(free_port, manager)
    await asyncio.wait_for(service._start_p2p_listener(), timeout=10)
    (task,) = service._background_tasks
    assert not task.done()
    await _end(task)
    await _end(manager._server_task)


@pytest.mark.asyncio
async def test_the_local_api_port_is_open_when_the_step_returns(free_port):
    service = _service(free_port)
    await service._start_local_api()
    try:
        assert await asyncio.to_thread(_answers, free_port)
    finally:
        await service.local_api.stop()


@pytest.mark.asyncio
async def test_a_taken_local_api_port_is_named_and_ends_the_start(taken_port, caplog):
    service = _service(taken_port)
    with caplog.at_level(logging.INFO), pytest.raises(OSError):
        await service._start_local_api()
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert any(str(taken_port) in e for e in errors)
    assert "Local API Server is running" not in caplog.text
