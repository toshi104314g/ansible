import datetime
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "create-linux-utm"
    / "utm-inventory-reader.py"
)
SPEC = importlib.util.spec_from_file_location("utm_inventory_reader", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)

UUID_A = "12345678-1234-1234-1234-123456789ABC"
MAC_A = "02:00:00:00:00:01"
NOW = datetime.datetime(2027, 1, 1, tzinfo=datetime.timezone.utc)


class UTMInventoryReaderTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name).resolve() / "inventory.json"
        self.document = {
            "schema_version": 1,
            "generated_at": "2027-01-01T00:00:00Z",
            "complete": True,
            "networks": [{"uuid": UUID_A, "macs": [MAC_A]}],
            "errors": [],
        }
        self.write(self.document)

    def write(self, document):
        self.path.write_text(json.dumps(document), encoding="utf-8")
        self.path.chmod(0o600)

    def read(self, minimum=NOW, now=NOW):
        return MODULE.read_fresh_inventory(self.path, os.geteuid(), minimum, 60, now)

    def test_reads_fresh_complete_inventory(self):
        self.assertEqual(self.read(), {UUID_A: {MAC_A}})

    def test_incomplete_stale_and_pretransaction_snapshots_are_not_ready(self):
        self.document["complete"] = False
        self.write(self.document)
        with self.assertRaises(MODULE.InventoryNotReady):
            self.read()
        self.document["complete"] = True
        self.write(self.document)
        with self.assertRaises(MODULE.InventoryNotReady):
            self.read(now=NOW + datetime.timedelta(seconds=61))
        with self.assertRaises(MODULE.InventoryNotReady):
            self.read(minimum=NOW + datetime.timedelta(microseconds=1))

    def test_rejects_bad_schema_future_time_and_unsafe_permissions(self):
        self.document["schema_version"] = 1.0
        self.write(self.document)
        with self.assertRaises(ValueError):
            self.read()
        self.document["schema_version"] = 1
        self.document["generated_at"] = "2027-01-01T00:00:06Z"
        self.write(self.document)
        with self.assertRaises(ValueError):
            self.read()
        self.document["generated_at"] = "2027-01-01T00:00:00Z"
        self.write(self.document)
        self.path.chmod(0o644)
        with self.assertRaises(ValueError):
            self.read()

    def test_rejects_duplicates_and_errors_on_complete_inventory(self):
        self.document["networks"][0]["macs"].append(MAC_A)
        self.write(self.document)
        with self.assertRaises(ValueError):
            self.read()
        self.document["networks"][0]["macs"].pop()
        self.document["errors"] = ["synthetic error"]
        self.write(self.document)
        with self.assertRaises(ValueError):
            self.read()

    def test_wait_retries_incomplete_then_returns_or_times_out(self):
        with (
            patch.object(
                MODULE, "read_fresh_inventory",
                side_effect=[MODULE.InventoryNotReady("in progress"), {UUID_A: {MAC_A}}],
            ),
            patch.object(MODULE.time, "sleep"),
            patch.object(MODULE.time, "monotonic", side_effect=[0, 0.1]),
        ):
            self.assertEqual(
                MODULE.wait_fresh_inventory(self.path, os.geteuid(), NOW, 60, 2),
                {UUID_A: {MAC_A}},
            )
        with (
            patch.object(MODULE, "read_fresh_inventory", side_effect=MODULE.InventoryNotReady("stale")),
            patch.object(MODULE.time, "monotonic", side_effect=[0, 2]),
        ):
            with self.assertRaises(TimeoutError):
                MODULE.wait_fresh_inventory(self.path, os.geteuid(), NOW, 60, 1)


if __name__ == "__main__":
    unittest.main()
