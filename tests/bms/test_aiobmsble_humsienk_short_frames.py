# -*- coding: utf-8 -*-
"""Regression tests for the vendored aiobmsble Humsienk plugin: short frames must not decode the checksum.

The Humsienk field positions are frame offsets. Before the fix, a valid reply that is shorter than
documented let fields that are not present read the trailing 16 bit checksum as data, e.g. the MOSFET
flags of a short 0x20 frame. All frames are synthetic and follow the public layout documented in
aiobmsble (docs/humsienk_bms.md); they contain no data recorded from a real device.
"""

import asyncio
import importlib
import importlib.util
import os
import sys

import pytest

DRIVER_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "dbus-serialbattery")
EXT_DIR = os.path.join(DRIVER_DIR, "ext")
sys.path.insert(1, EXT_DIR)

pytestmark = pytest.mark.skipif(importlib.util.find_spec("dbus_fast") is None, reason="dbus-fast not installed")

ADDRESS = "00:00:00:00:00:00"
HEAD_LEN = 3  # 0xAA, type, length
STATUS_LEN = 15  # documented 0x20 data length
INFO_LEN = 26  # documented 0x21 data length


def _basebms():
    return importlib.import_module("aiobmsble.basebms")


def _frame(msg_type: int, payload: bytes) -> bytes:
    body = bytes([msg_type, len(payload)]) + payload
    return b"\xaa" + body + _basebms().crc_sum(body, 2).to_bytes(2, "little")


def _status_payload() -> bytes:
    """All status bits clear, no cell balancing or disconnected cell."""
    return bytes(STATUS_LEN)


def _info_payload() -> bytes:
    payload = bytearray(INFO_LEN)
    payload[0:4] = (13300).to_bytes(4, "little")
    payload[8] = 80
    payload[20:26] = bytes([20, 21, 22, 23, 30, 15])  # four cell probes, MOSFET, ambient
    return bytes(payload)


def _cells_payload(cells: int = 4) -> bytes:
    """Documented 0x22 data: 24 cells of 2 bytes, unused cells 0."""
    return b"".join((3300 + idx).to_bytes(2, "little") for idx in range(cells)).ljust(48, b"\x00")


def _update(frames: dict) -> dict:
    """Run the plugin's update with the given replies (no Bluetooth)."""
    from bleak.backends.device import BLEDevice

    device = BLEDevice(ADDRESS, "synthetic", {"path": "/org/bluez/hci0/dev_00_00_00_00_00_00", "props": {}})
    bms = importlib.import_module("aiobmsble.bms.humsienk_bms").BMS(device)

    async def fake_await_msg(self, data, char=None, wait_for_notify=True, max_size=0):
        self._notification_handler(None, bytearray(frames[data[1]]))

    base = _basebms().BaseBMS
    original = base._await_msg
    base._await_msg = fake_await_msg
    try:
        return asyncio.run(bms._async_update())
    finally:
        base._await_msg = original


def _replies(status: bytes = None, info: bytes = None, cells: bytes = None) -> dict:
    return {
        0x20: _frame(0x20, _status_payload() if status is None else status),
        0x21: _frame(0x21, _info_payload() if info is None else info),
        0x22: _frame(0x22, _cells_payload() if cells is None else cells),
    }


# status field: first frame offset after the field (= data length needed + header)
STATUS_FIELDS = {"chrg_mosfet": 8, "heater": 9, "dischrg_mosfet": 10, "problem_code": 11, "balancer": 14}


@pytest.mark.parametrize("data_len", range(STATUS_LEN + 1))
def test_short_status_frame_never_decodes_the_checksum(data_len):
    # data bytes 0xFF..: every field that is present reads as set, every missing field must be absent
    status = bytes([0xFF]) * data_len
    replies = _replies(status=status)
    result = _update(replies)

    for key, end in STATUS_FIELDS.items():
        present = HEAD_LEN + data_len >= end
        assert (key in result) is present, (key, data_len)


@pytest.mark.parametrize("key,data_len,offset", [("chrg_mosfet", 4, 7), ("dischrg_mosfet", 6, 9)])
def test_short_status_frame_with_checksum_that_looks_like_fet_on(key, data_len, offset):
    """The checksum low byte sits where the FET flag is documented and has the FET bit (0x80) set."""
    for value in range(0x80):  # data bytes with the high bit clear
        status = bytes([value]) * data_len
        frame = _frame(0x20, status)
        if frame[offset] & 0x80:
            break
    assert len(frame) == HEAD_LEN + data_len + 2 and offset == len(frame) - 2 and frame[offset] & 0x80

    result = _update(_replies(status=status))
    assert key not in result


@pytest.mark.parametrize("data_len", [11, 12, 13])
def test_short_status_frame_reports_no_disconnected_cell_from_the_checksum(data_len):
    status = bytes(data_len)
    frame = _frame(0x20, status)
    assert any(frame[14:17])  # only checksum bytes lie there

    result = _update(_replies(status=status))
    assert "problem" not in result


def test_short_info_frame_does_not_read_the_checksum_as_temperature():
    info = _info_payload()[:-2]  # MOSFET and ambient probe missing
    result = _update(_replies(info=info))
    assert [float(t) for t in result["temp_values"]] == [20.0, 21.0, 22.0, 23.0]


def test_short_cell_frame_does_not_read_the_checksum_as_cell_voltage():
    cells = _cells_payload(4)[:7]  # fourth cell incomplete, the checksum follows
    result = _update(_replies(cells=cells))
    assert result["cell_voltages"] == [3.3, 3.301, 3.302]


def test_complete_frames_decode_unchanged():
    status = bytearray(_status_payload())
    status[4:8] = ((1 << 7) | (1 << 15) | (1 << 23) | (1 << 1)).to_bytes(4, "little")
    status[8:11] = (0b101).to_bytes(3, "little")
    status[11:14] = (0b10).to_bytes(3, "little")
    result = _update(_replies(status=bytes(status)))

    assert result["chrg_mosfet"] is True
    assert result["heater"] is True
    assert result["dischrg_mosfet"] is True
    assert result["problem_code"] == 1 << 1
    assert result["balancer"] == 0b101
    assert result["problem"] is True  # disconnected cell 2
    assert result["voltage"] == pytest.approx(13.3)
    assert [float(t) for t in result["temp_values"]] == [20.0, 21.0, 22.0, 23.0, 30.0, 15.0]
    assert result["cell_voltages"] == [3.3, 3.301, 3.302, 3.303]
