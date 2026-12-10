"""Settings loaded from environment variables / .env."""
import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


def _num(name, default, cast=int):
    raw = os.getenv(name)
    if raw is None or not str(raw).strip():
        return cast(default)
    try:
        return cast(raw)
    except (TypeError, ValueError):
        return cast(default)


class Config:
    BASE_DIR = BASE_DIR
    FRONTEND_DIR = BASE_DIR / "frontend"
    MODE = (os.getenv("NETPILOT_MODE") or "simulation").strip().lower()
    DATA_DIR = Path(os.getenv("NETPILOT_DATA") or (BASE_DIR / "data"))
    INVENTORY_FILE = DATA_DIR / "inventory.json"
    BACKUP_DIR = DATA_DIR / "backups"
    HISTORY_FILE = DATA_DIR / "history.jsonl"
    CONFIG_MONITOR_FILE = DATA_DIR / f"config_monitor_{MODE}.json"

    HOST = (os.getenv("NETPILOT_HOST") or "127.0.0.1").strip()
    PORT = _num("NETPILOT_PORT", 5000)
    DEBUG = (os.getenv("FLASK_DEBUG") or "false").strip().lower() in ("1", "true", "yes", "on")

    SSH_CONN_TIMEOUT = _num("SSH_CONN_TIMEOUT", 30)
    SSH_READ_TIMEOUT = _num("SSH_READ_TIMEOUT", 90)
    SSH_BANNER_TIMEOUT = _num("SSH_BANNER_TIMEOUT", 20)
    SSH_PROBE_TIMEOUT = _num("SSH_PROBE_TIMEOUT", 5.0, float)

    # Relaxed defaults so EVE-NG vIOS nodes aren't saturated by overlapping SSH jobs
    AUTO_MONITOR_INTERVAL = max(10, _num("AUTO_MONITOR_INTERVAL", 20))
    AUTO_DISCOVERY_INTERVAL = max(60, _num("AUTO_DISCOVERY_INTERVAL", 180))
    CONFIG_MONITOR_INTERVAL = max(60, _num("CONFIG_MONITOR_INTERVAL", 120))

    MAX_WORKERS = _num("MAX_WORKERS", 2)
    SIM_DELAY = _num("SIM_DELAY", 0.6, float)
    MANUAL_MINUTES_PER_DEVICE = _num("MANUAL_MINUTES_PER_DEVICE", 3, float)

    POLICY_NTP_SERVER = os.getenv("POLICY_NTP_SERVER") or "192.168.56.1"
    POLICY_BANNER = os.getenv("POLICY_BANNER") or "Authorized access only. Activity is monitored."


if Config.MODE not in ("simulation", "live"):
    raise SystemExit("NETPILOT_MODE must be 'simulation' or 'live' (check your .env file).")