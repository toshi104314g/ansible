#!/usr/bin/env python3
"""Persist private VM ownership records for interrupted registration recovery."""

import hashlib
import importlib.util
import json
import os
import re
import stat
import tempfile
import uuid
from pathlib import Path


SPEC = importlib.util.spec_from_file_location(
    "utm_policy_reconciliation",
    Path(__file__).resolve().with_name("reconcile-utm-policy.py"),
)
RECONCILE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(RECONCILE)
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
MAX_BYTES = 16 * 1024


def _validate_record(record):
    if not isinstance(record, dict) or set(record) != {
        "name", "template", "roles", "vm_id", "pairs", "staging"
    }:
        raise ValueError("VM ownership record has an invalid shape")
    for key in ("name", "template"):
        if not isinstance(record[key], str) or not NAME.fullmatch(record[key]):
            raise ValueError("VM ownership record has an invalid name")
    if not isinstance(record["vm_id"], str):
        raise ValueError("VM ownership record has an invalid VM UUID")
    try:
        vm_id = str(uuid.UUID(record["vm_id"])).upper()
    except ValueError as error:
        raise ValueError("VM ownership record has an invalid VM UUID") from error
    if vm_id != record["vm_id"]:
        raise ValueError("VM UUID must be canonical uppercase")
    if not isinstance(record["staging"], str) or not os.path.isabs(record["staging"]):
        raise ValueError("VM ownership record has an invalid staging path")
    roles = record["roles"]
    if not isinstance(roles, list) or not roles:
        raise ValueError("VM ownership record has no NIC roles")
    host_uuids = []
    for role in roles:
        if not isinstance(role, dict) or set(role) not in ({"host_only_uuid"}, {"bridge"}):
            raise ValueError("VM ownership record has an invalid NIC role")
        if "host_only_uuid" in role:
            RECONCILE._validate_uuid(role["host_only_uuid"])
            host_uuids.append(role["host_only_uuid"])
        elif not isinstance(role["bridge"], str) or not role["bridge"]:
            raise ValueError("VM ownership record has an invalid bridge")
    if not host_uuids:
        raise ValueError("VM ownership record has no Host Only NIC")
    if record["pairs"] is not None:
        if not isinstance(record["pairs"], list):
            raise ValueError("VM ownership record has invalid NIC identities")
        pairs = record["pairs"]
        if any(
            not isinstance(pair, list)
            or len(pair) != 2
            or any(not isinstance(value, str) for value in pair)
            for pair in pairs
        ):
            raise ValueError("VM ownership record has invalid NIC identities")
        values = {tuple(pair) for pair in pairs}
        if len(values) != len(pairs):
            raise ValueError("VM ownership record has duplicate NIC identities")
        RECONCILE._validate_owned_pairs(values)
        if sorted(network_uuid for network_uuid, _ in values) != sorted(host_uuids):
            raise ValueError("VM ownership identities do not match its Host Only NICs")


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("VM ownership record has duplicate JSON keys")
        result[key] = value
    return result


class JournalStore:
    def __init__(self, directory, owner_uid, owner_gid):
        self.directory = Path(directory)
        self.owner_uid = owner_uid
        self.owner_gid = owner_gid
        if not self.directory.is_absolute() or self.directory.resolve() != self.directory:
            raise ValueError("Journal directory must be absolute and contain no symlinks")
        metadata = self.directory.stat()
        if (
            not stat.S_ISDIR(metadata.st_mode)
            or metadata.st_uid != owner_uid
            or metadata.st_gid != owner_gid
            or stat.S_IMODE(metadata.st_mode) != 0o700
        ):
            raise ValueError("Journal directory has unsafe ownership or mode")

    def _path(self, name):
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise ValueError("Invalid VM name")
        digest = hashlib.sha256(name.encode()).hexdigest()
        return self.directory / f"{digest}.json"

    def read(self, name):
        record = self._read_path(self._path(name))
        if record is not None and record["name"] != name:
            raise ValueError("VM ownership record does not match the requested name")
        return record

    def _read_path(self, path):
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return None
        try:
            metadata = os.fstat(descriptor)
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != self.owner_uid
                or metadata.st_gid != self.owner_gid
                or stat.S_IMODE(metadata.st_mode) != 0o600
                or metadata.st_nlink != 1
            ):
                raise ValueError("VM ownership record has unsafe ownership or mode")
            with os.fdopen(descriptor, "rb", closefd=False) as file:
                raw = file.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise ValueError("VM ownership record is too large")
        finally:
            os.close(descriptor)
        record = json.loads(raw, object_pairs_hook=_unique_pairs)
        _validate_record(record)
        if self._path(record["name"]) != path:
            raise ValueError("VM ownership record filename does not match its identity")
        return record

    def records(self):
        records = []
        for path in self.directory.iterdir():
            if not re.fullmatch(r"[0-9a-f]{64}\.json", path.name):
                raise ValueError("Journal directory contains an unexpected entry")
            record = self._read_path(path)
            if record is None:
                raise ValueError("VM ownership record disappeared during inspection")
            records.append(record)
        return records

    def write(self, record, transaction):
        transaction.require_active()
        _validate_record(record)
        path = self._path(record["name"])
        existing = self.read(record["name"])
        if existing is not None:
            for key in ("name", "template", "roles", "vm_id", "staging"):
                if record[key] != existing[key]:
                    raise ValueError("VM ownership identity cannot be replaced")
            if existing["pairs"] is not None and record["pairs"] != existing["pairs"]:
                raise ValueError("Recorded VM NIC identities cannot be replaced")
        if existing == record:
            return False
        encoded = (json.dumps(record, sort_keys=True) + "\n").encode()
        if len(encoded) > MAX_BYTES:
            raise ValueError("VM ownership record is too large")
        temporary = None
        committed = False
        try:
            descriptor, temporary = tempfile.mkstemp(prefix=".utm-journal-", dir=self.directory)
            with os.fdopen(descriptor, "wb") as file:
                os.fchmod(file.fileno(), 0o600)
                os.fchown(file.fileno(), self.owner_uid, self.owner_gid)
                file.write(encoded)
                file.flush()
                os.fsync(file.fileno())
            transaction.require_active()
            os.replace(temporary, path)
            temporary = None
            committed = True
            self._sync()
            if self.read(record["name"]) != record:
                raise RuntimeError("VM ownership record could not be verified")
        except (OSError, ValueError, RuntimeError) as error:
            if committed:
                raise RuntimeError("VM ownership record was replaced but verification failed") from error
            raise
        finally:
            if temporary is not None:
                os.unlink(temporary)
        return True

    def remove(self, name, transaction):
        transaction.require_active()
        if self.read(name) is None:
            raise ValueError("VM ownership record is missing")
        os.unlink(self._path(name))
        try:
            self._sync()
        except OSError as error:
            raise RuntimeError("VM ownership record was removed but sync failed") from error

    def _sync(self):
        descriptor = os.open(self.directory, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
