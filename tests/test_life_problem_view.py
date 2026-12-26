"""Real ledger/CLI controls; SOURCE selects the unchanged baseline or candidate."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SOURCE = Path(os.environ.get("SULDE_LIFE_SOURCE_ROOT", str(ROOT)))
sys.path.insert(0, str(SOURCE / "scripts/kb"))
spec = importlib.util.spec_from_file_location("view_health", SOURCE / "scripts/kb/life_health.py")
health = importlib.util.module_from_spec(spec)
spec.loader.exec_module(health)
NOW = datetime.now(timezone.utc)


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "kb"
        self.home.mkdir()
        self.recorder = health.observer()
        self.db = self.home / "life/problems/ledger.sqlite3"

    def event(self, sequence, reason="self_fixed_sections_changed", *, body=None, at=None):
        at = at or (NOW - timedelta(hours=2, seconds=sequence)).isoformat()
        event = self.recorder.facts(hook="heartbeat", stage="runtime",
            payload={"cwd": str(self.home), "session_id": "scheduler", "call_id": str(sequence)},
            code=None, kind="heartbeat_generation_degraded", source="state_readback")
        event["at"] = at
        self.assertTrue(self.recorder.record(event, self.home))
        directory = self.home / "heartbeat"
        directory.mkdir(exist_ok=True)
        file = directory / ("observations-" + at[:7].replace("-", "") + ".md")
        with file.open("a", encoding="utf-8") as stream:
            stream.write(f"\n## Beat {sequence} — {at}\n\n" + (body if body is not None else f"机器观察（degraded）：facts; reason={reason}") + "\n")
        return event

    def archive(self):
        return health.aggregate(self.home)

    def beat(self, mode="result", at=None):
        (self.home / "heartbeat-state.json").write_text(json.dumps({
            "sequence": 90, "last_ts": at or NOW.isoformat(), "last_mode": mode,
            "last_degraded_reason": "LLM command failed: TimeoutExpired" if mode == "degraded" else None,
            "collection_status": "available"}), encoding="utf-8")

    def snapshot(self):
        return {str(p.relative_to(self.home)): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in self.home.rglob("*") if p.is_file()}

    def view(self):
        result = health.problem_status(self.home)
        self.assertIn("assessment", result, "missing read-only classification; raw open status is not a current failure verdict")
        return result["assessment"]


class Controls(Case):
    def test_normal_archive_is_read_only_and_does_not_close_history(self):
        self.event(1)
        self.archive()
        self.beat()
        before = self.snapshot()
        result = health.problem_status(self.home)
        self.assertEqual(result["status"], "open")
        self.assertEqual(result["problems"][0]["occurrences"], 1)
        self.assertIsNone(result["problems"][0]["verification"])
        self.assertEqual(before, self.snapshot())

    def test_repeated_aggregation_does_not_duplicate_event(self):
        self.event(1)
        self.archive()
        again = self.archive()
        self.assertEqual(again["problems"][0]["occurrences"], 1)
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM history").fetchone()[0], 1)


class Projection(Case):
    def test_legacy_reasons_group_without_changing_identity_or_history(self):
        events = [self.event(1), self.event(2), self.event(3, "LLM command failed: TimeoutExpired")]
        archived = self.archive()["problems"][0]
        self.beat()
        before = self.snapshot()
        view = self.view()
        self.assertEqual(view["status"], "observed")
        groups = view["historical_unsettled"][0]["reason_groups"]
        self.assertEqual({g["reason_code"]: g["occurrences"] for g in groups},
                         {"fixed_sections_changed": 2, "provider_timeout": 1})
        self.assertEqual({e for group in groups for e in group["event_ids"]}, {e["id"] for e in events})
        self.assertTrue(all(g["sources"] for g in groups))
        self.assertEqual(view["latest_run"]["result"], "result")
        self.assertEqual(view["latest_run"]["freshness"], "fresh")
        self.assertEqual(view["verified_repairs"], [])
        self.assertEqual(health.problem_status(self.home)["problems"][0], archived)
        self.assertEqual(before, self.snapshot())

    def test_missing_log_is_unknown_not_inferred_from_current_reason(self):
        self.event(1)
        self.archive()
        next((self.home / "heartbeat").glob("*.md")).unlink()
        self.beat("degraded")
        view = self.view()
        group = view["historical_unsettled"][0]["reason_groups"][0]
        self.assertEqual(group["reason_code"], "unknown")
        self.assertEqual(group["occurrences"], 1)
        self.assertEqual(view["status"], "partial")

    def test_ambiguous_or_source_mismatch_is_unknown(self):
        event = self.event(1)
        self.archive()
        log = next((self.home / "heartbeat").glob("*.md"))
        valid = log.read_text(encoding="utf-8")
        for broken in (valid + valid.replace("self_fixed_sections_changed", "LLM command exited 1"),
                       valid.replace("Beat 1", "Beat 2"), valid.replace("reason=", "missing_reason=")):
            with self.subTest(broken=hashlib.sha256(broken.encode()).hexdigest()):
                log.write_text(broken, encoding="utf-8")
                group = self.view()["historical_unsettled"][0]["reason_groups"][0]
                self.assertEqual(group["reason_code"], "unknown")
                self.assertEqual(group["event_ids"], [event["id"]])

    def test_private_unrecognized_reason_is_not_exported(self):
        self.event(1, "PRIVATE_PROMPT /private/secret TOKEN=sentinel")
        self.archive()
        view = self.view()
        self.assertEqual(view["historical_unsettled"][0]["reason_groups"][0]["reason_code"], "unknown")
        self.assertNotIn("PRIVATE_PROMPT", json.dumps(view))
        self.assertNotIn("sentinel", json.dumps(view))

    def test_expired_future_corrupt_and_missing_state_not_current_health(self):
        self.event(1)
        self.archive()
        for age, expected in ((timedelta(hours=13), "stale"), (timedelta(hours=-1), "unknown")):
            self.beat(at=(NOW-age).isoformat())
            latest = self.view()["latest_run"]
            self.assertEqual(latest["freshness"], expected)
            self.assertEqual(latest["result"], "result")
        path = self.home / "heartbeat-state.json"
        for data in ('{broken', '[]', '{"last_ts": 3}', '{"last_mode":[]}', '{"last_mode":"result","last_ts":"2026-10-21"}'):
            path.write_text(data, encoding="utf-8")
            self.assertEqual(self.view()["latest_run"]["freshness"], "unknown")
        path.unlink()
        self.assertEqual(self.view()["latest_run"]["freshness"], "unknown")

    def test_missing_processed_row_and_corrupt_data_stay_visible(self):
        event = self.event(1)
        self.archive()
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("DELETE FROM processed WHERE id=?", (event["id"],))
        view = self.view()
        self.assertEqual(view["status"], "partial")
        row = view["historical_unsettled"][0]
        self.assertEqual(row["occurrences"], 1)
        self.assertEqual(row["unclassified_occurrences"], 1)

    def test_verified_then_reopened_is_not_currently_verified(self):
        self.event(1)
        row = self.archive()["problems"][0]
        receipt = {"status": "passed", "sourceVersion": "a"*40, "observed_at": NOW.isoformat(),
                   "generatorVersion": "sulde-life-problems-v1", "exit_code": 0,
                   "verifier_argv_sha256": "b"*64, "observation": {"before": "observed", "after": "observed"}}
        row.update(status="closed", evidence_status="verified", repair_commit="a"*40, verification=receipt)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE problems SET row=? WHERE id=?", (json.dumps(row),row["id"]))
        view = self.view()
        self.assertEqual(view["historical_unsettled"], [])
        self.assertEqual(view["verified_repairs"][0]["scope"], "legacy_problem_receipt")
        self.assertTrue(view["verified_repairs"][0]["currently_closed"])
        self.event(2, "LLM command exited 1")
        self.archive()
        view = self.view()
        self.assertEqual(len(view["historical_unsettled"]), 1)
        self.assertFalse(view["verified_repairs"][0]["currently_closed"])
        self.assertEqual(view["historical_unsettled"][0]["occurrences"], 2)

    def test_bad_receipt_does_not_become_verified_repair(self):
        self.event(1)
        row = self.archive()["problems"][0]
        row.update(repair_commit="a"*40, verification={"status": "passed", "sourceVersion": "c"*40})
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE problems SET row=? WHERE id=?", (json.dumps(row),row["id"]))
        self.assertEqual(self.view()["verified_repairs"], [])

    def test_oversized_log_is_bounded_and_no_unknown_zeroing(self):
        self.event(1)
        self.archive()
        log = next((self.home / "heartbeat").glob("*.md"))
        with log.open("ab") as stream:
            stream.write(b"x" * (1024*1024+1))
        view = self.view()
        self.assertEqual(view["status"], "partial")
        self.assertEqual(view["historical_unsettled"][0]["unclassified_occurrences"], 1)

    def test_corrupt_processed_json_does_not_erase_other_facts(self):
        event = self.event(1)
        self.archive()
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE processed SET row=? WHERE id=?", ('{bad',event["id"]))
        view = self.view()
        self.assertEqual(view["status"], "partial")
        self.assertEqual(view["historical_unsettled"][0]["occurrences"], 1)
        self.assertEqual(health.problem_status(self.home)["status"], "open")

    def test_event_budget_bounds_primary_key_reads_without_archive_scan(self):
        self.event(1)
        self.archive()
        # Bounded history may be incomplete; unrelated normal archives are never scanned.
        with closing(sqlite3.connect(self.db)) as conn, conn:
            row = json.loads(conn.execute("SELECT row FROM problems").fetchone()[0])
            row["occurrences"] = 500
            conn.execute("UPDATE problems SET row=?", (json.dumps(row),))
            conn.executemany("INSERT INTO history(problem,at,transition,evidence) VALUES (?,?,?,?)",
                [(row["id"],NOW.isoformat(),"occurred",str(i)) for i in range(499)])
            conn.executemany("INSERT INTO processed VALUES (?,?)", [("noise"+str(i),'{"error_category":"normal"}') for i in range(20000)])
        connect = sqlite3.connect
        statements = []
        def traced(*args, **kwargs):
            conn = connect(*args, **kwargs)
            conn.set_trace_callback(statements.append)
            return conn
        with mock.patch.object(sqlite3, "connect", side_effect=traced):
            view = self.view()
        self.assertEqual(view["status"], "partial")
        self.assertEqual(view["historical_unsettled"][0]["occurrences"], 500)
        self.assertEqual(view["historical_unsettled"][0]["unclassified_occurrences"], 499)
        reads = [s for s in statements if "FROM processed" in s]
        self.assertLessEqual(len(reads),128)
        self.assertTrue(all("WHERE id=" in s for s in reads))

    def test_log_permission_failure_is_explicit_and_read_only(self):
        self.event(1)
        self.archive()
        before = self.snapshot()
        original = Path.open
        def denied(path, *args, **kwargs):
            if path.name.startswith("observations-"):
                raise PermissionError("PRIVATE denied source")
            return original(path, *args, **kwargs)
        with mock.patch.object(Path, "open", new=denied):
            view = self.view()
        self.assertEqual(view["status"], "partial")
        self.assertNotIn("PRIVATE", json.dumps(view))
        self.assertEqual(before,self.snapshot())

    def test_structured_source_mismatch_cannot_use_different_beat(self):
        self.beat("degraded")
        row = self.archive()["problems"][0]
        with closing(sqlite3.connect(self.db)) as conn, conn:
            event = json.loads(conn.execute("SELECT row FROM processed WHERE id=?", (row["last_event"],)).fetchone()[0])
            event["reason_source"]["sequence"] += 1
            conn.execute("UPDATE processed SET row=? WHERE id=?",(json.dumps(event),event["id"]))
        group = self.view()["historical_unsettled"][0]["reason_groups"][0]
        self.assertEqual(group["reason_code"],"unknown")


class Producer(Case):
    def test_new_beat_carries_reason_without_raw_text_or_identity_change(self):
        self.beat("degraded")
        result = self.archive()
        problem = result["problems"][0]
        with closing(sqlite3.connect(self.db)) as conn:
            stored = json.loads(conn.execute("SELECT row FROM processed WHERE id=?", (problem["last_event"],)).fetchone()[0])
        self.assertEqual(stored["reason_code"], "provider_timeout")
        self.assertEqual(stored["reason_source"]["kind"], "heartbeat_state")
        self.assertEqual(len(stored["reason_source"]["sha256"]), 64)
        self.assertNotIn("last_degraded_reason", stored)
        again = self.archive()
        self.assertEqual(again["problems"][0]["occurrences"], 1)
        self.assertEqual(again["problems"][0]["id"], problem["id"])
        self.assertEqual(self.view()["historical_unsettled"][0]["reason_groups"][0]["reason_code"], "provider_timeout")


class ReviewBoundaries(Case):
    @unittest.skipUnless(hasattr(time, "tzset"), "POSIX timezone boundary; Windows not claimed")
    def test_legacy_month_uses_actual_producer_local_timezone(self):
        heartbeat_spec = importlib.util.spec_from_file_location("view_heartbeat", SOURCE / "scripts/kb/heartbeat.py")
        heartbeat = importlib.util.module_from_spec(heartbeat_spec)
        heartbeat_spec.loader.exec_module(heartbeat)
        previous = os.environ.get("TZ")
        try:
            os.environ["TZ"] = "Asia/Shanghai"
            time.tzset()
            at = "2026-09-30T18:30:00+00:00"
            event = self.recorder.facts(hook="heartbeat", stage="runtime",
                payload={"cwd": str(self.home), "session_id": "scheduler", "call_id": "1"},
                code=None, kind="heartbeat_generation_degraded", source="state_readback")
            event["at"] = at
            self.assertTrue(self.recorder.record(event, self.home))
            log = heartbeat.append_observation(self.home, 1, at, "机器观察（degraded）：facts; reason=self_fixed_sections_changed")
            self.assertEqual(log.name, "observations-202610.md")
            self.archive()
            view = self.view()
            self.assertEqual(view["historical_unsettled"][0]["reason_groups"][0]["reason_code"], "fixed_sections_changed")
            self.assertTrue(view["classification_complete"])
        finally:
            if previous is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = previous
            time.tzset()

    def test_bad_sequence_never_exports_raw_state_value(self):
        for value in ("PRIVATE_SEQUENCE_SENTINEL", {"private": "PRIVATE_SEQUENCE_SENTINEL"},
                      ["PRIVATE_SEQUENCE_SENTINEL"], True, 0, -1, None):
            with self.subTest(value_type=type(value).__name__):
                self.beat("degraded")
                path = self.home / "heartbeat-state.json"
                state = json.loads(path.read_text(encoding="utf-8"))
                state["sequence"] = value
                path.write_text(json.dumps(state), encoding="utf-8")
                problem = self.archive()["problems"][0]
                with closing(sqlite3.connect(self.db)) as conn:
                    raw = conn.execute("SELECT row FROM processed WHERE id=?", (problem["last_event"],)).fetchone()[0]
                self.assertNotIn("PRIVATE_SEQUENCE_SENTINEL", raw)
                self.assertIsNone(json.loads(raw)["reason_source"]["sequence"])
                self.assertEqual(self.view()["historical_unsettled"][0]["reason_groups"][0]["reason_code"], "unknown")


class Entry(Case):
    def cli(self):
        env = {k:v for k,v in os.environ.items() if not k.startswith(("SULDE_", "CODEX_", "CLAUDE_"))}
        env.update(SULDE_HOME=str(self.root), SULDE_KB_HOME=str(self.home), PYTHONDONTWRITEBYTECODE="1")
        return subprocess.run([sys.executable,"-B",str(SOURCE/"scripts/kb/life-health.py"),"--home",str(self.home),"--status"],
            env=env,text=True,encoding="utf-8", errors='replace',capture_output=True,timeout=10)

    def test_real_cli_and_domains_share_read_only_classification(self):
        self.event(1)
        self.event(2, "LLM command exited 1")
        self.archive()
        self.beat()
        before = self.snapshot()
        result = self.cli()
        self.assertEqual(result.returncode,0,result.stderr)
        cli = json.loads(result.stdout)["assessment"]
        domains = health.domains(self.home,{})["problems"]["assessment"]
        self.assertEqual(cli["historical_unsettled"],domains["historical_unsettled"])
        self.assertEqual(cli["latest_run"]["result"],"result")
        self.assertEqual(before,self.snapshot())

    def test_cold_status_does_not_create_storage(self):
        self.home.rmdir()
        result = self.cli()
        self.assertEqual(result.returncode,0,result.stderr)
        view = json.loads(result.stdout)["assessment"]
        self.assertEqual(view["status"],"unobserved")
        self.assertEqual(view["latest_run"]["freshness"],"unknown")
        self.assertFalse(self.home.exists())


if __name__ == "__main__":
    unittest.main()
