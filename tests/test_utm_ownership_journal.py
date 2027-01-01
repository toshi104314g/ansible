import copy
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "create-linux-utm"
    / "utm-ownership-journal.py"
)
SPEC = importlib.util.spec_from_file_location("utm_ownership_journal", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)
UUID_A = "12345678-1234-1234-1234-123456789ABC"
UUID_B = "87654321-4321-4321-4321-CBA987654321"
MAC_A = "02:00:00:00:00:01"
MAC_B = "02:00:00:00:00:02"


class FakeTransaction:
    def __init__(self):
        self.active = True

    def require_active(self):
        if not self.active:
            raise RuntimeError("transaction is inactive")


class UTMOwnershipJournalTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name).resolve()
        self.directory.chmod(0o700)
        self.store = MODULE.JournalStore(self.directory, os.geteuid(), os.getegid())
        self.transaction = FakeTransaction()
        self.record = {
            "name": "synthetic-vm",
            "template": "synthetic-template",
            "roles": [{"host_only_uuid": UUID_A}],
            "vm_id": UUID_B,
            "staging": "/isolated/staged.utm",
            "pairs": None,
        }

    def test_records_identity_before_and_after_configuration_then_removes(self):
        self.assertIsNone(self.store.read(self.record["name"]))
        self.assertTrue(self.store.write(self.record, self.transaction))
        self.assertFalse(self.store.write(self.record, self.transaction))
        self.record["pairs"] = [[UUID_A, MAC_A]]
        self.assertTrue(self.store.write(self.record, self.transaction))
        self.assertEqual(self.store.read(self.record["name"]), self.record)
        self.store.remove(self.record["name"], self.transaction)
        self.assertIsNone(self.store.read(self.record["name"]))

    def test_cannot_replace_recorded_vm_or_nic_ownership(self):
        self.record["pairs"] = [[UUID_A, MAC_A]]
        self.store.write(self.record, self.transaction)
        for key, value in (("vm_id", UUID_A), ("pairs", [[UUID_A, MAC_B]])):
            changed = copy.deepcopy(self.record)
            changed[key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.store.write(changed, self.transaction)
        self.assertEqual(self.store.read(self.record["name"]), self.record)

    def test_invalid_or_unrelated_nic_identities_are_rejected(self):
        for pairs in ([[UUID_B, MAC_A]], [[UUID_A, MAC_A], [UUID_A, MAC_A]], [[[], MAC_A]]):
            record = copy.deepcopy(self.record)
            record["pairs"] = pairs
            with self.subTest(pairs=pairs), self.assertRaises(ValueError):
                self.store.write(record, self.transaction)
        self.assertIsNone(self.store.read(self.record["name"]))

    def test_inactive_transaction_and_unsafe_file_are_rejected(self):
        self.transaction.active = False
        with self.assertRaises(RuntimeError):
            self.store.write(self.record, self.transaction)
        self.transaction.active = True
        self.store.write(self.record, self.transaction)
        self.store._path(self.record["name"]).chmod(0o644)
        with self.assertRaises(ValueError):
            self.store.read(self.record["name"])

    def test_replace_failure_preserves_existing_record(self):
        self.store.write(self.record, self.transaction)
        updated = copy.deepcopy(self.record)
        updated["pairs"] = [[UUID_A, MAC_A]]
        with patch.object(MODULE.os, "replace", side_effect=OSError("synthetic")):
            with self.assertRaises(OSError):
                self.store.write(updated, self.transaction)
        self.assertEqual(self.store.read(self.record["name"]), self.record)
        self.assertEqual(len(list(self.directory.iterdir())), 1)

    def test_enumeration_checks_filename_and_rejects_unexpected_entries(self):
        self.store.write(self.record, self.transaction)
        self.assertEqual(self.store.records(), [self.record])
        extra = self.directory / "unexpected.json"
        extra.write_text("{}")
        with self.assertRaisesRegex(ValueError, "unexpected entry"):
            self.store.records()


if __name__ == "__main__":
    unittest.main()
