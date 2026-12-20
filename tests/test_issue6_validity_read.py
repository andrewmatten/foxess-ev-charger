"""Issue #6: on a stalling Modbus server the per-refresh 0x3005 read was a
second 5 s timeout. The refresh now skips it right after a status read that
got no reply, and when a poll or confirmed write saw 0x3005 within half a
refresh interval; a fresh poll config block feeds the value in."""
from __future__ import annotations

from custom_components.foxess_charger.transport import TransportError
from test_controller import VALIDITY, FakeIO, make, snapshot


class CountingIO(FakeIO):
    def __init__(self, clock, **kw) -> None:
        super().__init__(clock, **kw)
        self.validity_reads = 0
        self.fail_status = False

    async def read(self, address, count):
        if address == VALIDITY:
            self.validity_reads += 1
        if address == 0x1000 and self.fail_status:
            raise TransportError("no reply")
        return await super().read(address, count)


async def setup():
    c, io = await make(io=CountingIO(None))
    io.validity_reads = 0
    return c, io


async def refresh(c):
    return await c._run(c._op_refresh)


async def test_no_validity_read_after_a_status_read_with_no_reply():
    c, io = await setup()
    io.clock.now += 60
    io.fail_status = True
    await refresh(c)
    assert io.validity_reads == 0
    io.fail_status = False
    await refresh(c)
    assert io.validity_reads == 1


async def test_validity_read_skipped_within_half_an_interval_only():
    c, io = await setup()
    await refresh(c)                       # nothing stamped since setup? read
    first = io.validity_reads
    io.clock.now += 1
    await refresh(c)
    assert io.validity_reads == first      # seen 1 s ago: skipped
    io.clock.now += 0.5 * c._refresh_interval()
    await refresh(c)
    assert io.validity_reads == first + 1  # half an interval: read again


async def test_back_to_back_refreshes_read_validity_every_time():
    """The loop runs one interval apart; a faster status read on the next
    refresh must not make it look 'too recent' (Opus review, finding 1)."""
    c, io = await setup()
    for _ in range(4):
        io.clock.now += c._refresh_interval() - 0.1
        await refresh(c)
    assert io.validity_reads == 4


def _poll_snapshot(config_ok: bool, validity: int):
    async def read(io):
        snap = await snapshot(io)
        snap.update({"config_block_ok": config_ok, "time_validity": validity})
        return snap
    return read


async def test_fresh_poll_config_block_sets_validity_and_spares_the_read():
    c, io = await setup()
    io.clock.now += 120
    c._read_snapshot = _poll_snapshot(True, 30)
    c._wake.clear()
    await c.async_poll()
    assert c._validity == 30 and c._refresh_interval() == 10
    assert c._wake.is_set()                # loop wakes for the shorter interval
    io.validity_reads = 0
    await refresh(c)
    assert io.validity_reads == 0


async def test_failed_poll_config_block_is_ignored():
    c, io = await setup()
    before, stamped = c._validity, c._validity_at
    io.clock.now += 120
    c._read_snapshot = _poll_snapshot(False, 30)
    await c.async_poll()
    assert c._validity == before and c._validity_at == stamped
    io.validity_reads = 0
    await refresh(c)
    assert io.validity_reads == 1
