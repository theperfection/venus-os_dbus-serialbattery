# -*- coding: utf-8 -*-
"""Tests for PUBLISH_CHARGE_CONTROL_LIMITS (monitor-only mode)."""

import json
import os
import shutil
import subprocess
import sys

import pytest

import utils
from dbushelper import CHARGE_CONTROL_LIMIT_PATHS, MONITOR_ONLY_LIMITS_PREFIX, charge_control_limit_path

REPLAY = os.path.join(os.path.dirname(__file__), "dbus_replay_charge_control_limits.py")


def test_default_config_publishes_the_standard_paths():
    assert utils.PUBLISH_CHARGE_CONTROL_LIMITS is True
    for path in CHARGE_CONTROL_LIMIT_PATHS:
        assert charge_control_limit_path(path) == path


@pytest.mark.parametrize(
    "path,expected",
    [
        ("/Info/BatteryLowVoltage", "/Diagnostics/Calculated/BatteryLowVoltage"),
        ("/Info/MaxChargeVoltage", "/Diagnostics/Calculated/MaxChargeVoltage"),
        ("/Info/MaxChargeCellVoltage", "/Diagnostics/Calculated/MaxChargeCellVoltage"),
        ("/Info/MaxChargeCurrent", "/Diagnostics/Calculated/MaxChargeCurrent"),
        ("/Info/MaxDischargeCurrent", "/Diagnostics/Calculated/MaxDischargeCurrent"),
    ],
)
def test_monitor_only_moves_every_limit(path, expected):
    assert charge_control_limit_path(path, publish=False) == expected
    assert charge_control_limit_path(path, publish=True) == path


@pytest.mark.parametrize("path", ["/Info/ChargeMode", "/Info/ChargeLimitation", "/Io/AllowToCharge", "/Soc", "/Dc/0/Voltage"])
def test_monitor_only_leaves_other_paths_alone(path):
    assert charge_control_limit_path(path, publish=False) == path


def test_monitor_only_prefix_is_outside_info():
    assert not MONITOR_ONLY_LIMITS_PREFIX.startswith("/Info")


@pytest.mark.parametrize(
    "raw,expected,error",
    [
        (None, True, False),  # option missing, e.g. an old config.default.ini: keep standard behaviour
        ("", True, False),
        ("True", True, False),
        ("true", True, False),
        (" False ", False, False),
        ("false", False, False),
        ("no", True, True),  # invalid: keep publishing, report a config error
        ("0", True, True),
    ],
)
def test_option_parsing_is_fail_safe(raw, expected, error, monkeypatch):
    errors = []
    monkeypatch.setattr(utils, "errors_in_config", errors)
    assert utils.parse_publish_charge_control_limits(raw) is expected
    assert bool(errors) is error


def _replay(mode):
    if shutil.which("dbus-run-session") is None:
        pytest.skip("dbus-run-session not available")
    # conftest.py replaces dbus and gi with stubs in this process: probe the real modules in a child
    probe = subprocess.run([sys.executable, "-c", "import dbus, gi, dbus.mainloop.glib"], capture_output=True)
    if probe.returncode != 0:
        pytest.skip("real dbus-python/PyGObject not available")
    proc = subprocess.run(
        ["dbus-run-session", "--", sys.executable, "-B", REPLAY, mode],
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_dbus_replay_publish_keeps_upstream_behaviour():
    result = _replay("publish")
    assert result["info"]["/Info/MaxChargeCurrent"] == 50.0
    assert result["info"]["/Info/MaxChargeVoltage"] == 13.8
    assert result["is_bms"] is True
    # DVCC off: SystemCalc's legacy path would write NetworkMode 9 (bit 3: remote BMS control)
    assert result["legacy_network_mode"] == 9
    assert all(value is None for path, value in result["diagnostics"].items() if path.startswith("/Diagnostics/Calculated"))
    _assert_monitoring(result)


def test_dbus_replay_monitor_only_publishes_no_control_limit():
    result = _replay("monitor-only")
    assert all(value is None for value in result["info"].values())
    assert result["diagnostics"]["/Info/MaxChargeCellVoltage"] is None
    assert result["is_bms"] is False
    assert result["seen_max_charge_voltage"] is False
    assert result["legacy_network_mode"] is None
    assert result["diagnostics"]["/Diagnostics/Calculated/MaxChargeCurrent"] == 50.0
    assert result["diagnostics"]["/Diagnostics/Calculated/MaxDischargeCurrent"] == 60.0
    assert result["diagnostics"]["/Diagnostics/Calculated/MaxChargeVoltage"] == 13.8
    assert result["diagnostics"]["/Diagnostics/Calculated/BatteryLowVoltage"] == 12.0
    # monitoring values are still there
    assert result["soc"] == 80
    assert result["voltage"] == 13.2
    _assert_monitoring(result)


def _assert_monitoring(result):
    """The read-only monitoring paths are the same in both modes and add no charge control path."""
    monitoring = result["monitoring"]
    # physical measurement kept, the standard path carries the FET clamped value as before
    assert monitoring["/Diagnostics/Current/Measured"] == -2.0
    assert monitoring["/Diagnostics/Current/LimitedByMosfet"] == 1
    assert result["dc_current"] == 0.0
    assert monitoring["/Diagnostics/Bms/Mosfet/Discharge"] == 0
    assert monitoring["/Diagnostics/Bms/Limits/ChargeHighTemperature/Trip"] == 55.0
    assert monitoring["/Diagnostics/Bms/Temperature/Ambient"] == 18.5
    assert monitoring["/Io/AllowToDischarge"] == 0
