import datetime
import importlib.util
import json
import os
import plistlib
import stat
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "create-linux-utm" / "utm-policy-file.py"
SPEC = importlib.util.spec_from_file_location("utm_policy_file", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)
CONFIG_SPEC = importlib.util.spec_from_file_location(
    "utm_host_only_configuration",
    SCRIPT.with_name("configure-utm-host-only.py"),
)
CONFIG = importlib.util.module_from_spec(CONFIG_SPEC)
CONFIG_SPEC.loader.exec_module(CONFIG)
INVENTORY_SPEC = importlib.util.spec_from_file_location(
    "utm_inventory_reader",
    SCRIPT.with_name("utm-inventory-reader.py"),
)
INVENTORY = importlib.util.module_from_spec(INVENTORY_SPEC)
INVENTORY_SPEC.loader.exec_module(INVENTORY)
LOCK_SPEC = importlib.util.spec_from_file_location(
    "utm_transaction_lock",
    SCRIPT.with_name("utm-transaction-lock.py"),
)
LOCK = importlib.util.module_from_spec(LOCK_SPEC)
LOCK_SPEC.loader.exec_module(LOCK)

UUID_A = "12345678-1234-1234-1234-123456789ABC"
MAC_A = "02:00:00:00:00:01"
MAC_B = "02:00:00:00:00:02"
MAC_C = "02:00:00:00:00:03"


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


class UTMPolicyFileTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name).resolve()
        self.path = self.directory / "policy.json"
        self.uid = os.geteuid()
        self.gid = os.getegid()
        self.manager = FakeManager()
        self.document = {
            "schema_version": 2,
            "collector_uid": max(self.uid, 1),
            "inventory_path": "/isolated/collector.json",
            "maximum_age_seconds": 60,
            "allowed_networks": [{"uuid": UUID_A, "macs": [MAC_A]}],
        }
        self.write(self.document)

    def write(self, document):
        self.path.write_text(json.dumps(document), encoding="utf-8")
        self.path.chmod(0o600)

    def snapshot(self):
        return MODULE.snapshot_policy(self.path, self.uid, self.gid)

    def replace(self, snapshot, observed, owned, action="add", transaction=None):
        if transaction is None:
            with LOCK.locked_manual_transaction(self.manager) as transaction:
                return self.replace(snapshot, observed, owned, action, transaction)
        return MODULE.replace_allowlist(
            self.path, snapshot, observed, owned, action, {UUID_A}, self.uid, self.gid,
            transaction,
        )

    def test_add_and_remove_preserve_other_fields_and_metadata(self):
        before = self.path.stat()
        self.assertTrue(
            self.replace(self.snapshot(), {UUID_A: {MAC_A, MAC_B}}, {(UUID_A, MAC_B)})
        )
        updated = json.loads(self.path.read_text())
        self.assertEqual(updated["allowed_networks"], [{"uuid": UUID_A, "macs": [MAC_A, MAC_B]}])
        for key in ("schema_version", "collector_uid", "inventory_path", "maximum_age_seconds"):
            self.assertEqual(updated[key], self.document[key])
        after = self.path.stat()
        self.assertEqual((after.st_uid, after.st_gid), (before.st_uid, before.st_gid))
        self.assertEqual(stat.S_IMODE(after.st_mode), 0o600)

        self.assertTrue(
            self.replace(self.snapshot(), {UUID_A: {MAC_A}}, {(UUID_A, MAC_B)}, "remove")
        )
        self.assertEqual(json.loads(self.path.read_text()), self.document)

    def test_repeat_is_noop_without_replacing_file(self):
        self.replace(self.snapshot(), {UUID_A: {MAC_A, MAC_B}}, {(UUID_A, MAC_B)})
        before = self.path.stat().st_ino
        self.assertFalse(
            self.replace(self.snapshot(), {UUID_A: {MAC_A, MAC_B}}, {(UUID_A, MAC_B)})
        )
        self.assertEqual(self.path.stat().st_ino, before)

    def test_changed_policy_and_unexpected_inventory_are_rejected(self):
        snapshot = self.snapshot()
        self.document["maximum_age_seconds"] = 30
        self.write(self.document)
        with self.assertRaises(ValueError):
            self.replace(snapshot, {UUID_A: {MAC_A, MAC_B}}, {(UUID_A, MAC_B)})
        with self.assertRaises(ValueError):
            self.replace(self.snapshot(), {UUID_A: {MAC_A, MAC_B, MAC_C}}, {(UUID_A, MAC_B)})
        self.assertEqual(json.loads(self.path.read_text()), self.document)

    def test_failure_before_replace_preserves_policy_and_removes_temporary_file(self):
        original = self.path.read_bytes()
        with patch.object(MODULE.os, "replace", side_effect=OSError("simulated failure")):
            with self.assertRaises(OSError):
                self.replace(self.snapshot(), {UUID_A: {MAC_A, MAC_B}}, {(UUID_A, MAC_B)})
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(self.directory.iterdir()), [self.path])

    def test_authorization_appearing_before_replace_aborts_without_write(self):
        snapshot = self.snapshot()
        original = self.path.read_bytes()
        read_policy = MODULE._read_policy
        reads = 0

        def recheck(*args):
            nonlocal reads
            result = read_policy(*args)
            reads += 1
            if reads == 2:
                self.manager.authorization = object()
            return result

        with patch.object(MODULE, "_read_policy", side_effect=recheck):
            with self.assertRaises(RuntimeError):
                self.replace(snapshot, {UUID_A: {MAC_A, MAC_B}}, {(UUID_A, MAC_B)})
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(self.directory.iterdir()), [self.path])

    def test_post_replace_sync_failure_reports_committed_policy(self):
        snapshot = self.snapshot()
        fsync = MODULE.os.fsync
        calls = 0

        def fail_directory_sync(descriptor):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("synthetic directory sync failure")
            return fsync(descriptor)

        with patch.object(MODULE.os, "fsync", side_effect=fail_directory_sync):
            with self.assertRaisesRegex(RuntimeError, "Policy was replaced"):
                self.replace(snapshot, {UUID_A: {MAC_A, MAC_B}}, {(UUID_A, MAC_B)})
        self.assertEqual(self.snapshot()[2], {UUID_A: {MAC_A, MAC_B}})

    def test_refuses_symlink_unsafe_mode_and_duplicate_json_keys(self):
        self.path.chmod(0o644)
        with self.assertRaises(ValueError):
            self.snapshot()
        self.path.unlink()
        target = self.directory / "target.json"
        target.write_text("{}", encoding="utf-8")
        self.path.symlink_to(target)
        with self.assertRaises(OSError):
            self.snapshot()
        self.path.unlink()
        self.path.write_text('{"schema_version":2,"schema_version":2}', encoding="utf-8")
        self.path.chmod(0o600)
        with self.assertRaises(ValueError):
            self.snapshot()

    def test_synthetic_vm_identity_registration_and_cleanup(self):
        config_path = self.directory / "config.plist"
        inventory_path = self.directory / "inventory.json"
        now = datetime.datetime(2027, 1, 1, tzinfo=datetime.timezone.utc)
        networks = [{
            "Mode": "Host",
            "HostNetUuid": UUID_A,
            "MacAddress": MAC_A,
            "Hardware": "virtio-net-pci",
        }]
        cache = []

        def persist(new_networks):
            with config_path.open("wb") as file:
                plistlib.dump({"Network": new_networks}, file)
            cache[:] = [{
                "mode": nic["Mode"].lower(),
                "address": nic["MacAddress"],
                "hardware": nic["Hardware"],
                "hostInterface": nic.get("BridgeInterface", ""),
            } for nic in new_networks]

        def collect(macs):
            inventory_path.write_text(json.dumps({
                "schema_version": 1,
                "generated_at": "2027-01-01T00:00:00Z",
                "complete": True,
                "networks": [{"uuid": UUID_A, "macs": sorted(macs)}],
                "errors": [],
            }))
            inventory_path.chmod(0o600)
            return INVENTORY.read_fresh_inventory(
                inventory_path, self.uid, now, 60, now
            )

        persist(networks)
        with (
            patch.object(CONFIG, "_require_stopped"),
            patch.object(CONFIG, "_save_cached_configuration"),
            patch.object(CONFIG, "_update_configuration", side_effect=lambda _, n, __: persist(n)),
            patch.object(CONFIG.BRIDGES, "utm_networks", side_effect=lambda _: cache),
            patch.object(CONFIG.BRIDGES, "new_mac_address", return_value=MAC_B),
        ):
            owned = CONFIG.configure_template_networks(
                "synthetic-vm", config_path, [{"host_only_uuid": UUID_A}], True
            )
        observed_after_create = collect({MAC_A, MAC_B})
        self.assertTrue(self.replace(self.snapshot(), observed_after_create, owned))
        config_path.unlink()
        observed_after_delete = collect({MAC_A})
        self.assertTrue(self.replace(self.snapshot(), observed_after_delete, owned, "remove"))
        self.assertEqual(json.loads(self.path.read_text()), self.document)

    def test_locked_concurrent_registrations_keep_both_differences(self):
        first_entered = threading.Event()
        release_first = threading.Event()
        second_entered = threading.Event()
        errors = []

        def first():
            try:
                with LOCK.locked_manual_transaction(self.manager) as transaction:
                    first_entered.set()
                    if not release_first.wait(2):
                        raise TimeoutError("test release was not signalled")
                    self.replace(
                        self.snapshot(), {UUID_A: {MAC_A, MAC_B}}, {(UUID_A, MAC_B)},
                        transaction=transaction,
                    )
            except Exception as error:
                errors.append(error)

        def second():
            try:
                with LOCK.locked_manual_transaction(self.manager) as transaction:
                    second_entered.set()
                    self.replace(
                        self.snapshot(), {UUID_A: {MAC_A, MAC_B, MAC_C}}, {(UUID_A, MAC_C)},
                        transaction=transaction,
                    )
            except Exception as error:
                errors.append(error)

        a = threading.Thread(target=first)
        b = threading.Thread(target=second)
        a.start()
        try:
            self.assertTrue(first_entered.wait(2))
            b.start()
            self.assertFalse(second_entered.wait(0.1))
        finally:
            release_first.set()
            a.join(2)
            if b.ident is not None:
                b.join(2)
        self.assertFalse(a.is_alive())
        self.assertFalse(b.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(second_entered.is_set())
        self.assertEqual(self.snapshot()[2], {UUID_A: {MAC_A, MAC_B, MAC_C}})


if __name__ == "__main__":
    unittest.main()
