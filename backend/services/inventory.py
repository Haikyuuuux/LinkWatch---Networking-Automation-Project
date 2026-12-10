"""Device inventory (data/inventory.json)."""
import ipaddress
import json
import re
import threading
from pathlib import Path

from ..config import Config

_NAME = re.compile(r"[A-Za-z0-9_-]{1,32}")
_LAB_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")


class InventoryError(Exception):
    pass


_lock = threading.RLock()


def _labs_dir():
    return Path(Config.INVENTORY_FILE).parent / "labs"


def _slugify_lab(name):
    slug = re.sub(r"[^a-z0-9]+", "-", str(name or "").strip().lower()).strip("-")[:48]
    if not slug or not _LAB_ID.fullmatch(slug):
        raise InventoryError("Lab name must contain letters or numbers.")
    return slug


def _atomic_write_to(path, raw):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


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


def _read_raw():
    try:
        raw = json.loads(Config.INVENTORY_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise InventoryError(f"Cannot read {Config.INVENTORY_FILE}: {exc}")
    if not isinstance(raw, dict):
        raise InventoryError(f"Invalid inventory format in {Config.INVENTORY_FILE}.")
    return raw


def _validate_payload(payload, current_name=None, default_credentials="LAB"):
    if not isinstance(payload, dict):
        raise InventoryError("Request body must be an object.")
    raw_name = payload["name"] if "name" in payload else current_name
    name = str(raw_name if raw_name is not None else "").strip()
    if not _NAME.fullmatch(name):
        raise InventoryError("Device name must be 1-32 letters, numbers, underscores, or hyphens.")
    raw_host = payload.get("host")
    host = str(raw_host if raw_host is not None else "").strip()
    try:
        host = str(ipaddress.IPv4Address(host))
    except (ipaddress.AddressValueError, ValueError):
        raise InventoryError("Management IP must be a valid IPv4 address.")
    raw_role = payload.get("role", "router")
    role = str(raw_role if raw_role is not None else "").strip().lower()
    if role not in ("router", "switch"):
        raise InventoryError("Type must be router or switch.")
    loopback = payload.get("loopback")
    if loopback in (None, ""):
        loopback = None
    else:
        try:
            loopback = str(ipaddress.IPv4Address(str(loopback).strip()))
        except (ipaddress.AddressValueError, ValueError):
            raise InventoryError("Loopback IP must be a valid IPv4 address.")
    raw_creds = payload.get("credentials")
    credentials = (str(raw_creds).strip().upper() if raw_creds is not None else "") or str(default_credentials or "LAB").upper()
    return {"name": name, "host": host, "role": role, "platform": "cisco_ios",
            "credentials": credentials, "loopback": loopback}


def _atomic_write(raw):
    _atomic_write_to(Config.INVENTORY_FILE, raw)
    lab_id = (raw.get("lab") or {}).get("id")
    if isinstance(lab_id, str) and _LAB_ID.fullmatch(lab_id):
        profile = _labs_dir() / f"{lab_id}.json"
        if profile.is_file():
            _atomic_write_to(profile, raw)


def create_device(payload):
    with _lock:
        raw = _read_raw()
        device = _validate_payload(payload)
        existing = raw.get("devices", [])
        if any(d["name"] == device["name"] for d in existing):
            raise InventoryError("Device name already exists.")
        if any(str(d["host"]) == device["host"] for d in existing):
            raise InventoryError("Management IP already exists.")
        existing.append(device)
        _atomic_write({"lab": raw.get("lab", {}), "devices": existing})
        return device


def update_device(current_name, payload):
    with _lock:
        raw = _read_raw()
        existing = raw.get("devices", [])
        index = next((i for i, d in enumerate(existing) if d["name"] == current_name), None)
        if index is None:
            raise InventoryError("Device not found.")
        previous = existing[index]
        merged_payload = dict(payload) if isinstance(payload, dict) else payload
        if isinstance(merged_payload, dict) and "loopback" not in merged_payload:
            merged_payload["loopback"] = previous.get("loopback")
        device = _validate_payload(merged_payload, current_name, previous.get("credentials", "LAB"))
        if any(d["name"] == device["name"] and d["name"] != current_name for d in existing):
            raise InventoryError("Device name already exists.")
        if any(str(d["host"]) == device["host"] and d["name"] != current_name for d in existing):
            raise InventoryError("Management IP already exists.")
        existing[index] = device
        _atomic_write({"lab": raw.get("lab", {}), "devices": existing})
        return {"previous_name": previous["name"], "device": device}


def delete_device(name):
    with _lock:
        raw = _read_raw()
        existing = raw.get("devices", [])
        if len(existing) <= 1:
            raise InventoryError("Cannot delete the only remaining device.")
        kept = [d for d in existing if d["name"] != name]
        if len(kept) == len(existing):
            raise InventoryError("Device not found.")
        _atomic_write({"lab": raw.get("lab", {}), "devices": kept})
        return {"name": name}


def list_labs():
    with _lock:
        current = _read_raw()
        current_lab = current.get("lab") or {}
        active_id = current_lab.get("id")
        labs = []
        folder = _labs_dir()
        if folder.is_dir():
            for path in sorted(folder.glob("*.json")):
                try:
                    doc = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if not isinstance(doc, dict) or not isinstance(doc.get("devices"), list):
                    continue
                meta = doc.get("lab") or {}
                lab_id = path.stem
                labs.append({
                    "id": lab_id,
                    "name": str(meta.get("name") or lab_id),
                    "device_count": len(doc.get("devices", [])),
                })
        if active_id and not any(item["id"] == active_id for item in labs):
            active_id = None
        return {
            "active": active_id,
            "current_name": str(current_lab.get("name") or "Active Lab"),
            "labs": labs,
        }


def switch_lab(lab_id):
    lab_id = str(lab_id or "").strip().lower()
    if not _LAB_ID.fullmatch(lab_id):
        raise InventoryError("Invalid lab identifier.")
    with _lock:
        profile = _labs_dir() / f"{lab_id}.json"
        if not profile.is_file():
            raise InventoryError(f"Lab profile '{lab_id}' was not found.")
        try:
            doc = json.loads(profile.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise InventoryError(f"Cannot read lab profile '{lab_id}': {exc}") from exc
        if not isinstance(doc, dict) or not doc.get("devices"):
            raise InventoryError(f"Lab profile '{lab_id}' has no devices.")
        meta = dict(doc.get("lab") or {})
        meta["id"] = lab_id
        meta.setdefault("name", lab_id)
        meta.setdefault("domain", "lab.local")
        validated = [_validate_payload(item) for item in doc["devices"]]
        merged = {"lab": meta, "devices": validated}
        _atomic_write_to(Config.INVENTORY_FILE, merged)
        _atomic_write_to(profile, merged)
        return merged


def create_lab(payload):
    if not isinstance(payload, dict):
        raise InventoryError("Request body must be an object.")
    name = str(payload.get("name") or "").strip()
    if not name or len(name) > 48:
        raise InventoryError("Lab name must be between 1 and 48 characters.")
    lab_id = _slugify_lab(name)
    device_payload = payload.get("device")
    if not isinstance(device_payload, dict):
        raise InventoryError("Provide at least one starting device for the new lab.")
    first_device = _validate_payload(device_payload)
    with _lock:
        profile = _labs_dir() / f"{lab_id}.json"
        if profile.exists():
            raise InventoryError(f"A lab named '{name}' already exists.")
        doc = {
            "lab": {"id": lab_id, "name": name, "domain": "lab.local"},
            "devices": [first_device],
        }
        _atomic_write_to(profile, doc)
        _atomic_write_to(Config.INVENTORY_FILE, doc)
        return doc
