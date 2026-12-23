"""The reviewers' agreed changes of 2026-12-20 (Anti and Zcode, team chat 1013-1015), on the capability report:

1. `engines.acestep.runs_on_by_job` is the map (job type to `{engine, reason}`); `runs_on` stays a plain string
   (`features.describe.runs_on`), and every `runs_on*` value is one of `job_schemas.RUNS_ON_ENGINES`.
5. When audio.cpp makes `engines.acestep.available` true but acestep.cpp is not installed, a peer's step, which runs
   on acestep.cpp only, is not available either; with acestep.cpp installed it is.

Same style and a song from a track's lyrics were the jobs that stayed on acestep.cpp; ACE-Step no longer makes them
(withdrawn, Mike's call, 2026-12-21), so the report says `engine: None` for both, whatever is installed.
"""

import json

import pytest

from dpc_client_core.music import job_schemas as js
from dpc_client_core.music.capabilities import MusicCapabilities, SUPPORTED, UNSUPPORTED
from tests.test_a_text_job_on_ace_step_runs_on_audio_cpp_when_its_package_is_here_and_on_acestep_cpp_otherwise import (
    _audio_at, _caps,
)

WITHDRAWN = (js.GENERATE_SIMILAR, js.GENERATE_FROM_LYRICS)
ON_AUDIO_CPP = (js.COVER,)      # the song jobs audio.cpp carries (a new song from text is not a song job here)


def test_the_map_is_runs_on_by_job_and_its_values_are_the_one_vocabulary(tmp_path, monkeypatch):
    _home, audio = _audio_at(tmp_path, monkeypatch)
    report = _caps(audio).report()
    entry = report["engines"]["acestep"]
    assert "runs_on" not in entry
    by_job = entry["runs_on_by_job"]
    assert set(by_job) == {"generate_from_text", "cover", "edit", "generate_similar", "generate_from_lyrics"}
    # a job type ACE-Step no longer makes runs nowhere: `engine` None, with the withdrawal's words as the reason
    assert {t for t, v in by_job.items() if v["engine"] is None} == set(WITHDRAWN)
    assert all(by_job[t]["reason"] == js.ACESTEP_WITHDRAWN_WORDS for t in WITHDRAWN)
    carried = {t: v for t, v in by_job.items() if t not in WITHDRAWN}
    assert set(carried) == {"generate_from_text", "cover", "edit"}
    assert {v["engine"] for v in carried.values()} == {"audio.cpp"}
    assert all(v["engine"] in js.RUNS_ON_ENGINES and v["reason"] for v in carried.values())
    # Neighbour: with no ACE-Step package on audio.cpp, acestep.cpp is retired so carried jobs still name audio.cpp.
    _home, bare = _audio_at(tmp_path / "bare", monkeypatch, package=False)
    again = _caps(bare).report()["engines"]["acestep"]["runs_on_by_job"]
    assert {t: v["engine"] for t, v in again.items()} == {
        "generate_from_text": "audio.cpp", "cover": "audio.cpp", "edit": "audio.cpp",
        "generate_similar": None, "generate_from_lyrics": None}
    assert js.RUNS_ON_ENGINES == ("audio.cpp", "yue2.cpp")
    # Neighbour: nowhere else in the report is there a `runs_on_by_job`, and the other engines carry neither field.
    assert [k for k, v in report["engines"].items() if "runs_on_by_job" in v]  == ["yue2", "acestep"]    # YuE2's: same shape
    assert [k for k, v in report["engines"].items() if "runs_on" in v] == []


@pytest.mark.parametrize("probe,runs_on", [
    ({"status": "supported", "alias": "a", "runs_on": "llama-server", "reason": "x"}, None),  # retired
    ({"status": "supported", "alias": None, "runs_on": "audio.cpp", "reason": "x"}, "audio.cpp"),
    ({"status": "supported", "alias": "a", "runs_on": "llama.cpp", "reason": "x"}, None),     # not in the vocabulary
    ({"status": "supported", "alias": "a", "runs_on": "", "reason": "x"}, None),
    ({"status": "supported", "alias": "a", "reason": "x"}, None),
])
def test_the_describers_runs_on_is_a_plain_string_of_the_same_words_or_none(probe, runs_on):
    caps = MusicCapabilities.__new__(MusicCapabilities)
    caps._describer_probe = lambda: probe
    assert caps.describer_status()["runs_on"] == runs_on


def test_a_report_names_the_describer_on_audio_cpp_without_the_word_none(tmp_path, monkeypatch):
    _home, audio = _audio_at(tmp_path, monkeypatch)
    caps = _caps(audio)
    caps._describer_probe = lambda: {"status": "supported", "alias": None, "runs_on": "audio.cpp",
                                     "reason": "Music Flamingo 2601 on audio.cpp"}
    same = caps.report()["features"]["same_style"]
    assert "describer None" not in json.dumps(same)
    caps = _caps(audio)
    caps._describer_probe = lambda: {"status": "supported", "alias": "music_flamingo", "runs_on": "llama-server",
                                     "reason": "x"}
    assert caps.describer_status()["runs_on"] is None


# -- review item 5 --------------------------------------------------------------------------------


@pytest.mark.parametrize("job_type", WITHDRAWN)
@pytest.mark.parametrize("cpp_state", ["not_installed", "stopped"])
def test_a_withdrawn_job_is_unsupported_on_acestep_whoever_is_installed(tmp_path, monkeypatch, job_type, cpp_state):
    _home, audio = _audio_at(tmp_path, monkeypatch)
    caps = _caps(audio, cpp_state=cpp_state)
    assert caps.engine_status("acestep").available is True or cpp_state == "not_installed"
    for needs_audio in (False, True):
        st = caps.song_engine_status(job_type, "acestep", needs_audio=needs_audio)
        assert st == {"status": UNSUPPORTED, "reason": js.ACESTEP_WITHDRAWN_WORDS}
    # The same through the statuses the report passes in.
    st = caps.song_engine_status(job_type, "acestep", needs_audio=False, statuses=caps.engine_statuses())
    assert st["status"] == UNSUPPORTED and st["reason"] == js.ACESTEP_WITHDRAWN_WORDS
    # What audio.cpp carries is supported by it alone (a cover; a new song from text is not a song job here).
    for carried in ON_AUDIO_CPP:
        if cpp_state == "not_installed":
            assert caps.song_engine_status(carried, "acestep", needs_audio=True)["status"] == SUPPORTED
    if cpp_state == "not_installed":
        assert caps.engine_status("acestep").engine_id == "audio.cpp" and caps.unsupported_reason(
            js.GENERATE_FROM_TEXT, {"engine": "acestep", "lyrics": None, "style": "x"}) is None


def test_a_peers_acestep_steps_are_unavailable_on_audio_cpp_alone_and_available_with_acestep_cpp(tmp_path, monkeypatch):
    _home, audio = _audio_at(tmp_path, monkeypatch)
    steps = ["acestep.generate", "acestep.cover", "acestep.repaint"]
    # acestep.cpp is retired, so peer acestep.* steps stay unavailable even with audio.cpp or a legacy probe.
    only_audio = _caps(audio, cpp_state="not_installed").peer_report(steps)["steps"]
    assert {s: only_audio[s]["status"] for s in steps} == {s: "unavailable" for s in steps}
    assert all(only_audio[s]["state"] == "not_installed" for s in steps)
    both = _caps(audio, cpp_state="stopped").peer_report(steps)["steps"]
    assert {s: both[s]["status"] for s in steps} == {s: "unavailable" for s in steps}
    assert all(both[s]["state"] == "not_installed" for s in steps)


def test_the_yue2_step_follows_the_same_check_so_the_two_engines_agree(tmp_path, monkeypatch):
    # ACE-Step's check is ENGINE_YUE2's: an audio.cpp-flavoured status never makes a peer step available.
    _home, audio = _audio_at(tmp_path, monkeypatch)
    caps = _caps(audio, cpp_state="not_installed")
    steps = caps._step_state("acestep.generate", {"acestep": caps.engine_status("acestep")}, False)
    assert steps == (False, "not_installed")


@pytest.mark.parametrize("job_type,params", [
    (js.GENERATE_SIMILAR, {"engine": "acestep", "style": "x"}),
    (js.GENERATE_FROM_LYRICS, {"engine": "acestep", "style": "x"}),
])
def test_the_door_and_the_job_type_status_refuse_them_with_acestep_cpp_missing_and_with_it_installed(
        tmp_path, monkeypatch, job_type, params):
    _home, audio = _audio_at(tmp_path, monkeypatch)
    for state in ("not_installed", "stopped"):
        caps = _caps(audio, cpp_state=state)
        assert caps.song_type_status(job_type, params) == {"status": UNSUPPORTED, "reason": js.ACESTEP_WITHDRAWN_WORDS}
        assert caps.unsupported_reason(job_type, params) == js.ACESTEP_WITHDRAWN_WORDS
