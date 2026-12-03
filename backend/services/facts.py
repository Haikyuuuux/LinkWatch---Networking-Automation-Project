"""Collect facts from a device and build the topology from CDP neighbours."""
import re

from ..drivers import open_session
from ..store import lock, now_iso, state


def parse_version(text):
    ver = re.search(r"Version\s+([^,\s]+)", text)
    up = re.search(r"^\S+ uptime is (.+)$", text, re.M)
    model = re.search(r"^[Cc]isco\s+(\S+)\s+\(", text, re.M)
    return {"version": ver.group(1) if ver else "unknown", "uptime": up.group(1).strip() if up else "unknown",
            "model": model.group(1) if model else "unknown"}


def parse_interfaces(text):
    rows = []
    for line in text.splitlines():
        m = re.match(r"^(\S+)\s+(\S+)\s+\w+\s+\w+\s+(administratively down|up|down)\s+(up|down)\s*$", line)
        if m:
            rows.append({"name": m.group(1), "ip": None if m.group(2) == "unassigned" else m.group(2),
                         "status": m.group(3), "protocol": m.group(4)})
    return rows


def parse_cdp(text):
    out = []
    for block in text.split("-------------------------"):
        dev = re.search(r"Device ID:\s*(\S+)", block)
        ifs = re.search(r"Interface:\s*([^,\s]+),\s*Port ID \(outgoing port\):\s*(\S+)", block)
        if dev and ifs:
            ip = re.search(r"IP address:\s*(\d+\.\d+\.\d+\.\d+)", block)
            out.append({"device": dev.group(1).split(".")[0], "local_interface": ifs.group(1),
                        "remote_interface": ifs.group(2), "ip": ip.group(1) if ip else None})
    return out


def collect(device):
    with open_session(device) as s:
        version = s.run("show version")
        brief = s.run("show ip interface brief")
        cdp = s.run("show cdp neighbors detail")
    facts = {"name": device["name"], "reachable": True, "role": device["role"], "mgmt_ip": device["host"],
             **parse_version(version), "interfaces": parse_interfaces(brief), "neighbors": parse_cdp(cdp),
             "collected_at": now_iso()}
    with lock:
        state["facts"][device["name"]] = facts
    facts["message"] = f"{facts['model']} {facts['version']}, {len(facts['neighbors'])} neighbour(s)"
    return facts


def mark_unreachable(device, message):
    with lock:
        state["facts"][device["name"]] = {"name": device["name"], "reachable": False, "role": device["role"],
                                          "mgmt_ip": device["host"], "error": message, "interfaces": [],
                                          "neighbors": [], "collected_at": now_iso()}


def build_topology(devices):
    """Nodes + de-duplicated links from the CDP data in state['facts']."""
    with lock:
        facts = dict(state["facts"])
        previous = state["topology"]
    known = {d["name"]: d for d in devices}
    nodes, links, seen = {}, [], set()
    for name, d in known.items():
        f = facts.get(name)
        nodes[name] = {"id": name, "role": d["role"], "mgmt_ip": d["host"], "external": False,
                       "reachable": bool(f and f.get("reachable")), "known": f is not None,
                       "model": (f or {}).get("model"), "version": (f or {}).get("version")}
    def add_link(a, a_if, b, b_if):
        key = frozenset([(a, a_if), (b, b_if)])
        if key not in seen:
            seen.add(key)
            links.append({"a": a, "a_if": a_if, "b": b, "b_if": b_if})

    for name, f in facts.items():
        for n in f.get("neighbors", []):
            other = n["device"]
            if other not in nodes:
                nodes[other] = {"id": other, "role": "external", "mgmt_ip": n.get("ip"), "external": True,
                                "reachable": True, "known": True, "model": None, "version": None}
            add_link(name, n["local_interface"], other, n["remote_interface"])

    # CDP stops reporting a neighbor after an interface is shut, so retain a
    # previously observed edge while either endpoint still reports that interface down.
    if previous:
        interface_state = {
            name: {i["name"]: i for i in f.get("interfaces", [])}
            for name, f in facts.items() if f.get("reachable")
        }
        for old in previous.get("links", []):
            endpoints = ((old["a"], old["a_if"]), (old["b"], old["b_if"]))
            states = [interface_state.get(name, {}).get(ifname) for name, ifname in endpoints]
            if any(i and (i["status"] != "up" or i["protocol"] != "up") for i in states):
                for name, _ in endpoints:
                    if name not in nodes:
                        nodes[name] = {"id": name, "role": "external", "mgmt_ip": None, "external": True,
                                       "reachable": False, "known": False, "model": None, "version": None}
                add_link(old["a"], old["a_if"], old["b"], old["b_if"])

    interface_state = {
        name: {i["name"]: i for i in f.get("interfaces", [])}
        for name, f in facts.items() if f.get("reachable")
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
