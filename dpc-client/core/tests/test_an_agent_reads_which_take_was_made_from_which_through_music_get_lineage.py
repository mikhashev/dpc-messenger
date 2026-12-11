"""`music_get_lineage` (Mike, DPC Project #60, 2026-12-11): the parents and children of one library track
or take, each with its job's type and date, from the builder the player's Evolution view reads
(`music/lineage.py`, `mp.lineage/1`, through `get_music_lineage`). A job's intent node is stepped over:
a take's parent is what its job started from, or "made from text". In a chat-scoped turn a node of
another chat, or an imported track, is named without its id, and no discard reason or graph count is
given.

The store is the lineage test's (two generate jobs, a Keep and a Discard, an edit job with two sibling
takes on the kept take) plus a cover of an imported track; the service is a fake that builds the
document with the real `build_lineage`.
"""

from __future__ import annotations

import asyncio
import copy
from pathlib import Path

import pytest

from dpc_client_core.dpc_agent.agent import ASKER_HUMAN, Asker
from dpc_client_core.dpc_agent.owner_approval import Ask, Refuse
from dpc_client_core.dpc_agent.tools import music as music_tools
from dpc_client_core.dpc_agent.tools.registry import ToolContext
from dpc_client_core.music import job_schemas as js
from dpc_client_core.music import lineage
from tests.test_the_song_lineage_graph_links_takes_edits_and_rejections_with_their_reasons import (
    A, E, E1, E2, T1, job, store, take,
)

AGENT = "agent-a"
CHAT = "chat-1"
GROUP = "group-friends"
C, C2 = "job_" + "c" * 16, "job_" + "d" * 16
C1 = "tak_" + "c" * 16
IMPORTED = "trk_imported"
NO_HOME = Path(__file__).parent / "_no_dpc_home_here"   # agent and chat names are not looked up
FRIEND = Asker(ASKER_HUMAN, "Miron", "dpc-node-friend", is_owner=False, verified=True)


def _world(edit_chat=CHAT):
    jobs, takes = store()
    for j in jobs:   # every job is the agent's: the generate jobs in the 1:1, the edit where asked
        j["requested_by"] = {"kind": js.REQUESTER_AGENT, "agent_id": AGENT,
                             "conversation_id": edit_chat if j["id"] == E else CHAT}
    cover = job(C, type=js.COVER, track_id=IMPORTED, created="2026-11-26T09:00:00.000Z", takes=[C1],
                params={"source_track_id": IMPORTED, "caption": "acoustic", "engine": "yue2"})
    queued = job(C2, type=js.COVER, track_id=IMPORTED, state=js.QUEUED, created="2026-11-26T10:00:00.000Z",
                 params={"source_track_id": IMPORTED, "caption": "piano", "engine": "yue2"})
    for j in (cover, queued):
        j["requested_by"] = {"kind": js.REQUESTER_AGENT, "agent_id": AGENT, "conversation_id": CHAT}
    jobs += [cover, queued]
    takes.append(take(C1, C, 1, lib="trk_c1", created="2026-11-26T09:05:00.000Z"))
    return jobs, takes


def _service(monkeypatch, world):
    jobs, takes = world
    library = {t["library_track_id"] for t in takes if t.get("library_track_id")} | {IMPORTED}
    calls = []

    def entry_of(lib_id):
        return {"title": "Imported demo"} if lib_id == IMPORTED else None

    def call(ctx, method, *, timeout=music_tools.SERVICE_CALL_TIMEOUT_S, **kw):
        calls.append((method, kw))
        if method == "get_music_take":
            t = next((t for t in takes if t["id"] == kw["take_id"]), None)
            if t is None:
                return {"status": "error", "code": "not_found", "message": f"no take {kw['take_id']!r}"}
            return {"status": "ok", "take": {"take_id": t["id"], "job_id": t["job_id"],
                                             "library_track_id": t.get("library_track_id")}}
        if method == "get_music_job":
            j = next((j for j in jobs if j["id"] == kw["job_id"]), None)
            return {"status": "ok", "job": j} if j else {"status": "error", "code": "not_found", "message": "no"}
        if method == "list_music_jobs":
            return {"status": "ok", "jobs": copy.deepcopy(jobs)}
        if method == "list_music_library":
            by_lib = {t["library_track_id"]: t for t in takes if t.get("library_track_id")}
            return {"status": "ok", "entries": [
                {"id": lib, "origin": "generated", "source": {"lineage": {"job_id": by_lib[lib]["job_id"]}}}
                if lib in by_lib else {"id": lib, "origin": "folder", "source": {"kind": "folder"}}
                for lib in sorted(library)]}
        if method == "get_music_lineage":
            if kw.get("track_id") and kw["track_id"] not in library:
                return {"status": "error", "code": "unknown_track", "message": f"no library track {kw['track_id']!r}"}
            try:
                doc = lineage.build_lineage(copy.deepcopy(jobs), copy.deepcopy(takes), track_id=kw.get("track_id"),
                                            job_id=kw.get("job_id"), entry_of=entry_of, dpc_home_dir=NO_HOME)
            except lineage.LineageError as exc:
                return {"status": "error", "code": exc.code, "message": exc.message}
            return {"status": "ok", "lineage": doc}
        raise AssertionError(method)

    monkeypatch.setattr(music_tools, "_service_call", call)
    return calls


def _ctx(tmp_path, *, conversation=CHAT, asker=None):
    root = tmp_path / AGENT
    if asker is None:
        return ToolContext(agent_root=root, turn_class="owner", message_source="ui", conversation_id=conversation)
    return ToolContext(agent_root=root, turn_class="other_node", message_source="group", asker=asker,
                       open_layers=frozenset(), conversation_id=conversation)


def test_a_take_with_a_parent_names_the_parent_its_job_type_date_and_region(tmp_path, monkeypatch):
    _service(monkeypatch, _world())
    out = music_tools.music_get_lineage(_ctx(tmp_path), take_id=E1)
    lines = out.splitlines()
    assert lines[0] == f'lineage of take {E1}, "song v1", library track trk_e1, decision pending, QA passed'
    assert lines[1] == "parents:"
    assert lines[2] == (f'- take {T1}, "song v1", library track trk_one, decision keep, QA passed; made by job {E} '
                        "(edit, regenerate_region, 2026-11-25 12:00): regenerate_region 20–30 s")
    assert lines[3:5] == ["children:", "- none"]
    assert lines[5] == "the whole graph: 2 job(s), 4 take(s) (1 kept, 2 discarded, 1 pending)"


def test_the_parent_take_by_its_track_is_made_from_text_and_lists_its_edit_children_with_reasons(tmp_path, monkeypatch):
    _service(monkeypatch, _world())
    out = music_tools.music_get_lineage(_ctx(tmp_path), track_id="trk_one")
    assert out.splitlines()[0].startswith(f"library track trk_one is take {T1}")
    assert f"- none: made from text by job {A} (generate_from_text, 2026-11-25 10:00)" in out
    assert f"- take {E1}, \"song v1\", library track trk_e1, decision pending, QA passed; made by job {E}" in out
    assert f"- take {E2}, \"song v2\", library track trk_e2, decision discard (reason: seam clicks)" in out
    # Nothing of the request: no style, no lyrics.
    assert "indie rock" not in out and "line one" not in out


def test_a_root_track_has_no_parent_and_its_cover_jobs_are_its_children(tmp_path, monkeypatch):
    _service(monkeypatch, _world())
    out = music_tools.music_get_lineage(_ctx(tmp_path), track_id=IMPORTED)
    lines = out.splitlines()
    assert lines[0] == f'lineage of library track {IMPORTED} "Imported demo" (not made by a music job here)'
    assert lines[1:3] == ["parents:", "- none (a root)"]
    assert f"- take {C1}, \"song v1\", library track trk_c1, decision pending, QA passed; made by job {C} " \
           "(cover, 2026-11-26 09:00): cover of" in out
    assert f"- no take yet; job {C2} (cover, 2026-11-26 10:00): cover of, queued" in out
    # The cover's take names its source as its parent.
    take_out = music_tools.music_get_lineage(_ctx(tmp_path), take_id=C1)
    assert (f'- library track {IMPORTED} "Imported demo" (not made by a music job here); made by job {C} '
            "(cover, 2026-11-26 09:00): cover of") in take_out


def test_an_unknown_id_and_bad_arguments_are_said(tmp_path, monkeypatch):
    calls = _service(monkeypatch, _world())
    ctx = _ctx(tmp_path)
    assert music_tools.music_get_lineage(ctx, take_id="tak_nope") == \
        "⚠️ reading the lineage of take tak_nope failed: not_found: no take 'tak_nope'"
    assert music_tools.music_get_lineage(ctx, track_id="trk_nope") == \
        "⚠️ reading the lineage of track trk_nope failed: unknown_track: no library track 'trk_nope'"
    n = len(calls)
    assert "give track_id or take_id" in music_tools.music_get_lineage(ctx)
    assert "not both" in music_tools.music_get_lineage(ctx, track_id="trk_one", take_id=E1)
    assert len(calls) == n


def test_a_chat_scoped_turn_names_another_chats_parent_without_its_id_and_gives_no_reason(tmp_path, monkeypatch):
    _service(monkeypatch, _world(edit_chat=GROUP))
    ctx = _ctx(tmp_path, conversation=GROUP, asker=FRIEND)
    out = music_tools.music_get_lineage.__wrapped__(ctx, take_id=E2)
    assert out.splitlines()[0] == f'lineage of take {E2}, "song v2", library track trk_e2, decision discard, QA passed'
    assert f"- a take outside this chat; made by job {E} (edit, regenerate_region, 2026-11-25 12:00)" in out
    assert T1 not in out and "trk_one" not in out and A not in out
    assert "seam clicks" not in out and "the whole graph" not in out


def test_a_chat_scoped_turn_is_refused_alike_for_another_chats_take_and_an_unknown_one(tmp_path, monkeypatch):
    _service(monkeypatch, _world(edit_chat=GROUP))
    ctx = _ctx(tmp_path, conversation=GROUP, asker=FRIEND)
    other = music_tools.music_get_lineage.__wrapped__(ctx, take_id=T1)
    unknown = music_tools.music_get_lineage.__wrapped__(ctx, take_id="tak_0000000000000000")
    assert "not_your_job" in other and other.replace(T1, "<ID>") == unknown.replace("tak_0000000000000000", "<ID>")
    for track in ("trk_one", IMPORTED):
        out = music_tools.music_get_lineage.__wrapped__(ctx, track_id=track)
        assert "not_your_job" in out and "Imported demo" not in out


@pytest.mark.asyncio
async def test_the_owners_card_for_a_friends_request_names_the_take_and_the_chat_or_refuses_first(tmp_path, monkeypatch):
    _service(monkeypatch, _world(edit_chat=GROUP))
    ctx = _ctx(tmp_path, conversation=GROUP, asker=FRIEND)
    entry = {e.name: e for e in music_tools.get_tools()}["music_get_lineage"]
    assert entry.default_enabled is False and entry.owner_approval_for_others is True
    asked = await asyncio.to_thread(entry.approval_check, ctx, {"take_id": E1})
    refused = await asyncio.to_thread(entry.approval_check, ctx, {"take_id": T1})
    bad = await asyncio.to_thread(entry.approval_check, ctx, {})
    assert isinstance(asked, Ask) and E1 in asked.details and GROUP in asked.details
    assert isinstance(refused, Refuse) and "not_your_job" in refused.text
    assert isinstance(bad, Refuse) and "give track_id or take_id" in bad.text
