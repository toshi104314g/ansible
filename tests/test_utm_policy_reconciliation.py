import importlib.util
import unittest
from pathlib import Path


SCRIPT_PATH = (
    Path(__file__).resolve().parents[1]
    / "create-linux-utm"
    / "reconcile-utm-policy.py"
)
SPEC = importlib.util.spec_from_file_location("reconcile_utm_policy", SCRIPT_PATH)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)
IDENTITY_SPEC = importlib.util.spec_from_file_location(
    "utm_host_only_identity",
    SCRIPT_PATH.with_name("utm-host-only-identity.py"),
)
IDENTITY = importlib.util.module_from_spec(IDENTITY_SPEC)
IDENTITY_SPEC.loader.exec_module(IDENTITY)

UUID_A = "12345678-1234-1234-1234-123456789ABC"
UUID_B = "87654321-4321-4321-4321-CBA987654321"
MAC_A = "02:00:00:00:00:01"
MAC_B = "02:00:00:00:00:02"
MAC_C = "02:00:00:00:00:03"


class UTMPolicyReconciliationTests(unittest.TestCase):
    def test_verified_vm_identity_drives_only_its_add_and_removal(self):
        config = {
            "Network": [{
                "Mode": "Host",
                "HostNetUuid": UUID_A,
                "MacAddress": MAC_B,
                "Hardware": "virtio-net-pci",
            }]
        }
        cached = [{"mode": "host", "address": MAC_B, "hardware": "virtio-net-pci"}]
        owned = IDENTITY.verify_host_only_identities(config, cached, {0: UUID_A})
        baseline = {UUID_A: {MAC_A}}
        after_clone = {UUID_A: {MAC_A, MAC_B}}

        updated = MODULE.reconcile_allowed_networks(
            baseline, after_clone, owned, "add", {UUID_A}
        )
        self.assertEqual(updated, after_clone)
        self.assertEqual(
            MODULE.reconcile_allowed_networks(
                updated, baseline, owned, "remove", {UUID_A}
            ),
            baseline,
        )

    def test_add_only_owned_pairs_and_repeat_without_changes(self):
        policy = {UUID_A: {MAC_A}}
        observed = {UUID_A: {MAC_A, MAC_B}, UUID_B: {MAC_C}}
        owned = {(UUID_A, MAC_B), (UUID_B, MAC_C)}

        updated = MODULE.reconcile_allowed_networks(
            policy, observed, owned, "add", {UUID_A}
        )
        self.assertEqual(updated, observed)
        self.assertEqual(policy, {UUID_A: {MAC_A}})
        self.assertEqual(
            MODULE.reconcile_allowed_networks(
                updated, observed, owned, "add", {UUID_A}
            ),
            updated,
        )

    def test_add_rejects_unexpected_or_missing_identities(self):
        policy = {UUID_A: {MAC_A}}
        owned = {(UUID_A, MAC_B)}
        for observed in (
            {UUID_A: {MAC_A, MAC_B, MAC_C}},
            {UUID_A: {MAC_A}},
            {UUID_A: {MAC_B}},
        ):
            with self.subTest(observed=observed), self.assertRaises(ValueError):
                MODULE.reconcile_allowed_networks(
                    policy, observed, owned, "add", {UUID_A}
                )

    def test_remove_owned_pairs_and_repeat_without_changes(self):
        policy = {UUID_A: {MAC_A, MAC_B}, UUID_B: {MAC_C}}
        observed = {UUID_A: {MAC_A}}
        owned = {(UUID_A, MAC_B), (UUID_B, MAC_C)}

        updated = MODULE.reconcile_allowed_networks(
            policy, observed, owned, "remove", {UUID_A}
        )
        self.assertEqual(updated, observed)
        self.assertEqual(policy, {UUID_A: {MAC_A, MAC_B}, UUID_B: {MAC_C}})
        self.assertEqual(
            MODULE.reconcile_allowed_networks(
                updated, observed, owned, "remove", {UUID_A}
            ),
            updated,
        )

    def test_remove_rejects_remaining_owned_or_other_missing_pairs(self):
        policy = {UUID_A: {MAC_A, MAC_B, MAC_C}}
        owned = {(UUID_A, MAC_B)}
        for observed in ({UUID_A: {MAC_A, MAC_B, MAC_C}}, {UUID_A: {MAC_A}}):
            with self.subTest(observed=observed), self.assertRaises(ValueError):
                MODULE.reconcile_allowed_networks(
                    policy, observed, owned, "remove", {UUID_A}
                )

    def test_remove_cannot_empty_policy_or_configured_network(self):
        with self.assertRaises(ValueError):
            MODULE.reconcile_allowed_networks(
                {UUID_A: {MAC_A}}, {}, {(UUID_A, MAC_A)}, "remove", {UUID_A}
            )
        with self.assertRaises(ValueError):
            MODULE.reconcile_allowed_networks(
                {UUID_A: {MAC_A}, UUID_B: {MAC_B}},
                {UUID_B: {MAC_B}},
                {(UUID_A, MAC_A)},
                "remove",
                {UUID_A, UUID_B},
            )

    def test_rejects_duplicate_or_noncanonical_identities(self):
        policy = {UUID_A: {MAC_A}}
        owned = {(UUID_A, MAC_B)}
        for observed in (
            {UUID_A: {MAC_A, MAC_B}, UUID_B: {MAC_B}},
            {UUID_A.lower(): {MAC_A, MAC_B}},
            {UUID_A: {MAC_A, MAC_B.upper().replace("02:", "0A:", 1)}},
        ):
            with self.subTest(observed=observed), self.assertRaises(ValueError):
                MODULE.reconcile_allowed_networks(
                    policy, observed, owned, "add", {UUID_A}
                )


if __name__ == "__main__":
    unittest.main()
