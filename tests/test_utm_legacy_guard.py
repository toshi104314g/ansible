import importlib.util
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "create-linux-utm/utm-legacy-guard.py"
SPEC = importlib.util.spec_from_file_location("utm_legacy_guard", SCRIPT)
GUARD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(GUARD)
UUID = "12345678-1234-1234-1234-123456789ABC"


class Manager:
    def __init__(self):
        self.lock = threading.Lock()

    @contextmanager
    def exclusive_apply_lock(self, wait=False):
        if not wait:
            raise ValueError("the ownership check must wait for the lock")
        with self.lock:
            yield


class LegacyGuardTests(unittest.TestCase):
    def setUp(self):
        self.manager = Manager()
        self.records = [{"name": "owned", "vm_id": UUID}]

    def test_refuses_owned_name_and_renamed_vm_uuid_without_running_action(self):
        for name, vm_id in (("owned", None), ("renamed", UUID)):
            ran = []
            with self.subTest(name=name), patch.object(GUARD, "_records", return_value=self.records):
                with self.assertRaisesRegex(ValueError, "owned"):
                    GUARD.guard_and_run(self.manager, name, lambda: vm_id, lambda: ran.append(True))
            self.assertEqual(ran, [])

    def test_unowned_action_runs_and_preserves_return_code(self):
        with patch.object(GUARD, "_records", return_value=self.records):
            self.assertEqual(GUARD.guard_and_run(self.manager, "other", lambda: None, lambda: 7), 7)

    def test_guard_rechecks_journal_under_shared_lock_before_action(self):
        entered = threading.Event()
        result = []

        def guarded():
            entered.set()
            try:
                GUARD.guard_and_run(self.manager, "owned", lambda: None, lambda: result.append("ran"))
            except ValueError:
                result.append("refused")

        with patch.object(GUARD, "_records", side_effect=lambda manager: self.records):
            with self.manager.lock:
                thread = threading.Thread(target=guarded)
                thread.start()
                self.assertTrue(entered.wait(2))
                self.assertEqual(result, [])
            thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result, ["refused"])

    def test_command_wrapper_refuses_owned_vm_before_running_mutation(self):
        argv = [
            "utm-legacy-guard.py", "--name", "renamed", "--uid", "501",
            "--utmctl", "utmctl", "--", "utmctl", "delete", "renamed",
        ]
        user = SimpleNamespace(pw_dir="/isolated", pw_name="synthetic", pw_gid=501, pw_uid=501)
        listing = SimpleNamespace(stdout=f"UUID State Name\n{UUID} stopped renamed\n", returncode=0)
        with patch("sys.argv", argv), \
             patch.object(GUARD.os, "geteuid", return_value=0), \
             patch.object(GUARD.pwd, "getpwuid", return_value=user), \
             patch.object(GUARD.DRIVER, "MANAGER_PATH", SimpleNamespace(parent=SimpleNamespace(lstat=lambda: None))), \
             patch.object(GUARD.DRIVER, "_load_manager", return_value=self.manager), \
             patch.object(GUARD, "_records", return_value=self.records), \
             patch.object(GUARD.subprocess, "run", return_value=listing) as run, \
             patch("sys.stderr"):
            self.assertEqual(GUARD.main(), 1)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0], ["utmctl", "list"])

    def test_command_wrapper_runs_unowned_mutation_under_lock(self):
        argv = [
            "utm-legacy-guard.py", "--name", "other", "--uid", "501",
            "--utmctl", "utmctl", "--", "utmctl", "clone", "template", "--name", "other",
        ]
        user = SimpleNamespace(pw_dir="/isolated", pw_name="synthetic", pw_gid=501, pw_uid=501)
        listing = SimpleNamespace(stdout="UUID State Name\n", returncode=0)
        result = SimpleNamespace(returncode=0)
        with patch("sys.argv", argv), \
             patch.object(GUARD.os, "geteuid", return_value=0), \
             patch.object(GUARD.pwd, "getpwuid", return_value=user), \
             patch.object(GUARD.DRIVER, "MANAGER_PATH", SimpleNamespace(parent=SimpleNamespace(lstat=lambda: None))), \
             patch.object(GUARD.DRIVER, "_load_manager", return_value=self.manager), \
             patch.object(GUARD, "_records", return_value=self.records), \
             patch.object(GUARD.subprocess, "run", side_effect=[listing, result]) as run:
            self.assertEqual(GUARD.main(), 0)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args.args[0], ["utmctl", "clone", "template", "--name", "other"])


if __name__ == "__main__":
    unittest.main()
