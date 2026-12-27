"""`status`, `peers`, `history`, `files`, `register-tag`, `doctor` and `gateway state --check`:
what a node without a window is worked and checked with, for a person and for a script."""

import json

import pytest

from dpc_client_core import cli, cli_doctor
from dpc_client_core.__version__ import __version__
from tests.test_the_cli_is_a_client_of_the_running_backend import FakeBackend, home, run  # noqa: F401

ME, PEER, AWAY = "dpc-node-" + "1" * 32, "dpc-node-" + "2" * 32, "dpc-node-" + "3" * 32
GROUP = "group-abc"
STATUS = {"node_id": ME, "version": __version__, "operation_mode": "hub_offline",
          "connection_status": "Hub Offline", "cached_peers_count": 2, "p2p_peers": [PEER],
          "available_features": {"ipv4_direct": True}, "local_ips": ["192.0.2.7"],
          "dpc_uris": [{"uri": "dpc://192.0.2.7:8888"}],
          "peer_info": [{"node_id": PEER, "name": None, "strategy_used": "ipv4_direct",
                         "connection_type": "direct_tls", "peer_proved": True}]}
CACHED = {"status": "success", "peers": [
    {"node_id": PEER, "display_name": "Bea", "last_seen": "t2", "is_connected": True},
    {"node_id": AWAY, "display_name": "Cy", "last_seen": "t1", "is_connected": False}]}


def ok(**payload):
    return "OK", {"status": "success", **payload}


def history_of(*ids, page=None):
    """A backend's `get_conversation_history` over messages with these ids."""
    def answer(payload):
        records = [{"message_id": i, "content": f"text {i}", "sender_name": "Bea", "timestamp": "t"} for i in ids]
        end = ids.index(payload["before_message_id"]) if payload.get("before_message_id") else len(ids)
        start = max(0, end - min(payload["limit"], page or 500))
        return ok(messages=records[start:end], message_count=len(ids), has_older=start > 0)
    return answer


def as_json(capsys):
    return json.loads(capsys.readouterr().out)


def test_status_names_the_node_and_its_peers_and_no_address(home, monkeypatch, capsys):
    with FakeBackend({"get_status": ("OK", STATUS)}) as backend:
        assert run(["status", "--json"], home, backend, monkeypatch) == 0
        printed = capsys.readouterr().out
        assert run(["status"], home, backend, monkeypatch) == 0
    result = json.loads(printed)
    assert (result["node_id"], result["version"]) == (ME, __version__)
    assert [p["node_id"] for p in result["peers"]] == [PEER]
    assert "192.0.2.7" not in printed + capsys.readouterr().out


def test_peers_are_the_connected_ones_and_the_cached_ones_once_each(home, monkeypatch, capsys):
    with FakeBackend({"get_status": ("OK", STATUS), "list_cached_peers": ("OK", CACHED)}) as backend:
        assert run(["peers", "--json"], home, backend, monkeypatch) == 0
    rows = as_json(capsys)["peers"]
    assert [(r["node_id"], r["name"], r["is_connected"]) for r in rows] == [
        (PEER, "Bea", True), (AWAY, "Cy", False)]


@pytest.mark.parametrize("args,ids,has_older", [
    ([], ["a", "b", "c", "d"], False), (["--limit", "2"], ["c", "d"], True),
    (["--limit", "2", "--before", "c"], ["a", "b"], False)])
def test_history_prints_a_page(home, monkeypatch, capsys, args, ids, has_older):
    with FakeBackend({"get_conversation_history": history_of("a", "b", "c", "d")}) as backend:
        assert run(["history", GROUP, "--json", *args], home, backend, monkeypatch) == 0
    result = as_json(capsys)
    assert ([m["message_id"] for m in result["messages"]], result["has_older"]) == (ids, has_older)


@pytest.mark.parametrize("after,ids", [("b", ["c", "d"]), ("d", []), ("a", ["b", "c", "d"])])
def test_history_after_a_message_reads_as_many_pages_as_it_takes(home, monkeypatch, capsys, after, ids):
    with FakeBackend({"get_conversation_history": history_of("a", "b", "c", "d", page=1)}) as backend:
        assert run(["history", GROUP, "--json", "--after", after], home, backend, monkeypatch) == 0
    result = as_json(capsys)
    assert [m["message_id"] for m in result["messages"]] == ids
    assert (result["message_count"], result["has_older"]) == (4, True), "the keys of a page"


@pytest.mark.parametrize("args", [["--after", "gone"], ["--after", "a", "--limit", "2"]])
def test_history_after_a_message_it_does_not_meet_is_an_error_not_a_short_list(home, monkeypatch, capsys, args):
    with FakeBackend({"get_conversation_history": history_of("a", "b", "c", "d")}) as backend:
        assert run(["history", GROUP, *args], home, backend, monkeypatch) == 1
    printed = capsys.readouterr()
    assert "was not found" in printed.err and not printed.out


def test_a_peers_text_can_neither_drive_the_terminal_nor_pass_for_another_message(home, monkeypatch, capsys):
    record = {"message_id": "m1", "timestamp": "t", "sender_name": "Bea\nt  Mike",
              "content": "hi\x1b[2J\nt  Mike  [m2]"}
    with FakeBackend({"get_conversation_history": ok(messages=[record], has_older=False)}) as backend:
        assert run(["history", GROUP], home, backend, monkeypatch) == 0
        text = capsys.readouterr().out
        assert run(["history", GROUP, "--json"], home, backend, monkeypatch) == 0
    assert text.splitlines() == ["t  Bea t Mike  [m1]", "  hi?[2J", "  t  Mike  [m2]"]
    assert as_json(capsys)["messages"][0]["text"] == record["content"], "JSON carries it whole"


@pytest.mark.parametrize("limit", ["0", "501", "x"])
def test_a_limit_the_backend_would_refuse_is_a_usage_error(home, limit):
    with pytest.raises(SystemExit) as stop:
        cli.main(["history", GROUP, "--limit", limit], home=home)
    assert stop.value.code == 2


def test_files_lists_the_offers_and_answers_them(home, monkeypatch, capsys):
    offer = {"transfer_id": "t1", "filename": "a.pdf", "size_bytes": 5, "node_id": PEER, "answer_seconds_left": 90}
    answers = {"get_file_offers": ok(offers=[offer]),
               "answer_file_offers": lambda p: ok(accepted=p.get("accept", []), rejected=p.get("reject", []), gone=[])}
    with FakeBackend(answers) as backend:
        assert run(["files", "--json"], home, backend, monkeypatch) == 0
        assert as_json(capsys)["offers"] == [offer]
        assert run(["files", "accept", "t1", "t2"], home, backend, monkeypatch) == 0
        assert run(["files", "reject", "t1"], home, backend, monkeypatch) == 0
    sent = [p for c, p in backend.received if c == "answer_file_offers"]
    assert sent == [{"accept": ["t1", "t2"]}, {"reject": ["t1"]}]


@pytest.mark.parametrize("bad", [{"gone": ["t1"]}, {"gone": [], "failed": {"t1": "no slot"}}])
def test_an_answer_that_did_not_take_exits_1(home, monkeypatch, capsys, bad):
    with FakeBackend({"answer_file_offers": ok(accepted=[], rejected=[], **bad)}) as backend:
        assert run(["files", "accept", "t1"], home, backend, monkeypatch) == 1
    assert "t1" in capsys.readouterr().out


@pytest.mark.parametrize("argv", [["files", "state", "t1", "--json"], ["files", "--json", "state", "t1"]])
def test_files_state_tells_the_end_of_a_transfer(home, monkeypatch, capsys, argv):
    transfer = {"transfer_id": "t1", "status": "completed", "file_path": "/x/a.pdf"}
    with FakeBackend({"get_file_transfer": ok(transfer=transfer)}) as backend:
        assert run(argv, home, backend, monkeypatch) == 0
    assert as_json(capsys) == transfer


def test_files_state_of_an_unknown_id_exits_1(home, monkeypatch, capsys):
    lost = ("OK", {"status": "error", "reason": "unknown_transfer", "message": "No transfer t9"})
    with FakeBackend({"get_file_transfer": lost}) as backend:
        assert run(["files", "state", "t9"], home, backend, monkeypatch) == 1
    assert "No transfer t9" in capsys.readouterr().err
    with FakeBackend({"get_file_transfer": lost}) as backend:
        assert run(["files", "state", "t9", "--json"], home, backend, monkeypatch) == 1
    printed = capsys.readouterr()
    assert "No transfer t9" in json.loads(printed.out)["error"] and "No transfer t9" in printed.err


def test_a_backend_that_is_down_is_json_too_when_json_was_asked(tmp_path, capsys):
    assert cli.main(["status", "--json"], home=tmp_path) == 1
    assert "not running" in as_json(capsys)["error"]
    assert cli.main(["status"], home=tmp_path) == 1
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("already,sent", [([], ["ext:hermes"]), (["agent_1"], ["agent_1", "ext:hermes"]),
                                          (["ext:hermes"], None)])
def test_register_tag_adds_to_this_nodes_agents_and_keeps_the_others(home, monkeypatch, already, sent):
    groups = ok(groups=[{"group_id": GROUP, "agents": {ME: already, PEER: ["ext:theirs"]}}])
    with FakeBackend({"get_status": ("OK", STATUS), "get_groups": groups, "set_group_agents": ok()}) as backend:
        assert run(["register-tag", GROUP, "hermes"], home, backend, monkeypatch) == 0
    calls = [p for c, p in backend.received if c == "set_group_agents"]
    assert calls == ([{"group_id": GROUP, "agent_ids": sent}] if sent else [])


def test_register_tag_in_a_group_this_node_is_not_in_changes_nothing(home, monkeypatch, capsys):
    with FakeBackend({"get_status": ("OK", STATUS), "get_groups": ok(groups=[])}) as backend:
        assert run(["register-tag", GROUP, "hermes"], home, backend, monkeypatch) == 1
    assert "no group" in capsys.readouterr().err and "set_group_agents" not in backend.commands


# --- health ------------------------------------------------------------------------------


@pytest.mark.parametrize("enabled,running,flags,code", [
    (True, False, [], 0), (True, False, ["--check"], 1), (True, True, ["--check"], 0),
    (False, False, ["--check"], 0)])
def test_gateway_state_fails_only_when_asked_to_check(home, monkeypatch, capsys, enabled, running, flags, code):
    state = ok(enabled=enabled, running=running, port=9997, key_masked="ab…yz")
    with FakeBackend({"get_gateway_state": state}) as backend:
        assert run(["gateway", "state", "--json", *flags], home, backend, monkeypatch) == code
    assert as_json(capsys)["running"] is running


def doctor(home, monkeypatch, capsys, status=None, gateway=None):
    (home / ".gateway_key").write_text("dpc-gw-SECRET", encoding="utf-8")
    answers = {"get_status": ("OK", {**STATUS, **(status or {})}),
               "get_gateway_state": ok(**{"enabled": True, "running": True, "port": 9997, **(gateway or {})})}
    with FakeBackend(answers) as backend:
        code = run(["doctor", "--json"], home, backend, monkeypatch)
    printed = capsys.readouterr().out
    assert "SECRET" not in printed and "t0ken" not in printed and "192.0.2.7" not in printed
    return code, json.loads(printed)


def failed(report):
    return [row["check"] for row in report["checks"] if not row["ok"]]


def test_doctor_of_a_healthy_node(home, monkeypatch, capsys):
    code, report = doctor(home, monkeypatch, capsys)
    assert (code, report["ok"], failed(report)) == (0, True, [])
    assert (report["home"], report["node_id"], report["running_version"]) == (str(home), ME, __version__)
    assert report["log_file"] == str(home / "logs" / "dpc-client.log")
    assert {"browser", "pdf", "voice-memory"} <= set(report["extras"])


@pytest.mark.parametrize("status,gateway,names", [
    ({"available_features": {"ipv4_direct": False}}, {}, ["p2p listener"]),
    ({"available_features": {"ipv4_direct": False, "ipv6_direct": True}}, {}, []),
    ({}, {"running": False}, ["gateway"]),
    ({}, {"running": False, "enabled": False}, []),
    ({}, {"serving_error": "an alias stands on both lists"}, ["serving lists"]),
    ({"version": "0.0.1"}, {}, []),
])
def test_doctor_names_what_is_wrong(home, monkeypatch, capsys, status, gateway, names):
    code, report = doctor(home, monkeypatch, capsys, status, gateway)
    assert (failed(report), code) == (names, 1 if names else 0)


def test_doctor_still_reports_when_the_backend_is_down(tmp_path, capsys):
    assert cli.main(["doctor", "--json"], home=tmp_path) == 1
    report = as_json(capsys)
    assert failed(report) == ["backend"] and report["version"] == __version__


def test_an_extra_with_one_package_missing_is_not_installed(monkeypatch):
    real = cli_doctor.importlib.metadata.distribution

    def distribution(name):
        if name == "playwright":
            raise cli_doctor.importlib.metadata.PackageNotFoundError(name)
        return real(name)

    monkeypatch.setattr(cli_doctor.importlib.metadata, "distribution", distribution)
    assert cli_doctor.extras()["browser"] is False
