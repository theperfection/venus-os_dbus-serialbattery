# -*- coding: utf-8 -*-

# Notes
# Added by https://github.com/mr-manuel
# Library link: https://github.com/patman15/aiobmsble

# TODO:
# - Check what happens when the battery looses the connection
# - Check if the battery reconnects properly

# avoid importing wildcards, remove unused imports
from battery import Battery, Cell
from utils import (
    logger,
    AIOBMSBLE_CONNECT_TIMEOUT,
    AIOBMSBLE_DISCOVERY_TIMEOUT,
    AIOBMSBLE_STARTUP_TIMEOUT,
    BATTERY_CAPACITY,
)
import os
import sys

import asyncio
import concurrent.futures
import importlib
import threading
import time

# add ext folder to sys.path
sys.path.insert(1, os.path.join(os.path.dirname(__file__), "ext"))

from bleak import BleakScanner  # noqa: E402
from bleak.backends.device import BLEDevice  # noqa: E402
from bleak.exc import BleakError  # noqa: E402
from aiobmsble import BMSInfo, BMSLimits, BMSSample, Limit, TempSensor  # noqa: E402
from aiobmsble.basebms import BaseBMS  # noqa: E402

# --------- Read-only diagnostics (published below /Diagnostics, see Battery.diagnostics) ---------
# MOSFET state as reported by the BMS: 1 = on, 0 = off, empty = not reported or unknown
DIAG_CHARGE_FET = "Bms/Mosfet/Charge"
DIAG_DISCHARGE_FET = "Bms/Mosfet/Discharge"
# raw aiobmsble problem_code (meaning depends on the BMS family)
DIAG_PROBLEM_CODE = "Bms/ProblemCode"
# ambient temperature sensor (no standard Venus OS battery path), in °C
DIAG_AMBIENT_TEMPERATURE = "Bms/Temperature/Ambient"
# protection thresholds configured in the BMS, read once with aiobmsble limits() at startup.
# They are BMS trip/release points, not operating limits: they are never used for charge control.
LIMIT_DIAGNOSTIC_NAMES = {
    Limit.CHARGE_OTP: "ChargeHighTemperature",
    Limit.CHARGE_UTP: "ChargeLowTemperature",
    Limit.DISCHARGE_OTP: "DischargeHighTemperature",
    Limit.DISCHARGE_UTP: "DischargeLowTemperature",
    Limit.MOS_OTP: "MosfetHighTemperature",
}
LIMIT_DIAGNOSTIC_ATTRIBUTES = {"trip": "Trip", "release": "Release"}
# own budget for the single limits() request after startup, so it cannot fail the startup itself
LIMITS_READ_TIMEOUT: float = 5.0

# --------- Humsienk operation status (0x20 frame) ---------
# Bit definitions documented in aiobmsble 0.33.0, docs/humsienk_bms.md ("operation_status bit definitions").
# aiobmsble publishes them as problem_code with the switch bits 7 (charge FET), 15 (heater) and
# 23 (discharge FET) masked out.
HUMSIENK_PROBLEM_BITS = {
    0: "Charge overcurrent protection",
    1: "Charge over-temperature protection",
    2: "Charge under-temperature protection",
    3: "Cell overvoltage protection",
    4: "Pack overvoltage protection",
    5: "Analogue front end error",
    6: "Charging stopped",
    8: "Charge overcurrent warning",
    9: "Charge over-temperature warning",
    10: "Charge under-temperature warning",
    11: "Cell overvoltage warning",
    12: "Pack overvoltage warning",
    13: "Voltage difference warning",
    14: "Voltage difference too large",
    16: "Discharge overcurrent protection",
    17: "Discharge over-temperature protection",
    18: "Discharge under-temperature protection",
    19: "Cell undervoltage protection",
    20: "Short circuit protection",
    21: "Pack undervoltage protection",
    22: "Discharging stopped",
    24: "Discharge overcurrent warning",
    25: "Discharge over-temperature warning",
    26: "Discharge under-temperature warning",
    27: "Cell undervoltage warning",
    28: "Pack undervoltage warning",
    29: "MOS over-temperature warning",
    30: "MOS over-temperature protection",
    31: "Pre-discharge FET on",
}
# serialbattery protection attribute (published on the standard /Alarms paths): bits that raise an
# alarm (2), bits that raise a warning (1). The short circuit protection has no own Venus OS alarm and
# is reported as a discharge overcurrent alarm (and separately in the diagnostics).
HUMSIENK_PROTECTION_MAP = (
    ("high_charge_current", (0,), (8,)),
    ("high_charge_temperature", (1,), (9,)),
    ("low_charge_temperature", (2,), (10,)),
    ("high_cell_voltage", (3,), (11,)),
    ("high_voltage", (4,), (12,)),
    ("internal_failure", (5,), ()),
    ("cell_imbalance", (14,), (13,)),
    ("high_discharge_current", (16, 20), (24,)),
    ("high_temperature", (17,), (25,)),
    ("low_temperature", (18,), (26,)),
    ("low_cell_voltage", (19,), (27,)),
    ("low_voltage", (21,), (28,)),
    ("high_internal_temperature", (30,), (29,)),
)
# documented status bits without a standard Venus OS path; their exact trigger is not documented,
# so they are published as raw flags only
HUMSIENK_STATUS_DIAGNOSTICS = {
    "Bms/Status/ChargingStopped": 6,
    "Bms/Status/DischargingStopped": 22,
    "Bms/Status/PreDischargeMosfet": 31,
    "Bms/Protection/ShortCircuit": 20,
}
DIAG_HUMSIENK_ACTIVE = "Bms/Protection/Active"


def decode_humsienk_problem_code(code) -> tuple[dict, dict]:
    """
    Decode the Humsienk problem_code (operation status without the switch bits).

    :param code: problem_code from aiobmsble, or None if not available
    :return: (protection values by serialbattery attribute: 2 alarm, 1 warning, 0 ok, None unknown,
              diagnostic values by key)
    """
    if code is None:
        protection = {attribute: None for attribute, _, _ in HUMSIENK_PROTECTION_MAP}
        diagnostics = {key: None for key in HUMSIENK_STATUS_DIAGNOSTICS}
        diagnostics[DIAG_HUMSIENK_ACTIVE] = None
        return protection, diagnostics

    code = int(code)

    def is_set(bit: int) -> bool:
        return bool(code >> bit & 1)

    protection = {}
    for attribute, alarm_bits, warning_bits in HUMSIENK_PROTECTION_MAP:
        protection[attribute] = 2 if any(map(is_set, alarm_bits)) else 1 if any(map(is_set, warning_bits)) else 0
    diagnostics = {key: int(is_set(bit)) for key, bit in HUMSIENK_STATUS_DIAGNOSTICS.items()}
    diagnostics[DIAG_HUMSIENK_ACTIVE] = ", ".join(text for bit, text in sorted(HUMSIENK_PROBLEM_BITS.items()) if is_set(bit))
    return protection, diagnostics


def declared_sample_keys(bms_class) -> frozenset:
    """
    Return the sample keys an aiobmsble BMS class declares in its _FIELDS table.

    Some plugins compute values in code or use per protocol tables; for those the result is incomplete,
    therefore the driver also remembers the keys it has seen in real samples.
    """
    keys = set()
    for field in getattr(bms_class, "_FIELDS", ()) or ():
        key = getattr(field, "key", None)
        if isinstance(key, str):
            keys.add(key)
    return frozenset(keys)


def supports_limits(bms_class) -> bool:
    """True if the aiobmsble BMS class implements limits() (protection thresholds)."""
    fetch = getattr(bms_class, "_fetch_limits", None)
    return fetch is not None and fetch is not BaseBMS._fetch_limits


def limit_diagnostic_key(limit, attribute: str) -> str:
    return f"Bms/Limits/{LIMIT_DIAGNOSTIC_NAMES[limit]}/{LIMIT_DIAGNOSTIC_ATTRIBUTES[attribute]}"


def aiobmsble_type_name(info: dict) -> str:
    """
    Return "<manufacturer> <model>" from the static INFO of an aiobmsble BMS class.

    aiobmsble 0.30.0 renamed the static INFO keys from "default_manufacturer" and
    "default_model" to "manufacturer" and "model" (https://github.com/patman15/aiobmsble/pull/289).
    Accept both, so the driver keeps working with either generation of the library.
    """
    manufacturer = info.get("manufacturer", info.get("default_manufacturer", "Unknown"))
    model = info.get("model", info.get("default_model", "BMS"))
    return f"{manufacturer} {model}"


class Generic_AioBmsBle(Battery):
    def __init__(self, port, baud, address):
        super(Generic_AioBmsBle, self).__init__(port, baud, address)
        # Exclude history values from calculation if they are provided from the BMS
        self.history.exclude_values_to_calculate = []

        # If the BMS could be connected over RS485/Modbus and an address can be configured
        # please use the address in your commands. This will allow multiple batteries to be connected
        # on the same USB to RS485 adapter
        self.address = address

        module_name = f"aiobmsble.bms.{port.lower()}"
        try:
            bms_module = importlib.import_module(module_name)
            BMS = getattr(bms_module, "BMS")
            self.AIOBMSBLE_CLASS = BMS
            self.BATTERYTYPE = aiobmsble_type_name(BMS.INFO)
        except (ModuleNotFoundError, AttributeError) as e:
            logger.error(f"Could not import BMS class for module '{module_name}': {e}")
            self.AIOBMSBLE_CLASS = None
            self.BATTERYTYPE = "Unknown aiobmsble BMS"

        self.type = self.BATTERYTYPE
        self.aiobmsble_module: str = port.lower()

        # MOSFET states: a BMS family that reports a FET state, but misses it in a sample, is "unknown"
        # (not "on"). Families that never report it keep the previous behaviour (no restriction known).
        self._declared_sample_keys = declared_sample_keys(self.AIOBMSBLE_CLASS)
        self._seen_sample_keys: set = set()
        # temperature readings without a free slot, to log each new combination only once
        self._ignored_temperatures_logged = None
        # protection thresholds (aiobmsble limits()), read once after the startup
        self.aiobmsble_limits: BMSLimits = {}

        # read-only diagnostics, declared here so that the D-Bus paths exist from the start
        self.diagnostics.update({DIAG_CHARGE_FET: None, DIAG_DISCHARGE_FET: None, DIAG_PROBLEM_CODE: None, DIAG_AMBIENT_TEMPERATURE: None})
        if self.aiobmsble_module == "humsienk_bms":
            self.diagnostics.update(decode_humsienk_problem_code(None)[1])
        # the thresholds are programmed in the BMS: a communication loss does not invalidate them
        if supports_limits(self.AIOBMSBLE_CLASS):
            for limit in LIMIT_DIAGNOSTIC_NAMES:
                for attribute in LIMIT_DIAGNOSTIC_ATTRIBUTES:
                    self.diagnostics_static[limit_diagnostic_key(limit, attribute)] = None

        self.aiobmsble_info: BMSInfo | None = None
        self.aiobmsble_data: BMSSample | None = None
        # Persistent aiobmsble client instance (created once when device is found)
        self._aiobmsble = None
        self._aiobmsble_device = None
        # background event loop for running aiobmsble coroutines to avoid loop conflicts
        self._loop = None
        self._loop_thread = None
        self._loop_ready = None
        # prevent scheduling multiple concurrent aiobmsble coroutines
        self._coro_lock = threading.Lock()
        # timeouts (seconds)
        self._run_timeout: int = 10
        # first connection at driver start (discovery, connect, device info, first sample);
        # it runs before the D-Bus service exists, so a longer budget blocks nothing else
        self._startup_timeout: float = AIOBMSBLE_STARTUP_TIMEOUT
        # BLE advertisement search, passed to BleakScanner.find_device_by_address()
        self._discovery_timeout: float = AIOBMSBLE_DISCOVERY_TIMEOUT
        # optional separate limit for establishing the connection, 0 = none
        self._connect_timeout: float = AIOBMSBLE_CONNECT_TIMEOUT
        # name and start time of the startup phase currently running, for the timeout log
        self._startup_phase: str | None = None
        self._startup_phase_started: float | None = None
        self._grace_timeout: int = 2
        self._cancel_timeout: int = 1
        # track the currently scheduled Future on the background loop
        self._current_future = None
        # staleness tracking
        self._last_successful_update: float | None = None
        self._max_data_age: int = 5  # seconds before stale cached data causes failure

    BATTERYTYPE = "Generic aiobmsble BMS"

    def connection_name(self) -> str:
        return "aiobmsble " + self.address

    def custom_name(self) -> str:
        return "" + self.BATTERYTYPE + " (" + self.address[-5:] + ")"

    def product_name(self) -> str:
        return "SerialBattery(" + self.BATTERYTYPE + ")"

    async def _aiobmsble_connect(self, bms):
        # Try common connect method names, fallback to async context manager enter
        logger.debug("aiobmsble: attempting connect for %s", getattr(self, "address", "unknown"))
        for name in ("connect", "async_connect", "connect_async"):
            method = getattr(bms, name, None)
            if callable(method):
                logger.debug("aiobmsble: calling %s()", name)
                await method()
                logger.debug("aiobmsble: connected using %s", name)
                return

        aenter = getattr(bms, "__aenter__", None)
        if callable(aenter):
            logger.debug("aiobmsble: using __aenter__ to open connection")
            await aenter()
            logger.debug("aiobmsble: connected via context manager")

    async def _aiobmsble_disconnect(self, bms):
        # Try common disconnect/close method names, fallback to async context manager exit
        for name in ("disconnect", "async_disconnect", "disconnect_async", "close", "aclose"):
            method = getattr(bms, name, None)
            if callable(method):
                logger.debug("aiobmsble: calling %s() to disconnect", name)
                await method()
                logger.debug("aiobmsble: disconnected using %s", name)
                return

        aexit = getattr(bms, "__aexit__", None)
        if callable(aexit):
            logger.debug("aiobmsble: using __aexit__ to close connection")
            await aexit(None, None, None)
            logger.debug("aiobmsble: disconnected via context manager")

    def _begin_startup_phase(self, phase: str | None, durations: dict) -> None:
        now = time.monotonic()
        if self._startup_phase is not None and self._startup_phase_started is not None:
            durations[self._startup_phase] = now - self._startup_phase_started
        self._startup_phase = phase
        self._startup_phase_started = now

    async def _find_device(self, timeout: float) -> BLEDevice | None:
        return await BleakScanner.find_device_by_address(self.address, timeout=timeout)

    async def _connect_with_timeout(self, bms) -> None:
        if self._connect_timeout > 0:
            await asyncio.wait_for(self._aiobmsble_connect(bms), timeout=self._connect_timeout)
        else:
            await self._aiobmsble_connect(bms)

    def _ensure_aiobmsble(self, device: BLEDevice):
        # Instantiate the aiobmsble client once, keep for reuse
        if self._aiobmsble is None:
            try:
                self._aiobmsble = self.AIOBMSBLE_CLASS(ble_device=device)
                self._aiobmsble_device = device
                logger.debug("aiobmsble: instantiated client for %s", getattr(self, "address", "unknown"))
            except Exception as e:
                logger.error("Failed to instantiate aiobmsble client: %s", e)
                self._aiobmsble = None
                self._aiobmsble_device = None

    def _ensure_event_loop(self):
        if self._loop is not None:
            return

        logger.debug("aiobmsble: creating background event loop")
        self._loop = asyncio.new_event_loop()
        self._loop_ready = threading.Event()

        def _run_loop():
            asyncio.set_event_loop(self._loop)
            # signal that loop is ready to accept coroutines
            try:
                self._loop_ready.set()
            except Exception:
                pass
            self._loop.run_forever()

        self._loop_thread = threading.Thread(target=_run_loop, daemon=True)
        self._loop_thread.start()

        # wait briefly until loop thread signals readiness
        if not self._loop_ready.wait(timeout=1.0):
            logger.warning("aiobmsble: background event loop did not signal readiness in time")
        else:
            logger.debug("aiobmsble: background event loop ready")

    def _run_coro(self, coro, timeout: float | None = None):
        try:
            if timeout is None:
                timeout = self._run_timeout

            self._ensure_event_loop()
            # ensure loop is ready
            if self._loop_ready is not None and not self._loop_ready.is_set():
                # small wait
                self._loop_ready.wait(timeout=0.5)
            logger.debug("aiobmsble: scheduling coroutine %s (addr=%s)", getattr(coro, "__name__", repr(coro)), getattr(self, "address", "unknown"))

            # try to acquire the coroutine lock to avoid overlapping calls
            acquired = False
            try:
                acquired = self._coro_lock.acquire(timeout=min(1.0, timeout))
                if not acquired:
                    logger.warning("aiobmsble: busy, another coroutine is running (addr=%s)", getattr(self, "address", "unknown"))
                    return None
                # if a callable (async function) was passed, call it now to create the coroutine
                coro_obj = coro() if callable(coro) else coro

                future = asyncio.run_coroutine_threadsafe(coro_obj, self._loop)
                # keep reference to currently running future so disconnect can cancel it
                self._current_future = future
                try:
                    return future.result(timeout)
                except concurrent.futures.TimeoutError:
                    name = getattr(coro_obj, "__name__", repr(coro_obj))
                    logger.error("aiobmsble coroutine timed out for %s (addr=%s)", name, getattr(self, "address", "unknown"))
                    try:
                        future.cancel()
                    except Exception:
                        pass
                    return None
                except Exception:
                    # re-raise to be caught by outer except
                    raise
                finally:
                    # clear current future
                    try:
                        self._current_future = None
                    except Exception:
                        pass
            finally:
                if acquired:
                    try:
                        self._coro_lock.release()
                    except Exception:
                        pass
        except concurrent.futures.TimeoutError:
            logger.error("aiobmsble coroutine outer timeout (addr=%s)", getattr(self, "address", "unknown"))
            return None
        except Exception as e:
            logger.exception("aiobmsble coroutine raised exception: %s", e)
            return None

    def disconnect(self):
        """
        Disconnect from the battery
        """
        logger.info(">>> Cleanly disconnecting from aiobmsble battery %s to prevent BLE adapter issues", getattr(self, "address", "unknown"))

        async def run_async():
            if self._aiobmsble is not None:
                try:
                    await self._aiobmsble_disconnect(self._aiobmsble)
                except Exception as ex:
                    logger.error("Failed to disconnect BMS: %s", type(ex).__name__)

        try:
            # ensure background loop exists
            self._ensure_event_loop()

            # If there is a current future running, try to let it finish gracefully
            if self._current_future is not None:
                try:
                    logger.debug("aiobmsble: waiting grace timeout for current future (addr=%s)", getattr(self, "address", "unknown"))
                    try:
                        self._current_future.result(timeout=self._grace_timeout)
                        logger.debug("aiobmsble: current future finished within grace timeout")
                    except concurrent.futures.TimeoutError:
                        logger.warning("aiobmsble: current task didn't finish in %ss, cancelling", self._grace_timeout)
                        try:
                            self._current_future.cancel()
                        except Exception:
                            pass
                        try:
                            self._current_future.result(timeout=self._cancel_timeout)
                            logger.debug("aiobmsble: current future cancelled cleanly")
                        except concurrent.futures.TimeoutError:
                            logger.warning("aiobmsble: cancel didn't finish in %ss", self._cancel_timeout)
                except Exception:
                    logger.exception("aiobmsble: exception while waiting/cancelling current future")

            # schedule disconnect directly on the background loop (bypass lock)
            try:
                coro_obj = run_async()
                fut = asyncio.run_coroutine_threadsafe(coro_obj, self._loop)
                try:
                    fut.result(timeout=self._run_timeout)
                except concurrent.futures.TimeoutError:
                    logger.warning("aiobmsble: disconnect didn't finish in %ss, cancelling (addr=%s)", self._run_timeout, getattr(self, "address", "unknown"))
                    try:
                        fut.cancel()
                    except Exception:
                        pass
            except Exception as ex:
                logger.exception("aiobmsble: exception during disconnect scheduling: %s", ex)

            # drop client reference
            self._aiobmsble = None
            self._aiobmsble_device = None

            # stop the background loop thread if it exists
            if self._loop is not None:
                try:
                    self._loop.call_soon_threadsafe(self._loop.stop)
                except Exception:
                    pass

                if self._loop_thread is not None:
                    try:
                        self._loop_thread.join(timeout=1.0)
                    except Exception:
                        pass

                try:
                    # close loop after thread stopped
                    self._loop.close()
                except Exception:
                    pass

                self._loop = None
                self._loop_thread = None
                if self._loop_ready is not None:
                    try:
                        self._loop_ready.clear()
                    except Exception:
                        pass
                    self._loop_ready = None

        except Exception:
            (
                exception_type,
                exception_object,
                exception_traceback,
            ) = sys.exc_info()
            file = exception_traceback.tb_frame.f_code.co_filename
            line = exception_traceback.tb_lineno
            logger.error(f"Exception occurred: {repr(exception_object)} of type {exception_type} in {file} line #{line}")

    def __del__(self):
        """
        Ensure we disconnect and shut down the background loop when the object is garbage-collected.
        """
        try:
            # Best-effort: call disconnect (it is defensive and tolerates shutdown)
            logger.info("Disconnected form __del__")
            self.disconnect()
        except Exception:
            pass

    def test_connection(self):
        """
        call a function that will connect to the battery, send a command and retrieve the result.
        The result or call should be unique to this BMS. Battery name or version, etc.
        Return True if success, False for failure
        """
        result = False
        durations: dict = {}
        started = time.monotonic()

        async def run_async():
            self._begin_startup_phase("discovery", durations)
            device: BLEDevice | None = await self._find_device(self._discovery_timeout)

            if device is None:
                logger.error(f'Battery "{self.BATTERYTYPE}" with MAC "{self.address}" not found. Is it powered on and in range?')
                return False
            else:
                logger.debug(f'Battery "{self.BATTERYTYPE}" with MAC "{self.address}" found')

            # instantiate client once and keep it for later refreshes
            self._ensure_aiobmsble(device)
            if self._aiobmsble is None:
                return False

            try:
                # connect if client exposes a connect method or context manager
                self._begin_startup_phase("connection", durations)
                await self._connect_with_timeout(self._aiobmsble)

                logger.debug("Updating BMS data...")

                info = getattr(self._aiobmsble, "device_info", None)
                update = getattr(self._aiobmsble, "async_update", None)

                self._begin_startup_phase("device information", durations)
                if callable(info):
                    self.aiobmsble_info = await info()

                self._begin_startup_phase("first reading", durations)
                if callable(update):
                    self.aiobmsble_data = await update()
                self._begin_startup_phase(None, durations)

                logger.debug("BMS info: %s", repr(dict(sorted(self.aiobmsble_info.items())) if self.aiobmsble_info else self.aiobmsble_info))
                logger.debug("BMS data: %s", repr(dict(sorted(self.aiobmsble_data.items())) if self.aiobmsble_data else self.aiobmsble_data))

                if self.aiobmsble_data:
                    # keep connection open for subsequent refreshes
                    return True
                else:
                    # failed to get data, disconnect
                    await self._aiobmsble_disconnect(self._aiobmsble)
                    return False

            except (BleakError, asyncio.TimeoutError) as ex:
                logger.error("Failed to update BMS during %s: %s", self._startup_phase, type(ex).__name__)
                try:
                    await self._aiobmsble_disconnect(self._aiobmsble)
                except Exception:
                    pass
                return False

        try:
            result = self._run_coro(run_async, timeout=self._startup_timeout)
            self._log_startup_phases(result, durations, time.monotonic() - started)

            # read the protection thresholds once, with an own budget outside the startup timeout;
            # a failure only leaves the threshold diagnostics empty
            if result and supports_limits(self.AIOBMSBLE_CLASS):
                limits = self._run_coro(self._read_limits, timeout=LIMITS_READ_TIMEOUT + 1)
                self.aiobmsble_limits = limits if isinstance(limits, dict) else {}
                self._publish_limits()

            # get settings to check if the data is valid and the connection is working
            result = result and self.get_settings()

            # get the rest of the data to be sure, that all data is valid and the correct battery type is recognized
            # only read next data if the first one was successful, this saves time when checking multiple battery types
            result = result and self.refresh_data()
        except Exception:
            (
                exception_type,
                exception_object,
                exception_traceback,
            ) = sys.exc_info()
            file = exception_traceback.tb_frame.f_code.co_filename
            line = exception_traceback.tb_lineno
            logger.error(f"Exception occurred: {repr(exception_object)} of type {exception_type} in {file} line #{line}")
            result = False

        if not result:
            # disconnect on failure
            try:
                self.disconnect()
            except Exception:
                pass

        return result

    def _log_startup_phases(self, result, durations: dict, elapsed: float) -> None:
        """
        Log how long each startup phase took, so the AIOBMSBLE_*_TIMEOUT options can be chosen from real values.
        If the startup timed out, name the phase that was still running.
        """
        if result is not None and self._startup_phase is not None and self._startup_phase_started is not None:
            # the coroutine returned early (e.g. battery not found): report the phase it stopped in
            durations[f"{self._startup_phase} (not completed)"] = time.monotonic() - self._startup_phase_started
        timings = ", ".join(f"{phase} {seconds:.2f} s" for phase, seconds in durations.items())
        if result is None and self._startup_phase is not None and self._startup_phase_started is not None:
            running = time.monotonic() - self._startup_phase_started
            if elapsed >= self._startup_timeout:
                reason = f"did not complete within AIOBMSBLE_STARTUP_TIMEOUT = {self._startup_timeout:g} s"
            else:
                reason = "failed (see the error above)"
            logger.error(
                f'Battery "{self.BATTERYTYPE}" with MAC "{self.address}": startup {reason}; phase '
                f"'{self._startup_phase}' was running for {running:.2f} s" + (f" (completed: {timings})" if timings else "")
            )
        elif timings:
            logger.info(f'Battery "{self.BATTERYTYPE}" with MAC "{self.address}" startup phases: {timings}')
        self._startup_phase = None
        self._startup_phase_started = None

    def _mosfet_state(self, key: str) -> tuple:
        """
        Return (state reported by the BMS, state used by the driver) for "chrg_mosfet" or "dischrg_mosfet".

        - reported: True/False, or None if the sample does not contain the value
        - used: the reported value; None (unknown, not "on") if this BMS family reports the value but this
          sample does not; True only for BMS families that never report it, as before this change
        """
        value = self.aiobmsble_data.get(key, None) if isinstance(self.aiobmsble_data, dict) else None
        if value is not None:
            self._seen_sample_keys.add(key)
            return bool(value), bool(value)
        if key in self._declared_sample_keys or key in self._seen_sample_keys:
            return None, None
        return None, True

    def _map_temperatures(self, temp_values) -> None:
        """
        Assign the aiobmsble temperature readings.

        MOSFET temperature always goes to sensor slot 0, all other sensor types are assigned to the remaining
        slots 1-4 in the order provided. The first ambient sensor is also published separately on
        /Diagnostics/Bms/Temperature/Ambient; if it found no free slot it is not reported as ignored.
        Readings without a slot are logged as a warning only when their combination changes.
        """
        other_slot = 1
        ignored = []
        ambient = None
        for sensor in temp_values or []:
            if sensor is None:
                continue
            sensor_type = getattr(sensor, "type", TempSensor.T.GENERIC)
            temperature = float(sensor)
            is_first_ambient = sensor_type == TempSensor.T.AMBIENT and ambient is None
            if is_first_ambient:
                ambient = round(temperature, 1)
            if sensor_type == TempSensor.T.MOSFET:
                self.to_temperature(0, temperature)
            elif other_slot <= 4:
                self.to_temperature(other_slot, temperature)
                other_slot += 1
            elif not is_first_ambient:
                ignored.append(sensor_type.name)

            logger.debug(f'Battery "{self.BATTERYTYPE}" with MAC "{self.address}" temperature sensor {sensor_type.name}: {temperature} °C')

        self.diagnostics[DIAG_AMBIENT_TEMPERATURE] = ambient

        ignored = tuple(ignored)
        if ignored and ignored != self._ignored_temperatures_logged:
            logger.warning(
                f'Battery "{self.BATTERYTYPE}" with MAC "{self.address}" provided {len(ignored)} more temperature '
                f"value(s) than the supported 4 slots; ignoring the extra reading(s) of type {', '.join(ignored)}. "
                + "This is logged again only if it changes."
            )
        self._ignored_temperatures_logged = ignored

    def _map_problem_code(self, problem_code) -> None:
        """
        Publish the raw problem code; decode it only for BMS families with documented bits (Humsienk).
        Without a problem code the decoded protections are unknown (None), not "ok".
        """
        self.diagnostics[DIAG_PROBLEM_CODE] = None if problem_code is None else int(problem_code)
        if self.aiobmsble_module != "humsienk_bms":
            return
        protection, diagnostics = decode_humsienk_problem_code(problem_code)
        for attribute, value in protection.items():
            setattr(self.protection, attribute, value)
        self.diagnostics.update(diagnostics)

    async def _read_limits(self) -> BMSLimits:
        """Read the protection thresholds once; any failure only loses the diagnostics."""
        if self._aiobmsble is None or not supports_limits(self.AIOBMSBLE_CLASS):
            return {}
        try:
            limits = await asyncio.wait_for(self._aiobmsble.limits(), timeout=LIMITS_READ_TIMEOUT)
        except Exception as ex:
            logger.warning(f'Battery "{self.BATTERYTYPE}" with MAC "{self.address}": protection thresholds not available ({type(ex).__name__})')
            return {}
        return limits if isinstance(limits, dict) else {}

    def _publish_limits(self) -> None:
        """Copy the thermal thresholds read at startup to the static diagnostics."""
        for limit in LIMIT_DIAGNOSTIC_NAMES:
            threshold = self.aiobmsble_limits.get(limit, None)
            for attribute in LIMIT_DIAGNOSTIC_ATTRIBUTES:
                key = limit_diagnostic_key(limit, attribute)
                if key in self.diagnostics_static:
                    value = getattr(threshold, attribute, None) if threshold is not None else None
                    self.diagnostics_static[key] = None if value is None else round(float(value), 1)

    def init_values(self) -> None:
        """
        Communication loss: besides the values reset by Battery.init_values() (including the live
        diagnostics), the protections decoded from the last sample are unknown now, not still active
        or ok. The static protection thresholds stay published.
        """
        super().init_values()
        if getattr(self, "aiobmsble_module", None) == "humsienk_bms":
            for attribute, _, _ in HUMSIENK_PROTECTION_MAP:
                setattr(self.protection, attribute, None)

    def unique_identifier(self) -> str:
        """
        Used to identify a BMS when multiple BMS are connected
        Provide a unique identifier from the BMS to identify a BMS, if multiple same BMS are connected
        e.g. the serial number
        If there is no such value, please remove this function
        """
        return self.address.replace(":", "").lower()

    def get_settings(self):
        """
        After successful connection get_settings() will be called to set up the battery
        Set all values that only need to be set once
        Return True if success, False for failure
        """

        # MANDATORY values to set
        # does not need to be in this function, but has to be set at least once
        # could also be read in a function that is called from refresh_data()
        #
        # if not available from battery, then add a section in the `config.default.ini`
        # under ; --------- BMS specific settings ---------
        # number of connected cells (int)
        self.cell_count = self.aiobmsble_data["cell_count"]

        # capacity of the battery in ampere hours (float)
        self.capacity = self.aiobmsble_data.get("design_capacity", BATTERY_CAPACITY)

        # OPTIONAL values to set
        # does not need to be in this function
        # could also be read in a function that is called from refresh_data()

        # maximum charge current in amps (float)
        # self.max_battery_charge_current = VALUE_FROM_BMS

        # maximum discharge current in amps (float)
        # self.max_battery_discharge_current = VALUE_FROM_BMS

        # custom field, that the user can set in the BMS software (str)
        # self.custom_field = VALUE_FROM_BMS

        # maximum voltage of the battery in V (float)
        # self.max_battery_voltage_bms = VALUE_FROM_BMS

        # minimum voltage of the battery in V (float)
        # self.min_battery_voltage_bms = VALUE_FROM_BMS

        # production date of the battery (str)
        # self.production = VALUE_FROM_BMS

        # hardware version of the BMS (str)
        self.hardware_version = self.aiobmsble_info.get("hw_version", None) if self.aiobmsble_info else None

        # serial number of the battery (str)
        self.serial_number = self.aiobmsble_info.get("serial_number", None) if self.aiobmsble_info else None

        # init the cell array once
        if len(self.cells) == 0:
            for _ in range(self.cell_count):
                self.cells.append(Cell(False))

        return True

    def refresh_data(self):
        """
        call all functions that will refresh the battery data.
        This will be called for every iteration (1 second)
        Return True if success, False for failure
        """

        # Try to (re)fetch data from the stored aiobmsble client if available
        async def _update_async():
            # ensure we have a client, try to find device and connect if not
            if self._aiobmsble is None:
                # a reconnect runs inside the per-poll budget, which blocks the main loop: keep the search within it
                device: BLEDevice | None = await self._find_device(min(self._discovery_timeout, self._run_timeout))
                if device is None:
                    logger.debug(f"Could not find device {self.address} for refresh")
                    return False
                self._ensure_aiobmsble(device)
                if self._aiobmsble is None:
                    return False
                await self._connect_with_timeout(self._aiobmsble)

            update = getattr(self._aiobmsble, "async_update", None)
            if callable(update):
                try:
                    self.aiobmsble_data = await update()
                    return True
                except Exception as ex:
                    logger.error("Failed to refresh BMS data: %s", ex)
                    try:
                        await self._aiobmsble_disconnect(self._aiobmsble)
                    except Exception:
                        pass
                    return False
            return False

        try:
            # perform an async update (keeps connection open on success)
            ok = self._run_coro(_update_async)
            if ok:
                self._last_successful_update = time.monotonic()
            elif self._last_successful_update is not None:
                data_age = time.monotonic() - self._last_successful_update
                if data_age > self._max_data_age:
                    logger.warning(
                        "aiobmsble: cached data is %ds old, treating as failure (addr=%s)",
                        int(data_age),
                        self.address,
                    )
                    return False
                logger.debug("aiobmsble: using cached data (%.1fs old) (addr=%s)", data_age, self.address)
            elif not isinstance(self.aiobmsble_data, dict):
                return False

            # Integrate a check to be sure, that the received data is from the BMS type you are making this driver for

            # MANDATORY values to set
            # voltage of the battery in volts (float)
            self.voltage = self.aiobmsble_data["voltage"]

            # current of the battery in amps (float)
            self.current = self.aiobmsble_data["current"]

            # state of charge in percent (float)
            self.soc = self.aiobmsble_data["battery_level"]

            # temperature sensors
            self._map_temperatures(self.aiobmsble_data.get("temp_values", []))

            # cell voltages in volts (list of float)
            cell_voltages = self.aiobmsble_data.get("cell_voltages", [])
            for idx in range(min(self.cell_count, len(cell_voltages))):
                self.cells[idx].voltage = cell_voltages[idx]

            # show which cells are balancing
            self.balancing = self.aiobmsble_data.get("balancer", None)
            if self.balancing is not None and self.get_min_cell() is not None and self.get_max_cell() is not None:
                for c in range(self.cell_count):
                    if self.balancing and (self.get_min_cell() == c or self.get_max_cell() == c):
                        self.cells[c].balance = True
                    else:
                        self.cells[c].balance = False

            # status of the battery if charging is allowed (bool, None = unknown)
            reported, self.charge_fet = self._mosfet_state("chrg_mosfet")
            self.diagnostics[DIAG_CHARGE_FET] = None if reported is None else int(reported)

            # status of the battery if discharging is allowed (bool, None = unknown)
            reported, self.discharge_fet = self._mosfet_state("dischrg_mosfet")
            self.diagnostics[DIAG_DISCHARGE_FET] = None if reported is None else int(reported)

            # raw problem code and, where its bits are documented, the decoded protections
            self._map_problem_code(self.aiobmsble_data.get("problem_code", None))

            # OPTIONAL values to set

            # remaining capacity of the battery in ampere hours (float)
            # if not available, then it's calculated from the SOC and the capacity
            capacity_remain = self.aiobmsble_data.get("cycle_charge", None)
            if capacity_remain is not None:
                self.capacity_remain = capacity_remain

            # state of health in percent (float)
            self.soh = self.aiobmsble_data.get("battery_health", None)

            # status of the battery if balancing is allowed (bool)
            # self.balance_fet = VALUE_FROM_BMS

            # status if heating is allowed (bool)
            # self.heater_fet = VALUE_FROM_BMS

            # status if the heater is currently on (bool)
            heating = self.aiobmsble_data.get("heater", None)
            self.heating = 1 if heating is True else 0 if heating is False else None

            # heater current in amps (float)
            # self.heater_current = VALUE_FROM_BMS

            # heater power in watts (float)
            # self.heater_power = VALUE_FROM_BMS

            # heater temperature start in °C (float)
            # self.heater_temperature_start = VALUE_FROM_BMS

            # heater temperature stop in °C (float)
            # self.heater_temperature_stop = VALUE_FROM_BMS

            # PROTECTION values
            # 2 = alarm, 1 = warningm 0 = ok
            # high battery voltage alarm (int)
            # self.protection.high_voltage = VALUE_FROM_BMS

            # high cell voltage alarm (int)
            # self.protection.high_cell_voltage = VALUE_FROM_BMS

            # low battery voltage alarm (int)
            # self.protection.low_voltage = VALUE_FROM_BMS

            # low cell voltage alarm (int)
            # self.protection.low_cell_voltage = VALUE_FROM_BMS

            # low SOC alarm (int)
            # self.protection.low_soc = VALUE_FROM_BMS

            # high charge current alarm (int)
            # self.protection.high_charge_current = VALUE_FROM_BMS

            # high discharge current alarm (int)
            # self.protection.high_discharge_current = VALUE_FROM_BMS

            # cell imbalance alarm (int)
            # self.protection.cell_imbalance = VALUE_FROM_BMS

            # internal failure alarm (int)
            # TODO: Check what values are send here
            # self.protection.internal_failure = self.aiobmsble_data.get("problem", None)

            # high charge temperature alarm (int)
            # self.protection.high_charge_temperature = VALUE_FROM_BMS

            # low charge temperature alarm (int)
            # self.protection.low_charge_temperature = VALUE_FROM_BMS

            # high temperature alarm (int)
            # self.protection.high_temperature = VALUE_FROM_BMS

            # low temperature alarm (int)
            # self.protection.low_temperature = VALUE_FROM_BMS

            # high internal temperature alarm (int)
            # self.protection.high_internal_temperature = VALUE_FROM_BMS

            # fuse blown alarm (int)
            # self.protection.fuse_blown = VALUE_FROM_BMS

            # HISTORY values
            # Deepest discharge in Ampere hours (float)
            # self.history.deepest_discharge = VALUE_FROM_BMS

            # Last discharge in Ampere hours (float)
            # self.history.last_discharge = VALUE_FROM_BMS

            # Average discharge in Ampere hours (float)
            # self.history.average_discharge = VALUE_FROM_BMS

            # Number of charge cycles (int)
            history_charge_cycles = self.aiobmsble_data.get("cycles", None)
            if history_charge_cycles is not None:
                self.history.charge_cycles = history_charge_cycles

            # Number of full discharges (int)
            # self.history.full_discharges = VALUE_FROM_BMS

            # Total Ah drawn (lifetime) (float)
            history_total_ah_drawn = self.aiobmsble_data.get("total_charge", None)
            if history_total_ah_drawn is not None:
                self.history.total_ah_drawn = history_total_ah_drawn

            # Minimum voltage in Volts (lifetime) (float)
            # self.history.minimum_voltage = VALUE_FROM_BMS

            # Maximum voltage in Volts (lifetime) (float)
            # self.history.maximum_voltage = VALUE_FROM_BMS

            # Minimum cell voltage in Volts (lifetime) (float)
            # self.history.minimum_cell_voltage = VALUE_FROM_BMS

            # Maximum cell voltage in Volts (lifetime) (float)
            # self.history.maximum_cell_voltage = VALUE_FROM_BMS

            # Time since last full charge in seconds (int)
            # self.history.timestamp_last_full_charge = VALUE_FROM_BMS

            # Number of low voltage alarms (int)
            # self.history.low_voltage_alarms = VALUE_FROM_BMS

            # Number of high voltage alarms (int)
            # self.history.high_voltage_alarms = VALUE_FROM_BMS

            # Minimum temperature in Celsius (lifetime)
            # self.history.minimum_temperature = VALUE_FROM_BMS

            # Maximum temperature in Celsius (lifetime)
            # self.history.maximum_temperature = VALUE_FROM_BMS

            # Discharged energy in kilo Watt hours (int)
            # self.history.discharged_energy = VALUE_FROM_BMS

            # Charged energy in kilo Watt hours (int)
            # self.history.charged_energy = VALUE_FROM_BMS

            # logger.info(self.hardware_version)
            return True

        except Exception:
            (
                exception_type,
                exception_object,
                exception_traceback,
            ) = sys.exc_info()
            file = exception_traceback.tb_frame.f_code.co_filename
            line = exception_traceback.tb_lineno
            logger.error(f"Exception occurred: {repr(exception_object)} of type {exception_type} in {file} line #{line}")
            return False
