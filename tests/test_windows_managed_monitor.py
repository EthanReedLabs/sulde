"""Native event-journal failures stay observational, not process vetoes."""
from __future__ import annotations

import os
import unittest

from tests import test_global_advisory as fixtures


@unittest.skipUnless(os.name == "nt", "Windows native managed monitor")
class WindowsManagedMonitorTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.GlobalAdvisoryTests("runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def assert_completed(self):
        completed, interrupts, result = self.fixture.run_monitor()
        self.assertTrue(completed)
        self.assertEqual(interrupts, [])
        self.assertEqual(result[0], 0)

    def test_native_event_journal_preserves_exact_jsonl_bytes(self):
        self.assert_completed()
        self.assertEqual((self.fixture.root / "events").read_bytes(), b'{"type":"status"}\n')

    def test_untrusted_journal_acl_is_not_repaired_or_used_to_veto(self):
        from tests.windows_acl_fixture import set_dacl
        import windows_secure_store as store
        path = self.fixture.root / "events"
        original = b"existing observation\n"
        path.write_bytes(original)
        set_dacl(path, f'D:P(A;;FA;;;{store.current_sid()})(A;;FR;;;WD)')
        for _ in range(2):
            self.assert_completed()
            self.assertEqual(path.read_bytes(), original)

    def test_symlink_journal_is_not_followed_or_used_to_veto(self):
        target = self.fixture.root / "target"
        original = b"must not truncate target\n"
        target.write_bytes(original)
        (self.fixture.root / "events").symlink_to(target)
        self.assert_completed()
        self.assertEqual(target.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
