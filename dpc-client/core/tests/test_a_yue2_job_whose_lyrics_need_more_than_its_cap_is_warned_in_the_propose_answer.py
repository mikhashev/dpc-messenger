"""A YuE2 job whose lyrics need more than its `duration_s` cap is said so in the propose answer.

YuE2 sings until the text ends or the cap comes, whichever is first, so the lines past the cap are
never sung. `music_propose_job` answers with the estimate, the cap, that the lines past it are not
sung, and the cap that would fit (a warning, never a refusal).

Pure figures are tested on `job_schemas.yue2_cap_warning`; the answer through the loop's dispatcher
over a real job store and a fake yue2.cpp install (no GPU), the runner not started.
"""

from __future__ import annotations

import pytest

from dpc_client_core.dpc_agent.tools import music as music_tools
from dpc_client_core.music import job_schemas as js
from tests._yue2_helpers import DualRig, install_both, yue2_env
from tests.test_the_owners_agent_makes_music_through_the_music_tools_with_approval_limits_and_the_self_wait_rule import (  # noqa: E501
    MusicService, Person, call, make_ctx, registry_for,
)


def _lines(n: int) -> str:
    return "[verse]\n" + "\n".join(f"line number {i}" for i in range(n)) + "\n"


def _yue2(lyrics, **over):
    return {"style": "warm piano, slow", "lyrics": lyrics, "variants": 1, "duration_s": 60, "seed": 7,
            "engine": "yue2", **over}


# -- the figures ---------------------------------------------------------------------------------


def test_the_warning_gives_the_estimate_the_cap_and_the_cap_that_fits():
    # 8 sung lines: 25 s intro + 8 x 8 s = 89 s against a 60 s cap, which 90 s would hold
    warn = js.yue2_cap_warning(js.GENERATE_FROM_TEXT, _yue2(_lines(8)))
    assert warn == {"sung_lines": 8, "estimate_s": 89.0, "cap_s": 60.0, "cap_that_fits_s": 90}


@pytest.mark.parametrize("lines,warned", [(5, False), (6, False), (7, True)])
def test_a_text_that_just_fits_the_cap_is_not_warned_and_one_line_more_is(lines, warned):
    # a 73 s cap: 6 lines are 25 + 48 = 73 s, which fits; 7 lines are 81 s, which does not
    warn = js.yue2_cap_warning(js.GENERATE_FROM_TEXT, _yue2(_lines(lines), duration_s=73))
    assert (warn is not None) is warned


def test_section_tags_and_blank_lines_are_not_sung_lines():
    text = "[intro]\n\n[verse 1]\nonly\none line\n\n[chorus]\nmore\n"
    # three sung lines, 25 + 24 = 49 s: it fits a 49 s cap and not a 40 s one
    assert js.yue2_cap_warning(js.GENERATE_FROM_TEXT, _yue2(text, duration_s=49)) is None
    assert js.yue2_cap_warning(js.GENERATE_FROM_TEXT, _yue2(text, duration_s=40))["sung_lines"] == 3


def test_a_song_jobs_lyrics_are_a_list_of_lines():
    params = {"engine": "yue2", "duration_s": 60, "lyrics": [f"l{i}" for i in range(9)]}
    assert js.yue2_cap_warning(js.GENERATE_FROM_LYRICS, params)["estimate_s"] == 97.0
    assert js.yue2_cap_warning(js.COVER, params) is None   # a cover is as long as its source


def test_when_even_the_longest_cap_is_below_the_text_there_is_no_cap_that_fits():
    warn = js.yue2_cap_warning(js.GENERATE_FROM_TEXT, _yue2(_lines(45), duration_s=180))
    assert warn["estimate_s"] == 385.0 and warn["cap_that_fits_s"] is None


@pytest.mark.parametrize("params", [
    _yue2(None), _yue2(""), _yue2("   \n"),                       # an instrumental
    _yue2(_lines(50), engine="acestep"), _yue2(_lines(50), engine="acemusic"),   # a length, not a cap
])
def test_no_warning_without_lyrics_or_on_an_engine_whose_duration_is_the_length(params):
    assert js.yue2_cap_warning(js.GENERATE_FROM_TEXT, params) is None


def test_a_missing_cap_is_the_default_cap():
    params = _yue2(_lines(30))
    del params["duration_s"]
    assert js.yue2_cap_warning(js.GENERATE_FROM_TEXT, params)["cap_s"] == float(js.YUE2_DURATION_DEFAULT_S)


# -- the answer ----------------------------------------------------------------------------------


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "dpc"
    install_both(h, backbones=("stock",))
    yue2_env(monkeypatch)
    return h


@pytest.mark.asyncio
async def test_the_propose_answer_warns_that_the_lines_past_the_cap_are_not_sung(home):
    async with DualRig(home, start_runner=False) as rig:
        ctx = make_ctx(home, MusicService(home, rig, Person(True)))
        out = await call(registry_for(ctx), ctx, "music_propose_job", type="generate_from_text",
                         params=_yue2(_lines(8)))
        assert out.startswith("Proposed (approved by the person)."), out
        [job] = rig.store.list_jobs()     # warned, not refused: the job exists
        assert "8 sung lines are about 89 s" in out and "duration_s cap is 60 s" in out, out
        assert "the lines past it are not sung" in out, out
        assert "A duration_s of 90 would fit the text." in out, out
        assert "costs nothing when the text is shorter" in out, out
        assert f"music_cancel_job {job['id']}" in out, out


@pytest.mark.asyncio
async def test_no_warning_when_the_cap_holds_the_text_and_an_instrumental_gets_none(home):
    async with DualRig(home, start_runner=False) as rig:
        ctx = make_ctx(home, MusicService(home, rig, Person(True)))
        reg = registry_for(ctx)
        out = await call(reg, ctx, "music_propose_job", turn="t-1", type="generate_from_text",
                         params=_yue2(_lines(3), duration_s=60))
        assert out.startswith("Proposed") and "longer than the cap" not in out, out
        out = await call(reg, ctx, "music_propose_job", turn="t-2", type="generate_from_text",
                         params=_yue2(None, duration_s=60))
        assert out.startswith("Proposed") and "longer than the cap" not in out, out


@pytest.mark.asyncio
async def test_a_text_past_even_the_longest_cap_says_to_shorten_or_split(home):
    async with DualRig(home, start_runner=False) as rig:
        ctx = make_ctx(home, MusicService(home, rig, Person(True)))
        out = await call(registry_for(ctx), ctx, "music_propose_job", type="generate_from_text",
                         params=_yue2(_lines(45), duration_s=180))
        assert "Even the longest cap, 360 s, is below the estimate, which runs long" in out, out
        assert "ask for 360 s and read the take's QC line" in out, out
        assert "would fit the text" not in out, out
