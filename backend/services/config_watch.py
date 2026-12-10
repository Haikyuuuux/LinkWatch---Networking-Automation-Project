"""Periodic running-config comparison with persistent baselines and dashboard alerts."""
import copy
import difflib
import hashlib
import json
import logging
import os
import re
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

from .. import store
from ..config import Config
from ..drivers import DeviceError, live, open_session
from . import backup, compliance, inventory, monitor

log = logging.getLogger("netpilot.config_watch")
_scan_lock = threading.Lock()
_lifecycle_lock = threading.Lock()
_stop_event = threading.Event()
_thread = None
_MAX_ALERTS = 50
_MAX_DIFF_LINES = 120
_SENSITIVE_VALUE = re.compile(r"(?i)\b(secret|password|community)\b\s+.*$")


class ConfigWatchError(Exception):
    pass


def _empty_document():
    return {"version": 1, "devices": {}, "alerts": []}


def _load_document():
    try:
        raw = Config.CONFIG_MONITOR_FILE.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _empty_document()
    except OSError as exc:
        raise ConfigWatchError(f"Cannot read config-monitor state: {exc}") from exc

    try:
        document = json.loads(raw)
    except ValueError as exc:
        raise ConfigWatchError("Config-monitor state is invalid JSON; fix or remove its state file.") from exc
    if (
        not isinstance(document, dict)
        or document.get("version") != 1
        or not isinstance(document.get("devices"), dict)
        or not isinstance(document.get("alerts"), list)
    ):
        raise ConfigWatchError("Config-monitor state has an unsupported format.")
    return document


def _save_document(document):
    path = Config.CONFIG_MONITOR_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    try:
        temporary.write_text(json.dumps(document, indent=2), encoding="utf-8")
        os.replace(temporary, path)
    except OSError:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
        raise


def _read_config(device):
    if Config.MODE == "live" and live.is_host_busy(device["host"]):
        return {"skipped": True}
    try:
        with open_session(device) as session:
            return {"config": backup.clean(session.run("show running-config"))}
    except DeviceError as exc:
        return {"error": str(exc)}


def _config_diff(previous, current):
    lines = []
    for line in difflib.unified_diff(
        previous.splitlines(), current.splitlines(), "previous", "current", lineterm="", n=2
    ):
        if line.startswith(("---", "+++")):
            continue
        if line.startswith("@@"):
            kind, text = "hunk", line
        else:
            kind = "add" if line.startswith("+") else "del" if line.startswith("-") else "context"
            text = line[1:] if kind != "context" else line[1:]
        lines.append({"type": kind, "text": _SENSITIVE_VALUE.sub(r"\1 <redacted>", text)})
    added = sum(line["type"] == "add" for line in lines)
    removed = sum(line["type"] == "del" for line in lines)
    return lines, added, removed


def _redact_config(config):
    return "\n".join(
        _SENSITIVE_VALUE.sub(r"\1 <redacted>", line) for line in config.splitlines()
    ) + "\n"


def _audit_summary(config):
    audit = compliance.evaluate(config)
    titles = {rule.id: rule.title for rule in compliance.rules()}
    failed = [titles[rule_id] for rule_id, passed in audit["results"].items() if not passed]
    return {"score": audit["score"], "failed": failed}


def _public_device(status, checked_at, previous=None, error=None):
    return {
        "status": status,
        "checked_at": checked_at,
        "last_change_at": (previous or {}).get("last_change_at"),
        "error": error,
    }


def scan_once(devices=None):
    """Take one parallel snapshot, update baselines, and publish any config diffs."""
    with _scan_lock:
        targets = devices if devices is not None else inventory.devices()
        prechecked = monitor.probe_devices(targets) if (devices is None and Config.MODE == "live") else {}

        def _probe_and_read(device):
            status = prechecked.get(device["name"])
            if status and not status.get("reachable"):
                return {"offline": True, "error": status.get("message", "Offline")}
            return _read_config(device)

        workers = max(1, min(Config.MAX_WORKERS, len(targets))) if targets else 1
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(_probe_and_read, targets))

        checked_at = store.now_iso()
        document = _load_document()
        public_devices = {}
        new_alerts = []
        document_changed = False
        errors = []
        offline_names = []

        for device, result in zip(targets, results):
            name = device["name"]
            previous = document["devices"].get(name)
            if result.get("skipped"):
                public_devices[name] = _public_device("ok" if previous else "baseline", checked_at, previous)
                continue
            if result.get("offline"):
                offline_names.append(name)
                public_devices[name] = _public_device("error", checked_at, previous, result["error"])
                continue
            if "error" in result:
                message = result["error"]
                errors.append(f"{name}: {message.splitlines()[0][:80]}")
                public_devices[name] = _public_device("error", checked_at, previous, message)
                continue

            config = result["config"]
            safe_config = _redact_config(config)
            # Hash the original to detect secret-only edits without persisting secret values.
            fingerprint = hashlib.sha256(config.encode("utf-8")).hexdigest()
            if previous is None:
                document["devices"][name] = {
                    "config": safe_config,
                    "fingerprint": fingerprint,
                    "baseline_at": checked_at,
                    "last_change_at": None,
                }
                public_devices[name] = _public_device("baseline", checked_at)
                document_changed = True
                continue

            if fingerprint == previous.get("fingerprint"):
                public_devices[name] = _public_device("ok", checked_at, previous)
                continue

            changes, added, removed = _config_diff(previous["config"], safe_config)
            summary = f"{added} line(s) added, {removed} line(s) removed"
            if not changes:
                changes = [{"type": "context", "text": "Sensitive configuration value changed (redacted)."}]
                summary = "Sensitive configuration value changed (redacted)"
            audit = _audit_summary(config)
            alert = {
                "id": uuid.uuid4().hex,
                "device": name,
                "detected_at": checked_at,
                "summary": summary,
                "changes": changes[:_MAX_DIFF_LINES],
                "omitted_lines": max(0, len(changes) - _MAX_DIFF_LINES),
                "compliance": audit,
            }
            document["alerts"] = ([alert] + document["alerts"])[:_MAX_ALERTS]
            document["devices"][name] = {
                "config": safe_config,
                "fingerprint": fingerprint,
                "baseline_at": previous.get("baseline_at", checked_at),
                "last_change_at": checked_at,
            }
            public_devices[name] = _public_device("changed", checked_at, document["devices"][name])
            new_alerts.append(alert)
            document_changed = True

        if document_changed:
            _save_document(document)

        active_names = {d["name"] for d in targets}
        visible_alerts = [a for a in document["alerts"] if a.get("device") in active_names]
        summary_parts = []
        if offline_names:
            summary_parts.append(f"{len(offline_names)} offline ({', '.join(offline_names)})")
        if errors:
            summary_parts.extend(errors)

        monitor_state = {
            "enabled": True,
            "status": "degraded" if summary_parts else "ok",
            "interval_seconds": Config.CONFIG_MONITOR_INTERVAL,
            "checked_at": checked_at,
            "devices": public_devices,
            "alerts": visible_alerts,
            "last_error": "; ".join(summary_parts) if summary_parts else None,
        }
        with store.lock:
            store.state["config_monitor"] = monitor_state

        for alert in new_alerts:
            failed = alert["compliance"]["failed"]
            status = "warn" if failed else "ok"
            store.log_event(
                "config-change",
                f"{alert['device']} running-config changed; policy score "
                f"{alert['compliance']['score']}% ({len(failed)} finding(s))",
                status,
            )
        return copy.deepcopy(monitor_state)


def _publish_error(exc):
    log.exception("Configuration monitor cycle failed")
    with store.lock:
        previous = store.state["config_monitor"]
        store.state["config_monitor"] = {
            **previous,
            "enabled": True,
            "status": "error",
            "checked_at": store.now_iso(),
            "last_error": f"Monitor cycle failed ({type(exc).__name__}): {exc}",
        }


def _run():
    # Give the Flask server and browser time to start before the first SSH/config scan.
    if _stop_event.wait(5):
        return
    while not _stop_event.is_set():
        try:
            scan_once()
        except Exception as exc:
            _publish_error(exc)
        _stop_event.wait(Config.CONFIG_MONITOR_INTERVAL)


def start():
    """Start the single process-wide background monitor if it is not already running."""
    global _thread
    with _lifecycle_lock:
        if _thread and _thread.is_alive():
            return
        _stop_event.clear()
        with store.lock:
            store.state["config_monitor"] = {
                **store.state["config_monitor"],
                "enabled": True,
                "status": "starting",
                "interval_seconds": Config.CONFIG_MONITOR_INTERVAL,
                "last_error": None,
            }
        _thread = threading.Thread(target=_run, name="netpilot-config-watch", daemon=True)
        _thread.start()
