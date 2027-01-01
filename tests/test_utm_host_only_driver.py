import importlib.util
import io
import json
import os
import plistlib
import tempfile
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "create-linux-utm/utm-host-only-driver.py"
SPEC = importlib.util.spec_from_file_location("utm_host_only_driver", SCRIPT)
DRIVER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(DRIVER)
UUID = "12345678-1234-1234-1234-123456789ABC"
TARGET = {"name": "vm", "template": "template", "roles": [{"host_only_uuid": UUID}]}


class FakeManager:
    INVENTORY_POLICY_PATH = Path("/isolated/policy.json")
    INVENTORY_PATH = Path("/isolated/inventory.json")
    HOMELAB_MANAGER_DIRECTORY = Path("/isolated/manager")

    class InventoryWait(Exception):
        pass

    class InventoryBlocked(Exception):
        pass

    class ExecutorStateError(Exception):
        pass

    class LockUnavailable(Exception):
        pass

    @contextmanager
    def exclusive_apply_lock(self, wait=False):
        yield

    def read_auto_apply_authorization(self):
        return object()

    def read_executor_state(self):
        return SimpleNamespace(status="READY")

    def read_transaction_guard(self):
        return None

    def validate_root_controlled_file(self, path, description):
        pass


class DriverTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.home = Path(self.temporary.name).resolve()
        self.agent = self.home / "Library/LaunchAgents/com.toshi104314g.homelab-bridge-manager.inventory.plist"
        self.agent.parent.mkdir(parents=True)
        self.manager = FakeManager()
        self.driver = DRIVER.ProductionDriver(self.manager, str(self.home), "utmctl")
        self.driver.user = SimpleNamespace(pw_dir=str(self.home), pw_uid=os.geteuid())
        self.arguments = [
            "/usr/bin/python3", "-I",
            "/isolated/manager/utm-inventory-collector.py",
            "--vm-dir", str(self.home), "--output", "/isolated/inventory.json",
        ]
        self.agent.write_bytes(plistlib.dumps({
            "Label": "com.toshi104314g.homelab-bridge-manager.inventory",
            "ProgramArguments": self.arguments,
        }))
        self.agent.chmod(0o600)

    def loaded_job(self, arguments):
        return SimpleNamespace(
            stdout="program = /usr/bin/python3\narguments = {\n" + "\n".join(arguments) + "\n}\n"
        )

    def test_collector_roots_require_loaded_arguments_to_match(self):
        with patch.object(DRIVER.subprocess, "run", return_value=self.loaded_job(self.arguments)):
            self.assertEqual(self.driver._collector_roots(), [self.home])
        changed = self.arguments[:-1] + ["/isolated/other.json"]
        with patch.object(DRIVER.subprocess, "run", return_value=self.loaded_job(changed)):
            with self.assertRaisesRegex(ValueError, "Loaded Collector"):
                self.driver._collector_roots()

    def test_fresh_inventory_must_match_manager_validation(self):
        self.driver.collector_roots = [self.home]
        self.driver.policy = SimpleNamespace(collector_uid=1, maximum_age_seconds=60)
        expected = {UUID: {"02:00:00:00:00:01"}}
        self.manager.read_inventory = lambda policy: expected
        with patch.object(self.driver, "_collector_roots", return_value=[self.home]), \
             patch.object(DRIVER.INVENTORY, "wait_fresh_inventory", return_value=expected):
            self.assertEqual(self.driver.collect_fresh(), expected)
        with patch.object(self.driver, "_collector_roots", return_value=[self.home]), \
             patch.object(DRIVER.INVENTORY, "wait_fresh_inventory", return_value={}):
            with self.assertRaisesRegex(ValueError, "changed"):
                self.driver.collect_fresh()

    def test_collector_root_change_is_rejected(self):
        self.driver.collector_roots = [self.home]
        with patch.object(self.driver, "_collector_roots", return_value=[]):
            with self.assertRaisesRegex(ValueError, "roots changed"):
                self.driver.collect_fresh()

    def test_preflight_rejects_nondefault_import_directory(self):
        self.manager.load_auto_apply_inputs = lambda: (
            SimpleNamespace(collector_uid=os.geteuid()), []
        )
        with patch.object(DRIVER.pwd, "getpwuid", return_value=self.driver.user):
            with self.assertRaisesRegex(ValueError, "does not match"):
                self.driver.preflight(TARGET)

    def test_enabled_authorization_stops_before_preflight(self):
        request = {
            "action": "create", "target": TARGET,
            "documents": str(self.home), "utmctl": "utmctl",
        }
        error = io.StringIO()
        with patch.object(DRIVER, "_load_manager", return_value=self.manager), \
             patch.object(DRIVER.ProductionDriver, "preflight") as preflight, \
             patch("sys.stdin", io.StringIO(json.dumps(request))), \
             redirect_stdout(io.StringIO()), redirect_stderr(error):
            self.assertEqual(DRIVER.main(), 1)
        preflight.assert_not_called()
        self.assertIn("Automatic Apply authorization is present", error.getvalue())

    def test_driver_transaction_creates_and_removes_with_mocked_utm_and_collector(self):
        baseline_mac = "02:00:00:00:00:01"
        owned_mac = "02:00:00:00:00:02"
        vm_id = "87654321-4321-4321-4321-CBA987654321"
        policy_path = self.home / "policy.json"
        policy_path.write_text(json.dumps({
            "schema_version": 2, "collector_uid": max(os.geteuid(), 1),
            "inventory_path": "/isolated/inventory.json", "maximum_age_seconds": 60,
            "allowed_networks": [{"uuid": UUID, "macs": [baseline_mac]}],
        }))
        policy_path.chmod(0o600)
        journal_directory = self.home / "journal"
        journal_directory.mkdir(mode=0o700)
        self.driver.policy_path = policy_path
        self.driver.root_uid = os.geteuid()
        self.driver.root_gid = os.getegid()
        self.driver.required_uuids = {UUID}
        self.driver.target = TARGET
        self.driver.policy = SimpleNamespace(collector_uid=1, maximum_age_seconds=60)
        self.driver.collector_roots = [self.home]
        self.driver.store = DRIVER.JOURNAL.JournalStore(
            journal_directory, os.geteuid(), os.getegid()
        )
        self.manager.read_auto_apply_authorization = lambda: None
        vm = {"value": None}

        def worker(action, **values):
            if action == "get":
                return vm["value"]
            if action == "prepare":
                return {"vm_id": vm_id, "staging": "/isolated/vm.utm"}
            if action == "import":
                vm["value"] = {"id": vm_id, "state": "stopped"}
            elif action == "inspect":
                return [[UUID, owned_mac]]
            elif action in ("start", "stop"):
                vm["value"] = {"id": vm_id, "state": "started" if action == "start" else "stopped"}
            elif action == "delete":
                vm["value"] = None

        def inventory(*args):
            macs = {baseline_mac}
            if vm["value"] is not None:
                macs.add(owned_mac)
            return {UUID: macs}

        self.manager.read_inventory = inventory
        with patch.object(self.driver, "preflight"), \
             patch.object(self.driver, "_worker", side_effect=worker), \
             patch.object(self.driver, "_collector_roots", return_value=[self.home]), \
             patch.object(DRIVER.INVENTORY, "wait_fresh_inventory", side_effect=inventory):
            self.assertTrue(DRIVER.TRANSACTION.register(self.driver, TARGET))
            self.assertFalse(DRIVER.TRANSACTION.register(self.driver, TARGET))
            self.assertTrue(DRIVER.TRANSACTION.remove(self.driver, TARGET))
            self.assertFalse(DRIVER.TRANSACTION.remove(self.driver, TARGET))
        self.assertIsNone(vm["value"])
        self.assertIsNone(self.driver.store.read("vm"))
        self.assertEqual(
            DRIVER.TRANSACTION.POLICY.snapshot_policy(
                policy_path, os.geteuid(), os.getegid()
            )[2],
            {UUID: {baseline_mac}},
        )


if __name__ == "__main__":
    unittest.main()
