"""A model row says whether the engine behind it is ready (DPTP §3.5, `engine_state`).

A client that lists a peer's models could learn that one was still loading only by
sending it a prompt. The host now states the word on the menu row, sends the menu
again when the word changes, and `/v1/models` shows it with the time it was known.
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from dpc_client_core import service as service_module
from dpc_client_core.managers.llama_server_supervisor import (
    ENGINE_STATES,
    LlamaServerSupervisor,
    engine_state,
)
from dpc_client_core.p2p_coordinator import P2PCoordinator
from dpc_client_core.service import CoreService
from tests import test_the_inference_sharing_tab_can_read_the_door_and_preview_a_peers_menu as host
from tests.test_the_gateway_routes_a_peer_alias_over_a_proved_connection_and_writes_the_requester_row import (
    PEER,
    REMOTE_MODEL,
    _peer_service,
)
from tests.test_the_gateway_serves_only_the_two_lists_on_loopback import (
    BOTH_LISTS,
    LOCAL,
    VENDOR,
    _key,
    _request,
    _running,
    _service,
)

STRANGER = "dpc-node-" + "9" * 32


def _supervisor(*, alive=True, props=True, draining=False, failure=None):
    sup = LlamaServerSupervisor.__new__(LlamaServerSupervisor)
    sup._proc = SimpleNamespace(returncode=None if alive else 1)
    sup.props = {"n_ctx": 4096} if props else None
    sup._draining = draining
    if failure is not None:
        sup.failure = failure
    return sup


# --- the word -------------------------------------------------------------------


@pytest.mark.parametrize("shape, word", [
    ({}, "running"),
    ({"props": False}, "starting"),
    ({"draining": True}, "draining"),
    ({"alive": False}, "stopped"),
    ({"alive": False, "draining": True}, "stopped"),
    ({"alive": False, "failure": {"reason": "no memory"}}, "failed"),
])
def test_each_condition_of_an_engine_has_its_word(shape, word):
    assert engine_state(_supervisor(**shape)) == word
    assert word in ENGINE_STATES


def test_an_engine_never_started_is_stopped():
    sup = _supervisor()
    sup._proc = None
    assert engine_state(sup) == "stopped"


# --- the host's row and its resend ----------------------------------------------


def _host(tmp_path, supervisor, *, peers=(host.PEER,)):
    service = host._sharing_service(tmp_path, peers={peer: object() for peer in peers})
    if supervisor is not None:
        service.llm_manager.providers[host.LOCAL].supervisor = supervisor
    service.p2p_manager.send_message_to_peer = AsyncMock()
    service._shutdown_event = asyncio.Event()
    for name in ("_served_engine_states", "_tell_peers_engine_states",
                 "_notify_peers_of_provider_changes"):
        setattr(service, name, getattr(CoreService, name).__get__(service))
    return service


def _sent(service):
    return [(call[0][0], {row["alias"]: row.get("engine_state")
                          for row in call[0][1]["payload"]["providers"]})
            for call in service.p2p_manager.send_message_to_peer.call_args_list]


def test_the_hosts_row_names_the_state_only_of_an_engine_it_runs(tmp_path):
    service = _host(tmp_path, _supervisor(props=False))
    rows = {row["alias"]: row for row in service.menu_for_peer(host.PEER)[0]}
    assert rows[host.LOCAL]["engine_state"] == "starting"
    assert "engine_state" not in rows[host.WHISPER]

    # An alias with some other object called `supervisor` is not an engine of ours.
    service.llm_manager.providers[host.LOCAL].supervisor = object()
    rows = {row["alias"]: row for row in service.menu_for_peer(host.PEER)[0]}
    assert "engine_state" not in rows[host.LOCAL]


async def _until(condition):
    for _ in range(2000):
        if condition():
            return
        await asyncio.sleep(0)
    raise AssertionError("it did not happen")


async def _stop(service, task):
    service._shutdown_event.set()
    await asyncio.wait_for(task, 5)


async def _turns(count=50):
    for _ in range(count):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_a_change_is_told_once_and_only_to_a_peer_that_sees_the_model(tmp_path, monkeypatch):
    monkeypatch.setattr(service_module, "ENGINE_STATE_POLL_S", 0)
    sup = _supervisor(props=False)
    service = _host(tmp_path, sup, peers=(host.PEER, STRANGER))
    task = asyncio.create_task(service._tell_peers_engine_states())
    try:
        await _turns()
        assert _sent(service) == [], "nothing changed, nothing is sent"

        sup.props = {"n_ctx": 4096}
        await _until(lambda: _sent(service))
        await _turns()
        assert _sent(service) == [(host.PEER, {host.LOCAL: "running", host.WHISPER: None})]

        # A child that died on its own passes through no method of ours.
        sup._proc.returncode = 1
        await _until(lambda: len(_sent(service)) == 2)
        assert _sent(service)[1][1][host.LOCAL] == "stopped"
    finally:
        await _stop(service, task)


@pytest.mark.asyncio
async def test_one_bad_read_does_not_end_the_telling(tmp_path, monkeypatch):
    monkeypatch.setattr(service_module, "ENGINE_STATE_POLL_S", 0)
    sup = _supervisor(props=False)
    service = _host(tmp_path, sup)
    task = asyncio.create_task(service._tell_peers_engine_states())
    try:
        await _turns()
        read, failed = service._served_engine_states, []

        def broken():
            failed.append(1)
            raise RuntimeError("the registry is being reloaded")

        service._served_engine_states = broken
        await _until(lambda: failed)
        service._served_engine_states = read
        sup.props = {"n_ctx": 4096}
        await _until(lambda: _sent(service))
        assert _sent(service)[0][1][host.LOCAL] == "running"
    finally:
        await _stop(service, task)


@pytest.mark.asyncio
async def test_a_change_whose_telling_failed_is_told_again(tmp_path, monkeypatch):
    monkeypatch.setattr(service_module, "ENGINE_STATE_POLL_S", 0)
    sup = _supervisor(props=False)
    service = _host(tmp_path, sup)
    notify, calls = service._notify_peers_of_provider_changes, []

    async def fails_once(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise RuntimeError("the peers changed under it")
        await notify(**kwargs)

    service._notify_peers_of_provider_changes = fails_once
    task = asyncio.create_task(service._tell_peers_engine_states())
    try:
        await _turns()
        sup.props = {"n_ctx": 4096}
        await _until(lambda: _sent(service))
        await _turns()
        assert [row[host.LOCAL] for _, row in _sent(service)] == ["running"] and len(calls) == 2
    finally:
        await _stop(service, task)


@pytest.mark.asyncio
async def test_a_menu_sent_for_another_reason_still_goes_to_everybody(tmp_path):
    service = _host(tmp_path, None, peers=(host.PEER, STRANGER))
    await service._notify_peers_of_provider_changes()
    assert [peer for peer, _ in _sent(service)] == [host.PEER, STRANGER]


# --- what a client of this node reads -------------------------------------------


async def _rows(tmp_path, service):
    async with _running(tmp_path, service) as (server, _):
        status, text = await _request(server, "GET", "/v1/models", key=_key(tmp_path))
    assert status == 200, text
    return {row["id"]: row for row in json.loads(text)["data"]}


@pytest.mark.asyncio
async def test_a_local_row_names_the_state_and_a_vendors_row_does_not(tmp_path):
    service = _service(tmp_path, BOTH_LISTS)
    service.llm_manager.providers[LOCAL].supervisor = _supervisor(alive=False)
    rows = await _rows(tmp_path, service)
    assert rows[LOCAL]["engine_state"] == "stopped" and rows[LOCAL]["engine_state_at"]
    assert not {"engine_state", "engine_state_at"} & rows[VENDOR].keys()


@pytest.mark.asyncio
async def test_a_peers_word_reaches_the_client_with_the_time_it_came(tmp_path):
    service = _peer_service(tmp_path)
    service._pending_providers_requests = {}
    service.local_api = SimpleNamespace(broadcast_event=AsyncMock())
    told = [dict(row, engine_state="starting") for row in service.peer_metadata[PEER]["providers"]]
    coordinator = P2PCoordinator.__new__(P2PCoordinator)
    coordinator.service = service
    await coordinator.handle_providers_response(PEER, told)

    row = (await _rows(tmp_path, service))[REMOTE_MODEL]
    assert row["engine_state"] == "starting"
    assert row["engine_state_at"] == service.peer_metadata[PEER]["providers_at"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stated", [{}, {"engine_state": None}, {"engine_state": "warming"},
                                    {"engine_state": ["running"]}])
async def test_an_older_host_or_an_unknown_word_leaves_both_keys_out(tmp_path, stated):
    service = _peer_service(tmp_path)
    service.peer_metadata[PEER]["providers_at"] = "2026-12-26T00:00:00+00:00"
    for row in service.peer_metadata[PEER]["providers"]:
        row.update(stated)
    row = (await _rows(tmp_path, service))[REMOTE_MODEL]
    assert not {"engine_state", "engine_state_at"} & row.keys()
