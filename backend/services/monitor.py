"""Low-cost availability checks used by the browser's automatic monitor."""
import socket
from concurrent.futures import ThreadPoolExecutor

from ..config import Config
from ..drivers import simulator


def _probe_device(device):
    if Config.MODE == "simulation":
        reachable = bool(simulator.sim_status().get(device["name"], False))
        return {
            "reachable": reachable,
            "message": "Simulator is up" if reachable else "Simulator is down",
        }

    try:
        with socket.create_connection(
            (device["host"], 22), timeout=Config.SSH_PROBE_TIMEOUT
        ):
            return {"reachable": True, "message": "SSH port 22 is open"}
    except OSError:
        return {"reachable": False, "message": "No response on SSH port 22"}


def probe_devices(devices):
    """Check SSH availability without authenticating or running device commands."""
    if not devices:
        return {}

    workers = max(1, min(Config.MAX_WORKERS, len(devices)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(_probe_device, devices))
    return {device["name"]: result for device, result in zip(devices, results)}
