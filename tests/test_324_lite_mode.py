"""Lite Wi-Fi mode (experimental, off by default): fewer requests and a longer
reply wait. It must not change the heartbeat, a safety timer or, when off,
a single request."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch

import pytest

from custom_components.foxess_charger.const import CONF_LITE_WIFI_MODE, DOMAIN
from custom_components.foxess_charger.modbus_client import FoxESSModbusClient
from custom_components.foxess_charger.transport import ModbusRegisterIO, TransportError

from fake_controller import FakeController
from ha_harness import Harness, make_entry
from test_controller import CC, CUR, POW, VALIDITY, FakeIO, make, saved

STATUS_BLOCK = 0x1000
START = 0x4001


class LogIO(FakeIO):
    """Logs every request in order and can fail reads by address."""

    def __init__(self) -> None:
        super().__init__(lambda: 0.0)
        self.log: list[tuple] = []
        self.fail_at: set[int] = set()

    async def read(self, address, count):
        self.log.append(("r", address, count))
        if address in self.fail_at:
            raise TransportError("no reply")
        return await super().read(address, count)

    async def write(self, address, value):
        self.log.append(("w", address, value))
        await super().write(address, value)


async def refresh(c):
    return await c._run(c._op_refresh)


async def charging(*, lite: bool):
    c, io = await make({**saved(), "current_raw": 160}, io=LogIO())
    c.set_lite_mode(lite)
    io.clock.now += 20
    await refresh(c)
    io.clock.now += 20
    io.log.clear()
    return c, io


async def test_off_keeps_every_request_and_its_order():
    c, io = await charging(lite=False)
    power = io.regs[POW]
    assert await refresh(c)
    assert io.log == [
        ("r", STATUS_BLOCK, 28), ("r", VALIDITY, 1),
        ("w", CUR, 160), ("r", CUR, 1), ("w", POW, power), ("r", POW, 1),
    ]


async def test_on_writes_both_then_reads_back_once():
    c, io = await charging(lite=True)
    power = io.regs[POW]
    io.regs[VALIDITY] = 30
    assert await refresh(c)
    assert io.log == [
        ("r", STATUS_BLOCK, 28), ("w", CUR, 160), ("w", POW, power), ("r", CUR, 5),
    ]
    assert c._validity == 30          # an external change is still caught


async def test_on_paused_zero_is_still_written_and_read_back():
    c, io = await charging(lite=True)
    await c.async_pause()
    io.clock.now += 20
    io.log.clear()
    assert await refresh(c)
    assert io.log == [("r", STATUS_BLOCK, 28), ("w", POW, 0), ("r", POW, 4)]


async def test_lost_merged_read_back_is_unconfirmed():
    c, io = await charging(lite=True)
    seen_at = c._validity_at
    io.fail_at = {CUR}
    assert not await refresh(c)
    assert c._mismatch_count == 1 and c._validity_at == seen_at
    assert "current_cap_mismatch" in c.diagnostics["degraded_reasons"]


async def test_wrong_power_in_merged_read_back_latches_like_before():
    c, io = await charging(lite=True)
    io.ignore = {POW}
    io.regs[POW] = 20
    for _ in range(6):
        await refresh(c)
        io.clock.now += 20
    assert c.latch_cause == "comms"


async def test_unacknowledged_power_cap_still_zeroes_after_45_s():
    c, io = await charging(lite=True)
    io.lose_reply = {POW}
    for _ in range(3):
        await refresh(c)
        io.clock.now += 20
    assert "cap_ack_timeout" in c._protect and io.power_writes()[-1] == 0


@pytest.mark.parametrize("lite", [False, True])
async def test_refused_current_with_right_value_only_degrades(lite):
    c, io = await charging(lite=lite)
    io.refuse, io.refuse_code = {CUR}, 2
    assert await refresh(c)
    assert "current_cap_mismatch" in c.diagnostics["degraded_reasons"]
    assert not c._protect and c.intent_enabled


async def test_each_refusal_is_judged_on_its_own_write():
    # Current refused for good (2), then power busy (6): the busy code of the
    # second write must not turn the first into a transient failure.
    c, io = await charging(lite=True)
    io.refuse = {CUR, POW}

    async def code(n):
        io.refuse_code = n

    io.hooks = {CUR: lambda v: code(2), POW: lambda v: code(6)}
    sent = await c._send_setpoints_lite([(CUR, 160), (POW, io.regs[POW])], None)
    assert sent[CUR][:2] == (False, True) and sent[POW][:2] == (False, False)


async def test_validity_read_alone_when_nothing_is_written():
    c, io = await _unplugged(1)          # released: no setpoint to merge with
    io.clock.now += 20
    io.log.clear()
    assert await refresh(c)
    assert io.log == [("r", STATUS_BLOCK, 28), ("r", VALIDITY, 1)]


async def test_unknown_validity_is_read_before_the_writes():
    c, io = await charging(lite=True)
    c._validity = c._validity_at = None
    assert await refresh(c)
    assert io.log[:2] == [("r", STATUS_BLOCK, 28), ("r", VALIDITY, 1)]


@pytest.mark.parametrize(("lite", "reply_s"), [(True, 6.0), (True, 7.0), (False, 4.5), (False, 4.9)])
@pytest.mark.parametrize("start_s", [5, 12, 19])
async def test_slow_enable_never_lets_the_cap_lapse(lite, reply_s, start_s):
    """Firmware drops a cap ~60 s after its last write. With slow replies the
    wait for the session (``start_s`` after Start) plus the next refresh used
    to exceed that."""
    c, io = await make({**saved(), "enabled": False, "current_raw": 160}, io=LogIO())
    c.set_lite_mode(lite)
    io.regs[0x3000] = 0                   # Controlled
    io.status_override = 1
    read, write, caps, starts = io.read, io.write, [], []

    async def slow_read(address, count):
        io.clock.now += reply_s + 1
        if starts and io.clock.now - starts[0] >= start_s:
            io.status_override = 3
        return await read(address, count)

    async def slow_write(address, value):
        if address == POW and value:
            caps.append(io.clock.now)     # applied on receipt, answered later
        if address == START:
            starts.append(io.clock.now)
        io.clock.now += reply_s + 1
        await write(address, value)

    io.read, io.write = slow_read, slow_write
    assert (await c.async_enable()).outcome == "confirmed"
    await refresh(c)
    await refresh(c)
    assert len(caps) >= 3
    assert max(b - a for a, b in zip(caps, caps[1:])) < 60


async def _enable_with_session_after(seconds: float, *, lose_resend: bool = False):
    c, io = await make({**saved(), "enabled": False}, io=LogIO())
    io.status_override = 1
    read = io.read

    async def read_then_start(address, count):
        sent = [t for t, a, v in io.writes if a == POW and v]
        if sent and lose_resend:
            io.lose_reply = {POW}
        if sent and io.clock.now - sent[0] >= seconds:
            io.status_override = 3
        return await read(address, count)

    io.read = read_then_start
    await c.async_enable()
    return [t for t, a, v in io.writes if a == POW and v]


async def test_quick_enable_sends_the_cap_once():
    assert len(await _enable_with_session_after(15)) == 1


async def test_unanswered_resend_is_not_repeated_every_half_second():
    sent = await _enable_with_session_after(30, lose_resend=True)
    assert 2 <= len(sent) <= 5
    assert min(b - a for a, b in zip(sent[1:], sent[2:])) >= 3


async def _unplugged(work_mode, *, lite: bool = True):
    c, io = await charging(lite=lite)
    await c.async_pause()
    c._work_mode = work_mode
    io.regs[CC] = 0
    for _ in range(2):
        io.clock.now += 20
        await refresh(c)
    assert c._released
    return c, io


async def _run_loop_until(c, io, end: float) -> asyncio.Task:
    loop = asyncio.ensure_future(c._refresh_loop())
    while io.clock.now < end:
        await asyncio.sleep(0)
    return loop


async def _stop(loop) -> None:
    loop.cancel()
    await asyncio.gather(loop, return_exceptions=True)


EVERY_20_S = [0, 20, 40, 60, 80, 100, 120]


@pytest.mark.parametrize(("mode", "lite", "expected"), [
    (0, True, [0, 60, 120]),     # Controlled: once a minute
    (0, False, EVERY_20_S),      # option off: unchanged
    (1, True, EVERY_20_S),       # Plug&Charge starts by itself
    (None, True, EVERY_20_S),    # mode unknown
])
async def test_idle_cadence(mode, lite, expected):
    c, io = await _unplugged(mode, lite=lite)
    start, times = io.clock.now, []
    read = io.read

    async def timed(address, count):
        if address == STATUS_BLOCK:
            times.append(round(io.clock.now - start))
        return await read(address, count)

    io.read = timed
    await _stop(await _run_loop_until(c, io, start + 130))
    assert [t for t in times if t < 130] == expected


async def test_plug_in_brings_the_normal_cadence_back_within_one_interval():
    c, io = await _unplugged(0)
    loop = await _run_loop_until(c, io, io.clock.now + 25)
    io.regs[CC] = 1
    io.writes.clear()
    plugged = io.clock.now
    await refresh(c)                       # what a poll that sees the car triggers
    assert not c._released
    while io.clock.now < plugged + 90:
        await asyncio.sleep(0)
    await _stop(loop)
    zeros = [t for t, a, v in io.writes if (a, v) == (POW, 0)]
    gaps = [b - a for a, b in zip(zeros, zeros[1:])]
    assert zeros[0] == plugged and len(zeros) >= 4 and max(gaps) <= 21


@pytest.mark.parametrize("unsettle", [
    lambda c: c._protect.add("telemetry_uncertain"),
    lambda c: setattr(c, "_bad_count", 1),
    lambda c: setattr(c, "_persist_pending", True),
    lambda c: setattr(c, "_commands", 1),
    lambda c: setattr(c, "_released", False),
    lambda c: setattr(c, "_validity", None),
    lambda c: setattr(c, "_intent", replace(c._intent, safety_latched=True)),
    lambda c: setattr(c, "_last_obs", replace(c._last_obs, cc_status=1)),
])
async def test_anything_unsettled_ends_lite_idle(unsettle):
    c, _ = await _unplugged(0)
    assert c._lite_idle()
    unsettle(c)
    assert not c._lite_idle()


async def test_timing_is_applied_live_and_restored():
    client = FoxESSModbusClient("192.0.2.1", 502, 1, min_interval=0.5)
    io = ModbusRegisterIO(client)
    c, _ = await make()
    c._io = io
    c.set_lite_mode(False)
    assert (io.deadline, client.min_interval) == (5.0, 0.5)
    c.set_lite_mode(True)
    c.set_lite_mode(True)
    assert (io.deadline, client.min_interval) == (8.0, 1.0)
    assert c.diagnostics["lite_mode"] is True
    c.set_lite_mode(False)
    assert (io.deadline, client.min_interval) == (5.0, 0.5)


class LiteController(FakeController):
    lite = None

    def set_lite_mode(self, on):
        self.lite = on


async def test_option_flow_stores_flat_and_applies_live(hass, enable_custom_integrations):
    entry = make_entry("litewifientry01")
    entry.add_to_hass(hass)
    fake = LiteController(status=1)
    h = Harness(hass, entry, fake)
    assert await h.async_setup()
    flow = hass.config_entries.options

    async def submit(data):
        form = await flow.async_init(entry.entry_id)
        await flow.async_configure(form["flow_id"], data)
        await hass.async_block_till_done()

    try:
        coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
        assert fake.lite is False and coordinator.update_interval == timedelta(seconds=10)
        with patch("custom_components.foxess_charger.async_unload_entry") as unload:
            await submit({"scan_interval": 25, "experimental": {CONF_LITE_WIFI_MODE: True}})
            assert entry.options[CONF_LITE_WIFI_MODE] is True and fake.lite is True
            assert coordinator.update_interval == timedelta(seconds=60)
            await submit({"scan_interval": 90})      # section not sent: kept
            assert entry.options[CONF_LITE_WIFI_MODE] is True
            assert coordinator.update_interval == timedelta(seconds=90)
            await submit({"scan_interval": 25, "experimental": {CONF_LITE_WIFI_MODE: False}})
            assert CONF_LITE_WIFI_MODE not in entry.options and fake.lite is False
            assert coordinator.update_interval == timedelta(seconds=25)
        unload.assert_not_called()
    finally:
        await h.async_unload()
