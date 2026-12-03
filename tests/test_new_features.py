import json
import tempfile
import threading
import time
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

from backend.app import create_app
from backend import api, jobs
from backend.config import Config
from backend import store
from backend.services import changes, config_watch, facts, monitor, reachability
from backend.drivers import DeviceError


class ReachabilityParserTests(unittest.TestCase):
    def test_parses_ping_and_ospf_neighbor_output(self):
        self.assertTrue(reachability.parse_ping("Success rate is 100 percent (1/1)"))
        self.assertFalse(reachability.parse_ping("Success rate is 0 percent (0/1)"))
        neighbors = reachability.parse_ospf_neighbors(
            "Neighbor ID     Pri   State           Dead Time   Address         Interface\n"
            "2.2.2.2         1     FULL/DR         00:00:34    10.0.12.2       Gi0/1"
        )
        self.assertEqual(neighbors, [{
            "neighbor_id": "2.2.2.2", "state": "FULL/DR", "address": "10.0.12.2", "interface": "Gi0/1",
        }])

    def test_rejects_unrecognized_ping_response(self):
        with self.assertRaises(DeviceError):
            reachability.parse_ping("Destination host unreachable")


class AvailabilityProbeTests(unittest.TestCase):
    def test_live_probe_checks_tcp_ssh_without_running_device_commands(self):
        old_mode = Config.MODE
        Config.MODE = "live"
        try:
            with patch("backend.services.monitor.socket.create_connection") as connect:
                result = monitor._probe_device({"name": "R1", "host": "192.0.2.1"})
            self.assertTrue(result["reachable"])
            connect.assert_called_once_with(("192.0.2.1", 22), timeout=Config.SSH_PROBE_TIMEOUT)
        finally:
            Config.MODE = old_mode

    def test_live_probe_reports_closed_ssh_port_as_unreachable(self):
        old_mode = Config.MODE
        Config.MODE = "live"
        try:
            with patch(
                "backend.services.monitor.socket.create_connection",
                side_effect=ConnectionRefusedError,
            ):
                result = monitor._probe_device({"name": "R1", "host": "192.0.2.1"})
            self.assertFalse(result["reachable"])
        finally:
            Config.MODE = old_mode


class ConfigWatchTests(unittest.TestCase):
    class Session:
        def __init__(self, config):
            self.config = config

        def run(self, command):
            if command != "show running-config":
                raise AssertionError(f"Unexpected command: {command}")
            return self.config

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.old_monitor_file = Config.CONFIG_MONITOR_FILE
        self.old_state = store.state["config_monitor"]
        Config.CONFIG_MONITOR_FILE = Path(self.tempdir.name) / "monitor.json"
        self.configs = {"R1": "hostname R1\nusername admin secret original\n"}
        self.device = [{"name": "R1", "host": "192.0.2.1"}]
        self.session_patch = patch(
            "backend.services.config_watch.open_session",
            side_effect=lambda device: nullcontext(self.Session(self.configs[device["name"]])),
        )
        self.log_patch = patch("backend.services.config_watch.store.log_event")
        self.session_patch.start()
        self.log_patch.start()

    def tearDown(self):
        self.session_patch.stop()
        self.log_patch.stop()
        Config.CONFIG_MONITOR_FILE = self.old_monitor_file
        store.state["config_monitor"] = self.old_state
        self.tempdir.cleanup()

    def test_persists_baseline_and_alerts_with_redacted_diff_on_change(self):
        baseline = config_watch.scan_once(self.device)
        self.assertEqual(baseline["devices"]["R1"]["status"], "baseline")
        self.assertEqual(baseline["alerts"], [])

        self.configs["R1"] = (
            "hostname R1\nusername admin secret changed-secret\n"
            "interface Loopback0\n ip address 1.1.1.1 255.255.255.255\n"
        )
        changed = config_watch.scan_once(self.device)
        self.assertEqual(len(changed["alerts"]), 1)
        alert = changed["alerts"][0]
        diff_text = "\n".join(line["text"] for line in alert["changes"])
        self.assertIn("Loopback0", diff_text)
        self.assertIn("<redacted>", diff_text)
        self.assertNotIn("original", diff_text)
        self.assertNotIn("changed-secret", diff_text)
        self.assertIn("compliance", alert)

        unchanged = config_watch.scan_once(self.device)
        self.assertEqual(len(unchanged["alerts"]), 1)
        saved = json.loads(Config.CONFIG_MONITOR_FILE.read_text(encoding="utf-8"))
        self.assertNotIn("changed-secret", saved["devices"]["R1"]["config"])
        self.assertIn("<redacted>", saved["devices"]["R1"]["config"])

        self.configs["R1"] = self.configs["R1"].replace("changed-secret", "another-secret")
        secret_change = config_watch.scan_once(self.device)["alerts"][0]
        self.assertIn("Sensitive configuration value changed", secret_change["summary"])
        self.assertNotIn("another-secret", str(secret_change["changes"]))


class TopologyLinkStateTests(unittest.TestCase):
    def test_retains_previously_discovered_link_when_interface_goes_down(self):
        link = {"a": "R1", "a_if": "GigabitEthernet0/1", "b": "R2", "b_if": "GigabitEthernet0/1"}
        devices = [
            {"name": "R1", "host": "192.0.2.1", "role": "router"},
            {"name": "R2", "host": "192.0.2.2", "role": "router"},
        ]
        previous_facts = {
            name: {"reachable": True, "interfaces": [
                {"name": "GigabitEthernet0/1", "status": "up", "protocol": "up"},
            ], "neighbors": []}
            for name in ("R1", "R2")
        }
        with store.lock:
            store.state["facts"] = previous_facts
            store.state["topology"] = {"links": [link]}
            store.state["facts"]["R1"]["interfaces"][0].update(status="administratively down", protocol="down")
        topology = facts.build_topology(devices)
        self.assertEqual(len(topology["links"]), 1)
        self.assertEqual(topology["links"][0]["status"], "down")


class RollbackPlanTests(unittest.TestCase):
    def test_new_loopback_rollback_removes_only_the_created_interface(self):
        plan = changes._rollback_plan("loopback", {}, "hostname R1\ninterface GigabitEthernet0/0\n ip address 192.0.2.1 255.255.255.0\n!\n")
        self.assertEqual(plan["commands"], ["no interface Loopback0"])
        self.assertTrue(changes._rollback_matches(plan, "hostname R1\n"))

    def test_multiline_banner_does_not_get_an_unsafe_rollback(self):
        with self.assertRaises(DeviceError):
            changes._rollback_plan("banner", {}, "banner motd ^C\nExisting notice\n^C\n")


class SimulationFeatureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.old_mode, cls.old_delay = Config.MODE, Config.SIM_DELAY
        cls.old_log_event = store.log_event
        Config.MODE, Config.SIM_DELAY = "simulation", 0
        store.log_event = Mock()
        cls.app = create_app()
        cls.client = cls.app.test_client()

    @classmethod
    def tearDownClass(cls):
        Config.MODE, Config.SIM_DELAY = cls.old_mode, cls.old_delay
        store.log_event = cls.old_log_event

    def setUp(self):
        self.client.post("/api/sim/reset", json={})

    def run_job(self, kind, body=None):
        response = self.client.post(f"/api/jobs/{kind}", json=body or {})
        self.assertEqual(response.status_code, 202)
        job_id = response.get_json()["data"]["job_id"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            job = self.client.get(f"/api/jobs/{job_id}").get_json()["data"]
            if job["status"] != "running":
                return job
            time.sleep(0.01)
        self.fail(f"{kind} job did not finish")

    def test_link_failure_is_shown_after_cdp_neighbor_disappears(self):
        self.run_job("discover")
        initial = self.client.get("/api/state").get_json()["data"]["topology"]
        link = next(l for l in initial["links"] if {l["a"], l["b"]} == {"R1", "R2"})
        self.assertEqual(link["status"], "up")

        down = self.client.post("/api/sim/link", json={"device": "R1", "interface": "GigabitEthernet0/1"})
        self.assertFalse(down.get_json()["data"]["up"])
        self.run_job("discover")
        updated = self.client.get("/api/state").get_json()["data"]["topology"]
        failed = next(l for l in updated["links"] if {l["a"], l["b"]} == {"R1", "R2"})
        self.assertEqual(failed["status"], "down")
        restored = self.client.post("/api/sim/link", json={"device": "R1", "interface": "GigabitEthernet0/1"})
        self.assertTrue(restored.get_json()["data"]["up"])
        self.run_job("discover")
        recovered = self.client.get("/api/state").get_json()["data"]["topology"]
        link = next(l for l in recovered["links"] if {l["a"], l["b"]} == {"R1", "R2"})
        self.assertEqual(link["status"], "up")

    def test_reachability_and_rollback_jobs_complete(self):
        created = self.run_job("bulk", {"change": "loopback", "params": {}})
        self.assertEqual(created["summary"]["ok"], 4)
        health = self.run_job("reachability")
        self.assertEqual(health["summary"]["ok"], 4)
        saved = self.client.get("/api/state").get_json()["data"]["reachability"]
        self.assertEqual(len(saved["rows"]), 4)
        self.assertTrue(all(result["reachable"] for result in saved["rows"][0]["pings"].values()))
        self.client.post("/api/sim/outage", json={"device": "R3"})
        degraded = self.run_job("reachability")
        self.assertEqual(degraded["summary"]["failed"], 1)
        degraded_rows = self.client.get("/api/state").get_json()["data"]["reachability"]["rows"]
        self.assertTrue(next(row for row in degraded_rows if row["device"] == "R3")["error"])
        self.client.post("/api/sim/outage", json={"device": "R3"})

        changed = self.run_job("bulk", {"change": "ntp", "params": {"server": "192.0.2.99"}})
        self.assertEqual(changed["summary"]["ok"], 4)
        rollback = self.client.get("/api/rollback/latest").get_json()["data"]
        self.assertEqual(len(rollback["devices"]), 4)
        response = self.client.post(f"/api/jobs/{rollback['job_id']}/rollback", json={})
        self.assertEqual(response.status_code, 202)
        job_id = response.get_json()["data"]["job_id"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            job = self.client.get(f"/api/jobs/{job_id}").get_json()["data"]
            if job["status"] != "running":
                break
            time.sleep(0.01)
        self.assertEqual(job["summary"]["ok"], 4)
        previous = self.client.get("/api/rollback/latest").get_json()["data"]
        self.assertEqual(previous["change"], "loopback")
        response = self.client.post(f"/api/jobs/{previous['job_id']}/rollback", json={})
        self.assertEqual(response.status_code, 202)
        job_id = response.get_json()["data"]["job_id"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            job = self.client.get(f"/api/jobs/{job_id}").get_json()["data"]
            if job["status"] != "running":
                break
            time.sleep(0.01)
        self.assertEqual(job["summary"]["ok"], 4)
        self.assertIsNone(self.client.get("/api/rollback/latest").get_json()["data"])

    def test_monitor_discovers_after_all_devices_recover(self):
        self.client.post("/api/sim/outage", json={"device": "R3"})
        waiting = self.client.get("/api/monitor").get_json()["data"]
        self.assertFalse(waiting["all_reachable"])
        self.assertIsNone(waiting["discovery_job_id"])

        self.client.post("/api/sim/outage", json={"device": "R3"})
        ready = self.client.get("/api/monitor").get_json()["data"]
        self.assertTrue(ready["all_reachable"])
        self.assertTrue(ready["discovery_started"])
        self.assertIsNotNone(ready["discovery_job_id"])

        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            job = self.client.get(f"/api/jobs/{ready['discovery_job_id']}").get_json()["data"]
            if job["status"] != "running":
                break
            time.sleep(0.01)
        self.assertEqual(job["status"], "done")
        self.assertIsNotNone(self.client.get("/api/state").get_json()["data"]["topology"])

    def test_monitor_refreshes_discovery_on_the_configured_cadence(self):
        info = self.client.get("/api/info").get_json()["data"]
        self.assertEqual(info["monitor_interval_seconds"], 10)
        self.assertEqual(info["discovery_interval_seconds"], 30)

        first = self.client.get("/api/monitor").get_json()["data"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            job = self.client.get(f"/api/jobs/{first['discovery_job_id']}").get_json()["data"]
            if job["status"] != "running":
                break
            time.sleep(0.01)
        self.assertEqual(job["status"], "done")

        api._invalidate_monitor_cache()
        not_due = self.client.get("/api/monitor").get_json()["data"]
        self.assertIsNone(not_due["discovery_job_id"])

        api._monitor_last_discovery = time.monotonic() - Config.AUTO_DISCOVERY_INTERVAL - 1
        api._invalidate_monitor_cache()
        due = self.client.get("/api/monitor").get_json()["data"]
        self.assertTrue(due["discovery_started"])
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            job = self.client.get(f"/api/jobs/{due['discovery_job_id']}").get_json()["data"]
            if job["status"] != "running":
                break
            time.sleep(0.01)
        self.assertEqual(job["status"], "done")


class UniqueJobTests(unittest.TestCase):
    def test_same_kind_jobs_do_not_overlap_when_requested_as_unique(self):
        release = threading.Event()
        device = [{"name": "R1"}]

        def wait_for_release(_):
            release.wait(5)
            return {"message": "finished"}

        first_id, started = jobs.start_unique("test-unique", device, wait_for_release)
        second_id, second_started = jobs.start_unique("test-unique", device, wait_for_release)
        release.set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if jobs.get(first_id)["status"] != "running":
                break
            time.sleep(0.01)

        self.assertTrue(started)
        self.assertFalse(second_started)
        self.assertEqual(first_id, second_id)
        self.assertEqual(jobs.get(first_id)["status"], "done")


if __name__ == "__main__":
    unittest.main()
