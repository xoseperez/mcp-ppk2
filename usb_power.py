"""
USB VBUS power control via uhubctl.

Switches per-port power on USB hubs that support per-port power switching
(ppps), and checks that the port really lost power.

A USB 3 hub appears to the host as two hubs, a USB 2 one and a USB 3 one, and
every physical port appears on both. The port has a single 5 V switch, which
stays on while either half still has the port powered. uhubctl finds the
other half by itself (as long as it is not given -e), so one call with either
half's location switches both. If uhubctl can't find or open the other half,
it switches only one. The device then drops off the bus and looks unpowered,
while VBUS stays on and keeps feeding it. That would ruin a PPK2 measurement,
so every switch is checked.

The independent check is the kernel's per-port `disable` file (Linux 6.0+).
Reading it makes the kernel ask the hub for the port's real power state.
uhubctl also switches ports through that file when it can write it, and the
kernel then keeps the port off. When it can't, uhubctl sends raw hub requests
instead. The kernel then sees the port drop without having asked for it, and
may reset the hub, which powers the port again a few seconds later.
"""

import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

SYSFS_USB_DEVICES = Path("/sys/bus/usb/devices")

UHUBCTL_TIMEOUT_S = 10
SYSFS_SETTLE_S = 1.0  # how long to wait for the kernel to report the new state

_HUB_HEADER = re.compile(r"^(Current|New) status for hub (\S+) \[(.*)\]\s*$")
_PORT_LINE = re.compile(r"^\s+Port (\d+): ([0-9a-fA-F]{4})\b\s*(.*)$")
_USB_VERSION = re.compile(r"\bUSB (\d+\.\d+)\b")

# Port power bits in the hub port status word that uhubctl prints in hex.
_USB2_PORT_POWER = 0x0100
_USB3_PORT_POWER = 0x0200

# Kernel names of USB devices in sysfs: bus, then the port path ("7-1.3.1.3").
# Interfaces ("7-1.3.1.3:1.0") and root hubs ("usb7") don't match.
_SYSFS_DEVICE = re.compile(r"^\d+-\d+(?:\.\d+)*$")

# Nordic's PPK2. Cutting the port it hangs from would stop the measurement.
_PPK2_VID_PID = "1915:c00a"


class NoSwitchableHub(RuntimeError):
    """uhubctl has no hub it can switch at the given location."""


@dataclass
class HubPortState:
    """One hub's view of the port, as uhubctl last printed it."""

    hub: str  # uhubctl location, e.g. "8-1.3"
    usb_version: str  # from the hub header, e.g. "3.10"; "" if not printed
    status_hex: str | None = None  # e.g. "00a0"; None if no line for the port
    flags: str = ""  # uhubctl's decoding, e.g. "off" or "power highspeed ..."

    @property
    def is_usb3(self) -> bool:
        return self.usb_version.startswith("3")

    @property
    def powered(self) -> bool | None:
        if self.status_hex is None:
            return None
        if self.usb_version:
            bit = _USB3_PORT_POWER if self.is_usb3 else _USB2_PORT_POWER
            return bool(int(self.status_hex, 16) & bit)
        return self.flags.split()[:1] != ["off"]


def parse_uhubctl(output: str, port: int) -> list[HubPortState]:
    """Return the last state uhubctl printed for `port` on each hub, in order.

    uhubctl prints a "Current status" block per hub and, after an action, a
    "New status" block. The new block replaces the current one. A hub listed
    without a line for the port means the hub has no such port.
    """
    hubs: dict[str, HubPortState] = {}
    block: HubPortState | None = None
    for line in output.splitlines():
        header = _HUB_HEADER.match(line)
        if header:
            kind, location, description = header.groups()
            version = _USB_VERSION.search(description)
            block = hubs.setdefault(
                location, HubPortState(location, version[1] if version else "")
            )
            if kind == "New":
                block.status_hex, block.flags = None, ""
            continue
        port_line = _PORT_LINE.match(line)
        if port_line and block is not None and int(port_line[1]) == port:
            block.status_hex, block.flags = port_line[2], port_line[3]
    return list(hubs.values())


class USBPowerControl:
    def __init__(self, hub: str, port: int, sysfs: Path = SYSFS_USB_DEVICES):
        """
        hub: uhubctl hub location (e.g. "2-1"). For a USB 3 hub, either half.
        port: port number on that hub
        """
        self.hub = hub
        self.port = port
        self._sysfs = sysfs
        self._uhubctl = shutil.which("uhubctl")
        if not self._uhubctl:
            raise RuntimeError("uhubctl not found in PATH")
        # The hub locations uhubctl switches together for this port, as found
        # by probe(). Every later switch must cover all of them.
        self.halves: list[str] = []

    # ── Public API ─────────────────────────────────────────────────────────

    def probe(self) -> list[str]:
        """Check the hub and port, and find which hubs uhubctl switches together.

        Raises RuntimeError when the port can't be switched. Returns warnings
        about things that may stop the power from really going off.
        """
        output = self._run_uhubctl("-l", self.hub, "-p", str(self.port))
        states = parse_uhubctl(output, self.port)
        self._require_port(states)
        if len(states) == 1 and states[0].is_usb3:
            raise RuntimeError(
                f"uhubctl found only the USB 3 half of the hub at {self.hub}, "
                "not its USB 2 half. Switching one half leaves the port powered. "
                "Check that uhubctl can open both halves (a udev rule for each "
                "half's vendor ID)."
            )
        self.halves = [s.hub for s in states]

        warnings = []
        if len(states) == 1:
            warnings.append(
                f"uhubctl found a single hub at {self.hub} "
                f"(USB {states[0].usb_version or '?'}). That is right for a USB 2 "
                "hub. If this is a USB 3 hub, its USB 3 half is missing, and "
                "switching this half alone will not cut the power: check the "
                "port's power LED or a USB meter."
            )
        for hub in self.halves:
            disable = self._disable_file(hub)
            if not disable.exists():
                warnings.append(
                    f"{disable} does not exist, so the port's power state can't "
                    "be read back (needs Linux 6.0 or later)."
                )
            elif not os.access(disable, os.W_OK):
                warnings.append(
                    f"{disable} is not writable, so uhubctl has to send raw hub "
                    "requests, and the kernel may reset the hub and power the "
                    "port again. Add the udev rule from the README."
                )
        return warnings

    def power_on(self) -> str:
        return self._switch(on=True)

    def power_off(self) -> str:
        return self._switch(on=False)

    def is_off(self) -> bool | None:
        """Read the port's power state back from the kernel.

        True when every half reports the port unpowered, False when any half
        reports it powered, None when the kernel can't tell.
        """
        states = [self._kernel_powered(hub) for hub in self.halves]
        if any(s is True for s in states):
            return False
        if states and all(s is False for s in states):
            return True
        return None

    # ── Internals ──────────────────────────────────────────────────────────

    def _switch(self, on: bool) -> str:
        if not self.halves:
            self.probe()
        action = "on" if on else "off"
        output = self._run_uhubctl("-l", self.hub, "-p", str(self.port), "-a", action)
        states = parse_uhubctl(output, self.port)
        self._require_port(states)

        switched = {s.hub for s in states}
        missed = [hub for hub in self.halves if hub not in switched]
        if missed:
            raise RuntimeError(
                f"uhubctl did not switch {', '.join(missed)}, which belongs to "
                f"the same port, so port {self.port} may still be powered."
            )
        wrong = [s.hub for s in states if s.powered is not on]
        if wrong:
            raise RuntimeError(
                f"after 'uhubctl -a {action}', port {self.port} is not {action} "
                f"on {', '.join(wrong)}."
            )

        deadline = time.monotonic() + SYSFS_SETTLE_S
        while True:
            # None means the kernel can't tell (no `disable` file); only a
            # definite contrary answer counts as a failure.
            disagree = [h for h in self.halves if self._kernel_powered(h) is (not on)]
            if not disagree:
                return output.strip()
            if time.monotonic() >= deadline:
                state = "unpowered" if on else "still powered"
                raise RuntimeError(
                    f"the kernel reports port {self.port} {state} on "
                    f"{', '.join(disagree)} after 'uhubctl -a {action}'."
                )
            time.sleep(0.05)

    def _require_port(self, states: list[HubPortState]) -> None:
        if not states:
            raise NoSwitchableHub(f"uhubctl lists no switchable hub at {self.hub}.")
        # uhubctl exits 0 for a port the hub doesn't have and simply does
        # nothing, so a missing port line is the only sign of a wrong number.
        missing = [s.hub for s in states if s.status_hex is None]
        if missing:
            raise RuntimeError(f"hub {', '.join(missing)} has no port {self.port}.")

    def _disable_file(self, hub: str) -> Path:
        if "-" in hub:
            return self._sysfs / f"{hub}:1.0" / f"{hub}-port{self.port}" / "disable"
        # A root hub's location is just the bus number.
        return self._sysfs / f"usb{hub}" / f"{hub}-0:1.0" / f"usb{hub}-port{self.port}" / "disable"

    def _kernel_powered(self, hub: str) -> bool | None:
        try:
            value = self._disable_file(hub).read_text().strip()
        except OSError:
            return None
        return {"0": True, "1": False}.get(value)

    def _run_uhubctl(self, *args: str) -> str:
        try:
            result = subprocess.run(
                [self._uhubctl, *args],
                capture_output=True,
                text=True,
                timeout=UHUBCTL_TIMEOUT_S,
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError(
                f"uhubctl {' '.join(args)} did not finish within {UHUBCTL_TIMEOUT_S} s"
            ) from None
        if result.returncode != 0:
            detail = (result.stderr.strip() or result.stdout.strip()).replace("\n", " ")
            error = NoSwitchableHub if "No compatible devices" in detail else RuntimeError
            raise error(f"uhubctl failed (exit {result.returncode}): {detail}")
        return result.stdout


# ── Finding the DUT's port ─────────────────────────────────────────────────


@dataclass
class UsbDevice:
    name: str  # kernel name, e.g. "7-1.3.1.3"
    vid_pid: str  # "303a:1001"
    serial: str = ""
    manufacturer: str = ""
    product: str = ""

    def describe(self) -> str:
        words = [self.vid_pid, self.manufacturer, self.product]
        text = " ".join(w for w in words if w)
        if self.serial:
            text += f", serial {self.serial}"
        return f"{self.name} ({text})"

    @property
    def is_ppk2(self) -> bool:
        return self.vid_pid == _PPK2_VID_PID or "PPK2" in self.product


@dataclass
class DutLocation:
    device: UsbDevice
    control: USBPowerControl  # already probed
    warnings: list[str]
    also_powered: list[UsbDevice]  # other devices that lose power with the DUT


def list_usb_devices(sysfs: Path = SYSFS_USB_DEVICES) -> list[UsbDevice]:
    """Every USB device the kernel currently sees, from sysfs."""
    devices = []
    for entry in sorted(sysfs.iterdir(), key=lambda p: p.name):
        if not _SYSFS_DEVICE.match(entry.name):
            continue

        def attr(name: str) -> str:
            try:
                return (entry / name).read_text().strip()
            except OSError:
                return ""

        vid, pid = attr("idVendor"), attr("idProduct")
        if not vid or not pid:
            continue
        devices.append(UsbDevice(
            name=entry.name,
            vid_pid=f"{vid}:{pid}".lower(),
            serial=attr("serial"),
            manufacturer=attr("manufacturer"),
            product=attr("product"),
        ))
    return devices


def _upstream_ports(device: str) -> list[tuple[str, int]]:
    """The (hub location, port) pairs above a device, nearest first.

    "7-1.3.1.3" is on port 3 of hub "7-1.3.1", which is on port 1 of hub
    "7-1.3", and so on up to port 1 of root hub "7".
    """
    bus, path = device.split("-", 1)
    ports = path.split(".")
    pairs = []
    for depth in range(len(ports), 0, -1):
        hub = bus if depth == 1 else f"{bus}-{'.'.join(ports[:depth - 1])}"
        pairs.append((hub, int(ports[depth - 1])))
    return pairs


def _downstream(hub: str, port: int, devices: list[UsbDevice]) -> list[UsbDevice]:
    prefix = f"{hub}.{port}" if "-" in hub else f"{hub}-{port}"
    return [d for d in devices if d.name == prefix or d.name.startswith(prefix + ".")]


def locate_dut(
    vid_pid: str, serial: str = "", sysfs: Path = SYSFS_USB_DEVICES
) -> DutLocation:
    """Find the switchable hub port that powers the DUT.

    The DUT must be plugged in and powered over USB, so that the kernel sees
    it. Its sysfs name gives the port it is on. If that port's hub can't
    switch power (a dev board's own hub chip, a cheap hub in between), the
    hubs further up are tried, nearest first. Raises RuntimeError when the
    device can't be found or nothing above it can cut its power.
    """
    wanted = vid_pid.strip().lower()
    if not re.fullmatch(r"[0-9a-f]{4}:[0-9a-f]{4}", wanted):
        raise RuntimeError(f"usb_device must be a USB VID:PID such as '303a:1001', not '{vid_pid}'.")

    devices = list_usb_devices(sysfs)
    matches = [d for d in devices if d.vid_pid == wanted and (not serial or d.serial == serial)]
    if not matches:
        which = f"{wanted} with serial {serial}" if serial else wanted
        raise RuntimeError(
            f"no USB device {which} is connected. Plug the DUT in and make sure "
            "its USB port is powered, then try again."
        )
    if len(matches) > 1:
        raise RuntimeError(
            "several connected devices match: "
            + "; ".join(d.describe() for d in matches)
            + ". Pass usb_serial to pick one."
        )
    dut = matches[0]

    skipped = []
    last_error = ""
    for hub, port in _upstream_ports(dut.name):
        control = USBPowerControl(hub, port, sysfs=sysfs)
        try:
            warnings = control.probe()
        except NoSwitchableHub as e:
            skipped.append(hub)
            last_error = str(e)
            continue
        # The port loses power on every half of the hub, so look under all of them.
        powered = [d for half in control.halves for d in _downstream(half, port, devices)]
        ppk2 = [d for d in powered if d.is_ppk2]
        if ppk2:
            raise RuntimeError(
                f"the nearest switchable port above the DUT is hub {hub} port {port}, "
                f"but the PPK2 ({ppk2[0].describe()}) is behind it too, so cutting it "
                "would stop the measurement. Move the DUT or the PPK2 to another port."
            )
        if skipped:
            warnings.insert(0, (
                f"{', '.join(skipped)} can't switch power, so the DUT's power is cut "
                f"further up, at hub {hub} port {port}."
            ))
        return DutLocation(
            device=dut,
            control=control,
            warnings=warnings,
            also_powered=[d for d in powered if d.name != dut.name],
        )

    raise RuntimeError(
        f"no hub above {dut.describe()} can switch power ({last_error}). Plug the DUT "
        "into a hub with per-port power switching. If one is already there, check that "
        "uhubctl can access it (udev rule)."
    )
