"""Ping every inventory target and read each device's active routing protocol status."""
import re

from ..drivers import DeviceError, open_session

_PING_RATE = re.compile(r"Success rate is\s+(\d+)\s+percent", re.I)
_OSPF_NEIGHBOR = re.compile(
    r"^\s*(\S+)\s+\d+\s+(\S+(?:\s+-)?)\s+\S+\s+(\d+\.\d+\.\d+\.\d+)\s+(\S+)\s*$", re.M
)
_EIGRP_NEIGHBOR = re.compile(
    r"^\s*\d+\s+(\d+\.\d+\.\d+\.\d+)\s+(\S+)\s+\d+\s+(\S+)\s+\d+\s+\d+\s+\d+\s+\d+\s*$", re.M
)
_BGP_NEIGHBOR = re.compile(
    r"^\s*(\d+\.\d+\.\d+\.\d+)\s+\d+\s+(\d+)\s+\d+\s+\d+\s+\d+\s+\d+\s+\d+\s+(\S+)\s+(\S+)\s*$", re.M
)
_RIP_ROUTE = re.compile(
    r"^\s*R\s+\S+.*?via\s+(\d+\.\d+\.\d+\.\d+)(?:,\s*\S+)?(?:,\s*(\S+))?", re.M
)
_ROUTING_PROTO = re.compile(r'Routing Protocol is\s+"([^"]+)"', re.I)
_IOS_ERROR = re.compile(r"%\s*(?:Invalid input|Incomplete command|Ambiguous command|Command rejected|BGP not active)", re.I)
_ROUTE_SUMMARY_ROW = re.compile(
    r"^\s*(connected|static|rip|internal|total|(?:ospf|eigrp|bgp|isis)(?:\s+\S+)?)\s+(\d+)\s+(\d+)(?:\s+\d+){2,3}\s*$",
    re.I | re.M,
)


def parse_ping(text):
    match = _PING_RATE.search(text)
    if not match:
        raise DeviceError("Could not read the ping success rate from the device response.")
    return int(match.group(1)) > 0


def parse_ospf_neighbors(text):
    return [
        {"neighbor_id": match.group(1), "state": " ".join(match.group(2).split()), "address": match.group(3),
         "interface": match.group(4)}
        for match in _OSPF_NEIGHBOR.finditer(text or "")
    ]


def parse_eigrp_neighbors(text):
    return [
        {
            "protocol": "EIGRP",
            "neighbor_id": match.group(1),
            "address": match.group(1),
            "interface": match.group(2),
            "state": f"UP ({match.group(3)})",
            "healthy": True,
        }
        for match in _EIGRP_NEIGHBOR.finditer(text or "")
    ]


def parse_bgp_neighbors(text):
    peers = []
    for match in _BGP_NEIGHBOR.finditer(text or ""):
        peer_ip, asn, uptime, state_pfx = match.groups()
        established = state_pfx.isdigit()
        peers.append({
            "protocol": "BGP",
            "neighbor_id": peer_ip,
            "address": peer_ip,
            "interface": f"AS {asn}",
            "state": f"Established ({state_pfx} pfx)" if established else state_pfx,
            "uptime": uptime,
            "healthy": established,
        })
    return peers


def parse_rip_neighbors(text):
    grouped = {}
    for match in _RIP_ROUTE.finditer(text or ""):
        next_hop, iface = match.group(1), match.group(2) or "-"
        key = (next_hop, iface)
        grouped[key] = grouped.get(key, 0) + 1
    return [
        {
            "protocol": "RIP",
            "neighbor_id": next_hop,
            "address": next_hop,
            "interface": iface,
            "state": f"ACTIVE ({count} route{'s' if count != 1 else ''})",
            "healthy": True,
        }
        for (next_hop, iface), count in sorted(grouped.items())
    ]


def parse_ip_protocols(text):
    """Return ordered unique routing protocols reported by `show ip protocols`."""
    found = []
    for match in _ROUTING_PROTO.finditer(text or ""):
        raw = match.group(1).strip().lower()
        for proto in ("ospf", "eigrp", "bgp", "rip", "isis"):
            if raw.startswith(proto) and proto not in found:
                found.append(proto)
    return found


def parse_route_summary(text):
    summary = {}
    for match in _ROUTE_SUMMARY_ROW.finditer(text or ""):
        proto = match.group(1).split()[0].lower()
        networks = int(match.group(2))
        subnets = int(match.group(3))
        summary[proto] = summary.get(proto, 0) + networks + subnets
    return summary


def _safe_run(session, command):
    try:
        output = session.run(command)
    except DeviceError:
        return ""
    if not output or _IOS_ERROR.search(output):
        return ""
    return output


def collect_device(device, targets):
    pings = {}
    with open_session(device) as session:
        for target in targets:
            if target["name"] == device["name"]:
                continue
            address = target.get("loopback") or target["host"]
            try:
                output = session.run(f"ping {address} repeat 1 timeout 1")
                reachable = parse_ping(output)
            except DeviceError:
                reachable = False
            pings[target["name"]] = {"address": address, "reachable": reachable}

        protocols_out = session.run("show ip protocols")
        protocols_supported = bool(protocols_out) and not _IOS_ERROR.search(protocols_out)
        protocols = parse_ip_protocols(protocols_out) if protocols_supported else []

        route_summary_out = _safe_run(session, "show ip route summary")
        route_summary = parse_route_summary(route_summary_out)

        ospf_neighbors = []
        routing_neighbors = []

        # Query OSPF if detected, or when show ip protocols is unsupported (e.g. simulator).
        if "ospf" in protocols or not protocols_supported:
            ospf_out = _safe_run(session, "show ip ospf neighbor")
            ospf_neighbors = parse_ospf_neighbors(ospf_out)
            if ospf_neighbors and "ospf" not in protocols:
                protocols.append("ospf")
            for n in ospf_neighbors:
                routing_neighbors.append({
                    "protocol": "OSPF",
                    "neighbor_id": n["neighbor_id"],
                    "address": n["address"],
                    "interface": n["interface"],
                    "state": n["state"],
                    "healthy": str(n["state"]).upper().startswith("FULL"),
                })

        if "eigrp" in protocols:
            routing_neighbors.extend(parse_eigrp_neighbors(_safe_run(session, "show ip eigrp neighbors")))

        if "bgp" in protocols:
            routing_neighbors.extend(parse_bgp_neighbors(_safe_run(session, "show ip bgp summary")))

        if "rip" in protocols:
            routing_neighbors.extend(parse_rip_neighbors(_safe_run(session, "show ip route rip")))

        if route_summary.get("static", 0) > 0 and "static" not in protocols:
            protocols.append("static")

    passed = sum(result["reachable"] for result in pings.values())
    if routing_neighbors:
        proto_counts = {}
        for item in routing_neighbors:
            proto_counts[item["protocol"]] = proto_counts.get(item["protocol"], 0) + 1
        routing_msg = ", ".join(f"{count} {proto} neighbor(s)" for proto, count in proto_counts.items())
    elif "static" in protocols:
        routing_msg = f"static routing ({route_summary.get('static', 0)} route(s))"
    elif protocols:
        routing_msg = f"{'/'.join(p.upper() for p in protocols)} configured (0 neighbors)"
    else:
        routing_msg = "connected / L2 only"

    return {
        "device": device["name"],
        "pings": pings,
        "ospf_neighbors": ospf_neighbors,
        "protocols": protocols,
        "routing_neighbors": routing_neighbors,
        "route_summary": route_summary,
        "message": f"{passed}/{len(pings)} target address(es) reachable; {routing_msg}",
    }
