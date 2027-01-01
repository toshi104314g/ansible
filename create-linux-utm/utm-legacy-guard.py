#!/usr/bin/env python3
"""Prevent legacy UTM operations from modifying transaction-owned VMs."""

import argparse
import importlib.util
import os
import pwd
import stat
import subprocess
import sys
import uuid
from contextlib import nullcontext
from pathlib import Path


DIRECTORY = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("utm_host_driver", DIRECTORY / "utm-host-only-driver.py")
DRIVER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(DRIVER)


def _records(manager):
    state = manager.EXECUTOR_STATE_DIRECTORY
    metadata = state.lstat()
    if (
        stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != 0 or metadata.st_gid != 0
        or stat.S_IMODE(metadata.st_mode) != 0o700
    ):
        raise PermissionError("Bridge Manager state directory is unsafe")
    directory = state / "ansible-utm-journal"
    try:
        directory.lstat()
    except FileNotFoundError:
        return []
    return DRIVER.JOURNAL.JournalStore(directory, 0, 0).records()


def _vm_id(utmctl, name, environment, drop_privileges):
    result = subprocess.run(
        [utmctl, "list"], check=True, capture_output=True, text=True,
        env=environment, preexec_fn=drop_privileges,
    )
    rows = [line.split(None, 2) for line in result.stdout.splitlines()[1:]]
    matches = [row for row in rows if len(row) == 3 and row[2] == name]
    if len(matches) > 1:
        raise ValueError("Multiple UTM VMs have the requested name")
    return str(uuid.UUID(matches[0][0])).upper() if matches else None


def guard_and_run(manager, name, get_vm_id, run):
    lock = manager.exclusive_apply_lock(wait=True) if manager else nullcontext()
    with lock:
        records = _records(manager) if manager else []
        if records:
            vm_id = get_vm_id()
            if any(record["name"] == name or record["vm_id"] == vm_id for record in records):
                raise ValueError("VM is owned by a Host Only transaction; use the enabled path")
        return run()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", required=True)
    parser.add_argument("--uid", required=True, type=int)
    parser.add_argument("--utmctl", required=True)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    try:
        if os.geteuid() != 0 or args.uid <= 0:
            raise PermissionError("Legacy ownership checks require root and a non-root UTM user")
        user = pwd.getpwuid(args.uid)
        environment = {
            "HOME": user.pw_dir, "USER": user.pw_name, "LOGNAME": user.pw_name,
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        }

        def drop_privileges():
            os.initgroups(user.pw_name, user.pw_gid)
            os.setgid(user.pw_gid)
            os.setuid(user.pw_uid)

        command = args.command
        if command[:1] == ["--"]:
            command = command[1:]
        try:
            DRIVER.MANAGER_PATH.parent.lstat()
        except FileNotFoundError:
            manager = None
        else:
            manager = DRIVER._load_manager()
        return guard_and_run(
            manager, args.name,
            lambda: _vm_id(args.utmctl, args.name, environment, drop_privileges),
            lambda: subprocess.run(command, env=environment, preexec_fn=drop_privileges).returncode
            if command else 0,
        )
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(f"Legacy UTM ownership guard failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
