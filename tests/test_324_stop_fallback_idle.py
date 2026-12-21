"""The mandatory 0x4001 Stop fallback must not be skipped (#2, v3.2.4).

A zero setpoint that was refused or unconfirmed escalates to Stop unless a
VALID frame proves the charger idle and not drawing. A dropped status read
counts as "maybe drawing", and so does paused (status 4). Slow status reads
must not make a Stop that worked look failed."""
from __future__ import annotations

import pytest

from custom_components.foxess_charger.const import (
    REG_CHARGING_CONTROL,
    REG_STATUS_BLOCK_START,
)
from custom_components.foxess_charger.controller import (
    ChargingController,
    ControlError,
    Intent,
    STATUS_READ_COUNT,
)
from custom_components.foxess_charger.transport import TransportError

STOP = 2


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.t += seconds


def block(status: int, cc: int = 1, power: int = 0) -> tuple:
    regs = [0] * STATUS_READ_COUNT
    regs[2], regs[3], regs[4], regs[5] = 0, status, 3, cc
    regs[14], regs[15] = power, 0
    return tuple(regs)


class FakeIO:
    """Status-block reads only; None in `replies` is a dropped read."""

    def __init__(self, replies, clock: Clock, stall: float = 0.0) -> None:
        self.replies = list(replies)
        self.clock = clock
        self.stall = stall
        self.writes: list[tuple[int, int]] = []

    async def read(self, address, count):
        self.clock.t += self.stall
        if address != REG_STATUS_BLOCK_START:
            raise TransportError("unexpected read")
        if not self.replies:
            raise TransportError("no reply")
        item = self.replies.pop(0)
        if item is None:
            raise TransportError("no reply")
        return tuple(item)[:count]

    async def write(self, address, value):
        self.writes.append((address, value))

    async def close(self):
        pass


async def _escalate(io, clock) -> ChargingController:
    c = ChargingController(io, clock=clock, sleep=clock.sleep)
    c._intent = Intent(enabled=False, power_raw=0, revision=1)
    await c._stop_if_drawing()
    return c


async def test_dropped_read_still_escalates_to_stop():
    clock = Clock()
    io = FakeIO([None] + [block(0, cc=0, power=0)] * 5, clock)
    c = await _escalate(io, clock)
    assert io.writes == [(REG_CHARGING_CONTROL, STOP)]
    assert c._intent.stop_fallback is True


async def test_vehicle_paused_status4_escalates_to_stop():
    # Status 4 is an open session: with the zero unconfirmed the car may
    # resume at the old cap, so it is not "idle".
    clock = Clock()
    io = FakeIO([block(4, cc=1, power=0)] + [block(5, cc=1, power=0)] * 5, clock)
    c = await _escalate(io, clock)
    assert io.writes == [(REG_CHARGING_CONTROL, STOP)]
    assert c._intent.stop_fallback is True


async def test_valid_stopped_frame_skips_stop():
    clock = Clock()
    for status in (0, 1, 5):
        io = FakeIO([block(status, cc=1, power=0)], clock)
        await _escalate(io, clock)
        assert io.writes == [], status


async def test_valid_drawing_frame_stops():
    clock = Clock()
    io = FakeIO([block(1, cc=1, power=70)] + [block(0, cc=0, power=0)] * 5, clock)
    await _escalate(io, clock)
    assert io.writes == [(REG_CHARGING_CONTROL, STOP)]


async def test_slow_reads_do_not_fail_a_honoured_stop():
    # 4 s per status read: the old 3 s step reset the two-frame evidence on
    # every re-send, so a honoured Stop was latched stop_failed.
    clock = Clock()
    slow = FakeIO([block(3, cc=1, power=70)] + [block(0, cc=0, power=0)] * 5,
                  clock, stall=4.0)
    c = await _escalate(slow, clock)
    assert c._intent.stop_fallback is True
    assert c._intent.latch_cause != "stop_failed"


@pytest.mark.parametrize("stall", [5.5, 7.0, 7.9])
async def test_very_slow_replies_do_not_fail_a_honoured_stop(stall):
    # Lite Wi-Fi mode waits up to 8 s per reply: the first stopped frame then
    # lands after the 10 s deadline and still deserves its second frame.
    clock = Clock()
    io = FakeIO([block(3, cc=1, power=70)] + [block(0, cc=0, power=0)] * 5,
                clock, stall=stall)
    write = io.write

    async def slow_write(address, value):
        clock.t += stall
        await write(address, value)

    io.write = slow_write
    c = await _escalate(io, clock)
    assert c._intent.stop_fallback is True
    assert c._intent.latch_cause != "stop_failed"


async def test_stop_that_never_works_still_latches_with_slow_replies():
    clock = Clock()
    io = FakeIO([block(3, cc=1, power=70)] * 20, clock, stall=7.0)
    with pytest.raises(ControlError):
        await _escalate(io, clock)
    assert clock.t - 1000.0 < 40


class LossyStopIO(FakeIO):
    """Keeps charging until it has received `needed` Stop commands."""

    def __init__(self, clock: Clock, needed: int) -> None:
        super().__init__([], clock)
        self.needed = needed

    async def read(self, address, count):
        stops = self.writes.count((REG_CHARGING_CONTROL, STOP))
        if stops >= self.needed:
            return block(0, cc=0, power=0)[:count]
        return block(3, cc=1, power=70)[:count]


async def test_lost_stop_is_resent_within_the_window():
    clock = Clock()
    io = LossyStopIO(clock, needed=2)
    c = await _escalate(io, clock)
    assert io.writes.count((REG_CHARGING_CONTROL, STOP)) >= 2
    assert c._intent.stop_fallback is True
