#!/usr/bin/env python3
"""Guard a provisioning transaction with the Bridge Manager's apply lock."""

from contextlib import contextmanager


def require_manual_safe_state(manager):
    if manager.read_auto_apply_authorization() is not None:
        raise RuntimeError("Automatic Apply authorization is present")
    state = manager.read_executor_state()
    if state.status != "READY":
        raise RuntimeError("Bridge Manager Executor is not READY")
    if manager.read_transaction_guard() is not None:
        raise RuntimeError("Bridge Manager transaction guard is present")


class ManualTransaction:
    def __init__(self, manager):
        self._manager = manager
        self._active = True

    def require_active(self):
        if not self._active:
            raise RuntimeError("Bridge Manager transaction lock is not held")
        require_manual_safe_state(self._manager)


@contextmanager
def locked_manual_transaction(manager):
    """Keep the manager lock held from preflight through VM and Policy changes."""
    with manager.exclusive_apply_lock(wait=True):
        require_manual_safe_state(manager)
        transaction = ManualTransaction(manager)
        try:
            yield transaction
        finally:
            transaction._active = False
