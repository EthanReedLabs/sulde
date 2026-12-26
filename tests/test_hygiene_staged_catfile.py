"""Integration tests proving --staged reads Git index (:<path>) vs HEAD:<path> via cat-file --batch."""

from __future__ import annotations

import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from sulde.hygiene._cache import git_cat_file_batch, load_staged_snapshots, strip_brace_code, strip_comments_preserve_lines
from sulde.hygiene.cli import main as cli_main


class StagedCatFileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-staged-catfile-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self._git("init", "-q")
        self._git("config", "user.name", "Test User")
        self._git("config", "user.email", "test@example.com")

    def _git(self, *args: str) -> None:
        proc = subprocess.run(["git", *args], cwd=self.root, capture_output=True, text=True, encoding="utf-8", errors="replace")
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def _write(self, rel: str, content: str) -> None:
        target = self.root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    def test_staged_reads_index_blob_not_working_tree_and_ignores_untouched_legacy(self) -> None:
        # Commit 1: legacy file already has 1 silent fallback + a test file with 2 value assertions
        legacy_py = "def old():\n    try:\n        go()\n    except Exception:\n        pass\n"
        test_py = "def test_math():\n    assert 1 + 1 == 2\n    assert 2 + 2 == 4\n"
        self._write("pkg/legacy.py", legacy_py)
        self._write("tests/test_math.py", test_py)
        self._git("add", ".")
        self._git("commit", "-q", "-m", "init")

        # 1. Stage clean change to legacy.py (still 1 pre-existing fallback), THEN write a 2nd fallback ONLY in worktree!
        staged_clean = legacy_py + "\ndef helper():\n    return 42\n"
        self._write("pkg/legacy.py", staged_clean)
        self._git("add", "pkg/legacy.py")
        worktree_dirty = staged_clean + "\ndef unstaged_bad():\n    try:\n        x()\n    except Exception:\n        return None\n"
        self._write("pkg/legacy.py", worktree_dirty)

        # Must PASS because staged index has no net-new silent fallback (worktree dirty hunk is NOT staged!)
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = cli_main(["check", "--root", str(self.root), "--staged", "--fallbacks", "--json"])
        self.assertEqual(rc, 0, buf.getvalue())
        self.assertEqual(json.loads(buf.getvalue())["error_count"], 0)

        # 2. Reverse proof: stage the dirty fallback, THEN revert working tree back to clean!
        self._git("add", "pkg/legacy.py")
        self._write("pkg/legacy.py", staged_clean)
        buf2 = io.StringIO()
        with mock.patch("sys.stdout", buf2):
            rc2 = cli_main(["check", "--root", str(self.root), "--staged", "--fallbacks", "--json"])
        self.assertEqual(rc2, 1, buf2.getvalue())
        payload2 = json.loads(buf2.getvalue())
        self.assertTrue(any(f["symbol"] == "unstaged_bad" for f in payload2["checks"]["fallbacks"]))

    def test_staged_catches_test_assertion_weakening_and_unbaselined_net_new(self) -> None:
        self._write("tests/test_calc.py", "def test_ok():\n    assert 1 + 1 == 2\n    assert 3 + 3 == 6\n")
        self._write("pkg/a.py", "def existing():\n    try:\n        go()\n    except Exception:\n        pass\n")
        self._git("add", ".")
        self._git("commit", "-q", "-m", "base")

        # Write a legacy v1 baseline WITHOUT recorded_kinds (only structure kinds managed)
        self._write(".sulde-hygiene-baseline.json", json.dumps({"schema": "sulde-hygiene-baseline-v1", "entries": {}}))

        # Stage assertion deletion in test_calc.py + brand new file with silent fallback
        self._write("tests/test_calc.py", "def test_ok():\n    assert 1 + 1 == 2\n")
        self._write("pkg/new_bad.py", "def bad():\n    try:\n        go()\n    except Exception:\n        return {}\n")
        self._git("add", "tests/test_calc.py", "pkg/new_bad.py")

        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = cli_main(["check", "--root", str(self.root), "--staged", "--ratchet", "--json"])
        self.assertEqual(rc, 1, buf.getvalue())
        data = json.loads(buf.getvalue())
        new_kinds = {f["kind"] for f in data["checks"]["ratchet"]["new_violations"]}
        delta_kinds = {f["kind"] for f in data["checks"]["ratchet"]["staged_delta_violations"]}
        self.assertIn("test_assertion_weakened", new_kinds)
        self.assertIn("silent_fallback", delta_kinds)

    def test_staged_works_on_unborn_repo_without_head(self) -> None:
        self._write("pkg/first.py", "def init():\n    try:\n        go()\n    except Exception:\n        pass\n")
        self._git("add", "pkg/first.py")
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = cli_main(["check", "--root", str(self.root), "--staged", "--fallbacks", "--json"])
        self.assertEqual(rc, 1, buf.getvalue())

    def test_staged_layers_delta_and_excludes_and_non_hygiene_blob_skip(self) -> None:
        self._write(".sulde-config.yaml", "hygiene:\n  layers:\n    order:\n      - name: ui\n        globs: ['ui/**']\n      - name: core\n        globs: ['core/**']\n")
        self._write("ui/view.py", "X = 1\n")
        self._write("core/existing.py", "from ui import view\n")
        self._write("core/clean.py", "Y = 1\n")
        self._git("add", ".")
        self._git("commit", "-q", "-m", "init")

        # Touch existing.py without new violation + add new violation in clean.py + add excluded & binary files
        self._write("core/existing.py", "from ui import view\nZ = 2\n")
        self._write("core/clean.py", "from ui import view\nY = 1\n")
        self._write("vendor/bad.py", "def f():\n    try:\n        x()\n    except Exception:\n        pass\n")
        (self.root / "assets").mkdir(exist_ok=True)
        (self.root / "assets/blob.bin").write_bytes(b"\x00\xff\xfe" * 100)
        self._git("add", "core/existing.py", "core/clean.py", "vendor/bad.py", "assets/blob.bin")

        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = cli_main(["check", "--root", str(self.root), "--staged", "--layers", "--json"])
        self.assertEqual(rc, 1, buf.getvalue())
        layer_findings = json.loads(buf.getvalue())["checks"]["layers"]
        self.assertEqual([(f["path"], f["symbol"]) for f in layer_findings], [("core/clean.py", "ui/view.py")])

        # Excluded vendor/bad.py must NOT trigger staged fallbacks, and binary blob must not be decoded
        buf2 = io.StringIO()
        with mock.patch("sys.stdout", buf2):
            rc2 = cli_main(["check", "--root", str(self.root), "--staged", "--fallbacks", "--json"])
        self.assertEqual(rc2, 0, buf2.getvalue())
        self.assertEqual(json.loads(buf2.getvalue())["checks"]["fallbacks"], [])

    def test_staged_rename_catches_test_weakening_and_skips_symlinks_and_oversized_blobs_and_backticks(self) -> None:
        self._write("tests/test_alpha.py", "def test_a():\n    assert 1 == 1\n    assert 2 == 2\n")
        self._git("add", "tests/test_alpha.py")
        self._git("commit", "-q", "-m", "init")

        # 1. git mv + drop assertion -> test_assertion_weakened caught!
        self._git("mv", "tests/test_alpha.py", "tests/test_beta.py")
        self._write("tests/test_beta.py", "def test_a():\n    assert 1 == 1\n")
        self._git("add", "tests/test_beta.py")

        # 2. Staged symlink (git mode 120000) must be skipped by load_staged_snapshots & CLI
        sha_proc = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=self.root, input=b"/etc/passwd", capture_output=True, check=True)
        self._git("update-index", "--add", "--cacheinfo", f"120000,{sha_proc.stdout.decode().strip()},tests/test_symlink.py")
        staged_texts, head_texts = load_staged_snapshots(self.root, ["tests/test_beta.py", "tests/test_symlink.py"])
        self.assertIn("tests/test_beta.py", staged_texts)
        self.assertIn("tests/test_beta.py", head_texts)
        self.assertNotIn("tests/test_symlink.py", staged_texts)

        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = cli_main(["check", "--root", str(self.root), "--staged", "--test-integrity", "--json"])
        self.assertEqual(rc, 1, buf.getvalue())
        ti = json.loads(buf.getvalue())["checks"]["test_integrity"]
        self.assertTrue(any(f["kind"] == "test_assertion_weakened" and f["path"] == "tests/test_beta.py" for f in ti))

        # 3. Blob > 2 MiB is skipped (returns None) without breaking batch parsing
        self._write("pkg/huge.py", "#" + "x" * (2 * 1024 * 1024 + 64) + "\n")
        self._write("pkg/small.py", "X = 1\n")
        self._git("add", "pkg/huge.py", "pkg/small.py")
        blobs = git_cat_file_batch(self.root, [":pkg/huge.py", ":pkg/small.py"])
        self.assertIsNone(blobs[":pkg/huge.py"])
        self.assertEqual(blobs[":pkg/small.py"], "X = 1\n")

        # 4. Backtick template literal `https://...` preserves URL and doesn't swallow trailing braces
        ts_src = "export function f() { const u = `https://example.com/${id}`; if (ok) { return 1; } } // real comment\n"
        stripped_comments = strip_comments_preserve_lines("web/u.ts", ts_src)
        self.assertIn("`https://example.com/${id}`", stripped_comments)
        self.assertNotIn("real comment", stripped_comments)
        brace_cleaned = "\n".join(strip_brace_code(ts_src))
        self.assertEqual(brace_cleaned.count("{"), 2)
        self.assertEqual(brace_cleaned.count("}"), 2)


if __name__ == "__main__":
    unittest.main()
