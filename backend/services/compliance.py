"""Security / hygiene policy: audit, drift injection (demo) and automatic remediation."""
import re
from dataclasses import dataclass
from typing import Callable

from ..config import Config
from ..drivers import DeviceError, open_session
from ..store import lock, now_iso, state


def _vty_ok(cfg):
    blocks = re.findall(r"^line vty[^\n]*\n((?: [^\n]*\n?)*)", cfg, re.M)
    return bool(blocks) and all(re.search(r"^ transport input ssh\s*$", b, re.M) for b in blocks)


@dataclass
class Rule:
    id: str
    title: str
    why: str
    severity: str
    check: Callable[[str], bool]
    fix: Callable[[], list]


def rules():
    return [
        Rule("ssh2", "SSH version 2 only", "SSH v1 has known weaknesses.", "high",
             lambda c: bool(re.search(r"^ip ssh version 2\s*$", c, re.M)), lambda: ["ip ssh version 2"]),
        Rule("vty_ssh", "VTY lines allow SSH only", "Telnet sends passwords in clear text.", "high", _vty_ok,
             lambda: ["line vty 0 4", "transport input ssh", "exit"]),
        Rule("no_http", "HTTP server disabled", "An unused web server is extra attack surface.", "medium",
             lambda c: not re.search(r"^ip http server\s*$", c, re.M), lambda: ["no ip http server"]),
        Rule("pw_enc", "Password encryption on", "Stops casual reading of passwords in the config.", "medium",
             lambda c: bool(re.search(r"^service password-encryption\s*$", c, re.M)),
             lambda: ["service password-encryption"]),
        Rule("banner", "Login banner set", "A legal warning banner is standard policy.", "low",
             lambda c: bool(re.search(r"^banner (motd|login) ", c, re.M)),
             lambda: [f"banner motd #{Config.POLICY_BANNER}#"]),
        Rule("ntp", "NTP server configured", "Accurate time is needed to correlate logs.", "medium",
             lambda c: bool(re.search(r"^ntp server \S+", c, re.M)),
             lambda: [f"ntp server {Config.POLICY_NTP_SERVER}"]),
        Rule("logging", "Local log buffer enabled", "Keeps recent events on the device.", "low",
             lambda c: bool(re.search(r"^logging buffered \d+", c, re.M)), lambda: ["logging buffered 16384"]),
    ]


def rules_meta():
    return [{"id": r.id, "title": r.title, "why": r.why, "severity": r.severity, "fix": r.fix()} for r in rules()]


def evaluate(cfg):
    results = {r.id: bool(r.check(cfg)) for r in rules()}
    passed = sum(results.values())
    return {"results": results, "passed": passed, "total": len(results),
            "score": round(passed * 100 / len(results)), "checked_at": now_iso()}


def audit_device(device):
    with open_session(device) as s:
        cfg = s.run("show running-config")
    result = evaluate(cfg)
    with lock:
        state["audit"][device["name"]] = result
        state["audit_at"] = now_iso()
    failed = [k for k, ok in result["results"].items() if not ok]
    result["message"] = f"score {result['score']}% ({len(failed)} issue(s))"
    return result


def mark_failed(device, message):
    with lock:
        state["audit"][device["name"]] = {"error": message, "checked_at": now_iso()}


def _vty_fix_lines(cfg):
    headers = re.findall(r"^(line vty[^\n]*)$", cfg or "", re.M)
    targets = [h.strip() for h in headers] or ["line vty 0 4"]
    lines = []
    for header in targets:
        lines.extend([header, "transport input ssh", "exit"])
    return lines


def remediate_device(device):
    """Fix every failed rule in one session, save, then re-audit."""
    with open_session(device) as s:
        before_cfg = s.run("show running-config")
        before = evaluate(before_cfg)
        todo = [r for r in rules() if not before["results"][r.id]]
        if todo:
            lines = []
            for r in todo:
                lines.extend(_vty_fix_lines(before_cfg) if r.id == "vty_ssh" else r.fix())
            out = s.config(lines)
            if re.search(r"%\s*Invalid input|Incomplete command|Command rejected", out, re.I):
                raise DeviceError("The device rejected one of the fix commands.")
            s.save()
        after = evaluate(s.run("show running-config"))
    with lock:
        state["audit"][device["name"]] = after
        state["audit_at"] = now_iso()
    return {"before": before["score"], "after": after["score"], "fixed": [r.id for r in todo],
            "message": f"{before['score']}% -> {after['score']}% ({len(todo)} fix(es))"}


DRIFT_LINES = ["ip http server", "no service password-encryption", "no ip ssh version 2",
               "line vty 0 4", "transport input telnet ssh", "exit"]


def inject_drift(device):
    """DEMO TOOL: make risky changes, as a careless engineer might."""
    with open_session(device) as s:
        s.config(DRIFT_LINES)
    with lock:
        state["audit"].pop(device["name"], None)
    return {"message": "risky changes applied (HTTP on, telnet on, SSHv2 off, password encryption off)"}
