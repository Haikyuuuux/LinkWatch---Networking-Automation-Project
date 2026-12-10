"""Validation and execution helpers for manual IOS CLI operations."""
import difflib
import ipaddress
import re

from .. import store
from ..drivers import DeviceError, open_session
from . import compliance, facts


EXEC_PREFIXES = (
    "show ", "sh ", "ping ", "traceroute ", "ssh ", "telnet ", "copy ", "reload",
    "write ", "wr ", "enable ", "configure ", "conf ", "erase ", "delete ", "format ",
    "debug ", "undebug ",
)
BLOCKED_DISRUPTIVE = (
    "reload", "erase", "write erase", "wr erase", "delete ", "format ",
)
SHOW_COMMANDS = (
    "show running-config", "show ip interface brief", "show ip route",
    "show ip route summary", "show ip protocols",
    "show ip ospf neighbor", "show ip ospf interface brief",
    "show ip eigrp neighbors", "show ip bgp summary", "show ip bgp",
    "show ip rip database", "show vlan brief", "show interfaces trunk",
    "show spanning-tree", "show cdp neighbors detail", "show lldp neighbors detail",
    "show version",
)
_SHOW_ALIASES = {
    "show run": "show running-config",
    "sh run": "show running-config",
    "sh running-config": "show running-config",
    "show ip int brief": "show ip interface brief",
    "show ip int br": "show ip interface brief",
    "sh ip int brief": "show ip interface brief",
    "sh ip int br": "show ip interface brief",
    "show ip route": "show ip route",
    "sh ip route": "show ip route",
    "sh ip route summary": "show ip route summary",
    "sh ip protocols": "show ip protocols",
    "show ip proto": "show ip protocols",
    "sh ip proto": "show ip protocols",
    "show ip ospf neighbor": "show ip ospf neighbor",
    "show ip ospf nei": "show ip ospf neighbor",
    "sh ip ospf neighbor": "show ip ospf neighbor",
    "sh ip ospf nei": "show ip ospf neighbor",
    "show ip ospf int brief": "show ip ospf interface brief",
    "show ip ospf int br": "show ip ospf interface brief",
    "sh ip ospf interface brief": "show ip ospf interface brief",
    "sh ip ospf int brief": "show ip ospf interface brief",
    "sh ip ospf int br": "show ip ospf interface brief",
    "show ip eigrp nei": "show ip eigrp neighbors",
    "sh ip eigrp nei": "show ip eigrp neighbors",
    "sh ip eigrp neighbors": "show ip eigrp neighbors",
    "show ip bgp sum": "show ip bgp summary",
    "sh ip bgp sum": "show ip bgp summary",
    "sh ip bgp summary": "show ip bgp summary",
    "sh ip bgp": "show ip bgp",
    "show vlan br": "show vlan brief",
    "sh vlan br": "show vlan brief",
    "sh vlan brief": "show vlan brief",
    "sh int trunk": "show interfaces trunk",
    "show int trunk": "show interfaces trunk",
    "sh spanning-tree": "show spanning-tree",
    "show cdp neighbors": "show cdp neighbors detail",
    "show cdp nei": "show cdp neighbors detail",
    "sh cdp neighbors": "show cdp neighbors detail",
    "sh cdp nei": "show cdp neighbors detail",
    "sh cdp neighbors detail": "show cdp neighbors detail",
    "show lldp neighbors": "show lldp neighbors detail",
    "show lldp nei": "show lldp neighbors detail",
    "sh lldp neighbors": "show lldp neighbors detail",
    "sh lldp nei": "show lldp neighbors detail",
    "sh lldp neighbors detail": "show lldp neighbors detail",
    "show ver": "show version",
    "sh ver": "show version",
    "sh version": "show version",
}
_SAFE_SHOW = re.compile(r"^(?:show|sh)\s+[a-z0-9][a-z0-9 _./:|,-]{0,120}$", re.I)
_TRACEROUTE = re.compile(r"^traceroute\s+(\d+\.\d+\.\d+\.\d+)$", re.I)
_IFACE_ALIASES = (
    (re.compile(r"(?i)^(?:te|ten|tengigabitethernet)\s*(\d+(?:/\d+)*(?:\.\d+)?)$"), "TenGigabitEthernet"),
    (re.compile(r"(?i)^(?:g|gi|gig|gigabitethernet)\s*(\d+(?:/\d+)*(?:\.\d+)?)$"), "GigabitEthernet"),
    (re.compile(r"(?i)^(?:fa|fast|fastethernet)\s*(\d+(?:/\d+)*(?:\.\d+)?)$"), "FastEthernet"),
    (re.compile(r"(?i)^(?:e|et|eth|ethernet)\s*(\d+(?:/\d+)*(?:\.\d+)?)$"), "Ethernet"),
    (re.compile(r"(?i)^(?:s|se|ser|serial)\s*(\d+(?:/\d+)*(?:\.\d+)?)$"), "Serial"),
    (re.compile(r"(?i)^(?:lo|loop|loopback)\s*(\d+(?:/\d+)*)$"), "Loopback"),
    (re.compile(r"(?i)^(?:vl|vlan)\s*(\d+)$"), "Vlan"),
    (re.compile(r"(?i)^(?:po|port-channel)\s*(\d+(?:\.\d+)?)$"), "Port-channel"),
)


def _diagnostic(line, command, severity, message, hint):
    return {"line": line, "command": command, "severity": severity,
            "message": message, "hint": hint}


def _valid_ipv4(value):
    try:
        ipaddress.IPv4Address(value)
        return True
    except (ipaddress.AddressValueError, ValueError):
        return False


def _valid_mask(value):
    try:
        ipaddress.IPv4Network(f"0.0.0.0/{value}", strict=False)
        return True
    except (ipaddress.AddressValueError, ipaddress.NetmaskValueError, ValueError):
        return False


def _wildcard_from_mask(mask):
    try:
        return str(ipaddress.IPv4Address((~int(ipaddress.IPv4Address(mask))) & 0xffffffff))
    except Exception:
        return None


def _interface_name(value):
    text = str(value or "").strip()
    for pattern, prefix in _IFACE_ALIASES:
        match = pattern.fullmatch(text)
        if match:
            return f"{prefix}{match.group(1)}"
    return text


def _management_interface_for(device):
    """Detect which interface carries the device's management IP from facts or config."""
    host = device.get("host")
    name = device.get("name")
    if name and host:
        with store.lock:
            facts = store.state.get("facts", {}).get(name)
        if facts and facts.get("interfaces"):
            for iface in facts["interfaces"]:
                if iface.get("ip") == host and iface.get("name"):
                    return _interface_name(iface["name"])
    configured = device.get("host_interface")
    if configured:
        return _interface_name(configured)
    return "GigabitEthernet0/0"


_VALID_FIRST_TOKENS = frozenset({
    # Global / common IOS keywords & standard Cisco abbreviations
    "interface", "int", "router", "ip", "ipv6", "no", "default", "hostname", "banner",
    "logging", "ntp", "service", "username", "enable", "secret", "line", "vlan",
    "cdp", "lldp", "crypto", "access-list", "route-map", "policy-map", "class-map",
    "spanning-tree", "vtp", "aaa", "snmp-server", "clock", "archive", "alias", "boot",
    "vrf", "track", "sla", "key", "tacacs", "radius", "privilege", "mls", "errdisable",
    "udld", "mac", "arp", "switch", "system", "control-plane", "redundancy", "end", "exit",
    "exit-address-family", "show", "sh", "ping", "traceroute", "do",
    # Interface sub-commands
    "description", "desc", "shutdown", "shut", "switchport", "sw", "encapsulation", "enc",
    "duplex", "speed", "media-type", "negotiation", "bandwidth", "delay", "mtu",
    "standby", "vrrp", "glbp", "channel-group", "channel-protocol", "lacp", "pagp",
    "storm-control", "flowcontrol", "keepalive", "load-interval", "hold-queue",
    "service-policy", "trust", "spanning-tree", "cdp", "lldp", "fair-queue",
    # Router sub-commands
    "network", "net", "neighbor", "nei", "passive-interface", "router-id", "auto-summary",
    "version", "ver", "redistribute", "default-information", "area", "summary-address",
    "aggregate-address", "maximum-paths", "distance", "timers", "metric", "variance",
    "synchronization", "address-family", "bgp", "eigrp", "ospf", "rip", "isis",
    "log-adjacency-changes", "bfd", "nsf", "graceful-restart", "default-metric",
    "distribute-list", "offset-list", "compatible", "update-source", "next-hop-self",
    "route-reflector-client", "activate", "soft-reconfiguration", "send-community",
    # Line & VLAN sub-commands
    "transport", "login", "password", "exec-timeout", "logging", "privilege",
    "access-class", "stopbits", "length", "width", "history", "name", "state",
})

_CONTEXT_KEYWORDS = {
    "global": (
        "interface", "router", "hostname", "banner", "logging", "service", "username",
        "enable", "line", "vlan", "crypto", "access-list", "route-map", "policy-map",
        "class-map", "spanning-tree", "snmp-server", "clock", "show", "ping", "traceroute",
    ),
    "interface": (
        "description", "shutdown", "switchport", "encapsulation", "duplex", "speed",
        "bandwidth", "delay", "standby", "channel-group", "service-policy", "keepalive",
        "spanning-tree", "interface", "router",
    ),
    "router": (
        "network", "neighbor", "passive-interface", "router-id", "auto-summary",
        "version", "redistribute", "default-information", "summary-address",
        "aggregate-address", "maximum-paths", "distance", "timers", "metric",
        "variance", "synchronization", "address-family", "default-metric",
        "distribute-list", "interface", "router",
    ),
    "line": (
        "transport", "login", "password", "exec-timeout", "logging", "privilege", "access-class",
    ),
    "vlan": ("name", "state"),
}

_SECOND_WORD_TARGETS = {
    "ip": (
        "address", "route", "routing", "ospf", "eigrp", "ssh", "http", "domain", "domain-name",
        "domain-lookup", "name-server", "default-gateway", "helper-address",
        "access-list", "access-group", "nat", "dhcp", "cef", "prefix-list",
        "summary-address", "bandwidth-percent", "hello-interval", "hold-time",
        "authentication", "verify", "redirects", "unreachables", "proxy-arp",
        "vrf", "sla", "forward-protocol", "classless", "subnet-zero", "tcp",
    ),
    "router": ("ospf", "eigrp", "bgp", "rip", "isis"),
    "eigrp": ("router-id", "stub", "log-neighbor-changes", "log-neighbor-warnings"),
    "bgp": ("router-id", "log-neighbor-changes", "default", "graceful-restart", "bestpath"),
    "switchport": ("mode", "access", "trunk", "nonegotiate", "voice", "port-security", "protected"),
    "transport": ("input", "output", "preferred"),
    "service": ("password-encryption", "timestamps", "dhcp", "tcp-keepalives-in", "tcp-keepalives-out"),
    "logging": ("buffered", "host", "trap", "console", "monitor", "synchronous", "source-interface"),
}


def _check_command_typo(low, context):
    """Detect likely misspelled IOS keywords without blocking legitimate commands."""
    tokens = low.split()
    if not tokens:
        return None
    idx = 1 if tokens[0] == "no" and len(tokens) > 1 else 0
    word = tokens[idx]

    if context.startswith("interface"):
        bucket = "interface"
    elif context.startswith("router"):
        bucket = "router"
    elif context == "line":
        bucket = "line"
    elif context == "vlan":
        bucket = "vlan"
    else:
        bucket = "global"

    if word not in _VALID_FIRST_TOKENS and len(word) >= 3 and re.fullmatch(r"[a-z][a-z0-9-]*", word):
        pool = list(dict.fromkeys(_CONTEXT_KEYWORDS[bucket] + _CONTEXT_KEYWORDS["global"]))
        match = difflib.get_close_matches(word, pool, n=1, cutoff=0.72)
        if match:
            suggestion = f"no {match[0]}" if idx == 1 else match[0]
            return (
                f"Possible misspelled IOS keyword '{word}'.",
                f"Did you mean '{suggestion}'?",
            )

    if word in _SECOND_WORD_TARGETS and len(tokens) > idx + 1:
        sub = tokens[idx + 1]
        targets = _SECOND_WORD_TARGETS[word]
        valid_subs = set(targets) | {"int", "addr", "br", "brief", "nei", "ver", "encap", "sec", "auth"}
        if sub not in valid_subs and len(sub) >= 3 and re.fullmatch(r"[a-z][a-z0-9-]*", sub):
            match = difflib.get_close_matches(sub, targets, n=1, cutoff=0.72)
            if match:
                return (
                    f"Possible misspelled IOS keyword '{word} {sub}'.",
                    f"Did you mean '{word} {match[0]}'?",
                )
    return None


def _is_shutdown_cmd(low):
    return bool(re.fullmatch(r"sh(?:u(?:t(?:d(?:o(?:w(?:n)?)?)?)?)?)?", low))


def _targets_management_interface(current_if, host_if):
    """Return True if current_if (single interface or range) includes host_if."""
    if not current_if or not host_if:
        return False
    if current_if == host_if:
        return True
    # Handle comma-separated lists and ranges like "GigabitEthernet0/0 - 2" or "g0/0-3"
    m_host = re.fullmatch(r"([A-Za-z-]+)(\d+(?:/\d+)*)/(\d+)", host_if)
    for part in str(current_if).split(","):
        token = part.strip()
        if _interface_name(token) == host_if:
            return True
        if m_host:
            m_range = re.fullmatch(
                r"(?i)(?:([a-z-]+)\s*)?(\d+(?:/\d+)*)/(\d+)\s*-\s*(\d+)",
                token,
            )
            if m_range:
                prefix_raw, slot, start_s, end_s = m_range.groups()
                prefix = _interface_name(f"{prefix_raw or m_host.group(1)}{slot}/{start_s}")
                if prefix.startswith(f"{m_host.group(1)}{m_host.group(2)}/"):
                    start_p, end_p, host_p = int(start_s), int(end_s), int(m_host.group(3))
                    if min(start_p, end_p) <= host_p <= max(start_p, end_p):
                        return True
    return False


def _normalize_ping(low):
    ping = re.fullmatch(
        r"ping\s+(\d+\.\d+\.\d+\.\d+)(?:\s+repeat\s+(\d+))?(?:\s+timeout\s+(\d+))?",
        low,
    )
    if not ping or not _valid_ipv4(ping.group(1)):
        return None, None
    ip, repeat_s, timeout_s = ping.groups()
    if repeat_s is not None and not 1 <= int(repeat_s) <= 100:
        return None, "Ping repeat count must be between 1 and 100."
    if timeout_s is not None and not 1 <= int(timeout_s) <= 30:
        return None, "Ping timeout must be between 1 and 30 seconds."
    if repeat_s is None and timeout_s is None:
        return f"ping {ip} repeat 1 timeout 1", None
    parts = [f"ping {ip}"]
    if repeat_s is not None:
        parts.append(f"repeat {int(repeat_s)}")
    if timeout_s is not None:
        parts.append(f"timeout {int(timeout_s)}")
    return " ".join(parts), None


def _normalize_traceroute(low):
    match = _TRACEROUTE.fullmatch(low)
    if not match or not _valid_ipv4(match.group(1)):
        return None
    return f"traceroute {match.group(1)}"


def _is_safe_show(low):
    if low in SHOW_COMMANDS:
        return True
    if not _SAFE_SHOW.fullmatch(low):
        return False
    # Expand shorthand "sh " to "show " when sending to devices
    return not any(tok in low for tok in (";", "&&", "$(", "`"))


def validate_manual_show(command_text):
    commands = [line.strip() for line in str(command_text or "").splitlines() if line.strip()]
    errors, warnings = [], []
    normalized = []
    for line_no, command in enumerate(commands, 1):
        low = " ".join(command.lower().split())
        if re.match(r"^(?:interface|int)\s+", low) or re.match(r"^router\s+", low) or low.startswith(("line vty", "line con", "vlan ")):
            errors.append(_diagnostic(line_no, command, "error",
                                      "Configuration command entered in show mode.",
                                      "Use Manual IOS Config (Terminal) for configuration commands."))
            continue
        low = _SHOW_ALIASES.get(low, low)
        if low.startswith("sh "):
            low = "show " + low[3:]
        ping_cmd, ping_err = _normalize_ping(low) if low.startswith("ping ") else (None, None)
        if ping_err:
            errors.append(_diagnostic(line_no, command, "error", ping_err, "Use e.g. ping 10.0.12.2 repeat 1 timeout 1."))
            continue
        trace_cmd = _normalize_traceroute(low) if low.startswith("traceroute ") else None
        if not (_is_safe_show(low) or ping_cmd or trace_cmd):
            if low.startswith(EXEC_PREFIXES):
                errors.append(_diagnostic(line_no, command, "error",
                                          "This EXEC command is not supported for manual show/ping.",
                                          "Use a read-only show, ping <ip>, or traceroute <ip> command."))
            else:
                errors.append(_diagnostic(line_no, command, "error",
                                          "This is not a validated read-only IOS command.",
                                          "Use Manual IOS Config for configuration commands."))
            continue
        normalized.append(ping_cmd or trace_cmd or low)
    return {"valid": not errors, "commands": normalized, "errors": errors, "warnings": warnings,
            "perDevice": {}}


def validate_manual_cli(command_text, devices=None):
    lines = [line.strip() for line in str(command_text or "").splitlines() if line.strip()]
    show_lines = []
    config_lines = []
    has_config = False
    for line in lines:
        low = " ".join(line.lower().split())
        if low in _SHOW_ALIASES:
            show_lines.append(_SHOW_ALIASES[low])
        elif (
            low.startswith(("show ", "sh "))
            or re.fullmatch(r"ping\s+\S+(?:\s+.*)?", low)
            or re.fullmatch(r"traceroute\s+\S+(?:\s+.*)?", low)
        ):
            show_lines.append(line)
        else:
            config_lines.append(line)
            has_config = True
    show_validation = validate_manual_show("\n".join(show_lines))
    config_validation = validate_manual_config("\n".join(config_lines), devices) if config_lines else {
        "valid": True, "commands": [], "errors": [], "warnings": [], "perDevice": {}
    }
    errors = show_validation["errors"] + config_validation["errors"]
    warnings = config_validation["warnings"]
    has_show = bool(show_lines)
    mode = "CONFIG + CHECK" if has_config and has_show else "CONFIG" if has_config else "READ-ONLY"
    return {"valid": not errors, "mode": mode, "commands": lines,
            "configCommands": config_validation["commands"],
            "showCommands": show_validation["commands"],
            "errors": errors, "warnings": warnings,
            "perDevice": config_validation["perDevice"]}


def validate_manual_config(commands_text, devices=None):
    targets = devices or []
    commands = [line.strip() for line in str(commands_text or "").splitlines()]
    result = {"valid": True, "commands": [c for c in commands if c], "errors": [],
              "warnings": [], "perDevice": {d["name"]: [] for d in targets}}
    context = "global"
    current_interface = None
    raw_line = 0

    non_empty_lines = [line.strip() for line in str(commands_text or "").splitlines()
                       if line.strip() and line.strip() != "!"]
    non_empty_idx = -1
    for raw in str(commands_text or "").splitlines():
        raw_line += 1
        command = raw.strip()
        if not command or command == "!":
            continue
        non_empty_idx += 1
        low = " ".join(command.lower().split())
        diagnostics = []
        remaining_after = [
            c for c in non_empty_lines[non_empty_idx + 1:]
            if c.lower() not in ("end", "exit")
        ]

        if low in ("enable", "en", "configure terminal", "conf t", "config t"):
            diagnostics.append(_diagnostic(raw_line, command, "error",
                                           f"'{command}' is an EXEC/mode-entry command.",
                                           "Omit it — NetPilot enters privileged configuration mode automatically."))
        elif low in ("write", "wr", "write mem", "write memory") or low.startswith("copy "):
            diagnostics.append(_diagnostic(raw_line, command, "error",
                                           f"'{command}' is an EXEC save command, not a config command.",
                                           "Omit it — NetPilot saves running-config automatically after changes."))
        elif any(low == b or low.startswith(b + " ") if not b.endswith(" ") else low.startswith(b) for b in BLOCKED_DISRUPTIVE):
            diagnostics.append(_diagnostic(raw_line, command, "error",
                                           f"Disruptive command '{command}' is blocked.",
                                           "Remove destructive EXEC commands such as reload, erase, delete, or format."))
        elif low.startswith("do "):
            diagnostics.append(_diagnostic(raw_line, command, "error",
                                           "'do' commands are not needed here.",
                                           "Enter show or ping commands on their own line without 'do'."))
        elif low == "end":
            if remaining_after:
                diagnostics.append(_diagnostic(raw_line, command, "error",
                                               "'end' exits configuration mode before the remaining commands.",
                                               "Remove 'end' between config lines; NetPilot exits config mode automatically."))
            else:
                context = "global"
                current_interface = None
                continue
        elif low in ("exit", "exit-address-family"):
            if context == "global" and remaining_after:
                diagnostics.append(_diagnostic(raw_line, command, "error",
                                               "'exit' in global config mode would leave configuration mode early.",
                                               "Remove extra 'exit' before remaining config commands."))
            else:
                context = "global"
                current_interface = None
                continue
        elif (if_match := re.fullmatch(r"(?:interface|int)\s+(?:range\s+)?(.+)", low)):
            current_interface = _interface_name(if_match.group(1))
            context = f"interface {current_interface}"
            continue
        elif (ospf_match := re.fullmatch(r"router ospf (\d+)", low)):
            pid = int(ospf_match.group(1))
            if not 1 <= pid <= 65535:
                diagnostics.append(_diagnostic(raw_line, command, "error",
                                               "Invalid OSPF process ID.", "Use an OSPF PID from 1 to 65535."))
            context = f"router ospf {pid}"
            current_interface = None
            if not diagnostics:
                continue
        elif (eigrp_match := re.fullmatch(r"router eigrp (\S+)", low)):
            token = eigrp_match.group(1)
            if token.isdigit() and not 1 <= int(token) <= 65535:
                diagnostics.append(_diagnostic(raw_line, command, "error",
                                               "Invalid EIGRP AS number.", "Use an EIGRP AS from 1 to 65535 (or a named instance)."))
            context = f"router eigrp {token}"
            current_interface = None
            if not diagnostics:
                continue
        elif (bgp_match := re.fullmatch(r"router bgp (\d+)", low)):
            asn = int(bgp_match.group(1))
            if not 1 <= asn <= 4294967295:
                diagnostics.append(_diagnostic(raw_line, command, "error",
                                               "Invalid BGP AS number.", "Use a BGP ASN between 1 and 4294967295."))
            context = f"router bgp {asn}"
            current_interface = None
            if not diagnostics:
                continue
        elif re.fullmatch(r"router (?:rip|isis(?:\s+\S+)?)", low):
            context = low
            current_interface = None
            continue
        elif re.fullmatch(r"address-family\s+.+", low):
            if not context.startswith("router "):
                diagnostics.append(_diagnostic(raw_line, command, "error",
                                               "address-family is only valid inside a router context.",
                                               "Enter router bgp/eigrp/ospf first."))
            else:
                continue
        elif low.startswith(("line vty", "line con", "line aux")):
            context = "line"
            current_interface = None
            continue
        elif re.fullmatch(r"vlan\s+\d+(?:[,-]\d+)*", low):
            context = "vlan"
            current_interface = None
            continue

        if low.startswith(EXEC_PREFIXES) and not diagnostics:
            diagnostics.append(_diagnostic(raw_line, command, "error",
                                           "EXEC/show/ping command typed inside configuration mode.",
                                           "Enter show or ping commands on their own line (outside config mode)."))

        if not diagnostics:
            typo = _check_command_typo(low, context)
            if typo:
                diagnostics.append(_diagnostic(raw_line, command, "error", typo[0], typo[1]))

        if (
            low.startswith(("ip address ", "no ip address", "description ", "ip ospf ", "no ip ospf ",
                            "switchport ", "no switchport", "encapsulation ", "standby ", "channel-group "))
            or low == "switchport"
            or _is_shutdown_cmd(low)
            or re.fullmatch(r"no\s+sh(?:u(?:t(?:d(?:o(?:w(?:n)?)?)?)?)?)?", low)
        ):
            if not context.startswith("interface "):
                diagnostics.append(_diagnostic(raw_line, command, "error",
                                               f"{command} is only valid in interface configuration mode.",
                                               "Enter: interface <name>, then retry."))

        if low.startswith(("network ", "no network ", "router-id ", "no router-id",
                           "passive-interface ", "no passive-interface ", "neighbor ", "no neighbor ")):
            if not context.startswith("router "):
                diagnostics.append(_diagnostic(raw_line, command, "error",
                                               f"'{command}' is outside a routing protocol context.",
                                               "Enter router ospf/eigrp/bgp/rip before routing commands."))
            elif context.startswith("router ospf") and low.startswith(("network ", "no network ")) and not re.fullmatch(r"(no )?network (\S+) (\S+) area (\S+)", low):
                diagnostics.append(_diagnostic(raw_line, command, "error",
                                               "Incomplete OSPF network statement.",
                                               "Use: network <network> <wildcard> area <area> (for example network 10.0.12.0 0.0.0.3 area 0)."))

        address_match = re.fullmatch(r"(?:no )?ip address (\S+) (\S+)(?:\s+secondary)?", low)
        if address_match:
            address, mask = address_match.groups()
            if not _valid_ipv4(address):
                diagnostics.append(_diagnostic(raw_line, command, "error",
                                               "Invalid IPv4 address.", "Use a valid IPv4 address such as 10.0.0.1."))
            if not _valid_mask(mask):
                diagnostics.append(_diagnostic(raw_line, command, "error",
                                               "Invalid IPv4 subnet mask.", "Use a subnet mask such as 255.255.255.0."))

        static_route = re.fullmatch(r"(?:no )?ip route (?:vrf \S+ )?(\S+) (\S+) (\S+)(?:\s+.*)?", low)
        if static_route:
            dest, mask, _ = static_route.groups()
            if not _valid_ipv4(dest):
                diagnostics.append(_diagnostic(raw_line, command, "error",
                                               "Invalid static route destination.", "Use a valid IPv4 network such as 10.20.0.0."))
            if not _valid_mask(mask):
                diagnostics.append(_diagnostic(raw_line, command, "error",
                                               "Invalid static route mask.", "Use a valid subnet mask such as 255.255.255.0."))

        ospf_net = re.fullmatch(r"(no )?network (\S+) (\S+) area (\S+)", low)
        if ospf_net and context.startswith("router ospf"):
            _, network, wildcard_or_mask, area_text = ospf_net.groups()
            if not _valid_ipv4(network):
                diagnostics.append(_diagnostic(raw_line, command, "error",
                                               "Invalid OSPF network address.", "Use a valid network IPv4 address."))
            if _valid_mask(wildcard_or_mask) and not wildcard_or_mask.startswith("0"):
                wildcard = _wildcard_from_mask(wildcard_or_mask)
                diagnostics.append(_diagnostic(raw_line, command, "error",
                                               "OSPF wildcard mask used in subnet-mask form.",
                                               f"Replace {wildcard_or_mask} with wildcard {wildcard}."))
            elif not _valid_ipv4(wildcard_or_mask):
                diagnostics.append(_diagnostic(raw_line, command, "error",
                                               "Invalid OSPF wildcard mask.", "Use a wildcard such as 0.0.0.255."))
            try:
                area = int(area_text, 10)
                if not 0 <= area <= 4294967295:
                    raise ValueError
            except ValueError:
                diagnostics.append(_diagnostic(raw_line, command, "error",
                                               "Invalid OSPF area.", "Use an OSPF area between 0 and 4294967295."))

        if context.startswith("router eigrp"):
            eigrp_net = re.fullmatch(r"(?:no )?network (\S+)(?: (\S+))?", low)
            if eigrp_net:
                net_ip, wild = eigrp_net.groups()
                if not _valid_ipv4(net_ip):
                    diagnostics.append(_diagnostic(raw_line, command, "error",
                                                   "Invalid EIGRP network address.", "Use a valid IPv4 network such as 10.0.0.0."))
                if wild and _valid_mask(wild) and not wild.startswith("0"):
                    suggested = _wildcard_from_mask(wild)
                    diagnostics.append(_diagnostic(raw_line, command, "error",
                                                   "EIGRP wildcard mask used in subnet-mask form.",
                                                   f"Replace {wild} with wildcard {suggested}."))
                elif wild and not _valid_ipv4(wild):
                    diagnostics.append(_diagnostic(raw_line, command, "error",
                                                   "Invalid EIGRP wildcard mask.", "Use a wildcard such as 0.0.0.255."))

        if context.startswith("router bgp"):
            bgp_nbr = re.fullmatch(r"(?:no )?neighbor (\S+) remote-as (\S+)", low)
            if bgp_nbr:
                peer_ip, peer_as = bgp_nbr.groups()
                if not _valid_ipv4(peer_ip):
                    diagnostics.append(_diagnostic(raw_line, command, "error",
                                                   "Invalid BGP neighbor IP.", "Use a valid IPv4 address for the BGP neighbor."))
                if not (peer_as.isdigit() and 1 <= int(peer_as) <= 4294967295):
                    diagnostics.append(_diagnostic(raw_line, command, "error",
                                                   "Invalid BGP remote-as number.", "Use an AS number between 1 and 4294967295."))

        router_id_match = re.fullmatch(r"(?:bgp |eigrp )?router-id (\S+)", low)
        if router_id_match and not _valid_ipv4(router_id_match.group(1)):
            diagnostics.append(_diagnostic(raw_line, command, "error",
                                           "Invalid router ID.", "Use a valid IPv4 address."))

        cost_match = re.fullmatch(r"ip ospf cost (\S+)", low)
        if cost_match:
            try:
                cost = int(cost_match.group(1), 10)
                if not 1 <= cost <= 65535:
                    raise ValueError
            except ValueError:
                diagnostics.append(_diagnostic(raw_line, command, "error",
                                               "Invalid OSPF cost.", "Use an OSPF cost from 1 to 65535."))

        default_if = re.fullmatch(r"default\s+(?:interface|int)\s+(.+)", low)
        if default_if:
            target_if = _interface_name(default_if.group(1))
            for device in targets:
                host_interface = _management_interface_for(device)
                if _targets_management_interface(target_if, host_interface):
                    diagnostics.append(_diagnostic(raw_line, command, "error",
                                                   f"Management interface lockout blocked on {device['name']}.",
                                                   f"Do not reset {host_interface}; it carries {device['host']}."))

        if context.startswith("interface ") and not diagnostics:
            safe_on_mgmt = (
                low.startswith(("description ", "desc ", "no description", "no desc", "cdp ", "no cdp ", "lldp ", "no lldp "))
                or re.fullmatch(r"no\s+sh(?:u(?:t(?:d(?:o(?:w(?:n)?)?)?)?)?)?", low)
            )
            if not safe_on_mgmt:
                mgmt = current_interface
                for device in targets:
                    host_interface = _management_interface_for(device)
                    if _targets_management_interface(mgmt, host_interface):
                        diagnostics.append(_diagnostic(raw_line, command, "error",
                                                       f"Management interface lockout blocked on {device['name']}.",
                                                       f"Only safe label/CDP commands are allowed on {host_interface}; it carries {device['host']}."))

        risk = None
        if low == "ip http server":
            risk = ("Warning: enables an insecure HTTP server.",
                    "Prefer HTTPS or remove the HTTP service with no ip http server.")
        elif low in ("no ip ssh version 2", "no service password-encryption", "transport input telnet",
                     "no banner motd", "no logging buffered"):
            risk = ("Warning: this command can weaken security policy.",
                    "Use compliance-aligned settings: SSHv2, password encryption, SSH-only VTY, banner, and logging.")
        elif _is_shutdown_cmd(low) and current_interface:
            risk = (f"Warning: shutting down interface {current_interface}.",
                    "Verify alternate paths before disconnecting this link.")
        elif re.fullmatch(r"no router (?:ospf|eigrp|bgp|rip|isis)(?:\s+\S+)?", low):
            risk = ("Warning: removing a routing protocol process.",
                    "Verify that routing advertisements and backup paths are not needed.")
        if risk:
            diagnostics.append(_diagnostic(raw_line, command, "warning", risk[0], risk[1]))

        for diagnostic in diagnostics:
            result[diagnostic["severity"] + "s"].append(diagnostic)
            for device in targets:
                if not any(d["line"] == raw_line and d["command"] == command for d in result["perDevice"][device["name"]]):
                    result["perDevice"][device["name"]].append(diagnostic)
    result["valid"] = not result["errors"]
    return result


def _strip_trailing_exits(commands):
    trimmed = list(commands)
    while trimmed and trimmed[-1].strip().lower() in ("end", "exit"):
        trimmed.pop()
    return trimmed


def execute_manual_config(device, commands_text):
    validation = validate_manual_config(commands_text, [device])
    if not validation["valid"]:
        raise DeviceError("Manual configuration rejected validation: " +
                          "; ".join(e["message"] for e in validation["errors"]))
    commands = _strip_trailing_exits([c for c in validation["commands"] if c])
    with open_session(device) as session:
        before = compliance.evaluate(session.run("show running-config"))
        output = session.config(commands) if commands else ""
        if re.search(r"%\s*(Invalid input|Incomplete command|Ambiguous command|Command rejected)",
                     output, re.I):
            raise DeviceError("The IOS device rejected the manual configuration command.")
        if commands:
            session.save()
        after = compliance.evaluate(session.run("show running-config"))
    drop = before["score"] - after["score"]
    message = f"Manual configuration applied and saved ({before['score']}% -> {after['score']}% compliance)"
    if drop > 0:
        message += f"; security compliance dropped by {drop}%"
    return {"message": message, "before": before, "after": after,
            "output": output, "warnings": validation["warnings"]}


def execute_manual_show(device, command_text):
    validation = validate_manual_show(command_text)
    if not validation["valid"]:
        raise DeviceError("; ".join(e["message"] for e in validation["errors"]))
    with open_session(device) as session:
        output = "\n".join(session.run(command) for command in validation["commands"])
    return {"message": "Manual show/ping commands completed.", "output": output,
            "commands": validation["commands"]}


def execute_manual_cli(device, command_text):
    validation = validate_manual_cli(command_text, [device])
    if not validation["valid"]:
        raise DeviceError("; ".join(error["message"] for error in validation["errors"]))
    outputs = []
    before = after = None
    config_commands = _strip_trailing_exits([c for c in validation["configCommands"] if c])
    if config_commands:
        with store.lock:
            cached = store.state.get("audit", {}).get(device["name"])
        if cached and "score" in cached:
            before = cached
    with open_session(device) as session:
        if config_commands:
            output = session.config(config_commands)
            outputs.append(output)
            if re.search(r"%\s*(Invalid input|Incomplete command|Ambiguous command|Command rejected)",
                         output, re.I):
                raise DeviceError("The IOS device rejected a manual configuration command.")
            session.save()
            after = compliance.evaluate(session.run("show running-config"))
            brief = session.run("show ip interface brief")
            cdp = session.run("show cdp neighbors detail")
            interfaces = facts.parse_interfaces(brief)
            mgmt_if = facts._management_interface(interfaces, device["host"])
            neighbors = facts.parse_cdp(cdp)
            if mgmt_if:
                neighbors = [n for n in neighbors if n["local_interface"] != mgmt_if]
            with store.lock:
                store.state["audit"][device["name"]] = after
                existing = dict(store.state["facts"].get(device["name"]) or {})
                existing.update({
                    "name": device["name"],
                    "reachable": True,
                    "role": device.get("role", existing.get("role", "router")),
                    "mgmt_ip": device["host"],
                    "mgmt_interface": mgmt_if,
                    "interfaces": interfaces,
                    "neighbors": neighbors,
                    "collected_at": store.now_iso(),
                })
                store.state["facts"][device["name"]] = existing
        for command in validation["showCommands"]:
            outputs.append(session.run(command))
    drop = (before["score"] - after["score"]) if before and after else 0
    message = "Manual commands completed."
    if after:
        if before:
            message = f"Configuration saved ({before['score']}% -> {after['score']}% compliance)"
            if drop > 0:
                message += f"; compliance dropped by {drop}%"
        else:
            message = f"Configuration saved ({after['score']}% compliance)"
    return {"message": message, "before": before, "after": after,
            "output": "\n".join(output for output in outputs if output),
            "mode": validation["mode"], "warnings": validation["warnings"]}


def command_reference():
    return {
        "config": [
            "router ospf 1\n network 10.0.12.0 0.0.0.3 area 0",
            "router eigrp 100\n no auto-summary\n network 10.0.0.0 0.255.255.255",
            "router bgp 65001\n neighbor 10.0.12.2 remote-as 65002",
            "router rip\n version 2\n no auto-summary\n network 10.0.0.0",
            "ip route 192.168.100.0 255.255.255.0 10.0.12.2",
            "vlan 10\n name USERS",
            "interface GigabitEthernet0/1\n description Uplink",
        ],
        "show": [
            "show running-config",
            "show ip interface brief",
            "show ip route",
            "show ip protocols",
            "show ip ospf neighbor",
            "show ip eigrp neighbors",
            "show ip bgp summary",
            "show vlan brief",
            "show cdp neighbors detail",
            "show lldp neighbors detail",
            "ping 10.0.12.2",
        ],
    }
