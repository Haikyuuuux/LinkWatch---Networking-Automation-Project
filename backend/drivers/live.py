"""Live driver: real Cisco IOS devices over SSH using Netmiko."""
import os
from contextlib import contextmanager

from ..config import Config
from . import DeviceError


class LiveSession:
    def __init__(self, conn):
        self._conn = conn

    def run(self, command):
        return self._conn.send_command(command, read_timeout=Config.SSH_READ_TIMEOUT)

    def config(self, lines):
        return self._conn.send_config_set(lines, read_timeout=Config.SSH_READ_TIMEOUT)

    def save(self):
        self._conn.save_config()


def _credentials(device):
    ref = device["credentials"]
    user = os.getenv(f"NETPILOT_{ref}_USERNAME")
    password = os.getenv(f"NETPILOT_{ref}_PASSWORD")
    if not (user and password):
        raise DeviceError(f"No login configured for '{ref}'. Set NETPILOT_{ref}_USERNAME and "
                          f"NETPILOT_{ref}_PASSWORD in .env and restart NetPilot.")
    return user, password, os.getenv(f"NETPILOT_{ref}_SECRET")


_LEGACY_KEX = ("diffie-hellman-group14-sha1", "diffie-hellman-group-exchange-sha1")
_LEGACY_HOSTKEYS = ("ssh-rsa",)


def _allow_legacy_ssh():
    """Lab-only: IOSv/IOSvL2 images offer only old SSH algorithms that new paramiko versions stop proposing.

    Re-enables them (when this paramiko version still implements them). Applies to this Python process only.
    """
    try:
        import paramiko
        transport = paramiko.Transport
        for attr, wanted, table in (("_preferred_kex", _LEGACY_KEX, "_kex_info"),
                                    ("_preferred_keys", _LEGACY_HOSTKEYS, "_key_info")):
            current = tuple(getattr(transport, attr, ()))
            known = getattr(transport, table, {})
            extra = tuple(a for a in wanted if a in known and a not in current)
            if extra:
                setattr(transport, attr, current + extra)
    except Exception:  # never let this helper break a connection attempt
        pass


def _reason(exc):
    """Explain WHY a connection failed, using the underlying socket/SSH error when there is one."""
    inner = exc.__cause__ or exc.__context__ or exc
    text = " ".join(str(inner).split())[:200]
    low = text.lower() + " " + " ".join(str(exc).lower().split())
    if "refused" in low or "10061" in low:
        hint = "The device refused the connection: SSH is not enabled on it (RSA keys or the vty lines are missing)."
    elif any(w in low for w in ("kex", "key exchange", "no matching", "incompatible", "algorithm", "negotiat")):
        hint = ("SSH algorithm mismatch between this PC and the device. If this persists, run: "
                'pip install "paramiko==3.4.1"')
    elif "banner" in low or "reset" in low or "10054" in low:
        hint = "The device accepted the connection but dropped SSH (still booting, or an SSH setup problem)."
    elif "timed out" in low or "10060" in low or "unreachable" in low:
        hint = "No answer: the device is off, not configured, or this PC cannot reach it. Try ping first."
    else:
        hint = "Could not open an SSH session."
    return f"{hint} [{type(inner).__name__}: {text}]" if text else hint


@contextmanager
def open_live(device):
    from netmiko import ConnectHandler, NetmikoAuthenticationException, NetmikoTimeoutException

    user, password, secret = _credentials(device)
    _allow_legacy_ssh()
    params = {"device_type": device["platform"], "host": device["host"], "username": user, "password": password,
              "conn_timeout": Config.SSH_CONN_TIMEOUT, "auth_timeout": Config.SSH_CONN_TIMEOUT + 5,
              "banner_timeout": Config.SSH_CONN_TIMEOUT + 5, "timeout": Config.SSH_READ_TIMEOUT}
    if secret:
        params["secret"] = secret
    where = f"{device['name']} ({device['host']})"
    conn = None
    try:
        conn = ConnectHandler(**params)
        if secret:
            conn.enable()
        yield LiveSession(conn)
    except DeviceError:
        raise
    except NetmikoAuthenticationException:
        raise DeviceError(f"Login failed on {where}. Check the username and password in .env.")
    except NetmikoTimeoutException as exc:
        raise DeviceError(f"Cannot connect to {where}. {_reason(exc)}")
    except OSError as exc:
        raise DeviceError(f"Network error talking to {where}. {_reason(exc)}")
    except Exception as exc:
        raise DeviceError(f"Unexpected device error on {where} ({type(exc).__name__}).")
    finally:
        if conn is not None:
            try:
                conn.disconnect()
            except Exception:
                pass