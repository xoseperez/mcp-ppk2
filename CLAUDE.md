# mcp-ppk2 — Claude Code Instructions

## What this project is

An MCP server that lets Claude Code drive a Nordic PPK2 power profiler for embedded firmware debugging. See README.md for full documentation.

## MCP Tools

The `mcp-ppk2` server provides: `ppk2_set_mode`, `ppk2_get_mode`, `ppk2_connect`, `ppk2_profile`, `ppk2_compare`, `ppk2_export`, `ppk2_usb_power_on`, `ppk2_disconnect`.

## Working Modes

The server supports 3 working modes for flash/profile transitions. The mode is persisted across sessions. **At the start of each profiling session, check the current mode with `ppk2_get_mode` and ask the user if they want to change it.**

### manual — USB flashing, no per-port power switching

User must physically plug/unplug USB cable at each transition.

1. `ppk2_connect(voltage_mV=3700)`
2. **Ask the user to plug in the USB cable**, then flash: `platformio run -t upload`
3. **Ask the user to unplug the USB cable from the DUT**
4. `ppk2_profile(label="my-label", usb_disconnected=True)` — the tool will refuse without the confirmation flag
5. To reflash: ask user to plug USB, flash, ask to unplug, profile, compare

### ppps — USB flashing with uhubctl VBUS control

Fully automated USB power switching. Requires a hub that actually supports ppps (see README.md).

1. Configure once, using the DUT to find its port. Ask the user to plug the DUT into the switchable hub. Find its VID:PID with `lsusb`; if unsure, compare `lsusb` with the DUT unplugged and plugged in. Then call `ppk2_set_mode(mode="ppps", usb_device="303a:1001")`, adding `usb_serial` if several devices share the VID:PID. The tool finds the hub and port, and reports which hubs uhubctl switches together (two for a USB 3 hub: its USB 2 and USB 3 halves). It also lists anything else that loses power with the DUT, plus any warnings. Pass all of that on to the user. A warning means the power may not really be cut. Call it again whenever the hub or the DUT moves to another port. (`usb_hub` + `usb_port` set the port by hand instead.)
2. `ppk2_connect(voltage_mV=3700)`
3. `ppk2_usb_power_on()`, then flash: `platformio run -t upload`
4. `ppk2_profile(label="my-label")` — automatically cuts USB VBUS before profiling
5. To reflash: `ppk2_usb_power_on`, flash, `ppk2_profile`, `ppk2_compare`

### jtag — JTAG/SWD flashing, no USB to DUT

Device powered exclusively by PPK2. The JTAG/SWD programmer must NOT supply power to the DUT (disable VCC on the programmer or cut the power pin).

1. `ppk2_set_mode(mode="jtag")`
2. `ppk2_connect(voltage_mV=3700)` — DUT is now powered
3. Flash via JTAG/SWD (device stays powered by PPK2 during flash)
4. `ppk2_profile(label="my-label")` — power-cycles DUT via PPK2 for a clean boot capture
5. To reflash: device is still powered by PPK2, just flash and profile again

### Critical: USB cable must be disconnected during profiling (manual and ppps modes)

The PPK2 source meter measures current on its VIN+/VIN- lines. If a USB cable is also connected to the DUT, the device draws power from USB instead of the PPK2, resulting in near-zero readings (~0uA).

### nRF52840 system OFF does not wake on power cycle

If the firmware uses `sd_power_system_off()` (nRF52840 system OFF mode), the MCU requires a reset pin assertion or NFC field to wake — simply cycling power via the PPK2 will NOT restart it. The device will show near-zero current. Use `__WFE()` sleep loop instead for PPK2 testing, or ensure the firmware restarts via a different wake source.

## Threshold Tuning

Default thresholds work for most cases but may need adjustment:

| Parameter | Default | Adjust when |
|-----------|---------|-------------|
| `sleep_threshold_mA` | 1.0 | Device "idle" is below 1mA but sleep detection triggers too early |
| `sleep_stable_ms` | 500 | Need to capture longer (e.g. 5000ms for 60s uplink intervals) |
| `burst_threshold_mA` | 10.0 | Radio TX current is close to 10mA |
| `active_threshold_mA` | 2.0 | Active processing current is close to 2mA |

For long captures (multiple uplink cycles), increase `sleep_stable_ms` to prevent early termination. Set `max_duration_seconds` on `ppk2_profile` accordingly.

Example for capturing 3 minutes of a device sending every 60 seconds:
```
ppk2_connect(voltage_mV=3700, sleep_stable_ms=30000)
ppk2_profile(label="60s-interval", max_duration_seconds=180)
```

## Generating Plots

Use matplotlib to plot exported CSV data. The CSV format is `timestamp_us, current_uA, phase`. Downsample for plotting (100kHz raw data is too dense):

```python
# Downsample 100kHz -> 100Hz for plotting
ds = 1000
t_ds = t[:len(t)//ds * ds].reshape(-1, ds).mean(axis=1)
c_ds = c[:len(c)//ds * ds].reshape(-1, ds).mean(axis=1)
```

## Battery Life Estimation

From a profile capture, compute average current over one full uplink cycle (idle + active), then:

```
battery_life_hours = battery_mAh / avg_current_mA
```

Key insight from testing: idle/sleep current between uplinks typically dominates battery life, not the radio bursts. A device idling at 1.15mA will last ~73 days on 2000mAh regardless of uplink frequency. True deep sleep (~5uA) would extend this to years.

## Known Issues

- Phase durations of 0.00s for fast TX bursts — the 100kHz-to-1kHz downsampling in phase detection loses resolution on sub-millisecond events. The current values are still accurate.
- The PPK2 serial port can only be opened by one process. Close nRF Connect Power Profiler before using the MCP server. If the port is locked, check with `lsof /dev/ttyACMx`.
- In ppps mode, `ppk2_profile` cuts USB VBUS as its first step. Call `ppk2_usb_power_on` before each flash.
- In ppps mode, `ppk2_profile` refuses to measure when it can't confirm the cut. That happens when uhubctl missed a half of the hub, the port doesn't exist, or the kernel still reports the port powered. Don't work around it: report the error to the user. A capture whose output starts with `WARNING: USB power came back on` is not valid.
- Never call `uhubctl` with `-e` or `-S` on the DUT's hub, and don't use `-a flash`. `-e` switches one half only, so the power stays on. With `-S` the kernel resets the hub and powers the port again. `flash` leaves the port off.
