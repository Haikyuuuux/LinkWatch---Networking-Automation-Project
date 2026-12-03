"""Device inventory (data/inventory.json)."""
import ipaddress
import json
import re

from ..config import Config

_NAME = re.compile(r"[A-Za-z0-9_-]{1,32}")


class InventoryError(Exception):
    pass


def load():
    try:
        raw = json.loads(Config.INVENTORY_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise InventoryError(f"Cannot read {Config.INVENTORY_FILE}: {exc}")
    devices, seen = [], set()
    for item in raw.get("devices", []):
        name = str(item.get("name", ""))
        if not _NAME.fullmatch(name) or name in seen:
            raise InventoryError(f"Invalid or duplicate device name: {name!r}")
        seen.add(name)
        try:
            host = str(ipaddress.IPv4Address(item.get("host", "")))
            loop = item.get("loopback")
            loop = str(ipaddress.IPv4Address(loop)) if loop else None
        except ValueError:
            raise InventoryError(f"Device {name}: host and loopback must be IPv4 addresses.")
        role = item.get("role", "router")
        if role not in ("router", "switch"):
            raise InventoryError(f"Device {name}: role must be router or switch.")
        devices.append({"name": name, "host": host, "role": role, "platform": "cisco_ios",
                        "credentials": str(item.get("credentials", "LAB")).upper(), "loopback": loop})
    if not devices:
        raise InventoryError("The inventory has no devices.")
    return {"lab": raw.get("lab", {}), "devices": devices}


def devices():
    return load()["devices"]


def pick(names=None):
    """Return the named devices (or all of them when names is empty)."""
    everything = devices()
    if not names:
        return everything
    by_name = {d["name"]: d for d in everything}
    unknown = [n for n in names if n not in by_name]
    if unknown:
        raise InventoryError(f"Unknown device(s): {', '.join(map(str, unknown))}")
    return [by_name[n] for n in names]
