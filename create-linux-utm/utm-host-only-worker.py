#!/usr/bin/env python3
"""Perform UTM operations as the Collector user for a guarded transaction."""

import importlib.util
import json
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path


DIRECTORY = Path(__file__).resolve().parent


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, DIRECTORY / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


BRIDGES = _load("utm_bridges", "configure-network-bridges.py")
IDENTITIES = _load("utm_host_identities", "utm-host-only-identity.py")
MAC_PATTERN = re.compile(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}\Z")


def _command(*args):
    return subprocess.run(args, check=True, capture_output=True, text=True).stdout


def _vm_list(utmctl):
    lines = _command(utmctl, "list").splitlines()[1:]
    return [line.split(None, 2) for line in lines if len(line.split(None, 2)) == 3]


def _get_vm(utmctl, name):
    matches = [row for row in _vm_list(utmctl) if row[2] == name]
    if len(matches) > 1:
        raise ValueError("Multiple UTM VMs have the requested name")
    if not matches:
        return None
    return {"id": str(uuid.UUID(matches[0][0])).upper(), "state": matches[0][1].lower()}


def _mac(value):
    if not isinstance(value, str) or not MAC_PATTERN.fullmatch(value.upper()):
        raise ValueError("UTM NIC has an invalid or missing MAC address")
    return value.upper()


def _registered_macs(exclude_vm_id=None):
    script = (
        'var app = Application("UTM"); '
        "JSON.stringify(app.virtualMachines().map(vm => ({"
        "id: vm.id(), name: vm.name(), macs: vm.configuration().networkInterfaces.map(n => n.address)"
        "})))"
    )
    machines = json.loads(_command("osascript", "-l", "JavaScript", "-e", script))
    if not isinstance(machines, list):
        raise ValueError("UTM returned an invalid VM list")
    if not machines:
        return set()
    preferences = Path.home() / "Library/Containers/com.utmapp.UTM/Data/Library/Preferences/com.utmapp.UTM.plist"
    with preferences.open("rb") as file:
        registry = plistlib.load(file).get("Registry")
    if not isinstance(registry, dict):
        raise ValueError("UTM saved VM registry is invalid")
    saved = {}
    for key, entry in registry.items():
        vm_id = str(uuid.UUID(key)).upper()
        if vm_id in saved:
            raise ValueError("UTM saved registry contains duplicate VM identities")
        saved[vm_id] = entry
    addresses = set()
    ids = set()
    for machine in machines:
        if not isinstance(machine, dict) or set(machine) != {"id", "name", "macs"}:
            raise ValueError("UTM returned an invalid VM network list")
        vm_id = str(uuid.UUID(machine["id"])).upper()
        if vm_id in ids or not isinstance(machine["macs"], list):
            raise ValueError("UTM returned duplicate VM identities or invalid NICs")
        ids.add(vm_id)
        if vm_id != exclude_vm_id:
            addresses.update(_mac(mac) for mac in machine["macs"])
            entry = saved.get(vm_id)
            if entry is None:
                name = machine["name"]
                if not isinstance(name, str) or name in (".", "..") or Path(name).name != name:
                    raise ValueError("Registered VM name cannot identify its saved package")
                package = str(
                    Path.home() / "Library/Containers/com.utmapp.UTM/Data/Documents"
                    / f"{name}.utm"
                )
            elif isinstance(entry, dict) and isinstance(entry.get("Package"), dict):
                package = entry["Package"].get("Path")
            else:
                raise ValueError("Registered VM has an invalid saved UTM registry entry")
            if not isinstance(package, str) or not Path(package).is_absolute():
                raise ValueError("Registered VM has an invalid saved package path")
            with (Path(package) / "config.plist").open("rb") as file:
                config = plistlib.load(file)
            if str(uuid.UUID(config["Information"]["UUID"])).upper() != vm_id:
                raise ValueError("Saved UTM VM identity differs from its registry")
            networks = config.get("Network")
            if not isinstance(networks, list) or any(not isinstance(n, dict) for n in networks):
                raise ValueError("Saved UTM VM has invalid NICs")
            addresses.update(_mac(network.get("MacAddress")) for network in networks)
    return addresses


def _check_mac_uniqueness(networks, exclude_vm_id=None):
    if not isinstance(networks, list) or not networks or any(not isinstance(n, dict) for n in networks):
        raise ValueError("UTM configuration has no NICs")
    addresses = [_mac(network.get("MacAddress")) for network in networks]
    if len(set(addresses)) != len(addresses) or set(addresses) & _registered_macs(exclude_vm_id):
        raise ValueError("UTM NIC MAC conflicts with another registered VM or NIC")


def _staging_base():
    base = Path.home() / ".cache" / "ansible-utm-host-only"
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    if base.resolve() != base:
        raise ValueError("Staging directory must not contain symlinks")
    metadata = base.stat()
    if metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) != 0o700:
        raise ValueError("Staging directory has unsafe ownership or mode")
    return base


def _staging_parent(staging, name, allow_absent=False):
    base = _staging_base()
    path = Path(staging)
    if (
        not path.is_absolute()
        or path.resolve() != path
        or path.parent.parent != base
        or not path.parent.name.startswith("vm-")
        or path.name != f"{name}.utm"
    ):
        raise ValueError("Staging path is outside the private transaction directory")
    try:
        metadata = path.parent.stat()
    except FileNotFoundError:
        if allow_absent:
            return None
        raise
    if metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) != 0o700:
        raise ValueError("Staging transaction directory has unsafe ownership or mode")
    return path.parent


def _replace_plist(path, config):
    metadata = path.stat()
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
            temporary = Path(file.name)
            os.fchmod(file.fileno(), stat.S_IMODE(metadata.st_mode))
            BRIDGES.copy_extended_attributes(path, temporary)
            plistlib.dump(config, file, fmt=plistlib.FMT_XML, sort_keys=False)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def _prepare(target, utmctl):
    if _command(utmctl, "status", target["template"]).strip() != "stopped":
        raise ValueError("UTM template must be stopped")
    base = _staging_base()
    parent = Path(tempfile.mkdtemp(prefix="vm-", dir=base))
    staging = parent / f"{target['name']}.utm"
    try:
        script = (
            'tell application "UTM"\n'
            f"  export virtual machine {BRIDGES.applescript_string(target['template'])} "
            f"to (POSIX file {BRIDGES.applescript_string(str(staging))})\n"
            "end tell"
        )
        _command("osascript", "-e", script)
        config_path = staging / "config.plist"
        with config_path.open("rb") as file:
            config = plistlib.load(file)
        original = config.get("Network")
        if (
            not isinstance(original, list)
            or not original
            or any(not isinstance(network, dict) for network in original)
            or not isinstance(config.get("Information"), dict)
        ):
            raise ValueError("UTM template configuration is invalid")
        vm_id = str(uuid.uuid4()).upper()
        config["Information"]["UUID"] = vm_id
        config["Information"]["Name"] = target["name"]
        networks = []
        used_macs = _registered_macs()
        used_macs.update(_mac(network.get("MacAddress")) for network in original)
        for index, role in enumerate(target["roles"]):
            template = original[index] if index < len(original) else original[0]
            if not isinstance(template, dict):
                raise ValueError("UTM template NIC is invalid")
            if "bridge" in role:
                network = BRIDGES.network_for_bridge(template, role["bridge"], set())
            else:
                IDENTITIES._uuid(role["host_only_uuid"])
                network = dict(template)
                network.pop("BridgeInterface", None)
                network.pop("SharedNetwork", None)
                network["Mode"] = "Host"
                network["HostNetUuid"] = role["host_only_uuid"]
                network["Hardware"] = network.get("Hardware", "virtio-net-pci")
                network["IsolateFromHost"] = False
                network["PortForward"] = []
            for _ in range(32):
                mac = BRIDGES.new_mac_address()
                if mac not in used_macs:
                    break
            else:
                raise ValueError("Could not generate distinct VM NIC MACs")
            network["MacAddress"] = mac
            used_macs.add(mac)
            networks.append(network)
        config["Network"] = networks
        _replace_plist(config_path, config)
        return {"vm_id": vm_id, "staging": str(staging)}
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, plistlib.InvalidFileException):
        shutil.rmtree(parent)
        raise


def _inspect(target, documents, utmctl):
    vm = _get_vm(utmctl, target["name"])
    if vm is None:
        raise ValueError("UTM VM is not registered")
    if vm["state"] == "stopped":
        CONFIG = _load("utm_host_config", "configure-utm-host-only.py")
        CONFIG._save_cached_configuration(target["name"])
    path = Path(documents) / f"{target['name']}.utm" / "config.plist"
    with path.open("rb") as file:
        config = plistlib.load(file)
    _check_mac_uniqueness(config["Network"], exclude_vm_id=vm["id"])
    cached = BRIDGES.utm_networks(target["name"])
    host_indices = {
        index: role["host_only_uuid"]
        for index, role in enumerate(target["roles"])
        if "host_only_uuid" in role
    }
    pairs = IDENTITIES.verify_host_only_identities(config, cached, host_indices)
    if len(config["Network"]) != len(target["roles"]):
        raise ValueError("UTM NIC count does not match the requested roles")
    for index, role in enumerate(target["roles"]):
        if "bridge" not in role:
            continue
        saved = config["Network"][index]
        cached_nic = cached[index]
        if (
            saved.get("Mode") != "Bridged"
            or "HostNetUuid" in saved
            or saved.get("BridgeInterface") != role["bridge"]
            or cached_nic.get("mode") != "bridged"
            or cached_nic.get("hostInterface") != role["bridge"]
            or cached_nic.get("hardware") != saved.get("Hardware")
            or cached_nic.get("address", "").lower() != saved.get("MacAddress", "").lower()
        ):
            raise ValueError("UTM Bridged NIC differs from its requested role")
    return [list(pair) for pair in sorted(pairs)]


def perform(request):
    action = request["action"]
    target = request["target"]
    utmctl = request["utmctl"]
    if action == "get":
        return _get_vm(utmctl, target["name"])
    if action == "prepare":
        return _prepare(target, utmctl)
    if action == "import":
        record = request["record"]
        _staging_parent(record["staging"], target["name"])
        with (Path(record["staging"]) / "config.plist").open("rb") as file:
            config = plistlib.load(file)
        if (
            config["Information"]["UUID"] != record["vm_id"]
            or config["Information"]["Name"] != target["name"]
        ):
            raise ValueError("Staged UTM identity does not match the ownership record")
        _check_mac_uniqueness(config["Network"])
        script = (
            'tell application "UTM"\n'
            f"  import new virtual machine from (POSIX file {BRIDGES.applescript_string(record['staging'])})\n"
            "end tell"
        )
        _command("osascript", "-e", script)
        return None
    if action == "inspect":
        return _inspect(target, request["documents"], utmctl)
    if action in ("start", "stop", "delete"):
        _command(utmctl, action, request["vm_id"])
        return None
    if action == "cleanup":
        parent = _staging_parent(
            request["record"]["staging"], target["name"], allow_absent=True
        )
        if parent is not None:
            shutil.rmtree(parent)
        return None
    raise ValueError("Unknown UTM worker action")


def main():
    try:
        request = json.load(sys.stdin)
        print(json.dumps(perform(request)))
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, plistlib.InvalidFileException) as error:
        print(f"UTM worker failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
