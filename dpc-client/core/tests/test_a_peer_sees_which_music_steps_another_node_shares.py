"""ADR-054 S1: a peer asks another node which music steps it shares.

The owner's door answers MUSIC_CAPABILITIES_REQUEST only for a proved key (ADR-041 D2),
then only for a peer the firewall `music` section admits (off by default, node or group
allow-list, `blocked_nodes` wins), with one refusal text whatever the reason. The report is
built from a whitelist: per step `shared`, `not_shared` or `unavailable` with the engine
status word, and the shared adapters; an unshared step reads the same whether its model
exists or not, and no path, PID, port or card holder travels. The passport builder for a
later call's output is held to the same rule. The peer keeps a report only as the answer to
its own request, whitelisted again, and merges it as a `remote_node` compute source.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from dpc_client_core.firewall import MUSIC_STEPS, ContextFirewall
from dpc_client_core.music import capabilities as caps_mod
from dpc_client_core.music.capabilities import (
    EngineStatus,
    MusicCapabilities,
    merge_peer_reports,
    normalize_peer_report,
)
from dpc_client_core.music.provenance import PrivacyError, ProvenanceError, build_passport, check_privacy
from dpc_client_core.p2p_coordinator import MUSIC_NOT_ALLOWED_TEXT
from dpc_protocol.protocol import REFUSAL_IDENTITY_UNPROVED, REFUSAL_NOT_ALLOWED
from tests.test_p2p_coordinator import ProvedConnection, make_coordinator

PEER = "dpc-node-" + "a" * 32
OWNER = "dpc-node-" + "c" * 32
OTHER = "dpc-node-" + "d" * 32

# Two owners, one per path style; neither path names a person.
WINDOWS_DIRS = {"models": "D:\\dpc\\models", "adapters": "D:\\dpc\\models\\loras\\voices"}
POSIX_DIRS = {"models": "/opt/dpc/models", "adapters": "/opt/dpc/models/loras/voices"}
FORBIDDEN = ("D:\\", "/opt/", "pid", "port", "holder", "card_wait", "adapters_dir", "models_dir",
             "loras", ".gguf", ".safetensors")


# -- fakes ---------------------------------------------------------------------------------------


class _Yue2:
    """A yue2.cpp supervisor stand-in: status with a card holder and model files, and a form
    info full of paths, as the real one has."""

    def __init__(self, state="running", dirs=WINDOWS_DIRS, transcriber_problem=None, adapters=None):
        self.state = state
        self.dirs = dirs
        self._transcriber_problem = transcriber_problem
        self._adapters = adapters if adapters is not None else [
            {"name": "voice-reader", "file": "voice-reader.safetensors", "kind": "voice", "layout": "whole",
             "halves": ["music", "sound"]},
            {"name": "YuE2-instrumental-cot-full-loras", "file": "a.safetensors", "kind": "instrumental",
             "layout": "split", "halves": ["music"]},
        ]

    def status(self):
        return EngineStatus(state=self.state, reason=f"listening, pid 4242, port 8099 ({self.dirs['models']})",
                            engine_id="yue2.cpp", key="yue2", supervised=True,
                            models={"backbone": "YuE2-3B-Q8_0.gguf"},
                            card_wait={"text": "held by music job j1", "holders": [{"alias": "music job j1"}]})

    def form_info(self):
        sep = "\\" if "\\" in self.dirs["models"] else "/"
        return {
            "backbones": {"stock": {"present": True, "file": "YuE2-3B-Q8_0.gguf", "reason": None},
                          "rs-tw": {"present": False, "file": "x.gguf",
                                    "reason": f"{self.dirs['models']}{sep}x.gguf does not exist"}},
            "adapters_dir": self.dirs["adapters"],
            "adapters_dirs": [self.dirs["adapters"]],
            "adapters": list(self._adapters),
            "adapters_skipped": [{"name": "broken", "reason": f"{self.dirs['adapters']}{sep}broken unreadable"}],
            "adapter_note": "Voice adapters are trained on real readers' voices without stated consent: "
                            "for local listening only.",
            "purpose_adapters": {},
        }

    def transcriber_problem(self):
        return self._transcriber_problem

    def tokenizer_problem(self):
        return None

    def audio_tokenizer_problem(self):
        return None

    def sheetsage2_problem(self):
        return self._transcriber_problem

    def yue2_problem(self, _backbone):
        return None

    def yue2_backbones(self, *_a):
        return {"stock": {"present": True, "file": "yue2-3b-q8_0.gguf", "reason": None,
                          "runtime": "audio.cpp", "precision": "q8_0"}}

    def yue2_form_info(self):
        return self.form_info()


class _Ace:
    def __init__(self, state="stopped"):
        self.state = state

    def status(self):
        return EngineStatus(state=self.state, reason="installed" if self.state != "not_installed" else
                            "the binary is missing", engine_id="audio.cpp", key="acestep")


def _caps(yue2=None, ace=None, describer="supported"):
    from dpc_client_core.music import audiocpp as ac
    y = yue2 or _Yue2()
    return MusicCapabilities(
        engines={ac.KEY: y, "yue2": y, "acestep": ace or _Ace()},
        describer_probe=lambda: {"status": describer, "alias": "secret-audio-alias", "reason": "set up"},
        ffmpeg_probe=lambda: True,
    )


def _rules_file(tmp_path, music=None, **extra):
    rules = {"node_groups": {"studio": [OTHER]}, "blocked_nodes": []}
    if music is not None:
        rules["music"] = music
    rules.update(extra)
    path = tmp_path / "privacy_rules.json"
    path.write_text(json.dumps(rules))
    return ContextFirewall(path)


def _owner(tmp_path, music, peers=None, capabilities=None, **extra):
    coord, svc = make_coordinator(peers=peers if peers is not None else
                                  {PEER: ProvedConnection(PEER), OTHER: ProvedConnection(OTHER)})
    svc.firewall = _rules_file(tmp_path, music, **extra)
    svc._music_jobs = AsyncMock(return_value=SimpleNamespace(capabilities=capabilities or _caps()))
    svc._music_qc_judge_alias = MagicMock(return_value=None)
    return coord, svc


def _sent(svc):
    msg = svc.p2p_manager.send_message_to_peer.call_args[0][1]
    assert msg["command"] == "MUSIC_CAPABILITIES_RESPONSE"
    return msg["payload"]


ON = {"enabled": True, "allow_nodes": [PEER], "allow_groups": [], "steps": ["yue2.synth", "acestep.generate"],
      "adapters": []}


# -- the firewall section ------------------------------------------------------------------------


def test_the_default_rules_share_no_music_step_and_no_adapter(tmp_path):
    firewall = ContextFirewall(tmp_path / "privacy_rules.json")
    music = json.loads((tmp_path / "privacy_rules.json").read_text())["music"]
    assert music["enabled"] is False and music["steps"] == [] and music["adapters"] == []
    assert music["allow_nodes"] == [] and music["allow_groups"] == []
    assert firewall.can_request_music(PEER) is False
    assert ContextFirewall.validate_config(json.loads((tmp_path / "privacy_rules.json").read_text()))[0]


@pytest.mark.parametrize("music, who, admitted", [
    ({**ON, "enabled": False}, PEER, False),                         # off: the list does not matter
    (ON, PEER, True),                                                # node allow
    ({**ON, "allow_nodes": [], "allow_groups": ["studio"]}, OTHER, True),   # group allow
    ({**ON, "allow_nodes": [], "allow_groups": ["studio"]}, PEER, False),   # not in that group
    (ON, OTHER, False),                                              # not listed
    ({**ON, "enabled": "true"}, PEER, False),                        # a string is not true
])
def test_a_peer_is_admitted_by_its_node_or_its_group_only_while_music_is_on(tmp_path, music, who, admitted):
    assert _rules_file(tmp_path, music).can_request_music(who) is admitted


def test_a_blocked_node_is_refused_even_when_its_node_and_its_group_are_allowed(tmp_path):
    firewall = _rules_file(tmp_path, {**ON, "allow_nodes": [OTHER], "allow_groups": ["studio"]},
                           blocked_nodes=[OTHER])
    assert firewall.can_request_music(OTHER) is False
    assert firewall.can_request_music(OTHER, "yue2.synth") is False


def test_a_step_or_an_adapter_the_owner_did_not_share_is_refused(tmp_path):
    firewall = _rules_file(tmp_path, {**ON, "adapters": ["voice-reader"]})
    assert firewall.can_request_music(PEER, "yue2.synth") is True
    assert firewall.can_request_music(PEER, "yue2.transcribe") is False
    assert firewall.can_request_music(PEER, "yue2.synth", ["voice-reader"]) is True
    assert firewall.can_request_music(PEER, "yue2.synth", ["voice-reader", "voice-other"]) is False


def test_saving_refuses_an_unknown_step_and_a_list_that_is_not_one():
    ok, errors = ContextFirewall.validate_config({"music": {"steps": ["yue2.synth", "yue2.synthh"]}})
    assert not ok and any("yue2.synthh" in e for e in errors)
    ok, errors = ContextFirewall.validate_config({"music": {"adapters": "voice-reader"}})
    assert not ok and any("music.adapters" in e for e in errors)
    ok, errors = ContextFirewall.validate_config({"music": {"enabled": "yes"}})
    assert not ok and any("music.enabled" in e for e in errors)
    assert ContextFirewall.validate_config({"music": {**ON, "steps": list(MUSIC_STEPS)}})[0]


# -- the door ------------------------------------------------------------------------------------


class _Conn:
    def __init__(self, connection_type):
        self.connection_type = connection_type


@pytest.mark.asyncio
@pytest.mark.parametrize("connection", [_Conn("webrtc"), _Conn("udp_dtls"), None])
async def test_an_unproved_peer_is_refused_before_any_rule_or_engine_is_read(connection):
    coord, svc = make_coordinator(peers={PEER: connection} if connection is not None else {})
    svc._music_jobs = AsyncMock(side_effect=AssertionError("no engine may be probed"))
    await coord.handle_music_capabilities_request(PEER, "req-1")
    svc.firewall.can_request_music.assert_not_called()
    payload = _sent(svc)
    assert payload["status"] == "error" and payload["code"] == REFUSAL_IDENTITY_UNPROVED
    assert payload["request_id"] == "req-1" and "steps" not in payload


@pytest.mark.asyncio
async def test_off_unlisted_and_blocked_get_one_refusal_and_probe_no_engine(tmp_path):
    cases = [
        ({**ON, "enabled": False}, {}),
        ({**ON, "allow_nodes": [OTHER]}, {}),
        (ON, {"blocked_nodes": [PEER]}),
    ]
    payloads = []
    for i, (music, extra) in enumerate(cases):
        folder = tmp_path / str(i)
        folder.mkdir()
        coord, svc = _owner(folder, music, **extra)
        await coord.handle_music_capabilities_request(PEER, "req-2")
        svc._music_jobs.assert_not_awaited()
        payloads.append(_sent(svc))
    assert all(p == payloads[0] for p in payloads)
    assert payloads[0] == {"request_id": "req-2", "status": "error", "error": MUSIC_NOT_ALLOWED_TEXT,
                           "code": REFUSAL_NOT_ALLOWED}


@pytest.mark.asyncio
@pytest.mark.parametrize("music, who", [
    (ON, PEER),
    ({**ON, "allow_nodes": [], "allow_groups": ["studio"]}, OTHER),
])
async def test_an_admitted_peer_gets_every_step_with_the_shared_ones_marked(tmp_path, music, who):
    coord, svc = _owner(tmp_path, music)
    await coord.handle_music_capabilities_request(who, "req-3")
    payload = _sent(svc)
    assert payload["status"] == "success"
    assert set(payload["steps"]) == set(MUSIC_STEPS)
    assert payload["steps"]["yue2.synth"] == {"status": "shared", "state": "running"}
    # acestep.cpp is retired, so peer acestep.* steps are always unavailable/not_installed.
    assert payload["steps"]["acestep.generate"] == {"status": "unavailable", "state": "not_installed"}
    assert payload["steps"]["describe"] == {"status": "not_shared"}
    assert payload["adapters"] == []


@pytest.mark.asyncio
async def test_an_unshared_step_and_adapter_read_the_same_whether_the_model_exists_or_not(tmp_path):
    music = {**ON, "steps": ["yue2.synth"], "adapters": ["voice-gone"]}
    answers = []
    for i, (ace, adapters) in enumerate([
        (_Ace("running"), None),            # acestep installed; the granted voice-gone is not on disk
        (_Ace("not_installed"), [{"name": "voice-other", "kind": "voice", "halves": []}]),
    ]):
        folder = tmp_path / str(i)
        folder.mkdir()
        coord, svc = _owner(folder, music, capabilities=_caps(yue2=_Yue2(adapters=adapters), ace=ace))
        await coord.handle_music_capabilities_request(PEER, "req-4")
        answers.append(json.dumps(_sent(svc), sort_keys=True).encode())
    assert answers[0] == answers[1]
    payload = json.loads(answers[0])
    for step in ("acestep.generate", "acestep.cover", "acestep.repaint"):
        assert payload["steps"][step] == {"status": "not_shared"}
    assert payload["adapters"] == []      # a granted adapter that is missing reads as an unshared one


@pytest.mark.asyncio
@pytest.mark.parametrize("dirs", [WINDOWS_DIRS, POSIX_DIRS], ids=["windows-owner", "posix-owner"])
async def test_the_report_carries_no_path_pid_port_alias_or_holder(tmp_path, dirs):
    music = {**ON, "steps": list(MUSIC_STEPS), "adapters": ["voice-reader"]}
    coord, svc = _owner(tmp_path, music, capabilities=_caps(yue2=_Yue2(dirs=dirs)))
    svc._music_qc_judge_alias.return_value = "secret-judge-alias"
    await coord.handle_music_capabilities_request(PEER, "req-5")
    wire = json.dumps(_sent(svc))
    for word in FORBIDDEN + ("secret-audio-alias", "secret-judge-alias", "4242", "8099"):
        assert word not in wire, word
    check_privacy(wire)
    payload = json.loads(wire)
    assert payload["steps"]["describe"] == {"status": "shared"}
    assert payload["steps"]["judge"] == {"status": "shared"}


@pytest.mark.asyncio
async def test_voice_adapters_stay_unshared_by_default_and_carry_their_note_once_named(tmp_path):
    coord, svc = _owner(tmp_path, ON)                       # adapters: [] as the default
    await coord.handle_music_capabilities_request(PEER, "req-6")
    assert _sent(svc)["adapters"] == []

    folder = tmp_path / "named"
    folder.mkdir()
    coord, svc = _owner(folder, {**ON, "adapters": ["voice-reader"]})
    await coord.handle_music_capabilities_request(PEER, "req-6b")
    [voice] = _sent(svc)["adapters"]
    assert voice["name"] == "voice-reader" and voice["kind"] == "voice"
    assert "local listening only" in voice["note"]


def test_a_shared_step_whose_model_cannot_run_is_unavailable_with_the_engine_word():
    report = _caps(yue2=_Yue2(state="running", transcriber_problem="no SheetSage2 file"),
                   ace=_Ace("not_installed")).peer_report(
        ["yue2.transcribe", "yue2.synth", "acestep.generate", "judge"], [])
    assert report["steps"]["yue2.transcribe"] == {"status": "unavailable", "state": "running"}
    assert report["steps"]["yue2.synth"] == {"status": "shared", "state": "running"}
    assert report["steps"]["acestep.generate"] == {"status": "unavailable", "state": "not_installed"}
    assert report["steps"]["judge"] == {"status": "unavailable"}      # no judge alias configured


# -- the peer side -------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_peer_keeps_a_report_only_as_the_answer_to_its_own_request(tmp_path):
    coord, svc = make_coordinator(peers={OWNER: ProvedConnection(OWNER), OTHER: ProvedConnection(OTHER)})
    good = {"status": "success", "steps": {"yue2.synth": {"status": "shared", "state": "stopped"}}, "adapters": []}

    await coord.handle_music_capabilities_response(OWNER, {"request_id": "never-sent", **good})
    assert "music_capabilities" not in svc.peer_metadata.get(OWNER, {})

    async def answer(peer_id, message):
        rid = message["payload"]["request_id"]
        # Another node answering the same id is not the peer asked.
        await coord.handle_music_capabilities_response(OTHER, {"request_id": rid, **good})
        assert (OWNER, rid) in coord._pending_music_capabilities
        await coord.handle_music_capabilities_response(OWNER, {"request_id": rid, **good})
    svc.p2p_manager.send_message_to_peer = AsyncMock(side_effect=answer)

    result = await coord.request_music_capabilities_from_peer(OWNER, timeout=1)
    assert result["status"] == "success"
    assert svc.peer_metadata[OWNER]["music_capabilities"]["steps"]["yue2.synth"]["status"] == "shared"
    assert "music_capabilities" not in svc.peer_metadata.get(OTHER, {})
    assert coord._pending_music_capabilities == {}

    async def refuse(peer_id, message):
        await coord.handle_music_capabilities_response(OWNER, {
            "request_id": message["payload"]["request_id"], "status": "error",
            "error": MUSIC_NOT_ALLOWED_TEXT, "code": REFUSAL_NOT_ALLOWED})
    svc.p2p_manager.send_message_to_peer = AsyncMock(side_effect=refuse)
    result = await coord.request_music_capabilities_from_peer(OWNER, timeout=1)
    assert result == {"status": "error", "error": MUSIC_NOT_ALLOWED_TEXT, "code": REFUSAL_NOT_ALLOWED}
    assert "music_capabilities" not in svc.peer_metadata[OWNER]


@pytest.mark.asyncio
async def test_a_peer_that_does_not_answer_times_out_and_leaves_nothing_pending():
    coord, svc = make_coordinator(peers={OWNER: ProvedConnection(OWNER)})
    result = await coord.request_music_capabilities_from_peer(OWNER, timeout=0.05)
    assert result["status"] == "error" and coord._pending_music_capabilities == {}


def test_the_peer_takes_only_known_steps_and_words_from_a_report():
    kept = normalize_peer_report({
        "steps": {"yue2.synth": {"status": "shared", "state": "running", "pid": 4242, "port": 8099},
                  "acestep.generate": {"status": "maybe", "state": "running"},
                  "describe": {"status": "not_shared", "state": "running"},
                  "yue3.future": {"status": "shared"}},
        "adapters": [{"name": "voice-reader", "kind": "voice", "note": "local only", "path": "D:\\x"},
                     {"name": "D:\\dpc\\a.safetensors"}, {"name": "../up"}, "junk"],
        "card_wait": {"holders": ["x"]},
    })
    assert set(kept) == {"steps", "adapters"} and set(kept["steps"]) == set(MUSIC_STEPS)
    assert kept["steps"]["yue2.synth"] == {"status": "shared", "state": "running"}
    assert kept["steps"]["acestep.generate"] == {"status": "not_shared"}
    assert kept["steps"]["describe"] == {"status": "not_shared"}
    assert kept["adapters"] == [{"name": "voice-reader", "kind": "voice", "note": "local only"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("dirs", [WINDOWS_DIRS, POSIX_DIRS], ids=["windows-owner", "posix-owner"])
async def test_a_report_round_trips_and_merges_into_the_peers_capabilities(tmp_path, dirs):
    owner, owner_svc = _owner(tmp_path, {**ON, "steps": ["yue2.synth"]},
                              peers={PEER: ProvedConnection(PEER)}, capabilities=_caps(yue2=_Yue2(dirs=dirs)))
    peer, peer_svc = make_coordinator(peers={OWNER: ProvedConnection(OWNER)})
    peer_svc.peer_metadata[OWNER] = {"name": "Studio box"}

    async def peer_sends(_to, message):
        await owner.handle_music_capabilities_request(PEER, message["payload"]["request_id"])

    async def owner_sends(_to, message):
        await peer.handle_music_capabilities_response(OWNER, message["payload"])
    peer_svc.p2p_manager.send_message_to_peer = AsyncMock(side_effect=peer_sends)
    owner_svc.p2p_manager.send_message_to_peer = AsyncMock(side_effect=owner_sends)

    assert (await peer.request_music_capabilities_from_peer(OWNER, timeout=1))["status"] == "success"
    local = {"schema": "mp.capabilities/1", "engines": {}}
    merged = merge_peer_reports(local, peer.peer_music_reports())
    # S2: this node's own engines come first (`local`), then each peer.
    local_source, source = merged["compute_sources"]
    assert local_source == {"kind": "local", "engines": []}
    assert source["kind"] == "remote_node" and source["node_id"] == OWNER and source["name"] == "Studio box"
    assert source["steps"]["yue2.synth"] == {"status": "shared", "state": "running"}
    assert source["steps"]["acestep.generate"] == {"status": "not_shared"}
    check_privacy(json.dumps(merged["compute_sources"]))
    assert merged["engines"] == {} and local.get("compute_sources") is None


def test_merge_orders_sources_by_node_id_and_drops_a_disconnected_peer():
    coord, svc = make_coordinator(peers={OWNER: ProvedConnection(OWNER), OTHER: ProvedConnection(OTHER)})
    report = normalize_peer_report({"steps": {"acestep.generate": {"status": "shared", "state": "stopped"}}})
    svc.peer_metadata = {OTHER: {"music_capabilities": report}, OWNER: {"music_capabilities": report},
                         PEER: {"music_capabilities": report}}             # PEER is not connected
    merged = merge_peer_reports({}, coord.peer_music_reports())
    assert [s.get("node_id") for s in merged["compute_sources"]] == [None] + sorted([OWNER, OTHER])
    assert merge_peer_reports({}, {})["compute_sources"] == [{"kind": "local", "engines": []}]


def test_the_command_and_the_two_handlers_are_wired():
    from dpc_client_core.local_api import ALLOWED_COMMANDS
    from dpc_client_core.message_handlers.music_handler import (
        MusicCapabilitiesRequestHandler,
        MusicCapabilitiesResponseHandler,
    )
    from dpc_client_core.music.commands import MUSIC_COMMANDS, MusicCommandsMixin

    assert "query_remote_music_capabilities" in MUSIC_COMMANDS
    assert "query_remote_music_capabilities" in ALLOWED_COMMANDS
    assert getattr(MusicCommandsMixin.query_remote_music_capabilities, "dpc_slow", False)
    assert MusicCapabilitiesRequestHandler(None).command_name == "MUSIC_CAPABILITIES_REQUEST"
    assert MusicCapabilitiesResponseHandler(None).command_name == "MUSIC_CAPABILITIES_RESPONSE"


# -- the passport --------------------------------------------------------------------------------


def _identity(dirs):
    sep = "\\" if "\\" in dirs["models"] else "/"
    return {
        "engine": "yue2.cpp", "version": "abc1234 build", "commit": "abc1234",
        "binaries": [{"file": f"{dirs['models']}{sep}yue-server.exe", "bytes": 10, "sha256": "sha256:" + "1" * 64,
                      "path": dirs["models"]}],
        "server_args": {"port": 8099, "device": "CUDA0", "adapters": "split cache"},
        "models": {"backbone": {"file": f"{dirs['models']}{sep}YuE2-3B-Q8_0.gguf", "bytes": 5,
                                "sha256": "sha256:" + "2" * 64, "choice": "stock"}},
        "adapters": [{"name": "voice-reader", "source": {"file": f"{dirs['adapters']}{sep}v.safetensors",
                                                          "bytes": 3, "sha256": None},
                      "music": {"file": "v.music.safetensors", "bytes": 1, "sha256": None, "scale": 1.0}}],
        "pid": 4242, "card_wait": {"holders": ["music job j1"]}, "adapters_dir": dirs["adapters"],
        "build_note": "no build.json was read",
    }


@pytest.mark.parametrize("dirs", [WINDOWS_DIRS, POSIX_DIRS], ids=["windows-owner", "posix-owner"])
def test_the_passport_carries_names_and_hashes_and_no_path_pid_port_or_holder(dirs):
    passport, text = build_passport(
        engine="yue2.cpp", identity=_identity(dirs),
        engine_output={"format": "wav24", "sample_rate": 48000, "channels": 2, "bits": 24, "duration_s": 30.0,
                       "sha256": "sha256:" + "3" * 64, "latent_sha256": None, "file": "D:\\out.wav"},
        replay={"sent": {"style": "lofi", "lyrics": ""}, "replay": {"semantic_tokens": "1,2"}, "lm_seed": 7,
                "backbone": "stock", "port": 8099},
        device={"gpu": "Some GPU", "driver": "1.0", "source": "nvidia-smi", "pid": 1},
    )
    for word in ("D:\\", "/opt/", "pid", "port", "card_wait", "holders", "adapters_dir", "server_args", "4242",
                 "8099", "out.wav"):
        assert word not in text, word
    assert passport["models"][0]["file"] == "YuE2-3B-Q8_0.gguf"
    assert passport["engine_binaries"][0]["file"] == "yue-server.exe"
    assert passport["adapters"][0]["source"]["file"] == "v.safetensors"
    assert passport["lm_seed"] == 7 and passport["backbone"] == "stock"
    assert passport["engine_output"]["sample_rate"] == 48000
    assert json.loads(text) == passport


def test_a_passport_holding_a_path_in_its_replay_is_refused_and_an_unknown_engine_has_none():
    with pytest.raises(PrivacyError):
        build_passport(engine="acestep.cpp", identity={}, engine_output={},
                       replay={"lm_request": {"caption": "see /srv/dpc/notes"}, "lm_result": {"lm_seed": 1}})
    with pytest.raises(ProvenanceError):
        build_passport(engine="remote:dpc-node-x", identity={}, engine_output={}, replay={})
    passport, _ = build_passport(engine="acestep.cpp", identity={}, engine_output={},
                                 replay={"lm_result": {"audio_codes": "1,2", "lm_seed": 3, "extra": "x"},
                                         "sent": {"style": "not for acestep"}})
    assert passport["lm_result"] == {"audio_codes": "1,2", "lm_seed": 3} and "sent" not in passport
    assert passport["adapters"] == []


def test_the_step_tables_agree():
    assert set(caps_mod.STEP_ENGINES) <= set(MUSIC_STEPS)
    assert set(caps_mod.GENERATE_STEPS.values()) <= set(MUSIC_STEPS)


# -- the UI command ------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_ui_command_asks_every_connected_peer_and_answers_the_merged_report():
    from dpc_client_core.music.commands import MusicCommandsMixin

    report = normalize_peer_report({"steps": {"yue2.synth": {"status": "shared", "state": "stopped"}}})

    class _Coordinator:
        def __init__(self, service):
            self.service = service
            self.asked = []

        async def request_music_capabilities_from_peer(self, peer_id, timeout):
            self.asked.append(peer_id)
            if peer_id == OWNER:
                self.service.peer_metadata[OWNER]["music_capabilities"] = report
                return {"status": "success", **report}
            return {"status": "error", "error": MUSIC_NOT_ALLOWED_TEXT, "code": REFUSAL_NOT_ALLOWED}

        def peer_music_reports(self):
            return {p: {**m["music_capabilities"], "name": m.get("name")}
                    for p, m in self.service.peer_metadata.items() if "music_capabilities" in m}

    class _Service(MusicCommandsMixin):
        def __init__(self):
            self.p2p_manager = SimpleNamespace(peers={OWNER: object(), OTHER: object()})
            # OTHER had a report from before; its refusal now drops it.
            self.peer_metadata = {OWNER: {"name": "Studio box"}, OTHER: {"music_capabilities": report}}
            self.p2p_coordinator = _Coordinator(self)

        async def _music_jobs(self):
            return SimpleNamespace(capabilities=_caps())

    service = _Service()
    answer = await service.query_remote_music_capabilities()
    assert answer["status"] == "ok"
    assert sorted(service.p2p_coordinator.asked) == sorted([OWNER, OTHER])
    assert [s.get("node_id") for s in answer["capabilities"]["compute_sources"]] == [None, OWNER]
    assert answer["peers"] == {OWNER: {"status": "success"},
                               OTHER: {"status": "error", "code": REFUSAL_NOT_ALLOWED}}

    service.p2p_coordinator.asked.clear()
    await service.query_remote_music_capabilities(node_id=OWNER)
    assert service.p2p_coordinator.asked == [OWNER]
