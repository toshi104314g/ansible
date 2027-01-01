#!/usr/bin/env python3
"""Run guarded UTM Host Only transactions using the deployed Bridge Manager."""

import datetime
import importlib.util
import json
import os
import plistlib
import pwd
import re
import stat
import subprocess
import sys
import time
from pathlib import Path


DIRECTORY = Path(__file__).resolve().parent
MANAGER_PATH = Path("/Library/HomelabBridgeManager/homelab-bridge-manager.py")


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


TRANSACTION = _load("utm_host_transaction", DIRECTORY / "utm-host-only-transaction.py")
JOURNAL = _load("utm_host_journal", DIRECTORY / "utm-ownership-journal.py")
INVENTORY = _load("utm_host_inventory", DIRECTORY / "utm-inventory-reader.py")


def _load_manager():
    if os.geteuid() != 0:
        raise PermissionError("Host Only transactions require root")
    for path in (MANAGER_PATH, *MANAGER_PATH.parents):
        metadata = path.lstat()
        if stat.S_ISLNK(metadata.st_mode) or metadata.st_uid != 0 or metadata.st_mode & 0o022:
            raise PermissionError("Bridge Manager path is not root controlled")
    metadata = MANAGER_PATH.stat()
    if not stat.S_ISREG(metadata.st_mode) or stat.S_IMODE(metadata.st_mode) != 0o644 or metadata.st_gid != 0:
        raise PermissionError("Bridge Manager script has unsafe ownership or mode")
    return _load("deployed_bridge_manager", MANAGER_PATH)


class ProductionDriver:
    def __init__(self, manager, documents, utmctl):
        self.manager = manager
        self.documents = Path(documents)
        self.utmctl = utmctl
        self.policy_path = manager.INVENTORY_POLICY_PATH
        self.root_uid = 0
        self.root_gid = 0
        self.required_uuids = set()
        self.policy = None
        self.user = None
        self.store = None
        self.target = None

    def _worker(self, action, **values):
        request = {
            "action": action,
            "target": self.target,
            "documents": str(self.documents),
            "utmctl": self.utmctl,
            **values,
        }

        def drop_privileges():
            os.initgroups(self.user.pw_name, self.user.pw_gid)
            os.setgid(self.user.pw_gid)
            os.setuid(self.user.pw_uid)

        environment = {
            "HOME": self.user.pw_dir,
            "USER": self.user.pw_name,
            "LOGNAME": self.user.pw_name,
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        }
        process = subprocess.run(
            ["/usr/bin/python3", "-I", str(DIRECTORY / "utm-host-only-worker.py")],
            input=json.dumps(request),
            capture_output=True,
            text=True,
            env=environment,
            preexec_fn=drop_privileges,
        )
        if process.returncode:
            detail = " ".join(process.stderr.strip().split())[:1000]
            raise RuntimeError(f"UTM worker failed during {action}: {detail}")
        return json.loads(process.stdout)

    def _collector_roots(self):
        path = Path(self.user.pw_dir) / "Library/LaunchAgents/com.toshi104314g.homelab-bridge-manager.inventory.plist"
        metadata = path.lstat()
        if (
            stat.S_ISLNK(metadata.st_mode)
            or not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != self.user.pw_uid
            or metadata.st_mode & 0o022
        ):
            raise PermissionError("Collector LaunchAgent has unsafe ownership or mode")
        with path.open("rb") as file:
            agent = plistlib.load(file)
        if agent.get("Label") != "com.toshi104314g.homelab-bridge-manager.inventory":
            raise ValueError("Collector LaunchAgent label is invalid")
        if agent.get("Program", "/usr/bin/python3") != "/usr/bin/python3":
            raise ValueError("Collector LaunchAgent program is invalid")
        arguments = agent.get("ProgramArguments")
        if not isinstance(arguments, list) or not all(isinstance(item, str) for item in arguments):
            raise ValueError("Collector LaunchAgent arguments are invalid")
        job = subprocess.run(
            ["/bin/launchctl", "print", f"gui/{self.user.pw_uid}/{agent['Label']}"],
            check=True, capture_output=True, text=True,
        ).stdout
        program = re.search(r"^\s*program = (.+)$", job, re.MULTILINE)
        if program is None or program.group(1).strip() != "/usr/bin/python3":
            raise ValueError("Loaded Collector program is invalid")
        match = re.search(r"^\s*arguments = \{\n(.*?)^\s*\}", job, re.MULTILINE | re.DOTALL)
        if match is None or [line.strip() for line in match.group(1).splitlines()] != arguments:
            raise ValueError("Loaded Collector arguments differ from the LaunchAgent")
        collector = str(self.manager.HOMELAB_MANAGER_DIRECTORY / "utm-inventory-collector.py")
        if len(arguments) < 7 or arguments[:3] != ["/usr/bin/python3", "-I", collector]:
            raise ValueError("Collector LaunchAgent must use the installed Collector")
        self.manager.validate_root_controlled_file(Path(collector), "collector script")
        roots = []
        output = None
        index = 3
        while index < len(arguments):
            if index + 1 >= len(arguments):
                raise ValueError("Collector LaunchAgent arguments are incomplete")
            option, value = arguments[index:index + 2]
            if option == "--vm-dir":
                root = Path(value)
                if not root.is_absolute():
                    raise ValueError("Collector roots must be absolute")
                roots.append(root.resolve())
            elif option == "--output" and output is None:
                output = value
            else:
                raise ValueError("Collector LaunchAgent contains unexpected arguments")
            index += 2
        if not roots or output != str(self.manager.INVENTORY_PATH):
            raise ValueError("Collector roots or output do not match the deployed Policy")
        return roots

    def preflight(self, target):
        if not isinstance(target, dict) or set(target) != {"name", "template", "roles"}:
            raise ValueError("Host Only target has an invalid shape")
        for key in ("name", "template"):
            if not isinstance(target[key], str) or not JOURNAL.NAME.fullmatch(target[key]):
                raise ValueError("UTM VM or template name is invalid")
        if target["name"] == target["template"]:
            raise ValueError("A UTM template cannot be the clone target")
        if not isinstance(target["roles"], list) or not target["roles"]:
            raise ValueError("At least one NIC role is required")
        has_host = False
        for role in target["roles"]:
            if not isinstance(role, dict) or set(role) not in ({"bridge"}, {"host_only_uuid"}):
                raise ValueError("A NIC role has an invalid shape")
            if "host_only_uuid" in role:
                TRANSACTION.RECONCILE._validate_uuid(role["host_only_uuid"])
                has_host = True
            elif not isinstance(role["bridge"], str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", role["bridge"]):
                raise ValueError("A Bridged NIC has an invalid host interface")
        if not has_host:
            raise ValueError("At least one Host Only NIC is required")
        if not self.documents.is_absolute() or self.documents.resolve() != self.documents or not self.documents.is_dir():
            raise ValueError("UTM Documents directory must be an existing non-symlink path")
        self.policy, configs = self.manager.load_auto_apply_inputs()
        self.required_uuids = {config.host_net_uuid for config in configs}
        self.user = pwd.getpwuid(self.policy.collector_uid)
        default_documents = (
            Path(self.user.pw_dir)
            / "Library/Containers/com.utmapp.UTM/Data/Documents"
        ).resolve()
        if self.documents != default_documents:
            raise ValueError("UTM Documents directory does not match the Collector user's UTM")
        self.target = target
        roots = self._collector_roots()
        if self.documents not in roots:
            raise ValueError("Collector does not scan the UTM Documents directory")
        self.collector_roots = roots
        stage = (Path(self.user.pw_dir) / ".cache/ansible-utm-host-only").resolve()
        if any(stage == root or root in stage.parents or stage in root.parents for root in roots):
            raise ValueError("UTM staging directory overlaps a Collector root")
        state = self.manager.EXECUTOR_STATE_DIRECTORY
        metadata = state.lstat()
        if (
            stat.S_ISLNK(metadata.st_mode)
            or not stat.S_ISDIR(metadata.st_mode)
            or metadata.st_uid != 0
            or metadata.st_gid != 0
            or stat.S_IMODE(metadata.st_mode) != 0o700
        ):
            raise PermissionError("Bridge Manager state directory is unsafe")
        directory = state / "ansible-utm-journal"
        directory.mkdir(mode=0o700, exist_ok=True)
        self.store = JOURNAL.JournalStore(directory, 0, 0)

    def read_journal(self, name):
        return self.store.read(name)

    def write_journal(self, record, transaction):
        self.store.write(record, transaction)

    def remove_journal(self, name, transaction):
        self.store.remove(name, transaction)

    def collect_fresh(self):
        if self._collector_roots() != self.collector_roots:
            raise ValueError("Collector roots changed during the transaction")
        minimum = datetime.datetime.now(datetime.timezone.utc)
        observed = INVENTORY.wait_fresh_inventory(
            self.manager.INVENTORY_PATH, self.policy.collector_uid, minimum,
            self.policy.maximum_age_seconds, 60,
        )
        verified = self.manager.read_inventory(self.policy)
        if observed != verified:
            raise ValueError("Collector inventory changed while being verified")
        return observed

    def get_vm(self, name):
        return self._worker("get")

    def prepare_clone(self, target):
        return self._worker("prepare")

    def import_prepared(self, record):
        self._worker("import", record=record)

    def configure_clone(self, target, fresh_clone=False):
        return self.inspect_clone(target)

    def inspect_clone(self, target):
        return {tuple(pair) for pair in self._worker("inspect")}

    def start_vm(self, vm_id):
        self._worker("start", vm_id=vm_id)

    def wait_started(self, vm_id):
        self._wait_state(vm_id, "started")

    def stop_vm(self, vm_id):
        self._worker("stop", vm_id=vm_id)
        self._wait_state(vm_id, "stopped")

    def _wait_state(self, vm_id, state):
        deadline = time.monotonic() + 150
        while time.monotonic() < deadline:
            vm = self.get_vm(self.target["name"])
            if vm is None or vm["id"] != vm_id:
                raise ValueError("UTM VM identity changed while waiting")
            if vm["state"] == state:
                return
            time.sleep(5)
        raise TimeoutError("UTM VM did not reach the requested state")

    def delete_vm(self, vm_id):
        self._worker("delete", vm_id=vm_id)

    def cleanup_staging(self, record):
        self._worker("cleanup", record=record)


def main():
    manager = _load_manager()
    try:
        request = json.load(sys.stdin)
        if not isinstance(request, dict) or set(request) != {"action", "target", "documents", "utmctl"}:
            raise ValueError("Host Only transaction request is invalid")
        driver = ProductionDriver(manager, request["documents"], request["utmctl"])
        if request["action"] == "create":
            changed = TRANSACTION.register(driver, request["target"])
        elif request["action"] == "delete":
            changed = TRANSACTION.remove(driver, request["target"])
        else:
            raise ValueError("Host Only transaction action is invalid")
        print(json.dumps({"changed": changed}))
        return 0
    except (
        OSError, ValueError, RuntimeError, TypeError, KeyError,
        subprocess.SubprocessError, plistlib.InvalidFileException,
        manager.InventoryWait, manager.InventoryBlocked, manager.ExecutorStateError,
        manager.LockUnavailable,
    ) as error:
        message = re.sub(
            r"\b(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}\b"
            r"|\b[0-9A-Fa-f]{8}-(?:[0-9A-Fa-f]{4}-){3}[0-9A-Fa-f]{12}\b"
            r"|\b(?:[0-9]{1,3}\.){3}[0-9]{1,3}\b",
            "[redacted]",
            str(error),
        )
        print(f"Host Only transaction failed: {type(error).__name__}: {message}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
