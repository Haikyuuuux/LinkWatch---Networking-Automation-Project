"""SIMULATION driver: small Cisco-IOS-like devices held in memory.

Used when NETPILOT_MODE=simulation so the demo works without a lab. The web UI shows a
"Simulation" badge whenever this driver is active. The devices understand only the commands
NetPilot sends; anything else returns the usual IOS "% Invalid input" error.
"""
import ipaddress
import random
import re
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager

from ..config import Config
from . import DeviceError

# Default in-memory demo topology for offline simulation mode
LINKS = [
    ("R1", "GigabitEthernet0/1", "R2", "GigabitEthernet0/1"),
    ("R1", "GigabitEthernet0/2", "R3", "GigabitEthernet0/1"),
    ("R2", "GigabitEthernet0/2", "R3", "GigabitEthernet0/2"),
    ("R1", "GigabitEthernet0/3", "SW1", "GigabitEthernet0/1"),
]
R4_LINK = ("R2", "GigabitEthernet0/3", "R4", "GigabitEthernet0/1")
LINK_IPS = {
    ("R1", "GigabitEthernet0/1"): "10.0.12.1", ("R2", "GigabitEthernet0/1"): "10.0.12.2",
    ("R1", "GigabitEthernet0/2"): "10.0.13.1", ("R3", "GigabitEthernet0/1"): "10.0.13.2",
    ("R2", "GigabitEthernet0/2"): "10.0.23.1", ("R3", "GigabitEthernet0/2"): "10.0.23.2",
    ("R1", "GigabitEthernet0/3"): "10.0.14.1", ("SW1", "GigabitEthernet0/1"): "10.0.14.2",
}
R4_LINK_IPS = {
    ("R2", "GigabitEthernet0/3"): "10.0.24.1",
    ("R4", "GigabitEthernet0/1"): "10.0.24.2",
}
# A hardened baseline matching the starter configs. The drift action introduces temporary failures.
_BASELINE = dict(ssh_v2=True, vty="ssh", banner="Authorized access only. Activity is monitored.",
                 ntp=["192.168.56.1"], pw_enc=True, logging=32768, http=False)
PROFILES = {
    "R1": dict(_BASELINE),
    "R2": dict(_BASELINE),
    "R3": dict(_BASELINE),
    "SW1": dict(_BASELINE),
}
_registry = {}
_reg_lock = threading.Lock()


def _active_links():
    with _reg_lock:
        has_r4 = "R2" in _registry and "R4" in _registry
    return LINKS + ([R4_LINK] if has_r4 else [])


def _full_if(text):
    m = re.fullmatch(r"(?i)(g|gi|gig|gigabitethernet|lo|loop|loopback)\s*(\d+(?:/\d+)*)", text.strip())
    if not m:
        return None
    return ("GigabitEthernet" if m.group(1).lower().startswith("g") else "Loopback") + m.group(2)


class SimDevice:
    def __init__(self, name, host, role, loopback=None, with_r4=False):
        p = PROFILES.get(name, _BASELINE)
        self.name, self.host, self.role, self.loopback = name, host, role, loopback
        self.up, self.lock = True, threading.RLock()
        self.hostname, self.domain = name, "lab.local"
        self.ssh_v2, self.vty, self.banner = p["ssh_v2"], p["vty"], p["banner"]
        self.ntp, self.pw_enc, self.logging, self.http = list(p["ntp"]), p["pw_enc"], p["logging"], p["http"]
        self.booted = time.time() - random.randint(5400, 20000)
        self.ifaces = OrderedDict()
        self.static_routes = []
        default_net = ("10.0.0.0", "0.255.255.255", 0) if role == "router" else ("10.0.14.0", "0.0.0.3", 0)
        networks = [default_net] + ([(loopback, "0.0.0.0", 0)] if loopback else [])
        self.ospf = {1: {"router_id": loopback, "networks": networks, "passive": set()}}
        for i in range(4):
            self.ifaces[f"GigabitEthernet0/{i}"] = {"ip": None, "mask": None, "up": False, "desc": "", "ospf_cost": None}
        self.ifaces["GigabitEthernet0/0"].update(ip=host, mask="255.255.255.0", up=True, desc="MGMT")
        for (dev, ifname), ip in LINK_IPS.items():
            if dev == name:
                self.ifaces[ifname].update(ip=ip, mask="255.255.255.252", up=True, desc="link")
        if with_r4:
            for (dev, ifname), ip in R4_LINK_IPS.items():
                if dev == name:
                    self.ifaces[ifname].update(ip=ip, mask="255.255.255.252", up=True, desc="link")

    # ---- show commands
    def show_version(self):
        up = int(time.time() - self.booted)
        model = "IOSvL2" if self.role == "switch" else "IOSv"
        return (f"Cisco IOS Software, {model} Software (VIOS-ADVENTERPRISEK9-M), Version 15.9(3)M6, RELEASE SOFTWARE (fc1)\n"
                f"Technical Support: http://www.cisco.com/techsupport\n"
                f"ROM: Bootstrap program is {model}\n\n"
                f"{self.hostname} uptime is {up // 3600} hours, {(up % 3600) // 60} minutes\n"
                f"Cisco {model} (revision 1.0) with 984321K/62464K bytes of memory.\n"
                f"! NetPilot simulator: this is not a real device\n")

    def show_ip_int_brief(self):
        rows = ["Interface                  IP-Address      OK? Method Status                Protocol"]
        for name, i in self.ifaces.items():
            status = "up" if i["up"] else "administratively down"
            rows.append("%-26s %-15s YES %-6s %-21s %s" % (
                name, i["ip"] or "unassigned", "manual" if i["ip"] else "unset", status, "up" if i["up"] else "down"))
        return "\n".join(rows)

    def show_ip_route(self):
        rows = ["Codes: C - connected, L - local, S - static, O - OSPF"]
        rows.append("Gateway of last resort is not set")
        for destination, mask, next_hop in self.static_routes:
            network = ipaddress.IPv4Network(f"{destination}/{mask}", strict=False)
            rows.append(f"S    {network.with_prefixlen} [1/0] via {next_hop}")
        for name, interface in self.ifaces.items():
            if not interface["ip"] or not interface["up"]:
                continue
            connected = ipaddress.IPv4Interface(f"{interface['ip']}/{interface['mask']}").network
            rows.append(f"C    {connected.with_prefixlen} is directly connected, {name}")
            rows.append(f"L    {interface['ip']}/32 is directly connected, {name}")
        for prefix, metric, next_hop, out_if in _ospf_routes(self):
            rows.append(f"O    {prefix} [110/{metric}] via {next_hop}, {out_if}")
        return "\n".join(rows)

    def show_ip_ospf_int_brief(self):
        rows = ["Interface    PID   Area            IP Address/Mask    Cost  State Nbrs F/C"]
        if not self.ospf:
            return "\n".join(rows)
        adj_counts = {}
        for _, local_if, _, _ in _active_ospf_links(self):
            adj_counts[local_if] = adj_counts.get(local_if, 0) + 1
        for pid, cfg in sorted(self.ospf.items()):
            for ifname, iface in self.ifaces.items():
                area = _ospf_iface_area(cfg, iface)
                if area is None:
                    continue
                ip = iface["ip"] or "0.0.0.0"
                prefix = ipaddress.IPv4Network(f"0.0.0.0/{iface['mask']}").prefixlen if iface["mask"] else 0
                cost = iface.get("ospf_cost") or 1
                if not iface["up"]:
                    state = "DOWN"
                elif ifname in cfg["passive"]:
                    state = "LOOP" if ifname.startswith("Loopback") else "PASSIVE"
                else:
                    state = "LOOP" if ifname.startswith("Loopback") else "P2P"
                nbrs = adj_counts.get(ifname, 0)
                short_if = ifname.replace("GigabitEthernet", "Gi").replace("Loopback", "Lo")
                rows.append(f"{short_if:<12} {pid:<5} {area:<15} {ip}/{prefix:<5} {cost:<5} {state:<5} {nbrs}/{nbrs}")
        return "\n".join(rows)

    def show_cdp_detail(self):
        blocks = []
        for a, a_if, b, b_if in _active_links():
            for me, mine, other, theirs in ((a, a_if, b, b_if), (b, b_if, a, a_if)):
                if me != self.name:
                    continue
                with _reg_lock:
                    remote = _registry.get(other)
                if not (remote and remote.up and self.ifaces[mine]["up"] and remote.ifaces[theirs]["up"]):
                    continue
                blocks.append("-------------------------\n"
                              f"Device ID: {remote.hostname}.{remote.domain}\nEntry address(es): \n  IP address: {remote.host}\n"
                              f"Platform: Cisco {'IOSvL2' if remote.role == 'switch' else 'IOSv'},  Capabilities: "
                              f"{'Switch IGMP' if remote.role == 'switch' else 'Router Source-Route-Bridge'}\n"
                              f"Interface: {mine},  Port ID (outgoing port): {theirs}\nHoldtime : 150 sec\n")
        return "\n".join(blocks) + ("\n" if blocks else "")

    def show_running(self):
        c = ["Building configuration...", "", "Current configuration : 2048 bytes", "!", "version 15.9",
             "service timestamps debug datetime msec", "service timestamps log datetime msec",
             "service password-encryption" if self.pw_enc else "no service password-encryption", "!",
             f"hostname {self.hostname}", "!"]
        if self.logging:
            c += [f"logging buffered {self.logging}", "!"]
        c += [f"ip domain-name {self.domain}", "!"]
        if self.banner:
            c += [f"banner motd ^C{self.banner}^C", "!"]
        for name, i in self.ifaces.items():
            c.append(f"interface {name}")
            if i["desc"]:
                c.append(f" description {i['desc']}")
            c.append(f" ip address {i['ip']} {i['mask']}" if i["ip"] else " no ip address")
            if i.get("ospf_cost") is not None:
                c.append(f" ip ospf cost {i['ospf_cost']}")
            if not i["up"]:
                c.append(" shutdown")
            c.append("!")
        for pid, cfg in sorted(self.ospf.items()):
            c.append(f"router ospf {pid}")
            if cfg.get("router_id"):
                c.append(f" router-id {cfg['router_id']}")
            for iface in sorted(cfg["passive"]):
                c.append(f" passive-interface {iface}")
            for net, wild, area in cfg["networks"]:
                c.append(f" network {net} {wild} area {area}")
            c.append("!")
        c += [f"ip route {destination} {mask} {next_hop}"
              for destination, mask, next_hop in self.static_routes]
        c.append("ip http server" if self.http else "no ip http server")
        if self.ssh_v2:
            c.append("ip ssh version 2")
        c.append("!")
        c += [f"ntp server {s}" for s in self.ntp]
        c += ["!", "line vty 0 4", " login local", f" transport input {self.vty}", "!", "end"]
        return "\n".join(c)

    # ---- configuration mode
    def apply(self, lines):
        out, ctx = [], None
        for raw in lines:
            line = raw.strip()
            if not line or line.startswith("!"):
                continue
            low = line.lower()
            prompt = (
                f"{self.hostname}(config-router)#" if isinstance(ctx, tuple) and ctx[0] == "ospf"
                else f"{self.hostname}(config{'-if' if isinstance(ctx, str) and ctx != 'vty' else '-line' if ctx == 'vty' else ''})#"
            )
            out.append(prompt + line)
            if low in ("end", "exit"):
                ctx = None
                continue
            if not self._handle(line, low, ctx):
                m = re.match(r"(?i)(?:interface|int)\s+(\S+)$", line)
                iface = _full_if(m.group(1)) if m else None
                ospf_m = re.fullmatch(r"(?i)router\s+ospf\s+(\d+)", line)
                if m and iface and (iface in self.ifaces or iface.startswith("Loopback")):
                    ctx = iface
                    self.ifaces.setdefault(iface, {"ip": None, "mask": None, "up": True, "desc": "", "ospf_cost": None})
                elif ospf_m and 1 <= int(ospf_m.group(1)) <= 65535:
                    pid = int(ospf_m.group(1))
                    ctx = ("ospf", pid)
                    self.ospf.setdefault(pid, {"router_id": self.loopback, "networks": [], "passive": set()})
                elif low.startswith("line vty"):
                    ctx = "vty"
                else:
                    out.append("% Invalid input detected at '^' marker.")
        return "\n".join(out)

    def _handle(self, line, low, ctx):
        """Return True when the line was a recognised command in this context."""
        if ctx == "vty":
            m = re.fullmatch(r"transport input (ssh|telnet ssh|telnet|ssh telnet)", low)
            if m:
                self.vty = "telnet ssh" if "telnet" in m.group(1) and "ssh" in m.group(1) else m.group(1)
                return True
            return low in ("login local", "login") or low.startswith("exec-timeout")
        if isinstance(ctx, tuple) and ctx[0] == "ospf":
            cfg = self.ospf[ctx[1]]
            rid = re.fullmatch(r"router-id (\d+\.\d+\.\d+\.\d+)", low)
            net_m = re.fullmatch(r"(no )?network (\d+\.\d+\.\d+\.\d+) (\d+\.\d+\.\d+\.\d+) area (\d+)", low)
            pas_m = re.fullmatch(r"(no )?passive-interface (.+)", line, re.I)
            if rid:
                cfg["router_id"] = rid.group(1)
                return True
            if low == "no router-id":
                cfg["router_id"] = None
                return True
            if net_m:
                entry = (net_m.group(2), net_m.group(3), int(net_m.group(4)))
                if net_m.group(1):
                    cfg["networks"] = [n for n in cfg["networks"] if n != entry]
                elif entry not in cfg["networks"]:
                    cfg["networks"].append(entry)
                return True
            if pas_m:
                iface = _full_if(pas_m.group(2))
                if not iface:
                    return False
                if pas_m.group(1):
                    cfg["passive"].discard(iface)
                else:
                    cfg["passive"].add(iface)
                return True
            return False
        if ctx:  # interface context
            i = self.ifaces[ctx]
            m = re.fullmatch(r"ip address (\d+\.\d+\.\d+\.\d+) (\d+\.\d+\.\d+\.\d+)", low)
            cost_m = re.fullmatch(r"ip ospf cost (\d+)", low)
            if m:
                i["ip"], i["mask"] = m.groups()
            elif cost_m and 1 <= int(cost_m.group(1)) <= 65535:
                i["ospf_cost"] = int(cost_m.group(1))
            elif low == "no ip ospf cost":
                i["ospf_cost"] = None
            elif low.startswith("description "):
                i["desc"] = line[12:].strip()
            elif low == "no description":
                i["desc"] = ""
            elif low == "shutdown" or low == "shut":
                i["up"] = False
            elif low == "no shutdown" or low == "no shut":
                i["up"] = True
            elif low in ("cdp enable", "no switchport"):
                pass
            elif low == "no ip address":
                i["ip"] = i["mask"] = None
            else:
                return False
            return True
        m = re.fullmatch(r"hostname (\S+)", line, re.I)
        if m:
            self.hostname = m.group(1)
        elif low == "ip ssh version 2":
            self.ssh_v2 = True
        elif low == "no ip ssh version 2":
            self.ssh_v2 = False
        elif low == "service password-encryption":
            self.pw_enc = True
        elif low == "no service password-encryption":
            self.pw_enc = False
        elif re.fullmatch(r"logging buffered \d+", low):
            self.logging = int(low.split()[-1])
        elif low == "no logging buffered":
            self.logging = None
        elif re.fullmatch(r"ntp server \d+\.\d+\.\d+\.\d+", low):
            if low.split()[-1] not in self.ntp:
                self.ntp.append(low.split()[-1])
        elif re.fullmatch(r"no ntp server \d+\.\d+\.\d+\.\d+", low):
            self.ntp = [s for s in self.ntp if s != low.split()[-1]]
        elif low == "ip http server":
            self.http = True
        elif low == "no ip http server":
            self.http = False
        elif re.fullmatch(r"no router ospf \d+", low):
            self.ospf.pop(int(low.split()[-1]), None)
        elif re.fullmatch(r"no interface loopback\d+(?:/\d+)*", low):
            iface = _full_if(line.split(None, 2)[2])
            if iface:
                self.ifaces.pop(iface, None)
        elif re.fullmatch(
            r"ip route \d+\.\d+\.\d+\.\d+ \d+\.\d+\.\d+\.\d+ \d+\.\d+\.\d+\.\d+", low
        ):
            route = tuple(line.split()[2:5])
            if route not in self.static_routes:
                self.static_routes.append(route)
        elif re.fullmatch(
            r"no ip route \d+\.\d+\.\d+\.\d+ \d+\.\d+\.\d+\.\d+ \d+\.\d+\.\d+\.\d+", low
        ):
            route = tuple(line.split()[3:6])
            self.static_routes = [item for item in self.static_routes if item != route]
        elif re.fullmatch(r"ip domain-name \S+", low):
            self.domain = line.split()[-1]
        elif low in ("cdp run", "ip routing") or low.startswith("crypto key generate rsa"):
            pass
        elif (b := re.fullmatch(r"banner\s+(?:motd|login)\s+(\^C|\S)(.*?)\1\s*", line, re.I)):
            self.banner = b.group(2).strip()
        elif low in ("no banner motd", "no banner login"):
            self.banner = None
        else:
            return False
        return True


class SimSession:
    def __init__(self, dev):
        self._d = dev

    def _wait(self):
        time.sleep(Config.SIM_DELAY * random.uniform(0.6, 1.2))

    def run(self, command):
        self._wait()
        cmd = " ".join(command.lower().split())
        table = {"show version": "show_version", "show ip interface brief": "show_ip_int_brief",
                 "show ip route": "show_ip_route", "show cdp neighbors detail": "show_cdp_detail",
                 "show running-config": "show_running", "show ip ospf interface brief": "show_ip_ospf_int_brief",
                 "show run": "show_running", "show ip int brief": "show_ip_int_brief",
                 "show ip int br": "show_ip_int_brief", "show cdp neighbors": "show_cdp_detail"}
        with self._d.lock:
            if cmd == "show ip ospf neighbor":
                return _ospf_neighbors(self._d)
            ping = re.fullmatch(r"ping (\d+\.\d+\.\d+\.\d+)(?:\s+repeat\s+\d+)?(?:\s+timeout\s+\d+)?", cmd)
            if ping:
                address = ping.group(1)
                with _reg_lock:
                    devs = list(_registry.values())
                target = next((d for d in devs if address in (d.host, d.loopback)), None)
                if target and address == target.loopback:
                    loop = target.ifaces.get("Loopback0")
                    reachable = bool(loop and loop["up"] and loop["ip"] == address and _sim_path_up(self._d, target))
                else:
                    reachable = bool(target and target.up and self._d.up)
                rate = 100 if reachable else 0
                return f"Success rate is {rate} percent (1/1)"
            return getattr(self._d, table[cmd])() if cmd in table else "% Invalid input detected at '^' marker."

    def config(self, lines):
        self._wait()
        with self._d.lock:
            return self._d.apply(lines)

    def save(self):
        self._wait()


def _ip_matches_wildcard(ip_str, net_str, wild_str):
    if not ip_str:
        return False
    ip_int = int(ipaddress.IPv4Address(ip_str))
    net_int = int(ipaddress.IPv4Address(net_str))
    wild_int = int(ipaddress.IPv4Address(wild_str))
    return (ip_int & ~wild_int) == (net_int & ~wild_int)


def _ospf_iface_area(ospf_cfg, iface):
    if not ospf_cfg or not iface or not iface.get("ip"):
        return None
    for net, wild, area in ospf_cfg["networks"]:
        if _ip_matches_wildcard(iface["ip"], net, wild):
            return area
    return None


def _active_ospf_links(device):
    cfg = device.ospf.get(1)
    if not cfg or not device.up:
        return []
    active = []
    for a, a_if, b, b_if in _active_links():
        with _reg_lock:
            if a == device.name:
                other, local_if, remote_if = _registry.get(b), a_if, b_if
            elif b == device.name:
                other, local_if, remote_if = _registry.get(a), b_if, a_if
            else:
                continue
        if not (other and other.up):
            continue
        other_cfg = other.ospf.get(1)
        local_iface = device.ifaces.get(local_if)
        remote_iface = other.ifaces.get(remote_if)
        if not (local_iface and remote_iface and local_iface["up"] and remote_iface["up"]):
            continue
        if local_if in cfg["passive"] or (other_cfg and remote_if in other_cfg["passive"]):
            continue
        local_area = _ospf_iface_area(cfg, local_iface)
        remote_area = _ospf_iface_area(other_cfg, remote_iface)
        if local_area is not None and local_area == remote_area:
            active.append((other, local_if, remote_if, local_area))
    return active


def _ospf_neighbors(device):
    rows = ["Neighbor ID     Pri   State           Dead Time   Address         Interface"]
    for other, local_if, remote_if, _ in _active_ospf_links(device):
        rid = (other.ospf.get(1) or {}).get("router_id") or other.loopback or other.host
        ip = (other.ifaces.get(remote_if) or {}).get("ip") or LINK_IPS.get(
            (other.name, remote_if), R4_LINK_IPS.get((other.name, remote_if), "0.0.0.0")
        )
        rows.append(f"{rid:<15} 1     FULL/DR         00:00:34    {ip:<15} {local_if}")
    return "\n".join(rows)


def _ospf_routes(source):
    if 1 not in source.ospf or not source.up:
        return []
    import heapq
    dist = {source.name: 0}
    first_hop = {}
    heap = [(0, source.name)]
    while heap:
        cost, name = heapq.heappop(heap)
        if cost > dist.get(name, 10**9):
            continue
        dev = _registry.get(name)
        if not dev:
            continue
        for other, local_if, remote_if, _ in _active_ospf_links(dev):
            edge_cost = (dev.ifaces.get(local_if) or {}).get("ospf_cost") or 1
            new_cost = cost + edge_cost
            if new_cost < dist.get(other.name, 10**9):
                dist[other.name] = new_cost
                if name == source.name:
                    nh_ip = (other.ifaces.get(remote_if) or {}).get("ip") or "0.0.0.0"
                    first_hop[other.name] = (nh_ip, local_if)
                else:
                    first_hop[other.name] = first_hop[name]
                heapq.heappush(heap, (new_cost, other.name))
    local_nets = set()
    for iface in source.ifaces.values():
        if iface["ip"] and iface["up"]:
            local_nets.add(ipaddress.IPv4Interface(f"{iface['ip']}/{iface['mask']}").network.with_prefixlen)
    routes = []
    seen_prefixes = set()
    for name, total_cost in sorted(dist.items()):
        if name == source.name or name not in first_hop:
            continue
        dev = _registry.get(name)
        cfg = dev.ospf.get(1)
        if not dev or not cfg:
            continue
        nh_ip, out_if = first_hop[name]
        for ifname, iface in dev.ifaces.items():
            if not iface["ip"] or not iface["up"] or _ospf_iface_area(cfg, iface) is None:
                continue
            prefix = ipaddress.IPv4Interface(f"{iface['ip']}/{iface['mask']}").network.with_prefixlen
            if prefix not in local_nets and prefix not in seen_prefixes:
                seen_prefixes.add(prefix)
                routes.append((prefix, total_cost + 1, nh_ip, out_if))
    return routes


def _sim_path_up(source, target):
    pending, visited = [source.name], {source.name}
    while pending:
        name = pending.pop()
        if name == target.name:
            return True
        for a, a_if, b, b_if in _active_links():
            if a == name:
                next_name, local_if, remote_if = b, a_if, b_if
            elif b == name:
                next_name, local_if, remote_if = a, b_if, a_if
            else:
                continue
            with _reg_lock:
                current, neighbor = _registry.get(name), _registry.get(next_name)
            if (next_name not in visited and current and neighbor and current.up and neighbor.up
                    and current.ifaces.get(local_if, {}).get("up")
                    and neighbor.ifaces.get(remote_if, {}).get("up")):
                visited.add(next_name)
                pending.append(next_name)
    return False


def init_simulation(devices):
    names = {d["name"] for d in devices}
    with_r4 = "R2" in names and "R4" in names
    with _reg_lock:
        _registry.clear()
        for d in devices:
            _registry[d["name"]] = SimDevice(d["name"], d["host"], d["role"], d.get("loopback"), with_r4=with_r4)


def upsert_sim_device(device, previous_name=None):
    if not (Config.MODE == "simulation"):
        return
    with _reg_lock:
        if previous_name and previous_name != device["name"]:
            _registry.pop(previous_name, None)
        _registry[device["name"]] = SimDevice(
            device["name"], device["host"], device["role"], device.get("loopback")
        )


def remove_sim_device(name):
    if not (Config.MODE == "simulation"):
        return
    with _reg_lock:
        _registry.pop(name, None)


def toggle_outage(name):
    with _reg_lock:
        dev = _registry.get(name)
    if dev is None:
        raise DeviceError(f"Unknown device {name}.")
    dev.up = not dev.up
    return dev.up


def toggle_link(device, interface):
    pair = next(((a, a_if, b, b_if) for a, a_if, b, b_if in _active_links()
                 if (a == device and a_if == interface) or (b == device and b_if == interface)), None)
    if not pair:
        raise DeviceError(f"{device} {interface} is not a simulated lab link.")
    a, a_if, b, b_if = pair
    with _reg_lock:
        left, right = _registry.get(a), _registry.get(b)
    if left is None or right is None:
        raise DeviceError("A simulated link endpoint is unavailable.")
    up = not (left.ifaces[a_if]["up"] and right.ifaces[b_if]["up"])
    for dev in sorted((left, right), key=lambda item: item.name):
        dev.lock.acquire()
    try:
        left.ifaces[a_if]["up"] = right.ifaces[b_if]["up"] = up
    finally:
        for dev in reversed(sorted((left, right), key=lambda item: item.name)):
            dev.lock.release()
    return up


def sim_status():
    with _reg_lock:
        return {n: d.up for n, d in _registry.items()}


@contextmanager
def open_sim(device):
    with _reg_lock:
        dev = _registry.get(device["name"]) or _registry.setdefault(
            device["name"], SimDevice(device["name"], device["host"], device["role"], device.get("loopback")))
    time.sleep(Config.SIM_DELAY * random.uniform(0.5, 1.0))
    if not dev.up:
        raise DeviceError(f"Connection to {device['name']} ({device['host']}) timed out (simulated outage).")
    yield SimSession(dev)
