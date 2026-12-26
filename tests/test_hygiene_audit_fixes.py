"""Focused regression tests for audit fixes across cli, init_project, upgrade, _cache, repo_hygiene, structure."""

from __future__ import annotations

import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import yaml

from sulde.hygiene import HygieneConfig, load_config
from sulde.hygiene._cache import ParsedFileCache
from sulde.hygiene.cli import main as cli_main
from sulde.hygiene.init_project import init_hygiene_config
from sulde.hygiene.repo_hygiene import _file_size_bytes
from sulde.hygiene.structure import evaluate_ratchet


class HygieneAuditFixesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="hygiene-audit-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def _write(self, rel: str, text: str) -> Path:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8", newline="\n")
        return p

    def test_cli_ratchet_and_default_check_enforce_layers_and_scoped_flags_dont_run_bundle(self) -> None:
        self._write(
            ".sulde-config.yaml",
            "hygiene:\n  layers:\n    order:\n      - name: ui\n        globs: ['ui/**']\n      - name: core\n        globs: ['core/**']\n",
        )
        self._write("ui/view.py", "V = 1\n")
        self._write("core/base.py", "X = 1\n")
        self.assertEqual(cli_main(["update-baseline", "--root", str(self.root)]), 0)
        baseline = json.loads((self.root / ".sulde-hygiene-baseline.json").read_text(encoding="utf-8"))
        self.assertIn("symlink_unsafe_path_eq", baseline["recorded_kinds"])

        # Introduce new layer_violation -> default --ratchet MUST catch it and exit 1!
        self._write("core/base.py", "from ui import view\n")
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = cli_main(["check", "--root", str(self.root), "--ratchet", "--json"])
        self.assertEqual(rc, 1, buf.getvalue())
        new_kinds = {f["kind"] for f in json.loads(buf.getvalue())["checks"]["ratchet"]["new_violations"]}
        self.assertIn("layer_violation", new_kinds)

        # --deps --ratchet must NOT trigger structure/fallbacks/layers bundle
        self._write("core/fallback_bad.py", "def f():\n    try:\n        go()\n    except Exception:\n        pass\n")
        buf2 = io.StringIO()
        with mock.patch("sys.stdout", buf2):
            rc2 = cli_main(["check", "--root", str(self.root), "--deps", "--ratchet", "--json"])
        self.assertEqual(rc2, 0, buf2.getvalue())
        data2 = json.loads(buf2.getvalue())
        self.assertEqual(set(data2["checks"]), {"deps"})

        # --layers --ratchet must ONLY ratchet layers (NOT silent_fallback!)
        buf3 = io.StringIO()
        with mock.patch("sys.stdout", buf3):
            rc3 = cli_main(["check", "--root", str(self.root), "--layers", "--ratchet", "--json"])
        self.assertEqual(rc3, 1, buf3.getvalue())
        new_k3 = {f["kind"] for f in json.loads(buf3.getvalue())["checks"]["ratchet"]["new_violations"]}
        self.assertEqual(new_k3, {"layer_violation"})

    def test_symlink_unsafe_path_eq_wired_in_cli_and_unbaselined_warning_severity(self) -> None:
        self._write("app/p.py", "def eq(root_dir, file_path):\n    return file_path == root_dir\n")
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = cli_main(["check", "--root", str(self.root), "--scaling", "--json"])
        self.assertEqual(rc, 0, buf.getvalue())
        data = json.loads(buf.getvalue())
        self.assertTrue(any(f["kind"] == "symlink_unsafe_path_eq" for f in data["checks"]["upgrade"]))

        # Unbaselined finding reflects effective 'warning' severity in JSON
        from sulde.hygiene import Finding
        res = evaluate_ratchet(
            [Finding("fallbacks", "silent_fallback", "a.py", "fn", 1, 0, "msg", "error", 1)],
            {"schema": "sulde-hygiene-baseline-v1", "entries": {}},
        )
        self.assertEqual(res.to_dict()["unbaselined"][0]["severity"], "warning")

    def test_run_trusted_requires_flags_unconfigured_upgrade_fails_and_cp1252_safe_output(self) -> None:
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            self.assertEqual(cli_main(["run-trusted", "--root", str(self.root)]), 2)
        self.assertIn("--perf-budgets", err.getvalue())

        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            rc = cli_main(["run-trusted", "--root", str(self.root), "--upgrade", "--json"])
        self.assertEqual(rc, 1)
        payload = json.loads(out.getvalue())
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["results"][0]["error"], "verify_command_not_configured")

        # Strict cp1252 stream without reconfigure must not crash on non-ASCII JSON
        class _StrictCp1252:
            encoding = "cp1252"
            def __init__(self) -> None:
                self.chunks: list[str] = []
            def write(self, s: str) -> int:
                s.encode("cp1252")
                self.chunks.append(s)
                return len(s)
            def flush(self) -> None:
                pass

        self._write("pkg/中文.py", "X = 1\n")
        strict_out = _StrictCp1252()
        with mock.patch("sys.stdout", strict_out):
            rc_enc = cli_main(["check", "--root", str(self.root), "--structure", "--json"])
        self.assertEqual(rc_enc, 0)
        self.assertTrue("".join(strict_out.chunks))

    def test_parsed_file_cache_walk_memoizes_and_staged_size_no_worktree_fallback(self) -> None:
        self._write("a.py", "X = 1\n")
        fc = ParsedFileCache(self.root)
        with mock.patch("sulde.hygiene._cache.walk_files", return_value=[self.root / "a.py"]) as spy:
            self.assertEqual(fc.walk({".git"}), [self.root / "a.py"])
            self.assertEqual(fc.walk({".git"}), [self.root / "a.py"])
        self.assertEqual(spy.call_count, 1)

        # staged=True must return None if git cat-file fails (even when file exists in worktree)
        self._write("big.json", '{"a": 1}\n')
        fake = mock.Mock(returncode=128, stdout="", stderr="not a git repo")
        with mock.patch("sulde.hygiene.repo_hygiene.subprocess.run", return_value=fake):
            self.assertIsNone(_file_size_bytes(self.root, "big.json", staged=True))

    def test_init_project_bom_doc_end_newlines_core_excludes_and_custom_baseline_migrations(self) -> None:
        # 1. UTF-8 BOM already configured -> must not duplicate
        (self.root / ".sulde-config.yaml").write_bytes("\ufeffhygiene:\n  max_file_lines: 500\n".encode("utf-8"))
        res_bom = init_hygiene_config(self.root, apply=True)
        self.assertEqual(res_bom["action"], "already_configured")

        # 2. Trailing YAML doc-end marker '...' + trailing comment lines + LF preserved on Windows + core excludes never dropped
        self._write("package.json", '{"name": "web"}\n')
        (self.root / ".sulde-config.yaml").write_bytes(b"---\nproject: demo\n...\n# trailing footer comment\n")
        res_doc = init_hygiene_config(self.root, apply=True)
        self.assertEqual(res_doc["action"], "append_hygiene_section")
        raw_bytes = (self.root / ".sulde-config.yaml").read_bytes()
        self.assertNotIn(b"\r\n", raw_bytes)
        self.assertIn(b"# trailing footer comment", raw_bytes)
        parsed = yaml.safe_load(raw_bytes.decode("utf-8"))
        self.assertEqual(parsed["project"], "demo")
        self.assertIn("hygiene", parsed)
        cfg = load_config(self.root)
        self.assertTrue(set(HygieneConfig().exclude_dirs).issubset(set(cfg.exclude_dirs)))

        # 3. CRLF preserved when original uses CRLF
        with tempfile.TemporaryDirectory() as td:
            r2 = Path(td).resolve()
            (r2 / ".sulde-config.yaml").write_bytes(b"project: crlf\r\n")
            init_hygiene_config(r2, apply=True, update_baseline=False)
            self.assertIn(b"\r\n", (r2 / ".sulde-config.yaml").read_bytes())

        # 4. Custom baseline_file & migrations scanned by _write_initial_baseline
        with tempfile.TemporaryDirectory() as td:
            r3 = Path(td).resolve()
            (r3 / "a.py").write_text("legacy_call(1)\n", encoding="utf-8")
            (r3 / ".sulde-config.yaml").write_text(
                "hygiene:\n  baseline_file: custom-base.json\n  migrations:\n    - id: m1\n      pattern: legacy_call\n      include_globs: ['**/*.py']\n      mode: ratchet\n",
                encoding="utf-8",
            )
            from sulde.hygiene.init_project import _write_initial_baseline
            cnt = _write_initial_baseline(r3)
            self.assertGreaterEqual(cnt or 0, 1)
            self.assertTrue((r3 / "custom-base.json").is_file())
            self.assertFalse((r3 / ".sulde-hygiene-baseline.json").exists())
            saved = json.loads((r3 / "custom-base.json").read_text(encoding="utf-8"))
            self.assertIn("migration_legacy_ref", saved["recorded_kinds"])

    def test_matches_upgrade_boundary_validation_prose_skip_ddl_and_reader(self) -> None:
        from sulde.hygiene.upgrade import matches_upgrade_boundary

        with self.assertRaisesRegex(ValueError, "sequence of patterns"):
            matches_upgrade_boundary(["app/a.py"], state_paths="app/a.py")  # type: ignore[arg-type]
        with self.assertRaisesRegex(ValueError, "strings"):
            matches_upgrade_boundary(["app/a.py"], state_paths=["app/a.py", 123])  # type: ignore[list-item]
        for bad in ("", ".", "../escape.sql", "/etc/passwd", "C:outside.sql", "bad\x00.sql"):
            with self.assertRaises(ValueError):
                matches_upgrade_boundary([bad], root=self.root)

        self._write("docs/notes.md", "DROP TABLE old_items; CREATE INDEX idx ON t(c);\n")
        self._write("docs/notes.txt", "CREATE VIRTUAL TABLE v USING fts5(x);\n")
        self._write("db/mig.sql", "DROP TABLE old_items;\n")
        self._write("db/idx.sql", "CREATE INDEX idx_name ON items(name);\n")
        self._write("db/rename.sql", "ALTER TABLE t RENAME COLUMN a TO b;\n")
        hits = matches_upgrade_boundary(["docs/notes.md", "docs/notes.txt", "db/mig.sql", "db/idx.sql", "db/rename.sql"], root=self.root)
        self.assertEqual(hits, ["db/idx.sql", "db/mig.sql", "db/rename.sql"])
        # state_paths globs STILL match .md/.txt
        self.assertEqual(matches_upgrade_boundary(["docs/notes.md"], root=self.root, state_paths=["docs/**"]), ["docs/notes.md"])

        # reader callback is honored and ValueError (budget exhaustion) propagates
        seen: list[str] = []
        def reader(r: Path, rel: str) -> bytes:
            seen.append(rel)
            return b"CREATE VIRTUAL TABLE v USING fts5(x);"
        self.assertEqual(matches_upgrade_boundary(["db/virt.sql"], root=self.root, reader=reader), ["db/virt.sql"])
        self.assertEqual(seen, ["db/virt.sql"])

        def fail_budget(_r: Path, _rel: str) -> bytes:
            raise ValueError("source budget exhausted")
        with self.assertRaisesRegex(ValueError, "budget"):
            matches_upgrade_boundary(["db/virt.sql"], root=self.root, reader=fail_budget)


if __name__ == "__main__":
    unittest.main()
