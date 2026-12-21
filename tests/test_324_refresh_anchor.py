"""Refresh cadence is anchored after the lock (#17, v3.2.4).

A contending lock holder (a poll's budget, a wedged persist) must not burn
the cycle: the cadence starts when the refresh actually took the lock."""
from __future__ import annotations

import asyncio

from custom_components.foxess_charger.const import (
    REG_STATUS_BLOCK_START,
)
from custom_components.foxess_charger.controller import (
    ChargingController,
    STATUS_READ_COUNT,
)
from custom_components.foxess_charger.transport import TransportError


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.t += seconds


def block() -> tuple:
    regs = [0] * STATUS_READ_COUNT
    regs[3], regs[5], regs[14] = 0, 0, 0
    return tuple(regs)


class FakeIO:
    def __init__(self) -> None:
        self.writes: list[tuple[int, int]] = []

    async def read(self, address, count):
        if address != REG_STATUS_BLOCK_START:
            raise TransportError("unexpected read")
        return block()[:count]

    async def write(self, address, value):
        self.writes.append((address, value))

    async def close(self):
        pass


def test_cadence_anchored_when_the_refresh_takes_the_lock():
    async def run():
        clock = Clock()
        c = ChargingController(FakeIO(), clock=clock, sleep=clock.sleep)
        await c._lock.acquire()
        task = asyncio.ensure_future(c._op_refresh())
        await asyncio.sleep(0)
        await asyncio.sleep(0)          # the refresh is queued behind the lock
        clock.t += 30                   # a contending holder burns 30 s
        c._lock.release()
        await task
        assert c._refresh_started == 1030.0

    asyncio.run(run())
