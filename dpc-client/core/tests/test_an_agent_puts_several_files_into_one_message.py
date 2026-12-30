"""An agent puts several files into one message, as a person does (ADR-049 Amendment 4).

One refused file refuses the message, the record is the agent's on every node, and the words
wake nobody. The ways in: the group bridge, the agent-chat bridge and `chat_post_file`.
"""

import asyncio
from pathlib import Path

import pytest

import cc_agent_bridge as agent_bridge
import cc_group_chat_bridge as group_bridge
from dpc_client_core import service as service_mod
from dpc_client_core.local_api import LocalApiServer
from dpc_client_core.service import CoreService
from tests._file_message_helpers import GROUP as NET_GROUP
from tests.test_a_file_description_is_signed_by_its_author_and_checked_on_arrival import (  # noqa: F401
    identities)
from tests.test_a_group_file_crosses_a_full_mesh_once import GROUP, records
from tests.test_an_agents_file_is_the_agents_on_every_node import (  # noqa: F401
    A, AGENT, B, C, chain, member, net, who)
from tests.test_an_external_agent_is_told_the_room_and_the_bridge_may_only_read_and_post import (
    _FakeWS, _frames)
from tests.test_an_external_agent_sends_a_file_through_both_bridges import (  # noqa: F401
    CHAT_ARGS, GROUP_ARGS, PATCH, _attachment, _file, _group_node, _kept, _run, _sha, backend, chat, home)
from tests import test_chat_post_file_posts_into_the_group_it_answers_in_as_the_agent as tool
from tests.test_chat_post_file_posts_into_the_group_it_answers_in_as_the_agent import (  # noqa: F401
    FLAC, FRIEND, MIKE, TR, _ctx, _GroupService, _in_root, registry, short_cards)

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 20


def _three(tmp_path):
    work = tmp_path / "work"
    return [_file(work, "fix.patch", PATCH), _file(work, "shot.png", PNG), _file(work, "notes.md", b"# hi\n")]


def _items(paths, **over):
    return [{"kind": "file", "file_path": str(p), "sha256": _sha(p.read_bytes()),
             "size_bytes": p.stat().st_size, **over} for p in paths]


async def _send(svc, items, name="Zcode", **kw):
    return await CoreService.send_group_agent_attachments(svc, GROUP, name, items, from_bridge=True, **kw)


# -- into a group ------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_files_are_one_message_of_the_agent_in_the_order_given(home, tmp_path):  # noqa: F811
    node, svc = _group_node(tmp_path)
    paths = _three(tmp_path)
    result = await _send(svc, _items(paths), text="@Ark three of them")
    assert result["status"] == "success", result
    (rec,) = records(node)
    assert (rec["sender_name"], rec["sender_type"], rec["agent_owner"]) == ("Zcode", "agent", node.me)
    assert rec["content"] == "@Ark three of them"
    assert [a["filename"] for a in rec["attachments"]] == ["fix.patch", "shot.png", "notes.md"]
    assert [Path(a["file_path"]).read_bytes() for a in rec["attachments"]] == [p.read_bytes() for p in paths]
    assert all(p.exists() for p in paths), "copied, never moved"
    assert svc.mentions == []
    (shown,) = node.api.named("group_file_received")
    assert who(shown) == (node.me, "Zcode", "agent", node.me)


@pytest.mark.asyncio
async def test_two_files_of_one_name_are_both_kept(home, tmp_path):  # noqa: F811
    node, svc = _group_node(tmp_path)
    paths = [_file(tmp_path / d, "log.txt", d.encode()) for d in ("one", "two")]
    assert (await _send(svc, _items(paths)))["status"] == "success"
    (rec,) = records(node)
    assert [Path(a["file_path"]).read_bytes() for a in rec["attachments"]] == [b"one", b"two"]
    assert _kept(node) == ["log.txt", "log_1.txt"]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["key", "script", "other bytes", "gone", "image", "not a dict"])
@pytest.mark.parametrize("place", [0, 2])
async def test_one_refused_file_refuses_the_message(home, tmp_path, bad, place):  # noqa: F811
    node, svc = _group_node(tmp_path)
    items = _items(_three(tmp_path))
    items[place] = {
        "key": lambda: _items([_file(home, "node.txt", b"secret")])[0],
        "script": lambda: _items([_file(tmp_path / "work", "run.py", b"1\n")])[0],
        "other bytes": lambda: {**items[place], "sha256": _sha(b"other")},
        "gone": lambda: {**items[place], "file_path": str(tmp_path / "gone.md")},
        "image": lambda: {"kind": "image", "image_base64": "x"},
        "not a dict": lambda: "fix.patch",
    }[bad]()
    result = await _send(svc, items, text="words")
    assert result["status"] == "error" and result["message"].startswith("refused: "), result
    assert records(node) == [] and _kept(node) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("count,sent", [(0, False), (1, True), (10, True), (11, False)])
async def test_a_message_takes_one_to_ten(home, tmp_path, count, sent):  # noqa: F811
    node, svc = _group_node(tmp_path)
    paths = [_file(tmp_path / "work", f"n{i}.txt", b"%d" % i) for i in range(count)]
    assert ((await _send(svc, _items(paths)))["status"] == "success") is sent
    assert len(_kept(node)) == (count if sent else 0)


@pytest.mark.asyncio
async def test_a_file_that_changes_after_the_check_leaves_no_copy_of_any(home, tmp_path, monkeypatch):  # noqa: F811
    from dpc_client_core import external_agent_file as eaf
    node, svc = _group_node(tmp_path)
    paths = _three(tmp_path)
    real = eaf.check_external_agent_files

    def then_changed(*args):
        checked = real(*args)
        paths[2].write_bytes(b"# ho\n")
        return checked

    monkeypatch.setattr(eaf, "check_external_agent_files", then_changed)
    result = await _send(svc, _items(paths))
    assert result["status"] == "error" and "changed after it was checked" in result["message"]
    assert records(node) == [] and _kept(node) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("room,name,posted", [
    ("group_with_other_nodes", "Zcode", True), ("group_with_other_nodes", "Anti", False),
    ("personal_group", "Anti", False)])
async def test_the_tag_rule_holds(home, tmp_path, room, name, posted):  # noqa: F811
    node, svc = _group_node(tmp_path, room=room)
    assert ((await _send(svc, _items(_three(tmp_path)), name))["status"] == "success") is posted
    assert len(records(node)) == int(posted)


@pytest.mark.asyncio
async def test_a_persons_files_are_still_the_persons_and_still_wake_agents(home, tmp_path):  # noqa: F811
    node, svc = _group_node(tmp_path)
    items = [{"kind": "file", "file_path": str(p), "size_bytes": 1} for p in _three(tmp_path)]
    result = await CoreService.send_group_attachments(svc, GROUP, items, "@Ark look")
    assert result["status"] == "success" and "sender_name" not in result
    (rec,) = records(node)
    assert rec["sender_type"] == "human" and "agent_owner" not in rec
    (shown,) = node.api.named("group_file_received")
    assert shown["sender_node_id"] == "user" and len(svc.mentions) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [None, "", "Stranger"])
async def test_a_call_with_no_registered_name_is_not_the_persons_message(home, tmp_path, name):  # noqa: F811
    node, svc = _group_node(tmp_path)
    result = await CoreService.send_group_agent_attachments(svc, GROUP, name, _items(_three(tmp_path)))
    assert result["status"] == "error" and records(node) == [] and _kept(node) == []


@pytest.mark.asyncio
async def test_the_server_marks_the_files_whatever_the_client_said():
    calls = []

    class Core:
        async def send_group_agent_attachments(self, group_id, agent_name, attachments, from_bridge=False):
            calls.append(from_bridge)
            return {"status": "success"}

    for client in ("group_bridge:Zcode", "ui"):
        server = LocalApiServer(Core(), port=0)
        server._auth_token = "tok"
        await server._handler(_FakeWS(_frames(client, ("send_group_agent_attachments", {
            "group_id": GROUP, "agent_name": "Zcode", "attachments": [], "from_bridge": False}))))
        await asyncio.sleep(0.05)
    assert calls == [True, True]


# -- on another node ---------------------------------------------------------------------------

def _knowing(*nodes):
    """The nodes, each told by HELLO that its peers take several files in one message."""
    for node in nodes:
        for told in node.service.peer_metadata.values():
            told["file_bundles"] = True
    return nodes


async def _post_over_the_net(node, text):
    items = _items([Path(i["file_path"]) for i in node.outbox(3)])
    result = await node.service.send_group_agent_attachments(NET_GROUP, AGENT, items, text=text)
    assert result["status"] == "success", result
    return result


async def _arrived(net, node):  # noqa: F811
    def all_here():
        history = node.monitor(NET_GROUP).message_history
        return history and len(history[0]["attachments"]) == 3
    await net.until(all_here, "the three files")
    await net.settle()
    [record] = node.monitor(NET_GROUP).message_history
    return record


@pytest.mark.parametrize("text", ["", "three takes"], ids=["no words", "words"])
@pytest.mark.asyncio
async def test_a_member_gets_one_message_under_the_agents_name(net, tmp_path, text):  # noqa: F811
    a, b = _knowing(member(net, tmp_path, "a", "b"), member(net, tmp_path, "b", "a"))
    sent = await _post_over_the_net(a, text)
    record = await _arrived(net, b)
    assert who(record) == (A, AGENT, "agent", A) and record["id"] == sent["message_id"]
    assert [x["filename"] for x in record["attachments"]] == ["clip0.mp4", "clip1.mp4", "clip2.mp4"]
    assert all(who(e) == (A, AGENT, "agent", A) for e in b.named("group_file_received"))
    assert all(p["file_sender"]["sender_name"] == AGENT for p in net.sent(A, "FILE_OFFER"))


@pytest.mark.asyncio
async def test_a_member_from_before_such_messages_still_gets_all_in_one(net, tmp_path):  # noqa: F811
    """It is from before agents' names as well, so whose name it shows is not promised."""
    a, b = member(net, tmp_path, "a", "b"), member(net, tmp_path, "b", "a")
    await _post_over_the_net(a, "three takes")
    assert (await _arrived(net, b))["sender_node_id"] == A
    assert ["file_sender" in p for p in net.sent(A, "FILE_OFFER")] == [True, False, False]


@pytest.mark.asyncio
async def test_the_name_does_not_wait_for_the_first_file(net, tmp_path):  # noqa: F811
    a, b = _knowing(member(net, tmp_path, "a", "b"), member(net, tmp_path, "b", "a"))
    deliver, first, go = net._deliver, [], asyncio.Event()

    async def the_first_last(to, frm, command, payload):
        if command == "FILE_OFFER" and not first:
            first.append(payload["transfer_id"])
        if command == "FILE_CHUNK" and payload["transfer_id"] == first[0]:
            await go.wait()
        await deliver(to, frm, command, payload)

    net._deliver = the_first_last
    await _post_over_the_net(a, "three takes")
    history = b.monitor(NET_GROUP).message_history
    await net.until(lambda: history and len(history[0]["attachments"]) == 2, "the other two")
    assert who(history[0]) == (A, AGENT, "agent", A)
    go.set()
    record = await _arrived(net, b)
    assert who(record) == (A, AGENT, "agent", A)
    assert [x["filename"] for x in record["attachments"]] == ["clip0.mp4", "clip1.mp4", "clip2.mp4"]


@pytest.mark.asyncio
async def test_a_relay_passes_all_of_them_on_under_the_agents_name(net, tmp_path):  # noqa: F811
    a, _b, c = _knowing(*chain(net, tmp_path))
    await _post_over_the_net(a, "three takes")
    record = await _arrived(net, c)
    assert {f for to, f, name, _p in net.frames if to == C and name == "FILE_OFFER"} == {B}
    assert who(record) == (A, AGENT, "agent", A)


@pytest.mark.asyncio
async def test_files_sent_again_still_name_the_agent(net, tmp_path):  # noqa: F811
    a, b = _knowing(member(net, tmp_path, "a", "b"), member(net, tmp_path, "b", "a"))
    net.refuse_to_send.add((A, "FILE_OFFER"))
    sent = await _post_over_the_net(a, "three takes")
    await net.settle()
    net.refuse_to_send.clear()
    assert (await a.service.send_attachments_again(NET_GROUP, sent["message_id"]))["status"] == "sending"
    assert who(await _arrived(net, b)) == (A, AGENT, "agent", A)


# -- into a one-to-one chat --------------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_chat_gets_them_in_one_record(chat, tmp_path):  # noqa: F811
    paths = _three(tmp_path)
    items = [_attachment(p, caption="look" if i == 0 else "") for i, p in enumerate(paths)]
    result = await chat.send_cc_agent_response("agent_001", sender_name="Zcode", attachments=items)
    assert result["status"] == "success", result
    (rec,) = chat.monitor.message_history
    assert rec["content"] == "look" and len(rec["attachments"]) == 3
    assert [Path(a["file_path"]).read_bytes() for a in rec["attachments"]] == [p.read_bytes() for p in paths]
    assert chat.local_api.broadcast_event.await_args.args[1]["attachments"] == rec["attachments"]


@pytest.mark.asyncio
async def test_the_chat_keeps_nothing_when_the_last_is_refused(chat, tmp_path):  # noqa: F811
    items = [_attachment(p) for p in _three(tmp_path)]
    one = _attachment(_three(tmp_path)[0])
    calls = [{"attachments": [*items[:2], {**items[2], "sha256": _sha(b"other")}]},
             {"attachments": []}, {"attachments": "x"}, {"attachments": [one] * 11},
             {"attachments": [one], "attachment": one}]
    for call in calls:
        result = await chat.send_cc_agent_response("agent_001", **call)
        assert result["status"] == "error" and result["message"].startswith("refused: "), call
    assert chat.monitor.message_history == []
    assert not chat.files.exists() or list(chat.files.iterdir()) == []


# -- the scripts -------------------------------------------------------------------------------

def test_the_group_script_repeats_the_flag(backend, tmp_path, monkeypatch, capsys):  # noqa: F811
    paths = _three(tmp_path)
    flags = [x for p in paths for x in ("--send-attachment", str(p))]
    assert _run(group_bridge, monkeypatch, *GROUP_ARGS, *flags, "--send", "why") == 0
    command = backend.sent[1]
    assert command["command"] == "send_group_agent_attachments"
    assert command["payload"] == {"group_id": "group-0a52389f2bb6", "agent_name": "Zcode", "text": "why",
                                  "attachments": _items([p.resolve() for p in paths])}
    assert capsys.readouterr().out.count("[SENT] file ") == 3


def test_the_chat_script_repeats_the_flag(backend, tmp_path, monkeypatch):  # noqa: F811
    paths = _three(tmp_path)
    flags = [x for p in paths for x in ("--send-attachment", str(p))]
    assert _run(agent_bridge, monkeypatch, *CHAT_ARGS, *flags, "--send", "why") == 0
    payload = backend.sent[1]["payload"]
    assert "text" not in payload and "attachment" not in payload
    assert payload["attachments"] == [_attachment(p.resolve(), caption="why" if i == 0 else "")
                                      for i, p in enumerate(paths)]


@pytest.mark.parametrize("bridge,args", [(group_bridge, GROUP_ARGS), (agent_bridge, CHAT_ARGS)])
def test_a_missing_one_sends_none(backend, tmp_path, monkeypatch, bridge, args):  # noqa: F811
    path = str(_three(tmp_path)[0])
    assert _run(bridge, monkeypatch, *args, "--send-attachment", path, "--send-attachment", path + ".gone") == 1
    assert backend.sent == []


# -- the embedded agent's tool -----------------------------------------------------------------

class _Service(_GroupService):
    async def send_group_agent_attachments(self, group_id, agent_name, attachments, text=""):
        files = [Path(a["file_path"]) for a in attachments]
        self.sent.append({"names": [f.name for f in files], "text": text, "agent_name": agent_name,
                          "sha256": [a["sha256"] for a in attachments]})
        return {"status": "success", "sender_name": tool.AGENT_NAME, "transfer_ids": [], "offline_members": [],
                "attachments": [{"filename": f.name, "size_bytes": 10, "mime_type": "audio/flac"} for f in files]}


@pytest.fixture
def studio(tmp_path, monkeypatch):
    monkeypatch.setattr(service_mod, "DPC_HOME_DIR", tmp_path / "dpc-home")
    return tmp_path


def _takes(ctx, count):
    for i in range(count):
        _in_root(ctx, f"outputs/take{i}.flac", FLAC + bytes([i]))
    return [f"{TR}/outputs/take{i}.flac" for i in range(count)]


@pytest.mark.asyncio
async def test_the_tool_posts_a_list_as_one_message(registry, studio):  # noqa: F811
    service = _Service()
    ctx = _ctx(studio, service, MIKE)
    out = await tool._run(registry, {"paths": _takes(ctx, 3), "caption": "takes"}, ctx)
    (sent,) = service.sent
    assert sent["names"] == ["take0.flac", "take1.flac", "take2.flac"] and sent["text"] == "takes"
    assert sent["sha256"] == [_sha(FLAC + bytes([i])) for i in range(3)]
    assert "one group message" in out and "3 of 4 files this turn" in out
    assert list((service_mod.DPC_HOME_DIR / "temp").iterdir()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["program", "twice", "five", "with path", "not a list", "closed store"])
async def test_the_tool_posts_none_and_frees_the_slots(registry, studio, case):  # noqa: F811
    service = _Service("approve")
    ctx = _ctx(studio, service, MIKE)
    takes = _takes(ctx, 5)
    _in_root(ctx, "outputs/bad.flac", b"MZ\x90\x00")
    _in_root(ctx, "memory/notes.md", b"private", raw=True)
    args = {"program": {"paths": [takes[0], f"{TR}/outputs/bad.flac"]}, "twice": {"paths": [takes[0]] * 2},
            "five": {"paths": takes}, "with path": {"paths": takes[:2], "path": takes[2]},
            "not a list": {"paths": takes[0]}, "closed store": {"paths": [takes[0], "memory/notes.md"]}}[case]
    out = await tool._run(registry, args, ctx)
    assert "⚠️" in out and service.sent == [], out
    assert ctx.posted_group_files == [] and ctx.posted_group_bytes == {}
    assert "Posted" in await tool._run(registry, {"paths": takes[:4]}, ctx)


@pytest.mark.asyncio
async def test_the_owners_card_shows_every_file(registry, studio):  # noqa: F811
    service = _Service("approve")
    ctx = _ctx(studio, service, FRIEND)
    out = await tool._run(registry, {"paths": _takes(ctx, 4)}, ctx)
    (card,) = service.cards
    for i in range(4):
        assert f"take{i}.flac" in card["details"] and _sha(FLAC + bytes([i]))[:16] in card["details"]
    assert len(service.sent) == 1, out


@pytest.mark.asyncio
async def test_a_file_changed_after_the_card_stops_all_of_them(registry, studio):  # noqa: F811
    service = _Service("approve")
    ctx = _ctx(studio, service, FRIEND)
    takes = _takes(ctx, 2)
    shown = service.announce_schedule_approval_request

    async def change_then_approve(**kwargs):
        (ctx.agent_root / takes[1]).write_bytes(FLAC + b"another")
        await shown(**kwargs)

    service.announce_schedule_approval_request = change_then_approve
    out = await tool._run(registry, {"paths": takes}, ctx)
    assert "changed after the card" in out and service.sent == []


@pytest.mark.asyncio
async def test_a_card_with_no_room_for_all_is_not_raised(registry, studio):  # noqa: F811
    service = _Service("approve")
    ctx = _ctx(studio, service, FRIEND)
    paths = []
    for i in range(3):
        name = f"outputs/{'long' * 30}{i}.flac"
        _in_root(ctx, name, FLAC + bytes([i]))
        paths.append(f"{TR}/{name}")
    out = await tool._run(registry, {"paths": paths}, ctx)
    assert "no room" in out and service.cards == [] and service.sent == []


@pytest.mark.asyncio
async def test_in_its_own_chat_they_ride_on_the_answer_or_none_does(registry, studio, monkeypatch):  # noqa: F811
    monkeypatch.setenv("DPC_HOME", str(studio / "dpc-home"))
    ctx = _ctx(studio, _Service(), MIKE, turn_class=tool.OWNER_TURN, chat=tool.AGENT_ID, rules={})
    takes = _takes(ctx, 3)
    _in_root(ctx, "outputs/bad.flac", b"MZ\x90\x00")
    out = await tool._run(registry, {"paths": [takes[0], f"{TR}/outputs/bad.flac"]}, ctx)
    assert "bad.flac" in out and ctx.posted_attachments == []
    out = await tool._run(registry, {"paths": takes, "caption": "takes"}, ctx)
    assert [a["filename"] for a in ctx.posted_attachments] == [f"take{i}.flac" for i in range(3)], out
    assert [a.get("caption") for a in ctx.posted_attachments] == ["takes", None, None]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["twice", "attached before", "changed under way", "cancelled"])
async def test_in_its_own_chat_a_late_refusal_takes_back_the_others(registry, studio, monkeypatch, case):  # noqa: F811
    from dpc_client_core.dpc_agent.tools import chat_files
    monkeypatch.setenv("DPC_HOME", str(studio / "dpc-home"))
    ctx = _ctx(studio, _Service(), MIKE, turn_class=tool.OWNER_TURN, chat=tool.AGENT_ID, rules={})
    first, second, third = _takes(ctx, 3)
    await tool._run(registry, {"path": third}, ctx)
    kept = Path(ctx.posted_attachments[0]["file_path"])
    paths = {"twice": [first, second, first], "attached before": [first, third]}.get(case, [first, second])
    real = chat_files.post_file

    def then(ctx, source, *args, **kw):
        if source.name == "take1.flac":
            if case == "cancelled":
                raise asyncio.CancelledError
            if case == "changed under way":
                source.write_bytes(b"MZ\x90\x00")
        return real(ctx, source, *args, **kw)

    monkeypatch.setattr(chat_files, "post_file", then)
    if case == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            chat_files._post_paths(ctx, paths, None)
    else:
        assert "⚠️" in await tool._run(registry, {"paths": paths}, ctx)
    assert [a["filename"] for a in ctx.posted_attachments] == ["take2.flac"]
    assert ctx.posted_new_copies == [str(kept)] and [p.name for p in kept.parent.iterdir()] == ["take2.flac"]


@pytest.mark.asyncio
@pytest.mark.parametrize("asker,posted", [(MIKE, True), (FRIEND, False)])
async def test_long_paths_are_too_much_for_a_card_and_not_for_the_owner(registry, studio, asker, posted):  # noqa: F811
    service = _Service("approve")
    ctx = _ctx(studio, service, asker)
    names = [f"outputs/{'long' * 45}{i}.flac" for i in range(3)]
    for i, name in enumerate(names):
        _in_root(ctx, name, FLAC + bytes([i]))
    out = await tool._run(registry, {"paths": [f"{TR}/{name}" for name in names]}, ctx)
    assert bool(service.sent) is posted and ("no room" in out) is not posted, out


@pytest.mark.asyncio
@pytest.mark.parametrize("length,asks", [(10, True), (180, False)])
async def test_the_card_of_the_agents_own_chat_shows_every_path_or_is_not_raised(studio, length, asks):
    from dpc_client_core.dpc_agent.owner_approval import Ask
    from dpc_client_core.dpc_agent.tools import chat_files
    ctx = _ctx(studio, _Service(), FRIEND, chat=tool.AGENT_ID, rules={})
    paths = [f"{'x' * length}{i}.flac" for i in range(3)]
    answer = chat_files._chat_post_file_approval(ctx, {"paths": paths})
    assert isinstance(answer, Ask) is asks
    assert not asks or all(path in str(answer) for path in paths)
