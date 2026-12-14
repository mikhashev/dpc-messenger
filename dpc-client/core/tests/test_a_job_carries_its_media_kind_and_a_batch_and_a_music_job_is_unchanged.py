"""ADR-057 S2.0, the job layer (D0): a job carries `media_kind` (`audio`, `image`, `video`) and an
image or video job may carry a `batch` of items (D3). A music job is `audio` and is written as it
was before, with neither field, so a store written before opens unchanged. A batch counts as one job
in the agent limits; a restart ends a running batch as music ends a running job (D1); Stop's rule for
a batch (D4, #238) cancels the items not yet started and lets a running one finish.
"""

import json

import pytest

from dpc_client_core.music import job_schemas as js
from dpc_client_core.music.jobs import RESTART_REASON, TURN_STOPPED_REASON, MusicJobError
from dpc_client_core.music.schemas import SchemaError
from tests._music_jobs_helpers import LM_BODY, job_in_review, queued_job, running_job, store_at

AGENT = {"kind": "agent", "agent_id": "forge", "conversation_id": "conv-1", "turn_id": "turn-1"}


def _agent(turn):
    return dict(AGENT, turn_id=turn)


def _job_file(home, job_id):
    return home / "music" / "jobs" / job_id / "job.json"


def _media_job(store, media_kind="image", batch=None, **kw):
    return store.create_job(js.GENERATE_FROM_WORKFLOW, {"workflow": "still_v1"}, media_kind=media_kind,
                            batch=batch, **kw)


def _shots(n):
    return [{"prompt": f"shot {i}", "seed": i} for i in range(1, n + 1)]


def _running_batch(store, n):
    job = _media_job(store, batch=_shots(n))
    store.write_payload(job["id"], "item-1.request.json", b"{}", endpoint="/prompt")
    return store.start_job(job["id"])


def _rewrite(home, job_id, item_states, reasons=None):
    """Set the batch items' states of a job on disk, the way S2b's runner will."""
    path = _job_file(home, job_id)
    data = json.loads(path.read_text(encoding="utf-8"))
    for i, state in enumerate(item_states):
        item = data["job"]["batch"][i]
        item["state"] = state
        item["state_reason"] = (reasons or {}).get(i)
        if state in js.BATCH_ITEM_FINISHED:
            item["outputs"] = [f"shot_{i + 1:02d}_00001_.png"]
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def _set_items(store, job_id, item_states, reasons=None):
    """Set the batch items' states of a live job through the store's own validated change; reopening
    the store would be a restart."""
    def change(job):
        for i, state in enumerate(item_states):
            item = job["batch"][i]
            item["state"], item["state_reason"] = state, (reasons or {}).get(i)
            if state in js.BATCH_ITEM_FINISHED:
                item["outputs"] = [f"shot_{i + 1:02d}_00001_.png"]
    return store._change(job_id, change)


# -- media_kind ---------------------------------------------------------------------------------


def test_a_music_job_is_written_as_before_and_reads_as_audio(tmp_path):
    store = store_at(tmp_path)
    job = queued_job(store)
    on_disk = json.loads(_job_file(tmp_path, job["id"]).read_text(encoding="utf-8"))["job"]
    assert "media_kind" not in on_disk and "batch" not in on_disk
    assert js.media_kind_of(on_disk) == js.MEDIA_KIND_AUDIO
    # Naming audio for a music job is the same job: nothing is added to the record.
    named = store.create_job("generate_from_text", {"lyrics": None, "style": "ambient pads"},
                             media_kind="audio")
    assert "media_kind" not in named and js.media_kind_of(named) == "audio"


def test_a_store_written_before_the_field_opens_byte_for_byte_unchanged(tmp_path):
    store = store_at(tmp_path)
    queued = queued_job(store)
    job, takes = job_in_review(store)
    store.keep_take(takes[0]["id"])
    before = {j: _job_file(tmp_path, j).read_bytes() for j in (queued["id"], job["id"])}

    again = store_at(tmp_path)
    assert again.get_job(queued["id"]) == store.get_job(queued["id"])
    assert again.get_job(job["id"]) == store.get_job(job["id"])
    assert {j: _job_file(tmp_path, j).read_bytes() for j in before} == before


@pytest.mark.parametrize("value", ["image", "video"])
def test_a_music_job_refuses_another_media_kind(tmp_path, value):
    store = store_at(tmp_path)
    with pytest.raises(MusicJobError) as err:
        store.create_job("generate_from_text", {"lyrics": None, "style": "x"}, media_kind=value)
    assert (err.value.code, err.value.field) == ("invalid_params", "media_kind")


@pytest.mark.parametrize("value", ["sound", "Image", "", 1, True, ["image"]])
def test_an_unknown_or_mistyped_media_kind_is_refused(tmp_path, value):
    store = store_at(tmp_path)
    with pytest.raises(MusicJobError) as err:
        _media_job(store, media_kind=value)
    assert (err.value.code, err.value.field) == ("invalid_params", "media_kind")
    with pytest.raises(js.ParamsError):
        js.check_media_kind(value)


def test_an_image_or_video_job_names_its_media_kind_and_audio_is_refused_for_it(tmp_path):
    store = store_at(tmp_path)
    image = _media_job(store, "image")
    video = _media_job(store, "video")
    assert (image["media_kind"], video["media_kind"]) == ("image", "video")
    assert image["state"] == "queued" and "batch" not in image
    for absent in ("audio", None):
        with pytest.raises(MusicJobError) as err:
            _media_job(store, media_kind=absent)
        assert err.value.field == "media_kind"


def test_the_record_check_reads_media_kind_by_the_same_rules(tmp_path):
    store = store_at(tmp_path)
    music = queued_job(store)
    js.validate_job(dict(music, media_kind="audio"))
    for bad in ("image", "sound", 7):
        with pytest.raises(SchemaError):
            js.validate_job(dict(music, media_kind=bad))
    image = _media_job(store)
    without = {k: v for k, v in image.items() if k != "media_kind"}
    with pytest.raises(SchemaError):
        js.validate_job(without)        # read as audio, which an image job type is not


def test_an_image_job_has_no_source_track_and_its_params_are_plain_json(tmp_path):
    store = store_at(tmp_path)
    with pytest.raises(MusicJobError) as err:
        _media_job(store, track_id="trk_0123456789abcdef")
    assert err.value.code == "invalid_source"
    with pytest.raises(MusicJobError) as err:
        store.create_job(js.GENERATE_FROM_WORKFLOW, {"x": float("nan")}, media_kind="image")
    assert (err.value.code, err.value.field) == ("invalid_params", "params")


# -- batch ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("n", [1, 3, 22])
def test_a_batch_is_one_job_whose_items_start_queued(tmp_path, n):
    store = store_at(tmp_path)
    job = _media_job(store, "video", batch=_shots(n))
    assert len(job["batch"]) == n
    assert all(item == {"state": "queued", "state_reason": None, "params": shot, "outputs": []}
               for item, shot in zip(job["batch"], _shots(n)))
    assert len(store.list_jobs()) == 1


@pytest.mark.parametrize("bad", [[], {}, "shots", [{"prompt": "a"}, "b"], [{"seed": float("inf")}]])
def test_an_empty_or_malformed_batch_is_refused(tmp_path, bad):
    store = store_at(tmp_path)
    with pytest.raises(MusicJobError) as err:
        _media_job(store, batch=bad)
    assert (err.value.code, err.value.field) == ("invalid_params", "batch")
    assert store.list_jobs() == []


def test_a_music_job_takes_no_batch(tmp_path):
    store = store_at(tmp_path)
    with pytest.raises(MusicJobError) as err:
        store.create_job("generate_from_text", {"lyrics": None, "style": "x"}, batch=_shots(2))
    assert (err.value.code, err.value.field) == ("invalid_params", "batch")
    music = queued_job(store)
    item = {"state": "queued", "state_reason": None, "params": {}, "outputs": []}
    with pytest.raises(SchemaError):
        js.validate_job(dict(music, batch=[item]))
    with pytest.raises(SchemaError):
        js.validate_job(dict(music, media_kind="audio", batch=[item]))


def test_a_batch_job_reads_back_equal_and_is_not_rewritten_at_open(tmp_path):
    store = store_at(tmp_path)
    job = _media_job(store, "video", batch=_shots(3))
    raw = _job_file(tmp_path, job["id"]).read_bytes()
    again = store_at(tmp_path)
    assert again.get_job(job["id"]) == job
    assert _job_file(tmp_path, job["id"]).read_bytes() == raw


def test_the_record_check_holds_the_items_to_their_job(tmp_path):
    store = store_at(tmp_path)
    queued = _media_job(store, batch=_shots(2))
    item = queued["batch"][0]

    def with_items(job, *states, **over):
        out = dict(job, **over)
        out["batch"] = [dict(item, state=s, state_reason="why" if s == "failed" else None,
                             outputs=["shot_00001_.png"] if s in js.BATCH_ITEM_FINISHED else [])
                        for s in states]
        return out

    js.validate_job(with_items(queued, "queued", "cancelled"))
    for states in (("running", "queued"), ("cancelled", "cancelled"), ("unsupported",), ("review",)):
        with pytest.raises(SchemaError):
            js.validate_job(with_items(queued, *states))
    running = _running_batch(store_at(tmp_path / "b"), 3)
    js.validate_job(with_items(running, "review", "running", "queued"))
    js.validate_job(with_items(running, "failed", "queued", "queued"))
    with pytest.raises(SchemaError):
        js.validate_job(with_items(running, "running", "running", "queued"))
    no_reason = with_items(running, "failed", "queued", "queued")
    no_reason["batch"][0]["state_reason"] = None
    with pytest.raises(SchemaError):
        js.validate_job(no_reason)
    extra = with_items(running, "queued", "queued", "queued")
    extra["batch"][0]["prompt_id"] = "abc"
    with pytest.raises(SchemaError):
        js.validate_job(extra)


# -- limits ---------------------------------------------------------------------------------------


def test_a_batch_counts_as_one_job_in_the_agent_limits(tmp_path):
    store = store_at(tmp_path)
    first = _media_job(store, batch=_shots(22), requested_by=_agent("turn-1"))
    assert first["state"] == "queued" and len(first["batch"]) == 22
    # One per turn, a batch included.
    with pytest.raises(MusicJobError) as err:
        _media_job(store, batch=_shots(2), requested_by=_agent("turn-1"))
    assert err.value.code == "turn_job_limit"
    # Two queued or running per agent: the 22 items are one of them.
    _media_job(store, "video", requested_by=_agent("turn-2"))
    with pytest.raises(MusicJobError) as err:
        _media_job(store, batch=_shots(2), requested_by=_agent("turn-3"))
    assert err.value.code == "requester_queue_full"


def test_an_agents_repeated_batch_in_its_turn_is_the_same_job_and_another_batch_is_not(tmp_path):
    store = store_at(tmp_path)
    job = _media_job(store, batch=_shots(3), requested_by=_agent("turn-1"))
    assert _media_job(store, batch=_shots(3), requested_by=_agent("turn-1"))["id"] == job["id"]
    with pytest.raises(MusicJobError) as err:
        _media_job(store, batch=_shots(4), requested_by=_agent("turn-1"))
    assert err.value.code == "turn_job_limit"
    with pytest.raises(MusicJobError) as err:
        _media_job(store, batch=_shots(4), idempotency_key=job["idempotency_key"])
    assert err.value.code == "idempotency_conflict"


# -- restart (D1) ---------------------------------------------------------------------------------


def test_a_running_batch_with_no_finished_item_fails_at_restart(tmp_path):
    store = store_at(tmp_path)
    job = _running_batch(store, 3)
    _rewrite(tmp_path, job["id"], ["running", "queued", "queued"])

    after = store_at(tmp_path).get_job(job["id"])
    assert (after["state"], after["state_reason"]) == ("failed", RESTART_REASON)
    assert [(i["state"], i["state_reason"]) for i in after["batch"]] == [
        ("failed", RESTART_REASON), ("cancelled", RESTART_REASON), ("cancelled", RESTART_REASON)]
    assert store_at(tmp_path).get_job(job["id"]) == after


def test_a_running_batch_between_items_with_none_finished_fails_at_restart(tmp_path):
    store = store_at(tmp_path)
    job = _running_batch(store, 2)
    _rewrite(tmp_path, job["id"], ["failed", "queued"], reasons={0: "ComfyUI refused the graph"})

    after = store_at(tmp_path).get_job(job["id"])
    assert (after["state"], after["state_reason"]) == ("failed", RESTART_REASON)
    assert [(i["state"], i["state_reason"]) for i in after["batch"]] == [
        ("failed", "ComfyUI refused the graph"), ("cancelled", RESTART_REASON)]


def test_a_running_batch_with_some_items_finished_goes_to_review_at_restart(tmp_path):
    store = store_at(tmp_path)
    job = _running_batch(store, 4)
    _rewrite(tmp_path, job["id"], ["review", "review", "running", "queued"])

    after = store_at(tmp_path).get_job(job["id"])
    assert after["state"] == "review"
    assert after["state_reason"] == f"{RESTART_REASON} after 2 of 4 batch item(s)"
    assert [i["state"] for i in after["batch"]] == ["review", "review", "failed", "cancelled"]
    assert after["batch"][0]["outputs"] == ["shot_01_00001_.png"]
    assert store_at(tmp_path).get_job(job["id"]) == after


def test_a_running_batch_with_every_item_finished_goes_to_review_at_restart(tmp_path):
    store = store_at(tmp_path)
    job = _running_batch(store, 2)
    _rewrite(tmp_path, job["id"], ["review", "review"])

    after = store_at(tmp_path).get_job(job["id"])
    assert after["state"] == "review"
    assert after["state_reason"] == f"{RESTART_REASON} after 2 of 2 batch item(s)"
    assert [i["state"] for i in after["batch"]] == ["review", "review"]


def test_a_queued_batch_stays_queued_at_restart(tmp_path):
    store = store_at(tmp_path)
    job = _media_job(store, batch=_shots(3))
    store.set_waiting_for_card(job["id"], [{"alias": "strata", "engine": "strata"}])

    after = store_at(tmp_path).get_job(job["id"])
    assert after["state"] == "queued" and after["card_wait"] is None
    assert [i["state"] for i in after["batch"]] == ["queued"] * 3


def test_a_music_job_still_ends_at_restart_as_before(tmp_path):
    store = store_at(tmp_path)
    job = running_job(store)
    after = store_at(tmp_path).get_job(job["id"])
    assert (after["state"], after["state_reason"]) == ("failed", RESTART_REASON)
    assert "batch" not in after and "media_kind" not in after


# -- cancel (D4) ----------------------------------------------------------------------------------


def test_stop_on_a_running_batch_cancels_the_items_not_started_and_the_running_one_goes_on(tmp_path):
    store = store_at(tmp_path)
    job = _running_batch(store, 4)
    _set_items(store, job["id"], ["review", "running", "queued", "queued"])

    after = store.cancel_queued_batch_items(job["id"], TURN_STOPPED_REASON)
    assert after["state"] == "running"
    assert [(i["state"], i["state_reason"]) for i in after["batch"]] == [
        ("review", None), ("running", None), ("cancelled", TURN_STOPPED_REASON), ("cancelled", TURN_STOPPED_REASON)]
    on_disk = json.loads(_job_file(tmp_path, job["id"]).read_text(encoding="utf-8"))["job"]
    assert on_disk["batch"] == after["batch"]


def test_stop_between_items_ends_the_batch_in_review_or_cancelled(tmp_path):
    store = store_at(tmp_path)
    done = _running_batch(store, 3)
    _set_items(store, done["id"], ["review", "queued", "queued"])
    after = store.cancel_queued_batch_items(done["id"])
    assert after["state"] == "review"
    assert [i["state"] for i in after["batch"]] == ["review", "cancelled", "cancelled"]

    none = _running_batch(store, 2)
    _set_items(store, none["id"], ["failed", "queued"], reasons={0: "out of memory"})
    after = store.cancel_queued_batch_items(none["id"])
    assert after["state"] == "cancelled"
    assert [i["state"] for i in after["batch"]] == ["failed", "cancelled"]


def test_stop_on_a_queued_batch_cancels_the_job_and_every_item(tmp_path):
    store = store_at(tmp_path)
    job = _media_job(store, batch=_shots(3), requested_by=AGENT)
    after = store.cancel_queued_batch_items(job["id"], TURN_STOPPED_REASON)
    assert (after["state"], after["state_reason"]) == ("cancelled", TURN_STOPPED_REASON)
    assert [i["state"] for i in after["batch"]] == ["cancelled"] * 3

    other = _media_job(store, batch=_shots(2), requested_by=_agent("turn-2"))
    [cancelled] = store.cancel_jobs_of_turn("turn-2")
    assert cancelled["id"] == other["id"]
    assert [i["state"] for i in cancelled["batch"]] == ["cancelled", "cancelled"]


def test_cancelling_items_of_a_job_without_a_batch_is_refused_and_an_ended_one_is_returned(tmp_path):
    store = store_at(tmp_path)
    for single in (_media_job(store), queued_job(store)):
        with pytest.raises(MusicJobError) as err:
            store.cancel_queued_batch_items(single["id"])
        assert err.value.code == "invalid_type"
    ended = store.cancel_job(_media_job(store, batch=_shots(2))["id"])
    assert store.cancel_queued_batch_items(ended["id"]) == ended


def test_a_cancel_of_the_whole_running_batch_closes_every_open_item(tmp_path):
    store = store_at(tmp_path)
    job = _running_batch(store, 3)
    _set_items(store, job["id"], ["review", "running", "queued"])
    after = store.cancel_job(job["id"])
    assert after["state"] == "cancelled"
    assert [i["state"] for i in after["batch"]] == ["review", "cancelled", "cancelled"]


def test_a_failed_batch_job_fails_its_running_item_and_cancels_the_rest(tmp_path):
    store = store_at(tmp_path)
    job = _running_batch(store, 3)
    _set_items(store, job["id"], ["running", "queued", "queued"])
    after = store.fail_job(job["id"], "ComfyUI stopped answering")
    assert [(i["state"], i["state_reason"]) for i in after["batch"]] == [
        ("failed", "ComfyUI stopped answering"), ("cancelled", "ComfyUI stopped answering"),
        ("cancelled", "ComfyUI stopped answering")]


def test_the_music_runner_does_not_take_an_image_job(tmp_path):
    from dpc_client_core.music.runner import MusicJobRunner
    store = store_at(tmp_path)
    assert not MusicJobRunner.runs(_media_job(store, batch=_shots(2)))
    assert MusicJobRunner.runs(queued_job(store))


def test_a_payload_is_written_for_a_batch_job_as_for_a_music_job(tmp_path):
    store = store_at(tmp_path)
    job = _media_job(store, batch=_shots(2))
    store.write_payload(job["id"], "item-1.request.json", LM_BODY, endpoint="/prompt")
    assert store.verify_payload(job["id"], "item-1.request.json")


# Zcode #289: a finished item keeps its file and is never buried in a failed job.
@pytest.mark.parametrize("state", ["review", "accepted"])
def test_a_finished_item_without_an_output_file_is_refused(tmp_path, state):
    running = _running_batch(store_at(tmp_path), 2)
    record = dict(running)
    record["batch"] = [dict(running["batch"][0], state=state, outputs=[]), dict(running["batch"][1], state="running")]
    with pytest.raises(SchemaError):
        js.validate_job(record)
    record["batch"][0]["outputs"] = ["shot_01_00001_.png"]
    js.validate_job(record)


def test_a_rejected_item_may_have_no_output_file(tmp_path):
    running = _running_batch(store_at(tmp_path), 2)
    record = dict(running)
    record["batch"] = [dict(running["batch"][0], state="rejected", outputs=[]), dict(running["batch"][1], state="running")]
    js.validate_job(record)


def test_failing_a_batch_with_a_finished_item_is_refused_and_the_job_is_left_as_it_was(tmp_path):
    store = store_at(tmp_path)
    job = _running_batch(store, 3)
    _set_items(store, job["id"], ["review", "running", "queued"])
    before = store.get_job(job["id"])
    with pytest.raises(SchemaError):
        store.fail_job(job["id"], "ComfyUI stopped answering")
    assert store.get_job(job["id"]) == before


def test_failing_a_batch_with_no_finished_item_still_fails_it(tmp_path):
    store = store_at(tmp_path)
    job = _running_batch(store, 2)
    _set_items(store, job["id"], ["failed", "running"], reasons={0: "node error"})
    assert store.fail_job(job["id"], "ComfyUI stopped answering")["state"] == "failed"
