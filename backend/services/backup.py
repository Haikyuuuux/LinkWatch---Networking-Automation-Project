"""Configuration backups on disk and diffs between them."""
import difflib
import ipaddress
import re
from datetime import datetime, timezone

from ..config import Config
from ..drivers import DeviceError, open_session

_TS = re.compile(r"\d{8}T\d{9}Z")
_SKIP = re.compile(r"^(Building configuration|Current configuration|! Last configuration change|! NVRAM config)")
_CONTEXT = re.compile(r"^(?:interface\s+\S+|line\s+.+|router\s+.+|ip access-list\s+.+|route-map\s+.+)$", re.I)
_IP = r"(?:\d{1,3}\.){3}\d{1,3}"


def _ipv4(value):
    try:
        return str(ipaddress.IPv4Address(value))
    except ValueError as exc:
        raise BackupError("This backup contains an invalid IPv4 address.") from exc


class BackupError(Exception):
    pass


def _dir(name):
    return Config.BACKUP_DIR / name


def _backup_files(folder):
    return sorted(
        [*folder.glob("*.cfg"), *folder.glob("*.txt")],
        key=lambda path: path.stem,
    )


def clean(cfg):
    return "\n".join(l for l in cfg.splitlines() if not _SKIP.match(l)).strip() + "\n"


def backup_device(device):
    with open_session(device) as s:
        cfg = clean(s.run("show running-config"))
    return _save(device, cfg)


def _save(device, cfg):
    folder = _dir(device["name"])
    folder.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    ts = now.strftime("%Y%m%dT%H%M%S") + f"{now.microsecond // 1000:03d}Z"
    previous = _backup_files(folder)
    changed = not previous or previous[-1].read_text(encoding="utf-8") != cfg
    path = folder / f"{ts}.txt"
    path.write_text(cfg, encoding="utf-8")
    return {"timestamp": ts, "lines": len(cfg.splitlines()), "changed_since_last": changed,
            "filename": path.name,
            "message": "saved" + (" (config changed since last backup)" if previous and changed else
                                  " (first backup)" if not previous else " (no change since last backup)")}


def list_backups():
    out = {}
    if Config.BACKUP_DIR.exists():
        for folder in sorted(p for p in Config.BACKUP_DIR.iterdir() if p.is_dir()):
            files = sorted(_backup_files(folder), key=lambda path: path.stem, reverse=True)
            out[folder.name] = [{"timestamp": f.stem, "bytes": f.stat().st_size} for f in files]
    return out


def _read(device, ts):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", device or "") or not _TS.fullmatch(ts or ""):
        raise BackupError("Invalid device or backup id.")
    for extension in (".txt", ".cfg"):
        path = _dir(device) / f"{ts}{extension}"
        if path.is_file():
            return path.read_text(encoding="utf-8")
    raise BackupError("That backup does not exist.")


def read_backup(device, ts):
    return _read(device, ts)


def diff(device, a, b):
    """Unified diff of two backups, as typed lines for the UI."""
    old, new = _read(device, a).splitlines(), _read(device, b).splitlines()
    lines = []
    for line in difflib.unified_diff(old, new, f"{a}", f"{b}", lineterm="", n=2):
        if line.startswith(("---", "+++")):
            continue
        kind = "hunk" if line.startswith("@@") else "add" if line[0] == "+" else "del" if line[0] == "-" else "ctx"
        lines.append({"type": kind, "text": line if kind == "hunk" else line[1:]})
    return {"device": device, "a": a, "b": b, "changes": sum(l["type"] in ("add", "del") for l in lines), "lines": lines}


def _parse_config(config):
    globals_, sections, context = set(), {}, None
    for raw in clean(config).splitlines():
        line = raw.strip()
        if not line or line == "!" or line.lower() == "end":
            context = None
            continue
        if _CONTEXT.fullmatch(line):
            context = line.lower()
            sections.setdefault(context, {"header": line, "lines": set()})
        elif raw[:1].isspace() and context:
            sections[context]["lines"].add(line)
        else:
            context = None
            if not line.lower().startswith(("version ", "boot-start-marker", "boot-end-marker")):
                globals_.add(line)
    return globals_, sections


def _global_state(lines):
    singletons, ntp, routes, other = {}, set(), set(), set()
    patterns = (
        ("hostname", re.compile(r"hostname\s+\S+", re.I)),
        ("domain", re.compile(r"ip domain-name\s+\S+", re.I)),
        ("logging", re.compile(r"logging buffered\s+\d+", re.I)),
        ("banner", re.compile(r"banner motd\s+\S.*", re.I)),
        ("password_encryption", re.compile(r"(?:no )?service password-encryption", re.I)),
        ("http", re.compile(r"(?:no )?ip http server", re.I)),
        ("ssh", re.compile(r"(?:no )?ip ssh version 2", re.I)),
    )
    for line in lines:
        matched = False
        for key, pattern in patterns:
            if pattern.fullmatch(line):
                if key in singletons:
                    raise BackupError(f"Cannot safely restore a config with duplicate {key} settings.")
                singletons[key] = line
                matched = True
                break
        if matched:
            continue
        ntp_line = re.fullmatch(r"(no )?ntp server\s+(" + _IP + r")", line, re.I)
        if ntp_line:
            address = _ipv4(ntp_line.group(2))
            if ntp_line.group(1):
                ntp.discard(address)
            else:
                ntp.add(address)
            continue
        route_line = re.fullmatch(r"(no )?ip route\s+(" + _IP + r")\s+(" + _IP + r")\s+(" + _IP + r")", line, re.I)
        if route_line:
            route = " ".join(_ipv4(value) for value in route_line.groups()[1:])
            if route_line.group(1):
                routes.discard(route)
            else:
                routes.add(route)
            continue
        other.add(line)
    return singletons, ntp, routes, other


def _interface_state(lines):
    state = {"description": None, "address": None, "shutdown": False, "ospf_cost": None}
    other = set()
    for line in lines:
        if line.startswith("description "):
            state["description"] = line[len("description "):]
        elif line == "no description":
            state["description"] = None
        elif line == "no ip address":
            state["address"] = None
        elif match := re.fullmatch(r"ip address\s+(" + _IP + r")\s+(" + _IP + r")", line, re.I):
            state["address"] = tuple(_ipv4(value) for value in match.groups())
        elif match := re.fullmatch(r"ip ospf cost\s+(\d+)", line, re.I):
            state["ospf_cost"] = int(match.group(1))
        elif line == "no ip ospf cost":
            state["ospf_cost"] = None
        elif line == "shutdown":
            state["shutdown"] = True
        elif line == "no shutdown":
            state["shutdown"] = False
        else:
            other.add(line)
    return state, other


def _restore_plan(current, target, device):
    current_globals, current_sections = _parse_config(current)
    target_globals, target_sections = _parse_config(target)
    current_state = _global_state(current_globals)
    target_state = _global_state(target_globals)
    current_single, current_ntp, current_routes, current_other = current_state
    target_single, target_ntp, target_routes, target_other = target_state
    if current_other != target_other:
        raise BackupError("This backup changes settings LinkWatch cannot safely restore automatically.")

    commands = []
    defaults = {
        "domain": "no ip domain-name",
        "logging": "no logging buffered",
        "banner": "no banner motd",
        "password_encryption": "no service password-encryption",
        "http": "no ip http server",
        "ssh": "no ip ssh version 2",
    }
    for key in current_single.keys() | target_single.keys():
        if current_single.get(key) == target_single.get(key):
            continue
        wanted = target_single.get(key) or defaults.get(key)
        if wanted is None:
            raise BackupError(f"Cannot safely restore the {key} setting from this backup.")
        if key == "banner":
            banner = wanted[len("banner motd "):] if wanted.startswith("banner motd ") else ""
            if len(banner) < 2 or banner[0] != banner[-1]:
                raise BackupError("Multiline banners cannot be restored automatically.")
        commands.append(wanted)
    commands.extend(f"no ntp server {address}" for address in sorted(current_ntp - target_ntp))
    commands.extend(f"ntp server {address}" for address in sorted(target_ntp - current_ntp))
    commands.extend(f"no ip route {route}" for route in sorted(current_routes - target_routes))
    commands.extend(f"ip route {route}" for route in sorted(target_routes - current_routes))

    section_keys = current_sections.keys() | target_sections.keys()
    for key in sorted(section_keys):
        current_section = current_sections.get(key)
        target_section = target_sections.get(key)
        header = (target_section or current_section)["header"]
        if key.startswith("interface "):
            name = header.split(None, 1)[1]
            if current_section and not target_section:
                state, other = _interface_state(current_section["lines"])
                if not re.fullmatch(r"(?i)loopback\d+(?:/\d+)*", name) or other:
                    raise BackupError("This backup removes an interface that LinkWatch cannot safely restore.")
                if state["address"] and state["address"][0] == device["host"]:
                    raise BackupError("Restore would remove the management interface. Restore it from the device console.")
                commands.append(f"no interface {name}")
                continue
            if target_section and not current_section:
                target_state, target_other = _interface_state(target_section["lines"])
                if target_other:
                    raise BackupError("This backup creates an interface with unsupported settings.")
                if target_state["address"] and target_state["address"][0] == device["host"]:
                    raise BackupError("Restore would create or move the management interface. Restore it from the device console.")
                current_state_if = {"description": None, "address": None, "shutdown": False, "ospf_cost": None}
            else:
                current_state_if, current_other_if = _interface_state(current_section["lines"])
                target_state, target_other = _interface_state(target_section["lines"])
                if current_other_if != target_other:
                    raise BackupError("This backup changes unsupported interface settings.")
                is_management = any(
                    state["address"] and state["address"][0] == device["host"]
                    for state in (current_state_if, target_state)
                )
                if is_management and (
                    current_state_if["address"] != target_state["address"]
                    or current_state_if["shutdown"] != target_state["shutdown"]
                ):
                    raise BackupError("Restore would change the management interface. Restore it from the device console.")
            updates = []
            if current_state_if["description"] != target_state["description"]:
                updates.append(f"description {target_state['description']}" if target_state["description"] else "no description")
            if current_state_if["address"] != target_state["address"]:
                updates.append(
                    f"ip address {target_state['address'][0]} {target_state['address'][1]}"
                    if target_state["address"] else "no ip address"
                )
            if current_state_if["shutdown"] != target_state["shutdown"]:
                updates.append("shutdown" if target_state["shutdown"] else "no shutdown")
            if current_state_if["ospf_cost"] != target_state["ospf_cost"]:
                updates.append(
                    f"ip ospf cost {target_state['ospf_cost']}"
                    if target_state["ospf_cost"] is not None else "no ip ospf cost"
                )
            if updates:
                commands.extend([header, *updates, "exit"])
            elif target_section and not current_section:
                commands.extend([header, "exit"])
        elif key.startswith("line vty "):
            if not current_section or not target_section:
                raise BackupError("This backup adds or removes VTY lines that LinkWatch cannot safely restore.")
            def transport(lines):
                return next((line for line in lines if line.startswith("transport input ")), None)
            current_transport = transport(current_section["lines"])
            target_transport = transport(target_section["lines"])
            current_other_line = current_section["lines"] - ({current_transport} if current_transport else set())
            target_other_line = target_section["lines"] - ({target_transport} if target_transport else set())
            if current_other_line != target_other_line or not current_transport or not target_transport:
                raise BackupError("This backup changes unsupported VTY settings.")
            if not re.fullmatch(r"transport input (?:ssh|telnet|ssh telnet|telnet ssh)", target_transport, re.I):
                raise BackupError("This backup contains an unsupported VTY transport setting.")
            if current_transport != target_transport:
                commands.extend([header, target_transport, "exit"])
        elif current_section != target_section:
            raise BackupError("This backup changes configuration sections LinkWatch cannot safely restore.")

    return commands


def restore_device(device, timestamp):
    try:
        target = clean(read_backup(device["name"], timestamp))
    except BackupError as exc:
        raise DeviceError(str(exc)) from exc
    with open_session(device) as session:
        current = clean(session.run("show running-config"))
        try:
            commands = _restore_plan(current, target, device)
        except BackupError as exc:
            raise DeviceError(str(exc)) from exc
        if not commands:
            return {"timestamp": timestamp, "message": "device already matches this backup"}

        safety_backup = _save(device, current)
        output = session.config(commands)
        if re.search(r"(?im)^%.*(?:invalid|incomplete|ambiguous|error)", output or ""):
            raise DeviceError(
                f"Restore commands were rejected. The pre-restore configuration is saved as {safety_backup['timestamp']}."
            )
        session.save()
        restored = clean(session.run("show running-config"))
        if _parse_config(restored) != _parse_config(target):
            raise DeviceError(
                f"Restore verification did not match the saved snapshot. The pre-restore configuration is saved as "
                f"{safety_backup['timestamp']}."
            )
    return {
        "timestamp": timestamp,
        "safety_backup": safety_backup["timestamp"],
        "message": f"restored {timestamp}; pre-restore config saved as {safety_backup['timestamp']}",
    }
