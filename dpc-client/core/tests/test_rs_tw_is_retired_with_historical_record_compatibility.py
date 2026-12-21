"""Stage 1 Commit 3: `rs-tw` backbone is retired for new jobs, while stored historical
jobs/takes and provenance licence lookups remain valid."""

import pytest

from dpc_client_core.music import job_schemas as js
from dpc_client_core.music import provenance as prov
from dpc_client_core.music import yue2 as y2


def test_rs_tw_is_not_offered_in_active_backbones_or_yue2_files():
    assert "rs-tw" not in js.YUE2_CPP_BACKBONES
    assert "rs-tw" not in js.YUE2_BACKBONES
    assert "rs-tw" in js.LEGACY_YUE2_BACKBONES
    assert "rs-tw" not in y2.BACKBONE_FILES


def test_new_jobs_refuse_rs_tw_backbone():
    with pytest.raises(js.ParamsError) as err:
        js.normalize_params_from_text({
            "engine": "yue2", "backbone": "rs-tw", "lyrics": "[verse]\nhi\n",
            "style": "indie rock", "duration_s": 30,
        })
    assert err.value.field == "backbone"

    with pytest.raises(js.ParamsError) as err2:
        js.normalize_params_song(
            js.COVER,
            {"engine": "yue2", "backbone": "rs-tw", "caption": "rock", "source_kind": "local",
             "source_content_hash": "sha256:" + "0" * 64, "source_duration_s": 60.0,
             "source_title": "Test", "lyrics_mode": "reuse", "lyrics": "[verse]\nhi\n", "cot": "melody"},
            track_id="trk_1",
        )
    assert err2.value.field == "backbone"


def test_historical_rs_tw_records_still_validate_and_keep_licence():
    # Direct normalize with allow_legacy_backbone=True keeps rs-tw intact.
    norm = js.normalize_params_from_text({
        "engine": "yue2", "backbone": "rs-tw", "lyrics": "[verse]\nhi\n",
        "style": "indie rock", "duration_s": 30,
    }, allow_legacy_backbone=True)
    assert norm["backbone"] == "rs-tw"

    # Full stored job record with historical rs-tw backbone still passes validate_job.
    job = {
        "schema": js.JOB,
        "id": "job_" + "0" * 16,
        "type": js.GENERATE_FROM_TEXT,
        "state": js.REVIEW,
        "track_id": None,
        "base_version_id": None,
        "comment_id": None,
        "action": None,
        "region": None,
        "params": norm,
        "created_at": "2026-12-01T00:00:00Z",
    }
    js.validate_job(job)

    # Historical provenance licence lookup keeps cc-by-nc-sa-4.0.
    lic = prov.licence_record("yue2.cpp", backbone="rs-tw")
    assert lic["non_commercial"] is True
    assert "cc-by-nc-sa-4.0" in lic["key"]


def test_yue2_installed_problem_does_not_keyerror_without_rs_tw(tmp_path):
    engine = y2.Yue2Server(y2.Yue2Config(binary=tmp_path / "missing", models_dir=tmp_path), dpc_home=tmp_path)
    problem = engine.installed_problem()
    assert problem and "no backbone" in problem
