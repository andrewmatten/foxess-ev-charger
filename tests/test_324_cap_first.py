"""On restart the restored power cap is written before the safety writes (#3).

The cap write must come first (the safety configuration can hold ~25-30 s),
must be clamped to the charger's own maximum, and must never be a zero.
"""
from __future__ import annotations

import asyncio

from custom_components.foxess_charger.const import (
    REG_DEFAULT_CURRENT,
    REG_MAX_CHARGING_POWER,
    REG_MAX_POWER,
    REG_STATUS_BLOCK_START,
    REG_TIME_VALIDITY,
    STATUS_READ_COUNT,
)
from custom_components.foxess_charger.controller import ChargingController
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


def test_restored_cap_is_written_first_and_clamped():
    # Saved 20.0 kW on a 16.0 kW charger: the early cap is clamped, and the
    # saved limit is never commanded as is.
    writes = _first_write(saved=200, max_power=160, cap=330)
    assert writes[0] == (REG_MAX_CHARGING_POWER, 160)
    assert (REG_MAX_CHARGING_POWER, 200) not in writes
    assert writes.index((REG_MAX_CHARGING_POWER, 160)) < writes.index(
        (REG_TIME_VALIDITY, 60))
    assert writes.index((REG_MAX_CHARGING_POWER, 160)) < writes.index(
        (REG_DEFAULT_CURRENT, 60))

    # A valid saved cap mid-charge: written first, and no zero mid-charge.
    writes = _first_write(saved=140, max_power=330, cap=330)
    assert writes[0] == (REG_MAX_CHARGING_POWER, 140)
    assert (REG_MAX_CHARGING_POWER, 0) not in writes
