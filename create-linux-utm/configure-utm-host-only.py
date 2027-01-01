#!/usr/bin/env python3
"""Configure stopped UTM clone NICs while retaining template Host Only UUIDs."""

import copy
import importlib.util
import plistlib
import subprocess
from pathlib import Path


DIRECTORY = Path(__file__).resolve().parent


def _load_module(name, filename):
    spec = importlib.util.spec_from_file_location(name, DIRECTORY / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


BRIDGES = _load_module("utm_bridge_configuration", "configure-network-bridges.py")
IDENTITIES = _load_module("utm_host_only_identity", "utm-host-only-identity.py")


def _read_config(path):
    with path.open("rb") as file:
        config = plistlib.load(file)
    if not isinstance(config, dict) or not isinstance(config.get("Network"), list):
        raise ValueError("Invalid UTM network configuration")
    return config


def _update_configuration(vm_name, networks, existing_count):
    records = []
    for index, network in enumerate(networks):
        fields = []
        if index < existing_count:
            fields.append(f"index:{index}")
        fields.extend([
            f"hardware:{BRIDGES.applescript_string(network['Hardware'])}",
            f"mode:{'host' if network['Mode'] == 'Host' else 'bridged'}",
            f"address:{BRIDGES.applescript_string(network['MacAddress'])}",
        ])
        if network["Mode"] == "Bridged":
            fields.append(
                f"host interface:{BRIDGES.applescript_string(network['BridgeInterface'])}"
            )
        records.append("{" + ", ".join(fields) + "}")
    script = (
        'tell application "UTM"\n'
        f"  set targetVM to virtual machine {BRIDGES.applescript_string(vm_name)}\n"
        "  set overrideRecord to {network interfaces:{"
        + ", ".join(records)
        + "}}\n"
        "  update configuration of targetVM with "
        "(overrideRecord & (configuration of targetVM))\n"
        "end tell"
    )
    subprocess.run(["osascript", "-e", script], check=True, capture_output=True, text=True)


def _save_cached_configuration(vm_name):
    script = (
        'tell application "UTM"\n'
        f"  set targetVM to virtual machine {BRIDGES.applescript_string(vm_name)}\n"
        "  update configuration of targetVM with (configuration of targetVM)\n"
        "end tell"
    )
    subprocess.run(["osascript", "-e", script], check=True, capture_output=True, text=True)


def _require_stopped(vm_name, utmctl_command):
    status = subprocess.run(
        [utmctl_command, "status", vm_name], check=True, capture_output=True, text=True
    )
    if status.stdout.strip() != "stopped":
        raise ValueError("UTM VM must be stopped before configuring NICs")


def configure_template_networks(
    vm_name, config_path, roles, fresh_clone=False, utmctl_command="utmctl"
):
    """Configure ordered roles; Host Only UUIDs must already exist in the template.

    The caller must establish clone ownership, ensure the VM is stopped, and
    coordinate with Collector and Policy before and after this operation.
    """
    if not isinstance(roles, list) or not roles:
        raise ValueError("At least one NIC role is required")
    host_indices = {}
    for index, role in enumerate(roles):
        if not isinstance(role, dict) or set(role) not in ({"host_only_uuid"}, {"bridge"}):
            raise ValueError("Each NIC role must specify exactly one network type")
        if "host_only_uuid" in role:
            IDENTITIES._uuid(role["host_only_uuid"])
            host_indices[index] = role["host_only_uuid"]
        elif not isinstance(role["bridge"], str) or not role["bridge"]:
            raise ValueError("Bridged NIC requires a host interface")
    if not host_indices:
        raise ValueError("At least one Host Only NIC is required")

    config_path = Path(config_path)
    _require_stopped(vm_name, utmctl_command)
    _save_cached_configuration(vm_name)
    config = _read_config(config_path)
    current = config["Network"]
    cached = BRIDGES.utm_networks(vm_name)
    IDENTITIES.verify_host_only_identities(config, cached, host_indices)
    for index, role in enumerate(roles):
        if (
            "bridge" in role
            and index < len(current)
            and "HostNetUuid" in current[index]
        ):
            raise ValueError("A template Host Only NIC cannot be converted to Bridged")

    existing_macs = {
        IDENTITIES._mac(network["MacAddress"]).upper()
        for network in current
        if isinstance(network, dict) and network.get("MacAddress")
    }
    host_macs = {}
    for index in host_indices:
        mac = IDENTITIES._mac(current[index].get("MacAddress")).upper()
        if fresh_clone:
            for _ in range(32):
                mac = BRIDGES.new_mac_address()
                if mac not in existing_macs:
                    break
            else:
                raise ValueError("Could not generate a unique clone NIC MAC")
            existing_macs.add(mac)
        if mac in host_macs.values():
            raise ValueError("Host Only NICs have duplicate MACs")
        host_macs[index] = mac

    used_macs = set(host_macs.values())
    desired = []
    for index, role in enumerate(roles):
        if "host_only_uuid" in role:
            network = copy.deepcopy(current[index])
            network["MacAddress"] = host_macs[index]
        else:
            if not current:
                raise ValueError("Template has no NIC to use as a bridge model")
            template = current[index] if index < len(current) else current[0]
            network = BRIDGES.network_for_bridge(template, role["bridge"], used_macs)
        desired.append(network)

    macs = [IDENTITIES._mac(network["MacAddress"]) for network in desired]
    if len(set(macs)) != len(macs):
        raise ValueError("Requested NICs have duplicate MACs")
    _require_stopped(vm_name, utmctl_command)
    _update_configuration(vm_name, desired, len(cached))
    saved = _read_config(config_path)
    cached_after = BRIDGES.utm_networks(vm_name)
    pairs = IDENTITIES.verify_host_only_identities(saved, cached_after, host_indices)
    if len(saved["Network"]) != len(desired):
        raise ValueError("UTM did not save the requested NIC count")
    for index, expected in enumerate(desired):
        actual = saved["Network"][index]
        cached_nic = cached_after[index]
        if (
            actual.get("Mode") != expected["Mode"]
            or actual.get("Hardware") != expected["Hardware"]
            or actual.get("MacAddress", "").lower() != expected["MacAddress"].lower()
            or cached_nic.get("mode") != expected["Mode"].lower()
            or cached_nic.get("hardware") != expected["Hardware"]
            or cached_nic.get("address", "").lower() != expected["MacAddress"].lower()
        ):
            raise ValueError("UTM saved or cached NIC differs from the requested configuration")
        if expected["Mode"] == "Bridged" and (
            actual.get("BridgeInterface") != expected["BridgeInterface"]
            or cached_nic.get("hostInterface") != expected["BridgeInterface"]
            or "HostNetUuid" in actual
        ):
            raise ValueError("UTM saved or cached bridge attachment is invalid")
    _require_stopped(vm_name, utmctl_command)
    return pairs
