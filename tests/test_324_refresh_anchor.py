"""A wedged store must not hold back the refresh's cap write (#17, v3.2.4).

The pending-save retry used to run first in every refresh, so a store that
hangs for persist_timeout delayed the 0x3002 heartbeat by that much each
cycle. The cap goes out first; the save is retried afterwards."""
from __future__ import annotations

from custom_components.foxess_charger.const import (
    REG_MAX_CHARGING_POWER,
    REG_STATUS_BLOCK_START,
)
from custom_components.foxess_charger.controller import (
    ChargingController,
    STATUS_READ_COUNT,
)


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.t += seconds


def block() -> tuple:
    regs = [0] * STATUS_READ_COUNT
    regs[3], regs[5], regs[14] = 1, 1, 0     # connected, no session, no power
    return tuple(regs)


class FakeIO:
    def __init__(self, events: list) -> None:
        self.events = events
        self.regs: dict[int, tuple] = {}

    async def read(self, address, count):
        if address == REG_STATUS_BLOCK_START:
            return block()[:count]
        return self.regs.get(address, (0,))[:count]

    async def write(self, address, value):
        self.events.append(("write", address, value))
        self.regs[address] = (value,)

    async def close(self):
        pass


async def test_refresh_writes_the_cap_before_retrying_a_pending_save():
    events: list = []

    async def persist(state):
        events.append(("persist", state["revision"]))
        raise OSError("store wedged")

    clock = Clock()
    c = ChargingController(FakeIO(events), persist=persist, clock=clock,
                           sleep=clock.sleep)
    c._persist_pending = True
    await c._op_refresh()
    kinds = [e[0] for e in events]
    assert ("write", REG_MAX_CHARGING_POWER, 0) in events
    assert "persist" in kinds
    assert events.index(("write", REG_MAX_CHARGING_POWER, 0)) < kinds.index("persist")
