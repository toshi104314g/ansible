#!/usr/bin/env python3
"""Verify selected Host Only identities from a UTM-saved configuration."""

import re
import uuid


MAC_PATTERN = re.compile(r"^[0-9a-f]{2}(?::[0-9a-f]{2}){5}$")


def _uuid(value, require_canonical=True):
    if not isinstance(value, str):
        raise ValueError("Host Only UUID must be a string")
    try:
        normalized = str(uuid.UUID(value)).upper()
    except ValueError as error:
        raise ValueError("Invalid Host Only UUID") from error
    if require_canonical and value != normalized:
        raise ValueError("Host Only UUID must be canonical uppercase")
    return normalized


def _mac(value):
    if not isinstance(value, str) or not MAC_PATTERN.fullmatch(value.lower()):
        raise ValueError("Invalid Host Only MAC")
    return value.lower()


def verify_host_only_identities(config, cached_networks, expected_networks):
    """Return verified UUID/MAC pairs for NIC indices selected by the caller.

    The caller must force UTM itself to save its current configuration before
    reading config. Merely editing config.plist does not update UTM's cache.
    """
    if not isinstance(config, dict):
        raise ValueError("UTM configuration must be a dictionary")
    networks = config.get("Network")
    if not isinstance(networks, list) or not isinstance(cached_networks, list):
        raise ValueError("UTM network configurations must be lists")
    if len(networks) != len(cached_networks):
        raise ValueError("UTM saved and cached NIC counts differ")
    if not isinstance(expected_networks, dict) or not expected_networks:
        raise ValueError("At least one Host Only NIC must be selected")

    pairs = set()
    macs = set()
    for index, expected_uuid in expected_networks.items():
        if (
            isinstance(index, bool)
            or not isinstance(index, int)
            or not 0 <= index < len(networks)
        ):
            raise ValueError("Host Only NIC index is invalid")
        expected_uuid = _uuid(expected_uuid)
        saved = networks[index]
        cached = cached_networks[index]
        if not isinstance(saved, dict) or not isinstance(cached, dict):
            raise ValueError("UTM NIC configuration must be a dictionary")
        if saved.get("Mode") != "Host" or cached.get("mode") != "host":
            raise ValueError("Selected NIC is not Host Only in both configurations")
        if _uuid(saved.get("HostNetUuid"), require_canonical=False) != expected_uuid:
            raise ValueError("Saved Host Only UUID does not match the selected network")
        mac = _mac(saved.get("MacAddress"))
        if _mac(cached.get("address")) != mac:
            raise ValueError("UTM saved and cached NIC MACs differ")
        if not saved.get("Hardware") or saved["Hardware"] != cached.get("hardware"):
            raise ValueError("UTM saved and cached NIC hardware differs")
        if mac in macs:
            raise ValueError("Selected Host Only NICs have duplicate MACs")
        macs.add(mac)
        pairs.add((expected_uuid, mac))
    return pairs
