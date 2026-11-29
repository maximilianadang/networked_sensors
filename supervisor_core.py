#!/usr/bin/env python3
"""Device adapters, wire protocols, simulation, and device-control rules.

No dashboard state, persistence, HTTP, or cross-device sampling lives here.
DeviceControls is the operator-command boundary; adapters below it own I/O."""

from __future__ import annotations

import json
from collections import deque
from concurrent.futures import Future, TimeoutError as FutureTimeout
from contextlib import contextmanager
from contextvars import ContextVar
import math
import os
import errno
import socket
import select
import threading
import time
from dataclasses import dataclass, field
from http.client import HTTPConnection, HTTPSConnection, HTTPException
from pathlib import Path
from typing import BinaryIO, Callable, Mapping, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import HTTPHandler, HTTPSHandler, ProxyHandler, Request, build_opener

try:
    import termios
except ImportError:  # Windows can use the network transports without Unix USB I/O.
    termios = None

from read_ed593_ascii import DEFAULT_HOST as DEFAULT_ED593_HOST, DEFAULT_PORT as DEFAULT_ED593_PORT
from controllino_io import CONTROLLINO_RELAYS, PRESSURE_INPUTS, SOLENOID_COUNT, pressure_fields
from motion_order import MotionOrder, MotionIntent, MotionSupersededError, current_motion, ordered_control


_command_send_observer: ContextVar[Callable[[], None] | None] = ContextVar("command_send_observer", default=None)


@contextmanager
def observe_command_sends(callback: Callable[[], None]):
    """Observe this worker's transmissions without catching unrelated lease traffic."""
    token = _command_send_observer.set(callback)
    try:
        yield
    finally:
        _command_send_observer.reset(token)


def _command_sent() -> None:
    callback = _command_send_observer.get()
    if callback is not None:
        callback()


class _ObserveHttpSend:
    def request(self, method, *args, **kwargs):
        super().request(method, *args, **kwargs)
        if method == "POST":
            _command_sent()  # Headers/body sent; getresponse() has not started yet.


class _ObservedHTTPConnection(_ObserveHttpSend, HTTPConnection):
    pass


class _ObservedHTTPSConnection(_ObserveHttpSend, HTTPSConnection):
    pass


class _ObservedHTTPHandler(HTTPHandler):
    def http_open(self, request):
        return self.do_open(_ObservedHTTPConnection, request)


class _ObservedHTTPSHandler(HTTPSHandler):
    def https_open(self, request):
        options = {"context": self._context}
        if hasattr(self, "_check_hostname"):
            options["check_hostname"] = self._check_hostname
        return self.do_open(_ObservedHTTPSConnection, request, **options)

try:
    from .read_dxmr90_modbus import (
        CORE_NAMES,
        DEFAULT_HOST as DEFAULT_DXMR90_HOST,
        DEFAULT_PORT as DEFAULT_DXMR90_PORT,
        DEFAULT_UNIT_ID as DEFAULT_DXMR90_UNIT_ID,
        HEARTBEAT,
        MEASUREMENTS,
        SICK_PORT3_FIELDS,
        Metric,
        ModbusError,
        ModbusTcpClient,
        read_direct_sick_values,
        read_metrics,
    )
except ImportError:  # pragma: no cover - direct script execution fallback
    from read_dxmr90_modbus import (
        CORE_NAMES,
        DEFAULT_HOST as DEFAULT_DXMR90_HOST,
        DEFAULT_PORT as DEFAULT_DXMR90_PORT,
        DEFAULT_UNIT_ID as DEFAULT_DXMR90_UNIT_ID,
        HEARTBEAT,
        MEASUREMENTS,
        SICK_PORT3_FIELDS,
        Metric,
        ModbusError,
        ModbusTcpClient,
        read_direct_sick_values,
        read_metrics,
    )


ESP32_PERIOD_S = 0.1
ESP32_PAYLOAD_VERSION = 3
ESP32_LEGACY_PAYLOAD_VERSION = 2
ESP32_SOLENOID_COUNT = 4
DEFAULT_ESP32_BASE_URL = "http://testbench.local"
DEFAULT_ESP32_TIMEOUT_S = 2.0
DEFAULT_ESP32_RECONNECT_S = 0.5
DXMR90_PERIOD_S = 1.0
STEPPER_PERIOD_S = 0.1
DEFAULT_DXMR90_REAL_RATE_HZ = 10.0
DEFAULT_DROP_AFTER_S = 2.0
SIMULATION_SCENARIOS = (
    "healthy",
    "esp32_stale",
    "dxmr90_stale",
    "dxmr90_missing",
    "stepper_stale",
    "stepper_missing",
    "all_stale",
)
SOURCE_MODES = ("sim", "real", "off")
STEPPER_SOURCE_MODES = ("sim", "usb", "network", "controllino", "controllino-usb", "off")
DXMR90_DATA_PATHS = ("direct", "republished")
DEFAULT_STEPPER_USB_PORT = "/dev/ttyACM0"
DEFAULT_STEPPER_USB_BAUD = 9600
DEFAULT_STEPPER_NETWORK_URL = "http://arduino.local:8080"
DEFAULT_CONTROLLINO_NETWORK_URL = "tcp://10.77.0.10:80"
DEFAULT_STEPPER_NETWORK_TIMEOUT_S = 5.0
DEFAULT_STEPPER_MM_PER_PULSE = 0.00396875
DEFAULT_STEPPER_STEPS_PER_MM = 1.0 / DEFAULT_STEPPER_MM_PER_PULSE
CONTROLLINO_MM_PER_PULSE = 5.08 / 1000  # E09050; SRX SW5–SW8 ON/ON/ON/OFF.
DEFAULT_STEPPER_TRAVEL_MM = 137.18
DEFAULT_STEPPER_HOME_SPEED_MM_S = 1.5
DEFAULT_STEPPER_LIMIT_QUALIFICATION_MS = 5.0
DEFAULT_STEPPER_DIRECTION_QUALIFICATION_MS = 10.0
DEFAULT_BRUSHLESS_PULSE_US = 1200
MIN_BRUSHLESS_PULSE_US = 1000
MAX_BRUSHLESS_PULSE_US = 2000

# Signed 32-bit pulse counts are the wire representation, not a travel envelope.
MAX_STEPPER_MOVE_PULSES = 2**31 - 1
DEFAULT_STEPPER_MAX_DISTANCE_MM = MAX_STEPPER_MOVE_PULSES / DEFAULT_STEPPER_STEPS_PER_MM
DEFAULT_STEPPER_MIN_SPEED_MM_S = 0.1
DEFAULT_STEPPER_MAX_SPEED_MM_S = 10.0
DEFAULT_STEPPER_ACCELERATION_MM_S2 = 5.0
DEFAULT_STEPPER_MIN_SPEED_SPS = round(
    DEFAULT_STEPPER_MIN_SPEED_MM_S * DEFAULT_STEPPER_STEPS_PER_MM
)
DEFAULT_STEPPER_MAX_SPEED_SPS = round(
    DEFAULT_STEPPER_MAX_SPEED_MM_S * DEFAULT_STEPPER_STEPS_PER_MM
)

DXMR90_CORE_METRICS: tuple[Metric, ...] = tuple(
    metric for metric in (HEARTBEAT, *MEASUREMENTS) if metric.name in CORE_NAMES
)


def finite_number(value: object, field: str) -> float:
    """Normalize numeric command inputs consistently across real and simulated transports."""
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a finite number")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a finite number") from exc
    if not math.isfinite(number):
        raise ValueError(f"{field} must be a finite number")
    return number


def stepper_steps_per_mm(mode: str) -> float:
    return 1.0 / CONTROLLINO_MM_PER_PULSE if mode == "controllino" else DEFAULT_STEPPER_STEPS_PER_MM


def max_stepper_move_mm(mode: str) -> float:
    return MAX_STEPPER_MOVE_PULSES / stepper_steps_per_mm(mode)


def validate_stepper_move(distance_mm: object, speed_mm_s: object, *, mode: str = "") -> tuple[float, float]:
    """Validate command operands without consulting live controller state."""
    distance = finite_number(distance_mm, "distance_mm")
    if distance <= 0:
        raise ValueError("distance_mm must be a positive finite travel magnitude")
    if distance > max_stepper_move_mm(mode):
        raise ValueError("distance_mm exceeds the signed 32-bit pulse-count representation")
    if round(distance * stepper_steps_per_mm(mode)) == 0:
        raise ValueError("distance_mm is smaller than one provisional step")
    speed = finite_number(speed_mm_s, "speed_mm_s")
    UsbStepperSource._manual_speed_sps(speed)
    return distance, speed


@dataclass(frozen=True)
class SourceReading:
    """One source update, timestamped in supervisor elapsed time."""

    source: str
    mode: str
    elapsed_s: float
    values: Mapping[str, float | int | bool | str | None]


class SourceAdapter(Protocol):
    """Device-owned polling contract; runtime coordinates readings across sources."""

    name: str
    mode: str
    period_s: float
    expected_fields: tuple[str, ...]

    def poll(self, elapsed_s: float) -> SourceReading | None:
        """Return a fresh reading if this source is due, otherwise None."""


CUBEMARS_ERPM_PER_OUTPUT_RPM = 126  # AK80-6: 21 pole pairs × 6:1 reduction.
CUBEMARS_PROTOCOL_MAX_RPM = 100000 // CUBEMARS_ERPM_PER_OUTPUT_RPM
CUBEMARS_PROTOCOL_MAX_DURATION_MS = 0x7FFFFFFF  # Signed millis deadline horizon.
CUBEMARS_DIAGNOSTIC_RANGES = {
    "ef": (-1, 255), "tec": (-1, 255), "rec": (-1, 255),
    "txfail": (0, 0xFFFFFFFF), "txcode": (0, 255),
    "rxfail": (0, 0xFFFFFFFF), "rx": (0, 0xFFFFFFFF),
    "id": (-1, 0x1FFFFFFF), "ext": (0, 1), "rtr": (0, 1), "dlc": (0, 255),
    **dict.fromkeys(("le", "ls", "lt", "lr", "lst", "lsr", "se", "ss", "st", "srec", "sst", "ssrec"), (0, 255)),
    **dict.fromkeys(("let", "ec", "sms", "sq", "sc", "mg", "sg", "spi"), (0, 0xFFFFFFFF)),
}
CUBEMARS_DIAGNOSTIC_HEX_LENGTHS = {"reg": (0, 30), "slow": (0, 16), "data": tuple(range(0, 17, 2))}
CUBEMARS_DIAGNOSTIC_KEYS = tuple(CUBEMARS_DIAGNOSTIC_RANGES) + tuple(CUBEMARS_DIAGNOSTIC_HEX_LENGTHS) + ("sr",)


def decode_cubemars_diagnostics(diagnostics: object) -> dict[str, object]:
    """Preserve optional firmware evidence without changing motor control policy."""
    if not isinstance(diagnostics, dict):
        raise ValueError("CAN motor diagnostics must be an object")
    for key, (lo, hi) in CUBEMARS_DIAGNOSTIC_RANGES.items():
        if key in diagnostics and (type(diagnostics[key]) is not int or not lo <= diagnostics[key] <= hi):
            raise ValueError(f"Invalid CAN motor diagnostic {key}")
    for key, lengths in CUBEMARS_DIAGNOSTIC_HEX_LENGTHS.items():
        if key in diagnostics:
            value = diagnostics[key]
            if (not isinstance(value, str) or len(value) not in lengths
                    or any(char not in "0123456789abcdefABCDEF" for char in value)):
                raise ValueError(f"Invalid CAN motor diagnostic {key}")
    if "sr" in diagnostics and (not isinstance(diagnostics["sr"], str) or len(diagnostics["sr"]) > 64):
        raise ValueError("Invalid CAN motor diagnostic sr")
    return {"stepper_can_motor_diag_" + key: diagnostics.get(key) for key in CUBEMARS_DIAGNOSTIC_KEYS}


def validate_cubemars_command(rpm: object, duration_ms: object = None, *,
                              max_rpm: int = CUBEMARS_PROTOCOL_MAX_RPM,
                              max_duration_ms: int = CUBEMARS_PROTOCOL_MAX_DURATION_MS) -> tuple[int, int]:
    """Bound a single bench run. Zero always means torque release/coast."""
    if type(rpm) is not int or not -max_rpm <= rpm <= max_rpm:
        raise ValueError(f"rpm must be an integer from {-max_rpm} through {max_rpm}")
    if rpm == 0:
        return 0, 0  # Release does not depend on a duration operand.
    if type(duration_ms) is not int or not 20 <= duration_ms <= max_duration_ms:
        raise ValueError(f"duration_ms must be an integer from 20 through {max_duration_ms}")
    return rpm, duration_ms


def validate_cubemars_manual(action: object, token: object, rpm: object = None,
                             ramp_rpm_s: object = None, *, max_rpm: int,
                             max_ramp_rpm_s: int) -> tuple[int | None, int | None]:
    """Validate explicit manual intent; renewal never supplies a new target."""
    if action not in ("start", "update", "renew"):
        raise ValueError("Unknown CAN motor action")
    if type(token) is not int or not 1 <= token <= 0x7FFFFFFF:
        raise ValueError("token must be an integer from 1 through 2147483647")
    if action == "renew":
        if rpm is not None or ramp_rpm_s is not None:
            raise ValueError("renew accepts only action and token")
        return None, None
    if type(rpm) is not int or (not rpm and action != "update") or not -max_rpm <= rpm <= max_rpm:
        raise ValueError(f"rpm must be an integer from {-max_rpm} through {max_rpm}; zero requires update")
    if type(ramp_rpm_s) is not int or not 1 <= ramp_rpm_s <= max_ramp_rpm_s:
        raise ValueError(f"ramp_rpm_s must be an integer from 1 through {max_ramp_rpm_s}")
    return rpm, ramp_rpm_s


def require_cubemars_manual(values: Mapping[str, object], action: str, token: int,
                            rpm: int | None = None) -> None:
    if values.get("stepper_can_motor_manual_capable") is not True:
        raise RuntimeError("Connected firmware does not support manual CAN motor control")
    require_cubemars_run(values, 1)
    if rpm == 0 and values.get("stepper_can_motor_ramped_stop_capable") is not True:
        raise RuntimeError("Connected firmware does not support ramped stop")
    if action == "start" and values.get("stepper_can_motor_active") is True:
        raise RuntimeError("Release the active CAN motor command before starting a new session")
    if action != "start" and (values.get("stepper_can_motor_active") is not True
                              or values.get("stepper_can_motor_manual_token") != token):
        raise RuntimeError("CAN motor manual session is inactive or belongs to another token")


def cubemars_feedback_fresh(values: Mapping[str, object], source_age_ms: object = 0) -> bool:
    age = values.get("stepper_can_motor_feedback_age_ms")
    stale_ms = values.get("stepper_can_motor_stale_ms")
    return (type(age) in (int, float) and type(source_age_ms) in (int, float)
            and type(stale_ms) in (int, float) and math.isfinite(age)
            and math.isfinite(source_age_ms) and math.isfinite(stale_ms)
            and age >= 0 and source_age_ms >= 0 and age + source_age_ms <= stale_ms)


def require_cubemars_run(values: Mapping[str, object], rpm: int) -> None:
    if values.get("stepper_can_motor_capable") is not True:
        raise RuntimeError("Connected firmware does not support the CAN motor")
    if not rpm:
        return  # Release remains available through stale feedback, faults and E-STOP.
    if values.get("stepper_estop_latched") is True:
        raise RuntimeError("Reset E-STOP before starting the CAN motor")
    if values.get("stepper_can_motor_fault") != 0:
        raise RuntimeError("Clear the CAN motor fault before starting")
    if (values.get("stepper_can_motor_ready") is not True
            or not cubemars_feedback_fresh(values, values.get("stepper_age_ms", 0))):
        raise RuntimeError("CAN motor requires initialized CAN and fresh motor feedback")
    if values.get("stepper_connected") is False or values.get("stepper_transport_error"):
        raise RuntimeError("CAN motor controller is unavailable")


def validate_servo_settings(values: object) -> dict[str, object]:
    """MS62 nominal clockwise mapping; never silently clip a requested angle."""
    if not isinstance(values, dict):
        raise ValueError("servo must be an object")
    zero, angle = values.get("off_pulse_us"), values.get("displacement_deg")
    if type(zero) is not int or not 500 <= zero <= 2500:
        raise ValueError("Servo zero must be an integer from 500 to 2500 us")
    if (type(angle) not in (int, float) or not math.isfinite(angle)
            or not 0 <= angle <= (zero - 500) * 270 / 2000):
        raise ValueError("Clockwise displacement exceeds the available servo travel")
    return {"off_pulse_us": zero, "displacement_deg": angle}


class CommandNotConfirmedError(RuntimeError):
    """The controller outcome is unknown; absence of an ACK is not rejection."""

    outcome = "unconfirmed"


@dataclass
class CommandReceipt:
    """Sent command and its device-specific evidence of acceptance.

    This does not poll or wait. Runtime supplies fresh status and owns the wait
    deadline. None means this command needs no asynchronous confirmation (e.g.
    an ESP32 toggle returns its state directly). Result fields preserve the API.
    """

    source: SourceAdapter
    before_sequence: object
    description: str
    matches: Callable[[dict[str, object]], bool] | None
    result: dict[str, object] = field(default_factory=dict)

    def confirmed(self, status: dict[str, object]) -> bool:
        if self.matches is None:
            return True
        error = getattr(self.source, "pending_command_error", None)
        if error:
            if error == "motion_stale":
                raise MotionSupersededError("motion controller rejected an outdated motion request")
            raise RuntimeError(f"motion controller rejected {self.description}: {error}")
        return status.get("stepper_status_sequence") != self.before_sequence and self.matches(status)


class DeviceControls:
    """Operator intent -> device command; no application state or waiting.

    Each method sends once and returns a receipt. Status is a cached snapshot,
    never a network read. Adapters below own encoding, transport locks, and I/O;
    this boundary owns polarity, capabilities, relay routing, and confirmations.
    """

    def __init__(self, sources: list[SourceAdapter]) -> None:
        self.sources = {source.name: source for source in sources}
        self.motion = MotionOrder()

    def require_stepper(self, *capabilities: str, error: str) -> SourceAdapter:
        stepper = self.sources.get("stepper")
        if stepper is None or any(not hasattr(stepper, name) for name in capabilities):
            raise RuntimeError(error)
        return stepper

    def status(self, sample: Mapping[str, object] | None = None) -> dict[str, object]:
        stepper = self.require_stepper(error="stepper source is unavailable")
        payload = {"stepper_mode": stepper.mode, "stepper_connected": False, "stepper_age_ms": None}
        payload.update((key, value) for key, value in (sample or {}).items() if key.startswith("stepper_"))
        if hasattr(stepper, "status"):
            payload.update(stepper.status())
        return payload

    @staticmethod
    def _receipt(
        stepper: SourceAdapter, current: dict[str, object], description: str,
        matches: Callable[[dict[str, object]], bool], *, always: bool = False, **result: object,
    ) -> CommandReceipt:
        if not always and stepper.mode not in ("usb", "network", "controllino"):
            matches = None
        return CommandReceipt(stepper, current.get("stepper_status_sequence"), description, matches, result)

    @ordered_control("start")
    def move(self, current: dict[str, object], values: dict[str, object]) -> CommandReceipt:
        stepper = self.require_stepper("move", error="stepper source does not support motion controls")
        travel_mm = values["distance_mm"]  # Positive magnitude checked against application travel settings.
        direction = (values.get("direction") if stepper.mode == "controllino"
                     else current.get("stepper_authorized_direction"))
        if direction == "both":  # Simulation has no physical D5 selector.
            direction = "forward"
        if direction not in ("forward", "reverse"):
            raise RuntimeError("move direction is unavailable")
        # Controllino convention: Forward/up is positive, Reverse/down negative.
        signed_distance = -travel_mm if direction == "reverse" else travel_mm
        dispatched = stepper.move(signed_distance, values["speed_mm_s"], values.get("command_id"))
        # An independent reader may confirm the move before dispatch returns.
        expected_id = dispatched.get("command_id", getattr(stepper, "pending_command_id", None))
        return self._receipt(
            stepper, current, "the move",
            lambda p: p.get("stepper_command_id") == expected_id
            and p.get("stepper_state") in ("moving", "completed", "limit_blocked"),
            travel_mm=travel_mm, resolved_direction=direction, signed_distance_mm=signed_distance,
        )

    @ordered_control("stop")
    def stop(self, current: dict[str, object]) -> CommandReceipt:
        stepper = self.require_stepper("move", error="stepper source does not support motion controls")
        stepper.stop()
        return self._receipt(stepper, current, "Stop", lambda p: p.get("stepper_moving") is False)

    @ordered_control("stop")
    def emergency_stop(self, current: dict[str, object]) -> CommandReceipt:
        stepper = self.require_stepper(
            "emergency_stop", "reset_emergency_stop", error="stepper source does not support software E-STOP",
        )
        stepper.emergency_stop()
        return self._receipt(
            stepper, current, "software E-STOP",
            lambda p: p.get("stepper_estop_latched") is True and p.get("stepper_moving") is False
            and all(p.get(f"stepper_{device}_capable") is not True or p.get(f"stepper_{state}") is False
                    for device, state in (("brushless_motor", "brushless_motor_on"),
                                          ("servo", "servo_enabled"), ("can_motor", "can_motor_active"))
                              + tuple((f"solenoid{r['index'] + 1}", f"solenoid{r['index'] + 1}_on")
                                      for r in CONTROLLINO_RELAYS)),
            confirmed=True,
        )

    def reset_emergency_stop(self, current: dict[str, object]) -> CommandReceipt:
        stepper = self.require_stepper(
            "emergency_stop", "reset_emergency_stop", error="stepper source does not support software E-STOP",
        )
        stepper.reset_emergency_stop()
        return self._receipt(
            stepper, current, "E-STOP reset",
            lambda p: p.get("stepper_estop_latched") is False and p.get("stepper_moving") is False,
            confirmed=True,
        )

    def control_mode(self, current: dict[str, object], values: dict[str, object]) -> CommandReceipt:
        stepper = self.require_stepper("set_control_mode", error="stepper source does not support control modes")
        if "web_position" not in values:
            raise ValueError("web_position is required")
        requested = values["web_position"]
        if not isinstance(requested, bool):
            raise ValueError("web_position must be true or false")
        mode = "web_position" if requested else "local_velocity"
        try:
            stepper.set_control_mode(requested)
        except CommandNotConfirmedError:
            # The controller may have applied the request before its
            # acknowledgement was lost. Fresh actual-state telemetry decides.
            pass
        return self._receipt(
            stepper, current, "the control mode", lambda p: p.get("stepper_control_mode") == mode,
            confirmed=True, requested_control_mode=mode,
        )

    @ordered_control("run")
    def local_run(self, current: dict[str, object], values: dict[str, object]) -> CommandReceipt:
        stepper = self.require_stepper(
            "set_local_run", error="software run controls require the Controllino Ethernet source",
        )
        direction = values.get("direction")
        if isinstance(direction, bool) or direction not in (-1, 0, 1):
            raise ValueError("direction must be -1, 0, or 1")
        wire_direction = direction
        stepper.set_local_run(wire_direction)
        expected_direction = "positive" if wire_direction == 1 else "negative"
        return self._receipt(
            stepper, current, "software run",
            lambda p: p.get("stepper_moving") is False if direction == 0 else
            p.get("stepper_moving") is True and p.get("stepper_direction") == expected_direction,
            always=True, confirmed=True, direction=direction,
        )

    @ordered_control("start")
    def home(self, current: dict[str, object], values: dict[str, object] | None = None) -> CommandReceipt:
        stepper = self.require_stepper("home", error="stepper source does not support Home")
        if stepper.mode.startswith("controllino"):
            stepper.home((values or {}).get("speed_mm_s"))
        else:
            stepper.home()
        return self._receipt(
            stepper, current, "Home", lambda p: p.get("stepper_state") in ("homing", "ready"), confirmed=True,
        )

    def speed(self, current: dict[str, object], values: dict[str, object]) -> CommandReceipt:
        stepper = self.require_stepper("set_speed", error="stepper source does not support manual speed tuning")
        if "speed_mm_s" not in values:
            raise ValueError("speed_mm_s is required")
        requested = values["speed_mm_s"]
        if isinstance(requested, bool):
            raise ValueError("speed_mm_s must be a finite number")
        try:
            scale = stepper_steps_per_mm(stepper.mode)
            expected = round(float(requested) * scale) / scale
        except (TypeError, ValueError) as exc:
            raise ValueError("speed_mm_s must be a finite number") from exc
        stepper.set_speed(requested)
        return self._receipt(
            stepper, current, "the requested speed",
            lambda p: isinstance(p.get("stepper_command_speed_mm_s"), (int, float))
            and not isinstance(p.get("stepper_command_speed_mm_s"), bool)
            and abs(p["stepper_command_speed_mm_s"] - expected) < 0.0001,
            always=True, confirmed=True, requested_speed_mm_s=expected,
        )

    def toggle_brushless(self, current: dict[str, object]) -> CommandReceipt:
        return self.brushless_state(current, current.get("stepper_brushless_motor_on") is not True)

    def brushless_state(self, current: dict[str, object], requested: bool) -> CommandReceipt:
        if type(requested) is not bool:
            raise ValueError("brushless motor state must be true or false")
        stepper = self.require_stepper(
            "set_brushless_motor", error="stepper source does not support brushless motor control",
        )
        if current.get("stepper_brushless_motor_capable") is not True:
            raise RuntimeError("Yún firmware does not support brushless motor control")
        if requested and current.get("stepper_estop_latched") is True:
            raise RuntimeError("reset the software E-STOP before starting the brushless motor")
        stepper.set_brushless_motor(requested)
        return self._receipt(
            stepper, current, "brushless motor state", lambda p: p.get("stepper_brushless_motor_on") == requested,
            confirmed=True, on=requested,
        )

    def brushless_pulse(self, current: dict[str, object], values: dict[str, object]) -> CommandReceipt:
        if "pulse_us" not in values:
            raise ValueError("pulse_us is required")
        requested = UsbStepperSource._brushless_pulse_us(values["pulse_us"])
        self.require_stepper("set_brushless_motor", error="stepper source does not support brushless motor control")
        stepper = self.require_stepper(
            "set_brushless_pulse_us", error="stepper source does not support brushless pulse-width control",
        )
        if current.get("stepper_brushless_motor_variable_capable") is not True:
            raise RuntimeError("Yún firmware does not support brushless pulse-width control")
        stepper.set_brushless_pulse_us(requested)
        return self._receipt(
            stepper, current, "brushless pulse width",
            lambda p: p.get("stepper_brushless_motor_setpoint_us") == requested, confirmed=True,
        )

    def cubemars(self, current: dict[str, object], values: dict[str, object]) -> CommandReceipt:
        if "action" in values:
            return self._cubemars_manual(current, values)
        stepper = self.require_stepper("set_cubemars_speed", error="Stepper source does not support the CAN motor")
        require_cubemars_run(current, 0)
        rpm, duration_ms = validate_cubemars_command(
            values.get("rpm"), values.get("duration_ms"),
            max_rpm=current["stepper_can_motor_max_rpm"],
            max_duration_ms=current["stepper_can_motor_max_duration_ms"])
        require_cubemars_run(current, rpm)
        before = current.get("stepper_can_motor_command_sequence")
        stepper.set_cubemars_speed(rpm, duration_ms)
        return self._receipt(
            stepper, current, "CAN motor requested state",
            lambda p: p.get("stepper_can_motor_command_sequence") != before
            and p.get("stepper_can_motor_target_rpm") == rpm
            and (rpm != 0 or p.get("stepper_can_motor_active") is False),
            always=True, confirmed=True, confirmation="requested_state",
            requested_rpm=rpm, duration_ms=duration_ms,
        )

    def _cubemars_manual(self, current: dict[str, object], values: dict[str, object]) -> CommandReceipt:
        action, token = values.get("action"), values.get("token")
        fields = {"action", "token"} if action == "renew" else {"action", "token", "rpm", "ramp_rpm_s"}
        if set(values) != fields:
            raise ValueError("Manual CAN motor request has missing or unexpected operands")
        stepper = self.require_stepper("set_cubemars_manual", error="Stepper source does not support manual CAN control")
        rpm, ramp = validate_cubemars_manual(
            action, token, values.get("rpm"), values.get("ramp_rpm_s"),
            max_rpm=current.get("stepper_can_motor_max_rpm") or CUBEMARS_PROTOCOL_MAX_RPM,
            max_ramp_rpm_s=current.get("stepper_can_motor_max_ramp_rpm_s") or CUBEMARS_PROTOCOL_MAX_RPM)
        require_cubemars_manual(current, action, token, rpm)
        before = current.get("stepper_can_motor_command_sequence")
        stepper.set_cubemars_manual(action, token, rpm, ramp)

        def accepted(status: dict[str, object]) -> bool:
            sequence = status.get("stepper_can_motor_command_sequence")
            advanced = (type(sequence) is int and type(before) is int
                        and 0 < ((sequence - before) & 0xFFFFFFFF) < 0x80000000)
            if action == "update" and rpm == 0 and advanced and (
                    status.get("stepper_can_motor_active") is False
                    and status.get("stepper_can_motor_manual_token") == 0
                    and status.get("stepper_can_motor_target_rpm") == 0
                    and status.get("stepper_can_motor_error") == "operator_stop"):
                return True  # A short ramp can finish before the first confirmation sample.
            return (advanced
                    and status.get("stepper_can_motor_active") is True
                    and status.get("stepper_can_motor_manual_token") == token
                    and (action == "renew" or (
                        status.get("stepper_can_motor_target_rpm") == rpm
                        and status.get("stepper_can_motor_ramp_rpm_s") == ramp)))

        result = {"action": action, "token": token}
        if action != "renew":
            result.update(requested_rpm=rpm, ramp_rpm_s=ramp)
        return self._receipt(stepper, current, f"CAN motor manual {action}", accepted,
                             always=True, confirmed=True, confirmation="requested_state", **result)

    def servo(
        self, current: dict[str, object], values: dict[str, object], settings: dict[str, object],
    ) -> tuple[dict[str, object], CommandReceipt | None]:
        """Resolve MS62 motion; caller persists settings only after confirmation."""
        stepper = self.require_stepper("move", error="stepper source does not support motion controls")
        if not current.get("stepper_connected") or not hasattr(stepper, "set_servo_pulse"):
            raise RuntimeError("Position-servo controller is unavailable")
        pulse, release_ms = values.get("pulse_us"), 0
        action = values.get("action")
        settings = dict(settings)
        if action is not None:
            if action not in ("endpoint", "settings", "on", "off"):
                raise ValueError("Unknown servo action")
            if not current.get("stepper_servo_capable"):
                raise RuntimeError("Servo firmware required")
            if action == "endpoint":
                if current.get("stepper_servo_enabled") is not False or current.get("stepper_servo_releasing"):
                    raise RuntimeError("Turn the servo Off and wait for its return to finish before setting zero")
                settings["off_pulse_us"] = 2500  # Explicit move to the counterclockwise endpoint.
            elif action != "off" and "displacement_deg" in values:
                settings["displacement_deg"] = values["displacement_deg"]
            settings = validate_servo_settings(settings)
            if action == "settings":
                return settings, None
            # Installed MS62: decreasing pulse width moves clockwise.
            pulse = round(settings["off_pulse_us"] - (
                settings["displacement_deg"] * 2000 / 270 if action == "on" else 0))
            release_ms = 1500 if action in ("off", "endpoint") else 0
        if release_ms:
            stepper.set_servo_pulse(pulse, release_ms=release_ms)
        else:
            stepper.set_servo_pulse(pulse)
        return settings, self._receipt(
            stepper, current, "servo position",
            lambda p: (p.get("stepper_servo_enabled") is (pulse != 0)
                       or (release_ms and p.get("stepper_servo_enabled") is False))
            and (pulse == 0 or p.get("stepper_servo_pulse_us") == pulse),
            always=True, confirmed=True,
        )

    def solenoid_state(self, index: int, on: bool, sample: Mapping[str, object], current: dict[str, object]) -> CommandReceipt:
        if type(index) is not int or not 0 <= index < solenoid_count(self.sources["stepper"].mode) or type(on) is not bool:
            raise ValueError("solenoid requires an installed index and a boolean state")
        owner = solenoid_source_name(index, self.sources["stepper"].mode)
        source = self.sources[owner]
        if hasattr(source, "set_solenoid"):
            source.set_solenoid(index, on)
        else:
            # ESP32 exposes a toggle endpoint. Never toggle an unknown state,
            # retry a toggle, or invert a valve already in the requested state.
            observed = sample.get(f"esp32_sol{index + 1}")
            if type(observed) is not bool:
                raise RuntimeError("ESP32 solenoid state is unavailable")
            if observed is not on and source.toggle_solenoid(index) is not on:
                raise RuntimeError("ESP32 toggle did not produce the requested solenoid state")
        return CommandReceipt(source, None, "solenoid state", None, {"index": index, "state": on})

    def toggle_solenoid(self, index: int, sample: Mapping[str, object], current: dict[str, object]) -> CommandReceipt:
        if type(index) is not int or not 0 <= index < solenoid_count(self.sources["stepper"].mode):
            raise ValueError("solenoid index must identify an installed output")
        owner = solenoid_source_name(index, self.sources["stepper"].mode)
        source = self.sources[owner]
        if sample.get(f"solenoid{index + 1}_connected") is not True:
            raise RuntimeError(f"{owner} solenoid control stream is not live")
        if owner == "stepper":
            field = f"stepper_solenoid{index + 1}_on"
            if type(current.get(field)) is not bool:
                raise RuntimeError("Controllino solenoid state is unavailable")
            state = not current[field]
            source.set_solenoid(index, state)
            return self._receipt(
                source, current, f"solenoid {index + 1} state", lambda p: p.get(field) is state,
                always=True, index=index, state=state,
            )
        state = source.toggle_solenoid(index)
        return CommandReceipt(source, None, "solenoid state", None, {"index": index, "state": state})


# Device adapters: simulation, Yún USB/LAN, Controllino USB/Ethernet, ESP32, DXMR90.
class DisabledSource:
    """Schema-preserving source placeholder for absent hardware."""

    mode = "off"

    def __init__(
        self,
        name: str,
        period_s: float,
        expected_fields: tuple[str, ...],
    ) -> None:
        self.name = name
        self.period_s = period_s
        self.expected_fields = expected_fields

    def poll(self, elapsed_s: float) -> SourceReading | None:
        return None


class PeriodicSource:
    """Base class for deterministic simulation sources."""

    name: str
    mode = "sim"
    period_s: float
    expected_fields: tuple[str, ...] = ()

    def __init__(
        self,
        drop_after_s: float | None = None,
        start_after_s: float = 0.0,
    ) -> None:
        self.drop_after_s = drop_after_s
        self.start_after_s = start_after_s
        self._next_due_s = 0.0

    def poll(self, elapsed_s: float) -> SourceReading | None:
        if elapsed_s + 1e-9 < self.start_after_s:
            return None
        if self.drop_after_s is not None and elapsed_s + 1e-9 >= self.drop_after_s:
            return None
        if elapsed_s + 1e-9 < self._next_due_s:
            return None
        while self._next_due_s <= elapsed_s + 1e-9:
            self._next_due_s += self.period_s
        return SourceReading(
            source=self.name,
            mode=self.mode,
            elapsed_s=elapsed_s,
            values=self._read(elapsed_s),
        )

    def _read(self, elapsed_s: float) -> Mapping[str, float | int | bool | str | None]:
        raise NotImplementedError


class SimulatedEsp32Source(PeriodicSource):
    """Deterministic 10 Hz ESP32-like pressure, flow, and solenoid source."""

    name = "esp32"
    period_s = ESP32_PERIOD_S
    expected_fields = (
        "esp32_payload_version",
        "esp32_sample_ms",
        "esp32_pressure_adc_ready",
        "esp32_flow_adc_ready",
        "esp32_p1_bar",
        "esp32_p2_bar",
        "esp32_p3_bar",
        "esp32_f1_gmin",
        "esp32_f2_gmin",
        "esp32_f3_gmin",
        "esp32_p_combined_bar",
        "esp32_f_combined_gmin",
        "esp32_sol1",
        "esp32_sol2",
        "esp32_sol3",
        "esp32_sol4",
        "esp32_p1_volt",
        "esp32_p2_volt",
        "esp32_p3_volt",
        "esp32_f1_volt",
        "esp32_f2_volt",
        "esp32_f3_volt",
        "esp32_transport_error",
    )

    def __init__(
        self,
        drop_after_s: float | None = None,
        start_after_s: float = 0.0,
        auto_sequence: bool = True,
    ) -> None:
        super().__init__(drop_after_s=drop_after_s, start_after_s=start_after_s)
        self._solenoids = [False] * ESP32_SOLENOID_COUNT
        self.auto_sequence = auto_sequence

    def set_solenoid(self, index: int, on: bool) -> None:
        if index < 0 or index >= len(self._solenoids):
            raise ValueError("solenoid index must be 0, 1, 2, or 3")
        self._solenoids[index] = on
        self._next_due_s = 0.0

    def toggle_solenoid(self, index: int) -> bool:
        if index < 0 or index >= len(self._solenoids):
            raise ValueError("solenoid index must be 0, 1, 2, or 3")
        self._solenoids[index] = not self._solenoids[index]
        self._next_due_s = 0.0
        return self._solenoids[index]

    def solenoid_states(self) -> tuple[bool, ...]:
        return tuple(self._solenoids)

    def _read(self, elapsed_s: float) -> Mapping[str, float | int | bool | str | None]:
        pulse_phase = elapsed_s % 6.0
        active = 0.8 <= pulse_phase <= 4.2
        if self.auto_sequence:
            if elapsed_s >= 2.0:
                self._solenoids[0] = True
            if elapsed_s >= 3.5:
                self._solenoids[1] = True

        pressures = [
            2.15 + 0.18 * math.sin(0.65 * elapsed_s),
            2.05 + 0.12 * math.sin(0.65 * elapsed_s + 0.7),
            2.22 + 0.10 * math.sin(0.65 * elapsed_s + 1.2),
        ]
        if active:
            envelope = math.sin(math.pi * (pulse_phase - 0.8) / 3.4)
            flows = [
                42.0 + 8.0 * envelope,
                37.0 + 6.0 * envelope,
                31.0 + 5.0 * envelope,
            ]
        else:
            flows = [0.0, 0.0, 0.0]

        p_combined = min(pressures)
        f_combined = sum(flows)
        values: dict[str, float | int | bool | str | None] = {
            "esp32_payload_version": ESP32_PAYLOAD_VERSION,
            "esp32_sample_ms": round(elapsed_s * 1000.0),
            "esp32_pressure_adc_ready": True,
            "esp32_flow_adc_ready": True,
            "esp32_p1_bar": round(pressures[0], 3),
            "esp32_p2_bar": round(pressures[1], 3),
            "esp32_p3_bar": round(pressures[2], 3),
            "esp32_f1_gmin": round(flows[0], 2),
            "esp32_f2_gmin": round(flows[1], 2),
            "esp32_f3_gmin": round(flows[2], 2),
            "esp32_p_combined_bar": round(p_combined, 3),
            "esp32_f_combined_gmin": round(f_combined, 2),
        }
        for index, on in enumerate(self._solenoids, start=1):
            values[f"esp32_sol{index}"] = on
        for index, pressure in enumerate(pressures, start=1):
            values[f"esp32_p{index}_volt"] = round(0.5 + pressure / 10.0 * 4.0, 4)
        for index, flow in enumerate(flows, start=1):
            values[f"esp32_f{index}_volt"] = round(1.0 + flow / 258.58 * 4.0, 4)
        return values


class SimulatedDxmr90Source(PeriodicSource):
    """Deterministic 1 Hz DXMR90-like Modbus metrics source."""

    name = "dxmr90"
    period_s = DXMR90_PERIOD_S
    expected_fields = tuple(f"dxmr90_{metric.name}" for metric in DXMR90_CORE_METRICS) + (
        "dxmr90_transport_error",
    ) + tuple(f"dxmr90_{name}" for name in SICK_PORT3_FIELDS)

    def _read(self, elapsed_s: float) -> Mapping[str, float | int | bool | str | None]:
        heartbeat = int(elapsed_s // self.period_s) + 1
        flow_wave = max(0.0, math.sin(0.35 * elapsed_s))
        values: dict[str, float | int | bool | str | None] = {}
        for metric in DXMR90_CORE_METRICS:
            key = f"dxmr90_{metric.name}"
            if metric.name == "heartbeat":
                values[key] = heartbeat
            elif metric.name == "port1_mass_flow_g_min":
                values[key] = round(28.0 + 12.0 * flow_wave, 3)
            elif metric.name == "port2_mass_flow_g_min":
                values[key] = round(24.0 + 10.0 * flow_wave, 3)
            elif metric.name == "total_mass_flow_g_min":
                values[key] = round(52.0 + 22.0 * flow_wave, 3)
            elif metric.name == "port1_pressure_psi":
                values[key] = round(30.0 + 2.0 * math.sin(0.2 * elapsed_s), 3)
            elif metric.name == "port2_pressure_psi":
                values[key] = round(28.0 + 1.5 * math.sin(0.2 * elapsed_s + 0.5), 3)
            elif metric.name == "pressure_delta_p1_minus_p2_psi":
                p1 = float(values.get("dxmr90_port1_pressure_psi", 0.0))
                p2 = float(values.get("dxmr90_port2_pressure_psi", 0.0))
                values[key] = round(p1 - p2, 3)
            elif metric.name == "port1_pressure_bar":
                values[key] = round(
                    float(values.get("dxmr90_port1_pressure_psi", 0.0)) / 14.503773773,
                    4,
                )
            elif metric.name == "port2_pressure_bar":
                values[key] = round(
                    float(values.get("dxmr90_port2_pressure_psi", 0.0)) / 14.503773773,
                    4,
                )
            elif metric.name == "pressure_delta_p1_minus_p2_bar":
                p1 = float(values.get("dxmr90_port1_pressure_bar", 0.0))
                p2 = float(values.get("dxmr90_port2_pressure_bar", 0.0))
                values[key] = round(p1 - p2, 4)
            elif metric.name == "port1_temperature_c":
                values[key] = round(22.0 + 0.3 * math.sin(0.1 * elapsed_s), 3)
            elif metric.name == "port2_temperature_c":
                values[key] = round(22.4 + 0.2 * math.sin(0.1 * elapsed_s + 0.4), 3)
            elif metric.name == "total_volumetric_flow_l_min":
                values[key] = round(44.0 + 18.0 * flow_wave, 3)
        values.update(dxmr90_port3_mass_flow_g_min=round(18.0 + 5.0 * flow_wave, 3),
                      dxmr90_port3_flow_valid=True, dxmr90_port3_status=3, dxmr90_port3_error=None)
        return values


class SimulatedStepperSource:
    """Bounded open-loop stepper model with the future Yún status shape."""

    name = "stepper"
    mode = "sim"
    period_s = STEPPER_PERIOD_S
    expected_fields = (
        "stepper_local_enabled",
        "stepper_command_capable",
        "stepper_speed_command_capable",
        "stepper_direction_command_capable",
        "stepper_direction_calibration_safe",
        "stepper_driver_enable_capable",
        "stepper_driver_enabled",
        "stepper_unified_timer_capable",
        "stepper_mode_command_capable",
        "stepper_home_capable",
        "stepper_estop_capable",
        "stepper_estop_latched",
        "stepper_brushless_motor_capable",
        "stepper_brushless_motor_variable_capable",
        "stepper_brushless_motor_on",
        "stepper_brushless_motor_pulse_us",
        "stepper_brushless_motor_setpoint_us",
        "stepper_control_owner",
        "stepper_control_mode",
        "stepper_homed",
        "stepper_boot_armed",
        "stepper_authorized_direction",
        "stepper_moving",
        "stepper_state",
        "stepper_direction",
        "stepper_position_mm",
        "stepper_target_mm",
        "stepper_remaining_mm",
        "stepper_speed_mm_s",
        "stepper_command_speed_mm_s",
        "stepper_pulse_measurement_capable",
        "stepper_measured_pulse_rate_sps",
        "stepper_measured_speed_mm_s",
        "stepper_dro_capable",
        "stepper_dro_fresh",
        "stepper_dro_position_mm",
        "stepper_dro_displacement_mm",
        "stepper_dro_sample_age_ms",
        "stepper_dro_acquired_ms",
        "stepper_dro_valid_frame_count",
        "stepper_dro_rejected_frame_count",
        "stepper_dro_dropped_frame_count",
        "stepper_dro_pwm_raw",
        "stepper_dro_status_raw",
        "stepper_dro_edge_count",
        "stepper_acceleration_mm_s2",
        "stepper_command_id",
        "stepper_positive_limit_active",
        "stepper_negative_limit_active",
        "stepper_positive_limit_latched",
        "stepper_negative_limit_latched",
        "stepper_positive_limit_input",
        "stepper_negative_limit_input",
        "stepper_limit_filter_capable",
        "stepper_limit_qualification_ms",
        "stepper_positive_limit_glitch_count",
        "stepper_negative_limit_glitch_count",
        "stepper_direction_filter_capable",
        "stepper_direction_qualification_ms",
        "stepper_direction_glitch_count",
        "stepper_d6_raw",
        "stepper_d8_raw",
        "stepper_d4_raw",
        "stepper_d5_raw",
        "stepper_d5_qualified",
        "stepper_manual_direction",
        "stepper_direction_mapping",
        "stepper_blocked",
        "stepper_blocked_reason",
        "stepper_status_sequence",
        "stepper_transport_error",
        "stepper_position_semantics",
        "stepper_travel_min_mm",
        "stepper_travel_max_mm",
        "stepper_fault",
    )

    def __init__(
        self,
        *,
        drop_after_s: float | None = None,
        max_distance_mm: float = DEFAULT_STEPPER_MAX_DISTANCE_MM,
        max_speed_mm_s: float = DEFAULT_STEPPER_MAX_SPEED_MM_S,
    ) -> None:
        self.drop_after_s = drop_after_s
        self.max_distance_mm = max_distance_mm
        self.max_speed_mm_s = max_speed_mm_s
        self._next_due_s = 0.0
        self._last_elapsed_s = 0.0
        self._position_mm = DEFAULT_STEPPER_TRAVEL_MM / 2.0
        self._target_mm = self._position_mm
        self._velocity_mm_s = 0.0
        self._command_speed_mm_s = 0.0
        self._acceleration_mm_s2 = DEFAULT_STEPPER_ACCELERATION_MM_S2
        self._moving = False
        self._state = "idle"
        self._command_id: str | None = None
        self._command_counter = 0
        self._local_enabled = True
        self._positive_limit_active = False
        self._negative_limit_active = False
        self._positive_limit_latched = False
        self._negative_limit_latched = False
        self._fault: str | None = None
        self._control_mode = "web_position"
        self._homed = False
        self._estop_latched = False
        self._brushless_motor_on = False
        self._brushless_motor_setpoint_us = DEFAULT_BRUSHLESS_PULSE_US

    _finite_number = staticmethod(finite_number)

    def move(
        self,
        distance_mm: object,
        speed_mm_s: object,
        command_id: object | None = None,
    ) -> dict[str, float | int | bool | str | None]:
        distance = self._finite_number(distance_mm, "distance_mm")
        speed = self._finite_number(speed_mm_s, "speed_mm_s")
        if self._estop_latched:
            raise RuntimeError("reset the software E-STOP before moving")
        if distance == 0:
            raise ValueError("distance_mm must be non-zero")
        if abs(distance) > self.max_distance_mm:
            raise ValueError(
                f"abs(distance_mm) must not exceed {self.max_distance_mm:g}"
            )
        if speed <= 0 or speed > self.max_speed_mm_s:
            raise ValueError(
                f"speed_mm_s must be greater than 0 and at most {self.max_speed_mm_s:g}"
            )
        if self._control_mode != "web_position":
            raise RuntimeError("select Web Position mode before moving")
        if self._moving:
            raise RuntimeError("stepper is busy")
        if not self._local_enabled:
            raise RuntimeError("local motion enable is off")
        if distance > 0 and (
            self._positive_limit_active or self._positive_limit_latched
        ):
            raise RuntimeError("positive limit blocks positive motion")
        if distance < 0 and (
            self._negative_limit_active or self._negative_limit_latched
        ):
            raise RuntimeError("negative limit blocks negative motion")
        target = self._position_mm + distance

        if command_id is None:
            self._command_counter += 1
            resolved_id = f"sim-{self._command_counter:06d}"
        else:
            resolved_id = str(command_id).strip()
            if not resolved_id or len(resolved_id) > 64:
                raise ValueError("command_id must contain 1 to 64 characters")

        # A command away from an end clears that end's transient latch. The raw
        # active input remains visible and still blocks movement into the end.
        if distance < 0:
            self._positive_limit_latched = False
        else:
            self._negative_limit_latched = False
        self._target_mm = target
        self._velocity_mm_s = 0.0
        self._command_speed_mm_s = speed
        self._acceleration_mm_s2 = DEFAULT_STEPPER_ACCELERATION_MM_S2
        self._moving = True
        self._state = "moving"
        self._command_id = resolved_id
        self._fault = None
        self._next_due_s = 0.0
        return self.status()

    def set_control_mode(
        self,
        web_position: object,
    ) -> dict[str, float | int | bool | str | None]:
        if not isinstance(web_position, bool):
            raise ValueError("web_position must be true or false")
        if self._estop_latched:
            raise RuntimeError("reset the software E-STOP before changing control mode")
        if self._moving:
            raise RuntimeError("stop motion before changing control mode")
        self._control_mode = "web_position" if web_position else "local_velocity"
        self._state = "ready" if web_position else "manual_stopped"
        self._next_due_s = 0.0
        return self.status()

    def home(self) -> dict[str, float | int | bool | str | None]:
        if self._estop_latched:
            raise RuntimeError("reset the software E-STOP before Home")
        if self._control_mode != "web_position":
            raise RuntimeError("select Web Position mode before Home")
        if self._moving:
            raise RuntimeError("stepper is busy")
        if not self._local_enabled:
            raise RuntimeError("local motion enable is off")
        self._position_mm = 0.0
        self._target_mm = 0.0
        self._velocity_mm_s = 0.0
        self._homed = True
        self._negative_limit_active = True
        self._negative_limit_latched = True
        self._state = "homed"
        self._fault = None
        self._next_due_s = 0.0
        return self.status()

    def stop(self, reason: str = "operator_stop") -> dict[str, float | int | bool | str | None]:
        self._moving = False
        self._velocity_mm_s = 0.0
        self._target_mm = self._position_mm
        self._state = "stopped"
        self._fault = reason
        self._next_due_s = 0.0
        return self.status()

    def emergency_stop(self) -> dict[str, float | int | bool | str | None]:
        """Latch the simulated software stop and inhibit all motion."""

        self._estop_latched = True
        self._brushless_motor_on = False
        self._moving = False
        self._velocity_mm_s = 0.0
        self._target_mm = self._position_mm
        self._state = "emergency_stop"
        self._fault = "emergency_stop"
        self._next_due_s = 0.0
        return self.status()

    def set_brushless_motor(
        self,
        on: object,
    ) -> dict[str, float | int | bool | str | None]:
        """Select the simulated ESC off/on state."""

        if not isinstance(on, bool):
            raise ValueError("brushless motor state must be true or false")
        if on and self._estop_latched:
            raise RuntimeError(
                "reset the software E-STOP before starting the brushless motor"
            )
        self._brushless_motor_on = on
        self._next_due_s = 0.0
        return self.status()

    def set_brushless_pulse_us(
        self,
        pulse_us: object,
    ) -> dict[str, float | int | bool | str | None]:
        """Configure the simulated ESC ON pulse width."""

        pulse = UsbStepperSource._brushless_pulse_us(pulse_us)
        self._brushless_motor_setpoint_us = pulse
        self._next_due_s = 0.0
        return self.status()

    def reset_emergency_stop(self) -> dict[str, float | int | bool | str | None]:
        """Reset the simulated latch; real USB firmware additionally requires D4 OFF."""

        if self._moving:
            raise RuntimeError("stop motion before resetting the software E-STOP")
        self._estop_latched = False
        self._state = "ready" if self._control_mode == "web_position" else "manual_stopped"
        self._fault = None
        self._next_due_s = 0.0
        return self.status()

    def set_local_enabled(self, enabled: bool) -> None:
        self._local_enabled = bool(enabled)
        self._next_due_s = 0.0
        if not self._local_enabled and self._moving:
            self.stop("local_enable_off")

    def set_limits(
        self,
        *,
        positive: bool | None = None,
        negative: bool | None = None,
    ) -> None:
        direction = self._direction()
        if positive is not None:
            active = bool(positive)
            if active and not self._positive_limit_active:
                self._positive_limit_latched = True
            self._positive_limit_active = active
        if negative is not None:
            active = bool(negative)
            if active and not self._negative_limit_active:
                self._negative_limit_latched = True
            self._negative_limit_active = active
        self._next_due_s = 0.0
        if self._moving and (
            (direction == "positive" and self._positive_limit_active)
            or (direction == "negative" and self._negative_limit_active)
        ):
            self.stop(f"{direction}_limit")
            self._state = "limit_blocked"

    def _direction(self) -> str:
        remaining = self._target_mm - self._position_mm
        if not self._moving or abs(remaining) < 1e-9:
            return "none"
        return "positive" if remaining > 0 else "negative"

    def _advance(self, elapsed_s: float) -> None:
        dt = max(0.0, elapsed_s - self._last_elapsed_s)
        self._last_elapsed_s = max(self._last_elapsed_s, elapsed_s)
        if self._estop_latched or not self._moving or dt <= 0:
            return
        direction = 1.0 if self._target_mm > self._position_mm else -1.0
        if (direction > 0 and self._positive_limit_active) or (
            direction < 0 and self._negative_limit_active
        ):
            self.stop("positive_limit" if direction > 0 else "negative_limit")
            self._state = "limit_blocked"
            return
        speed = min(
            self._command_speed_mm_s,
            abs(self._velocity_mm_s) + self._acceleration_mm_s2 * dt,
        )
        self._velocity_mm_s = direction * speed
        remaining = self._target_mm - self._position_mm
        travel = direction * min(abs(remaining), speed * dt)
        self._position_mm += travel
        if abs(self._target_mm - self._position_mm) < 1e-9:
            self._position_mm = self._target_mm
            self._velocity_mm_s = 0.0
            self._moving = False
            self._state = "completed"

    def status(self) -> dict[str, float | int | bool | str | None]:
        remaining = self._target_mm - self._position_mm
        return {
            "stepper_local_enabled": self._local_enabled,
            "stepper_command_capable": True,
            "stepper_speed_command_capable": False,
            "stepper_direction_command_capable": False,
            "stepper_direction_calibration_safe": True,
            "stepper_driver_enable_capable": True,
            "stepper_driver_enabled": self._moving,
            "stepper_unified_timer_capable": True,
            "stepper_mode_command_capable": True,
            "stepper_home_capable": True,
            "stepper_estop_capable": True,
            "stepper_estop_latched": self._estop_latched,
            "stepper_brushless_motor_capable": True,
            "stepper_brushless_motor_variable_capable": True,
            "stepper_brushless_motor_on": self._brushless_motor_on,
            "stepper_brushless_motor_pulse_us": (
                self._brushless_motor_setpoint_us
                if self._brushless_motor_on
                else MIN_BRUSHLESS_PULSE_US
            ),
            "stepper_brushless_motor_setpoint_us": (
                self._brushless_motor_setpoint_us
            ),
            "stepper_control_owner": "supervisor",
            "stepper_control_mode": self._control_mode,
            "stepper_homed": self._homed,
            "stepper_boot_armed": True,
            "stepper_authorized_direction": "both",
            "stepper_moving": self._moving,
            "stepper_state": self._state,
            "stepper_direction": self._direction(),
            "stepper_position_mm": round(self._position_mm, 4),
            "stepper_target_mm": round(self._target_mm, 4),
            "stepper_remaining_mm": round(remaining, 4),
            "stepper_speed_mm_s": round(self._velocity_mm_s, 4),
            "stepper_command_speed_mm_s": round(self._command_speed_mm_s, 4),
            "stepper_pulse_measurement_capable": False,
            "stepper_measured_pulse_rate_sps": None,
            "stepper_measured_speed_mm_s": None,
            "stepper_dro_capable": False,
            "stepper_dro_fresh": False,
            "stepper_dro_position_mm": None,
            "stepper_dro_displacement_mm": None,
            "stepper_dro_sample_age_ms": None,
            "stepper_dro_valid_frame_count": None,
            "stepper_dro_rejected_frame_count": None,
            "stepper_dro_dropped_frame_count": None,
            "stepper_dro_pwm_raw": None,
            "stepper_dro_status_raw": None,
            "stepper_dro_edge_count": None,
            "stepper_acceleration_mm_s2": round(self._acceleration_mm_s2, 4),
            "stepper_command_id": self._command_id,
            "stepper_positive_limit_active": self._positive_limit_active,
            "stepper_negative_limit_active": self._negative_limit_active,
            "stepper_positive_limit_latched": self._positive_limit_latched,
            "stepper_negative_limit_latched": self._negative_limit_latched,
            "stepper_positive_limit_input": "D6",
            "stepper_negative_limit_input": "D8",
            "stepper_limit_filter_capable": True,
            "stepper_limit_qualification_ms": DEFAULT_STEPPER_LIMIT_QUALIFICATION_MS,
            "stepper_positive_limit_glitch_count": 0,
            "stepper_negative_limit_glitch_count": 0,
            "stepper_direction_filter_capable": True,
            "stepper_direction_qualification_ms": (
                DEFAULT_STEPPER_DIRECTION_QUALIFICATION_MS
            ),
            "stepper_direction_glitch_count": 0,
            "stepper_d6_raw": "LOW" if self._positive_limit_active else "HIGH",
            "stepper_d8_raw": "LOW" if self._negative_limit_active else "HIGH",
            "stepper_d4_raw": "LOW" if self._local_enabled else "HIGH",
            "stepper_d5_raw": "HIGH",
            "stepper_d5_qualified": "HIGH",
            "stepper_manual_direction": "not_applicable",
            "stepper_direction_mapping": "not_applicable",
            "stepper_blocked": self._state in ("limit_blocked", "emergency_stop"),
            "stepper_blocked_reason": (
                self._fault
                if self._state in ("limit_blocked", "emergency_stop")
                else "none"
            ),
            "stepper_status_sequence": None,
            "stepper_transport_error": None,
            "stepper_position_semantics": "commanded_open_loop",
            "stepper_travel_min_mm": None,
            "stepper_travel_max_mm": None,
            "stepper_fault": self._fault,
        }

    def poll(self, elapsed_s: float) -> SourceReading | None:
        self._advance(elapsed_s)
        if self.drop_after_s is not None and elapsed_s + 1e-9 >= self.drop_after_s:
            return None
        if elapsed_s + 1e-9 < self._next_due_s:
            return None
        while self._next_due_s <= elapsed_s + 1e-9:
            self._next_due_s += self.period_s
        return SourceReading(self.name, self.mode, elapsed_s, self.status())


class UsbStepperSource:
    """Read Yún status and send guarded local/position USB commands."""

    name = "stepper"
    mode = "usb"
    period_s = STEPPER_PERIOD_S
    expected_fields = SimulatedStepperSource.expected_fields
    supports_commands = True
    supports_speed_command = True

    _BAUD_RATES = (9600, 19200, 38400, 57600, 115200)

    def __init__(
        self,
        port: str = DEFAULT_STEPPER_USB_PORT,
        baud: int = DEFAULT_STEPPER_USB_BAUD,
    ) -> None:
        if baud not in self._BAUD_RATES:
            allowed = ", ".join(str(value) for value in self._BAUD_RATES)
            raise ValueError(f"unsupported stepper USB baud {baud}; expected {allowed}")
        self.port = port
        self.baud = baud
        self.last_error: str | None = None
        self._fd: int | None = None
        self._motion_connection = 0
        self._buffer = b""
        self._next_open_attempt_s = 0.0
        self._last_values: dict[str, float | int | bool | str | None] | None = None
        self._next_command_id = 1
        self._command_names: dict[int, str] = {}
        self.pending_command_id: str | None = None
        self.pending_command_error: str | None = None
        self._command_lock = threading.Lock()

    @staticmethod
    def _wire_level(payload: Mapping[str, object], key: str) -> int:
        value = payload.get(key)
        if isinstance(value, bool) or value not in (0, 1):
            raise ValueError(f"USB stepper field {key} must be 0 or 1")
        return int(value)

    @classmethod
    def decode_status_line(
        cls,
        line: str,
    ) -> dict[str, float | int | bool | str | None]:
        """Expand one version-1 compact firmware status line."""

        try:
            payload = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError("USB stepper status is not valid JSON") from exc
        if not isinstance(payload, dict):
            raise ValueError("USB stepper status must be a JSON object")
        if payload.get("v") != 1 or payload.get("t") != "s":
            raise ValueError("unsupported USB stepper status version or type")

        sequence = payload.get("q")
        if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 0:
            raise ValueError("USB stepper field q must be a non-negative integer")
        d4 = cls._wire_level(payload, "d4")
        d5 = cls._wire_level(payload, "d5")
        d6 = cls._wire_level(payload, "d6")
        d8 = cls._wire_level(payload, "d8")
        limit_diagnostics_value = payload.get("lx")
        limit_filter_capable = limit_diagnostics_value is not None
        if limit_filter_capable:
            if (
                isinstance(limit_diagnostics_value, bool)
                or not isinstance(limit_diagnostics_value, int)
                or limit_diagnostics_value < 0
                or limit_diagnostics_value > 0xFFFFFFF
            ):
                raise ValueError("USB stepper field lx must be in 0..268435455")
            direction_filter_capable = bool(
                limit_diagnostics_value & (1 << 27)
            )
            if limit_diagnostics_value > 0x3FFFF and not direction_filter_capable:
                raise ValueError(
                    "USB stepper field lx extended bits require D5 capability"
                )
            direction_qualified_high = (
                bool(limit_diagnostics_value & (1 << 26))
                if direction_filter_capable
                else d5 == 1
            )
            direction_glitch_count = (
                (limit_diagnostics_value >> 18) & 0xFF
                if direction_filter_capable
                else None
            )
            positive_active = bool(limit_diagnostics_value & (1 << 17))
            negative_active = bool(limit_diagnostics_value & (1 << 16))
            positive_limit_glitch_count = (limit_diagnostics_value >> 8) & 0xFF
            negative_limit_glitch_count = limit_diagnostics_value & 0xFF
        else:
            # Older firmware had no input qualifier and used each raw level
            # directly for its active state.
            positive_active = d6 == 0
            negative_active = d8 == 0
            positive_limit_glitch_count = None
            negative_limit_glitch_count = None
            direction_filter_capable = False
            direction_qualified_high = d5 == 1
            direction_glitch_count = None
        positive_latched = cls._wire_level(payload, "lp") == 1
        negative_latched = cls._wire_level(payload, "ln") == 1
        blocked = cls._wire_level(payload, "b") == 1
        reason_value = payload.get("r")
        if not isinstance(reason_value, str) or len(reason_value) > 40:
            raise ValueError("USB stepper field r must be a short string")
        speed_value = payload.get("sps")
        if isinstance(speed_value, bool) or not isinstance(speed_value, (int, float)):
            raise ValueError("USB stepper field sps must be numeric")
        speed_sps = float(speed_value)
        if not math.isfinite(speed_sps):
            raise ValueError("USB stepper field sps must be finite")
        configured_speed_value = payload.get("csps")
        speed_command_capable = configured_speed_value is not None
        if speed_command_capable:
            if (
                isinstance(configured_speed_value, bool)
                or not isinstance(configured_speed_value, (int, float))
            ):
                raise ValueError("USB stepper field csps must be numeric")
            configured_speed_sps = float(configured_speed_value)
            minimum_sps = round(DEFAULT_STEPPER_MIN_SPEED_MM_S * stepper_steps_per_mm(cls.mode))
            if (
                not math.isfinite(configured_speed_sps)
                or configured_speed_sps < minimum_sps
                or configured_speed_sps > DEFAULT_STEPPER_MAX_SPEED_SPS
            ):
                raise ValueError(
                    "USB stepper field csps must be in "
                    f"{minimum_sps}.."
                    f"{DEFAULT_STEPPER_MAX_SPEED_SPS}"
                )
        else:
            # Backward-compatible decoding keeps the currently uploaded T4A
            # firmware observable, but speed commands remain disabled until a
            # T4B status containing csps proves the new firmware is running.
            configured_speed_sps = abs(speed_sps)

        measured_pulse_rate_value = payload.get("aps")
        pulse_measurement_capable = measured_pulse_rate_value is not None
        if pulse_measurement_capable:
            if (
                isinstance(measured_pulse_rate_value, bool)
                or not isinstance(measured_pulse_rate_value, int)
                or measured_pulse_rate_value < 0
            ):
                raise ValueError(
                    "USB stepper field aps must be a non-negative integer"
                )
            measured_pulse_rate_sps: int | None = measured_pulse_rate_value
            measured_speed_mm_s: float | None = round(
                measured_pulse_rate_sps / stepper_steps_per_mm(cls.mode),
                4,
            )
        else:
            measured_pulse_rate_sps = None
            measured_speed_mm_s = None

        dro_keys = ("dc", "df", "dr", "dd", "da", "dq", "dx")
        dro_input_keys = ("dpwm", "dstat", "dedge")
        dro_pwm_raw = dro_status_raw = dro_edge_count = None
        if any(key in payload for key in dro_input_keys):
            if not all(key in payload for key in dro_input_keys):
                raise ValueError("USB DRO input diagnostics must be provided together")
            dro_pwm_raw = "HIGH" if cls._wire_level(payload, "dpwm") else "LOW"
            dro_status_raw = "HIGH" if cls._wire_level(payload, "dstat") else "LOW"
            dro_edge_count = payload["dedge"]
            if type(dro_edge_count) is not int or not 0 <= dro_edge_count <= 0xFFFFFFFF:
                raise ValueError("USB DRO edge count must be a non-negative 32-bit integer")
        dro_acquired_ms = payload.get("dt")
        if dro_acquired_ms is not None and (type(dro_acquired_ms) is not int or not 0 <= dro_acquired_ms <= 0xFFFFFFFF):
            raise ValueError("USB DRO acquisition timestamp must be an unsigned 32-bit integer")
        dro_capable = all(key in payload for key in dro_keys)
        if any(key in payload for key in dro_keys) and not dro_capable:
            raise ValueError("USB DRO status fields must be provided together")
        if dro_capable:
            if cls._wire_level(payload, "dc") != 1:
                raise ValueError("USB stepper field dc must be 1 when present")
            dro_fresh = cls._wire_level(payload, "df") == 1
            dro_position_raw = payload.get("dr")
            dro_displacement_raw = payload.get("dd")
            dro_age_ms = payload.get("da")
            dro_valid_frames = payload.get("dq")
            dro_diagnostics = payload.get("dx")
            for key, value in (
                ("dr", dro_position_raw),
                ("dd", dro_displacement_raw),
                ("da", dro_age_ms),
                ("dq", dro_valid_frames),
                ("dx", dro_diagnostics),
            ):
                if isinstance(value, bool) or not isinstance(value, int):
                    raise ValueError(f"USB stepper field {key} must be an integer")
            if not -(2**31) <= dro_position_raw <= 2**31 - 1:
                raise ValueError("USB stepper field dr must fit a signed 32-bit integer")
            if not -(2**31) <= dro_displacement_raw <= 2**31 - 1:
                raise ValueError("USB stepper field dd must fit a signed 32-bit integer")
            if not -1 <= dro_age_ms <= 2**31 - 1:
                raise ValueError("USB stepper field da must be -1..2147483647")
            if not 0 <= dro_valid_frames <= 0xFFFFFFFF:
                raise ValueError("USB stepper field dq must be 0..4294967295")
            if not 0 <= dro_diagnostics <= 0xFFFF:
                raise ValueError("USB stepper field dx must be 0..65535")
            if dro_valid_frames == 0 and (dro_age_ms != -1 or dro_fresh):
                raise ValueError("USB DRO cannot be fresh before its first valid frame")
            if dro_valid_frames > 0 and dro_age_ms < 0:
                raise ValueError("USB DRO sample age is missing after a valid frame")
            dro_position_mm = round(dro_position_raw / 100.0, 2) if dro_valid_frames else None
            dro_displacement_mm = round(dro_displacement_raw / 100.0, 2) if dro_valid_frames else None
            dro_rejected_frames: int | None = (dro_diagnostics >> 8) & 0xFF
            dro_dropped_frames: int | None = dro_diagnostics & 0xFF
        else:
            dro_fresh = False
            dro_position_mm = None
            dro_displacement_mm = None
            dro_age_ms = None
            dro_valid_frames = None
            dro_rejected_frames = None
            dro_dropped_frames = None

        direction_sign_value = payload.get("ds")
        if direction_sign_value is not None:
            if (
                isinstance(direction_sign_value, bool)
                or not isinstance(direction_sign_value, int)
                or direction_sign_value not in (-1, 1)
            ):
                raise ValueError("USB stepper field ds must be -1 or 1")
            direction_sign = int(direction_sign_value)
        else:
            # T4A/T4B firmware without a ds field used the normal mapping.
            direction_sign = 1
        # ds is retained as read-only compatibility telemetry. Runtime direction
        # inversion was removed because it could reverse physical travel without
        # reversing the D6/D8 interlock selection.
        direction_command_capable = False
        direction_calibration_safe = direction_sign == 1

        estop_capable = "e" in payload
        estop_latched = (
            cls._wire_level(payload, "e") == 1 if estop_capable else False
        )
        brushless_motor_capable = "bo" in payload
        brushless_motor_on = (
            cls._wire_level(payload, "bo") == 1
            if brushless_motor_capable
            else False
        )
        brushless_motor_variable_capable = "bp" in payload
        if brushless_motor_variable_capable and not brushless_motor_capable:
            raise ValueError("USB stepper field bp requires brushless field bo")
        if brushless_motor_variable_capable:
            brushless_motor_setpoint_us = cls._brushless_pulse_us(
                payload.get("bp")
            )
        else:
            # The first D12 firmware revision had a fixed 1200 us ON pulse.
            brushless_motor_setpoint_us = (
                DEFAULT_BRUSHLESS_PULSE_US
                if brushless_motor_capable
                else None
            )
        if estop_latched and brushless_motor_on:
            raise ValueError(
                "USB stepper cannot report brushless motor ON while E-STOP is latched"
            )

        driver_enable_capable = "en" in payload
        driver_enabled = (
            cls._wire_level(payload, "en") == 1
            if driver_enable_capable
            else None
        )
        if driver_enabled and (blocked or estop_latched):
            raise ValueError(
                "USB stepper cannot report driver enabled while interlocked"
            )

        unified_timer_capable = "ut" in payload
        if unified_timer_capable and cls._wire_level(payload, "ut") != 1:
            raise ValueError("USB stepper field ut must be 1 when present")

        owner_value = payload.get("o")
        owner_capable = owner_value is not None
        if owner_capable:
            if (
                isinstance(owner_value, bool)
                or not isinstance(owner_value, int)
                or owner_value not in (0, 1, 2)
            ):
                raise ValueError("USB stepper field o must be 0, 1, or 2")
            transport_owner = {0: "none", 1: "usb", 2: "network"}[owner_value]
        else:
            transport_owner = None

        position_keys = ("m", "h", "a", "mv", "st", "p", "g", "c")
        position_command_capable = all(key in payload for key in position_keys)
        if any(key in payload for key in position_keys) and not position_command_capable:
            raise ValueError("USB position status fields must be provided together")
        if position_command_capable:
            mode_wire = cls._wire_level(payload, "m")
            homed = cls._wire_level(payload, "h") == 1
            boot_armed = cls._wire_level(payload, "a") == 1
            moving_wire = cls._wire_level(payload, "mv") == 1
            state_wire = payload.get("st")
            position_steps = payload.get("p")
            target_steps = payload.get("g")
            command_number = payload.get("c")
            if (
                isinstance(state_wire, bool)
                or not isinstance(state_wire, int)
                or state_wire not in range(10)
            ):
                raise ValueError("USB stepper field st must be in 0..9")
            for key, value in (("p", position_steps), ("g", target_steps)):
                if isinstance(value, bool) or not isinstance(value, int):
                    raise ValueError(f"USB stepper field {key} must be an integer")
            if (
                isinstance(command_number, bool)
                or not isinstance(command_number, int)
                or command_number < 0
                or command_number > 65535
            ):
                raise ValueError("USB stepper field c must be in 0..65535")
            control_mode = "web_position" if mode_wire == 1 else "local_velocity"
            state = {
                0: "manual_stopped",
                1: "manual_moving",
                2: "unhomed",
                3: "homing",
                4: "moving",
                5: "ready",
                6: "completed",
                7: "aborted",
                8: "limit_blocked",
                9: "emergency_stop",
            }[int(state_wire)]
            moving = moving_wire
            # The firmware counters are intentionally not promoted as physical
            # position. Relative motion is open-loop; only D6/D8 are used for
            # travel safety decisions.
            position_mm = None
            target_mm = None
            remaining_mm = None
            command_id = (
                f"{cls.mode}-{int(command_number):05d}"
                if int(command_number)
                else None
            )
        else:
            control_mode = "local_velocity"
            homed = False
            moving_wire = False
            position_mm = None
            target_mm = None
            remaining_mm = None
            command_id = None
            boot_armed = True

        local_enabled = d4 == 0 and boot_armed and not estop_latched
        manual_direction = (
            "forward" if direction_qualified_high else "reverse"
        )
        logical_speed_sps = speed_sps * direction_sign
        if estop_latched:
            moving = False
            state = "emergency_stop"
            logical_speed_sps = 0.0
            blocked = True
            reason_value = "emergency_stop"
        if not position_command_capable:
            moving = local_enabled and not blocked and abs(logical_speed_sps) > 1e-9
            if blocked:
                state = "limit_blocked"
            elif moving:
                state = "manual_moving"
            else:
                state = "manual_stopped"
        if logical_speed_sps > 0:
            direction = "positive"
        elif logical_speed_sps < 0:
            direction = "negative"
        elif (
            position_command_capable
            and moving
            and isinstance(position_mm, (int, float))
            and isinstance(target_mm, (int, float))
            and target_mm != position_mm
        ):
            direction = "positive" if target_mm > position_mm else "negative"
        elif position_command_capable and state == "homing":
            direction = "negative"
        else:
            direction = "none"

        return {
            "stepper_local_enabled": local_enabled,
            "stepper_command_capable": position_command_capable,
            "stepper_speed_command_capable": speed_command_capable,
            "stepper_direction_command_capable": direction_command_capable,
            "stepper_direction_calibration_safe": direction_calibration_safe,
            "stepper_driver_enable_capable": driver_enable_capable,
            "stepper_driver_enabled": driver_enabled,
            "stepper_unified_timer_capable": unified_timer_capable,
            "stepper_mode_command_capable": position_command_capable,
            "stepper_home_capable": position_command_capable,
            "stepper_estop_capable": estop_capable,
            "stepper_estop_latched": estop_latched,
            "stepper_brushless_motor_capable": brushless_motor_capable,
            "stepper_brushless_motor_variable_capable": (
                brushless_motor_variable_capable
            ),
            "stepper_brushless_motor_on": brushless_motor_on,
            "stepper_brushless_motor_pulse_us": (
                brushless_motor_setpoint_us
                if brushless_motor_on
                else MIN_BRUSHLESS_PULSE_US if brushless_motor_capable
                else None
            ),
            "stepper_brushless_motor_setpoint_us": (
                brushless_motor_setpoint_us
            ),
            "stepper_control_owner": (
                (
                    f"web_position_{transport_owner}"
                    if control_mode == "web_position" and transport_owner != "none"
                    else f"manual_d4_d5+{transport_owner}_control"
                    if transport_owner != "none"
                    else "none"
                )
                if owner_capable
                else "web_position_usb"
                if position_command_capable and control_mode == "web_position"
                else "manual_d4_d5+usb_control"
                if position_command_capable
                else "manual_d4_d5+usb_speed"
                if speed_command_capable
                else "manual_switches"
            ),
            "stepper_control_mode": control_mode,
            "stepper_homed": homed,
            "stepper_boot_armed": boot_armed,
            "stepper_authorized_direction": manual_direction,
            "stepper_moving": moving,
            "stepper_state": state,
            "stepper_direction": direction,
            "stepper_position_mm": position_mm,
            "stepper_target_mm": target_mm,
            "stepper_remaining_mm": remaining_mm,
            "stepper_speed_mm_s": round(
                logical_speed_sps / stepper_steps_per_mm(cls.mode),
                4,
            ),
            "stepper_command_speed_mm_s": round(
                configured_speed_sps / stepper_steps_per_mm(cls.mode),
                4,
            ),
            "stepper_pulse_measurement_capable": pulse_measurement_capable,
            "stepper_measured_pulse_rate_sps": measured_pulse_rate_sps,
            "stepper_measured_speed_mm_s": measured_speed_mm_s,
            "stepper_dro_capable": dro_capable,
            "stepper_dro_fresh": dro_fresh,
            "stepper_dro_position_mm": dro_position_mm,
            "stepper_dro_displacement_mm": dro_displacement_mm,
            "stepper_dro_sample_age_ms": dro_age_ms,
            "stepper_dro_acquired_ms": dro_acquired_ms,
            "stepper_dro_valid_frame_count": dro_valid_frames,
            "stepper_dro_rejected_frame_count": dro_rejected_frames,
            "stepper_dro_dropped_frame_count": dro_dropped_frames,
            "stepper_dro_pwm_raw": dro_pwm_raw,
            "stepper_dro_status_raw": dro_status_raw,
            "stepper_dro_edge_count": dro_edge_count,
            "stepper_acceleration_mm_s2": (
                DEFAULT_STEPPER_ACCELERATION_MM_S2
                if position_command_capable
                else None
            ),
            "stepper_command_id": command_id,
            "stepper_positive_limit_active": positive_active,
            "stepper_negative_limit_active": negative_active,
            "stepper_positive_limit_latched": positive_latched,
            "stepper_negative_limit_latched": negative_latched,
            "stepper_positive_limit_input": "D6",
            "stepper_negative_limit_input": "D8",
            "stepper_limit_filter_capable": limit_filter_capable,
            "stepper_limit_qualification_ms": (
                DEFAULT_STEPPER_LIMIT_QUALIFICATION_MS
                if limit_filter_capable
                else None
            ),
            "stepper_positive_limit_glitch_count": positive_limit_glitch_count,
            "stepper_negative_limit_glitch_count": negative_limit_glitch_count,
            "stepper_direction_filter_capable": direction_filter_capable,
            "stepper_direction_qualification_ms": (
                DEFAULT_STEPPER_DIRECTION_QUALIFICATION_MS
                if direction_filter_capable
                else None
            ),
            "stepper_direction_glitch_count": direction_glitch_count,
            "stepper_d6_raw": "LOW" if d6 == 0 else "HIGH",
            "stepper_d8_raw": "LOW" if d8 == 0 else "HIGH",
            "stepper_d4_raw": "LOW" if d4 == 0 else "HIGH",
            "stepper_d5_raw": "LOW" if d5 == 0 else "HIGH",
            "stepper_d5_qualified": (
                "HIGH" if direction_qualified_high else "LOW"
            ),
            "stepper_manual_direction": manual_direction,
            "stepper_direction_mapping": (
                "inverted" if direction_sign == -1 else "normal"
            ),
            "stepper_blocked": blocked,
            "stepper_blocked_reason": reason_value,
            "stepper_status_sequence": sequence,
            "stepper_transport_error": None,
            "stepper_position_semantics": (
                "open_loop_counter_not_exposed"
                if position_command_capable
                else "unavailable_manual_velocity"
            ),
            "stepper_travel_min_mm": None,
            "stepper_travel_max_mm": None,
            "stepper_fault": (
                "unsafe_direction_calibration"
                if not direction_calibration_safe
                else
                reason_value
                if blocked or state in ("aborted", "limit_blocked", "emergency_stop")
                else None
            ),
        }

    def _open(self, elapsed_s: float) -> bool:
        if self._fd is not None:
            return True
        if elapsed_s + 1e-9 < self._next_open_attempt_s:
            return False
        self._next_open_attempt_s = elapsed_s + 1.0
        if termios is None:
            self.last_error = ("USB serial is unavailable on this platform; "
                               "use Ethernet (--stepper-source controllino)")
            return False
        fd: int | None = None
        try:
            fd = os.open(self._usb_port_to_open(), os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
            attributes = termios.tcgetattr(fd)
            attributes[0] = 0
            attributes[1] = 0
            attributes[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
            attributes[3] = 0
            attributes[4] = attributes[5] = getattr(termios, f"B{self.baud}")
            attributes[6][termios.VMIN] = 0
            attributes[6][termios.VTIME] = 0
            termios.tcsetattr(fd, termios.TCSANOW, attributes)
        except OSError as exc:
            if fd is not None:
                os.close(fd)
            self.last_error = f"{self.port}: {exc.strerror or exc}"
            return False
        assert fd is not None
        self._fd = fd
        self._motion_connection += 1
        self._buffer = b""
        self.last_error = None
        return True

    def _usb_port_to_open(self) -> str:
        return self.port

    def close(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None
            self._motion_connection += 1

    def _disconnect(self, message: str) -> None:
        self.close()
        self.last_error = message

    def status(self) -> Mapping[str, float | int | bool | str | None]:
        if self._last_values is not None:
            values = dict(self._last_values)
        else:
            values = {field: None for field in self.expected_fields}
            values["stepper_command_capable"] = False
            values["stepper_speed_command_capable"] = False
            values["stepper_direction_command_capable"] = False
            values["stepper_mode_command_capable"] = False
            values["stepper_home_capable"] = False
            values["stepper_estop_capable"] = False
            values["stepper_estop_latched"] = False
            values["stepper_brushless_motor_capable"] = False
            values["stepper_brushless_motor_variable_capable"] = False
            values["stepper_brushless_motor_on"] = False
            values["stepper_control_owner"] = "manual_switches"
        values["stepper_transport_error"] = self.last_error
        return values

    @classmethod
    def _manual_speed_sps(cls, speed_mm_s: object) -> int:
        speed = finite_number(speed_mm_s, "speed_mm_s")
        if speed < DEFAULT_STEPPER_MIN_SPEED_MM_S or speed > DEFAULT_STEPPER_MAX_SPEED_MM_S:
            raise ValueError(
                f"speed_mm_s must be from {DEFAULT_STEPPER_MIN_SPEED_MM_S:g} through "
                f"{DEFAULT_STEPPER_MAX_SPEED_MM_S:g}"
            )
        return int(round(speed * stepper_steps_per_mm(cls.mode)))

    @staticmethod
    def _brushless_pulse_us(pulse_us: object) -> int:
        if isinstance(pulse_us, bool):
            raise ValueError("pulse_us must be an integer from 1000 through 2000")
        try:
            pulse = int(pulse_us)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "pulse_us must be an integer from 1000 through 2000"
            ) from exc
        if pulse != pulse_us or not MIN_BRUSHLESS_PULSE_US <= pulse <= MAX_BRUSHLESS_PULSE_US:
            raise ValueError("pulse_us must be an integer from 1000 through 2000")
        return pulse

    _finite_number = staticmethod(finite_number)

    def _require_connected(self) -> dict[str, float | int | bool | str | None]:
        if not self._transport_connected() or self._last_values is None:
            raise RuntimeError(f"{self.mode} stepper is not connected")
        return self._last_values

    def _transport_connected(self) -> bool:
        return self._fd is not None

    def _write_command(self, command: bytes, description: str) -> None:
        # Serialize complete command lines. E-STOP bypasses the dashboard's
        # cross-source poll lock, so it may race another HTTP command at this
        # boundary; each line must still reach the firmware intact.
        with self._command_lock:
            if (intent := current_motion()) is not None:
                intent.check()
            self.pending_command_error = None
            if self._fd is None:
                raise RuntimeError("USB stepper is not connected")
            try:
                written = os.write(self._fd, command)
            except (BlockingIOError, OSError) as exc:
                self._disconnect(f"{self.port}: {getattr(exc, 'strerror', None) or exc}")
                raise RuntimeError(f"USB stepper {description} command failed") from exc
            if written != len(command):
                self._disconnect(f"{self.port}: incomplete USB command write")
                raise RuntimeError(f"USB stepper {description} command was incomplete")
            if intent is not None:
                intent.order.record(intent, "sent", command=command.decode("ascii").strip(), transport="usb")
            _command_sent()

    def _write_motion_command(self, command: bytes, description: str,
                              values: Mapping[str, object]) -> None:
        intent = current_motion()
        if intent is not None:
            intent.check()
        if self.mode == "controllino":
            epoch = intent.epoch if intent is not None else values.get("stepper_motion_epoch")
            if type(epoch) is not int or not 1 <= epoch <= 0xFFFFFFFF:
                raise RuntimeError("Update Controllino firmware to 1.6.5 before starting motion; Stop remains available")
            command = command.rstrip(b"\r\n") + f"|{epoch}\n".encode("ascii")
        self._write_command(command, description)

    def set_speed(self, speed_mm_s: object) -> Mapping[str, float | int | bool | str | None]:
        """Set manual-mode speed without starting or choosing motion."""

        speed_sps = self._manual_speed_sps(speed_mm_s)
        values = self._require_connected()
        if values.get("stepper_estop_latched"):
            raise RuntimeError("reset the software E-STOP before changing speed")
        if not values.get("stepper_speed_command_capable"):
            raise RuntimeError(
                f"Yún firmware does not support {self.mode} speed tuning"
            )
        if values.get("stepper_d4_raw") != "HIGH":
            raise RuntimeError("turn D4 OFF before changing manual speed")
        self._write_command(f"V1 S{speed_sps}\n".encode("ascii"), "speed")
        return self.status()

    def set_control_mode(
        self,
        web_position: object,
    ) -> Mapping[str, float | int | bool | str | None]:
        if not isinstance(web_position, bool):
            raise ValueError("web_position must be true or false")
        values = self._require_connected()
        if values.get("stepper_estop_latched"):
            raise RuntimeError("reset the software E-STOP before changing control mode")
        if not values.get("stepper_direction_calibration_safe"):
            raise RuntimeError("replace unsafe legacy direction-mapping firmware")
        if not values.get("stepper_mode_command_capable"):
            raise RuntimeError("Yún firmware does not support control modes")
        if values.get("stepper_d4_raw") != "HIGH" or values.get("stepper_moving"):
            raise RuntimeError("turn D4 OFF and stop motion before changing mode")
        self._write_command(
            f"V1 M{1 if web_position else 0}\n".encode("ascii"),
            "mode",
        )
        return self.status()

    def home(self, speed_mm_s: object = None) -> Mapping[str, float | int | bool | str | None]:
        values = self._require_connected()
        if values.get("stepper_estop_latched"):
            raise RuntimeError("reset the software E-STOP before Home")
        if not values.get("stepper_direction_calibration_safe"):
            raise RuntimeError("replace unsafe legacy direction-mapping firmware")
        if not values.get("stepper_home_capable"):
            raise RuntimeError("Yún firmware does not support Home")
        if values.get("stepper_control_mode") != "web_position":
            raise RuntimeError("select Web Position mode before Home")
        if self.mode.startswith("controllino"):
            if values.get("stepper_moving") or values.get("stepper_driver_enabled") or values.get("stepper_state") == "homing":
                raise RuntimeError("stepper is busy")
            sps = self._manual_speed_sps(speed_mm_s)
            self._write_motion_command(f"V1 H{sps}\n".encode("ascii"), "Home", values)
            return self.status()
        if not values.get("stepper_local_enabled"):
            raise RuntimeError("turn D4 ON to arm Home")
        if values.get("stepper_authorized_direction") != "reverse":
            raise RuntimeError("D5 must authorize Reverse for Home")
        if values.get("stepper_moving"):
            raise RuntimeError("stepper is busy")
        self._write_command(b"V1 H\n", "Home")
        return self.status()

    def emergency_stop(self) -> Mapping[str, float | int | bool | str | None]:
        """Latch the firmware software E-STOP in either control mode."""

        values = self._require_connected()
        if not values.get("stepper_estop_capable"):
            raise RuntimeError("Yún firmware does not support software E-STOP")
        self._write_command(b"V1 E1\n", "software E-STOP")
        return self.status()

    def set_brushless_motor(
        self,
        on: object,
    ) -> Mapping[str, float | int | bool | str | None]:
        """Select D12 ESC OFF/ON output without changing stepper motion."""

        if not isinstance(on, bool):
            raise ValueError("brushless motor state must be true or false")
        values = self._require_connected()
        if not values.get("stepper_brushless_motor_capable"):
            raise RuntimeError(
                "Yún firmware does not support brushless motor control"
            )
        if on and values.get("stepper_estop_latched"):
            raise RuntimeError(
                "reset the software E-STOP before starting the brushless motor"
            )
        self._write_command(
            b"V1 B1\n" if on else b"V1 B0\n",
            "brushless motor",
        )
        return self.status()

    def set_brushless_pulse_us(
        self,
        pulse_us: object,
    ) -> Mapping[str, float | int | bool | str | None]:
        """Configure the D12 ESC ON pulse width."""

        pulse = self._brushless_pulse_us(pulse_us)
        values = self._require_connected()
        if not values.get("stepper_brushless_motor_variable_capable"):
            raise RuntimeError(
                "Yún firmware does not support brushless pulse-width control"
            )
        self._write_command(
            f"V1 P{pulse}\n".encode("ascii"),
            "brushless pulse width",
        )
        return self.status()

    def reset_emergency_stop(self) -> Mapping[str, float | int | bool | str | None]:
        """Reset the firmware latch only with physical D4 OFF."""

        values = self._require_connected()
        if not values.get("stepper_estop_capable"):
            raise RuntimeError("Yún firmware does not support software E-STOP")
        if values.get("stepper_d4_raw") != "HIGH":
            raise RuntimeError("turn D4 OFF before resetting the software E-STOP")
        if values.get("stepper_moving"):
            raise RuntimeError("stop motion before resetting the software E-STOP")
        self._write_command(b"V1 E0\n", "software E-STOP reset")
        return self.status()

    def move(
        self,
        distance_mm: object,
        speed_mm_s: object,
        command_id: object | None = None,
    ) -> Mapping[str, float | int | bool | str | None]:
        distance = self._finite_number(distance_mm, "distance_mm")
        validate_stepper_move(abs(distance), speed_mm_s, mode=self.mode)
        speed_sps = self._manual_speed_sps(speed_mm_s)
        delta_steps = int(round(distance * stepper_steps_per_mm(self.mode)))

        values = self._require_connected()
        if values.get("stepper_estop_latched"):
            raise RuntimeError("reset the software E-STOP before moving")
        if not values.get("stepper_direction_calibration_safe"):
            raise RuntimeError("replace unsafe legacy direction-mapping firmware")
        if not values.get("stepper_command_capable"):
            raise RuntimeError("Yún firmware does not support bounded moves")
        if values.get("stepper_control_mode") != "web_position":
            raise RuntimeError("select Web Position mode before moving")
        if values.get("stepper_moving"):
            raise RuntimeError("stepper is busy")
        self._validate_move_authority(values, delta_steps)

        if command_id is None:
            resolved_name = f"{self.mode}-{self._next_command_id:05d}"
        else:
            resolved_name = str(command_id).strip()
            if not resolved_name or len(resolved_name) > 64:
                raise ValueError("command_id must contain 1 to 64 characters")
        wire_id = self._next_command_id
        self._next_command_id = 1 if wire_id >= 65535 else wire_id + 1
        self._command_names[wire_id] = resolved_name
        self.pending_command_id = resolved_name
        command = f"V1 G{delta_steps},{speed_sps},{wire_id}\n".encode("ascii")
        self._write_motion_command(command, "move", values)
        return dict(self.status(), command_id=resolved_name)

    def _validate_move_authority(
        self,
        values: Mapping[str, float | int | bool | str | None],
        delta_steps: int,
    ) -> None:
        """Apply the physical Yún direction/limit interlocks before a move."""

        if not values.get("stepper_local_enabled"):
            raise RuntimeError("turn D4 ON to arm the move")
        requested_direction = "forward" if delta_steps > 0 else "reverse"
        if values.get("stepper_authorized_direction") != requested_direction:
            raise RuntimeError(
                f"D5 must authorize {requested_direction.title()} for this move"
            )
        self._validate_directional_limits(values, delta_steps)

    def _validate_directional_limits(self, values: Mapping[str, object], delta_steps: int) -> None:
        """Respect reported directional limits for either controller transport."""
        use_latches = self.mode != "controllino"
        if delta_steps > 0 and (
            values.get("stepper_positive_limit_active")
            or (use_latches and values.get("stepper_positive_limit_latched"))
        ):
            raise RuntimeError("positive limit blocks positive motion")
        if delta_steps < 0 and (
            values.get("stepper_negative_limit_active")
            or (use_latches and values.get("stepper_negative_limit_latched"))
        ):
            raise RuntimeError("negative limit blocks negative motion")

    def stop(self) -> Mapping[str, float | int | bool | str | None]:
        values = self._require_connected()
        if not values.get("stepper_command_capable"):
            raise RuntimeError("Yún firmware does not support web Stop")
        if values.get("stepper_control_mode") != "web_position" and self.mode != "controllino":
            raise RuntimeError("web Stop is available only in Web Position mode")
        self._write_command(b"V1 X\n", "Stop")
        return self.status()

    def _resolve_command_id(self, values: dict[str, float | int | bool | str | None]) -> None:
        """Translate this adapter's wire ID back to the caller's command ID."""
        decoded = values.get("stepper_command_id")
        prefix = f"{self.mode}-"
        if not isinstance(decoded, str) or not decoded.startswith(prefix):
            return
        try:
            wire_id = int(decoded[len(prefix):])
        except ValueError:
            return
        resolved = self._command_names.get(wire_id)
        if resolved is not None:
            values["stepper_command_id"] = resolved
            if resolved == self.pending_command_id:
                self.pending_command_id = None

    def _receive_ack(self, payload: dict[str, object]) -> None:
        self.pending_command_error = None if payload.get("ok") == 1 else str(payload.get("e", "rejected"))

    def _decode_stream_line(self, raw: bytes) -> dict[str, float | int | bool | str | None] | None:
        """One V1 line decoder shared by serial and native TCP transports."""
        line = raw.decode("utf-8", errors="replace").strip()
        if line.startswith("Command rejected:"):
            self.pending_command_error = line.removeprefix("Command rejected:").strip()
            return None
        if not line.startswith("{"):
            return None
        payload = json.loads(line)
        if isinstance(payload, dict) and payload.get("v") == 1 and payload.get("t") == "a":
            self._receive_ack(payload)
            return None
        values = self.decode_status_line(line)
        self._resolve_command_id(values)
        return values

    def poll(self, elapsed_s: float) -> SourceReading | None:
        if not self._open(elapsed_s):
            return None
        assert self._fd is not None
        latest: dict[str, float | int | bool | str | None] | None = None
        try:
            while True:
                chunk = os.read(self._fd, 4096)
                if not chunk:
                    break
                self._buffer += chunk
                if len(self._buffer) > 16384:
                    self._buffer = self._buffer[-8192:]
        except BlockingIOError:
            pass
        except OSError as exc:
            self._disconnect(f"{self.port}: {exc.strerror or exc}")
            return None

        while b"\n" in self._buffer:
            raw_line, self._buffer = self._buffer.split(b"\n", 1)
            try:
                values = self._decode_stream_line(raw_line)
            except ValueError as exc:
                self.last_error = str(exc)
                continue
            if values is not None:
                latest = values
        if latest is None:
            return None
        self.last_error = None
        self._last_values = latest
        return SourceReading(self.name, self.mode, elapsed_s, latest)


class BackgroundStepperSource(UsbStepperSource):
    """Shared status cache and lifecycle for transports with an independent reader."""

    def __init__(self) -> None:
        super().__init__()
        self._state_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._generation = self._emitted_generation = 0

    def _transport_connected(self) -> bool:
        with self._state_lock:
            return self._last_values is not None and self.last_error is None

    def _require_connected(self) -> dict[str, float | int | bool | str | None]:
        with self._state_lock:
            if self._last_values is None or self.last_error is not None:
                raise RuntimeError(f"{self.mode} stepper is not connected")
            return dict(self._last_values)

    def _ensure_started(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run, name=f"{self.mode}-stepper-source", daemon=True)
        self._thread.start()

    def _set_error(self, message: str | None) -> None:
        with self._state_lock:
            self.last_error = message

    def status(self) -> Mapping[str, float | int | bool | str | None]:
        with self._state_lock:
            values = dict(super().status())
            if self._last_values is None:
                values["stepper_control_owner"] = "none"
            return values

    def poll(self, elapsed_s: float) -> SourceReading | None:
        self._ensure_started()
        with self._state_lock:
            if self._last_values is None or self._generation == self._emitted_generation:
                return None
            values = dict(self._last_values)
            self._emitted_generation = self._generation
        return SourceReading(self.name, self.mode, elapsed_s, values)

    def close(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=max(1.0, self.timeout + self.period_s))


class NetworkStepperSource(BackgroundStepperSource):
    """Poll and command the Yún Linux UART bridge over its trusted-LAN API.

    The Linux service only relays the existing bounded ``V1`` command lines and
    compact status JSON.  Motion, D4/D5 authority, limits, and the E-STOP latch
    remain entirely in the ATmega firmware.
    """

    mode = "network"
    status_path = "/v1/status"
    command_path = "/v1/command"

    def __init__(
        self,
        base_url: str = DEFAULT_STEPPER_NETWORK_URL,
        timeout: float = DEFAULT_STEPPER_NETWORK_TIMEOUT_S,
    ) -> None:
        normalized_url = base_url.rstrip("/")
        parsed = urlparse(normalized_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(
                "stepper network URL must be an absolute http:// or https:// URL"
            )
        if timeout <= 0:
            raise ValueError("stepper network timeout must be positive")

        super().__init__()
        self.base_url = normalized_url
        self.timeout = timeout
        self._opener = build_opener(ProxyHandler({}), _ObservedHTTPHandler(), _ObservedHTTPSHandler())

    def _decode_network_status(
        self, body: str
    ) -> dict[str, float | int | bool | str | None]:
        return self.decode_status_line(body)

    def _command_request(self, command_text: str) -> Request:
        return Request(
            f"{self.base_url}{self.command_path}",
            data=command_text.encode("ascii"),
            headers={
                "Accept": "application/json",
                "Cache-Control": "no-store",
                "Content-Type": "text/plain; charset=us-ascii",
            },
            method="POST",
        )

    @staticmethod
    def _acknowledgement_error(payload: object) -> str | None:
        if (
            isinstance(payload, dict)
            and payload.get("v") == 1
            and payload.get("type") == "ack"
            and payload.get("accepted") is True
        ):
            return None
        if isinstance(payload, dict) and isinstance(payload.get("error"), str):
            return str(payload["error"])
        return "invalid acknowledgement"

    def _fetch_status(self) -> None:
        url = f"{self.base_url}{self.status_path}"
        request = Request(
            url,
            headers={"Accept": "application/json", "Cache-Control": "no-store"},
            method="GET",
        )
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                body = response.read(4096).decode("utf-8", errors="replace").strip()
            values = self._decode_network_status(body)
        except (
            HTTPError,
            URLError,
            TimeoutError,
            OSError,
            HTTPException,
            ValueError,
        ) as exc:
            self._set_error(f"{url}: {exc}")
            return

        self._resolve_command_id(values)
        with self._state_lock:
            self._last_values = values
            self.last_error = None
            self._generation += 1

    def _run(self) -> None:
        while not self._stop_event.is_set():
            self._fetch_status()
            if self._stop_event.wait(self.period_s):
                break

    def _write_command(self, command: bytes, description: str) -> None:
        command_text = command.decode("ascii").strip()
        request = self._command_request(command_text)
        url = request.full_url
        with self._command_lock:
            self.pending_command_error = None
            try:
                with self._opener.open(request, timeout=self.timeout) as response:
                    body = response.read(1024).decode(
                        "utf-8", errors="replace"
                    ).strip()
                acknowledgement = json.loads(body)
            except HTTPError as exc:
                error_body = exc.read(1024).decode("utf-8", errors="replace").strip()
                try:
                    payload = json.loads(error_body)
                    detail = payload.get("error") if isinstance(payload, dict) else None
                except json.JSONDecodeError:
                    detail = None
                message = str(detail or exc)
                self._set_error(f"{url}: {message}")
                raise RuntimeError(
                    f"network stepper {description} command rejected: {message}"
                ) from exc
            except (
                URLError,
                TimeoutError,
                OSError,
                HTTPException,
                UnicodeError,
                json.JSONDecodeError,
            ) as exc:
                self._set_error(f"{url}: {exc}")
                raise CommandNotConfirmedError(
                    f"network stepper {description} acknowledgement not received: {exc}"
                ) from exc

            acknowledgement_error = self._acknowledgement_error(acknowledgement)
            if acknowledgement_error == "invalid acknowledgement":
                raise CommandNotConfirmedError(f"network stepper {description} acknowledgement was not recognized")
            if acknowledgement_error is not None:
                self.pending_command_error = acknowledgement_error
                raise RuntimeError(
                    f"network stepper {description} command rejected: "
                    f"{acknowledgement_error}"
                )
            self._set_error(None)


@dataclass
class _StreamRequest:
    identity: int
    frame: bytes
    sent: Future = field(default_factory=Future)
    acknowledged: Future = field(default_factory=Future)
    offset: int = 0
    motion: MotionIntent | None = None


class TcpStepperSource(BackgroundStepperSource):
    """One persistent V1 stream; its worker owns reads and bounded queued writes.

    Commands are never replayed after reconnect. Acknowledgements are correlated
    by request ID; actual state is confirmed by DeviceControls as for serial.
    """

    mode = "tcp"
    MAX_PENDING = 16
    MAX_LINE = 8192

    def __init__(self, base_url: str = DEFAULT_CONTROLLINO_NETWORK_URL,
                 timeout: float = DEFAULT_STEPPER_NETWORK_TIMEOUT_S) -> None:
        parsed = urlparse(base_url)
        if (parsed.scheme not in ("tcp", "http") or not parsed.hostname
                or parsed.path not in ("", "/") or parsed.query or parsed.fragment
                or parsed.username or parsed.password):
            raise ValueError("Controllino stream address must be tcp://host:port")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("stepper network timeout must be finite and positive")
        super().__init__()
        port = 80 if parsed.port is None else parsed.port
        if not 1 <= port <= 65535:
            raise ValueError("Controllino stream port must be between 1 and 65535")
        self.address = (parsed.hostname, port)
        self.base_url = f"tcp://{parsed.netloc}"
        self.timeout = timeout
        self._socket: socket.socket | None = None
        self._requests: dict[int, _StreamRequest] = {}
        self._outbound: deque[_StreamRequest] = deque()
        self._next_request_id = 1

    def _disconnect_stream(self, message: str) -> None:
        with self._state_lock:
            connection, self._socket = self._socket, None
            self._motion_connection += 1
            pending = list(self._requests.values())
            self._requests.clear()
            self._outbound.clear()
            # Keep measured values for value-only reading checks. last_error
            # makes this disconnected and prevents commands using cached state.
            self.last_error = message
        if connection is not None:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            connection.close()
        for request in pending:
            for future in (request.sent, request.acknowledged):
                if not future.done():
                    future.set_exception(CommandNotConfirmedError(message))

    def _validate_stream_status(self, values: Mapping[str, object]) -> None:
        pass

    def _receive_ack(self, payload: dict[str, object]) -> None:
        identity = payload.get("id")
        if type(identity) is not int:
            return
        with self._state_lock:
            request = self._requests.get(identity)
            if request is None or request.acknowledged.done():
                return  # An obsolete or unrelated ACK cannot confirm this request.
            ok = payload.get("ok")
            if type(ok) not in (int, bool) or ok not in (0, 1):
                request.acknowledged.set_exception(CommandNotConfirmedError("unrecognized stream acknowledgement"))
            elif ok:
                request.acknowledged.set_result(None)
            else:
                error = str(payload.get("e") or "rejected")
                # Synchronous ACK outcomes belong to this caller. A shared
                # rejection flag would poison other callers' state receipts.
                failure = MotionSupersededError if error == "motion_stale" else RuntimeError
                request.acknowledged.set_exception(failure(f"motion controller rejected command: {error}"))

    def _write_command(self, command: bytes, description: str) -> None:
        self._require_connected()
        line = command.rstrip(b"\r\n")
        if not line.startswith(b"V1 ") or b"\n" in line or b"\r" in line:
            raise ValueError("A stream request must contain one V1 command")
        with self._state_lock:
            intent = current_motion()
            if intent is not None:
                intent.check()
            if self._socket is None or self.last_error:
                raise RuntimeError("Controllino TCP stream is disconnected")
            self._discard_superseded_locked()
            if len(self._requests) >= self.MAX_PENDING:
                raise RuntimeError("Controllino command queue is full")
            identity = self._next_request_id
            self._next_request_id = 1 if identity == 0x7fffffff else identity + 1
            frame = f"@{identity} ".encode("ascii") + line + b"\n"
            if len(frame) > 64:
                raise ValueError("V1 command exceeds the controller's line capacity")
            request = _StreamRequest(identity, frame, motion=intent)
            self._requests[identity] = request
            self._outbound.append(request)
            self.pending_command_error = None
            if intent is not None:
                intent.order.record(intent, "queued", command=line.decode("ascii"), request_id=identity,
                                    transport="tcp")
        deadline = time.monotonic() + self.timeout
        try:
            self._wait_request(request.sent, request, deadline)
            _command_sent()  # In the caller's context, after the complete frame was sent.
            self._wait_request(request.acknowledged, request, deadline)
        except FutureTimeout as exc:
            if not request.sent.done():
                # Cancel a blocked/partial write by abandoning this connection;
                # it must never execute later or prefix a subsequent command.
                self._disconnect_stream(f"TCP {description} dispatch timed out")
            raise CommandNotConfirmedError(f"TCP {description} acknowledgement not received") from exc
        finally:
            with self._state_lock:
                self._requests.pop(identity, None)

    @staticmethod
    def _wait_request(future: Future, request: _StreamRequest, deadline: float) -> None:
        while True:
            if request.motion is not None:
                request.motion.check()
            remaining = deadline - time.monotonic()
            try:
                future.result(timeout=max(0, min(remaining, .05)))
                return
            except FutureTimeout:
                if remaining <= 0:
                    raise

    def _discard_superseded_locked(self) -> None:
        cancelled = {}
        for request in (*self._requests.values(), *self._outbound):
            if request.motion is None:
                continue
            try:
                request.motion.check()
            except MotionSupersededError as exc:
                cancelled[request.identity] = exc
                self._requests.pop(request.identity, None)
                if not request.acknowledged.done():
                    request.acknowledged.set_exception(exc)
        retained = deque()
        for request in self._outbound:
            if request.identity not in cancelled or request.offset:
                # A partial line must finish before the queued Stop; TCP
                # preserves that order. Never discard a line's suffix.
                retained.append(request)
            elif not request.sent.done():
                request.sent.set_exception(cancelled[request.identity])
        self._outbound = retained

    def _run(self) -> None:
        while not self._stop_event.is_set():
            connection = None
            try:
                connection = socket.create_connection(self.address, timeout=self.timeout)
                connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                connection.setblocking(False)
                with self._state_lock:
                    if self._stop_event.is_set():
                        connection.close()
                        break
                    self._socket = connection
                    self._motion_connection += 1
                    self.last_error = "Waiting for controller stream telemetry"
                buffer = b""
                last_status = time.monotonic()
                while not self._stop_event.is_set():
                    with self._state_lock:
                        if self._socket is not connection:
                            break
                        writing = bool(self._outbound)
                    readable, writable, _ = select.select([connection], [connection] if writing else [], [], .05)
                    if readable:
                        chunk = connection.recv(4096)
                        if not chunk:
                            raise ConnectionError("Controller closed the TCP stream")
                        buffer += chunk
                        while b"\n" in buffer:
                            line, buffer = buffer.split(b"\n", 1)
                            if len(line) > self.MAX_LINE:
                                raise ValueError("Controller stream frame is too long")
                            values = self._decode_stream_line(line)
                            if values is not None:
                                self._validate_stream_status(values)
                                with self._state_lock:
                                    self._last_values = values
                                    self.last_error = None
                                    self._generation += 1
                                last_status = time.monotonic()
                        if len(buffer) > self.MAX_LINE:
                            raise ValueError("Controller stream frame is too long")
                    if writable:
                        with self._state_lock:
                            self._discard_superseded_locked()
                            if self._socket is connection and self._outbound:
                                request = self._outbound[0]
                                try:
                                    count = connection.send(request.frame[request.offset:])
                                    if not count:
                                        raise ConnectionError("Controller stream write closed")
                                except BlockingIOError:
                                    count = 0
                                request.offset += count
                                if request.offset == len(request.frame):
                                    self._outbound.popleft()
                                    if request.motion is not None:
                                        request.motion.order.record(request.motion, "sent",
                                            command=request.frame.decode("ascii").strip(), transport="tcp")
                                    request.sent.set_result(None)
                    if time.monotonic()-last_status > self.timeout:
                        raise TimeoutError("Controller telemetry stream timed out")
            except (OSError, ValueError) as exc:
                self._disconnect_stream(f"{self.base_url}: {exc}")
            finally:
                if connection is not None:
                    connection.close()
            if self._stop_event.wait(.5):
                break

    def close(self) -> None:
        self._stop_event.set()
        self._disconnect_stream("Controller stream closed")
        super().close()


def solenoid_count(stepper_mode: str) -> int:
    return SOLENOID_COUNT if stepper_mode == "controllino" else ESP32_SOLENOID_COUNT


def solenoid_descriptors(stepper_mode: str) -> list[dict[str, object]]:
    if stepper_mode == "controllino":
        return [{**relay, "source": "stepper"} for relay in CONTROLLINO_RELAYS]
    return [{"index": i, "label": f"Solenoid {i + 1}", "source": "esp32"}
            for i in range(ESP32_SOLENOID_COUNT)]


def solenoid_source_name(index: int, stepper_mode: str) -> str:
    return "stepper" if stepper_mode == "controllino" else "esp32"


def solenoid_status(sample: Mapping[str, object]) -> dict[str, object]:
    """Normalize valve ownership/capability without losing the raw source fields."""
    status = {}
    for index in range(solenoid_count(str(sample.get("stepper_mode", "off")))):
        owner = solenoid_source_name(index, str(sample.get("stepper_mode", "off")))
        field = f"stepper_solenoid{index + 1}_on" if owner == "stepper" else f"esp32_sol{index + 1}"
        connected = sample.get(f"{owner}_connected") is True
        if owner == "stepper":
            connected = (connected and sample.get(f"stepper_solenoid{index + 1}_capable") is True
                         and not sample.get("stepper_transport_error"))
        status[f"solenoid{index + 1}_source"] = owner
        status[f"solenoid{index + 1}_connected"] = bool(connected)
        status[f"solenoid{index + 1}_on"] = sample.get(field) if connected else None
    return status


class ControllinoProtocol:
    """Machine semantics shared by USB and Ethernet; transports only move bytes."""

    mode = "controllino"  # Dashboard behavior depends on the machine, not the cable.
    expected_fields = UsbStepperSource.expected_fields + (
        "stepper_motion_epoch",
        "stepper_dro_kind", "stepper_pressure_oversampling_mask", "stepper_pressure_capable", "stepper_pressure_sample_age_ms", "stepper_pressure_sequence",
        "stepper_firmware_version", "stepper_network_protocol", "stepper_aux_kind", "stepper_aux_pin",
        "stepper_servo_capable", "stepper_servo_enabled", "stepper_servo_pulse_us",
        "stepper_servo_min_us", "stepper_servo_max_us",
        "stepper_servo_release_capable", "stepper_servo_releasing",
        "stepper_can_motor_capable", "stepper_can_motor_ready", "stepper_can_motor_active",
        "stepper_can_motor_target_rpm", "stepper_can_motor_rpm", "stepper_can_motor_current_a",
        "stepper_can_motor_temperature_c", "stepper_can_motor_fault", "stepper_can_motor_feedback_age_ms",
        "stepper_can_motor_error", "stepper_can_motor_remaining_ms", "stepper_can_motor_id",
        "stepper_can_motor_bitrate", "stepper_can_motor_max_rpm", "stepper_can_motor_max_duration_ms",
        "stepper_can_motor_stale_ms", "stepper_can_motor_command_sequence",
        "stepper_can_motor_manual_capable", "stepper_can_motor_manual_token",
        "stepper_can_motor_ramped_stop_capable",
        "stepper_can_motor_lease_ms", "stepper_can_motor_ramp_rpm_s",
        "stepper_can_motor_applied_rpm", "stepper_can_motor_max_ramp_rpm_s",
        "stepper_can_motor_default_ramp_rpm_s",
    ) + tuple("stepper_can_motor_diag_" + key for key in CUBEMARS_DIAGNOSTIC_KEYS) + pressure_fields() + tuple(
        f"stepper_solenoid{r['index'] + 1}_{suffix}" for r in CONTROLLINO_RELAYS for suffix in ("capable", "on"))

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        self._synthetic_sequence = 0
        self._cubemars_status_at: float | None = None

    def decode_status_line(
        self, body: str
    ) -> dict[str, float | int | bool | str | None]:
        try:
            payload = json.loads(body)
        except json.JSONDecodeError as exc:
            raise ValueError("Controllino status is not valid JSON") from exc
        if not isinstance(payload, dict):
            raise ValueError("Controllino status must be a JSON object")

        version = payload.get("fw")
        epoch = payload.get("mg")
        if epoch is not None and (type(epoch) is not int or not 0 <= epoch <= 0xFFFFFFFF):
            raise ValueError("Invalid Controllino motion generation")
        kind = payload.get("aux", "esc" if "bo" in payload else None)
        if version is not None and (not isinstance(version, str) or not version or len(version) > 32):
            raise ValueError("Controllino firmware version must be a short string")
        if kind not in (None, "esc", "servo", "cubemars"):
            raise ValueError("Unknown Controllino auxiliary capability")
        servo = kind == "servo"
        if servo:
            if not version or "bo" in payload or "bp" in payload:
                raise ValueError("Servo firmware requires a version and no ESC fields")
            if any(type(payload.get(key)) is not int for key in ("sv", "sp", "smin", "smax", "apin")):
                raise ValueError("Servo telemetry must contain integer state, pulse, limits and pin")
            if (payload["sv"] not in (0, 1) or not 0 < payload["smin"] < payload["smax"] < 20000
                    or not payload["smin"] <= payload["sp"] <= payload["smax"]
                    or not 0 <= payload["apin"] < 256):
                raise ValueError("Invalid servo telemetry range")
            if payload.get("e") == 1 and payload["sv"]:
                raise ValueError("Servo pulses cannot be enabled during E-STOP")
            if (type(payload.get("srel", 0)) is not int or payload.get("srel", 0) not in (0, 1)
                    or type(payload.get("sr", 0)) is not int or not 0 <= payload.get("sr", 0) <= 250):
                raise ValueError("Invalid servo release telemetry")

        can_motor = kind == "cubemars"
        manual_can = False
        ramped_stop = False
        if can_motor:
            if not version or any(key in payload for key in ("bo", "bp", "sv", "sp")):
                raise ValueError("CAN motor firmware requires a version and no ESC/servo fields")
            ranges = {"apin": (0, 255), "cb": (0, 1), "cid": (0, 255), "cbr": (1, 1000000),
                      "cr": (-CUBEMARS_PROTOCOL_MAX_RPM, CUBEMARS_PROTOCOL_MAX_RPM), "ce": (0, 1),
                      "ca": (-1, 0xFFFFFFFF), "cv": (-0x80000000, 0x7FFFFFFF),
                      "ci": (-32768, 32767), "ct": (-128, 127), "cf": (0, 255),
                      "cd": (0, CUBEMARS_PROTOCOL_MAX_DURATION_MS), "cq": (0, 0xFFFFFFFF),
                      "cmax": (1, CUBEMARS_PROTOCOL_MAX_RPM), "cdmax": (20, CUBEMARS_PROTOCOL_MAX_DURATION_MS),
                      "cstale": (1, 0xFFFFFFFF)}
            manual_ranges = {"cm": (0, 0x7FFFFFFF), "cleasems": (1, 0x7FFFFFFF),
                             "cramp": (0, CUBEMARS_PROTOCOL_MAX_RPM), "cap": (-100000, 100000),
                             "crmax": (1, CUBEMARS_PROTOCOL_MAX_RPM),
                             "crdefault": (1, CUBEMARS_PROTOCOL_MAX_RPM)}
            manual_can = any(key in payload for key in manual_ranges)
            if manual_can:
                ranges.update(manual_ranges)
            if "cstop" in payload:
                ranges["cstop"] = (0, 1)
            ramped_stop = payload.get("cstop") == 1
            if any(type(payload.get(key)) is not int or not lo <= payload[key] <= hi
                   for key, (lo, hi) in ranges.items()):
                raise ValueError("Invalid CAN motor telemetry integer or range")
            if (not isinstance(payload.get("cx"), str) or len(payload["cx"]) > 64
                    or abs(payload["cr"]) > payload["cmax"]
                    or payload["cd"] > (payload["cleasems"] if manual_can and payload["cm"] else payload["cdmax"])
                    or (payload.get("e") == 1 and payload["ce"])):
                raise ValueError("Invalid CAN motor state telemetry")
            if manual_can and (payload["cramp"] > payload["crmax"]
                    or payload["crdefault"] > payload["crmax"]
                    or (payload["cm"] and (not payload["ce"] or (not payload["cr"] and not ramped_stop) or not payload["cramp"]))
                    or (not payload["cm"] and payload["cramp"])):
                raise ValueError("Invalid manual CAN motor state telemetry")

        for relay in CONTROLLINO_RELAYS:
            key = f"sol{relay['wire_id']}"
            if key in payload and (type(payload[key]) is not int or payload[key] not in (0, 1)):
                raise ValueError(f"Controllino {key} must be 0 or 1")
        dro_kind = payload.get("dkind", "absolute_dro")
        if not isinstance(dro_kind, str) or not dro_kind or len(dro_kind) > 32:
            raise ValueError("Controllino DRO identity must be a short string")
        pressure = any(key in payload for key in ("adc", "adcage", "adcseq", "adcos", "adcq"))
        if pressure:
            adc, age, sequence = (payload.get(key) for key in ("adc", "adcage", "adcseq"))
            if (not isinstance(adc, list) or not 7 <= len(adc) <= len(PRESSURE_INPUTS)
                    or any(type(value) is not int or not 0 <= value <= 1023 for value in adc)
                    or type(age) is not int or not -1 <= age <= 0x7FFFFFFF
                    or type(sequence) is not int or not 0 <= sequence <= 0xFFFFFFFF
                    or (sequence == 0) != (age == -1)):
                raise ValueError("Invalid Controllino pressure ADC snapshot")
            mask, quarter = payload.get("adcos", 0), payload.get("adcq")
            if (type(mask) is not int or not 0 <= mask < (1 << len(adc))
                    or (mask and quarter is None)
                    or (quarter is not None and (not isinstance(quarter, list)
                        or len(quarter) != len(adc)
                        or any(type(value) is not int or not 0 <= value <= 4092 for value in quarter)))
                    or (quarter is not None and not mask)):
                raise ValueError("Invalid Controllino oversampled ADC snapshot")

        # The Controllino truthfully uses -1/0 for absent switches and DRO.
        # Adapt those unavailable inputs to the legacy decoder, then explicitly
        # remove their capabilities from the dashboard-facing result.
        self._synthetic_sequence += 1
        payload.setdefault("q", self._synthetic_sequence)
        absent_limits = []
        for pin, side in (("d6", "positive"), ("d8", "negative")):
            level = payload.get(pin)
            if type(level) is not int or level not in (-1, 0, 1):
                raise ValueError(f"Controllino {pin} must be -1, 0, or 1")
            if level == -1:
                absent_limits.append((pin, side))
                payload[pin] = 1
        if absent_limits:
            payload.pop("lx", None)
        limit_pins = ("lppin", "lnpin")
        if any(key in payload for key in limit_pins):
            pins = [payload.get(key) for key in limit_pins]
            if (any(type(pin) is not int or not 0 <= pin <= 79 for pin in pins)
                    or pins[0] == pins[1] or absent_limits):
                raise ValueError("Controllino limit pins must be distinct available Arduino inputs")
        if payload.get("dc") == 0:
            for key in ("dc", "df", "dr", "dd", "da", "dq", "dx"):
                payload.pop(key, None)
        if "hc" in payload and (type(payload["hc"]) is not int or payload["hc"] not in (0, 1)):
            raise ValueError("Invalid homing capability")
        values = super().decode_status_line(json.dumps(payload))
        values.update(
            {
                "stepper_firmware_version": version,
                "stepper_motion_epoch": epoch,
                "stepper_network_protocol": payload.get("net"),
                "stepper_aux_kind": kind,
                "stepper_aux_pin": payload.get("apin"),
                "stepper_servo_capable": servo,
                "stepper_servo_enabled": bool(payload["sv"]) if servo else False,
                "stepper_servo_pulse_us": payload.get("sp") if servo else None,
                "stepper_servo_min_us": payload.get("smin") if servo else None,
                "stepper_servo_max_us": payload.get("smax") if servo else None,
                "stepper_servo_release_capable": servo and payload.get("srel") == 1,
                "stepper_servo_releasing": servo and payload.get("sr", 0) > 0,
                "stepper_dro_kind": dro_kind,
                "stepper_pressure_capable": pressure,
                "stepper_pressure_sample_age_ms": payload["adcage"] if pressure and payload["adcage"] >= 0 else None,
                "stepper_pressure_sequence": payload.get("adcseq"),
                "stepper_local_enabled": not bool(values["stepper_estop_latched"]),
                "stepper_authorized_direction": "both",
                "stepper_home_capable": payload.get("hc") == 1 and not absent_limits,
                "stepper_control_owner": (
                    str(values["stepper_control_owner"]).replace(
                        "manual_d4_d5+", "software_local_speed+"
                    )
                ),
            }
        )
        for relay in CONTROLLINO_RELAYS:
            number = relay["index"] + 1
            key = f"sol{relay['wire_id']}"
            values[f"stepper_solenoid{number}_capable"] = key in payload
            values[f"stepper_solenoid{number}_on"] = bool(payload[key]) if key in payload else None
        values.update({f"stepper_pressure{n['id']}_adc": payload["adc"][i]
                       if pressure and payload["adcseq"] and i < len(payload["adc"]) else None
                       for i, n in enumerate(PRESSURE_INPUTS)})
        values["stepper_pressure_oversampling_mask"] = payload.get("adcos", 0) if pressure else None
        values.update({f"stepper_pressure{n['id']}_adc_oversampled": payload["adcq"][i] / 4
                       if pressure and payload["adcseq"] and i < len(payload["adc"])
                       and payload.get("adcos", 0) & (1 << i) else None
                       for i, n in enumerate(PRESSURE_INPUTS)})
        values.update({
            "stepper_can_motor_capable": can_motor,
            "stepper_can_motor_ready": (can_motor and payload["cb"] == 1
                                       and 0 <= payload["ca"] <= payload["cstale"]
                                       and payload["cf"] == 0 and not values["stepper_estop_latched"]),
            "stepper_can_motor_active": bool(payload["ce"]) if can_motor else False,
            "stepper_can_motor_target_rpm": payload.get("cr") if can_motor else None,
            "stepper_can_motor_rpm": (payload["cv"] / CUBEMARS_ERPM_PER_OUTPUT_RPM
                                      if can_motor and payload["ca"] >= 0 else None),
            "stepper_can_motor_current_a": payload["ci"] / 100 if can_motor and payload["ca"] >= 0 else None,
            "stepper_can_motor_temperature_c": payload.get("ct") if can_motor and payload["ca"] >= 0 else None,
            "stepper_can_motor_fault": payload.get("cf") if can_motor else None,
            "stepper_can_motor_feedback_age_ms": payload.get("ca") if can_motor else None,
            "stepper_can_motor_error": payload.get("cx") if can_motor else None,
            "stepper_can_motor_remaining_ms": payload.get("cd") if can_motor else None,
            "stepper_can_motor_id": payload.get("cid") if can_motor else None,
            "stepper_can_motor_bitrate": payload.get("cbr") if can_motor else None,
            "stepper_can_motor_max_rpm": payload.get("cmax") if can_motor else None,
            "stepper_can_motor_max_duration_ms": payload.get("cdmax") if can_motor else None,
            "stepper_can_motor_stale_ms": payload.get("cstale") if can_motor else None,
            "stepper_can_motor_command_sequence": payload.get("cq") if can_motor else None,
            "stepper_can_motor_manual_capable": manual_can,
            "stepper_can_motor_ramped_stop_capable": manual_can and ramped_stop,
            "stepper_can_motor_manual_token": payload.get("cm") if manual_can else None,
            "stepper_can_motor_lease_ms": payload.get("cleasems") if manual_can else None,
            "stepper_can_motor_ramp_rpm_s": payload.get("cramp") if manual_can else None,
            "stepper_can_motor_applied_rpm": payload["cap"] / CUBEMARS_ERPM_PER_OUTPUT_RPM if manual_can else None,
            "stepper_can_motor_max_ramp_rpm_s": payload.get("crmax") if manual_can else None,
            "stepper_can_motor_default_ramp_rpm_s": payload.get("crdefault") if manual_can else None,
        })
        values.update(decode_cubemars_diagnostics(payload.get("cdiag", {}) if can_motor else {}))
        self._cubemars_status_at = time.monotonic() if can_motor else None
        for pin, side in absent_limits:
            values[f"stepper_{pin}_raw"] = None
            values[f"stepper_{side}_limit_active"] = None
            values[f"stepper_{side}_limit_latched"] = None
            values[f"stepper_{side}_limit_input"] = None
        for key, side in zip(limit_pins, ("positive", "negative")):
            if key in payload:
                pin = payload[key]
                values[f"stepper_{side}_limit_input"] = {
                    66: "DI0 / A12", 67: "DI1 / A13",
                }.get(pin, f"Arduino pin {pin}")
        return values

    def _validate_move_authority(
        self,
        values: Mapping[str, float | int | bool | str | None],
        delta_steps: int,
    ) -> None:
        # Signed commands supply direction authority; preserve any limits
        # reported by the controller in the same signed pulse coordinate.
        self._validate_directional_limits(values, delta_steps)

    def status(self) -> Mapping[str, float | int | bool | str | None]:
        values = dict(super().status())
        if values.get("stepper_can_motor_capable"):
            age = ((time.monotonic() - self._cubemars_status_at) * 1000
                   if self._cubemars_status_at is not None else None)
            values["stepper_can_motor_ready"] = (values.get("stepper_can_motor_ready") is True
                                                 and cubemars_feedback_fresh(values, age)
                                                 and not values.get("stepper_transport_error"))
        return values

    def set_cubemars_speed(self, rpm: object, duration_ms: object = None) -> None:
        self._require_connected()
        values = self.status()
        require_cubemars_run(values, 0)
        rpm, duration_ms = validate_cubemars_command(
            rpm, duration_ms,
            max_rpm=values["stepper_can_motor_max_rpm"],
            max_duration_ms=values["stepper_can_motor_max_duration_ms"])
        require_cubemars_run(values, rpm)
        operand = f"{rpm},{duration_ms}" if rpm else "0"
        self._write_command(f"V1 C{operand}\n".encode("ascii"), "CAN motor requested state")

    def set_cubemars_manual(self, action: str, token: object, rpm: object = None,
                            ramp_rpm_s: object = None) -> None:
        self._require_connected()
        values = self.status()
        rpm, ramp = validate_cubemars_manual(
            action, token, rpm, ramp_rpm_s,
            max_rpm=values.get("stepper_can_motor_max_rpm") or CUBEMARS_PROTOCOL_MAX_RPM,
            max_ramp_rpm_s=values.get("stepper_can_motor_max_ramp_rpm_s") or CUBEMARS_PROTOCOL_MAX_RPM)
        require_cubemars_manual(values, action, token, rpm)
        command = f"K{token}" if action == "renew" else f"{'M' if action == 'start' else 'U'}{rpm},{ramp},{token}"
        self._write_command(f"V1 {command}\n".encode("ascii"), f"CAN motor manual {action}")

    def set_servo_pulse(self, pulse_us: object, release_ms: int = 0) -> None:
        values = self._require_connected()
        if values.get("stepper_servo_capable") is not True:
            raise RuntimeError("Connected firmware does not support position-servo control")
        if type(pulse_us) is not int or (pulse_us != 0 and not
                values["stepper_servo_min_us"] <= pulse_us <= values["stepper_servo_max_us"]):
            raise ValueError("pulse_us must be zero (disable) or an integer within the servo limits")
        if pulse_us and values.get("stepper_estop_latched"):
            raise RuntimeError("Reset E-STOP before enabling servo pulses")
        if type(release_ms) is not int or (release_ms != 0 and not 20 <= release_ms <= 5000):
            raise ValueError("Invalid servo release time")
        if release_ms and (not pulse_us or not values.get("stepper_servo_release_capable")):
            raise RuntimeError("Servo return-and-release requires firmware 1.2.0 or newer")
        suffix = f",{release_ms}" if release_ms else ""
        self._write_command(f"V1 A{pulse_us}{suffix}\n".encode("ascii"), "servo position")

    def set_solenoid(self, index: int, on: bool) -> None:
        relay = next((r for r in CONTROLLINO_RELAYS if type(index) is int and r["index"] == index), None)
        if relay is None or type(on) is not bool:
            raise ValueError("Controllino requires an installed relay index and a boolean state")
        values = self._require_connected()
        number = index + 1
        if values.get(f"stepper_solenoid{number}_capable") is not True:
            raise RuntimeError(f"Controllino firmware needs solenoid {number} support")
        if on and values.get("stepper_estop_latched"):
            raise RuntimeError("reset the software E-STOP before opening a solenoid")
        self._write_command(f"V1 L{relay['wire_id']},{int(on)}\n".encode("ascii"), f"solenoid {number}")

    def set_local_run(
        self, direction: object
    ) -> Mapping[str, float | int | bool | str | None]:
        if isinstance(direction, bool) or direction not in (-1, 0, 1):
            raise ValueError("direction must be -1, 0, or 1")
        values = self._require_connected()
        if direction and values.get("stepper_control_mode") != "local_velocity":
            raise RuntimeError("select Local Speed mode before using software run")
        if direction and values.get("stepper_estop_latched"):
            raise RuntimeError("reset the software E-STOP before running")
        self._validate_directional_limits(values, int(direction))
        command = f"V1 R{int(direction)}\n".encode("ascii")
        if direction:
            self._write_motion_command(command, "software run", values)
        else:
            self._write_command(command, "software run")
        return self.status()


class ControllinoStepperSource(ControllinoProtocol, TcpStepperSource):
    """Native Ethernet stream; USB and TCP share V1 command/state semantics."""

    def _validate_stream_status(self, values: Mapping[str, object]) -> None:
        if values.get("stepper_network_protocol") != "tcp":
            raise ValueError("Native TCP requires Controllino firmware 1.6.0 or newer; use direct USB to update")


def discover_controllino_usb(*, sys_tty: Path = Path("/sys/class/tty"),
                            dev: Path = Path("/dev")) -> dict[str, str]:
    """Find Mega/Controllino USB identities without opening or commanding devices."""
    found = {}
    for tty in sorted(sys_tty.glob("tty*")):
        if not tty.name.startswith(("ttyACM", "ttyUSB")) or not (dev / tty.name).exists():
            continue
        try:
            device = (tty / "device").resolve(strict=True)
            for usb in (device, *device.parents):
                if not (usb / "idVendor").exists():
                    continue
                vid = (usb / "idVendor").read_text().strip().lower()
                pid = (usb / "idProduct").read_text().strip().lower()
                # The four USB IDs declared by the MAXI Automation board profile.
                if vid not in ("2341", "2a03") or pid not in ("0010", "0042"):
                    break
                serial_file = usb / "serial"
                serial = serial_file.read_text().strip() if serial_file.exists() else ""
                identity = f"{vid}:{pid}:{serial or usb}"
                port = dev / tty.name
                aliases = sorted(path for path in (dev / "serial/by-id").glob("*")
                                 if path.resolve() == port.resolve())
                found[identity] = str(aliases[0] if aliases else port)
                break
        except OSError:
            continue  # A device can disappear during discovery; retry on the next open.
    return found


class ControllinoUsbStepperSource(ControllinoProtocol, UsbStepperSource):
    """Discover the controller once and retain its identity across USB renumbering."""

    def __init__(self, port: str = "auto", baud: int = DEFAULT_STEPPER_USB_BAUD) -> None:
        super().__init__(port, baud)
        self.resolved_port: str | None = None
        self._usb_identity: str | None = None
        self._opened_usb_device: str | None = None

    def _usb_port_to_open(self) -> str:
        devices = discover_controllino_usb()
        if self._usb_identity is not None:
            port = devices.get(self._usb_identity)
            if port is None:
                raise OSError(errno.ENODEV, "Selected Controllino USB device is disconnected")
        elif self.port == "auto":
            if len(devices) != 1:
                message = ("No compatible Controllino USB device found" if not devices else
                           "Multiple compatible USB controllers; select one with --stepper-port: "
                           + ", ".join(devices.values()))
                raise OSError(errno.ENODEV, message)
            self._usb_identity, port = next(iter(devices.items()))
        else:
            matches = [(identity, port) for identity, port in devices.items()
                       if os.path.realpath(port) == os.path.realpath(self.port)]
            # A stale numbered ACM path may recover to the sole compatible controller.
            if (not matches and not os.path.exists(self.port)
                    and self.port.startswith("/dev/ttyACM") and len(devices) == 1):
                matches = list(devices.items())
            if matches:
                self._usb_identity, port = matches[0]
            else:
                port = self.port  # Explicit stable paths never switch to another device.
        self.resolved_port = port
        self._opened_usb_device = os.path.realpath(port)
        return port

    def _open(self, elapsed_s: float) -> bool:
        if self._fd is not None and self.resolved_port is not None and (
                not os.path.exists(self.resolved_port)
                or os.path.realpath(self.resolved_port) != self._opened_usb_device):
            self.close()
            self._last_values = None
            self.last_error = "Controllino USB device disconnected; waiting for the same controller"
        return super()._open(elapsed_s)


class RealEsp32Source:
    """Background SSE client for the ESP32 sensor and solenoid API.

    The headless firmware sends version-3 readings with explicit per-ADC health
    and immediate solenoid state-change events. Healthy version-2 readings stay
    accepted for deployment compatibility. The background reader keeps the HTTP
    stream from blocking the supervisor's fixed-rate merge loop; ``poll`` only
    projects a newly received event into the common source schema.
    """

    name = "esp32"
    mode = "real"
    period_s = ESP32_PERIOD_S
    expected_fields = SimulatedEsp32Source.expected_fields

    def __init__(
        self,
        base_url: str = DEFAULT_ESP32_BASE_URL,
        timeout: float = DEFAULT_ESP32_TIMEOUT_S,
        reconnect_s: float = DEFAULT_ESP32_RECONNECT_S,
    ) -> None:
        normalized_url = base_url.rstrip("/")
        parsed = urlparse(normalized_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("ESP32 URL must be an absolute http:// or https:// URL")
        if timeout <= 0:
            raise ValueError("ESP32 timeout must be positive")
        if reconnect_s < 0:
            raise ValueError("ESP32 reconnect delay must be non-negative")

        self.base_url = normalized_url
        self.timeout = timeout
        self.reconnect_s = reconnect_s
        self.last_error: str | None = None
        # Bench devices are local endpoints and must not be sent through an
        # HTTP proxy inherited from the laptop environment.
        self._opener = build_opener(ProxyHandler({}))
        self._lock = threading.Lock()
        self._command_lock = threading.Lock()
        self._resolve_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._transport_base_url = self.base_url
        self._values: dict[str, float | int | bool | str | None] | None = None
        self._solenoids: list[bool | None] = [None] * ESP32_SOLENOID_COUNT
        self._generation = 0
        self._emitted_generation = 0

    @staticmethod
    def _numeric_triplet(payload: object, key: str) -> tuple[float, float, float]:
        if not isinstance(payload, dict):
            raise ValueError("ESP32 reading must be a JSON object")
        values = payload.get(key)
        if not isinstance(values, list) or len(values) != 3:
            raise ValueError(f"ESP32 reading {key!r} must contain exactly 3 values")
        decoded: list[float] = []
        for value in values:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"ESP32 reading {key!r} values must be numeric")
            numeric = float(value)
            if not math.isfinite(numeric):
                raise ValueError(f"ESP32 reading {key!r} values must be finite")
            decoded.append(numeric)
        return decoded[0], decoded[1], decoded[2]

    @classmethod
    def _adc_triplet(
        cls,
        payload: object,
        key: str,
        ready: bool,
    ) -> tuple[float | None, float | None, float | None]:
        if not isinstance(payload, dict):
            raise ValueError("ESP32 reading must be a JSON object")
        values = payload.get(key)
        if not isinstance(values, list) or len(values) != 3:
            raise ValueError(f"ESP32 reading {key!r} must contain exactly 3 values")
        if ready:
            return cls._numeric_triplet(payload, key)
        if any(value is not None for value in values):
            raise ValueError(
                f"ESP32 reading {key!r} must contain exactly 3 null values "
                "when its ADC is unavailable"
            )
        return None, None, None

    @staticmethod
    def _boolean_field(payload: object, key: str) -> bool:
        if not isinstance(payload, dict):
            raise ValueError("ESP32 reading must be a JSON object")
        value = payload.get(key)
        if not isinstance(value, bool):
            raise ValueError(f"ESP32 reading {key!r} must be boolean")
        return value

    @classmethod
    def decode_reading_data(
        cls,
        data: str,
    ) -> dict[str, float | int | bool | str | None]:
        try:
            payload = json.loads(data)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid ESP32 reading JSON: {exc.msg}") from exc
        if not isinstance(payload, dict):
            raise ValueError("ESP32 reading must be a JSON object")
        if "v" not in payload:
            raise ValueError(
                "ESP32 reading is missing required payload version 2 or 3"
            )
        version = payload["v"]
        if isinstance(version, bool) or not isinstance(version, int):
            raise ValueError("ESP32 reading version must be an integer")
        if version not in (ESP32_LEGACY_PAYLOAD_VERSION, ESP32_PAYLOAD_VERSION):
            raise ValueError(f"unsupported ESP32 reading version {version}")

        if version == ESP32_LEGACY_PAYLOAD_VERSION:
            pressure_adc_ready = True
            flow_adc_ready = True
        else:
            pressure_adc_ready = cls._boolean_field(payload, "p_adc_ok")
            flow_adc_ready = cls._boolean_field(payload, "f_adc_ok")

        pressures = cls._adc_triplet(payload, "p", pressure_adc_ready)
        flows = cls._adc_triplet(payload, "f", flow_adc_ready)
        values: dict[str, float | int | bool | str | None] = {
            "esp32_payload_version": version,
            "esp32_sample_ms": None,
            "esp32_pressure_adc_ready": pressure_adc_ready,
            "esp32_flow_adc_ready": flow_adc_ready,
            "esp32_p1_bar": pressures[0],
            "esp32_p2_bar": pressures[1],
            "esp32_p3_bar": pressures[2],
            "esp32_f1_gmin": flows[0],
            "esp32_f2_gmin": flows[1],
            "esp32_f3_gmin": flows[2],
            "esp32_p_combined_bar": (
                min(value for value in pressures if value is not None)
                if pressure_adc_ready
                else None
            ),
            "esp32_f_combined_gmin": (
                sum(value for value in flows if value is not None)
                if flow_adc_ready
                else None
            ),
        }
        sample_ms = payload.get("sample_ms")
        if (
            isinstance(sample_ms, bool)
            or not isinstance(sample_ms, int)
            or sample_ms < 0
        ):
            raise ValueError("ESP32 reading sample_ms must be a non-negative integer")
        pressure_volts = cls._adc_triplet(payload, "p_v", pressure_adc_ready)
        flow_volts = cls._adc_triplet(payload, "f_v", flow_adc_ready)
        solenoids = cls._boolean_solenoid_states(payload, "sol")
        values["esp32_sample_ms"] = sample_ms
        for index, voltage in enumerate(pressure_volts, start=1):
            values[f"esp32_p{index}_volt"] = voltage
        for index, voltage in enumerate(flow_volts, start=1):
            values[f"esp32_f{index}_volt"] = voltage
        for index, state in enumerate(solenoids, start=1):
            values[f"esp32_sol{index}"] = state
        return values

    @staticmethod
    def _boolean_solenoid_states(payload: object, key: str) -> tuple[bool, ...]:
        if not isinstance(payload, dict):
            raise ValueError("ESP32 reading must be a JSON object")
        values = payload.get(key)
        if (
            not isinstance(values, list)
            or len(values) != ESP32_SOLENOID_COUNT
            or any(not isinstance(value, bool) for value in values)
        ):
            raise ValueError(
                f"ESP32 reading {key!r} must contain exactly "
                f"{ESP32_SOLENOID_COUNT} booleans"
            )
        return tuple(values)

    @staticmethod
    def decode_solenoid_data(data: str) -> tuple[bool, ...]:
        try:
            payload = json.loads(data)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid ESP32 solenoid JSON: {exc.msg}") from exc
        if not isinstance(payload, list):
            raise ValueError(
                f"ESP32 solenoid event must contain exactly "
                f"{ESP32_SOLENOID_COUNT} booleans"
            )
        return RealEsp32Source._boolean_solenoid_states({"sol": payload}, "sol")

    def _ensure_started(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run,
            name="esp32-sse-source",
            daemon=True,
        )
        self._thread.start()

    def _set_error(self, message: str | None) -> None:
        with self._lock:
            self.last_error = message

    def _resolve_transport_base_url(self) -> str:
        """Resolve bench mDNS once so each command does not repeat the lookup."""

        with self._resolve_lock:
            with self._lock:
                if self._transport_base_url != self.base_url:
                    return self._transport_base_url
            parsed = urlparse(self.base_url)
            hostname = parsed.hostname
            if (
                parsed.scheme != "http"
                or hostname is None
                or not hostname.lower().endswith(".local")
            ):
                return self.base_url
            port = parsed.port or 80
            addresses = socket.getaddrinfo(
                hostname,
                port,
                family=socket.AF_INET,
                type=socket.SOCK_STREAM,
            )
            if not addresses:
                raise OSError(f"could not resolve ESP32 host {hostname}")
            address = addresses[0][4][0]
            netloc = address if parsed.port is None else f"{address}:{parsed.port}"
            resolved = parsed._replace(netloc=netloc).geturl()
            with self._lock:
                self._transport_base_url = resolved
            return resolved

    def _invalidate_transport_address(self) -> None:
        with self._lock:
            self._transport_base_url = self.base_url

    def _apply_event(self, event_name: str, data: str) -> None:
        try:
            if event_name == "reading":
                reading = self.decode_reading_data(data)
                with self._lock:
                    self._solenoids[:] = [
                        bool(reading[f"esp32_sol{index}"])
                        for index in range(1, ESP32_SOLENOID_COUNT + 1)
                    ]
                    self._values = reading
                    self._generation += 1
                    self.last_error = None
            elif event_name == "sol":
                states = self.decode_solenoid_data(data)
                with self._lock:
                    self._solenoids[:] = states
                    if self._values is not None:
                        for index, state in enumerate(states, start=1):
                            self._values[f"esp32_sol{index}"] = state
                        self._generation += 1
                    self.last_error = None
        except ValueError as exc:
            self._set_error(str(exc))

    def _consume_sse(self, response: BinaryIO) -> None:
        event_name = "message"
        data_lines: list[str] = []
        while not self._stop_event.is_set():
            raw_line = response.readline()
            if not raw_line:
                raise ConnectionError("ESP32 SSE stream closed")
            line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
            if not line:
                if data_lines:
                    self._apply_event(event_name, "\n".join(data_lines))
                event_name = "message"
                data_lines = []
                continue
            if line.startswith(":"):
                continue
            field, separator, value = line.partition(":")
            if separator and value.startswith(" "):
                value = value[1:]
            if field == "event":
                event_name = value
            elif field == "data":
                data_lines.append(value)

    def _run(self) -> None:
        while not self._stop_event.is_set():
            response: BinaryIO | None = None
            events_url = f"{self.base_url}/events"
            try:
                events_url = f"{self._resolve_transport_base_url()}/events"
                request = Request(
                    events_url,
                    headers={"Accept": "text/event-stream"},
                    method="GET",
                )
                response = self._opener.open(request, timeout=self.timeout)
                self._consume_sse(response)
            except (
                HTTPError,
                URLError,
                TimeoutError,
                OSError,
                ConnectionError,
                HTTPException,
                ValueError,
            ) as exc:
                if not self._stop_event.is_set():
                    self._invalidate_transport_address()
                    self._set_error(f"{events_url}: {exc}")
            finally:
                if response is not None:
                    response.close()
            if self._stop_event.wait(self.reconnect_s):
                break

    def poll(self, elapsed_s: float) -> SourceReading | None:
        self._ensure_started()
        with self._lock:
            if self._values is None or self._generation == self._emitted_generation:
                return None
            values = dict(self._values)
            self._emitted_generation = self._generation
        return SourceReading(self.name, self.mode, elapsed_s, values)

    def toggle_solenoid(self, index: int) -> bool:
        if index < 0 or index >= ESP32_SOLENOID_COUNT:
            raise ValueError("solenoid index must be 0, 1, 2, or 3")
        with self._command_lock:
            url = f"{self.base_url}/solenoid/toggle?{urlencode({'n': index})}"
            try:
                url = (
                    f"{self._resolve_transport_base_url()}/solenoid/toggle?"
                    f"{urlencode({'n': index})}"
                )
                request = Request(url, data=b"", method="POST")
                with self._opener.open(request, timeout=self.timeout) as response:
                    body = response.read(32).decode("utf-8", errors="replace").strip()
            except (HTTPError, URLError, TimeoutError, OSError, HTTPException) as exc:
                self._invalidate_transport_address()
                self._set_error(f"{url}: {exc}")
                raise RuntimeError(f"ESP32 solenoid command failed: {exc}") from exc
        if body not in ("ON", "OFF"):
            raise RuntimeError(f"unexpected ESP32 solenoid response: {body!r}")
        state = body == "ON"
        with self._lock:
            self._solenoids[index] = state
            if self._values is not None:
                self._values[f"esp32_sol{index + 1}"] = state
                self._generation += 1
            self.last_error = None
        return state

    def solenoid_states(self) -> tuple[bool | None, ...]:
        with self._lock:
            return tuple(self._solenoids)

    def close(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=max(1.0, self.timeout + self.reconnect_s))


class RealDxmr90Source:
    """Background DXMR90/Banner adapter for live or republished SICK values."""

    name = "dxmr90"
    mode = "real"
    expected_fields = SimulatedDxmr90Source.expected_fields

    def __init__(
        self,
        host: str = DEFAULT_DXMR90_HOST,
        port: int = DEFAULT_DXMR90_PORT,
        unit_id: int = DEFAULT_DXMR90_UNIT_ID,
        timeout: float = 1.0,
        addressing: str = "one-based",
        word_order: str = "high-low",
        data_path: str = "direct",
        rate_hz: float = DEFAULT_DXMR90_REAL_RATE_HZ,
    ) -> None:
        if data_path not in DXMR90_DATA_PATHS:
            allowed = ", ".join(DXMR90_DATA_PATHS)
            raise ValueError(f"unknown DXMR90 data path {data_path!r}; expected {allowed}")
        if rate_hz <= 0:
            raise ValueError("DXMR90 rate must be positive")
        self.host = host
        self.port = port
        self.unit_id = unit_id
        self.timeout = timeout
        self.addressing = addressing
        self.word_order = word_order
        self.data_path = data_path
        self.rate_hz = rate_hz
        self.period_s = 1.0 / rate_hz
        self.last_error: str | None = None
        self._state_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._values: dict[str, float | int | bool | str | None] | None = None
        self._generation = 0
        self._emitted_generation = 0

    def _ensure_started(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run,
            name="dxmr90-modbus-source",
            daemon=True,
        )
        self._thread.start()

    def _fetch(self) -> None:
        try:
            with ModbusTcpClient(
                self.host,
                self.port,
                self.unit_id,
                self.timeout,
                self.addressing,
            ) as client:
                if self.data_path == "direct":
                    direct_values = read_direct_sick_values(client, self.word_order)
                    rows = None
                else:
                    rows = read_metrics(client, DXMR90_CORE_METRICS, self.word_order)
                    direct_values = None
        except (OSError, ModbusError, ValueError) as exc:
            with self._state_lock:
                self.last_error = str(exc)
            return

        values: dict[str, float | int | bool | str | None]
        if direct_values is not None:
            values = {f"dxmr90_{name}": value for name, value in direct_values.items()}
        else:
            assert rows is not None
            # No third-sensor register has been assigned in the legacy DXM script.
            values = {f"dxmr90_{name}": None for name in SICK_PORT3_FIELDS}
            values.update(dxmr90_port3_flow_valid=False,
                          dxmr90_port3_error="Port 3 is unavailable in republished mode")
            for row in rows:
                values[f"dxmr90_{row['name']}"] = row["value"]  # type: ignore[assignment]
        with self._state_lock:
            self._values = values
            self.last_error = None
            self._generation += 1

    def _run(self) -> None:
        next_poll = time.monotonic()
        while not self._stop_event.is_set():
            delay_s = next_poll - time.monotonic()
            if delay_s > 0 and self._stop_event.wait(delay_s):
                break
            self._fetch()
            next_poll += self.period_s
            now = time.monotonic()
            while next_poll <= now:
                next_poll += self.period_s

    def poll(self, elapsed_s: float) -> SourceReading | None:
        self._ensure_started()
        with self._state_lock:
            if (
                self._values is None
                or self._generation == self._emitted_generation
            ):
                return None
            values = dict(self._values)
            self._emitted_generation = self._generation
        return SourceReading(self.name, self.mode, elapsed_s, values)

    def close(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=max(1.0, self.timeout + self.period_s))



def make_simulated_sources(
    scenario: str = "healthy",
    drop_after_s: float = DEFAULT_DROP_AFTER_S,
    esp32_auto_sequence: bool = True,
) -> list[SourceAdapter]:
    """Create simulated sources for a named scenario."""

    if scenario not in SIMULATION_SCENARIOS:
        allowed = ", ".join(SIMULATION_SCENARIOS)
        raise ValueError(f"unknown scenario {scenario!r}; expected one of {allowed}")

    esp32_drop_after_s: float | None = None
    dxmr90_drop_after_s: float | None = None
    stepper_drop_after_s: float | None = None
    if scenario == "esp32_stale":
        esp32_drop_after_s = drop_after_s
    elif scenario == "dxmr90_stale":
        dxmr90_drop_after_s = drop_after_s
    elif scenario == "dxmr90_missing":
        dxmr90_drop_after_s = 0.0
    elif scenario == "stepper_stale":
        stepper_drop_after_s = drop_after_s
    elif scenario == "stepper_missing":
        stepper_drop_after_s = 0.0
    elif scenario == "all_stale":
        esp32_drop_after_s = drop_after_s
        dxmr90_drop_after_s = drop_after_s
        stepper_drop_after_s = drop_after_s

    return [
        SimulatedEsp32Source(
            drop_after_s=esp32_drop_after_s,
            auto_sequence=esp32_auto_sequence,
        ),
        SimulatedDxmr90Source(drop_after_s=dxmr90_drop_after_s),
        SimulatedStepperSource(drop_after_s=stepper_drop_after_s),
    ]


def make_sources(
    *,
    esp32_source: str = "sim",
    esp32_base_url: str = DEFAULT_ESP32_BASE_URL,
    esp32_timeout: float = DEFAULT_ESP32_TIMEOUT_S,
    dxmr90_source: str = "sim",
    stepper_source: str = "sim",
    stepper_port: str = DEFAULT_STEPPER_USB_PORT,
    stepper_baud: int = DEFAULT_STEPPER_USB_BAUD,
    stepper_network_url: str | None = None,
    stepper_network_timeout: float = DEFAULT_STEPPER_NETWORK_TIMEOUT_S,
    scenario: str = "healthy",
    drop_after_s: float = DEFAULT_DROP_AFTER_S,
    esp32_auto_sequence: bool = True,
    dxmr90_host: str = DEFAULT_DXMR90_HOST,
    dxmr90_port: int = DEFAULT_DXMR90_PORT,
    dxmr90_unit_id: int = DEFAULT_DXMR90_UNIT_ID,
    dxmr90_timeout: float = 1.0,
    dxmr90_addressing: str = "one-based",
    dxmr90_word_order: str = "high-low",
    dxmr90_data_path: str = "direct",
    dxmr90_rate_hz: float = DEFAULT_DXMR90_REAL_RATE_HZ,
    ed593_source: str = "off",
    ed593_host: str = DEFAULT_ED593_HOST,
    ed593_port: int = DEFAULT_ED593_PORT,
    ed593_address: int = 1,
    ed593_timeout: float = 1.0,
    ed593_rate_hz: float = 1.0,
    ed593_checksum: bool = False,
) -> list[SourceAdapter]:
    """Create source arms with independent sim/real/off selection."""

    if esp32_source not in SOURCE_MODES:
        allowed = ", ".join(SOURCE_MODES)
        raise ValueError(f"unknown ESP32 source {esp32_source!r}; expected {allowed}")
    if dxmr90_source not in SOURCE_MODES:
        allowed = ", ".join(SOURCE_MODES)
        raise ValueError(f"unknown DXMR90 source {dxmr90_source!r}; expected {allowed}")
    if stepper_source not in STEPPER_SOURCE_MODES:
        allowed = ", ".join(STEPPER_SOURCE_MODES)
        raise ValueError(f"unknown stepper source {stepper_source!r}; expected {allowed}")
    sim_sources = make_simulated_sources(
        scenario=scenario,
        drop_after_s=drop_after_s,
        esp32_auto_sequence=esp32_auto_sequence,
    )
    sim_by_name = {source.name: source for source in sim_sources}

    if esp32_source == "sim":
        esp32: SourceAdapter = sim_by_name["esp32"]
    elif esp32_source == "real":
        esp32 = RealEsp32Source(
            base_url=esp32_base_url,
            timeout=esp32_timeout,
        )
    else:
        esp32 = DisabledSource("esp32", ESP32_PERIOD_S, SimulatedEsp32Source.expected_fields)

    if dxmr90_source == "sim":
        dxmr90: SourceAdapter = sim_by_name["dxmr90"]
    elif dxmr90_source == "real":
        dxmr90 = RealDxmr90Source(
            host=dxmr90_host,
            port=dxmr90_port,
            unit_id=dxmr90_unit_id,
            timeout=dxmr90_timeout,
            addressing=dxmr90_addressing,
            word_order=dxmr90_word_order,
            data_path=dxmr90_data_path,
            rate_hz=dxmr90_rate_hz,
        )
    else:
        dxmr90 = DisabledSource(
            "dxmr90",
            DXMR90_PERIOD_S,
            SimulatedDxmr90Source.expected_fields,
        )

    if stepper_source == "sim":
        stepper: SourceAdapter = sim_by_name["stepper"]
    elif stepper_source == "usb":
        stepper = UsbStepperSource(port=stepper_port, baud=stepper_baud)
    elif stepper_source == "network":
        stepper = NetworkStepperSource(
            base_url=stepper_network_url or DEFAULT_STEPPER_NETWORK_URL,
            timeout=stepper_network_timeout,
        )
    elif stepper_source == "controllino-usb":
        stepper = ControllinoUsbStepperSource(port=stepper_port, baud=stepper_baud)
    elif stepper_source == "controllino":
        stepper = ControllinoStepperSource(
            base_url=stepper_network_url or DEFAULT_CONTROLLINO_NETWORK_URL,
            timeout=stepper_network_timeout,
        )
    else:
        stepper = DisabledSource(
            "stepper",
            STEPPER_PERIOD_S,
            SimulatedStepperSource.expected_fields,
        )

    from read_ed593_ascii import EXPECTED_FIELDS, RealEd593Source, SimulatedEd593Source
    if ed593_source == "real":
        ed593 = RealEd593Source(ed593_host, ed593_port, ed593_address,
                               ed593_timeout, ed593_checksum, ed593_rate_hz)
    elif ed593_source == "sim":
        ed593 = SimulatedEd593Source()
    elif ed593_source == "off":
        ed593 = DisabledSource("ed593", 1.0, EXPECTED_FIELDS)
    else:
        raise ValueError("ED-593 source must be real, sim, or off")
    return [esp32, dxmr90, stepper, ed593]
