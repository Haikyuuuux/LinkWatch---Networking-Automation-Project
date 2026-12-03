"""Change templates: validated parameters + per-device Jinja rendering + verification."""
import ipaddress
import re

from jinja2 import StrictUndefined
from jinja2.sandbox import SandboxedEnvironment

from ..config import Config
from ..drivers import DeviceError, open_session

_env = SandboxedEnvironment(undefined=StrictUndefined, trim_blocks=True, lstrip_blocks=True)
_TEXT = re.compile(r"[A-Za-z0-9 .,:;!_()\-]{1,120}")


class ChangeError(Exception):
    pass


def _ipv4(v):
    try:
        return str(ipaddress.IPv4Address(str(v).strip()))
    except ValueError:
        raise ChangeError("Enter a valid IPv4 address.")


def _text(v):
    v = str(v or "").strip()
    if not _TEXT.fullmatch(v):
        raise ChangeError("Text may use letters, numbers, spaces and . , : ; ! _ ( ) - only (max 120).")
    return v


def _size(v):
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise ChangeError("Enter a whole number.")
    if not 4096 <= n <= 1048576:
        raise ChangeError("Buffer size must be between 4096 and 1048576.")
    return n


CHANGES = {
    "loopback": {
        "title": "Create Loopback0 from inventory data",
        "about": "Each device gets its own address from the inventory: one template, per-device variables.",
        "params": [],
        "template": "interface Loopback0\ndescription Managed by NetPilot\nip address {{ device.loopback }} 255.255.255.255",
        "verify": lambda cfg, p, d: bool(d.get("loopback")) and re.search(
            rf"interface Loopback0\n(?: [^\n]*\n)*? ip address {re.escape(d['loopback'])} 255\.255\.255\.255", cfg) is not None,
    },
    "ntp": {
        "title": "Set the NTP server",
        "about": "Adds the same time source on every device.",
        "params": [{"name": "server", "label": "NTP server IP", "default": Config.POLICY_NTP_SERVER, "clean": _ipv4}],
        "template": "ntp server {{ p.server }}",
        "verify": lambda cfg, p, d: re.search(rf"^ntp server {re.escape(p['server'])}\s*$", cfg, re.M) is not None,
    },
    "banner": {
        "title": "Set the login banner",
        "about": "Pushes one legal warning to every device.",
        "params": [{"name": "text", "label": "Banner text", "default": Config.POLICY_BANNER, "clean": _text}],
        "template": "banner motd #{{ p.text }}#",
        "verify": lambda cfg, p, d: re.search(r"^banner (motd|login) ", cfg, re.M) is not None,
    },
    "logging": {
        "title": "Resize the local log buffer",
        "about": "Changes how much log history each device keeps.",
        "params": [{"name": "size", "label": "Buffer size (bytes)", "default": "32768", "clean": _size}],
        "template": "logging buffered {{ p.size }}",
        "verify": lambda cfg, p, d: re.search(rf"^logging buffered {p['size']}\s*$", cfg, re.M) is not None,
    },
    "mgmt_description": {
        "title": "Label the management interface",
        "about": "Sets the description on GigabitEthernet0/0 of every device.",
        "params": [{"name": "text", "label": "Description", "default": "MGMT - managed by NetPilot", "clean": _text}],
        "template": "interface GigabitEthernet0/0\ndescription {{ p.text }}",
        "verify": lambda cfg, p, d: f" description {p['text']}" in cfg,
    },
}


def catalog():
    return [{"id": k, "title": c["title"], "about": c["about"],
             "params": [{"name": p["name"], "label": p["label"], "default": p["default"]} for p in c["params"]]}
            for k, c in CHANGES.items()]


def prepare(change_id, raw_params):
    if change_id not in CHANGES:
        raise ChangeError("Unknown change template.")
    raw_params = raw_params or {}
    params = {p["name"]: p["clean"](raw_params.get(p["name"], p["default"])) for p in CHANGES[change_id]["params"]}
    return params


def render(change_id, params, device):
    if change_id == "loopback" and not device.get("loopback"):
        raise ChangeError(f"{device['name']} has no 'loopback' value in the inventory.")
    text = _env.from_string(CHANGES[change_id]["template"]).render(p=params, device=device)
    return [line for line in text.splitlines() if line.strip()]


def _interface_state(config, name):
    lines = config.splitlines()
    start = next((i for i, line in enumerate(lines) if line.strip().lower() == f"interface {name}".lower()), None)
    if start is None:
        return {"exists": False, "description": None, "ip": None, "mask": None, "shutdown": False}
    block = []
    for line in lines[start + 1:]:
        if line == "!" or (line and not line[0].isspace()):
            break
        block.append(line.strip())
    address = next((re.fullmatch(r"ip address (\S+) (\S+)", line) for line in block
                   if line.startswith("ip address ")), None)
    description = next((line[len("description "):] for line in block if line.startswith("description ")), None)
    return {
        "exists": True, "description": description,
        "ip": address.group(1) if address else None, "mask": address.group(2) if address else None,
        "shutdown": "shutdown" in block,
    }


def _rollback_plan(change_id, params, before):
    if change_id == "loopback":
        old = _interface_state(before, "Loopback0")
        if not old["exists"]:
            commands = ["no interface Loopback0"]
        else:
            commands = ["interface Loopback0"]
            commands.append(f"description {old['description']}" if old["description"] is not None else "no description")
            commands.append(f"ip address {old['ip']} {old['mask']}" if old["ip"] else "no ip address")
            commands.append("shutdown" if old["shutdown"] else "no shutdown")
        return {"change": change_id, "commands": commands, "expected": old}
    if change_id == "ntp":
        present = re.search(rf"^ntp server {re.escape(params['server'])}\s*$", before, re.M) is not None
        return {"change": change_id, "commands": [] if present else [f"no ntp server {params['server']}"],
                "expected": present, "server": params["server"]}
    if change_id == "banner":
        old = re.findall(r"^banner motd .+$", before, re.M)
        if len(old) > 1:
            raise DeviceError("Cannot create a safe rollback: multiple MOTD banner lines were found.")
        if old and not re.fullmatch(r"banner motd (\^C|\S).*?\1\s*", old[0]):
            raise DeviceError("Cannot create a safe rollback: the existing MOTD banner is multiline or malformed.")
        return {"change": change_id, "commands": old or ["no banner motd"], "expected": old[0] if old else None}
    if change_id == "logging":
        old = re.findall(r"^logging buffered \d+\s*$", before, re.M)
        if len(old) > 1:
            raise DeviceError("Cannot create a safe rollback: multiple logging buffer lines were found.")
        return {"change": change_id, "commands": old or ["no logging buffered"], "expected": old[0] if old else None}
    if change_id == "mgmt_description":
        old = _interface_state(before, "GigabitEthernet0/0")
        commands = ["interface GigabitEthernet0/0",
                    f"description {old['description']}" if old["description"] is not None else "no description",
                    "exit"]
        return {"change": change_id, "commands": commands, "expected": old["description"]}
    raise ChangeError("This change template does not support rollback.")


def _rollback_matches(plan, config):
    change_id = plan["change"]
    expected = plan["expected"]
    if change_id == "loopback":
        actual = _interface_state(config, "Loopback0")
        return all(actual[key] == expected[key] for key in ("exists", "description", "ip", "mask", "shutdown"))
    if change_id == "ntp":
        present = re.search(rf"^ntp server {re.escape(plan['server'])}\s*$", config, re.M) is not None
        return present == expected
    if change_id == "banner":
        current = re.findall(r"^banner motd .+$", config, re.M)
        return current == ([expected] if expected else [])
    if change_id == "logging":
        current = re.findall(r"^logging buffered \d+\s*$", config, re.M)
        return current == ([expected] if expected else [])
    if change_id == "mgmt_description":
        return _interface_state(config, "GigabitEthernet0/0")["description"] == expected
    return False


def apply(device, change_id, params, on_rollback=None):
    lines = render(change_id, params, device)
    with open_session(device) as s:
        rollback = _rollback_plan(change_id, params, s.run("show running-config"))
        if on_rollback:
            on_rollback(rollback)
        out = s.config(lines)
        if re.search(r"%\s*Invalid input|Incomplete command|Command rejected", out, re.I):
            raise DeviceError("The device rejected a command: " + out.strip().splitlines()[-1][:80])
        s.save()
        verified = bool(CHANGES[change_id]["verify"](s.run("show running-config"), params, device))
    if not verified:
        raise DeviceError("Commands were sent but the read-back check did not find the change.")
    return {"commands": lines, "verified": True, "message": f"{len(lines)} line(s) applied and verified"}


def rollback_device(device, plan):
    with open_session(device) as s:
        if plan["commands"]:
            out = s.config(plan["commands"])
            if re.search(r"%\s*Invalid input|Incomplete command|Command rejected", out, re.I):
                raise DeviceError("The device rejected a rollback command: " + out.strip().splitlines()[-1][:80])
            s.save()
        restored = _rollback_matches(plan, s.run("show running-config"))
    if not restored:
        raise DeviceError("Rollback commands were sent but the previous setting was not restored.")
    return {"verified": True, "message": "previous setting restored and verified"}
