"""Read backoff after link loss (issue #6, v3.2.3).

Reads back off 5, 10, 20, 40, 60 s after a connect failure or a silent socket
reset; writes always dial; the first valid reply ends the backoff.
"""
from __future__ import annotations

from unittest.mock import patch

import pytest

from custom_components.foxess_charger import modbus_client as mc
from custom_components.foxess_charger.modbus_client import (
    FC_WRITE_MULTIPLE,
    FoxESSModbusClient,
    ModbusNoResponse,
)
from tests.test_modbus_client import (
    HOST, PORT, SLAVE_ID, FakeSocket, build_frame, fc03_response_pdu,
)


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(mc.time, "monotonic", c)
    monkeypatch.setattr(mc, "READ_BACKOFF_AFTER", 0.0)
    return c


def test_short_outage_never_backs_off(clock, monkeypatch):
    """A dropout shorter than READ_BACKOFF_AFTER keeps reading every attempt,
    so the link coming back is seen before the 20 s telemetry grace ends."""
    monkeypatch.setattr(mc, "READ_BACKOFF_AFTER", 30.0)
    client = FoxESSModbusClient(HOST, PORT, SLAVE_ID)
    calls: list[int] = []
    with patch("socket.create_connection", side_effect=_refuse(calls)):
        for _ in range(5):                 # 0..20 s of failures, 5 s apart
            client.read_registers(0x1000, 1)
            assert client._backoff_until is None
            clock.t += 5
        assert len(calls) == 5
        clock.t += 10                      # now 35 s down
        client.read_registers(0x1000, 1)
        assert client._backoff_until == clock.t + 5


def _refuse(calls):
    def connect(*_a, **_k):
        calls.append(1)
        raise TimeoutError("timed out")
    return connect


def test_reads_back_off_after_connect_failures_and_cap_at_60s(clock):
    client = FoxESSModbusClient(HOST, PORT, SLAVE_ID)
    calls: list[int] = []
    with patch("socket.create_connection", side_effect=_refuse(calls)):
        gaps = []
        for _ in range(7):
            client.read_registers(0x1000, 1)   # dials, fails
            start = clock.t
            # Inside the window: no dial, nothing counted.
            before = (len(calls), client.connection_errors)
            with pytest.raises(ModbusNoResponse) as ei:
                client.read_registers_strict(0x1000, 1)
            assert ei.value.request_sent is False
            assert (len(calls), client.connection_errors) == before
            gaps.append(client._backoff_until - start)
            clock.t = client._backoff_until
    assert gaps == [5, 10, 20, 40, 60, 60, 60]


def test_write_dials_during_backoff_and_ends_it(clock):
    client = FoxESSModbusClient(HOST, PORT, SLAVE_ID)
    calls: list[int] = []
    with patch("socket.create_connection", side_effect=_refuse(calls)):
        client.read_registers(0x1000, 1)
    assert client._backoff_until is not None
    echo = bytes([FC_WRITE_MULTIPLE]) + (0x3002).to_bytes(2, "big") + (1).to_bytes(2, "big")
    sock = FakeSocket([
        build_frame(tid=2, unit_id=SLAVE_ID, pdu=echo),
        build_frame(tid=3, unit_id=SLAVE_ID, pdu=fc03_response_pdu([0])),
    ])
    with patch("socket.create_connection", return_value=sock):
        client.write_register_strict(0x3002, 0)          # protective zero: not delayed
        assert client._backoff_until is None
        assert client.read_registers(0x3002, 1) == [0]  # reads resume at once


def test_silent_socket_reset_starts_backoff(clock):
    client = FoxESSModbusClient(HOST, PORT, SLAVE_ID)
    socks = []

    def connect(*_a, **_k):
        s = FakeSocket([])
        s.recv = lambda n: (_ for _ in ()).throw(TimeoutError("timed out"))
        socks.append(s)
        return s

    with patch("socket.create_connection", side_effect=connect):
        for _ in range(mc.MAX_SILENT_TIMEOUTS - 1):
            client.read_registers(0x1000, 1)
            assert client._backoff_until is None     # socket kept: no backoff yet
        client.read_registers(0x1000, 1)             # third silent timeout resets
        assert client._backoff_until == clock.t + 5
        with pytest.raises(ModbusNoResponse):
            client.read_registers_strict(0x1000, 1)
    assert len(socks) == 1


def test_healthy_link_never_backs_off(clock):
    client = FoxESSModbusClient(HOST, PORT, SLAVE_ID)
    sock = FakeSocket([build_frame(tid=i, unit_id=SLAVE_ID, pdu=fc03_response_pdu([i]))
                       for i in range(1, 6)])
    with patch("socket.create_connection", return_value=sock):
        assert [client.read_registers(0x1000, 1) for _ in range(5)] == [[1], [2], [3], [4], [5]]
    assert client._backoff_until is None
