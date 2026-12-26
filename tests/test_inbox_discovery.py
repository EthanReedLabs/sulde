"""Inbox fairness and interruption assertions shared with the old source tree."""
import importlib.util
import json
import os
from pathlib import Path
import sys
import subprocess
import tempfile
import unittest
from unittest import mock

ROOT = Path(os.environ.get("SULDE_TEST_SOURCE_ROOT", Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(ROOT / "scripts/kb"))


def module():
    spec = importlib.util.spec_from_file_location("inbox_maintenance", ROOT / "scripts/kb/experience_maintenance.py")
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


class InboxDiscoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.maintenance = module()

    def enqueue(self, run="one"):
        result = self.maintenance.record_run_retrospective(self.home,
            task_id="fixture-task", run_id=run, project_id="fixture-project",
            session_id="fixture-session", task_instance_id="fixture-instance",
            occurred_at="2026-11-11T00:00:00Z", status="success", returncode=0,
            stop_reason="completed", report_passed=True, quiescent=True, findings_count=0,
            open_effects=0, evidence_sha256={"terminal": "a" * 64})
        self.assertEqual(result["status"], "queued", result)
        return self.home / "experience/inbox" / (result["experience_id"] + ".json")

    def maintain(self, **limits):
        # A newly loaded module must recover discovery from persisted state.
        return module().maintenance(self.home, apply=True, now="2026-11-11T01:00:00Z", **limits)

    def records(self):
        return self.maintenance.component("agent-experience")["load_records"](self.home)

    def test_normal_merge_and_dry_run_remain_observations(self):
        path = self.enqueue()
        before = {str(p.relative_to(self.home)): p.read_bytes() for p in self.home.rglob("*") if p.is_file()}
        result = self.maintenance.maintenance(self.home, apply=False, now="2026-11-11T01:00:00Z")
        self.assertEqual(result["merged"], 0)
        self.assertEqual(before, {str(p.relative_to(self.home)): p.read_bytes() for p in self.home.rglob("*") if p.is_file()})
        merged = self.maintain()
        self.assertEqual(merged["merged"], 1, merged)
        self.assertFalse(path.exists())
        self.assertEqual(len(self.records()), 1)
        self.assertEqual(self.records()[0]["outcome"], "inconclusive")

    def test_fixed_bad_and_unrelated_front_entries_do_not_starve_later_record(self):
        inbox = self.home / "experience/inbox"
        inbox.mkdir(parents=True)
        originals = {}
        for index in range(64):
            path = inbox / (f"{index:064x}" + ".json")
            path.write_text('{"invalid":true}')
            originals[path] = path.read_bytes()
        for index in range(64):
            path = inbox / f"-noise-{index:04}.unrelated"
            path.write_text("preserve unrelated")
            originals[path] = path.read_bytes()
        target = self.enqueue()
        results = []
        for _ in range(45):
            results.append(self.maintain(max_entries=8, max_batch=2))
            if not target.exists():
                break
        self.assertFalse(results[0]["discovery_complete"])
        self.assertFalse(target.exists(), results[-1])
        self.assertEqual(sum(result["merged"] for result in results), 1)
        self.assertEqual(len(self.records()), 1)
        self.assertTrue(all(path.read_bytes() == payload for path, payload in originals.items()))

    def test_archive_before_ack_interruption_replays_only_pending_transport(self):
        target = self.enqueue()
        original = target.read_bytes()
        unlink = Path.unlink
        def interrupt(path, *args, **kwargs):
            if path == target:
                raise OSError("fixture interruption after canonical archival")
            return unlink(path, *args, **kwargs)
        with mock.patch.object(Path, "unlink", new=interrupt):
            interrupted = self.maintain(max_entries=8, max_batch=1)
        self.assertEqual(interrupted["status"], "degraded")
        self.assertEqual(target.read_bytes(), original)
        self.assertEqual(len(self.records()), 1)
        result = self.maintain(max_entries=8, max_batch=1)
        self.assertEqual(result["merged"], 1, result)
        self.assertFalse(target.exists())
        self.assertEqual(len(self.records()), 1)
        self.assertEqual(self.records()[0]["outcome"], "inconclusive")

    def test_page_discovery_survives_merge_interruption_without_advancing_pending(self):
        target = self.enqueue()
        # The public component loader returns the real storage boundary; the
        # row parser/maintenance consumer itself is not replaced.
        component = self.maintenance.component("agent-experience")
        with mock.patch.dict(component, record_many=mock.Mock(side_effect=OSError("fixture disk failure"))):
            interrupted = self.maintenance.maintenance(self.home, apply=True, now="2026-11-11T01:00:00Z", max_entries=8, max_batch=1)
        self.assertEqual(interrupted["status"], "degraded")
        state = self.home / "experience/inbox-discovery.state"
        self.assertTrue(state.exists())
        self.assertIn(target.name, json.loads(state.read_text())["scopes"]["inbox"]["pending"])
        self.assertEqual(self.records(), [])
        self.assertEqual(self.maintain(max_entries=8, max_batch=1)["merged"], 1)
        self.assertEqual(len(self.records()), 1)

    def test_actual_life_cli_consumes_inbox_in_isolated_roots(self):
        target = self.enqueue()
        env = {key: value for key, value in os.environ.items() if not key.startswith("SULDE_")}
        env.update(PYTHONDONTWRITEBYTECODE="1", SULDE_KB_HOME=str(self.home),
            SULDE_HOME=str(self.home / "sulde"), SULDE_TEST_EVIDENCE_HOME=str(self.home / "test-evidence"),
            SULDE_HOST_PROVIDER="codex", SULDE_TEST_MODE="1")
        result = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/kb/life-cycle.py"), "--run"],
            capture_output=True, text=True, env=env, timeout=30, encoding="utf-8", errors="replace")
        self.assertIn(result.returncode, (0, 1), result.stderr)
        state = json.loads((self.home / "life/state.json").read_text())
        self.assertEqual(state["experience_maintenance"]["merged"], 1, state["experience_maintenance"])
        self.assertFalse(target.exists())
        self.assertEqual(len(self.records()), 1)
        self.assertEqual(self.records()[0]["outcome"], "inconclusive")


if __name__ == "__main__":
    unittest.main()
