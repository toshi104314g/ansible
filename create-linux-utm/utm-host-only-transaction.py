#!/usr/bin/env python3
"""Coordinate UTM registration and removal under the Bridge Manager lock."""

import importlib.util
from pathlib import Path


DIRECTORY = Path(__file__).resolve().parent


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, DIRECTORY / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


LOCK = _load("utm_transaction_lock", "utm-transaction-lock.py")
POLICY = _load("utm_policy_file", "utm-policy-file.py")
RECONCILE = _load("utm_policy_reconciliation", "reconcile-utm-policy.py")


def _owned_pairs(record):
    pairs = record.get("pairs")
    if not isinstance(pairs, list):
        raise ValueError("VM ownership record has no NIC identities")
    result = set()
    for pair in pairs:
        if not isinstance(pair, list) or len(pair) != 2:
            raise ValueError("VM ownership record contains an invalid identity")
        result.add(tuple(pair))
    if len(result) != len(pairs):
        raise ValueError("VM ownership record contains duplicate identities")
    RECONCILE._validate_owned_pairs(result)
    return result


def _check_record(record, target):
    if (
        not isinstance(record, dict)
        or set(record) != {"name", "template", "roles", "vm_id", "pairs", "staging"}
        or record["name"] != target["name"]
        or record["template"] != target["template"]
        or record["roles"] != target["roles"]
        or not isinstance(record["vm_id"], str)
        or not record["vm_id"]
    ):
        raise ValueError("VM ownership record does not match the requested clone")


def _snapshot(driver):
    return POLICY.snapshot_policy(driver.policy_path, driver.root_uid, driver.root_gid)


def _replace(driver, snapshot, observed, owned, action, transaction):
    return POLICY.replace_allowlist(
        driver.policy_path,
        snapshot,
        observed,
        owned,
        action,
        driver.required_uuids,
        driver.root_uid,
        driver.root_gid,
        transaction,
    )


def _verify_final(driver, transaction):
    transaction.require_active()
    snapshot = _snapshot(driver)
    observed = driver.collect_fresh()
    after = _snapshot(driver)
    if snapshot[0] != after[0] or snapshot[3] != after[3] or after[2] != observed:
        raise ValueError("Fresh Collector inventory does not match Policy")
    transaction.require_active()


def register(driver, target):
    """Prepare/import a clone, register only its identities, then start it.

    The driver must provide durable root-owned journals and a staged UTM import
    with a VM UUID chosen before import. Collector reads must validate all
    configured roots, freshness, and completeness. It must fail if those
    guarantees cannot be met.
    """
    with LOCK.locked_manual_transaction(driver.manager) as transaction:
        driver.preflight(target)
        snapshot = _snapshot(driver)
        record = driver.read_journal(target["name"])
        if record is None:
            if driver.get_vm(target["name"]) is not None:
                raise ValueError("An unowned VM already uses the requested name")
            if driver.collect_fresh() != snapshot[2]:
                raise ValueError("Collector inventory does not match the initial Policy")
            prepared = driver.prepare_clone(target)
            record = {
                "name": target["name"],
                "template": target["template"],
                "roles": target["roles"],
                "vm_id": prepared["vm_id"],
                "staging": prepared["staging"],
                "pairs": None,
            }
            _check_record(record, target)
            driver.write_journal(record, transaction)
        else:
            _check_record(record, target)

        vm = driver.get_vm(target["name"])
        if vm is None:
            if record["pairs"] is not None:
                raise ValueError("Owned VM is missing after its NIC identities were recorded")
            driver.import_prepared(record)
            vm = driver.get_vm(target["name"])
        if vm is None or vm["id"] != record["vm_id"]:
            raise ValueError("Registered VM identity does not match its ownership record")

        if record["pairs"] is None:
            if vm["state"] != "stopped":
                raise ValueError("Unregistered clone must be stopped")
            owned = driver.configure_clone(target, fresh_clone=True)
            RECONCILE._validate_owned_pairs(owned)
            record["pairs"] = [list(pair) for pair in sorted(owned)]
            driver.write_journal(record, transaction)
        else:
            owned = _owned_pairs(record)
            if driver.inspect_clone(target) != owned:
                raise ValueError("VM NIC identities differ from the ownership record")

        observed = driver.collect_fresh()
        changed = _replace(driver, snapshot, observed, owned, "add", transaction)
        _verify_final(driver, transaction)
        vm = driver.get_vm(target["name"])
        if vm is None or vm["id"] != record["vm_id"]:
            raise ValueError("VM identity changed before startup")
        if vm["state"] == "stopped":
            driver.start_vm(record["vm_id"])
            driver.wait_started(record["vm_id"])
            changed = True
        elif vm["state"] != "started":
            raise ValueError("VM is not stopped or running")
        driver.cleanup_staging(record)
        return changed


def remove(driver, target):
    """Delete an owned VM and remove only its recorded Collector identities."""
    with LOCK.locked_manual_transaction(driver.manager) as transaction:
        driver.preflight(target)
        record = driver.read_journal(target["name"])
        if record is None:
            if driver.get_vm(target["name"]) is None:
                return False
            raise ValueError("A registered VM has no ownership record")
        _check_record(record, target)
        owned = _owned_pairs(record)
        snapshot = _snapshot(driver)
        vm = driver.get_vm(target["name"])
        if vm is not None:
            if vm["id"] != record["vm_id"]:
                raise ValueError("VM identity does not match its ownership record")
            if driver.collect_fresh() != snapshot[2]:
                raise ValueError("Collector inventory does not match Policy before deletion")
            policy_pairs = {
                (network_uuid, mac)
                for network_uuid, macs in snapshot[2].items()
                for mac in macs
            }
            if not owned <= policy_pairs:
                raise ValueError("Policy does not contain every owned VM identity")
            projected = {
                network_uuid: macs - {mac for uuid, mac in owned if uuid == network_uuid}
                for network_uuid, macs in snapshot[2].items()
            }
            projected = {network_uuid: macs for network_uuid, macs in projected.items() if macs}
            RECONCILE.reconcile_allowed_networks(
                snapshot[2], projected, owned, "remove", driver.required_uuids
            )
            if vm["state"] == "started":
                driver.stop_vm(record["vm_id"])
            elif vm["state"] != "stopped":
                raise ValueError("VM is not stopped or running")
            stopped = driver.get_vm(target["name"])
            if stopped is None or stopped["id"] != record["vm_id"] or stopped["state"] != "stopped":
                raise ValueError("Owned VM did not stop safely before deletion")
            if driver.inspect_clone(target) != owned:
                raise ValueError("VM NIC identities differ from the ownership record")
            transaction.require_active()
            driver.delete_vm(record["vm_id"])
            if driver.get_vm(target["name"]) is not None:
                raise ValueError("VM remains registered after deletion")

        observed = driver.collect_fresh()
        changed = _replace(driver, snapshot, observed, owned, "remove", transaction)
        _verify_final(driver, transaction)
        driver.cleanup_staging(record)
        driver.remove_journal(target["name"], transaction)
        return changed or vm is not None
