"""A job already on audio.cpp opens one more use of its own lease inside `ask_beside` (Align, Auto-align and
same-style's section words). That use is the job's own work and takes the arrival of the job's open use, so a claimant
that joined the line during the job does not stand in front of it and a no-wait call (`wait_s=0`) is not refused."""

import asyncio

import pytest

from dpc_client_core.managers import card_lease

from tests._card_lease_helpers import BOUND, fast, hold_open, music, nothing_left, until, waiting, whisper  # noqa: F401


@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
@pytest.mark.parametrize("claimant_queued", [True, False])
async def test_a_reentrant_use_beside_its_own_lease_is_not_refused_by_a_claimant_queued_meanwhile(claimant_queued):
    job = music("audiocpp")
    claimant = whisper()
    done = asyncio.Event()
    holder = asyncio.create_task(hold_open(job.lease, "music job J", done))
    waiter = None
    try:
        await until(lambda: job.lease._uses)
        if claimant_queued:
            async def claim():
                async with claimant.lease.use("a later claimant", wait_s=BOUND):
                    pass
            waiter = asyncio.create_task(claim())
            await until(lambda: waiting())
        with card_lease.ask_beside(job.lease):
            async with job.lease.use("music Auto-align", wait_s=0.0):
                assert len(job.lease._uses) == 2
    finally:
        done.set()
        await asyncio.wait_for(holder, BOUND)
        if waiter is not None:
            await asyncio.wait_for(waiter, BOUND)
    await nothing_left()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fast")
async def test_a_use_beside_another_lease_still_takes_that_leases_place_and_a_plain_use_still_waits():
    job = music("yue2")
    other = music("audiocpp")
    claimant = whisper()
    done = asyncio.Event()
    holder = asyncio.create_task(hold_open(job.lease, "music job J", done))
    waiter = None
    try:
        await until(lambda: job.lease._uses)

        async def claim():
            async with claimant.lease.use("a later claimant", wait_s=BOUND):
                pass
        waiter = asyncio.create_task(claim())
        await until(lambda: waiting())
        # Not beside anything: a no-wait use stands behind the queued claimant and is refused.
        with pytest.raises(card_lease.LeaseRefusal):
            async with other.lease.use("plain", wait_s=0.0):
                pass
        # Beside the job whose use came first: it goes ahead of the claimant.
        with card_lease.ask_beside(job.lease):
            async with other.lease.use("beside", wait_s=0.0):
                assert other.lease._uses
    finally:
        done.set()
        await asyncio.wait_for(holder, BOUND)
        if waiter is not None:
            await asyncio.wait_for(waiter, BOUND)
    await nothing_left()
