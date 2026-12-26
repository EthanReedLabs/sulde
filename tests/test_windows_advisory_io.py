"""Real Windows advisory I/O; no authority or business operation is issued."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock


@unittest.skipUnless(os.name == "nt", "native Windows advisory filesystem")
class WindowsAdvisoryIOTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1]
        spec = importlib.util.spec_from_file_location(
            "windows_advisory_io_test", root / "scripts/kb/guardian_advisory.py"
        )
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()

    def test_utf8_bytes_and_append_are_exact_without_posix_flags(self):
        path = self.home / "advice.jsonl"
        self.module.write_regular_text(path, "中文\noriginal\r\n")
        self.module.write_regular_text(path, "tail\n", append=True)
        expected = "中文\noriginal\r\ntail\n"
        self.assertEqual(path.read_bytes(), expected.encode("utf-8"))
        self.assertEqual(self.module.read_regular_text(path), expected)
        self.module.write_regular_text(path, "replacement\n")
        self.assertEqual(path.read_bytes(), b"replacement\n")

    def test_device_leaf_is_rejected_without_opening_it(self):
        with self.assertRaises(PermissionError):
            self.module.write_regular_text(self.home / "NUL", "not a device write")

    def test_independent_append_handles_do_not_overwrite_prior_records(self):
        path = self.home / "append.jsonl"
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        with self.module._regular_fd(path, flags) as first, self.module._regular_fd(path, flags) as second:
            os.write(first, b"first\n")
            os.write(second, b"second\n")
            # Even an explicit seek may not turn append authority into an
            # in-place overwrite. This is kernel append, not one initial seek.
            os.lseek(first, 0, os.SEEK_SET)
            os.write(first, b"third\n")
        self.assertEqual(path.read_bytes(), b"first\nsecond\nthird\n")

    def test_symlink_read_and_write_leave_target_unchanged(self):
        target, alias = self.home / "target", self.home / "alias"
        target.write_bytes(b"unchanged")
        try:
            alias.symlink_to(target)
        except OSError as error:
            if getattr(error, "winerror", None) == 1314:
                self.skipTest("host does not permit a disposable symlink fixture")
            raise
        with self.assertRaises(PermissionError):
            self.module.read_regular_text(alias)
        with self.assertRaises(PermissionError):
            self.module.write_regular_text(alias, "must not truncate")
        self.assertEqual(target.read_bytes(), b"unchanged")

    def test_observation_failure_is_not_raised_or_replayed(self):
        with mock.patch("sulde.advisory.guardian._regular_fd", side_effect=OSError("fixture failure")), \
                contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.module.observe({}, "UnregisteredFixtureEvent", home=self.home)
        self.assertIn("action_not_retried", stderr.getvalue())
        self.assertFalse((self.home / "advisory/observations.jsonl").exists())
