import io
import json
import tempfile
import time
import unittest
from contextlib import nullcontext, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from backend import cli
from backend.app import create_app
from backend.config import Config
from backend.drivers import open_session
from backend.drivers import simulator
from backend.services import backup, compliance, crud, inventory

_TEST_INVENTORY = {
    "lab": {"name": "Test lab", "domain": "lab.local"},
    "devices": [
        {"name": "R1", "host": "192.168.56.11", "role": "router", "platform": "cisco_ios", "credentials": "LAB", "loopback": "1.1.1.1"},
        {"name": "R2", "host": "192.168.56.12", "role": "router", "platform": "cisco_ios", "credentials": "LAB", "loopback": "2.2.2.2"},
        {"name": "R3", "host": "192.168.56.13", "role": "router", "platform": "cisco_ios", "credentials": "LAB", "loopback": "3.3.3.3"},
        {"name": "SW1", "host": "192.168.56.14", "role": "switch", "platform": "cisco_ios", "credentials": "LAB", "loopback": "4.4.4.4"},
    ],
}


def _make_temp_inventory():
    tmp = tempfile.TemporaryDirectory()
    path = Path(tmp.name) / "inventory.json"
    path.write_text(json.dumps(_TEST_INVENTORY), encoding="utf-8")
    return tmp, path


class CrudSimulationTests(unittest.TestCase):
    def setUp(self):
        self.old_mode = Config.MODE
        self.old_delay = Config.SIM_DELAY
        self.old_inv = Config.INVENTORY_FILE
        self.tempdir, Config.INVENTORY_FILE = _make_temp_inventory()
        Config.MODE = "simulation"
        Config.SIM_DELAY = 0
        self.devices = inventory.devices()
        simulator.init_simulation(self.devices)
        self.device = next(device for device in self.devices if device["name"] == "R1")

    def tearDown(self):
        Config.INVENTORY_FILE = self.old_inv
        Config.MODE = self.old_mode
        Config.SIM_DELAY = self.old_delay
        self.tempdir.cleanup()
        simulator.init_simulation(inventory.devices())

    def running_config(self):
        with open_session(self.device) as session:
            return session.run("show running-config")

    def test_simulation_starter_baseline_passes_all_compliance_rules(self):
        for device in self.devices:
            with open_session(device) as session:
                config = session.run("show running-config")
            self.assertEqual(compliance.evaluate(config)["score"], 100, device["name"])

    def test_explicit_drift_and_remediation(self):
        self.assertEqual(compliance.evaluate(self.running_config())["score"], 100)
        compliance.inject_drift(self.device)
        self.assertLess(compliance.evaluate(self.running_config())["score"], 100)
        result = compliance.remediate_device(self.device)
        self.assertEqual(result["after"], 100)

    def test_create_read_update_and_delete_loopback(self):
        self.assertTrue(crud.create_loopback(self.device)["verified"])
        self.assertIn("interface Loopback0", self.running_config())
        self.assertIn("Loopback0", crud.read_interfaces(self.device)["output"])

        updated = crud.update_interface_description(self.device, "Gi0/1", "CRUD demo link")
        self.assertTrue(updated["verified"])
        updated = crud.update_interface_state(self.device, "Gi0/1", False)
        self.assertTrue(updated["verified"])
        self.assertIn(" shutdown", self.running_config())

        deleted = crud.delete_loopback(self.device, "0")
        self.assertTrue(deleted["verified"])
        self.assertNotIn("interface Loopback0", self.running_config())

    def test_static_route_can_be_created_read_and_deleted(self):
        created = crud.create_static_route(self.device, "203.0.113.0/24", "192.0.2.1")
        self.assertTrue(created["verified"])
        routes = crud.read_routes(self.device)["output"]
        self.assertIn("S    203.0.113.0/24 [1/0] via 192.0.2.1", routes)

        deleted = crud.delete_static_route(self.device, "203.0.113.0/24", "192.0.2.1")
        self.assertTrue(deleted["verified"])
        self.assertNotIn("ip route 203.0.113.0 255.255.255.0 192.0.2.1", self.running_config())

    def test_ospf_crud_network_cost_passive_and_delete(self):
        neighbors = crud.read_ospf_neighbors(self.device)
        self.assertIn("2.2.2.2", neighbors["output"])
        interfaces = crud.read_ospf_interfaces(self.device)
        self.assertIn("Gi0/1", interfaces["output"])

        created = crud.create_ospf_network(self.device, "10.0.99.0/30", area="0", pid="1")
        self.assertTrue(created["verified"])
        self.assertIn("network 10.0.99.0 0.0.0.3 area 0", self.running_config())

        costed = crud.update_ospf_cost(self.device, "Gi0/1", "150")
        self.assertTrue(costed["verified"])
        self.assertIn("ip ospf cost 150", self.running_config())

        passive = crud.update_ospf_passive(self.device, "Gi0/1", True, pid="1")
        self.assertTrue(passive["verified"])
        self.assertNotIn("2.2.2.2", crud.read_ospf_neighbors(self.device)["output"])

        active = crud.update_ospf_passive(self.device, "Gi0/1", False, pid="1")
        self.assertTrue(active["verified"])
        self.assertIn("2.2.2.2", crud.read_ospf_neighbors(self.device)["output"])

        deleted = crud.delete_ospf_network(self.device, "10.0.99.0/30", area="0", pid="1")
        self.assertTrue(deleted["verified"])
        self.assertNotIn("network 10.0.99.0 0.0.0.3 area 0", self.running_config())

    def test_refuses_to_change_the_management_interface_state(self):
        with self.assertRaisesRegex(crud.CrudError, "management IP"):
            crud.update_interface_state(self.device, "Gi0/0", False)
        management_block = crud._interface_block(self.running_config(), "GigabitEthernet0/0")
        self.assertNotIn("shutdown", management_block)

    def test_delete_requires_explicit_confirmation(self):
        output = io.StringIO()
        with patch("builtins.input", side_effect=["R1", "0", "no"]), redirect_stdout(output):
            cli._dispatch("8")
        self.assertIn("Delete cancelled.", output.getvalue())
        self.assertNotIn("interface Loopback0", self.running_config())


class BackupFormatTests(unittest.TestCase):
    def test_writes_timestamped_txt_and_reads_legacy_cfg(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            original_dir = Config.BACKUP_DIR
            Config.BACKUP_DIR = Path(temp_dir)
            session = Mock()
            session.run.return_value = "hostname R1\n"
            try:
                with patch("backend.services.backup.open_session", return_value=nullcontext(session)):
                    result = backup.backup_device({"name": "R1"})
                session.run.assert_called_once_with("show running-config")
                filename = result["filename"]
                self.assertEqual(Path(filename).suffix, ".txt")
                self.assertEqual(backup.read_backup("R1", result["timestamp"]), "hostname R1\n")

                legacy_id = "20260101T010203004Z"
                legacy_path = Path(temp_dir) / "R1" / f"{legacy_id}.cfg"
                legacy_path.write_text("hostname R1\n", encoding="utf-8")
                self.assertEqual(backup.read_backup("R1", legacy_id), "hostname R1\n")
            finally:
                Config.BACKUP_DIR = original_dir

    def test_restore_plan_refuses_management_interface_changes(self):
        old_mode, old_delay, old_inv = Config.MODE, Config.SIM_DELAY, Config.INVENTORY_FILE
        tempdir, Config.INVENTORY_FILE = _make_temp_inventory()
        Config.MODE, Config.SIM_DELAY = "simulation", 0
        device = next(device for device in inventory.devices() if device["name"] == "R1")
        try:
            simulator.init_simulation(inventory.devices())
            with open_session(device) as session:
                current = backup.clean(session.run("show running-config"))
            target = current.replace(
                "interface GigabitEthernet0/0\n description MGMT\n ip address 192.168.56.11 255.255.255.0",
                "interface GigabitEthernet0/0\n description MGMT\n ip address 192.168.56.11 255.255.255.0\n shutdown",
            )
            self.assertNotEqual(target, current)
            with self.assertRaisesRegex(backup.BackupError, "management interface"):
                backup._restore_plan(current, target, device)
        finally:
            Config.INVENTORY_FILE = old_inv
            Config.MODE, Config.SIM_DELAY = old_mode, old_delay
            tempdir.cleanup()
            simulator.init_simulation(inventory.devices())


class GuiCrudApiTests(unittest.TestCase):
    def setUp(self):
        self.old_mode = Config.MODE
        self.old_delay = Config.SIM_DELAY
        self.old_inv = Config.INVENTORY_FILE
        self.tempdir, Config.INVENTORY_FILE = _make_temp_inventory()
        Config.MODE = "simulation"
        Config.SIM_DELAY = 0
        simulator.init_simulation(inventory.devices())
        self.client = create_app().test_client()

    def tearDown(self):
        Config.INVENTORY_FILE = self.old_inv
        Config.MODE = self.old_mode
        Config.SIM_DELAY = self.old_delay
        self.tempdir.cleanup()
        simulator.init_simulation(inventory.devices())

    def run_crud_job(self, body):
        response = self.client.post("/api/jobs/crud", json=body)
        self.assertEqual(response.status_code, 202)
        job_id = response.get_json()["data"]["job_id"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            job = self.client.get(f"/api/jobs/{job_id}").get_json()["data"]
            if job["status"] != "running":
                return job
            time.sleep(0.01)
        self.fail("CRUD job did not finish")

    def test_gui_restores_a_saved_backup_and_keeps_a_pre_restore_backup(self):
        previous_backup_dir = Config.BACKUP_DIR
        device = next(device for device in inventory.devices() if device["name"] == "R1")
        try:
            with tempfile.TemporaryDirectory() as temp_dir:
                Config.BACKUP_DIR = Path(temp_dir)
                saved = backup.backup_device(device)
                with open_session(device) as session:
                    session.config([
                        "interface GigabitEthernet0/2",
                        "description changed after backup",
                        "exit",
                    ])
                    session.save()
                crud.create_loopback(device)
                crud.create_static_route(device, "203.0.113.0/24", "10.0.12.2")

                denied = self.client.post(
                    f"/api/backups/R1/{saved['timestamp']}/restore",
                    json={"confirm": ""},
                )
                self.assertEqual(denied.status_code, 400)

                response = self.client.post(
                    f"/api/backups/R1/{saved['timestamp']}/restore",
                    json={"confirm": "RESTORE"},
                )
                self.assertEqual(response.status_code, 202)
                job_id = response.get_json()["data"]["job_id"]
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    job = self.client.get(f"/api/jobs/{job_id}").get_json()["data"]
                    if job["status"] != "running":
                        break
                    time.sleep(0.01)
                else:
                    self.fail("Backup restore job did not finish")

                self.assertEqual(job["summary"]["ok"], 1)
                result = job["devices"]["R1"]["result"]
                self.assertEqual(result["timestamp"], saved["timestamp"])
                self.assertNotEqual(result["safety_backup"], saved["timestamp"])
                restored = backup.read_backup("R1", saved["timestamp"])
                with open_session(device) as session:
                    self.assertEqual(backup.clean(session.run("show running-config")), restored)
                safety = backup.read_backup("R1", result["safety_backup"])
                self.assertIn("description changed after backup", safety)
                self.assertIn("interface Loopback0", safety)
                self.assertIn("ip route 203.0.113.0 255.255.255.0 10.0.12.2", safety)
        finally:
            Config.BACKUP_DIR = previous_backup_dir

    def test_gui_exposes_crud_and_api_runs_confirmed_route_lifecycle(self):
        page = self.client.get("/")
        with self.client.get("/static/img/favicon.svg") as favicon:
            self.assertEqual(favicon.status_code, 200)
        self.assertIn(b'id="tab-crud"', page.data)
        self.assertIn(b'id="crud-form"', page.data)
        for label in (b"Devices", b"Map", b"Security", b"Configure", b"Backups"):
            self.assertIn(label, page.data)
        self.assertIn(b'id="nav-overview"', page.data)
        self.assertIn(b'id="btn-discover-fresh"', page.data)
        self.assertNotIn(b"More tools", page.data)
        self.assertNotIn(b'data-tab="bulk"', page.data)
        self.assertNotIn(b'id="tab-health"', page.data)
        self.assertEqual(page.data.count(b'id="btn-reachability"'), 1)
        self.assertEqual(page.data.count(b'id="reachability-results"'), 1)
        self.assertIn(b'id="crud-cli-commands"', page.data)
        self.assertIn(b'id="btn-add-device"', page.data)
        self.assertIn(b'id="crud-preview"', page.data)
        self.assertIn(b'id="bk-restore"', page.data)
        self.assertIn(b'id="bk-restore-confirm"', page.data)

        payload = {
            "action": "create_route",
            "params": {"destination": "203.0.113.0/24", "next_hop": "192.0.2.1"},
            "devices": ["R1"],
        }
        created = self.run_crud_job(payload)
        self.assertEqual(created["summary"]["ok"], 1)

        read = self.run_crud_job({"action": "read_routes", "params": {}, "devices": ["R1"]})
        self.assertIn("203.0.113.0/24", read["devices"]["R1"]["result"]["output"])

        delete = dict(payload, action="delete_route")
        unconfirmed = self.client.post("/api/jobs/crud", json=delete)
        self.assertEqual(unconfirmed.status_code, 400)

        delete["confirm"] = "DELETE"
        removed = self.run_crud_job(delete)
        self.assertEqual(removed["summary"]["ok"], 1)

    def test_gui_api_rejects_empty_target_list(self):
        response = self.client.post("/api/jobs/crud", json={
            "action": "read_routes", "params": {}, "devices": [],
        })
        self.assertEqual(response.status_code, 400)

    def test_gui_api_runs_ospf_crud_lifecycle_and_preview(self):
        preview = self.client.post("/api/crud/preview", json={
            "action": "create_ospf_network",
            "params": {"destination": "10.0.99.0/30", "area": "0", "pid": "1"},
            "devices": ["R1"],
        })
        self.assertEqual(preview.status_code, 200)
        self.assertIn("network 10.0.99.0 0.0.0.3 area 0", preview.get_json()["data"]["devices"]["R1"])

        created = self.run_crud_job({
            "action": "create_ospf_network",
            "params": {"destination": "10.0.99.0/30", "area": "0", "pid": "1"},
            "devices": ["R1"],
        })
        self.assertEqual(created["summary"]["ok"], 1)

        read_nbrs = self.run_crud_job({"action": "read_ospf_neighbors", "params": {}, "devices": ["R1"]})
        self.assertIn("2.2.2.2", read_nbrs["devices"]["R1"]["result"]["output"])

        updated = self.run_crud_job({
            "action": "update_ospf_cost",
            "params": {"interface": "Gi0/1", "cost": "250"},
            "devices": ["R1"],
        })
        self.assertEqual(updated["summary"]["ok"], 1)

        unconfirmed = self.client.post("/api/jobs/crud", json={
            "action": "delete_ospf_network",
            "params": {"destination": "10.0.99.0/30", "area": "0", "pid": "1"},
            "devices": ["R1"],
        })
        self.assertEqual(unconfirmed.status_code, 400)

        deleted = self.run_crud_job({
            "action": "delete_ospf_network",
            "params": {"destination": "10.0.99.0/30", "area": "0", "pid": "1"},
            "devices": ["R1"],
            "confirm": "DELETE",
        })
        self.assertEqual(deleted["summary"]["ok"], 1)

    def test_device_config_endpoint_returns_redacted_running_config(self):
        response = self.client.get("/api/devices/R1/config")
        self.assertEqual(response.status_code, 200)
        data = response.get_json()["data"]
        self.assertEqual(data["device"], "R1")
        self.assertIn("router ospf 1", data["config"])


if __name__ == "__main__":
    unittest.main()
