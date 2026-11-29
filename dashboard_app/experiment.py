"""Sequential experiment actions driven by telemetry and application events.

Start is an external action. The CSV contains only the actions after Start,
in the order chosen by the operator. Every threshold is explicit in
the row; there are no default check requirements hidden in the runner.

Runtime owns synchronization and supplies monotonic time in seconds. This
module has no device I/O. Requested states are dispatched through a runtime
callback and verified on a subsequent application-state event.
"""

from __future__ import annotations

import csv
import math
from concurrent.futures import Future
from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from io import StringIO
from typing import Callable, Mapping

try:
    from .. import supervisor_core as core
except ImportError:  # Direct dashboard.py execution.
    import supervisor_core as core


BASE_CSV_COLUMNS = (
    "action", "source", "max_age_ms", "health", "timeout_s",
)
MOVE_COLUMNS = ("speed_mm_s", "duration_s", "direction")
DEVICE_COLUMNS = ("device", "pulse_us", "rpm")
PRESSURE_COLUMNS = ("min_mbar", "max_mbar", "min_psi", "max_psi")
READING_COLUMNS = ("min_c", "max_c", "min_mm", "max_mm", *PRESSURE_COLUMNS)
CSV_COLUMNS = (
    "action", "source", "device", "max_age_ms", "health", "timeout_s",
    "set_point", "min_mm", "max_mm", "min_c", "max_c",
    "speed_mm_s", "duration_s", "direction", "pulse_us", "rpm",
    *PRESSURE_COLUMNS,
)
CSV_INPUT_FIELDS = ("csv", "fail_safe_csv")
FAIL_SAFE_PREFIX = "fail_safe_"
MAX_CSV_BYTES = 256 * 1024
MAX_ROWS = 1000
STEPPER_MODES = {"positional": "web_position", "directional": "local_velocity"}
PRESSURE_DEVICES = {name: channel for channel in core.PRESSURE_INPUTS
                    for name in (f"pressure{channel['id']}", channel["terminal"])}

# Each device names the booleans that establish its readiness/capability.
# These are telemetry checks, not physical-state or interlock checks.
DEVICE_REQUIREMENTS = {
    "esp32": {
        "pressure_adc": ("esp32_pressure_adc_ready",),
        "flow_adc": ("esp32_flow_adc_ready",),
    },
    "ed593": {f"tc{i}": (f"ed593_tc{i}_ready",) for i in range(8)},
    "dxmr90": {},  # No individual SICK readiness/capability flags exposed.
    "controllino": {
        "stepper": ("stepper_command_capable",),
        "dro": ("stepper_dro_capable",),
        "pulse_measurement": ("stepper_pulse_measurement_capable",),
        "servo": ("stepper_servo_capable",),
        "brushless_motor": ("stepper_brushless_motor_capable",),
        "can_motor": ("stepper_can_motor_capable", "stepper_can_motor_ready"),
        **{f"solenoid{r['index'] + 1}": (f"stepper_solenoid{r['index'] + 1}_capable",)
           for r in core.CONTROLLINO_RELAYS},
        **{f"pressure{p['id']}": (f"stepper_pressure{p['id']}_valid",)
           for p in core.PRESSURE_INPUTS},
        **{p["terminal"]: (f"stepper_pressure{p['id']}_valid",)
           for p in core.PRESSURE_INPUTS},
    },
}


def _number(text: str, column: str, row: int, *, positive: bool) -> float:
    try:
        value = float(text)
    except ValueError as exc:
        raise ValueError(f"Row {row}: {column} must be a finite number") from exc
    if not math.isfinite(value) or (value <= 0 if positive else value < 0):
        bound = "positive" if positive else "non-negative"
        raise ValueError(f"Row {row}: {column} must be {bound} and finite")
    return value


def freshness_check(age: object, max_age_ms: float) -> dict[str, object]:
    """A received sample is fresh solely according to the worksheet bound."""
    return {
        "ok": type(age) in (int, float) and math.isfinite(age)
        and 0 <= age <= max_age_ms,
        "age_ms": age,
        "max_age_ms": max_age_ms,
    }


def source_adapter_name(source: str) -> str:
    """Translate spreadsheet communicator names at the existing adapter boundary.

    The shared motion adapter and its telemetry fields retain their established
    stepper names; the spreadsheet names the communicating controller.
    """
    return "stepper" if source == "controllino" else source


def source_checks(sample: Mapping[str, object], source: str,
                  max_age_ms: float | None, health: str) -> dict[str, object]:
    source = source_adapter_name(source)
    error_field = f"{source}_transport_error"
    error = sample.get(error_field)
    available = error_field in sample
    checks = {}
    if max_age_ms is not None:
        checks["freshness"] = freshness_check(sample.get(f"{source}_age_ms"), max_age_ms)
    if health:
        checks["health"] = {
            "ok": available and error in (None, ""), "required": health,
            "transport_error_available": available, "transport_error": error,
            "connected": sample.get(f"{source}_connected"),
            "mode": sample.get(f"{source}_mode"),
        }
    return checks


def device_check(sample: Mapping[str, object], source: str, device: str,
                 max_age_ms: float | None) -> dict[str, object]:
    """Use the same device availability evidence for health and reading rows."""
    fields = DEVICE_REQUIREMENTS[source][device]
    evidence = {field: sample.get(field) for field in fields}
    ok = all(value is True for value in evidence.values())
    if source == "controllino" and device == "can_motor":
        evidence.update({field: sample.get(field) for field in
                         ("stepper_can_motor_feedback_age_ms", "stepper_age_ms", "stepper_can_motor_fault")})
        ok = ok and core.cubemars_feedback_fresh(sample, sample.get("stepper_age_ms"))
    if source == "ed593":
        evidence.update({f"ed593_{device}_enabled": sample.get(f"ed593_{device}_enabled"),
                         f"ed593_{device}_fault": sample.get(f"ed593_{device}_fault")})
        ok = ok and evidence[f"ed593_{device}_enabled"] is True and evidence[f"ed593_{device}_fault"] is False
    if source == "controllino" and device == "dro" and max_age_ms is not None:
        freshness = dro_freshness_check(sample, max_age_ms)
        evidence.update(freshness["observed"])
        ok = ok and freshness["ok"]
    return {"ok": ok, "observed": evidence}


def dro_freshness_check(sample: Mapping[str, object], max_age_ms: float) -> dict[str, object]:
    return measurement_freshness_check(sample, "stepper_dro_sample_age_ms", max_age_ms)


def measurement_freshness_check(sample: Mapping[str, object], age_field: str,
                                max_age_ms: float) -> dict[str, object]:
    evidence = {}
    age = sample.get(age_field)
    evidence[age_field] = age
    source_age = sample.get("stepper_age_ms")
    # Firmware da is the age at status acquisition; cached source age must
    # continue aging that measurement even if no new status arrives.
    effective_age = (age + source_age
                     if type(age) in (int, float) and type(source_age) in (int, float)
                     and math.isfinite(age) and math.isfinite(source_age)
                     and age >= 0 and source_age >= 0 else None)
    evidence["stepper_age_ms"] = source_age
    evidence["effective_age_ms"] = effective_age
    evidence["max_age_ms"] = max_age_ms
    return {"ok": freshness_check(effective_age, max_age_ms)["ok"], "observed": evidence}


def reading_checks(sample: Mapping[str, object], source: str, device: str,
                   max_age_ms: float | None, health: str) -> dict[str, object]:
    checks = source_checks(sample, source, max_age_ms, health)
    if source == "controllino" and device == "dro" and max_age_ms is not None:
        checks["dro_freshness"] = dro_freshness_check(sample, max_age_ms)
    if source == "controllino" and device in PRESSURE_DEVICES and max_age_ms is not None:
        checks["pressure_freshness"] = measurement_freshness_check(sample, "stepper_pressure_sample_age_ms", max_age_ms)
    return checks


@dataclass(frozen=True)
class TelemetryHealthAction:
    source: str
    max_age_ms: float
    health: str
    devices: tuple[str, ...]
    timeout_s: float

    def as_dict(self) -> dict[str, object]:
        return {
            "action": "telemetry_health",
            "source": self.source,
            "max_age_ms": self.max_age_ms,
            "health": self.health,
            "device": ";".join(self.devices),
            "timeout_s": self.timeout_s,
            "set_point": "",
            **dict.fromkeys((*MOVE_COLUMNS, "pulse_us", "rpm", *READING_COLUMNS), ""),
        }

    def evaluate(self, sample: Mapping[str, object]) -> dict[str, object]:
        """Keep the observed evidence alongside each comparison result."""
        checks = source_checks(sample, self.source, self.max_age_ms, self.health)
        for device in self.devices:
            checks[device] = device_check(sample, self.source, device, self.max_age_ms)
        return checks


@dataclass(frozen=True)
class RequestedStateAction:
    source: str
    set_point: str
    timeout_s: float

    def as_dict(self) -> dict[str, object]:
        return {
            "action": "requested_state", "source": self.source,
            "max_age_ms": "", "health": "",
            "timeout_s": self.timeout_s, "set_point": self.set_point,
            **dict.fromkeys((*MOVE_COLUMNS, *DEVICE_COLUMNS, *READING_COLUMNS), ""),
        }

    def evaluate(self, actual_states: Mapping[str, object]) -> dict[str, object]:
        observed = actual_states.get(self.source)
        return {"requested_state": {
            "ok": observed is (self.set_point == "on"), "requested": self.set_point, "observed": observed,
        }}


@dataclass(frozen=True)
class StepperModeAction:
    set_point: str
    max_age_ms: float
    health: str
    timeout_s: float
    source: str = "controllino"

    @property
    def firmware_mode(self) -> str:
        return STEPPER_MODES[self.set_point]

    def as_dict(self) -> dict[str, object]:
        return {
            "action": "requested_state", "source": self.source,
            "max_age_ms": self.max_age_ms, "health": self.health,
            "timeout_s": self.timeout_s,
            "set_point": self.set_point, **dict.fromkeys((*MOVE_COLUMNS, *DEVICE_COLUMNS, *READING_COLUMNS), ""),
            "device": "stepper",
        }

    def evaluate(self, sample: Mapping[str, object]) -> dict[str, object]:
        checks = source_checks(sample, self.source, self.max_age_ms, self.health)
        reported = sample.get("stepper_control_mode")
        observed = next((name for name, mode in STEPPER_MODES.items() if mode == reported), reported)
        checks["requested_state"] = {
            "ok": observed == self.set_point,
            "requested": self.set_point, "observed": observed,
        }
        return checks


@dataclass(frozen=True)
class MoveStepperAction:
    speed_mm_s: float
    duration_s: float
    direction: str
    max_age_ms: float
    health: str
    timeout_s: float
    source: str = "controllino"
    set_point: str = "move"

    @property
    def distance_mm(self) -> float:
        return self.speed_mm_s * self.duration_s

    def as_dict(self) -> dict[str, object]:
        return {
            "action": "requested_state", "source": self.source,
            "max_age_ms": self.max_age_ms, "health": self.health,
            "timeout_s": self.timeout_s, "set_point": self.set_point,
            "speed_mm_s": self.speed_mm_s, "duration_s": self.duration_s,
            "direction": self.direction, **dict.fromkeys((*DEVICE_COLUMNS, *READING_COLUMNS), ""),
            "device": "stepper",
        }

    def evaluate(self, sample: Mapping[str, object], command_id: str, *, started: bool = False) -> dict[str, object]:
        checks = source_checks(sample, self.source, self.max_age_ms, self.health)
        if started:
            checks = {}  # Completion is established by the matching pulse command.
        observed_id = sample.get("stepper_command_id")
        state = sample.get("stepper_state")
        moving = sample.get("stepper_moving")
        checks["move"] = {
            "ok": observed_id == command_id and state == "completed" and moving is False,
            "expected_command_id": command_id, "command_id": observed_id,
            "state": state, "moving": moving,
            "commanded_position_mm": sample.get("stepper_position_mm"),
            "commanded_target_mm": sample.get("stepper_target_mm"),
            "remaining_mm": sample.get("stepper_remaining_mm"),
        }
        return checks


@dataclass(frozen=True)
class StepperHaltAction:
    max_age_ms: float
    health: str
    timeout_s: float
    source: str = "controllino"
    set_point: str = "halt"

    def as_dict(self) -> dict[str, object]:
        return {**dict.fromkeys(CSV_COLUMNS, ""), "action": "requested_state",
                "source": self.source, "device": "stepper", "set_point": self.set_point,
                "max_age_ms": self.max_age_ms, "health": self.health, "timeout_s": self.timeout_s}

    def evaluate(self, sample: Mapping[str, object]) -> dict[str, object]:
        return {**source_checks(sample, self.source, self.max_age_ms, self.health),
                "requested_state": {"ok": sample.get("stepper_moving") is False,
                                    "requested": "halt", "observed": sample.get("stepper_moving")}}


@dataclass(frozen=True)
class ActuatorAction:
    source: str
    device: str
    set_point: str
    max_age_ms: float
    health: str
    timeout_s: float
    pulse_us: int | None = None
    rpm: int | None = None
    duration_ms: int | None = 0

    @property
    def devices(self) -> tuple[str, ...]:
        return tuple(self.device.split(";"))

    @property
    def output_on(self) -> bool:
        # Installed solenoids are normally closed: energize to open.
        return self.set_point == ("on" if self.device == "brushless_motor" else "open")

    def as_dict(self) -> dict[str, object]:
        return {
            "action": "requested_state", "source": self.source, "device": self.device,
            "set_point": self.set_point, "max_age_ms": self.max_age_ms,
            "health": self.health, "timeout_s": self.timeout_s,
            "pulse_us": self.pulse_us if self.pulse_us is not None else "",
            **dict.fromkeys((*MOVE_COLUMNS, "rpm", *READING_COLUMNS), ""),
            **({"rpm": self.rpm, "duration_s": self.duration_ms / 1000 if self.rpm and self.duration_ms is not None else ""}
               if self.device == "can_motor" else {}),
        }

    def evaluate(self, sample: Mapping[str, object]) -> dict[str, object]:
        checks = source_checks(sample, self.source, self.max_age_ms, self.health)
        if self.device == "can_motor":
            target = sample.get("stepper_can_motor_target_rpm")
            checks["requested_state"] = {
                "ok": type(target) is int and target == self.rpm
                      and (self.rpm != 0 or sample.get("stepper_can_motor_active") is False),
                "requested": self.rpm, "observed": target, "evidence": "firmware_requested_state",
                "measured_rpm": sample.get("stepper_can_motor_rpm"),
                "feedback_age_ms": sample.get("stepper_can_motor_feedback_age_ms"),
            }
            return checks
        for device in self.devices:
            if device == "brushless_motor":
                field = ("stepper_brushless_motor_setpoint_us" if self.set_point == "pulse"
                         else "stepper_brushless_motor_on")
            else:
                field = (f"stepper_{device}_on" if self.source == "controllino"
                         else f"esp32_sol{device.removeprefix('solenoid')}")
            observed = sample.get(field)
            requested = self.pulse_us if self.set_point == "pulse" else self.output_on
            check = {
                "ok": (type(observed) is int and observed == requested) if self.set_point == "pulse"
                      else observed is requested,
                "requested": requested if self.set_point == "pulse" else self.set_point,
                "observed": observed, "field": field,
            }
            if device != "brushless_motor":
                check.update(
                    observed=("open" if observed else "closed") if type(observed) is bool else None,
                    output_on=observed, valve_type="normally_closed",
                    evidence="electrical_output",
                )
            checks[device if len(self.devices) > 1 else "requested_state"] = check
        return checks


@dataclass(frozen=True)
class TemperatureReadingAction:
    device: str
    min_c: float
    max_c: float
    max_age_ms: float | None
    health: str
    timeout_s: float
    source: str = "ed593"

    def as_dict(self) -> dict[str, object]:
        return {
            "action": "reading_state", "source": self.source, "device": self.device,
            "max_age_ms": self.max_age_ms if self.max_age_ms is not None else "", "health": self.health,
            "timeout_s": self.timeout_s, "min_c": self.min_c, "max_c": self.max_c,
            "set_point": "check", "pulse_us": "", "rpm": "", **dict.fromkeys((*MOVE_COLUMNS, "min_mm", "max_mm", *PRESSURE_COLUMNS), ""),
        }

    def evaluate(self, sample: Mapping[str, object]) -> dict[str, object]:
        checks = reading_checks(sample, self.source, self.device, self.max_age_ms, self.health)
        value = sample.get(f"ed593_{self.device}_temperature_c")
        available = type(value) in (int, float) and math.isfinite(value)
        enabled = sample.get(f"ed593_{self.device}_enabled")
        fault = sample.get(f"ed593_{self.device}_fault")
        checks["temperature"] = {
            "ok": available and self.min_c <= value <= self.max_c,
            "observed": value, "unit": "C", "min_c": self.min_c, "max_c": self.max_c,
            "enabled": enabled, "fault": fault,
        }
        return checks


@dataclass(frozen=True)
class DroReadingAction:
    device: str
    max_age_ms: float | None
    health: str
    timeout_s: float
    min_mm: float
    max_mm: float
    source: str = "controllino"
    set_point: str = "check"

    def as_dict(self) -> dict[str, object]:
        return {
            **dict.fromkeys(CSV_COLUMNS, ""),
            "action": "reading_state", "source": self.source, "device": self.device,
            "max_age_ms": self.max_age_ms if self.max_age_ms is not None else "", "health": self.health, "timeout_s": self.timeout_s,
            "min_mm": self.min_mm, "max_mm": self.max_mm, "set_point": self.set_point,
        }

    def evaluate(self, sample: Mapping[str, object], *, persistent: bool = False) -> dict[str, object]:
        checks = reading_checks(sample, self.source, self.device,
                                None if persistent else self.max_age_ms, self.health)
        value = sample.get("stepper_dro_position_mm")
        finite = type(value) in (int, float) and math.isfinite(value)
        checks["position"] = {
            "ok": finite and self.min_mm <= value <= self.max_mm,
            "observed": value, "min_mm": self.min_mm, "max_mm": self.max_mm,
            "unit": "mm", "datum": "dro_raw_position",
        }
        return checks


@dataclass(frozen=True)
class DisableDroCheckAction:
    timeout_s: float
    source: str = "controllino"
    device: str = "dro"

    def as_dict(self) -> dict[str, object]:
        return {**dict.fromkeys(CSV_COLUMNS, ""), "action": "reading_state",
                "source": self.source, "device": self.device,
                "set_point": "off", "timeout_s": self.timeout_s}


@dataclass(frozen=True)
class PressureReadingAction:
    device: str
    minimum: float
    maximum: float
    max_age_ms: float | None
    health: str
    timeout_s: float
    set_point: str = "check"
    source: str = "controllino"

    @property
    def monitor_key(self) -> str:
        return f"controllino/pressure{PRESSURE_DEVICES[self.device]['id']}"

    def as_dict(self) -> dict[str, object]:
        unit = PRESSURE_DEVICES[self.device]["unit"]
        return {**dict.fromkeys(CSV_COLUMNS, ""), "action": "reading_state",
                "source": self.source, "device": self.device, "set_point": self.set_point,
                "max_age_ms": self.max_age_ms if self.max_age_ms is not None else "",
                "health": self.health, "timeout_s": self.timeout_s,
                f"min_{unit}": self.minimum, f"max_{unit}": self.maximum}

    def evaluate(self, sample: Mapping[str, object], *, persistent: bool = False) -> dict[str, object]:
        channel = PRESSURE_DEVICES[self.device]
        value = sample.get(f"stepper_pressure{channel['id']}_reading")
        finite = type(value) in (int, float) and math.isfinite(value)
        return {**reading_checks(sample, self.source, self.device,
                                 None if persistent else self.max_age_ms, self.health),
                "pressure": {"ok": finite and self.minimum <= value <= self.maximum,
                             "observed": value, "minimum": self.minimum, "maximum": self.maximum,
                             "unit": channel["unit"], "terminal": channel["terminal"]}}


@dataclass(frozen=True)
class DisablePressureCheckAction:
    device: str
    timeout_s: float
    source: str = "controllino"

    @property
    def monitor_key(self) -> str:
        return f"controllino/pressure{PRESSURE_DEVICES[self.device]['id']}"

    def as_dict(self) -> dict[str, object]:
        return {**dict.fromkeys(CSV_COLUMNS, ""), "action": "reading_state", "source": self.source,
                "device": self.device, "set_point": "off", "timeout_s": self.timeout_s}


@dataclass(frozen=True)
class WaitAction:
    duration_s: float
    source: str = ""

    def as_dict(self) -> dict[str, object]:
        return {**dict.fromkeys(CSV_COLUMNS, ""), "action": "wait", "duration_s": self.duration_s}


ExperimentAction = TelemetryHealthAction | RequestedStateAction | MoveStepperAction | StepperModeAction | StepperHaltAction | ActuatorAction | TemperatureReadingAction | DroReadingAction | PressureReadingAction | DisableDroCheckAction | DisablePressureCheckAction | WaitAction
COMMAND_ACTIONS = (RequestedStateAction, MoveStepperAction, StepperModeAction, StepperHaltAction, ActuatorAction)
PERSISTENT_READINGS = (DroReadingAction, PressureReadingAction)
DISABLE_READINGS = (DisableDroCheckAction, DisablePressureCheckAction)


def monitor_key(action: ExperimentAction) -> str:
    return action.monitor_key if isinstance(action, (PressureReadingAction, DisablePressureCheckAction)) else "controllino/dro"


@dataclass(frozen=True)
class ExperimentSheet:
    main: tuple[ExperimentAction, ...]
    fail_safe: tuple[ExperimentAction, ...] = ()


def _parse_sections(main_csv: str, fail_safe_csv: str) -> ExperimentSheet:
    sequences = []
    for label, contents in (("Main sequence", main_csv), ("Fail safe", fail_safe_csv)):
        try:
            sequences.append(_parse_sequence(contents, allow_empty=label == "Fail safe")
                             if contents.strip() or label == "Main sequence" else ())
        except ValueError as exc:
            raise ValueError(f"{label}: {exc}") from exc
    if sum(len(sequence) for sequence in sequences) > MAX_ROWS:
        raise ValueError("Spreadsheet exceeds 1000 action rows across both sections")
    return ExperimentSheet(*sequences)


def parse_worksheet(csv_text: object, fail_safe_csv: object = None) -> ExperimentSheet:
    """Validate separate CSV fields, also accepting the earlier combined format."""
    if not isinstance(csv_text, str):
        raise ValueError("csv must be spreadsheet text exported as CSV")
    if fail_safe_csv is not None and not isinstance(fail_safe_csv, str):
        raise ValueError("fail_safe_csv must be spreadsheet text exported as CSV")
    if len(csv_text.encode("utf-8")) + len((fail_safe_csv or "").encode("utf-8")) > MAX_CSV_BYTES:
        raise ValueError("Spreadsheet exceeds 256 KiB across both sections")
    try:
        reader = csv.reader(StringIO(csv_text.lstrip("\ufeff")), strict=True)
        header = [cell.strip() for cell in next(reader, [])]
        if not any(column.startswith(FAIL_SAFE_PREFIX) for column in header):
            return _parse_sections(csv_text, fail_safe_csv or "")
        if fail_safe_csv and fail_safe_csv.strip():
            raise ValueError("The main CSV already contains fail-safe columns; use a main-only CSV or clear the separate fail-safe field")
        split = next(index for index, column in enumerate(header) if column.startswith(FAIL_SAFE_PREFIX))
        groups = (header[:split], [column.removeprefix(FAIL_SAFE_PREFIX) for column in header[split:]])
        if any(not column.startswith(FAIL_SAFE_PREFIX) for column in header[split:]):
            raise ValueError("Fail-safe columns must follow the main sequence and start with fail_safe_")
        outputs = [StringIO(), StringIO()]
        writers = [csv.writer(output) for output in outputs]
        for writer, columns in zip(writers, groups):
            writer.writerow(columns)
        for row, cells in enumerate(reader, 1):
            if not cells or all(not cell.strip() for cell in cells):
                continue
            if len(cells) != len(header):
                raise ValueError(f"Row {row}: expected {len(header)} cells")
            writers[0].writerow(cells[:split])
            writers[1].writerow(cells[split:])
        return _parse_sections(*(output.getvalue() for output in outputs))
    except csv.Error as exc:
        raise ValueError(f"Invalid CSV: {exc}") from exc


def parse_program(csv_text: object) -> tuple[ExperimentAction, ...]:
    """Return main actions, also linting the optional fail-safe section."""
    return parse_worksheet(csv_text).main


def _parse_sequence(csv_text: object, *, allow_empty: bool = False) -> tuple[ExperimentAction, ...]:
    """Reject ambiguous or unsupported worksheets before anything starts."""
    if not isinstance(csv_text, str):
        raise ValueError("csv must be spreadsheet text exported as CSV")
    if len(csv_text.encode("utf-8")) > MAX_CSV_BYTES:
        raise ValueError("Spreadsheet exceeds 256 KiB")
    try:
        reader = csv.reader(StringIO(csv_text.lstrip("\ufeff")), strict=True)
        header = next(reader, [])
        header = [cell.strip() for cell in header]
        if (len(header) != len(set(header)) or not set(BASE_CSV_COLUMNS) <= set(header)
                or not set(header) <= set(CSV_COLUMNS)):
            raise ValueError(f"CSV columns must be: {', '.join(BASE_CSV_COLUMNS)}; optional: set_point, {', '.join((*MOVE_COLUMNS, *DEVICE_COLUMNS, *READING_COLUMNS))}")
        actions = []
        for cells in reader:
            if not cells or all(not cell.strip() for cell in cells):
                continue
            row = len(actions) + 1
            if row > MAX_ROWS:
                raise ValueError("Spreadsheet exceeds 1000 action rows")
            if len(cells) != len(header):
                raise ValueError(f"Row {row}: expected {len(header)} cells")
            values = dict(zip(header, (cell.strip() for cell in cells)))
            if values["action"] == "wait":
                if any(values.get(column, "") for column in CSV_COLUMNS if column not in ("action", "duration_s")):
                    raise ValueError(f"Row {row}: wait uses only action and duration_s")
                actions.append(WaitAction(_number(values.get("duration_s", ""), "duration_s", row, positive=True)))
                continue
            timeout_s = _number(values["timeout_s"], "timeout_s", row, positive=True)
            if (values["action"] == "requested_state" and values.get("device") == "can_motor"):
                if values["source"] != "controllino" or values.get("set_point") != "speed" or values["health"] != "ok":
                    raise ValueError(f"Row {row}: CAN motor requires controllino, set_point=speed and health=ok")
                if any(values.get(column, "") for column in ("pulse_us", "speed_mm_s", "direction", *READING_COLUMNS)):
                    raise ValueError(f"Row {row}: CAN motor uses only rpm and duration_s request columns")
                try:
                    rpm_number = Decimal(values.get("rpm", ""))
                    if not rpm_number.is_finite() or rpm_number != rpm_number.to_integral_value():
                        raise ValueError("rpm must be a finite integer")
                    if rpm_number.copy_abs() > core.CUBEMARS_PROTOCOL_MAX_RPM:
                        raise ValueError(f"rpm must be from {-core.CUBEMARS_PROTOCOL_MAX_RPM} through {core.CUBEMARS_PROTOCOL_MAX_RPM}")
                    rpm = int(rpm_number)
                    leased = rpm != 0 and not values.get("duration_s", "")
                    duration = Decimal(values.get("duration_s", "")) if rpm and not leased else Decimal(0)
                    if not duration.is_finite() or not 0 <= duration <= Decimal(core.CUBEMARS_PROTOCOL_MAX_DURATION_MS) / 1000:
                        raise ValueError("duration_s is outside the bounded CAN motor run limits")
                    milliseconds = duration * 1000
                    if not milliseconds.is_finite() or milliseconds != milliseconds.to_integral_value():
                        raise ValueError("duration_s must resolve to a whole number of milliseconds")
                    if leased:
                        duration_ms = None
                    else:
                        rpm, duration_ms = core.validate_cubemars_command(rpm, int(milliseconds))
                except (ValueError, InvalidOperation) as exc:
                    raise ValueError(f"Row {row}: {exc}") from exc
                actions.append(ActuatorAction(values["source"], "can_motor", "speed",
                    _number(values["max_age_ms"], "max_age_ms", row, positive=False),
                    values["health"], timeout_s, rpm=rpm, duration_ms=duration_ms))
                continue
            if values.get("rpm", ""):
                raise ValueError(f"Row {row}: rpm is only applicable to CAN motor requests")
            if values["action"] == "reading_state":
                source, device = values["source"], values.get("device")
                set_point = values.get("set_point", "") or "check"
                if set_point not in ("check", "on", "off"):
                    raise ValueError(f"Row {row}: reading_state set_point must be check, on, or off")
                pressure = PRESSURE_DEVICES.get(device) if source == "controllino" else None
                if set_point != "check" and (source, device) != ("controllino", "dro") and pressure is None:
                    raise ValueError(f"Row {row}: persistent reading supports Controllino DRO and pressure inputs")
                if set_point == "off":
                    if any(values.get(column, "") for column in CSV_COLUMNS
                           if column not in ("action", "source", "device", "set_point", "timeout_s")):
                        raise ValueError(f"Row {row}: off requires blank check/request columns")
                    actions.append(DisablePressureCheckAction(device, timeout_s) if pressure
                                   else DisableDroCheckAction(timeout_s))
                    continue
                if values["health"] not in ("", "ok") or any(values.get(column, "") for column in ("pulse_us", *MOVE_COLUMNS)):
                    raise ValueError(f"Row {row}: reading_state allows health blank or ok and requires blank pulse/motion columns")
                age = (_number(values["max_age_ms"], "max_age_ms", row, positive=False)
                       if values["max_age_ms"] else None)
                if source == "ed593" and device in DEVICE_REQUIREMENTS["ed593"]:
                    bounds = ("min_c", "max_c")
                elif source == "controllino" and device == "dro":
                    bounds = ("min_mm", "max_mm")
                elif pressure:
                    bounds = (f"min_{pressure['unit']}", f"max_{pressure['unit']}")
                else:
                    raise ValueError(f"Row {row}: reading_state supports ED593 thermocouples or Controllino DRO/pressure inputs")
                if any(values.get(column, "") for column in READING_COLUMNS if column not in bounds):
                    raise ValueError(f"Row {row}: reading columns do not apply to {device}")
                try:
                    lower, upper = (float(values.get(column, "")) for column in bounds)
                except ValueError as exc:
                    raise ValueError(f"Row {row}: {' and '.join(bounds)} must be finite numbers") from exc
                if not math.isfinite(lower) or not math.isfinite(upper) or lower > upper:
                    raise ValueError(f"Row {row}: {' and '.join(bounds)} must be finite with minimum <= maximum")
                if source == "ed593":
                    actions.append(TemperatureReadingAction(device, lower, upper, age, values["health"], timeout_s))
                elif pressure:
                    actions.append(PressureReadingAction(device, lower, upper, age, values["health"], timeout_s, set_point))
                else:
                    actions.append(DroReadingAction(device, age, values["health"], timeout_s, lower, upper, set_point=set_point))
                continue
            if any(values.get(column, "") for column in READING_COLUMNS):
                raise ValueError(f"Row {row}: reading columns are only applicable to reading_state")
            if (values["action"] == "requested_state" and values.get("device", "")
                    and not (values["source"] == "controllino"
                             and values.get("set_point") in (*STEPPER_MODES, "move", "halt"))):
                devices = tuple(part.strip() for part in values["device"].split(";"))
                if any(not part for part in devices) or len(devices) != len(set(devices)):
                    raise ValueError(f"Row {row}: device targets must be nonempty and unique")
                device = ";".join(devices)
                source = values["source"]
                set_point = values.get("set_point", "")
                esp32_solenoids = {f"solenoid{i + 1}" for i in range(core.ESP32_SOLENOID_COUNT)}
                controllino_solenoids = {f"solenoid{r['index'] + 1}" for r in core.CONTROLLINO_RELAYS}
                solenoids = esp32_solenoids | controllino_solenoids
                compatible = set(devices) <= solenoids or devices == ("brushless_motor",)
                valid_source = compatible and all(
                    (target in esp32_solenoids and source == "esp32")
                    or (target in controllino_solenoids | {"brushless_motor"} and source == "controllino")
                    for target in devices
                )
                if not valid_source:
                    raise ValueError(f"Row {row}: unsupported actuator/source combination")
                if set_point not in (("on", "off", "pulse") if device == "brushless_motor" else ("open", "closed")):
                    raise ValueError(f"Row {row}: solenoid set_point must be open/closed; brushless_motor supports on/off/pulse")
                if values["health"] != "ok":
                    raise ValueError(f"Row {row}: actuator requires health=ok")
                if any(values.get(column, "") for column in MOVE_COLUMNS):
                    raise ValueError(f"Row {row}: actuator requires blank motion columns")
                pulse = None
                if set_point == "pulse":
                    number = _number(values.get("pulse_us", ""), "pulse_us", row, positive=True)
                    if not number.is_integer():
                        raise ValueError(f"Row {row}: pulse_us must be an integer")
                    pulse = int(number)
                    try:
                        core.UsbStepperSource._brushless_pulse_us(pulse)
                    except ValueError as exc:
                        raise ValueError(f"Row {row}: {exc}") from exc
                elif values.get("pulse_us", ""):
                    raise ValueError(f"Row {row}: pulse_us is only applicable to set_point=pulse")
                actions.append(ActuatorAction(source, device, set_point,
                    _number(values["max_age_ms"], "max_age_ms", row, positive=False),
                    values["health"], timeout_s, pulse))
                continue
            if values.get("pulse_us", ""):
                raise ValueError(f"Row {row}: pulse_us is only applicable to actuator requests")
            if values["action"] == "requested_state":
                if values["source"] == "controllino" and values.get("set_point") == "halt":
                    if values.get("device") != "stepper" or values["health"] != "ok":
                        raise ValueError(f"Row {row}: halt requires device=stepper and health=ok")
                    if any(values.get(column, "") for column in MOVE_COLUMNS):
                        raise ValueError(f"Row {row}: halt requires blank motion columns")
                    actions.append(StepperHaltAction(
                        _number(values["max_age_ms"], "max_age_ms", row, positive=False),
                        values["health"], timeout_s))
                    continue
                if values["source"] == "controllino" and values.get("set_point") in STEPPER_MODES:
                    if values.get("device", "") not in ("", "stepper"):
                        raise ValueError(f"Row {row}: mode change targets device=stepper")
                    if values["health"] != "ok":
                        raise ValueError(f"Row {row}: mode change requires health=ok")
                    if any(values.get(column, "") for column in MOVE_COLUMNS):
                        raise ValueError(f"Row {row}: mode change requires blank motion columns")
                    actions.append(StepperModeAction(
                        values["set_point"],
                        _number(values["max_age_ms"], "max_age_ms", row, positive=False),
                        values["health"], timeout_s,
                    ))
                    continue
                if values["source"] == "controllino" and values.get("set_point") == "move":
                    if values.get("device", "") not in ("", "stepper"):
                        raise ValueError(f"Row {row}: move targets device=stepper")
                    if values["health"] != "ok":
                        raise ValueError(f"Row {row}: move requires health=ok")
                    if values.get("direction") not in ("forward", "reverse"):
                        raise ValueError(f"Row {row}: direction must be forward or reverse")
                    move = MoveStepperAction(
                        _number(values.get("speed_mm_s", ""), "speed_mm_s", row, positive=True),
                        _number(values.get("duration_s", ""), "duration_s", row, positive=True),
                        values["direction"],
                        _number(values["max_age_ms"], "max_age_ms", row, positive=False),
                        values["health"], timeout_s,
                    )
                    if not math.isfinite(move.distance_mm) or move.distance_mm <= 0:
                        raise ValueError(f"Row {row}: speed × duration must give positive finite distance")
                    try:
                        core.validate_stepper_move(move.distance_mm, move.speed_mm_s,
                                                   mode="controllino" if move.source == "controllino" else "")
                    except ValueError as exc:
                        raise ValueError(f"Row {row}: {exc}") from exc
                    actions.append(move)
                    continue
                if values["source"] != "recording" or values.get("set_point") not in ("on", "off"):
                    raise ValueError(f"Row {row}: requested_state supports recording/on, off or controllino/move, positional, directional")
                if any(values.get(column, "") for column in ("max_age_ms", "health", "device")):
                    raise ValueError(f"Row {row}: recording requires blank max_age_ms, health, device")
                if any(values.get(column, "") for column in MOVE_COLUMNS):
                    raise ValueError(f"Row {row}: recording requires blank motion columns")
                actions.append(RequestedStateAction("recording", values["set_point"], timeout_s))
                continue
            if values["action"] != "telemetry_health":
                raise ValueError(f"Row {row}: action must be telemetry_health, reading_state, requested_state, or wait; Start is external")
            if values.get("set_point", ""):
                raise ValueError(f"Row {row}: telemetry_health requires a blank set_point")
            if any(values.get(column, "") for column in MOVE_COLUMNS):
                raise ValueError(f"Row {row}: telemetry_health requires blank motion columns")
            source = values["source"]
            if source not in DEVICE_REQUIREMENTS:
                raise ValueError(f"Row {row}: source must be esp32, dxmr90, controllino, or ed593")
            if values["health"] != "ok":
                raise ValueError(f"Row {row}: health must be ok (available telemetry, no transport error)")
            devices = (tuple(part.strip() for part in values.get("device", "").split(";"))
                       if values.get("device", "") else ())
            if any(not device for device in devices) or len(devices) != len(set(devices)):
                raise ValueError(f"Row {row}: device targets must be nonempty and unique")
            unknown = set(devices) - DEVICE_REQUIREMENTS[source].keys()
            if unknown:
                raise ValueError(f"Row {row}: unsupported {source} devices: {', '.join(sorted(unknown))}")
            actions.append(TelemetryHealthAction(
                source=source,
                max_age_ms=_number(values["max_age_ms"], "max_age_ms", row, positive=False),
                health=values["health"],
                devices=devices,
                timeout_s=timeout_s,
            ))
    except csv.Error as exc:
        raise ValueError(f"Invalid CSV: {exc}") from exc
    if not actions and not allow_empty:
        raise ValueError("Spreadsheet must contain at least one action row")
    active = set()
    leased_motor = False
    for row, action in enumerate(actions, 1):
        if isinstance(action, ActuatorAction) and action.device == "can_motor":
            if action.rpm == 0:
                leased_motor = False
            elif action.duration_ms is None:
                leased_motor = True
            elif leased_motor:
                raise ValueError(f"Row {row}: stop the leased CAN motor before a timed run")
        if isinstance(action, PERSISTENT_READINGS) and action.set_point == "on":
            key = monitor_key(action)
            if key in active:
                raise ValueError(f"Row {row}: {action.device} check already enabled; disable it before replacing it")
            active.add(key)
        elif isinstance(action, DISABLE_READINGS):
            key = monitor_key(action)
            if key not in active:
                raise ValueError(f"Row {row}: no persistent {action.device} check to disable")
            active.remove(key)
    if active:
        raise ValueError("An on reading check requires an explicit off row before experiment end")
    if leased_motor:
        raise ValueError("A CAN motor row with blank duration_s requires an explicit rpm=0 stop row")
    return tuple(actions)


class ExperimentRunner:
    """A sequential state machine with explicit Start and telemetry events."""

    def __init__(self, request_state: Callable[[ExperimentAction], object] | None = None,
                 abort_state: Callable[[MoveStepperAction], object] | None = None) -> None:
        self.program: tuple[ExperimentAction, ...] = ()
        self.fail_safe_program: tuple[ExperimentAction, ...] = ()
        self.sequence = "main"
        self.failure: dict[str, object] | None = None
        self.request_state = request_state
        self.abort_state = abort_state
        self.name = ""
        self.state = "empty"
        self.revision = 0
        self.program_id = 0
        self.current_index = 0
        self.row_started_s: float | None = None
        self.started_s: float | None = None
        self.finished_s: float | None = None
        self.results: list[dict[str, object]] = []
        self.events: list[dict[str, object]] = []
        self.monitors: dict[str, dict[str, object]] = {}
        self._monitor_actions: dict[str, DroReadingAction | PressureReadingAction] = {}
        self._last_sample: dict[str, object] = {}
        self._last_sample_s: float | None = None
        self._pending_request: Future | None = None
        self._pending_stop: Future | None = None
        self._retired_requests: list[tuple[Future, dict[str, object]]] = []

    @property
    def active_program(self) -> tuple[ExperimentAction, ...]:
        return self.fail_safe_program if self.sequence == "fail_safe" else self.program

    def _event(self, event: str, now_s: float, **details: object) -> None:
        self.revision += 1
        self.events.append({"event": event, "elapsed_s": now_s, "sequence": self.sequence, **details})

    def load(self, csv_text: object, name: str, now_s: float, *, fail_safe_csv: object = None) -> None:
        if self.state == "running":
            raise RuntimeError("The experiment is running; wait for it to finish before loading")
        worksheet = parse_worksheet(csv_text, fail_safe_csv)
        self.program, self.fail_safe_program = worksheet.main, worksheet.fail_safe
        self.sequence, self.failure = "main", None
        self.name = name
        self.program_id += 1
        self.state = "ready"
        self.current_index = 0
        self.row_started_s = self.started_s = self.finished_s = None
        self.results = []
        self.events = []
        self.monitors = {}
        self._monitor_actions = {}
        self._last_sample = {}
        self._last_sample_s = None
        self._pending_request = None
        self._pending_stop = None
        self._retired_requests = []
        self._event("loaded", now_s)

    def start(self, now_s: float, program_id: object = None) -> None:
        if not self.program:
            raise RuntimeError("Load a spreadsheet before starting")
        if self.state == "running":
            raise RuntimeError("The experiment is already running")
        if program_id is not None and (type(program_id) is not int or program_id != self.program_id):
            raise RuntimeError("The loaded spreadsheet has changed; review it before starting")
        self.state = "running"
        self.sequence, self.failure = "main", None
        self.current_index = 0
        self.started_s = now_s
        self.finished_s = None
        self.results = []
        self.events = []
        self.monitors = {}
        self._monitor_actions = {}
        self._last_sample = {}
        self._last_sample_s = None
        self._pending_request = None
        self._pending_stop = None
        self._retired_requests = []
        self._event("start", now_s, action="start")
        self._begin_row(now_s)

    def _begin_row(self, now_s: float) -> None:
        self.row_started_s = now_s
        self.results.append({
            "row": self.current_index + 1, "sequence": self.sequence, "status": "waiting", "checks": {},
        })
        self._event("row_started", now_s, row=self.current_index + 1,
                    action=self.active_program[self.current_index].as_dict()["action"],
                    source=self.active_program[self.current_index].source)

    def _accept_request(self, action: ExperimentAction, request: object, now_s: float) -> None:
        result = self.results[-1]
        if isinstance(request, Mapping) and "command_sent_s" in request:
            self._mark_command_sent(request["command_sent_s"])
        if isinstance(action, MoveStepperAction):
            if not isinstance(request, Mapping) or not isinstance(request.get("command_id"), str):
                raise RuntimeError("Move dispatch did not supply a command ID")
            result["request"] = dict(request)
        elif isinstance(action, ActuatorAction) and isinstance(request, Mapping):
            result["request"] = dict(request)
            failures = [f"{device}: {details['error']}"
                        for device, details in request.get("targets", {}).items()
                        if details.get("status") == "failed"]
            if failures:
                raise RuntimeError("Actuator dispatch failed: " + "; ".join(failures))
        if "command_sent_s" not in result:
            self._mark_command_sent(now_s)
        result.update(requested=True, request_pending=False)
        self._event("command_completed", now_s, row=self.current_index + 1)

    def _mark_command_sent(self, sent_s: float) -> None:
        result = self.results[-1]
        if "command_sent_s" not in result:
            result["command_sent_s"] = sent_s
            self._event("command_sent", sent_s, row=self.current_index + 1)

    def _consume_send_event(self, future: Future) -> None:
        state = getattr(future, "dispatch_state", {})
        sent_s = state.get("sent_s")
        if sent_s is not None:
            self._mark_command_sent(sent_s)

    def on_io_event(self, now_s: float) -> None:
        """Consume completed I/O without waiting, including stops after failure."""
        if self.state == "running" and self._pending_request is not None:
            self._consume_send_event(self._pending_request)
        if self._pending_stop is not None and self._pending_stop.done():
            future, self._pending_stop = self._pending_stop, None
            result = self.results[-1]
            result["stop_pending"] = False
            try:
                future.result()
                result["stop_requested"] = True
            except Exception as exc:
                result["stop_error"] = str(exc)
            self._event("stop_completed", now_s, row=self.current_index + 1)
        if self.state != "running" and self._pending_request is not None:
            self._retired_requests.append((self._pending_request, self.results[-1]))
            self._pending_request = None
        for future, result in list(self._retired_requests):
            if not future.done():
                continue
            self._retired_requests.remove((future, result))
            result["request_pending"] = False
            if future.cancelled():
                result["request_cancelled"] = True
            else:
                try:
                    request = future.result()
                    if isinstance(request, Mapping):
                        result["request"] = dict(request)
                    result["request_finished_after_failure"] = True
                except Exception as exc:
                    result["request_error"] = str(exc)
            self._event("command_completed_after_failure", now_s, row=result["row"], sequence=result["sequence"])

    def on_sample(self, sample: Mapping[str, object], now_s: float,
                  actual_states: Mapping[str, object] | None = None) -> None:
        self.on_io_event(now_s)
        if self.state != "running" or now_s < self.row_started_s:
            return
        # Update evidence before timer checks so an arriving fresh sample is used.
        self._last_sample = dict(sample)
        self._last_sample_s = now_s
        # Row deadlines still reject late completion evidence.
        if self.tick(now_s):
            return
        action = self.active_program[self.current_index]
        result = self.results[-1]
        if isinstance(action, WaitAction):
            return  # Timer ticks advance a dwell; telemetry and monitors remain independent.
        if isinstance(action, DISABLE_READINGS):
            key = monitor_key(action)
            self._monitor_actions.pop(key, None)
            self.monitors.setdefault(key, {}).update(active=False, disabled_row=self.current_index + 1, disabled_s=now_s)
            self._event("monitor_disabled", now_s, row=self.current_index + 1, device=action.device)
            checks = {"monitor_disabled": {"ok": True, "observed": {"device": action.device, "active": False}}}
        elif isinstance(action, COMMAND_ACTIONS):
            if self._pending_request is not None:
                future = self._pending_request
                if not future.done():
                    return  # Monitoring already ran above; never await command I/O.
                self._pending_request = None
                try:
                    self._accept_request(action, future.result(), now_s)
                except Exception as exc:
                    result.update(error=str(exc), request_pending=False)
                    self.fail("request_failed", now_s)
                return  # Actual-state confirmation needs a subsequent sample.
            if not result.get("requested"):
                if isinstance(action, (MoveStepperAction, StepperModeAction, StepperHaltAction, ActuatorAction)):
                    checks = source_checks(sample, action.source, action.max_age_ms, action.health)
                    if result["checks"] != checks:
                        result["checks"] = checks
                        self.revision += 1
                    if not all(check["ok"] for check in checks.values()):
                        if self.sequence == "fail_safe":
                            # Do not strand every later shutdown action behind
                            # a pre-dispatch requirement that already fails.
                            self.fail("command_requirements_failed", now_s)
                        return
                if self.request_state is None:
                    self.fail("requested_state_unavailable", now_s)
                    return
                self._event("state_requested", now_s, row=self.current_index + 1,
                            source=action.source, set_point=action.set_point)
                result["request_attempted"] = True
                try:
                    request = self.request_state(action)
                    if isinstance(request, Future):
                        self._pending_request = request
                        self._consume_send_event(request)
                        result["request_pending"] = True
                        self.revision += 1
                        if not request.done():
                            return
                        self._pending_request = None
                        request = request.result()
                    self._accept_request(action, request, now_s)
                except Exception as exc:
                    result.update(error=str(exc), request_pending=False)
                    self.fail("request_failed", now_s)
                    return
                return  # Confirm on the next state event, never optimistically.
            if isinstance(action, MoveStepperAction):
                started = result.get("motion_started", False)
                checks = action.evaluate(sample, result["request"]["command_id"], started=started)
                error = (actual_states or {}).get("stepper_command_error")
                if error and not started:
                    result["checks"] = checks
                    result["error"] = str(error)
                    self.fail("move_rejected", now_s)
                    return
                if not started and (not checks["freshness"]["ok"] or not checks["health"]["ok"]):
                    # Allow telemetry to recover within the start handshake deadline.
                    if result["checks"] != checks:
                        result["checks"] = checks
                        self.revision += 1
                    return
                move = checks["move"]
                matching = move["command_id"] == move["expected_command_id"]
                if matching and move["state"] in ("aborted", "emergency_stop", "limit_blocked", "fault"):
                    result["checks"] = checks
                    result["error"] = str(sample.get("stepper_fault") or sample.get("stepper_blocked_reason") or move["state"])
                    self.fail("move_aborted", now_s)
                    return
                if not started and matching and (
                        (move["state"] == "moving" and move["moving"] is True) or move["ok"]):
                    result.update(motion_started=True, motion_started_s=now_s)
                    self._event("motion_started", now_s, row=self.current_index + 1,
                                command_id=move["expected_command_id"])
                    checks = action.evaluate(sample, move["expected_command_id"], started=True)
            elif isinstance(action, (StepperModeAction, StepperHaltAction, ActuatorAction)):
                ramped_stop = bool(result.get("request", {}).get("ramped_stop"))
                stop_started = result.get("stop_started", False)
                checks = action.evaluate(sample)
                if stop_started:
                    checks.pop("freshness", None)
                    checks.pop("health", None)
                if isinstance(action, ActuatorAction) and action.device == "can_motor":
                    before = result.get("request", {}).get("before_sequence")
                    sequence = sample.get("stepper_can_motor_command_sequence")
                    checks["command_accepted"] = {
                        "ok": type(before) is int and type(sequence) is int and sequence != before,
                        "before_sequence": before, "observed_sequence": sequence,
                        "evidence": "firmware_command_counter",
                    }
                    token = result.get("request", {}).get("token")
                    if token and action.rpm:
                        checks["manual_state"] = {
                            "ok": sample.get("stepper_can_motor_active") is True
                                  and sample.get("stepper_can_motor_manual_token") == token,
                            "expected_token": token,
                            "observed_token": sample.get("stepper_can_motor_manual_token"),
                            "active": sample.get("stepper_can_motor_active"),
                        }
                error = (actual_states or {}).get("stepper_command_error")
                if error and action.source == "controllino" and not stop_started:
                    result["checks"] = checks
                    result["error"] = str(error)
                    self.fail("actuator_rejected" if isinstance(action, ActuatorAction) else "mode_rejected", now_s)
                    return
                if not stop_started and (not checks["freshness"]["ok"] or not checks["health"]["ok"]):
                    result["checks"] = checks
                    self.fail("actuator_telemetry_unhealthy" if isinstance(action, ActuatorAction) else "mode_telemetry_unhealthy", now_s)
                    return
                if ramped_stop:
                    if sample.get("stepper_can_motor_active") is False and sample.get("stepper_can_motor_error") != "operator_stop":
                        result.update(checks=checks, error=str(sample.get("stepper_can_motor_error")))
                        self.fail("motor_stop_failed", now_s)
                        return
                    if not stop_started and checks["command_accepted"]["ok"] and sample.get("stepper_can_motor_target_rpm") == 0:
                        result.update(stop_started=True, stop_started_s=now_s)
                        self._event("stop_started", now_s, row=self.current_index + 1)
                        checks.pop("freshness", None)
                        checks.pop("health", None)
            else:
                checks = action.evaluate(actual_states or {})
        else:
            checks = action.evaluate(sample)
        if isinstance(action, (TemperatureReadingAction, *PERSISTENT_READINGS)) and not all(check["ok"] for check in checks.values()):
            result["checks"] = checks
            self.fail("reading_check_failed", now_s)
            return
        if result["checks"] != checks:
            result["checks"] = checks
            self.revision += 1
        if not all(check["ok"] for check in checks.values()):
            return
        if isinstance(action, PERSISTENT_READINGS) and action.set_point == "on":
            key = monitor_key(action)
            self._monitor_actions[key] = action
            self.monitors[key] = {
                "active": True, "row": self.current_index + 1, "action": action.as_dict(),
                "checks": action.evaluate(sample, persistent=True), "checked_s": now_s,
                "phase": "persistent",
            }
            self._event("monitor_enabled", now_s, row=self.current_index + 1, device=action.device)
        self._pass_row(now_s, checks)

    def _pass_row(self, now_s: float, checks: Mapping[str, object]) -> None:
        action = self.active_program[self.current_index]
        result = self.results[-1]
        result.update(status="passed", finished_s=now_s, checks=deepcopy(dict(checks)))
        self._event("row_passed", now_s, row=self.current_index + 1,
                    source=action.source, checks=deepcopy(checks))
        self._advance_row(now_s)

    def _advance_row(self, now_s: float) -> None:
        self.current_index += 1
        if self.current_index == len(self.active_program):
            self.state = "failed" if self.sequence == "fail_safe" else "completed"
            self.finished_s = now_s
            self.row_started_s = None
            self._event("fail_safe_completed" if self.sequence == "fail_safe" else "completed", now_s)
        else:
            # Each subsequent row consumes a subsequent telemetry event.
            self._begin_row(now_s)

    def tick(self, now_s: float) -> bool:
        """Deadline events also fail a check when no telemetry ever arrives."""
        self.on_io_event(now_s)
        if self.state != "running":
            return False
        for key, monitor_action in self._monitor_actions.items():
            sample = dict(self._last_sample)
            checks = monitor_action.evaluate(sample, persistent=True)
            monitor = self.monitors[key]
            if monitor["checks"] != checks:
                monitor.update(checks=deepcopy(checks), checked_s=now_s)
                self.revision += 1
            if not all(check["ok"] for check in checks.values()):
                self.results[-1].update(monitor_row=monitor["row"],
                                        monitor_device=monitor_action.device,
                                        monitor_checks=deepcopy(checks))
                self.fail("persistent_reading_check_failed", now_s)
                return True
        action = self.active_program[self.current_index]
        assert self.row_started_s is not None
        if isinstance(action, WaitAction):
            elapsed = max(0.0, now_s - self.row_started_s)
            checks = {"wait": {"ok": elapsed >= action.duration_s,
                               "elapsed_s": elapsed, "duration_s": action.duration_s}}
            self.results[-1]["checks"] = checks
            self.revision += 1
            if elapsed >= action.duration_s:
                self._pass_row(now_s, checks)
                return True
            return False
        if ((isinstance(action, MoveStepperAction) and self.results[-1].get("motion_started"))
                or self.results[-1].get("stop_started")):
            return False
        deadline = self._row_deadline_s()
        if deadline is None or now_s < deadline:
            return False
        self.fail("timeout", now_s)
        return True

    def fail(self, reason: str, now_s: float, *, run_fail_safe: bool = True) -> None:
        if self.state != "running":
            return
        self.results[-1].update(status="failed", reason=reason, finished_s=now_s)
        if run_fail_safe and (self.fail_safe_program or self.sequence == "fail_safe"):
            result = self.results[-1]
            self._event("row_failed", now_s, row=self.current_index + 1, reason=reason,
                        checks=deepcopy(result["checks"]))
            if self._pending_request is not None:
                self._pending_request.cancel()
                self._retired_requests.append((self._pending_request, result))
                self._pending_request = None
            self._monitor_actions.clear()
            for monitor in self.monitors.values():
                if monitor["active"]:
                    monitor.update(active=False, disabled_s=now_s, disabled_reason="sequence_failed")
            if self.sequence == "main":
                self.failure = result
                self.sequence = "fail_safe"
                self.current_index = 0
                self._event("fail_safe_started", now_s)
                self._begin_row(now_s)
            else:
                # A fail-safe failure is recorded, never recursively re-entered.
                self._advance_row(now_s)
            self.on_io_event(now_s)
            return
        self.state = "failed"
        self.finished_s = now_s
        action = self.active_program[self.current_index]
        if self._pending_request is not None:
            self._pending_request.cancel()  # Only cancels work that has not begun.
        if (isinstance(action, MoveStepperAction) and self.results[-1].get("request_attempted")
                and self.abort_state is not None):
            try:
                stop = self.abort_state(action)
                if isinstance(stop, Future):
                    self._pending_stop = stop
                    self.results[-1]["stop_pending"] = True
                else:
                    self.results[-1]["stop_requested"] = True
            except (OSError, RuntimeError, ValueError) as exc:
                self.results[-1]["stop_error"] = str(exc)
        self.on_io_event(now_s)
        self._event("row_failed", now_s, row=self.current_index + 1, reason=reason,
                    checks=deepcopy(self.results[-1]["checks"]))

    def _row_deadline_s(self) -> float | None:
        action = self.active_program[self.current_index] if self.state == "running" else None
        if action is None or self.row_started_s is None:
            return None
        result = self.results[-1]
        if isinstance(action, WaitAction):
            return self.row_started_s + action.duration_s
        if result.get("motion_started") or result.get("stop_started"):
            return None
        if isinstance(action, COMMAND_ACTIONS):
            sent_s = result.get("command_sent_s")
            return sent_s + action.timeout_s if sent_s is not None else None
        return self.row_started_s + action.timeout_s

    def snapshot(self) -> dict[str, object]:
        deadline = self._row_deadline_s()
        return deepcopy({
            "state": self.state,
            "revision": self.revision,
            "program_id": self.program_id,
            "name": self.name,
            "columns": list(CSV_COLUMNS),
            "csv_input_fields": list(CSV_INPUT_FIELDS),
            "program": [action.as_dict() for action in self.program],
            "fail_safe_program": [action.as_dict() for action in self.fail_safe_program],
            "sequence": self.sequence,
            "failure": self.failure,
            "current_row": self.current_index + 1 if self.state == "running" else None,
            "started_s": self.started_s,
            "finished_s": self.finished_s,
            "deadline_s": deadline,
            "monitors": self.monitors,
            "results": self.results,
            "events": self.events,
        })

    def recording_snapshot(self) -> dict[str, object]:
        """Freeze loaded, validated definitions, independently of editor drafts."""
        def serialize(program: tuple[ExperimentAction, ...]) -> str:
            output = StringIO()
            writer = csv.DictWriter(output, fieldnames=CSV_COLUMNS, lineterminator="\n")
            writer.writeheader()
            writer.writerows(action.as_dict() for action in program)
            return output.getvalue()

        return {"name": self.name, "program_id": self.program_id,
                "state_at_recording_start": self.state,
                "csv": serialize(self.program), "fail_safe_csv": serialize(self.fail_safe_program)}
