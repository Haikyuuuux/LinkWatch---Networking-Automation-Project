# LinkWatch (Network Automation Project)

Cisco IOS / IOSvL2 network monitoring, topology discovery, OSPF & interface CRUD automation, compliance auditing, and configuration backup/restore system.

- **Backend:** Python 3.10+, Flask 3.x, Netmiko 4.x (Paramiko), Jinja2 (`SandboxedEnvironment`), `python-dotenv`
- **Frontend:** Server-rendered HTML template (`frontend/templates/index.html`) + vanilla CSS/JavaScript SPA (`frontend/static/`)
- **Target devices:** Cisco IOSv routers and IOSvL2 switches (`cisco_ios`)

## Execution modes

| Mode (`NETPILOT_MODE`) | Driver | Transport |
| --- | --- | --- |
| `simulation` (default) | `backend/drivers/simulator.py` | In-memory Cisco IOS state machine (CDP, OSPF Area 0, static routes, interfaces, fault injection) |
| `live` | `backend/drivers/live.py` | Netmiko SSH (`ConnectHandler`) to real or EVE-NG IOS nodes |

Both drivers expose an identical session interface (`run(command)`, `config(lines)`, `save()`) via `drivers.open_session(device)`.

## Installation & setup

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
```

Linux / macOS:
```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

### Environment variables (`.env`)

| Variable | Default | Description |
| --- | --- | --- |
| `NETPILOT_MODE` | `simulation` | `simulation` or `live` |
| `NETPILOT_HOST` / `NETPILOT_PORT` | `127.0.0.1` / `5000` | Flask HTTP bind address and port |
| `FLASK_DEBUG` | `false` | Enables Flask debug mode when `true`/`1` |
| `NETPILOT_<REF>_USERNAME` / `PASSWORD` / `SECRET` | unset | SSH credentials matched to each device's `credentials` key in `data/inventory.json` |
| `SSH_CONN_TIMEOUT` / `SSH_READ_TIMEOUT` | `10` / `30` | Netmiko SSH connect and command read timeouts (seconds) |
| `SSH_PROBE_TIMEOUT` | `1.5` | TCP port-22 reachability probe timeout (seconds) |
| `CONFIG_MONITOR_INTERVAL` | `60` | Server-side running-config snapshot interval (minimum `30` seconds) |
| `MAX_WORKERS` | `8` | Maximum concurrent worker threads per background job |
| `SIM_DELAY` | `0.6` | Simulated per-command latency in seconds |
| `MANUAL_MINUTES_PER_DEVICE` | `3` | Baseline manual-time multiplier used in timing comparisons |
| `POLICY_NTP_SERVER` / `POLICY_BANNER` | `192.168.56.1` / text | Target values used by compliance remediation and templates |

## Running

- **Web console & REST API:**
  ```powershell
  python -m backend.app
  ```
  Serves the UI and JSON API on `http://127.0.0.1:5000`.

- **Interactive terminal CLI:**
  ```powershell
  python -m backend.cli
  ```
  Runs validated basic IOS (`1–9`) and OSPF (`10–15`) CRUD operations sequentially against `data/inventory.json`.

- **Unit tests:**
  ```powershell
  .\.venv\Scripts\python.exe -m unittest discover -s tests -v
  ```

## Project structure

```text
NetPilot/
├── backend/
│   ├── app.py                  Flask app factory, config-watcher startup
│   ├── api.py                  HTTP endpoints and background job dispatch
│   ├── cli.py                  Sequential terminal CRUD interface
│   ├── config.py               Environment configuration (.env)
│   ├── jobs.py                 ThreadPoolExecutor job runner and status tracking
│   ├── store.py                Thread-safe in-memory state + data/history.jsonl
│   ├── drivers/
│   │   ├── __init__.py         DeviceError and open_session() router
│   │   ├── live.py             Netmiko SSH driver + legacy IOSv SSH kex fallback
│   │   └── simulator.py        In-memory IOS simulator (CDP, OSPF, routes, outages)
│   └── services/
│       ├── backup.py           .txt/.cfg snapshot storage, unified diff, scoped restore
│       ├── changes.py          Sandboxed Jinja templates + scoped rollback plans
│       ├── compliance.py       7-rule IOS hardening audit and remediation
│       ├── config_watch.py     Background running-config watcher with secret redaction
│       ├── crud.py             Validated OSPF, static-route, and interface operations
│       ├── facts.py            Version, interface, and CDP topology parser
│       ├── inventory.py        data/inventory.json loader and selector
│       ├── monitor.py          TCP/22 SSH availability prober
│       └── reachability.py     ICMP reachability matrix and OSPF neighbor parser
├── frontend/
│   ├── templates/index.html    Single-page NOC dashboard layout
│   └── static/
│       ├── css/style.css       Light/dark theme tokens and responsive layout
│       └── js/app.js           API polling, SVG topology workspace, Operations & diff UI
├── data/
│   ├── inventory.json          Managed device inventory
│   ├── backups/<device>/       Timestamped running-config snapshots (.txt / .cfg)
│   ├── config_monitor_*.json   Persistent running-config baselines and alert diffs
│   └── history.jsonl           Append-only event log
├── lab/configs/                IOSv / IOSvL2 starter configurations (R1–R4, SW1)
├── docs/DOCUMENTATION.md       Detailed architecture, subsystem, and API reference
└── tests/                      Unit and Flask API test suite
```

## Core technical capabilities

- **Monitoring & discovery:** Probes SSH availability (`TCP/22` in live mode, in-memory state in simulation) every `10s`; triggers deduplicated `facts.collect` + `build_topology` discovery every `30s` and on recovery. Server-side `config_watch` polls `show running-config` every `60s`, redacts secrets, stores baselines, and records unified diffs + compliance impact.
- **OSPF & IOS CRUD (`crud.py`, `changes.py`):**
  - **OSPF:** Advertise/remove OSPF networks (CIDR-to-wildcard conversion), inspect `show ip ospf neighbor` and `show ip ospf interface brief`, tune `ip ospf cost`, toggle `passive-interface`, and update `router-id`.
  - **Basic IOS & templates:** Manage `Loopback0`, static IPv4 routes, interface descriptions, administrative `shutdown`/`no shutdown` (blocking the management interface), and bulk templates (`loopback`, `ntp`, `banner`, `logging`, `mgmt_description`) with per-template rollback.
  - All mutating writes run `save_config` and read back `show running-config` for verification; all operations support pre-execution command preview.
- **Topology & Device Inspector:** Renders an interactive SVG CDP graph with draggable nodes, link-state retention when CDP drops, parallel-link curving, and per-device inspection of interfaces, `router ospf` config, and redacted `show running-config`.
- **Backups & scoped restore:** Normalizes volatile IOS headers, computes line-numbered diffs, and supports restoring supported global/interface settings after automatically saving a pre-restore safety snapshot.

See [`docs/DOCUMENTATION.md`](docs/DOCUMENTATION.md) for the full module and HTTP API specification.
