"""Identical consumer assertions against SULDE_OBSERVER_SOURCE_ROOT or this tree.

Only SQLite/filesystem and scheduling inputs are injected. No business model,
host service, or production data root is touched.
"""
from contextlib import closing
import importlib.util
import io
import json
import os
from pathlib import Path
import plistlib
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SOURCE = Path(os.environ.get("SULDE_OBSERVER_SOURCE_ROOT", str(ROOT)))
sys.path.insert(0, str(SOURCE / "scripts/kb"))
spec = importlib.util.spec_from_file_location("drain_health", SOURCE / "scripts/kb/life_health.py")
health = importlib.util.module_from_spec(spec)
spec.loader.exec_module(health)


class DrainCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "kb"
        self.observer = health.observer()
        self.archive = self.home / "life/problems/ledger.sqlite3"
        self.queue = self.observer.database(self.home)

    def event(self, call, kind="normal"):
        return self.observer.facts(hook="sulde:fixture", stage="adapter",
                                   payload={"cwd": str(self.root), "session_id": "one", "call_id": call},
                                   code=0 if kind == "normal" else 1, kind=kind)

    def archived(self):
        with closing(sqlite3.connect(self.archive.as_uri() + "?mode=ro", uri=True)) as db:
            return {key: json.loads(raw) for key, raw in db.execute("SELECT id,row FROM processed")}

    def seed_full(self):
        # Seed an actual producer-shaped SQLite queue, then exercise the real
        # record rejection and consumer. Bulk setup is not a fake consumer.
        rows = [self.event(str(i)) for i in range(self.observer.CAPACITY)]
        self.assertTrue(self.observer.record(rows[0], self.home))
        with closing(sqlite3.connect(self.queue)) as db, db:
            db.executemany("INSERT INTO observations VALUES (?,?,?)", [
                (row["id"], row["at"], json.dumps(row, sort_keys=True)) for row in rows[1:]])
        return rows


class DrainTests(DrainCase):
    def test_registered_events_keep_names_through_archive(self):
        config = SOURCE / "integrations/codex/plugins/sulde-hooks/hooks/hooks.json"
        hooks = json.loads(config.read_text(encoding="utf-8"))["hooks"]
        self.assertIn("UserPromptSubmit", hooks)
        private = "PRIVATE_PROMPT_SENTINEL"
        expected = {}
        for name in [*hooks, private]:
            row = self.observer.facts(
                hook="sulde:fixture", stage="adapter",
                payload={"hook_event_name": name, "session_id": "one",
                         "cwd": str(self.root), "call_id": name, "prompt": private},
                code=0, kind="normal")
            self.assertTrue(self.observer.record(row, self.home))
            expected[row["id"]] = name if name in hooks else "unknown"
        result = health.aggregate(self.home)
        archived = self.archived()
        self.assertEqual(set(archived), set(expected))
        self.assertEqual(result["problems"], [])
        self.assertEqual(self.observer.read_rows(self.home)["rows"], [])
        for key, event in expected.items():
            with self.subTest(event=event):
                row = archived[key]
                self.assertEqual(row["hook_event"], event)
                self.assertEqual(row["error_category"], "normal")
                self.assertEqual(row["tool_result"], "unknown")
                self.assertEqual(row["authority"], "telemetry_only")
                self.assertNotIn(private, json.dumps(row))

    @unittest.skipIf(os.name == "nt", "POSIX owned Python entry")
    def test_prompt_entry_keeps_label_and_child_outcome(self):
        entry = SOURCE / "integrations/codex/plugins/sulde/scripts/_hook_entry.py"
        adapter = self.root / "adapter.py"
        adapter.write_text("import json,sys\np=json.load(sys.stdin)\n"
                           "print('unchanged output')\nraise SystemExit(p['fixture_exit'])\n",
                           encoding="utf-8")
        env = {**os.environ, "SULDE_HOME": str(self.root),
               "SULDE_KB_HOME": str(self.home), "PYTHONDONTWRITEBYTECODE": "1"}
        for code in (0, 7):
            with self.subTest(code=code):
                result = subprocess.run(
                    [sys.executable, "-B", str(entry), "sulde:fixture", "adapter", str(adapter)],
                    input=json.dumps({"hook_event_name": "UserPromptSubmit",
                                      "session_id": "one", "call_id": str(code),
                                      "cwd": str(self.root), "fixture_exit": code}),
                    cwd=self.root, env=env, text=True, encoding="utf-8", errors='replace',
                    capture_output=True, timeout=5)
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertEqual(result.stdout, "unchanged output\n")
                health.aggregate(self.home)
                rows = [r for r in self.archived().values()
                        if r["call_id"] == self.observer.digest(str(code))]
                self.assertEqual(len(rows), 1)
                row = rows[0]
                self.assertEqual(row["exit_code"], code)
                self.assertEqual(row["error_category"], "normal" if code == 0 else "nonzero_exit")
                self.assertEqual(row["hook_event"], "UserPromptSubmit")
                self.assertEqual(row["tool_result"], "unknown")

    def test_normal_archive_ack_and_repeated_consumer(self):
        rows = [self.event("normal"), self.event("failed", "nonzero_exit")]
        for row in rows:
            self.assertTrue(self.observer.record(row, self.home))
        result = health.aggregate(self.home)
        self.assertEqual(result["observer_status"], "observed")
        self.assertEqual(self.archived(), {r["id"]: r for r in rows})
        self.assertEqual(self.observer.read_rows(self.home)["rows"], [])
        again = health.aggregate(self.home)
        self.assertEqual(again["problems"][0]["occurrences"], 1)
        self.assertEqual(len(self.archived()), 2)

    def test_configured_cadence_handles_bounded_natural_load(self):
        template = SOURCE / "templates/launchagents/com.sulde.hook-observer.plist"
        if not template.exists():
            template = SOURCE / "templates/launchagents/com.sulde.life-cycle.plist"
        schedule = plistlib.loads(template.read_bytes())
        interval = schedule["StartInterval"]
        failures = 0
        with mock.patch("sys.stderr", new=io.StringIO()):
            for index in range(2400):
                # 30 events/minute for 80 simulated minutes, real SQLite writes.
                if index * 2 % interval == 0:
                    health.aggregate(self.home)
                failures += not self.observer.record(self.event(str(index)), self.home)
        self.assertEqual(failures, 0, f"{interval}s consumer lost {failures} records")
        health.aggregate(self.home)
        self.assertEqual(len(self.archived()), 2400)

    def test_full_queue_gap_survives_drain_and_next_healthy_batch(self):
        rows = self.seed_full()
        with mock.patch("sys.stderr", new=io.StringIO()):
            self.assertFalse(self.observer.record(self.event("overflow"), self.home))
        result = health.aggregate(self.home)
        self.assertEqual(result["observer_status"], "saturated")
        archived = self.archived()
        self.assertTrue(all(archived[row["id"]] == row for row in rows))
        gaps = [row for row in archived.values() if row["error_category"] == "observer_saturated"]
        self.assertEqual(len(gaps), 1, "draining must not erase the coverage gap")
        self.assertEqual(gaps[0]["delivery_coverage"], "unknown")
        self.assertIsNone(gaps[0]["dropped_count"])
        self.assertEqual(gaps[0]["authority"], "telemetry_only")
        self.assertEqual(gaps[0]["tool_result"], "unknown")
        self.assertEqual(self.observer.read_rows(self.home)["rows"], [])
        self.assertTrue(self.observer.record(self.event("later"), self.home))
        later = health.aggregate(self.home)
        self.assertEqual(later["observer_status"], "observed")
        self.assertEqual(later["problems"][0]["error_category"], "observer_saturated")
        self.assertEqual(later["problems"][0]["occurrences"], 1)

    def test_archive_failure_preserves_queue_then_recovers(self):
        row = self.event("first")
        self.assertTrue(self.observer.record(row, self.home))
        connect = sqlite3.connect
        def fail_archive(path, *args, **kwargs):
            if str(path) == str(self.archive):
                raise sqlite3.OperationalError("injected archive unavailable")
            return connect(path, *args, **kwargs)
        with mock.patch.object(sqlite3, "connect", side_effect=fail_archive):
            with self.assertRaises(sqlite3.OperationalError):
                health.aggregate(self.home)
        self.assertEqual(self.observer.read_rows(self.home)["rows"], [row])
        health.aggregate(self.home)
        self.assertEqual(self.archived(), {row["id"]: row})

    def test_ack_failure_after_commit_deduplicates_recovery(self):
        self.seed_full()
        connect = sqlite3.connect
        class AckFailure(sqlite3.Connection):
            def executemany(self, sql, values):
                if sql.startswith("DELETE FROM observations"):
                    raise sqlite3.OperationalError("injected acknowledgment failure")
                return super().executemany(sql, values)
        def fail_ack(path, *args, **kwargs):
            if str(path) == str(self.queue):
                kwargs["factory"] = AckFailure
            return connect(path, *args, **kwargs)
        with mock.patch.object(sqlite3, "connect", side_effect=fail_ack):
            with self.assertRaises(sqlite3.OperationalError):
                health.aggregate(self.home)
        original = self.archived()
        self.assertEqual(len(self.observer.read_rows(self.home)["rows"]), self.observer.CAPACITY)
        health.aggregate(self.home)
        self.assertEqual(self.archived(), original)
        self.assertEqual(self.observer.read_rows(self.home)["rows"], [])

    def test_mid_archive_failure_rolls_back_without_ack(self):
        rows = [self.event(str(i), "nonzero_exit") for i in range(3)]
        for row in rows:
            self.assertTrue(self.observer.record(row, self.home))
        connect = sqlite3.connect
        class WriteFailure(sqlite3.Connection):
            inserted = 0
            def execute(self, sql, parameters=()):
                if sql.startswith("INSERT INTO processed"):
                    self.inserted += 1
                    if self.inserted == 2:
                        raise sqlite3.OperationalError("injected mid-transaction failure")
                return super().execute(sql, parameters)
        def fail_write(path, *args, **kwargs):
            if str(path) == str(self.archive):
                kwargs["factory"] = WriteFailure
            return connect(path, *args, **kwargs)
        with mock.patch.object(sqlite3, "connect", side_effect=fail_write):
            with self.assertRaises(sqlite3.OperationalError):
                health.aggregate(self.home)
        self.assertEqual(self.archived(), {})
        self.assertEqual(health.problem_status(self.home)["problems"], [])
        self.assertEqual(self.observer.read_rows(self.home)["rows"], rows)
        health.aggregate(self.home)
        self.assertEqual(self.archived(), {row["id"]: row for row in rows})

    def test_ack_does_not_delete_concurrent_new_arrival(self):
        first, later = self.event("first"), self.event("later")
        self.assertTrue(self.observer.record(first, self.home))
        connect = sqlite3.connect
        arrived = False
        def arrival(path, *args, **kwargs):
            nonlocal arrived
            if str(path) == str(self.queue) and not arrived:
                arrived = True
                self.assertTrue(self.observer.record(later, self.home))
            return connect(path, *args, **kwargs)
        with mock.patch.object(sqlite3, "connect", side_effect=arrival):
            health.aggregate(self.home)
        self.assertTrue(arrived)
        self.assertEqual(self.archived(), {first["id"]: first})
        self.assertEqual(self.observer.read_rows(self.home)["rows"], [later])
        health.aggregate(self.home)
        self.assertEqual(set(self.archived()), {first["id"], later["id"]})


class DrainEntryTests(DrainCase):
    def cli(self, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("SULDE_", "CODEX_", "CLAUDE_"))}
        env.update(SULDE_HOME=str(self.root), SULDE_KB_HOME=str(self.home), PYTHONDONTWRITEBYTECODE="1")
        return subprocess.run([sys.executable, "-B", str(SOURCE / "scripts/kb/life-health.py"),
                               "--home", str(self.home), *args], env=env, capture_output=True,
                              text=True, encoding="utf-8", errors='replace', timeout=10)

    def test_status_is_transport_not_complete_history_and_no_cold_start_writes(self):
        result = self.cli("--status")
        self.assertEqual(result.returncode, 0, result.stderr)
        state = json.loads(result.stdout)
        self.assertEqual(state.get("transport", {}).get("scope"), "pending_transport_only")
        self.assertEqual(state["transport"]["status"], "unobserved")
        self.assertEqual(state["transport"]["delivery_coverage"], "unknown")
        self.assertFalse(self.home.exists())

    def test_corrupt_transport_is_cli_failure_not_successful_empty_drain(self):
        self.queue.parent.mkdir(parents=True)
        self.queue.write_bytes(b"injected corrupt transport")
        result = self.cli("--aggregate")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["observer_status"], "unavailable")
        self.assertEqual(self.queue.read_bytes(), b"injected corrupt transport")

    def test_real_cli_drains_and_preserves_gap_in_status(self):
        self.seed_full()
        result = self.cli("--aggregate")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["observer_status"], "saturated")
        status = json.loads(self.cli("--status").stdout)
        self.assertEqual(status["transport"]["count"], 0)
        self.assertEqual(status["transport"]["delivery_coverage"], "unknown")
        self.assertEqual(status["problems"][0]["error_category"], "observer_saturated")

    def test_full_transport_never_replays_or_changes_child_result(self):
        self.seed_full()
        child = self.root / "child.py"
        counter = self.root / "calls"
        child.write_text("import sys\nfrom pathlib import Path\n"
                         "p=Path(sys.argv[1])\np.write_text(p.read_text()+'x' if p.exists() else 'x')\n"
                         "print('child result')\nraise SystemExit(int(sys.argv[2]))\n", encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("SULDE_", "CODEX_", "CLAUDE_"))}
        env.update(SULDE_HOME=str(self.root), SULDE_KB_HOME=str(self.home), PYTHONDONTWRITEBYTECODE="1")
        for code in (0, 7):
            result = subprocess.run([sys.executable, "-B", str(SOURCE / "integrations/codex/plugins/sulde/scripts/_hook_observer.py"),
                                     "--hook", "sulde:fixture", "--", sys.executable, "-B", str(child), str(counter), str(code)],
                                    input=json.dumps({"session_id": "fixture", "call_id": str(code)}),
                                    env=env, text=True, encoding="utf-8", errors='replace', capture_output=True, timeout=10)
            self.assertEqual(result.returncode, code, result.stderr)
            self.assertEqual(result.stdout, "child result\n")
            self.assertIn("hook_observer_delivery_unavailable", result.stderr)
        self.assertEqual(counter.read_text(encoding="utf-8"), "xx")
        self.assertEqual(len(self.observer.read_rows(self.home)["rows"]), self.observer.CAPACITY)

    def test_template_is_lightweight_and_preserves_life_cadence(self):
        directory = SOURCE / "templates/launchagents"
        light = directory / "com.sulde.hook-observer.plist"
        self.assertTrue(light.exists(), "no independent fast consumer configured")
        config = plistlib.loads(light.read_bytes())
        self.assertGreater(config["StartInterval"], 0)
        self.assertLessEqual(config["StartInterval"], 60)
        self.assertTrue(config["RunAtLoad"])
        arguments = config["ProgramArguments"]
        self.assertTrue(arguments[1].endswith("/scripts/kb/observer_runner.py"))
        self.assertIn("--result-file", arguments[:arguments.index("--")])
        self.assertEqual(arguments[arguments.index("--") + 1:], [
            "__SULDE_SCHEDULER_PYTHON__", "-B",
            "__SULDE_SOURCE_ROOT__/scripts/kb/life-health.py", "--home",
            "__SULDE_KB_HOME__", "--aggregate"])
        self.assertEqual(config["StandardOutPath"], "/dev/null")
        self.assertEqual(config["StandardErrorPath"], "/dev/null")
        for actor in ("life-cycle", "heartbeat"):
            original = plistlib.loads((directory / f"com.sulde.{actor}.plist").read_bytes())
            self.assertEqual(original["StartInterval"], 21600)


class DrainPackagingTests(DrainCase):
    def test_both_staged_consumers_resolve_dependency_and_drain(self):
        for target in ("codex", "claude"):
            with self.subTest(target=target):
                artifact = self.root / target
                staged = subprocess.run([sys.executable, "-B", str(SOURCE / "scripts/release/stage_plugin.py"),
                                         "--target", target, "--output", str(artifact)],
                                        capture_output=True, text=True, encoding="utf-8", errors='replace', timeout=30)
                self.assertEqual(staged.returncode, 0, staged.stdout + staged.stderr)
                runtime = artifact / "plugins/sulde/runtime" if target == "codex" else artifact
                for template in (SOURCE / "templates/launchagents").glob("*.plist"):
                    self.assertTrue((runtime / "templates/launchagents" / template.name).is_file(), template.name)
                for relative in ("scripts/kb/life_health.py", "scripts/kb/life-health.py"):
                    self.assertEqual((runtime / relative).read_bytes(), (SOURCE / relative).read_bytes())
                home = self.root / (target + "-kb")
                event = self.event(target)
                self.assertTrue(self.observer.record(event, home))
                env = {k: v for k, v in os.environ.items() if not k.startswith(("SULDE_", "CODEX_", "CLAUDE_"))}
                env.update(SULDE_HOME=str(self.root / (target + "-home")), SULDE_KB_HOME=str(home),
                           PYTHONDONTWRITEBYTECODE="1")
                result = subprocess.run([sys.executable, "-B", str(runtime / "scripts/kb/life-health.py"),
                                         "--aggregate"], env=env, cwd=self.root, text=True,
                                        encoding="utf-8", errors='replace', capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(json.loads(result.stdout)["observer_status"], "observed")
                self.assertEqual(self.observer.read_rows(home)["rows"], [])
                with closing(sqlite3.connect((home / "life/problems/ledger.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
                    stored = db.execute("SELECT row FROM processed WHERE id=?", (event["id"],)).fetchone()
                self.assertEqual(json.loads(stored[0]), event)
                self.assertEqual(list(artifact.rglob("*.pyc")), [])


if __name__ == "__main__":
    unittest.main()
