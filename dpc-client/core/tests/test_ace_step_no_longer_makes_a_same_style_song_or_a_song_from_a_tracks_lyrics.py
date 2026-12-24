"""ACE-Step no longer makes a same-style song or a song from a track's lyrics (Mike's call, 2026-12-21: their quality is
poor). YuE2 makes them and is the default song engine; a cover, a song from text and the region edits stay on ACE-Step.

- `job_schemas`: the rule (`acestep_withdrawn`, `song_engines_offered`, `refuse_withdrawn_song`), on its input and the
  neighbours that must still pass (a cover, YuE2, no engine named); a stored record is still read.
- The door (`MusicJobStore.create_job`) and the agent's `music_propose_job` refuse it with the reason, before anyone is asked.
- The capability report: `limits.song.engines`, `features.*`, `engines.acestep.runs_on_by_job`, the peer report.
- The fall-back to ACE-Step (an Instrumental job that loses its adapter) is a song from text's: a song job has no engine
  choice, so it cannot land on the withdrawn types.
"""

import pytest

from dpc_client_core.music import job_schemas as js
from dpc_client_core.music.capabilities import MusicCapabilities, EngineStatus, MUSIC_STEPS, STEP_ENGINES
from dpc_client_core.music.jobs import MusicJobError
from tests._acestep_helpers import Rig, free_env
from tests.test_a_song_from_a_library_track_is_a_cover_a_same_style_song_or_a_song_from_its_lyrics import (
    LINES, LOCAL, TRACK, VERSION, store_at,
)
from tests.test_music_cross_chat_gates import chat_ctx
from tests.test_the_owners_agent_makes_music_through_the_music_tools_with_approval_limits_and_the_self_wait_rule import (  # noqa: E501
    CHAT, MusicService, Person, _clean, call, home, registry_for,
)
from tests.test_the_owners_agent_proposes_a_region_edit_and_the_card_names_the_region import base_track

__all__ = ["_clean", "home"]   # the fixtures, used by name

REASON = "no longer makes a same-style song or a song from a track's lyrics"


# -- the rule -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("job_type, engine, withdrawn", [
    (js.GENERATE_SIMILAR, "acestep", True),
    (js.GENERATE_FROM_LYRICS, "acestep", True),
    (js.COVER, "acestep", False),                   # a cover stays on ACE-Step
    (js.GENERATE_SIMILAR, "yue2", False),           # YuE2 makes them
    (js.GENERATE_FROM_LYRICS, "yue2", False),
    (js.GENERATE_FROM_TEXT, "acestep", False),      # a song from text is not a song job
    (js.GENERATE_SIMILAR, None, False),             # no engine named: the default, YuE2
    (js.GENERATE_SIMILAR, "Acestep", False),        # not the engine word
])
def test_the_rule_withdraws_only_acestep_for_the_two_types(job_type, engine, withdrawn):
    assert js.acestep_withdrawn(job_type, engine) is withdrawn
    params = {"caption": "x"} if engine is None else {"caption": "x", "engine": engine}
    if withdrawn:
        with pytest.raises(js.ParamsError) as err:
            js.refuse_withdrawn_song(job_type, params)
        assert err.value.field == "engine" and REASON in err.value.message and "YuE2 makes them" in err.value.message
    else:
        js.refuse_withdrawn_song(job_type, params)


def test_the_engines_offered_are_yue2_alone_for_the_two_types_and_both_for_a_cover():
    assert js.song_engines_offered(js.GENERATE_SIMILAR) == ("yue2",)
    assert js.song_engines_offered(js.GENERATE_FROM_LYRICS) == ("yue2",)
    assert js.song_engines_offered(js.COVER) == ("yue2", "acestep")
    # What a stored record may name is wider, so a record written before the withdrawal still reads.
    assert "acestep" in js.SONG_ENGINES[js.GENERATE_SIMILAR] and "acestep" in js.SONG_ENGINES[js.GENERATE_FROM_LYRICS]
    assert js.DEFAULT_ENGINE_CHOICES == ("yue2", "acestep")     # the setting may still name ACE-Step (a cover, a text)


@pytest.mark.parametrize("job_type", [js.GENERATE_SIMILAR, js.GENERATE_FROM_LYRICS])
def test_a_stored_record_on_acestep_still_normalizes_and_is_not_refused(job_type):
    given = {"lyrics": LINES} if job_type == js.GENERATE_FROM_LYRICS else {}
    params = js.normalize_params_song(job_type, {"caption": "x", "engine": "acestep", **given},
                                      track_id=TRACK, source=LOCAL)
    assert js.check_params_song(job_type, params, check_context=False) is None


@pytest.mark.parametrize("job_type, params", [
    (js.GENERATE_SIMILAR, {"caption": "punk", "engine": "acestep"}),
    (js.GENERATE_SIMILAR, {"caption": "punk", "engine": "acestep", "reference": "audio", "lyrics_mode": "reuse"}),
    (js.GENERATE_FROM_LYRICS, {"caption": "punk", "engine": "acestep", "lyrics": LINES}),
])
def test_the_door_refuses_them_before_the_source_is_looked_at(tmp_path, job_type, params):
    store = store_at(tmp_path)
    with pytest.raises(MusicJobError) as err:
        store.create_job(job_type, params, track_id=TRACK, base_version_id=VERSION, source=LOCAL)
    assert err.value.code == "invalid_params" and err.value.field == "engine" and REASON in err.value.message
    assert store.list_jobs() == []
    # the neighbour: the same params on a cover are a job
    ok = store.create_job(js.COVER, {"caption": "punk", "engine": "acestep", "lyrics_mode": "none"}, track_id=TRACK,
                          base_version_id=VERSION, source=LOCAL)
    assert ok["state"] == js.QUEUED


def test_an_engine_that_is_not_acestep_is_refused_by_the_old_rule_with_its_own_words(tmp_path):
    store = store_at(tmp_path)
    with pytest.raises(MusicJobError) as err:
        store.create_job(js.GENERATE_SIMILAR, {"caption": "punk", "engine": "ace"}, track_id=TRACK,
                         base_version_id=VERSION, source=LOCAL)
    assert err.value.field == "engine" and REASON not in err.value.message


# -- the agent's tool ---------------------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("job_type, extra", [
    (js.GENERATE_SIMILAR, {}),
    (js.GENERATE_FROM_LYRICS, {"lyrics": "secret verse\nsecret chorus"}),
])
async def test_the_agents_tool_refuses_them_before_the_person_is_asked(home, monkeypatch, job_type, extra):
    free_env(monkeypatch)
    async with Rig(home, start_runner=False) as rig:
        entry = await base_track(rig, home, seconds=12.0)
        person = Person(True)
        ctx = chat_ctx(home, MusicService(home, rig, person), CHAT)
        out = await call(registry_for(ctx), ctx, "music_propose_job", turn="turn-ace", type=job_type,
                         params={"track_id": entry["id"], "caption": "synthwave", "engine": "acestep", **extra})
        assert "music_propose_job failed: invalid_params" in out and REASON in out and "Nothing was asked" in out, out
        assert person.asked == [] and rig.store.list_jobs() == []
        # the neighbour: the same call on a cover is proposed
        ok = await call(registry_for(ctx), ctx, "music_propose_job", turn="turn-cover", type=js.COVER,
                        params={"track_id": entry["id"], "caption": "synthwave", "engine": "acestep",
                                "lyrics_mode": "none"})
        assert ok.startswith("Proposed (approved by the person)."), ok


# -- the report ---------------------------------------------------------------------------------------------------


def _stopped(key):
    return lambda: EngineStatus(state="stopped", reason="installed", key=key)


def _audiocpp_stopped():
    from types import SimpleNamespace
    return SimpleNamespace(
        status=lambda: EngineStatus(state="stopped", reason="installed", key="audiocpp"),
        ace_step_problem=lambda: None,
        yue2_problem=lambda *a, **k: None,
        sheetsage2_problem=lambda: None,
        yue2_backbones=lambda *a, **k: {"stock": {"present": True}},
    )


def test_the_report_offers_yue2_alone_for_the_two_types_whatever_the_default_is():
    for default in ("yue2", "acestep"):
        caps = MusicCapabilities(engines={"yue2": _stopped("yue2"), "audiocpp": _audiocpp_stopped()},
                                 default_engine=default, ffmpeg_probe=lambda: True)
        report = caps.report()
        song = report["limits"]["song"]
        assert song["engines"][js.GENERATE_SIMILAR] == ["yue2"] and song["engines"][js.GENERATE_FROM_LYRICS] == ["yue2"]
        assert song["engines"][js.COVER] == ["yue2", "acestep"]
        assert song["default_engine"][js.GENERATE_SIMILAR] == "yue2"
        assert song["default_engine"][js.GENERATE_FROM_LYRICS] == "yue2"
        assert song["default_engine"][js.COVER] == default                       # a cover follows the setting
        by_job = report["engines"]["acestep"]["runs_on_by_job"]
        for t in js.ACESTEP_WITHDRAWN_SONG_TYPES:
            assert by_job[t] == {"engine": None, "reason": js.ACESTEP_WITHDRAWN_WORDS}
        for t in ("generate_from_text", "cover", "edit"):
            assert by_job[t]["engine"] == "audio.cpp"
        ref = report["features"]["audio_reference"]
        assert ref["status"] == "unsupported" and REASON in ref["reason"]
        assert report["features"]["cover"]["cover_engines"]["acestep"]["status"] == "supported"
        assert report["actions"]["regenerate_region"]["status"] == "supported"


def test_a_job_type_status_with_acestep_names_the_withdrawal_and_with_yue2_does_not():
    caps = MusicCapabilities(engines={"yue2": _stopped("yue2"), "audiocpp": _audiocpp_stopped()},
                             ffmpeg_probe=lambda: True)
    for job_type in js.ACESTEP_WITHDRAWN_SONG_TYPES:
        st = caps.song_type_status(job_type, {"engine": "acestep"})
        assert st == {"status": "unsupported", "reason": js.ACESTEP_WITHDRAWN_WORDS}
        assert caps.unsupported_reason(job_type, {"engine": "acestep", "reference": "audio"}) == js.ACESTEP_WITHDRAWN_WORDS
        assert js.ACESTEP_WITHDRAWN_WORDS not in caps.song_type_status(job_type, {"engine": "yue2"})["reason"]
    assert caps.song_type_status(js.COVER, {"engine": "acestep"})["status"] == "supported"


def test_the_peer_report_advertises_no_acestep_step_for_the_two_types_and_none_of_its_steps_changed():
    # The peer steps are the engines' calls (generate, cover, repaint); a same-style song or a song from lyrics was never one.
    # acestep.cpp is retired, so peer acestep.* steps are always unavailable.
    assert [s for s in MUSIC_STEPS if s.startswith("acestep.")] == ["acestep.generate", "acestep.cover", "acestep.repaint"]
    assert {s: STEP_ENGINES[s] for s in MUSIC_STEPS if s.startswith("acestep.")} == {
        "acestep.generate": "acestep", "acestep.cover": "acestep", "acestep.repaint": "acestep"}
    caps = MusicCapabilities(engines={"yue2": _stopped("yue2"), "audiocpp": _audiocpp_stopped()},
                             ffmpeg_probe=lambda: True)
    steps = caps.peer_report(["acestep.generate", "acestep.cover", "acestep.repaint"])["steps"]
    assert {s: steps[s]["status"] for s in steps if s.startswith("acestep.")} == {
        "acestep.generate": "unavailable", "acestep.cover": "unavailable", "acestep.repaint": "unavailable"}


# -- the fall-back to ACE-Step ------------------------------------------------------------------------------------


def test_a_song_job_has_no_engine_choice_so_no_fall_back_can_land_it_on_acestep(tmp_path):
    caps = MusicCapabilities(engines={"yue2": _stopped("yue2"), "acestep": _stopped("acestep")},
                             ffmpeg_probe=lambda: True)
    for job_type in (js.GENERATE_SIMILAR, js.GENERATE_FROM_LYRICS, js.COVER):
        given = {} if job_type == js.GENERATE_SIMILAR else {"lyrics": LINES}
        params = js.normalize_params_song(job_type, {"caption": "x", "engine": "yue2", **given},
                                          track_id=TRACK, source=LOCAL)
        assert caps.choose_engine(job_type, params, at="") == (params, None)       # the rule picks for a text job only
    store = store_at(tmp_path)
    job = store.create_job(js.GENERATE_SIMILAR, {"caption": "punk"}, track_id=TRACK, base_version_id=VERSION,
                           source=LOCAL)
    assert job["params"]["engine"] == "yue2" and job.get("engine_choice") is None
    with pytest.raises(MusicJobError) as err:
        store.fall_back_job(job["id"], "the adapter did not load")
    assert err.value.code == "no_fallback"
    assert store.get_job(job["id"])["params"]["engine"] == "yue2"
