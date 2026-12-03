"""Run one task per device in parallel as a background job the browser can poll."""
import copy
import logging
import threading
import time
import uuid
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

from .config import Config
from .drivers import DeviceError
from .store import now_iso

log = logging.getLogger("netpilot.jobs")
_jobs = OrderedDict()
_lock = threading.Lock()


def _start(kind, devices, worker, on_done, meta, unique):
    job = {
        "id": uuid.uuid4().hex[:10], "kind": kind, "status": "running", "started_at": now_iso(),
        "finished_at": None, "wall_seconds": None, "summary": None, "meta": meta or {},
        "devices": {d["name"]: {"status": "queued", "message": "", "duration": None, "result": None} for d in devices},
    }
    with _lock:
        if unique:
            existing = next(
                (current for current in reversed(_jobs.values())
                 if current["kind"] == kind and current["status"] == "running"),
                None,
            )
            if existing:
                return existing["id"], False
        _jobs[job["id"]] = job
        while len(_jobs) > 50:
            _jobs.popitem(last=False)
    threading.Thread(target=_run, args=(job, devices, worker, on_done), daemon=True).start()
    return job["id"], True


def start(kind, devices, worker, on_done=None, meta=None):
    job_id, _ = _start(kind, devices, worker, on_done, meta, unique=False)
    return job_id


def start_unique(kind, devices, worker, on_done=None, meta=None):
    """Start a job only when one of the same kind is not already running."""
    return _start(kind, devices, worker, on_done, meta, unique=True)


def _run(job, devices, worker, on_done):
    t0 = time.monotonic()

    def one(device):
        entry = job["devices"][device["name"]]
        entry["status"] = "running"
        began = time.monotonic()
        try:
            result = worker(device)
            entry["result"] = result
            entry["message"] = (result or {}).get("message", "done")
            entry["status"] = "ok"
        except DeviceError as exc:
            entry["message"], entry["status"] = str(exc), "failed"
        except Exception as exc:  # keep the job alive whatever one device does
            log.exception("Job %s failed on %s", job["kind"], device["name"])
            entry["message"], entry["status"] = f"Unexpected error ({type(exc).__name__}).", "failed"
        entry["duration"] = round(time.monotonic() - began, 2)

    with ThreadPoolExecutor(max_workers=max(1, min(Config.MAX_WORKERS, len(devices)))) as pool:
        list(pool.map(one, devices))

    job["wall_seconds"] = round(time.monotonic() - t0, 2)
    entries = job["devices"].values()
    seq = sum(e["duration"] or 0 for e in entries)
    job["summary"] = {
        "devices": len(job["devices"]), "ok": sum(e["status"] == "ok" for e in entries),
        "failed": sum(e["status"] == "failed" for e in entries),
        "wall_seconds": job["wall_seconds"], "sequential_seconds": round(seq, 2),
        "manual_estimate_seconds": round(len(job["devices"]) * Config.MANUAL_MINUTES_PER_DEVICE * 60, 1),
        "manual_minutes_per_device": Config.MANUAL_MINUTES_PER_DEVICE,
    }
    if on_done:
        try:
            on_done(job)
        except Exception:
            log.exception("on_done failed for job %s", job["kind"])
    job["finished_at"] = now_iso()
    job["status"] = "done"


def get(job_id):
    with _lock:
        job = _jobs.get(job_id)
        return copy.deepcopy(job) if job else None
