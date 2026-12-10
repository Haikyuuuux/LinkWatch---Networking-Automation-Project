"""Collect facts from a device and build the topology from CDP/LLDP neighbours."""
import re

from ..drivers import DeviceError, open_session
from ..store import lock, now_iso, state

_IFACE_EXPAND = (
    (re.compile(r"(?i)^(?:te|ten|tengigabitethernet)\s*(\d+(?:/\d+)*(?:\.\d+)?)$"), "TenGigabitEthernet"),
    (re.compile(r"(?i)^(?:gi|gig|gigabitethernet)\s*(\d+(?:/\d+)*(?:\.\d+)?)$"), "GigabitEthernet"),
    (re.compile(r"(?i)^(?:fa|fast|fastethernet)\s*(\d+(?:/\d+)*(?:\.\d+)?)$"), "FastEthernet"),
    (re.compile(r"(?i)^(?:et|eth|ethernet)\s*(\d+(?:/\d+)*(?:\.\d+)?)$"), "Ethernet"),
    (re.compile(r"(?i)^(?:se|ser|serial)\s*(\d+(?:/\d+)*(?:\.\d+)?)$"), "Serial"),
    (re.compile(r"(?i)^(?:lo|loop|loopback)\s*(\d+(?:/\d+)*)$"), "Loopback"),
    (re.compile(r"(?i)^(?:vl|vlan)\s*(\d+)$"), "Vlan"),
    (re.compile(r"(?i)^(?:po|port-channel)\s*(\d+(?:\.\d+)?)$"), "Port-channel"),
)


def normalize_interface_name(name):
    text = str(name or "").strip()
    for pattern, prefix in _IFACE_EXPAND:
        match = pattern.fullmatch(text)
        if match:
            return f"{prefix}{match.group(1)}"
    return text


def parse_version(text):
    ver = re.search(r"Version\s+([^,\s]+)", text)
    up = re.search(r"^(\S+) uptime is (.+)$", text, re.M)
    model = re.search(r"^[Cc]isco\s+(\S+)\s+\(", text, re.M)
    return {"version": ver.group(1) if ver else "unknown",
            "uptime": up.group(2).strip() if up else "unknown",
            "ios_hostname": up.group(1).strip() if up else None,
            "model": model.group(1) if model else "unknown"}


def parse_interfaces(text):
    rows = []
    for line in text.splitlines():
        m = re.match(r"^(\S+)\s+(\S+)\s+\w+\s+\w+\s+(administratively down|up|down)\s+(up|down)\s*$", line)
        if m:
            rows.append({"name": normalize_interface_name(m.group(1)),
                         "ip": None if m.group(2) == "unassigned" else m.group(2),
                         "status": m.group(3), "protocol": m.group(4)})
    return rows


def parse_cdp(text):
    out = []
    for block in (text or "").split("-------------------------"):
        dev = re.search(r"Device ID:\s*(\S+)", block)
        ifs = re.search(r"Interface:\s*([^,\s]+),\s*Port ID \(outgoing port\):\s*(\S+)", block)
        if dev and ifs:
            ip = re.search(r"IP address:\s*(\d+\.\d+\.\d+\.\d+)", block)
            out.append({"device": dev.group(1).split(".")[0],
                        "local_interface": normalize_interface_name(ifs.group(1)),
                        "remote_interface": normalize_interface_name(ifs.group(2)),
                        "ip": ip.group(1) if ip else None})
    return out


def parse_lldp(text):
    """Parse `show lldp neighbors detail` output as a fallback when CDP is disabled."""
    out = []
    for block in re.split(r"-{10,}", text or ""):
        local_if = re.search(r"Local Intf:\s*(\S+)", block)
        remote_if = re.search(r"Port id:\s*(\S+)", block)
        sys_name = re.search(r"System Name:\s*(\S+)", block)
        if local_if and remote_if and sys_name:
            ip = re.search(r"IP:\s*(\d+\.\d+\.\d+\.\d+)", block)
            out.append({
                "device": sys_name.group(1).split(".")[0],
                "local_interface": normalize_interface_name(local_if.group(1)),
                "remote_interface": normalize_interface_name(remote_if.group(1)),
                "ip": ip.group(1) if ip else None,
            })
    return out


def _management_interface(interfaces, mgmt_ip):
    if not mgmt_ip:
        return None
    return next((i["name"] for i in interfaces if i.get("ip") == mgmt_ip), None)


def collect(device):
    with open_session(device) as s:
        version = s.run("show version")
        brief = s.run("show ip interface brief")
        cdp = s.run("show cdp neighbors detail")
        interfaces = parse_interfaces(brief)
        mgmt_if = _management_interface(interfaces, device["host"])
        neighbors = parse_cdp(cdp)
        discovery_proto = "CDP"
        if not neighbors:
            try:
                lldp = s.run("show lldp neighbors detail")
            except DeviceError:
                lldp = ""
            if lldp and not re.search(r"%\s*(?:Invalid input|LLDP is not enabled)", lldp, re.I):
                lldp_neighbors = parse_lldp(lldp)
                if lldp_neighbors:
                    neighbors = lldp_neighbors
                    discovery_proto = "LLDP"
        if mgmt_if:
            neighbors = [n for n in neighbors if n["local_interface"] != mgmt_if]
    facts = {"name": device["name"], "reachable": True, "role": device["role"], "mgmt_ip": device["host"],
             "mgmt_interface": mgmt_if,
             **parse_version(version), "interfaces": interfaces, "neighbors": neighbors,
             "discovery_protocol": discovery_proto, "collected_at": now_iso()}
    with lock:
        state["facts"][device["name"]] = facts
    facts["message"] = f"{facts['model']} {facts['version']}, {len(facts['neighbors'])} neighbour(s) ({discovery_proto})"
    return facts


def mark_unreachable(device, message):
    with lock:
        state["facts"][device["name"]] = {"name": device["name"], "reachable": False, "role": device["role"],
                                          "mgmt_ip": device["host"], "error": message, "interfaces": [],
                                          "neighbors": [], "collected_at": now_iso()}


def build_topology(devices, fresh=False):
    """Nodes + de-duplicated links from the CDP/LLDP data in state['facts']."""
    with lock:
        facts = dict(state["facts"])
        previous = None if fresh else state["topology"]
    known = {d["name"]: d for d in devices}
    nodes, links, seen = {}, [], set()
    for name, d in known.items():
        f = facts.get(name)
        nodes[name] = {"id": name, "role": d["role"], "mgmt_ip": d["host"], "external": False,
                       "reachable": bool(f and f.get("reachable")), "known": f is not None,
                       "model": (f or {}).get("model"), "version": (f or {}).get("version")}

    mgmt_ifaces = {
        name: f.get("mgmt_interface") or _management_interface(f.get("interfaces", []), known[name]["host"])
        for name, f in facts.items() if name in known
    }
    alias_to_name = {}
    ip_to_name = {}
    for name, d in known.items():
        alias_to_name[name.lower()] = name
        ip_to_name[d["host"]] = name
        f = facts.get(name) or {}
        ios_host = f.get("ios_hostname")
        if ios_host:
            alias_to_name.setdefault(ios_host.split(".")[0].lower(), name)
        for iface in f.get("interfaces", []):
            if iface.get("ip"):
                ip_to_name.setdefault(iface["ip"], name)

    def resolve_neighbor(raw_device, raw_ip=None):
        short = str(raw_device or "").split(".")[0]
        if short in known:
            return short
        if short.lower() in alias_to_name:
            return alias_to_name[short.lower()]
        if raw_ip and raw_ip in ip_to_name:
            return ip_to_name[raw_ip]
        return short

    def is_mgmt_link(a, a_if, b, b_if):
        return (mgmt_ifaces.get(a) and a_if == mgmt_ifaces[a]) or (mgmt_ifaces.get(b) and b_if == mgmt_ifaces[b])

    def add_link(a, a_if, b, b_if):
        if is_mgmt_link(a, a_if, b, b_if):
            return
        key = frozenset([(a, a_if), (b, b_if)])
        if key not in seen:
            seen.add(key)
            links.append({"a": a, "a_if": a_if, "b": b, "b_if": b_if})

    for name, f in facts.items():
        if name not in known:
            continue
        for n in f.get("neighbors", []):
            other = resolve_neighbor(n["device"], n.get("ip"))
            if is_mgmt_link(name, n["local_interface"], other, n["remote_interface"]):
                continue
            if other not in nodes:
                nodes[other] = {"id": other, "role": "external", "mgmt_ip": n.get("ip"), "external": True,
                                "reachable": True, "known": True, "model": None, "version": None}
            add_link(name, n["local_interface"], other, n["remote_interface"])

    # CDP/LLDP stops reporting a neighbor after an interface is shut, so retain a
    # previously observed edge while either endpoint still reports that interface down.
    if previous:
        interface_state = {
            name: {i["name"]: i for i in f.get("interfaces", [])}
            for name, f in facts.items() if name in known and f.get("reachable")
        }
        for old in previous.get("links", []):
            if is_mgmt_link(old["a"], old["a_if"], old["b"], old["b_if"]):
                continue
            endpoints = ((old["a"], old["a_if"]), (old["b"], old["b_if"]))
            if not any(name in known for name, _ in endpoints):
                continue
            states = [interface_state.get(name, {}).get(ifname) for name, ifname in endpoints]
            if any(i and (i["status"] != "up" or i["protocol"] != "up") for i in states):
                for name, _ in endpoints:
                    if name not in nodes:
                        nodes[name] = {"id": name, "role": "external", "mgmt_ip": None, "external": True,
                                       "reachable": False, "known": False, "model": None, "version": None}
                add_link(old["a"], old["a_if"], old["b"], old["b_if"])

    interface_state = {
        name: {i["name"]: i for i in f.get("interfaces", [])}
        for name, f in facts.items() if name in known and f.get("reachable")
    }
    for link in links:
        a = interface_state.get(link["a"], {}).get(link["a_if"])
        b = interface_state.get(link["b"], {}).get(link["b_if"])
        if a and b:
            link["status"] = "up" if all(i["status"] == "up" and i["protocol"] == "up" for i in (a, b)) else "down"
        else:
            link["status"] = "unknown"
    topo = {"nodes": list(nodes.values()), "links": links, "built_at": now_iso()}
    with lock:
        state["topology"] = topo
    return topo
