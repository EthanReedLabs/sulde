"""Regression tests for stale-HINT launcher fallback diagnostics and dual-host guard."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from sulde.loader import load_module


ROOT = Path(__file__).resolve().parents[1]


class LauncherStaleHintTests(unittest.TestCase):
    def setUp(self) -> None:
        self.module = load_module(ROOT / "scripts" / "kb" / "launcher_contract.py", name="test_launcher_stale_contract")
        self.statusline = load_module(ROOT / "scripts" / "kb" / "claude_statusline.py", name="claude_statusline")
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "runtime"
        self.home = Path(self.temp.name) / "kb-home"
        self.codex_home = Path(self.temp.name) / "codex-home"
        self.environment = {**os.environ, "CODEX_HOME": str(self.codex_home)}
        self.staged_plugin = self.root.parent
        descriptor = self.staged_plugin / ".codex-plugin" / "plugin.json"
        descriptor.parent.mkdir(parents=True)
        descriptor.write_text('{"name":"sulde","version":"0.1.0"}\n', encoding="utf-8")
        for relative in self.module.CODEX_HOOK_SURFACE:
            adapter = self.staged_plugin / relative
            if adapter != descriptor:
                adapter.parent.mkdir(parents=True, exist_ok=True)
                adapter.write_text(f"# fixture for {relative}\n", encoding="utf-8")
        for spec in self.module.LAUNCHERS:
            target = self.root / spec.target_relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f"# fixture for {spec.name}\n", encoding="utf-8")
        (self.root / "scripts" / "kb" / "shared.py").write_text("VALUE = 1\n", encoding="utf-8")
        (self.root / "scripts" / "kb" / "agent-runtime.py").write_text("# fixture\n", encoding="utf-8")
        for relative in ("hooks/lib/kb_cli.py", "tools/kb-index/search.py", "tools/kb-mcp/server.py"):
            dep = self.root / relative
            dep.parent.mkdir(parents=True, exist_ok=True)
            dep.write_text(f"# fixture for {relative}\n", encoding="utf-8")

    def seal_generation(self) -> str:
        digest = self.module.runtime_tree_digest(self.root)
        generation = f"0.1.0:{digest}"
        descriptor = self.staged_plugin / ".codex-plugin" / "generation.json"
        descriptor.write_text(
            json.dumps({
                "schema_version": 1, "schema": "sulde-delivery-generation-v1",
                "provider": "codex", "plugin_version": "0.1.0",
                "runtime_tree_sha256": digest, "generation": generation,
            }),
            encoding="utf-8",
        )
        return generation

    def test_missing_hint_fallback_reports_stale_launcher_for_all_four_checks(self) -> None:
        (self.root / "scripts" / "kb" / "launcher_contract.py").write_text("# contract\n", encoding="utf-8")
        (self.root / "docs").mkdir(exist_ok=True)
        (self.root / "docs" / "extra.txt").write_text("v1\n", encoding="utf-8")
        self.seal_generation()
        self.module.install_launchers(self.home, self.root, environment=self.environment)

        fallback_plugin = self.codex_home / "plugins" / "cache" / "sulde-local" / "sulde" / "9.9.9"
        fallback_root = fallback_plugin / "runtime"
        shutil.copytree(self.root, fallback_root)
        shutil.copytree(self.staged_plugin / ".codex-plugin", fallback_plugin / ".codex-plugin")

        # Keep in-place HINT tampering message intact before deleting HINT.
        status_target = self.root / "scripts" / "kb" / "sulde-statusline.py"
        original_status_bytes = status_target.read_bytes()
        status_target.write_text("# tampered in place\n", encoding="utf-8")
        env = {**self.environment, "SULDE_TEST_MODE": "1"}
        env.pop("SULDE_LAUNCHER_HOME", None)
        env.pop("SULDE_HOME", None)
        in_place = subprocess.run(
            [sys.executable, "-B", str(self.home / "bin" / "sulde-statusline.py")],
            env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
        )
        self.assertEqual(in_place.returncode, 0)
        self.assertIn("entrypoint digest changed", in_place.stdout)
        status_target.write_bytes(original_status_bytes)

        deleted_hint = str(self.root.resolve())
        shutil.rmtree(self.root)

        def run_probe(launcher_name: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [sys.executable, "-B", str(self.home / "bin" / launcher_name), "--sulde-launcher-probe"],
                env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
            )

        # Case 1: actual_runtime_tree mismatch
        (fallback_root / "docs" / "extra.txt").write_text("v2\n", encoding="utf-8")
        c1 = run_probe("intent-guardian")
        self.assertEqual(c1.returncode, 2)
        self.assertIn("pinned runtime missing; stale launcher", c1.stderr)
        self.assertIn(str(fallback_root.resolve()), c1.stderr)
        self.assertNotIn(deleted_hint, c1.stderr)
        self.assertNotIn("--repair-generated-bytecode", c1.stderr)

        # Case 2: actual_runtime mismatch
        (fallback_root / "scripts" / "kb" / "shared.py").write_text("VALUE = 99\n", encoding="utf-8")
        c2 = run_probe("intent-guardian")
        self.assertEqual(c2.returncode, 2)
        self.assertIn("pinned runtime missing; stale launcher", c2.stderr)
        self.assertNotIn("--repair-generated-bytecode", c2.stderr)

        # Case 3: delivery generation seal mismatch
        (fallback_plugin / ".codex-plugin" / "generation.json").write_text('{"schema":"bad"}\n', encoding="utf-8")
        c3 = run_probe("intent-guardian")
        self.assertEqual(c3.returncode, 2)
        self.assertIn("pinned runtime missing; stale launcher", c3.stderr)
        self.assertNotIn("--repair-generated-bytecode", c3.stderr)

        # Case 4: entrypoint target digest mismatch + statusline repair guidance
        (fallback_root / "scripts" / "kb" / "sulde-statusline.py").write_text("# v2\n", encoding="utf-8")
        c4 = subprocess.run(
            [sys.executable, "-B", str(self.home / "bin" / "sulde-statusline.py")],
            env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
        )
        self.assertEqual(c4.returncode, 0)
        self.assertIn("pinned runtime missing; stale launcher", c4.stdout)
        self.assertIn("configure-statusline.py", c4.stdout)
        self.assertIn(str(fallback_root.resolve()), c4.stdout)
        self.assertNotIn(deleted_hint, c4.stdout)
        self.assertNotIn("--repair-generated-bytecode", c4.stdout)

    def test_fail_rebind_and_target_none_never_emit_ghost_hint_and_keep_2tuple_resolve(self) -> None:
        self.module.install_launchers(self.home, self.root, environment=self.environment)
        launcher = self.home / "bin" / "intent-guardian"
        source = launcher.read_text(encoding="utf-8")
        self.assertIn("\ntarget, override_used = resolve()", source)
        deleted_hint = str(self.root.resolve())
        shutil.rmtree(self.root)
        env = {**self.environment, "SULDE_TEST_MODE": "1", "CLAUDE_CONFIG_DIR": str(Path(self.temp.name) / "empty-claude")}
        env.pop("SULDE_LAUNCHER_HOME", None)
        env.pop("SULDE_HOME", None)

        missing = subprocess.run(
            [sys.executable, "-B", str(launcher), "--sulde-launcher-probe"],
            env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
        )
        self.assertEqual(missing.returncode, 2)
        self.assertIn("target not found", missing.stderr)
        self.assertIn("reinstall Sulde plugin", missing.stderr)
        self.assertNotIn(deleted_hint, missing.stderr)

        fake_missing_py = Path(self.temp.name) / "gone-python.exe"
        rewritten = source.replace(repr(str(Path(sys.executable).absolute())), repr(str(fake_missing_py)), 1)
        launcher.write_text(rewritten, encoding="utf-8")
        rebind_fail = subprocess.run(
            [sys.executable, "-B", str(launcher), "--sulde-launcher-probe"],
            env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
        )
        self.assertEqual(rebind_fail.returncode, 2)
        self.assertIn("runtime interpreter missing", rebind_fail.stderr)
        self.assertNotIn(deleted_hint, rebind_fail.stderr)

    def test_expected_source_root_for_status_dual_host_guard(self) -> None:
        claude_cache = Path(self.temp.name) / "claude-cache" / "0.9.0"
        (claude_cache / ".claude-plugin").mkdir(parents=True)
        (claude_cache / ".claude-plugin" / "plugin.json").write_text('{"name":"sulde-cc"}\n', encoding="utf-8")
        self.seal_generation()
        dep_path = self.home / "deployment-generation.json"
        dep_path.parent.mkdir(parents=True, exist_ok=True)
        dep_path.write_text(
            json.dumps({
                "schema": "sulde-installed-deployment-generation-v1", "schema_version": 1,
                "status": "generation_verified", "provider": "codex",
                "runtime_root": str(self.root.resolve()),
            }),
            encoding="utf-8",
        )
        if os.name != "nt":
            dep_path.chmod(0o600)

        self.assertTrue(self.statusline._is_installed_claude_runtime(claude_cache))
        self.assertFalse(self.statusline._is_installed_claude_runtime(self.root))
        self.assertEqual(
            self.statusline.expected_source_root_for_status(self.home, claude_cache),
            self.root.resolve(),
        )
        (claude_cache / ".git").mkdir()
        self.assertFalse(self.statusline._is_installed_claude_runtime(claude_cache))
        self.assertEqual(
            self.statusline.expected_source_root_for_status(self.home, claude_cache),
            claude_cache,
        )


if __name__ == "__main__":
    unittest.main()
