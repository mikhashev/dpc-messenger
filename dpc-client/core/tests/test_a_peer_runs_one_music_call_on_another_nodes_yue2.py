"""ADR-054 S2 (with Amendments 1 and 2): one `yue2.synth` call end to end.

The peer's job runs on the peer; its yue2.cpp step is one typed call per variant to the owner's
node. The owner's door checks the proved key first, then the firewall `music` section for the step
and its adapters, then that the card is free for a guest (Amendment 2: refused at once, never
queued), one call per peer, and rebuilds the engine request itself (D3). The output travels as a
WAV in hash-checked chunks with a passport; the owner deletes its copy on the peer's ACK or cancel,
and holds it otherwise (S3, tests/test_a_music_call_is_held_and_fetched_again_but_never_run_twice.py). The peer's take carries `computed_on`, a licence computed from its own table, and the
owner's word beside it as `asserted_by`. One served row on the owner, one consumed row on the peer.

Two coordinators talk through a fake network that delivers every message as its own task, as the
p2p manager does; the owner runs the fake yue2.cpp server (`_fake_yue2_server.py`).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from dpc_client_core.firewall import ContextFirewall
from dpc_client_core.managers import card_lease
from dpc_client_core.managers import llama_server_supervisor as sup
from dpc_client_core.music import job_schemas as js
from dpc_client_core.music import provenance as prov
from dpc_client_core.music.capabilities import EngineStatus, MusicCapabilities, merge_peer_reports
from dpc_client_core.music.engines import MusicEngines
from dpc_client_core.music.identity import MediaTools
from dpc_client_core.music.jobs import MusicJobStore
from dpc_client_core.music.library import MusicLibrary
from dpc_client_core.music.peer_calls import CALL_PARAM_KEYS, PeerCallFolder, call_params_of
from dpc_client_core.music.remote_engine import (
    RemoteCallFailed, RemoteMusicEngine, remote_job_params, remote_take_facts,
)
from dpc_client_core.music.runner import MusicJobRunner
from dpc_client_core.node_ledger import NodeLedger
from dpc_client_core.p2p_coordinator import MUSIC_BUSY_TEXT, MUSIC_NOT_ALLOWED_TEXT, MUSIC_ONE_CALL_TEXT
from dpc_protocol.protocol import REFUSAL_IDENTITY_UNPROVED, REFUSAL_NOT_ALLOWED
from tests._acestep_helpers import fake_flac, fake_loudness, fake_qa
from tests._yue2_helpers import DualRig, install_both, yue2_env
from tests.test_an_instrumental_yue2_job_runs_with_the_instrumental_adapter_or_falls_back_to_acestep import (
    INST, install_instrumental,
)
from tests.test_p2p_coordinator import ProvedConnection, make_coordinator

PEER = "dpc-node-" + "a" * 32
OWNER = "dpc-node-" + "c" * 32
OTHER = "dpc-node-" + "d" * 32
OWNER_DEVICE = {"gpu": "Owner Test GPU", "driver": "1.0", "source": "test"}
ON = {"enabled": True, "allow_nodes": [PEER], "allow_groups": [], "steps": ["yue2.synth"], "adapters": [INST]}
BOUND = 60.0
BUSY_PAUSE = 0.3       # the peer's pause between busy retries, short for the tests

ROUTES = {
    "MUSIC_CALL_REQUEST": "handle_music_call_request",
    "MUSIC_CALL_STATUS": "handle_music_call_status",
    "MUSIC_CALL_RESULT": "handle_music_call_result",
    "MUSIC_MEDIA_CHUNK": "handle_music_media_chunk",
    "MUSIC_CALL_ACK": "handle_music_call_ack",
    "MUSIC_CALL_CANCEL": "handle_music_call_cancel",
    "MUSIC_CAPABILITIES_RESPONSE": "handle_music_capabilities_response",
}


def _firewall(tmp_path, music=ON, **extra):
    rules = {"node_groups": {}, "blocked_nodes": [], "music": music, **extra}
    path = tmp_path / "privacy_rules.json"
    path.write_text(json.dumps(rules))
    return ContextFirewall(path)


class Net:
    """Two coordinators and the messages between them, each delivered as its own task."""

    def __init__(self):
        self.sent: list = []
        self.tasks: set = set()
        self.drop = None    # a predicate: that message's send raises, as to a peer that left

    def wire(self, svc, me, coord_there):
        async def send(_to, message):
            self.sent.append((me, message))
            if self.drop is not None and self.drop(me, message):
                raise ConnectionError("the peer left")
            task = asyncio.get_running_loop().create_task(self._route(coord_there, me, message))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
        svc.p2p_manager.send_message_to_peer = AsyncMock(side_effect=send)

    @staticmethod
    async def _route(coord, sender, message):
        cmd, payload = message["command"], message.get("payload") or {}
        if cmd == "MUSIC_CAPABILITIES_REQUEST":
            await coord.handle_music_capabilities_request(sender, payload.get("request_id"))
        else:
            await getattr(coord, ROUTES[cmd])(sender, payload)

    async def settle(self, within_s: float = 120.0):
        # Bounded: a message exchange that never ends fails here with what is still running, instead
        # of hanging the suite (once in a full run, 2026-12-12).
        deadline = asyncio.get_running_loop().time() + within_s
        rounds = 0
        while self.tasks:
            rounds += 1
            left = deadline - asyncio.get_running_loop().time()
            if left <= 0:
                pending = "\n".join(f"{t!r}: {t.get_stack(limit=8)!r}" for t in self.tasks)
                raise AssertionError(f"the net did not settle in {within_s:g} s ({rounds} rounds, "
                                     f"{len(self.sent)} messages); still running:\n{pending}")
            await asyncio.wait(list(self.tasks), timeout=left)

    def commands(self, who=None):
        return [m["command"] for w, m in self.sent if who is None or w == who]

    def payloads(self, command):
        return [m["payload"] for _w, m in self.sent if m["command"] == command]


class _NoEngine:
    """The peer has no music engine of its own (D9): only the key the registry needs."""
    KEY = "yue2"
    busy = False
    state = "not_installed"

    def status(self):
        return EngineStatus(state="not_installed", reason="no yue2.cpp here", engine_id="yue2.cpp", key="yue2")

    def alive(self):
        return False


class Peer:
    """The peer's own job store, library and runner, with no engine, calling the owner."""

    def __init__(self, home: Path, coord):
        self.home = home
        self.coord = coord
        self.store = MusicJobStore(home, capabilities=MusicCapabilities(_NoEngine().status))
        self.store.open()
        self.library = MusicLibrary(home, tools=MediaTools(ffmpeg=None, ffprobe=None), save_delay_s=0.01)
        self.runner = MusicJobRunner(
            self.store, MusicEngines.of(_NoEngine()), self._library, dpc_home=home, converter=fake_flac,
            card_poll_s=0.05, engine_poll_s=0.02, loudness_meter=fake_loudness, qa_meter=fake_qa,
            device_probe=lambda: {"gpu": "none", "driver": "none"},
            remote_engine=lambda node: RemoteMusicEngine(coord, node, wait_s=BOUND, name="Studio box"),
            remote_busy_pause_s=BUSY_PAUSE)

    async def _library(self):
        return self.library

    def report(self):
        return self.coord.peer_music_reports().get(OWNER)

    def propose(self, params, requested_by=None):
        job = self.store.create_job(
            "generate_from_text", params, requested_by=requested_by,
            compute={"kind": "remote_node", "node_id": OWNER},
            compute_check=lambda p: remote_job_params(p, self.report(), OWNER, at="2026-12-11T00:00:00Z"))
        self.runner.wake()
        return job

    async def wait_for(self, job_id, states=(js.REVIEW, js.FAILED, js.CANCELLED, js.UNSUPPORTED)):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + BOUND
        while True:
            job = self.store.get_job(job_id)
            if job["state"] in states and self.runner.current_job_id != job_id:
                return job
            if loop.time() > deadline:
                raise AssertionError(f"job {job_id} is {job['state']} ({job.get('state_reason')})")
            await asyncio.sleep(0.02)


@pytest.fixture
def two_nodes(tmp_path, monkeypatch):
    """The owner (fake yue2.cpp with the instrumental adapter, sharing yue2.synth with PEER) and the
    peer (no engine), wired through `Net`, each with its own ledger."""
    owner_home, peer_home = tmp_path / "owner", tmp_path / "peer"
    install_both(owner_home)
    install_instrumental(owner_home)
    yue2_env(monkeypatch, record=tmp_path / "engine-saw")
    monkeypatch.setattr(prov, "device_identity", lambda *a, **k: dict(OWNER_DEVICE))
    rig = DualRig(owner_home, start_runner=False)
    owner, owner_svc = make_coordinator(peers={PEER: ProvedConnection(PEER)})
    peer, peer_svc = make_coordinator(peers={OWNER: ProvedConnection(OWNER)})
    owner_svc.firewall = _firewall(tmp_path)
    owner_svc.settings.dpc_home_dir = owner_home
    owner_svc._music_jobs = AsyncMock(return_value=rig.store)
    owner_svc._music_engine_set = MagicMock(return_value=rig.engines)
    owner_svc._music_runner_instance = rig.runner
    owner_svc._music_qc_judge_alias = MagicMock(return_value=None)
    peer_svc.peer_metadata[OWNER] = {"name": "Studio box"}
    owner._ledger = NodeLedger(tmp_path / "owner-ledger")
    peer._ledger = NodeLedger(tmp_path / "peer-ledger")
    net = Net()
    net.wire(owner_svc, OWNER, peer)
    net.wire(peer_svc, PEER, owner)
    return SimpleNamespace(rig=rig, owner=owner, owner_svc=owner_svc, peer=peer, peer_svc=peer_svc, net=net,
                           peer_node=Peer(peer_home, peer), owner_home=owner_home, saw=tmp_path / "engine-saw",
                           tmp=tmp_path)


async def _started(n):
    await n.rig.library.open()
    await n.peer_node.library.open()
    assert (await n.peer.request_music_capabilities_from_peer(OWNER, timeout=5))["status"] == "success"
    n.peer_node.runner.start()


async def _stopped(n):
    await n.net.settle()
    await n.peer_node.runner.stop()
    await n.rig.runner.stop()
    await n.rig.engines.shutdown()
    await n.peer_node.library.stop()
    await n.rig.library.stop()


def _instrumental(**over):
    return {"lyrics": None, "style": "warm piano, slow", "variants": 1, "duration_s": 30, "seed": 4242,
            "engine": "yue2", **over}


AGENT_ASKS = {"kind": "agent", "agent_id": "agent-p", "conversation_id": "peer_chat", "turn_id": "t1"}


def _sidecar(take):
    from urllib.parse import urlparse
    from urllib.request import url2pathname
    path = Path(url2pathname(urlparse(take["file"]["uri"]).path))
    return json.loads(path.with_suffix(".json").read_text(encoding="utf-8")), path


# -- the call end to end -------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_one_instrumental_made_on_the_owner_lands_in_the_peers_library_with_its_licence(two_nodes):
    n = two_nodes
    await _started(n)
    try:
        job = n.peer_node.propose(_instrumental(), requested_by=AGENT_ASKS)
        assert job["state"] == js.QUEUED and job["compute"] == {"kind": "remote_node", "node_id": OWNER}
        assert job["engine_choice"]["adapters"] == [INST]          # the node's shared instrumental adapter
        done = await n.peer_node.wait_for(job["id"])
        assert done["state"] == js.REVIEW, done.get("state_reason")
        await n.net.settle()

        [take] = n.peer_node.store.list_takes(job["id"])
        record, flac = _sidecar(take)
        assert flac.is_file() and take["library_track_id"]
        assert record["computed_on"] == {"kind": "remote_node", "node_id": OWNER}
        assert record["engine"] == "yue2.cpp" and record["device"] == OWNER_DEVICE
        assert record["licence"] == prov.licence_record("yue2.cpp", backbone="stock",
                                                        adapters=record["adapters"])
        assert record["licence"]["non_commercial"] is True
        assert record["asserted_by"]["node_id"] == OWNER
        assert record["asserted_by"]["reported_licences"]["key"] == record["licence"]["key"]

        # The owner kept nothing: its door folder is empty and no job of the peer's is on it.
        assert PeerCallFolder(n.owner_home).entries() == []
        assert n.rig.store.list_jobs() == []
        # No chat line: only the music commands crossed, and no file transfer was started.
        assert set(n.net.commands()) <= {"MUSIC_CAPABILITIES_REQUEST", "MUSIC_CAPABILITIES_RESPONSE",
                                         "MUSIC_CALL_REQUEST", "MUSIC_CALL_STATUS", "MUSIC_CALL_RESULT",
                                         "MUSIC_MEDIA_CHUNK", "MUSIC_CALL_ACK"}
        n.owner_svc.file_transfer_manager.assert_not_called()
        assert n.net.payloads("MUSIC_CALL_ACK")[0]["status"] == "received"

        # The ledger pair (D6): served on the owner, consumed on the peer, unpriced (Q4).
        [served] = list(n.owner._ledger.rows())
        assert (served["caller"], served["caller_kind"], served["route"], served["alias"]) == (
            PEER, "peer", "local", "music:yue2.synth")
        assert served["prompt_tokens"] is None and served.get("tariff_in") is None and served["peer_proved"] is True
        [consumed] = list(n.peer._ledger.rows())
        assert (consumed["caller"], consumed["caller_kind"], consumed["route"], consumed["served_by"]) == (
            "agent-p", "agent", "peer", OWNER)
        assert consumed["cost_amount"] is None and consumed["cost_unpriced_reason"]
    finally:
        await _stopped(n)


@pytest.mark.asyncio
async def test_the_licence_of_a_remote_take_equals_a_local_take_made_with_the_same_engine(two_nodes):
    n = two_nodes
    await _started(n)
    try:
        remote_job = n.peer_node.propose(_instrumental())
        assert (await n.peer_node.wait_for(remote_job["id"]))["state"] == js.REVIEW
        await n.net.settle()
        [remote_take] = n.peer_node.store.list_takes(remote_job["id"])
        remote, _ = _sidecar(remote_take)

        n.rig.runner.start()
        local_job = n.rig.propose(_instrumental())
        local_done = await n.rig.wait_for(local_job["id"], (js.REVIEW, js.FAILED))
        assert local_done["state"] == js.REVIEW, local_done.get("state_reason")
        [local_take] = n.rig.store.list_takes(local_job["id"])
        local, _ = _sidecar(local_take)

        assert remote["licence"] == local["licence"]
        assert "computed_on" not in local and "asserted_by" not in local
        # A person's job writes its consumed row as caller kind `owner`, with no caller id.
        [consumed] = list(n.peer._ledger.rows())
        assert (consumed["caller"], consumed["caller_kind"], consumed["route"], consumed["served_by"]) == (
            None, "owner", "peer", OWNER)
    finally:
        await _stopped(n)


@pytest.mark.asyncio
async def test_no_body_or_record_of_the_peer_reaches_the_owner_beyond_the_typed_params(two_nodes):
    n = two_nodes
    await _started(n)
    try:
        params = _instrumental(lyrics="[verse]\nsome words here\n", lyrics_prep={"marked": True, "note": "peer only"})
        job = n.peer_node.propose(params, requested_by=AGENT_ASKS)
        assert (await n.peer_node.wait_for(job["id"]))["state"] == js.REVIEW
        await n.net.settle()
        [request] = n.net.payloads("MUSIC_CALL_REQUEST")
        assert set(request) == {"request_id", "kind", "params", "seed", "variant"}
        assert set(request["params"]) <= set(CALL_PARAM_KEYS)
        wire = json.dumps(request)
        for word in ("lyrics_prep", "peer only", "agent-p", "peer_chat", "variants", "synth_model", "steps"):
            assert word not in wire, word
        # What the engine got is the owner's own body: its steps, batch 1, the variant's seed.
        [body] = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(n.saw.glob("*-synth.json"))]
        assert body["steps"] == js.YUE2_STEPS and body["synth_batch_size"] == 1 and body["lm_batch_size"] == 1
        assert body["seed"] == body["lm_seed"] == 4242 and body["lyrics"] == params["lyrics"]
    finally:
        await _stopped(n)


# -- the door: refusals, in order ----------------------------------------------------------------


def _door(tmp_path, peers=None, music=ON, **extra):
    coord, svc = make_coordinator(peers=peers if peers is not None else {PEER: ProvedConnection(PEER)})
    svc.firewall = _firewall(tmp_path, music, **extra)
    svc.settings.dpc_home_dir = tmp_path / "home"
    return coord, svc


def _status(svc):
    msg = svc.p2p_manager.send_message_to_peer.call_args[0][1]
    assert msg["command"] == "MUSIC_CALL_STATUS"
    return msg["payload"]


def _request(**over):
    return {"request_id": "call-1", "kind": "yue2.synth", "params": call_params_of(js.normalize_params_from_text(
        _instrumental(adapters=[{"name": INST, "music": 1.0, "sound": 1.0}]))), "seed": 1, "variant": 1, **over}


class _Conn:
    def __init__(self, connection_type):
        self.connection_type = connection_type


@pytest.mark.asyncio
@pytest.mark.parametrize("connection", [_Conn("webrtc"), _Conn("relay"), None])
async def test_an_unproved_key_is_refused_before_any_rule_or_engine_is_read(tmp_path, connection):
    coord, svc = make_coordinator(peers={PEER: connection} if connection is not None else {})
    svc._music_jobs = AsyncMock(side_effect=AssertionError("no engine may be read"))
    await coord.handle_music_call_request(PEER, _request())
    svc.firewall.can_request_music.assert_not_called()
    payload = _status(svc)
    assert payload["status"] == "not_allowed" and payload["code"] == REFUSAL_IDENTITY_UNPROVED


@pytest.mark.asyncio
@pytest.mark.parametrize("music, extra, request_over", [
    ({**ON, "enabled": False}, {}, {}),                                   # off
    ({**ON, "allow_nodes": [OTHER]}, {}, {}),                             # not listed
    (ON, {"blocked_nodes": [PEER]}, {}),                                  # blocked, though listed
    ({**ON, "steps": ["acestep.generate"]}, {}, {}),                      # the step is not shared
    ({**ON, "adapters": []}, {}, {}),                                     # the adapter is not shared
    (ON, {}, {"kind": "yue2.synthh"}),                                    # no such step
], ids=["off", "unlisted", "blocked", "step-unshared", "adapter-unshared", "unknown-kind"])
async def test_a_peer_not_admitted_for_the_step_and_its_adapters_gets_one_refusal(tmp_path, music, extra,
                                                                                    request_over):
    coord, svc = _door(tmp_path, music=music, **extra)
    svc._music_jobs = AsyncMock(side_effect=AssertionError("no engine may be read"))
    await coord.handle_music_call_request(PEER, _request(**request_over))
    assert _status(svc) == {"request_id": "call-1", "status": "not_allowed", "error": MUSIC_NOT_ALLOWED_TEXT,
                            "code": REFUSAL_NOT_ALLOWED}


class _Lease:
    _granted = False
    _draining = False
    state = "free"


def _free_engine():
    engine = SimpleNamespace(KEY="yue2", busy=False, state="stopped", card_lease=_Lease())
    engines = SimpleNamespace(find=lambda key: engine if key == "yue2" else None, busy_other=lambda key: None)
    return engine, engines


@pytest.mark.asyncio
@pytest.mark.parametrize("busy", ["owner_job", "engine_busy", "lease_says_busy"])
async def test_a_call_is_refused_at_once_while_anything_of_the_owner_holds_or_waits_for_the_card(
        tmp_path, monkeypatch, busy):
    coord, svc = _door(tmp_path)
    engine, engines = _free_engine()
    svc._music_jobs = AsyncMock(return_value=SimpleNamespace(capabilities=None))
    svc._music_engine_set = MagicMock(return_value=engines)
    svc._music_runner_instance = SimpleNamespace(has_pending_card_jobs=lambda: busy == "owner_job")
    engine.busy = busy == "engine_busy"
    monkeypatch.setattr(card_lease, "why_a_peer_may_not_have_the_card",
                        lambda lease: "a request on this node is waiting for the card" if busy == "lease_says_busy"
                        else None)
    serve = AsyncMock()
    monkeypatch.setattr(coord, "_serve_music_call", serve)
    await coord.handle_music_call_request(PEER, _request())
    assert _status(svc) == {"request_id": "call-1", "status": "busy", "error": MUSIC_BUSY_TEXT}
    serve.assert_not_awaited()
    assert coord._music_calls_in == {}


@pytest.mark.asyncio
async def test_a_second_call_of_the_same_peer_is_refused_while_its_first_has_not_ended(tmp_path, monkeypatch):
    coord, svc = _door(tmp_path)
    engine, engines = _free_engine()
    svc._music_jobs = AsyncMock(return_value=SimpleNamespace(capabilities=None))
    svc._music_engine_set = MagicMock(return_value=engines)
    svc._music_runner_instance = None
    monkeypatch.setattr(card_lease, "why_a_peer_may_not_have_the_card", lambda lease: None)
    coord._music_calls_in[PEER] = "earlier-call"
    await coord.handle_music_call_request(PEER, _request(request_id="call-2"))
    assert _status(svc) == {"request_id": "call-2", "status": "busy", "error": MUSIC_ONE_CALL_TEXT}
    assert coord._music_calls_in == {PEER: "earlier-call"}       # the first call's place is untouched


# -- the free-card rule ----------------------------------------------------------------------------


class _Holder:
    """A holder on the card as `why_a_peer_may_not_swap` reads one."""

    def __init__(self, alias="llama-local", busy=False):
        self.alias = alias
        self._draining = False
        self._busy = busy

    def _busy_for_the_card(self, state):
        return self._busy


def test_the_card_is_free_for_a_peer_only_with_no_owner_waiting_and_no_busy_or_unswappable_holder(monkeypatch):
    async def nothing(_why):
        return "nothing_to_give"
    lease = card_lease.CardLease("music:test", kind="music", engine="yue2.cpp", display="test engine",
                                 vram_mib=None, yield_cost="engine", on_yield=nothing)
    assert card_lease.why_a_peer_may_not_have_the_card(lease) is None               # nothing on the card
    monkeypatch.setattr(sup, "swap_policy", lambda: (True, 0))
    monkeypatch.setattr(sup, "_live_claims", lambda: [(_Holder(busy=True), "running")])
    assert "busy" in card_lease.why_a_peer_may_not_have_the_card(lease)              # an engine answering
    monkeypatch.setattr(sup, "_live_claims", lambda: [(_Holder(), "running")])
    monkeypatch.setattr(sup, "swap_policy", lambda: (False, 0))
    assert "swapping" in card_lease.why_a_peer_may_not_have_the_card(lease)          # idle, swap off
    monkeypatch.setattr(sup, "swap_policy", lambda: (True, 0))
    assert card_lease.why_a_peer_may_not_have_the_card(lease) is None               # idle, swap on
    sup._CARD_QUEUE.append(SimpleNamespace(arrival=1, alias="llama-local"))
    assert "waiting" in card_lease.why_a_peer_may_not_have_the_card(lease)           # an owner waits


# -- the owner's copy after a failed send ----------------------------------------------------------


@pytest.mark.asyncio
async def test_the_owners_copy_goes_when_the_peer_gives_up_after_a_failed_send_and_its_job_fails_with_a_reason(
        two_nodes):
    # The send fails, so the owner holds the output (S3); the peer, still connected, hears nothing,
    # gives up at its bound and cancels, and the cancel deletes the held copy.
    n = two_nodes
    n.net.drop = lambda who, message: who == OWNER and message["command"] == "MUSIC_MEDIA_CHUNK"
    n.peer_node.runner._remote_engine = lambda node: RemoteMusicEngine(n.peer, node, wait_s=3.0)
    await _started(n)
    try:
        job = n.peer_node.propose(_instrumental())
        done = await n.peer_node.wait_for(job["id"])
        await n.net.settle()
        assert done["state"] == js.FAILED and "did not finish the call within" in done["state_reason"]
        await n.net.settle()
        assert n.net.commands(PEER).count("MUSIC_CALL_CANCEL") == 1
        assert PeerCallFolder(n.owner_home).entries() == []
        assert n.net.payloads("MUSIC_CALL_ACK") == []
        assert n.peer_node.store.list_takes(job["id"]) == []
        assert not list((n.peer_node.home / "music" / "generated" / job["id"]).glob("*.part"))
    finally:
        await _stopped(n)


def test_the_door_folder_is_swept_at_a_start_and_a_neighbouring_file_goes_too(tmp_path):
    # A folder with no record belongs to no call; the held calls are S3's sweep tests.
    folder = PeerCallFolder(tmp_path)
    call = folder.for_call(PEER, "call-1")
    call.mkdir(parents=True)
    (call / "output.wav").write_bytes(b"RIFF")
    (folder.root / "stray.part").write_bytes(b"x")
    assert folder.sweep(3600.0) == (2, 0) and folder.entries() == []
    assert PeerCallFolder(tmp_path / "never-made").sweep(3600.0) == (0, 0)


# -- the peer: what it accepts and what it builds --------------------------------------------------


REPORT = {"name": "Studio box", "steps": {"yue2.synth": {"status": "shared", "state": "running"}},
          "adapters": [{"name": INST, "kind": "instrumental"}, {"name": "voice-a", "kind": "voice", "note": "local"}]}


def test_an_instrumental_takes_the_nodes_shared_instrumental_adapter_or_is_refused_with_the_reason():
    params = js.normalize_params_from_text(_instrumental())
    out, choice, reason = remote_job_params(params, REPORT, OWNER, at="t")
    assert reason is None and choice["adapters"] == [INST] and choice["fallback"] is None
    assert out["adapters"] == [{"name": INST, "music": 1.0, "sound": 1.0}]
    without = {**REPORT, "adapters": [REPORT["adapters"][1]]}
    _out, choice, reason = remote_job_params(params, without, OWNER, at="t")
    assert choice is None and "does not share" in reason and "instrumental adapter" in reason
    sung = js.normalize_params_from_text(_instrumental(lyrics="[verse]\nla la\n"))
    out, choice, reason = remote_job_params(sung, without, OWNER, at="t")
    assert (choice, reason, out["adapters"]) == (None, None, [])


def test_a_step_or_adapter_the_node_does_not_share_or_another_engine_is_refused_before_the_job_runs():
    params = js.normalize_params_from_text(_instrumental())
    for report, words in [
        (None, "has not said"),
        ({**REPORT, "steps": {"yue2.synth": {"status": "not_shared"}}}, "does not share YuE2"),
        ({**REPORT, "steps": {"yue2.synth": {"status": "unavailable", "state": "not_installed"}}}, "not_installed"),
    ]:
        assert words in remote_job_params(params, report, OWNER, at="t")[2]
    ace = js.normalize_params_from_text({"lyrics": None, "style": "x", "engine": "acestep"})
    assert "only YuE2" in remote_job_params(ace, REPORT, OWNER, at="t")[2]
    with pytest.raises(js.ParamsError):
        remote_job_params({**params, "adapters": [{"name": "voice-b", "music": 1.0, "sound": 1.0}]}, REPORT, OWNER,
                          at="t")


def _passport(backbone="stock"):
    identity = {"engine": "yue2.cpp", "version": "e646d52 (2026-11-17)",
                "models": {"backbone": {"file": "YuE2-3B-Q8_0.gguf", "sha256": "sha256:" + "2" * 64, "bytes": 5,
                                        "choice": backbone}},
                "adapters": [{"name": INST, "source": {"file": "ar_lora_inst_v3abc.bf16.safetensors"}}]}
    passport, _ = prov.build_passport(
        engine="yue2.cpp", identity=identity, device=OWNER_DEVICE,
        engine_output={"format": "wav24", "sample_rate": 48000, "channels": 2, "bits": 24, "duration_s": 1.0,
                       "sha256": "sha256:" + "3" * 64, "latent_sha256": None},
        replay={"sent": {"style": "x", "lyrics": "", "seed": 5, "lm_seed": 5}, "replay": {"semantic_tokens": "1,2"},
                "lm_seed": 5, "backbone": backbone})
    return passport


@pytest.mark.parametrize("backbone, key_has, non_commercial", [
    ("stock", "cc-by-nc-4.0", True),
    ("future-backbone", "unknown", True),       # the adapter is still non-commercial
])
def test_the_peer_reads_the_licence_from_its_own_table_by_the_names_the_passport_carries(backbone, key_has,
                                                                                        non_commercial):
    facts = remote_take_facts(OWNER, _passport(backbone))
    licence = prov.licence_record("yue2.cpp", backbone=facts["backbone"], adapters=facts["identity"]["adapters"])
    assert key_has in licence["key"] and licence["non_commercial"] is non_commercial
    assert facts["computed_on"] == {"kind": "remote_node", "node_id": OWNER}
    assert facts["asserted_by"]["reported_licences"]["key"] == _passport(backbone)["licence"]["key"]


def test_a_backbone_the_peer_does_not_know_with_no_adapter_is_unknown_not_free():
    passport = _passport("future-backbone")
    passport["adapters"] = []
    facts = remote_take_facts(OWNER, passport)
    licence = prov.licence_record("yue2.cpp", backbone=facts["backbone"], adapters=facts["identity"]["adapters"])
    assert "unknown" in licence["key"] and licence["non_commercial"] is None


def test_a_passport_that_is_not_yue2_or_lacks_its_request_is_refused():
    with pytest.raises(RemoteCallFailed):
        remote_take_facts(OWNER, {**_passport(), "engine": "acestep.cpp"})
    broken = _passport()
    broken["sent"] = {"style": "x"}
    with pytest.raises(RemoteCallFailed):
        remote_take_facts(OWNER, broken)


def test_the_export_withholds_the_node_a_take_was_made_on():
    rec = {"node_id": PEER, "computed_on": {"kind": "remote_node", "node_id": OWNER},
           "asserted_by": {"node_id": OWNER, "reported_licences": None}}
    out = prov.withhold_for_export(rec)
    assert out["computed_on"] == {"kind": "remote_node", "node_id": prov.NODE_ID_WITHHELD}
    assert out["asserted_by"]["node_id"] == prov.NODE_ID_WITHHELD and rec["computed_on"]["node_id"] == OWNER
    assert prov.withhold_for_export({"node_id": PEER}).get("computed_on") is None


@pytest.mark.asyncio
async def test_an_output_whose_bytes_do_not_match_its_hash_is_rejected_and_not_kept(tmp_path):
    coord, svc = make_coordinator(peers={OWNER: ProvedConnection(OWNER)})
    sent = []

    async def owner_answers(_to, message):
        sent.append(message)
        if message["command"] != "MUSIC_CALL_REQUEST":
            return
        rid = message["payload"]["request_id"]
        media = {"media_id": "m1", "format": "wav", "bytes": 4, "sha256": "sha256:" + "0" * 64, "chunk_bytes": 4,
                 "chunks": 1}
        await coord.handle_music_call_status(OWNER, {"request_id": rid, "status": "running"})
        await coord.handle_music_call_result(OWNER, {"request_id": rid, "passport": _passport(), "media": media})
        await coord.handle_music_media_chunk(OWNER, {"request_id": rid, "media_id": "m1", "index": 0,
                                                     "data": "UklGRg=="})
    svc.p2p_manager.send_message_to_peer = AsyncMock(side_effect=owner_answers)
    dest = tmp_path / "out.part"
    answer = await coord.request_music_call(OWNER, kind="yue2.synth", params={}, seed=1, variant=1, dest=dest,
                                            timeout_s=5)
    assert answer["status"] == "error" and "does not match its hash" in answer["error"]
    assert [m["payload"]["status"] for m in sent if m["command"] == "MUSIC_CALL_ACK"] == ["rejected"]
    assert not dest.exists() and coord._music_calls_out == {}


@pytest.mark.asyncio
async def test_a_busy_owner_ends_the_call_with_its_words_and_another_node_cannot_answer_for_it(tmp_path):
    coord, svc = make_coordinator(peers={OWNER: ProvedConnection(OWNER), OTHER: ProvedConnection(OTHER)})

    async def answers(_to, message):
        rid = message["payload"]["request_id"]
        await coord.handle_music_call_status(OTHER, {"request_id": rid, "status": "failed", "error": "not me"})
        assert (OWNER, rid) in coord._music_calls_out
        await coord.handle_music_call_status(OWNER, {"request_id": rid, "status": "busy", "error": MUSIC_BUSY_TEXT})
    svc.p2p_manager.send_message_to_peer = AsyncMock(side_effect=answers)
    with pytest.raises(RemoteCallFailed) as err:
        await RemoteMusicEngine(coord, OWNER, name="Studio box").yue2_synth(
            js.normalize_params_from_text(_instrumental()), seed=1, variant=1, dest=tmp_path / "o.part")
    assert err.value.message == f"node Studio box: {MUSIC_BUSY_TEXT}"


@pytest.mark.asyncio
@pytest.mark.parametrize("connection", [_Conn("webrtc"), None])
async def test_the_peer_calls_only_a_node_whose_key_is_proved(tmp_path, connection):
    coord, svc = make_coordinator(peers={OWNER: connection} if connection is not None else {})
    answer = await coord.request_music_call(OWNER, kind="yue2.synth", params={}, seed=1, variant=1,
                                            dest=tmp_path / "o.part", timeout_s=1)
    assert answer["status"] == "error"
    svc.p2p_manager.send_message_to_peer.assert_not_called()


# -- the store, the report and the wiring ------------------------------------------------------------


def test_a_job_on_another_node_keeps_its_engine_word_and_records_compute(tmp_path):
    store = MusicJobStore(tmp_path, capabilities=MusicCapabilities(_NoEngine().status))
    store.open()
    job = store.create_job("generate_from_text", _instrumental(), compute={"kind": "remote_node", "node_id": OWNER},
                           compute_check=lambda p: remote_job_params(p, REPORT, OWNER, at="t"))
    assert job["params"]["engine"] == "yue2" and job["compute"]["node_id"] == OWNER and job["state"] == js.QUEUED
    reopened = MusicJobStore(tmp_path, capabilities=MusicCapabilities(_NoEngine().status))
    reopened.open()
    assert reopened.get_job(job["id"])["compute"] == job["compute"]
    local = store.create_job("generate_from_text", _instrumental())          # no compute: this node's engines
    assert "compute" not in local and local["state"] == js.UNSUPPORTED
    from dpc_client_core.music.jobs import MusicJobError
    for bad in ({"kind": "remote_node", "node_id": "not-a-node"}, {"kind": "local", "node_id": OWNER}):
        with pytest.raises(MusicJobError):
            store.create_job("generate_from_text", _instrumental(), compute=bad,
                             compute_check=lambda p: (p, None, None))


def test_compute_sources_list_this_node_first_then_each_peer():
    merged = merge_peer_reports({"engines": {"yue2": {"available": False}, "acestep": {"available": True}}},
                                {OWNER: {**REPORT}})
    assert merged["compute_sources"][0] == {"kind": "local", "engines": ["acestep"]}
    assert [s["kind"] for s in merged["compute_sources"]] == ["local", "remote_node"]


def test_the_six_handlers_are_wired_and_the_chunks_do_not_flood_the_log():
    from dpc_client_core.message_handlers import music_handler as mh
    from dpc_client_core.message_router import BULK_COMMANDS
    for cls, command in [(mh.MusicCallRequestHandler, "MUSIC_CALL_REQUEST"),
                         (mh.MusicCallStatusHandler, "MUSIC_CALL_STATUS"),
                         (mh.MusicCallResultHandler, "MUSIC_CALL_RESULT"),
                         (mh.MusicMediaChunkHandler, "MUSIC_MEDIA_CHUNK"),
                         (mh.MusicCallAckHandler, "MUSIC_CALL_ACK"),
                         (mh.MusicCallCancelHandler, "MUSIC_CALL_CANCEL")]:
        assert cls(None).command_name == command
    assert "MUSIC_MEDIA_CHUNK" in BULK_COMMANDS


def test_peer_wait_s_is_the_owners_setting_with_its_default_and_a_bad_value_is_refused(tmp_path):
    assert _firewall(tmp_path).music_peer_wait_s == 1800
    assert _firewall(tmp_path, {**ON, "peer_wait_s": 600}).music_peer_wait_s == 600
    assert ContextFirewall.validate_config({"music": {**ON, "peer_wait_s": 600}})[0]
    for bad in (0, -5, "600", True, 1.5):
        ok, errors = ContextFirewall.validate_config({"music": {**ON, "peer_wait_s": bad}})
        assert not ok and any("peer_wait_s" in e for e in errors), bad


# -- no swap while busy, and the warm engine after the owner's job ----------------------------------


@pytest.mark.asyncio
async def test_a_running_owner_generation_refuses_the_call_at_once_and_its_engine_is_untouched(two_nodes, monkeypatch):
    n = two_nodes
    monkeypatch.setenv("FAKE_YUE2_MODE", "slow_synth")       # the owner's /synth never ends on its own
    await _started(n)
    try:
        n.rig.runner.start()
        owner_job = n.rig.propose(_instrumental(variants=1))
        await n.rig.wait_for(owner_job["id"], (js.RUNNING,))
        loop = asyncio.get_running_loop()
        deadline = loop.time() + BOUND
        while not (n.rig.yue2.alive() and n.rig.yue2.busy):
            assert loop.time() < deadline
            await asyncio.sleep(0.02)
        pid = n.rig.yue2._proc.pid

        refused = n.peer_node.propose(_instrumental(backbone="rs-tw"))   # another backbone would need a swap
        done = await n.peer_node.wait_for(refused["id"])
        assert done["state"] == js.FAILED and done["state_reason"] == f"node Studio box: {MUSIC_BUSY_TEXT}"
        assert n.rig.yue2.alive() and n.rig.yue2._proc.pid == pid        # no swap, no stop: the child is untouched
        assert n.rig.store.get_job(owner_job["id"])["state"] == js.RUNNING
        assert list(n.owner._ledger.rows()) == [] and PeerCallFolder(n.owner_home).entries() == []
        n.rig.store.cancel_job(owner_job["id"])
        n.rig.runner.wake()
    finally:
        await _stopped(n)


@pytest.mark.asyncio
async def test_the_engine_held_by_an_owners_use_refuses_and_once_idle_and_warm_it_serves_the_call(two_nodes):
    n = two_nodes
    await _started(n)
    try:
        engine = n.rig.yue2
        await engine.start(backbone="stock", adapters=[{"name": INST, "music": 1.0, "sound": 1.0}])
        pid = engine._proc.pid
        async with engine.in_use("music job of the owner", wait_s=0):
            refused = n.peer_node.propose(_instrumental())
            done = await n.peer_node.wait_for(refused["id"])
            assert done["state"] == js.FAILED and MUSIC_BUSY_TEXT in done["state_reason"]
        # Warm, idle, nobody waiting (Johnny #126 point 3): admitted on the engine as it runs.
        assert engine.card_lease.granted and not engine.busy
        admitted = n.peer_node.propose(_instrumental())
        assert (await n.peer_node.wait_for(admitted["id"]))["state"] == js.REVIEW
        assert engine._proc.pid == pid
    finally:
        await _stopped(n)


# -- Amendment 1: the peer's agent asks its owner's card for a job on another node --------------------


@pytest.mark.asyncio
async def test_a_peer_agents_job_on_another_nodes_engine_asks_its_owners_card_and_records_compute(tmp_path,
                                                                                               monkeypatch):
    from dpc_client_core.dpc_agent.tools import core as core_tools
    from dpc_client_core.dpc_agent.tools import music as music_tools
    from tests._acestep_helpers import Rig
    from tests.test_the_owners_agent_makes_music_through_the_music_tools_with_approval_limits_and_the_self_wait_rule import (
        MusicService, Person, call, make_ctx, registry_for,
    )

    core_tools._pending_schedule_approvals.clear()
    home = tmp_path / "peer"
    async with Rig(home, start_runner=False) as rig:          # no engine installed on the peer
        person = Person(True)
        service = MusicService(home, rig, person)
        service.p2p_coordinator = SimpleNamespace(peer_music_reports=lambda: {OWNER: dict(REPORT)})
        service.peer_metadata = {OWNER: {"name": "Studio box"}}
        ctx = make_ctx(home, service)
        reg = registry_for(ctx)
        params = {"lyrics": None, "style": "warm piano, slow", "variants": 1, "duration_s": 30}
        compute = {"kind": "remote_node", "node_id": OWNER}

        out = await call(reg, ctx, "music_propose_job", type="generate_from_text", params=params, compute=compute)
        assert out.startswith("Proposed (approved by the person)."), out
        [asked] = person.asked
        assert asked["task_type"] == "music_job" and f"on the GPU of node {OWNER}" in asked["about"]
        assert asked["music"]["compute"] == compute
        [job] = rig.store.list_jobs()
        assert job["compute"] == compute and job["params"]["engine"] == "yue2" and job["state"] == js.QUEUED
        assert job["requested_by"]["kind"] == "agent"

        # A node that does not share YuE2: refused before the card, nothing asked.
        service.p2p_coordinator = SimpleNamespace(peer_music_reports=lambda: {
            OWNER: {**REPORT, "steps": {"yue2.synth": {"status": "not_shared"}}}})
        out = await call(reg, ctx, "music_propose_job", type="generate_from_text", turn="turn-2", params=params, compute=compute)
        assert "does not share YuE2" in out and "Nothing was asked" in out, out
        assert len(person.asked) == 1 and len(rig.store.list_jobs()) == 1
        out = await call(reg, ctx, "music_propose_job", type="generate_from_text", turn="turn-3", params=params,
                         compute={"kind": "remote_node", "node_id": "elsewhere"})
        assert "compute.node_id" in out and len(person.asked) == 1
    core_tools._pending_schedule_approvals.clear()


# -- Zcode #82: two peers at once, and the owner taking the engine under a call ------------------------


@pytest.mark.asyncio
async def test_two_peers_asking_together_get_one_call_and_one_busy(tmp_path, monkeypatch):
    import time as _time
    from dpc_client_core.music import peer_calls

    coord, svc = _door(tmp_path, peers={PEER: ProvedConnection(PEER), OTHER: ProvedConnection(OTHER)},
                       music={**ON, "allow_nodes": [PEER, OTHER]})
    engine, engines = _free_engine()
    svc._music_jobs = AsyncMock(return_value=SimpleNamespace(capabilities=None))
    svc._music_engine_set = MagicMock(return_value=engines)
    svc._music_runner_instance = None
    monkeypatch.setattr(card_lease, "why_a_peer_may_not_have_the_card", lambda lease: None)

    def slow_rebuild(*_a):
        _time.sleep(0.1)          # the rebuild runs in a thread: both requests are past the card check by now
        return {}, b"{}", 1
    monkeypatch.setattr(peer_calls, "rebuild_call", slow_rebuild)
    served = []

    async def serve(peer_id, *_a):
        served.append(peer_id)
        await asyncio.sleep(0.1)
    monkeypatch.setattr(coord, "_serve_music_call", serve)

    await asyncio.gather(coord.handle_music_call_request(PEER, _request(request_id="call-p")),
                         coord.handle_music_call_request(OTHER, _request(request_id="call-o")))
    statuses = [c[0][1]["payload"] for c in svc.p2p_manager.send_message_to_peer.call_args_list]
    # Which of the two wins is whichever rebuild thread comes back first: nothing promises
    # the order (on Linux CI the second one often wins). One call, one busy, either way.
    assert len(served) == 1 and served[0] in (PEER, OTHER)
    winner = served[0]
    loser, loser_request = (OTHER, "call-o") if winner == PEER else (PEER, "call-p")
    assert statuses == [{"request_id": loser_request, "status": "busy", "error": MUSIC_BUSY_TEXT}]
    assert coord._music_calls_in == {}

    # In turn, after the first has ended: the one that was told busy is served.
    await coord.handle_music_call_request(loser, _request(request_id="call-again"))
    assert served == [winner, loser]


class _EngineStoppedUnderTheCall:
    """A started engine whose job poll fails after `why` was recorded as its exit."""

    def __init__(self, why, error):
        self._last_exit = {"code": 0, "at": "earlier", "why": "ui_stop"}   # an older stop, before the call
        self.why, self.error = why, error

    async def start(self, **_kw):
        pass

    async def submit(self, _path, _body):
        return "job-1"

    async def job_status(self, _eid):
        if self.why is not None:
            self._last_exit = {"code": 1, "at": "now", "why": self.why}
        raise self.error

    def alive(self):
        return False


class _Engines:
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def exclusive(self, _key, check=None):
        yield


@pytest.mark.asyncio
@pytest.mark.parametrize("why, error, cancelled", [
    ("ui_stop", "engine", True),                    # the owner's Stop
    ("swap", "engine", True),                       # a restart for the owner's own job
    ("swap", "connection", True),                   # the same, surfacing as a lost connection
    ("exited on its own", "engine", False),         # a crash is the engine failing
    (None, "engine", False),                        # no stop under the call: the older stop does not count
], ids=["ui-stop", "swap", "swap-connection", "crash", "no-stop"])
async def test_an_engine_stopped_by_this_node_under_a_call_is_cancelled_by_the_owner_not_failed(
        tmp_path, why, error, cancelled):
    from dpc_client_core.music.engine_base import MusicEngineError
    from dpc_client_core.music.peer_calls import CallCancelledByOwner, run_yue2_synth

    exc = MusicEngineError("engine_failed", "connection refused") if error == "engine" else ConnectionError("gone")
    engine = _EngineStoppedUnderTheCall(why, exc)
    with pytest.raises(CallCancelledByOwner if cancelled else type(exc)):
        await run_yue2_synth(_Engines(), engine, {}, b"{}", tmp_path, timeout_s=5)


@pytest.mark.asyncio
@pytest.mark.parametrize("how, reason", [
    ("owner_stop", "the owner of this node took the engine, try again later (cancelled_by_owner)"),
    ("crash", "yue2.cpp failed on this node (engine_failed)"),
], ids=["owner-stop", "crash"])
async def test_the_peer_hears_cancelled_by_owner_when_the_owner_stops_the_engine_and_engine_failed_on_a_crash(
        two_nodes, monkeypatch, how, reason):
    n = two_nodes
    monkeypatch.setenv("FAKE_YUE2_MODE", "slow_synth")       # the peer's /synth never ends on its own
    await _started(n)
    try:
        job = n.peer_node.propose(_instrumental())
        loop = asyncio.get_running_loop()
        deadline = loop.time() + BOUND
        while not (n.rig.yue2.alive() and n.rig.yue2.busy and n.owner._music_calls_in):
            assert loop.time() < deadline
            await asyncio.sleep(0.02)
        if how == "owner_stop":
            await n.rig.yue2.stop("ui_stop")
        else:
            n.rig.yue2._proc.kill()
        done = await n.peer_node.wait_for(job["id"])
        assert done["state"] == js.FAILED and done["state_reason"] == f"node Studio box: {reason}"
        await n.net.settle()
        # The failure is held, with no output, for the same request asked again (S3).
        [entry] = PeerCallFolder(n.owner_home).entries()
        held = PeerCallFolder(n.owner_home).root / entry
        record = PeerCallFolder.read_record(held)
        assert record["state"] == "failed" and f"({record['class']})" in reason
        assert sorted(p.name for p in held.iterdir()) == ["call.json"]
    finally:
        await _stopped(n)


# -- Zcode #91: the stop is seen from its signal; a broken rebuild answers; the ACK frees the door ------------


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["killed", "cut-short"])
async def test_a_call_sees_the_owners_stop_from_its_signal_not_only_once_the_child_is_gone(
        tmp_path, monkeypatch, ending):
    # The call fails at the signal; the child dies later. The record is there from the signal on, and
    # stays when the stop itself is cut short (Zcode #91: 10 of 90 probe runs read it too early).
    from dpc_client_core.music import engine_base
    from dpc_client_core.music.peer_calls import stopped_by_this_node_since
    from tests._acestep_helpers import free_env, install_fake_engine, make_engine
    from tests.test_a_music_engine_lets_go_of_the_card_when_its_stop_is_cut_short import _Child, _running

    free_env(monkeypatch)
    monkeypatch.setattr(engine_base, "STOP_GRACE_S", 30.0)
    install_fake_engine(tmp_path / "dpc")
    engine = make_engine(tmp_path / "dpc")
    child = _Child()                       # ignores the signal: the stop waits for it
    await _running(engine, child)
    before = engine._last_exit
    stop = asyncio.create_task(engine.stop("ui_stop"))
    deadline = asyncio.get_running_loop().time() + BOUND
    while not child.signals:
        assert asyncio.get_running_loop().time() < deadline
        await asyncio.sleep(0.01)
    assert not stop.done()
    assert stopped_by_this_node_since(engine, before)
    assert engine._last_exit["why"] == "ui_stop" and engine._last_exit["code"] is None
    if ending == "killed":
        child.kill()
        assert await asyncio.wait_for(stop, BOUND) is True
        assert engine._last_exit["code"] == -9
    else:
        stop.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(stop, BOUND)
    assert stopped_by_this_node_since(engine, before) and engine._last_exit["why"] == "ui_stop"


@pytest.mark.asyncio
async def test_a_stop_with_no_child_running_leaves_no_record_for_a_call_to_read(tmp_path, monkeypatch):
    from dpc_client_core.music.peer_calls import stopped_by_this_node_since
    from tests._acestep_helpers import free_env, install_fake_engine, make_engine

    free_env(monkeypatch)
    install_fake_engine(tmp_path / "dpc")
    engine = make_engine(tmp_path / "dpc")
    before = engine._last_exit
    assert await engine.stop("ui_stop") is False
    assert not stopped_by_this_node_since(engine, before)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [RuntimeError("a bug"), OSError("the adapters folder went away")],
                         ids=["runtime", "os"])
async def test_a_rebuild_that_breaks_otherwise_than_refusing_still_answers_the_peer(tmp_path, monkeypatch, error):
    from dpc_client_core.music import peer_calls

    coord, svc = _door(tmp_path)
    engine, engines = _free_engine()
    svc._music_jobs = AsyncMock(return_value=SimpleNamespace(capabilities=None))
    svc._music_engine_set = MagicMock(return_value=engines)
    svc._music_runner_instance = None
    monkeypatch.setattr(card_lease, "why_a_peer_may_not_have_the_card", lambda lease: None)

    def broken(*_a):
        raise error
    monkeypatch.setattr(peer_calls, "rebuild_call", broken)
    serve = AsyncMock()
    monkeypatch.setattr(coord, "_serve_music_call", serve)
    await coord.handle_music_call_request(PEER, _request())
    assert _status(svc) == {"request_id": "call-1", "status": "failed", "error": "the call failed on this node",
                            "class": "engine_failed"}
    serve.assert_not_awaited()
    assert coord._music_calls_in == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("ack_status", ["received", "rejected"])
async def test_the_peers_ack_lets_its_next_call_in_before_the_first_call_has_cleaned_up(
        tmp_path, monkeypatch, ack_status):
    # The first call still waits on its ACK (its folder not yet deleted): the ACK alone frees the
    # door, so the next variant is served, not refused as the peer's unfinished call.
    coord, svc = _door(tmp_path)
    engine, engines = _free_engine()
    svc._music_jobs = AsyncMock(return_value=SimpleNamespace(capabilities=None))
    svc._music_engine_set = MagicMock(return_value=engines)
    svc._music_runner_instance = None
    monkeypatch.setattr(card_lease, "why_a_peer_may_not_have_the_card", lambda lease: None)
    from dpc_client_core.music import peer_calls
    monkeypatch.setattr(peer_calls, "rebuild_call", lambda *_a: ({}, b"{}", 1))
    serve = AsyncMock()
    monkeypatch.setattr(coord, "_serve_music_call", serve)

    ack = asyncio.get_running_loop().create_future()
    coord._music_calls_in[PEER] = "call-1"
    coord._music_acks[(PEER, "call-1")] = ack
    await coord.handle_music_call_ack(PEER, {"request_id": "call-1", "status": ack_status})
    assert ack.result() == ack_status and coord._music_calls_in == {}
    await coord.handle_music_call_request(PEER, _request(request_id="call-2"))
    assert serve.await_count == 1 and serve.await_args[0][:2] == (PEER, "call-2")


@pytest.mark.asyncio
@pytest.mark.parametrize("ack_for", ["another-call", "another-peer"])
async def test_an_ack_that_answers_no_call_of_the_peer_leaves_the_door_marked(tmp_path, ack_for):
    coord, _svc = _door(tmp_path, peers={PEER: ProvedConnection(PEER), OTHER: ProvedConnection(OTHER)})
    coord._music_calls_in[PEER] = "call-1"
    coord._music_acks[(PEER, "call-1")] = asyncio.get_running_loop().create_future()
    if ack_for == "another-call":
        await coord.handle_music_call_ack(PEER, {"request_id": "call-9", "status": "received"})
    else:
        await coord.handle_music_call_ack(OTHER, {"request_id": "call-1", "status": "received"})
    assert coord._music_calls_in == {PEER: "call-1"}
    assert not coord._music_acks[(PEER, "call-1")].done()


# -- Zcode #82/#91 follow-ups: running after the card, owner_restarted, busy starts, a peer that leaves -----


class _HeldEngine:
    """An engine whose lease use is granted (or refused with `refusal`); the call itself is patched."""

    def __init__(self, refusal=None):
        self.refusal = refusal
        self.card_lease = SimpleNamespace(release_when_empty=lambda *a, **k: None)

    def in_use(self, *_a, **_kw):
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def use():
            if self.refusal is not None:
                raise self.refusal
            yield
        return use()

    def alive(self):
        return False


async def _serve_with(tmp_path, monkeypatch, engine, outcome, stopping=False):
    """Serve one call whose engine run ends with `outcome` (an exception); the statuses sent, in order."""
    from dpc_client_core import process_registry
    from dpc_client_core.music import peer_calls

    coord, svc = _door(tmp_path)

    async def run(*_a, **_kw):
        raise outcome
    monkeypatch.setattr(peer_calls, "run_yue2_synth", run)
    monkeypatch.setattr(process_registry, "get_registry", lambda: SimpleNamespace(stopping=stopping))
    await coord._serve_music_call(PEER, "call-1", "yue2.synth", SimpleNamespace(), engine, {}, b"{}")
    return [c[0][1]["payload"] for c in svc.p2p_manager.send_message_to_peer.call_args_list]


@pytest.mark.asyncio
async def test_running_is_sent_only_once_the_card_is_held(tmp_path, monkeypatch):
    from dpc_client_core.managers.card_lease import LeaseRefusal
    from dpc_client_core.music.engine_base import MusicEngineError

    refused = await _serve_with(tmp_path, monkeypatch, _HeldEngine(LeaseRefusal("the card is taken")),
                                MusicEngineError("engine_failed", "x"))
    assert [p["status"] for p in refused] == ["busy"]
    (tmp_path / "2").mkdir()
    held = await _serve_with(tmp_path / "2", monkeypatch, _HeldEngine(), MusicEngineError("engine_failed", "x"))
    assert [p["status"] for p in held] == ["running", "failed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("code, status, failure_class", [
    ("insufficient_resources", "busy", None),        # not enough free memory now
    ("card_busy", "busy", None),                     # the card taken at the start
    ("backend_stopping", "failed", "owner_restarted"),
    ("start_failed", "failed", "engine_failed"),     # a broken engine stays a failure
    ("not_installed", "failed", "engine_failed"),
], ids=["no-memory", "card-busy", "backend-stopping", "start-failed", "not-installed"])
async def test_an_engine_start_the_owner_cannot_afford_now_is_busy_not_a_failure(tmp_path, monkeypatch, code,
                                                                               status, failure_class):
    from dpc_client_core.music.engine_base import MusicEngineError

    sent = await _serve_with(tmp_path, monkeypatch, _HeldEngine(), MusicEngineError(code, "words"))
    last = sent[-1]
    assert last["status"] == status and last.get("class") == failure_class
    if status == "busy":
        assert last["error"] == MUSIC_BUSY_TEXT


@pytest.mark.asyncio
@pytest.mark.parametrize("stopping, failure_class", [(True, "owner_restarted"), (False, "cancelled_by_owner")],
                         ids=["backend-stopping", "owner-stop"])
async def test_an_engine_stopped_while_the_backend_shuts_down_is_owner_restarted(tmp_path, monkeypatch, stopping,
                                                                                 failure_class):
    from dpc_client_core.music.peer_calls import CallCancelledByOwner

    sent = await _serve_with(tmp_path, monkeypatch, _HeldEngine(), CallCancelledByOwner("ui_stop under the call"),
                             stopping=stopping)
    assert sent[-1]["status"] == "failed" and sent[-1]["class"] == failure_class


@pytest.mark.asyncio
@pytest.mark.parametrize("back", [None, "same-connection", "new-connection"])
async def test_the_peer_waits_for_an_owner_that_disconnects_and_asks_again_once_it_is_back(tmp_path, back):
    # S3 replaces the interim rule of 41e1a7b2 (give up at once): the owner finishes a running call
    # and holds its output, so the peer waits within its bound and asks again by the same request.
    coord, svc = make_coordinator(peers={OWNER: ProvedConnection(OWNER)})
    peers = svc.p2p_manager.peers
    sent = []

    async def send(_to, message):
        if OWNER not in peers:
            raise ConnectionError("the owner left")
        sent.append(message)
        if message["command"] == "MUSIC_CALL_REQUEST" and len(sent) == 1:
            asyncio.get_running_loop().create_task(owner_side(message["payload"]["request_id"]))
    svc.p2p_manager.send_message_to_peer = send

    async def owner_side(rid):
        await coord.handle_music_call_status(OWNER, {"request_id": rid, "status": "running"})
        held = peers.pop(OWNER)
        if back is not None:
            await asyncio.sleep(1.3)            # longer than one poll of the peer's wait
            peers[OWNER] = held if back == "same-connection" else ProvedConnection(OWNER)
    dest = tmp_path / "out.part"
    answer = await coord.request_music_call(OWNER, kind="yue2.synth", params={"style": "x"}, seed=7, variant=2,
                                            dest=dest, timeout_s=3.0)
    assert answer["status"] == "error" and "did not finish the call within 3 s" in answer["error"]
    requests = [m["payload"] for m in sent if m["command"] == "MUSIC_CALL_REQUEST"]
    if back is None:
        assert requests and len(requests) == 1
        assert "MUSIC_CALL_CANCEL" not in [m["command"] for m in sent]      # no connection to send it on
    else:
        assert len(requests) == 2 and requests[0] == requests[1]           # the same request, the same id
        assert [m["command"] for m in sent].count("MUSIC_CALL_CANCEL") == 1  # given up while connected
    assert not dest.exists() and coord._music_calls_out == {}


# -- ADR-054 S3: the peer cancels its call (MUSIC_CALL_CANCEL) -----------------------------------------


@pytest.mark.asyncio
async def test_a_cancelled_peer_job_stops_the_owners_engine_job_and_leaves_nothing_there(two_nodes, monkeypatch,
                                                                                       tmp_path):
    n = two_nodes
    record = tmp_path / "record"
    monkeypatch.setenv("FAKE_YUE2_MODE", "slow_synth")       # the /synth job runs until it is cancelled
    monkeypatch.setenv("FAKE_YUE2_RECORD", str(record))
    await _started(n)
    try:
        job = n.peer_node.propose(_instrumental())
        loop = asyncio.get_running_loop()
        deadline = loop.time() + BOUND
        while not (n.rig.yue2.alive() and n.rig.yue2.busy and n.owner._music_calls_in):
            assert loop.time() < deadline
            await asyncio.sleep(0.02)
        n.peer_node.store.cancel_job(job["id"])
        done = await n.peer_node.wait_for(job["id"])
        assert done["state"] == js.CANCELLED
        while n.owner._music_calls_in or not list(record.glob("*-cancel.txt")):
            assert loop.time() < deadline, "the owner's engine job was not cancelled"
            await asyncio.sleep(0.02)
        assert PeerCallFolder(n.owner_home).entries() == []
        assert n.owner._music_call_cancels == {}
    finally:
        await n.rig.yue2.stop("ui_stop")     # a call the cancel missed would hold the teardown for peer_wait_s
        await _stopped(n)


@pytest.mark.asyncio
@pytest.mark.parametrize("who, request_id, proved, honoured", [
    (PEER, "call-1", True, True),            # the peer's own call
    (PEER, "call-9", True, False),           # another request id
    (OTHER, "call-1", True, False),          # another peer naming this peer's call
    (PEER, "call-1", False, False),          # a key not proved on this connection
], ids=["own-call", "other-request", "other-peer", "unproved"])
async def test_a_cancel_is_taken_only_from_the_peer_whose_call_it_is(tmp_path, who, request_id, proved, honoured):
    peers = {PEER: ProvedConnection(PEER) if proved else _Conn("relay"), OTHER: ProvedConnection(OTHER)}
    coord, _svc = _door(tmp_path, peers=peers)
    event = asyncio.Event()
    ack = asyncio.get_running_loop().create_future()
    coord._music_call_cancels[(PEER, "call-1")] = event
    coord._music_acks[(PEER, "call-1")] = ack
    await coord.handle_music_call_cancel(who, {"request_id": request_id})
    assert event.is_set() is honoured
    assert ack.done() is honoured
    if honoured:
        assert ack.result() == "cancelled"


@pytest.mark.asyncio
@pytest.mark.parametrize("ending, sends_cancel", [
    ("job-cancelled", True),          # the person's Cancel on the peer
    ("own-bound", True),              # the peer's peer_wait_s passed
    ("owner-answered", False),        # the owner ended it: nothing to cancel
    ("owner-gone", False),            # no connection to send on
], ids=["job-cancelled", "own-bound", "owner-answered", "owner-gone"])
async def test_the_peer_cancels_its_call_when_it_gives_up_with_no_answer(tmp_path, ending, sends_cancel):
    coord, svc = make_coordinator(peers={OWNER: ProvedConnection(OWNER)})
    sent = []

    async def send(_to, message):
        sent.append(message["command"])
        if message["command"] == "MUSIC_CALL_REQUEST":
            request_id = message["payload"]["request_id"]
            if ending == "owner-answered":
                await coord.handle_music_call_status(OWNER, {"request_id": request_id, "status": "busy",
                                                             "error": MUSIC_BUSY_TEXT})
            elif ending == "owner-gone":
                del svc.p2p_manager.peers[OWNER]
    svc.p2p_manager.send_message_to_peer = send

    class _Gone(Exception):
        pass

    async def check():
        if ending == "job-cancelled":
            raise _Gone()
    call = coord.request_music_call(OWNER, kind="yue2.synth", params={}, seed=1, variant=1,
                                    dest=tmp_path / "out.part", timeout_s=1.2, check=check)
    if ending == "job-cancelled":
        with pytest.raises(_Gone):
            await call
    else:
        await call
    assert ("MUSIC_CALL_CANCEL" in sent) is sends_cancel
    assert sent.count("MUSIC_CALL_CANCEL") <= 1


# -- Mike's call #84: the peer tries a busy variant again before the job fails ---------------------------


class _ScriptedRemote:
    """Another node's engine that answers each call from a script: an exception to raise, or an answer."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = 0

    async def yue2_synth(self, params, **_kw):
        self.calls += 1
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, BaseException):
            raise answer
        return answer


def _busy():
    return RemoteCallFailed(f"node Studio box: {MUSIC_BUSY_TEXT}", busy=True)


def _peer_job(tmp_path):
    peer = Peer(tmp_path / "peer", MagicMock())
    job = peer.store.create_job("generate_from_text", js.normalize_params_from_text(_instrumental()))
    return peer, job


@pytest.mark.asyncio
@pytest.mark.parametrize("script, calls, outcome", [
    ([_busy(), _busy(), {"ok": 1}], 3, "answer"),                              # busy twice, then served
    ([_busy()], 4, "busy"),                                                    # busy every time: three retries
    ([RemoteCallFailed("node Studio box: the owner of this node took the engine, try again later "
                       "(cancelled_by_owner)")], 1, "failed"),                 # not busy: no retry
    ([RemoteCallFailed("node Studio box: yue2.cpp failed on this node (engine_failed)")], 1, "failed"),
], ids=["busy-then-served", "busy-always", "cancelled-by-owner", "engine-failed"])
async def test_a_busy_variant_is_tried_again_three_times_and_any_other_failure_is_not(tmp_path, script, calls,
                                                                                     outcome):
    peer, job = _peer_job(tmp_path)
    remote = _ScriptedRemote(*script)
    call = peer.runner._remote_variant(job["id"], OWNER, remote, job["params"], 1, 1, tmp_path / "v1.part", None)
    if outcome == "answer":
        assert await call == {"ok": 1}
    else:
        with pytest.raises(RemoteCallFailed) as err:
            await call
        assert err.value.busy is (outcome == "busy")
    assert remote.calls == calls


def _remote_job(tmp_path):
    """A peer job whose engine step runs on the owner, still queued (no runner is started)."""
    peer = Peer(tmp_path / "peer", MagicMock())
    job = peer.store.create_job("generate_from_text", _instrumental(),
                                compute={"kind": "remote_node", "node_id": OWNER},
                                compute_check=lambda p: (p, None, None))
    from dpc_client_core.music.runner import REMOTE_CALL_PAYLOAD
    peer.store.write_payload(job["id"], REMOTE_CALL_PAYLOAD, b"{}", endpoint=None)
    return peer, job


@pytest.mark.asyncio
async def test_a_running_job_says_it_tries_a_busy_node_again_and_stops_saying_it_once_served(tmp_path):
    peer, job = _remote_job(tmp_path)
    peer.store.start_job(job["id"])
    remote = _ScriptedRemote(_busy(), {"ok": 1})
    call = asyncio.ensure_future(
        peer.runner._remote_variant(job["id"], OWNER, remote, job["params"], 1, 1, tmp_path / "v1.part", None))
    await asyncio.sleep(BUSY_PAUSE / 3)
    waiting = peer.store.get_job(job["id"])
    assert waiting["state"] == js.RUNNING
    assert waiting["state_reason"] == (f"node Studio box: {MUSIC_BUSY_TEXT}; trying again in {BUSY_PAUSE:g} s "
                                       f"(1 of 3)")
    assert await asyncio.wait_for(call, timeout=5) == {"ok": 1}
    assert peer.store.get_job(job["id"])["state_reason"] is None


def test_only_a_running_job_takes_a_running_reason(tmp_path):
    from dpc_client_core.music.jobs import MusicJobError

    peer, job = _remote_job(tmp_path)
    with pytest.raises(MusicJobError) as err:
        peer.store.set_running_reason(job["id"], "anything")       # still queued
    assert err.value.code == "illegal_transition"
    peer.store.start_job(job["id"])
    assert peer.store.set_running_reason(job["id"], "  ")["state_reason"] is None
    assert peer.store.set_running_reason(job["id"], "x" * 400)["state_reason"] == "x" * 300


@pytest.mark.asyncio
async def test_a_job_cancelled_while_it_waits_to_try_a_busy_node_again_ends_cancelled(tmp_path):
    from dpc_client_core.music.runner import _Cancelled

    peer, job = _peer_job(tmp_path)
    peer.runner.remote_busy_pause_s = 30.0
    cancelled = asyncio.Event()

    async def is_cancelled(_job_id):
        return cancelled.is_set()
    peer.runner._cancelled = is_cancelled           # the person's Cancel, as the store would report it
    remote = _ScriptedRemote(_busy())
    call = asyncio.ensure_future(
        peer.runner._remote_variant(job["id"], OWNER, remote, job["params"], 1, 1, tmp_path / "v1.part", None))
    await asyncio.sleep(0.2)
    assert not call.done()
    cancelled.set()
    with pytest.raises(_Cancelled):
        await asyncio.wait_for(call, timeout=5)
    assert remote.calls == 1


@pytest.mark.asyncio
async def test_a_peer_job_refused_busy_once_is_served_when_the_owners_use_ends(two_nodes):
    n = two_nodes
    await _started(n)
    try:
        engine = n.rig.yue2
        await engine.start(backbone="stock", adapters=[{"name": INST, "music": 1.0, "sound": 1.0}])
        loop = asyncio.get_running_loop()
        async with engine.in_use("music job of the owner", wait_s=0):
            job = n.peer_node.propose(_instrumental())
            deadline = loop.time() + BOUND
            while not any(p.get("status") == "busy" for p in n.net.payloads("MUSIC_CALL_STATUS")):
                assert loop.time() < deadline
                await asyncio.sleep(0.02)
        done = await n.peer_node.wait_for(job["id"])
        assert done["state"] == js.REVIEW, done.get("state_reason")
        assert len(n.net.payloads("MUSIC_CALL_REQUEST")) >= 2
    finally:
        await _stopped(n)
