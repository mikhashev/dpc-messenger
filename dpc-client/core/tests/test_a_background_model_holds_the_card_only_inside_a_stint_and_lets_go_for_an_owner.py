"""The card lease for the in-process background models (ADR-052 section 3.4; backlog
THE-EMBEDDER-GLINER-AND-SKILL-EMBEDDINGS-TAKE-THE-GPU-OUTSIDE-THE-CARD-LEASE-...).

`BackgroundModelLease` puts a model on the card only inside a stint that holds one lease use: bulk work
waits in the line with an honest `expected_s`, moves the model to the card when granted, lets go of its
own accord before its next compute call when an owner's request waits (a busy holder is never asked,
L6), and continues on the CPU. A short call never asks and never waits. Moves and compute calls are
serialised by the device lock. Real `CardLease`s, fake models (a list of moves), no GPU.
"""

import asyncio
import contextlib
import threading

import pytest

from dpc_client_core.managers import card_lease
from dpc_client_core.managers import llama_server_supervisor as base_mod
from dpc_client_core.managers.background_model_lease import BackgroundModelLease
from dpc_client_core.managers.card_lease import CardLease

from tests._card_lease_helpers import BOUND, fast, hold_open, holding, music, nothing_left, until, waiting, whisper  # noqa: F401

pytestmark = pytest.mark.usefixtures("fast")


class FakeModel:
    """Where the weights are, and every move; `gate`, when set, holds a move to the card open."""

    def __init__(self):
        self.where = "cpu"
        self.moves = []
        self.gate = None
        self.moving = threading.Event()

    def to_gpu(self):
        self.moving.set()
        if self.gate is not None:
            assert self.gate.wait(BOUND)
        self.where = "cuda"
        self.moves.append("cuda")

    def to_cpu(self):
        self.where = "cpu"
        self.moves.append("cpu")


def client(model, **kw):
    kw.setdefault("gpu_s_per_item", 0.01)
    kw.setdefault("cpu_s_per_item", 1.0)
    kw.setdefault("move_s", 1.0)
    return BackgroundModelLease(
        "embedder:BAAI/bge-m3", kind="embedding", engine="embedder", display="Embedding model (bge-m3)",
        vram_mib=1400, to_gpu=model.to_gpu, to_cpu=model.to_cpu, **kw)


def lease_row(holder="embedder:BAAI/bge-m3"):
    return next((row for row in base_mod.card_holders() if row["alias"] == holder), None)


def test_without_an_owner_loop_a_stint_stays_on_the_cpu_and_registers_nothing_granted():
    model = FakeModel()
    c = client(model)
    with c.stint("index rebuild", 100) as device:
        with c.compute(4) as inside:
            assert inside == "cpu"
    assert device == "cpu" and model.moves == []
    assert holding() == [] and card_lease._LEASE_LINE == []


@pytest.mark.asyncio
async def test_a_batch_too_small_to_repay_the_moves_never_asks():
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    model = FakeModel()
    c = client(model)  # 1 s per item on the CPU: 5 items is under MIN_GPU_WORTH_S

    def work():
        with c.stint("index rebuild", 5) as device:
            return device

    assert await asyncio.wait_for(asyncio.to_thread(work), BOUND) == "cpu"
    assert model.moves == [] and c._lease is None and holding() == []


@pytest.mark.asyncio
async def test_a_stint_never_waits_for_a_card_another_holds_and_runs_on_the_cpu():
    """A background call (ADR-052 2.1): the card only when it is free right now."""
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    model = FakeModel()
    c = client(model)
    w = whisper()
    release = asyncio.Event()
    holder = asyncio.create_task(hold_open(w.lease, "dictation", release))
    await until(lambda: holding() == ["whisper:turbo"])

    def work():
        with c.stint("index rebuild", 40) as device:
            with c.compute(4) as d:
                return device, d

    assert await asyncio.wait_for(asyncio.to_thread(work), 1.0) == ("cpu", "cpu")
    assert waiting() == [] and model.moves == [] and w.yields == []
    release.set()
    await asyncio.wait_for(holder, BOUND)
    await nothing_left()


@pytest.mark.asyncio
async def test_a_stint_on_a_free_card_holds_one_use_with_its_expected_s_and_releases(monkeypatch):
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    model = FakeModel()
    c = client(model)
    asked = []
    real = card_lease.CardLease.use_blocking

    def recording(self, what, **kw):
        asked.append((what, kw))
        return real(self, what, **kw)

    monkeypatch.setattr(card_lease.CardLease, "use_blocking", recording)
    inside = threading.Event()
    done = threading.Event()
    seen = {}

    def work():
        with c.stint("index rebuild", 40) as device:
            seen["device"] = device
            with c.compute(4) as d:
                seen["compute"] = d
            seen["uses"] = [u.what for u in c._lease._uses]
            inside.set()
            assert done.wait(BOUND)

    thread = asyncio.create_task(asyncio.to_thread(work))
    await asyncio.wait_for(asyncio.to_thread(inside.wait, BOUND), BOUND)
    assert asked == [("index rebuild", {"wait_s": 0, "background": True,
                                        "expected_s": pytest.approx(40 * 0.01 + 2 * 1.0)})]
    assert seen == {"device": "cuda", "compute": "cuda", "uses": ["index rebuild"]}
    row = lease_row()
    assert row["busy"] and row["display"] == "Embedding model (bge-m3)" and row["kind"] == "embedding"
    assert row["eta_s"] == pytest.approx(1.0)  # nothing computing now: one move off

    done.set()
    await asyncio.wait_for(thread, BOUND)
    await until(lambda: not c._lease.granted)
    assert model.moves == ["cuda", "cpu"] and model.where == "cpu"
    assert c._lease._uses == []
    await nothing_left()


@pytest.mark.asyncio
async def test_an_owner_request_arriving_mid_stint_makes_it_let_go_and_the_batch_goes_on_on_the_cpu():
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    model = FakeModel()
    c = client(model)
    on_card = threading.Event()
    go_on = threading.Event()
    devices = []

    def work():
        with c.stint("index rebuild", 40):
            with c.compute(4) as d:
                devices.append(d)
            on_card.set()
            assert go_on.wait(BOUND)
            for _ in range(3):
                with c.compute(4) as d:
                    devices.append(d)

    thread = asyncio.create_task(asyncio.to_thread(work))
    await asyncio.wait_for(asyncio.to_thread(on_card.wait, BOUND), BOUND)
    assert holding() == ["embedder:BAAI/bge-m3"] and model.where == "cuda"

    # A dictation needs the card: the busy stint is not asked (L6), it waits in the line.
    w = whisper()
    got = asyncio.Event()

    async def dictation():
        async with w.lease.use("dictation", wait_s=BOUND):
            got.set()

    dictating = asyncio.create_task(dictation())
    await until(lambda: waiting() == ["whisper:turbo"])
    assert w.yields == [] and model.where == "cuda"

    go_on.set()
    await asyncio.wait_for(dictating, BOUND)
    await asyncio.wait_for(thread, BOUND)
    assert got.is_set()
    assert devices == ["cuda", "cpu", "cpu", "cpu"]
    assert model.moves == ["cuda", "cpu"], "moved off once, never back"
    await until(lambda: not c._lease.granted)
    await nothing_left()


@pytest.mark.asyncio
async def test_a_short_call_never_waits_and_computes_on_the_cpu_while_another_holds_the_card():
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    model = FakeModel()
    c = client(model)
    w = whisper()
    release = asyncio.Event()
    holder = asyncio.create_task(hold_open(w.lease, "dictation", release))
    await until(lambda: holding() == ["whisper:turbo"])

    def short_call():
        with c.compute(1) as device:
            return device

    assert await asyncio.wait_for(asyncio.to_thread(short_call), 1.0) == "cpu"
    assert waiting() == [] and model.moves == [] and c._lease is None
    release.set()
    await asyncio.wait_for(holder, BOUND)


@pytest.mark.asyncio
async def test_a_short_call_rides_a_running_stint_on_the_card():
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    model = FakeModel()
    c = client(model)
    on_card = threading.Event()
    done = threading.Event()

    def work():
        with c.stint("index rebuild", 40):
            on_card.set()
            assert done.wait(BOUND)

    thread = asyncio.create_task(asyncio.to_thread(work))
    await asyncio.wait_for(asyncio.to_thread(on_card.wait, BOUND), BOUND)

    def short_call():
        with c.compute(1) as device:
            return device

    assert await asyncio.wait_for(asyncio.to_thread(short_call), BOUND) == "cuda"
    assert [u.what for u in c._lease._uses] == ["index rebuild"], "it opens no use of its own"
    done.set()
    await asyncio.wait_for(thread, BOUND)
    assert await asyncio.wait_for(asyncio.to_thread(short_call), BOUND) == "cpu"


@pytest.mark.asyncio
async def test_a_compute_call_during_a_move_waits_for_the_move_to_end():
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    model = FakeModel()
    model.gate = threading.Event()
    c = client(model)
    done = threading.Event()

    def work():
        with c.stint("index rebuild", 40):
            assert done.wait(BOUND)

    thread = asyncio.create_task(asyncio.to_thread(work))
    await asyncio.wait_for(asyncio.to_thread(model.moving.wait, BOUND), BOUND)

    entered = threading.Event()
    seen = []

    def short_call():
        with c.compute(1) as device:
            entered.set()
            seen.append((device, model.where))

    rider = asyncio.create_task(asyncio.to_thread(short_call))
    await asyncio.sleep(0.1)
    assert not entered.is_set(), "no compute call runs mid-move"
    model.gate.set()
    await asyncio.wait_for(rider, BOUND)
    assert seen == [("cuda", "cuda")]
    done.set()
    await asyncio.wait_for(thread, BOUND)
    assert model.moves == ["cuda", "cpu"]


@pytest.mark.asyncio
async def test_a_stint_whose_grant_meets_an_owner_already_waiting_lets_go_before_moving(monkeypatch):
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    model = FakeModel()
    c = client(model)
    monkeypatch.setattr(card_lease, "an_owner_waits_for_the_card", lambda lease=None: True)

    def work():
        with c.stint("index rebuild", 40) as device:
            return device

    assert await asyncio.wait_for(asyncio.to_thread(work), BOUND) == "cpu"
    assert model.moves == []
    await until(lambda: not c._lease.granted)


@pytest.mark.asyncio
async def test_a_failed_move_to_the_card_runs_the_batch_on_the_cpu_and_releases():
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    model = FakeModel()

    def boom():
        raise RuntimeError("CUDA out of memory")

    c = client(model)
    c._to_gpu = boom

    def work():
        with c.stint("index rebuild", 40) as device:
            with c.compute(2) as d:
                return device, d

    assert await asyncio.wait_for(asyncio.to_thread(work), BOUND) == ("cpu", "cpu")
    await until(lambda: not c._lease.granted)
    assert model.moves == ["cpu"]


class TestTheYieldOfAnIdleGrant:

    def test_nothing_on_the_card_is_nothing_to_give(self):
        c = client(FakeModel())
        assert c._yield_in_a_thread("yield for x") == "nothing_to_give"

    def test_a_model_on_the_card_with_no_use_moves_off_and_lets_go(self):
        model = FakeModel()
        c = client(model)
        c._on_gpu, model.where = True, "cuda"
        assert c._yield_in_a_thread("yield for x") == "let_go"
        assert model.where == "cpu" and c.device == "cpu"

    def test_a_move_off_that_fails_keeps_the_card(self):
        model = FakeModel()
        c = client(model)
        c._on_gpu = True

        def boom():
            raise RuntimeError("driver")

        c._to_cpu = boom
        assert c._yield_in_a_thread("yield for x") == "could_not_let_go"
        assert c.device == "cuda"


class TestWhoCountsAsAnOwnerWaiting:

    @pytest.mark.asyncio
    async def test_an_owner_lease_waiter_counts_and_the_lease_itself_does_not(self):
        base_mod.bind_owner_loop(asyncio.get_running_loop())
        w = whisper()
        other = CardLease("music:yue2", kind="music", engine="yue2.cpp", display="yue2.cpp",
                          vram_mib=None, yield_cost="engine", on_yield=lambda why: None)
        release = asyncio.Event()
        holder = asyncio.create_task(hold_open(w.lease, "dictation", release))
        await until(lambda: holding() == ["whisper:turbo"])
        assert not card_lease.an_owner_waits_for_the_card(w.lease)
        queued = asyncio.create_task(hold_open(other, "song", asyncio.Event(), wait_s=BOUND))
        await until(lambda: waiting() == ["music:yue2"])
        assert card_lease.an_owner_waits_for_the_card(w.lease)
        assert not card_lease.an_owner_waits_for_the_card(other), "its own waiter is not a contender"
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        release.set()
        await asyncio.wait_for(holder, BOUND)

    def test_a_peers_waiter_does_not_count(self, monkeypatch):
        from types import SimpleNamespace

        peer = SimpleNamespace(granted=False, out=None, for_a_peer=True, lease=object())
        monkeypatch.setattr(card_lease, "_LEASE_LINE", [peer])
        assert not card_lease.an_owner_waits_for_the_card()
        peer.for_a_peer = False
        assert card_lease.an_owner_waits_for_the_card()

    def test_a_place_in_the_card_queue_counts(self, monkeypatch):
        monkeypatch.setattr(base_mod, "_CARD_QUEUE", [object()])
        assert card_lease.an_owner_waits_for_the_card()


def test_use_blocking_gives_up_on_an_owner_loop_that_does_not_answer(monkeypatch):
    """Zcode #54, known debt 4: a thread client's wait for the owner loop is bounded by its `wait_s`
    plus `THREAD_ANSWER_MARGIN_S`; past it the request is cancelled and the refusal raised."""
    import concurrent.futures

    class Deaf:
        """An owner loop that says it runs and never answers."""

        def is_closed(self):
            return False

        def is_running(self):
            return True

        def call_soon_threadsafe(self, *a, **kw):
            pass

    never = concurrent.futures.Future()
    lease = CardLease("ner:gliner", kind="ner", engine="gliner", display="GLiNER", vram_mib=None,
                      yield_cost="cheap", on_yield=lambda why: None)
    base_mod.bind_owner_loop(Deaf())
    monkeypatch.setattr(card_lease, "THREAD_ANSWER_MARGIN_S", 0.05)
    monkeypatch.setattr(card_lease.asyncio, "run_coroutine_threadsafe",
                        lambda coro, owner: (coro.close(), never)[1])
    with pytest.raises(card_lease.LeaseWaitedTooLong, match="no answer"):
        with lease.use_blocking("entity extraction", wait_s=0.05):
            pass
    assert never.cancelled()


@pytest.mark.asyncio
@pytest.mark.parametrize("make", [whisper, music], ids=["whisper", "music"])
async def test_a_stint_never_asks_an_idle_warm_holder_to_let_go(make):
    """ADR-052 2.1: the embedder and GLiNER take the card only when it is free; an idle Whisper or
    music grant on the card is not asked to yield for them (the coordinator's probe, 2026-11-27)."""
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    other = make()
    await other.lease.acquire("warm", wait_s=BOUND)  # granted with no use: an idle holder
    model = FakeModel()
    c = client(model)

    def work():
        with c.stint("index update", 12) as device:
            return device

    assert await asyncio.wait_for(asyncio.to_thread(work), BOUND) == "cpu"
    await asyncio.sleep(0.05)
    assert other.yields == [] and other.lease.granted and model.moves == []
    assert waiting() == []
    other.lease.release("test done")
    await nothing_left()


@pytest.mark.asyncio
async def test_a_stint_never_stands_ahead_of_a_later_owner_request():
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    w = whisper()
    release = asyncio.Event()
    holder = asyncio.create_task(hold_open(w.lease, "dictation", release))
    await until(lambda: holding() == ["whisper:turbo"])
    c = client(FakeModel())
    stint = asyncio.create_task(asyncio.to_thread(lambda: c.stint("index rebuild", 40).__enter__()))
    assert await asyncio.wait_for(stint, 1.0) == "cpu"
    assert waiting() == [], "nothing of the stint is left in the line"
    release.set()
    await asyncio.wait_for(holder, BOUND)


@pytest.mark.asyncio
async def test_a_stint_that_opens_while_the_last_one_lets_go_waits_and_then_takes_a_use_of_its_own():
    """The close/open race (review, 2026-11-27): A has left its body and is moving off the card; B
    opens meanwhile. B must not join A's dying use nor move the model onto an ungranted lease."""
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    model = FakeModel()
    c = client(model)
    in_move_off = threading.Event()
    let_off = threading.Event()
    real_to_cpu = c._to_cpu

    def slow_to_cpu():
        if not in_move_off.is_set():
            in_move_off.set()
            assert let_off.wait(BOUND)
        real_to_cpu()

    c._to_cpu = slow_to_cpu
    b_entered = threading.Event()
    seen = {}

    def a():
        with c.stint("pass A", 40):
            pass

    def b():
        assert in_move_off.wait(BOUND)
        with c.stint("pass B", 40):
            b_entered.set()
            with c.compute(4) as d:
                seen["device"] = d
                seen["granted"] = c._lease.granted
                seen["uses"] = [u.what for u in c._lease._uses]

    ta = asyncio.create_task(asyncio.to_thread(a))
    tb = asyncio.create_task(asyncio.to_thread(b))
    await asyncio.wait_for(asyncio.to_thread(in_move_off.wait, BOUND), BOUND)
    await asyncio.sleep(0.1)
    assert not b_entered.is_set(), "B waits until A has let go"
    let_off.set()
    await asyncio.wait_for(ta, BOUND)
    await asyncio.wait_for(tb, BOUND)
    assert seen == {"device": "cuda", "granted": True, "uses": ["pass B"]}
    assert model.moves == ["cuda", "cpu", "cuda", "cpu"]
    await until(lambda: not c._lease.granted and c._lease._uses == [])
    await nothing_left()


@pytest.mark.asyncio
async def test_a_stint_that_opens_while_another_runs_joins_it_and_the_last_to_close_lets_go():
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    model = FakeModel()
    c = client(model)
    a_in, b_in, a_out = threading.Event(), threading.Event(), threading.Event()
    seen = {}

    def a():
        with c.stint("pass A", 40):
            a_in.set()
            assert b_in.wait(BOUND)
        a_out.set()

    def b():
        assert a_in.wait(BOUND)
        with c.stint("pass B", 40):
            b_in.set()
            assert a_out.wait(BOUND)
            with c.compute(4) as d:
                seen["after_a"] = (d, c._lease.granted, [u.what for u in c._lease._uses])

    await asyncio.wait_for(asyncio.gather(asyncio.to_thread(a), asyncio.to_thread(b)), BOUND)
    assert seen["after_a"] == ("cuda", True, ["pass A"]), "B rode A's one use, kept after A closed"
    assert model.moves == ["cuda", "cpu"]
    await until(lambda: not c._lease.granted and c._lease._uses == [])
    await nothing_left()


@pytest.mark.asyncio
async def test_an_error_on_the_way_to_the_lease_leaves_the_batch_on_the_cpu(monkeypatch):
    """A cancel at shutdown surfaces as concurrent.futures.CancelledError: the CPU, never a crash."""
    import concurrent.futures

    base_mod.bind_owner_loop(asyncio.get_running_loop())
    model = FakeModel()
    c = client(model)

    def cancelled(self, what, **kw):
        raise concurrent.futures.CancelledError()

    monkeypatch.setattr(card_lease.CardLease, "use_blocking", cancelled)

    def work():
        with c.stint("index rebuild", 40) as device:
            with c.compute(2) as d:
                return device, d

    assert await asyncio.wait_for(asyncio.to_thread(work), BOUND) == ("cpu", "cpu")
    assert model.moves == []


@pytest.mark.asyncio
async def test_a_model_dropped_mid_stint_computes_on_the_cpu_and_the_use_closes_at_the_end():
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    model = FakeModel()
    c = client(model)
    seen = []

    def work():
        with c.stint("index rebuild", 40):
            with c.compute(1) as d:
                seen.append(d)
            c.model_dropped()
            with c.compute(1) as d:
                seen.append(d)
            seen.append([u.what for u in c._lease._uses])

    await asyncio.wait_for(asyncio.to_thread(work), BOUND)
    assert seen == ["cuda", "cpu", ["index rebuild"]]
    await until(lambda: not c._lease.granted and c._lease._uses == [])
    assert model.moves == ["cuda"], "nothing left to move back"


# -- a stint that joins an open one asks for the card when the open stints together are worth it --


def two_stints(c, model, a_items, b_items, close_first="b"):
    """A opens with `a_items` and computes; B joins with `b_items` and computes; A computes once more;
    then they close in the order given. Returns the two thread bodies and what they saw."""
    a_in, b_in, a_computed, a_out, b_out = (threading.Event() for _ in range(5))
    seen = {}

    def a():
        with c.stint("pass A", a_items) as device:
            seen["a_opens_on"] = device
            with c.compute(1) as d:
                seen["a_before_join"] = d
            a_in.set()
            assert b_in.wait(BOUND)
            with c.compute(1) as d:
                seen["a_after_join"] = d
            a_computed.set()
            if close_first == "b":
                assert b_out.wait(BOUND)
                seen["after_first_close"] = (list(model.moves), c.device)
        a_out.set()

    def b():
        assert a_in.wait(BOUND)
        with c.stint("pass B", b_items) as device:
            seen["b_opens_on"] = device
            with c.compute(1) as d:
                seen["b"] = d
            seen["uses"] = [u.what for u in c._lease._uses] if c._lease is not None else None
            b_in.set()
            assert a_computed.wait(BOUND)
            if close_first == "a":
                assert a_out.wait(BOUND)
                seen["after_first_close"] = (list(model.moves), c.device)
        b_out.set()

    return a, b, seen


def record_asks(monkeypatch):
    asked = []
    real = card_lease.CardLease.use_blocking

    def recording(self, what, **kw):
        asked.append((what, kw))
        return real(self, what, **kw)

    monkeypatch.setattr(card_lease.CardLease, "use_blocking", recording)
    return asked


def record_releases(monkeypatch, holder="embedder:BAAI/bge-m3"):
    released = []
    real = card_lease.CardLease.release

    def recording(self, why, *a, **kw):
        if self.holder == holder:
            released.append(why)
        return real(self, why, *a, **kw)

    monkeypatch.setattr(card_lease.CardLease, "release", recording)
    return released


@pytest.mark.asyncio
async def test_a_large_stint_that_joins_a_small_one_takes_the_card_and_the_small_one_moves_with_it(monkeypatch):
    """Live, 2026-12-13: a pass of 8 texts opened first, passes of 566 and 292 joined it, and all
    of them ran on the CPU for 24 minutes with the card free."""
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    model = FakeModel()
    c = client(model)  # 1 s per item on the CPU: 5 is not worth the card, 40 is
    asked = record_asks(monkeypatch)
    a, b, seen = two_stints(c, model, 5, 40)
    await asyncio.wait_for(asyncio.gather(asyncio.to_thread(a), asyncio.to_thread(b)), BOUND)
    assert seen["a_opens_on"] == "cpu" and seen["a_before_join"] == "cpu"
    assert seen["b_opens_on"] == "cuda" and seen["b"] == "cuda" and seen["uses"] == ["pass B"]
    assert seen["a_after_join"] == "cuda", "the small stint's next compute call runs on the card"
    assert asked == [("pass B", {"wait_s": 0, "background": True,
                                 "expected_s": pytest.approx(45 * 0.01 + 2 * 1.0)})]
    assert model.moves == ["cuda", "cpu"]
    await until(lambda: not c._lease.granted and c._lease._uses == [])
    await nothing_left()


@pytest.mark.asyncio
@pytest.mark.parametrize("a_items,b_items,takes", [(6, 6, True), (5, 5, True), (4, 5, False)],
                         ids=["12-together", "10-at-the-bound", "9-under-it"])
async def test_two_small_stints_take_the_card_only_when_worth_it_together(monkeypatch, a_items, b_items, takes):
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    model = FakeModel()
    c = client(model)
    asked = record_asks(monkeypatch)
    a, b, seen = two_stints(c, model, a_items, b_items)
    await asyncio.wait_for(asyncio.gather(asyncio.to_thread(a), asyncio.to_thread(b)), BOUND)
    if takes:
        assert [what for what, _ in asked] == ["pass B"], "the joining stint asks; the first never did"
        assert seen["b"] == "cuda" and seen["a_after_join"] == "cuda"
        assert model.moves == ["cuda", "cpu"]
        await until(lambda: not c._lease.granted and c._lease._uses == [])
    else:
        assert asked == [] and c._lease is None and model.moves == []
        assert seen["b"] == "cpu" and seen["a_after_join"] == "cpu"
    await nothing_left()


@pytest.mark.asyncio
async def test_a_large_stint_that_joins_while_an_owner_waits_asks_lets_go_and_stays_on_the_cpu(monkeypatch):
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    model = FakeModel()
    c = client(model)
    asked = record_asks(monkeypatch)
    monkeypatch.setattr(card_lease, "an_owner_waits_for_the_card", lambda lease=None: True)
    a, b, seen = two_stints(c, model, 5, 40)
    await asyncio.wait_for(asyncio.gather(asyncio.to_thread(a), asyncio.to_thread(b)), BOUND)
    assert [what for what, _ in asked] == ["pass B"], "the join asked; the grant met the owner's request"
    assert seen["b_opens_on"] == "cpu" and seen["b"] == "cpu" and seen["a_after_join"] == "cpu"
    assert model.moves == []
    await until(lambda: not c._lease.granted and c._lease._uses == [])
    await nothing_left()


@pytest.mark.asyncio
async def test_a_large_stint_that_joins_while_another_holder_has_the_card_never_stands_in_the_line():
    """A whisper holds the card and a song waits for it: the join's background ask is refused at once,
    asks nobody to yield, and leaves nothing in the line (ADR-052 2.1, L5a, L6)."""
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    w, m = whisper(), music()
    release = asyncio.Event()
    holder = asyncio.create_task(hold_open(w.lease, "dictation", release))
    await until(lambda: holding() == ["whisper:turbo"])
    queued = asyncio.create_task(hold_open(m.lease, "song", asyncio.Event(), wait_s=BOUND))
    await until(lambda: waiting() == ["music:yue2"])
    model = FakeModel()
    c = client(model)
    a, b, seen = two_stints(c, model, 5, 40)
    await asyncio.wait_for(asyncio.gather(asyncio.to_thread(a), asyncio.to_thread(b)), BOUND)
    assert seen["b"] == "cpu" and seen["a_after_join"] == "cpu" and model.moves == []
    assert waiting() == ["music:yue2"] and w.yields == [] and m.yields == []
    queued.cancel()
    with pytest.raises(asyncio.CancelledError):
        await queued
    release.set()
    await asyncio.wait_for(holder, BOUND)
    await nothing_left()


@pytest.mark.asyncio
async def test_a_stint_that_joins_one_already_on_the_card_asks_for_no_second_use(monkeypatch):
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    model = FakeModel()
    c = client(model)
    asked = record_asks(monkeypatch)
    a, b, seen = two_stints(c, model, 40, 40)
    await asyncio.wait_for(asyncio.gather(asyncio.to_thread(a), asyncio.to_thread(b)), BOUND)
    assert [what for what, _ in asked] == ["pass A"]
    assert seen["uses"] == ["pass A"] and seen["b"] == "cuda" and seen["a_after_join"] == "cuda"
    assert model.moves == ["cuda", "cpu"]
    await until(lambda: not c._lease.granted and c._lease._uses == [])
    await nothing_left()


@pytest.mark.asyncio
@pytest.mark.parametrize("close_first", ["b", "a"], ids=["joiner-closes-first", "first-closes-first"])
async def test_the_card_a_joining_stint_took_is_let_go_once_by_the_last_to_close(monkeypatch, close_first):
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    model = FakeModel()
    c = client(model)
    released = record_releases(monkeypatch)
    a, b, seen = two_stints(c, model, 5, 40, close_first=close_first)
    await asyncio.wait_for(asyncio.gather(asyncio.to_thread(a), asyncio.to_thread(b)), BOUND)
    assert seen["after_first_close"] == (["cuda"], "cuda"), "the first to close keeps the card"
    last = "pass A" if close_first == "b" else "pass B"
    assert released == [f"{last} done"]
    assert model.moves == ["cuda", "cpu"]
    await until(lambda: not c._lease.granted and c._lease._uses == [])
    assert c._open_items == 0 and not c.in_stint
    await nothing_left()


# -- a stint that joins while the card is let go asks only after the close and release --


def hold_the_release(monkeypatch, why_starts, on_enter=lambda: None):
    """Holds the first release whose reason starts with `why_starts` on the calling thread: the
    let-go has cleared `_held` and handed the use's close over, and its release has not reached the
    lease yet. Returns (in_window, go_on)."""
    in_window, go_on = threading.Event(), threading.Event()
    real = card_lease.CardLease.release

    def held(self, why, *a, **kw):
        if why.startswith(why_starts) and not in_window.is_set():
            on_enter()
            in_window.set()
            assert go_on.wait(BOUND)
        return real(self, why, *a, **kw)

    monkeypatch.setattr(card_lease.CardLease, "release", held)
    return in_window, go_on


@pytest.mark.asyncio
@pytest.mark.parametrize("let_go_from", ["compute", "let_go"], ids=["an-owner-waits", "the-child-died"])
async def test_a_stint_that_joins_while_the_card_is_let_go_never_holds_the_card_without_a_grant(
        monkeypatch, let_go_from):
    """Review of 3b3183b9: a join that read "nothing held" between the let-go clearing `_held` and its
    release reaching the lease opened a use on the old grant; the release then dropped the grant and
    left the model on the card with a use and no grant."""
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    model = FakeModel()
    c = client(model)
    waits = {"now": False}
    monkeypatch.setattr(card_lease, "an_owner_waits_for_the_card", lambda lease=None: waits["now"])
    why = "yield for" if let_go_from == "compute" else "the embedding card child died"
    in_window, go_on = hold_the_release(monkeypatch, why, on_enter=lambda: waits.update(now=False))
    b_in, b_go = threading.Event(), threading.Event()
    seen = {}

    def a():
        with c.stint("pass A", 40):
            with c.compute(1) as d:
                seen["a_first"] = d
            if let_go_from == "compute":
                waits["now"] = True
                with c.compute(1) as d:
                    seen["a_after"] = d
            else:
                c.let_go("the embedding card child died")
            assert b_go.wait(BOUND)

    def b():
        assert in_window.wait(BOUND)
        with c.stint("pass B", 40) as device:
            seen["b_opens_on"] = device
            b_in.set()
            assert b_go.wait(BOUND)

    ta = asyncio.create_task(asyncio.to_thread(a))
    tb = asyncio.create_task(asyncio.to_thread(b))
    await asyncio.wait_for(asyncio.to_thread(in_window.wait, BOUND), BOUND)
    lease = c._lease
    with contextlib.suppress(asyncio.TimeoutError):
        # Room for a join that does not wait for the let-go to open its use on the old grant.
        await until(lambda: any(u.what == "pass B" for u in lease._uses), 0.5)
    go_on.set()
    await asyncio.wait_for(asyncio.to_thread(b_in.wait, BOUND), BOUND)
    await asyncio.sleep(0)
    assert seen["a_first"] == "cuda"
    assert not (c.on_gpu and not lease.granted), "the model is on the card without a grant"
    assert lease.granted or lease._uses == [], "a use is left open without a grant"
    if c.on_gpu:
        assert seen["b_opens_on"] == "cuda" and [u.what for u in lease._uses] == ["pass B"]
    else:
        assert seen["b_opens_on"] == "cpu"
    b_go.set()
    await asyncio.wait_for(asyncio.gather(ta, tb), BOUND)
    await until(lambda: not lease.granted and lease._uses == [])
    assert model.where == "cpu"
    await nothing_left()


@pytest.mark.asyncio
@pytest.mark.parametrize("a_items,b_items,joiner_asks", [(5, 0, False), (40, 0, False), (40, 1, True)],
                         ids=["small-first-empty-join", "large-first-on-the-cpu-empty-join",
                              "large-first-on-the-cpu-one-item-join"])
async def test_a_joining_stint_of_no_items_never_asks(monkeypatch, a_items, b_items, joiner_asks):
    """`together` counts what the open stints opened with, so an empty join would ask on the first
    stint's items alone. A first stint of 40 is on the CPU here because a whisper held the card when
    it opened; the whisper has let go by the time the join opens."""
    base_mod.bind_owner_loop(asyncio.get_running_loop())
    w = whisper()
    release = asyncio.Event()
    holder = asyncio.create_task(hold_open(w.lease, "dictation", release))
    await until(lambda: holding() == ["whisper:turbo"])
    model = FakeModel()
    c = client(model)
    asked = record_asks(monkeypatch)
    a_in, b_out = threading.Event(), threading.Event()
    seen = {}

    def a():
        with c.stint("pass A", a_items) as device:
            seen["a"] = device
            a_in.set()
            assert b_out.wait(BOUND)

    def b():
        with c.stint("pass B", b_items) as device:
            seen["b"] = device
        b_out.set()

    ta = asyncio.create_task(asyncio.to_thread(a))
    await asyncio.wait_for(asyncio.to_thread(a_in.wait, BOUND), BOUND)
    release.set()
    await asyncio.wait_for(holder, BOUND)
    w.lease.release("dictation done")  # its use closed; the warm grant goes too
    await until(lambda: holding() == [])
    await asyncio.wait_for(asyncio.to_thread(b), BOUND)
    await asyncio.wait_for(ta, BOUND)
    assert seen["a"] == "cpu"
    first_asked = ["pass A"] if a_items == 40 else []
    if joiner_asks:
        assert [what for what, _ in asked] == first_asked + ["pass B"]
        assert seen["b"] == "cuda" and model.moves == ["cuda", "cpu"]
        await until(lambda: not c._lease.granted and c._lease._uses == [])
    else:
        assert [what for what, _ in asked] == first_asked, "the empty join asks for nothing"
        assert seen["b"] == "cpu" and model.moves == []
    await nothing_left()
