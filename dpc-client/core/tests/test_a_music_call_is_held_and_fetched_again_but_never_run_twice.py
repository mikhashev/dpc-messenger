"""ADR-054 S3 part (b): a music call's `request_id` never runs twice, the owner holds the output, and
the peer fetches it again after a dropped connection (D5, D7 and its Idempotency paragraph).

The owner's door keeps each admitted call in a folder named by the peer and the request id, with a
record (`call.json`): `running` while it runs; `done` with the passport and media once the output
exists; `failed` with the class and words sent. A request for a call the door has is answered from
it (after the proof and the firewall, before the free card): `running`, the output again, or the same
failure. The record goes when the peer takes the output (ACK `received`) or cancels; otherwise it is
held for `[music] peer_result_hold_h` (24 h). At a start a call found `running` becomes failed
`owner_restarted`. Once the engine runs, a peer that leaves no longer stops the call; the peer waits
within its bound and asks again by the same request once the owner is back.

After an ACK `received` the record is gone (D5: what the door keeps "is removed with the output"),
so the same request id then is a new call; that is the choice these tests pin.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from dpc_client_core.managers import card_lease
from dpc_client_core.music import job_schemas as js
from dpc_client_core.music import peer_calls
from dpc_client_core.music import provenance as prov
from dpc_client_core.music.engine_base import MusicEngineError
from dpc_client_core.music.peer_calls import PeerCallFolder
from dpc_client_core.music.remote_engine import RemoteMusicEngine
from dpc_client_core.node_ledger import NodeLedger
from dpc_client_core.p2p_coordinator import MUSIC_BUSY_TEXT, MUSIC_NOT_ALLOWED_TEXT, MUSIC_ONE_CALL_TEXT
from tests.test_a_peer_runs_one_music_call_on_another_nodes_yue2 import (  # noqa: F401  (two_nodes is a fixture)
    BOUND, ON, OTHER, OWNER, PEER, _door, _instrumental, _request, _started, _stopped, two_nodes,
)
from tests.test_p2p_coordinator import ProvedConnection

WAV = b"RIFF" + bytes(range(256)) * 12
WAV_SHA = "sha256:" + hashlib.sha256(WAV).hexdigest()
HOLD_S = 24 * 3600.0


class _Engine:
    """An engine whose lease use is granted; with `while_waiting`, the use first runs its check as a
    waiter in the card line would."""

    KEY = "audiocpp"
    busy = False
    state = "stopped"

    def __init__(self):
        self.while_waiting = None     # what happens while the call waits for the card, before its check
        self.card_lease = SimpleNamespace(release_when_empty=lambda *a, **k: None)

    def in_use(self, *_a, check=None, **_kw):
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def use():
            if self.while_waiting is not None:
                self.while_waiting()
                await check()
            yield
        return use()

    def yue2_precision(self, _backbone):
        return SimpleNamespace(vram_mib=4852)

    def alive(self):
        return False


class Door:
    """The owner's door on a fake engine: `runs` counts engine jobs, `gate` holds a job until set,
    `outcome` (an exception) ends one, `sent` is what the door sent, in order."""

    def __init__(self, tmp_path, monkeypatch, peers=None, music=ON, **extra):
        self.coord, self.svc = _door(tmp_path, peers=peers, music=music, **extra)
        self.coord._ledger = NodeLedger(tmp_path / "ledger")
        self.engine = _Engine()
        engines = SimpleNamespace(find=lambda key: self.engine, busy_other=lambda key: None)
        self.svc._music_jobs = AsyncMock(return_value=SimpleNamespace(capabilities=None))
        self.svc._music_engine_set = MagicMock(return_value=engines)
        self.svc._music_runner_instance = None
        self.svc.settings.get = lambda section, key, default=None: default
        self.folder = PeerCallFolder(self.svc.settings.dpc_home_dir)
        self.runs = 0
        self.gate = asyncio.Event()
        self.gate.set()
        self.outcome = None
        self.during_run = None
        self.sent = []
        self.drop = None          # a predicate: that send raises, as to a peer that left
        monkeypatch.setattr(card_lease, "why_a_peer_may_not_have_the_card", lambda lease: None)
        monkeypatch.setattr(peer_calls, "rebuild_call", lambda *_a: ({}, b'{"lm_seed": 1}', 1))
        monkeypatch.setattr(peer_calls, "run_yue2_synth", self._run)
        monkeypatch.setattr(peer_calls, "engine_output_of", lambda wav, _l, **_kw: {"sha256": WAV_SHA})
        monkeypatch.setattr(prov, "device_identity", lambda *a, **k: {"gpu": "test"})
        monkeypatch.setattr(prov, "build_passport", lambda **_kw: ({"engine": "audio.cpp", "backbone": "stock"}, ""))

        async def send(_to, message):
            if self.drop is not None and self.drop(message):
                raise ConnectionError("the peer left")
            self.sent.append(message)
        self.svc.p2p_manager.send_message_to_peer = AsyncMock(side_effect=send)

    async def _run(self, _engines, _engine, _params, _body, folder, *, timeout_s, check=None):
        self.runs += 1
        self.check = check
        if self.during_run is not None:
            self.during_run()
        await self.gate.wait()
        if check is not None:
            await check()
        if self.outcome is not None:
            raise self.outcome
        wav = folder / peer_calls.OUTPUT_NAME
        wav.write_bytes(WAV)
        return {"wav": wav, "replay": {}, "latent_sha256": None, "identity": {}}

    def ask(self, request_id="call-1", who=PEER):
        return asyncio.ensure_future(self.coord.handle_music_call_request(who, _request(request_id=request_id)))

    def commands(self):
        return [m["command"] for m in self.sent]

    def statuses(self):
        return [m["payload"] for m in self.sent if m["command"] == "MUSIC_CALL_STATUS"]

    def results(self):
        return [m["payload"] for m in self.sent if m["command"] == "MUSIC_CALL_RESULT"]

    def record(self, request_id="call-1", who=PEER):
        return PeerCallFolder.read_record(self.folder.for_call(who, request_id))

    async def until(self, condition, what):
        deadline = asyncio.get_running_loop().time() + 10
        while not condition():
            assert asyncio.get_running_loop().time() < deadline, what
            await asyncio.sleep(0.01)

    async def ack(self, status="received", request_id="call-1"):
        await self.coord.handle_music_call_ack(PEER, {"request_id": request_id, "status": status})


def _hours_from_now(record):
    until = datetime.fromisoformat(record["hold_until"].replace("Z", "+00:00"))
    return (until - datetime.now(timezone.utc)).total_seconds() / 3600


# -- the same request id while the call runs ------------------------------------------------------


@pytest.mark.asyncio
async def test_the_same_request_while_its_call_runs_gets_running_and_starts_nothing(tmp_path, monkeypatch):
    door = Door(tmp_path, monkeypatch)
    door.gate.clear()
    first = door.ask()
    await door.until(lambda: door.runs == 1, "the call did not reach the engine")
    assert door.record()["state"] == "running"
    await door.coord.handle_music_call_request(PEER, _request(request_id="call-1"))
    assert door.statuses()[-1] == {"request_id": "call-1", "status": "running"}
    # A neighbouring request, another id of the same peer: still one call per peer, never queued.
    await door.coord.handle_music_call_request(PEER, _request(request_id="call-2"))
    assert door.statuses()[-1] == {"request_id": "call-2", "status": "busy", "error": MUSIC_ONE_CALL_TEXT}
    assert door.runs == 1
    door.gate.set()
    await door.until(lambda: door.results(), "no result")
    await door.ack()
    await asyncio.wait_for(first, 10)
    assert door.runs == 1 and len(door.results()) == 1 and door.folder.entries() == []


# -- a done call the peer did not take --------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["no-ack", "rejected", "send-failed"])
async def test_an_output_the_peer_did_not_take_is_held_and_sent_again_without_the_engine(tmp_path, monkeypatch,
                                                                                          ending):
    monkeypatch.setattr(peer_calls, "ACK_WAIT_S", 0.3)
    door = Door(tmp_path, monkeypatch)
    if ending == "send-failed":
        door.drop = lambda m: m["command"] == "MUSIC_MEDIA_CHUNK"
    first = door.ask()
    if ending == "rejected":
        await door.until(lambda: door.results(), "no result")
        await door.ack("rejected")
    await asyncio.wait_for(first, 10)
    record = door.record()
    assert record["state"] == "done" and record["output"] == "output.wav"
    assert record["media"]["sha256"] == WAV_SHA and record["passport"] == {"engine": "audio.cpp", "backbone": "stock"}
    assert 23.9 < _hours_from_now(record) <= 24
    assert sorted(p.name for p in door.folder.for_call(PEER, "call-1").iterdir()) == ["call.json", "output.wav"]

    door.drop = None
    sent_before = len(door.sent)
    again = door.ask()
    await door.until(lambda: len(door.results()) == 2, "not sent again")
    resent = door.sent[sent_before:]
    assert [m["command"] for m in resent][:2] == ["MUSIC_CALL_RESULT", "MUSIC_MEDIA_CHUNK"]
    assert resent[0]["payload"]["media"] == record["media"]           # the same media, from the first chunk
    assert resent[1]["payload"]["index"] == 0
    await door.ack()
    await asyncio.wait_for(again, 10)
    assert door.runs == 1                                              # never run twice
    assert len(list(door.coord._ledger.rows())) == 1                   # one served row for the call
    assert door.folder.entries() == []                                 # taken: the copy goes


@pytest.mark.asyncio
@pytest.mark.parametrize("ack", ["received", "cancelled"])
async def test_after_the_peer_took_or_cancelled_the_output_the_same_request_is_a_new_call(tmp_path, monkeypatch,
                                                                                         ack):
    door = Door(tmp_path, monkeypatch)
    first = door.ask()
    await door.until(lambda: door.results(), "no result")
    if ack == "received":
        await door.ack()
    else:
        await door.coord.handle_music_call_cancel(PEER, {"request_id": "call-1"})
    await asyncio.wait_for(first, 10)
    assert door.folder.entries() == []
    second = door.ask()
    await door.until(lambda: len(door.results()) == 2, "the new call did not run")
    await door.ack()
    await asyncio.wait_for(second, 10)
    assert door.runs == 2


@pytest.mark.asyncio
async def test_a_repeat_while_the_output_is_being_delivered_sends_it_again_from_the_start(tmp_path, monkeypatch):
    monkeypatch.setattr(peer_calls, "ACK_WAIT_S", 5.0)      # a repeat not taken fails here in seconds, not 120 s
    door = Door(tmp_path, monkeypatch)
    first = door.ask()
    await door.until(lambda: door.results(), "no result")
    assert door.record()["state"] == "done"                           # done before the first send
    await door.coord.handle_music_call_request(PEER, _request(request_id="call-1"))
    await door.until(lambda: len(door.results()) == 2, "not sent again")
    await door.ack()
    await asyncio.wait_for(first, 10)
    assert door.runs == 1 and door.folder.entries() == []
    assert door.commands().count("MUSIC_MEDIA_CHUNK") == 2


# -- a failure, and a refusal that holds nothing ------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome, status, failure_class, held", [
    (MusicEngineError("engine_failed", "boom"), "failed", "engine_failed", True),
    (asyncio.TimeoutError(), "failed", "timed_out", True),
    (MusicEngineError("card_busy", "taken"), "busy", None, False),     # busy now: a later try may run
], ids=["engine-failed", "timed-out", "busy-at-start"])
async def test_a_failed_call_asked_again_fails_the_same_way_and_runs_nothing(tmp_path, monkeypatch, outcome,
                                                                           status, failure_class, held):
    door = Door(tmp_path, monkeypatch)
    door.outcome = outcome
    await door.ask()
    first = door.statuses()[-1]
    assert first["status"] == status and first.get("class") == failure_class
    if held:
        record = door.record()
        assert record["state"] == "failed" and record["class"] == failure_class and record["error"] == first["error"]
        assert sorted(p.name for p in door.folder.for_call(PEER, "call-1").iterdir()) == ["call.json"]
    else:
        assert door.folder.entries() == []
    await door.ask()
    assert door.statuses()[-1] == first
    assert door.runs == (1 if held else 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("music, extra", [({**ON, "enabled": False}, {}), (ON, {"blocked_nodes": [PEER]})],
                         ids=["section-off", "blocked"])
async def test_a_held_call_is_not_given_to_a_peer_no_longer_allowed(tmp_path, monkeypatch, music, extra):
    monkeypatch.setattr(peer_calls, "ACK_WAIT_S", 0.2)
    door = Door(tmp_path, monkeypatch)
    await door.ask()
    assert door.record()["state"] == "done"
    from dpc_client_core.firewall import ContextFirewall
    rules = {"node_groups": {}, "blocked_nodes": [], "music": music, **extra}
    (tmp_path / "privacy_rules.json").write_text(json.dumps(rules))
    door.svc.firewall = ContextFirewall(tmp_path / "privacy_rules.json")
    await door.ask()
    assert door.statuses()[-1]["status"] == "not_allowed"
    assert door.statuses()[-1]["error"] == MUSIC_NOT_ALLOWED_TEXT
    assert len(door.results()) == 1 and door.runs == 1


# -- the peer leaves: waiting is dropped, running is finished and held ----------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["waiting-for-the-card", "running"])
async def test_a_peer_that_leaves_drops_a_waiting_call_but_a_running_one_finishes_and_is_held(tmp_path, monkeypatch,
                                                                                              when):
    door = Door(tmp_path, monkeypatch)
    peers = door.svc.p2p_manager.peers
    door.drop = lambda m: PEER not in peers
    if when == "waiting-for-the-card":
        door.engine.while_waiting = lambda: peers.pop(PEER)
    else:
        door.during_run = lambda: peers.pop(PEER)      # the run checks only the cancel, so it goes on
    await door.ask()
    if when == "waiting-for-the-card":
        assert door.runs == 0 and door.folder.entries() == [] and door.commands() == []
        return
    assert door.runs == 1 and door.record()["state"] == "done"
    peers[PEER] = ProvedConnection(PEER)
    again = door.ask()
    await door.until(lambda: door.results(), "the held output was not sent")
    await door.ack()
    await asyncio.wait_for(again, 10)
    assert door.runs == 1 and door.folder.entries() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("who, honoured", [(PEER, True), (OTHER, False)])
async def test_a_cancel_deletes_a_held_call_only_for_the_peer_whose_call_it_is(tmp_path, monkeypatch, who,
                                                                              honoured):
    monkeypatch.setattr(peer_calls, "ACK_WAIT_S", 0.2)
    door = Door(tmp_path, monkeypatch, peers={PEER: ProvedConnection(PEER), OTHER: ProvedConnection(OTHER)},
                music={**ON, "allow_nodes": [PEER, OTHER]})
    await door.ask()
    assert door.record()["state"] == "done"
    await door.coord.handle_music_call_cancel(who, {"request_id": "call-1"})
    assert (door.folder.entries() == []) is honoured


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["after-the-run", "while-it-is-put-away"])
async def test_a_cancel_between_the_run_and_the_hold_leaves_nothing_held(tmp_path, monkeypatch, when):
    # The peer gives up after the run's last check: before the delivery (nothing is sent), or after a
    # failed send while the output is being held (the hold is undone). Seen in a full suite, where a
    # slow start put the peer's bound there.
    door = Door(tmp_path, monkeypatch)

    def cancel():
        return asyncio.ensure_future(door.coord.handle_music_call_cancel(PEER, {"request_id": "call-1"}))

    if when == "after-the-run":
        real = door._run

        async def run_then_cancel(*a, **kw):
            out = await real(*a, **kw)
            await cancel()
            return out
        monkeypatch.setattr(peer_calls, "run_yue2_synth", run_then_cancel)
    else:
        def drop(message):
            if message["command"] == "MUSIC_MEDIA_CHUNK":
                cancel()             # handled at the door's next await: putting the output away
                return True
            return False
        door.drop = drop
    await asyncio.wait_for(door.ask(), 10)
    assert door.runs == 1 and door.folder.entries() == []
    assert len(door.results()) == (0 if when == "after-the-run" else 1)


# -- the start sweep and the hold's end ------------------------------------------------------------------


def _held(folder, who, request_id, state, hours_left, **fields):
    path = folder.for_call(who, request_id)
    path.mkdir(parents=True)
    record = {"request_id": request_id, "peer_id": who, "kind": "yue2.synth", "state": state, **fields}
    if state != "running":
        record["hold_until"] = (datetime.now(timezone.utc) + timedelta(hours=hours_left)).isoformat()
    PeerCallFolder.write_record(path, record)
    return path


@pytest.mark.asyncio
async def test_the_start_sweep_turns_a_running_call_into_owner_restarted_and_removes_what_is_past_or_unowned(
        tmp_path, monkeypatch):
    door = Door(tmp_path, monkeypatch)
    folder = door.folder
    cut = _held(folder, PEER, "cut", "running", 0)
    (cut / "synth.multipart.part").write_bytes(b"partial")
    kept = _held(folder, PEER, "kept", "done", 5, output="output.wav", passport={"engine": "yue2.cpp"},
                 media={"media_id": "m1", "format": "wav", "bytes": len(WAV), "sha256": WAV_SHA,
                        "chunk_bytes": peer_calls.MEDIA_CHUNK_BYTES, "chunks": 1})
    (kept / "output.wav").write_bytes(WAV)
    _held(folder, PEER, "old", "failed", -1, error="x", **{"class": "engine_failed"})
    _held(folder, PEER, "lost", "done", 5, output="output.wav")        # its output is gone: nothing to serve
    (folder.root / "no-record").mkdir()
    (folder.root / "loose.tmp").write_bytes(b"x")

    assert door.coord.sweep_music_calls() == 4
    assert sorted(folder.entries()) == sorted([cut.name, kept.name])
    record = PeerCallFolder.read_record(cut)
    assert record["state"] == "failed" and record["class"] == "owner_restarted"
    assert sorted(p.name for p in cut.iterdir()) == ["call.json"] and 23.9 < _hours_from_now(record) <= 24

    await door.ask("cut")                                               # never run again
    assert door.statuses()[-1] == {"request_id": "cut", "status": "failed", "error": peer_calls.RESTARTED_TEXT,
                                   "class": "owner_restarted"}
    served = door.ask("kept")                                           # a done output survives and is served
    await door.until(lambda: door.results(), "the kept output was not served")
    await door.ack(request_id="kept")
    await asyncio.wait_for(served, 10)
    old = door.ask("old")                                               # past its hold: a new call
    await door.until(lambda: len(door.results()) == 2, "the expired call did not run anew")
    await door.ack(request_id="old")
    await asyncio.wait_for(old, 10)
    assert door.runs == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["running", "done"])
async def test_a_record_met_by_a_request_is_owner_restarted_if_no_call_serves_it_and_gone_past_its_hold(
        tmp_path, monkeypatch, state):
    # No sweep ran: a running record this process does not serve was cut by a restart; a done one past
    # its hold reads as none and the request runs anew.
    monkeypatch.setattr(peer_calls, "ACK_WAIT_S", 0.2)
    door = Door(tmp_path, monkeypatch)
    _held(door.folder, PEER, "call-1", state, -0.01, output="output.wav")
    await door.ask()
    if state == "running":
        assert door.statuses()[-1]["class"] == "owner_restarted" and door.runs == 0
        assert door.record()["state"] == "failed"
    else:
        assert door.runs == 1 and door.record()["state"] == "done" and 23.9 < _hours_from_now(door.record())


# -- the hold setting ---------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("stored, env, hours", [
    (None, None, 24),            # the default a fresh config.ini writes
    ("2", None, 2),
    ("0.5", None, 0.5),
    ("2", "3", 3),               # DPC_MUSIC_PEER_RESULT_HOLD_H wins over the file
    ("abc", None, 24),           # bad values fall back with a warning
    ("0", None, 24),
    ("-3", None, 24),
    ("nan", None, 24),
    ("", None, 24),
], ids=["default", "set", "fraction", "env", "text", "zero", "negative", "nan", "empty"])
async def test_the_hold_is_peer_result_hold_h_with_its_default_and_a_bad_value_falls_back(
        tmp_path, monkeypatch, caplog, stored, env, hours):
    from dpc_client_core.settings import Settings

    monkeypatch.delenv("DPC_MUSIC_PEER_RESULT_HOLD_H", raising=False)
    settings = Settings(tmp_path / "home")
    assert settings.get("music", "peer_result_hold_h") == "24"
    if stored is not None:
        settings.set("music", "peer_result_hold_h", stored)
    if env is not None:
        monkeypatch.setenv("DPC_MUSIC_PEER_RESULT_HOLD_H", env)
    monkeypatch.setattr(peer_calls, "ACK_WAIT_S", 0.2)
    door = Door(tmp_path, monkeypatch)
    door.svc.settings = settings
    door.folder = PeerCallFolder(settings.dpc_home_dir)
    assert door.coord._music_hold_s() == hours * 3600
    assert ("peer_result_hold_h" in caplog.text) is (hours == 24 and stored not in (None,))
    await door.ask()
    assert abs(_hours_from_now(door.record()) - hours) < 0.05


# -- the peer's side: an output sent again is taken after the reset --------------------------------------------


@pytest.mark.asyncio
async def test_the_peer_takes_a_second_result_only_after_it_asked_again(tmp_path):
    from tests.test_p2p_coordinator import make_coordinator

    coord, _svc = make_coordinator(peers={OWNER: ProvedConnection(OWNER)})
    dest = tmp_path / "out.part"
    entry = {"future": asyncio.get_running_loop().create_future(), "dest": dest, "media": None, "received": set(),
             "passport": None, "finishing": False}
    coord._music_calls_out[(OWNER, "r1")] = entry
    media = {"media_id": "m1", "format": "wav", "bytes": len(WAV), "sha256": WAV_SHA, "chunk_bytes": 1024,
             "chunks": -(-len(WAV) // 1024)}
    result = {"request_id": "r1", "passport": {"engine": "yue2.cpp"}, "media": media}
    await coord.handle_music_call_result(OWNER, result)
    import base64
    await coord.handle_music_media_chunk(OWNER, {"request_id": "r1", "media_id": "m1", "index": 0,
                                                 "data": base64.b64encode(WAV[:1024]).decode()})
    await coord.handle_music_call_result(OWNER, {**result, "media": {**media, "media_id": "m2"}})
    assert entry["media"]["media_id"] == "m1" and entry["received"] == {0}      # a duplicate: ignored
    coord._reset_music_call_out(entry)
    assert entry["media"] is None and entry["received"] == set() and dest.read_bytes() == b""
    await coord.handle_music_call_result(OWNER, {**result, "media": {**media, "media_id": "m2"}})
    assert entry["media"]["media_id"] == "m2"                                    # taken after the reset


# -- end to end: the owner disconnects during the call -------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("cut_at, back", [
    ("running", True),           # the owner leaves while the engine runs, finishes, holds; the peer fetches
    ("chunk", True),             # the transfer drops part-way: fetched again from the start
    ("running", False),          # the owner stays gone: the peer's bound ends it, with no cancel
], ids=["during-the-run", "during-the-transfer", "owner-stays-gone"])
async def test_the_owner_finishes_a_call_its_peer_lost_and_the_peer_fetches_it_after_reconnecting(
        two_nodes, monkeypatch, cut_at, back):
    n = two_nodes
    monkeypatch.setattr(peer_calls, "MEDIA_CHUNK_BYTES", 1024)       # several chunks, so one can be lost
    owner_peers, peer_peers = n.owner_svc.p2p_manager.peers, n.peer_svc.p2p_manager.peers
    chunks_seen = []
    if not back:
        n.peer_node.runner._remote_engine = lambda node: RemoteMusicEngine(n.peer, node, wait_s=4.0)

    def link(who, message):
        """Drop a message across a cut link; cut it at the chosen moment."""
        cmd = message["command"]
        if who == OWNER and cmd == "MUSIC_MEDIA_CHUNK":
            chunks_seen.append(message["payload"]["index"])
        cut = ((cut_at == "running" and who == OWNER and cmd == "MUSIC_CALL_STATUS"
                and message["payload"]["status"] == "running" and len(n.net.payloads("MUSIC_CALL_REQUEST")) == 1)
               or (cut_at == "chunk" and who == OWNER and cmd == "MUSIC_MEDIA_CHUNK" and len(chunks_seen) == 3
                   and len(n.net.payloads("MUSIC_CALL_REQUEST")) == 1))
        if cut:
            owner_peers.pop(PEER, None)
            peer_peers.pop(OWNER, None)
        there = owner_peers if who == OWNER else peer_peers
        return (PEER if who == OWNER else OWNER) not in there
    n.net.drop = link
    await _started(n)
    try:
        job = n.peer_node.propose(_instrumental())
        loop = asyncio.get_running_loop()
        deadline = loop.time() + BOUND
        folder = PeerCallFolder(n.owner_home)
        # The owner finishes without the peer and holds the output.
        while not (folder.entries() and (PeerCallFolder.read_record(folder.root / folder.entries()[0]) or {})
                   .get("state") == "done" and not n.owner._music_calls_served):
            assert loop.time() < deadline, "the owner did not finish and hold the call"
            await asyncio.sleep(0.02)
        if back:
            owner_peers[PEER] = ProvedConnection(PEER)
            peer_peers[OWNER] = ProvedConnection(OWNER)
        done = await n.peer_node.wait_for(job["id"])
        await n.net.settle()
        requests = n.net.payloads("MUSIC_CALL_REQUEST")
        if back:
            assert done["state"] == js.REVIEW, done.get("state_reason")
            [take] = n.peer_node.store.list_takes(job["id"])
            assert len(requests) == 2 and requests[0] == requests[1]       # the same request, the same id
            assert len(list(n.saw.glob("*-tasks-run.json"))) == 1              # the engine ran once
            assert len(list(n.owner._ledger.rows())) == 1 and len(list(n.peer._ledger.rows())) == 1
            assert folder.entries() == []                                  # taken: the owner's copy goes
            assert n.net.payloads("MUSIC_CALL_ACK")[-1]["status"] == "received"
            if cut_at == "chunk":
                assert chunks_seen.count(0) == 2                           # fetched again from the first chunk
        else:
            assert done["state"] == js.FAILED and "did not finish the call within 4 s" in done["state_reason"]
            assert len(requests) == 1 and "MUSIC_CALL_CANCEL" not in n.net.commands(PEER)
            assert len(folder.entries()) == 1                              # held for a later fetch
    finally:
        owner_peers[PEER] = ProvedConnection(PEER)
        peer_peers[OWNER] = ProvedConnection(OWNER)
        await n.rig.yue2.stop("ui_stop")     # a call a broken rule left running would hold the teardown
        await _stopped(n)
