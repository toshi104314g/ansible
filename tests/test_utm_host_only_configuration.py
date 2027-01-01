import copy
import importlib.util
import plistlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "create-linux-utm"
    / "configure-utm-host-only.py"
)
SPEC = importlib.util.spec_from_file_location("utm_host_only_configuration", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)

UUID_A = "12345678-1234-1234-1234-123456789ABC"
UUID_B = "87654321-4321-4321-4321-CBA987654321"
MAC_A = "02:00:00:00:00:01"
MAC_B = "02:00:00:00:00:02"


class UTMHostOnlyConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "config.plist"
        self.config = {
            "Network": [{
                "Mode": "Host",
                "HostNetUuid": UUID_A,
                "MacAddress": MAC_A,
                "Hardware": "virtio-net-pci",
            }]
        }
        self.save(self.config)
        self.cache = self.make_cache(self.config["Network"])

    def save(self, data):
        with self.path.open("wb") as file:
            plistlib.dump(data, file)

    def make_cache(self, networks):
        return [
            {
                "mode": nic["Mode"].lower(),
                "address": nic["MacAddress"],
                "hardware": nic["Hardware"],
                "hostInterface": nic.get("BridgeInterface", ""),
            }
            for nic in networks
        ]

    def update(self, vm_name, networks, existing_count):
        self.assertEqual(existing_count, len(self.cache))
        self.config["Network"] = copy.deepcopy(networks)
        self.save(self.config)
        self.cache = self.make_cache(networks)

    def test_configures_host_and_bridge_and_is_stable_on_retry(self):
        roles = [{"host_only_uuid": UUID_A}, {"bridge": "vlan-test"}]
        with (
            patch.object(MODULE, "_require_stopped"),
            patch.object(MODULE, "_save_cached_configuration"),
            patch.object(MODULE, "_update_configuration", side_effect=self.update),
            patch.object(MODULE.BRIDGES, "utm_networks", side_effect=lambda _: self.cache),
            patch.object(MODULE.BRIDGES, "new_mac_address", return_value=MAC_B),
        ):
            expected = {(UUID_A, MAC_B.lower())}
            result = MODULE.configure_template_networks("test", self.path, roles, True)
            self.assertEqual(result, expected)
            self.assertEqual(self.config["Network"][0]["HostNetUuid"], UUID_A)
            self.assertEqual(self.config["Network"][1]["Mode"], "Bridged")
            self.assertEqual(
                MODULE.configure_template_networks("test", self.path, roles),
                expected,
            )

    def test_rejects_mismatched_host_uuid_before_network_update(self):
        with (
            patch.object(MODULE, "_require_stopped"),
            patch.object(MODULE, "_save_cached_configuration"),
            patch.object(MODULE, "_update_configuration") as update,
            patch.object(MODULE.BRIDGES, "utm_networks", return_value=self.cache),
        ):
            with self.assertRaises(ValueError):
                MODULE.configure_template_networks(
                    "test", self.path, [{"host_only_uuid": UUID_B}]
                )
            update.assert_not_called()

    def test_running_vm_is_rejected_before_save(self):
        with (
            patch.object(MODULE, "_require_stopped", side_effect=ValueError("not stopped")),
            patch.object(MODULE, "_save_cached_configuration") as save,
        ):
            with self.assertRaises(ValueError):
                MODULE.configure_template_networks(
                    "test", self.path, [{"host_only_uuid": UUID_A}]
                )
            save.assert_not_called()

    def test_rejects_uncached_or_missing_host_nic(self):
        roles = [{"bridge": "vlan-test"}, {"host_only_uuid": UUID_A}]
        with (
            patch.object(MODULE, "_require_stopped"),
            patch.object(MODULE, "_save_cached_configuration"),
            patch.object(MODULE, "_update_configuration") as update,
            patch.object(MODULE.BRIDGES, "utm_networks", return_value=self.cache),
        ):
            with self.assertRaises(ValueError):
                MODULE.configure_template_networks("test", self.path, roles)
            update.assert_not_called()

    def test_rejects_when_saved_host_uuid_is_not_retained(self):
        def incorrect_update(vm_name, networks, existing_count):
            self.update(vm_name, networks, existing_count)
            self.config["Network"][0]["HostNetUuid"] = UUID_B
            self.save(self.config)

        with (
            patch.object(MODULE, "_require_stopped"),
            patch.object(MODULE, "_save_cached_configuration"),
            patch.object(MODULE, "_update_configuration", side_effect=incorrect_update),
            patch.object(MODULE.BRIDGES, "utm_networks", side_effect=lambda _: self.cache),
        ):
            with self.assertRaises(ValueError):
                MODULE.configure_template_networks(
                    "test", self.path, [{"host_only_uuid": UUID_A}]
                )

    def test_refuses_converting_a_cached_host_only_nic_to_bridge(self):
        self.config["Network"].append({
            "Mode": "Host",
            "HostNetUuid": UUID_B,
            "MacAddress": MAC_B,
            "Hardware": "virtio-net-pci",
        })
        self.save(self.config)
        self.cache = self.make_cache(self.config["Network"])
        with (
            patch.object(MODULE, "_require_stopped"),
            patch.object(MODULE, "_save_cached_configuration"),
            patch.object(MODULE, "_update_configuration") as update,
            patch.object(MODULE.BRIDGES, "utm_networks", return_value=self.cache),
        ):
            with self.assertRaises(ValueError):
                MODULE.configure_template_networks(
                    "test", self.path, [{"host_only_uuid": UUID_A}, {"bridge": "vlan-test"}]
                )
            update.assert_not_called()


if __name__ == "__main__":
    unittest.main()
