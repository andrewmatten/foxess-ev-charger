"""3.2.2 (issue #6): an unacked zero is not a done refresh, a refused 0x3001
alone does not fail the refresh, and a failed refresh waits its retry from
when it ended."""
from __future__ import annotations

import pytest

from test_controller import CUR, POW, make, saved


async def test_unacked_zero_refresh_is_retried_even_when_read_back_shows_zero():
    """Firmware 1.8 lets an unrefreshed zero lapse to full power, so a zero
    whose write went unacknowledged must be retried soon, not in 20 s, even
    though the read-back still shows the earlier zero."""
    c, io = await make(saved(enabled=False, power=0))
    assert io.regs[POW] == 0
    io.lose_reply.add(POW)
    io.clock.now += 20
    assert not await c._op_refresh()
    io.lose_reply.discard(POW)
    io.clock.now += 3
    assert await c._op_refresh()


async def test_refused_current_with_matching_read_back_keeps_the_normal_cadence():
    c, io = await make(saved(power=70, current=100), retry_interval=3.0)
    io.refuse.add(CUR)
    io.clock.now += 20
    assert await c._op_refresh()
    assert "current_cap_mismatch" in c.diagnostics["degraded_reasons"]
    assert c.phase == "enabled" and io.regs[POW] == 70


@pytest.mark.parametrize(("state", "expected"), [
    (saved(enabled=False, power=0), 3.0),   # paused: the full retry
    (saved(power=70), 1.0),                 # positive cap live: keep the margin
])
async def test_failed_refresh_waits_the_retry_from_when_it_ended(state, expected):
    """A refresh that spent 5 s on a timeout must not retry at once."""
    c, io = await make(state, retry_interval=3.0)
    if expected == 1.0:
        c._cap_at = io.clock()
    waits: list[float] = []

    calls = []

    async def slow_failure(_op):
        calls.append(1)
        if len(calls) >= 3:      # 3.2.1 retried at once, forever: stop it
            c._closing = True
        io.clock.now += 5.0
        return False

    async def record(seconds):
        waits.append(seconds)
        c._closing = True
        return False

    c._run = slow_failure
    c._sleep_or_wake = record
    await c._refresh_loop()
    assert waits == [expected]


async def test_unacked_zero_cannot_release_a_comms_latch():
    """Only acknowledged zero refreshes count toward a latch release: a
    read-back of an earlier zero proves nothing on firmware 1.8."""
    c, io = await make(saved(enabled=False, power=0, safety_latched=True,
                             latch_cause="comms"))
    assert c.phase == "faulted"
    io.lose_reply.add(POW)
    for _ in range(40):                   # 800 s, past any comms hold
        io.clock.now += 20
        await c._op_refresh()
    assert c.phase == "faulted"
    io.lose_reply.discard(POW)
    for _ in range(40):
        io.clock.now += 20
        await c._op_refresh()
    assert c.phase != "faulted"


async def test_unacked_zero_does_not_confirm_the_cap_ack_protect():
    from custom_components.foxess_charger.controller import _REASON_CAP_ACK
    c, io = await make(saved(power=70))   # enabled: not an explicit zero
    c._protect.add(_REASON_CAP_ACK)
    c._cap_zero_confirmed = False
    io.regs[POW] = 0
    io.lose_reply.add(POW)
    io.clock.now += 20
    await c._op_refresh()
    assert not c._cap_zero_confirmed
    io.lose_reply.discard(POW)
    io.clock.now += 3
    await c._op_refresh()
    assert c._cap_zero_confirmed


async def test_shorter_validity_mid_wait_brings_the_refresh_forward():
    """The wait is recomputed when the loop is woken because the refresh
    interval shrank (3.2.2 first draft kept the old wake time)."""
    c, io = await make(retry_interval=3.0)
    waits: list[float] = []

    async def healthy(_op):
        return True

    async def record(seconds):
        waits.append(seconds)
        if len(waits) == 1:
            io.clock.now += 1.0
            c._set_validity(9)             # interval 20 s -> 3 s
            return True                    # woken early
        c._closing = True
        return False

    c._run = healthy
    c._sleep_or_wake = record
    await c._refresh_loop()
    assert waits[0] == pytest.approx(20.0)
    assert waits[1] == pytest.approx(2.0)


async def test_paused_retry_never_later_than_the_normal_cadence():
    """A refresh that stalled for 19 s retries at started + 20 s, not end + 3 s."""
    c, io = await make(saved(enabled=False, power=0), retry_interval=3.0)
    waits: list[float] = []

    async def stalled(_op):
        io.clock.now += 19.0
        return False

    async def record(seconds):
        waits.append(seconds)
        c._closing = True
        return False

    c._run = stalled
    c._sleep_or_wake = record
    await c._refresh_loop()
    assert waits == [pytest.approx(1.0)]
