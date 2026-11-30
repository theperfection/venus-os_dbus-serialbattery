# -*- coding: utf-8 -*-
"""Regression tests for the read-only aiobmsble monitoring (MOSFET state, current, protections, thresholds).

All frames are synthetic and follow the public Humsienk layout documented in aiobmsble 0.33.0
(docs/humsienk_bms.md). They contain no data recorded from a real device.
"""

import asyncio
import importlib
import logging

import pytest

from test_generic_aiobmsble import (
    ALL_BMS_MODULES,
    SYNTHETIC_ADDRESS,
    _basebms,
    _cell_frame,
    _frame,
    _make_battery,
    _measurement_frame,
    needs_ble_stack,
)

from aiobmsble import Limit, TempSensor, Threshold  # noqa: E402
from bleak.backends.device import BLEDevice  # noqa: E402

from battery import Battery  # noqa: E402
from bms import generic_aiobmsble as gab  # noqa: E402
from dbushelper import BATTERY_DIAGNOSTICS_PREFIX, battery_diagnostic_path  # noqa: E402

HUMSIENK = "humsienk_bms"
CHARGE_FET_BIT, HEATER_BIT, DISCHARGE_FET_BIT = 7, 15, 23


def _status(operation_status: int, payload_len: int = 15) -> bytearray:
    """0x20 frame: data offset 4-7 holds the u32 operation status (frame offset 7-10)."""
    payload = bytearray(15)
    payload[4:8] = operation_status.to_bytes(4, "little")
    return _frame(0x20, bytes(payload[:payload_len]))


def _config_frame() -> bytearray:
    """0x58 frame, temperatures in deciKelvin (raw * 0.1 - 273.1)."""
    payload = bytearray(48)
    for offset, raw in ((28, 3281), (30, 3231), (32, 2731), (34, 2781), (36, 3331), (38, 3281), (40, 2531), (42, 2581)):
        payload[offset : offset + 2] = raw.to_bytes(2, "little")
    return _frame(0x58, bytes(payload))


def _humsienk_bms(frames: dict):
    device = BLEDevice(SYNTHETIC_ADDRESS, "synthetic", {"path": "/org/bluez/hci0/dev_00_00_00_00_00_00", "props": {}})
    bms = importlib.import_module("aiobmsble.bms.humsienk_bms").BMS(device)

    async def fake_await_msg(self, data, char=None, wait_for_notify=True, max_size=0):
        self._notification_handler(None, frames[data[1]])

    return bms, fake_await_msg


def _run_humsienk(coro_factory, frames: dict):
    bms, fake = _humsienk_bms(frames)
    base = _basebms().BaseBMS
    original = base._await_msg
    base._await_msg = fake
    try:
        return asyncio.run(coro_factory(bms))
    finally:
        base._await_msg = original


def _humsienk_sample(status: bytearray) -> dict:
    frames = {0x20: status, 0x21: _measurement_frame(), 0x22: _cell_frame()}
    sample = _run_humsienk(lambda bms: bms._async_update(), frames)
    sample["cell_count"] = 4
    return sample


def _refresh(battery, sample: dict):
    battery.aiobmsble_data = sample
    battery._run_coro = lambda *args, **kwargs: True  # no Bluetooth: the sample is the BMS reply
    if not battery.cells:
        assert battery.get_settings()
    assert battery.refresh_data()
    return battery


def _minimal_sample(**extra) -> dict:
    sample = {"voltage": 13.3, "current": -1.5, "battery_level": 80, "cell_count": 4, "cell_voltages": [3.325] * 4}
    sample.update(extra)
    return sample


# --------- Humsienk problem code decoding ---------


def test_problem_code_unknown_is_not_ok():
    protection, diagnostics = gab.decode_humsienk_problem_code(None)
    assert set(protection.values()) == {None}
    assert set(diagnostics.values()) == {None}


def test_problem_code_zero_is_ok():
    protection, diagnostics = gab.decode_humsienk_problem_code(0)
    assert set(protection.values()) == {0}
    assert diagnostics[gab.DIAG_HUMSIENK_ACTIVE] == ""
    assert all(diagnostics[key] == 0 for key in gab.HUMSIENK_STATUS_DIAGNOSTICS)


def test_every_documented_bit_is_decoded_and_switch_bits_are_not():
    mapped = {bit for _, alarms, warnings in gab.HUMSIENK_PROTECTION_MAP for bit in alarms + warnings}
    mapped |= set(gab.HUMSIENK_STATUS_DIAGNOSTICS.values())
    assert mapped == set(gab.HUMSIENK_PROBLEM_BITS)
    assert set(gab.HUMSIENK_PROBLEM_BITS) == set(range(32)) - {CHARGE_FET_BIT, HEATER_BIT, DISCHARGE_FET_BIT}


@pytest.mark.parametrize(
    "bit,attribute,level",
    [
        (1, "high_charge_temperature", 2),
        (9, "high_charge_temperature", 1),
        (2, "low_charge_temperature", 2),
        (10, "low_charge_temperature", 1),
        (17, "high_temperature", 2),
        (25, "high_temperature", 1),
        (18, "low_temperature", 2),
        (26, "low_temperature", 1),
        (30, "high_internal_temperature", 2),
        (29, "high_internal_temperature", 1),
        (0, "high_charge_current", 2),
        (8, "high_charge_current", 1),
        (3, "high_cell_voltage", 2),
        (11, "high_cell_voltage", 1),
        (4, "high_voltage", 2),
        (12, "high_voltage", 1),
        (5, "internal_failure", 2),
        (14, "cell_imbalance", 2),
        (13, "cell_imbalance", 1),
        (16, "high_discharge_current", 2),
        (20, "high_discharge_current", 2),
        (24, "high_discharge_current", 1),
        (19, "low_cell_voltage", 2),
        (27, "low_cell_voltage", 1),
        (21, "low_voltage", 2),
        (28, "low_voltage", 1),
    ],
)
def test_single_bit_sets_only_its_protection(bit, attribute, level):
    protection, diagnostics = gab.decode_humsienk_problem_code(1 << bit)
    assert protection[attribute] == level
    assert all(value == 0 for key, value in protection.items() if key != attribute)
    assert diagnostics[gab.DIAG_HUMSIENK_ACTIVE] == gab.HUMSIENK_PROBLEM_BITS[bit]


def test_alarm_wins_over_warning():
    protection, _ = gab.decode_humsienk_problem_code((1 << 1) | (1 << 9))
    assert protection["high_charge_temperature"] == 2


@pytest.mark.parametrize("key,bit", sorted(gab.HUMSIENK_STATUS_DIAGNOSTICS.items()))
def test_status_bits_are_raw_flags(key, bit):
    protection, diagnostics = gab.decode_humsienk_problem_code(1 << bit)
    assert diagnostics[key] == 1
    if bit != 20:  # short circuit is also an alarm, the other status bits are information only
        assert set(protection.values()) == {0}


# --------- end-to-end with the vendored aiobmsble 0.33.0 Humsienk plugin ---------


@needs_ble_stack
def test_humsienk_thermal_protection_reaches_the_standard_alarms():
    status = (1 << CHARGE_FET_BIT) | (1 << DISCHARGE_FET_BIT) | (1 << 1) | (1 << 29) | (1 << 22)
    battery = _refresh(_make_battery(HUMSIENK), _humsienk_sample(_status(status)))

    assert battery.protection.high_charge_temperature == 2
    assert battery.protection.high_internal_temperature == 1
    assert battery.protection.low_temperature == 0
    assert battery.diagnostics["Bms/Status/DischargingStopped"] == 1
    assert battery.diagnostics["Bms/Status/ChargingStopped"] == 0
    assert "Charge over-temperature protection" in battery.diagnostics[gab.DIAG_HUMSIENK_ACTIVE]
    # the switch bits are no problems
    assert battery.diagnostics[gab.DIAG_PROBLEM_CODE] == status & ~((1 << CHARGE_FET_BIT) | (1 << DISCHARGE_FET_BIT))
    assert battery.charge_fet is True and battery.discharge_fet is True
    assert battery.diagnostics[gab.DIAG_CHARGE_FET] == 1


@needs_ble_stack
def test_humsienk_fet_off_is_reported_off():
    battery = _refresh(_make_battery(HUMSIENK), _humsienk_sample(_status(1 << DISCHARGE_FET_BIT)))
    battery.control_allow_charge = battery.control_allow_discharge = True  # the driver logic would allow it
    assert battery.charge_fet is False
    assert battery.diagnostics[gab.DIAG_CHARGE_FET] == 0
    assert battery.get_allow_to_charge() is False
    assert battery.get_allow_to_discharge() is True


@needs_ble_stack
def test_humsienk_truncated_status_frame_is_unknown_not_on():
    # a valid but short 0x20 frame: aiobmsble skips the FET and problem fields that lie beyond the frame.
    # (test_aiobmsble_humsienk_short_frames.py covers every other short length)
    sample = _humsienk_sample(_status(0, payload_len=2))
    assert "chrg_mosfet" not in sample and "dischrg_mosfet" not in sample and "problem_code" not in sample

    battery = _refresh(_make_battery(HUMSIENK), sample)
    battery.control_allow_charge = battery.control_allow_discharge = True  # the driver logic would allow it
    assert battery.charge_fet is None
    assert battery.discharge_fet is None
    assert battery.diagnostics[gab.DIAG_CHARGE_FET] is None
    assert battery.get_allow_to_charge() is False
    assert battery.get_allow_to_discharge() is False
    # protections are unknown, not "ok"
    assert battery.protection.high_charge_temperature is None
    assert battery.diagnostics[gab.DIAG_HUMSIENK_ACTIVE] is None
    # an unknown FET state does not touch the measured current
    assert battery.get_current() == pytest.approx(-1.5)
    assert battery.current_limited_by_fet is False


@needs_ble_stack
def test_humsienk_ambient_temperature_is_separate_and_not_warned(caplog):
    battery = _make_battery(HUMSIENK)
    sample = _humsienk_sample(_status((1 << CHARGE_FET_BIT) | (1 << DISCHARGE_FET_BIT)))
    with caplog.at_level(logging.WARNING, logger="SerialBattery"):
        for _ in range(3):
            _refresh(battery, sample)

    assert battery.diagnostics[gab.DIAG_AMBIENT_TEMPERATURE] == 55.0
    assert battery.temperature_mos == 70.0
    assert [battery.temperature_1, battery.temperature_2, battery.temperature_3, battery.temperature_4] == [60.0, 61.0, 62.0, 63.0]
    assert "temperature" not in caplog.text


@needs_ble_stack
def test_humsienk_limits_are_decoded_from_0x58():
    limits = _run_humsienk(lambda bms: bms._fetch_limits(), {0x58: _config_frame()})
    assert limits[Limit.CHARGE_OTP].trip == pytest.approx(55.0)
    assert limits[Limit.CHARGE_OTP].release == pytest.approx(50.0)
    assert limits[Limit.DISCHARGE_UTP].trip == pytest.approx(-20.0)

    battery = _make_battery(HUMSIENK)
    battery.aiobmsble_limits = limits
    battery._publish_limits()
    static = battery.diagnostics_static
    assert static["Bms/Limits/ChargeHighTemperature/Trip"] == 55.0
    assert static["Bms/Limits/ChargeHighTemperature/Release"] == 50.0
    assert static["Bms/Limits/ChargeLowTemperature/Trip"] == 0.0
    assert static["Bms/Limits/ChargeLowTemperature/Release"] == 5.0
    assert static["Bms/Limits/DischargeHighTemperature/Trip"] == 60.0
    assert static["Bms/Limits/DischargeHighTemperature/Release"] == 55.0
    assert static["Bms/Limits/DischargeLowTemperature/Trip"] == -20.0
    assert static["Bms/Limits/DischargeLowTemperature/Release"] == -15.0
    # not reported by Humsienk 0x58
    assert static["Bms/Limits/MosfetHighTemperature/Trip"] is None
    # thresholds are static, never live diagnostics
    assert not any(key.startswith("Bms/Limits/") for key in battery.diagnostics)


@needs_ble_stack
def test_startup_reads_limits_once_into_static_diagnostics():
    battery = _make_battery(HUMSIENK)
    battery.aiobmsble_data = _humsienk_sample(_status(0))
    limits = {Limit.CHARGE_OTP: Threshold(trip=55.0, release=50.0)}
    calls = []

    def fake_run_coro(coro, timeout=None):
        calls.append(coro)
        return limits if coro == battery._read_limits else True

    battery._run_coro = fake_run_coro
    assert battery.test_connection()
    assert sum(1 for coro in calls if coro == battery._read_limits) == 1
    assert battery.diagnostics_static["Bms/Limits/ChargeHighTemperature/Trip"] == 55.0

    # later polls do not request the thresholds again
    calls.clear()
    assert battery.refresh_data()
    assert not any(coro == battery._read_limits for coro in calls)


# --------- communication loss: live telemetry invalidated, static thresholds kept ---------


@needs_ble_stack
def test_communication_loss_invalidates_live_diagnostics_but_keeps_thresholds():
    battery = _make_battery(HUMSIENK)
    battery.aiobmsble_limits = {Limit.CHARGE_OTP: Threshold(trip=55.0, release=50.0)}
    battery._publish_limits()
    status = (1 << DISCHARGE_FET_BIT) | (1 << 1) | (1 << 29) | (1 << 22)
    _refresh(battery, _humsienk_sample(_status(status)))
    battery.get_current()
    assert battery.protection.high_charge_temperature == 2
    assert battery.diagnostics[gab.DIAG_CHARGE_FET] == 0
    assert battery.current_measured is not None

    battery.init_values()  # what DbusHelper does when the battery does not respond any more

    # live telemetry: unknown
    assert all(value is None for value in battery.diagnostics.values())
    assert battery.current_measured is None and battery.current_limited_by_fet is None
    for attribute, _, _ in gab.HUMSIENK_PROTECTION_MAP:
        assert getattr(battery.protection, attribute) is None, attribute
    # static thresholds programmed in the BMS: still published
    assert battery.diagnostics_static["Bms/Limits/ChargeHighTemperature/Trip"] == 55.0
    assert battery.diagnostics_static["Bms/Limits/ChargeHighTemperature/Release"] == 50.0

    # recovery: the next sample restores the live values
    _refresh(battery, _humsienk_sample(_status(status)))
    assert battery.protection.high_charge_temperature == 2
    assert battery.diagnostics[gab.DIAG_CHARGE_FET] == 0
    assert battery.diagnostics_static["Bms/Limits/ChargeHighTemperature/Trip"] == 55.0


@needs_ble_stack
def test_stale_cache_reports_a_failed_poll():
    battery = _refresh(_make_battery(HUMSIENK), _humsienk_sample(_status(1 << 1)))
    battery._run_coro = lambda *args, **kwargs: False  # the BMS does not answer
    battery._last_successful_update -= battery._max_data_age + 1
    assert battery.refresh_data() is False


@needs_ble_stack
def test_communication_loss_leaves_alarms_of_other_families_alone():
    battery = _refresh(_make_battery("ogt_bms"), _minimal_sample())
    battery.protection.high_charge_temperature = 1  # set by some other logic
    battery.init_values()
    assert battery.protection.high_charge_temperature == 1


@needs_ble_stack
def test_limits_do_not_change_charge_control_values():
    battery = _make_battery(HUMSIENK)
    before = (battery.max_battery_charge_current, battery.max_battery_discharge_current, battery.max_battery_voltage, battery.min_battery_voltage)
    battery.aiobmsble_limits = {Limit.CHARGE_OTP: Threshold(trip=1.0), Limit.DISCHARGE_OTP: Threshold(trip=2.0)}
    _refresh(battery, _humsienk_sample(_status(0)))
    after = (battery.max_battery_charge_current, battery.max_battery_discharge_current, battery.max_battery_voltage, battery.min_battery_voltage)
    assert after == before


@needs_ble_stack
def test_read_limits_failure_only_loses_the_diagnostics(caplog):
    battery = _make_battery(HUMSIENK)

    class FailingBms:
        async def limits(self):
            raise TimeoutError

    battery._aiobmsble = FailingBms()
    with caplog.at_level(logging.WARNING, logger="SerialBattery"):
        assert asyncio.run(battery._read_limits()) == {}
    assert "protection thresholds not available" in caplog.text


@needs_ble_stack
def test_read_limits_sends_nothing_for_families_without_limits():
    battery = _make_battery("ogt_bms")
    assert not gab.supports_limits(battery.AIOBMSBLE_CLASS)

    class MustNotBeCalled:
        async def limits(self):
            raise AssertionError("limits() must not be requested")

    battery._aiobmsble = MustNotBeCalled()
    assert asyncio.run(battery._read_limits()) == {}


# --------- MOSFET state and compatibility with the other aiobmsble families ---------


@needs_ble_stack
def test_family_without_fet_reporting_keeps_previous_behaviour():
    battery = _make_battery("ogt_bms")
    _refresh(battery, _minimal_sample())
    assert battery.charge_fet is True and battery.discharge_fet is True
    # the diagnostics do not pretend that the BMS reported "on"
    assert battery.diagnostics[gab.DIAG_CHARGE_FET] is None
    battery.control_allow_charge = True
    assert battery.get_allow_to_charge() is True


@needs_ble_stack
def test_family_reporting_fets_in_code_becomes_unknown_after_it_was_seen():
    battery = _make_battery("renogy_bms")
    assert "chrg_mosfet" not in battery._declared_sample_keys
    _refresh(battery, _minimal_sample(chrg_mosfet=False, dischrg_mosfet=True))
    assert battery.charge_fet is False
    _refresh(battery, _minimal_sample())
    assert battery.charge_fet is None and battery.discharge_fet is None


@needs_ble_stack
@pytest.mark.parametrize("module_name", ALL_BMS_MODULES)
def test_every_family_refreshes_with_valid_diagnostics(module_name):
    battery = _make_battery(module_name)
    for key in list(battery.diagnostics) + list(battery.diagnostics_static):
        assert battery_diagnostic_path(key).startswith(BATTERY_DIAGNOSTICS_PREFIX + "/Bms/")
    assert not set(battery.diagnostics) & set(battery.diagnostics_static)
    assert ("Bms/Protection/Active" in battery.diagnostics) == (module_name == HUMSIENK)
    has_limit_keys = "Bms/Limits/ChargeHighTemperature/Trip" in battery.diagnostics_static
    assert has_limit_keys == gab.supports_limits(battery.AIOBMSBLE_CLASS)

    _refresh(battery, _minimal_sample(problem_code=0))
    declared = battery._declared_sample_keys
    assert battery.charge_fet is (None if "chrg_mosfet" in declared else True)
    assert battery.discharge_fet is (None if "dischrg_mosfet" in declared else True)
    assert battery.diagnostics[gab.DIAG_PROBLEM_CODE] == 0
    if module_name != HUMSIENK:
        # problem codes of other families are not decoded: their alarms stay untouched
        assert battery.protection.high_charge_temperature is None


# --------- temperature slots ---------


@needs_ble_stack
def test_extra_temperatures_warn_once_per_change(caplog):
    battery = _make_battery("ogt_bms")
    six = [TempSensor(20.0 + i, TempSensor.T.CELL) for i in range(6)]
    with caplog.at_level(logging.WARNING, logger="SerialBattery"):
        _refresh(battery, _minimal_sample(temp_values=six))
        _refresh(battery, _minimal_sample(temp_values=six))
        assert caplog.text.count("more temperature") == 1
        _refresh(battery, _minimal_sample(temp_values=six + [TempSensor(30.0, TempSensor.T.PCB)]))
        assert caplog.text.count("more temperature") == 2
        _refresh(battery, _minimal_sample(temp_values=six[:4]))
        _refresh(battery, _minimal_sample(temp_values=six))
        assert caplog.text.count("more temperature") == 3


@needs_ble_stack
def test_ambient_with_free_slot_keeps_its_slot():
    battery = _make_battery("ogt_bms")
    temps = [TempSensor(21.0, TempSensor.T.CELL), TempSensor(18.0, TempSensor.T.AMBIENT)]
    _refresh(battery, _minimal_sample(temp_values=temps))
    # unchanged slot assignment for the other families, plus the separate ambient value
    assert (battery.temperature_1, battery.temperature_2) == (21.0, 18.0)
    assert battery.diagnostics[gab.DIAG_AMBIENT_TEMPERATURE] == 18.0


# --------- measured current versus FET clamp (battery.py, all BMS) ---------


@pytest.mark.parametrize(
    "charge_fet,discharge_fet,measured,published,limited",
    [
        (True, True, -3.0, -3.0, False),
        (True, False, -3.0, 0.0, True),  # discharge FET off: the discharge current is clamped ...
        (False, True, 2.0, 0.0, True),  # ... charge FET off: the charge current is clamped
        (False, True, -3.0, -3.0, False),  # discharge through the body diode is not clamped
        (None, None, 2.0, 2.0, False),  # unknown: no clamp
    ],
)
def test_measured_current_is_preserved(charge_fet, discharge_fet, measured, published, limited):
    battery = _SyntheticBattery("synthetic", 9600, None)
    battery.current = measured
    battery.charge_fet = charge_fet
    battery.discharge_fet = discharge_fet
    assert battery.get_current() == pytest.approx(published)
    assert battery.current_measured == pytest.approx(measured)
    assert battery.current_limited_by_fet is limited


class _SyntheticBattery(Battery):
    def test_connection(self):
        return True

    def get_settings(self):
        return True

    def refresh_data(self):
        return True


# --------- D-Bus path guard ---------


@pytest.mark.parametrize("key", ["Bms/Mosfet/Charge", "Bms/Limits/ChargeHighTemperature/Trip"])
def test_diagnostic_paths_stay_below_diagnostics(key):
    assert battery_diagnostic_path(key) == "/Diagnostics/" + key


@pytest.mark.parametrize(
    "key",
    ["", "/Info/MaxChargeCurrent", "Calculated/MaxChargeCurrent", "Current/Measured", "../Info/MaxChargeCurrent", "Bms//X", "Bms/", None],
)
def test_diagnostic_paths_reject_control_and_reserved_paths(key):
    with pytest.raises(ValueError):
        battery_diagnostic_path(key)
