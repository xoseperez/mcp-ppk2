"""
PPK2 MCP Server — Working mode configuration.

Persists the working mode (manual / ppps / jtag) to a local JSON file
so the agent can recall it across sessions.
"""

import json
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path

CONFIG_PATH = Path(__file__).parent / ".ppk2_config.json"


class WorkingMode(str, Enum):
    MANUAL = "manual"
    PPPS = "ppps"
    JTAG = "jtag"


@dataclass
class Config:
    mode: WorkingMode = WorkingMode.MANUAL
    # ppps-only settings
    usb_hub: str = ""
    usb_port: int = 0
    # The DUT that usb_hub/usb_port were found from, if any. Only reported;
    # the DUT is off the bus whenever its port is off, so it can't be looked
    # up again at switching time.
    usb_device: str = ""
    usb_serial: str = ""

    def save(self) -> None:
        data = {
            "mode": self.mode.value,
            "usb_hub": self.usb_hub,
            "usb_port": self.usb_port,
            "usb_device": self.usb_device,
            "usb_serial": self.usb_serial,
        }
        CONFIG_PATH.write_text(json.dumps(data, indent=2) + "\n")

    @classmethod
    def load(cls) -> "Config":
        if not CONFIG_PATH.exists():
            return cls()
        try:
            data = json.loads(CONFIG_PATH.read_text())
            return cls(
                mode=WorkingMode(data.get("mode", "manual")),
                usb_hub=data.get("usb_hub", ""),
                usb_port=data.get("usb_port", 0),
                usb_device=data.get("usb_device", ""),
                usb_serial=data.get("usb_serial", ""),
            )
        except (json.JSONDecodeError, ValueError):
            return cls()
