"""In-memory state shared by the pages, plus an append-only history file."""
import json
import threading
from collections import deque
from datetime import datetime, timezone

from .config import Config

lock = threading.RLock()
state = {
    "facts": {}, "topology": None, "audit": {}, "audit_at": None, "reachability": None,
    "monitor": {"checked_at": None, "devices": {}, "all_reachable": False},
    "config_monitor": {
        "enabled": False, "status": "stopped", "interval_seconds": Config.CONFIG_MONITOR_INTERVAL,
        "checked_at": None, "devices": {}, "alerts": [], "last_error": None,
    },
}
events = deque(maxlen=200)


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def log_event(kind, message, status="ok"):
    event = {"time": now_iso(), "kind": kind, "message": message, "status": status}
    with lock:
        events.appendleft(event)
    try:
        Config.DATA_DIR.mkdir(parents=True, exist_ok=True)
        with open(Config.HISTORY_FILE, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(event) + "\n")
    except OSError:
        pass


def snapshot():
    with lock:
        return {"facts": dict(state["facts"]), "topology": state["topology"],
                "audit": dict(state["audit"]), "audit_at": state["audit_at"],
                "reachability": state["reachability"], "monitor": state["monitor"],
                "config_monitor": state["config_monitor"],
                "events": list(events)[:40]}
