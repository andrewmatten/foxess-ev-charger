"""3.2 R2 (Opus review of the blueprint): a staged enable is disarmed as soon
as the car is gone, whatever the grid does; a refused turn-on is not retried
on every grid update."""
from __future__ import annotations

import asyncio
from datetime import timedelta

from freezegun import freeze_time
from homeassistant.exceptions import HomeAssistantError

from test_solar_surplus_blueprint import (
    BLUEPRINT_SRC,
    GRID,
    T0,
    Harness,
    _setup,
    install_blueprint,  # noqa: F401
)


async def test_car_gone_with_staged_enable_is_disarmed_inside_the_band(
    hass, install_blueprint  # noqa: F811
):
    h = Harness(hass)
    await h.async_register()
    with freeze_time(T0) as frozen:
        h.set_connected(True)
        h.set_number(16)
        h.set_switch("off", intent_enabled=True)   # car finished / left, enable kept
        h.set_grid(100)                            # house battery: grid near 0 W
        await hass.async_block_till_done()
        await _setup(hass)
        h.set_connected(False)
        frozen.move_to(T0 + timedelta(seconds=30))
        h.set_grid(110)
        await hass.async_block_till_done()
    assert h.turn_offs >= 1
    assert hass.states.get("switch.charger_charging").attributes["intent_enabled"] is False
    assert h.turn_ons == 0


def test_refused_turn_on_is_throttled():
    """The turn-on continues on error and, if charging did not get enabled,
    waits up to 60 s via an interruptible wait_template (waking immediately on
    fail-safe conditions rather than blocking triggers with a blind delay)."""
    import yaml

    class _L(yaml.SafeLoader):
        pass

    _L.add_constructor("!input", lambda loader, node: loader.construct_scalar(node))
    bp = yaml.load(BLUEPRINT_SRC.read_text(), Loader=_L)
    assert bp["mode"] == "single" and bp["max_exceeded"] == "silent"

    def walk(node):
        if isinstance(node, dict):
            yield node
            for v in node.values():
                yield from walk(v)
        elif isinstance(node, list):
            for v in node:
                yield from walk(v)

    for node in walk(bp["action"]):
        seq = node.get("sequence")
        if not isinstance(seq, list):
            continue
        for i, step in enumerate(seq):
            if isinstance(step, dict) and step.get("action") == "switch.turn_on":
                assert step.get("continue_on_error") is True
                hold = seq[i + 1]
                assert "intent_enabled" in hold["if"][0]
                wait_step = hold["then"][0]
                assert "wait_template" in wait_step
                assert wait_step["timeout"]["seconds"] >= 60
                assert wait_step.get("continue_on_timeout") is True
                return
    raise AssertionError("no switch.turn_on step found")


async def test_refused_turn_on_backoff_wakes_for_failsafe_and_overimport(
    hass, install_blueprint  # noqa: F811
):
    """3.2 B3-3a: after a refused switch.turn_on, surplus updates remain
    throttled, while fail-safe triggers (grid unavailable, over-import, or
    charging turning on then grid unavailable) wake the back-off immediately."""
    h = Harness(hass)
    await h.async_register()
    turn_on_called = asyncio.Event()

    async def refusing_turn_on(call):
        h.turn_ons += 1
        turn_on_called.set()
        raise HomeAssistantError("power limit below 1.4 kW")

    hass.services.async_register("switch", "turn_on", refusing_turn_on)

    with freeze_time(T0) as frozen:
        h.set_connected(True)
        h.set_number(6)
        h.set_switch("off", intent_enabled=False)
        h.set_grid(-3000)
        await hass.async_block_till_done()
        await _setup(hass)

        try:
            # Trigger a refused turn-on; automation enters the 60 s wait_template.
            frozen.move_to(T0 + timedelta(minutes=3))
            h.set_grid(-3001)
            await asyncio.wait_for(turn_on_called.wait(), timeout=2.0)
            for _ in range(10):
                await asyncio.sleep(0)
            assert h.turn_ons == 1

            # Another surplus update during the back-off must NOT retry turn_on.
            h.set_grid(-3002)
            for _ in range(10):
                await asyncio.sleep(0)
            assert h.turn_ons == 1

            # Charging turns on externally during the back-off, then grid goes
            # unavailable: back-off wakes immediately and fail-safe stops it.
            h.set_switch("on", intent_enabled=True)
            await asyncio.wait_for(hass.async_block_till_done(), timeout=2.0)
            hass.states.async_set(GRID, "unavailable")
            await asyncio.wait_for(hass.async_block_till_done(), timeout=2.0)
            assert h.turn_offs == 1

            # Second refused turn-on: over-import also wakes the wait immediately
            # rather than holding the automation blocked for 60 s.
            turn_on_called.clear()
            h.set_grid(-3000)
            await hass.async_block_till_done()
            frozen.move_to(T0 + timedelta(minutes=6))
            h.set_grid(-3003)
            await asyncio.wait_for(turn_on_called.wait(), timeout=2.0)
            for _ in range(10):
                await asyncio.sleep(0)
            assert h.turn_ons == 2

            h.set_grid(5000)
            await asyncio.wait_for(hass.async_block_till_done(), timeout=2.0)
        finally:
            await hass.services.async_call(
                "automation",
                "turn_off",
                {"entity_id": "automation.surplus"},
                blocking=True,
            )


async def test_unknown_switch_is_not_disarmed(hass, install_blueprint):  # noqa: F811
    """R3: a switch reading unknown (one bad status poll) is not a stopped
    session; only a switch that reads off with the car gone is disarmed."""
    h = Harness(hass)
    await h.async_register()
    with freeze_time(T0) as frozen:
        h.set_connected(False)
        h.set_number(16)
        h.set_switch("unknown", intent_enabled=True)
        h.set_grid(100)
        await hass.async_block_till_done()
        await _setup(hass)
        frozen.move_to(T0 + timedelta(seconds=30))
        h.set_grid(110)
        await hass.async_block_till_done()
    assert h.turn_offs == 0


async def test_no_restart_within_the_dwell_after_a_stop(hass, install_blueprint):  # noqa: F811
    """R3: after the switch turned off, surplus does not restart it before
    the dwell has passed (no contactor chatter around the 6 A threshold)."""
    h = Harness(hass)
    await h.async_register()
    with freeze_time(T0) as frozen:
        h.set_connected(True)
        h.set_number(6)
        h.set_grid(100)
        await hass.async_block_till_done()
        frozen.move_to(T0 + timedelta(minutes=10))     # number unchanged for 10 min
        h.set_switch("off", intent_enabled=False)       # just stopped
        await hass.async_block_till_done()
        await _setup(hass)
        frozen.move_to(T0 + timedelta(minutes=10, seconds=20))
        h.set_grid(-1000)
        await hass.async_block_till_done()
        assert h.turn_ons == 0
        frozen.move_to(T0 + timedelta(minutes=12, seconds=30))
        h.set_grid(-1001)
        await hass.async_block_till_done()
    assert h.turn_ons == 1
