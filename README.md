# mcp-ppk2

MCP server that lets [Claude Code](https://claude.ai/code) drive a [Nordic PPK2](https://www.nordicsemi.com/Products/Development-hardware/Power-Profiler-Kit-2) power profiler during embedded firmware debugging. Flash, measure, compare — without leaving the terminal.

## Features

- Automatic phase detection (BOOT, RADIO_TX, RADIO_RX, IDLE, SLEEP) with per-phase current and duration breakdown
- Three working modes for different hardware setups: manual, ppps (uhubctl), jtag
- Iterative comparison between firmware revisions within a session
- CSV export at full 100 kHz resolution

## Requirements

- Python 3.10+
- Nordic PPK2 connected via USB
- `uhubctl` (optional, ppps mode only): `sudo dnf install uhubctl` or `sudo apt install uhubctl`
- `matplotlib` (optional, for plotting exported CSV): `pip install matplotlib`

## Installation

```bash
pip install -r requirements.txt
claude mcp add --transport stdio --scope user mcp-ppk2 -- python3 /path/to/mcp-ppk2/ppk2_mcp.py
```

## Hardware Setup

- PPK2 VIN+/VIN- connected to DUT battery input (VBAT)
- PPK2 connected to host PC via USB (appears as `/dev/ttyACMx`)
- **manual/ppps modes**: DUT USB cable used for flashing only, must be disconnected during profiling
- **jtag mode**: JTAG/SWD programmer connected to DUT, programmer must NOT supply power (VCC pin disconnected or disabled)

## Working Modes

The server supports 3 modes that control how flash/profile transitions are handled. The mode is persisted across sessions in `.ppk2_config.json`.

### manual

User physically plugs/unplugs the USB cable at each transition. `ppk2_profile` requires `usb_disconnected=True` as explicit confirmation.

<img src="assets/mode-manual.svg" alt="Manual mode wiring" width="1000">

```
ppk2_connect(voltage_mV=3700)
# ask user to plug USB, flash firmware, ask user to unplug USB
ppk2_profile(label="v1", usb_disconnected=True)
```

### ppps

Fully automated USB power switching via `uhubctl`. Configured once via `ppk2_set_mode`. `ppk2_profile` automatically cuts VBUS; `ppk2_usb_power_on` restores it for flashing.

<img src="assets/mode-ppps.svg" alt="PPPS mode wiring" width="1000">

```
ppk2_set_mode(mode="ppps", usb_hub="2-1", usb_port=1)
ppk2_connect(voltage_mV=3700)
ppk2_usb_power_on()          # VBUS on for flashing
# flash firmware
ppk2_profile(label="v1")     # cuts VBUS, profiles
```

Many hubs advertise ppps but don't actually cut VBUS (including most GenesysLogic hubs in dock stations). Always verify that the device actually loses power when uhubctl reports the port as off. See the [uhubctl tested devices list](https://github.com/mvp/uhubctl#compatible-usb-hubs) for confirmed working hubs.

`uhubctl` requires root or a udev rule:

```
# /etc/udev/rules.d/52-usb-hub-power.rules
SUBSYSTEM=="usb", ATTR{idVendor}=="05e3", MODE="0666"
```

### jtag

Device powered exclusively by PPK2. The JTAG/SWD programmer must NOT supply power to the DUT. `ppk2_profile` power-cycles the DUT for a clean boot capture.

<img src="assets/mode-jtag.svg" alt="JTAG mode wiring" width="1000">

```
ppk2_set_mode(mode="jtag")
ppk2_connect(voltage_mV=3700)    # DUT now powered
# flash via JTAG/SWD (device stays powered)
ppk2_profile(label="v1")         # power-cycles, profiles
```

### Why USB must be disconnected during profiling

The PPK2 source meter measures current on its VIN+/VIN- lines. If USB is also connected, the DUT draws power from USB instead of the PPK2, resulting in near-zero readings (~0uA). This applies to manual and ppps modes.

## Tools

### `ppk2_set_mode`

Set the working mode. Persisted across sessions.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `mode` | str | required | `"manual"`, `"ppps"`, or `"jtag"` |
| `usb_hub` | str | `""` | uhubctl hub location (e.g. `"2-1"`). Required for ppps. |
| `usb_port` | int | 0 | uhubctl port number. Required for ppps. |

### `ppk2_get_mode`

Return current working mode and configuration. No parameters.

### `ppk2_connect`

Connect to PPK2 and configure source meter voltage and phase detection thresholds. Called once per session; subsequent calls reconnect and reset measurement history.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `voltage_mV` | int | 3700 | Source voltage (800-5000) |
| `burst_threshold_mA` | float | 10.0 | Above this = RADIO_TX |
| `active_threshold_mA` | float | 2.0 | Above this = active (boot, RX) |
| `sleep_threshold_mA` | float | 1.0 | Below this = sleep |
| `sleep_stable_ms` | float | 500.0 | Sleep must be stable this long to end capture |

### `ppk2_profile`

Full capture with automatic phase segmentation. Sequence: power off DUT, cut USB VBUS (ppps), drain capacitors, start measuring, power on DUT, capture until sleep detected, analyze phases.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `max_duration_seconds` | float | 30.0 | Safety timeout |
| `label` | str | `""` | Label for this measurement |
| `usb_disconnected` | bool | False | Manual mode only: confirm USB is unplugged |

### `ppk2_compare`

Compare last measurement against a previous one.

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `against` | int | -1 | Index to compare against (-1 = previous) |

### `ppk2_export`

Export measurement to CSV (`timestamp_us, current_uA, phase`).

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `filename` | str | required | Output path |
| `measurement` | int | -1 | Which measurement (-1 = last) |

### `ppk2_usb_power_on`

Turn on USB VBUS for flashing. ppps mode only. No parameters.

### `ppk2_disconnect`

Power off DUT, stop measurement, close serial. No parameters. Idempotent.

## Example Session (ppps mode)

```
User: Flash firmware v2.1 and check power consumption
Claude: -> ppk2_get_mode()
        -> ppk2_connect(voltage_mV=3700)
        -> ppk2_usb_power_on()
        -> [flashes via platformio]
        -> ppk2_profile(label="v2.1")

        Phase 1: BOOT         — 1.2s  @ 15.3mA avg
        Phase 2: IDLE         — 0.5s  @ 1.8mA avg
        Phase 3: RADIO_TX     — 0.1s  @ 24.5mA avg   (join request)
        Phase 4: RADIO_RX     — 1.0s  @ 12.1mA avg   (join RX windows)
        Phase 5: IDLE         — 0.3s  @ 1.9mA avg
        Phase 6: RADIO_TX     — 0.1s  @ 20.8mA avg   (data uplink)
        Phase 7: RADIO_RX     — 1.0s  @ 11.8mA avg   (RX windows)
        Phase 8: SLEEP        — baseline 800uA

User: Try disabling the LED during boot
Claude: -> ppk2_usb_power_on()
        -> [modifies firmware, reflashes]
        -> ppk2_profile(label="v2.1-no-led")
        -> ppk2_compare()

        BOOT:      1.2s -> 1.1s (-8%),   15.3mA -> 12.1mA (-21%)
        RADIO_TX:  0.1s -> 0.1s (=),     24.5mA -> 24.5mA (=)
        SLEEP:     800uA -> 780uA (-2.5%)
```

## Phase Detection

The algorithm segments the current signal into phases using configurable thresholds. It classifies each segment independently — it does not assume a fixed phase sequence, since real firmware profiles vary by protocol and configuration.

### Phase Types

| Phase | Condition | Description |
|-------|-----------|-------------|
| BOOT | First segment above `active_threshold` after power-on | MCU init, peripheral setup |
| RADIO_TX | Above `burst_threshold` | TX burst (join, uplink, etc.) |
| RADIO_RX | Above `active_threshold`, following TX | RX window (join accept, downlink) |
| IDLE | Between `sleep_threshold` and `active_threshold` | Awake but not transmitting |
| SLEEP | Below `sleep_threshold`, stable | Low-power baseline |

### How It Works

1. **Segment** the signal by threshold crossings with 10% hysteresis to avoid chatter.
2. **Classify** each segment by current level and context (position relative to TX bursts, first segment = BOOT).
3. **Report** each segment individually — multiple TX or RX phases are listed separately.

Capture ends when current stays below `sleep_threshold` with CV < 10% for `sleep_stable_ms`. Falls back to `max_duration_seconds` if sleep is never reached.

### Signal Processing

- 100 kHz raw samples are downsampled to 1 kHz (averaging) for phase detection.
- Full-resolution data preserved for export and per-phase statistics.
- PPK2 API's EMA spike filter (alpha=0.18) handles measurement range switching artifacts.

## Architecture

### Stack

- **MCP framework**: `mcp` Python SDK, FastMCP high-level API
- **Device communication**: [`ppk2-api-python`](https://github.com/IRNAS/ppk2-api-python) `PPK2_MP` multiprocessing variant (background-buffered sampling)
- **USB power control**: `uhubctl` for per-port VBUS switching
- **Transport**: stdio

### Session State

- `PPK2_MP` connection instance
- Working mode (persisted to `.ppk2_config.json`)
- USB power control state (ppps mode)
- Voltage and threshold configuration
- Measurement history for comparison

### Project Structure

```
mcp-ppk2/
├── ppk2_mcp.py        # MCP server entry point (8 tools)
├── config.py           # Working mode persistence
├── phase_detect.py     # Phase segmentation algorithm
├── usb_power.py        # uhubctl wrapper
└── requirements.txt    # Python dependencies (mcp + ppk2-api)
```

## Future Work

- **GPIO-triggered phase detection** — The PPK2 captures 8 digital channels at 100 kHz synchronized with current. Firmware could toggle a GPIO at phase boundaries for sample-accurate (10us) marking, complementing threshold-based detection when two phases have similar current draw.
- **Energy budget calculation** — mWh per phase, total per cycle.
- **Periodic wake pattern detection** — for long captures with repeated uplink cycles.
