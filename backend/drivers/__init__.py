"""Device-session drivers (simulation and live SSH)."""
from contextlib import contextmanager

from ..config import Config


class DeviceError(Exception):
    """A device problem that is safe to show to the user."""


@contextmanager
def open_session(device):
    """Open a session to one device (a dict from the inventory)."""
    if Config.MODE == "simulation":
        from .simulator import open_sim
        with open_sim(device) as session:
            yield session
    else:
        from .live import open_live
        with open_live(device) as session:
            yield session
