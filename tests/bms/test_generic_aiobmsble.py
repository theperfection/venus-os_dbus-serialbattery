# -*- coding: utf-8 -*-
"""Regression tests for the vendored aiobmsble library and Generic_AioBmsBle."""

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

from bms.generic_aiobmsble import Generic_AioBmsBle, aiobmsble_type_name  # noqa: E402

SYNTHETIC_ADDRESS = "00:00:00:00:00:00"
ALL_BMS_MODULES = sorted(m.name for m in pkgutil.iter_modules(aiobmsble.bms.__path__) if m.name.endswith("_bms"))

# The BMS plugins import the bundled bleak-retry-connector, which needs dbus-fast. Venus OS ships it;
# a plain test environment (e.g. only pytest and pyserial) may not, so these tests are skipped there.
needs_ble_stack = pytest.mark.skipif(importlib.util.find_spec("dbus_fast") is None, reason="dbus-fast not installed")


def _make_battery(module_name: str) -> Generic_AioBmsBle:
    battery = Generic_AioBmsBle(module_name, None, SYNTHETIC_ADDRESS)
    # never start the background event loop: these tests use no Bluetooth
    battery.disconnect = lambda: None
    return battery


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
