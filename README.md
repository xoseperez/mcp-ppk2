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
ppk2_set_mode(mode="ppps", usb_device="303a:1001")   # DUT plugged in: finds its hub and port
ppk2_connect(voltage_mV=3700)
ppk2_usb_power_on()          # VBUS on for flashing
# flash firmware
ppk2_profile(label="v1")     # cuts VBUS, profiles
```

#### Finding the DUT's port

Pass the DUT's USB VID:PID as `usb_device`, with the DUT plugged into the switchable hub and powered over USB. `lsusb` shows the VID:PID. If you're not sure which line is the DUT, run `lsusb` with the DUT unplugged and again with it plugged in, and take the line that appeared. The server then:

1. **Finds the DUT** in `/sys/bus/usb/devices`. Its kernel name gives the hub and port: `7-1.3.1.3` is port 3 of hub `7-1.3.1`.
2. **Walks up if needed.** If that hub can't switch power (a dev board's own hub chip, or a cheap hub in between), it tries the hubs further up, nearest first. It reports where the cut happens and what else loses power along with the DUT.
3. **Refuses** if the PPK2 itself would lose power too, or if several connected devices match. In that case, pass `usb_serial`.
4. **Saves the hub and port.** The DUT drops off the bus whenever its power is cut, so it is only looked up when the mode is set. Run `ppk2_set_mode` again after moving the hub or the DUT to another port.

`usb_hub` and `usb_port` still set the port by hand. To find them, run `uhubctl` and pick the hub and port whose line shows the DUT's VID:PID.

#### Choosing a hub

Many hubs advertise ppps but don't actually cut VBUS (including most GenesysLogic hubs in dock stations). The DUT dropping off the bus is not proof. Check that it really loses power when uhubctl reports the port as off: look at a power LED on the port, a USB meter, or the DUT going dark. See the [uhubctl tested devices list](https://github.com/mvp/uhubctl#compatible-usb-hubs) for confirmed working hubs.

Hubs checked so far:

| Hub | USB IDs | Result |
|-----|---------|--------|
| UUGear MEGA4 (VIA VL817) | `2109:0817` + `2109:2817` | Cuts VBUS, only with both halves off. Use either half's location as `usb_hub`. Checked with uhubctl 2.6.0 (2026-11-28), not yet in a profiling run. |

#### USB 3 hubs are two hubs

A USB 3 hub appears to the host as two hubs, a USB 2 one and a USB 3 one, each at its own location. On a MEGA4 behind a dock, for example, they were `8-1.3` and `7-1.3.1`. Every physical port appears on both, and its VBUS only goes off when the port is off on **both**. Switching one half only drops the data connection on that half: the DUT leaves the bus but stays powered.

uhubctl switches both halves when given either location. It won't with `-e`, which this server never passes. A half that gets missed fails silently, so the server checks:

- **When ppps is set up:** `ppk2_set_mode` and `ppk2_connect` run `uhubctl -l <hub> -p <port>` and report which hubs are switched together. They flag a port the hub doesn't have (uhubctl itself exits 0 and does nothing) and a USB 3 half found without its USB 2 half. They warn when only one hub is found, and when the kernel's per-port `disable` file is missing or not writable.
- **After every switch:** each of those hubs must show the port in its new state, both in uhubctl's output and in the kernel's `/sys/bus/usb/devices/<hub>:1.0/<hub>-port<N>/disable` file (`1` = unpowered). Reading that file makes the kernel ask the hub. `ppk2_profile` refuses to measure if the cut can't be confirmed.
- **During profiling:** `ppk2_profile` reads the kernel's state again just before measuring, and again after the capture. If the power came back by then, it refuses to measure or flags the capture.

#### Permissions

`uhubctl` requires root or udev rules. uhubctl must be able to open both halves of the hub, and they can have different vendor IDs. On Linux 6.0+, the per-port `disable` files must also be writable, so that uhubctl switches the port through the kernel and the kernel keeps it off. Without that, uhubctl has to send raw hub requests. The kernel then sees the port drop without having asked for it, and may reset the hub, which powers the port again a few seconds later. (Seen on the MEGA4 with `uhubctl -S`: the device came back about 1.5 s after it dropped.)

```
# /etc/udev/rules.d/52-usb.rules
SUBSYSTEM=="usb", DRIVER=="hub|usb", MODE="0666", ATTR{idVendor}=="05e3"
SUBSYSTEM=="usb", DRIVER=="hub|usb", MODE="0666", ATTR{idVendor}=="2109"
# Linux 6.0 or later: let uhubctl switch ports through the kernel
SUBSYSTEM=="usb", DRIVER=="hub|usb", RUN="/bin/sh -c \"chmod -f 666 $sys$devpath/*port*/disable || true\""
```

Use your hub's vendor IDs: `05e3` is Genesys and `2109` is VIA. Then replug the hub, or run `sudo udevadm control --reload && sudo udevadm trigger --attr-match=subsystem=usb`.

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
| `usb_device` | str | `""` | The DUT's USB VID:PID (e.g. `"303a:1001"`). The DUT must be plugged in and powered. The server finds and saves the hub and port that power it. Preferred for ppps. |
| `usb_serial` | str | `""` | The DUT's USB serial number, needed only when several connected devices share its VID:PID. |
| `usb_hub` | str | `""` | uhubctl hub location (e.g. `"2-1"`). For a USB 3 hub, either half's location. For ppps when `usb_device` is not given. |
| `usb_port` | int | 0 | uhubctl port number. For ppps when `usb_device` is not given. |

Pass either `usb_device` or `usb_hub` and `usb_port`. If `usb_device` can't be found, the mode is left unchanged (see [Finding the DUT's port](#finding-the-duts-port)).

In ppps mode it checks the hub right away and reports which hubs are switched together, plus any warnings (see [USB 3 hubs are two hubs](#usb-3-hubs-are-two-hubs)). The mode is saved even when the check fails, for example with the hub unplugged. Every switch repeats the check, and `ppk2_profile` refuses to run until it passes.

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

In ppps mode it refuses to measure unless the VBUS cut is confirmed, both right after switching and again after draining. If VBUS comes back during the capture, the result starts with a `WARNING:` line, and the stored measurement has `usb_repowered: true`.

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
