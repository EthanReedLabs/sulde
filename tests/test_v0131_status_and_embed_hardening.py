"""v0.13.1 hardening tests: AC-2 compact sulde-status + hooks ring state & AC-4 concurrent-safe mem-embed."""

from __future__ import annotations

from contextlib import closing, nullcontext, redirect_stdout
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

from sulde.loader import load_module

ROOT = Path(__file__).resolve().parents[1]
LIFE_VIEW = load_module(ROOT / "scripts" / "kb" / "life_problem_view.py", name="sulde_test_v0131_life_view")
LIFE_HEALTH = load_module(ROOT / "scripts" / "kb" / "life_health.py", name="sulde_test_v0131_life_health")
TASK_ISSUES = load_module(ROOT / "scripts" / "kb" / "task_issues.py", name="sulde_test_v0131_task_issues")
TASK_DELIVERY = load_module(ROOT / "scripts" / "kb" / "task_issue_delivery.py", name="sulde_test_v0131_task_delivery")
OP_READINESS = load_module(ROOT / "scripts" / "kb" / "operational_readiness.py", name="sulde_test_v0131_op_readiness")
STATUS = load_module(ROOT / "scripts" / "kb" / "sulde-status.py", name="sulde_test_v0131_sulde_status")
FRESHNESS = load_module(ROOT / "tools" / "kb-index" / "memory_freshness.py", name="sulde_test_v0131_mem_freshness")
MEMORY = FRESHNESS._MEMORY
STATUS_SCRIPT = ROOT / "scripts" / "kb" / "sulde-status.py"


def _tree_state(root: Path) -> dict[str, tuple[object, ...]]:
    state: dict[str, tuple[object, ...]] = {}
    for path in [root, *sorted(root.rglob("*"))]:
        stat = path.lstat()
        entry: tuple[object, ...] = (stat.st_mode, stat.st_ino, stat.st_mtime_ns)
        if path.is_file():
            entry += (hashlib.sha256(path.read_bytes()).hexdigest(),)
        state[str(path.relative_to(root))] = entry
    return state


def _seed_large_problem_ledger(home: Path, project: Path, base_time: datetime) -> dict[str, int]:
    """Populate a realistic heavy ledger (> 64 KB raw JSON) with legacy problems and task issues."""
    target = TASK_DELIVERY.target_from_payload({
        "client": "test-cli", "cwd": str(project),
        "session_id": "v0131-sess", "task_id": "v0131-task", "task_version": "v1", "call_id": "c-1",
    })
    proof_file = project / "proof.json"
    proof_file.write_text('{"verified": true}\n', encoding="utf-8")
    proof_sha = hashlib.sha256(proof_file.read_bytes()).hexdigest()
    proof_refs = [
        {"kind": "readback", "path": "proof.json", "sha256": proof_sha, "record_id": f"rec-{k}"}
        for k in range(5)
    ]
    open_issues = 8
    closed_issues = 4
    long_summary = "Diagnostic task issue summary " + ("detail-segment " * 20)
    for idx in range(open_issues + closed_issues):
        ts_val = (base_time - timedelta(minutes=(open_issues + closed_issues - idx))).isoformat()
        with mock.patch.object(TASK_ISSUES, "_now", return_value=ts_val):
            rec = TASK_ISSUES.record_issue(
                home, target=target, request_id=f"issue-req-{idx:02d}",
                kind="execution_failure", invariant="tool_result_reported_failure",
                summary=f"[{idx:02d}] {long_summary}",
                source_version="fixture-v0131",
                evidence=proof_refs,
            )["issue"]
            if idx >= open_issues:
                TASK_ISSUES.record_disposition(
                    home, target=rec["target"], issue_id=rec["id"], occurrence_id=rec["occurrence_id"],
                    request_id=f"disp-req-{idx:02d}", state="reviewed", assessment="agent_supported",
                    summary="Disposition notes " + ("verified-context " * 20),
                    evidence=[proof_refs[0]], root=project,
                )

    # Seed legacy open/closed problems + dense history/processed rows with >3 event_ids & >3 sources.
    open_legacy = 8
    closed_legacy = 32
    with closing(LIFE_HEALTH.connect(home)) as conn, conn:
        for idx in range(open_legacy):
            pid = f"a-legacy-open-{idx:02d}"
            last_seen = (base_time - timedelta(minutes=20 - idx)).isoformat()
            events_for_problem = 12 if idx < 4 else 2
            row = {
                "id": pid, "status": "open", "error_category": "heartbeat_generation_degraded",
                "occurrences": events_for_problem, "first_seen": (base_time - timedelta(hours=5)).isoformat(),
                "last_seen": last_seen, "evidence_status": "observed",
                "evidence": {"raw_blob": "X" * 3500},
                "disposition": {"notes": "N" * 1500},
                "repair_commit": None, "verification": None,
            }
            conn.execute("INSERT OR REPLACE INTO problems VALUES (?, ?)", (pid, json.dumps(row, sort_keys=True)))
            for seq in range(1, events_for_problem + 1):
                ev_id = f"ev-{idx:02d}-{seq:03d}"
                call_id = hashlib.sha256(str(seq).encode()).hexdigest()
                source_sha = hashlib.sha256(f"state-{idx}-{seq}".encode()).hexdigest()
                event = {
                    "id": ev_id, "fingerprint": pid, "at": last_seen, "call_id": call_id,
                    "error_category": "heartbeat_generation_degraded",
                    "reason_code": "provider_timeout",
                    "reason_source": {"kind": "heartbeat_state", "sha256": source_sha, "sequence": seq},
                }
                conn.execute("INSERT OR REPLACE INTO processed VALUES (?, ?)", (ev_id, json.dumps(event, sort_keys=True)))
                conn.execute(
                    "INSERT INTO history(problem, at, transition, evidence) VALUES (?, ?, ?, ?)",
                    (pid, last_seen, "discovered" if seq == 1 else "occurred", ev_id),
                )
        for idx in range(closed_legacy):
            pid = f"z-legacy-closed-{idx:02d}"
            last_seen = (base_time - timedelta(hours=10 + idx)).isoformat()
            row = {
                "id": pid, "status": "closed", "error_category": "nonzero_exit",
                "occurrences": 3, "first_seen": last_seen, "last_seen": last_seen,
                "evidence_status": "verified", "evidence": {"raw_blob": "C" * 3500},
                "disposition": {"notes": "closed-detail-" + "Z" * 1200},
                "repair_commit": None, "verification": None,
            }
            conn.execute("INSERT OR REPLACE INTO problems VALUES (?, ?)", (pid, json.dumps(row, sort_keys=True)))
    return {
        "total_problems": open_issues + closed_issues + open_legacy + closed_legacy,
        "open_problems": open_issues + open_legacy,
        "closed_problems": closed_issues + closed_legacy,
        "total_task_issues": open_issues + closed_issues,
    }


def _seed_memory_db(home: Path, count: int, *, prefix: str = "seed") -> Path:
    db_path = MEMORY.initialize(home / "memory.db")
    with closing(MEMORY.connect(db_path)) as conn:
        conn.execute("PRAGMA journal_mode = DELETE")
        for idx in range(count):
            MEMORY.add_entry(
                conn, project="v0131-demo", session_id=f"agy:{prefix}-{idx}", source_host="agy",
                role="user" if idx % 2 == 0 else "assistant",
                content=f"Memory item {prefix}-{idx} verifying transaction-external vector materialization and concurrency.",
                ts=f"2026-12-02T10:{idx % 60:02d}:00+00:00",
            )
        conn.commit()
    return db_path


class CompactStatusAndHooksRingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-v0131-status-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "kb"
        self.home.mkdir()
        self.project = self.root / "project"
        self.project.mkdir()
        self.now = datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc)
        self.counts = _seed_large_problem_ledger(self.home, self.project, self.now)
        (self.home / "notify-log.jsonl").write_text(
            json.dumps({"ts": "2026-12-02T11:00:00+00:00", "message": "fixture", "cwd": str(self.project)}) + "\n",
            encoding="utf-8",
        )
        self.env = {
            **os.environ,
            "SULDE_HOME": str(self.root / "runtime"),
            "SULDE_RUNTIME_ROOT": str(self.root / "runtime"),
            "SULDE_KB_HOME": str(self.home),
            "SULDE_TEST_MODE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "SULDE_CLAUDE_PROJECTS_HOME": str(self.root / "projects"),
        }

    def test_problem_status_and_assessment_compact_vs_default_full(self) -> None:
        full = LIFE_HEALTH.problem_status(self.home)
        self.assertEqual(len(full["problems"]), self.counts["total_problems"])
        self.assertNotIn("problems_truncated", full)
        self.assertNotIn("task_issues_truncated", full["assessment"])
        full_first_group = full["assessment"]["historical_unsettled"][0]["reason_groups"][0]
        self.assertEqual(len(full_first_group["event_ids"]), 12)
        self.assertNotIn("event_ids_truncated", full_first_group)
        self.assertEqual(len(full["assessment"]["task_issues"]), self.counts["total_task_issues"])
        self.assertIn("evidence", full["assessment"]["task_issues"][0])

        compact = LIFE_HEALTH.problem_status(self.home, compact=True)
        self.assertEqual(compact["problems_total"], self.counts["total_problems"])
        self.assertEqual(compact["problems_open"], self.counts["open_problems"])
        self.assertEqual(compact["problems_closed"], self.counts["closed_problems"])
        self.assertEqual(compact["problems_truncated"], True)
        self.assertEqual(len(compact["problems"]), 5)
        self.assertTrue(all(item["status"] == "open" for item in compact["problems"]))
        self.assertEqual(
            compact["problems"],
            sorted(compact["problems"], key=lambda r: (str(r["last_seen"]), str(r["id"])), reverse=True),
        )
        expected_problem_keys = {"id", "status", "error_category", "occurrences", "first_seen", "last_seen", "evidence_status"}
        for item in compact["problems"]:
            self.assertEqual(set(item.keys()), expected_problem_keys)
            self.assertNotIn("evidence", item)
            self.assertNotIn("disposition", item)

        view = compact["assessment"]
        dense_item = next(x for x in view["historical_unsettled"] if x["problem_id"] == "a-legacy-open-00")
        dense_group = dense_item["reason_groups"][0]
        self.assertEqual(len(dense_group["event_ids"]), 3)
        self.assertEqual(dense_group["event_ids_total"], 12)
        self.assertEqual(dense_group["event_ids_truncated"], True)
        self.assertEqual(len(dense_group["sources"]), 3)
        self.assertEqual(dense_group["sources_total"], 12)

        small_item = next(x for x in view["historical_unsettled"] if x["problem_id"] == "a-legacy-open-04")
        small_group = small_item["reason_groups"][0]
        self.assertEqual(len(small_group["event_ids"]), 2)
        self.assertEqual(small_group["event_ids_total"], 2)
        self.assertEqual(small_group["event_ids_truncated"], False)

        self.assertEqual(view["task_issues_total"], self.counts["total_task_issues"])
        self.assertEqual(view["task_issues_truncated"], True)
        self.assertEqual(len(view["task_issues"]), 5)
        self.assertTrue(all(item["status"] == "open" for item in view["task_issues"]))
        expected_issue_keys = {
            "problem_id", "status", "kind", "occurrences", "first_seen", "last_seen",
            "summary", "identity_scope", "reference_validity", "independently_verified", "scope",
        }
        for issue in view["task_issues"]:
            self.assertEqual(set(issue.keys()), expected_issue_keys)
            self.assertLessEqual(len(issue["summary"]), 160)
            self.assertNotIn("evidence", issue)
            self.assertNotIn("delivery", issue)
            self.assertNotIn("disposition", issue)

    def test_status_cli_default_compact_under_32kb_verbose_full_and_cursor_hit_zero_replay(self) -> None:
        # Advance event projection cache cursor once with writable --json run.
        warm = subprocess.run(
            [sys.executable, "-B", str(STATUS_SCRIPT), "--json", "--home", str(self.home)],
            env=self.env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        )
        self.assertEqual(warm.returncode, 1, warm.stderr + warm.stdout)

        before = _tree_state(self.root)
        compact_proc = subprocess.run(
            [sys.executable, "-B", str(STATUS_SCRIPT), "--json", "--read-only", "--home", str(self.home)],
            env=self.env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        )
        self.assertEqual(compact_proc.returncode, 1, compact_proc.stderr + compact_proc.stdout)
        self.assertEqual(_tree_state(self.root), before)

        verbose_proc = subprocess.run(
            [sys.executable, "-B", str(STATUS_SCRIPT), "--json", "--read-only", "--verbose", "--home", str(self.home)],
            env=self.env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        )
        self.assertEqual(verbose_proc.returncode, 1, verbose_proc.stderr + verbose_proc.stdout)
        self.assertEqual(_tree_state(self.root), before)

        compact_bytes = len(compact_proc.stdout.encode("utf-8"))
        verbose_bytes = len(verbose_proc.stdout.encode("utf-8"))
        self.assertLess(compact_bytes, 32_768)
        self.assertGreater(verbose_bytes, 65_536)

        compact_payload = json.loads(compact_proc.stdout)
        verbose_payload = json.loads(verbose_proc.stdout)
        self.assertEqual(set(compact_payload.keys()), set(verbose_payload.keys()))
        self.assertEqual(
            set(compact_payload["health_domains"].keys()),
            set(verbose_payload["health_domains"].keys()),
        )
        self.assertEqual(compact_payload["event_summary_cache_status"], "hit")
        self.assertEqual(compact_payload["event_summary_rows_replayed"], 0)
        self.assertEqual(compact_payload["health_domains"]["problems"]["problems_truncated"], True)
        self.assertEqual(len(compact_payload["health_domains"]["problems"]["problems"]), 5)
        self.assertEqual(
            len(verbose_payload["health_domains"]["problems"]["problems"]),
            self.counts["total_problems"],
        )

    def test_hooks_transport_summary_ring_states(self) -> None:
        now = self.now
        idle_rows = [{"at": (now - timedelta(hours=3)).isoformat()}, {"at": (now - timedelta(hours=2)).isoformat()}]
        wrapped_idle = LIFE_HEALTH.transport_summary({"status": "saturated", "rows": idle_rows, "blind_spots": []}, 2048, now_dt=now)
        self.assertEqual(wrapped_idle["status"], "saturated")
        self.assertEqual(wrapped_idle["delivery_coverage"], "incomplete")
        self.assertEqual(wrapped_idle["ring_state"], "wrapped_idle")
        self.assertEqual(wrapped_idle["active_congestion"], False)
        self.assertEqual(wrapped_idle["newest_age_seconds"], 7200)

        hot_rows = [{"at": (now - timedelta(minutes=10)).isoformat()}, {"at": (now - timedelta(seconds=120)).isoformat()}]
        active_sat = LIFE_HEALTH.transport_summary({"status": "saturated", "rows": hot_rows, "blind_spots": []}, 2048, now_dt=now)
        self.assertEqual(active_sat["ring_state"], "active_saturation")
        self.assertEqual(active_sat["active_congestion"], True)
        self.assertEqual(active_sat["newest_age_seconds"], 120)

        bad_sat = LIFE_HEALTH.transport_summary({"status": "saturated", "rows": [{"at": "invalid-ts"}], "blind_spots": []}, 2048, now_dt=now)
        self.assertEqual(bad_sat["ring_state"], "active_saturation")
        self.assertEqual(bad_sat["active_congestion"], True)
        self.assertIsNone(bad_sat["newest_age_seconds"])

        obs_active = LIFE_HEALTH.transport_summary({"status": "observed", "rows": [{"at": (now - timedelta(seconds=45)).isoformat()}]}, 2048, now_dt=now)
        self.assertEqual(obs_active["ring_state"], "active")
        self.assertEqual(obs_active["active_congestion"], False)
        self.assertEqual(obs_active["newest_age_seconds"], 45)

        obs_idle_old = LIFE_HEALTH.transport_summary({"status": "observed", "rows": [{"at": (now - timedelta(hours=2)).isoformat()}]}, 2048, now_dt=now)
        self.assertEqual(obs_idle_old["ring_state"], "idle")
        self.assertEqual(obs_idle_old["active_congestion"], False)
        self.assertEqual(obs_idle_old["newest_age_seconds"], 7200)

        obs_idle_empty = LIFE_HEALTH.transport_summary({"status": "observed", "rows": []}, 2048, now_dt=now)
        self.assertEqual(obs_idle_empty["ring_state"], "idle")
        self.assertEqual(obs_idle_empty["active_congestion"], False)
        self.assertIsNone(obs_idle_empty["newest_age_seconds"])

        unknown = LIFE_HEALTH.transport_summary({"status": "unavailable", "rows": []}, 2048, now_dt=now)
        self.assertEqual(unknown["ring_state"], "unknown")
        self.assertEqual(unknown["active_congestion"], False)
        self.assertIsNone(unknown["newest_age_seconds"])

    def test_operational_readiness_runs_probe_and_digest_in_parallel(self) -> None:
        runtime_root = self.root / "rt"
        runtime_root.mkdir()
        (runtime_root / "scripts" / "kb").mkdir(parents=True)
        (runtime_root / "scripts" / "kb" / "guardian_advisory.py").write_text("# fixture\n", encoding="utf-8")
        probe_result = {
            "status": "degraded", "probe_status": "unobserved", "reasons": ["scheduler_probe_not_injected"],
            "managed": 0, "loaded": None, "disabled_labels": [], "missing_labels": [], "missing_observed": False,
            "failed_labels": {}, "retired_loaded_labels": [], "inventory_sha256": "0" * 64, "authority": "test",
        }
        barrier = threading.Barrier(2, timeout=2.0)

        def slow_probe(_home: Path) -> dict[str, object]:
            barrier.wait()
            return probe_result

        def slow_digest(_root: Path) -> str:
            barrier.wait()
            return "a" * 64

        with mock.patch.dict(os.environ, {"SULDE_RUNTIME_ROOT": str(runtime_root), "SULDE_TEST_MODE": "1"}), \
             mock.patch.object(OP_READINESS, "scheduler_process_projection", side_effect=slow_probe), \
             mock.patch.object(OP_READINESS, "runtime_tree_digest", side_effect=slow_digest):
            projected = OP_READINESS.project(self.home, provider="codex")
        self.assertEqual(projected["scheduler_readiness"]["process_probe"], probe_result)
        self.assertEqual(projected["artifact_generation_readiness"]["runtime_tree_sha256"], "a" * 64)
        self.assertEqual(projected["readiness_scope"], "scheduler")

    def test_status_collect_runs_independent_readers_in_parallel(self) -> None:
        collect_barrier = threading.Barrier(3, timeout=2.0)

        def _wait_and_return(value):
            def _fn(*_args, **_kwargs):
                collect_barrier.wait()
                return value
            return _fn

        fake_op = {
            "schema": "sulde-operational-readiness-v1", "status": "ready",
            "scheduler_readiness": {"status": "ready"}, "host_readiness": {},
        }
        prev_home = os.environ.get("SULDE_KB_HOME")
        os.environ["SULDE_KB_HOME"] = str(self.home)
        try:
            with mock.patch.object(STATUS, "operational_readiness_projection", side_effect=_wait_and_return(fake_op)), \
                 mock.patch.object(STATUS, "verify_launcher_installation", side_effect=_wait_and_return({"healthy": True, "spec_version": 1, "issues": []})), \
                 mock.patch.object(STATUS, "read_fleet_summary", side_effect=_wait_and_return({"fleet_running": 0, "fleet_stalled": 0, "worktree_conflicts": 0})):
                collected = STATUS.collect(read_only=True, verbose=False)
        finally:
            if prev_home is None:
                os.environ.pop("SULDE_KB_HOME", None)
            else:
                os.environ["SULDE_KB_HOME"] = prev_home
        problems_domain = collected["health_domains"]["problems"]
        self.assertEqual(problems_domain["problems_truncated"], True)
        self.assertEqual(problems_domain["problems_total"], self.counts["total_problems"])
        self.assertEqual(len(problems_domain["problems"]), 5)
        self.assertEqual(collected["launcher_contract_healthy"], True)
        self.assertEqual(collected["event_rows_total"], 1)


class EmbedConcurrencyAndBoundedBatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-v0131-embed-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "kb"
        self.home.mkdir()

    def test_embed_pending_materializes_outside_transaction_and_never_blocks_readonly_readers(self) -> None:
        db_path = _seed_memory_db(self.home, 8)
        in_tx_observations: list[bool] = []
        inference_started = threading.Event()
        inference_done = threading.Event()
        reader_errors: list[str] = []
        reader_counts: list[int] = []

        class SlowLazyGeneratorModel:
            def __init__(self, conn: sqlite3.Connection) -> None:
                self._conn = conn

            def embed(self, texts: list[str]):
                inference_started.set()
                for idx, text in enumerate(texts):
                    in_tx_observations.append(bool(self._conn.in_transaction))
                    if idx in (0, 3):
                        time.sleep(0.20)  # Exceeds connect_readonly(timeout=0.25) if write lock were held
                    yield [float(len(text) % 11 + 1), 0.25, 0.5, 1.0]
                inference_done.set()

        def concurrent_reader() -> None:
            inference_started.wait(timeout=2.0)
            while not inference_done.is_set():
                try:
                    with closing(MEMORY.connect_readonly(db_path)) as ro:
                        cnt = ro.execute("SELECT COUNT(*) FROM mem_entries").fetchone()[0]
                        fts_cnt = ro.execute("SELECT COUNT(*) FROM mem_fts").fetchone()[0]
                        reader_counts.append(int(cnt) + int(fts_cnt))
                except sqlite3.Error as exc:
                    reader_errors.append(f"{type(exc).__name__}: {exc}")
                time.sleep(0.02)

        seg_ctx = nullcontext() if importlib.util.find_spec("jieba") else mock.patch.object(MEMORY, "segmented", side_effect=MEMORY.capture_terms)
        with mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(self.home)}), seg_ctx:
            conn = MEMORY.connect(db_path)
            reader = threading.Thread(target=concurrent_reader, daemon=True)
            reader.start()
            try:
                embedded = MEMORY.embed_pending(conn, limit=8, model=SlowLazyGeneratorModel(conn))
            finally:
                inference_done.set()
                reader.join(timeout=3.0)
                conn.close()

        self.assertEqual(embedded, 8)
        self.assertEqual(in_tx_observations, [False] * 8)
        self.assertEqual(reader_errors, [])
        self.assertGreaterEqual(len(reader_counts), 3)
        with closing(sqlite3.connect(db_path)) as check_conn:
            self.assertEqual(check_conn.execute("SELECT COUNT(*) FROM mem_vectors").fetchone()[0], 8)
            self.assertEqual(check_conn.execute("SELECT COUNT(*) FROM mem_entries WHERE embedded = 1").fetchone()[0], 8)

    def test_freshness_yield_seconds_clamping_and_per_batch_timeout_guard(self) -> None:
        _seed_memory_db(self.home, 10)
        sleep_calls: list[float] = []

        class FastModel:
            def embed(self, texts: list[str]):
                return [[1.0, 0.5, 0.25, 0.75] for _ in texts]

        seg_ctx = nullcontext() if importlib.util.find_spec("jieba") else mock.patch.object(MEMORY, "segmented", side_effect=MEMORY.capture_terms)
        with seg_ctx, mock.patch.object(FRESHNESS.time, "sleep", side_effect=sleep_calls.append):
            r_fast = FRESHNESS.embed_pending_bounded(
                self.home, batch_size=2, max_items=6, max_seconds=10.0, yield_seconds=0.04, model=FastModel(),
            )
        self.assertEqual(r_fast["status"], "ok")
        self.assertEqual(r_fast["embedded"], 6)
        self.assertEqual(r_fast["batches_completed"], 3)
        self.assertEqual(r_fast["yield_seconds"], 0.04)
        self.assertEqual(sleep_calls, [0.04, 0.04])

        # Slow batch (0.30s) inside max_seconds=0.50 stops after batch 1 instead of overrunning.
        class SlowBatchModel:
            def embed(self, texts: list[str]):
                time.sleep(0.30)
                return [[1.0, 0.5, 0.25, 0.75] for _ in texts]

        started = time.perf_counter()
        with seg_ctx:
            r_guard = FRESHNESS.embed_pending_bounded(
                self.home, batch_size=2, max_items=4, max_seconds=0.5, yield_seconds=0.05, model=SlowBatchModel(),
            )
        elapsed = time.perf_counter() - started
        self.assertEqual(r_guard["status"], "ok")
        self.assertEqual(r_guard["embedded"], 2)
        self.assertEqual(r_guard["batches_completed"], 1)
        self.assertEqual(r_guard["remaining_pending"], 2)
        self.assertEqual(r_guard["stop_reason"], "time_budget_reached")
        self.assertLess(elapsed, 0.55)

        # Yield clamping: negative -> 0.0, oversized -> 5.0 (no sleep when draining in 1 batch).
        with seg_ctx:
            r_clamped = FRESHNESS.embed_pending_bounded(
                self.home, batch_size=4, max_items=2, max_seconds=10.0, yield_seconds=99.0, model=FastModel(),
            )
        self.assertEqual(r_clamped["yield_seconds"], 5.0)
        self.assertEqual(r_clamped["embedded"], 2)
        self.assertEqual(r_clamped["remaining_pending"], 0)

    def test_memory_cli_embed_pending_preserves_legacy_output_and_supports_batched_json(self) -> None:
        _seed_memory_db(self.home, 7)

        class StubModel:
            def embed(self, texts: list[str]):
                return [[1.0, 0.5, 0.25, 0.75] for _ in texts]

        seg_ctx = nullcontext() if importlib.util.find_spec("jieba") else mock.patch.object(MEMORY, "segmented", side_effect=MEMORY.capture_terms)
        with mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(self.home)}), \
             mock.patch.object(MEMORY, "_model", return_value=StubModel()), seg_ctx:
            # 1. Legacy stdout format: embedded={count}
            buf_legacy = io.StringIO()
            with mock.patch.object(sys, "argv", ["memory.py", "embed-pending", "--limit", "4", "--batch-size", "2", "--yield-seconds", "0"]), \
                 redirect_stdout(buf_legacy):
                rc1 = MEMORY.main()
            self.assertEqual(rc1, 0)
            self.assertEqual(buf_legacy.getvalue().strip(), "embedded=4")

            # 2. Structured JSON output drains remaining 3 entries cleanly
            buf_json = io.StringIO()
            with mock.patch.object(sys, "argv", ["memory.py", "embed-pending", "--batch-size", "2", "--max-seconds", "30", "--yield-seconds", "0.01", "--json"]), \
                 redirect_stdout(buf_json):
                rc2 = MEMORY.main()
            self.assertEqual(rc2, 0)
            payload = json.loads(buf_json.getvalue())
            self.assertEqual(payload["status"], "ok")
            self.assertEqual(payload["embedded"], 3)
            self.assertEqual(payload["batches_completed"], 2)
            self.assertEqual(payload["remaining_pending"], 0)
            self.assertEqual(payload["stop_reason"], "drained")
            self.assertEqual(payload["yield_seconds"], 0.01)

            # 3. memory_freshness CLI embed-batch accepts --yield-seconds and returns receipt JSON
            _seed_memory_db(self.home, 2, prefix="cli-batch")
            buf_batch = io.StringIO()
            with redirect_stdout(buf_batch):
                rc3 = FRESHNESS.main([
                    "embed-batch", "--home", str(self.home),
                    "--batch-size", "2", "--max-items", "4", "--max-seconds", "15",
                    "--yield-seconds", "0.02", "--json",
                ])
            self.assertEqual(rc3, 0)
            batch_payload = json.loads(buf_batch.getvalue())
            self.assertEqual(batch_payload["status"], "ok")
            self.assertEqual(batch_payload["embedded"], 2)
            self.assertEqual(batch_payload["yield_seconds"], 0.02)
            self.assertEqual(batch_payload["embed_threads"], FRESHNESS.DEFAULT_BATCH_EMBED_THREADS)
            self.assertEqual(batch_payload["remaining_pending"], 0)

    def test_resolve_embed_threads_positive_clamping_and_invalid_fallbacks(self) -> None:
        self.assertEqual(FRESHNESS.DEFAULT_BATCH_EMBED_THREADS, 2)
        self.assertEqual(FRESHNESS.MAX_EMBED_THREADS, 16)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SULDE_EMBED_THREADS", None)
            self.assertEqual(FRESHNESS.resolve_embed_threads(), 2)
            self.assertEqual(MEMORY._resolve_embed_threads(), 2)
        for env_val, expected in (("1", 1), ("4", 4), (" 6 ", 6), ("16", 16), ("99", 16)):
            with mock.patch.dict(os.environ, {"SULDE_EMBED_THREADS": env_val}):
                self.assertEqual(FRESHNESS.resolve_embed_threads(), expected)
                self.assertEqual(MEMORY._resolve_embed_threads(), expected)
        for bad_env in ("", "   ", "0", "-3", "abc", "True", "--3", "2.5"):
            with mock.patch.dict(os.environ, {"SULDE_EMBED_THREADS": bad_env}):
                self.assertEqual(FRESHNESS.resolve_embed_threads(), 2, bad_env)
                self.assertEqual(MEMORY._resolve_embed_threads(), 2, bad_env)
        for bad_raw in (True, False, 0, -5, "", "0", "-3", "abc", 3.5):
            self.assertEqual(FRESHNESS.resolve_embed_threads(bad_raw), 2, repr(bad_raw))
            self.assertEqual(MEMORY._resolve_embed_threads(bad_raw), 2, repr(bad_raw))
        self.assertEqual(FRESHNESS.resolve_embed_threads(5), 5)
        self.assertEqual(FRESHNESS.resolve_embed_threads(99), 16)

    def test_model_passes_threads_isolates_cache_and_falls_back_on_type_error(self) -> None:
        calls: list[dict[str, object]] = []

        class ThreadAwareTextEmbedding:
            def __init__(self, *, model_name: str, cache_dir: str, local_files_only: bool = False, threads: int | None = None) -> None:
                calls.append({
                    "model_name": model_name, "cache_dir": cache_dir,
                    "local_files_only": local_files_only, "threads": threads,
                })
                self.threads = threads

        fake_mod = types.SimpleNamespace(TextEmbedding=ThreadAwareTextEmbedding)
        with mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(self.home)}), \
             mock.patch.dict(sys.modules, {"fastembed": fake_mod}), \
             mock.patch.dict(MEMORY._MODEL_CACHE, {}, clear=True):
            m_none = MEMORY._model()
            m_two = MEMORY._model(threads=2)
            m_two_cached = MEMORY._model(threads=2)
            m_four = MEMORY._model(threads=4)
        self.assertIs(m_two, m_two_cached)
        self.assertIsNot(m_none, m_two)
        self.assertIsNot(m_two, m_four)
        self.assertEqual([c["threads"] for c in calls], [None, 2, 4])

        # Legacy/fake TextEmbedding without threads= kwarg raises TypeError -> graceful fallback.
        offline_calls: list[dict[str, object]] = []

        class LegacyOfflineTextEmbedding:
            def __init__(self, *, model_name: str, cache_dir: str, local_files_only: bool = False) -> None:
                offline_calls.append({"model_name": model_name, "local_files_only": local_files_only})

        offline_mod = types.SimpleNamespace(TextEmbedding=LegacyOfflineTextEmbedding)
        with mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(self.home)}), \
             mock.patch.dict(sys.modules, {"fastembed": offline_mod}), \
             mock.patch.dict(MEMORY._MODEL_CACHE, {}, clear=True):
            m_offline = MEMORY._model(threads=2)
        self.assertIsInstance(m_offline, LegacyOfflineTextEmbedding)
        self.assertEqual(offline_calls, [{"model_name": MEMORY.MODEL_NAME, "local_files_only": True}])

        legacy_calls: list[dict[str, object]] = []

        class LegacyTextEmbedding:
            def __init__(self, *, model_name: str, cache_dir: str, local_files_only: bool = False) -> None:
                legacy_calls.append({"local_files_only": local_files_only})
                if local_files_only:
                    raise ValueError("offline cache missing")

        legacy_mod = types.SimpleNamespace(TextEmbedding=LegacyTextEmbedding)
        with mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(self.home)}), \
             mock.patch.dict(sys.modules, {"fastembed": legacy_mod}), \
             mock.patch.dict(MEMORY._MODEL_CACHE, {}, clear=True):
            m_legacy = MEMORY._model(allow_download=True, threads=2)
        self.assertIsInstance(m_legacy, LegacyTextEmbedding)
        self.assertEqual(legacy_calls, [{"local_files_only": True}, {"local_files_only": False}])

        # Unrelated TypeError when threads=None must propagate instead of being swallowed.
        broken_mod = types.SimpleNamespace(TextEmbedding=mock.Mock(side_effect=TypeError("bad ctor")))
        with mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(self.home)}), \
             mock.patch.dict(sys.modules, {"fastembed": broken_mod}), \
             mock.patch.dict(MEMORY._MODEL_CACHE, {}, clear=True):
            with self.assertRaises(TypeError):
                MEMORY._model()

    def test_embed_threads_receipt_and_omp_num_threads_preserves_explicit_override(self) -> None:
        _seed_memory_db(self.home, 6, prefix="threads")
        observed_threads: list[int | None] = []
        observed_omp: list[str | None] = []

        class CapturingTextEmbedding:
            def __init__(self, *, model_name: str, cache_dir: str, local_files_only: bool = False, threads: int | None = None) -> None:
                observed_threads.append(threads)
                observed_omp.append(os.environ.get("OMP_NUM_THREADS"))

            def embed(self, texts: list[str]):
                return [[0.5, 0.25, 0.75, 1.0] for _ in texts]

        fake_mod = types.SimpleNamespace(TextEmbedding=CapturingTextEmbedding)
        seg_ctx = nullcontext() if importlib.util.find_spec("jieba") else mock.patch.object(MEMORY, "segmented", side_effect=MEMORY.capture_terms)

        # 1. Explicit OMP_NUM_THREADS is preserved; SULDE_EMBED_THREADS=4 propagates to model & receipt.
        with mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(self.home), "SULDE_EMBED_THREADS": "4", "OMP_NUM_THREADS": "7"}), \
             mock.patch.dict(sys.modules, {"fastembed": fake_mod}), \
             mock.patch.dict(MEMORY._MODEL_CACHE, {}, clear=True), seg_ctx:
            r1 = FRESHNESS.embed_pending_bounded(self.home, batch_size=2, max_items=2, max_seconds=10.0, yield_seconds=0.0)
            self.assertEqual(os.environ.get("OMP_NUM_THREADS"), "7")
        self.assertEqual(r1["status"], "ok")
        self.assertEqual(r1["embedded"], 2)
        self.assertEqual(r1["embed_threads"], 4)
        self.assertEqual(observed_threads[-1], 4)
        self.assertEqual(observed_omp[-1], "7")

        # 2. Unset OMP_NUM_THREADS defaults to resolved thread cap; CLI --threads & --json expose embed_threads.
        env_no_omp = {k: v for k, v in os.environ.items() if k not in {"OMP_NUM_THREADS", "SULDE_EMBED_THREADS"}}
        env_no_omp["SULDE_KB_HOME"] = str(self.home)
        with mock.patch.dict(os.environ, env_no_omp, clear=True), \
             mock.patch.dict(sys.modules, {"fastembed": fake_mod}), \
             mock.patch.dict(MEMORY._MODEL_CACHE, {}, clear=True), seg_ctx:
            buf_cli = io.StringIO()
            with mock.patch.object(sys, "argv", ["memory.py", "embed-pending", "--limit", "2", "--batch-size", "2", "--yield-seconds", "0", "--json"]), \
                 redirect_stdout(buf_cli):
                rc = MEMORY.main()
            self.assertEqual(rc, 0)
            self.assertEqual(os.environ.get("OMP_NUM_THREADS"), "2")
            cli_payload = json.loads(buf_cli.getvalue())
            self.assertEqual(cli_payload["embed_threads"], 2)
            self.assertEqual(cli_payload["embedded"], 2)

            buf_batch = io.StringIO()
            with redirect_stdout(buf_batch):
                rc_b = FRESHNESS.main([
                    "embed-batch", "--home", str(self.home),
                    "--batch-size", "2", "--max-items", "2", "--yield-seconds", "0",
                    "--threads", "99", "--json",
                ])
            self.assertEqual(rc_b, 0)
            batch_payload = json.loads(buf_batch.getvalue())
            self.assertEqual(batch_payload["embed_threads"], 16)
            self.assertEqual(batch_payload["embedded"], 2)
        self.assertEqual(observed_threads[-2:], [2, 16])
        self.assertEqual(observed_omp[-2], "2")


if __name__ == "__main__":
    unittest.main()
