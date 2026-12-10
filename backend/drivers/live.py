"""Live driver: real Cisco IOS devices over SSH using Netmiko."""
import os
import threading
from contextlib import contextmanager

from ..config import Config
from . import DeviceError

_locks_guard = threading.Lock()
_device_locks = {}


def _host_lock(host):
    with _locks_guard:
        lock = _device_locks.get(host)
        if lock is None:
            lock = threading.Lock()
            _device_locks[host] = lock
        return lock


def is_host_busy(host):
    with _locks_guard:
        lock = _device_locks.get(host)
        return bool(lock and lock.locked())


class LiveSession:
    def __init__(self, conn):
        self._conn = conn
        self.last_op = None

    def run(self, command):
        self.last_op = command
        return self._conn.send_command(command, read_timeout=Config.SSH_READ_TIMEOUT)

    def config(self, lines):
        self.last_op = "configure terminal"
        out = self._conn.send_config_set(
            lines,
            read_timeout=Config.SSH_READ_TIMEOUT,
            cmd_verify=False,
        )
        if any(str(line).strip().lower().startswith("hostname ") for line in lines):
            try:
                self._conn.set_base_prompt()
            except Exception:
                pass
        return out

    def save(self):
        self.last_op = "save_config"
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
    from netmiko.exceptions import ReadTimeout
    import paramiko

    user, password, secret = _credentials(device)
    _allow_legacy_ssh()
    params = {"device_type": device["platform"], "host": device["host"], "username": user, "password": password,
              "conn_timeout": Config.SSH_CONN_TIMEOUT, "auth_timeout": Config.SSH_CONN_TIMEOUT + 5,
              "banner_timeout": Config.SSH_BANNER_TIMEOUT, "blocking_timeout": max(30, Config.SSH_CONN_TIMEOUT),
              "timeout": Config.SSH_READ_TIMEOUT, "read_timeout_override": Config.SSH_READ_TIMEOUT}
    if secret:
        params["secret"] = secret
    where = f"{device['name']} ({device['host']})"
    host_lock = _host_lock(device["host"])
    conn = None
    session = None
    connected = False
    with host_lock:
        try:
            conn = ConnectHandler(**params)
            if secret:
                conn.enable()
            connected = True
            session = LiveSession(conn)
            yield session
        except DeviceError:
            raise
        except NetmikoAuthenticationException:
            raise DeviceError(f"Login failed on {where}. Check the username and password in .env.")
        except NetmikoTimeoutException as exc:
            if connected:
                op = f" during '{session.last_op}'" if session and session.last_op else ""
                raise DeviceError(
                    f"Command timed out on {where}{op} after connecting. [{type(exc).__name__}: {str(exc)[:200]}]"
                )
            raise DeviceError(f"Cannot connect to {where}. {_reason(exc)}")
        except ReadTimeout as exc:
            if connected:
                op = f" while running '{session.last_op}'" if session and session.last_op else ""
                raise DeviceError(
                    f"Command read timed out on {where} after {Config.SSH_READ_TIMEOUT} seconds{op}."
                ) from exc
            detail = " ".join(str(exc).split())[:160]
            hint = f" [{detail}]" if detail else ""
            raise DeviceError(f"Cannot read the SSH response from {where} during login/prompt setup.{hint}") from exc
        except (paramiko.ssh_exception.SSHException, paramiko.SSHException) as exc:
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