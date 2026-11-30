# -*- coding: utf-8 -*-
"""Communication loss on D-Bus: live diagnostics become unknown, static BMS thresholds stay published."""

import json
import os
import shutil
import subprocess
import sys

import pytest

REPLAY = os.path.join(os.path.dirname(__file__), "dbus_replay_communication_loss.py")


def _replay(mode):
    if shutil.which("dbus-run-session") is None:
        pytest.skip("dbus-run-session not available")
    # conftest.py replaces dbus and gi with stubs in this process: probe the real modules in a child
    probe = subprocess.run([sys.executable, "-c", "import dbus, gi, dbus.mainloop.glib, dbus_fast"], capture_output=True)
    if probe.returncode != 0:
        pytest.skip("real dbus-python/PyGObject/dbus-fast not available")
    proc = subprocess.run(["dbus-run-session", "--", sys.executable, "-B", REPLAY, mode], capture_output=True, text=True, timeout=90)
    assert proc.returncode == 0, proc.stderr[-2000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


THRESHOLDS = {
    "/Diagnostics/Bms/Limits/ChargeHighTemperature/Trip": 55.0,
    "/Diagnostics/Bms/Limits/ChargeHighTemperature/Release": 50.0,
}


def test_connected_publishes_live_telemetry_and_thresholds():
    values = _replay("connected")
    assert values["/Dc/0/Voltage"] == 13.3
    assert values["/Alarms/HighChargeTemperature"] == 2
    assert values["/Alarms/HighInternalTemperature"] == 1
    assert values["/Alarms/LowTemperature"] == 0
    assert values["/Diagnostics/Current/Measured"] == -2.0
    assert values["/Diagnostics/Current/LimitedByMosfet"] == 1
    assert values["/Diagnostics/Bms/Mosfet/Charge"] == 1
    assert values["/Diagnostics/Bms/Mosfet/Discharge"] == 0
    assert values["/Diagnostics/Bms/ProblemCode"] == (1 << 1) | (1 << 29) | (1 << 22)
    assert "Charge over-temperature protection" in values["/Diagnostics/Bms/Protection/Active"]
    assert values["/Diagnostics/Bms/Status/DischargingStopped"] == 1
    assert values["/Diagnostics/Bms/Temperature/Ambient"] == 18.0
    for path, value in THRESHOLDS.items():
        assert values[path] == value
    # monitor-only: no charge control limit on the standard path
    assert values["/Info/MaxChargeCurrent"] is None


def test_lost_connection_invalidates_live_telemetry_but_keeps_thresholds():
    values = _replay("lost")
    live = [path for path in values if path not in THRESHOLDS and path != "/Info/MaxChargeCurrent"]
    assert all(values[path] is None for path in live), {path: values[path] for path in live if values[path] is not None}
    for path, value in THRESHOLDS.items():
        assert values[path] == value
    assert values["/Info/MaxChargeCurrent"] is None
