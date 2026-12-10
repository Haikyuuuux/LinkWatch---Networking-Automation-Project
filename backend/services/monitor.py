"""Low-cost availability checks used by the browser's automatic monitor."""
import socket
import struct
import time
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

    port = getattr(Config, "SSH_PORT", 22)
    timeout = float(getattr(Config, "SSH_PROBE_TIMEOUT", 3.0))

    for attempt in range(2):
        try:
            with socket.create_connection((device["host"], port), timeout=timeout) as sock:
                # Force an immediate TCP RST on close so Cisco vIOS releases the VTY/SSH slot
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            return {"reachable": True, "message": f"SSH port {port} is open"}
        except TimeoutError:
            break
        except OSError:
            if attempt == 0:
                time.sleep(0.25)

    return {"reachable": False, "message": f"No response on SSH port {port}"}


def probe_devices(devices):
    """Check SSH availability without authenticating or running device commands."""
    if not devices:
        return {}

    workers = max(1, min(16, len(devices)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(_probe_device, devices))
    return {device["name"]: result for device, result in zip(devices, results)}