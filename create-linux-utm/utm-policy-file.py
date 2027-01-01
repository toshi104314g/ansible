#!/usr/bin/env python3
"""Safely replace the allowlist of a previously validated Policy snapshot."""

import importlib.util
import json
import os
import stat
import tempfile
from pathlib import Path


SPEC = importlib.util.spec_from_file_location(
    "utm_policy_reconciliation",
    Path(__file__).resolve().with_name("reconcile-utm-policy.py"),
)
RECONCILE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(RECONCILE)
MAX_POLICY_BYTES = 16 * 1024


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Policy contains a duplicate JSON key")
        result[key] = value
    return result


def _reject_constant(value):
    raise ValueError(f"Policy contains an invalid JSON constant: {value}")


def _read_policy(path, expected_uid, expected_gid):
    path = Path(path)
    if not path.is_absolute() or path.parent.resolve() != path.parent:
        raise ValueError("Policy must have an absolute, non-symlink parent path")
    flags = os.O_RDONLY | os.O_NOFOLLOW
    descriptor = os.open(path, flags)
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != expected_uid
            or metadata.st_gid != expected_gid
            or stat.S_IMODE(metadata.st_mode) != 0o600
            or metadata.st_nlink != 1
        ):
            raise ValueError("Policy has unsafe file type, ownership, or mode")
        with os.fdopen(descriptor, "rb", closefd=False) as file:
            raw = file.read(MAX_POLICY_BYTES + 1)
        if len(raw) > MAX_POLICY_BYTES:
            raise ValueError("Policy exceeds the permitted size")
    finally:
        os.close(descriptor)
    document = json.loads(
        raw, object_pairs_hook=_unique_pairs, parse_constant=_reject_constant
    )
    if not isinstance(document, dict) or set(document) != {
        "schema_version", "collector_uid", "inventory_path",
        "maximum_age_seconds", "allowed_networks",
    } or document["schema_version"] != 2 or isinstance(document["schema_version"], bool):
        raise ValueError("Policy must have the schema-version-2 shape")
    if (
        isinstance(document["collector_uid"], bool)
        or not isinstance(document["collector_uid"], int)
        or document["collector_uid"] <= 0
        or not isinstance(document["inventory_path"], str)
        or not os.path.isabs(document["inventory_path"])
        or isinstance(document["maximum_age_seconds"], bool)
        or not isinstance(document["maximum_age_seconds"], int)
        or not 1 <= document["maximum_age_seconds"] <= 60
    ):
        raise ValueError("Policy collector settings are invalid")
    networks = document["allowed_networks"]
    if not isinstance(networks, list) or not networks:
        raise ValueError("Policy allowed_networks must be non-empty")
    mapping = {}
    for network in networks:
        if not isinstance(network, dict) or set(network) != {"uuid", "macs"}:
            raise ValueError("Policy network has an invalid shape")
        network_uuid = network["uuid"]
        macs = network["macs"]
        if not isinstance(network_uuid, str) or network_uuid in mapping:
            raise ValueError("Policy has an invalid or duplicate UUID")
        if not isinstance(macs, list) or not macs or any(not isinstance(mac, str) for mac in macs):
            raise ValueError("Policy network must contain MAC strings")
        if len(set(macs)) != len(macs):
            raise ValueError("Policy contains duplicate MACs")
        mapping[network_uuid] = set(macs)
    RECONCILE._validate_mapping(mapping, "Policy", allow_empty=False)
    identity = (metadata.st_dev, metadata.st_ino, metadata.st_uid, metadata.st_gid)
    return raw, document, mapping, identity


def snapshot_policy(path, expected_uid, expected_gid):
    """Capture a Policy before the caller changes any VM or Collector state."""
    return _read_policy(path, expected_uid, expected_gid)


def replace_allowlist(
    path, snapshot, observed, owned_pairs, action, required_uuids, expected_uid,
    expected_gid, transaction
):
    """Commit a VM-owned difference after the caller validates and locks inputs.

    The caller must hold the manager transaction lock across VM changes and
    validate Collector completeness, freshness, paths, and VM ownership.
    """
    transaction.require_active()
    path = Path(path)
    original_raw, _, _, identity = snapshot
    current_raw, document, mapping, current_identity = _read_policy(
        path, expected_uid, expected_gid
    )
    if current_raw != original_raw or current_identity != identity:
        raise ValueError("Policy changed since the transaction snapshot")
    result = RECONCILE.reconcile_allowed_networks(
        mapping, observed, owned_pairs, action, required_uuids
    )
    if result == mapping:
        return False
    document = dict(document)
    document["allowed_networks"] = [
        {"uuid": network_uuid, "macs": sorted(macs)}
        for network_uuid, macs in sorted(result.items())
    ]
    encoded = (json.dumps(document, indent=2, sort_keys=True) + "\n").encode()
    if len(encoded) > MAX_POLICY_BYTES:
        raise ValueError("Updated Policy exceeds the permitted size")
    temporary = None
    committed = False
    try:
        descriptor, temporary = tempfile.mkstemp(prefix=".utm-policy-", dir=path.parent)
        with os.fdopen(descriptor, "wb") as file:
            os.fchmod(file.fileno(), 0o600)
            os.fchown(file.fileno(), expected_uid, expected_gid)
            file.write(encoded)
            file.flush()
            os.fsync(file.fileno())
        current_raw, _, _, current_identity = _read_policy(path, expected_uid, expected_gid)
        if current_raw != original_raw or current_identity != identity:
            raise ValueError("Policy changed during the transaction")
        transaction.require_active()
        os.replace(temporary, path)
        temporary = None
        committed = True
        directory_descriptor = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_descriptor)
        finally:
            os.close(directory_descriptor)
        updated_raw, _, updated, _ = _read_policy(path, expected_uid, expected_gid)
        if updated_raw != encoded or updated != observed:
            raise RuntimeError("Policy replacement could not be verified")
        transaction.require_active()
    except (OSError, ValueError, RuntimeError) as error:
        if committed:
            raise RuntimeError(
                "Policy was replaced but final verification failed; inspect Policy and Inventory"
            ) from error
        raise
    finally:
        if temporary is not None:
            os.unlink(temporary)
    return True
