from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]

from sulde.hygiene import HygieneConfig, HygieneConfigError, config_from_mapping
from sulde.hygiene.cli import main as cli_main
from sulde.hygiene.doc_reality import scan_doc_reality


class DocRealityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def _write(self, rel: str, content: str) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def _seed_valid_sulde_mini_repo(self) -> None:
        self._write("scripts/kb/runtime_provider.py", 'PROVIDERS = ("claude", "codex")\n')
        self._write("scripts/kb/guardian_advisory.py", 'GUIDANCE = "[Sulde / advisory-v1]"\n')
        self._write(
            "tools/kb-mcp/server.py",
            'TOOL_NAMES = frozenset({"kb_search", "kb_get", "engineering_query", "engineering_record"})\n'
            "def tool_definitions():\n"
            "    items = []\n"
            '    for action in ("query", "record"):\n'
            '        items.append({"name": "engineering_" + action})\n'
            '    return items + [{"name": "kb_search"}, {"name": "kb_get"}]\n',
        )
        self._write(
            "README.md",
            "# Sulde\n当前内置提供方为 Claude Code、Codex。\n"
            "Sulde Hook 不拥有额外执行否决权。\n"
            "MCP 工具 `kb_search/kb_get` 可用。\n",
        )

    def test_real_sulde_repository_passes_doc_reality(self) -> None:
        if (ROOT / ".sulde-config.yaml").is_file():
            self.assertEqual(scan_doc_reality(ROOT), [])
        else:
            pub_cfg = config_from_mapping({"rule_files": ["CLAUDE.md", "AGENTS.md", ".claude/rules/**/*.md"]})
            self.assertEqual(scan_doc_reality(ROOT, pub_cfg), [])
        self.assertEqual(cli_main(["check", "--root", str(ROOT), "--doc-reality"]), 0)

    def test_valid_mini_repo_passes(self) -> None:
        self._seed_valid_sulde_mini_repo()
        self.assertEqual(scan_doc_reality(self.root), [])

    def test_fault_injection_provider_mismatch_and_contradiction(self) -> None:
        self._seed_valid_sulde_mini_repo()
        self._write("scripts/kb/runtime_provider.py", 'PROVIDERS = ("claude", "codex", "mistral")\n')
        findings = scan_doc_reality(self.root)
        self.assertTrue(any(f.kind == "provider_doc_mismatch" and f.symbol == "mistral" for f in findings))

        self._seed_valid_sulde_mini_repo()
        self._write("README.md", "# Sulde\n当前内置提供方为 Claude Code、Codex、Gemini。\n")
        findings = scan_doc_reality(self.root)
        self.assertTrue(any(f.kind == "provider_doc_contradiction" and f.symbol == "gemini" for f in findings))

    def test_fault_injection_hook_protocol_contradiction_and_missing_marker(self) -> None:
        self._seed_valid_sulde_mini_repo()
        self._write("README.md", "# Sulde\nClaude Code、Codex Hook 拥有执行否决权 (blocking-v1)。\n")
        findings = scan_doc_reality(self.root)
        self.assertTrue(any(f.kind == "hook_protocol_contradiction" for f in findings))

        self._seed_valid_sulde_mini_repo()
        self._write("scripts/kb/guardian_advisory.py", 'GUIDANCE = "legacy"\n')
        findings = scan_doc_reality(self.root)
        self.assertTrue(any(f.kind == "hook_protocol_missing" for f in findings))

    def test_fault_injection_mcp_ghost_tool_and_server_drift(self) -> None:
        self._seed_valid_sulde_mini_repo()
        self._write("README.md", "# Sulde\nClaude Code、Codex。MCP 工具 `kb_ghost_tool`。\n")
        findings = scan_doc_reality(self.root)
        self.assertTrue(any(f.kind == "mcp_doc_ghost_tool" and f.symbol == "kb_ghost_tool" for f in findings))

        self._seed_valid_sulde_mini_repo()
        self._write(
            "tools/kb-mcp/server.py",
            'TOOL_NAMES = frozenset({"kb_search", "kb_missing"})\n'
            'def tool_definitions():\n    return [{"name": "kb_search"}, {"name": "kb_extra"}]\n',
        )
        findings = scan_doc_reality(self.root)
        kinds = {(f.kind, f.symbol) for f in findings}
        self.assertIn(("mcp_tool_undefined", "kb_missing"), kinds)
        self.assertIn(("mcp_tool_undeclared", "kb_extra"), kinds)

    def test_custom_declarative_doc_rules_and_cli_exit_code(self) -> None:
        self._write("GUIDE.md", "Active API v2. Supports widgets.\n")
        cfg = HygieneConfig(
            doc_reality_rules=(
                {"doc": "GUIDE.md", "must_contain": ["Active API v2"], "must_not_contain": [r"legacy-v1"]},
            )
        )
        self.assertEqual(scan_doc_reality(self.root, cfg), [])

        self._write(
            ".sulde-config.yaml",
            "hygiene:\n  doc_reality_rules:\n"
            "    - doc: GUIDE.md\n"
            "      must_contain: ['Active API v3']\n"
            "      must_not_contain: ['widgets']\n"
            "    - doc: MISSING.md\n",
        )
        self.assertEqual(cli_main(["check", "--root", str(self.root), "--doc-reality"]), 1)

    def test_rule_dead_refs_and_bloat_warnings_with_placeholder_exemption(self) -> None:
        self._write("src/real.py", "X = 1\n")
        self._write(
            "AGENTS.md",
            "# Rules\n"
            "- Existing: `src/real.py`\n"
            "- Missing: `src/deleted_module.py`\n"
            "- Placeholder ignored: `src/<module>.py`, `src/*.py`, `https://example.com/src/foo.py`, `$HOME/src/a.py`\n"
            "```\n`src/inside_code_fence_ignored.py`\n```\n"
            + "\n".join(f"line {i}" for i in range(185)) + "\n",
        )
        findings = scan_doc_reality(self.root)
        by_kind = {(f.kind, f.symbol): f.severity for f in findings}
        self.assertEqual(by_kind[("stale_rule_ref", "src/deleted_module.py")], "warning")
        self.assertEqual(by_kind[("rule_file_bloated", "<file>")], "warning")
        self.assertNotIn(("stale_rule_ref", "src/real.py"), by_kind)
        self.assertNotIn(("stale_rule_ref", "src/<module>.py"), by_kind)
        self.assertNotIn(("stale_rule_ref", "src/*.py"), by_kind)
        self.assertNotIn(("stale_rule_ref", "src/inside_code_fence_ignored.py"), by_kind)
        # Warning-only findings do not break CLI exit code 0
        self.assertEqual(cli_main(["check", "--root", str(self.root), "--doc-reality"]), 0)

    def test_rule_ignore_globs_and_regex_and_traversal_guard_and_pruned_walk(self) -> None:
        self._write("src/real.py", "X = 1\n")
        self._write("AGENTS.md", "- `src/foo.generated.py`\n- `src/auto_42.py`\n- `src\\missing_win.py`\n")
        cfg = config_from_mapping({"rule_ref_ignore_patterns": ["*.generated.py", r"re:^src/auto_\d+\.py$"]})
        findings = scan_doc_reality(self.root, cfg)
        self.assertEqual([(f.kind, f.symbol) for f in findings], [("stale_rule_ref", "src/missing_win.py")])

        with self.assertRaises(HygieneConfigError):
            scan_doc_reality(self.root, config_from_mapping({"rule_ref_ignore_patterns": ["re:[bad"]}))
        for bad_glob in ("../outside.md", "/etc/passwd", 'C' ':/win.md'):
            with self.assertRaises(HygieneConfigError):
                scan_doc_reality(self.root, config_from_mapping({"rule_files": [bad_glob]}))

        # Pruned walk for ** rule globs must never descend into node_modules or .worktrees
        self._write("node_modules/pkg/RULE.md", "`src/never_seen.py`\n")
        self._write(".worktrees/wt1/RULE.md", "`src/never_seen2.py`\n")
        visited: list[str] = []
        real_walk = os.walk

        def spy_walk(top, **kw):
            for dp, ds, fs in real_walk(top, **kw):
                visited.append(Path(dp).relative_to(self.root).as_posix())
                yield dp, ds, fs

        with mock.patch("sulde.hygiene.os.walk", side_effect=spy_walk):
            res = scan_doc_reality(self.root, config_from_mapping({"rule_files": ["**/*.md"]}))
        self.assertFalse(any(v.startswith(("node_modules", ".worktrees")) for v in visited), visited)
        self.assertFalse(any("never_seen" in f.symbol for f in res))

    def test_claude_rules_glob_scanned_for_bloat_and_stale_refs(self) -> None:
        self._write("src/real.py", "X = 1\n")
        self._write(
            ".claude/rules/bad.md",
            "# Rule\n- Valid: `src/real.py`\n- Broken: `src/ghost_rule_target.py`\n" + "\n".join(f"line {i}" for i in range(185)) + "\n",
        )
        self._write(".claude/rules/sub/nested.md", "- Nested broken: `src/missing_nested.py`\n")
        findings = scan_doc_reality(self.root)
        by_key = {(f.kind, f.path, f.symbol) for f in findings}
        self.assertIn(("rule_file_bloated", ".claude/rules/bad.md", "<file>"), by_key)
        self.assertIn(("stale_rule_ref", ".claude/rules/bad.md", "src/ghost_rule_target.py"), by_key)
        self.assertIn(("stale_rule_ref", ".claude/rules/sub/nested.md", "src/missing_nested.py"), by_key)
        self.assertNotIn(("stale_rule_ref", ".claude/rules/bad.md", "src/real.py"), by_key)


if __name__ == "__main__":
    unittest.main()
