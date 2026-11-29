"""Experiment state, cross-device sampling, recording, and request coordination.

DeviceControls (supervisor_core.py) owns device rules and confirmations.
This module owns locks/waits and persisted application settings; http.py and
static/* own the webpage. No wire encoding or controller polarity belongs here.
"""

from __future__ import annotations

import math
import threading
import time
import uuid
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

try:
    from ..recorder import FlowRunRecorder, list_recordings, resolve_artifact
    from .. import supervisor_core as core
    from ..controllino_io import pressure_descriptors, transform_pressure_sample, transform_pitot_sample
except ImportError:  # pragma: no cover - direct dashboard.py execution
    from recorder import FlowRunRecorder, list_recordings, resolve_artifact
    import supervisor_core as core
    from controllino_io import pressure_descriptors, transform_pressure_sample, transform_pitot_sample

from .system_config import SystemConfig
from .recording_upload import RecordingUploader
from .experiment import ActuatorAction, ExperimentRunner, MoveStepperAction, RequestedStateAction, StepperModeAction, StepperHaltAction, source_adapter_name


DEFAULT_EXPERIMENT_PATH = Path(__file__).resolve().parents[1] / "examples" / "record_motor_solenoids.csv"
DEFAULT_FAIL_SAFE_PATH = DEFAULT_EXPERIMENT_PATH.with_name("record_motor_solenoids_fail_safe.csv")

DEFAULT_STALE_AFTER_S = 5.0
DEFAULT_HISTORY_LIMIT = 600
DEFAULT_METADATA = {
    "sample_number": "",
    "sub_number": "",
    "dispenser": "",
    "material": "",
    "powder_flow_rate_g_per_s": "",
    "test_duration_s": "",
    "description": "",
    "notes": "",
}

DRO_VELOCITY_WINDOW_S = 0.65
DRO_VELOCITY_MIN_SPAN_S = 0.15
DRO_VELOCITY_STOP_DEADBAND_MM_S = 0.04


class SourceMerger:
    """Latest-value merge with per-source health and age fields."""

    OPEN_FLOW_PAIRS = (
        ("solenoid1_on", "esp32_f1_gmin"),
        ("solenoid2_on", "esp32_f2_gmin"),
        ("solenoid3_on", "esp32_f3_gmin"),
    )

    def __init__(
        self,
        sources: list[core.SourceAdapter],
        stale_after_s: float = DEFAULT_STALE_AFTER_S,
    ) -> None:
        self.sources = sources
        self.stale_after_s = stale_after_s
        self._latest: dict[str, core.SourceReading] = {}
        self._fresh_readings: list[core.SourceReading] = []

    def poll(self, elapsed_s: float, timestamp: datetime) -> dict[str, object]:
        self._fresh_readings = []
        for source in self.sources:
            reading = source.poll(elapsed_s)
            if reading is not None:
                self._latest[source.name] = reading
                self._fresh_readings.append(reading)

        sample: dict[str, object] = {
            "timestamp_iso": timestamp.isoformat(timespec="milliseconds"),
            "elapsed_s": round(elapsed_s, 3),
        }
        for source in self.sources:
            reading = self._latest.get(source.name)
            if reading is None:
                sample[f"{source.name}_mode"] = source.mode
                sample[f"{source.name}_connected"] = False
                sample[f"{source.name}_age_ms"] = None
                sample.update({field: None for field in source.expected_fields})
                transport_error_field = f"{source.name}_transport_error"
                if transport_error_field in source.expected_fields:
                    sample[transport_error_field] = getattr(source, "last_error", None)
                continue
            age_s = max(0.0, elapsed_s - reading.elapsed_s)
            sample[f"{source.name}_mode"] = reading.mode
            sample[f"{source.name}_connected"] = age_s <= self.stale_after_s
            sample[f"{source.name}_age_ms"] = round(age_s * 1000.0, 1)
            sample.update({field: None for field in source.expected_fields})
            sample.update(reading.values)
            transport_error_field = f"{source.name}_transport_error"
            if transport_error_field in source.expected_fields:
                sample[transport_error_field] = getattr(source, "last_error", None)
        if sample.get("stepper_can_motor_capable"):
            sample["stepper_can_motor_ready"] = (
                sample.get("stepper_can_motor_ready") is True
                and sample.get("stepper_connected") is True
                and not sample.get("stepper_transport_error")
                and core.cubemars_feedback_fresh(sample, sample.get("stepper_age_ms")))
        sample.update(core.solenoid_status(sample))

        sample["esp32_open_flow_gmin"] = self._sum_open_flows(
            sample,
            self.OPEN_FLOW_PAIRS,
        )
        sample["dxmr90_open_total_mass_flow_g_min"] = self._sum_open_flows(
            sample,
            (("solenoid3_on" if sample.get("stepper_mode") == "controllino" else "solenoid4_on",
              "dxmr90_total_mass_flow_g_min"),),
        )
        controllino = sample.get("stepper_mode") == "controllino"
        source = "dxmr90" if controllino else "esp32"
        value = sample.get("dxmr90_port3_mass_flow_g_min" if controllino else "esp32_open_flow_gmin")
        healthy = (sample.get(f"{source}_connected") is True
                   and not sample.get(f"{source}_transport_error"))
        sample["open_line_air_flow_source"] = "dxmr90_port3" if controllino else "esp32_open_channels"
        sample["open_line_air_flow_g_min"] = (
            value if healthy and type(value) in (int, float) and math.isfinite(value) else None)
        return sample

    @staticmethod
    def _sum_open_flows(
        sample: Mapping[str, object],
        pairs: tuple[tuple[str, str], ...],
    ) -> float | None:
        """Sum measured flow only for channels whose valve state is open."""

        total = 0.0
        for solenoid_field, flow_field in pairs:
            open_state = sample.get(solenoid_field)
            if not isinstance(open_state, bool):
                return None
            if not open_state:
                continue
            raw_value = sample.get(flow_field)
            if isinstance(raw_value, bool) or not isinstance(raw_value, (int, float)):
                return None
            value = float(raw_value)
            if not math.isfinite(value):
                return None
            total += value
        return round(total, 6)

    def fresh_readings(self) -> tuple[core.SourceReading, ...]:
        return tuple(self._fresh_readings)



def iter_merged_samples(
    samples: int,
    rate_hz: float = 10.0,
    sources: list[core.SourceAdapter] | None = None,
    scenario: str = "healthy",
    drop_after_s: float = core.DEFAULT_DROP_AFTER_S,
    stale_after_s: float = DEFAULT_STALE_AFTER_S,
    start_time: datetime | None = None,
) -> Iterator[dict[str, object]]:
    """Yield deterministic merged samples without requiring wall-clock sleeps."""

    if samples < 1:
        return
    if rate_hz <= 0:
        raise ValueError("rate_hz must be positive")

    period_s = 1.0 / rate_hz
    source_list = (
        core.make_simulated_sources(scenario=scenario, drop_after_s=drop_after_s)
        if sources is None
        else sources
    )
    merger = SourceMerger(source_list, stale_after_s=stale_after_s)
    timestamp0 = start_time or datetime.now(timezone.utc)
    for index in range(samples):
        elapsed_s = index * period_s
        yield merger.poll(elapsed_s, timestamp0 + timedelta(seconds=elapsed_s))



class DashboardRuntime:
    """Realtime selected-source supervisor stream shared by HTTP handlers."""

    def __init__(
        self,
        *,
        scenario: str,
        rate_hz: float,
        drop_after_s: float,
        stale_after_s: float,
        history_limit: int,
        record_dir: Path,
        esp32_source: str,
        esp32_base_url: str = core.DEFAULT_ESP32_BASE_URL,
        esp32_timeout: float = core.DEFAULT_ESP32_TIMEOUT_S,
        dxmr90_source: str,
        stepper_source: str,
        stepper_port: str,
        stepper_baud: int,
        dxmr90_host: str,
        dxmr90_port: int,
        dxmr90_unit_id: int,
        dxmr90_timeout: float,
        dxmr90_addressing: str,
        dxmr90_word_order: str,
        dxmr90_data_path: str,
        dxmr90_rate_hz: float,
        stepper_network_url: str | None = None,
        stepper_network_timeout: float = core.DEFAULT_STEPPER_NETWORK_TIMEOUT_S,
        system_config_path: Path | None = None,
        ed593_source: str = "off",
        ed593_host: str = core.DEFAULT_ED593_HOST,
        ed593_port: int = core.DEFAULT_ED593_PORT,
        ed593_address: int = 1,
        ed593_timeout: float = 1.0,
        ed593_rate_hz: float = 1.0,
        ed593_checksum: bool = False,
    ) -> None:
        if rate_hz <= 0:
            raise ValueError("rate_hz must be positive")
        if history_limit < 1:
            raise ValueError("history_limit must be positive")

        self.scenario = scenario
        self.rate_hz = rate_hz
        self.period_s = 1.0 / rate_hz
        self.drop_after_s = drop_after_s
        self.stale_after_s = stale_after_s
        self.history_limit = history_limit
        self.record_dir = Path(record_dir)
        self.esp32_source = esp32_source
        self.esp32_base_url = esp32_base_url
        self.esp32_timeout = esp32_timeout
        self.dxmr90_source = dxmr90_source
        self.stepper_source = stepper_source
        self.stepper_port = stepper_port
        self.stepper_baud = stepper_baud
        self.stepper_network_url = stepper_network_url
        self.stepper_network_timeout = stepper_network_timeout
        self.dxmr90_host = dxmr90_host
        self.dxmr90_port = dxmr90_port
        self.dxmr90_unit_id = dxmr90_unit_id
        self.dxmr90_timeout = dxmr90_timeout
        self.dxmr90_addressing = dxmr90_addressing
        self.dxmr90_word_order = dxmr90_word_order
        self.dxmr90_data_path = dxmr90_data_path
        self.dxmr90_rate_hz = dxmr90_rate_hz
        self.ed593_settings = dict(ed593_source=ed593_source, ed593_host=ed593_host,
                                   ed593_port=ed593_port, ed593_address=ed593_address,
                                   ed593_timeout=ed593_timeout, ed593_rate_hz=ed593_rate_hz,
                                   ed593_checksum=ed593_checksum)
        self.sources = core.make_sources(
            esp32_source=esp32_source,
            esp32_base_url=esp32_base_url,
            esp32_timeout=esp32_timeout,
            dxmr90_source=dxmr90_source,
            stepper_source=stepper_source,
            stepper_port=stepper_port,
            stepper_baud=stepper_baud,
            stepper_network_url=stepper_network_url,
            stepper_network_timeout=stepper_network_timeout,
            scenario=scenario,
            drop_after_s=drop_after_s,
            esp32_auto_sequence=False,
            dxmr90_host=dxmr90_host,
            dxmr90_port=dxmr90_port,
            dxmr90_unit_id=dxmr90_unit_id,
            dxmr90_timeout=dxmr90_timeout,
            dxmr90_addressing=dxmr90_addressing,
            dxmr90_word_order=dxmr90_word_order,
            dxmr90_data_path=dxmr90_data_path,
            dxmr90_rate_hz=dxmr90_rate_hz,
            **self.ed593_settings,
        )
        self.devices = core.DeviceControls(self.sources)
        self.devices.motion.log_path = self.record_dir / "motion_commands.jsonl"
        self.merger = SourceMerger(self.sources, stale_after_s=stale_after_s)
        self.history: deque[dict[str, object]] = deque(maxlen=history_limit)
        self.metadata = dict(DEFAULT_METADATA)
        self.recording = False
        # Remember last known states through disconnects; Stop must stay stopped
        # until a new activation, not restart on every poll of an open valve.
        self._recording_solenoid_states = [False] * core.solenoid_count(self.devices.sources["stepper"].mode)
        self.run_started_iso: str | None = None
        self.run_stopped_iso: str | None = None
        self.recorder: FlowRunRecorder | None = None
        self.latest_recording: dict[str, object] | None = None
        self.start_time = datetime.now(timezone.utc)
        self.monotonic0 = time.monotonic()
        self.latest: dict[str, object] | None = None
        # This display-only reference survives dashboard and transport restarts.
        # It is never sent to the motion controller.
        self.system_config = SystemConfig(system_config_path)
        self.recording_uploader = RecordingUploader(self.record_dir, self.system_config.recording_upload_remote)
        self.metadata.update(self._thermocouple_metadata())
        self.sequence = 0
        self._dro_velocity_samples: deque[tuple[float, float, int]] = deque()
        self._dro_velocity_last_frame_count: int | None = None
        self._dro_velocity_kind: str | None = None
        self._dro_velocity_last_acquired_ms: int | None = None
        self._stop_event = threading.Event()
        self._condition = threading.Condition(threading.RLock())
        self._thread: threading.Thread | None = None
        self._solenoid_command_lock = threading.Lock()
        self._servo_command_lock = threading.Lock()
        self._cubemars_command_lock = threading.Lock()
        self._cubemars_state_lock = threading.Lock()
        self._cubemars_token = 0
        self._experiment_can_token = 0
        self._cubemars_generation = 0
        self._cubemars_pending_receipt: core.CommandReceipt | None = None
        self._cubemars_thread: threading.Thread | None = None
        self._experiment_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="experiment-io")
        self._experiment_futures: set[Future] = set()
        self._experiment_cancel = threading.Event()
        self.experiment = ExperimentRunner(
            request_state=self._submit_experiment_command, abort_state=self._submit_experiment_stop,
        )
        self.experiment.load(DEFAULT_EXPERIMENT_PATH.read_text(), DEFAULT_EXPERIMENT_PATH.name, 0.0,
                             fail_safe_csv=DEFAULT_FAIL_SAFE_PATH.read_text())
        with self._condition:
            self._poll_locked(0.0)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self.recording_uploader.start()
        self._thread = threading.Thread(target=self._run, name="dashboard-runtime", daemon=True)
        self._thread.start()
        self._cubemars_thread = threading.Thread(
            target=self._run_cubemars_lease, name="can-motor-lease", daemon=True)
        self._cubemars_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._disarm_cubemars():
            self._release_cubemars()
        self._experiment_cancel.set()
        with self._condition:
            self.experiment.fail("runtime_stopped", time.monotonic() - self.monotonic0, run_fail_safe=False)
            self._condition.notify_all()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        if self._cubemars_thread is not None:
            self._cubemars_thread.join(timeout=2.0)
        # Finish any already-started dispatch, then its ordered stop, before
        # closing transports. Command adapters have bounded I/O timeouts.
        self._experiment_executor.shutdown(wait=True)
        with self._condition:
            self.experiment.on_io_event(time.monotonic() - self.monotonic0)
        if self.recording:
            self.set_recording(False)
        self.recording_uploader.close()
        for source in self.sources:
            if hasattr(source, "close"):
                source.close()  # type: ignore[attr-defined]
        self.devices.motion.close()

    def _run(self) -> None:
        next_emit = time.monotonic()
        while not self._stop_event.is_set():
            elapsed_s = time.monotonic() - self.monotonic0
            with self._condition:
                self._poll_locked(elapsed_s)
            next_emit += self.period_s
            delay = max(0.0, next_emit - time.monotonic())
            self._stop_event.wait(delay)

    def _poll_locked(self, elapsed_s: float) -> None:
        timestamp = self.start_time + timedelta(seconds=elapsed_s)
        self.latest = self.merger.poll(elapsed_s, timestamp)
        self.latest["stepper_motion_token"] = self.devices.motion.token
        transform_pressure_sample(self.latest, self.system_config.pressure_inputs)
        transform_pitot_sample(self.latest)
        self._apply_stepper_dro_zero_locked(self.latest)
        self._apply_stepper_dro_velocity_locked(self.latest, elapsed_s)
        stepper = self.devices.sources.get("stepper")
        self.experiment.on_sample(self.latest, elapsed_s, {
            "recording": self.recording,
            "stepper_command_error": getattr(stepper, "pending_command_error", None),
        })
        if self.experiment.state == "failed":
            self._experiment_cancel.set()
        fresh_readings = self.merger.fresh_readings()
        self.history.append(self.latest)
        activated = False
        for index in range(core.solenoid_count(self.devices.sources["stepper"].mode)):
            prefix = f"solenoid{index + 1}"
            state = self.latest.get(f"{prefix}_on")
            if self.latest.get(f"{prefix}_connected") is True and type(state) is bool:
                activated |= state and not self._recording_solenoid_states[index]
                self._recording_solenoid_states[index] = state
        if activated:
            # This poll writes the first row below, including fresh source data.
            self.set_recording(True, include_latest=False)
        if self.recording and self.recorder is not None:
            self.recorder.record_sample(self.latest, fresh_readings)
        self.sequence += 1
        self._condition.notify_all()

    def _apply_stepper_dro_zero_locked(
        self,
        sample: dict[str, object],
    ) -> None:
        """Add the persistent display reference without changing raw DRO data."""

        zero_raw_mm = self.system_config.stepper_dro_zero_raw_mm
        kind = sample.get("stepper_dro_kind") or "absolute_dro"
        if self.system_config.stepper_dro_kind != kind:
            zero_raw_mm = None
        sample["servo_settings"] = self.system_config.snapshot()["servo"]
        raw_value = sample.get("stepper_dro_position_mm")
        try:
            raw_position_mm = float(raw_value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            raw_position_mm = math.nan
        has_raw_position = math.isfinite(raw_position_mm)

        sample["stepper_dro_zero_set"] = zero_raw_mm is not None
        sample["stepper_dro_zero_raw_mm"] = zero_raw_mm
        sample["stepper_dro_zeroed_position_mm"] = (
            round(raw_position_mm - zero_raw_mm, 2)
            if zero_raw_mm is not None and has_raw_position
            else None
        )

    def _apply_stepper_dro_velocity_locked(
        self,
        sample: dict[str, object],
        elapsed_s: float,
    ) -> None:
        """Derive display-only velocity from fresh raw DRO position samples."""

        sample["stepper_dro_velocity_mm_s"] = None
        sample["stepper_dro_velocity_window_ms"] = None

        raw_value = sample.get("stepper_dro_position_mm")
        frame_value = sample.get("stepper_dro_valid_frame_count")
        age_value = sample.get("stepper_dro_sample_age_ms")
        try:
            raw_position_mm = float(raw_value)  # type: ignore[arg-type]
            frame_count = int(frame_value)  # type: ignore[arg-type]
            sample_age_ms = float(age_value)  # type: ignore[arg-type]
        except (TypeError, ValueError, OverflowError):
            self._reset_stepper_dro_velocity_locked()
            return

        valid_sample = (
            sample.get("stepper_connected") is True
            and sample.get("stepper_dro_capable") is True
            and sample.get("stepper_dro_fresh") is True
            and math.isfinite(raw_position_mm)
            and not isinstance(frame_value, bool)
            and frame_count >= 0
            and math.isfinite(sample_age_ms)
            and sample_age_ms >= 0.0
        )
        if not valid_sample:
            self._reset_stepper_dro_velocity_locked()
            return

        kind = sample.get("stepper_dro_kind") or "absolute_dro"
        if kind != self._dro_velocity_kind:
            self._reset_stepper_dro_velocity_locked()
            self._dro_velocity_kind = kind

        if (
            self._dro_velocity_last_frame_count is not None
            and frame_count < self._dro_velocity_last_frame_count
        ):
            self._reset_stepper_dro_velocity_locked()

        acquired_ms = sample.get("stepper_dro_acquired_ms")
        device_timed = type(acquired_ms) is int and 0 <= acquired_ms <= 0xFFFFFFFF
        if self._dro_velocity_samples and device_timed != (self._dro_velocity_last_acquired_ms is not None):
            self._reset_stepper_dro_velocity_locked()

        if frame_count != self._dro_velocity_last_frame_count:
            measurement_time_s = elapsed_s - sample_age_ms / 1000.0
            if device_timed and self._dro_velocity_last_acquired_ms is not None:
                # Controller acquisition intervals are independent of USB/network
                # arrival times. Unsigned subtraction handles millis() rollover.
                delta_ms = (acquired_ms - self._dro_velocity_last_acquired_ms) & 0xFFFFFFFF
                if delta_ms == 0 or delta_ms >= 0x80000000:
                    self._reset_stepper_dro_velocity_locked()
                else:
                    measurement_time_s = self._dro_velocity_samples[-1][0] + delta_ms / 1000.0
            elif self._dro_velocity_samples and measurement_time_s <= self._dro_velocity_samples[-1][0]:
                measurement_time_s = elapsed_s
            self._dro_velocity_samples.append((measurement_time_s, raw_position_mm, frame_count))
            self._dro_velocity_last_frame_count = frame_count
            self._dro_velocity_last_acquired_ms = acquired_ms if device_timed else None

        # On device-timed telemetry, maintain the window in acquisition time;
        # delayed arrivals and repeated cached frames must not change the fit.
        cutoff_s = (self._dro_velocity_samples[-1][0] if device_timed else elapsed_s) - DRO_VELOCITY_WINDOW_S
        while (
            len(self._dro_velocity_samples) > 2
            and self._dro_velocity_samples[1][0] < cutoff_s
        ):
            self._dro_velocity_samples.popleft()

        if len(self._dro_velocity_samples) < 2:
            return

        window_s = (
            self._dro_velocity_samples[-1][0]
            - self._dro_velocity_samples[0][0]
        )
        if window_s < DRO_VELOCITY_MIN_SPAN_S:
            return

        mean_time_s = sum(point[0] for point in self._dro_velocity_samples) / len(
            self._dro_velocity_samples
        )
        mean_position_mm = sum(
            point[1] for point in self._dro_velocity_samples
        ) / len(self._dro_velocity_samples)
        denominator = sum(
            (point[0] - mean_time_s) ** 2
            for point in self._dro_velocity_samples
        )
        if denominator <= 0.0:
            return
        velocity_mm_s = sum(
            (point[0] - mean_time_s) * (point[1] - mean_position_mm)
            for point in self._dro_velocity_samples
        ) / denominator
        if abs(velocity_mm_s) < DRO_VELOCITY_STOP_DEADBAND_MM_S:
            velocity_mm_s = 0.0

        sample["stepper_dro_velocity_mm_s"] = round(velocity_mm_s, 3)
        sample["stepper_dro_velocity_window_ms"] = round(window_s * 1000.0)

    def _reset_stepper_dro_velocity_locked(self) -> None:
        self._dro_velocity_samples.clear()
        self._dro_velocity_last_frame_count = None
        self._dro_velocity_last_acquired_ms = None

    def run_config_locked(self) -> dict[str, object]:
        return {
            "scenario": self.scenario,
            "rate_hz": self.rate_hz,
            "drop_after_s": self.drop_after_s,
            "stale_after_s": self.stale_after_s,
            "record_dir": str(self.record_dir),
            "esp32_source": self.esp32_source,
            "esp32_base_url": self.esp32_base_url,
            "esp32_timeout": self.esp32_timeout,
            "dxmr90_source": self.dxmr90_source,
            **self.ed593_settings,
            "stepper_source": self.stepper_source,
            "solenoids": core.solenoid_descriptors(self.devices.sources["stepper"].mode),
            "stepper_port": self.stepper_port,
            "stepper_baud": self.stepper_baud,
            "dxmr90_host": self.dxmr90_host,
            "dxmr90_port": self.dxmr90_port,
            "dxmr90_unit_id": self.dxmr90_unit_id,
            "dxmr90_timeout": self.dxmr90_timeout,
            "dxmr90_addressing": self.dxmr90_addressing,
            "dxmr90_word_order": self.dxmr90_word_order,
            "dxmr90_data_path": self.dxmr90_data_path,
            "dxmr90_rate_hz": self.dxmr90_rate_hz,
            "system_config_path": (
                str(self.system_config.path)
                if self.system_config.path is not None
                else None
            ),
            "stepper_dro_zero_raw_mm": (
                self.system_config.stepper_dro_zero_raw_mm
            ),
            "system_config": self.system_config.snapshot(),
            "powder_mass_per_stepper_travel_g_per_mm": (
                self.system_config.powder_mass_per_stepper_travel_g_per_mm
            ),
        }

    def run_state_locked(self) -> dict[str, object]:
        return {
            "recording": self.recording,
            "run_started_iso": self.run_started_iso,
            "run_stopped_iso": self.run_stopped_iso,
            "scenario": self.scenario,
            "rate_hz": self.rate_hz,
            "drop_after_s": self.drop_after_s,
            "stale_after_s": self.stale_after_s,
            "record_dir": str(self.record_dir),
            "esp32_source": self.esp32_source,
            "esp32_base_url": self.esp32_base_url,
            "dxmr90_source": self.dxmr90_source,
            **self.ed593_settings,
            "stepper_source": self.stepper_source,
            "stepper_port": self.stepper_port,
            "stepper_baud": self.stepper_baud,
            "dxmr90_host": self.dxmr90_host,
            "dxmr90_port": self.dxmr90_port,
            "dxmr90_data_path": self.dxmr90_data_path,
            "dxmr90_rate_hz": self.dxmr90_rate_hz,
            "active_recording": (
                self.recorder.status_payload() if self.recorder is not None else None
            ),
            "latest_recording": self.latest_recording,
            "recording_upload": self.recording_uploader.status(),
        }

    def state(self) -> dict[str, object]:
        with self._condition:
            return {
                "sample": self.latest,
                "run": self.run_state_locked(),
                "metadata": dict(self.metadata),
                "history_size": len(self.history),
                "experiment": self.experiment.snapshot(),
            }

    def dashboard_config(self) -> dict[str, object]:
        """Return read-only limits needed to build honest browser controls."""

        return {
            "history_limit": self.history_limit,
            "solenoid_count": core.solenoid_count(self.devices.sources["stepper"].mode),
            "solenoids": core.solenoid_descriptors(self.devices.sources["stepper"].mode),
            "controllino_pressures": pressure_descriptors(self.system_config.pressure_inputs),
            "thermocouples": self.system_config.thermocouple_descriptors(),
            "stepper": {
                "max_distance_mm": core.max_stepper_move_mm(self.devices.sources["stepper"].mode),
                "max_travel_mm": self.system_config.stepper_max_travel_mm,
                "min_speed_mm_s": core.DEFAULT_STEPPER_MIN_SPEED_MM_S,
                "max_speed_mm_s": core.DEFAULT_STEPPER_MAX_SPEED_MM_S,
                "default_speed_mm_s": core.DEFAULT_STEPPER_HOME_SPEED_MM_S,
                "home_speed_mm_s": core.DEFAULT_STEPPER_HOME_SPEED_MM_S,
            },
            "geometry": {
                "powder_mass_per_stepper_travel_g_per_mm": (
                    self.system_config.powder_mass_per_stepper_travel_g_per_mm
                ),
            },
        }

    def latest_payload(self) -> dict[str, object]:
        with self._condition:
            return {
                "sample": self.latest, "run": self.run_state_locked(),
                "experiment": self.experiment.snapshot(),
            }

    def experiment_state(self) -> dict[str, object]:
        with self._condition:
            return self.experiment.snapshot()

    def _track_experiment_io(self, future: Future) -> Future:
        self._experiment_futures.add(future)
        def completed(done: Future) -> None:
            # Wake consumers; runner events/results are applied under the runtime
            # lock on a poll, never mutated on the device I/O worker.
            with self._condition:
                self._experiment_futures.discard(done)
                self._condition.notify_all()
        future.add_done_callback(completed)
        return future

    def _experiment_now_s(self) -> float:
        return time.monotonic() - self.monotonic0

    def _submit_experiment_command(self, action: RequestedStateAction | MoveStepperAction | StepperModeAction | StepperHaltAction | ActuatorAction) -> object:
        if isinstance(action, RequestedStateAction):
            # Recording is local application state, with no device transport.
            self._request_experiment_state(action)
            return {"command_sent_s": self._experiment_now_s()}
        sample = dict(self.latest or {})
        motion = None
        if isinstance(action, (MoveStepperAction, StepperHaltAction)):
            motion = self.devices.motion.capture(
                stop=isinstance(action, StepperHaltAction),
                epoch=self.devices.status(sample).get("stepper_motion_epoch"), origin="spreadsheet",
                connection=self.devices.sources.get('stepper'))
        count = len(action.devices) if isinstance(action, ActuatorAction) else 1
        state = {"sent_s": None, "remaining": count}

        def sent() -> None:
            state["remaining"] -= 1
            if state["remaining"] == 0:
                state["sent_s"] = self._experiment_now_s()

        def dispatch():
            with core.observe_command_sends(sent):
                if motion is None:
                    request = self._request_experiment_state(action, sample)
                else:
                    with self.devices.motion.use(motion):
                        request = self._request_experiment_state(action, sample)
            if state["sent_s"] is None:
                # Simulation/no-op controls do not write to a transport.
                state["sent_s"] = self._experiment_now_s()
            return request

        future = self._experiment_executor.submit(dispatch)
        future.dispatch_state = state
        return self._track_experiment_io(future)

    def _submit_experiment_stop(self, action: MoveStepperAction) -> Future:
        self._experiment_cancel.set()
        motion = self.devices.motion.capture(stop=True, origin="spreadsheet")
        def stop():
            with self.devices.motion.use(motion):
                return self._abort_experiment_state(action)
        # Retire the cancelled request before the queued Stop. Unsent motion
        # has already been invalidated, including a worker waiting for an ACK.
        return self._track_experiment_io(self._experiment_executor.submit(stop))

    def _require_experiment_io_idle(self) -> None:
        if self._experiment_can_token and self.experiment.state != "running":
            raise RuntimeError("Previous experiment motor lease is being retired; wait before loading or starting")
        if any(not future.done() for future in self._experiment_futures):
            raise RuntimeError("An experiment command or stop is still in flight; wait for its outcome")

    def _request_experiment_state(self, action: RequestedStateAction | MoveStepperAction | StepperModeAction | StepperHaltAction | ActuatorAction, sample: Mapping[str, object] | None = None) -> object:
        sample = dict(self.latest or {}) if sample is None else sample
        if self._experiment_cancel.is_set():
            raise RuntimeError("Experiment command cancelled before dispatch")
        if isinstance(action, ActuatorAction):
            current = self.devices.status(sample)
            if action.device == "can_motor":
                before = current.get("stepper_can_motor_command_sequence")
                if action.duration_ms is None:
                    token = self._experiment_can_token or (uuid.uuid4().int & 0x7fffffff) or 1
                    self.set_cubemars_motor({
                        "action": "update" if self._experiment_can_token else "start",
                        "token": token, "rpm": action.rpm,
                        "ramp_rpm_s": current["stepper_can_motor_default_ramp_rpm_s"],
                    }, wait_for_feedback=False)
                    self._experiment_can_token = token
                    if self._experiment_cancel.is_set():
                        self._disarm_cubemars()
                        self._experiment_can_token = 0
                        raise RuntimeError("Experiment stopped while CAN motor acceptance was pending")
                    return {"requested_rpm": action.rpm, "duration_ms": None,
                            "before_sequence": before, "token": token}
                if action.rpm == 0 and self._experiment_can_token:
                    self.set_cubemars_motor({
                        "action": "update", "token": self._experiment_can_token, "rpm": 0,
                        "ramp_rpm_s": current["stepper_can_motor_default_ramp_rpm_s"],
                    }, wait_for_feedback=False)
                    self._experiment_can_token = 0
                    return {"requested_rpm": 0, "before_sequence": before, "ramped_stop": True}
                self.devices.cubemars(current, {"rpm": action.rpm, "duration_ms": action.duration_ms})
                return {"requested_rpm": action.rpm, "duration_ms": action.duration_ms,
                        "before_sequence": before}
            if action.device == "brushless_motor":
                if action.set_point == "pulse":
                    self.devices.brushless_pulse(current, {"pulse_us": action.pulse_us})
                else:
                    self.devices.brushless_state(current, action.set_point == "on")
            else:
                targets = [(device, int(device.removeprefix("solenoid")) - 1) for device in action.devices]
                # Validate every owner before dispatching any part of the row.
                for device, index in targets:
                    owner = core.solenoid_source_name(index, str(current.get("stepper_mode", "off")))
                    if owner != source_adapter_name(action.source):
                        display_owner = "controllino" if owner == "stepper" else owner
                        raise RuntimeError(f"{device} is controlled by {display_owner}, not spreadsheet source {action.source}")
                results = {}
                # No telemetry polling/confirmation between these requests.
                # Individual wire requests still follow the source protocol.
                for device, index in targets:
                    try:
                        if self._experiment_cancel.is_set():
                            raise RuntimeError("Experiment command cancelled before dispatch")
                        self.devices.solenoid_state(index, action.output_on, sample, current)
                        results[device] = {"status": "requested", "set_point": action.set_point}
                    except (OSError, RuntimeError, ValueError) as exc:
                        results[device] = {"status": "failed", "set_point": action.set_point, "error": str(exc)}
                return {"targets": results}
            return
        if isinstance(action, StepperModeAction):
            self.devices.control_mode(self.devices.status(sample), {
                "web_position": action.firmware_mode == "web_position",
            })
            return
        if isinstance(action, StepperHaltAction):
            self.devices.stop(self.devices.status(sample))
            return
        if isinstance(action, MoveStepperAction):
            values = self._validated_move_values({
                "distance_mm": action.distance_mm, "speed_mm_s": action.speed_mm_s,
                "direction": action.direction, "command_id": "experiment-" + uuid.uuid4().hex,
            })
            current = self.devices.status(sample)
            if current.get("stepper_mode") == "sim":
                current["stepper_authorized_direction"] = action.direction
            elif current.get("stepper_mode") != "controllino" and current.get("stepper_authorized_direction") != action.direction:
                raise RuntimeError("Set the physical direction selector to match the spreadsheet direction")
            receipt = self.devices.move(current, values)
            return {
                "command_id": values["command_id"], "distance_mm": action.distance_mm,
                "signed_distance_mm": receipt.result["signed_distance_mm"],
                "signed_pulse_count": round(receipt.result["signed_distance_mm"] * core.stepper_steps_per_mm(current["stepper_mode"])),
                "pulse_rate_sps": round(action.speed_mm_s * core.stepper_steps_per_mm(current["stepper_mode"])),
            }
        if action.source != "recording" or action.set_point not in ("on", "off"):
            raise ValueError("Unsupported experiment requested state")
        # _poll_locked writes this sample exactly once after the request.
        self.set_recording(action.set_point == "on", include_latest=False)

    def _abort_experiment_state(self, action: MoveStepperAction) -> None:
        # Send once without recursively polling or waiting inside the runner.
        self.devices.stop(self.devices.status())

    def load_experiment(self, values: dict[str, object]) -> dict[str, object]:
        name = values.get("name", "experiment.csv")
        if not isinstance(name, str) or not name.strip() or len(name) > 128:
            raise ValueError("Spreadsheet name must contain 1 to 128 characters")
        with self._condition:
            self.experiment.on_io_event(time.monotonic() - self.monotonic0)
            self._require_experiment_io_idle()
            self.experiment.load(values.get("csv"), name.strip(), time.monotonic() - self.monotonic0,
                                 fail_safe_csv=values.get("fail_safe_csv"))
            self._experiment_cancel.clear()
            self.sequence += 1
            self._condition.notify_all()
            return self.experiment.snapshot()

    def start_experiment(self, values: dict[str, object]) -> dict[str, object]:
        with self._condition:
            self.experiment.on_io_event(time.monotonic() - self.monotonic0)
            self._require_experiment_io_idle()
            # Settings may have changed since loading; check before any row runs.
            for sequence, program in (("Main sequence", self.experiment.program),
                                      ("Fail safe", self.experiment.fail_safe_program)):
                for row, action in enumerate(program, 1):
                    if isinstance(action, MoveStepperAction):
                        try:
                            core.validate_stepper_move(action.distance_mm, action.speed_mm_s,
                                                       mode=self.devices.sources["stepper"].mode)
                        except ValueError as exc:
                            raise ValueError(f"{sequence} row {row}: {exc}") from exc
            self.experiment.start(time.monotonic() - self.monotonic0, values.get("program_id"))
            self._experiment_cancel.clear()
            self.sequence += 1
            self._condition.notify_all()
            return self.experiment.snapshot()

    def history_payload(self, limit: int) -> dict[str, object]:
        with self._condition:
            rows = list(self.history)[-max(1, limit) :]
            return {"history": rows, "run": self.run_state_locked()}

    def wait_for_sample(
        self,
        last_sequence: int,
        timeout_s: float = 15.0,
    ) -> tuple[int, dict[str, object] | None]:
        with self._condition:
            if self.sequence <= last_sequence and not self._stop_event.is_set():
                self._condition.wait(timeout=timeout_s)
            if self.sequence <= last_sequence:
                return self.sequence, None
            return self.sequence, self.latest

    def set_recording(self, recording: bool, *, include_latest: bool = True) -> dict[str, object]:
        with self._condition:
            if recording:
                if self.recording:
                    return self.run_state_locked()
                source_fields = {
                    source.name: source.expected_fields for source in self.sources
                }
                self.recorder = FlowRunRecorder(
                    record_dir=self.record_dir,
                    metadata=self.metadata,
                    run_config=self.run_config_locked(),
                    source_fields=source_fields,
                    disabled_sources=tuple(source.name for source in self.sources if source.mode == "off"),
                    experiment=self.experiment.recording_snapshot(),
                    first_sample=self.latest if include_latest else None,
                )
                self.recording = True
                self.run_started_iso = self.recorder.started_iso
                self.run_stopped_iso = None
                self.latest_recording = None
            else:
                if not self.recording:
                    return self.run_state_locked()
                recorder = self.recorder
                self.recording = False
                if recorder is not None:
                    self.latest_recording = recorder.finish(self.metadata)
                    self.recording_uploader.enqueue(recorder.directory)
                    stopped = self.latest_recording.get("stopped_iso")
                    self.run_stopped_iso = str(stopped) if stopped is not None else None
                else:
                    self.run_stopped_iso = datetime.now(timezone.utc).isoformat(
                        timespec="milliseconds"
                    )
                self.recorder = None
            self._condition.notify_all()
            return self.run_state_locked()

    def _thermocouple_metadata(self) -> dict[str, str]:
        return {f"ed593_{channel}_component": name
                for channel, name in self.system_config.thermocouple_components.items()}

    def set_thermocouple_components(self, values: dict[str, object]) -> list[dict[str, str]]:
        with self._condition:
            try:
                self.system_config.set_thermocouple_components(values)
            except OSError as exc:
                raise RuntimeError(f"Could not save thermocouple names: {exc}") from exc
            self.metadata.update(self._thermocouple_metadata())
            if self.recorder is not None:
                self.recorder.update_metadata(self.metadata)
            self._condition.notify_all()
            return self.system_config.thermocouple_descriptors()

    def update_metadata(self, values: dict[str, object]) -> dict[str, str]:
        with self._condition:
            for key in DEFAULT_METADATA:
                if key in values:
                    value = values[key]
                    self.metadata[key] = "" if value is None else str(value)
            if self.recorder is not None:
                self.recorder.update_metadata(self.metadata)
            self._condition.notify_all()
            return dict(self.metadata)

    # Operator requests: application validation, locking, confirmation, persistence.
    # Hardware-specific choices live in DeviceControls, not in these HTTP-facing methods.
    def toggle_solenoid(self, index: int) -> dict[str, object]:
        # Serialize read/modify/write without holding the merge lock during I/O.
        with self._solenoid_command_lock:
            with self._condition:
                sample = dict(self.latest or {})
                current = self.devices.status(self.latest)
            receipt = self.devices.toggle_solenoid(index, sample, current)
            with self._condition:
                self._finish_command_locked(receipt)
                if receipt.matches is not None:
                    self._poll_locked(time.monotonic() - self.monotonic0)
                return {
                    **receipt.result,
                    "solenoids": [self.latest.get(f"solenoid{i + 1}_on")
                                  for i in range(core.solenoid_count(self.devices.sources["stepper"].mode))],
                    "sample": self.latest,
                }

    def stepper_status(self) -> dict[str, object]:
        with self._condition:
            return {"stepper": self.devices.status(self.latest), "sample": self.latest}

    def set_stepper_dro_zero(self) -> dict[str, object]:
        """Snapshot a fresh stopped DRO reading as a display-only zero."""

        with self._condition:
            latest = self.latest
            if latest is None:
                raise RuntimeError("no dashboard sample is available")
            if latest.get("stepper_moving") is True:
                raise RuntimeError("stop motion before setting the DRO zero")
            if (
                latest.get("stepper_connected") is not True
                or latest.get("stepper_dro_capable") is not True
                or latest.get("stepper_dro_fresh") is not True
            ):
                raise RuntimeError("a fresh connected DRO sample is required")
            try:
                raw_position_mm = float(latest.get("stepper_dro_position_mm"))
            except (TypeError, ValueError) as exc:
                raise RuntimeError("a finite DRO position is required") from exc
            if not math.isfinite(raw_position_mm):
                raise RuntimeError("a finite DRO position is required")

            persisted_zero = self.system_config.set_stepper_dro_zero_raw_mm(
                raw_position_mm, kind=latest.get("stepper_dro_kind") or "absolute_dro"
            )
            self._apply_stepper_dro_zero_locked(latest)
            self.sequence += 1
            self._condition.notify_all()
            return {
                "zero": {
                    "set": True,
                    "raw_position_mm": persisted_zero,
                    "scope": "system_config",
                    "motion_commanded": False,
                },
                "sample": latest,
            }


    def _confirm_command_locked(self, receipt: core.CommandReceipt) -> dict[str, object]:
        """Wait for device-defined evidence, releasing the lock between checks.

        Polling and E-STOP must remain able to proceed during this wait. The
        existing 1.5 s confirmation window is unchanged; sending is not success.
        """
        deadline = time.monotonic() + 1.5
        while True:
            if (intent := core.current_motion()) is not None:
                intent.check()
            payload = self.devices.status(self.latest)
            if receipt.confirmed(payload):
                return payload
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise core.CommandNotConfirmedError(
                    f"motion controller did not confirm {receipt.description} within 1.5 seconds"
                )
            self._condition.wait(timeout=min(remaining, 0.1))

    def _finish_command_locked(self, receipt: core.CommandReceipt, *, poll: bool = True,
                               confirm: bool = True) -> dict[str, object]:
        if poll:
            self._poll_locked(time.monotonic() - self.monotonic0)
        payload = self._confirm_command_locked(receipt) if confirm else self.devices.status(self.latest)
        self.latest["stepper_motion_token"] = self.devices.motion.token
        sample = dict(self.latest, stepper_motion_epoch=payload.get("stepper_motion_epoch"))
        return {**receipt.result, **({"confirmed": False} if not confirm else {}),
                "stepper": payload, "sample": sample}

    @contextmanager
    def _order_stepper(self, command: Callable, values: dict[str, object] | None = None):
        kind = getattr(command, "motion_kind", None)
        values = values or {}
        if kind is None:
            yield
            return
        stop = kind == "stop" or (kind == "run" and values.get("direction") == 0
                                   and not isinstance(values.get("direction"), bool))
        # Capture before the runtime/poll lock or any command I/O can wait.
        with self.devices.motion.request(
                stop=stop, token=values.get("motion_token"),
                epoch=values.get("motion_epoch", self.devices.status().get("stepper_motion_epoch")),
                connection=self.devices.sources.get('stepper')):
            yield

    def _stepper_command(self, command: Callable, *args: object, poll: bool = True,
                         confirm: bool = True) -> dict[str, object]:
        """Snapshot under the runtime lock, send without it, then confirm."""
        with self._order_stepper(command, args[0] if args else None):
            with self._condition:
                current = self.devices.status(self.latest)
            receipt = command(current, *args)
            with self._condition:
                return self._finish_command_locked(receipt, poll=poll, confirm=confirm)

    def move_stepper(self, values: dict[str, object]) -> dict[str, object]:
        with self._order_stepper(self.devices.move, values):
            with self._condition:
                current = self.devices.status(self.latest)
                validated = self._validated_move_values(values)
            receipt = self.devices.move(current, validated)
            with self._condition:
                return self._finish_command_locked(receipt)

    def _validated_move_values(self, values: dict[str, object]) -> dict[str, object]:
        self.devices.require_stepper("move", error="stepper source does not support motion controls")
        if "distance_mm" not in values:
            raise ValueError("distance_mm is required")
        if "speed_mm_s" not in values:
            raise ValueError("speed_mm_s is required")
        travel_mm, speed = core.validate_stepper_move(
            values["distance_mm"], values["speed_mm_s"],
            mode=self.devices.sources["stepper"].mode,
        )
        return {**values, "distance_mm": travel_mm, "speed_mm_s": speed}

    def stop_stepper(self) -> dict[str, object]:
        """Halt the piston independently of the CAN motor's target and lease."""
        return self._stepper_command(self.devices.stop)

    def emergency_stop_stepper(self) -> dict[str, object]:
        """Send BEFORE taking the runtime lock, so a slow poll cannot delay E-STOP."""
        with self._order_stepper(self.devices.emergency_stop):
            self._disarm_cubemars()
            receipt = self.devices.emergency_stop(self.devices.status())
            with self._condition:
                # Real adapters confirm from their independent status readers; simulation polls.
                return self._finish_command_locked(receipt, poll=receipt.matches is None)

    def reset_stepper_emergency_stop(self) -> dict[str, object]:
        return self._stepper_command(self.devices.reset_emergency_stop)

    def set_stepper_control_mode(self, values: dict[str, object]) -> dict[str, object]:
        return self._stepper_command(self.devices.control_mode, values)

    def set_stepper_local_run(self, values: dict[str, object]) -> dict[str, object]:
        return self._stepper_command(self.devices.local_run, values, poll=False)

    def home_stepper(self, values: dict[str, object] | None = None) -> dict[str, object]:
        return self._stepper_command(self.devices.home, values)

    def set_stepper_speed(self, values: dict[str, object]) -> dict[str, object]:
        return self._stepper_command(self.devices.speed, values, poll=False)

    def toggle_stepper_brushless_motor(self) -> dict[str, object]:
        result = self._stepper_command(self.devices.toggle_brushless)
        result["pulse_us"] = result["stepper"].get("stepper_brushless_motor_pulse_us")
        return result

    def set_stepper_brushless_pulse(self, values: dict[str, object]) -> dict[str, object]:
        result = self._stepper_command(self.devices.brushless_pulse, values)
        result["pulse_us"] = result["stepper"].get("stepper_brushless_motor_pulse_us")
        result["setpoint_us"] = result["stepper"].get("stepper_brushless_motor_setpoint_us")
        return result

    def set_cubemars_motor(self, values: dict[str, object], *, wait_for_feedback: bool = True) -> dict[str, object]:
        if "action" not in values and type(values.get("rpm")) is int and values["rpm"] == 0:
            # Like E-STOP, release is sent before a slow sensor poll can hold the runtime lock.
            self._disarm_cubemars()
            receipt = self.devices.cubemars(self.devices.status(), values)
            with self._condition:
                result = self._finish_command_locked(receipt, poll=False)
        else:
            with self._cubemars_state_lock:
                generation = self._cubemars_generation
            with self._cubemars_command_lock:
                self._cubemars_pending_receipt = None

                def dispatch(current, *args):
                    receipt = self._dispatch_cubemars(current, *args)
                    if not wait_for_feedback:
                        self._cubemars_pending_receipt = receipt
                    return receipt

                try:
                    result = self._stepper_command(
                        dispatch, values, generation, poll="action" not in values,
                        confirm=wait_for_feedback)
                except RuntimeError:
                    with self._cubemars_state_lock:
                        owned = self._cubemars_token == values.get("token")
                    if values.get("action") in ("update", "renew") and owned:
                        self._disarm_cubemars(generation)
                    raise
                if values.get("action") == "start":
                    with self._cubemars_state_lock:
                        canceled = generation != self._cubemars_generation or self._stop_event.is_set()
                        if not canceled:
                            self._cubemars_token = values["token"]
                    if canceled:
                        # A Stop may win while Start is awaiting its receipt. It
                        # must never arm renewal, even if that late receipt passes.
                        self._cubemars_pending_receipt = None
                        self._release_cubemars()
                        raise RuntimeError("CAN motor start was canceled by Stop")
        # The latest sensor sample can predate confirmation. Return the confirmed
        # controller fields without replacing a possibly newer concurrent sample.
        result["sample"] = {**(result["sample"] or {}), **result["stepper"]}
        # Confirmation is acceptance of the requested state, never speed attainment.
        result["motor_feedback"] = {key: result["stepper"].get("stepper_can_motor_" + key)
                                    for key in ("rpm", "current_a", "temperature_c", "fault", "feedback_age_ms",
                                                "applied_rpm")}
        return result

    def _dispatch_cubemars(self, current: dict[str, object], values: dict[str, object],
                            generation: int) -> core.CommandReceipt:
        # Order the wire write against Stop's disarm. Hold this narrow lock only
        # through dispatch, never while awaiting a controller receipt.
        with self._cubemars_state_lock:
            if generation != self._cubemars_generation:
                raise RuntimeError("CAN motor request was canceled by Stop")
            if self._stop_event.is_set():
                raise RuntimeError("Dashboard control service is stopped")
            return self.devices.cubemars(current, values)

    def _disarm_cubemars(self, generation: int | None = None) -> int:
        """Retire ownership, including any Start awaiting confirmation."""
        with self._cubemars_state_lock:
            if generation is not None and generation != self._cubemars_generation:
                return 0
            token, self._cubemars_token = self._cubemars_token, 0
            self._cubemars_pending_receipt = None
            if token and token == self._experiment_can_token:
                self._experiment_can_token = 0
            self._cubemars_generation += 1
            return token

    def _release_cubemars(self) -> None:
        # Best effort on shutdown/canceled Start; the unchanged firmware lease
        # remains the fallback if the transport cannot deliver this line.
        try:
            self.devices.cubemars(self.devices.status(), {"rpm": 0})
        except (RuntimeError, ValueError, OSError):
            pass

    def _run_cubemars_lease(self) -> None:
        while not self._stop_event.wait(0.25):
            self._renew_cubemars_lease()

    def _renew_cubemars_lease(self) -> None:
        """Renew an explicitly accepted run; never start or adopt one.

        Cached controller status and its freshness guard are independent of
        browser activity and the cross-source merge lock. Serialize the complete
        receipt window with Apply so another command cannot hide a rejection.
        """
        with self._cubemars_command_lock:
            with self._cubemars_state_lock:
                token, generation = self._cubemars_token, self._cubemars_generation
            if not token or self._stop_event.is_set():
                return
            if token == self._experiment_can_token and self.experiment.state != "running":
                self._disarm_cubemars(generation)
                self._experiment_can_token = 0
                return  # Firmware lease expiry ends a failed experiment's run.
            source = self.devices.sources["stepper"]
            try:
                current = dict(source.status())
                pending_receipt = self._cubemars_pending_receipt
                if pending_receipt is not None:
                    if not pending_receipt.confirmed(current):
                        return  # Spreadsheet timeout owns first-feedback waiting.
                    self._cubemars_pending_receipt = None
                receipt = self._dispatch_cubemars(current, {"action": "renew", "token": token}, generation)
                deadline = time.monotonic() + 1.5
                while True:
                    with self._cubemars_state_lock:
                        if generation != self._cubemars_generation:
                            return
                    status = dict(source.status())
                    core.require_cubemars_manual(status, "renew", token)
                    if receipt.confirmed(status):
                        return
                    if time.monotonic() >= deadline or self._stop_event.wait(0.025):
                        raise RuntimeError("CAN motor renewal was not confirmed")
            except (RuntimeError, ValueError, OSError):
                self._disarm_cubemars(generation)
                # No retries and no new M command. The controller's own lease,
                # feedback watchdog and fault handling remain authoritative.

    def set_stepper_servo(self, values: dict[str, object]) -> dict[str, object]:
        with self._servo_command_lock:
            with self._condition:
                current = self.devices.status(self.latest)
                settings = self.system_config.snapshot()["servo"]
            # Sending may block; keep other requests and sampling free to proceed.
            settings, receipt = self.devices.servo(current, values, settings)
            with self._condition:
                result = (self._finish_command_locked(receipt) if receipt is not None
                          else {"confirmed": True, "sample": self.latest})
                if values.get("action") is not None:
                    self.system_config.set_servo(settings)
                    self._apply_stepper_dro_zero_locked(self.latest)
                return result

    def recordings_payload(self) -> dict[str, object]:
        with self._condition:
            recordings = list_recordings(self.record_dir)
            latest = self.latest_recording
            if latest is None and recordings:
                latest = recordings[0]
            return {
                "record_dir": str(self.record_dir),
                "active": (
                    self.recorder.status_payload() if self.recorder is not None else None
                ),
                "latest": latest,
                "recordings": recordings,
            }

    def artifact_path(self, run_id: str, filename: str) -> Path:
        return resolve_artifact(self.record_dir, run_id, filename)

    def latest_export_path(self) -> Path:
        with self._condition:
            latest = self.latest_recording
            if latest is None:
                recordings = list_recordings(self.record_dir)
                latest = recordings[0] if recordings else None
            if not latest:
                raise FileNotFoundError("no completed recording is available")
            run_id = latest.get("run_id")
            if not isinstance(run_id, str):
                raise FileNotFoundError("latest recording has no run_id")
        return self.artifact_path(run_id, "export.csv")
