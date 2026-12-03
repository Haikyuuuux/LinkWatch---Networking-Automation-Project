"""Settings loaded from environment variables / .env."""
import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


def _num(name, default, cast=int):
    try:
        return cast(os.getenv(name, default))
    except (TypeError, ValueError):
        return cast(default)


class Config:
    BASE_DIR = BASE_DIR
    FRONTEND_DIR = BASE_DIR / "frontend"
    MODE = os.getenv("NETPILOT_MODE", "simulation").strip().lower()
    DATA_DIR = Path(os.getenv("NETPILOT_DATA", BASE_DIR / "data"))
    INVENTORY_FILE = DATA_DIR / "inventory.json"
    BACKUP_DIR = DATA_DIR / "backups"
    HISTORY_FILE = DATA_DIR / "history.jsonl"
    CONFIG_MONITOR_FILE = DATA_DIR / f"config_monitor_{MODE}.json"

    HOST = os.getenv("NETPILOT_HOST", "127.0.0.1")
    PORT = _num("NETPILOT_PORT", 5000)
    DEBUG = os.getenv("FLASK_DEBUG", "false").strip().lower() in ("1", "true", "yes", "on")

    SSH_CONN_TIMEOUT = _num("SSH_CONN_TIMEOUT", 10)
    SSH_READ_TIMEOUT = _num("SSH_READ_TIMEOUT", 30)
    SSH_PROBE_TIMEOUT = _num("SSH_PROBE_TIMEOUT", 1.5, float)
    AUTO_MONITOR_INTERVAL = 10
    AUTO_DISCOVERY_INTERVAL = 30
    CONFIG_MONITOR_INTERVAL = max(30, _num("CONFIG_MONITOR_INTERVAL", 60))
    MAX_WORKERS = _num("MAX_WORKERS", 8)
    SIM_DELAY = _num("SIM_DELAY", 0.6, float)
    MANUAL_MINUTES_PER_DEVICE = _num("MANUAL_MINUTES_PER_DEVICE", 3, float)

    POLICY_NTP_SERVER = os.getenv("POLICY_NTP_SERVER", "192.168.56.1")
    POLICY_BANNER = os.getenv("POLICY_BANNER", "Authorized access only. Activity is monitored.")


if Config.MODE not in ("simulation", "live"):
    raise SystemExit("NETPILOT_MODE must be 'simulation' or 'live' (check your .env file).")
