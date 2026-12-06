"""The error form of REMOTE_INFERENCE_RESPONSE may name why (DPTP §3.4, v1.7).

`code` is one machine-readable word beside the prose `error`, which is
unchanged: the code is what a program reads and the text is what a person
reads, and a host sends both. It rides on the error form only — a served call
is not a refusal and wears no reason — and an absent one means the host has no
word for this refusal, or predates the field.
"""

import pytest

from dpc_protocol.protocol import (
    REFUSAL_CODES,
    PeerRefused,
    create_remote_inference_response,
)


def _error(**kwargs):
    return create_remote_inference_response("req-1", error="refused", **kwargs)["payload"]


@pytest.mark.parametrize("code", sorted(REFUSAL_CODES))
def test_every_word_of_the_vocabulary_travels_beside_the_prose(code):
    payload = _error(code=code)

    assert payload["code"] == code
    assert payload["error"] == "refused", "the code adds to the text, it does not replace it"
    assert payload["status"] == "error"


def test_a_host_with_no_word_for_this_refusal_sends_no_field_at_all():
    """Absent, not empty: a reader must be able to tell «no reason given» from
    a reason, and an empty string would be a third state nothing means."""
    assert "code" not in _error()
    assert "code" not in _error(code=None)
    assert "code" not in _error(code="")


def test_a_served_answer_never_wears_a_code():
    payload = create_remote_inference_response("req-1", response="ok", code="not_allowed")["payload"]

    assert payload["status"] == "success" and "code" not in payload


def test_the_vocabulary_is_exactly_these_twelve_words():
    """Written out rather than counted, so that adding a word to the frozenset
    is a change somebody has to make here too — and so that the three
    money-shaped refusals are visibly three words and not one (DPTP §3.4,
    2026-09-15): the ceiling refills at midnight, a missing rate and unreadable
    serving lists do not."""
    assert REFUSAL_CODES == {
        "identity_unproved",
        "not_allowed",
        "model_not_found",
        "onward_sharing_refused",
        "invalid_value",
        "tools_unsupported",
        "insufficient_quota",
        "unrated",
        "misconfigured",
        # ADR-044 point 9: a local engine that cannot take a peer now.
        "provider_unavailable",
        # DPTP v1.10: the same engine, loading - a wait ends it.
        "provider_loading",
        # Host pre-start RAM/commit/CPU threshold refusal: do not auto-retry.
        "insufficient_host_resources",
    }


def test_a_word_off_the_list_is_not_one_a_host_of_this_version_may_send():
    """The frozenset is what a host chooses from; `unpriceable` is the ledger
    badge's word and `quota_exhausted` a plausible invention, and neither is on
    the wire. Outside it is not refused — see below — but it is not the
    vocabulary either."""
    for word in ("unpriceable", "quota_exhausted", "unrated_alias"):
        assert word not in REFUSAL_CODES


def test_a_word_outside_the_vocabulary_is_carried_rather_than_refused():
    """The library carries; it does not police. A host newer than this one may
    name a cause this vocabulary has no word for, and the receiving side is
    where an unrecognised word is read like an absent one."""
    assert _error(code="quota_exhausted")["code"] == "quota_exhausted"


def test_the_refusal_a_guest_raises_is_a_runtime_error_carrying_the_word():
    """`PeerRefused` is what the guest's handler settles a pending future with.
    It subclasses `RuntimeError` because that is what a refused remote inference
    has raised since before the code existed, and every caller in the tree is
    written against it."""
    refusal = PeerRefused("the host's own words", code="not_allowed")

    assert isinstance(refusal, RuntimeError)
    assert str(refusal) == "the host's own words"
    assert refusal.code == "not_allowed"


def test_a_refusal_with_no_word_says_so_with_an_empty_one():
    assert PeerRefused("refused").code == ""
    assert PeerRefused("refused", code=None).code == ""


# --- retry_after_sec (v1.8, ADR-041 D5 amendment 2026-09-29) -----------------


def test_retry_after_sec_rides_on_an_error_when_the_host_gives_one():
    payload = _error(code="insufficient_quota", retry_after_sec=222)

    assert payload["retry_after_sec"] == 222


def test_retry_after_sec_is_absent_when_the_host_gives_none():
    assert "retry_after_sec" not in _error(code="insufficient_quota")
    assert "retry_after_sec" not in _error(code="insufficient_quota", retry_after_sec=None)


def test_retry_after_sec_never_rides_on_a_served_answer():
    payload = create_remote_inference_response(
        "req-1", response="ok", retry_after_sec=222,
    )["payload"]

    assert payload["status"] == "success" and "retry_after_sec" not in payload


def test_peer_refused_carries_retry_after_sec_from_the_wire_to_the_guests_own_code():
    """P1c: the guest's own `RemoteInferenceResponseHandler` builds a
    `PeerRefused` from the wire payload; before this field existed on
    `PeerRefused`, `retry_after_sec` died at that edge and never reached the
    guest's own gateway `Retry-After` header."""
    refusal = PeerRefused("busy", code="insufficient_quota", retry_after_sec=222)

    assert refusal.retry_after_sec == 222


def test_peer_refused_with_no_retry_after_sec_carries_none():
    assert PeerRefused("refused").retry_after_sec is None
    assert PeerRefused("refused", code="not_allowed").retry_after_sec is None
