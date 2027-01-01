import copy
import importlib.util
import json
import os
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "create-linux-utm"
    / "utm-host-only-transaction.py"
)
SPEC = importlib.util.spec_from_file_location("utm_host_only_transaction", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)
JOURNAL_SPEC = importlib.util.spec_from_file_location(
    "utm_ownership_journal",
    SCRIPT.with_name("utm-ownership-journal.py"),
)
JOURNAL = importlib.util.module_from_spec(JOURNAL_SPEC)
JOURNAL_SPEC.loader.exec_module(JOURNAL)
UUID_A = "12345678-1234-1234-1234-123456789ABC"
UUID_B = "87654321-4321-4321-4321-CBA987654321"
MAC_A = "02:00:00:00:00:01"
MAC_B = "02:00:00:00:00:02"
MAC_C = "02:00:00:00:00:03"
TARGET = {
    "name": "synthetic-vm",
    "template": "synthetic-template",
    "roles": [{"host_only_uuid": UUID_A}],
}


class FakeManager:
    def __init__(self):
        self.lock = threading.Lock()
        self.authorization = None

    @contextmanager
    def exclusive_apply_lock(self, wait=False):
        if not wait:
            raise ValueError("lock must wait")
        with self.lock:
            yield

    def read_auto_apply_authorization(self):
        return self.authorization

    def read_executor_state(self):
        return SimpleNamespace(status="READY")

    def read_transaction_guard(self):
        return None


class FakeDriver:
    def __init__(self, path, journal_directory):
        self.policy_path = path
        self.root_uid = os.geteuid()
        self.root_gid = os.getegid()
        self.required_uuids = {UUID_A}
        self.manager = FakeManager()
        self.store = JOURNAL.JournalStore(journal_directory, self.root_uid, self.root_gid)
        self.vm = None
        self.pairs = set()
        self.baseline = {MAC_A}
        self.extra = set()
        self.starts = 0
        self.stops = 0

    def preflight(self, target):
        pass

    @property
    def journal(self):
        return self.store.read(TARGET["name"])

    def read_journal(self, name):
        return self.store.read(name)

    def write_journal(self, record, transaction):
        self.store.write(record, transaction)

    def remove_journal(self, name, transaction):
        self.store.remove(name, transaction)

    def prepare_clone(self, target):
        return {"vm_id": UUID_B, "staging": "/isolated/staged.utm"}

    def import_prepared(self, record):
        self.vm = {"id": record["vm_id"], "state": "stopped"}

    def get_vm(self, name):
        return copy.deepcopy(self.vm)

    def configure_clone(self, target, fresh_clone=False):
        if not fresh_clone:
            raise ValueError("test expects a fresh clone")
        self.pairs = {(UUID_A, MAC_B)}
        return set(self.pairs)

    def inspect_clone(self, target):
        return set(self.pairs)

    def collect_fresh(self):
        macs = set(self.baseline) | self.extra
        if self.vm is not None:
            macs |= {mac for _, mac in self.pairs}
        return {UUID_A: macs} if macs else {}

    def start_vm(self, vm_id):
        self.starts += 1
        self.vm["state"] = "started"

    def wait_started(self, vm_id):
        if self.vm["state"] != "started":
            raise ValueError("VM did not start")

    def stop_vm(self, vm_id):
        self.stops += 1
        self.vm["state"] = "stopped"

    def delete_vm(self, vm_id):
        self.vm = None

    def cleanup_staging(self, record):
        pass


class UTMHostOnlyTransactionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        path = Path(self.temporary.name).resolve() / "policy.json"
        path.write_text(json.dumps({
            "schema_version": 2,
            "collector_uid": max(os.geteuid(), 1),
            "inventory_path": "/isolated/inventory.json",
            "maximum_age_seconds": 60,
            "allowed_networks": [{"uuid": UUID_A, "macs": [MAC_A]}],
        }))
        path.chmod(0o600)
        journal_directory = Path(self.temporary.name).resolve() / "journal"
        journal_directory.mkdir(mode=0o700)
        self.driver = FakeDriver(path, journal_directory)

    def mapping(self):
        return MODULE.POLICY.snapshot_policy(
            self.driver.policy_path, self.driver.root_uid, self.driver.root_gid
        )[2]

    def test_create_retry_and_remove(self):
        self.assertTrue(MODULE.register(self.driver, TARGET))
        self.assertEqual(self.mapping(), {UUID_A: {MAC_A, MAC_B}})
        self.assertEqual(self.driver.starts, 1)
        self.assertFalse(MODULE.register(self.driver, TARGET))
        self.assertEqual(self.driver.starts, 1)
        self.assertTrue(MODULE.remove(self.driver, TARGET))
        self.assertIsNone(self.driver.vm)
        self.assertIsNone(self.driver.journal)
        self.assertEqual(self.mapping(), {UUID_A: {MAC_A}})
        self.assertFalse(MODULE.remove(self.driver, TARGET))

    def test_refuses_to_delete_an_unowned_registered_vm(self):
        self.driver.vm = {"id": UUID_B, "state": "stopped"}
        with self.assertRaisesRegex(ValueError, "no ownership record"):
            MODULE.remove(self.driver, TARGET)
        self.assertIsNotNone(self.driver.vm)

    def test_authorized_or_unexpected_baseline_refuses_to_clone(self):
        self.driver.manager.authorization = object()
        with self.assertRaises(RuntimeError):
            MODULE.register(self.driver, TARGET)
        self.assertIsNone(self.driver.vm)
        self.driver.manager.authorization = None
        self.driver.extra = {MAC_C}
        with self.assertRaises(ValueError):
            MODULE.register(self.driver, TARGET)
        self.assertIsNone(self.driver.vm)

    def test_failed_registration_leaves_vm_stopped_and_resumes(self):
        with patch.object(MODULE.POLICY, "replace_allowlist", side_effect=OSError("test")):
            with self.assertRaises(OSError):
                MODULE.register(self.driver, TARGET)
        self.assertEqual(self.driver.vm["state"], "stopped")
        self.assertIsNotNone(self.driver.journal)
        self.assertEqual(self.mapping(), {UUID_A: {MAC_A}})
        self.assertTrue(MODULE.register(self.driver, TARGET))
        self.assertEqual(self.mapping(), {UUID_A: {MAC_A, MAC_B}})

    def test_retry_after_journal_before_import(self):
        with patch.object(self.driver, "import_prepared", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                MODULE.register(self.driver, TARGET)
        self.assertIsNone(self.driver.vm)
        self.assertIsNone(self.driver.journal["pairs"])
        self.assertEqual(self.mapping(), {UUID_A: {MAC_A}})
        self.assertTrue(MODULE.register(self.driver, TARGET))

    def test_retry_after_import_before_nic_record(self):
        with patch.object(self.driver, "configure_clone", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                MODULE.register(self.driver, TARGET)
        self.assertEqual(self.driver.vm["state"], "stopped")
        self.assertIsNone(self.driver.journal["pairs"])
        self.assertEqual(self.mapping(), {UUID_A: {MAC_A}})
        self.assertTrue(MODULE.register(self.driver, TARGET))

    def test_retry_after_policy_update_before_start(self):
        with patch.object(self.driver, "start_vm", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                MODULE.register(self.driver, TARGET)
        self.assertEqual(self.driver.vm["state"], "stopped")
        self.assertEqual(self.mapping(), {UUID_A: {MAC_A, MAC_B}})
        self.assertTrue(MODULE.register(self.driver, TARGET))
        self.assertEqual(self.driver.vm["state"], "started")

    def test_failed_postdelete_update_can_resume_without_vm(self):
        MODULE.register(self.driver, TARGET)
        with patch.object(MODULE.POLICY, "replace_allowlist", side_effect=OSError("test")):
            with self.assertRaises(OSError):
                MODULE.remove(self.driver, TARGET)
        self.assertIsNone(self.driver.vm)
        self.assertIsNotNone(self.driver.journal)
        self.assertTrue(MODULE.remove(self.driver, TARGET))
        self.assertEqual(self.mapping(), {UUID_A: {MAC_A}})
        self.assertIsNone(self.driver.journal)

    def test_refuses_last_required_mac_before_stopping_vm(self):
        record = {
            "name": TARGET["name"], "template": TARGET["template"],
            "roles": TARGET["roles"], "vm_id": UUID_B,
            "staging": "/isolated/staged.utm", "pairs": [[UUID_A, MAC_A]],
        }
        with MODULE.LOCK.locked_manual_transaction(self.driver.manager) as transaction:
            self.driver.write_journal(record, transaction)
        self.driver.vm = {"id": UUID_B, "state": "started"}
        self.driver.pairs = {(UUID_A, MAC_A)}
        self.driver.baseline = set()
        with self.assertRaises(ValueError):
            MODULE.remove(self.driver, TARGET)
        self.assertEqual(self.driver.stops, 0)
        self.assertEqual(self.driver.vm["state"], "started")

    def test_authorization_blocks_creation_deletion_and_policy_changes(self):
        MODULE.register(self.driver, TARGET)
        before = self.driver.policy_path.read_bytes()
        self.driver.manager.authorization = object()
        with patch.object(self.driver, "prepare_clone") as prepare, \
             patch.object(self.driver, "stop_vm") as stop, \
             patch.object(self.driver, "delete_vm") as delete, \
             patch.object(MODULE.POLICY, "replace_allowlist") as replace:
            for operation in (MODULE.register, MODULE.remove):
                with self.subTest(operation=operation.__name__), self.assertRaises(RuntimeError):
                    operation(self.driver, TARGET)
            prepare.assert_not_called()
            stop.assert_not_called()
            delete.assert_not_called()
            replace.assert_not_called()
        self.assertEqual(self.driver.policy_path.read_bytes(), before)
        self.assertEqual(self.driver.vm["state"], "started")


if __name__ == "__main__":
    unittest.main()
