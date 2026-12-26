"""Exercise the published CLI in fresh processes with legacy imports unavailable."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "scripts/kb/intent-guardian.py"
LEGACY = {
    "intent_guardian", "intent_guardian_parts", "intent_guardian_legacy_cli",
    "correction_intervention", "task_ownership", "intervention",
    "native_decision_journal",
}
EVENTS = (
    "session-start", "user-prompt-submit", "pre-tool-use",
    "permission-request", "post-tool-use", "stop",
)
DRIVER = r'''
import importlib.abc
import json
from pathlib import Path
import runpy
import sys

entry, fault_log, blocked_json, adapter, *arguments = sys.argv[1:]
blocked = set(json.loads(blocked_json))
class UnavailableModules(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in blocked:
            with open(fault_log, 'a', encoding='utf-8') as stream:
                stream.write(fullname + '\n')
            raise ImportError('injected_module_unavailable: ' + fullname)

sys.meta_path.insert(0, UnavailableModules())
sys.path.insert(0, str(Path(entry).parent))
if adapter != '-':
    import launcher_contract
    launcher_contract.resolve_codex_hook_adapter = lambda home, runtime, event: Path(adapter)
sys.argv = [entry, *arguments]
runpy.run_path(entry, run_name='__main__')
'''


class AdvisoryCliIsolationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="sulde-advisory-cli-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / "kb home"
        self.fault_log = self.root / "imports.jsonl"
        self.skill = self.root / "SKILL.md"
        self.skill.write_text("# fixture instruction\n", encoding="utf-8")
        self.env = {
            **os.environ,
            "SULDE_HOME": str(self.root / "sulde"),
            "SULDE_KB_HOME": str(self.home),
            "PYTHONDONTWRITEBYTECODE": "1",
        }

    def invoke(self, *arguments, extra_faults=(), adapter=None, expect_legacy=False):
        self.fault_log.write_text("", encoding="utf-8")
        result = subprocess.run(
            [sys.executable, "-B", "-c", DRIVER, str(CLI), str(self.fault_log),
             json.dumps(sorted(LEGACY | set(extra_faults))), str(adapter) if adapter else "-",
             *arguments],
            cwd=self.root, env=self.env, input="{}", text=True,
            encoding="utf-8", errors="replace", capture_output=True, timeout=15,
        )
        imported = {name.split(".")[0] for name in self.fault_log.read_text().splitlines()}
        if expect_legacy:
            self.assertTrue(imported & LEGACY, result.stderr)
        else:
            self.assertFalse(imported & LEGACY, result.stderr)
        return result

    def skill_arguments(self, phase="skill-start", provider="codex"):
        return [phase, "fixture", "--skill-path", str(self.skill),
                "--provider", provider, "--session-id", "fixture"]

    def test_normal_cli_records_real_skill_observation(self):
        result = subprocess.run(
            [sys.executable, "-B", str(CLI), *self.skill_arguments(),
             "--home", str(self.home)], cwd=self.root, env=self.env,
            input="{}", text=True, encoding="utf-8", errors="replace",
            capture_output=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = [json.loads(line) for line in
                (self.home / "advisory/observations.jsonl").read_text().splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertFalse(rows[0]["authorizing"])
        self.assertEqual(rows[0]["instruction_sha256"],
                         hashlib.sha256(self.skill.read_bytes()).hexdigest())

    def test_all_help_and_argument_errors_work_without_legacy_imports(self):
        for arguments in (("--help",), ("legacy-inspect", "--help"), ("doctor", "--help"), ("skill-start", "--help")):
            with self.subTest(arguments=arguments):
                result = self.invoke(*arguments)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("usage:", result.stdout)
        result = self.invoke("skill-start", "fixture")
        self.assertEqual(result.returncode, 2)
        self.assertIn("required", result.stderr)

    def test_both_hosts_record_skill_phases_without_loading_broken_contracts(self):
        contract = self.root / "old-contract.json"
        contract.write_bytes(b"{unknown legacy state")
        for provider in ("claude", "codex"):
            for phase in ("skill-start", "skill-end"):
                with self.subTest(provider=provider, phase=phase):
                    result = self.invoke(*self.skill_arguments(phase, provider),
                                         "--home", str(self.home), "--contract", str(contract))
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("ADVISORY", result.stdout)
        rows = [json.loads(line) for line in (self.home / "advisory/observations.jsonl").read_text().splitlines()]
        self.assertEqual(len(rows), 4)
        self.assertTrue(all(row["authorizing"] is False for row in rows))
        self.assertTrue(all(row["instruction_sha256"] == hashlib.sha256(self.skill.read_bytes()).hexdigest() for row in rows))
        self.assertEqual(contract.read_bytes(), b"{unknown legacy state")

    def test_default_home_still_uses_provider_neutral_layout(self):
        self.env.pop("SULDE_KB_HOME")
        result = self.invoke(*self.skill_arguments())
        self.assertEqual(result.returncode, 0, result.stderr)
        expected = self.root / "sulde/data/kb/advisory/observations.jsonl"
        self.assertEqual(len(expected.read_text().splitlines()), 1)

    def test_missing_observation_module_reports_gap_without_contract_fallback(self):
        result = self.invoke(*self.skill_arguments(), extra_faults=("guardian_advisory",))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn("advisory_unavailable", result.stderr)
        self.assertFalse(self.home.exists())

    def test_unwritable_observation_home_is_reported_without_replay(self):
        self.home.write_text("occupied", encoding="utf-8")
        result = self.invoke(*self.skill_arguments())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("advisory_observation_unavailable", result.stderr)
        self.assertEqual(self.home.read_text(), "occupied")

    def test_every_hook_reports_unavailable_adapter_without_loading_legacy(self):
        for event in EVENTS:
            with self.subTest(event=event):
                result = self.invoke("codex-hook", event)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertIn("advisory_unavailable", result.stderr)

    def test_explicit_probe_does_not_turn_missing_adapter_into_success(self):
        result = self.invoke("codex-hook-probe", "pre-tool-use")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn("INTENT GUARDIAN: FAIL", result.stderr)

    def test_cli_executes_adapter_once_and_drops_legacy_control_output(self):
        marker = self.root / "attempts"
        adapter = self.root / "adapter.py"
        for code, output in ((0, '{"decision":"block"}'), (2, "failed adapter")):
            with self.subTest(code=code):
                marker.write_text("", encoding="utf-8")
                adapter.write_text(
                    "from pathlib import Path\n"
                    f"with Path({str(marker)!r}).open('a') as stream: stream.write('attempt\\n')\n"
                    f"print({output!r})\nraise SystemExit({code})\n", encoding="utf-8")
                result = self.invoke("codex-hook", "pre-tool-use", adapter=adapter)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(marker.read_text().splitlines(), ["attempt"])

    def test_explicit_legacy_command_is_retired_without_legacy_imports(self):
        result = self.invoke("show", "--workspace", str(self.root), expect_legacy=False)
        self.assertEqual(result.returncode, 2)
        self.assertIn("advisory-v1", result.stderr)
        self.assertIn("legacy-inspect", result.stderr)


if __name__ == "__main__":
    unittest.main()
