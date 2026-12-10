"""ComfyUI and the two holes Zcode found on 2026-12-10.

ADR-049 Decision 9: while a node that is not one of the owner's is in the room, the owner's
ComfyUI queue, history and server log are not shown, whoever asks: comfyui_check,
comfyui_wait, comfyui_queue_status and comfyui_diagnose refuse, except check, wait and
diagnose on a job this agent started in this chat; diagnose then leaves the server log out.
comfyui_progress shows only the running job of this chat there (Mike #150).

comfyui_convert wrote its output wherever output_path named, the DPC home included. Both its
paths now pass the file tools' gate on every turn, the owner's too.
"""
from __future__ import annotations

import asyncio
import json
import subprocess
from types import SimpleNamespace

import pytest

from dpc_client_core.dpc_agent.agent import OWNER_TURN
from dpc_client_core.dpc_agent.tools import comfyui
from dpc_client_core.dpc_agent.tools.registry import ToolContext
from dpc_client_core.firewall import ContextFirewall
from dpc_client_core.managers import comfyui_card
from tests.test_a_turn_that_is_not_the_owners_opens_no_private_file import (  # noqa: F401
    PROFILE, mixed, owner, world,
)

ME = "dpc-node-" + "a" * 32
FRIEND = "dpc-node-" + "c" * 32
GID = "group-0a52389f2bb6"
ROOM = "another person's node"


# -- the room -------------------------------------------------------------------


def _room_ctx(tmp_path, members, conversation_id=GID):
    root = tmp_path / "agent_ark"
    root.mkdir(exist_ok=True)
    group = SimpleNamespace(group_id=conversation_id, members=list(members), is_discord_bridge=False)
    service = SimpleNamespace(group_manager=SimpleNamespace(node_id=ME, get_group=lambda gid: group))
    # The owner asking: Decision 9 does not depend on who asked.
    return ToolContext(agent_root=root, message_source="group", turn_class=OWNER_TURN,
                       open_layers=frozenset({"L5", "L6", "EXT"}), conversation_id=conversation_id,
                       dpc_service=service)


@pytest.fixture
def jobs(monkeypatch):
    known = {}
    coordinator = SimpleNamespace(get_job=lambda pid: known.get(pid))
    monkeypatch.setattr(comfyui_card, "get_comfyui_coordinator", lambda: coordinator)
    return known


def _job(prompt_id, agent_id="agent_ark", conversation_id=GID):
    return SimpleNamespace(job_id="comfy_" + "0" * 12, prompt_id=prompt_id, agent_id=agent_id,
                           conversation_id=conversation_id)


CLOSED = {
    "comfyui_check": {"prompt_id": "p-owner"},
    "comfyui_wait": {"prompt_id": "p-owner"},
    "comfyui_queue_status": {},
    "comfyui_diagnose": {},
}


@pytest.mark.parametrize("tool", sorted(CLOSED))
def test_the_owners_own_request_beside_another_node_shows_no_queue_history_or_log(tmp_path, jobs, tool):
    result = getattr(comfyui, tool)(_room_ctx(tmp_path, [ME, FRIEND]), **CLOSED[tool])
    assert result.startswith("⚠️") and ROOM in result, result


@pytest.mark.parametrize("tool", sorted(CLOSED))
def test_a_group_of_the_owners_own_nodes_is_not_refused(tmp_path, jobs, tool):
    # No event loop in this ctx: reaching it means the room let the call through.
    result = getattr(comfyui, tool)(_room_ctx(tmp_path, [ME]), **CLOSED[tool])
    assert ROOM not in result and "no event loop" in result, result


@pytest.mark.parametrize("tool", ["comfyui_check", "comfyui_wait", "comfyui_diagnose"])
def test_a_job_started_in_this_chat_stays_checkable_by_its_id(tmp_path, jobs, tool):
    jobs["p-here"] = _job("p-here")
    result = getattr(comfyui, tool)(_room_ctx(tmp_path, [ME, FRIEND]), prompt_id="p-here")
    assert ROOM not in result and "no event loop" in result, result


@pytest.mark.parametrize("job,api_url", [
    (_job("p-x", conversation_id="group-1b63490a3cc7"), comfyui.DEFAULT_API_URL),  # another chat
    (_job("p-x", agent_id="agent_other"), comfyui.DEFAULT_API_URL),                # another agent
    (_job("p-x"), "http://203.0.113.5:8188"),                                      # not the local server
])
def test_a_job_of_another_chat_agent_or_server_stays_closed(tmp_path, jobs, job, api_url):
    jobs["p-x"] = job
    result = comfyui.comfyui_check(_room_ctx(tmp_path, [ME, FRIEND]), prompt_id="p-x", api_url=api_url)
    assert result.startswith("⚠️") and ROOM in result, result


def test_the_queue_stays_closed_even_with_a_job_of_this_chat(tmp_path, jobs):
    jobs["p-here"] = _job("p-here")
    result = comfyui.comfyui_queue_status(_room_ctx(tmp_path, [ME, FRIEND]))
    assert result.startswith("⚠️") and ROOM in result


def test_the_card_is_not_raised_for_what_the_room_closes(tmp_path, jobs):
    from dpc_client_core.dpc_agent.owner_approval import Refuse
    ctx = _room_ctx(tmp_path, [ME, FRIEND])
    verdict = comfyui._comfyui_approval("comfyui_queue_status")(ctx, {})
    assert isinstance(verdict, Refuse) and ROOM in verdict.text
    assert not isinstance(comfyui._comfyui_approval("comfyui_progress")(ctx, {}), Refuse)


class _Resp:
    def raise_for_status(self):
        pass

    def json(self):
        return {}


class _Client:
    async def get(self, url):
        return _Resp()


@pytest.mark.asyncio
@pytest.mark.parametrize("members,logs_shown", [([ME, FRIEND], False), ([ME], True)])
async def test_diagnose_on_this_chats_job_leaves_the_server_log_out_beside_another_node(
        tmp_path, jobs, monkeypatch, members, logs_shown):
    jobs["p-here"] = _job("p-here")
    fetched = []

    async def fake_logs(client, api_url, keyword="", max_lines=100):
        fetched.append(api_url)
        return "LOG-LINE-MARK"

    monkeypatch.setattr(comfyui, "_get_client", lambda: _Client())
    monkeypatch.setattr(comfyui, "_fetch_logs", fake_logs)
    ctx = _room_ctx(tmp_path, members)
    ctx.agent_event_loop = asyncio.get_running_loop()
    result = await asyncio.get_running_loop().run_in_executor(
        None, lambda: comfyui.comfyui_diagnose(ctx, prompt_id="p-here"))
    assert ("LOG-LINE-MARK" in result) is logs_shown
    assert bool(fetched) is logs_shown
    assert ("Server logs not shown" in result) is (not logs_shown)


class _Ws:
    """A ComfyUI WebSocket that reports two sampler steps of `prompt_id`, then the end."""

    def __init__(self, prompt_id):
        self.events = [
            {"type": "progress", "data": {"value": 1, "max": 4, "prompt_id": prompt_id}},
            {"type": "progress", "data": {"value": 2, "max": 4, "prompt_id": prompt_id}},
        ]

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def recv(self):
        if self.events:
            return json.dumps(self.events.pop(0))
        await asyncio.sleep(10)


@pytest.mark.asyncio
@pytest.mark.parametrize("members,running,shown", [
    ([ME, FRIEND], "p-owner", False),   # beside another node, someone else's job is running
    ([ME, FRIEND], "p-here", True),     # beside another node, this chat's job is running
    ([ME], "p-owner", True),            # the owner's own nodes only: shown as before
])
async def test_progress_beside_another_node_shows_only_this_chats_running_job(
        tmp_path, jobs, monkeypatch, members, running, shown):
    import websockets
    jobs["p-here"] = _job("p-here")
    monkeypatch.setattr(websockets, "connect", lambda *a, **k: _Ws(running))
    ctx = _room_ctx(tmp_path, members)
    ctx.agent_event_loop = asyncio.get_running_loop()
    result = await asyncio.get_running_loop().run_in_executor(
        None, lambda: comfyui.comfyui_progress(ctx, timeout=3))
    assert ("step 1/4" in result) is shown, result
    assert (ROOM in result) is (not shown), result


# -- comfyui_convert -------------------------------------------------------------


@pytest.fixture
def ffmpeg(monkeypatch):
    runs = []

    def fake_run(cmd, **kwargs):
        runs.append(cmd)
        open(cmd[-1], "wb").write(b"mp4")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(comfyui.subprocess, "run", fake_run)
    return runs


def _webp(path):
    from PIL import Image
    path.parent.mkdir(parents=True, exist_ok=True)
    frames = [Image.new("RGB", (8, 8), c) for c in ("red", "blue")]
    frames[0].save(path, save_all=True, append_images=frames[1:], duration=60, loop=0)
    return path


def _owner_with_write(world, rw):
    rules = world.tmp / "privacy_rules_rw.json"
    rules.write_text(json.dumps({
        "dpc_agent": {"enabled": True},
        "agent_profiles": {PROFILE: {
            "sandbox_extensions": {"read_only": [str(world.ext_root)], "read_write": [str(rw)],
                                   "extended_read_enabled": True, "extended_write_enabled": True},
        }},
    }), encoding="utf-8")
    ctx = owner(world)
    ctx.firewall = ContextFirewall(rules)
    return ctx


def test_the_owners_turn_does_not_write_into_the_dpc_home(world, ffmpeg):
    _webp(world.root / "in.webp")
    home = world.tmp / "home" / ".dpc"
    for target in (home / "clip.mp4", home / "privacy_rules.json"):
        result = comfyui.comfyui_convert(owner(world), "in.webp", str(target))
        assert result.startswith("⚠️ Not run:"), result
        assert not target.exists()
    assert ffmpeg == []


def test_a_granted_write_path_and_the_sandbox_still_take_the_output(world, ffmpeg):
    rw = world.tmp / "renders"
    rw.mkdir()
    _webp(world.root / "in.webp")
    ctx = _owner_with_write(world, rw)
    assert comfyui.comfyui_convert(ctx, "in.webp", str(rw / "clip.mp4")).startswith("Done.")
    assert (rw / "clip.mp4").exists()
    assert comfyui.comfyui_convert(ctx, "in.webp", "out/clip.mp4").startswith("Done.")
    assert (world.root / "out" / "clip.mp4").exists()
    # An absolute path inside the sandbox is the sandbox's path, not an extended one.
    assert comfyui.comfyui_convert(owner(world), str(world.root / "in.webp"),
                                   str(world.root / "out" / "b.mp4")).startswith("Done.")


def test_the_default_output_beside_a_read_only_input_is_refused(world, ffmpeg):
    _webp(world.ext_root / "in.webp")
    result = comfyui.comfyui_convert(owner(world), str(world.ext_root / "in.webp"))
    assert result.startswith("⚠️ Not run:"), result
    assert not (world.ext_root / "in.mp4").exists() and ffmpeg == []


def test_a_relative_input_is_read_from_the_sandbox_not_the_process_directory(world, ffmpeg, monkeypatch):
    monkeypatch.chdir(world.tmp)
    _webp(world.tmp / "only-here.webp")
    result = comfyui.comfyui_convert(owner(world), "only-here.webp", "out/x.mp4")
    assert "input file not found" in result and ffmpeg == []


def test_a_group_with_another_node_converts_only_inside_its_chat_folder(world, ffmpeg):
    chat = world.root / "chats" / GID
    _webp(chat / "in.webp")
    ctx = mixed(world, conversation_id=GID)
    assert comfyui.comfyui_convert(ctx, f"chats/{GID}/in.webp", f"chats/{GID}/out.mp4").startswith("Done.")
    refused = comfyui.comfyui_convert(ctx, f"chats/{GID}/in.webp", "work/out.mp4")
    assert refused.startswith("⚠️ Not run:") and not (world.root / "work" / "out.mp4").exists()


def test_the_tool_entry_says_where_paths_resolve():
    entry = next(e for e in comfyui.get_tools() if e.name == "comfyui_convert")
    props = entry.schema["parameters"]["properties"]
    assert "sandbox" in props["input_path"]["description"]
    assert "extended" in props["output_path"]["description"]
