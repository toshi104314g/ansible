import importlib.util
import json
import plistlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "create-linux-utm/utm-host-only-worker.py"
SPEC = importlib.util.spec_from_file_location("utm_host_only_worker", SCRIPT)
WORKER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(WORKER)
UUID = "12345678-1234-1234-1234-123456789ABC"
UUID_2 = "87654321-4321-4321-4321-CBA987654321"
TEMPLATE = "02:00:00:00:00:01"
EXISTING = "02:00:00:00:00:02"
MACS = [f"02:00:00:00:00:{value:02X}" for value in range(3, 7)]


class WorkerTests(unittest.TestCase):
    def test_registered_macs_include_saved_and_cached_with_registry_lag(self):
        machines = [
            {"id": UUID, "name": "old", "macs": [TEMPLATE]},
            {"id": UUID_2, "name": "new", "macs": [EXISTING]},
        ]
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            container = home / "Library/Containers/com.utmapp.UTM/Data"
            preferences = container / "Library/Preferences/com.utmapp.UTM.plist"
            preferences.parent.mkdir(parents=True)
            old = home / "external/old.utm"
            new = container / "Documents/new.utm"
            for package, vm_id, mac in ((old, UUID, MACS[0]), (new, UUID_2, MACS[1])):
                package.mkdir(parents=True)
                (package / "config.plist").write_bytes(plistlib.dumps({
                    "Information": {"UUID": vm_id},
                    "Network": [{"MacAddress": mac}],
                }))
            preferences.write_bytes(plistlib.dumps({
                "Registry": {UUID: {"Package": {"Path": str(old)}}},
            }))
            with patch.object(WORKER.Path, "home", return_value=home), \
                 patch.object(WORKER, "_command", return_value=json.dumps(machines)):
                self.assertEqual(WORKER._registered_macs(), {TEMPLATE, EXISTING, MACS[0], MACS[1]})
                self.assertEqual(WORKER._registered_macs(UUID_2), {TEMPLATE, MACS[0]})

    def test_two_clones_replace_every_template_mac_and_reject_collisions(self):
        target = {
            "name": "clone-one", "template": "template",
            "roles": [{"host_only_uuid": UUID}, {"bridge": "example0"}],
        }
        config = {
            "Information": {},
            "Network": [
                {"Mode": "Host", "MacAddress": TEMPLATE},
                {"Mode": "Bridged", "MacAddress": TEMPLATE},
            ],
        }
        registered = {TEMPLATE, EXISTING}
        candidates = iter([
            TEMPLATE, EXISTING, MACS[0], MACS[0], MACS[1],
            MACS[1], MACS[2], MACS[2], MACS[3],
        ])
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)

            def make_parent(**kwargs):
                parent = base / f"vm-{target['name']}"
                parent.mkdir()
                return str(parent)

            def command(*args):
                if args[0] == "utmctl":
                    return "stopped"
                staged = base / f"vm-{target['name']}" / f"{target['name']}.utm"
                staged.mkdir()
                (staged / "config.plist").write_bytes(plistlib.dumps(config))
                return ""

            def save(path, data):
                path.write_bytes(plistlib.dumps(data))

            with patch.object(WORKER, "_staging_base", return_value=base), \
                 patch.object(WORKER.tempfile, "mkdtemp", side_effect=make_parent), \
                 patch.object(WORKER, "_command", side_effect=command), \
                 patch.object(WORKER, "_registered_macs", side_effect=lambda *args: set(registered)), \
                 patch.object(WORKER.BRIDGES, "new_mac_address", side_effect=lambda: next(candidates)), \
                 patch.object(WORKER, "_replace_plist", side_effect=save):
                first = WORKER._prepare(target, "utmctl")
                first_networks = plistlib.loads((Path(first["staging"]) / "config.plist").read_bytes())["Network"]
                first_macs = [network["MacAddress"] for network in first_networks]
                registered.update(first_macs)
                target["name"] = "clone-two"
                second = WORKER._prepare(target, "utmctl")
                second_networks = plistlib.loads((Path(second["staging"]) / "config.plist").read_bytes())["Network"]
                second_macs = [network["MacAddress"] for network in second_networks]
        self.assertEqual(first_macs + second_macs, MACS)
        self.assertEqual(second_networks[1]["Mode"], "Bridged")

    def test_import_check_rejects_duplicate_and_existing_nics(self):
        with patch.object(WORKER, "_registered_macs", return_value={EXISTING}):
            for addresses in ([TEMPLATE, TEMPLATE], [TEMPLATE, EXISTING]):
                with self.subTest(addresses=addresses), self.assertRaises(ValueError):
                    WORKER._check_mac_uniqueness([{"MacAddress": mac} for mac in addresses])

    def test_import_rechecks_staged_identity_and_collisions_before_utm(self):
        target = {"name": "clone", "template": "template", "roles": [{"host_only_uuid": UUID}]}
        record = {"staging": "", "vm_id": UUID}
        with tempfile.TemporaryDirectory() as directory:
            staging = Path(directory) / "clone.utm"
            staging.mkdir()
            record["staging"] = str(staging)
            path = staging / "config.plist"
            config = {
                "Information": {"UUID": UUID, "Name": "other"},
                "Network": [{"MacAddress": EXISTING}],
            }
            path.write_bytes(plistlib.dumps(config))
            request = {"action": "import", "target": target, "utmctl": "utmctl", "record": record}
            with patch.object(WORKER, "_staging_parent"), \
                 patch.object(WORKER, "_registered_macs", return_value={EXISTING}), \
                 patch.object(WORKER, "_command") as command:
                with self.assertRaisesRegex(ValueError, "identity"):
                    WORKER.perform(request)
                config["Information"]["Name"] = "clone"
                path.write_bytes(plistlib.dumps(config))
                with self.assertRaisesRegex(ValueError, "conflicts"):
                    WORKER.perform(request)
                command.assert_not_called()


if __name__ == "__main__":
    unittest.main()
