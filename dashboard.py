#!/usr/bin/env python3
"""Flow-management dashboard entry point.

See README.md for setup, controls, recording and CSV experiments, and
firmware/README.md for controller wiring and protocol details.
Tests: python -m unittest discover -s tests -v.

Where to edit: supervisor_core.py owns device protocols/control rules;
dashboard_app/runtime.py owns sampling, settings, recording, and coordination;
dashboard_app/http.py and static/* own the HTTP API and webpage. This entry
point only owns CLI validation and server lifecycle.
"""

import argparse
import math
import os
import sys
from pathlib import Path

import supervisor_core as core
from dashboard_app import DashboardRuntime, DashboardServer, build_handler
from dashboard_app.runtime import DEFAULT_HISTORY_LIMIT, DEFAULT_STALE_AFTER_S
from dashboard_app.system_config import DEFAULT_SYSTEM_CONFIG_PATH
from network_access import startup_message, tailscale_host, tailscale_status
from recorder import DEFAULT_RECORD_DIR

# CLI name, default, choices. Types come from defaults; names normally map
# directly to runtime keyword arguments. Keep exceptions in RUNTIME_NAMES.
OPTIONS = (
    ("host", "0.0.0.0", None),
    ("port", 8000, None),
    ("rate-hz", 10.0, None),
    ("scenario", "healthy", core.SIMULATION_SCENARIOS),
    ("esp32-source", "auto", (*core.SOURCE_MODES, "auto")),
    ("esp32-url", core.DEFAULT_ESP32_BASE_URL, None),
    ("esp32-timeout", core.DEFAULT_ESP32_TIMEOUT_S, None),
    ("dxmr90-source", "real", core.SOURCE_MODES),
    ("ed593-source", "real", core.SOURCE_MODES),
    ("ed593-host", core.DEFAULT_ED593_HOST, None),
    ("ed593-port", core.DEFAULT_ED593_PORT, None),
    ("ed593-address", 1, None),
    ("ed593-timeout", 1.0, None),
    ("ed593-rate-hz", 1.0, None),
    ("stepper-source", "controllino", core.STEPPER_SOURCE_MODES),
    ("stepper-port", "auto", None),
    ("stepper-baud", core.DEFAULT_STEPPER_USB_BAUD, None),
    ("stepper-url", None, None),
    ("stepper-timeout", core.DEFAULT_STEPPER_NETWORK_TIMEOUT_S, None),
    ("dxmr90-host", core.DEFAULT_DXMR90_HOST, None),
    ("dxmr90-port", core.DEFAULT_DXMR90_PORT, None),
    ("dxmr90-unit-id", core.DEFAULT_DXMR90_UNIT_ID, None),
    ("dxmr90-timeout", 1.0, None),
    ("dxmr90-addressing", "one-based", ("one-based", "zero-based")),
    ("dxmr90-word-order", "high-low", ("high-low", "low-high")),
    ("dxmr90-data-path", "direct", core.DXMR90_DATA_PATHS),
    ("dxmr90-rate-hz", core.DEFAULT_DXMR90_REAL_RATE_HZ, None),
    ("drop-after-s", core.DEFAULT_DROP_AFTER_S, None),
    ("stale-after-s", DEFAULT_STALE_AFTER_S, None),
    ("history-limit", DEFAULT_HISTORY_LIMIT, None),
    ("record-dir", Path(DEFAULT_RECORD_DIR), None),
    ("system-config", Path(DEFAULT_SYSTEM_CONFIG_PATH), None),
)
RUNTIME_NAMES = {
    "esp32_url": "esp32_base_url",
    "stepper_url": "stepper_network_url",
    "stepper_timeout": "stepper_network_timeout",
    "system_config": "system_config_path",
}
# Preserve launcher's environment overrides. CLI arguments win;
# unset or empty environment variables use the defaults in OPTIONS.
ENV_OPTIONS = {
    "host": "DASHBOARD_HOST", "port": "DASHBOARD_PORT",
    "esp32-source": "ESP32_SOURCE", "esp32-url": "ESP32_URL",
    "dxmr90-source": "DXMR90_SOURCE", "dxmr90-host": "DXMR90_HOST",
    "ed593-source": "ED593_SOURCE", "ed593-host": "ED593_HOST",
    "stepper-url": "CONTROLLINO_URL",
}


def parse_args(argv=None):
    """Preserve CLI options and reject invalid numeric settings."""
    parser = argparse.ArgumentParser(description=__doc__)
    for name, default, choices in OPTIONS:
        parser.add_argument(
            f"--{name}", default=default, choices=choices,
            type=Path if isinstance(default, Path) else str if default is None else type(default),
            help=f"{name.replace('-', ' ')} (default: {default if default is not None else 'source default'})",
        )
    parser.add_argument("--ed593-checksum", action="store_true", help="use DCON checksums (must match device configuration)")
    parser.add_argument("--verbose-http", action="store_true", help="log HTTP requests")
    parser.add_argument("--share", action="store_true", help="share only over Tailscale; print browser addresses")
    env_args = [
        f"--{name}={os.environ[env]}"
        for name, env in ENV_OPTIONS.items() if os.environ.get(env)
    ]
    args = parser.parse_args(env_args + list(sys.argv[1:] if argv is None else argv))
    if args.stepper_port == "auto" and args.stepper_source != "controllino-usb":
        args.stepper_port = core.DEFAULT_STEPPER_USB_PORT
    if args.esp32_source == "auto":
        args.esp32_source = ("off" if args.stepper_source.startswith("controllino")
                            else "sim" if args.stepper_source == "sim" else "real")
    for name, value in vars(args).items():
        if isinstance(value, float) and not math.isfinite(value):
            parser.error(f"--{name.replace('_', '-')} must be finite")
        if name in ("port", "dxmr90_port", "ed593_port") and not 1 <= value <= 65535:
            parser.error(f"--{name.replace('_', '-')} must be between 1 and 65535")
        if name in ("drop_after_s", "stale_after_s") and value < 0:
            parser.error(f"--{name.replace('_', '-')} must be non-negative")
        if (name.endswith(("timeout", "rate_hz")) or name == "history_limit") and value <= 0:
            parser.error(f"--{name.replace('_', '-')} must be positive")
    if not 0 <= args.ed593_address <= 255:
        parser.error("--ed593-address must be between 0 and 255")
    return args


def main(argv=None):
    """Bind before starting workers; always close workers and the HTTP socket."""
    settings = vars(parse_args(argv))
    host, port = settings.pop("host"), settings.pop("port")
    quiet = not settings.pop("verbose_http")
    share = settings.pop("share")
    runtime = None
    try:
        access_status = tailscale_status()
        if share:
            host, _ = tailscale_host(access_status)
        runtime = DashboardRuntime(**{RUNTIME_NAMES.get(k, k): v for k, v in settings.items()})
        with DashboardServer((host, port), build_handler(runtime, quiet=quiet)) as server:
            runtime.start()
            print(startup_message(host, port, status=access_status), file=sys.stderr)
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    except (NotImplementedError, OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    finally:
        if runtime is not None:
            runtime.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
