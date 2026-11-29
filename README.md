# Networked sensors and experiment control

Run the bench dashboard to monitor sensors, control the piston, CAN motor and
valves, record measurements, and execute experiments designed as CSV spreadsheets.

## Start the dashboard

Use Python 3.10 or newer. Ethernet operation supports Linux, macOS and Windows
using Python's standard library. Firmware uploads have separate toolchain
requirements. From this directory, run on Linux or macOS:

```sh
python3 dashboard.py --host 127.0.0.1 --port 8000
```

On Windows, use the Python launcher:

```powershell
py -3 dashboard.py --host 127.0.0.1 --port 8000
```

If `py` is unavailable, use `python` instead of `py -3`.

Open <http://127.0.0.1:8000/>. Keep the terminal open and press **Ctrl+C** there
to shut down the dashboard. Closing the browser leaves the backend running;
an active CAN motor run continues while its backend and controller remain healthy.

`--host` controls browser access; it does not change sensor communication:

| Launch setting | Browser access |
| --- | --- |
| `--host 127.0.0.1` | Only the computer running the dashboard |
| `--host 0.0.0.0` | Any of that computer's network interfaces, including Ethernet and Wi-Fi |
| `--share` | Only this computer's connected Tailscale IPv4 interface; other devices must be authorized on that Tailscale network |

For Tailscale sharing (preferred), run:

```sh
python3 dashboard.py --share --port 8000
```

The terminal prints the Tailscale IP and hostname to open on the other computer.
`--share` selects the Tailscale bind address even if `--host` or `DASHBOARD_HOST`
was set. If Tailscale is disconnected, it fails before starting device workers;
it does not silently fall back to Wi-Fi. Local-only launches still work without
Tailscale. Address discovery, selection, URL formatting and startup reporting
live in `network_access.py`, maintained identically in this repository and
`zed-x-one-rig`; neither repository imports the other.

For shared access over Ethernet or the **Mars** Wi-Fi network, run one dashboard
instance with:

```sh
python3 dashboard.py --host 0.0.0.0 --port 8000
```

On Windows, replace `python3` with `py -3`. Other devices open
`http://<dashboard-computer-IP>:8000/`, using the computer's reachable IP address,
not `0.0.0.0`. The dashboard computer can use Ethernet while browser clients use
Mars Wi-Fi, provided the access point bridges or routes to that LAN. Wi-Fi isolation
and the computer's firewall must allow access to TCP port 8000. Clients need only
a browser and share the same dashboard state and controls. There is no login;
use a trusted private network because anyone with access can control equipment.

If `--host` is omitted, the default is `0.0.0.0` unless `DASHBOARD_HOST` overrides it.

On startup, the terminal prints a browser address for this computer, detected
local-network addresses, and Tailscale's current state. When Tailscale is
connected and the bind address permits it, it also prints **Other computer via
Tailscale** and the Tailscale hostname. Open one of those URLs on a computer
connected to the same Tailscale network with permission to reach this computer.
The launcher reports access information without installing, starting or changing
Tailscale. A localhost-only launch prints instructions to use `--share`
for Tailscale access. Network addresses are detected at launch; after changing
networks, relaunch to refresh the printed addresses.

### Configure the sensor-network adapter

The default launch connects to the following real devices. The computer running
the dashboard needs network access to both address ranges shown below. Configure
its Ethernet adapter with an unused IPv4 address in each subnet (`10.77.0.0/24`
and `192.168.0.0/24`).
For example, use `10.77.0.3/24` and `192.168.0.20/24` if those addresses are free.
Each dashboard computer needs different addresses; this OS network configuration
is outside Git. Browser-only clients need access to the dashboard computer, not
direct access to both sensor subnets.

| Source | Default address | Role |
| --- | --- | --- |
| Controllino MAXI | `10.77.0.10:80` (TCP) | Piston/stepper, LinACE DRO, travel limits, AK80-6 CAN motor, three solenoids and nine pressure inputs (AI08 requires firmware 1.6.1; AI09 requires 1.6.2) |
| DXMR90 | `192.168.0.1:502` (Modbus TCP) | Three SICK flow sensors |
| ED-593 | `10.77.0.11:9500` (DCON ASCII) | Thermocouple inputs TC0–TC7 |

Controllino Ethernet requires firmware **1.6.0 or newer**. Override addresses with
`--stepper-url tcp://HOST:PORT`, `--dxmr90-host HOST` or `--ed593-host HOST`.
Disable an unused source with `--dxmr90-source off` or `--ed593-source off`.

The steps below use a dedicated Ethernet adapter connected to the sensor switch's
**LAN** side. Keep your Wi-Fi/Internet adapter's settings unchanged. Use both
addresses on the **same Ethernet adapter**:

| Computer address (example; must be unused) | Subnet mask | Reaches |
| --- | --- | --- |
| `192.168.0.20` | `255.255.255.0` (`/24`) | DXMR90 |
| `10.77.0.3` | `255.255.255.0` (`/24`) | Controllino and ED-593 |

If the DXMR90 already works with an existing static `192.168.0.x` address, keep
that address instead of `192.168.0.20`. These are computer addresses; keep the
devices' addresses unchanged. The dedicated sensor adapter needs no default
gateway or DNS server. Administrator access may be needed to change these settings.

#### Windows

1. Press **Win+R**, enter `ncpa.cpl`, and press Enter to open Network Connections.
2. Right-click the Ethernet adapter connected to the sensor switch and select
   **Properties**. Select **Internet Protocol Version 4 (TCP/IPv4)**, then **Properties**.
3. Select **Use the following IP address**. Set the address to `192.168.0.20`
   (or keep your existing static address) and the subnet mask to `255.255.255.0`.
   Leave the default gateway and DNS server fields blank on this dedicated adapter.
4. Click **Advanced…**. Under **IP addresses**, click **Add…** and enter
   `10.77.0.3` with subnet mask `255.255.255.0`. Both addresses should now appear
   in the list.
5. Confirm with **OK** in each dialog. Run `ipconfig` in PowerShell or Command
   Prompt and confirm both addresses appear under that Ethernet adapter.

These settings persist across restarts. If the adapter previously used DHCP,
this procedure replaces it with the two static addresses above.

#### Linux (NetworkManager)

Find the active Ethernet connection's profile name:

```sh
nmcli -f NAME,DEVICE connection show --active
```

Replace `Wired connection 1` below with that profile name and adjust the example
addresses if necessary. Save both addresses to the profile, then reconnect it:

```sh
sudo nmcli connection modify "Wired connection 1" \
  ipv4.method manual ipv4.addresses "192.168.0.20/24,10.77.0.3/24" \
  ipv4.gateway "" ipv4.dns "" ipv4.never-default yes
sudo nmcli connection up "Wired connection 1"
```

Run `ip -br -4 address` to confirm both addresses appear on the Ethernet adapter.
These settings persist across restarts. On Linux systems without NetworkManager,
configure the same two static addresses through the installed network manager.

#### macOS

1. Open **System Settings → Network**, select the Ethernet adapter connected to
   the sensor switch, then open **Details → TCP/IP**. On older macOS versions,
   use **System Preferences → Network → Advanced → TCP/IP**.
2. Set **Configure IPv4** to **Manually**. Enter `192.168.0.20` (or keep your
   existing static address), subnet mask `255.255.255.0`, and leave **Router**
   blank. Apply the settings.
3. In Terminal, run `networksetup -listallhardwareports`. Find the **Device**
   name for that Ethernet adapter, such as `en5`; do not select the Wi-Fi device.
4. Add the second address, replacing `en5` with the device name you found:

```sh
sudo ifconfig en5 alias 10.77.0.3 netmask 255.255.255.0
ifconfig en5
```

Both IPv4 addresses should appear in the output. The first address is saved in
Network settings; the `ifconfig` alias is temporary. Reapply the alias after a
restart or if reconnecting the adapter removes it, before launching the dashboard.

#### Verify connectivity

On Windows, run:

```powershell
ping -n 2 192.168.0.1
ping -n 2 10.77.0.10
ping -n 2 10.77.0.11
```

On Linux or macOS, use `-c 2` instead of `-n 2`. Replies confirm IP reachability;
then launch the dashboard and check **Source details** for application-level
connection errors. If only the DXMR90 replies, check the adapter's `10.77.0.x/24`
address. If only the Controllino and ED-593 reply, check its `192.168.0.x/24` address.
Sharing a switch alone does not provide routes between the two IP subnets.

### Optional USB connection

For a direct USB connection to the current Controllino AK80-6 build on Linux, use:

```sh
python3 dashboard.py --host 127.0.0.1 \
  --stepper-source controllino-usb --stepper-port auto --stepper-baud 115200
```

Linux USB discovery follows the controller across port renumbering. If several
compatible boards are attached, select one with `--stepper-port /dev/serial/by-id/...`.
On macOS, use an explicit USB port such as `--stepper-port /dev/cu.usbmodemXXXX`
with the same source and baud options. Windows uses Ethernet; the built-in USB
serial transport requires Unix support.

Use `python3 dashboard.py --help` for all launch options. Explicit CLI options
override environment settings.

## Use the controls

Check the source status dots before operating equipment. **Source details**
shows communication age, errors and device diagnostics; unavailable live readings
appear as `--`.

- **Piston:** select Directional or Positional mode, speed and direction. Forward
  means up; Reverse means down. Positional moves use the requested distance and
  complete by firmware pulse count. The DRO independently measures actual travel.
  **Home** in Positional mode moves down to the bottom limit at the selected speed.
  **Set top zero** saves the current DRO position as the display reference.
  In Directional mode, press **Apply Motor Speed** after editing the speed field.
- **AK80-6 CAN motor:** enter target RPM, then **Start** or **Apply speed**.
  Its **Stop** ramps a dashboard-owned run to zero before releasing torque.
  Measured RPM, current and temperature update from telemetry.
- **Solenoids 1–3:** toggle the normally closed valves. Open energizes the relay;
  closed de-energizes it. They retain their requested state until changed.
- **Interlocks:** the top and bottom limit switches block piston travel toward
  their respective endpoints while active. These protections run in firmware.
  The dashboard **E-STOP** requests the controller's software emergency stop.

Stepper motion requires Controllino firmware **1.6.5** with the updated dashboard.
Stop cancels older pending Run, Move and Home requests. Firmware also rejects
outdated motion tokens, including requests delayed in transit. A new start uses
the current token from telemetry; there is no added command round trip or dwell.
CSV files need no additional columns. Older firmware remains readable and Stop
remains available, but starting stepper motion requires the update.

Motion requests and transmission/outcome events are logged even when recording
is off in `recordings/motion_commands.jsonl` (under `--record-dir` if changed).
Entries include UTC timestamps, dashboard session, command sequence, stop
generation, firmware token and origin (HTTP client address or spreadsheet).
Logging runs on a worker so disk writes do not block motion commands.
This records command activity; the DRO remains the evidence of physical travel.
There is no automatic stall detection: Stop disables pulses and the driver, but
stationary DRO readings alone do not halt a run.

## Record and export

Enter the run information in **Test Metadata**, then **Save Metadata**. The
toolbar's **Start** and **Stop** control recording; use the motor and experiment
controls for those operations. Recording starts off, but observing a solenoid
turn on also starts it automatically, including an already-open valve at startup.

After recording stops, **Export** downloads the completed run. Files remain in
`recordings/<run-id>/`: `merged_samples.csv`, per-source `*_raw.csv`,
`metadata.json`, `summary.json`, and `export.csv`. Use `--record-dir PATH` to
choose another destination.
New recordings omit raw files and merged/export columns for sources configured
as `off`. Older recordings keep their original files and remain downloadable.

Each new dashboard recording also saves `main_sequence.csv` and `fail_safe.csv`
from the validated program loaded when recording starts. These are separate,
reloadable CSVs, including the configured pressure bounds and fail-safe actions.
Unloaded browser edits are not included, and later edits do not change earlier
recording snapshots. Metadata records the spreadsheet name, program ID, and
experiment state at recording start, distinguishing an active experiment from a
loaded reference during manual recording.

### Automatically share completed recordings

Install [rclone](https://rclone.org/install/) on the computer running the
dashboard. Run `rclone config` to authorize a named remote through the browser.
For Google Drive, the `mars_recordings` remote can use `root_folder_id` to select
the shared recordings folder. An already-authorized remote needs no new login.
Other rclone providers, including Dropbox, work through the same uploader.

Set this top-level entry in `system_config.json`, keeping the other settings:

```json
"recording_upload_remote": "mars_recordings:"
```

Restart the dashboard. Leaving the value blank disables automatic uploads.
Recordings go into the folder configured by that remote. Use the storage
service's **Share** control to give collaborators access; uploading does not make
the folder public. A destination path can also be specified, for example
`mars_dropbox:networked_sensors/recordings`.
Each recording Stop, whether from the toolbar, spreadsheet, or dashboard
shutdown, queues that run after its CSVs, metadata and summary are finalized.
The background worker uses one-way `rclone copy` into `<remote>/<run-id>/`,
retaining local files and existing remote recordings. Uploads do not wait in the
experiment queue or stop the next test from recording.
The upload includes `main_sequence.csv` and `fail_safe.csv` alongside the sensor
data in that same run folder. No additional cloud account or upload step is needed.

The toolbar reports queued, uploading, uploaded, or pending-retry status; hover
for an error or run ID. Transfers run one at a time, capped at one API request
per second. Failed attempts retry after 30 seconds, then 60, 120, and so on up to
10 minutes while the dashboard runs. Each queued run has a local `upload.json` receipt, excluded from
the upload, so pending jobs resume after restarting the dashboard. Closing the
dashboard interrupts an in-progress upload and leaves it queued for next launch.
Only newly queued recordings are uploaded; existing unqueued recordings are
left alone. Jobs retain their original destination if you later change remotes.

Rclone credentials remain in its user config (`rclone config file` shows the
location), outside the repository. Configure and authorize rclone separately on
each computer that records; browser-only collaborators need no rclone setup.

Google's shared rclone app has a project-wide request quota shared with other
users. Throttling limits our traffic but cannot guarantee spare capacity in that
shared quota; the queue retries these failures. Rclone also reports that its
shared Google app is being retired during 2026. If shared-app access stops,
that remote will need its own [Google OAuth client](https://rclone.org/drive/#making-your-own-client-id)
or another provider; completed local recordings remain available meanwhile.

## Run a spreadsheet experiment

The [CSV reference](examples/README.md) lists actions, parameters and limits for the installed bench.

Expand **Experiment spreadsheet**. The dashboard initially loads
[`examples/record_motor_solenoids.csv`](examples/record_motor_solenoids.csv).
Review the displayed rows, then click **Start experiment**. To run your own
procedure, export a spreadsheet as CSV, select the file and click **Load
spreadsheet**. Loading validates its columns, applicable fields and numeric
bounds before any rows execute. **Edit CSV** allows direct editing followed by
another **Load spreadsheet**.

The default example records the run, enables an **AI10 0–20 mbar pressure guard**,
starts the CAN motor at **250 RPM**, opens
solenoids **1, 2, 3** with **1-second waits** between starts, selects Positional
mode, and moves the piston **up at 2 mm/s for a nominal 5 seconds** (10 mm).
After pulse-count completion it waits **5 seconds**, closes valves **3, 2, 1**,
ramps the CAN motor to zero, disables the guard, and stops recording. The guard
remains active throughout the intervening actions and waits. Ensure the requested travel is
available before starting it.

Rows execute in spreadsheet order while sensor acquisition continues.

| `action` | Purpose |
| --- | --- |
| `telemetry_health` | Check source freshness, transport health and selected device readiness |
| `reading_state` | Compare a DRO, thermocouple or pressure value with explicit bounds |
| `requested_state` | Change recording, an output, controller mode or piston motion |
| `wait` | Hold the current states for `duration_s`; other cells remain blank |

`source` identifies the communicator, and `device` identifies its target(s).
Separate compatible targets with semicolons, for example
`solenoid1;solenoid2;solenoid3`. Leave fields that do not apply to a row blank.
`max_age_ms` sets the allowed telemetry age; `health=ok` requires no reported
transport error. On requested-state rows, `timeout_s` starts after dispatch and
bounds command feedback. A confirmed stepper move then waits for firmware pulse
completion without a motion-completion deadline. Read-only check timeouts start
at row entry. See the other [CSV examples](examples/) for checks and monitors.

Use the separate **Main sequence CSV** and **Fail-safe CSV** file selectors, or
expand **Edit CSV** to edit the two text fields. Each uses the same ordinary
column names and runs its own rows from top to bottom. Editing or importing one
keeps the other intact. **Load spreadsheet** validates both together before
Start becomes available. Their previews remain side by side. Leave the
fail-safe field blank to run without a spreadsheet fail-safe response.

The loaded table shows the last successfully validated procedure, not unsaved
edits. After changing either text field, click **Load spreadsheet**, check that
the table reflects your changes, then click **Start experiment**. If loading
reports an error, neither sequence is replaced. Every CSV row must have the same
number of cells as its header; adding pressure bounds requires adding their
header names and blank cells to rows that do not use them. When replacing a
procedure by copy/paste, replace the entire field, including its header.

After updating dashboard code, stop and relaunch `dashboard.py` in its terminal,
then refresh the browser. Refreshing alone does not update the Python backend;
the interface blocks loading if it detects a backend without two-field support.

A failed main row or enabled reading monitor enters the fail-safe section once,
skipping the remaining main rows. Fail-safe rows continue after a row fails or
times out, and each error remains visible. The final experiment result remains
failed. Fail safe is skipped on successful runs. Without that section, a failure
retains the existing queue-stop behavior.

The default procedure uses [record_motor_solenoids.csv](examples/record_motor_solenoids.csv)
for the main sequence and [record_motor_solenoids_fail_safe.csv](examples/record_motor_solenoids_fail_safe.csv)
for the response. The fail-safe rows close all three solenoids, halt the stepper,
ramp the CAN motor to zero, and stop recording, in that order. Independent
stepper halt requires firmware **1.6.4**. Pressure checks use `device=AI10` (or
another pressure terminal), `min_mbar`/`max_mbar` for low pressure, or
`min_psi`/`max_psi` for high pressure. Use `set_point=on` to monitor through later
rows and an explicit `off` row to disable the monitor on the successful path.
The default main CSV includes the AI10 guard at 0–20 mbar, with an explicit
disable row before recording stops. Its freshness and health cells are blank,
so it checks the pressure value only. Both startup and **Use example** read this
same file. Browser edits are separate drafts and do not modify that repository
file; after changing the file, use **Use example → Load spreadsheet** to replace
the currently loaded procedure. Restarting also loads that default.

For example, an AI10 guard with `min_mbar=0`, `max_mbar=20` and `set_point=on`
checks immediately, then remains active during later actions and waits until an
explicit `off` row. A reading outside **0–20 mbar** or an unusable measurement
enters fail safe immediately; exactly **20 mbar passes** because bounds are
inclusive. Its `timeout_s` applies to the initial enable row, not the monitor's
lifetime, and does not give an out-of-bounds value a grace period. Blank
`max_age_ms` and `health` make this a value-only check. This pressure guard and
valve-only response use existing firmware telemetry/commands; the 1.6.4 requirement
above concerns independent stepper halt. See the [motor-free pressure-guard
example](examples/README.md#motor-free-pressure-guard-example) for both CSVs.

Outputs retain their state between rows, so keep explicit closing/stopping rows
in the main sequence too. Firmware interlocks and CAN lease protections still
apply. Completed or failed experiments can be started again with **Start experiment**.

## Thermocouples and saved settings

The thermocouple panel displays enabled ED-593 inputs discovered on the first
successful read after dashboard startup. IDs **TC-0** through **TC-7** follow
physical input numbers. Enter a component name beside a reading and click
**Save names**; names are saved and included in recording metadata.

To add a probe, enable its input and select its matching thermocouple type on
the ED-593, then restart the dashboard. The thermocouple panel header's **Device
settings** link opens the manufacturer's web interface in a new tab, using the
configured ED-593 host (normally `http://10.77.0.11/`). In **Thermocouple Inputs**,
enable the channel and select the probe's actual type. The browser must be able
to reach the sensor network directly; a dashboard connection over Tailscale alone
does not provide that route. Temperatures and faults keep updating
between discoveries. The dashboard reads device settings without changing them.

Low-pressure inputs **P1–P4, P8 (AI08) and P9 (AI09)** use **millibar (mbar)** in readings, charts and
recording summaries; high-pressure inputs **P5–P7** use **PSI**. Calibration
settings retain their original units and are converted when readings are produced.
P4 also shows estimated nitrogen velocity using TC-0 and the signed pressure path
`6 mbar + AI10 - AI08 + AI12`. All contributing inputs must be calibrated and
valid. See [the Pitot calculation and channel mapping](firmware/README.md#nitrogen-pitot-velocity).

The visible pressure labels are **LP1–LP6** and **HP1–HP3**. Low-pressure
terminal order is AI10, AI11, AI12, AI13, AI08, AI09; high-pressure order is
AI0, AI1, AI2. LP1/LP5 and LP2/LP6 measure opposing directions across shared
boundaries and are vertically aligned. Existing configuration IDs and recorded
data keys retain their original numbering (P1–P4, P8/P9 and P5–P7).

High-pressure oversampling is enabled by default in firmware 1.6.3 for P5–P7.
Set `PRESSURE_OVERSAMPLING` to `true` or `false` in
`firmware/controllino_firmware.h`, then recompile and flash to change it.
See [oversampling and recording details](firmware/README.md#optional-high-pressure-oversampling).

`system_config.json` stores the DRO reference, graphic travel span, pressure
calibration, thermocouple names and other machine settings. The graphic travel
span does not limit commanded moves. Restart after editing the file manually;
use `--system-config PATH` to select another configuration.

## Troubleshooting and references

- **Address already in use:** a dashboard is already using that port. Use it,
  stop it with Ctrl+C in its terminal, or launch with `--port 8001` and open
  <http://127.0.0.1:8001/>.
- **A source is disconnected:** check its power, network route/address or USB
  connection, then inspect **Source details**. Other sources continue updating.
- **A mode selection does not change:** the selection follows confirmed controller
  telemetry. Check the Controllino connection and installed firmware.
- **A thermocouple is missing or faulted:** inspect its enabled state and diagnostic
  fault in **Source details**; verify the probe wiring and device configuration.

To upload over USB without Jupyter, stop the dashboard, keep motor supplies off,
and make the equipment safe for the controller to reset. From the repository
root, list the connected ports and upload the current CubeMars variant:

```bash
python3 tools/firmware_upload.py --list-ports
python3 tools/firmware_upload.py --target controllino-ak80-6 --port auto --safety-confirmed
```

If automatic board matching fails, replace `auto` with the USB port shown in the
list. The helper compiles, uploads and verifies, then prints **Uploaded and
verified**; failures print an error and return a nonzero exit status. To build
without a connected controller, replace `--safety-confirmed` with `--compile-only`.
The same helper powers the optional notebook. Installed board packages and
libraries allow this workflow to run offline.

Further detail:

- [Firmware, wiring, calibration and controller behavior](firmware/README.md)
- [ED-593 setup and channel discovery](devices/ed593/setup.txt)
- [Firmware upload notebook](tools/firmware_upload.ipynb) — uploading resets the
  controller; make connected equipment safe before uploading.

Developers can run `python3 -m unittest discover -s tests -v`. Native firmware
checks need a C++ compiler; some checks also need GJS or the MCP2515 library and
report a skip when those dependencies are unavailable.
