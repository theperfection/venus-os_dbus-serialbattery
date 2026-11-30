# -*- coding: utf-8 -*-
"""Regression tests for the vendored aiobmsble library and Generic_AioBmsBle.

All frames below are synthetic. They follow the public Humsienk frame layout
documented in aiobmsble (https://github.com/patman15/aiobmsble/pull/262) and
contain no data recorded from a real device.
"""

import asyncio
import importlib
import importlib.util
import os
import pkgutil
import sys

import pytest

DRIVER_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "dbus-serialbattery")
EXT_DIR = os.path.join(DRIVER_DIR, "ext")
sys.path.insert(0, DRIVER_DIR)
sys.path.insert(1, EXT_DIR)
sys.path.insert(2, os.path.join(EXT_DIR, "velib_python"))

import aiobmsble.bms  # noqa: E402
from aiobmsble import TempSensor  # noqa: E402
from bleak.backends.device import BLEDevice  # noqa: E402

from bms.generic_aiobmsble import Generic_AioBmsBle, aiobmsble_type_name  # noqa: E402

SYNTHETIC_ADDRESS = "00:00:00:00:00:00"
ALL_BMS_MODULES = sorted(m.name for m in pkgutil.iter_modules(aiobmsble.bms.__path__) if m.name.endswith("_bms"))

# The BMS plugins import the bundled bleak-retry-connector, which needs dbus-fast. Venus OS ships it;
# a plain test environment (e.g. only pytest and pyserial) may not, so these tests are skipped there.
needs_ble_stack = pytest.mark.skipif(importlib.util.find_spec("dbus_fast") is None, reason="dbus-fast not installed")


def _basebms():
    return importlib.import_module("aiobmsble.basebms")


def _frame(msg_type: int, payload: bytes) -> bytearray:
    """Assemble a Humsienk reply frame: 0xAA, type, length, payload, 16 bit sum."""
    body = bytes([msg_type, len(payload)]) + payload
    return bytearray(b"\xaa" + body + _basebms().crc_sum(body, 2).to_bytes(2, "little"))


def _status_frame(heater: bool, balance_bitmap: int) -> bytearray:
    """0x20 status frame; frame offsets 7-10 hold the u32 operation status, 11-13 the balance bitmap."""
    payload = bytearray(20)
    payload[7 - 3] = 0x80  # charge FET on (bit 7)
    payload[8 - 3] = 0x80 if heater else 0x00  # bit 15: heater switch, not balancing
    payload[9 - 3] = 0x80  # discharge FET on (bit 23)
    payload[11 - 3 : 14 - 3] = balance_bitmap.to_bytes(3, "little")
    return _frame(0x20, bytes(payload))


def _measurement_frame() -> bytearray:
    payload = bytearray(30)
    payload[0:4] = (13300).to_bytes(4, "little")  # frame offset 3: 13.3 V
    payload[4:8] = (-1500).to_bytes(4, "little", signed=True)  # offset 7: -1.5 A
    payload[8] = 80  # SoC
    payload[9] = 99  # SoH
    payload[10:14] = (80000).to_bytes(4, "little")  # remaining 80 Ah
    payload[14:18] = (100000).to_bytes(4, "little")  # design 100 Ah
    payload[18:20] = (12).to_bytes(2, "little")  # cycles
    payload[20:26] = bytes([60, 61, 62, 63, 70, 55])  # four cell probes, MOSFET, ambient
    return _frame(0x21, bytes(payload))


def _cell_frame() -> bytearray:
    payload = bytearray(48)
    for idx in range(4):
        payload[idx * 2 : idx * 2 + 2] = (3325).to_bytes(2, "little")
    return _frame(0x22, bytes(payload))


def _make_battery(module_name: str) -> Generic_AioBmsBle:
    battery = Generic_AioBmsBle(module_name, None, SYNTHETIC_ADDRESS)
    # never start the background event loop: these tests use no Bluetooth
    battery.disconnect = lambda: None
    return battery


def _humsienk_update(status: bytearray) -> dict:
    frames = {0x20: status, 0x21: _measurement_frame(), 0x22: _cell_frame()}
    device = BLEDevice(SYNTHETIC_ADDRESS, "synthetic", {"path": "/org/bluez/hci0/dev_00_00_00_00_00_00", "props": {}})
    bms = importlib.import_module("aiobmsble.bms.humsienk_bms").BMS(device)

    async def fake_await_msg(self, data, char=None, wait_for_notify=True, max_size=0):
        self._notification_handler(None, frames[data[1]])

    base_bms = _basebms().BaseBMS
    original = base_bms._await_msg
    base_bms._await_msg = fake_await_msg
    try:
        return asyncio.run(bms._async_update())
    finally:
        base_bms._await_msg = original


@pytest.mark.parametrize(
    "info,expected",
    [
        ({"manufacturer": "Humsienk", "model": "BMC"}, "Humsienk BMC"),  # aiobmsble >= 0.30.0
        ({"default_manufacturer": "Humsienk", "default_model": "BMC"}, "Humsienk BMC"),  # aiobmsble < 0.30.0
        ({}, "Unknown BMS"),
    ],
)
def test_type_name_accepts_both_info_generations(info, expected):
    assert aiobmsble_type_name(info) == expected


@needs_ble_stack
@pytest.mark.parametrize("module_name", ALL_BMS_MODULES)
def test_every_vendored_bms_plugin_initialises(module_name):
    battery = _make_battery(module_name)
    assert battery.AIOBMSBLE_CLASS is not None
    assert battery.BATTERYTYPE != "Unknown aiobmsble BMS"
    assert "Unknown" not in battery.BATTERYTYPE


def test_vendored_aiobmsble_is_loaded_from_ext():
    assert os.path.realpath(aiobmsble.__file__).startswith(os.path.realpath(EXT_DIR))


@needs_ble_stack
def test_humsienk_status_bit15_is_heater_not_balancer():
    result = _humsienk_update(_status_frame(heater=True, balance_bitmap=0))
    assert result["heater"] is True
    assert not result["balancer"]
    assert result["chrg_mosfet"] is True
    assert result["dischrg_mosfet"] is True


@needs_ble_stack
def test_humsienk_balancer_comes_from_cell_bitmap():
    result = _humsienk_update(_status_frame(heater=False, balance_bitmap=0b101))
    assert result["heater"] is False
    assert result["balancer"] == 0b101


@needs_ble_stack
def test_humsienk_temperature_probes_are_classified():
    result = _humsienk_update(_status_frame(heater=False, balance_bitmap=0))
    types = [sensor.type for sensor in result["temp_values"]]
    assert types == [TempSensor.T.CELL] * 4 + [TempSensor.T.MOSFET, TempSensor.T.AMBIENT]


@needs_ble_stack
def test_generic_maps_heater_and_mosfet_temperature():
    battery = _make_battery("humsienk_bms")
    sample = _humsienk_update(_status_frame(heater=True, balance_bitmap=0))
    sample["cell_count"] = 4
    battery.aiobmsble_data = sample
    battery._run_coro = lambda *args, **kwargs: True  # no Bluetooth: the sample above is the BMS reply
    assert battery.get_settings()
    assert battery.refresh_data()

    assert battery.heating == 1
    assert not any(cell.balance for cell in battery.cells)
    mosfet = next(float(s) for s in sample["temp_values"] if s.type == TempSensor.T.MOSFET)
    assert battery.temperature_mos == mosfet
    assert battery.voltage == pytest.approx(13.3)
    assert battery.current == pytest.approx(-1.5)
