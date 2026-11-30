# -*- coding: utf-8 -*-
"""Isolated D-Bus replay for PUBLISH_CHARGE_CONTROL_LIMITS (no hardware, private bus only).

Run inside a private session bus, e.g.:
    dbus-run-session -- python tests/dbus_replay_charge_control_limits.py <publish|monitor-only>

The script starts a real DbusHelper/VeDbusService for a synthetic battery in a child process,
then reads it with velib's DbusMonitor, the class SystemCalc uses, subscribed to the battery
paths SystemCalc's BatteryService delegate monitors. From those values it evaluates the
conditions SystemCalc uses (victronenergy/dbus-systemcalc-py):
  - delegates/batteryservice.py, Battery.is_bms: /Info/MaxChargeVoltage is not None
  - delegates/dvcc.py, _legacy_update_solarchargers (DVCC off): the sum of /Info/MaxChargeCurrent
    of all batteries; if not None, /Link/NetworkMode gets bit 3 (remote BMS control)
It prints one JSON line with the result. Nothing outside the private bus is touched.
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

SERVICE = "com.victronenergy.battery.ttySYNTH"
# paths SystemCalc's BatteryService delegate subscribes to (delegates/batteryservice.py, get_input)
SYSTEMCALC_BATTERY_PATHS = [
    "/DeviceInstance",
    "/Info/MaxChargeVoltage",
    "/Info/BatteryLowVoltage",
    "/Info/MaxChargeCurrent",
    "/Info/MaxDischargeCurrent",
    "/Dc/0/Voltage",
    "/Dc/0/Current",
    "/Dc/0/Temperature",
    "/ProductId",
    "/ProductName",
    "/CustomName",
    "/InstalledCapacity",
    "/Soc",
    "/System/MinCellVoltage",
    "/System/MaxCellVoltage",
    "/Capabilities/ChargeVoltageControl",
]
DIAGNOSTIC_PATHS = [
    "/Diagnostics/Calculated/BatteryLowVoltage",
    "/Diagnostics/Calculated/MaxChargeVoltage",
    "/Diagnostics/Calculated/MaxChargeCellVoltage",
    "/Diagnostics/Calculated/MaxChargeCurrent",
    "/Diagnostics/Calculated/MaxDischargeCurrent",
    "/Info/MaxChargeCellVoltage",
]
# read-only monitoring paths (measured current versus FET clamp, driver diagnostics)
MONITORING_PATHS = [
    "/Diagnostics/Current/Measured",
    "/Diagnostics/Current/LimitedByMosfet",
    "/Diagnostics/Bms/Mosfet/Discharge",
    "/Diagnostics/Bms/Limits/ChargeHighTemperature/Trip",
    "/Diagnostics/Bms/Temperature/Ambient",
    "/Io/AllowToDischarge",
]


def run_driver(publish: bool) -> None:
    from dbus.mainloop.glib import DBusGMainLoop
    from gi.repository import GLib

    DBusGMainLoop(set_as_default=True)

    # only used for the opt-in telemetry upload; not installed in every test environment
    sys.modules.setdefault("requests", types.ModuleType("requests"))
    import utils
    import dbushelper
    from battery import Battery, Cell

    utils.PUBLISH_CHARGE_CONTROL_LIMITS = publish
    utils.PUBLISH_CONFIG_VALUES = False

    class SyntheticBattery(Battery):
        BATTERYTYPE = "Synthetic"

        def test_connection(self):
            return True

        def unique_identifier(self):
            return "synthetic0001"

        def get_settings(self):
            return True

        def refresh_data(self):
            return True

    battery = SyntheticBattery("/dev/ttySYNTH", 9600, None)
    battery.cell_count = 4
    battery.cells = [Cell(False) for _ in range(4)]
    for cell in battery.cells:
        cell.voltage = 3.30
    battery.capacity = 100
    battery.voltage = 13.2
    # a discharge current measured while the BMS reports the discharge FET off
    battery.current = -2.0
    battery.charge_fet = True
    battery.discharge_fet = False
    battery.diagnostics.update({"Bms/Mosfet/Discharge": 0, "Bms/Limits/ChargeHighTemperature/Trip": 55.0, "Bms/Temperature/Ambient": 18.5})
    battery.soc = 80
    battery.max_battery_voltage = 14.0
    battery.min_battery_voltage = 12.0
    battery.max_battery_charge_current = 50.0
    battery.max_battery_discharge_current = 60.0
    battery.control_voltage = 13.8
    battery.control_charge_current = 50.0
    battery.control_discharge_current = 60.0
    battery.set_calculated_data()

    helper = dbushelper.DbusHelper(battery)
    helper.settings = {"CustomName": "Synthetic"}
    helper.setup_instance = lambda: True
    # no com.victronenergy.settings service on the private bus: do not persist the battery state
    helper.save_current_battery_state = lambda: True
    helper.last_seen_saved_last_time = int(time.time())
    assert helper.setup_vedbus()
    helper.publish_dbus()
    print("READY", flush=True)
    GLib.timeout_add(20000, lambda: sys.exit(0))
    GLib.MainLoop().run()


def run_monitor() -> dict:
    from dbus.mainloop.glib import DBusGMainLoop

    DBusGMainLoop(set_as_default=True)
    from dbusmonitor import DbusMonitor

    tree = {"com.victronenergy.battery": {p: {} for p in SYSTEMCALC_BATTERY_PATHS + DIAGNOSTIC_PATHS + MONITORING_PATHS}}
    monitor = DbusMonitor(tree)
    batteries = monitor.get_service_list("com.victronenergy.battery")
    assert SERVICE in batteries, batteries

    max_charge_current = None  # safeadd() over all batteries, as in _legacy_update_solarchargers
    for service in batteries:
        mcc = monitor.get_value(service, "/Info/MaxChargeCurrent")
        if mcc is not None:
            max_charge_current = mcc if max_charge_current is None else max_charge_current + mcc
    legacy_network_mode = None
    if max_charge_current is not None:
        legacy_network_mode = 1 | 8  # no VE.Bus /Hub/ChargeVoltage in this replay
    return {
        "info": {p: monitor.get_value(SERVICE, p) for p in SYSTEMCALC_BATTERY_PATHS if p.startswith("/Info/")},
        "diagnostics": {p: monitor.get_value(SERVICE, p) for p in DIAGNOSTIC_PATHS},
        "seen_max_charge_voltage": monitor.seen(SERVICE, "/Info/MaxChargeVoltage"),
        "is_bms": monitor.get_value(SERVICE, "/Info/MaxChargeVoltage") is not None,
        "legacy_network_mode": legacy_network_mode,
        "soc": monitor.get_value(SERVICE, "/Soc"),
        "voltage": monitor.get_value(SERVICE, "/Dc/0/Voltage"),
        "dc_current": monitor.get_value(SERVICE, "/Dc/0/Current"),
        "monitoring": {p: monitor.get_value(SERVICE, p) for p in MONITORING_PATHS},
    }


def main() -> int:
    mode = sys.argv[1]
    if mode == "--driver":
        run_driver(sys.argv[2] == "publish")
        return 0
    if "DBUS_SESSION_BUS_ADDRESS" not in os.environ:
        print("needs a private session bus: run with dbus-run-session", file=sys.stderr)
        return 2
    driver = subprocess.Popen([sys.executable, "-B", __file__, "--driver", mode], stdout=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 15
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
