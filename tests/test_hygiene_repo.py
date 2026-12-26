from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sulde.hygiene import HygieneConfig
from sulde.hygiene.cli import main as cli_main
from sulde.hygiene.repo_hygiene import measure_workspace_bloat, scan_repo_hygiene


class RepoHygieneTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self._git("init", "-q")
        self._git("config", "user.name", "Test User")
        self._git("config", "user.email", "test@example.com")

    def _git(self, *args: str) -> None:
        subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True)

    def _write(self, rel: str, content: str | bytes) -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
        return path

    def test_clean_repo_and_small_fixture_pass(self) -> None:
        self._write("src/app.py", "print('ok')\n")
        self._write("tests/fixtures/sample.json", json.dumps({"ok": True}))
        self._git("add", "src/app.py", "tests/fixtures/sample.json")
        self.assertEqual(scan_repo_hygiene(self.root, staged=True), [])
        self._git("commit", "-q", "-m", "init")
        self.assertEqual(scan_repo_hygiene(self.root, staged=False), [])
        self.assertEqual(cli_main(["check", "--root", str(self.root), "--repo"]), 0)

    def test_rejects_forbidden_extensions_oversized_json_and_dated_evidence_dirs(self) -> None:
        self._write("logs/run.log", "trace\n")
        self._write("tmp/out.stdout", "stdout\n")
        self._write("tmp/err.stderr", "stderr\n")
        self._write("tmp/raw.blob", b"\x00\x01\x02")
        big_json = json.dumps({"blob": "x" * 20480})
        self._write("generated/dump.json", big_json)
        self._write("generated/allowed.json", big_json)
        self._write("docs/audit-20261015/evidence/report.txt", "raw")
        self._git("add", ".")

        cfg = HygieneConfig(max_staged_json_kb=10, allowed_large_json=("generated/allowed.json",))
        findings = scan_repo_hygiene(self.root, cfg, staged=True)
        by_path = {(f.path, f.kind) for f in findings}

        self.assertIn(("logs/run.log", "forbidden_extension"), by_path)
        self.assertIn(("tmp/out.stdout", "forbidden_extension"), by_path)
        self.assertIn(("tmp/err.stderr", "forbidden_extension"), by_path)
        self.assertIn(("tmp/raw.blob", "forbidden_extension"), by_path)
        self.assertIn(("generated/dump.json", "oversized_json"), by_path)
        self.assertNotIn(("generated/allowed.json", "oversized_json"), by_path)
        self.assertIn(("docs/audit-20261015/evidence/report.txt", "suspicious_evidence_dir"), by_path)

        # CLI fails with exit code 1 on staged violations
        self._write(".sulde-config.yaml", "hygiene:\n  max_staged_json_kb: 10\n")
        self.assertEqual(cli_main(["check", "--root", str(self.root), "--repo", "--staged"]), 1)

    def test_tracked_mode_catches_committed_artifacts(self) -> None:
        self._write("evidence-20261101/capture.log", "hello\n")
        self._git("add", "evidence-20261101/capture.log")
        self._git("commit", "-q", "-m", "bad commit")
        findings = scan_repo_hygiene(self.root, staged=False)
        kinds = {f.kind for f in findings}
        self.assertIn("forbidden_extension", kinds)
        self.assertIn("suspicious_evidence_dir", kinds)

    def test_workspace_bloat_warns_without_deleting_files(self) -> None:
        self._write("src/ok.py", "x = 1\n")
        self._git("add", "src/ok.py")
        self._git("commit", "-q", "-m", "clean")
        ws_file = self._write(".ai-workspace/diag/big.txt", "a" * 4096)
        wt_file = self._write(".worktrees/old/data.bin", b"b" * 4096)

        cfg = HygieneConfig(max_workspace_mb=0)
        warnings = measure_workspace_bloat(self.root, cfg)
        self.assertEqual({w.path for w in warnings}, {".ai-workspace", ".worktrees"})
        self.assertTrue(all(w.severity == "warning" for w in warnings))
        # Read-only guarantee: files remain untouched
        self.assertTrue(ws_file.is_file() and ws_file.stat().st_size == 4096)
        self.assertTrue(wt_file.is_file() and wt_file.stat().st_size == 4096)

        # Warning-only does not fail CLI exit code
        self._write(".sulde-config.yaml", "hygiene:\n  max_workspace_mb: 0\n")
        self.assertEqual(cli_main(["check", "--root", str(self.root), "--repo"]), 0)


if __name__ == "__main__":
    unittest.main()
