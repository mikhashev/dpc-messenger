"""A second caller waits for the agent manager's start and gets a started manager.

`DpcAgentManager.start()` assigned `_agent` before its first await, and
`DpcAgentProvider._ensure_manager` started a manager only while `_agent` was None. So a
caller arriving during a start (a Telegram link, a pasted image, the boot loop, a peer's
group mention) got a manager whose task processor, memory indexes and Telegram bridge were
not up yet, and two concurrent callers entered `start()` together. Now the start is one task
on the manager; every door awaits it; a failed one is not kept; a stop during it leaves the
manager stopped; an agent that is off stays off and nobody hangs.

The provider and the manager are the real ones. Stubbed: the agent object, the memory
indexes and the Telegram bridge. Nothing waits on a clock: the start blocks on events.
"""

import asyncio
import pathlib
from types import SimpleNamespace

import pytest

from dpc_client_core.managers import agent_manager as am
from dpc_client_core.providers.dpc_agent_provider import DpcAgentProvider

AID = "agent_giga_555659ee"
OTHER = "agent_ark_0001"


class _Probe:
    """Counts what the start does; each stage can be held with an event."""

    def __init__(self):
        self.entered = 0           # starts that reached the task processor
        self.active = 0
        self.peak = 0
        self.processor_up = asyncio.Event()
        self.hold = asyncio.Event()
        self.hold.set()
        self.fail_next = False
        self.bridge_started = 0
        self.processors_stopped = 0


@pytest.fixture
def probe(monkeypatch, tmp_path):
    monkeypatch.setattr(pathlib.Path, "home", classmethod(lambda cls: tmp_path))
    p = _Probe()

    class _FakeAgent:
        def __init__(self, **kw):
            self.queue = None
            self.agent_root = kw.get("agent_root")

        async def start_task_processor(self):
            p.entered += 1
            p.active += 1
            p.peak = max(p.peak, p.active)
            p.processor_up.set()
            try:
                await p.hold.wait()
                if p.fail_next:
                    p.fail_next = False
                    raise RuntimeError("processor refused")
            finally:
                p.active -= 1

        def stop_task_processor(self):
            p.processors_stopped += 1

    async def _memory(self):
        self._memory_indexes_initialized = True

    async def _bridge(self):
        await asyncio.sleep(0)
        if not self._stop_event.is_set():   # as the real one: a stopped manager builds none
            p.bridge_started += 1

    async def _bridge_stop(self):
        return None

    monkeypatch.setattr(am, "DpcAgent", _FakeAgent)
    monkeypatch.setattr(am.DpcAgentManager, "_init_memory_indexes", _memory)
    monkeypatch.setattr(am.DpcAgentManager, "_start_telegram_bridge", _bridge)
    monkeypatch.setattr(am.DpcAgentManager, "_stop_telegram_bridge", _bridge_stop)

    monkeypatch.setattr(am.DpcAgentManager, "_get_or_create_agent_monitor",
                        lambda self, cid: None)
    return p


def _provider(enabled=True):
    firewall = SimpleNamespace(
        dpc_agent_enabled=enabled,
        get_agent_profile_settings=lambda aid: {"enabled": enabled} if aid == AID else None)
    service = SimpleNamespace(firewall=firewall, llm_manager=SimpleNamespace(),
                              skip_knowledge_index=False)
    prov = DpcAgentProvider("dpc_agent", {})
    prov.set_service(service)
    return prov


async def _until(cond, spins=200):
    for _ in range(spins):
        if cond():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition not reached")


def _is_up(manager, probe):
    """Started means: agent object, processor returned, bridge started, indexes flag set."""
    return (manager._agent is not None and probe.active == 0 and probe.bridge_started >= 1
            and manager._memory_indexes_initialized and not manager.is_starting())


@pytest.mark.asyncio
async def test_two_concurrent_ensure_manager_calls_start_once_and_both_get_a_started_manager(probe):
    prov = _provider()
    probe.hold.clear()
    first = asyncio.ensure_future(prov._ensure_manager(AID))
    await probe.processor_up.wait()
    second = asyncio.ensure_future(prov._ensure_manager(AID))
    for _ in range(10):
        await asyncio.sleep(0)
    assert not second.done(), "the second caller returned while the start was running"
    assert not first.done()
    probe.hold.set()
    m1, m2 = await asyncio.gather(first, second)
    assert m1 is m2
    assert probe.entered == 1 and probe.peak == 1
    assert _is_up(m1, probe)


@pytest.mark.asyncio
async def test_a_neighbouring_agent_is_started_on_its_own_not_held_by_the_first(probe):
    prov = _provider()
    probe.hold.clear()
    first = asyncio.ensure_future(prov._ensure_manager(AID))
    await probe.processor_up.wait()
    other = asyncio.ensure_future(prov._ensure_manager(OTHER))
    await _until(lambda: probe.entered == 2)
    probe.hold.set()
    m1, m2 = await asyncio.gather(first, other)
    assert m1 is not m2
    assert probe.entered == 2


@pytest.mark.asyncio
async def test_ensure_started_racing_ensure_manager_runs_the_start_once(probe):
    prov = _provider()
    manager = prov.get_manager(AID)
    probe.hold.clear()
    a = asyncio.ensure_future(manager.ensure_started())
    await probe.processor_up.wait()
    b = asyncio.ensure_future(prov._ensure_manager(AID))
    c = asyncio.ensure_future(manager.ensure_started())
    for _ in range(10):
        await asyncio.sleep(0)
    assert not b.done() and not c.done()
    probe.hold.set()
    await asyncio.gather(a, b, c)
    assert probe.entered == 1 and probe.peak == 1
    assert _is_up(manager, probe)


@pytest.mark.asyncio
async def test_a_started_manager_is_not_started_again(probe):
    prov = _provider()
    await prov._ensure_manager(AID)
    await prov._ensure_manager(AID)
    await prov.get_manager(AID).ensure_started()
    assert probe.entered == 1


@pytest.mark.asyncio
async def test_a_failed_start_is_not_cached_and_the_next_caller_starts_again(probe):
    prov = _provider()
    probe.fail_next = True
    with pytest.raises(RuntimeError, match="processor refused"):
        await prov._ensure_manager(AID)
    manager = prov.get_manager(AID)
    assert manager._agent is None, "a half-built agent passed for a started one"
    again = await prov._ensure_manager(AID)
    assert again is manager and probe.entered == 2
    assert _is_up(manager, probe)


@pytest.mark.asyncio
async def test_callers_waiting_on_a_failing_start_all_see_its_error_and_a_later_one_succeeds(probe):
    prov = _provider()
    probe.hold.clear()
    probe.fail_next = True
    a = asyncio.ensure_future(prov._ensure_manager(AID))
    await probe.processor_up.wait()
    b = asyncio.ensure_future(prov._ensure_manager(AID))
    for _ in range(5):
        await asyncio.sleep(0)
    probe.hold.set()
    results = await asyncio.gather(a, b, return_exceptions=True)
    assert all(isinstance(r, RuntimeError) for r in results)
    assert probe.entered == 1
    manager = await prov._ensure_manager(AID)
    assert _is_up(manager, probe) and probe.entered == 2


@pytest.mark.asyncio
async def test_a_caller_that_is_cancelled_does_not_cancel_the_start_the_others_wait_for(probe):
    prov = _provider()
    probe.hold.clear()
    a = asyncio.ensure_future(prov._ensure_manager(AID))
    await probe.processor_up.wait()
    b = asyncio.ensure_future(prov._ensure_manager(AID))
    await asyncio.sleep(0)
    a.cancel()
    probe.hold.set()
    manager = await b
    assert _is_up(manager, probe) and probe.entered == 1


@pytest.mark.asyncio
async def test_a_stop_during_start_leaves_the_manager_stopped_without_an_error(probe):
    prov = _provider()
    manager = prov.get_manager(AID)
    probe.hold.clear()
    caller = asyncio.ensure_future(prov._ensure_manager(AID))
    await probe.processor_up.wait()
    await manager.stop()
    assert manager._agent is None
    probe.hold.set()
    await caller                      # no AttributeError
    assert manager._agent is None
    assert probe.bridge_started == 0, "a stopped manager started its Telegram bridge"
    assert not manager.is_starting()


@pytest.mark.asyncio
async def test_a_stop_after_a_finished_start_still_stops_and_a_new_start_works(probe):
    prov = _provider()
    manager = await prov._ensure_manager(AID)
    await manager.stop()
    assert manager._agent is None
    assert probe.bridge_started == 1
    await manager.start()
    assert manager._agent is not None and probe.entered == 2
    assert probe.bridge_started == 2, "the start after a stop built no Telegram bridge"
    assert not manager._stop_event.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("door", ["ensure_manager", "ensure_started", "start"])
async def test_a_start_arriving_after_a_stop_does_not_ride_the_start_the_stop_overtook(probe, door):
    prov = _provider()
    manager = prov.get_manager(AID)
    probe.hold.clear()
    old = asyncio.ensure_future(prov._ensure_manager(AID))
    await probe.processor_up.wait()
    await manager.stop()                       # the old start is still blocked
    doors = {"ensure_manager": lambda: prov._ensure_manager(AID),
             "ensure_started": manager.ensure_started,
             "start": manager.start}
    new = asyncio.ensure_future(doors[door]())
    for _ in range(10):
        await asyncio.sleep(0)
    assert not new.done(), "the new caller returned on the start a stop overtook"
    probe.hold.set()
    await old
    await new
    assert manager._agent is not None, "the new caller got a stopped manager"
    assert probe.entered == 2 and probe.active == 0
    assert probe.bridge_started == 1, "the new start built no bridge (or the old one built one)"
    assert not manager.is_starting()


@pytest.mark.asyncio
async def test_two_callers_after_a_stop_share_one_fresh_start(probe):
    prov = _provider()
    manager = prov.get_manager(AID)
    probe.hold.clear()
    old = asyncio.ensure_future(prov._ensure_manager(AID))
    await probe.processor_up.wait()
    await manager.stop()
    a = asyncio.ensure_future(manager.start())
    b = asyncio.ensure_future(prov._ensure_manager(AID))
    for _ in range(10):
        await asyncio.sleep(0)
    probe.hold.set()
    await asyncio.gather(old, a, b)
    assert manager._agent is not None
    assert probe.entered == 2 and probe.peak == 1 and probe.bridge_started == 1


@pytest.mark.asyncio
async def test_a_stop_during_the_fresh_start_after_a_stop_still_leaves_it_stopped(probe):
    prov = _provider()
    manager = await prov._ensure_manager(AID)
    await manager.stop()
    probe.hold.clear()
    probe.processor_up.clear()
    fresh = asyncio.ensure_future(manager.start())
    await probe.processor_up.wait()
    await manager.stop()
    probe.hold.set()
    await fresh
    assert manager._agent is None and manager._stop_event.is_set()
    assert probe.bridge_started == 1          # only the first start's bridge


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["profile", "node"])
async def test_an_agent_that_is_off_stays_off_and_no_caller_hangs(probe, where):
    if where == "profile":
        prov = _provider(enabled=False)
    else:
        prov = _provider(enabled=True)
        prov._service.firewall = SimpleNamespace(
            dpc_agent_enabled=False, get_agent_profile_settings=lambda aid: None)
    results = await asyncio.wait_for(asyncio.gather(
        prov._ensure_manager(AID), prov._ensure_manager(AID),
        prov.get_manager(AID).ensure_started()), timeout=5)
    assert results[0] is results[1]
    assert results[0]._agent is None
    assert probe.entered == 0
