"""A mid-frame socket timeout is a short read, not a connection error (#6).

It must also arm the read backoff, so a merely slow charger is not re-dialled
every ~5 s for the whole outage.
"""
from __future__ import annotations

from unittest.mock import patch

import pytest

from custom_components.foxess_charger import modbus_client as mc
from custom_components.foxess_charger.modbus_client import (
    FoxESSModbusClient,
    ModbusNoResponse,
)

HOST, PORT, SLAVE_ID = "192.0.2.10", 502, 1


class StallSocket:
    """Delivers `partial` bytes of a reply, then stalls until the deadline."""

    def __init__(self, partial: bytes) -> None:
        self.partial = partial
        self.sent: list[bytes] = []

    def settimeout(self, _t):
        pass

    def sendall(self, data):
        self.sent.append(data)

    def close(self):
        pass

    def recv(self, n):
        if self.partial:
            chunk, self.partial = self.partial, b""
            return chunk
        raise TimeoutError("timed out")


def test_midframe_timeout_counts_short_read_and_arms_backoff(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(mc.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(mc, "READ_BACKOFF_AFTER", 0.0)
    client = FoxESSModbusClient(HOST, PORT, SLAVE_ID)
    sock = StallSocket(b"\x00\x00\x01")     # 3 of the 7 MBAP header bytes
    with patch("socket.create_connection", return_value=sock):
        with pytest.raises(ModbusNoResponse):
            client.read_registers_strict(0x1000, 1)
    assert client.short_reads == 1
    assert client.connection_errors == 0
    assert sock.sent, "the request was sent"
    assert client._backoff_until == now[0] + 5
