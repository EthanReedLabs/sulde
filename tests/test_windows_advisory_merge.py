"""Portable routing checks; these do not certify the native Windows filesystem."""
from contextlib import contextmanager
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock


class WindowsAdvisoryMergeTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1]
        sys.path.insert(0, str(root / "scripts/kb"))
        spec = importlib.util.spec_from_file_location(
            "windows_merge_advice", root / "sulde/advisory/guardian.py")
        self.advice = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.advice)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.log = self.directory / "observations.jsonl"

    def windows_os(self):
        class WindowsOS:
            name = "nt"

            def __getattr__(self, name):
                return getattr(os, name)

        return mock.patch.object(self.advice, "os", WindowsOS())

    def test_windows_append_uses_pinned_open_and_preserves_prior_bytes(self):
        original = b'{"event":"old"}\n'
        self.log.write_bytes(original)
        opened = []

        @contextmanager
        def pinned(path, flags):
            opened.append(path)
            fd = os.open(path, flags, 0o600)
            try:
                yield fd
            finally:
                os.close(fd)

        with self.windows_os(), mock.patch.object(self.advice, "_regular_fd", pinned):
            self.advice._append_observation(self.directory, {"event": "new"})
        self.assertEqual(opened, [self.log])
        self.assertTrue(self.log.read_bytes().startswith(original))
        self.assertEqual(json.loads(self.log.read_bytes().splitlines()[1]), {"event": "new"})

    def test_windows_pinned_open_failure_never_falls_back_to_raw_path(self):
        with self.windows_os(), mock.patch.object(
                self.advice, "_regular_fd", side_effect=PermissionError("pinned open refused")):
            with self.assertRaisesRegex(PermissionError, "pinned open refused"):
                self.advice._append_observation(self.directory, {"event": "new"})
        self.assertFalse(self.log.exists())


if __name__ == "__main__":
    unittest.main()
