import importlib.util
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace


SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "create-linux-utm"
    / "utm-transaction-lock.py"
)
SPEC = importlib.util.spec_from_file_location("utm_transaction_lock", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class FakeManager:
    def __init__(self):
        self.lock = threading.Lock()
        self.authorization = None
        self.state = "READY"
        self.guard = None

    @contextmanager
    def exclusive_apply_lock(self, wait=False):
        if not wait:
            raise AssertionError("Transaction must wait for the shared lock")
        with self.lock:
            yield

    def read_auto_apply_authorization(self):
        return self.authorization

    def read_executor_state(self):
        return SimpleNamespace(status=self.state)

    def read_transaction_guard(self):
        return self.guard


class UTMTransactionLockTests(unittest.TestCase):
    def test_refuses_authorization_inhibition_or_guard_before_work(self):
        for field, value in (
            ("authorization", object()),
            ("state", "IN_PROGRESS"),
            ("state", "INHIBITED"),
            ("guard", object()),
        ):
            manager = FakeManager()
            setattr(manager, field, value)
            entered = False
            with self.subTest(field=field, value=value), self.assertRaises(RuntimeError):
                with MODULE.locked_manual_transaction(manager):
                    entered = True
            self.assertFalse(entered)

    def test_read_failure_propagates_before_work(self):
        manager = FakeManager()
        def fail():
            raise PermissionError("synthetic read failure")

        manager.read_auto_apply_authorization = fail
        with self.assertRaises(PermissionError):
            with MODULE.locked_manual_transaction(manager):
                self.fail("must not start work when authorization is unknown")

    def test_transaction_rechecks_state_and_expires_after_unlock(self):
        manager = FakeManager()
        with MODULE.locked_manual_transaction(manager) as transaction:
            transaction.require_active()
            manager.authorization = object()
            with self.assertRaises(RuntimeError):
                transaction.require_active()
        with self.assertRaises(RuntimeError):
            transaction.require_active()

    def test_concurrent_transactions_are_serialized(self):
        manager = FakeManager()
        first_entered = threading.Event()
        release_first = threading.Event()
        second_entered = threading.Event()
        errors = []

        def first():
            try:
                with MODULE.locked_manual_transaction(manager):
                    first_entered.set()
                    if not release_first.wait(2):
                        raise TimeoutError("test release was not signalled")
            except Exception as error:
                errors.append(error)

        def second():
            try:
                with MODULE.locked_manual_transaction(manager):
                    second_entered.set()
            except Exception as error:
                errors.append(error)

        a = threading.Thread(target=first)
        b = threading.Thread(target=second)
        a.start()
        try:
            self.assertTrue(first_entered.wait(2))
            b.start()
            self.assertFalse(second_entered.wait(0.1))
        finally:
            release_first.set()
            a.join(2)
            if b.ident is not None:
                b.join(2)
        self.assertFalse(a.is_alive())
        self.assertFalse(b.is_alive())
        self.assertTrue(second_entered.is_set())
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
