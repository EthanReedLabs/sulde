"""Unit tests for sulde.hygiene.test_integrity (P-01 test integrity & assertion weakening)."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from sulde.hygiene import HygieneConfig
from sulde.hygiene.test_integrity import inspect_test_diff, inspect_test_file, scan_test_integrity


class TestIntegrityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def _write(self, rel: str, content: str) -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def test_detects_empty_mock_theater_weak_only_and_allows_helpers(self) -> None:
        code = (
            "from unittest import TestCase, mock\n\n"
            "def _check_result(res):\n"
            "    assert res == 'ok'\n\n"
            "class SampleTests(TestCase):\n"
            "    def test_empty(self):\n"
            "        x = 1 + 1\n\n"
            "    def test_mock_only(self):\n"
            "        m = mock.Mock()\n"
            "        m()\n"
            "        m.assert_called_once()\n\n"
            "    def test_weak_only(self):\n"
            "        res = {'a': 1}\n"
            "        self.assertIsNotNone(res)\n\n"
            "    def test_via_helper(self):\n"
            "        _check_result('ok')\n\n"
            "    def test_real_value(self):\n"
            "        self.assertEqual(2 + 2, 4)\n"
        )
        findings = inspect_test_file("tests/test_sample.py", code, HygieneConfig())
        by_sym = {(f.symbol, f.kind): f.severity for f in findings}
        self.assertEqual(by_sym[("SampleTests.test_empty", "test_empty_assertions")], "error")
        self.assertEqual(by_sym[("SampleTests.test_mock_only", "test_mock_theater")], "warning")
        self.assertEqual(by_sym[("SampleTests.test_weak_only", "test_weak_assertion_only")], "warning")
        self.assertNotIn("SampleTests.test_via_helper", {f.symbol for f in findings})
        self.assertNotIn("SampleTests.test_real_value", {f.symbol for f in findings})

        strict_cfg = HygieneConfig(test_mock_theater_severity="error", test_weak_only_severity="error")
        strict_findings = inspect_test_file("tests/test_sample.py", code, strict_cfg)
        self.assertTrue(all(f.severity == "error" for f in strict_findings))

    def test_excludes_conftest_fixtures_and_helpers(self) -> None:
        empty = "def test_helper_stub():\n    return 1\n"
        self._write("tests/conftest.py", empty)
        self._write("tests/fixtures.py", empty)
        self._write("tests/helpers.py", empty)
        self.assertEqual(scan_test_integrity(self.root), [])

    def test_diff_allows_splitting_test_function_without_false_positive(self) -> None:
        before = (
            "def test_combined():\n"
            "    assert 1 + 1 == 2\n"
            "    assert 2 + 2 == 4\n"
        )
        after = (
            "def test_part_one():\n"
            "    assert 1 + 1 == 2\n\n"
            "def test_part_two():\n"
            "    assert 2 + 2 == 4\n"
        )
        self.assertEqual(inspect_test_diff("tests/test_split.py", before, after, HygieneConfig(), is_complete_pair=True), [])

    def test_diff_catches_rename_and_delete_downgrade_and_added_skip(self) -> None:
        before = (
            "def test_old():\n"
            "    assert 1 + 1 == 2\n"
            "    assert 2 + 2 == 4\n"
        )
        # Rename + drop 1 assertion -> whole-file effective assertion net loss
        renamed_drop = "def test_new():\n    assert 1 + 1 == 2\n"
        res_drop = inspect_test_diff("tests/test_a.py", before, renamed_drop, HygieneConfig(), is_complete_pair=True)
        self.assertTrue(any(f.kind == "test_assertion_weakened" for f in res_drop))

        # Strong-to-weak downgrade in same function
        downgraded = (
            "def test_old():\n"
            "    assert 1 + 1 == 2\n"
            "    assert (2 + 2) is not None\n"
        )
        res_down = inspect_test_diff("tests/test_a.py", before, downgraded, HygieneConfig(), is_complete_pair=True)
        self.assertTrue(any(f.kind == "test_assertion_weakened" and "downgrade" in f.symbol for f in res_down))

        # Added skip marker
        skipped = (
            "import unittest\n"
            "@unittest.skip('flaky')\n"
            "def test_old():\n"
            "    assert 1 + 1 == 2\n"
            "    assert 2 + 2 == 4\n"
        )
        res_skip = inspect_test_diff("tests/test_a.py", before, skipped, HygieneConfig(), is_complete_pair=True)
        self.assertTrue(any(f.kind == "test_assertion_weakened" and "skip" in f.message for f in res_skip))

        # Incomplete pair MUST skip diff checks completely
        self.assertEqual(inspect_test_diff("tests/test_a.py", before, renamed_drop, HygieneConfig(), is_complete_pair=False), [])

        # Reasoned exemption suppresses diff finding
        exempt = "# sulde:allow-test-change(reason=consolidated duplicate case)\n" + renamed_drop
        self.assertEqual(inspect_test_diff("tests/test_a.py", before, exempt, HygieneConfig(), is_complete_pair=True), [])

    def test_async_mock_assert_awaited_and_not_awaited_detected_as_mock_theater(self) -> None:
        code = (
            "from unittest.mock import AsyncMock\n"
            "async def test_awaited_only():\n"
            "    m = AsyncMock()\n"
            "    await m()\n"
            "    m.assert_awaited_once()\n"
            "async def test_not_awaited_only():\n"
            "    m = AsyncMock()\n"
            "    m.assert_not_awaited()\n"
        )
        findings = inspect_test_file("tests/test_async.py", code, HygieneConfig())
        self.assertEqual({(f.symbol, f.kind) for f in findings}, {("test_awaited_only", "test_mock_theater"), ("test_not_awaited_only", "test_mock_theater")})


if __name__ == "__main__":
    unittest.main()
