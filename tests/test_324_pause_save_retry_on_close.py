"""A pause whose save failed is retried once when the controller closes (#1).

Otherwise an HA restart more than 60 s later restores the older enabled
record and charging resumes."""
from __future__ import annotations

from custom_components.foxess_charger.const import (
    REG_STATUS_BLOCK_START,
)
from custom_components.foxess_charger.controller import (
    ChargingController,
    ControlError,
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
    regs[3], regs[5], regs[14] = 1, 1, 0     # connected, no session, no power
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


async def test_close_retries_a_pending_intent_save():
    clock = Clock()
    saved: list[dict] = []
    broken = [True]

    async def persist(state):
        if broken[0]:
            raise OSError("disk full")
        saved.append(dict(state))

    c = ChargingController(FakeIO(), persist=persist, clock=clock,
                           sleep=clock.sleep)
    c._initialized = True
    try:
        await c.async_pause()
    except ControlError:
        pass
    assert c._persist_pending is True
    assert saved == []

    broken[0] = False                 # the store works again by shutdown
    await c.async_close()
    # One more attempt at the *current* intent, so the record on disk is
    # the paused one before any restart can read it.
    assert len(saved) == 1
    assert saved[-1]["enabled"] is False
    assert saved[-1]["revision"] == c.export_state()["revision"]
    assert c._persist_pending is False
