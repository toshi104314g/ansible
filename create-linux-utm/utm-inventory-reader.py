#!/usr/bin/env python3
"""Read complete, fresh Collector inventory without modifying it."""

import datetime
import importlib.util
import json
import os
import stat
import time
from pathlib import Path


SPEC = importlib.util.spec_from_file_location(
    "utm_policy_reconciliation",
    Path(__file__).resolve().with_name("reconcile-utm-policy.py"),
)
RECONCILE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(RECONCILE)
MAX_INVENTORY_BYTES = 1024 * 1024


class InventoryNotReady(Exception):
    pass


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Inventory contains a duplicate JSON key")
        result[key] = value
    return result


def _reject_constant(value):
    raise ValueError(f"Inventory contains an invalid JSON constant: {value}")


def read_fresh_inventory(path, collector_uid, minimum_time, maximum_age, now=None):
    if isinstance(maximum_age, bool) or not isinstance(maximum_age, int) or not 1 <= maximum_age <= 60:
        raise ValueError("Inventory maximum age must be between 1 and 60 seconds")
    if minimum_time.tzinfo is None or minimum_time.utcoffset() != datetime.timedelta(0):
        raise ValueError("Inventory minimum time must be UTC")
    path = Path(path)
    if not path.is_absolute() or path.parent.resolve() != path.parent:
        raise ValueError("Inventory must have an absolute, non-symlink parent")
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError as error:
        raise InventoryNotReady("Collector inventory is absent") from error
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != collector_uid
            or stat.S_IMODE(metadata.st_mode) != 0o600
            or metadata.st_nlink != 1
        ):
            raise ValueError("Inventory has unsafe type, ownership, or mode")
        with os.fdopen(descriptor, "rb", closefd=False) as file:
            raw = file.read(MAX_INVENTORY_BYTES + 1)
        if len(raw) > MAX_INVENTORY_BYTES:
            raise ValueError("Inventory exceeds the permitted size")
    finally:
        os.close(descriptor)
    data = json.loads(raw, object_pairs_hook=_unique_pairs, parse_constant=_reject_constant)
    if not isinstance(data, dict) or set(data) != {
        "schema_version", "generated_at", "complete", "networks", "errors"
    }:
        raise ValueError("Inventory has an invalid shape")
    if (
        isinstance(data["schema_version"], bool)
        or not isinstance(data["schema_version"], int)
        or data["schema_version"] != 1
        or not isinstance(data["complete"], bool)
        or not isinstance(data["errors"], list)
        or any(not isinstance(error, str) for error in data["errors"])
        or not isinstance(data["networks"], list)
    ):
        raise ValueError("Inventory contains invalid fields")
    generated_at = data["generated_at"]
    if not isinstance(generated_at, str) or not (
        generated_at.endswith("Z") or generated_at.endswith("+00:00")
    ):
        raise ValueError("Inventory timestamp must be UTC")
    try:
        generated = datetime.datetime.fromisoformat(generated_at.replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError("Inventory timestamp is invalid") from error
    if generated.utcoffset() != datetime.timedelta(0):
        raise ValueError("Inventory timestamp must be UTC")
    now = now or datetime.datetime.now(datetime.timezone.utc)
    if now.tzinfo is None or now.utcoffset() != datetime.timedelta(0):
        raise ValueError("Current time must be UTC")
    age = (now - generated).total_seconds()
    if age < -5:
        raise ValueError("Inventory timestamp is too far in the future")
    if not data["complete"] or generated < minimum_time or age > maximum_age:
        raise InventoryNotReady("Collector inventory is incomplete or stale")
    if data["errors"]:
        raise ValueError("Complete inventory contains errors")
    mapping = {}
    for network in data["networks"]:
        if not isinstance(network, dict) or set(network) != {"uuid", "macs"}:
            raise ValueError("Inventory network has an invalid shape")
        network_uuid, macs = network["uuid"], network["macs"]
        if not isinstance(network_uuid, str) or network_uuid in mapping:
            raise ValueError("Inventory contains an invalid or duplicate UUID")
        if not isinstance(macs, list) or not macs or any(not isinstance(mac, str) for mac in macs):
            raise ValueError("Inventory network must contain MAC strings")
        if len(set(macs)) != len(macs):
            raise ValueError("Inventory network contains duplicate MACs")
        mapping[network_uuid] = set(macs)
    RECONCILE._validate_mapping(mapping, "Inventory", allow_empty=True)
    return mapping


def wait_fresh_inventory(path, collector_uid, minimum_time, maximum_age, timeout):
    if timeout <= 0:
        raise ValueError("Collector wait timeout must be positive")
    deadline = time.monotonic() + timeout
    while True:
        try:
            return read_fresh_inventory(path, collector_uid, minimum_time, maximum_age)
        except InventoryNotReady as error:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Collector did not publish a fresh complete inventory") from error
            time.sleep(min(0.25, remaining))
