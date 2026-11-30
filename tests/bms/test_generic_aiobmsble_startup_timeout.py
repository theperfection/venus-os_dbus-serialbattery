# -*- coding: utf-8 -*-
"""Simulated startup timing tests for Generic_AioBmsBle (no Bluetooth hardware).

A fake scanner and a fake aiobmsble client replay phase durations. The default
profile is the one measured on a Humsienk battery (discovery 10.19 s, connection
11.40 s, device information 0.14 s, first reading 0.19 s), scaled down by SCALE
so the tests run in well under a second each.
"""

import asyncio
import logging
import os
import sys

import pytest

DRIVER_DIR = os.path.join(os.path.dirname(__file__), "..", "..", "dbus-serialbattery")
sys.path.insert(0, DRIVER_DIR)
sys.path.insert(1, os.path.join(DRIVER_DIR, "ext"))
sys.path.insert(2, os.path.join(DRIVER_DIR, "ext", "velib_python"))

import utils  # noqa: E402
import bms.generic_aiobmsble as generic  # noqa: E402
from bms.generic_aiobmsble import Generic_AioBmsBle  # noqa: E402

SCALE = 50.0
SYNTHETIC_ADDRESS = "00:00:00:00:00:00"
MEASURED = {"discovery": 10.19, "connection": 11.40, "device information": 0.14, "first reading": 0.19}
SAMPLE = {"voltage": 13.3, "current": 0.0, "battery_level": 80, "cell_count": 4, "cell_voltages": [3.325] * 4}


def s(seconds: float) -> float:
    """Scale real seconds to test seconds."""
    return seconds / SCALE


class FakeScanner:
    """Behaves like BleakScanner.find_device_by_address: None if not seen within timeout."""

    discovery_delay = s(MEASURED["discovery"])
    calls: list = []

    @classmethod
    async def find_device_by_address(cls, address, timeout=10.0):
        cls.calls.append(timeout)
        if cls.discovery_delay > timeout:
            await asyncio.sleep(timeout)
            return None
        await asyncio.sleep(cls.discovery_delay)
        return object()


class FakeBms:
    connect_delay = s(MEASURED["connection"])
    info_delay = s(MEASURED["device information"])
    update_delay = s(MEASURED["first reading"])

    def __init__(self, ble_device):
        self.connected = False

    async def connect(self):
        await asyncio.sleep(self.connect_delay)
        self.connected = True

    async def device_info(self):
        await asyncio.sleep(self.info_delay)
        return {"hw_version": "synthetic"}

    async def async_update(self):
        await asyncio.sleep(self.update_delay)
        return dict(SAMPLE)

    async def disconnect(self):
        self.connected = False


@pytest.fixture
def make_battery(monkeypatch):
    FakeScanner.calls = []
    monkeypatch.setattr(generic, "BleakScanner", FakeScanner)
    created = []

    def factory(discovery=10, connect=0, startup=10):
        battery = Generic_AioBmsBle("humsienk_bms", None, SYNTHETIC_ADDRESS)
        battery.AIOBMSBLE_CLASS = FakeBms
        battery.BATTERYTYPE = "Synthetic BMS"
        battery._discovery_timeout = s(discovery)
        battery._connect_timeout = s(connect)
        battery._startup_timeout = s(startup)
        battery._run_timeout = s(10)
        created.append(battery)
        return battery

    yield factory
    for battery in created:
        battery.disconnect()


def test_defaults_keep_previous_behaviour():
    # bleak's own find_device_by_address default is 10 s, and the whole first connection had 10 s
    assert utils.AIOBMSBLE_DISCOVERY_TIMEOUT == 10
    assert utils.AIOBMSBLE_CONNECT_TIMEOUT == 0
    assert utils.AIOBMSBLE_STARTUP_TIMEOUT == 10


def test_measured_profile_fails_with_default_timeouts(make_battery, caplog):
    battery = make_battery()
    with caplog.at_level(logging.INFO):
        assert not battery.test_connection()
    # discovery (10.19 s) needs longer than both 10 s limits; whichever fires first, the log names discovery
    assert "discovery (not completed)" in caplog.text or "phase 'discovery'" in caplog.text
    assert FakeScanner.calls == [pytest.approx(s(10))]


def test_measured_profile_starts_with_raised_timeouts(make_battery, caplog):
    battery = make_battery(discovery=25, startup=45)
    with caplog.at_level(logging.INFO):
        assert battery.test_connection()
    assert battery.voltage == pytest.approx(13.3)
    assert "startup phases: discovery" in caplog.text
    for phase in MEASURED:
        assert phase in caplog.text


def test_startup_budget_names_the_running_phase(make_battery, caplog):
    # discovery fits, but the whole budget ends during the connection
    battery = make_battery(discovery=25, startup=15)
    with caplog.at_level(logging.INFO):
        assert not battery.test_connection()
    assert "did not complete within AIOBMSBLE_STARTUP_TIMEOUT" in caplog.text
    assert "phase 'connection'" in caplog.text
    assert "completed: discovery" in caplog.text


def test_separate_connect_timeout_limits_only_the_connection(make_battery, caplog):
    battery = make_battery(discovery=25, connect=5, startup=45)
    with caplog.at_level(logging.INFO):
        assert not battery.test_connection()
    assert "Failed to update BMS during connection: TimeoutError" in caplog.text
    assert "did not complete within" not in caplog.text


def test_connect_timeout_large_enough_allows_startup(make_battery):
    battery = make_battery(discovery=25, connect=15, startup=45)
    assert battery.test_connection()


def test_fast_battery_is_unaffected_by_raised_timeouts(make_battery, monkeypatch):
    monkeypatch.setattr(FakeScanner, "discovery_delay", s(1))
    monkeypatch.setattr(FakeBms, "connect_delay", s(1))
    battery = make_battery(discovery=25, startup=45)
    assert battery.test_connection()


def test_reconnect_search_stays_within_poll_budget(make_battery):
    battery = make_battery(discovery=25, startup=45)
    assert battery.test_connection()
    FakeScanner.calls = []
    # lost client: refresh_data must search again, but never longer than one poll may block
    battery._aiobmsble = None
    battery.refresh_data()
    assert FakeScanner.calls == [pytest.approx(s(10))]
