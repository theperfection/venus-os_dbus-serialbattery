# -*- coding: utf-8 -*-
"""Isolated D-Bus replay: communication loss of an aiobmsble Humsienk battery (no hardware, private bus only).

Run inside a private session bus, e.g.:
    dbus-run-session -- python tests/dbus_replay_communication_loss.py <connected|lost>

A child process runs the real Generic_AioBmsBle driver (no Bluetooth: the aiobmsble reply is a synthetic
sample) with the real DbusHelper in monitor-only mode (PUBLISH_CHARGE_CONTROL_LIMITS = False):
  - connected: one successful poll through DbusHelper.publish_battery()
  - lost: a successful poll, then a poll that fails after the battery did not respond for 20 s,
    so DbusHelper resets the values (Battery.init_values) as on a real communication loss
The parent reads the published values with velib's DbusMonitor and prints one JSON line.
"""

import json
import os
import subprocess
import sys
import time
import types

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
DRIVER_DIR = os.path.join(TESTS_DIR, "..", "dbus-serialbattery")
sys.path.insert(0, DRIVER_DIR)
sys.path.insert(1, os.path.join(DRIVER_DIR, "ext"))
sys.path.insert(2, os.path.join(DRIVER_DIR, "ext", "velib_python"))

SERVICE = "com.victronenergy.battery.humsienk_bms"
PATHS = [
    "/Dc/0/Voltage",
    "/Info/MaxChargeCurrent",
    "/Alarms/HighChargeTemperature",
    "/Alarms/HighInternalTemperature",
    "/Alarms/LowTemperature",
    "/Diagnostics/Current/Measured",
    "/Diagnostics/Current/LimitedByMosfet",
    "/Diagnostics/Bms/Mosfet/Charge",
    "/Diagnostics/Bms/Mosfet/Discharge",
    "/Diagnostics/Bms/ProblemCode",
    "/Diagnostics/Bms/Protection/Active",
    "/Diagnostics/Bms/Status/DischargingStopped",
    "/Diagnostics/Bms/Temperature/Ambient",
    "/Diagnostics/Bms/Limits/ChargeHighTemperature/Trip",
    "/Diagnostics/Bms/Limits/ChargeHighTemperature/Release",
]


def run_driver(lose_connection: bool) -> None:
    from dbus.mainloop.glib import DBusGMainLoop
    from gi.repository import GLib

    DBusGMainLoop(set_as_default=True)
    sys.modules.setdefault("requests", types.ModuleType("requests"))
    import utils
    import dbushelper
    from aiobmsble import Limit, TempSensor, Threshold
    from bms.generic_aiobmsble import Generic_AioBmsBle

    utils.PUBLISH_CHARGE_CONTROL_LIMITS = False
    utils.PUBLISH_CONFIG_VALUES = False
    utils.TELEMETRY = False

    # charge over-temperature protection (bit 1), MOS over-temperature warning (bit 29), discharging stopped (bit 22)
    problem_code = (1 << 1) | (1 << 29) | (1 << 22)
    sample = {
        "voltage": 13.3,
        "current": -2.0,
        "battery_level": 80,
        "design_capacity": 100,
        "cell_count": 4,
        "cell_voltages": [3.325] * 4,
        "chrg_mosfet": True,
        "dischrg_mosfet": False,
        "problem_code": problem_code,
        "temp_values": [TempSensor(20.0, TempSensor.T.CELL)] * 4 + [TempSensor(30.0, TempSensor.T.MOSFET), TempSensor(18.0, TempSensor.T.AMBIENT)],
    }

    battery = Generic_AioBmsBle("humsienk_bms", None, "00:00:00:00:00:00")
    battery.disconnect = lambda: None  # no Bluetooth
    battery._run_coro = lambda *args, **kwargs: True  # the sample above is the BMS reply
    battery.aiobmsble_data = sample
    assert battery.get_settings()
    battery.aiobmsble_limits = {Limit.CHARGE_OTP: Threshold(trip=55.0, release=50.0)}
    battery._publish_limits()
    battery.online = True

    helper = dbushelper.DbusHelper(battery)
    helper.settings = {"CustomName": "Synthetic"}
    helper.setup_instance = lambda: True
    helper.save_current_battery_state = lambda: True
    helper.telemetry_upload = lambda: None
    helper.last_seen_saved_last_time = int(time.time())
    assert helper.setup_vedbus()

    loop = types.SimpleNamespace(quit=lambda: None)
    helper.publish_battery(loop)  # successful poll

    if lose_connection:
        # the BMS does not answer any more and the cached sample is too old
        battery._run_coro = lambda *args, **kwargs: False
        battery._last_successful_update = time.monotonic() - 100
        # the first failed poll was 20 s ago (offline after 10 s)
        helper.error.update({"count": 1, "timestamp_first": int(time.time()) - 20, "timestamp_last": int(time.time()) - 19})
        helper.publish_battery(loop)
        assert battery.online is False

    print("READY", flush=True)
    GLib.timeout_add(20000, lambda: sys.exit(0))
    GLib.MainLoop().run()


def run_monitor() -> dict:
    from dbus.mainloop.glib import DBusGMainLoop

    DBusGMainLoop(set_as_default=True)
    from dbusmonitor import DbusMonitor

    monitor = DbusMonitor({"com.victronenergy.battery": {p: {} for p in PATHS}})
    assert SERVICE in monitor.get_service_list("com.victronenergy.battery")
    return {p: monitor.get_value(SERVICE, p) for p in PATHS}


def main() -> int:
    mode = sys.argv[1]
    if mode == "--driver":
        run_driver(sys.argv[2] == "lost")
        return 0
    if "DBUS_SESSION_BUS_ADDRESS" not in os.environ:
        print("needs a private session bus: run with dbus-run-session", file=sys.stderr)
        return 2
    driver = subprocess.Popen([sys.executable, "-B", __file__, "--driver", mode], stdout=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 20
        line = ""
        while time.monotonic() < deadline and "READY" not in line:
            line = driver.stdout.readline()
            if not line and driver.poll() is not None:
                print("driver process exited early", file=sys.stderr)
                return 1
        print(json.dumps(run_monitor(), sort_keys=True))
        return 0
    finally:
        driver.kill()
        driver.wait()


if __name__ == "__main__":
    sys.exit(main())
