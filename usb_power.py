"""
USB VBUS power control via uhubctl.

Switches per-port power on USB hubs that support per-port power switching (ppps).
"""

import shutil
import subprocess


class USBPowerControl:
    def __init__(self, hub: str, port: int):
        """
        hub: uhubctl hub location (e.g. "2-1")
        port: port number on that hub
        """
        self.hub = hub
        self.port = port
        self._uhubctl = shutil.which("uhubctl")
        if not self._uhubctl:
            raise RuntimeError("uhubctl not found in PATH")

    def power_on(self) -> str:
        return self._run("on")

    def power_off(self) -> str:
        return self._run("off")

    def _run(self, action: str) -> str:
        result = subprocess.run(
            [self._uhubctl, "-l", self.hub, "-p", str(self.port), "-a", action],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"uhubctl failed (exit {result.returncode}): {result.stderr.strip()}"
            )
        return result.stdout.strip()
