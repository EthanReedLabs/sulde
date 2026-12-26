"""Bounded LIFE health aggregation and observer-ack recovery tests."""
from contextlib import closing
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(os.environ.get("SULDE_TEST_SOURCE_ROOT", Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(ROOT / "scripts/kb"))


def load(name):
    spec = importlib.util.spec_from_file_location("background_" + name, ROOT / "scripts/kb" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class BackgroundConsumptionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        self.health = load("life_health")

    def test_normal_cli_status_runs_cleanly(self):
        command = subprocess.run(
            [sys.executable, "-B", str(ROOT / "scripts/kb/life-health.py"), "--home", str(self.home), "--status"],
            capture_output=True,
            text=True,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            encoding="utf-8",
            errors="replace",
        )
        self.assertEqual(command.returncode, 0, command.stderr)
        self.assertIn("problems", json.loads(command.stdout))

    def test_aggregate_cli_summary_stays_small_without_building_projection(self):
        with closing(self.health.connect(self.home)) as conn, conn:
            conn.executemany(
                "INSERT INTO problems VALUES (?,?)",
                [(str(i), json.dumps({"id": str(i), "status": "open", "private_payload": "x" * 2048})) for i in range(1200)],
            )
        observer = self.health.observer()
        event = observer.facts(hook="fixture", stage="runtime", payload={"call_id": "one"}, code=1, kind="nonzero_exit")
        observer.record(event, self.home)
        outputs = []
        for _ in range(2):
            result = subprocess.run(
                [sys.executable, "-B", str(ROOT / "scripts/kb/life-health.py"), "--home", str(self.home), "--aggregate"],
                capture_output=True,
                text=True,
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
                encoding="utf-8",
                errors="replace",
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertLess(len(result.stdout.encode()), 4000)
            outputs.append(json.loads(result.stdout))
            self.assertNotIn("problems", outputs[-1])
        self.assertEqual(outputs[0]["drain"]["archived"], 1)
        self.assertEqual(outputs[1]["drain"]["archived"], 0)
        self.assertEqual(outputs[-1]["problem_counts"]["open"], 1201)
        self.assertEqual(len(self.health.problem_status(self.home)["problems"]), 1201)
        with mock.patch.object(self.health, "problem_status", side_effect=AssertionError("full projection built")):
            self.health.aggregate(self.home, details=False)

    def test_archived_event_survives_ack_failure_and_new_arrival(self):
        observer = self.health.observer()
        first = observer.facts(hook="fixture", stage="runtime", payload={"call_id": "one"}, code=1, kind="nonzero_exit")
        second = observer.facts(hook="fixture", stage="runtime", payload={"call_id": "two"}, code=1, kind="nonzero_exit")
        observer.record(first, self.home)
        real_connect = sqlite3.connect

        def failing(path, *args, **kwargs):
            if str(path) == str(observer.database(self.home)):
                raise sqlite3.OperationalError("fixture ack disk failure")
            return real_connect(path, *args, **kwargs)

        snapshot = observer.read_rows(self.home)
        with mock.patch.object(self.health, "observer", return_value=observer), \
                mock.patch.object(observer, "read_rows", return_value=snapshot), \
                mock.patch.object(self.health.sqlite3, "connect", side_effect=failing):
            with self.assertRaises(sqlite3.OperationalError):
                self.health.aggregate(self.home)
        observer.record(second, self.home)
        with mock.patch.object(self.health, "observer", return_value=observer), \
                mock.patch.object(observer, "read_rows", return_value=snapshot):
            self.health.aggregate(self.home)
        self.assertEqual([row["id"] for row in observer.read_rows(self.home)["rows"]], [second["id"]])
        self.health.aggregate(self.home)
        with closing(real_connect(self.home / "life/problems/ledger.sqlite3")) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM processed").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT count(*) FROM history").fetchone()[0], 2)


if __name__ == "__main__":
    unittest.main()
