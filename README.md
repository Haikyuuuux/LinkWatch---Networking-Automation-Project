# LinkWatch — Automated Cisco IOS Network Management & CRUD Platform

**LinkWatch** is a Python network automation and monitoring web platform built with **Flask** and **Netmiko** for managing **any Cisco IOS router or switch topology** (OSPF, EIGRP, BGP, RIP, Static routing, or pure Layer 2 VLAN/trunk switching).

- **Course:** Networking 2: Automated Network (CRUD) — BSIT 3B
- **Instructor:** Arvin Lauron
- **Team:** Abuloc, Haiko Jay · Gencianos, Mary Anne · Econ, Angelo · Formentera, Luis Bryan · Toong, Alfonz Vienne
- **Stack:** Python 3, Flask, Netmiko 4.x (Paramiko), Jinja2 (`SandboxedEnvironment`), `python-dotenv`, Vanilla HTML/CSS/JS

---

## 1. What LinkWatch Does

- **Multi-Device CRUD Automation:** Reads devices from `data/inventory.json` and runs validated **Create, Read, Update, and Delete** operations across one or multiple devices in parallel over SSH.
- **Topology- & Protocol-Agnostic:** Discovers any Cisco IOS topology dynamically via **CDP** (with **LLDP** fallback), filters out shared management-bridge (`Cloud0` / `Gi0/0`) noise, and auto-detects active routing protocols (**OSPF, EIGRP, BGP, RIP, Static, or Connected/L2**).
- **1-Click Lab Switcher:** Save, create, and switch between multiple lab profiles (`data/labs/*.json`) directly in the **Devices** tab without mixing old devices or stale links.
- **Smart Configure Console:** Multi-device Cisco IOS command runner with **live typo detection** (e.g., `inter` → *"Did you mean `interface`?"*), wildcard-vs-subnet-mask checks, anti-lockout protection, command preview, automatic `save_config()`, and instant Map/Inspector refresh.
- **Security Compliance & Auto-Remediation:** Audits 7 Cisco IOS hardening rules and fixes all failures (across all `line vty` blocks) in one click.
- **Backups, Diff, Safe Restore & Drift Watcher:** Archives timestamped `.txt` running-configs, displays line-numbered diffs, takes an automatic pre-restore safety snapshot before restoring, and watches for out-of-band config changes with secrets hidden as `<redacted>`.
- **Dual Mode:** Connects to real EVE-NG Cisco IOSv / IOSvL2 nodes (`live`) or runs an in-memory Cisco simulator (`simulation`) for offline testing and fallback demos.

---

## 2. System Structure & Virtual Lab Connection

### Layered System Structure

```mermaid
flowchart TB
    subgraph L1["1. Presentation Layer (frontend/)"]
        UI["5-Tab LinkWatch Web Console<br/>Devices · Map · Security · Configure · Backups"]
    end

    subgraph L2["2. API & Concurrency Layer (backend/)"]
        API["Flask REST API (api.py)"]
        JOBS["Parallel Job Runner (jobs.py · ThreadPoolExecutor)"]
        STORE["Shared State & Event Log (store.py)"]
    end

    subgraph L3["3. Automation Services Layer (backend/services/)"]
        S1["inventory.py · monitor.py"]
        S2["facts.py · reachability.py"]
        S3["manual_cli.py · crud.py · changes.py"]
        S4["compliance.py · backup.py · config_watch.py"]
    end

    subgraph L4["4. Driver & Storage Layer (backend/drivers/ & data/)"]
        LIVE["Netmiko SSH Driver (live.py + per-host lock)"]
        SIM["Offline IOS Simulator (simulator.py)"]
        DATA["JSON Inventory, Lab Profiles, .txt Backups & Drift Baselines (data/)"]
    end

    L1 <-->|HTTP JSON / 350ms Job Polling| L2
    L2 --> L3
    L3 --> LIVE
    L3 --> SIM
    L3 <--> DATA
```

| Layer | Components | Responsibility |
| --- | --- | --- |
| **1. Presentation Layer** | `frontend/templates/index.html`, `app.js`, `style.css` | 5-tab NOC dashboard, interactive SVG topology map, Device Inspector, live command validation feedback, diff viewer, and HTML report export |
| **2. API & Concurrency Layer** | `backend/app.py`, `api.py`, `jobs.py`, `store.py`, `config.py` | REST endpoints, async multi-device execution (`ThreadPoolExecutor`), thread-safe state management, and `.env` configuration |
| **3. Automation Services Layer** | `backend/services/*.py` | Device inventory & Lab Switcher, TCP/22 monitoring, CDP/LLDP discovery, ping/routing health, IOS validation & CRUD, 7-rule security audit/fix, backups/restore, and drift watching |
| **4. Driver & Storage Layer** | `backend/drivers/live.py`, `simulator.py`, `data/` | Unified session interface (`run`, `config`, `save`) over Netmiko SSH or offline simulation, plus persistent JSON profiles, `.txt` backups, and history logs |

### How LinkWatch Connects to VirtualBox + EVE-NG

```mermaid
flowchart LR
    B["Browser<br/>http://127.0.0.1:5000"]
    FL["LinkWatch Backend<br/>Windows PC: 192.168.56.1"]
    VB["VirtualBox Host-Only Adapter<br/>192.168.56.0/24<br/>(Promiscuous: Allow All)"]
    EVE["EVE-NG VM<br/>Management(Cloud0) / pnet0"]
    DEV["Cisco IOSv / IOSvL2 Nodes<br/>Gi0/0: 192.168.56.x (SSH TCP/22)"]

    B <-->|HTTP JSON| FL
    FL <-->|SSH TCP/22| VB
    VB <-->|L2 Bridge| EVE
    EVE <--> DEV
```

1. **VirtualBox VM Settings:** Enable **Nested VT-x/AMD-V** (disable Windows Hyper-V if greyed out: `bcdedit /set hypervisorlaunchtype off`), allocate ≥ 8 GB RAM, and attach Adapter 1 to **Host-Only Adapter** (`192.168.56.1/24`) with **Promiscuous Mode: Allow All**.
2. **EVE-NG Management Bridge:** Add a **`Management(Cloud0)`** network object and connect `Gi0/0` of every router/switch to `Cloud0` using unique IPs in `192.168.56.x` (outside VirtualBox's `.101–.254` DHCP range).
3. **Minimal Device Bootstrap:** Each router/switch in EVE-NG only needs a minimal SSH bootstrap so LinkWatch can reach it — everything else (interfaces, VLANs, trunks, routing, security) can be configured directly inside the LinkWatch **Configure** tab:
   ```text
   enable
   configure terminal
   hostname <DEVICE_NAME>
   ip domain-name lab.local
   no ip domain-lookup
   username netadmin privilege 15 secret <YOUR_PASSWORD>
   crypto key generate rsa modulus 2048
   ip ssh version 2
   cdp run
   interface GigabitEthernet0/0
    description MGMT
    no switchport                     ! (include on IOSvL2 switches only)
    ip address 192.168.56.x 255.255.255.0
    no cdp enable
    no shutdown
   exit
   line vty 0 4
    login local
    transport input ssh
   end
   write memory
   ```
4. **Switching Topologies:** Stop the previous lab in EVE-NG before starting a new lab (to avoid CPU/RAM exhaustion and IP conflicts on `Cloud0`), pick or create the lab in **Devices → Lab Switcher**, and click **Map → Fresh discover**.

---

## 3. Core CRUD Operations & Technical Constraints

LinkWatch reads its active device inventory from external JSON (`data/inventory.json`) and implements all four CRUD categories using Netmiko:

| Operation | Netmiko Method | Implemented Actions | Code Reference |
| --- | --- | --- | --- |
| **Create** | `send_config_set()` | Create `Loopback0` with IP; Create static IPv4 route; Advertise OSPF / EIGRP / BGP / RIP networks; Create Switch VLANs | `backend/services/crud.py`, `manual_cli.py` → `drivers/live.py` |
| **Read** | `send_command()` | Interface status (`show ip interface brief`); Routing table (`show ip route`); Timestamped `.txt` running-config backups; Active routing neighbors (OSPF/EIGRP/BGP/RIP); VLAN database (`show vlan brief`) | `backend/services/crud.py`, `backup.py`, `reachability.py` → `drivers/live.py` |
| **Update** | `send_config_set()` | Interface descriptions; Interface admin state (`shutdown`/`no shutdown`); OSPF interface cost, passive-interface & Router ID | `backend/services/crud.py`, `manual_cli.py` → `drivers/live.py` |
| **Delete** | `send_config_set()` | Remove Loopbacks (`no interface LoopbackX`); Delete static routes (`no ip route ...`); Remove routing networks (`no network ...`); Delete Switch VLANs (`no vlan X`) | `backend/services/crud.py`, `manual_cli.py` → `drivers/live.py` |

### Technical Constraints
- **Error Handling (`try / except / finally`):** `backend/drivers/live.py` catches `NetmikoTimeoutException`, `NetmikoAuthenticationException`, `ReadTimeout`, `SSHException`, and `OSError` cleanly. One unreachable or misconfigured device fails gracefully without crashing LinkWatch or stopping other devices.
- **Configuration Persistence (`save_config()`):** Every Create, Update, Delete, remediation, manual config push, and backup restore automatically executes `save_config()` (`write memory`) so changes survive a reload.
- **Automatic Verification (`show` Read-Back):** Right after `save_config()`, LinkWatch runs `show running-config` (or `show vlan brief` for VLANs) to verify the live state change and raises an error if read-back does not confirm it.

---

## 4. Backend Logic Overview

- **Netmiko SSH Driver (`backend/drivers/live.py`):** Exposes `run()`, `config()`, and `save()`. Uses a **per-device SSH lock** (`_host_lock`) so background drift checks never collide with live user commands, re-enables legacy IOSv SSH algorithms (`_allow_legacy_ssh`), sets `read_timeout_override` / `blocking_timeout`, and uses `cmd_verify=False` for fast, reliable multi-line pushes.
- **Parallel Job Engine (`backend/jobs.py`, `backend/api.py`):** Runs multi-device actions in a `ThreadPoolExecutor`, returning HTTP `202 {job_id}` immediately while the UI polls `GET /api/jobs/<job_id>` every `350 ms`.
- **Lightweight Availability Monitor (`backend/services/monitor.py`):** Probes TCP port 22 in parallel (up to 16 sockets) with `SO_LINGER` TCP RST so Cisco IOSv releases VTY slots immediately. Also pre-checks reachability before discovery, manual CLI, and drift scans so offline devices skip fast.
- **CDP/LLDP Topology Discovery (`backend/services/facts.py`):** Parses `show version`, `show ip interface brief`, and `show cdp neighbors detail` (falling back to `show lldp neighbors detail`). Normalizes interface names (`Gi`/`Fa`/`Et`/`Se`/`Te`), filters out management-port (`Cloud0` / `Gi0/0`) neighbors, matches custom LinkWatch names to real IOS hostnames/IPs, retains down links in red (`LINK DOWN`), and supports `Fresh discover`.
- **Multi-Protocol Reachability (`backend/services/reachability.py`):** Runs a full-mesh ICMP ping matrix with per-ping fault isolation, then queries `show ip protocols` + `show ip route summary` to dynamically read **OSPF, EIGRP, BGP, RIP, Static, or Connected/L2** state.
- **Live Validation & Configure (`backend/services/manual_cli.py`):** Classifies `READ-ONLY`, `CONFIG`, and `CONFIG + CHECK` modes; tracks IOS config context (`interface`, `router`, `vlan`, `line`); catches misspelled IOS keywords with suggestions (`difflib`) without cascading errors; catches OSPF/EIGRP wildcard mistakes; blocks `reload`/`erase`/`conf t`/`wr mem`; blocks management-interface lockouts; and refreshes `facts` + Map immediately after config pushes.
- **Security Compliance (`backend/services/compliance.py`):** Audits 7 Cisco IOS rules (`ip ssh version 2`, SSH-only across *all* `line vty` blocks such as `0 4` and `5 15`, `no ip http server`, `service password-encryption`, `banner motd`, `ntp server`, `logging buffered`) and remediates all failures in one session.
- **Backups, Safe Restore & Drift Watcher (`backend/services/backup.py`, `config_watch.py`):** Writes clean UTC-stamped `.txt` snapshots to `data/backups/<device>/`, renders line-numbered unified diffs, automatically creates a pre-restore safety backup before restoring, and hashes running-configs (`SHA-256`) every 2 minutes to alert on out-of-band drift with secrets redacted as `<redacted>`.
- **Lab Profiles (`backend/services/inventory.py`):** Keeps `data/inventory.json` as the active lab and syncs edits automatically with `data/labs/<id>.json`.

---

## 5. File Directory Structure

```text
LinkWatch/
├── backend/
│   ├── __init__.py             Package initializer
│   ├── app.py                  Flask app factory and background drift-watcher startup
│   ├── api.py                  REST API routes and background job dispatch
│   ├── config.py               Environment settings loaded from .env
│   ├── jobs.py                 ThreadPoolExecutor parallel job runner
│   ├── store.py                Thread-safe shared state + data/history.jsonl
│   ├── drivers/
│   │   ├── __init__.py         DeviceError and open_session() router
│   │   ├── live.py             Netmiko SSH driver, error handling & per-host lock
│   │   └── simulator.py        In-memory Cisco IOS simulator (offline fallback)
│   └── services/
│       ├── __init__.py         Services package initializer
│       ├── inventory.py        Inventory CRUD and Lab Switcher (data/labs/*.json)
│       ├── monitor.py          Fast parallel TCP/22 availability prober
│       ├── facts.py            CDP/LLDP topology discovery & Cloud0 filtering
│       ├── reachability.py     ICMP ping matrix & multi-protocol routing detection
│       ├── manual_cli.py       IOS typo/safety validator & Configure tab runner
│       ├── crud.py             Validated CRUD operations (Loopback, Route, OSPF, VLAN)
│       ├── changes.py          Sandboxed Jinja2 templates + rollback plans
│       ├── compliance.py       7-rule IOS hardening audit & multi-VTY remediation
│       ├── backup.py           Timestamped .txt backups, unified diffs & safe restore
│       └── config_watch.py     Background SHA-256 drift watcher & secret redaction
├── frontend/
│   ├── templates/
│   │   └── index.html          5-tab LinkWatch NOC dashboard (Devices, Map, Security, Configure, Backups)
│   └── static/
│       ├── css/
│       │   └── style.css       Light/dark NOC theme & responsive layout
│       ├── img/
│       │   ├── favicon.svg             Browser tab icon
│       │   └── network-background.png  Background artwork asset
│       └── js/
│           └── app.js          SPA state, SVG topology workspace, Inspector & report export
├── data/
│   ├── inventory.json          Currently active lab inventory
│   ├── labs/                   Saved lab profile JSON files for the Lab Switcher
│   ├── backups/<device>/       Timestamped running-config snapshots (.txt)
│   ├── config_monitor_live.json        Live mode drift baselines & alerts
│   ├── config_monitor_simulation.json  Simulation mode drift baselines & alerts
│   └── history.jsonl           Append-only activity event log
├── lab/                        EVE-NG starter & minimal SSH bootstrap configs (.txt)
├── tests/
│   ├── test_cli_crud.py        CRUD, backup/restore & GUI API tests
│   └── test_new_features.py    Discovery, multi-protocol, validation, lab switcher & SSH tests
├── .env                        Local environment config & SSH credentials (git-ignored)
├── .env.example                Environment variable template
├── .gitignore                  Git ignore rules (.env, __pycache__, etc.)
├── requirements.txt            Python dependencies
└── README.md                   Complete project documentation
```

---

## 6. Installation, Configuration & Running

### Setup
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
```

### Environment Variables (`.env`)

| Variable | Default | Description |
| --- | --- | --- |
| `NETPILOT_MODE` | `simulation` | `live` (EVE-NG SSH) or `simulation` (offline) |
| `NETPILOT_HOST` / `NETPILOT_PORT` | `127.0.0.1` / `5000` | Flask bind address and port |
| `NETPILOT_LAB_USERNAME` / `PASSWORD` / `SECRET` | unset | SSH credentials matched to `"credentials": "LAB"` in `inventory.json` |
| `SSH_CONN_TIMEOUT` / `SSH_READ_TIMEOUT` | `30` / `90` | Netmiko connect and command read timeouts (seconds) |
| `SSH_BANNER_TIMEOUT` / `SSH_PROBE_TIMEOUT` | `20` / `5.0` | SSH banner wait and TCP/22 probe timeout (seconds) |
| `AUTO_MONITOR_INTERVAL` | `20` | TCP/22 availability poll interval (seconds, min `10`) |
| `AUTO_DISCOVERY_INTERVAL` | `180` | Background topology refresh cadence (seconds, min `60`) |
| `CONFIG_MONITOR_INTERVAL` | `120` | Background config-drift scan interval (seconds, min `60`) |
| `MAX_WORKERS` | `2` | Max concurrent SSH sessions per job (tuned for VirtualBox IOSv) |
| `POLICY_NTP_SERVER` / `POLICY_BANNER` | `192.168.56.1` / text | Target values for compliance remediation |

### Run & Test
```powershell
# Start LinkWatch Web Console (http://127.0.0.1:5000)
python -m backend.app

# Run all 53 automated tests
python -m unittest discover -s tests -v
```

---

## 7. Key REST API Endpoints

| Endpoint | Purpose |
| --- | --- |
| `GET /api/info` · `GET /api/state` | Server mode/intervals and full live snapshot (`facts`, `topology`, `audit`, `reachability`, `monitor`, `config_monitor`, `events`) |
| `GET/POST /api/inventory` · `PUT/DELETE /api/inventory/<name>` | Manage devices in the active lab (auto-synced to active profile) |
| `GET/POST /api/labs` · `POST /api/labs/switch` | List, create, and switch lab profiles |
| `GET /api/monitor` | Fast TCP/22 online check & automatic discovery trigger |
| `GET /api/devices/<name>/config` | Secret-redacted live `show running-config` for the Device Inspector |
| `POST /api/cli/validate` | Live IOS syntax, typo, context, wildcard, and anti-lockout validation |
| `POST /api/jobs/<kind>` · `GET /api/jobs/<id>` | Run & poll async jobs (`discover`, `reachability`, `audit`, `remediate`, `backup`, `manual_cli`, `crud`, `bulk`) |
| `GET /api/backups` · `GET /api/backups/diff` · `POST /api/backups/<dev>/<ts>/restore` | List snapshots, compare unified diffs, and safely restore a backup |

---

## 8. Quick Defense & Presentation Q&A

- **Q: How does LinkWatch connect to the virtual lab?**
  - **A:** Over SSH (TCP port 22) via VirtualBox's Host-Only network (`192.168.56.0/24`, Promiscuous Mode: Allow All), bridged to EVE-NG's `Management(Cloud0)`, where each router/switch's `Gi0/0` has a unique management IP.
- **Q: Does LinkWatch only work with OSPF?**
  - **A:** No — it works on **any Cisco IOS topology**. Discovery uses L2 CDP/LLDP, reachability auto-detects OSPF, EIGRP, BGP, RIP, Static, or L2 switching via `show ip protocols` and `show ip route summary`, and the Configure tab validates multi-protocol and VLAN commands.
- **Q: Which Netmiko methods are used for CRUD?**
  - **A:** `send_command()` for Reads (`show`, `ping`), `send_config_set()` for Create/Update/Delete, and `save_config()` (`write memory`) for persistence.
- **Q: How do you prove changes survive a reboot and actually worked?**
  - **A:** Every write automatically calls `save_config()` and then reads back `show running-config` (or `show vlan brief`) to verify the live state and refresh the UI.
- **Q: What happens if a router is offline, has wrong credentials, or has a misspelled command?**
  - **A:** `live.py` catches `NetmikoTimeoutException`, `NetmikoAuthenticationException`, and `ReadTimeout` cleanly per device without crashing. Misspelled commands are caught live as you type with suggestions — and if a router still rejects a command, LinkWatch skips `save_config()`.
- **Q: How do you stop someone from accidentally locking themselves out of SSH?**
  - **A:** LinkWatch automatically identifies which interface carries `device["host"]` and blocks `shutdown`, `no ip address`, or IP changes on that port before sending anything.
- **Q: Why doesn't EVE-NG's shared `Cloud0` clutter the topology map?**
  - **A:** `facts.py` ignores CDP/LLDP neighbors learned on each device's management interface, so only real data-plane topology links are drawn.
- **Q: Why is `username ... secret` already hashed before running Security Remediation?**
  - **A:** Cisco's `secret` keyword always creates a strong one-way hash immediately; `service password-encryption` (enabled by Remediation) adds Type-7 encryption for any plaintext `password` lines.
