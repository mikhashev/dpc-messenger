"""The approval card carries the cut-song warning, so the person can refuse before a job is made.

The propose answer warns the agent after the person said yes. The same figures
(`job_schemas.yue2_cap_warning`) now go onto the card the person sees first: a sentence in the card's
`about` line and in the structured `music` parts (`short_cap_warning`, which the interface shows as a
Warning row). A song whose cap holds the text, an instrumental, a cover and an engine whose duration
is the length asked for get none.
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


def test_an_over_cap_yue2_job_puts_one_short_sentence_on_the_card():
    params = _yue2(_lines(8))   # 25 + 8 x 8 = 89 s against a 60 s cap
    about = music_tools._approval_about(js.GENERATE_FROM_TEXT, params)
    parts = music_tools._approval_parts(js.GENERATE_FROM_TEXT, params)
    sentence = parts["short_cap_warning"]
    assert about.endswith(sentence), about
    assert "8 sung lines need about 89 s" in sentence and "the cap is 60 s" in sentence, sentence
    assert "cut off and its end not sung" in sentence and "a cap of 90 s would hold it" in sentence, sentence
    assert len(sentence) < 260   # a sentence, not the agent's paragraph


def test_when_no_cap_holds_the_text_the_card_says_so_without_a_figure_that_cannot_be_asked():
    sentence = music_tools._approval_parts(js.GENERATE_FROM_TEXT, _yue2(_lines(45)))["short_cap_warning"]
    assert "would hold it" not in sentence and "cut off" in sentence, sentence


@pytest.mark.parametrize("params", [
    _yue2(_lines(5), duration_s=70),                 # 25 + 40 = 65 s: fits a 70 s cap
    _yue2(_lines(6), duration_s=73),                 # exactly the cap
    _yue2(None), _yue2(""),                          # an instrumental
    _yue2(_lines(50), engine="acestep"),             # a length asked for, not a cap
    _yue2(_lines(50), engine="acemusic"),
])
def test_a_fitting_text_an_instrumental_and_other_engines_get_no_warning_on_the_card(params):
    assert "short_cap_warning" not in music_tools._approval_parts(js.GENERATE_FROM_TEXT, params)
    assert "longer than the cap" not in music_tools._approval_about(js.GENERATE_FROM_TEXT, params)


def test_a_song_from_a_tracks_lyrics_is_warned_on_its_card_and_a_cover_is_not():
    song = {"engine": "yue2", "duration_s": 60, "variants": 1, "caption": "slow", "source_title": "T",
            "source_track_id": "trk_1", "lyrics": [f"line {i}" for i in range(9)]}   # 25 + 72 = 97 s
    assert "9 sung lines need about 97 s" in music_tools._song_about(js.GENERATE_FROM_LYRICS, song)
    assert "short_cap_warning" in music_tools._song_parts(js.GENERATE_FROM_LYRICS, song)
    assert "longer than the cap" not in music_tools._song_about(js.COVER, song)
    assert "short_cap_warning" not in music_tools._song_parts(js.COVER, song)


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "dpc"
    install_both(h, backbones=("stock",))
    yue2_env(monkeypatch)
    return h


@pytest.mark.asyncio
async def test_the_card_the_person_is_asked_carries_the_warning_for_a_cut_song_and_not_for_a_fitting_one(home):
    async with DualRig(home, start_runner=False) as rig:
        person = Person(True)
        ctx = make_ctx(home, MusicService(home, rig, person))
        reg = registry_for(ctx)
        await call(reg, ctx, "music_propose_job", turn="t-1", type="generate_from_text", params=_yue2(_lines(8)))
        await call(reg, ctx, "music_propose_job", turn="t-2", type="generate_from_text",
                   params=_yue2(_lines(3), duration_s=60))
        cut, fits = person.asked
        assert "longer than the cap" in cut["about"] and "short_cap_warning" in cut["music"], cut
        assert "longer than the cap" not in fits["about"] and "short_cap_warning" not in fits["music"], fits
