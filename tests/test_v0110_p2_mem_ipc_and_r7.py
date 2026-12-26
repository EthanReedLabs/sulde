"""v0.11.0 P2 tests: sulde-mem-recall-ipc-v1, SQLite FTS5 fast path, adoption loop, and R7 freshness."""

from __future__ import annotations

from contextlib import closing, nullcontext
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import sqlite3
import tempfile
import threading
import unittest
from unittest import mock

from sulde.loader import load_module
from sulde.storage.routing import Target

ROOT = Path(__file__).resolve().parents[1]
IPC = load_module(ROOT / "hooks" / "lib" / "mem_recall_ipc.py", name="sulde_test_p2_mem_recall_ipc")
MEM_RECALL = load_module(ROOT / "hooks" / "lib" / "mem_recall.py", name="sulde_test_p2_mem_recall")
MEM_CAPTURE = load_module(ROOT / "hooks" / "lib" / "mem_capture.py", name="sulde_test_p2_mem_capture")
FRESHNESS = load_module(ROOT / "tools" / "kb-index" / "memory_freshness.py", name="sulde_test_p2_memory_freshness")
MEMORY = FRESHNESS._MEMORY
BRIDGE = load_module(ROOT / "scripts" / "kb" / "freshness_health.py", name="sulde_test_p2_freshness_health")


def _seed_memory_db(home: Path, rows: list[dict[str, str]]) -> Path:
    db_path = MEMORY.initialize(home / "memory.db")
    with closing(MEMORY.connect(db_path)) as conn:
        for row in rows:
            MEMORY.add_entry(
                conn, project=row.get("project", "demo"), session_id=row.get("session_id", "agy:hist-1"),
                source_host=row.get("source_host", "agy"), role=row.get("role", "assistant"),
                content=row["content"], ts=row.get("ts", "2026-11-30T08:00:00Z"), source=row.get("source"),
            )
        conn.commit()
    return db_path


class FakeEmbedder:
    """Deterministic local embedder with optional interrupt trigger on batch N."""

    def __init__(self, *, interrupt_on_call: int | None = None) -> None:
        self.calls = 0
        self.interrupt_on_call = interrupt_on_call

    def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls += 1
        if self.interrupt_on_call is not None and self.calls == self.interrupt_on_call:
            raise KeyboardInterrupt("synthetic batch interrupt")
        return [[float(len(t) % 7 + 1), 0.5, 0.25, 1.0] for t in texts]


class MemRecallIpcContractAndTransportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-p2-ipc-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "kb"
        self.home.mkdir()

    def test_json_ipc_contract_validation_and_line_codec(self) -> None:
        req = IPC.build_request(
            "修复 sqlite busy_timeout 锁竞争",
            project="sulde",
            scope_projects=["sulde", "sulde"],
            session_id="agy:conv-9",
            source_host="agy",
            limit=5,
            exclude_recent=3,
            current_scope={"project": "sulde", "task_id": "t-1", "version": "v1"},
            request_id="req1234567890abc",
        )
        validated = IPC.validate_request(req)
        self.assertEqual(validated["schema"], "sulde-mem-recall-ipc-v1")
        self.assertEqual(validated["scope_projects"], ["sulde"])
        decoded = IPC.decode_json_line(IPC.encode_json_line(validated))
        self.assertEqual(decoded["request_id"], "req1234567890abc")

        for bad_req in (
            {**req, "schema": "wrong-v0"},
            {**req, "extra_field": 1},
            {**req, "limit": True},
            {**req, "mode": "bogus"},
        ):
            with self.assertRaises(ValueError):
                IPC.validate_request(bad_req)

        good_resp = {
            "schema": IPC.SCHEMA, "ok": True, "request_id": req["request_id"],
            "retrieval_mode": "fast_fts", "backend": "sqlite", "latency_ms": 4.2,
            "results": [{"id": 1, "project": "sulde", "content": "ok", "score": 0.8}],
            "fallback_to_cli": False, "degraded_reason": None,
        }
        self.assertEqual(IPC.validate_response(good_resp, expected_request_id=req["request_id"])["ok"], True)
        with self.assertRaises(ValueError):
            IPC.validate_response(good_resp, expected_request_id="different")
        with self.assertRaises(ValueError):
            IPC.decode_json_line(b'{"a":1}\n{"b":2}\n')

    def test_stdio_roundtrip_serves_valid_hits_and_recovers_from_bad_line(self) -> None:
        _seed_memory_db(self.home, [{
            "project": "demo",
            "session_id": "agy:old",
            "content": "Windows SQLite busy_timeout=1500 prevents Stop hook lock timeout reliably.",
        }])
        req = IPC.build_request("SQLite busy_timeout lock timeout", project="demo", session_id="agy:now", source_host="agy")
        stdin_buf = io.BytesIO(b"not-valid-json\n" + IPC.encode_json_line(req))
        stdout_buf = io.BytesIO()
        rc = IPC.serve_stdio(self.home, stdin=stdin_buf, stdout=stdout_buf)
        self.assertEqual(rc, 0)
        lines = [IPC.decode_json_line(ln) for ln in stdout_buf.getvalue().splitlines() if ln.strip()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]["ok"], False)
        self.assertEqual(lines[0]["retrieval_mode"], "degraded")
        self.assertEqual(lines[1]["ok"], True)
        self.assertEqual(lines[1]["retrieval_mode"], "fast_fts")
        self.assertEqual(lines[1]["request_id"], req["request_id"])
        self.assertEqual(len(lines[1]["results"]), 1)
        self.assertGreaterEqual(lines[1]["results"][0]["score"], 0.50)

    def test_warm_loopback_tcp_ipc_rejects_non_loopback_and_fails_soft(self) -> None:
        _seed_memory_db(self.home, [{
            "project": "demo",
            "session_id": "agy:old",
            "content": "Resolved fast_fts warm IPC protocol for sulde-hookd readiness.",
        }])
        req = IPC.build_request("warm IPC protocol sulde-hookd", project="demo", session_id="agy:cur", source_host="agy")
        for remote in ("192.0.2.11:9001", "example.com:9001", "0.0.0.0:9001", "tcp://192.0.2.12:8080"):
            with self.assertRaises(ValueError):
                IPC.query_warm_ipc(req, remote)

        served: list[str] = []
        ready = threading.Event()
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
            srv.bind(("127.0.0.1", 0))
            port = srv.getsockname()[1]
            srv.listen(1)
            srv.settimeout(2.0)

            def _accept_once() -> None:
                ready.set()
                try:
                    conn, _ = srv.accept()
                except OSError:
                    return
                with conn:
                    raw = conn.recv(4096)
                    in_req = IPC.validate_request(IPC.decode_json_line(raw))
                    served.append(in_req["request_id"])
                    reply = {
                        "schema": IPC.SCHEMA, "ok": True, "request_id": in_req["request_id"],
                        "retrieval_mode": "ipc_warm", "backend": "ipc_warm", "latency_ms": 1.5,
                        "results": [{"id": 9, "project": "demo", "content": "Warm daemon hit for sulde-hookd.", "score": 0.91}],
                        "fallback_to_cli": False, "degraded_reason": None,
                    }
                    conn.sendall(IPC.encode_json_line(reply))

            thread = threading.Thread(target=_accept_once, daemon=True)
            thread.start()
            ready.wait(timeout=1.0)
            resp = IPC.recall(self.home, req, endpoint=f"127.0.0.1:{port}")
            thread.join(timeout=2.0)

        self.assertEqual(served, [req["request_id"]])
        self.assertEqual(resp["retrieval_mode"], "ipc_warm")
        self.assertEqual(resp["backend"], "ipc_warm")
        self.assertEqual(resp["results"][0]["id"], 9)

        # Closed loopback port fails soft transparently to fast_fts.
        fallback_resp = IPC.recall(self.home, req, endpoint=f"127.0.0.1:{port}")
        self.assertEqual(fallback_resp["ok"], True)
        self.assertEqual(fallback_resp["retrieval_mode"], "fast_fts")
        self.assertEqual(len(fallback_resp["results"]), 1)

    def test_postgres_routing_never_reads_local_sqlite_and_requests_cli_fallback(self) -> None:
        _seed_memory_db(self.home, [{
            "project": "demo",
            "session_id": "agy:old",
            "content": "Local SQLite entry that MUST never be read when backend is postgres.",
        }])
        req = IPC.build_request("Local SQLite entry backend postgres", project="demo", session_id="agy:cur")
        pg_target = Target("postgres", self.home, "pg-store-1", 1, "postgresql://example/db")
        with mock.patch.object(IPC._STORAGE_ROUTING, "resolve", return_value=pg_target), \
             mock.patch.object(IPC, "search_sqlite_fast_fts", side_effect=AssertionError("sqlite touched")):
            resp = IPC.recall(self.home, req)
        self.assertEqual(resp["ok"], False)
        self.assertEqual(resp["backend"], "postgres")
        self.assertEqual(resp["retrieval_mode"], "fallback_cli")
        self.assertEqual(resp["fallback_to_cli"], True)
        self.assertEqual(resp["results"], [])


class FastFtsScoringGatesAndClosedLoopTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-p2-fts-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "kb"
        self.home.mkdir()
        self.workspace = self.root / "demo"
        self.workspace.mkdir()

    def test_scoring_calibration_noise_suppression_scope_isolation_and_exclude_recent(self) -> None:
        rows = [
            {"project": "demo", "session_id": "agy:hist-a", "role": "assistant",
             "content": "修复 Windows SQLite 锁竞争超时问题，通过设置 busy_timeout=1500 与 WAL 模式解决。"},
            {"project": "demo", "session_id": "agy:hist-b", "role": "summary",
             "content": "总结: SQLite 锁竞争超时修复采用 busy_timeout=1500，确保 Hook 快速返回。"},
            {"project": "demo", "session_id": "agy:hist-c", "role": "assistant",
             "content": "今天完成了界面样式修复，调整了按钮间距和颜色主题。"},
            {"project": "other-proj", "session_id": "agy:hist-d", "role": "assistant",
             "content": "修复 Windows SQLite 锁竞争超时问题，通过设置 busy_timeout=1500（跨项目条目）。"},
            {"project": "demo", "session_id": "agy:cur-sess", "role": "user",
             "content": "当前会话刚提到的 Windows SQLite 锁竞争超时与 busy_timeout=1500 排查线索。"},
        ]
        for idx in range(25):
            rows.append({
                "project": "demo", "session_id": f"agy:bg-{idx}", "role": "assistant",
                "content": f"常规构建日志记录第 {idx} 条，涉及前端打包与静态资源哈希校验。",
            })
        db_path = _seed_memory_db(self.home, rows)
        # Also insert a legacy session spelling row (agy_cur-sess) to verify exclude_recent legacy coverage.
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute(
                "INSERT INTO mem_entries(project,session_id,source_host,role,content,content_hash,ts,embedded) VALUES (?,?,?,?,?,?,?,0)",
                ("demo", "agy_cur-sess", "agy", "assistant",
                 "Legacy spelling Windows SQLite 锁竞争超时 busy_timeout=1500 recent note.", "legacy-h1", "2026-11-30T09:00:00Z"),
            )
            lid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            conn.execute("INSERT INTO mem_fts(rowid, seg_text) VALUES (?, ?)", (lid, MEMORY.capture_terms("Legacy spelling Windows SQLite 锁竞争超时 busy_timeout=1500 recent note.")))
            conn.commit()

        req = IPC.build_request(
            "修复 Windows SQLite 锁竞争超时 busy_timeout",
            project="demo", scope_projects=["demo"], session_id="agy:cur-sess", source_host="agy", limit=5, exclude_recent=5,
        )
        resp = IPC.recall(self.home, req)
        self.assertEqual(resp["ok"], True)
        self.assertEqual(resp["retrieval_mode"], "fast_fts")
        self.assertEqual(resp["fallback_to_cli"], False)
        ids_and_scores = {r["id"]: r for r in resp["results"]}
        self.assertIn(1, ids_and_scores)
        self.assertIn(2, ids_and_scores)
        self.assertGreaterEqual(ids_and_scores[1]["score"], 0.55)
        self.assertGreaterEqual(ids_and_scores[2]["score"], 0.55)
        self.assertGreaterEqual(ids_and_scores[2]["score"], ids_and_scores[1]["score"])
        # Single-generic-term noise ("修复" only) MUST stay strictly < 0.50 (<= 0.44)
        if 3 in ids_and_scores:
            self.assertLessEqual(ids_and_scores[3]["score"], 0.44)
            self.assertLess(ids_and_scores[3]["score"], MEM_RECALL.SCORE_MIN)
        # Cross-project and same-session recent entries MUST be excluded
        self.assertNotIn(4, ids_and_scores)
        self.assertNotIn(5, ids_and_scores)
        self.assertNotIn(lid, ids_and_scores)
        self.assertEqual(MEM_RECALL.SCORE_MIN, 0.50)

    def test_symlink_memory_db_rejected_without_cli_fallback(self) -> None:
        _seed_memory_db(self.home, [{"project": "demo", "content": "Valid memory content for symlink guard check."}])
        req = IPC.build_request("symlink guard memory content", project="demo")
        with mock.patch.object(IPC._PATH_GUARD, "is_reparse_or_symlink", side_effect=lambda p: p.name == "memory.db"):
            resp = IPC.recall(self.home, req)
        self.assertEqual(resp["ok"], False)
        self.assertEqual(resp["retrieval_mode"], "degraded")
        self.assertEqual(resp["fallback_to_cli"], False)
        self.assertEqual(resp["degraded_reason"], "unsafe_symlink_path")

    def test_e2e_mem_recall_fastpath_to_adoption_classified_closed_loop(self) -> None:
        db_path = _seed_memory_db(self.home, [{
            "project": "demo", "session_id": "agy:prev-session", "source_host": "agy", "role": "assistant",
            "content": "根因结论: Windows Hook 召回超时答案是采用 mem_recall_ipc 直连 SQLite FTS5，避免冷启动 ONNX。",
            "ts": "2026-11-30T08:00:00Z",
        }])
        with mock.patch.object(MEM_RECALL.kb_cli, "run_cli", side_effect=AssertionError("CLI must not run on fast path")):
            lines = MEM_RECALL.collect(
                {"prompt": "请排查 Windows Hook 召回超时以及 mem_recall_ipc 方案", "cwd": str(self.workspace), "session_id": "agy:active-1", "client": "agy"},
                home=self.home,
            )
        self.assertEqual(len(lines), 1)
        self.assertIn("[sulde-mem]", lines[0])
        self.assertIn("mem_recall_ipc", lines[0])
        recall_rows = [json.loads(ln) for ln in (self.home / "recall-log.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual((len(recall_rows), recall_rows[0]["injected"], recall_rows[0]["source_host"]), (1, [1], "agy"))
        self.assertNotIn("drop_reason", recall_rows[0])
        with closing(MEMORY.connect(db_path)) as conn:
            events = MEM_CAPTURE.detect_adoptions(
                conn, home=self.home,
                assistant_text="已按历史结论处理：采用 mem_recall_ipc 直连 SQLite FTS5，避免冷启动 ONNX 导致的超时。",
                assistant_ts=recall_rows[0]["ts"], session_id="agy:active-1", cwd=str(self.workspace), source_host="agy",
            )
        self.assertEqual((len(events), events[0]["verdict"]), (1, "adopted"))
        adopt_rows = [json.loads(ln) for ln in (self.home / "mem-adoption-log.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
        health_rows = [json.loads(ln) for ln in (self.home / "mem-adoption-health.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual((adopt_rows[0]["verdict"], health_rows[0]["status"], health_rows[0]["adopted_count"]), ("adopted", "classified", 1))


class R7FreshnessAndBoundedEmbedTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-p2-r7-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "kb"
        self.home.mkdir()

    def test_role_imbalance_backlog_and_postgres_readonly_freshness(self) -> None:
        rows = (
            [{"project": "demo", "session_id": f"codex:a{i}", "source_host": "codex", "role": "assistant", "content": f"Assistant reply {i} with diagnostics."} for i in range(95)]
            + [{"project": "demo", "session_id": f"agy:u{i}", "source_host": "agy", "role": "user", "content": f"User request {i} with intent."} for i in range(10)]
            + [{"project": "demo", "session_id": f"claude:s{i}", "source_host": "claude", "role": "summary", "content": f"Compact session summary entry {i}."} for i in range(5)]
        )
        _seed_memory_db(self.home, rows)
        report = FRESHNESS.inspect_memory_freshness(self.home)
        self.assertEqual(report["schema"], "sulde-mem-freshness-v1")
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["total_entries"], 110)
        self.assertEqual(report["pending_embedding"], 110)
        self.assertEqual(report["backlog_status"], "moderate")
        self.assertEqual(report["fts_coverage_pct"], 100.0)
        self.assertEqual(report["role_balance"]["imbalanced"], True)
        self.assertEqual(report["role_balance"]["dominant_role"], "assistant")
        self.assertGreater(report["role_balance"]["assistant_ratio_pct"], 85.0)
        self.assertEqual(report["by_source_host"], {"agy": 10, "claude": 5, "codex": 95})

        # Postgres read-only routing path
        fake_conn = mock.MagicMock()
        fake_conn.execute.side_effect = [
            mock.Mock(fetchone=lambda: {"total": 600, "embedded_count": 50, "pending_embedding": 550, "fts_count": 600}),
            mock.Mock(fetchall=lambda: [{"role": "assistant", "cnt": 540}, {"role": "user", "cnt": 60}]),
            mock.Mock(fetchall=lambda: [{"source_host": "codex", "cnt": 600}]),
        ]
        pg_target = Target("postgres", self.home, "pg-1", 1, "postgresql://example/db")
        with mock.patch.object(FRESHNESS.storage, "resolve", return_value=pg_target), \
             mock.patch.object(FRESHNESS.storage, "connect_pg", return_value=fake_conn):
            pg_report = FRESHNESS.inspect_memory_freshness(self.home)
        self.assertEqual(pg_report["backend"], "postgres")
        self.assertEqual(pg_report["backlog_status"], "backlogged")
        self.assertEqual(pg_report["role_balance"]["imbalanced"], True)
        fake_conn.close.assert_called_once()

    def test_kb_freshness_distinguishes_intentionally_disabled_from_refresh_failure(self) -> None:
        disabled_sched = {
            "status": "degraded",
            "reasons": ["scheduler_process_ready", "scheduler_probe:windows_task_disabled"],
            "process_probe": {
                "status": "degraded",
                "reasons": ["windows_task_disabled"],
                "disabled_labels": ["Sulde-Daily-Distill", "Sulde-Mem-Embed", "Sulde-Status-Notify"],
                "failed_labels": {}, "missing_labels": [], "retired_loaded_labels": [],
            },
        }
        r_disabled = FRESHNESS.inspect_kb_freshness(True, disabled_sched)
        self.assertEqual(r_disabled["status"], "stale_scheduler_intentionally_disabled")
        self.assertEqual(r_disabled["intentionally_disabled_scheduler"], True)
        self.assertEqual(r_disabled["refresh_failed"], False)
        self.assertEqual(len(r_disabled["disabled_labels"]), 3)

        # Fallback to runtime_disabled_labels when OS probe is unobserved
        unobserved = {"status": "degraded", "reasons": ["scheduler_probe_not_injected"], "process_probe": {"disabled_labels": [], "failed_labels": {}, "missing_labels": []}}
        r_fallback = FRESHNESS.inspect_kb_freshness(True, unobserved, runtime_disabled_labels=["Sulde-Mem-Embed"])
        self.assertEqual(r_fallback["status"], "stale_scheduler_intentionally_disabled")
        self.assertEqual(r_fallback["disabled_labels"], ["Sulde-Mem-Embed"])

        # Real failure MUST override disabled labels (never mask failures!)
        mixed_fail = {
            "status": "degraded",
            "reasons": ["scheduler_probe:windows_task_disabled", "scheduler_probe:managed_actor_last_exit_nonzero"],
            "process_probe": {"disabled_labels": ["Sulde-Mem-Embed"], "failed_labels": {"Sulde-Daily-Distill": "1"}, "missing_labels": []},
        }
        r_fail = FRESHNESS.inspect_kb_freshness(True, mixed_fail)
        self.assertEqual(r_fail["status"], "stale_refresh_failed")
        self.assertEqual(r_fail["refresh_failed"], True)
        self.assertEqual(r_fail["intentionally_disabled_scheduler"], False)

        self.assertEqual(FRESHNESS.inspect_kb_freshness(False, disabled_sched)["status"], "fresh")
        self.assertEqual(FRESHNESS.inspect_kb_freshness(None, disabled_sched)["status"], "unavailable")
        self.assertEqual(FRESHNESS.inspect_kb_freshness(True, {"status": "ready", "reasons": []})["status"], "stale_manual_refresh_needed")

        enriched = BRIDGE.enrich_status(self.home, {"kb_index_stale": True, "scheduler_health": disabled_sched, "runtime_disabled_labels": []})
        self.assertEqual(enriched["kb_freshness"]["status"], "stale_scheduler_intentionally_disabled")
        self.assertEqual(enriched["memory_freshness"]["schema"], "sulde-mem-freshness-v1")

    def test_embed_pending_bounded_interruptible_idempotent_and_lock_guarded(self) -> None:
        db_path = _seed_memory_db(
            self.home,
            [{"project": "demo", "session_id": f"agy:e{i}", "content": f"Memory item {i} documenting bounded batch embedding behavior."} for i in range(10)],
        )
        seg_ctx = nullcontext() if importlib.util.find_spec("jieba") else mock.patch.object(MEMORY, "segmented", side_effect=MEMORY.capture_terms)
        with seg_ctx:
            # Step 1: bounded max_items=6 across 2 batches of 3
            r1 = FRESHNESS.embed_pending_bounded(self.home, batch_size=3, max_items=6, max_seconds=10.0, model=FakeEmbedder())
            self.assertEqual(r1["status"], "ok")
            self.assertEqual(r1["embedded"], 6)
            self.assertEqual(r1["batches_completed"], 2)
            self.assertEqual(r1["remaining_pending"], 4)
            self.assertEqual(r1["stop_reason"], "max_items_reached")

            # Step 2: interrupt on 2nd batch -> 1st batch (2 items) durably committed
            r2 = FRESHNESS.embed_pending_bounded(self.home, batch_size=2, max_items=4, max_seconds=10.0, model=FakeEmbedder(interrupt_on_call=2))
            self.assertEqual(r2["status"], "interrupted")
            self.assertEqual(r2["interrupted"], True)
            self.assertEqual(r2["embedded"], 2)
            self.assertEqual(r2["batches_completed"], 1)
            self.assertEqual(r2["remaining_pending"], 2)

            # Step 3: idempotent resume drains final 2 items cleanly with zero duplicate vectors
            r3 = FRESHNESS.embed_pending_bounded(self.home, batch_size=4, max_items=10, max_seconds=10.0, model=FakeEmbedder())
            self.assertEqual(r3["status"], "ok")
            self.assertEqual(r3["embedded"], 2)
            self.assertEqual(r3["remaining_pending"], 0)
            self.assertEqual(r3["stop_reason"], "drained")
        with closing(sqlite3.connect(db_path)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM mem_vectors").fetchone()[0], 10)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM mem_fts").fetchone()[0], 10)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM mem_entries WHERE embedded = 1").fetchone()[0], 10)

        # Step 4: actor lock busy returns cleanly without error
        with FRESHNESS._scoped_kb_home(self.home), MEMORY.embedding_actor_lock() as held:
            self.assertEqual(held, True)
            r_busy = FRESHNESS.embed_pending_bounded(self.home, batch_size=2, max_items=2, model=FakeEmbedder())
        self.assertEqual(r_busy["actor_busy"], True)
        self.assertEqual(r_busy["embedded"], 0)
        self.assertEqual(r_busy["status"], "actor_busy")


if __name__ == "__main__":
    unittest.main()
