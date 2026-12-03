"""Ping every inventory target and read each device's OSPF neighbor table."""
import re

from ..drivers import DeviceError, open_session

_PING_RATE = re.compile(r"Success rate is\s+(\d+)\s+percent", re.I)
_OSPF_NEIGHBOR = re.compile(
    r"^\s*(\S+)\s+\d+\s+(\S+)\s+\S+\s+(\d+\.\d+\.\d+\.\d+)\s+(\S+)\s*$", re.M
)


def parse_ping(text):
    match = _PING_RATE.search(text)
    if not match:
        raise DeviceError("Could not read the ping success rate from the device response.")
    return int(match.group(1)) > 0


def parse_ospf_neighbors(text):
    return [
        {"neighbor_id": match.group(1), "state": match.group(2), "address": match.group(3),
         "interface": match.group(4)}
        for match in _OSPF_NEIGHBOR.finditer(text)
    ]


def collect_device(device, targets):
    pings = {}
    with open_session(device) as session:
        for target in targets:
            if target["name"] == device["name"]:
                continue
            address = target.get("loopback") or target["host"]
            output = session.run(f"ping {address} repeat 1 timeout 1")
            pings[target["name"]] = {"address": address, "reachable": parse_ping(output)}
        neighbors = parse_ospf_neighbors(session.run("show ip ospf neighbor"))
    passed = sum(result["reachable"] for result in pings.values())
    return {
        "device": device["name"], "pings": pings, "ospf_neighbors": neighbors,
        "message": f"{passed}/{len(pings)} target address(es) reachable; "
                   f"{len(neighbors)} OSPF neighbor(s)",
    }
