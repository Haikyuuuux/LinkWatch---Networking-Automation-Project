"""HTTP API and the single page."""
import copy
import threading
import time
from collections import OrderedDict

from flask import Blueprint, jsonify, render_template, request

from . import jobs, store
from .config import Config
from .drivers import DeviceError, open_session
from .drivers import simulator
from .services import backup, changes, compliance, config_watch, crud as crud_service, facts, manual_cli
from .services import monitor, reachability
from .services import inventory as inv

bp = Blueprint("api", __name__)
_rollback_jobs = OrderedDict()
_rollback_lock = threading.Lock()
_monitor_lock = threading.RLock()
_monitor_checked_at = 0.0
_monitor_cache = None
_monitor_last_discovery = 0.0


def ok(data=None, status=200):
    return jsonify({"ok": True, "data": data}), status


def fail(message, status=400):
    return jsonify({"ok": False, "error": message}), status


def body():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ValueError("Request body must be a JSON object (Content-Type: application/json).")
    return data


@bp.errorhandler(ValueError)
@bp.errorhandler(inv.InventoryError)
@bp.errorhandler(changes.ChangeError)
@bp.errorhandler(backup.BackupError)
def _bad_request(exc):
    return fail(str(exc), 400)


@bp.errorhandler(DeviceError)
def _device_error(exc):
    return fail(str(exc), 502)


@bp.get("/")
def index():
    return render_template("index.html")


@bp.get("/api/info")
def info():
    return ok({"mode": Config.MODE, "lab": inv.load()["lab"], "sim_delay": Config.SIM_DELAY,
               "manual_minutes_per_device": Config.MANUAL_MINUTES_PER_DEVICE,
               "monitor_interval_seconds": Config.AUTO_MONITOR_INTERVAL,
               "discovery_interval_seconds": Config.AUTO_DISCOVERY_INTERVAL,
               "config_monitor_interval_seconds": Config.CONFIG_MONITOR_INTERVAL,
               "policy": {"ntp_server": Config.POLICY_NTP_SERVER, "banner": Config.POLICY_BANNER}})


@bp.get("/api/inventory")
def inventory():
    return ok(inv.devices())


@bp.post("/api/inventory")
def inventory_create():
    device = inv.create_device(body())
    if Config.MODE == "simulation":
        simulator.upsert_sim_device(device)
    _invalidate_monitor_cache(reset_discovery=True)
    with store.lock:
        store.state["reachability"] = None
    _refresh_topology_after_inventory_change()
    store.log_event("inventory", f"Added device {device['name']} ({device['host']}).")
    return ok(device, 201)


def _refresh_topology_after_inventory_change(removed_name=None):
    with store.lock:
        topo = store.state["topology"]
        if topo and removed_name:
            topo["links"] = [
                link for link in topo.get("links", [])
                if removed_name not in (link.get("a"), link.get("b"))
            ]
    if topo is not None:
        facts.build_topology(inv.devices())


@bp.put("/api/inventory/<name>")
def inventory_update(name):
    changed = inv.update_device(name, body())
    device = changed["device"]
    if Config.MODE == "simulation":
        simulator.upsert_sim_device(device, changed["previous_name"])
    _invalidate_monitor_cache(reset_discovery=True)
    with store.lock:
        store.state["facts"].pop(changed["previous_name"], None)
        store.state["audit"].pop(changed["previous_name"], None)
        store.state["reachability"] = None
    _refresh_topology_after_inventory_change(
        changed["previous_name"] if changed["previous_name"] != device["name"] else None
    )
    store.log_event("inventory", f"Updated device {changed['previous_name']} -> {device['name']}.")
    return ok(device)


@bp.delete("/api/inventory/<name>")
def inventory_delete(name):
    deleted = inv.delete_device(name)
    if Config.MODE == "simulation":
        simulator.remove_sim_device(name)
    _invalidate_monitor_cache(reset_discovery=True)
    with store.lock:
        store.state["facts"].pop(name, None)
        store.state["audit"].pop(name, None)
        store.state["reachability"] = None
    _refresh_topology_after_inventory_change(name)
    store.log_event("inventory", f"Deleted device {name}.")
    return ok(deleted)


def _reset_state_for_lab(doc):
    devices = doc["devices"]
    active_names = {d["name"] for d in devices}
    if Config.MODE == "simulation":
        simulator.init_simulation(devices)
    _invalidate_monitor_cache(reset_discovery=True)
    with store.lock:
        store.state["facts"] = {}
        store.state["topology"] = None
        store.state["audit"] = {}
        store.state["audit_at"] = None
        store.state["reachability"] = None
        store.state["monitor"] = {"checked_at": None, "devices": {}, "all_reachable": False}
        cm = store.state.get("config_monitor")
        if isinstance(cm, dict):
            cm["devices"] = {k: v for k, v in (cm.get("devices") or {}).items() if k in active_names}
            cm["alerts"] = [a for a in (cm.get("alerts") or []) if a.get("device") in active_names]
            cm["last_error"] = None


@bp.get("/api/labs")
def labs_list():
    return ok(inv.list_labs())


@bp.post("/api/labs")
def labs_create():
    doc = inv.create_lab(body())
    _reset_state_for_lab(doc)
    lab = doc["lab"]
    store.log_event("inventory", f"Created lab {lab['name']} ({len(doc['devices'])} device(s)).")
    return ok({"lab": lab, "devices": doc["devices"], "catalog": inv.list_labs()}, 201)


@bp.post("/api/labs/switch")
def labs_switch():
    b = body()
    doc = inv.switch_lab(b.get("id"))
    _reset_state_for_lab(doc)
    lab = doc["lab"]
    store.log_event("inventory", f"Switched active lab to {lab['name']} ({len(doc['devices'])} device(s)).")
    return ok({"lab": lab, "devices": doc["devices"], "catalog": inv.list_labs()})


@bp.get("/api/devices/<name>/config")
def device_config(name):
    device = inv.pick([name])[0]
    with open_session(device) as session:
        raw = session.run("show running-config")
    redacted = config_watch._redact_config(backup.clean(raw))
    return ok({"device": device["name"], "config": redacted})


@bp.get("/api/state")
def state():
    snap = store.snapshot()
    snap["sim_up"] = simulator.sim_status() if Config.MODE == "simulation" else None
    return ok(snap)


def _invalidate_monitor_cache(reset_discovery=False):
    global _monitor_checked_at, _monitor_cache, _monitor_last_discovery
    with _monitor_lock:
        _monitor_checked_at = 0.0
        _monitor_cache = None
        if reset_discovery:
            _monitor_last_discovery = 0.0


def _start_discovery(targets, trigger, fresh=False):
    global _monitor_last_discovery

    def finish_discover(_job):
        devices = inv.devices()
        known_names = {d["name"] for d in devices}
        if fresh:
            with store.lock:
                for stale in [k for k in list(store.state["facts"]) if k not in known_names]:
                    store.state["facts"].pop(stale, None)
        facts.build_topology(devices, fresh=fresh)

    prechecked = monitor.probe_devices(targets) if Config.MODE == "live" else {}

    def discover_device(device):
        if Config.MODE == "live":
            status = prechecked.get(device["name"])
            if status and not status.get("reachable"):
                raise DeviceError(
                    f"Unreachable {device['name']} ({device['host']}): "
                    f"{status.get('message', 'SSH port 22 is unavailable')}."
                )
        return facts.collect(device)

    worker = _guard(facts.mark_unreachable)(discover_device)
    job_id, started = jobs.start_unique(
        "discover", targets, worker,
        _finish("discover", finish_discover, record_event=trigger != "automatic"),
        {"trigger": trigger, "fresh": fresh},
    )
    if started:
        with _monitor_lock:
            _monitor_last_discovery = time.monotonic()
    return job_id, started


@bp.get("/api/monitor")
def monitor_status():
    global _monitor_checked_at, _monitor_cache
    with _monitor_lock:
        now = time.monotonic()
        if _monitor_cache and now - _monitor_checked_at < Config.AUTO_MONITOR_INTERVAL:
            return ok(copy.deepcopy(_monitor_cache))

    targets = inv.devices()
    statuses = monitor.probe_devices(targets)
    checked_at = store.now_iso()
    all_reachable = bool(statuses) and all(
        result["reachable"] for result in statuses.values()
    )

    with _monitor_lock:
        now = time.monotonic()
        with store.lock:
            previous = store.state["monitor"]
            was_all_reachable = previous["all_reachable"]
            topology = store.state["topology"]
            store.state["monitor"] = {
                "checked_at": checked_at,
                "devices": statuses,
                "all_reachable": all_reachable,
            }
            if topology:
                facts_map = store.state["facts"]
                for node in topology["nodes"]:
                    status = statuses.get(node["id"])
                    if status and not node.get("external"):
                        node["reachable"] = status["reachable"]
                for link in topology["links"]:
                    if any(
                        statuses.get(name, {}).get("reachable") is False
                        for name in (link["a"], link["b"])
                    ):
                        link["status"] = "unknown"
                    elif link.get("status") == "unknown":
                        fa = facts_map.get(link["a"]) or {}
                        fb = facts_map.get(link["b"]) or {}
                        ia = next((i for i in fa.get("interfaces", []) if i.get("name") == link["a_if"]), None)
                        ib = next((i for i in fb.get("interfaces", []) if i.get("name") == link["b_if"]), None)
                        if ia and ib and all(i["status"] == "up" and i["protocol"] == "up" for i in (ia, ib)):
                            link["status"] = "up"

        discovery_job_id = None
        discovery_started = False
        discovery_due = (
            all_reachable
            and (
                not was_all_reachable
                or topology is None
                or now - _monitor_last_discovery >= Config.AUTO_DISCOVERY_INTERVAL
            )
        )
        if discovery_due:
            discovery_job_id, discovery_started = _start_discovery(targets, "automatic")

        _monitor_cache = {
            "checked_at": checked_at,
            "devices": statuses,
            "all_reachable": all_reachable,
            "discovery_job_id": discovery_job_id,
            "discovery_started": discovery_started,
        }
        _monitor_checked_at = now
        return ok(copy.deepcopy(_monitor_cache))


@bp.get("/api/compliance/rules")
def rules():
    return ok(compliance.rules_meta())


@bp.get("/api/changes")
def change_catalog():
    return ok(changes.catalog())


def _pick_targets(raw_devices, require_non_empty=False):
    if raw_devices is None:
        if require_non_empty:
            raise ValueError("Select one or more devices.")
        return inv.devices()
    if not isinstance(raw_devices, list) or not all(isinstance(name, str) for name in raw_devices):
        raise ValueError("Devices must be a list of device names.")
    if require_non_empty and not raw_devices:
        raise ValueError("Select one or more devices.")
    if len(set(raw_devices)) != len(raw_devices):
        raise ValueError("A device can only be selected once.")
    return inv.pick(raw_devices or None)


@bp.post("/api/changes/preview")
def change_preview():
    b = body()
    params = changes.prepare(b.get("change"), b.get("params"))
    targets = _pick_targets(b.get("devices"))
    return ok({"params": params, "devices": {d["name"]: changes.render(b["change"], params, d) for d in targets}})


def _crud_preview_commands(action, params, device):
    if action == "create_loopback":
        addr = crud_service.normalize_ipv4(device.get("loopback") or "0.0.0.0")
        return ["interface Loopback0", "description Managed by NetPilot", f"ip address {addr} 255.255.255.255", "no shutdown"]
    if action == "create_route":
        route = crud_service.normalize_route(params.get("destination"), params.get("next_hop"))
        return [f"ip route {route['network']} {route['mask']} {route['next_hop']}"]
    if action == "create_ospf_network":
        net = crud_service.normalize_ospf_network(params.get("destination"), params.get("area", "0"), params.get("pid", "1"))
        return [f"router ospf {net['pid']}", f"network {net['network']} {net['wildcard']} area {net['area']}", "exit"]
    if action == "read_interfaces":
        return ["show ip interface brief"]
    if action == "read_routes":
        return ["show ip route"]
    if action == "read_ospf_neighbors":
        return ["show ip ospf neighbor"]
    if action == "read_ospf_interfaces":
        return ["show ip ospf interface brief"]
    if action == "backup":
        return ["show running-config"]
    if action == "update_description":
        interface = crud_service.normalize_interface(params.get("interface"))
        description = crud_service.normalize_description(params.get("description"))
        return [f"interface {interface}", f"description {description}"]
    if action == "update_state":
        interface = crud_service.normalize_interface(params.get("interface"))
        state = params.get("state")
        if state not in ("up", "down"):
            raise ValueError("Choose whether the interface should be up or down.")
        return [f"interface {interface}", "no shutdown" if state == "up" else "shutdown"]
    if action == "update_ospf_cost":
        interface = crud_service.normalize_interface(params.get("interface"))
        cost = crud_service.normalize_ospf_cost(params.get("cost"))
        return [f"interface {interface}", f"ip ospf cost {cost}", "exit"]
    if action == "update_ospf_passive":
        interface = crud_service.normalize_interface(params.get("interface"))
        mode = params.get("mode")
        if mode not in ("passive", "active"):
            raise ValueError("Choose whether the interface should be passive or active.")
        pid = crud_service.normalize_ospf_pid(params.get("pid", "1"))
        cmd = f"passive-interface {interface}" if mode == "passive" else f"no passive-interface {interface}"
        return [f"router ospf {pid}", cmd, "exit"]
    if action == "update_ospf_router_id":
        rid = crud_service.normalize_ipv4(params.get("router_id"), "OSPF Router ID")
        pid = crud_service.normalize_ospf_pid(params.get("pid", "1"))
        return [f"router ospf {pid}", f"router-id {rid}", "exit"]
    if action == "delete_loopback":
        name = crud_service.normalize_loopback(params.get("number"))
        return [f"no interface {name}"]
    if action == "delete_route":
        route = crud_service.normalize_route(params.get("destination"), params.get("next_hop"))
        return [f"no ip route {route['network']} {route['mask']} {route['next_hop']}"]
    if action == "delete_ospf_network":
        net = crud_service.normalize_ospf_network(params.get("destination"), params.get("area", "0"), params.get("pid", "1"))
        return [f"router ospf {net['pid']}", f"no network {net['network']} {net['wildcard']} area {net['area']}", "exit"]
    raise ValueError("Choose a supported CRUD operation.")


@bp.post("/api/crud/preview")
def crud_preview():
    b = body()
    action = b.get("action")
    if not isinstance(action, str):
        raise ValueError("Choose a supported CRUD operation.")
    params = b.get("params") or {}
    if not isinstance(params, dict):
        raise ValueError("CRUD parameters must be an object.")
    targets = _pick_targets(b.get("devices"))
    return ok({"devices": {d["name"]: _crud_preview_commands(action, params, d) for d in targets}})


@bp.get("/api/cli/reference")
def cli_reference():
    return ok(manual_cli.command_reference())


@bp.post("/api/cli/validate")
def cli_validate():
    b = body()
    mode = b.get("mode")
    devices = _pick_targets(b.get("devices"))
    commands = b.get("commands")
    if not isinstance(commands, str):
        raise ValueError("Commands must be a string.")
    if mode == "auto":
        return ok(manual_cli.validate_manual_cli(commands, devices))
    if mode == "config":
        return ok(manual_cli.validate_manual_config(commands, devices))
    if mode == "show":
        return ok(manual_cli.validate_manual_show(commands))
    raise ValueError("Mode must be auto, config, or show.")


# ---------------------------------------------------------------- background jobs
def _finish(kind, extra=None, record_event=True):
    def done(job):
        if extra:
            extra(job)
        if not record_event:
            return
        s = job["summary"]
        store.log_event(kind, f"{s['ok']}/{s['devices']} device(s) ok in {s['wall_seconds']} s",
                        "ok" if s["failed"] == 0 else "warn")
    return done


def _guard(mark):
    """Wrap a worker so a failed device is still recorded in the shared state."""
    def wrap(worker):
        def run(device):
            try:
                return worker(device)
            except DeviceError as exc:
                mark(device, str(exc))
                raise
        return run
    return wrap


def _run_crud_operation(operation, device, *args):
    try:
        return operation(device, *args)
    except crud_service.CrudError as exc:
        raise DeviceError(str(exc)) from exc


def _crud_worker(action, params):
    if action == "create_loopback":
        return lambda device: _run_crud_operation(crud_service.create_loopback, device)
    if action == "create_route":
        route = crud_service.normalize_route(params.get("destination"), params.get("next_hop"))
        return lambda device: _run_crud_operation(
            crud_service.create_static_route, device, route["cidr"], route["next_hop"])
    if action == "create_ospf_network":
        net = crud_service.normalize_ospf_network(params.get("destination"), params.get("area", "0"), params.get("pid", "1"))
        return lambda device: _run_crud_operation(
            crud_service.create_ospf_network, device, net["cidr"], net["area"], net["pid"])
    if action == "read_interfaces":
        return lambda device: _run_crud_operation(crud_service.read_interfaces, device)
    if action == "read_routes":
        return lambda device: _run_crud_operation(crud_service.read_routes, device)
    if action == "read_ospf_neighbors":
        return lambda device: _run_crud_operation(crud_service.read_ospf_neighbors, device)
    if action == "read_ospf_interfaces":
        return lambda device: _run_crud_operation(crud_service.read_ospf_interfaces, device)
    if action == "backup":
        return backup.backup_device
    if action == "update_description":
        interface = crud_service.normalize_interface(params.get("interface"))
        description = crud_service.normalize_description(params.get("description"))
        return lambda device: _run_crud_operation(
            crud_service.update_interface_description, device, interface, description)
    if action == "update_state":
        interface = crud_service.normalize_interface(params.get("interface"))
        state = params.get("state")
        if state not in ("up", "down"):
            raise ValueError("Choose whether the interface should be up or down.")
        is_up = state == "up"
        return lambda device: _run_crud_operation(
            crud_service.update_interface_state, device, interface, is_up)
    if action == "update_ospf_cost":
        interface = crud_service.normalize_interface(params.get("interface"))
        cost = crud_service.normalize_ospf_cost(params.get("cost"))
        return lambda device: _run_crud_operation(
            crud_service.update_ospf_cost, device, interface, cost)
    if action == "update_ospf_passive":
        interface = crud_service.normalize_interface(params.get("interface"))
        mode = params.get("mode")
        if mode not in ("passive", "active"):
            raise ValueError("Choose whether the interface should be passive or active.")
        pid = crud_service.normalize_ospf_pid(params.get("pid", "1"))
        return lambda device: _run_crud_operation(
            crud_service.update_ospf_passive, device, interface, mode == "passive", pid)
    if action == "update_ospf_router_id":
        rid = crud_service.normalize_ipv4(params.get("router_id"), "OSPF Router ID")
        pid = crud_service.normalize_ospf_pid(params.get("pid", "1"))
        return lambda device: _run_crud_operation(
            crud_service.update_ospf_router_id, device, rid, pid)
    if action == "delete_loopback":
        name = crud_service.normalize_loopback(params.get("number"))
        number = int(name.removeprefix("Loopback"))
        return lambda device: _run_crud_operation(crud_service.delete_loopback, device, number)
    if action == "delete_route":
        route = crud_service.normalize_route(params.get("destination"), params.get("next_hop"))
        return lambda device: _run_crud_operation(
            crud_service.delete_static_route, device, route["cidr"], route["next_hop"])
    if action == "delete_ospf_network":
        net = crud_service.normalize_ospf_network(params.get("destination"), params.get("area", "0"), params.get("pid", "1"))
        return lambda device: _run_crud_operation(
            crud_service.delete_ospf_network, device, net["cidr"], net["area"], net["pid"])
    raise ValueError("Choose a supported CRUD operation.")


def _manual_worker(worker):
    """Fail quickly for devices whose SSH port is unavailable before opening Netmiko."""
    def run(device):
        status = monitor.probe_devices([device]).get(device["name"], {})
        if not status.get("reachable"):
            raise DeviceError(
                f"Skipped {device['name']} ({device['host']}): "
                f"{status.get('message', 'SSH port 22 is unavailable')}."
            )
        return worker(device)
    return run


@bp.post("/api/jobs/<kind>")
def start_job(kind):
    b = body()
    if kind in ("crud", "manual_config", "manual_show", "manual_cli"):
        targets = _pick_targets(b.get("devices"), require_non_empty=True)
    else:
        targets = _pick_targets(b.get("devices"))
    meta = {}
    if kind == "discover":
        job_id, _ = _start_discovery(targets, "manual", fresh=bool(b.get("fresh")))
        return ok({"job_id": job_id}, 202)
    elif kind == "crud":
        action = b.get("action")
        if not isinstance(action, str):
            raise ValueError("Choose a supported CRUD operation.")
        if not isinstance(b.get("params", {}), dict):
            raise ValueError("CRUD parameters must be an object.")
        if action in ("delete_loopback", "delete_route", "delete_ospf_network") and b.get("confirm") != "DELETE":
            raise ValueError("Type DELETE to confirm this operation.")
        worker = _crud_worker(action, b.get("params") or {})
        extra = None
        meta = {"action": action}
    elif kind == "audit":
        worker, extra = _guard(compliance.mark_failed)(compliance.audit_device), None
    elif kind == "remediate":
        worker, extra = compliance.remediate_device, None
    elif kind == "backup":
        worker, extra = backup.backup_device, None
    elif kind == "drift":
        if not b.get("devices"):
            raise ValueError("Choose which device to apply the demo drift to.")
        worker, extra = compliance.inject_drift, None
    elif kind == "bulk":
        change = b.get("change")
        params = changes.prepare(change, b.get("params"))
        for d in targets:
            changes.render(change, params, d)  # fail early on missing inventory data
        rollback_plans = {}
        rollback_guard = threading.Lock()

        def apply_with_rollback(device):
            def remember(plan):
                with rollback_guard:
                    rollback_plans[device["name"]] = plan
            return changes.apply(device, change, params, remember)

        def save_rollback(job):
            with rollback_guard:
                plans = copy.deepcopy(rollback_plans)
            if not plans:
                return
            with _rollback_lock:
                _rollback_jobs[job["id"]] = {"change": change, "plans": plans, "in_progress": False}
                while len(_rollback_jobs) > 30:
                    _rollback_jobs.popitem(last=False)

        worker, extra, meta = apply_with_rollback, save_rollback, {"change": change, "params": params}
    elif kind == "manual_config":
        commands = b.get("commands")
        if not isinstance(commands, str):
            raise ValueError("Commands must be a string.")
        validation = manual_cli.validate_manual_config(commands, targets)
        if not validation["valid"]:
            raise ValueError("; ".join(e["message"] for e in validation["errors"]))
        worker, extra, meta = (
            _manual_worker(lambda device: manual_cli.execute_manual_config(device, commands)),
            None,
            {"mode": "manual_config"},
        )
    elif kind == "manual_show":
        commands = b.get("commands")
        if not isinstance(commands, str):
            raise ValueError("Commands must be a string.")
        validation = manual_cli.validate_manual_show(commands)
        if not validation["valid"]:
            raise ValueError("; ".join(e["message"] for e in validation["errors"]))
        worker, extra, meta = (
            _manual_worker(lambda device: manual_cli.execute_manual_show(device, commands)),
            None,
            {"mode": "manual_show"},
        )
    elif kind == "manual_cli":
        commands = b.get("commands")
        if not isinstance(commands, str):
            raise ValueError("Commands must be a string.")
        validation = manual_cli.validate_manual_cli(commands, targets)
        if not validation["valid"]:
            raise ValueError("; ".join(e["message"] for e in validation["errors"]))
        refresh_topo = (lambda _job: facts.build_topology(inv.devices())) if validation["configCommands"] else None
        worker, extra, meta = (
            _manual_worker(lambda device: manual_cli.execute_manual_cli(device, commands)),
            refresh_topo,
            {"mode": validation["mode"]},
        )
    elif kind == "reachability":
        with store.lock:
            store.state["reachability"] = None

        def save_reachability(job):
            rows = [
                e["result"] if e["status"] == "ok" and e["result"]
                else {
                    "device": name, "pings": {}, "ospf_neighbors": [],
                    "protocols": [], "routing_neighbors": [], "route_summary": {},
                    "error": e["message"],
                }
                for name, e in job["devices"].items()
            ]
            with store.lock:
                store.state["reachability"] = {"checked_at": store.now_iso(), "rows": rows}

        worker, extra = lambda d: reachability.collect_device(d, targets), save_reachability
    else:
        return fail("Unknown job type.", 404)
    return ok({"job_id": jobs.start(kind, targets, worker, _finish(kind, extra), meta)}, 202)


@bp.get("/api/jobs/<job_id>")
def job_status(job_id):
    job = jobs.get(job_id)
    return ok(job) if job else fail("Job not found.", 404)


@bp.get("/api/rollback/latest")
def latest_rollback():
    with _rollback_lock:
        if not _rollback_jobs:
            return ok(None)
        job_id, entry = next(reversed(_rollback_jobs.items()))
        return ok({"job_id": job_id, "change": entry["change"], "devices": list(entry["plans"]),
                   "in_progress": entry["in_progress"]})


@bp.post("/api/jobs/<job_id>/rollback")
def rollback_job(job_id):
    with _rollback_lock:
        entry = _rollback_jobs.get(job_id)
        if not entry:
            return fail("No rollback is available for that job.", 404)
        if entry["in_progress"]:
            return fail("Rollback is already running for that job.", 409)
        entry["in_progress"] = True
        plans = copy.deepcopy(entry["plans"])
    try:
        targets = inv.pick(list(plans))
    except inv.InventoryError:
        with _rollback_lock:
            if job_id in _rollback_jobs:
                _rollback_jobs[job_id]["in_progress"] = False
        raise

    def finished(job):
        with _rollback_lock:
            current = _rollback_jobs.get(job_id)
            if current:
                if job["summary"]["failed"] == 0:
                    del _rollback_jobs[job_id]
                else:
                    current["in_progress"] = False

    return ok({"job_id": jobs.start(
        "rollback", targets, lambda device: changes.rollback_device(device, plans[device["name"]]),
        _finish("rollback", finished),
    )}, 202)


# ---------------------------------------------------------------------- backups
@bp.get("/api/backups")
def backups():
    active_names = {d["name"] for d in inv.devices()}
    all_backups = backup.list_backups()
    return ok({name: items for name, items in all_backups.items() if name in active_names})


@bp.get("/api/backups/diff")
def backup_diff():
    return ok(backup.diff(request.args.get("device"), request.args.get("a"), request.args.get("b")))


@bp.get("/api/backups/<device>/<ts>")
def backup_read(device, ts):
    return ok({"device": device, "timestamp": ts, "config": backup.read_backup(device, ts)})


@bp.post("/api/backups/<device>/<ts>/restore")
def backup_restore(device, ts):
    data = body()
    if data.get("confirm") != "RESTORE":
        return fail("Type RESTORE to confirm restoring this device backup.")
    target = inv.pick([device])[0]
    backup.read_backup(target["name"], ts)
    job_id = jobs.start(
        "backup_restore", [target], lambda item: backup.restore_device(item, ts),
        _finish("backup_restore"), {"device": target["name"], "timestamp": ts},
    )
    return ok({"job_id": job_id}, 202)


# ------------------------------------------------------------ simulation helpers
@bp.post("/api/sim/reset")
def sim_reset():
    if Config.MODE != "simulation":
        return fail("Only available in simulation mode.", 400)
    simulator.init_simulation(inv.devices())
    with store.lock:
        store.state.update(
            facts={}, topology=None, audit={}, audit_at=None, reachability=None,
            monitor={"checked_at": None, "devices": {}, "all_reachable": False},
        )
    _invalidate_monitor_cache(reset_discovery=True)
    with _rollback_lock:
        _rollback_jobs.clear()
    store.log_event("sim", "Simulation reset to its starting configuration")
    return ok({"reset": True})


@bp.post("/api/sim/outage")
def sim_outage():
    if Config.MODE != "simulation":
        return fail("Only available in simulation mode.", 400)
    name = body().get("device")
    inv.pick([name])
    up = simulator.toggle_outage(name)
    _invalidate_monitor_cache()
    store.log_event("sim", f"{name} is now {'back up' if up else 'DOWN (simulated outage)'}", "ok" if up else "warn")
    return ok({"device": name, "up": up})


@bp.post("/api/sim/link")
def sim_link():
    if Config.MODE != "simulation":
        return fail("Only available in simulation mode.", 400)
    b = body()
    name, interface = b.get("device"), b.get("interface")
    inv.pick([name])
    up = simulator.toggle_link(name, interface)
    _invalidate_monitor_cache()
    store.log_event("sim", f"{name} {interface} is now {'up' if up else 'DOWN (simulated link failure)'}",
                    "ok" if up else "warn")
    return ok({"device": name, "interface": interface, "up": up})
