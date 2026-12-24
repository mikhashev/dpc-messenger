"""An agent picks YuE2's backbone through `music_propose_job` (DPC Project #149, #154): the
tool's description names `backbone`, `cot` and `adapters`; a backbone `music_capabilities`
lists as present reaches the job; an unknown one, or one whose file is missing, is refused
before the person is asked and makes no job.

The live path: `ToolRegistry`, the loop's dispatcher, the real music command mixin over a real
job store with a fake yue2.cpp install (no GPU); the runner is not started.
"""

from __future__ import annotations

import pytest

from dpc_client_core.dpc_agent.tools import music as music_tools
from tests._yue2_helpers import DualRig, install_both, yue2_env
from tests.test_the_owners_agent_makes_music_through_the_music_tools_with_approval_limits_and_the_self_wait_rule import (  # noqa: E501
    MusicService, Person, call, make_ctx, registry_for,
)


def _yue2(**over):
    return {"style": "warm piano, slow", "lyrics": "[verse]\nlight on the water\n", "variants": 1,
            "duration_s": 60, "seed": 7, "engine": "yue2", **over}


def test_the_tool_description_names_the_yue2_choices():
    [entry] = [e for e in music_tools.get_tools() if e.name == "music_propose_job"]
    schema = entry.schema.get("function", entry.schema)
    text = schema["parameters"]["properties"]["params"]["description"]
    for word in ("backbone", "cot", "adapters", "engines.yue2.backbones"):
        assert word in text, word


@pytest.mark.asyncio
@pytest.mark.parametrize("backbone, installed, made", [
    ("stock", ("stock",), True),        # the default named explicitly and present
    ("stock", (), False),               # listed, its file missing
    ("rs-tw", ("stock",), False),       # retired backbone refused for new jobs
    ("rs-ftw", ("stock",), False),      # not a backbone this DPC knows
])
async def test_an_agents_backbone_reaches_the_job_or_is_refused_before_the_person_is_asked(
        tmp_path, monkeypatch, backbone, installed, made):
    home = tmp_path / "dpc"
    install_both(home, backbones=installed)
    yue2_env(monkeypatch)
    async with DualRig(home, start_runner=False) as rig:
        person = Person(True)
        ctx = make_ctx(home, MusicService(home, rig, person))
        out = await call(registry_for(ctx), ctx, "music_propose_job", type="generate_from_text",
                         params=_yue2(backbone=backbone))
        jobs = rig.store.list_jobs()
        if made:
            assert out.startswith("Proposed (approved by the person)."), out
            assert [j["params"]["backbone"] for j in jobs] == [backbone]
            assert len(person.asked) == 1
        else:
            assert ("backbone" in out or "no YuE2 model package" in out) and jobs == [] and person.asked == [], out
