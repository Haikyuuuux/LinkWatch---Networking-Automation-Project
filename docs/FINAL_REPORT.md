# LinkWatch Network Automation Project Report

**Student:** Abuloc, Haiko Jay
             Gencianos, Mary Anne
             Econ, Angelo
             Formentera, Luis Bryan
             Toong, Alfonz Vienne 
**Course / section:** BSIT - 3B 
**Instructor:** Arvin Lauron 
**Submission date:** December, 2026

## Project summary

LinkWatch is a Python network-automation project for a small Cisco IOSv / IOSvL2 lab. Its Flask dashboard includes a
Create, Read, Update, and Delete interface, with an optional interactive terminal menu. Both use the same inventory and
device-session layer, which can run against an in-memory simulator or real devices over SSH.

The project automates device reads and configuration changes, verifies writes by reading the running configuration
again, saves changes, and reports failures per device. The dashboard adds live monitoring with clickable KPI tiles,
interactive CDP topology discovery with a Device Inspector (ports, OSPF config, and redacted running-config), compliance,
backups with line-numbered diffs, reachability checks, scoped rollback, and report export.

## Network topology

```text
Management network: 192.168.56.0/24 (VirtualBox host-only / EVE-NG Cloud0)
PC .1 ── Cloud0 ── R1 .11   R2 .12   R3 .13   SW1 .14

R1 Gi0/1 ── R2 Gi0/1   10.0.12.0/30
R1 Gi0/2 ── R3 Gi0/1   10.0.13.0/30
R2 Gi0/2 ── R3 Gi0/2   10.0.23.0/30
R1 Gi0/3 ── SW1 Gi0/1  10.0.14.0/30
OSPF area 0 runs on the router-to-router and router-to-switch links.
```

The live lab is described in [EVE-NG_VIRTUALBOX_GUIDE.md](./EVE-NG_VIRTUALBOX_GUIDE.md). The actual `.unl` lab file must
be saved or exported from the student's EVE-NG installation.

## CRUD features

Open **Operations** in the GUI, or run `python -m backend.cli` from the project directory. Both interfaces support
selecting one or more inventory devices (with **All**, **Routers**, **Switches**, and **None** target presets in the GUI)
and focus on **OSPF routing (`router ospf 1`, Area 0)** while retaining basic IOS CLI operations. Every CRUD action and
bulk template supports **Preview IOS commands**, and the GUI keeps a rollback control for the latest template change.

| Category | OSPF & routing operations | Basic CLI & template operations |
| --- | --- | --- |
| Create | Advertise an OSPF network (`network <net> <wild> area <area>`) | Create Loopback0 from inventory (template); add a static IPv4 route |
| Read | Inspect OSPF neighbors (`show ip ospf neighbor`); inspect OSPF interfaces (`show ip ospf interface brief`) | Show interface status (`show ip interface brief`); show routing table (`show ip route`); save a `.txt` backup |
| Update | Set OSPF interface cost (`ip ospf cost`); toggle OSPF `passive-interface`; set OSPF `router-id` | Change interface description; set interface admin state; bulk templates (NTP, banner, log buffer, management labels) |
| Delete | Remove an OSPF network (`no network ...`) | Remove a Loopback interface; remove a static IPv4 route |

Inputs are validated before commands are sent (for example, CIDR prefixes in OSPF network actions are converted to Cisco
wildcard masks). Configuration changes are saved and checked with a `show running-config` read-back. Deletes require typing
`DELETE`; both interfaces block shutting down the interface carrying the device management IP. The GUI runs background
jobs with per-device results (auto-expanding CLI output for read actions); the terminal menu preserves options `1–9` for
basic CLI commands and `10–15` for OSPF operations sequentially.

## Security baseline and drift demonstration

The active starter configurations use placeholders for the local-user and enable secrets; replace them with strong
secrets before pasting and keep runtime credentials in `.env`. The starter baseline enables SSHv2 and SSH-only VTY
access, disables HTTP, enables password encryption, and configures a login banner, NTP, and local logging.

The simulator starts with the same seven compliance policies passing. The explicit **Drift** action introduces unsafe
settings for the audit-and-remediation demonstration; it is not part of the starter configuration. Do not use drift or
CRUD writes on a production network.

## Sample simulation output

The following excerpt was produced by running the terminal interface against its simulation driver; the GUI uses the same
services. It is not evidence of live-device execution:

```text
NetPilot CRUD CLI - SIMULATION mode
[OK] R1: Loopback0 created and verified
[OK] R1: Static route 203.0.113.0/24 via 192.0.2.1 created and verified
[OK] R1: Routing table read
S    203.0.113.0/24 [1/0] via 192.0.2.1
WARNING: delete route 203.0.113.0/24 via 192.0.2.1 on R1 will be saved to startup-config.
Type DELETE to confirm: [OK] R1: Static route 203.0.113.0/24 via 192.0.2.1 deleted and verified
[OK] R1: Loopback0 deleted and verified
```

## Challenges and solutions

* **Slow lab responses:** operations reuse one SSH session per device and send only the necessary read, configuration,
  save, and verification commands. The CLI works sequentially and reports each device independently.
* **Risky configuration changes:** commands are selected from fixed operations; values are validated; delete requires
  confirmation; writes are saved and read back. The management interface cannot be shut down through either interface.
* **Simulation/live differences:** both modes use the same session API. Simulation tests exercise the supported command
  paths, but Cisco image output and real SSH behavior still require validation in the actual EVE-NG lab.
* **Backup format and recovery:** new backups use timestamped `.txt` files; older `.cfg` backups remain readable. The GUI restores supported changes from a selected snapshot, saves a pre-restore backup, and verifies the result. Management-interface changes and unsupported IOS differences are refused.

## Validation and remaining submission work

The test suite is run with:

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

The suite covers simulated OSPF and basic CLI CRUD operations, command preview, confirmation, management-interface
protection, hardened baseline compliance, drift remediation, legacy backup reads, saved-backup restoration, redacted
device configuration retrieval, and GUI CRUD API behavior. The latest run completed **27 tests successfully**.
**Live CRUD execution has not been verified.** Before submission:

1. Replace both secret placeholders in each active starter config; do not share completed credential files.
2. Build and save/export the `.unl` lab in EVE-NG, then test SSH and each CRUD action against the actual nodes.
3. Add the finished project and this report to the required Git repository and fill in the submission details above.
