#!/usr/bin/env python3
"""
PPK2 MCP Server — Power profiling tools for Claude Code.

Wraps the ppk2-api-python library as an MCP server with tools for
connecting, profiling, comparing, and exporting power measurements.
"""

import csv
import time
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from ppk2_api.ppk2_api import PPK2_MP
from phase_detect import (
    SAMPLE_RATE,
    Phase,
    Thresholds,
    check_sleep_stable,
    detect_phases,
)
from usb_power import USBPowerControl, locate_dut
from config import Config, WorkingMode

mcp = FastMCP("mcp-ppk2")

# ── Session state ──────────────────────────────────────────────────────────

_ppk2: PPK2_MP | None = None
_usb: USBPowerControl | None = None
_thresholds: Thresholds = Thresholds()
_voltage_mV: int = 3700
_measurements: list[dict] = []  # history of profiling results
_config: Config = Config.load()


# ── Tools ──────────────────────────────────────────────────────────────────


@mcp.tool()
def ppk2_set_mode(
    mode: str,
    usb_hub: str = "",
    usb_port: int = 0,
    usb_device: str = "",
    usb_serial: str = "",
) -> str:
    """Set the working mode for flash/profile transitions. Persisted across sessions.

    Modes:
      manual — USB flashing, no per-port power switching. Agent must ask user
               to plug USB before flashing and unplug before profiling.
      ppps   — USB flashing with uhubctl per-port power switching. MCP controls
               VBUS automatically. Give usb_device (preferred), or usb_hub
               and usb_port.
      jtag   — JTAG/SWD flashing. Device powered by PPK2 during flash. MCP
               power-cycles DUT to restart before profiling. No USB involved.

    Args:
        mode: One of "manual", "ppps", "jtag".
        usb_hub: uhubctl hub location (e.g. "2-1"); for a USB 3 hub, either
            half's location. ppps mode, when usb_device is not given.
        usb_port: uhubctl port number for DUT USB. ppps mode, when usb_device
            is not given.
        usb_device: The DUT's USB VID:PID as lsusb shows it (e.g. "303a:1001").
            The DUT must be plugged in and powered over USB: the hub and port
            that power it are looked up from it and saved. Preferred over
            usb_hub/usb_port.
        usb_serial: The DUT's USB serial number, needed only when several
            connected devices share its VID:PID.
    """
    global _config, _usb

    try:
        wm = WorkingMode(mode)
    except ValueError:
        return f"Error: Invalid mode '{mode}'. Must be one of: manual, ppps, jtag."

    found = None
    if wm == WorkingMode.PPPS:
        if usb_device and (usb_hub or usb_port):
            return "Error: pass either usb_device or usb_hub and usb_port, not both."
        if not usb_device and (not usb_hub or usb_port <= 0):
            return (
                "Error: ppps mode requires usb_device (the DUT's VID:PID, with the DUT "
                "plugged in), or usb_hub and usb_port."
            )
        if usb_device:
            try:
                found = locate_dut(usb_device, usb_serial)
            except RuntimeError as e:
                return f"Error: {e} Mode not changed."
            usb_hub, usb_port = found.control.hub, found.control.port

    _config = Config(
        mode=wm,
        usb_hub=usb_hub,
        usb_port=usb_port,
        usb_device=found.device.vid_pid if found else "",
        usb_serial=usb_serial if found else "",
    )
    _config.save()

    # Set up USB control if ppps
    _usb = None
    usb_lines: list[str] = []
    if found is not None:
        _usb = found.control
        usb_lines = [f"Found the DUT at {found.device.describe()}."]
        usb_lines += _usb_report(found.control, found.warnings)
        if found.also_powered:
            usb_lines.append(
                "Also loses power with the DUT: "
                + "; ".join(d.describe() for d in found.also_powered)
            )
    elif wm == WorkingMode.PPPS:
        _usb, usb_lines = _setup_usb(usb_hub, usb_port)

    lines = [f"Working mode: {wm.value}"]
    if wm == WorkingMode.MANUAL:
        lines.append("You must ask the user to plug/unplug the USB cable at each flash/profile transition.")
    elif wm == WorkingMode.PPPS:
        lines.append(f"USB VBUS control via uhubctl: hub {usb_hub} port {usb_port}.")
        lines.extend(usb_lines)
    elif wm == WorkingMode.JTAG:
        lines.append("Device powered by PPK2. JTAG/SWD programmer must NOT supply power to DUT.")
    return "\n".join(lines)


@mcp.tool()
def ppk2_get_mode() -> str:
    """Return the current working mode and its configuration."""
    lines = [f"Working mode: {_config.mode.value}"]
    if _config.mode == WorkingMode.PPPS:
        lines.append(f"USB hub: {_config.usb_hub}, port: {_config.usb_port}")
        if _config.usb_device:
            serial = f", serial {_config.usb_serial}" if _config.usb_serial else ""
            lines.append(f"Found from the DUT {_config.usb_device}{serial} when the mode was set.")
        if _usb is not None and _usb.halves:
            lines.append(f"Switches together: {' + '.join(_usb.halves)}")
    return "\n".join(lines)


@mcp.tool()
def ppk2_connect(
    voltage_mV: int = 3700,
    burst_threshold_mA: float = 10.0,
    active_threshold_mA: float = 2.0,
    sleep_threshold_mA: float = 1.0,
    sleep_stable_ms: float = 500.0,
) -> str:
    """Connect to PPK2 and configure for source meter profiling.

    Call once per session. Sets voltage and thresholds.
    USB power control is configured via ppk2_set_mode (ppps mode).
    Subsequent calls reconnect with new settings.

    Args:
        voltage_mV: Source voltage in millivolts (800-5000). Default 3700.
        burst_threshold_mA: Current above this is RADIO_TX. Default 10.
        active_threshold_mA: Current above this is active (boot, RX). Default 2.
        sleep_threshold_mA: Current below this is sleep. Default 1.
        sleep_stable_ms: Sleep must be stable this long to end capture. Default 500.
    """
    global _ppk2, _usb, _thresholds, _voltage_mV, _measurements

    # Disconnect previous session if any
    if _ppk2 is not None:
        try:
            _ppk2.toggle_DUT_power("OFF")
            _ppk2.stop_measuring()
        except Exception:
            pass
        _ppk2 = None

    # Discover device
    devices = PPK2_MP.list_devices()
    if not devices:
        return "Error: No PPK2 device found. Check USB connection."
    if len(devices) > 1:
        return f"Error: Multiple PPK2 devices found: {devices}. Connect only one."

    port, serial_number = devices[0]

    # Connect
    _ppk2 = PPK2_MP(
        port,
        buffer_max_size_seconds=60,
        buffer_chunk_seconds=0.1,
        timeout=1,
        write_timeout=1,
        exclusive=True,
    )

    if not _ppk2.get_modifiers():
        _ppk2 = None
        return f"Error: Failed to read calibration data from PPK2 at {port}."

    _ppk2.use_source_meter()
    _ppk2.set_source_voltage(voltage_mV)
    _voltage_mV = voltage_mV

    # Configure thresholds
    _thresholds = Thresholds(
        burst_uA=burst_threshold_mA * 1000,
        active_uA=active_threshold_mA * 1000,
        sleep_uA=sleep_threshold_mA * 1000,
        sleep_stable_ms=sleep_stable_ms,
    )

    # Set up USB power control from persisted config (ppps mode)
    _usb = None
    usb_lines = ["not configured (mode: {})".format(_config.mode.value)]
    if _config.mode == WorkingMode.PPPS and _config.usb_hub and _config.usb_port > 0:
        _usb, usb_lines = _setup_usb(_config.usb_hub, _config.usb_port)
        usb_lines.insert(0, f"hub {_config.usb_hub} port {_config.usb_port}")

    # Reset measurement history
    _measurements = []

    time.sleep(0.5)  # let device settle

    return "\n".join([
        f"Connected to PPK2 (serial: {serial_number}) at {port}",
        f"Mode: source meter @ {voltage_mV}mV",
        f"Working mode: {_config.mode.value}",
        f"Thresholds: burst={burst_threshold_mA}mA, active={active_threshold_mA}mA, sleep={sleep_threshold_mA}mA",
        f"USB power control: {usb_lines[0]}",
        *usb_lines[1:],
        "Ready to profile.",
    ])


@mcp.tool()
def ppk2_profile(
    max_duration_seconds: float = 30.0,
    label: str = "",
    usb_disconnected: bool = False,
) -> str:
    """Run a full power profile capture with automatic phase detection.

    Behavior depends on the working mode set via ppk2_set_mode:
      manual — Requires usb_disconnected=True as confirmation that the user
               has physically unplugged the USB cable from the DUT.
      ppps   — Automatically cuts USB VBUS via uhubctl before profiling.
      jtag   — Power-cycles DUT via PPK2. No USB involved.

    Sequence: isolate DUT from USB (mode-dependent) -> power OFF DUT ->
    start measuring -> power ON DUT -> capture until sleep detected ->
    power OFF -> stop measuring -> analyze phases.

    Args:
        max_duration_seconds: Safety timeout if sleep is never reached. Default 30.
        label: Optional label for this measurement (e.g. firmware version).
        usb_disconnected: Manual mode only — set True to confirm USB is unplugged.
    """
    if _ppk2 is None:
        return "Error: Not connected. Call ppk2_connect first."

    # Mode-specific pre-profile checks
    if _config.mode == WorkingMode.MANUAL and not usb_disconnected:
        return (
            "ACTION REQUIRED: Ask the user to physically unplug the USB cable "
            "from the DUT, then call ppk2_profile again with usb_disconnected=True."
        )

    # Without a working USB switch the DUT stays on USB power, and the capture
    # would read near zero instead of failing.
    usb = None
    if _config.mode == WorkingMode.PPPS:
        if _usb is None:
            return (
                "Error: ppps mode, but USB power control is not set up. "
                "Call ppk2_set_mode with usb_hub and usb_port."
            )
        usb = _usb

    # Ensure device is fully powered down before profiling:
    # 1. Cut PPK2 DUT power
    # 2. Cut USB VBUS (ppps mode only)
    # 3. Wait for capacitors to drain
    # 4. Start measuring, then power ON for a clean cold boot
    _ppk2.toggle_DUT_power("OFF")

    if usb is not None:
        try:
            usb.power_off()
        except RuntimeError as e:
            return f"Error: could not confirm USB power is cut, not profiling. {e}"

    time.sleep(1.0)  # let all power paths drain fully

    # The kernel can power a port again behind uhubctl's back (it resets a hub
    # whose port went off without its asking), so look again before measuring.
    if usb is not None and usb.is_off() is False:
        return (
            f"Error: USB power came back on at hub {usb.hub} port {usb.port} "
            "before measuring started, not profiling."
        )

    # Collect samples
    all_samples: list[float] = []

    _ppk2.start_measuring()
    time.sleep(0.05)  # brief delay to establish baseline noise floor
    _ppk2.toggle_DUT_power("ON")

    start_time = time.time()
    try:
        while True:
            elapsed = time.time() - start_time
            if elapsed >= max_duration_seconds:
                break

            data = _ppk2.get_data()
            if data:
                samples, _ = _ppk2.get_samples(data)
                all_samples.extend(samples)

                # Check for stable sleep after at least 1 second of data
                if len(all_samples) > SAMPLE_RATE and check_sleep_stable(all_samples, _thresholds):
                    break

            time.sleep(0.01)
    finally:
        _ppk2.toggle_DUT_power("OFF")
        time.sleep(0.1)
        _ppk2.stop_measuring()

    usb_repowered = usb is not None and usb.is_off() is False

    if not all_samples:
        return "Error: No samples captured. Check device connection."

    # Phase detection
    phases = detect_phases(all_samples, _thresholds)

    # Store measurement
    capture_duration = len(all_samples) / SAMPLE_RATE
    measurement = {
        "label": label,
        "samples_uA": all_samples,
        "phases": phases,
        "total_samples": len(all_samples),
        "duration_s": capture_duration,
        "voltage_mV": _voltage_mV,
        "timestamp": time.time(),
        "usb_repowered": usb_repowered,
    }
    _measurements.append(measurement)

    # Format output
    lines = []
    if usb_repowered:
        lines.append(
            f"WARNING: USB power came back on at hub {usb.hub} port {usb.port} during "
            "the capture. The DUT may have drawn current from USB, so these readings "
            "are not valid."
        )
    if label:
        lines.append(f"Profile: {label}")
    for i, phase in enumerate(phases, 1):
        lines.append(f"Phase {i}: {phase.format()}")
    lines.append(f"Total capture: {capture_duration:.2f}s, {len(all_samples)} samples")

    timed_out = (time.time() - start_time) >= max_duration_seconds
    if timed_out:
        lines.append(f"(timeout reached — sleep baseline not detected)")

    return "\n".join(lines)


@mcp.tool()
def ppk2_compare(against: int = -1) -> str:
    """Compare the last measurement against a previous one in the session.

    Args:
        against: Index of measurement to compare against. -1 = previous measurement.
                 0 = first measurement, 1 = second, etc.
    """
    if len(_measurements) < 2:
        return "Error: Need at least 2 measurements to compare."

    current = _measurements[-1]

    # Resolve "against" index
    if against == -1:
        against = len(_measurements) - 2
    if against < 0 or against >= len(_measurements) - 1:
        return f"Error: Invalid index {against}. Valid range: 0 to {len(_measurements) - 2}."

    baseline = _measurements[against]

    lines = []
    cur_label = current["label"] or f"#{len(_measurements) - 1}"
    base_label = baseline["label"] or f"#{against}"
    lines.append(f"Comparing {cur_label} vs {base_label}:")
    lines.append("")

    cur_phases = current["phases"]
    base_phases = baseline["phases"]

    # Match phases by name and order — compare common phases
    cur_by_name: dict[str, list[Phase]] = {}
    base_by_name: dict[str, list[Phase]] = {}
    for p in cur_phases:
        cur_by_name.setdefault(p.name, []).append(p)
    for p in base_phases:
        base_by_name.setdefault(p.name, []).append(p)

    all_names = list(dict.fromkeys(
        [p.name for p in base_phases] + [p.name for p in cur_phases]
    ))

    for name in all_names:
        cur_list = cur_by_name.get(name, [])
        base_list = base_by_name.get(name, [])

        pairs = max(len(cur_list), len(base_list))
        for i in range(pairs):
            cur_p = cur_list[i] if i < len(cur_list) else None
            base_p = base_list[i] if i < len(base_list) else None

            if cur_p and base_p:
                dur_delta = _pct_change(base_p.duration_s, cur_p.duration_s)
                avg_delta = _pct_change(base_p.avg_uA, cur_p.avg_uA)
                cur_avg = _fmt_current(cur_p.avg_uA)
                base_avg = _fmt_current(base_p.avg_uA)
                lines.append(
                    f"{name:12s}  {base_p.duration_s:.2f}s -> {cur_p.duration_s:.2f}s ({dur_delta}),  "
                    f"{base_avg} -> {cur_avg} ({avg_delta})"
                )
            elif cur_p and not base_p:
                lines.append(f"{name:12s}  (new) {cur_p.duration_s:.2f}s @ {_fmt_current(cur_p.avg_uA)}")
            else:
                lines.append(f"{name:12s}  (removed)")

    return "\n".join(lines)


@mcp.tool()
def ppk2_export(filename: str, measurement: int = -1) -> str:
    """Export measurement data to CSV.

    Args:
        filename: Output file path.
        measurement: Which measurement to export. -1 = last.
    """
    if not _measurements:
        return "Error: No measurements to export."

    try:
        m = _measurements[measurement]
    except IndexError:
        return f"Error: Invalid measurement index {measurement}."

    samples = m["samples_uA"]
    phases = m["phases"]

    # Build phase label for each sample (at downsampled resolution, map back)
    phase_labels = [""] * len(samples)
    ds_factor = 100  # matches DOWNSAMPLE_FACTOR
    for phase in phases:
        start_raw = phase.start_idx * ds_factor
        end_raw = min(phase.end_idx * ds_factor, len(samples))
        for j in range(start_raw, end_raw):
            phase_labels[j] = phase.name

    path = Path(filename).expanduser().resolve()
    with open(path, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["timestamp_us", "current_uA", "phase"])
        for i, (sample, label) in enumerate(zip(samples, phase_labels)):
            timestamp_us = i * 10  # 100kHz = 10us per sample
            writer.writerow([timestamp_us, f"{sample:.2f}", label])

    label = m["label"] or f"measurement #{measurement}"
    return f"Exported {len(samples)} samples to {path} ({label})"


@mcp.tool()
def ppk2_usb_power_on() -> str:
    """Turn on USB VBUS power for the DUT port.

    Only applicable in ppps mode. In manual mode, ask the user to plug in the
    USB cable instead. In jtag mode, USB is not used.
    """
    if _config.mode == WorkingMode.MANUAL:
        return "Manual mode: ask the user to plug in the USB cable to the DUT."
    if _config.mode == WorkingMode.JTAG:
        return "JTAG mode: USB is not used. The device is powered via PPK2."
    if _usb is None:
        return "Error: USB power control not configured. Call ppk2_set_mode with usb_hub and usb_port."
    try:
        output = _usb.power_on()
        return f"USB VBUS power ON.\n{output}"
    except RuntimeError as e:
        return f"Error: {e}"


@mcp.tool()
def ppk2_disconnect() -> str:
    """Disconnect from PPK2. Powers off DUT, stops measurement, closes serial."""
    global _ppk2, _usb
    if _ppk2 is None:
        return "Not connected."

    try:
        _ppk2.toggle_DUT_power("OFF")
        _ppk2.stop_measuring()
    except Exception:
        pass

    _ppk2 = None
    _usb = None
    return f"Disconnected. {len(_measurements)} measurements in session history."


# ── Helpers ────────────────────────────────────────────────────────────────


def _setup_usb(hub: str, port: int) -> tuple[USBPowerControl | None, list[str]]:
    """Create the uhubctl wrapper and check the hub. Returns it with lines to report."""
    try:
        usb = USBPowerControl(hub, port)
    except RuntimeError as e:
        return None, [f"USB power control unavailable: {e}"]
    try:
        warnings = usb.probe()
    except RuntimeError as e:
        # Keep the wrapper: the hub may only be unplugged right now, and every
        # switch checks the hub again first. Profiling refuses until it passes.
        return usb, [
            f"Hub check failed: {e}",
            "ppk2_profile will refuse to run until the hub check passes.",
        ]
    return usb, _usb_report(usb, warnings)


def _usb_report(usb: USBPowerControl, warnings: list[str]) -> list[str]:
    lines = [f"Switches together: {' + '.join(usb.halves)}"]
    lines += [f"Warning: {w}" for w in warnings]
    return lines


def _pct_change(old: float, new: float) -> str:
    if old == 0:
        return "n/a"
    pct = ((new - old) / old) * 100
    if abs(pct) < 0.5:
        return "="
    return f"{pct:+.1f}%"


def _fmt_current(uA: float) -> str:
    if uA >= 1000:
        return f"{uA / 1000:.2f}mA"
    return f"{uA:.0f}uA"


# ── Entry point ────────────────────────────────────────────────────────────

if __name__ == "__main__":
    mcp.run()
