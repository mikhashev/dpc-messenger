"""`type` of `music_propose_job` is required: it no longer defaults to generate_from_text.

A call without it is refused in words, and a `type` written inside `params` (the schema shows it
beside params) is told so. An unknown param is refused naming the type it was checked against, for
a song from text, an edit and a separation alike. Nothing is asked and no job is made.
"""

from __future__ import annotations

import json

import pytest

from dpc_client_core.dpc_agent.tools import music as music_tools
from tests._acestep_helpers import Rig, free_env, from_text, install_fake_engine
from tests.test_the_owners_agent_makes_music_through_the_music_tools_with_approval_limits_and_the_self_wait_rule import (  # noqa: E501
    MusicService, Person, call, make_ctx, registry_for,
)


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "dpc"
    install_fake_engine(h)
    free_env(monkeypatch)
    return h


def _entry():
    [entry] = [e for e in music_tools.get_tools() if e.name == "music_propose_job"]
    return entry


def test_the_schema_lists_type_as_required_beside_params():
    schema = _entry().schema.get("function", _entry().schema)
    assert schema["parameters"]["required"] == ["type", "params"]
    assert "type" in schema["parameters"]["properties"]


@pytest.mark.asyncio
async def test_a_call_without_type_is_refused_and_asks_nobody(home):
    async with Rig(home, start_runner=False) as rig:
        person = Person(True)
        ctx = make_ctx(home, MusicService(home, rig, person))
        out = await call(registry_for(ctx), ctx, "music_propose_job", params=from_text())
        assert "type is required, an argument beside params" in out and "Nothing was proposed" in out, out
        assert person.asked == [] and rig.store.list_jobs() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("as_text", [False, True])
async def test_a_type_inside_params_is_told_so_with_or_without_the_right_one_beside_it(home, as_text):
    async with Rig(home, start_runner=False) as rig:
        person = Person(True)
        ctx = make_ctx(home, MusicService(home, rig, person))
        reg = registry_for(ctx)
        inside = {**from_text(), "type": "generate_from_text"}
        params = json.dumps(inside) if as_text else inside
        for extra in ({}, {"type": "generate_from_text"}):
            out = await call(reg, ctx, "music_propose_job", params=params, **extra)
            assert "type is an argument beside params, not inside it" in out, out
        assert person.asked == [] and rig.store.list_jobs() == []


@pytest.mark.asyncio
async def test_an_unknown_type_is_still_refused_and_a_type_beside_params_makes_the_job(home):
    async with Rig(home, start_runner=False) as rig:
        person = Person(True)
        ctx = make_ctx(home, MusicService(home, rig, person))
        reg = registry_for(ctx)
        out = await call(reg, ctx, "music_propose_job", type="remix", params=from_text())
        assert "type must be one of" in out and rig.store.list_jobs() == []
        out = await call(reg, ctx, "music_propose_job", type="generate_from_text", params=from_text())
        assert out.startswith("Proposed (approved by the person)."), out


@pytest.mark.asyncio
async def test_an_unknown_param_names_the_type_it_was_checked_against(home):
    async with Rig(home, start_runner=False) as rig:
        person = Person(True)
        ctx = make_ctx(home, MusicService(home, rig, person))
        reg = registry_for(ctx)
        out = await call(reg, ctx, "music_propose_job", type="generate_from_text",
                         params=from_text(tempo_hint="fast"))
        assert "unknown param(s) for generate_from_text: tempo_hint" in out, out
        assert person.asked == [] and rig.store.list_jobs() == []


def test_an_edit_refuses_an_unknown_param_naming_edit_as_the_other_types_do():
    from dpc_client_core.music import region_edit as re_
    with pytest.raises(re_.EditError) as err:
        re_.normalize_params_edit("remove_region", {"tempo_hint": 1}, {"t_start": 1, "t_end": 2}, duration_s=30.0)
    assert "unknown param(s) for edit: tempo_hint" in str(err.value)
