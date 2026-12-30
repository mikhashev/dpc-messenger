"""An external agent sends a file through the group bridge and the agent-chat bridge
(ADR-049 Amendment 3).

A patch pasted into a message meets the length limit and loses its line endings, so the bridge
names a file and the backend sends the bytes. The backend reads the path with its own rights,
so one check stands before both ways in: a regular file, outside the DPC home but for the
outbox, of a listed type by name and by content, within the cap, and the bytes the bridge
hashed. A refusal leaves neither a record nor a copy.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import io
import json
import os
import tarfile
import types
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

import cc_agent_bridge as agent_bridge
import cc_group_chat_bridge as group_bridge
from dpc_client_core import external_agent_file as eaf
from dpc_client_core import service as service_mod
from dpc_client_core.dpc_agent.tools import chat_files
from dpc_client_core.local_api import LocalApiServer
from dpc_client_core.service import CoreService
from tests.test_a_group_file_crosses_a_full_mesh_once import (
    GROUP, _ids, _make_node, _Network, records,
)
from tests.test_an_external_agent_answers_a_one_to_one_chat_under_its_own_name import (
    _Monitor, _service,
)
from tests.test_an_external_agent_is_told_the_room_and_the_bridge_may_only_read_and_post import (
    _FakeWS, _frames,
)
from tests.test_chat_post_file_posts_into_the_group_it_answers_in_as_the_agent import _agent_author

PATCH = b"diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-a\n+b\n"
BODIES = {
    "lf": PATCH,
    "crlf": PATCH.replace(b"\n", b"\r\n"),
    "mixed": PATCH.replace(b"-a\n", b"-a\r\n"),
    "no last newline": PATCH[:-1],
    "empty": b"",
}


def _tar(form=tarfile.DEFAULT_FORMAT) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=form) as t:
        entry = tarfile.TarInfo("app/run.sh")
        entry.size = 200_000  # more than the part of a file that is looked at
        t.addfile(entry, io.BytesIO(os.urandom(entry.size)))
    return out.getvalue()


def _zip(*names) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name in names:
            z.writestr(name, "x")
    return out.getvalue()


TAR_GZ, ZIP = gzip.compress(_tar()), _zip("run.sh")


@pytest.fixture
def home(tmp_path, monkeypatch):
    """The DPC home, apart from the folder the agent works in."""
    folder = tmp_path / "dpc-home"
    folder.mkdir()
    monkeypatch.setenv("DPC_HOME", str(folder))
    monkeypatch.setattr(service_mod, "DPC_HOME_DIR", folder)
    return folder


def _file(folder: Path, name: str, data: bytes) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(data)
    return path


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# -- the one check -----------------------------------------------------------------------------

@pytest.mark.parametrize("name,data", [
    ("fix.patch", PATCH), ("fix.diff", PATCH), ("FIX.PATCH", PATCH), ("notes.md", b"# hi\n"),
    ("shot.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 20),
    ("build.tar.gz", TAR_GZ), ("Build.TGZ", gzip.compress(_tar(tarfile.GNU_FORMAT))),
    ("build.zip", ZIP), ("empty.zip", _zip()),
], ids=lambda v: v if isinstance(v, str) else "")  # the bytes of an archive make no name of a test
def test_a_listed_type_outside_the_home_goes_out(home, tmp_path, name, data):
    checked = eaf.check_external_agent_file(str(_file(tmp_path / "work", name, data)), 100)
    assert checked == (tmp_path / "work" / name, _sha(data), len(data))


@pytest.mark.parametrize("name,data,why", [
    ("run.py", b"print(1)\n", "not a type"),
    ("run.js", b"1\n", "not a type"),
    ("noext", b"text\n", "not a type"),
    ("fix.patch", b"MZ\x90\x00", "a program"),
    ("fix.patch", b"#!/bin/sh\nrm x\n", "a program"),
    ("fix.diff", b"\x89PNG\r\n\x1a\n", "image data"),
    ("fix.patch", b"a\x00b", "not text"),
    ("fix.patch", ZIP, "archive data"),
    ("build.zip", b"MZ\x90\x00", "a program"),
    ("build.zip", b"", "not archive"),
    ("build.tar.gz", gzip.compress(b"#!/bin/sh\n"), "not archive"),
    ("build.tar.gz", b"\x1f\x8bbroken", "not archive"),
    ("build.tar.gz.exe", TAR_GZ, "not a type"),
    ("build.tar", _tar(), "not a type"),
], ids=lambda v: v if isinstance(v, str) else "")
def test_another_type_or_a_name_its_content_belies_does_not(home, tmp_path, name, data, why):
    refusal = eaf.check_external_agent_file(str(_file(tmp_path / "work", name, data)), 100)
    assert isinstance(refusal, str) and why in refusal


def test_an_agents_own_list_does_not_grow_with_it():
    assert chat_files.head_refusal("fix.patch", PATCH) is not None
    assert chat_files.head_refusal("notes.md", PATCH) is None
    assert "not a type" in chat_files.head_refusal("build.zip", ZIP)
    assert "not a type" in chat_files.head_refusal("build.tar.gz", TAR_GZ)


@pytest.mark.parametrize("where", [
    "node.key", "node.txt", "config.json", "conversations/other/files/private.md", "temp/x.md",
    ".cc_outbox-old/x.md",
])
def test_nothing_of_the_dpc_home_goes_out(home, where):
    path = home / where
    refusal = eaf.check_external_agent_file(str(_file(path.parent, path.name, b"secret\n")), 100)
    assert isinstance(refusal, str) and "inside the DPC home" in refusal
    assert "secret" not in refusal


def test_but_the_outbox_of_the_home_does(home):
    path = _file(home / ".cc_outbox", "fix.patch", PATCH)
    assert eaf.check_external_agent_file(str(path), 100).path == path.resolve()


def test_a_link_and_a_detour_are_judged_by_the_file_behind_them(home, tmp_path):
    key = _file(home, "node.txt", b"secret\n")
    detour = tmp_path / "work" / ".." / "dpc-home" / "node.txt"
    (tmp_path / "work").mkdir()
    assert "inside the DPC home" in eaf.check_external_agent_file(str(detour), 100)
    link = tmp_path / "work" / "notes.txt"
    try:
        link.symlink_to(key)
    except OSError:
        pytest.skip("this account may not make a symbolic link")
    assert "inside the DPC home" in eaf.check_external_agent_file(str(link), 100)


@pytest.mark.skipif(os.name != "nt", reason="names differ only by case on Windows")
def test_the_home_in_another_case_is_the_home(home):
    path = _file(home, "node.txt", b"secret\n")
    assert "inside the DPC home" in eaf.check_external_agent_file(str(path).upper(), 100)


@pytest.mark.parametrize("path", [
    r"\\host.invalid\share\fix.patch", "//host.invalid/share/fix.patch", r"\/host.invalid/share/fix.patch",
    r"\\?\C:\work\fix.patch", r"\\.\COM4",
])
def test_a_path_on_the_network_or_of_a_device_is_not_even_looked_at(home, monkeypatch, path):
    def looked(*a, **k):
        raise AssertionError("looking signs in to the host")

    monkeypatch.setattr(Path, "resolve", looked)
    assert "network or device" in eaf.check_external_agent_file(path, 100)


@pytest.mark.parametrize("behind", ["//host.invalid/share/fix.patch", r"\\host.invalid\share\fix.patch"])
def test_a_link_to_the_network_is_not_sent_from(home, tmp_path, monkeypatch, behind):
    link = _file(tmp_path / "work", "fix.patch", PATCH)

    class Behind(type(link)):
        def __str__(self):
            return behind

        def is_file(self):
            raise AssertionError("looked at the host again")

    monkeypatch.setattr(Path, "resolve", lambda self, strict=False: Behind(link))
    assert "network or device" in eaf.check_external_agent_file(str(link), 100)


@pytest.mark.skipif(os.name != "nt", reason="a stream inside a file is an NTFS thing")
def test_a_stream_inside_a_file_is_not_a_file(home, tmp_path):
    tool = _file(tmp_path / "work", "tool.exe", b"MZ")
    stream = f"{tool}:fix.patch"
    Path(stream).write_bytes(PATCH)
    assert "stream" in eaf.check_external_agent_file(stream, 100)


def test_a_type_that_is_not_sent_is_not_read(home, tmp_path, monkeypatch):
    monkeypatch.setattr(eaf, "file_digest", lambda path: pytest.fail("read whole for nothing"))
    path = _file(tmp_path / "work", "disk.iso", b"x")
    assert "not a type" in eaf.check_external_agent_file(str(path), 100)


def test_a_file_that_grew_past_the_cap_while_it_was_read_is_refused(home, tmp_path, monkeypatch):
    path = _file(tmp_path / "work", "log.txt", b"x")
    monkeypatch.setattr(eaf, "file_digest", lambda path: ("0" * 64, 3 * 1024 * 1024, b"x"))
    assert isinstance(eaf.check_external_agent_file(str(path), 1), str)
    assert eaf.check_external_agent_file(str(path), 3).size == 3 * 1024 * 1024


def test_the_cap_the_folder_the_missing_and_the_relative(home, tmp_path):
    big = _file(tmp_path / "work", "big.txt", b"x" * 2048)
    assert isinstance(eaf.check_external_agent_file(str(big), 0.001), str)
    assert eaf.check_external_agent_file(str(big), 1).size == 2048
    assert "not a file" in eaf.check_external_agent_file(str(tmp_path / "work"), 100)
    assert "could not be read" in eaf.check_external_agent_file(str(tmp_path / "gone.txt"), 100)
    assert "absolute" in eaf.check_external_agent_file("big.txt", 100)
    for nothing in (None, "", "  ", 5):
        assert eaf.check_external_agent_file(nothing, 100) == "no file was named"


# -- into a group ------------------------------------------------------------------------------

def _group_node(tmp_path, *, room="personal_group", agents=("ext:Zcode",)):
    me = _ids(1)[0]
    node = _make_node(_Network(), tmp_path / "mesh", me, [], [me])
    svc = _agent_author(node)
    group = svc.group_manager.get_group(GROUP)
    group.agents, group.agent_names = {me: list(agents)}, {me: {}}
    svc._group_room = lambda gid: {"kind": room}
    svc._external_post_refusal = types.MethodType(CoreService._external_post_refusal, svc)
    return node, svc


async def _send(svc, path, name="Zcode", **kw):
    return await CoreService.send_group_agent_file(svc, GROUP, name, str(path), from_bridge=True, **kw)


def _kept(node):
    folder = node.root / GROUP / "files"
    return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []


@pytest.mark.asyncio
@pytest.mark.parametrize("name,data", [("build.tar.gz", TAR_GZ), ("build.zip", ZIP)], ids=["tar.gz", "zip"])
async def test_the_group_and_the_chat_get_an_archive_whole(home, chat, tmp_path, name, data):
    path = _file(tmp_path / "work", name, data)
    node, svc = _group_node(tmp_path)
    assert (await _send(svc, path))["status"] == "success"
    sent = await chat.send_cc_agent_response("agent_001", sender_name="Zcode", attachment=_attachment(path))
    assert sent["status"] == "success", sent
    for (rec,) in (records(node), chat.monitor.message_history):
        (att,) = rec["attachments"]
        assert att["filename"] == name and Path(att["file_path"]).read_bytes() == data


@pytest.mark.asyncio
@pytest.mark.parametrize("data", BODIES.values(), ids=BODIES.keys())
async def test_the_group_gets_the_bytes_as_they_were(home, tmp_path, data):
    node, svc = _group_node(tmp_path)
    path = _file(tmp_path / "work", "fix.patch", data)
    result = await _send(svc, path, text="the fix", expected_sha256=_sha(data), expected_size=len(data))
    assert result["status"] == "success", result
    (rec,) = records(node)
    assert (rec["sender_name"], rec["sender_type"], rec["content"]) == ("Zcode", "agent", "the fix")
    assert Path(rec["attachments"][0]["file_path"]).read_bytes() == data
    assert path.read_bytes() == data, "copied, never moved"
    assert svc.mentions == []


@pytest.mark.asyncio
@pytest.mark.parametrize("claimed", [{"expected_sha256": _sha(b"other")}, {"expected_size": 1}])
async def test_a_file_that_is_not_the_one_the_bridge_read_is_refused(home, tmp_path, claimed):
    node, svc = _group_node(tmp_path)
    result = await _send(svc, _file(tmp_path / "work", "fix.patch", PATCH), **claimed)
    assert result["status"] == "error" and "changed" in result["message"]
    assert records(node) == [] and _kept(node) == []


@pytest.mark.asyncio
async def test_a_file_that_changes_after_the_check_is_refused_by_its_copy(home, tmp_path, monkeypatch):
    node, svc = _group_node(tmp_path)
    path = _file(tmp_path / "work", "fix.patch", PATCH)
    real = eaf.check_external_agent_file

    def then_changed(*args):
        checked = real(*args)
        path.write_bytes(PATCH.replace(b"+b", b"+c"))
        return checked

    monkeypatch.setattr(eaf, "check_external_agent_file", then_changed)
    result = await _send(svc, path)
    assert result["status"] == "error" and "changed after it was checked" in result["message"]
    assert records(node) == [] and _kept(node) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("room,agents,name,posted", [
    ("group_with_other_nodes", ["ext:Zcode"], "Zcode", True),
    ("group_with_other_nodes", ["agent_ark"], "CC", False),   # the display name, not registered
    ("group_with_other_nodes", ["ext:Zcode"], "Anti", False),  # no name of this node's
    ("personal_group", ["agent_ark"], "CC", True),
    ("personal_group", ["ext:Zcode"], "Anti", False),
])
async def test_the_tag_rule_of_a_text_post_holds_for_a_file(home, tmp_path, room, agents, name, posted):
    node, svc = _group_node(tmp_path, room=room, agents=agents)
    result = await _send(svc, _file(tmp_path / "work", "fix.patch", PATCH), name)
    assert (result["status"] == "success") is posted, result
    assert len(records(node)) == len(_kept(node)) == int(posted)


@pytest.mark.asyncio
async def test_a_key_is_refused_and_the_words_with_it(home, tmp_path):
    node, svc = _group_node(tmp_path)
    result = await _send(svc, _file(home, "node.key", b"-----BEGIN"), text="here")
    assert result["status"] == "error" and "inside the DPC home" in result["message"]
    assert records(node) == [] and _kept(node) == []


@pytest.mark.asyncio
async def test_the_server_marks_the_bridges_file_whatever_the_client_said():
    calls = []

    class Core:
        async def send_group_agent_file(self, group_id, agent_name, file_path, from_bridge=False):
            calls.append(from_bridge)
            return {"status": "success"}

    for client in ("group_bridge:Zcode", "ui"):
        server = LocalApiServer(Core(), port=0)
        server._auth_token = "tok"
        await server._handler(_FakeWS(_frames(client, ("send_group_agent_file", {
            "group_id": GROUP, "agent_name": "Zcode", "file_path": "x",
            "from_bridge": client == "ui"}))))
        await asyncio.sleep(0.05)
    assert calls == [True, True], "no client of the API posts an agent's file past the checks"


@pytest.mark.asyncio
async def test_a_text_post_is_marked_for_the_bridge_only():
    calls = []

    class Core:
        async def send_group_agent_message(self, group_id, agent_name, text, from_bridge=False):
            calls.append(from_bridge)
            return {"status": "success"}

    for client in ("group_bridge:Zcode", "ui"):
        server = LocalApiServer(Core(), port=0)
        server._auth_token = "tok"
        await server._handler(_FakeWS(_frames(client, ("send_group_agent_message", {
            "group_id": GROUP, "agent_name": "Zcode", "text": "x", "from_bridge": client == "ui"}))))
        await asyncio.sleep(0.05)
    assert calls == [True, False]


# -- into a one-to-one chat --------------------------------------------------------------------

class _FilesMonitor(_Monitor):
    conversation_id = "agent_001"

    def __init__(self, folder):
        super().__init__()
        self.folder = folder

    def _get_conversation_dir(self):
        return self.folder


@pytest.fixture
def chat(home):
    service = _service()
    service.settings = SimpleNamespace(get=lambda section, key, default=None: default)
    service.firewall = SimpleNamespace(rules={})
    service.monitor = _FilesMonitor(home / "conversations" / "agent_001")
    service.manager._agent_monitors["agent_001"] = service.monitor
    service.files = service.monitor.folder / "files"
    return service


def _attachment(path, data=None, **over):
    data = path.read_bytes() if data is None else data
    return {"kind": "file", "file_path": str(path), "caption": "", "sha256": _sha(data),
            "size_bytes": len(data), **over}


@pytest.mark.asyncio
@pytest.mark.parametrize("data", BODIES.values(), ids=BODIES.keys())
async def test_the_chat_gets_the_bytes_and_the_window_is_told_of_the_file(chat, tmp_path, data):
    path = _file(tmp_path / "work", "fix.patch", data)
    result = await chat.send_cc_agent_response(
        "agent_001", sender_name="Zcode", attachment=_attachment(path, caption="the fix"))
    assert result["status"] == "success", result
    (rec,) = chat.monitor.message_history
    assert (rec["sender_name"], rec["content"]) == ("Zcode", "the fix")
    (att,) = rec["attachments"]
    assert att["type"] == "file" and Path(att["file_path"]).read_bytes() == data
    assert Path(att["file_path"]).parent == chat.files
    event = chat.local_api.broadcast_event.await_args.args[1]
    assert event["attachments"] == [att] and event["content"] == "the fix"


@pytest.mark.asyncio
async def test_a_file_without_words_says_what_it_is_and_a_text_carries_no_file(chat, tmp_path):
    path = _file(tmp_path / "work", "fix.patch", PATCH)
    await chat.send_cc_agent_response("agent_001", attachment=_attachment(path, caption="  "))
    await chat.send_cc_agent_response("agent_001", "ok")
    with_file, words = chat.monitor.message_history
    assert with_file["content"] == "Sent file: fix.patch (0.0 MB)"
    assert "attachments" not in words
    assert "attachments" not in chat.local_api.broadcast_event.await_args.args[1]


@pytest.mark.asyncio
async def test_two_files_with_the_same_words_are_two_messages(chat, tmp_path):
    path = _file(tmp_path / "work", "fix.patch", PATCH)
    for _ in range(2):
        await chat.send_cc_agent_response("agent_001", attachment=_attachment(path, caption="again"))
    assert len(chat.monitor.message_history) == 2
    assert sorted(p.name for p in chat.files.iterdir()) == ["fix.patch", "fix_1.patch"]


@pytest.mark.asyncio
async def test_a_refused_file_leaves_neither_a_record_nor_a_copy(chat, home, tmp_path):
    path = _file(tmp_path / "work", "fix.patch", PATCH)
    for bad in (_attachment(path, sha256=_sha(b"other")), _attachment(path, size_bytes=1),
                _attachment(_file(home, "node.key", b"k")), {"kind": "voice"}, "fix.patch", {}):
        result = await chat.send_cc_agent_response("agent_001", attachment=bad)
        assert result["status"] == "error" and result["message"].startswith("refused: "), bad
    assert (await chat.send_cc_agent_response("agent_001"))["status"] == "error"
    assert chat.monitor.message_history == [] and not chat.files.exists()
    chat.local_api.broadcast_event.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_record_that_cannot_be_written_takes_its_copy_with_it(chat, tmp_path):
    path = _file(tmp_path / "work", "fix.patch", PATCH)
    chat.monitor.add_message = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("disk"))
    result = await chat.send_cc_agent_response("agent_001", attachment=_attachment(path))
    assert result["status"] == "error"
    assert list(chat.files.iterdir()) == [] and path.read_bytes() == PATCH


# -- the scripts -------------------------------------------------------------------------------

class _WS:
    """A backend that tells of the post before it answers it, as the real one does."""

    def __init__(self, sent, payload, *, breaks=False):
        self.sent, self.payload, self.breaks, self.queue = sent, payload, breaks, []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def send(self, raw):
        frame = json.loads(raw)
        self.sent.append(frame)
        if frame["command"] == "auth":
            self.queue.append({"id": frame["id"], "status": "OK"})
        elif not self.breaks:
            self.queue += [{"event": "agent_chat_message", "payload": {"status": "error"}},
                           {"id": frame["id"], "status": "OK", "payload": self.payload}]

    async def recv(self):
        if not self.queue:
            raise RuntimeError("the connection broke") if not self.breaks else _Closed("closed")
        return json.dumps(self.queue.pop(0))


class _Closed(Exception):
    pass


@pytest.fixture
def backend(home, monkeypatch):
    import websockets
    (home / ".ws_token").write_text("tok", encoding="utf-8")
    for bridge in (agent_bridge, group_bridge):
        monkeypatch.setattr(bridge, "DPC_HOME", home)
        monkeypatch.setattr(bridge, "CONFIG_PATH", home / "config.ini")
    state = SimpleNamespace(sent=[], payload={"status": "success"}, breaks=False)
    monkeypatch.setattr(websockets, "connect",
                        lambda *a, **k: _WS(state.sent, state.payload, breaks=state.breaks))
    return state


def _run(bridge, monkeypatch, *args):
    monkeypatch.setattr("sys.argv", ["bridge", *args])
    with pytest.raises(SystemExit) as end:
        bridge.main()
    return end.value.code


GROUP_ARGS = ("--group", "group-0a52389f2bb6", "--as", "Zcode")
CHAT_ARGS = ("--conversation-id", "agent_001", "--as", "Zcode")


def test_the_group_script_names_the_file_and_its_hash(backend, tmp_path, monkeypatch, capsys):
    path = _file(tmp_path / "work", "fix.patch", BODIES["crlf"])
    assert _run(group_bridge, monkeypatch, *GROUP_ARGS, "--send-attachment", str(path), "--send", "why") == 0
    auth, command = backend.sent
    assert auth["client"] == "group_bridge:Zcode" and command["command"] == "send_group_agent_file"
    assert command["payload"] == {
        "group_id": "group-0a52389f2bb6", "agent_name": "Zcode", "file_path": str(path.resolve()),
        "text": "why", "expected_sha256": _sha(BODIES["crlf"]), "expected_size": len(BODIES["crlf"])}
    assert "[SENT] file fix.patch" in capsys.readouterr().out


def test_the_chat_script_puts_the_words_in_the_attachment_and_sends_no_text(
        backend, tmp_path, monkeypatch, capsys):
    path = _file(tmp_path / "work", "fix.patch", PATCH)
    words = _file(tmp_path / "work", "words.md", "`why`".encode())
    assert _run(agent_bridge, monkeypatch, *CHAT_ARGS, "--send-attachment", str(path),
                "--send-file", str(words)) == 0
    payload = backend.sent[1]["payload"]
    assert "text" not in payload, "a backend from before attachments must refuse, not post the words alone"
    assert payload["attachment"] == _attachment(path.resolve(), caption="`why`")
    assert "OK" in capsys.readouterr().out


@pytest.mark.parametrize("bridge,args", [(group_bridge, GROUP_ARGS), (agent_bridge, CHAT_ARGS)])
def test_a_refusal_a_broken_line_and_a_missing_file_are_told_apart(
        backend, tmp_path, monkeypatch, capsys, bridge, args):
    path = str(_file(tmp_path / "work", "fix.patch", PATCH))
    backend.payload = {"status": "error", "message": "refused: because"}
    assert _run(bridge, monkeypatch, *args, "--send-attachment", path) == 1
    assert "refused: because" in capsys.readouterr().out
    backend.breaks = True
    assert _run(bridge, monkeypatch, *args, "--send-attachment", path) == 3
    assert "before sending it again" in " ".join(capsys.readouterr().out.split())
    del backend.sent[:]
    assert _run(bridge, monkeypatch, *args, "--send-attachment", path + ".gone") == 1
    assert _run(bridge, monkeypatch, *args, "--send-attachment", path, "--send", "a", "--send-file", path) == 2
    assert backend.sent == []


@pytest.mark.parametrize("bridge,args", [(group_bridge, GROUP_ARGS), (agent_bridge, CHAT_ARGS)])
def test_a_backend_that_is_not_there_got_nothing(backend, tmp_path, monkeypatch, bridge, args):
    import websockets

    def refuse(*a, **k):
        raise ConnectionRefusedError("no backend")

    monkeypatch.setattr(websockets, "connect", refuse)
    path = str(_file(tmp_path / "work", "fix.patch", PATCH))
    assert _run(bridge, monkeypatch, *args, "--send-attachment", path) == 1


@pytest.mark.parametrize("bridge,args", [(group_bridge, GROUP_ARGS), (agent_bridge, CHAT_ARGS)])
def test_a_line_broken_by_the_system_after_the_file_went_out_is_unknown(
        backend, tmp_path, monkeypatch, capsys, bridge, args):
    """The same error before the command went out and after it: only the first one means nothing was sent."""
    monkeypatch.setattr(_WS, "recv", _reset_when_asked(_WS.recv))
    path = str(_file(tmp_path / "work", "fix.patch", PATCH))
    assert _run(bridge, monkeypatch, *args, "--send-attachment", path) == 3
    assert "UNKNOWN" in capsys.readouterr().out


@pytest.mark.parametrize("bridge,args", [(group_bridge, GROUP_ARGS), (agent_bridge, CHAT_ARGS)])
def test_a_line_that_breaks_while_the_file_goes_out_is_unknown(backend, tmp_path, monkeypatch, capsys, bridge, args):
    monkeypatch.setattr(_WS, "send", _break_after(_WS.send, 2))
    path = str(_file(tmp_path / "work", "fix.patch", PATCH))
    assert _run(bridge, monkeypatch, *args, "--send-attachment", path) == 3
    assert "UNKNOWN" in capsys.readouterr().out


@pytest.mark.parametrize("frames, status, told", [
    (1, "error", "[ERROR]"),   # it broke at the sign-in: nothing was sent
    (2, "sent", "[UNKNOWN]"),
])
def test_a_text_whose_line_broke_may_be_posted_only_once_it_went_out(
        backend, monkeypatch, capsys, frames, status, told):
    monkeypatch.setattr(_WS, "send", _break_after(_WS.send, frames))
    assert agent_bridge.send_response_sync("hi", "agent_001")["status"] == status
    assert told in capsys.readouterr().out


def _break_after(send, frames):
    async def broken(self, raw):
        await send(self, raw)
        if len(self.sent) == frames:
            raise ConnectionResetError("reset")
    return broken


def _reset_when_asked(recv):
    async def broken(self):
        if len(self.sent) > 1:
            raise ConnectionResetError("reset")
        return await recv(self)
    return broken


@pytest.mark.parametrize("bridge,args", [(group_bridge, GROUP_ARGS), (agent_bridge, CHAT_ARGS)])
@pytest.mark.parametrize("name", ["", " ", ".", "//host.invalid/share/fix.patch"])
def test_what_names_no_local_file_sends_nothing_not_even_the_words(
        backend, tmp_path, monkeypatch, bridge, args, name):
    monkeypatch.chdir(tmp_path)
    assert _run(bridge, monkeypatch, *args, "--send-attachment", name, "--send", "why") == 1
    assert backend.sent == []


@pytest.mark.parametrize("bridge,args", [(group_bridge, GROUP_ARGS), (agent_bridge, CHAT_ARGS)])
def test_a_refused_file_is_not_called_sent(backend, tmp_path, monkeypatch, capsys, bridge, args):
    path = str(_file(tmp_path / "work", "fix.patch", PATCH))
    backend.payload = {"status": "error", "message": "refused: because"}
    _run(bridge, monkeypatch, *args, "--send-attachment", path)
    out = capsys.readouterr().out
    assert "[NOT SENT]" in out and "[SENT]" not in out


@pytest.mark.parametrize("is_on, code", [(False, 1), (None, 0), (True, 0)])
def test_a_node_off_the_roster_sends_no_file(backend, tmp_path, monkeypatch, is_on, code):
    monkeypatch.setattr(group_bridge, "_this_node_on_roster", lambda group_id: is_on)
    path = str(_file(tmp_path / "work", "fix.patch", PATCH))
    assert _run(group_bridge, monkeypatch, *GROUP_ARGS, "--send-attachment", path) == code
    assert bool(backend.sent) == (code == 0)


def test_words_with_all_are_not_sent_into_a_group_and_code_is(backend, tmp_path, monkeypatch):
    path = str(_file(tmp_path / "work", "fix.patch", PATCH))
    assert _run(group_bridge, monkeypatch, *GROUP_ARGS, "--send-attachment", path, "--send", "@all look") == 1
    assert backend.sent == []
    assert _run(group_bridge, monkeypatch, *GROUP_ARGS, "--send-attachment", path, "--send", "`@all`") == 0


def test_a_text_answer_is_read_from_its_own_reply(backend, capsys):
    result = agent_bridge.send_response_sync("hi", "agent_001")
    assert result["status"] == "OK" and "5 chars" not in capsys.readouterr().out
    backend.payload = {"status": "error", "message": "no agent"}
    assert agent_bridge.send_response_sync("hi", "agent_001")["status"] == "error"
