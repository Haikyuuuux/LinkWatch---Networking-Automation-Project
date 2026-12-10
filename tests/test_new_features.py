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
from backend.services import changes, config_watch, facts, inventory, monitor, reachability
from backend.services import manual_cli
from backend.drivers import DeviceError, live, open_session, simulator


class ReachabilityParserTests(unittest.TestCase):
    def test_parses_ping_and_ospf_neighbor_output(self):
        self.assertTrue(reachability.parse_ping("Success rate is 100 percent (1/1)"))
        self.assertFalse(reachability.parse_ping("Success rate is 0 percent (0/1)"))
        neighbors = reachability.parse_ospf_neighbors(
            "Neighbor ID     Pri   State           Dead Time   Address         Interface\n"
            "2.2.2.2         1     FULL/DR         00:00:34    10.0.12.2       Gi0/1\n"
            "5.5.5.5         0     FULL/  -        00:00:31    10.0.24.2       Gi0/3"
        )
        self.assertEqual(neighbors, [
            {"neighbor_id": "2.2.2.2", "state": "FULL/DR", "address": "10.0.12.2", "interface": "Gi0/1"},
            {"neighbor_id": "5.5.5.5", "state": "FULL/ -", "address": "10.0.24.2", "interface": "Gi0/3"},
        ])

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

    def test_run_waits_full_interval_after_each_scan(self):
        old_interval = Config.CONFIG_MONITOR_INTERVAL
        Config.CONFIG_MONITOR_INTERVAL = 75
        stop_event = Mock()
        stop_event.wait.side_effect = [False, False]
        stop_event.is_set.side_effect = [False, True]
        try:
            with patch.object(config_watch, "_stop_event", stop_event), \
                 patch.object(config_watch, "scan_once") as scan:
                config_watch._run()
            scan.assert_called_once_with()
            self.assertEqual([5, 75], [call.args[0] for call in stop_event.wait.call_args_list])
        finally:
            Config.CONFIG_MONITOR_INTERVAL = old_interval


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


class InventoryCrudTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.old_file = Config.INVENTORY_FILE
        Config.INVENTORY_FILE = Path(self.tempdir.name) / "inventory.json"
        Config.INVENTORY_FILE.write_text(json.dumps({"lab": {}, "devices": [
            {"name": "R1", "host": "192.0.2.1", "role": "router", "credentials": "CUSTOM", "loopback": "1.1.1.1"}
        ]}), encoding="utf-8")

    def tearDown(self):
        Config.INVENTORY_FILE = self.old_file
        self.tempdir.cleanup()

    def test_create_update_delete_device(self):
        created = inventory.create_device({
            "name": "R2", "host": "192.0.2.2", "role": "router", "loopback": "2.2.2.2"
        })
        self.assertEqual(created["name"], "R2")
        updated = inventory.update_device("R2", {
            "name": "EDGE", "host": "192.0.2.3", "role": "router", "loopback": "2.2.2.3"
        })
        self.assertEqual(updated["device"]["name"], "EDGE")
        updated_r1 = inventory.update_device("R1", {
            "name": "R1", "host": "192.0.2.1", "role": "router", "loopback": "1.1.1.1"
        })
        self.assertEqual(updated_r1["device"]["credentials"], "CUSTOM")
        inventory.delete_device("EDGE")
        self.assertEqual([d["name"] for d in inventory.devices()], ["R1"])

    def test_duplicate_host_and_empty_inventory_are_blocked(self):
        with self.assertRaises(inventory.InventoryError):
            inventory.create_device({"name": None, "host": "192.0.2.9", "role": "router"})
        with self.assertRaises(inventory.InventoryError):
            inventory.create_device({"name": "R2", "host": "192.0.2.1", "role": "router"})
        with self.assertRaises(inventory.InventoryError):
            inventory.delete_device("R1")


class SimulationFeatureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.old_mode, cls.old_delay = Config.MODE, Config.SIM_DELAY
        cls.old_inventory = Config.INVENTORY_FILE
        cls.old_log_event = store.log_event
        cls.tempdir = tempfile.TemporaryDirectory()
        cls.inventory_file = Path(cls.tempdir.name) / "inventory.json"
        cls.inventory_file.write_text(json.dumps({
            "lab": {"name": "NetPilot test lab", "domain": "lab.local"},
            "devices": [
                {"name": "R1", "host": "192.168.56.11", "role": "router", "platform": "cisco_ios", "credentials": "LAB", "loopback": "1.1.1.1"},
                {"name": "R2", "host": "192.168.56.12", "role": "router", "platform": "cisco_ios", "credentials": "LAB", "loopback": "2.2.2.2"},
                {"name": "R3", "host": "192.168.56.13", "role": "router", "platform": "cisco_ios", "credentials": "LAB", "loopback": "3.3.3.3"},
                {"name": "SW1", "host": "192.168.56.14", "role": "switch", "platform": "cisco_ios", "credentials": "LAB", "loopback": "4.4.4.4"},
            ],
        }), encoding="utf-8")
        Config.INVENTORY_FILE = cls.inventory_file
        Config.MODE, Config.SIM_DELAY = "simulation", 0
        store.log_event = Mock()
        cls.app = create_app()
        cls.client = cls.app.test_client()

    @classmethod
    def tearDownClass(cls):
        Config.INVENTORY_FILE = cls.old_inventory
        Config.MODE, Config.SIM_DELAY = cls.old_mode, cls.old_delay
        store.log_event = cls.old_log_event
        simulator.init_simulation(inventory.devices())
        cls.tempdir.cleanup()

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

    def test_manual_cli_show_and_config_jobs_complete(self):
        validated = self.client.post("/api/cli/validate", json={
            "mode": "show", "commands": "show ip int brief", "devices": ["R1"],
        })
        self.assertTrue(validated.get_json()["data"]["valid"])
        empty_targets = self.client.post("/api/jobs/manual_cli", json={
            "commands": "show ip int brief", "devices": [],
        })
        self.assertEqual(empty_targets.status_code, 400)
        show_job = self.run_job("manual_show", {
            "commands": "show ip int brief", "devices": ["R1"],
        })
        self.assertEqual(show_job["summary"]["ok"], 1)
        self.assertIn("GigabitEthernet0/0", show_job["devices"]["R1"]["result"]["output"])

        config_job = self.run_job("manual_config", {
            "commands": "interface Loopback10\n description Manual test\n no shutdown\nend",
            "devices": ["R1"],
        })
        self.assertEqual(config_job["summary"]["ok"], 1)
        self.assertIn("before", config_job["devices"]["R1"]["result"])

        cli_job = self.run_job("manual_cli", {
            "commands": "interface Loopback11\n ip address 10.255.255.11 255.255.255.255\nend\nsh ip int br",
            "devices": ["R1"],
        })
        self.assertEqual(cli_job["summary"]["ok"], 1)
        self.assertIn("Loopback11", cli_job["devices"]["R1"]["result"]["output"])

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
        self.assertEqual(info["monitor_interval_seconds"], Config.AUTO_MONITOR_INTERVAL)
        self.assertEqual(info["discovery_interval_seconds"], Config.AUTO_DISCOVERY_INTERVAL)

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

class ManualCliTests(unittest.TestCase):
    def test_unified_config_and_show_validation(self):
        result = manual_cli.validate_manual_cli(
            "interface Loopback10\n ip address 10.255.255.10 255.255.255.255\nshow ip interface brief",
            [{"name": "R1", "host": "192.0.2.1"}],
        )
        self.assertTrue(result["valid"])
        self.assertEqual(result["mode"], "CONFIG + CHECK")
        self.assertIn("show ip interface brief", result["showCommands"])

    def test_ospf_wildcard_mistake_is_blocked(self):
        result = manual_cli.validate_manual_config(
            "router ospf 1\nnetwork 10.0.12.0 255.255.255.0 area 0",
            [{"name": "R1", "host": "192.0.2.1"}],
        )
        self.assertFalse(result["valid"])
        self.assertTrue(any("wildcard" in error["message"].lower() for error in result["errors"]))
        self.assertTrue(any("0.0.0.255" in error["hint"] for error in result["errors"]))

    def test_management_interface_shutdown_is_blocked(self):
        for cmd in (
            "interface GigabitEthernet0/0\nshutdown",
            "int g0/0\nshut",
            "int g0/0\nsh",
            "int g0/0\nshu",
            "int g0/0\nno ip",
            "int g0/0\nno ip add",
            "int g0/0\nno ip address",
            "int g0/0\nip add 10.0.0.1 255.255.255.0",
            "int range g0/0 - 2\nshut",
            "int g0/0\nswitchport",
            "int g0/0\nsw",
            "default interface g0/0",
        ):
            result = manual_cli.validate_manual_config(cmd, [{"name": "R1", "host": "192.0.2.1"}])
            self.assertFalse(result["valid"], cmd)
            self.assertTrue(any("lockout" in error["message"].lower() for error in result["errors"]), cmd)

        safe = manual_cli.validate_manual_config(
            "int g0/0\ndescription MGMT link\nno cdp enable\nno shut",
            [{"name": "R1", "host": "192.0.2.1"}],
        )
        self.assertTrue(safe["valid"], safe["errors"])

    def test_mode_entry_and_save_boilerplate_are_blocked_with_hints(self):
        for cmd in ("configure terminal\ninterface Loopback10", "write memory", "do show ip int brief"):
            result = manual_cli.validate_manual_cli(cmd, [{"name": "R1", "host": "192.0.2.1"}])
            self.assertFalse(result["valid"], cmd)

        trailing_end = manual_cli.validate_manual_cli(
            "interface Loopback10\n ip address 10.255.255.10 255.255.255.255\nend",
            [{"name": "R1", "host": "192.0.2.1"}],
        )
        self.assertTrue(trailing_end["valid"])

    def test_show_validation_normalizes_aliases(self):
        result = manual_cli.validate_manual_show("show ip int brief\nping 10.0.12.2\nsh run\nping 10.0.12.2 repeat 3")
        self.assertTrue(result["valid"])
        self.assertIn("show ip interface brief", result["commands"])
        self.assertIn("ping 10.0.12.2 repeat 1 timeout 1", result["commands"])
        self.assertIn("show running-config", result["commands"])
        self.assertIn("ping 10.0.12.2 repeat 3", result["commands"])

    def test_risky_command_returns_warning(self):
        result = manual_cli.validate_manual_config(
            "ip http server",
            [{"name": "R1", "host": "192.0.2.1"}],
        )
        self.assertTrue(result["valid"])
        self.assertTrue(result["warnings"])


class LiveDriverErrorTests(unittest.TestCase):
    def test_command_read_timeout_is_reported_as_command_timeout(self):
        from netmiko.exceptions import ReadTimeout
        conn = Mock()
        conn.send_command.side_effect = ReadTimeout("Pattern not detected")
        old_mode = Config.MODE
        Config.MODE = "live"
        try:
            with patch.dict("os.environ", {"NETPILOT_LAB_USERNAME": "u", "NETPILOT_LAB_PASSWORD": "p"}), \
                 patch("netmiko.ConnectHandler", return_value=conn):
                with self.assertRaisesRegex(DeviceError, "Command read timed out on R4"):
                    with live.open_live({
                        "name": "R4", "host": "192.0.2.15", "platform": "cisco_ios", "credentials": "LAB"
                    }) as session:
                        session.run("show running-config")
        finally:
            Config.MODE = old_mode

    def test_legacy_algorithm_error_is_reported_as_ssh_mismatch(self):
        import paramiko
        exc = paramiko.SSHException("no acceptable kex algorithm")
        self.assertIn("SSH algorithm mismatch", live._reason(exc))
        self.assertIn("paramiko==3.4.1", live._reason(exc))

    def test_post_connect_read_timeout_reports_command_timeout(self):
        from netmiko import NetmikoTimeoutException
        conn = Mock()
        conn.send_command.side_effect = NetmikoTimeoutException("Read timed out")
        old_mode = Config.MODE
        Config.MODE = "live"
        try:
            with patch.dict("os.environ", {"NETPILOT_LAB_USERNAME": "u", "NETPILOT_LAB_PASSWORD": "p"}), \
                 patch("netmiko.ConnectHandler", return_value=conn):
                with self.assertRaises(DeviceError) as ctx:
                    with live.open_live({"name": "R4", "host": "192.168.56.15", "platform": "cisco_ios", "credentials": "LAB"}) as s:
                        s.run("show running-config")
            self.assertIn("Command timed out on R4", str(ctx.exception))
            conn.disconnect.assert_called_once()
        finally:
            Config.MODE = old_mode

    def test_hostname_change_updates_base_prompt(self):
        conn = Mock()
        conn.send_config_set.return_value = "R4(config)#hostname EDGE"
        session = live.LiveSession(conn)
        session.config(["hostname EDGE"])
        conn.set_base_prompt.assert_called_once()


class R4SimulatorAndTopologyTests(unittest.TestCase):
    def test_r4_links_with_r2_when_present_in_simulation_inventory(self):
        old_mode, old_delay = Config.MODE, Config.SIM_DELAY
        Config.MODE, Config.SIM_DELAY = "simulation", 0
        try:
            devices = [
                {"name": "R2", "host": "192.168.56.12", "role": "router", "loopback": "2.2.2.2"},
                {"name": "R4", "host": "192.168.56.15", "role": "router", "loopback": None},
            ]
            simulator.init_simulation(devices)
            with open_session(devices[1]) as session:
                cdp = session.run("show cdp neighbors detail")
            self.assertIn("Device ID: R2.lab.local", cdp)
            self.assertIn("Interface: GigabitEthernet0/1", cdp)
        finally:
            Config.MODE, Config.SIM_DELAY = old_mode, old_delay
            simulator.init_simulation(inventory.devices())


class ManualWorkerPreflightTests(unittest.TestCase):
    def test_unreachable_device_is_skipped_before_opening_ssh_session(self):
        device = {"name": "R1", "host": "192.0.2.1"}
        worker = Mock(return_value={"message": "done"})
        with patch("backend.api.monitor.probe_devices", return_value={
            "R1": {"reachable": False, "message": "No response on SSH port 22"},
        }):
            with self.assertRaises(DeviceError) as error:
                api._manual_worker(worker)(device)
        self.assertIn("Skipped R1", str(error.exception))
        worker.assert_not_called()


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


class MultiProtocolAndTopologyAgnosticTests(unittest.TestCase):
    def test_parses_eigrp_bgp_rip_protocols_and_route_summary(self):
        protocols = reachability.parse_ip_protocols(
            'Routing Protocol is "eigrp 100"\n'
            'Routing Protocol is "bgp 65001"\n'
            'Routing Protocol is "rip"\n'
        )
        self.assertEqual(protocols, ["eigrp", "bgp", "rip"])

        eigrp = reachability.parse_eigrp_neighbors(
            "EIGRP-IPv4 Neighbors for AS(100)\n"
            "H   Address                 Interface              Hold Uptime   SRTT   RTO  Q  Seq\n"
            "0   10.0.12.2               Gi0/1                    12 00:14:21   14   200  0  12\n"
        )
        self.assertEqual(len(eigrp), 1)
        self.assertEqual(eigrp[0]["protocol"], "EIGRP")
        self.assertEqual(eigrp[0]["neighbor_id"], "10.0.12.2")
        self.assertTrue(eigrp[0]["healthy"])

        bgp = reachability.parse_bgp_neighbors(
            "Neighbor        V           AS MsgRcvd MsgSent   TblVer  InQ OutQ Up/Down  State/PfxRcd\n"
            "10.0.12.2       4        65002      15      14        5    0    0 00:10:05        2\n"
            "10.0.13.2       4        65003       0       0        1    0    0 never    Active\n"
        )
        self.assertEqual(len(bgp), 2)
        self.assertTrue(bgp[0]["healthy"])
        self.assertIn("Established", bgp[0]["state"])
        self.assertFalse(bgp[1]["healthy"])
        self.assertEqual(bgp[1]["state"], "Active")

        rip = reachability.parse_rip_neighbors(
            "R    10.20.0.0/24 [120/1] via 10.0.12.2, 00:00:12, GigabitEthernet0/1\n"
            "R    10.30.0.0/24 [120/1] via 10.0.12.2, 00:00:10, GigabitEthernet0/1\n"
        )
        self.assertEqual(len(rip), 1)
        self.assertEqual(rip[0]["protocol"], "RIP")
        self.assertIn("2 routes", rip[0]["state"])

        summary = reachability.parse_route_summary(
            "Route Source    Networks    Subnets     Replicates  Overhead    Memory (bytes)\n"
            "connected       0           3           0           192         912\n"
            "static          1           1           0           128         608\n"
            "Total           1           4           0           320         1520\n"
        )
        self.assertEqual(summary["connected"], 3)
        self.assertEqual(summary["static"], 2)

    def test_collect_device_supports_eigrp_and_static_topologies(self):
        class FakeSession:
            def __init__(self, responses):
                self.responses = responses

            def run(self, command):
                return self.responses.get(command, "")

        r1 = {"name": "R1", "host": "192.168.56.21", "role": "router", "loopback": None}
        r2 = {"name": "R2", "host": "192.168.56.22", "role": "router", "loopback": None}

        eigrp_session = FakeSession({
            "ping 192.168.56.22 repeat 1 timeout 1": "Success rate is 100 percent (1/1)",
            "show ip protocols": 'Routing Protocol is "eigrp 100"\n',
            "show ip route summary": "connected 0 2 0 0 0\n",
            "show ip eigrp neighbors": "0   10.0.12.2   Et0/1   11 00:05:00  10 200 0 5\n",
        })
        with patch("backend.services.reachability.open_session", return_value=nullcontext(eigrp_session)):
            res = reachability.collect_device(r1, [r1, r2])
        self.assertEqual(res["protocols"], ["eigrp"])
        self.assertEqual(len(res["routing_neighbors"]), 1)
        self.assertEqual(res["routing_neighbors"][0]["protocol"], "EIGRP")
        self.assertIn("1 EIGRP neighbor", res["message"])

        static_session = FakeSession({
            "ping 192.168.56.22 repeat 1 timeout 1": "Success rate is 100 percent (1/1)",
            "show ip protocols": "",
            "show ip route summary": "static 2 0 0 0 0\n",
        })
        with patch("backend.services.reachability.open_session", return_value=nullcontext(static_session)):
            res_static = reachability.collect_device(r1, [r1, r2])
        self.assertEqual(res_static["protocols"], ["static"])
        self.assertEqual(res_static["routing_neighbors"], [])
        self.assertIn("static routing", res_static["message"])

    def test_lldp_fallback_and_fresh_topology_discovery(self):
        lldp_neighbors = facts.parse_lldp(
            "------------------------------------------------\n"
            "Local Intf: Gi0/1\n"
            "Chassis id: aabb.cc00.0200\n"
            "Port id: Et0/0\n"
            "System Name: CORE2.lab.local\n"
            "    IP: 192.168.56.22\n"
        )
        self.assertEqual(lldp_neighbors, [{
            "device": "CORE2",
            "local_interface": "GigabitEthernet0/1",
            "remote_interface": "Ethernet0/0",
            "ip": "192.168.56.22",
        }])

        devices = [
            {"name": "R1", "host": "192.168.56.11", "role": "router"},
            {"name": "R2", "host": "192.168.56.12", "role": "router"},
        ]
        with store.lock:
            store.state["facts"] = {
                "R1": {"reachable": True, "interfaces": [{"name": "GigabitEthernet0/1", "status": "administratively down", "protocol": "down"}], "neighbors": []},
                "R2": {"reachable": True, "interfaces": [{"name": "GigabitEthernet0/1", "status": "administratively down", "protocol": "down"}], "neighbors": []},
            }
            store.state["topology"] = {"links": [{"a": "R1", "a_if": "GigabitEthernet0/1", "b": "R2", "b_if": "GigabitEthernet0/1"}]}
        fresh_topo = facts.build_topology(devices, fresh=True)
        self.assertEqual(fresh_topo["links"], [])

    def test_manual_cli_accepts_eigrp_bgp_rip_static_vlan_and_auto_mgmt_guard(self):
        multi = manual_cli.validate_manual_cli(
            "router eigrp 100\n no auto-summary\n network 10.0.0.0 0.255.255.255\nexit\n"
            "router bgp 65001\n neighbor 10.0.12.2 remote-as 65002\nexit\n"
            "router rip\n version 2\n network 10.0.0.0\nexit\n"
            "ip route 192.168.100.0 255.255.255.0 10.0.12.2\n"
            "vlan 10\n name USERS\nexit\n"
            "show ip eigrp neighbors\nshow ip bgp summary\nshow vlan brief\ntraceroute 10.0.12.2",
            [{"name": "R1", "host": "192.168.56.11"}],
        )
        self.assertTrue(multi["valid"], multi["errors"])
        self.assertEqual(multi["mode"], "CONFIG + CHECK")
        self.assertIn("show ip eigrp neighbors", multi["showCommands"])
        self.assertIn("traceroute 10.0.12.2", multi["showCommands"])

        blocked_reload = manual_cli.validate_manual_config("reload", [{"name": "R1", "host": "192.168.56.11"}])
        self.assertFalse(blocked_reload["valid"])

        with store.lock:
            old_facts = dict(store.state["facts"])
            store.state["facts"]["IOU1"] = {
                "reachable": True,
                "interfaces": [{"name": "Ethernet0/0", "ip": "192.168.56.25", "status": "up", "protocol": "up"}],
            }
        try:
            lockout = manual_cli.validate_manual_config(
                "interface e0/0\nshutdown",
                [{"name": "IOU1", "host": "192.168.56.25"}],
            )
            self.assertFalse(lockout["valid"])
            self.assertTrue(any("lockout" in err["message"].lower() for err in lockout["errors"]))
        finally:
            with store.lock:
                store.state["facts"] = old_facts

    def test_vlan_crud_and_visible_verification_output(self):
        from backend.services import crud

        vlans = {1: "default"}

        class SwitchSession:
            def config(self, lines):
                current = None
                for line in lines:
                    if line.startswith("vlan "):
                        current = int(line.split()[1])
                        vlans.setdefault(current, f"VLAN{current:04d}")
                    elif line.startswith("name ") and current is not None:
                        vlans[current] = line.split()[1]
                    elif line.startswith("no vlan "):
                        vlans.pop(int(line.split()[2]), None)
                return ""

            def save(self):
                pass

            def run(self, command):
                if command == "show vlan brief":
                    rows = ["VLAN Name                             Status    Ports"]
                    for vid, name in sorted(vlans.items()):
                        rows.append(f"{vid:<4} {name:<32} active")
                    return "\n".join(rows)
                return ""

        sw = {"name": "SW1", "host": "192.168.56.14", "role": "switch"}
        with patch("backend.services.crud.open_session", return_value=nullcontext(SwitchSession())):
            created = crud.create_vlan(sw, 20, "STAFF")
            self.assertTrue(created["verified"])
            self.assertIn("20", created["output"])
            self.assertIn("STAFF", created["output"])

            listed = crud.read_vlans(sw)
            self.assertIn("STAFF", listed["output"])

            deleted = crud.delete_vlan(sw, 20)
            self.assertTrue(deleted["verified"])
            self.assertIn("absent", deleted["output"])

    def test_management_interface_cdp_neighbors_are_excluded_from_topology(self):
        devices = [
            {"name": "R1", "host": "192.168.56.11", "role": "router"},
            {"name": "R2", "host": "192.168.56.12", "role": "router"},
        ]
        with store.lock:
            store.state["facts"] = {
                "R1": {
                    "reachable": True,
                    "interfaces": [
                        {"name": "GigabitEthernet0/0", "ip": "192.168.56.11", "status": "up", "protocol": "up"},
                        {"name": "GigabitEthernet0/1", "ip": "10.0.12.1", "status": "up", "protocol": "up"},
                    ],
                    "neighbors": [
                        {"device": "R5", "local_interface": "GigabitEthernet0/0", "remote_interface": "GigabitEthernet0/0", "ip": "192.168.56.16"},
                        {"device": "R2", "local_interface": "GigabitEthernet0/0", "remote_interface": "GigabitEthernet0/0", "ip": "192.168.56.12"},
                        {"device": "R2", "local_interface": "GigabitEthernet0/1", "remote_interface": "GigabitEthernet0/1", "ip": "10.0.12.2"},
                    ],
                },
                "R2": {
                    "reachable": True,
                    "interfaces": [
                        {"name": "GigabitEthernet0/0", "ip": "192.168.56.12", "status": "up", "protocol": "up"},
                        {"name": "GigabitEthernet0/1", "ip": "10.0.12.2", "status": "up", "protocol": "up"},
                    ],
                    "neighbors": [
                        {"device": "R1", "local_interface": "GigabitEthernet0/1", "remote_interface": "GigabitEthernet0/1", "ip": "10.0.12.1"},
                    ],
                },
            }
            store.state["topology"] = None
        topo = facts.build_topology(devices)
        node_ids = {n["id"] for n in topo["nodes"]}
        self.assertEqual(node_ids, {"R1", "R2"})
        self.assertEqual(len(topo["links"]), 1)
        self.assertEqual(topo["links"][0]["a_if"], "GigabitEthernet0/1")

    def test_vty_remediation_covers_multiple_vty_blocks_and_ospf_cost_backup_restore(self):
        from backend.services import backup, compliance

        vty_lines = compliance._vty_fix_lines("line vty 0 4\n transport input all\n!\nline vty 5 15\n transport input telnet\n!")
        self.assertIn("line vty 0 4", vty_lines)
        self.assertIn("line vty 5 15", vty_lines)

        current = "interface GigabitEthernet0/1\n ip address 10.0.12.1 255.255.255.252\n ip ospf cost 100\n!\n"
        target = "interface GigabitEthernet0/1\n ip address 10.0.12.1 255.255.255.252\n!\n"
        plan = backup._restore_plan(current, target, {"name": "R1", "host": "192.168.56.11"})
        self.assertIn("no ip ospf cost", plan)

    def test_custom_inventory_names_match_cdp_ios_hostnames_without_duplicates(self):
        devices = [
            {"name": "EIGRP-CORE1", "host": "192.168.56.21", "role": "router"},
            {"name": "EIGRP-BRANCH1", "host": "192.168.56.22", "role": "router"},
        ]
        with store.lock:
            store.state["facts"] = {
                "EIGRP-CORE1": {
                    "reachable": True,
                    "ios_hostname": "CORE1",
                    "interfaces": [
                        {"name": "GigabitEthernet0/0", "ip": "192.168.56.21", "status": "up", "protocol": "up"},
                        {"name": "GigabitEthernet0/1", "ip": "10.10.12.1", "status": "up", "protocol": "up"},
                    ],
                    "neighbors": [
                        {"device": "BRANCH1", "local_interface": "GigabitEthernet0/1", "remote_interface": "GigabitEthernet0/1", "ip": "10.10.12.2"},
                    ],
                },
                "EIGRP-BRANCH1": {
                    "reachable": True,
                    "ios_hostname": "BRANCH1",
                    "interfaces": [
                        {"name": "GigabitEthernet0/0", "ip": "192.168.56.22", "status": "up", "protocol": "up"},
                        {"name": "GigabitEthernet0/1", "ip": "10.10.12.2", "status": "up", "protocol": "up"},
                    ],
                    "neighbors": [
                        {"device": "CORE1", "local_interface": "GigabitEthernet0/1", "remote_interface": "GigabitEthernet0/1", "ip": "10.10.12.1"},
                    ],
                },
            }
            store.state["topology"] = None
        topo = facts.build_topology(devices, fresh=True)
        self.assertEqual({n["id"] for n in topo["nodes"]}, {"EIGRP-CORE1", "EIGRP-BRANCH1"})
        self.assertEqual(len(topo["links"]), 1)
        self.assertEqual(topo["links"][0]["status"], "up")

    def test_lab_profile_create_switch_and_device_sync(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_file = Config.INVENTORY_FILE
            Config.INVENTORY_FILE = Path(tmp) / "inventory.json"
            Config.INVENTORY_FILE.write_text(json.dumps({
                "lab": {"id": "lab-a", "name": "Lab A", "domain": "lab.local"},
                "devices": [{"name": "R1", "host": "192.0.2.1", "role": "router", "credentials": "LAB", "loopback": None}],
            }), encoding="utf-8")
            labs_dir = Path(tmp) / "labs"
            labs_dir.mkdir()
            (labs_dir / "lab-a.json").write_text(Config.INVENTORY_FILE.read_text(encoding="utf-8"), encoding="utf-8")
            try:
                created = inventory.create_lab({
                    "name": "BGP Lab",
                    "device": {"name": "BGP1", "host": "192.0.2.21", "role": "router"},
                })
                self.assertEqual(created["lab"]["id"], "bgp-lab")
                self.assertEqual([d["name"] for d in inventory.devices()], ["BGP1"])

                inventory.create_device({"name": "BGP2", "host": "192.0.2.22", "role": "router"})
                catalog = inventory.list_labs()
                self.assertEqual(catalog["active"], "bgp-lab")
                bgp_meta = next(l for l in catalog["labs"] if l["id"] == "bgp-lab")
                self.assertEqual(bgp_meta["device_count"], 2)

                inventory.switch_lab("lab-a")
                self.assertEqual([d["name"] for d in inventory.devices()], ["R1"])
                inventory.switch_lab("bgp-lab")
                self.assertEqual([d["name"] for d in inventory.devices()], ["BGP1", "BGP2"])
            finally:
                Config.INVENTORY_FILE = old_file

    def test_manual_cli_detects_misspelled_ios_keywords_with_suggestions(self):
        dev = [{"name": "R1", "host": "192.168.56.21"}]
        typo_cases = [
            ("interfce GigabitEthernet0/1", "interface"),
            ("roter eigrp 100", "router"),
            ("router eirgp 100", "eigrp"),
            ("interface GigabitEthernet0/1\n ip adress 10.10.12.1 255.255.255.252", "address"),
            ("interface GigabitEthernet0/1\n no shutdwon", "no shutdown"),
            ("interface GigabitEthernet0/1\n descritpion to CORE1", "description"),
            ("router eigrp 100\n netwrok 10.0.0.0", "network"),
            ("shwo ip route", "show"),
        ]
        for cmd, expected in typo_cases:
            res = manual_cli.validate_manual_cli(cmd, dev)
            self.assertFalse(res["valid"], f"Expected typo rejection for: {cmd}")
            self.assertTrue(
                any(expected in e["hint"].lower() for e in res["errors"]),
                f"Expected suggestion '{expected}' for '{cmd}', got {res['errors']}",
            )

        valid_cmd = (
            "ip domain name lab.local\n"
            "int Gi0/1\n desc Uplink\n ip address 10.10.12.1 255.255.255.252\n no shut\nexit\n"
            "router eigrp 100\n eigrp router-id 10.255.0.1\n no auto-summary\n network 10.0.0.0"
        )
        ok_res = manual_cli.validate_manual_cli(valid_cmd, dev)
        self.assertTrue(ok_res["valid"], ok_res["errors"])


if __name__ == "__main__":
    unittest.main()
