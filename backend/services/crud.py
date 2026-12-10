"""Validated CRUD operations for the interactive terminal."""
import ipaddress
import re

from ..drivers import DeviceError, open_session

_INTERFACE = re.compile(
    r"(?i)(gigabitethernet|gi|fastethernet|fa|ethernet|eth|serial|se|"
    r"loopback|lo|vlan|vl|port-channel|po)\s*(\d+(?:/\d+)*)"
)
_PREFIXES = {
    "gigabitethernet": "GigabitEthernet", "gi": "GigabitEthernet",
    "fastethernet": "FastEthernet", "fa": "FastEthernet",
    "ethernet": "Ethernet", "eth": "Ethernet",
    "serial": "Serial", "se": "Serial",
    "loopback": "Loopback", "lo": "Loopback",
    "vlan": "Vlan", "vl": "Vlan",
    "port-channel": "Port-channel", "po": "Port-channel",
}
_IOS_ERROR = re.compile(r"%\s*Invalid input|Incomplete command|Command rejected", re.I)
_DESCRIPTION = re.compile(r"[A-Za-z0-9][A-Za-z0-9 .,:;!_()\-]{0,119}\Z")


class CrudError(ValueError):
    """A user-supplied CRUD value is invalid or unsafe for this operation."""


def normalize_interface(value):
    match = _INTERFACE.fullmatch(str(value or "").strip())
    if not match:
        raise CrudError("Enter a full or abbreviated IOS interface name, such as GigabitEthernet0/1.")
    prefix, number = match.groups()
    canonical = _PREFIXES[prefix.lower()]
    if canonical == "Loopback" and "/" in number:
        raise CrudError("A Loopback interface number cannot contain '/'.")
    return f"{canonical}{number}"


def normalize_loopback(number):
    text = str(number if number is not None else "").strip()
    if not re.fullmatch(r"\d{1,10}", text) or int(text) > 2147483647:
        raise CrudError("Loopback number must be between 0 and 2147483647.")
    return f"Loopback{int(text)}"


def normalize_ipv4(value, label="IPv4 address"):
    try:
        return str(ipaddress.IPv4Address(str(value).strip()))
    except ipaddress.AddressValueError:
        raise CrudError(f"Enter a valid {label}.")


def normalize_description(value):
    text = str(value or "").strip()
    if not _DESCRIPTION.fullmatch(text):
        raise CrudError("Description must be 1-120 letters, numbers, spaces, or . , : ; ! _ ( ) -.")
    return text


def normalize_route(destination, next_hop):
    try:
        network = ipaddress.IPv4Network(str(destination).strip(), strict=False)
    except (ipaddress.AddressValueError, ipaddress.NetmaskValueError):
        raise CrudError("Enter a valid IPv4 destination network in CIDR form, such as 203.0.113.0/24.")
    return {
        "network": str(network.network_address),
        "mask": str(network.netmask),
        "cidr": network.with_prefixlen,
        "next_hop": normalize_ipv4(next_hop, "next-hop address"),
    }


def normalize_ospf_pid(value="1"):
    text = str(value if value is not None else "1").strip()
    if not re.fullmatch(r"\d{1,5}", text) or not 1 <= int(text) <= 65535:
        raise CrudError("OSPF process ID must be between 1 and 65535.")
    return int(text)


def normalize_ospf_area(value="0"):
    text = str(value if value is not None else "0").strip()
    if not re.fullmatch(r"\d{1,10}", text) or int(text) > 4294967295:
        raise CrudError("OSPF area must be a whole number (for example 0).")
    return int(text)


def normalize_ospf_cost(value):
    text = str(value if value is not None else "").strip()
    if not re.fullmatch(r"\d{1,5}", text) or not 1 <= int(text) <= 65535:
        raise CrudError("OSPF interface cost must be between 1 and 65535.")
    return int(text)


def normalize_ospf_network(destination, area="0", pid="1"):
    try:
        network = ipaddress.IPv4Network(str(destination).strip(), strict=False)
    except (ipaddress.AddressValueError, ipaddress.NetmaskValueError):
        raise CrudError("Enter a valid IPv4 network in CIDR form, such as 10.0.12.0/30 or 1.1.1.1/32.")
    wildcard = str(ipaddress.IPv4Address(int(network.hostmask)))
    return {
        "pid": normalize_ospf_pid(pid),
        "network": str(network.network_address),
        "wildcard": wildcard,
        "cidr": network.with_prefixlen,
        "area": normalize_ospf_area(area),
    }


def normalize_vlan_id(value):
    text = str(value if value is not None else "").strip()
    if not re.fullmatch(r"\d{1,4}", text) or not 2 <= int(text) <= 4094 or 1002 <= int(text) <= 1005:
        raise CrudError("VLAN ID must be between 2 and 4094 (excluding reserved 1002-1005).")
    return int(text)


def normalize_vlan_name(value):
    text = str(value or "").strip()
    if not text:
        return None
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", text):
        raise CrudError("VLAN name must be 1-32 letters, numbers, underscores, or hyphens.")
    return text


def _check_command_output(output):
    if _IOS_ERROR.search(output or ""):
        raise DeviceError("The device rejected a command: " + output.strip().splitlines()[-1][:100])


def _check_show_output(output, command):
    if not output or output.lstrip().startswith("%"):
        raise DeviceError(f"The device did not return valid output for '{command}'.")
    return output


def _interface_block(config, name):
    match = re.search(rf"(?mi)^interface\s+{re.escape(name)}\s*$", config)
    if not match:
        return None
    lines = []
    for line in config[match.end():].splitlines():
        if line == "!" or (line and not line[0].isspace()):
            break
        lines.append(line.strip())
    return lines


def _ospf_block(config, pid=1):
    match = re.search(rf"(?mi)^router\s+ospf\s+{pid}\s*$", config)
    if not match:
        return None
    lines = []
    for line in config[match.end():].splitlines():
        if line == "!" or (line and not line[0].isspace()):
            break
        lines.append(line.strip())
    return lines


def _interface_names(output):
    names = set()
    for line in output.splitlines()[1:]:
        fields = line.split()
        if fields:
            try:
                names.add(normalize_interface(fields[0]))
            except CrudError:
                continue
    return names


def _find_interface(output, requested):
    name = normalize_interface(requested)
    if name not in _interface_names(output):
        raise CrudError(f"Interface {name} was not found on this device.")
    return name


def _static_route_lines(config):
    routes = []
    for line in config.splitlines():
        match = re.fullmatch(r"\s*ip route\s+(\S+)\s+(\S+)\s+(\S+)(.*)", line)
        if match:
            routes.append((match.group(1), match.group(2), match.group(3), match.group(4).strip()))
    return routes


def _route_configured(config, route):
    return any(
        destination == route["network"] and mask == route["mask"] and next_hop == route["next_hop"]
        for destination, mask, next_hop, _ in _static_route_lines(config)
    )


def _format_block(header, lines):
    if lines is None:
        return ""
    return "\n".join([header, *(f" {line}" for line in lines)])


def _apply_and_verify(session, lines, verify, message, summary=None):
    _check_command_output(session.config(lines))
    session.save()
    config = _check_show_output(session.run("show running-config"), "show running-config")
    if not verify(config):
        raise DeviceError("The change was saved, but the read-back check did not confirm it.")
    result = {"verified": True, "message": message}
    if summary:
        text = summary(config) if callable(summary) else str(summary)
        if text:
            result["output"] = text
    return result


def read_interfaces(device):
    with open_session(device) as session:
        output = _check_show_output(session.run("show ip interface brief"), "show ip interface brief")
    return {"verified": True, "message": "Interface status read", "output": output}


def read_routes(device):
    with open_session(device) as session:
        output = _check_show_output(session.run("show ip route"), "show ip route")
    return {"verified": True, "message": "Routing table read", "output": output}


def create_loopback(device, number=0):
    name = normalize_loopback(number)
    address = device.get("loopback")
    if not address:
        raise CrudError(f"{device['name']} has no loopback address in the inventory.")
    address = normalize_ipv4(address)
    lines = [
        f"interface {name}",
        "description Managed by NetPilot",
        f"ip address {address} 255.255.255.255",
        "no shutdown",
    ]
    with open_session(device) as session:
        before = _check_show_output(session.run("show running-config"), "show running-config")
        if _interface_block(before, name) is not None:
            raise CrudError(f"{name} already exists on {device['name']}; refusing to overwrite it.")

        def verify(config):
            block = _interface_block(config, name)
            return block is not None and f"ip address {address} 255.255.255.255" in block

        return _apply_and_verify(
            session,
            lines,
            verify,
            f"{name} created and verified",
            summary=lambda cfg: _format_block(f"interface {name}", _interface_block(cfg, name)),
        )


def create_static_route(device, destination, next_hop):
    route = normalize_route(destination, next_hop)
    with open_session(device) as session:
        before = _check_show_output(session.run("show running-config"), "show running-config")
        matching = [
            item for item in _static_route_lines(before)
            if item[0] == route["network"] and item[1] == route["mask"]
        ]
        if matching:
            raise CrudError(f"A static route for {route['cidr']} already exists on {device['name']}.")
        command = f"ip route {route['network']} {route['mask']} {route['next_hop']}"
        return _apply_and_verify(
            session,
            [command],
            lambda config: _route_configured(config, route),
            f"Static route {route['cidr']} via {route['next_hop']} created and verified",
            summary=f"Verified in running-config:\n{command}",
        )


def update_interface_description(device, interface, description):
    description = normalize_description(description)
    with open_session(device) as session:
        brief = _check_show_output(session.run("show ip interface brief"), "show ip interface brief")
        name = _find_interface(brief, interface)

        def verify(config):
            block = _interface_block(config, name)
            return block is not None and f"description {description}" in block

        result = _apply_and_verify(
            session,
            [f"interface {name}", f"description {description}"],
            verify,
            f"Description on {name} updated and verified",
            summary=lambda cfg: _format_block(f"interface {name}", _interface_block(cfg, name)),
        )
    return result


def update_interface_state(device, interface, is_up):
    if not isinstance(is_up, bool):
        raise CrudError("Interface state must be up or down.")
    with open_session(device) as session:
        brief = _check_show_output(session.run("show ip interface brief"), "show ip interface brief")
        name = _find_interface(brief, interface)
        for line in brief.splitlines()[1:]:
            fields = line.split()
            if len(fields) > 1 and normalize_interface(fields[0]) == name and fields[1] == device["host"]:
                raise CrudError(
                    f"{name} carries this device's management IP; refusing to risk disconnecting the CLI."
                )
        command = "no shutdown" if is_up else "shutdown"

        def verify(config):
            block = _interface_block(config, name)
            return block is not None and (("shutdown" not in block) if is_up else ("shutdown" in block))

        return _apply_and_verify(
            session,
            [f"interface {name}", command],
            verify,
            f"{name} administratively {'up' if is_up else 'down'} and verified",
            summary=lambda cfg: _format_block(f"interface {name}", _interface_block(cfg, name)),
        )


def delete_loopback(device, number):
    name = normalize_loopback(number)
    with open_session(device) as session:
        before = _check_show_output(session.run("show running-config"), "show running-config")
        if _interface_block(before, name) is None:
            raise CrudError(f"{name} does not exist on {device['name']}.")
        return _apply_and_verify(
            session,
            [f"no interface {name}"],
            lambda config: _interface_block(config, name) is None,
            f"{name} deleted and verified",
            summary=f"Verified via show running-config: interface {name} is absent.",
        )


def delete_static_route(device, destination, next_hop):
    route = normalize_route(destination, next_hop)
    with open_session(device) as session:
        before = _check_show_output(session.run("show running-config"), "show running-config")
        matches = [
            item for item in _static_route_lines(before)
            if item[0] == route["network"] and item[1] == route["mask"] and item[2] == route["next_hop"]
        ]
        if not matches:
            raise CrudError(f"Static route {route['cidr']} via {route['next_hop']} was not found.")
        if any(item[3] for item in matches):
            raise CrudError("This route has extra options; refusing to delete it with an incomplete command.")
        command = f"no ip route {route['network']} {route['mask']} {route['next_hop']}"
        return _apply_and_verify(
            session,
            [command],
            lambda config: not _route_configured(config, route),
            f"Static route {route['cidr']} via {route['next_hop']} deleted and verified",
            summary=f"Verified via show running-config: ip route {route['network']} {route['mask']} {route['next_hop']} is absent.",
        )


def read_ospf_neighbors(device):
    with open_session(device) as session:
        output = _check_show_output(session.run("show ip ospf neighbor"), "show ip ospf neighbor")
    return {"verified": True, "message": "OSPF neighbor table read", "output": output}


def read_ospf_interfaces(device):
    with open_session(device) as session:
        output = _check_show_output(session.run("show ip ospf interface brief"), "show ip ospf interface brief")
    return {"verified": True, "message": "OSPF interface summary read", "output": output}


def create_ospf_network(device, destination, area="0", pid="1"):
    entry = normalize_ospf_network(destination, area, pid)
    net_line = f"network {entry['network']} {entry['wildcard']} area {entry['area']}"
    with open_session(device) as session:
        before = _check_show_output(session.run("show running-config"), "show running-config")
        block = _ospf_block(before, entry["pid"]) or []
        if net_line in block:
            raise CrudError(f"OSPF network {entry['cidr']} area {entry['area']} is already configured on {device['name']}.")

        def verify(config):
            updated = _ospf_block(config, entry["pid"])
            return updated is not None and net_line in updated

        return _apply_and_verify(
            session,
            [f"router ospf {entry['pid']}", net_line, "exit"],
            verify,
            f"OSPF network {entry['cidr']} (area {entry['area']}) advertised and verified",
            summary=lambda cfg: _format_block(f"router ospf {entry['pid']}", _ospf_block(cfg, entry["pid"])),
        )


def update_ospf_cost(device, interface, cost):
    cost_val = normalize_ospf_cost(cost)
    with open_session(device) as session:
        brief = _check_show_output(session.run("show ip interface brief"), "show ip interface brief")
        name = _find_interface(brief, interface)

        def verify(config):
            block = _interface_block(config, name)
            return block is not None and f"ip ospf cost {cost_val}" in block

        return _apply_and_verify(
            session,
            [f"interface {name}", f"ip ospf cost {cost_val}", "exit"],
            verify,
            f"OSPF cost on {name} set to {cost_val} and verified",
            summary=lambda cfg: _format_block(f"interface {name}", _interface_block(cfg, name)),
        )


def update_ospf_passive(device, interface, passive=True, pid="1"):
    if not isinstance(passive, bool):
        raise CrudError("Passive state must be passive or active.")
    pid_val = normalize_ospf_pid(pid)
    with open_session(device) as session:
        brief = _check_show_output(session.run("show ip interface brief"), "show ip interface brief")
        name = _find_interface(brief, interface)
        cmd = f"passive-interface {name}" if passive else f"no passive-interface {name}"

        def verify(config):
            block = _ospf_block(config, pid_val)
            if block is None:
                return False
            present = f"passive-interface {name}" in block
            return present if passive else not present

        return _apply_and_verify(
            session,
            [f"router ospf {pid_val}", cmd, "exit"],
            verify,
            f"{name} OSPF {'passive' if passive else 'active'} in process {pid_val} and verified",
            summary=lambda cfg: _format_block(f"router ospf {pid_val}", _ospf_block(cfg, pid_val)),
        )


def update_ospf_router_id(device, router_id, pid="1"):
    rid = normalize_ipv4(router_id, "OSPF Router ID")
    pid_val = normalize_ospf_pid(pid)
    with open_session(device) as session:
        def verify(config):
            block = _ospf_block(config, pid_val)
            return block is not None and f"router-id {rid}" in block

        return _apply_and_verify(
            session,
            [f"router ospf {pid_val}", f"router-id {rid}", "exit"],
            verify,
            f"OSPF process {pid_val} Router ID set to {rid} and verified",
            summary=lambda cfg: _format_block(f"router ospf {pid_val}", _ospf_block(cfg, pid_val)),
        )


def delete_ospf_network(device, destination, area="0", pid="1"):
    entry = normalize_ospf_network(destination, area, pid)
    net_line = f"network {entry['network']} {entry['wildcard']} area {entry['area']}"
    with open_session(device) as session:
        before = _check_show_output(session.run("show running-config"), "show running-config")
        block = _ospf_block(before, entry["pid"])
        if block is None or net_line not in block:
            raise CrudError(f"OSPF network {entry['cidr']} area {entry['area']} was not found on {device['name']}.")

        def verify(config):
            updated = _ospf_block(config, entry["pid"])
            return updated is None or net_line not in updated

        return _apply_and_verify(
            session,
            [f"router ospf {entry['pid']}", f"no {net_line}", "exit"],
            verify,
            f"OSPF network {entry['cidr']} (area {entry['area']}) removed and verified",
            summary=lambda cfg: _format_block(f"router ospf {entry['pid']}", _ospf_block(cfg, entry["pid"]))
            or f"Verified via show running-config: {net_line} removed.",
        )


def _vlan_present(vlan_brief_output, vlan_id):
    return re.search(rf"(?m)^\s*{vlan_id}\s+\S+", vlan_brief_output or "") is not None


def read_vlans(device):
    with open_session(device) as session:
        output = _check_show_output(session.run("show vlan brief"), "show vlan brief")
    return {"verified": True, "message": "VLAN database read", "output": output}


def create_vlan(device, vlan_id, name=None):
    vid = normalize_vlan_id(vlan_id)
    vname = normalize_vlan_name(name)
    lines = [f"vlan {vid}"]
    if vname:
        lines.append(f"name {vname}")
    lines.append("exit")
    with open_session(device) as session:
        _check_command_output(session.config(lines))
        session.save()
        output = _check_show_output(session.run("show vlan brief"), "show vlan brief")
        if not _vlan_present(output, vid):
            raise DeviceError(f"VLAN {vid} was saved, but 'show vlan brief' did not confirm it.")
    matched = [line for line in output.splitlines() if re.match(rf"^\s*{vid}\s+", line)]
    return {
        "verified": True,
        "message": f"VLAN {vid}{f' ({vname})' if vname else ''} created and verified",
        "output": "\n".join(matched) if matched else output,
    }


def delete_vlan(device, vlan_id):
    vid = normalize_vlan_id(vlan_id)
    with open_session(device) as session:
        before = _check_show_output(session.run("show vlan brief"), "show vlan brief")
        if not _vlan_present(before, vid):
            raise CrudError(f"VLAN {vid} does not exist on {device['name']}.")
        _check_command_output(session.config([f"no vlan {vid}"]))
        session.save()
        after = _check_show_output(session.run("show vlan brief"), "show vlan brief")
        if _vlan_present(after, vid):
            raise DeviceError(f"Delete was saved, but VLAN {vid} still appears in 'show vlan brief'.")
    return {
        "verified": True,
        "message": f"VLAN {vid} deleted and verified",
        "output": f"Verified via show vlan brief: VLAN {vid} is absent.",
    }
