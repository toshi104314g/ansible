import importlib.util
import unittest
from pathlib import Path


SCRIPT_PATH = (
    Path(__file__).resolve().parents[1]
    / "create-linux-utm"
    / "utm-host-only-identity.py"
)
SPEC = importlib.util.spec_from_file_location("utm_host_only_identity", SCRIPT_PATH)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)

UUID_A = "12345678-1234-1234-1234-123456789ABC"
UUID_B = "87654321-4321-4321-4321-CBA987654321"
MAC_A = "02:00:00:00:00:01"
MAC_B = "02:00:00:00:00:02"


def saved_nic(network_uuid, mac):
    return {
        "Mode": "Host",
        "HostNetUuid": network_uuid,
        "MacAddress": mac,
        "Hardware": "virtio-net-pci",
    }


def cached_nic(mac):
    return {"mode": "host", "address": mac, "hardware": "virtio-net-pci"}


class UTMHostOnlyIdentityTests(unittest.TestCase):
    def test_selects_multiple_nics_without_requiring_all_nics_to_be_host_only(self):
        config = {
            "Network": [
                saved_nic(UUID_A.lower(), MAC_A.upper()),
                {"Mode": "Bridged"},
                saved_nic(UUID_B, MAC_B),
            ]
        }
        cached = [cached_nic(MAC_A), {"mode": "bridged"}, cached_nic(MAC_B)]
        self.assertEqual(
            MODULE.verify_host_only_identities(config, cached, {0: UUID_A, 2: UUID_B}),
            {(UUID_A, MAC_A), (UUID_B, MAC_B)},
        )

    def test_rejects_mismatched_uuid_mode_mac_hardware_or_count(self):
        saved = saved_nic(UUID_A, MAC_A)
        cached = cached_nic(MAC_A)
        cases = [
            ({"Network": [saved]}, [cached], {0: UUID_B}),
            ({"Network": [{**saved, "Mode": "Bridged"}]}, [cached], {0: UUID_A}),
            ({"Network": [saved]}, [{**cached, "mode": "bridged"}], {0: UUID_A}),
            ({"Network": [saved]}, [{**cached, "address": MAC_B}], {0: UUID_A}),
            ({"Network": [saved]}, [{**cached, "hardware": "other"}], {0: UUID_A}),
            ({"Network": [saved]}, [], {0: UUID_A}),
        ]
        for config, cache, expected in cases:
            with self.subTest(config=config, cache=cache), self.assertRaises(ValueError):
                MODULE.verify_host_only_identities(config, cache, expected)

    def test_rejects_duplicate_selected_macs_and_invalid_indices(self):
        config = {"Network": [saved_nic(UUID_A, MAC_A), saved_nic(UUID_B, MAC_A)]}
        cached = [cached_nic(MAC_A), cached_nic(MAC_A)]
        for expected in ({0: UUID_A, 1: UUID_B}, {True: UUID_A}, {2: UUID_A}, {}):
            with self.subTest(expected=expected), self.assertRaises(ValueError):
                MODULE.verify_host_only_identities(config, cached, expected)

    def test_rejects_invalid_or_missing_saved_uuid(self):
        for network_uuid in ("invalid", None):
            with self.subTest(network_uuid=network_uuid), self.assertRaises(ValueError):
                MODULE.verify_host_only_identities(
                    {"Network": [saved_nic(network_uuid, MAC_A)]},
                    [cached_nic(MAC_A)],
                    {0: UUID_A},
                )


if __name__ == "__main__":
    unittest.main()
