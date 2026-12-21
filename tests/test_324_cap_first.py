"""The restored power cap must never precede the safety-configuration writes.

Existing contract tests require Command Time Validity (0x3005) and the fallback
current (0x3006) to be confirmed before the first positive 0x3002 write, and
forbid any positive cap while safety configuration is unconfirmed. The
cap-first ordering (AUDIT #3) therefore cannot be shipped; the restored cap is
established by the first refresh afterwards, and a restart never writes a zero
into a live session."""
from __future__ import annotations

import asyncio

from custom_components.foxess_charger.const import (
    REG_DEFAULT_CURRENT,
    REG_MAX_CHARGING_POWER,
    REG_MAX_POWER,
    REG_STATUS_BLOCK_START,
    REG_TIME_VALIDITY,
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


def block(status: int = 3, cc: int = 1, power: int = 70) -> tuple:
    regs = [0] * STATUS_READ_COUNT
    regs[2], regs[3], regs[4], regs[5] = 0, status, 3, cc
    regs[14], regs[15] = power, 0
    return tuple(regs)


class FakeCharger:
    def __init__(self, *, max_power: int, cap: int) -> None:
        self.regs = {
            REG_STATUS_BLOCK_START: block(),
            REG_MAX_POWER: (max_power,),
            REG_MAX_CHARGING_POWER: (cap,),
            REG_TIME_VALIDITY: (60,),
            REG_DEFAULT_CURRENT: (60,),
        }
        self.writes: list[tuple[int, int]] = []

    async def read(self, address, count):
        regs = self.regs.get(address)
        if regs is None:
            raise TransportError("no reply")
        return tuple(regs)[:count]

    async def write(self, address, value):
        self.writes.append((address, value))
        self.regs[address] = (value,) + tuple(self.regs.get(address, ()))[1:]

    async def close(self):
        pass


def _saved(power_raw: int) -> dict:
    return {
        "schema": 1, "enabled": True, "power_raw": power_raw, "current_raw": None,
        "revision": 3, "safety_latched": False, "stop_fallback": False,
    }


def _first_write(**kw) -> tuple:
    async def run():
        clock = Clock()
        charger = FakeCharger(**kw)
        c = ChargingController(charger, clock=clock, sleep=clock.sleep)
        await c.async_initialize(_saved(kw["saved"]))
        return charger.writes
    return asyncio.run(run())


def test_restored_cap_never_precedes_safety_configuration():
    # A valid saved cap mid-charge: the safety writes are confirmed first,
    # the cap follows from the refresh, and no zero is written mid-charge.
    writes = _first_write(saved=140, max_power=330, cap=330)
    addrs = [a for a, _ in writes]
    first_pow = addrs.index(REG_MAX_CHARGING_POWER)
    assert addrs.index(REG_TIME_VALIDITY) < first_pow
    assert addrs.index(REG_DEFAULT_CURRENT) < first_pow
    assert writes[first_pow] == (REG_MAX_CHARGING_POWER, 140)
    assert (REG_MAX_CHARGING_POWER, 0) not in writes
