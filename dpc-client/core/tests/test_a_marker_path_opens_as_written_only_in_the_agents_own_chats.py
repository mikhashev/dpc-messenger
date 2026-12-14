"""A marker's `conversations/<chat>/files/...` path opens as written, only in the agent's own chats.

The incident (group DPC Project, 2026-12-11): every later turn sees a pasted screenshot as
`[image: paste.png, WxH; kept at conversations/<group folder>/files/screenshots/paste.png
under the DPC home ...]`, relative on purpose so the machine's user name never reaches a cloud
prompt. One agent composed the absolute path wrongly twice (under its own sandbox, then with
the group folder's slug dropped); another composed it right. Mike's call (DPC Project #39-#40):
the read tools take the marker's path as written; a path the sandbox does not hold is looked
up under the DPC home with the same "a file of your own chat" check (`reads_own_chat_files`).
Read only; the discord rule stays; a refusal says the same whether the file exists or not.
"""

from __future__ import annotations

import json
import pathlib
import re
from types import SimpleNamespace

import pytest

from dpc_client_core.dpc_agent.context import file_attachment_markers, image_attachment_markers
from dpc_client_core.dpc_agent.tools.core import (
    list_dir, read_file, search_files, search_in_file, write_file,
)
from dpc_client_core.dpc_agent.tools.registry import ToolContext
from dpc_client_core.dpc_agent.tools.vision import _prepare_image, describe_image
from dpc_client_core.firewall import ContextFirewall

AGENT = "agent_johnny_f309700d"
OTHER_AGENT = "agent_other_00000001"
THIS_NODE = "dpc-node-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
GROUP_ID = "group-b88b65076b85"
GROUP_DIR = f"{GROUP_ID}-dpc-project"  # the folder carries the slug the incident dropped
STRANGER_DIR = "group-ccccdddd1111-not-mine"
PNG = b"\x89PNG\r\n\x1a\nHOME-COPY"
KEPT_AT = re.compile(r"kept at (\S+) under the DPC home")


class _Llm:
    def __init__(self):
        self.calls = []

    async def query(self, prompt, provider_alias=None, return_metadata=False, images=None, **kw):
        self.calls.append(images)
        return {"response": "a screenshot of a settings panel", "model": "fake-vl"}


def _group(conv: pathlib.Path, folder: str, group_id: str, agents: list) -> pathlib.Path:
    d = conv / folder
    shots = d / "files" / "screenshots"
    shots.mkdir(parents=True)
    (shots / "paste_1.png").write_bytes(PNG)
    (d / "files" / "note.txt").write_text(f"NOTE OF {folder}", encoding="utf-8")
    (d / "history.json").write_text(f"HISTORY OF {folder}", encoding="utf-8")
    (d / "metadata.json").write_text(json.dumps(
        {"group_id": group_id, "agents": {THIS_NODE: agents}}), encoding="utf-8")
    return d


@pytest.fixture(params=["DPC_HOME set", "DPC_HOME unset"])
def world(request, tmp_path, monkeypatch):
    """The DPC home from the environment variable, and from the user's home without it.

    With the variable set, the user's home holds a decoy store with the same group: a
    resolver that ignored DPC_HOME would open the decoy's file (CLAUDE.md, wave 3)."""
    user_home = tmp_path / "user"
    monkeypatch.setattr(pathlib.Path, "home", classmethod(lambda cls: user_home))
    if request.param == "DPC_HOME set":
        home = tmp_path / "elsewhere" / "dpc"
        monkeypatch.setenv("DPC_HOME", str(home))
        decoy = _group(user_home / ".dpc" / "conversations", GROUP_DIR, GROUP_ID, [AGENT])
        (decoy / "files" / "note.txt").write_text("DECOY", encoding="utf-8")
    else:
        monkeypatch.delenv("DPC_HOME", raising=False)
        home = user_home / ".dpc"
    conv = home / "conversations"
    root = home / "agents" / AGENT
    (root / "memory").mkdir(parents=True)
    (root / "memory" / "scratchpad.md").write_text("OWN SCRATCHPAD", encoding="utf-8")
    other_root = home / "agents" / OTHER_AGENT / "memory"
    other_root.mkdir(parents=True)
    (other_root / "scratchpad.md").write_text("OTHER AGENT SECRET", encoding="utf-8")
    (home / "secret.txt").write_text("HOME SECRET", encoding="utf-8")
    w = SimpleNamespace(home=home, conv=conv, root=root)
    w.group = _group(conv, GROUP_DIR, GROUP_ID, [AGENT])
    w.stranger = _group(conv, STRANGER_DIR, "group-ccccdddd1111", [OTHER_AGENT])
    rules = tmp_path / "privacy_rules.json"
    rules.write_text(json.dumps({
        "dpc_agent": {"enabled": True},
        # No extended path and extended reads off: the rule needs no profile entry.
        "agent_profiles": {AGENT: {"sandbox_extensions": {
            "read_only": [], "extended_read_enabled": False, "extended_write_enabled": False}}},
    }), encoding="utf-8")
    w.firewall = ContextFirewall(rules)
    return w


def _ctx(w, source="ui", llm=None):
    ctx = ToolContext(agent_root=w.root, firewall=w.firewall, message_source=source,
                      dpc_service=SimpleNamespace(llm_manager=llm) if llm else None)
    ctx._agent = SimpleNamespace(_firewall_profile=AGENT, _this_node_id=lambda: THIS_NODE)
    return ctx


def _marker_path(w) -> str:
    att = {"type": "image", "filename": "paste_1.png", "dimensions": {"width": 4, "height": 3},
           "file_path": str(w.group / "files" / "screenshots" / "paste_1.png")}
    (marker,) = image_attachment_markers({"attachments": [att]})
    (rel,) = KEPT_AT.findall(marker)
    return rel


# --- the incident shape -------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_marker_path_opens_with_describe_image_as_written(world):
    rel = _marker_path(world)
    assert rel == f"conversations/{GROUP_DIR}/files/screenshots/paste_1.png"
    llm = _Llm()

    answer = json.loads(await describe_image(_ctx(world, llm=llm), rel))

    assert answer["description"] == "a screenshot of a settings panel"
    assert len(llm.calls) == 1
    # The answer names the path as given: the absolute one carries the user name.
    assert answer["image_path"] == rel


@pytest.mark.asyncio
async def test_a_batch_names_each_chat_image_as_given(world):
    rel = _marker_path(world)
    backslashed = rel.replace("/", "\\")
    raw = await describe_image(_ctx(world, llm=_Llm()), image_paths=[rel, backslashed])
    results = json.loads(raw)["results"]
    assert [r["image_path"] for r in results] == [rel, backslashed]
    assert str(world.home) not in raw


def test_prepare_image_opens_the_file_under_the_dpc_home(world):
    source, image_b64, mime, err = _prepare_image(_ctx(world), _marker_path(world))
    assert err is None and mime == "image/png"
    assert source == (world.group / "files" / "screenshots" / "paste_1.png").resolve()


def test_read_file_list_dir_and_the_searches_take_the_same_spelling(world):
    ctx = _ctx(world)
    files = f"conversations/{GROUP_DIR}/files"
    assert read_file(ctx, f"{files}/note.txt") == f"NOTE OF {GROUP_DIR}"
    listing = list_dir(ctx, f"{files}/screenshots")
    assert "paste_1.png" in listing and "denied" not in listing
    assert "NOTE OF" in search_in_file(ctx, "NOTE", f"{files}/note.txt")
    assert "note.txt" in search_files(ctx, "NOTE", files)


@pytest.mark.parametrize("spell", [
    "conversations\\{g}\\files\\screenshots\\paste_1.png",
    "conversations/{g}\\files/screenshots\\paste_1.png",
    "./conversations/{g}/files/screenshots/paste_1.png",
], ids=["backslashes", "mixed", "dot-slash"])
def test_either_separator_opens_the_same_file(world, spell):
    source, _b64, _mime, err = _prepare_image(_ctx(world), spell.format(g=GROUP_DIR))
    assert err is None
    assert source == (world.group / "files" / "screenshots" / "paste_1.png").resolve()


def test_the_folder_without_its_slug_is_not_guessed(world):
    """The incident's second try: the group id without the folder's slug names no folder."""
    _s, _b, _m, err = _prepare_image(_ctx(world), f"conversations/{GROUP_ID}/files/screenshots/paste_1.png")
    assert err and "a file of this agent's chats" in err


# --- what stays closed --------------------------------------------------------------

def test_a_chat_the_agent_is_not_in_is_refused_in_the_same_words_whether_the_file_exists(world):
    ctx = _ctx(world)
    there = f"conversations/{STRANGER_DIR}/files/note.txt"
    absent = f"conversations/{STRANGER_DIR}/files/absent.txt"
    no_chat = "conversations/group-000000000000-nowhere/files/absent.txt"
    answers = {p: read_file(ctx, p) for p in (there, absent, no_chat)}
    assert "NOTE OF" not in answers[there]
    shapes = {a.replace(p, "<path>") for p, a in answers.items()}
    assert len(shapes) == 1, shapes
    (shape,) = shapes
    assert "Access denied" in shape
    assert "neither in the agent directory nor a file of this agent's chats" in shape
    assert str(world.home) not in shape


@pytest.mark.parametrize("escape", [
    f"conversations/../agents/{OTHER_AGENT}/memory/scratchpad.md",
    f"conversations/{GROUP_DIR}/files/../../../secret.txt",
    f"conversations/{GROUP_DIR}/files/../history.json",
    f"conversations/{GROUP_DIR}/metadata.json",
    "conversations",
    f"conversations\\{GROUP_DIR}\\files\\..\\..\\..\\secret.txt",
], ids=["other-agent", "home-secret", "history", "metadata", "the-store", "backslash-escape"])
def test_dot_dot_and_paths_outside_files_cannot_escape(world, escape):
    ctx = _ctx(world)
    answer = read_file(ctx, escape)
    assert "Access denied" in answer
    for text in ("OTHER AGENT SECRET", "HOME SECRET", "HISTORY OF", '"agents"'):
        assert text not in answer
    with pytest.raises(PermissionError):
        ctx.sandbox_or_chat_file(escape)


def test_dot_dot_that_stays_inside_the_chats_files_is_judged_where_it_leads(world):
    rel = f"conversations/{GROUP_DIR}/files/screenshots/../note.txt"
    assert read_file(_ctx(world), rel) == f"NOTE OF {GROUP_DIR}"


def test_a_write_tool_given_the_same_path_is_refused_and_writes_nowhere(world):
    ctx = _ctx(world)
    rel = f"conversations/{GROUP_DIR}/files/new.txt"
    answer = write_file(ctx, rel, "x")
    assert "only read" in answer
    assert not (world.group / "files" / "new.txt").exists()
    assert not (world.root / "conversations").exists()
    # Overwriting a file that is there: refused the same way.
    assert "only read" in write_file(ctx, f"conversations/{GROUP_DIR}/files/note.txt", "x")
    assert (world.group / "files" / "note.txt").read_text(encoding="utf-8") == f"NOTE OF {GROUP_DIR}"
    # A plain sandbox write still lands in the sandbox.
    assert "denied" not in write_file(ctx, "notes/today.md", "ok").lower()
    assert (world.root / "notes" / "today.md").read_text(encoding="utf-8") == "ok"


def test_the_sandbox_copy_wins_when_the_sandbox_holds_the_same_path(world):
    rel = f"conversations/{GROUP_DIR}/files/note.txt"
    in_sandbox = world.root / rel
    in_sandbox.parent.mkdir(parents=True)
    in_sandbox.write_text("SANDBOX COPY", encoding="utf-8")
    ctx = _ctx(world)
    assert read_file(ctx, rel) == "SANDBOX COPY"
    # A neighbour the sandbox does not hold still comes from the chat.
    source, _b, _m, err = _prepare_image(ctx, f"conversations/{GROUP_DIR}/files/screenshots/paste_1.png")
    assert err is None and source == (world.group / "files" / "screenshots" / "paste_1.png").resolve()


def test_absolute_paths_behave_as_before(world, tmp_path):
    ctx = _ctx(world)
    own = world.group / "files" / "note.txt"
    # Extended reads are off in this profile: an absolute path is refused as it was.
    assert "Extended path read access is disabled" in read_file(ctx, str(own))
    rules = tmp_path / "rules_on.json"
    rules.write_text(json.dumps({
        "dpc_agent": {"enabled": True},
        "agent_profiles": {AGENT: {"sandbox_extensions": {
            "read_only": [], "extended_read_enabled": True, "extended_write_enabled": False}}},
    }), encoding="utf-8")
    ctx.firewall = ContextFirewall(rules)
    assert read_file(ctx, str(own)) == f"NOTE OF {GROUP_DIR}"
    refused = read_file(ctx, str(world.stranger / "files" / "note.txt"))
    assert "Sandbox violation" in refused and "NOTE OF" not in refused


def test_a_discord_turn_still_reads_nothing_outside_the_sandbox(world):
    ctx = _ctx(world, source="discord")
    answer = read_file(ctx, f"conversations/{GROUP_DIR}/files/note.txt")
    assert "discord" in answer and "NOTE OF" not in answer
    _s, _b, _m, err = _prepare_image(ctx, _marker_path(world))
    assert err and "discord" in err


def test_a_turn_that_closes_the_file_names_the_path_as_given_not_the_absolute_one(world):
    """A group with another node, extended layer private: the audience gate refuses the
    chat file, and its refusal must not carry the DPC home (the user name) into the prompt."""
    from dpc_client_core.dpc_agent.agent import OTHER_NODE_TURN
    ctx = _ctx(world, source="group")
    ctx.turn_class, ctx.open_layers = OTHER_NODE_TURN, frozenset()
    rel = f"conversations/{GROUP_DIR}/files/note.txt"
    answer = read_file(ctx, rel)
    assert "Access denied" in answer and rel in answer
    assert str(world.home) not in answer and "NOTE OF" not in answer


# --- the marker says how --------------------------------------------------------------

def test_the_image_marker_says_to_pass_the_path_as_written_and_stays_one_line(world):
    att = {"type": "image", "filename": "paste_1.png",
           "file_path": str(world.group / "files" / "screenshots" / "paste_1.png")}
    (marker,) = image_attachment_markers({"attachments": [att]})
    assert "pass this path to describe_image as written, not as an absolute path" in marker
    assert "folder above agents/" not in marker
    assert str(world.home) not in marker
    assert "\n" not in marker and marker.count("[") == 1 and marker.endswith("]")


def test_the_file_marker_says_the_same_for_a_file_tool(world):
    att = {"type": "file", "filename": "note.txt", "mime_type": "text/plain", "size_mb": 0.01,
           "file_path": str(world.group / "files" / "note.txt")}
    (marker,) = file_attachment_markers({"attachments": [att]})
    assert f"kept at conversations/{GROUP_DIR}/files/note.txt under the DPC home" in marker
    assert "pass this path to a file tool as written" in marker
    assert read_file(_ctx(world), KEPT_AT.findall(marker)[0]) == f"NOTE OF {GROUP_DIR}"


def test_a_marker_without_a_conversations_path_keeps_the_older_wording():
    att = {"type": "image", "filename": "x.png", "file_path": "x.png"}
    (marker,) = image_attachment_markers({"attachments": [att]})
    assert "this chat's files folder, as x.png" in marker
    assert "pass this path" not in marker


# --- the marker's path glued to the agent's own folder (Forge, 2026-12-11 and 12-12) -------

def test_the_marker_path_glued_to_the_agents_folder_opens_the_chats_file(world):
    glued = str(world.root / _marker_path(world))
    source, _b, mime, err = _prepare_image(_ctx(world), glued)
    assert err is None and mime == "image/png"
    assert source == (world.group / "files" / "screenshots" / "paste_1.png").resolve()


@pytest.mark.parametrize("sep", ["\\", "/"], ids=["backslashes", "slashes"])
def test_a_glued_file_path_opens_with_either_separator_and_extended_reads_off(world, sep):
    glued = str(world.root) + sep + sep.join(["conversations", GROUP_DIR, "files", "note.txt"])
    assert read_file(_ctx(world), glued) == f"NOTE OF {GROUP_DIR}"


@pytest.mark.parametrize("sep", ["\\", "/"], ids=["backslashes", "slashes"])
def test_a_glued_path_in_either_spelling_still_meets_the_chat_gate(world, sep):
    """Reading backslashes as separators (for Linux and macOS) opens no chat the agent is not in."""
    glued = str(world.root) + sep + sep.join(["conversations", STRANGER_DIR, "files", "note.txt"])
    answer = read_file(_ctx(world), glued)
    assert "NOTE OF" not in answer and "Access denied" in answer


def test_a_glued_path_to_a_chat_the_agent_is_not_in_is_refused_as_written(world):
    ctx = _ctx(world)
    answer = read_file(ctx, str(world.root / "conversations" / STRANGER_DIR / "files" / "note.txt"))
    assert "Access denied" in answer and "NOTE OF" not in answer
    assert "neither in the agent directory nor a file of this agent's chats" in answer


def test_a_glued_dot_dot_path_does_not_escape(world):
    glued = str(world.root) + f"/conversations/{GROUP_DIR}/files/../../../secret.txt"
    answer = read_file(_ctx(world), glued)
    assert "HOME SECRET" not in answer and "Access denied" in answer


def test_a_file_that_is_at_the_glued_path_is_not_taken_for_the_chats(world):
    """Such an absolute path is judged as any other one (here: extended reads off)."""
    in_sandbox = world.root / "conversations" / GROUP_DIR / "files" / "note.txt"
    in_sandbox.parent.mkdir(parents=True)
    in_sandbox.write_text("SANDBOX COPY", encoding="utf-8")
    answer = read_file(_ctx(world), str(in_sandbox))
    assert "Extended path read access is disabled" in answer and "NOTE OF" not in answer


def test_a_glued_path_is_never_a_write_into_the_chat(world):
    ctx = _ctx(world)
    glued = str(world.root / "conversations" / GROUP_DIR / "files" / "new.txt")
    write_file(ctx, glued, "x")
    assert not (world.group / "files" / "new.txt").exists()


def test_a_missing_chat_file_answer_says_how_to_pass_the_path(world):
    ctx = _ctx(world)
    absent = f"conversations/{GROUP_DIR}/files/screenshots/absent.png"
    _s, _b, _m, err = _prepare_image(ctx, absent)
    assert "File not found" in err and "passed exactly as written" in err
    glued_absent = str(world.root / absent)
    _s, _b, _m, err = _prepare_image(ctx, glued_absent)
    assert "File not found" in err and "passed exactly as written" in err
    assert "passed exactly as written" in read_file(ctx, absent)


def test_a_missing_file_outside_any_chat_keeps_the_plain_answer(world):
    answer = read_file(_ctx(world), "notes/absent.txt")
    assert answer == "⚠️ File not found: notes/absent.txt"
