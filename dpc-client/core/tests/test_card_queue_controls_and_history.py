"""CARD QUEUE controls, owner removal from card/lease queues, engine history, and peer/chat attribution."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from dpc_client_core import local_api, p2p_coordinator
from dpc_client_core.card_lease_commands import CardLeaseCommandsMixin
from dpc_client_core.managers import card_lease
from dpc_client_core.managers import llama_server_supervisor as base_mod
from dpc_client_core.managers.card_lease import LeaseTakenOut, queue_snapshot, take_out_of_card_queue
from dpc_client_core.managers.llama_server_supervisor import (
    LlamaServerSupervisor,
    TakenOutOfTheCardQueue,
    card_held_for,
    serving_a_peer,
)
from dpc_client_core.service import CoreService
from tests._card_lease_helpers import (  # noqa: F401
    fast,
    hold_open,
    holding,
    music,
    until,
    whisper,
)
from tests.test_one_local_engine_holds_the_card import _llama, card  # noqa: F401

pytestmark = pytest.mark.usefixtures("fast")


def _waiters():
    return queue_snapshot()["waiters"]


@pytest.mark.asyncio
async def test_two_card_queue_requests_for_same_alias_remove_only_one(card):
    w_hold = whisper()
    contender = _llama("qwen27")

    async def ask_with_hold(agent_id: str, chat_id: str):
        async with card_held_for("qwen27", "accepted_request", agent_id=agent_id, conversation_id=chat_id):
            return await contender.ensure_running()

    async with w_hold.lease.use("dictation", wait_s=5.0):
        t1 = asyncio.create_task(ask_with_hold("agent_1", "chat-1"))
        t2 = asyncio.create_task(ask_with_hold("agent_2", "chat-2"))
        try:
            for _ in range(30):
                rows = [w for w in _waiters() if w["client"] == "qwen27"]
                if len(rows) == 2:
                    break
                await asyncio.sleep(0)
            rows = [w for w in _waiters() if w["client"] == "qwen27"]
            assert len(rows) == 2
            assert rows[0]["where"] == "card_queue"
            assert rows[0]["arrival"] != rows[1]["arrival"]
            assert rows[0]["conversation_id"] == "chat-1"
            assert rows[1]["conversation_id"] == "chat-2"

            removed = await take_out_of_card_queue("card_queue", "qwen27", rows[0]["arrival"])
            assert removed["taken"] is True
            assert removed["conversation_id"] == "chat-1"

            with pytest.raises(TakenOutOfTheCardQueue) as exc1:
                await asyncio.wait_for(t1, timeout=1.0)
            assert exc1.value.by_owner_in_map is True

            # Second request on the same alias remains waiting in `_CARD_QUEUE`.
            await asyncio.sleep(0)
            assert not t2.done()
            remaining = [w for w in _waiters() if w["client"] == "qwen27"]
            assert len(remaining) == 1
            assert remaining[0]["conversation_id"] == "chat-2"

            recent = queue_snapshot()["recent"]
            assert recent[-1]["event"] == "left_the_line"
            assert recent[-1]["why"] == "taken out by owner"
            assert recent[-1]["agent_id"] == "agent_1"
            assert recent[-1]["conversation_id"] == "chat-1"
        finally:
            for task in (t1, t2):
                if not task.done():
                    task.cancel()
                with pytest.raises(BaseException):
                    await task


@pytest.mark.asyncio
async def test_card_queue_request_without_hold_has_null_arrival(card):
    w_hold = whisper()
    contender = _llama("qwen27")

    async with w_hold.lease.use("dictation", wait_s=5.0):
        task = asyncio.create_task(contender.ensure_running())
        try:
            for _ in range(30):
                rows = _waiters()
                if rows:
                    break
                await asyncio.sleep(0)
            rows = _waiters()
            assert len(rows) == 1
            assert rows[0]["arrival"] is None
        finally:
            if not task.done():
                task.cancel()
            with pytest.raises(BaseException):
                await task


@pytest.mark.asyncio
async def test_lease_line_take_out_handles_busy_holder_card_queue_and_beside(card):
    w = whisper()
    m1 = music("yue2")
    m2 = music("acestep")

    # 1. Lease holder `w` busy; `m1` waits in `_LEASE_LINE` (`where="busy_holder"`) and `m2` waits behind it.
    release_w = asyncio.Event()

    async def hold_w():
        async with card_held_for(w.lease.alias, "accepted_request", agent_id="agent_w", conversation_id="chat-w"):
            await hold_open(w.lease, "dictation", release_w)

    holder_task = asyncio.create_task(hold_w())
    await until(lambda: holding() == [w.lease.alias])
    t1 = asyncio.create_task(m1.lease.acquire("music job 1", wait_s=5.0))
    t2 = asyncio.create_task(m2.lease.acquire("music job 2", wait_s=5.0))
    try:
        for _ in range(30):
            if len(_waiters()) == 2:
                break
            await asyncio.sleep(0.01)
        rows = _waiters()
        assert len(rows) == 2
        res = await take_out_of_card_queue(rows[0]["where"], rows[0]["client"], rows[0]["arrival"])
        assert res["taken"] is True
        with pytest.raises(LeaseTakenOut) as exc_info:
            await asyncio.wait_for(t1, timeout=1.0)
        assert exc_info.value.by_owner_in_map is True
        await asyncio.sleep(0)
        assert not t2.done()
    finally:
        release_w.set()
        for task in (t1, t2):
            if not task.done():
                task.cancel()
        await asyncio.gather(t1, t2, holder_task, return_exceptions=True)
        w.lease.release("test cleanup")

    # 2a. Owner lease waiter standing behind a `_CARD_QUEUE` place (`where="card_queue"`).
    place = base_mod._CardPlace("qwen27")
    base_mod._CARD_QUEUE.append(place)
    tl = None
    try:
        tl = asyncio.create_task(w.lease.acquire("owner transcription", wait_s=5.0))
        for _ in range(30):
            if _waiters():
                break
            await asyncio.sleep(0.01)
        rows = _waiters()
        cq_row = next(r for r in rows if r["client"] == w.lease.alias)
        assert cq_row["where"] == "card_queue"

        res_cq = await take_out_of_card_queue(cq_row["where"], cq_row["client"], cq_row["arrival"])
        assert res_cq["taken"] is True
        with pytest.raises(LeaseTakenOut) as cq_exc:
            await asyncio.wait_for(tl, timeout=1.0)
        assert cq_exc.value.by_owner_in_map is True
    finally:
        if tl is not None:
            if not tl.done():
                tl.cancel()
            await asyncio.gather(tl, return_exceptions=True)
        if place in base_mod._CARD_QUEUE:
            base_mod._CARD_QUEUE.remove(place)

    # 2b. Peer waiter attribution & removal (`serving_a_peer("peer-node-77")`).
    m1.eta = 5.0
    release_p = asyncio.Event()
    holder_p = asyncio.create_task(hold_open(m1.lease, "music job", release_p))
    await until(lambda: holding() == [m1.lease.alias])
    tp = None
    try:
        with serving_a_peer("peer-node-77"):
            tp = asyncio.create_task(w.lease.acquire("peer transcription", wait_s=30.0, expected_s=2.0))
            for _ in range(30):
                if _waiters():
                    break
                await asyncio.sleep(0.01)
            rows = _waiters()
            peer_row = next(r for r in rows if r["client"] == w.lease.alias)
            assert peer_row["peer_id"] == "peer-node-77"

            res_peer = await take_out_of_card_queue(
                peer_row["where"], peer_row["client"], peer_row["arrival"]
            )
            assert res_peer["taken"] is True and res_peer["peer_id"] == "peer-node-77"
            with pytest.raises(LeaseTakenOut) as peer_exc:
                await asyncio.wait_for(tp, timeout=1.0)
            assert peer_exc.value.by_owner_in_map is True
    finally:
        if tp is not None and not tp.done():
            tp.cancel()
        release_p.set()
        await asyncio.gather(*(t for t in (tp, holder_p) if t is not None), return_exceptions=True)
        m1.eta = None
        m1.lease.release("test cleanup")

    # 3. Two `ask_beside` waiters on same lease share neighbor arrival: take_out removes exactly one.
    place_before = base_mod._CardPlace("earlier-model")
    release_m1 = asyncio.Event()
    holder_m1 = asyncio.create_task(hold_open(m1.lease, "music job", release_m1))
    await until(lambda: holding() == [m1.lease.alias])
    base_mod._CARD_QUEUE.append(place_before)
    try:
        with card_lease.ask_beside(m1.lease):
            tb1 = asyncio.create_task(w.lease.acquire("beside 1", wait_s=5.0))
            tb2 = asyncio.create_task(w.lease.acquire("beside 2", wait_s=5.0))
            try:
                for _ in range(30):
                    if len(_waiters()) == 2:
                        break
                    await asyncio.sleep(0.01)
                rows = _waiters()
                assert rows[0]["arrival"] == rows[1]["arrival"]
                one = await take_out_of_card_queue(rows[0]["where"], w.lease.alias, rows[0]["arrival"])
                assert one["taken"] is True
                with pytest.raises(LeaseTakenOut):
                    await asyncio.wait_for(tb1, timeout=1.0)
                await asyncio.sleep(0)
                assert not tb2.done()
            finally:
                for task in (tb1, tb2):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(tb1, tb2, return_exceptions=True)
    finally:
        if place_before in base_mod._CARD_QUEUE:
            base_mod._CARD_QUEUE.remove(place_before)
        release_m1.set()
        await asyncio.gather(holder_m1, return_exceptions=True)
        m1.lease.release("test cleanup")


def test_loop_reports_owner_removal_notice_without_stopped_by_user(tmp_path, monkeypatch):
    from tests.test_a_written_call_is_asked_again_once_and_never_posted_as_the_answer import (
        _RaisesOnTheRetry,
        _loop,
    )

    err = TakenOutOfTheCardQueue("taken out", "qwen27", "llama-server", by_owner_in_map=True)
    text, _, trace = _loop(tmp_path, monkeypatch, _RaisesOnTheRetry(err))
    assert trace["turn_end"] == "stopped"
    assert trace["stopped_by_user"] is True
    assert "Removed from the GPU card queue by the owner" in text
    assert "Stopped by user" not in text


@pytest.mark.asyncio
async def test_p2p_coordinator_answers_owner_removal_without_internal_names():
    from tests.test_p2p_coordinator import make_coordinator

    coord, svc = make_coordinator()
    svc.firewall.can_request_inference.return_value = True
    svc.llm_manager.providers = {"local_qwen": SimpleNamespace(config={"type": "llamacpp_server"})}
    outer = RuntimeError("wrapper")
    outer.__cause__ = LeaseTakenOut("Whisper (turbo): removed", "whisper:turbo", "whisper", by_owner_in_map=True)
    svc.llm_manager.query = AsyncMock(side_effect=outer)

    await coord.handle_inference_request("peer-1", "req-inf-1", "hi")
    payload = svc.p2p_manager.send_message_to_peer.call_args[0][1]["payload"]
    assert payload["status"] == "error"
    assert payload["code"] == "provider_unavailable"
    assert "owner took the request out of the GPU card queue" in payload["error"]
    for internal in ("whisper", "llama-server", "acestep", "yue2"):
        assert internal not in payload["error"].lower()

    # Transcription request taken out by owner sends error without internal process names.
    svc.p2p_manager.send_message_to_peer.reset_mock()
    svc.firewall.can_request_transcription.return_value = True
    svc.llm_manager.find_provider_by_model = lambda _m: "local_whisper"
    svc.llm_manager.providers["local_whisper"] = SimpleNamespace(transcribe=AsyncMock())

    import base64
    from dpc_client_core.providers import whisper_provider

    monkeypatch_ctx = pytest.MonkeyPatch()
    try:
        monkeypatch_ctx.setattr(
            whisper_provider,
            "card_ask",
            lambda *_a, **_kw: {"expected_seconds": 1.0, "wait_s": 5.0},
        )
        monkeypatch_ctx.setattr(
            whisper_provider,
            "transcribe_with_route",
            AsyncMock(
                side_effect=LeaseTakenOut(
                    "Whisper (turbo): removed", "whisper:turbo", "whisper", by_owner_in_map=True
                )
            ),
        )
        await coord.handle_transcription_request(
            "peer-2",
            "req-tr-1",
            base64.b64encode(b"audio").decode("ascii"),
            "audio/wav",
            provider="local_whisper",
        )
    finally:
        monkeypatch_ctx.undo()

    tr_payload = svc.p2p_manager.send_message_to_peer.call_args[0][1]["payload"]
    assert tr_payload["status"] == "error"
    assert "owner took the request out of the GPU card queue" in tr_payload["error"]
    for internal in ("whisper", "llama-server", "acestep", "yue2"):
        assert internal not in tr_payload["error"].lower()


@pytest.mark.asyncio
async def test_supervised_engine_claims_and_releases_enter_recent_and_holder_row(card):
    sup = _llama("qwen27", proc=SimpleNamespace(pid=42, returncode=None), props={"n_ctx": 4096})
    with serving_a_peer("peer-xyz"):
        sup._claim_card()

    snap = queue_snapshot()
    assert snap["free"] is False
    h = snap["holder"]
    assert h["client"] == "qwen27"
    assert isinstance(h["since"], float) and h["since"] > 0
    assert h["peer_id"] == "peer-xyz"
    assert "peer peer-xyz" in h["purpose"]

    granted = [r for r in snap["recent"] if r["event"] == "granted" and r["client"] == "qwen27"]
    assert len(granted) == 1
    assert granted[0]["peer_id"] == "peer-xyz"

    sup._stop_child = AsyncMock(side_effect=lambda: setattr(sup, "_proc", None))
    sup._stop_why = "ui_stop"
    await sup.stop()

    snap2 = queue_snapshot()
    assert snap2["free"] is True
    released = [r for r in snap2["recent"] if r["event"] == "released" and r["client"] == "qwen27"]
    assert len(released) == 1
    assert released[0]["why"] == "ui_stop"
    assert released[0]["peer_id"] == "peer-xyz"


@pytest.mark.asyncio
async def test_commands_allowed_and_busy_lease_stop_returns_error(card):
    assert "take_out_of_card_queue" in local_api.ALLOWED_COMMANDS

    class _CmdHost(CardLeaseCommandsMixin):
        pass

    host = _CmdHost()
    bad = await host.take_out_of_card_queue(where="", client="qwen27", arrival=1)
    assert bad["status"] == "error"
    bad_bool = await host.take_out_of_card_queue(where="lease_line", client="qwen27", arrival=True)
    assert bad_bool["status"] == "error"

    ok = await host.take_out_of_card_queue(where="lease_line", client="qwen27", arrival=999999)
    assert ok["status"] == "success" and ok["taken"] is False and "snapshot" in ok

    # Under Option A, stopping a busy lease returns an honest error message instead of raising.
    w = whisper()
    async with w.lease.use("dictation", wait_s=5.0):
        resp = await CoreService.stop_local_engine(SimpleNamespace(), alias=w.lease.alias)
        assert resp["status"] == "error"
        assert "busy with dictation" in resp["message"]
