"""DPTP v1.20 (ADR-054 S2): the builders of one music call.

A call carries typed params, a seed and a variant, never an engine body; its status names why it
ended (a refusal `code`, a failure `class`); the identity refusal the shared proof check builds,
which passes only `request_id`, `error` and `code`, reads `not_allowed`.
"""

from dpc_protocol.protocol import (
    MUSIC_ACK_RECEIVED, MUSIC_ACK_REJECTED, MUSIC_CALL_BUSY, MUSIC_CALL_FAILED, MUSIC_CALL_NOT_ALLOWED,
    MUSIC_CALL_RUNNING, MUSIC_CALL_STATUSES, REFUSAL_IDENTITY_UNPROVED, create_music_call_ack,
    create_music_call_request, create_music_call_result, create_music_call_status, create_music_media_chunk,
    encode_message,
)
import json


def test_a_request_carries_the_kind_the_typed_params_the_seed_and_the_variant_only():
    msg = create_music_call_request("r1", "yue2.synth", {"engine": "yue2", "lyrics": None, "style": "x"}, 7, 2)
    assert msg == {"command": "MUSIC_CALL_REQUEST", "payload": {
        "request_id": "r1", "kind": "yue2.synth", "params": {"engine": "yue2", "lyrics": None, "style": "x"},
        "seed": 7, "variant": 2}}


def test_the_identity_refusal_built_by_the_proof_check_reads_not_allowed_with_its_code():
    built = create_music_call_status(request_id="r1", error="not proved", code=REFUSAL_IDENTITY_UNPROVED)
    assert built["payload"] == {"request_id": "r1", "status": MUSIC_CALL_NOT_ALLOWED, "error": "not proved",
                                "code": REFUSAL_IDENTITY_UNPROVED}
    # A status named explicitly is kept, code or not.
    assert create_music_call_status("r1", MUSIC_CALL_BUSY, error="busy")["payload"] == {
        "request_id": "r1", "status": MUSIC_CALL_BUSY, "error": "busy"}


def test_a_failure_carries_its_class_and_running_carries_nothing_else():
    failed = create_music_call_status("r1", MUSIC_CALL_FAILED, error="bad", failure_class="invalid_params")
    assert failed["payload"] == {"request_id": "r1", "status": "failed", "error": "bad", "class": "invalid_params"}
    assert create_music_call_status("r1", MUSIC_CALL_RUNNING)["payload"] == {"request_id": "r1", "status": "running"}
    assert set(MUSIC_CALL_STATUSES) == {"running", "not_allowed", "busy", "failed"}


def test_the_result_the_chunks_and_the_ack_survive_the_frame():
    media = {"media_id": "m1", "format": "wav", "bytes": 3, "sha256": "sha256:" + "0" * 64, "chunk_bytes": 3,
             "chunks": 1}
    for msg in (create_music_call_result("r1", {"engine": "yue2.cpp"}, media),
                create_music_media_chunk("r1", "m1", 0, "AAEC"),
                create_music_call_ack("r1", "m1", MUSIC_ACK_RECEIVED, "sha256:" + "0" * 64),
                create_music_call_ack("r1", "m1", MUSIC_ACK_REJECTED)):
        frame = encode_message(msg)
        assert int(frame[:10]) == len(frame) - 10 and json.loads(frame[10:]) == msg
    assert "sha256" not in create_music_call_ack("r1", "m1", MUSIC_ACK_REJECTED)["payload"]
