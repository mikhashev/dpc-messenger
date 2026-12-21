"""`music_capabilities` explains `duration_is_cap` and `short_cap_estimate` in words.

Forge read `short_cap_estimate` as "at least about 16 lines", the opposite of what it is: how long
the text needs. The `meaning` text sits beside the unchanged figures.
"""

from __future__ import annotations

import json

import pytest

from dpc_client_core.music import job_schemas as js
from tests._yue2_helpers import DualRig, install_both, yue2_env
from tests.test_the_owners_agent_makes_music_through_the_music_tools_with_approval_limits_and_the_self_wait_rule import (  # noqa: E501
    MusicService, Person, call, make_ctx, registry_for,
)


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "dpc"
    install_both(h, backbones=("stock",))
    yue2_env(monkeypatch)
    return h


# -- music_capabilities --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_capabilities_say_what_the_cap_and_its_estimate_mean(home):
    async with DualRig(home, start_runner=False) as rig:
        ctx = make_ctx(home, MusicService(home, rig, Person(True)))
        out = await call(registry_for(ctx), ctx, "music_capabilities")
        assert "short_cap_estimate" in out and "duration_is_cap" in out
        assert "is a cap, not a length" in out and "never sung" in out, out
        assert "no minimum number of lines" in out, out
        # the figures stay as they were
        assert f'"seconds_per_line": {js.YUE2_SECONDS_PER_LINE}' in out and f'"intro_s": {js.YUE2_INTRO_S}' in out


@pytest.mark.asyncio
async def test_only_the_engine_whose_duration_is_a_cap_carries_the_meaning(home):
    async with DualRig(home, start_runner=False) as rig:
        ctx = make_ctx(home, MusicService(home, rig, Person(True)))
        out = await call(registry_for(ctx), ctx, "music_capabilities")
        engines = json.loads(out)["params_limits"]["engines"]
        assert engines["yue2"]["duration_is_cap"] is True and "sings until the text ends" in engines["yue2"]["meaning"]
        for other in ("acestep", "acemusic"):
            assert "meaning" not in engines[other] and "duration_is_cap" not in engines[other], other
