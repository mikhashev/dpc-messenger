"""An agent's description on audio.cpp borrows the card from the turn's local model (the regression of 2026-12-20:
`[music] describe_alias auto` came to prefer Music Flamingo on audio.cpp, whose lease refused a turn on a local alias
with `LeaseWouldWaitOnItself`, and the agent read `internal`).

A turn on a local alias asks for a description inside `a_card_borrow()`, as `music_describe_track` does: the turn's
alias stops, audio.cpp describes, and the turn's next round gets its alias back. A cached description borrows nothing.
A borrow refused is `card_busy` with what to do instead, never `internal`, and under `auto` it is no reason to
describe with a llama-server alias: `audiocpp` and `auto` alike stay on audio.cpp.

The audio.cpp server is `_fake_audiocpp_server.py` (a real child process, no model); the Strata supervisor is faked at
its seams (`test_one_local_engine_holds_the_card.py`).
"""

import asyncio
from pathlib import Path

import pytest

from dpc_client_core.managers import llama_server_supervisor as base_mod
from dpc_client_core.managers.llama_server_supervisor import (
    MAX_CARD_BORROWS_PER_TURN,
    a_card_borrow,
    card_held_for,
    waiting_for_the_card_at_most,
)

from tests._card_lease_helpers import BOUND, fast, holding  # noqa: F401
from tests.test_music_swaps_out_an_idle_supervisor_when_nothing_waits import quick, running_strata  # noqa: F401
from tests.test_one_local_engine_holds_the_card import card  # noqa: F401
from tests.test_the_describer_runs_music_flamingo_on_audio_cpp_when_describe_alias_says_audiocpp import (
    TRACK,
    _Llama,
    _runs,
    _setup,
)

pytestmark = pytest.mark.usefixtures("fast", "quick", "nothing_outlives_the_test")

SLOW = 4 * BOUND   # a real child process starts and answers twice


@pytest.fixture
def nothing_outlives_the_test():
    yield
    assert base_mod._CARD_QUEUE == [], "a way back outlived its turn"
    assert base_mod._CARD_HOLDS == {}, "a hold outlived its turn"


def a_turn():
    return card_held_for("flash", "accepted_request", agent_id="agent", conversation_id="chat")


async def describe_in_the_turn(service):
    """`music_describe_track`'s call as the service sees it: inside `a_card_borrow()` and the tool's own bound."""
    with a_card_borrow(), waiting_for_the_card_at_most(300, "the tool's own timeout"):
        return await asyncio.wait_for(service.describe_music_track(track_id=TRACK), SLOW)


@pytest.mark.asyncio
@pytest.mark.parametrize("describe_alias", ["auto", "audiocpp"])
async def test_the_turns_alias_stops_audio_cpp_describes_and_the_next_round_gets_the_alias_back(
    tmp_path, monkeypatch, describe_alias,
):
    strata, events = await running_strata(tmp_path)
    service, engine, record, *_ = _setup(tmp_path, monkeypatch, values={"describe_alias": describe_alias})
    try:
        async with a_turn() as hold:
            out = await describe_in_the_turn(service)

            assert out["status"] == "ok", out
            assert out["description"]["alias"] == "audiocpp" and out["description"]["cached"] is False
            assert len(_runs(record)) == 2
            assert events == ["parked read", "live saved", "stopped"] and strata._proc is None
            assert hold.borrows_used == 1 and holding() == ["music:audiocpp"]

            await asyncio.wait_for(strata.ensure_running(), SLOW)     # the turn's next round

            assert holding() == ["flash"] and strata._proc is not None and not engine.alive()
            assert hold.borrow is None
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_a_cached_description_returns_in_the_turn_with_no_borrow(tmp_path, monkeypatch):
    service, engine, record, *_ = _setup(tmp_path, monkeypatch, values={"describe_alias": "auto"})
    try:
        first = await asyncio.wait_for(service.describe_music_track(track_id=TRACK), SLOW)   # outside any turn
        assert first["status"] == "ok" and first["description"]["cached"] is False
        await engine.shutdown()
        strata, events = await running_strata(tmp_path)

        async with a_turn() as hold:
            out = await describe_in_the_turn(service)
            assert out["status"] == "ok" and out["description"]["cached"] is True
            assert events == [] and hold.borrows_used == 0 and holding() == ["flash"]
            assert base_mod._CARD_QUEUE == [] and len(_runs(record)) == 2
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("describe_alias", ["auto", "audiocpp"])
async def test_a_refused_borrow_is_card_busy_with_what_to_do_and_no_alias_describes_instead(
    tmp_path, monkeypatch, describe_alias,
):
    strata, events = await running_strata(tmp_path)
    llama = _Llama()
    service, engine, record, *_ = _setup(tmp_path, monkeypatch, values={"describe_alias": describe_alias},
                                         providers={"music_flamingo": llama})
    try:
        async with a_turn() as hold:
            hold.borrows_used = MAX_CARD_BORROWS_PER_TURN       # two descriptions earlier in this turn
            out = await describe_in_the_turn(service)

            assert out["status"] == "error" and out["code"] == "card_busy", out
            said = out["message"]
            assert f"limit of {MAX_CARD_BORROWS_PER_TURN} card borrow(s)" in said
            assert "Music Player" in said and "later turn" in said
            assert str(tmp_path) not in said and str(Path.home()) not in said
            assert llama.calls == [], "a refused borrow is not a reason to describe with the alias"
            assert events == [] and holding() == ["flash"] and not engine.alive()
            assert not record.exists() or _runs(record) == []
    finally:
        await engine.shutdown()


@pytest.mark.asyncio
async def test_outside_a_turn_a_lease_wait_timeout_carries_no_turn_borrow_wording(tmp_path, monkeypatch):
    from dpc_client_core.managers import card_lease
    service, engine, *_ = _setup(tmp_path, monkeypatch, values={"describe_alias": "audiocpp"})
    try:
        async def wait_times_out(*_args, **_kwargs):
            raise card_lease.LeaseWaitedTooLong("music:audiocpp waited for the card", "other", "test")

        monkeypatch.setattr(card_lease, "_enter", wait_times_out)

        # Music Player call outside a turn: must NOT carry turn-borrow guidance.
        out = await asyncio.wait_for(service.describe_music_track(track_id=TRACK), SLOW)
        assert out["status"] == "error" and out["code"] == "internal", out
        assert "not borrowed from this turn's model" not in out["message"]
        assert "Ask the person to describe it from the Music Player" not in out["message"]

        # Job describer call outside a turn: LeaseWaitedTooLong propagates unchanged (not wrapped as card_busy).
        track_path = (await service._music()).get_track_path(TRACK)
        with pytest.raises(card_lease.LeaseWaitedTooLong):
            await service._music_describe_for_job(track_path, "sha256:" + "0" * 64, 10.0, tmp_path / "work")

        # Inside an active turn borrow (`a_card_borrow` + live `_CARD_HOLD`): keeps turn-borrow `card_busy`.
        async with a_turn():
            in_turn = await describe_in_the_turn(service)
        assert in_turn["status"] == "error" and in_turn["code"] == "card_busy", in_turn
        assert "not borrowed from this turn's model" in in_turn["message"]
    finally:
        await engine.shutdown()
