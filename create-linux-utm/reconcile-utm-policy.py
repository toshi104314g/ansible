#!/usr/bin/env python3
"""Reconcile explicitly owned Host Only NIC identities with an observed inventory.

This module is a pure planning component. It does not read or write deployment
files and does not establish that the supplied identities belong to a VM.
"""

import re
import uuid


MAC_PATTERN = re.compile(r"^[0-9a-f]{2}(?::[0-9a-f]{2}){5}$")


def _validate_uuid(value):
    if not isinstance(value, str):
        raise ValueError("Host Only network UUID must be a string")
    try:
        normalized = str(uuid.UUID(value)).upper()
    except ValueError as error:
        raise ValueError("Host Only network UUID is invalid") from error
    if value != normalized:
        raise ValueError("Host Only network UUID must be canonical uppercase")


def _validate_mac(value):
    if not isinstance(value, str) or not MAC_PATTERN.fullmatch(value):
        raise ValueError("Host NIC MAC must be canonical lowercase")


def _validate_mapping(mapping, name, allow_empty):
    if not isinstance(mapping, dict) or (not mapping and not allow_empty):
        raise ValueError(f"{name} must be a non-empty mapping")
    pairs = set()
    seen_macs = set()
    for network_uuid, macs in mapping.items():
        _validate_uuid(network_uuid)
        if not isinstance(macs, (set, frozenset)) or not macs:
            raise ValueError(f"{name} networks must have non-empty MAC sets")
        for mac in macs:
            _validate_mac(mac)
            if mac in seen_macs:
                raise ValueError(f"{name} contains a duplicate MAC")
            seen_macs.add(mac)
            pairs.add((network_uuid, mac))
    return pairs


def _validate_owned_pairs(owned_pairs):
    if not isinstance(owned_pairs, (set, frozenset)) or not owned_pairs:
        raise ValueError("VM-owned identities must be a non-empty set")
    seen_macs = set()
    for pair in owned_pairs:
        if not isinstance(pair, tuple) or len(pair) != 2:
            raise ValueError("Each VM-owned identity must be a UUID/MAC pair")
        network_uuid, mac = pair
        _validate_uuid(network_uuid)
        _validate_mac(mac)
        if mac in seen_macs:
            raise ValueError("VM-owned identities contain a duplicate MAC")
        seen_macs.add(mac)


def reconcile_allowed_networks(policy, observed, owned_pairs, action, required_uuids):
    """Return a new allowlist only when the observed difference is VM-owned.

    The caller must independently verify VM ownership, inventory freshness and
    completeness, and serialize collection, planning and policy replacement.
    """
    policy_pairs = _validate_mapping(policy, "Policy", allow_empty=False)
    observed_pairs = _validate_mapping(observed, "Inventory", allow_empty=True)
    _validate_owned_pairs(owned_pairs)
    if not isinstance(required_uuids, (set, frozenset)) or not required_uuids:
        raise ValueError("Configured network UUIDs must be a non-empty set")
    for network_uuid in required_uuids:
        _validate_uuid(network_uuid)
        if network_uuid not in policy:
            raise ValueError("A configured network is missing from Policy")

    if action == "add":
        if not owned_pairs <= observed_pairs:
            raise ValueError("Inventory does not contain every VM-owned identity")
        if policy_pairs - observed_pairs:
            raise ValueError("Inventory unexpectedly lost Policy identities")
        if observed_pairs - policy_pairs - owned_pairs:
            raise ValueError("Inventory contains unexpected new identities")
    elif action == "remove":
        if owned_pairs & observed_pairs:
            raise ValueError("Inventory still contains a VM-owned identity")
        if observed_pairs - policy_pairs:
            raise ValueError("Inventory contains unexpected new identities")
        if policy_pairs - observed_pairs - owned_pairs:
            raise ValueError("Inventory unexpectedly lost other identities")
    else:
        raise ValueError("Action must be add or remove")

    result = {}
    for network_uuid, mac in sorted(observed_pairs):
        result.setdefault(network_uuid, set()).add(mac)
    if not result:
        raise ValueError("Policy cannot have an empty allowlist")
    if not required_uuids <= result.keys():
        raise ValueError("A configured network would have no allowed MACs")
    return result
