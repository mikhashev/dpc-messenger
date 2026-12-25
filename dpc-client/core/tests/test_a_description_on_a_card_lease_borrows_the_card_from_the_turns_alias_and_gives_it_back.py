"""A description on a card lease borrows the card from the turn's own alias (ADR-044, amendment 2026-11-02, the card
queue, rule 9, second sentence; ADR-052; ADR-058 moves the music describer to audio.cpp).

The case (2026-12-21): an agent on a local Strata alias asked `music_describe_track`; Music Flamingo on audio.cpp asked
its lease for the card, the request stood on the very alias in the way, and the lease refused at once
(`LeaseWouldWaitOnItself`), which reached the agent as `internal`. A describer's llama-server alias borrows the card
from the turn's alias, and audio.cpp's lease now does the same: inside `a_card_borrow()` the turn's alias is stopped
for the description, the request stands on the lease meanwhile, and its next round gets its alias back from its way
back, which asks the lease to let go. The same per-turn limit and deadline apply; every other case keeps the refusal.

Real Strata supervisor faked at its seams (`test_one_local_engine_holds_the_card.py`); fake lease clients.
"""

import asyncio
import contextvars

import pytest

from dpc_client_core.managers import llama_server_supervisor as base_mod
from dpc_client_core.managers.card_lease import LeaseWaitedTooLong, LeaseWouldWaitOnItself
from dpc_client_core.managers.llama_server_supervisor import (
    MAX_CARD_BORROWS_PER_TURN,
    a_card_borrow,
    card_held_for,
    waiting_for_the_card_at_most,
)

from tests._card_lease_helpers import (  # noqa: F401
    BOUND,
    fast,
    holding,
    music,
    nothing_left,
    swap,
    until,
    waiting,
    whisper,
)
from tests.test_music_swaps_out_an_idle_supervisor_when_nothing_waits import quick, running_strata  # noqa: F401
from tests.test_one_local_engine_holds_the_card import card  # noqa: F401

pytestmark = pytest.mark.usefixtures("fast", "quick", "nothing_outlives_the_test")

DESCRIBE = "music Describe source"


@pytest.fixture
def nothing_outlives_the_test():
    yield
    assert base_mod._CARD_QUEUE == [], "a way back outlived its turn"
    assert base_mod._CARD_HOLDS == {}, "a hold outlived its turn"


def flamingo(**kw):
    """audio.cpp's lease as the describer asks it: a music lease that swaps engines out."""
    kw.setdefault("waits_for_engines", True)
    return music("audiocpp", **kw)


def a_turn():
    return card_held_for("flash", "accepted_request", agent_id="agent", conversation_id="chat")


async def describe(lease, seen=None, *, borrow=True, strata=None):
    """One description inside the turn, as `music_describe_track` asks it: inside `a_card_borrow()` and the
    tool's own bound, one use of the lease."""
    async def body():
        async with lease.use(DESCRIBE, wait_s=None):
            if seen is not None:
                seen.append((strata._proc if strata is not None else None, holding()))

    async def borrowing():
        with a_card_borrow(), waiting_for_the_card_at_most(300, "the tool's own timeout"):
            await body()

    await asyncio.wait_for(borrowing() if borrow else body(), BOUND)


class TestTheBorrow:
    @pytest.mark.asyncio
    async def test_the_turns_alias_stops_for_the_description_and_the_next_round_gets_it_back(self, tmp_path):
        strata, events = await running_strata(tmp_path)
        m = flamingo()
        seen = []
        async with a_turn() as hold:
            await describe(m.lease, seen, strata=strata)

            assert seen == [(None, ["music:audiocpp"])], "the description ran with the card, the turn's alias stopped"
            assert events == ["parked read", "live saved", "stopped"]
            assert hold.borrows_used == 1 and hold.borrow.alias == "music:audiocpp"
            assert [place.alias for place in base_mod._CARD_QUEUE] == ["flash"], "the turn's way back"
            assert holding() == ["music:audiocpp"], "nobody takes the card between the description and the next round"

            await asyncio.wait_for(strata.ensure_running(), BOUND)   # the turn's next round

            assert [why for why, _state in m.yields] == ["yield for flash"], "the lease was asked to let go, once"
            assert holding() == ["flash"] and strata._proc is not None
            assert hold.borrow is None and hold.borrows_used == 1
        await nothing_left()

    @pytest.mark.asyncio
    async def test_the_turns_limit_is_the_describers_and_the_next_borrow_is_refused_with_it(self, tmp_path):
        strata, events = await running_strata(tmp_path)
        m = flamingo()
        async with a_turn() as hold:
            for _ in range(MAX_CARD_BORROWS_PER_TURN):
                await describe(m.lease)
                await asyncio.wait_for(strata.ensure_running(), BOUND)
            assert hold.borrows_used == MAX_CARD_BORROWS_PER_TURN

            with pytest.raises(LeaseWouldWaitOnItself) as refused:
                await describe(m.lease)

            said = str(refused.value)
            assert f"reached the limit of {MAX_CARD_BORROWS_PER_TURN} card borrow(s)" in said
            assert "'flash'" in said and "refused at once instead of waiting on itself" in said
            assert events.count("stopped") == MAX_CARD_BORROWS_PER_TURN, "the third stopped nothing"
            assert holding() == ["flash"] and hold.borrow is None
        await nothing_left()

    @pytest.mark.asyncio
    async def test_items_of_one_call_share_one_borrow_even_when_the_lease_let_go_between_them(self, tmp_path):
        strata, events = await running_strata(tmp_path)
        m = flamingo()
        async with a_turn() as hold:
            async def two_items():
                with a_card_borrow(), waiting_for_the_card_at_most(300, "the tool's own timeout"):
                    async with m.lease.use(DESCRIBE, wait_s=None):
                        pass
                    async with m.lease.use(DESCRIBE, wait_s=None):    # warm: at once
                        pass
                    m.lease.release("idle stop")                       # the server went between two items
                    async with m.lease.use(DESCRIBE, wait_s=None):    # its own way back is not in its way
                        pass

            await asyncio.wait_for(two_items(), BOUND)
            assert hold.borrows_used == 1 and events.count("stopped") == 1
            await asyncio.wait_for(strata.ensure_running(), BOUND)
            assert holding() == ["flash"] and hold.borrow is None
        await nothing_left()

    @pytest.mark.asyncio
    async def test_a_request_that_came_after_waits_behind_the_turns_way_back(self, tmp_path):
        strata, _events = await running_strata(tmp_path)
        m, w = flamingo(), whisper()
        async with a_turn():
            await describe(m.lease)
            # Another request: a fresh context, not this turn's hold.
            dictation = asyncio.create_task(w.lease.acquire("dictation", wait_s=None), context=contextvars.Context())
            await until(lambda: waiting() == ["whisper:turbo"])
            await asyncio.sleep(0.05)
            assert holding() == ["music:audiocpp"] and m.yields == [], "it does not get the turn's card"

            await asyncio.wait_for(strata.ensure_running(), BOUND)
            assert holding() == ["flash"] and waiting() == ["whisper:turbo"]
        dictation.cancel()
        await asyncio.gather(dictation, return_exceptions=True)
        await nothing_left()

    @pytest.mark.asyncio
    async def test_another_request_on_the_alias_is_waited_for_then_the_borrow_goes_ahead(self, tmp_path):
        strata, events = await running_strata(tmp_path)
        m = flamingo()
        other_done = asyncio.Event()

        async def another_chat():
            async with card_held_for("flash", "accepted_request", agent_id="agent_2", conversation_id="chat_2"):
                await other_done.wait()

        other = asyncio.create_task(another_chat())
        await until(lambda: len(base_mod._CARD_HOLDS.get("flash", [])) == 1)
        async with a_turn():
            asking = asyncio.create_task(describe(m.lease))
            await until(lambda: waiting() == ["music:audiocpp"])
            await asyncio.sleep(0.05)
            assert events == [] and holding() == ["flash"], "busy for someone else: not stopped"

            other_done.set()
            await asyncio.wait_for(asking, BOUND)
            assert events == ["parked read", "live saved", "stopped"]
            await asyncio.wait_for(strata.ensure_running(), BOUND)
        await other
        await nothing_left()


class TestEverythingElseKeepsTheRefusal:
    @pytest.mark.asyncio
    async def test_outside_a_description_the_lease_still_refuses_at_once(self, tmp_path):
        strata, events = await running_strata(tmp_path)
        m = flamingo()
        async with a_turn() as hold:
            with pytest.raises(LeaseWouldWaitOnItself) as refused:
                await describe(m.lease, borrow=False)
            assert str(refused.value).endswith(
                "would wait for 'flash', which this very request stands on; refused at once instead of waiting on itself")
            assert events == [] and holding() == ["flash"] and hold.borrows_used == 0
        await nothing_left()

    @pytest.mark.asyncio
    async def test_outside_a_turn_the_lease_swaps_the_idle_alias_out_as_before(self, tmp_path):
        strata, events = await running_strata(tmp_path)
        m = flamingo()
        await describe(m.lease)          # inside `a_card_borrow()`, but no request stands on 'flash'
        assert events == ["parked read", "live saved", "stopped"] and holding() == ["music:audiocpp"]
        assert base_mod._CARD_QUEUE == [], "no way back without a turn"
        m.lease.release("done")
        await nothing_left()

    @pytest.mark.asyncio
    async def test_with_the_swap_off_the_borrow_is_refused_and_says_so(self, tmp_path):
        strata, events = await running_strata(tmp_path)
        swap(False)
        m = flamingo()
        async with a_turn() as hold:
            with pytest.raises(LeaseWouldWaitOnItself) as refused:
                await describe(m.lease)
            assert "swapping is off" in str(refused.value)
            assert events == [] and holding() == ["flash"] and hold.borrows_used == 0
        await nothing_left()

    @pytest.mark.asyncio
    async def test_a_lease_that_never_swaps_engines_out_never_borrows(self, tmp_path):
        strata, events = await running_strata(tmp_path)
        m = flamingo(waits_for_engines=False)
        async with a_turn() as hold:
            with pytest.raises(LeaseWouldWaitOnItself):
                await describe(m.lease)
            assert events == [] and hold.borrows_used == 0
        await nothing_left()

    @pytest.mark.asyncio
    async def test_a_turn_whose_time_for_the_card_ran_out_is_refused_with_its_deadline(self, tmp_path, monkeypatch):
        strata, events = await running_strata(tmp_path)
        now = [5_000.0]
        monkeypatch.setattr(base_mod, "_swap_clock", lambda: now[0])
        m = flamingo()
        async with a_turn() as hold:
            now[0] = hold.accepted_at + hold.wait_s     # the neighbour of one second short: none left
            with pytest.raises(LeaseWouldWaitOnItself) as refused:
                await describe(m.lease)
            assert f"time for the card has run out ({hold.wait_s} s from its acceptance)" in str(refused.value)
            assert events == [] and hold.borrows_used == 0
        await nothing_left()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("swap_wait_s, refusal, said", [
        # the turn's own deadline passes while it waits: the borrow is refused with it
        (300, LeaseWouldWaitOnItself, "time for the card has run out (300 s from its acceptance)"),
        # the neighbour: the tool's own bound is the shorter, and the wait ends there
        (600, LeaseWaitedTooLong, "waited for 300 s for the card"),
    ])
    async def test_a_busy_alias_past_the_deadline_is_refused_and_never_stopped(
        self, tmp_path, monkeypatch, swap_wait_s, refusal, said,
    ):
        strata, events = await running_strata(tmp_path)
        swap(True, wait_s=swap_wait_s)
        now = [5_000.0]
        monkeypatch.setattr(base_mod, "_swap_clock", lambda: now[0])
        m = flamingo()
        other_done = asyncio.Event()

        async def another_chat():
            async with card_held_for("flash", "accepted_request", agent_id="agent_2", conversation_id="chat_2"):
                await other_done.wait()

        other = asyncio.create_task(another_chat())
        try:
            await until(lambda: len(base_mod._CARD_HOLDS.get("flash", [])) == 1)
            async with a_turn() as hold:
                asking = asyncio.create_task(describe(m.lease))
                await until(lambda: waiting() == ["music:audiocpp"])
                now[0] = hold.accepted_at + 301      # past the tool's 300 s bound, one way or the other
                with pytest.raises(refusal) as refused:
                    await asyncio.wait_for(asking, BOUND)
                assert said in str(refused.value)
                assert events == [] and holding() == ["flash"] and hold.borrows_used == 0
        finally:
            other_done.set()
            await other
        await nothing_left()
