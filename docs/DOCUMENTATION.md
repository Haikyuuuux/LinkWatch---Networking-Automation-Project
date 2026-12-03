# NetPilot Technical Reference

## 1. System architecture

```text
Browser SPA (index.html + app.js)
        │  JSON over HTTP
        ▼
Flask Blueprint (backend/api.py)
        ├─ Synchronous reads/previews ──> services/* / drivers.open_session()
        └─ Asynchronous jobs (jobs.py) ──> ThreadPoolExecutor (MAX_WORKERS)
                                               │
                                               ▼
  services: facts · monitor · compliance · changes · crud · backup · reachability
                                               │
                                               ▼
                                 drivers.open_session(device)
                                   ├─ simulator.py  (NETPILOT_MODE=simulation)
                                   └─ live.py       (NETPILOT_MODE=live, Netmiko SSH)

Background daemon:
  config_watch.py ── polls show running-config every CONFIG_MONITOR_INTERVAL (min 30s)
                  ── persists baselines & redacted diffs to data/config_monitor_<mode>.json
```

### Session abstraction
Every driver session implements three methods:
- `run(command) -> str`: Executes an operational `show` or `ping` command.
- `config(lines) -> str`: Enters configuration mode and applies a sequence of IOS commands.
- `save() -> None`: Persists `running-config` to `startup-config` (`save_config()` in live mode).

### Background job engine (`backend/jobs.py`)
- Long-running operations (`discover`, `audit`, `remediate`, `backup`, `backup_restore`, `drift`, `bulk`, `crud`, `reachability`, `rollback`) return HTTP `202` with `{"job_id": "..."}`.
- Each device runs inside `ThreadPoolExecutor(max_workers=min(Config.MAX_WORKERS, len(devices)))`. Exceptions per device (`DeviceError` or unexpected exceptions) are isolated to that device entry so remaining devices still finish.
- `jobs.start_unique()` prevents overlapping jobs of the same `kind` (used for automatic discovery).
- Completed jobs record `wall_seconds`, `sequential_seconds`, and `manual_estimate_seconds` (`devices * MANUAL_MINUTES_PER_DEVICE * 60`). Up to 50 recent jobs are retained in memory.

### State & persistence (`backend/store.py`)
- Runtime `facts`, `topology`, `audit`, `reachability`, `monitor`, and `config_monitor` snapshots are stored in memory under a re-entrant `threading.RLock()`.
- Operational events are kept in a bounded `deque(maxlen=200)` and appended as JSON lines to `data/history.jsonl`.
- Backups are written to `data/backups/<device>/<YYYYMMDDTHHMMSSmmmZ>.txt` (legacy `.cfg` files remain readable).

---

## 2. Configuration & inventory

### Environment variables (`backend/config.py`)
| Variable | Default | Constraints / notes |
| --- | --- | --- |
| `NETPILOT_MODE` | `simulation` | Must be `simulation` or `live`; invalid values abort startup |
| `NETPILOT_DATA` | `<repo>/data` | Base directory for inventory, backups, history, and monitor JSON |
| `NETPILOT_HOST` / `NETPILOT_PORT` | `127.0.0.1` / `5000` | Flask listen host and port |
| `FLASK_DEBUG` | `false` | Boolean (`1`/`true`/`yes`/`on`) |
| `NETPILOT_<REF>_USERNAME` | unset | SSH username for devices referencing `credentials: "<REF>"` |
| `NETPILOT_<REF>_PASSWORD` | unset | SSH password for `<REF>` |
| `NETPILOT_<REF>_SECRET` | unset | Optional enable secret; triggers `conn.enable()` when set |
| `SSH_CONN_TIMEOUT` | `10` | Netmiko TCP/SSH connect timeout (seconds) |
| `SSH_READ_TIMEOUT` | `30` | Netmiko command read timeout (seconds) |
| `SSH_PROBE_TIMEOUT` | `1.5` | TCP port-22 availability probe timeout (seconds) |
| `CONFIG_MONITOR_INTERVAL` | `60` | Config-watcher scan interval in seconds (clamped to `>= 30`) |
| `MAX_WORKERS` | `8` | Thread pool cap per job |
| `SIM_DELAY` | `0.6` | Simulated command delay in seconds |
| `MANUAL_MINUTES_PER_DEVICE` | `3` | Baseline multiplier for timing comparisons |
| `POLICY_NTP_SERVER` | `192.168.56.1` | Expected NTP server for compliance checks and remediation |
| `POLICY_BANNER` | `Authorized access only. Activity is monitored.` | Expected MOTD banner text |

### Inventory schema (`data/inventory.json`)
```json
{
  "lab": { "name": "NetPilot demo lab", "domain": "lab.local" },
  "devices": [
    {
      "name": "R1",
      "host": "192.168.56.11",
      "role": "router",
      "platform": "cisco_ios",
      "credentials": "LAB",
      "loopback": "1.1.1.1"
    }
  ]
}
```
- `role`: `"router"` or `"switch"`
- `platform`: Netmiko `device_type` (e.g., `cisco_ios`)
- `loopback`: Optional IPv4 `/32` host address used by the `loopback` template and ICMP reachability probes.

---

## 3. Subsystems & services

### Monitoring & config watcher (`monitor.py`, `config_watch.py`)
- **Availability monitor (`monitor.py`):** On `GET /api/monitor` (throttled to `AUTO_MONITOR_INTERVAL = 10s`), opens a raw TCP socket to `(host, 22)` in live mode (no SSH auth/CLI) or reads `simulator.sim_status()` in simulation mode. When all devices are reachable, starts automatic discovery if recovering from an outage, if topology is empty, or if `AUTO_DISCOVERY_INTERVAL = 30s` has elapsed.
- **Config watcher (`config_watch.py`):** Runs on a background thread every `CONFIG_MONITOR_INTERVAL` seconds. Captures `show running-config`, strips volatile headers, redacts lines matching `\b(secret|password|community)\b`, saves baselines to `data/config_monitor_<mode>.json`, computes unified diffs (capped at 120 lines), evaluates compliance on changed configs, and appends alerts (capped at 50).

### Discovery & topology (`facts.py`)
- Collects `show version`, `show ip interface brief`, and `show cdp neighbors detail`.
- Deduplicates bidirectional CDP links by `frozenset([(a, a_if), (b, b_if)])`. Unknown neighbors are represented as external nodes (`external: true`).
- Link status is computed from both endpoint interface states (`up`/`up` → `up`, otherwise `down`/`unknown`). Previously discovered links are retained as `down` even after CDP ages out an interface that was shut down.

### OSPF & IOS CLI CRUD (`crud.py`, `cli.py`)
All inputs are normalized and validated before opening a device session. Mutating operations call `session.save()` and re-read `show running-config` to verify the exact target state.

| Action ID | Category | Command(s) / verification |
| --- | --- | --- |
| `create_ospf_network` | Create | Converts CIDR to wildcard mask; pushes `router ospf <pid>` → `network <net> <wild> area <area>`; verifies presence |
| `create_route` | Create | Converts CIDR to netmask; pushes `ip route <net> <mask> <next_hop>`; verifies route entry |
| `create_loopback` | Create | Configures `interface Loopback<N>` using inventory `loopback` IP (`255.255.255.255`); refuses overwrite |
| `read_ospf_neighbors` | Read | `show ip ospf neighbor` |
| `read_ospf_interfaces` | Read | `show ip ospf interface brief` |
| `read_routes` | Read | `show ip route` |
| `read_interfaces` | Read | `show ip interface brief` |
| `update_ospf_cost` | Update | Verifies interface exists; pushes `interface <if>` → `ip ospf cost <1-65535>` |
| `update_ospf_passive` | Update | Verifies interface exists; pushes `router ospf <pid>` → `[no] passive-interface <if>` |
| `update_ospf_router_id` | Update | Pushes `router ospf <pid>` → `router-id <ipv4>` |
| `update_description` | Update | Verifies interface exists; pushes `interface <if>` → `description <text>` |
| `update_state` | Update | Verifies interface exists and is not carrying `device["host"]`; pushes `shutdown` / `no shutdown` |
| `delete_ospf_network` | Delete | Requires `confirm == "DELETE"`; pushes `router ospf <pid>` → `no network ...` |
| `delete_loopback` | Delete | Requires `confirm == "DELETE"`; pushes `no interface Loopback<N>` |
| `delete_route` | Delete | Requires `confirm == "DELETE"`; pushes `no ip route ...` (refuses routes with extra options) |

`backend/cli.py` exposes options `1–9` (basic IOS CRUD) and `10–15` (OSPF CRUD) sequentially from the terminal.

### Parameterized templates & rollback (`changes.py`)
- Fixed templates (`loopback`, `ntp`, `banner`, `logging`, `mgmt_description`) validate inputs and render per-device CLI lines via `jinja2.sandbox.SandboxedEnvironment(undefined=StrictUndefined)`.
- Before applying a bulk job, `_rollback_plan()` snapshots the prior state of the targeted setting per device (`_rollback_jobs`, bounded to 30 jobs). `POST /api/jobs/<id>/rollback` replays the inverse commands and verifies restoration against `show running-config`.

### Compliance & remediation (`compliance.py`)
Evaluates 7 rules against `show running-config`:
1. `ssh2` (high): `ip ssh version 2`
2. `vty_ssh` (high): `transport input ssh` on all `line vty` blocks
3. `no_http` (medium): absence of `ip http server`
4. `pw_enc` (medium): `service password-encryption`
5. `banner` (low): `banner motd|login` configured
6. `ntp` (medium): `ntp server <host>` configured
7. `logging` (low): `logging buffered <size>` configured

`remediate_device()` computes failing rules, applies their fixes in one config session, saves, and re-evaluates.

### Reachability (`reachability.py`)
Pings each peer's `loopback` IP (falling back to `host`) with `ping <ip> repeat 1 timeout 1` and parses `show ip ospf neighbor`.

### Backups & scoped restore (`backup.py`)
- `clean()` strips volatile IOS headers (`Building configuration`, `Current configuration`, `! Last configuration change`, `! NVRAM config`).
- `diff()` generates unified diffs typed as `hunk`, `add`, `del`, or `ctx`.
- `restore_device()` computes a deterministic `_restore_plan()` across supported global settings (hostname, domain, logging, banner, password-encryption, http, ssh, ntp, static routes) and non-management interfaces, saves a pre-restore backup first, applies changes, saves, and verifies the resulting config. Management-interface changes and unsupported config section diffs raise `BackupError`.

### IOS simulator (`drivers/simulator.py`)
- Models `R1`, `R2`, `R3`, and `SW1` with 4 `GigabitEthernet0/0–3` interfaces, static routes, and `router ospf 1` (Area 0).
- Evaluates `show ip ospf neighbor` dynamically from link state, `passive-interface`, and matching OSPF area `network` statements.
- Computes OSPF `O` routes in `show ip route` via Dijkstra shortest-path calculation weighted by interface `ip ospf cost`.
- Supports `show ip ospf interface brief`, `show cdp neighbors detail`, `show version`, `show ip interface brief`, `show running-config`, and simulated `ping`.
- `live.py` re-enables legacy `diffie-hellman-group14-sha1`, `diffie-hellman-group-exchange-sha1`, and `ssh-rsa` on `paramiko.Transport` when available for older IOSv images.

---

## 4. HTTP API reference

All responses use `{"ok": true, "data": ...}` on success or `{"ok": false, "error": "..."}` (`400` validation/domain error, `404` missing resource, `409` conflict, `502` `DeviceError`). All `POST` endpoints require a JSON object body.

| Method & path | Purpose |
| --- | --- |
| `GET /` | Serves `frontend/templates/index.html` |
| `GET /api/info` | Runtime mode, lab metadata, polling intervals, and policy defaults |
| `GET /api/inventory` | Configured device list |
| `GET /api/state` | Snapshot of `facts`, `topology`, `audit`, `reachability`, `monitor`, `config_monitor`, and `events` |
| `GET /api/monitor` | Runs throttled availability check and starts automatic discovery if due |
| `GET /api/devices/<name>/config` | Fetches `show running-config`, strips volatile headers, and redacts secret values |
| `GET /api/compliance/rules` | Metadata and remediation lines for the 7 compliance rules |
| `GET /api/changes` | Parameterized template catalog |
| `POST /api/changes/preview` | Renders template commands for `{change, params, devices}` without contacting devices |
| `POST /api/crud/preview` | Renders CRUD commands for `{action, params, devices}` without contacting devices |
| `POST /api/jobs/<kind>` | Starts a background job (`discover`, `crud`, `audit`, `remediate`, `backup`, `drift`, `bulk`, `reachability`) -> `202 {job_id}` |
| `GET /api/jobs/<job_id>` | Polls job status, per-device results, outputs, and timing summary |
| `GET /api/rollback/latest` | Returns latest available bulk-template rollback job metadata or `null` |
| `POST /api/jobs/<job_id>/rollback` | Starts verified rollback job for the given bulk job -> `202 {job_id}` |
| `GET /api/backups` | Lists backup timestamps and byte sizes per device |
| `GET /api/backups/<device>/<ts>` | Reads backup file contents |
| `GET /api/backups/diff?device=&a=&b=` | Returns unified diff lines and change count between two backups |
| `POST /api/backups/<device>/<ts>/restore` | Requires `{"confirm": "RESTORE"}`; starts pre-backup + verified restore job -> `202 {job_id}` |
| `POST /api/sim/reset`, `/api/sim/outage`, `/api/sim/link` | Simulation-only state reset and fault-injection endpoints |

---

## 5. Security & input validation

- **Fixed command surface:** Neither the HTTP API nor the CLI accepts arbitrary IOS commands; all operations dispatch to fixed command builders.
- **Strict validation:** IPv4 addresses, CIDR networks, OSPF process IDs (`1–65535`), OSPF areas, OSPF costs (`1–65535`), loopback IDs, interface names, descriptions, and backup IDs (`[A-Za-z0-9_-]{1,32}`, `\d{8}T\d{9}Z`) are validated via `ipaddress` and regex full-matches.
- **Destructive-action guards:** Deleting OSPF networks, loopbacks, or static routes requires `"DELETE"`; backup restore requires `"RESTORE"`; shutting down the interface carrying a device's management IP or modifying management-interface settings during restore is rejected.
- **Secret handling & XSS protection:** Credentials are read exclusively from `.env` and never serialized to API responses or logs. `config_watch` and `/api/devices/<name>/config` redact `secret`, `password`, and `community` lines. All frontend DOM rendering escapes strings via `esc()`.
- **Network binding:** Binds to `127.0.0.1` by default without built-in HTTP authentication (intended for trusted local execution only).

---

## 6. Verification & limits

- **Automated test suite:** Run `.\.venv\Scripts\python.exe -m unittest discover -s tests -v` (27 tests covering OSPF & basic CRUD, simulator routing/link states, backup/restore, compliance, config-watch redaction, job deduplication, and Flask API routes).
- **Live environment scope:** Live SSH execution against EVE-NG IOSv/IOSvL2 images depends on external VM/image setup; command output parsing on non-standard IOS versions may require adjustments.
- **State persistence:** Discovery facts, topology, compliance scores, reachability, and rollback maps are held in memory and reset on process restart; backups, event history (`history.jsonl`), and config-monitor baselines/alerts persist under `data/`.
