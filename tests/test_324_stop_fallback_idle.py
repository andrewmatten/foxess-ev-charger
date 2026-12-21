"""The mandatory 0x4001 Stop fallback must not be skipped (#2, v3.2.4).

A zero setpoint that was refused or unconfirmed escalates to Stop unless a
VALID frame proves the charger idle and not drawing. A dropped status read
counts as "maybe drawing". Paused (status 4) counts as idle, and one slow
status read must not eat the Stop step window."""
from __future__ import annotations

import asyncio

from custom_components.foxess_charger.const import (
    REG_CHARGING_CONTROL,
    REG_STATUS_BLOCK_START,
)
from custom_components.foxess_charger.controller import (
    ChargingController,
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


def test_stop_fallback_only_skipped_by_a_valid_idle_frame():
    async def run():
        clock = Clock()

        # A dropped status read after a refused zero still escalates.
        io = FakeIO([None] + [block(0, cc=0, power=0)] * 5, clock)
        await _escalate(io, clock)
        assert io.writes == [(REG_CHARGING_CONTROL, STOP)]

        # A valid idle frame - including paused (4) - does not.
        for status in (0, 1, 4, 5):
            io = FakeIO([block(status, cc=1, power=0)], clock)
            await _escalate(io, clock)
            assert io.writes == [], status

        # Valid but drawing: still Stop.
        io = FakeIO([block(1, cc=1, power=70)] + [block(0, cc=0, power=0)] * 5, clock)
        await _escalate(io, clock)
        assert io.writes == [(REG_CHARGING_CONTROL, STOP)]

        # One slow (2 s) status read per frame must not fail a honoured Stop:
        # the 3 s step window used to expire before the second agreeing frame.
        slow = FakeIO([block(3, cc=1, power=70)] + [block(0, cc=0, power=0)] * 5,
                      clock, stall=2.0)
        c = await _escalate(slow, clock)
        assert c._intent.stop_fallback is True
        assert slow.writes == [(REG_CHARGING_CONTROL, STOP)]

    asyncio.run(run())
