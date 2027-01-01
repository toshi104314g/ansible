#!/usr/bin/env python3
"""Perform UTM operations as the Collector user for a guarded transaction."""

import importlib.util
import json
import os
import plistlib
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
        if not isinstance(original, list) or not original or not isinstance(config.get("Information"), dict):
            raise ValueError("UTM template configuration is invalid")
        vm_id = str(uuid.uuid4()).upper()
        config["Information"]["UUID"] = vm_id
        config["Information"]["Name"] = target["name"]
        networks = []
        used_macs = set()
        for index, role in enumerate(target["roles"]):
            template = original[index] if index < len(original) else original[0]
            if not isinstance(template, dict):
                raise ValueError("UTM template NIC is invalid")
            if "bridge" in role:
                network = BRIDGES.network_for_bridge(template, role["bridge"], used_macs)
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
