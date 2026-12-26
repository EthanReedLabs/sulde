"""S1 (V1 + V2 + V4) tests for v0.13.2-dev KB sub-budget & pure SQLite FTS5 fallback."""

from __future__ import annotations

from array import array
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import unittest
from unittest import mock

from sulde.loader import load_module, load_runtime_module

ROOT = Path(__file__).resolve().parents[1]
for _kb_mod in ("storage", "search_contract", "common", "kb_fts_fastpath", "search"):
    load_runtime_module(f"tools/kb-index/{_kb_mod}.py", name=_kb_mod)

import common as kb_common  # noqa: E402
import kb_fts_fastpath  # noqa: E402
import search as kb_search  # noqa: E402

KB_RECALL = load_module(ROOT / "hooks" / "lib" / "kb_recall.py", name="sulde_v0132_kb_recall")
RECALL_LOG = load_module(ROOT / "hooks" / "lib" / "recall_log.py", name="_sulde_hook_recall_log")
EVENT_OBSERVER = load_module(ROOT / "scripts" / "kb" / "event_observer.py", name="sulde_v0132_event_observer")


def _vec_blob(values: tuple[float, ...]) -> bytes:
    return array("f", values).tobytes()


def _seed_kb_db(
    db_path: Path,
    rows: list[dict[str, Any]],
    *,
    include_vectors: bool = True,
) -> Path:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(kb_common.connect(db_path)) as conn:
        kb_common.create_schema(conn)
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('model', 'synthetic-test-embedder')")
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', '3')")
        for idx, row in enumerate(rows):
            chunk_id = row.get("chunk_id") or f"{row['doc_id']}#{idx:04d}"
            cur = conn.execute(
                """
                INSERT INTO chunks(
                    chunk_id, doc_id, title, section, role, container, platform,
                    problem_type, evidence_status, source_path, text
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    chunk_id,
                    row["doc_id"],
                    row["title"],
                    row.get("section", "适用信号"),
                    row.get("role", "route_positive"),
                    row.get("container", "anti-patterns"),
                    row.get("platform", "cross"),
                    row.get("problem_type", "concurrency"),
                    row.get("evidence_status", "verified"),
                    row.get("source_path", f"knowledge/anti-patterns/{row['doc_id']}.md"),
                    row["text"],
                ),
            )
            seg_text = row.get("seg_text") or row["text"]
            conn.execute(
                "INSERT INTO chunks_fts(rowid, seg_text) VALUES (?, ?)",
                (cur.lastrowid, seg_text),
            )
            if include_vectors:
                vec = tuple(row.get("vec", (1.0, 0.0, 0.0, 0.0)))
                conn.execute(
                    "INSERT INTO vectors(chunk_id, dim, emb) VALUES (?, ?, ?)",
                    (chunk_id, len(vec), _vec_blob(vec)),
                )
        conn.commit()
    return db_path


def _standard_corpus(extra_noise: int = 0) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = [
        {
            "doc_id": "ap/sqlite-busy-lock",
            "title": "SQLite busy_timeout 多副本锁竞争修复",
            "role": "route_positive",
            "platform": "cross",
            "evidence_status": "verified",
            "source_path": "knowledge/anti-patterns/sqlite-busy-lock.md",
            "text": (
                "多副本滚动发版共享 SQLite 数据库连接时，设置 busy_timeout 与 WAL 模式"
                "避免并发写入锁死和配置契约漂移。"
            ),
            "seg_text": (
                "多 副本 滚动 发版 共享 sqlite 数据库 数据 连接 时 设置 busy_timeout 与 wal 模式 "
                "避免 并发 写入 锁死 和 配置 契约 漂移"
            ),
            "vec": (1.0, 0.0, 0.0, 0.0),
        },
        {
            "doc_id": "ap/generic-noise-only",
            "title": "常规构建输出整理规范",
            "role": "route_positive",
            "platform": "cross",
            "evidence_status": "verified",
            "source_path": "knowledge/anti-patterns/generic-noise-only.md",
            "text": "仅记录常规构建配置字段说明，未涉及任何数据库连接或并发锁机制。",
            "seg_text": "仅 记录 常规 构建 配置 字段 说明 未 涉及 任何 机制",
            "vec": (0.1, 0.9, 0.0, 0.0),
        },
        {
            "doc_id": "ap/gradle-boundary-skip",
            "title": "Android Gradle 增量编译缓存排除边界",
            "role": "route_negative",
            "platform": "android",
            "evidence_status": "verified",
            "source_path": "knowledge/anti-patterns/gradle-boundary-skip.md",
            "text": "当仅修改纯资源文件且未触发 Gradle daemon 缓存损坏时，不适用缓存清理策略。",
            "seg_text": "当 仅 修改 纯 资源 文件 且 未 触发 gradle daemon 缓存 损坏 时 不 适用 缓存 清理 策略",
            "vec": (0.0, 0.0, 1.0, 0.0),
        },
        {
            "doc_id": "ap/gradle-cache-positive",
            "title": "Android Gradle 缓存损坏修复",
            "role": "route_positive",
            "platform": "android",
            "evidence_status": "verified",
            "source_path": "knowledge/anti-patterns/gradle-cache-positive.md",
            "text": "清理损坏的 Gradle 缓存目录后重新构建。",
            "seg_text": "清理 损坏 的 gradle 缓存 目录 后 重新 构建",
            "vec": (0.0, 0.1, 0.9, 0.0),
        },
        {
            "doc_id": "ap/inconclusive-sample",
            "title": "待确认的证书校验异常",
            "role": "route_positive",
            "platform": "cross",
            "evidence_status": "inconclusive",
            "source_path": "knowledge/anti-patterns/inconclusive-sample.md",
            "text": "证书链 TLS handshake 校验异常尚无复现证据，暂不自动采纳。",
            "seg_text": "证书 链 tls handshake 校验 异常 尚 无 复现 证据 暂 不 自动 采纳",
            "vec": (0.0, 0.0, 0.0, 1.0),
        },
    ]
    for i in range(extra_noise):
        rows.append(
            {
                "doc_id": f"tech/filler-{i:03d}",
                "title": f"无关背景说明文档 {i}",
                "role": "route_positive",
                "platform": "cross",
                "evidence_status": "verified",
                "source_path": f"knowledge/tech-docs/filler-{i:03d}.md",
                "text": f"纯背景占位条目编号 {i}，讨论前端颜色主题与图标间距排版。",
                "seg_text": f"纯 背景 占位 条目 编号 {i} 讨论 前端 颜色 主题 与 图标 间距 排版",
                "vec": (0.0, 0.0, 0.0, 1.0),
            }
        )
    return rows


class _FastEmbedding:
    def query_embed(self, _query: str):
        yield [1.0, 0.0, 0.0, 0.0]


class _BlockingEmbedding:
    def __init__(self, release_event: threading.Event, started_event: threading.Event, max_wait: float = 1.5) -> None:
        self.release_event = release_event
        self.started_event = started_event
        self.max_wait = max_wait

    def query_embed(self, _query: str):
        self.started_event.set()
        self.release_event.wait(timeout=self.max_wait)
        yield [1.0, 0.0, 0.0, 0.0]


class KbFtsFastpathCalibrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-v0132-fts-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "kb"
        self.db_path = _seed_kb_db(self.home / "kb.db", _standard_corpus(extra_noise=24))

    def test_tokenizer_and_scoring_calibration_against_kb_recall_gates(self) -> None:
        query = "排查多副本 SQLite busy_timeout 并发锁死和配置契约漂移问题"
        t0 = time.perf_counter()
        terms = kb_fts_fastpath.build_kb_fts_terms(query)
        match_expr = kb_fts_fastpath.build_kb_fts_match_query(terms)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(elapsed_ms, 20.0)
        self.assertIn("busy_timeout", terms)
        self.assertIn("sqlite", terms)
        self.assertTrue(match_expr)

        results = kb_fts_fastpath.search_kb_sqlite_fts(
            self.db_path, query, limit=5, purpose="route", retrieval_mode="fts_only"
        )
        self.assertGreaterEqual(len(results), 1)
        top = results[0]
        self.assertEqual(top["doc_id"], "ap/sqlite-busy-lock")
        self.assertEqual(top["retrieval_mode"], "fts_only")
        self.assertNotIn("fallback_reason", top)
        self.assertEqual(top["tier"], "T1.5")
        self.assertEqual(top["cosine"], 0.0)
        self.assertGreaterEqual(top["score"], KB_RECALL.HIGH_CONFIDENCE_SCORE)

        noise = next((r for r in results if r["doc_id"] == "ap/generic-noise-only"), None)
        if noise is not None:
            self.assertLess(noise["score"], KB_RECALL.SCORE_MIN)

        noise_direct = kb_fts_fastpath.score_fts_candidate(
            -3.2,
            "仅记录常规配置字段说明。",
            "常规说明",
            terms,
            total_chunks=30,
        )
        self.assertLess(noise_direct, KB_RECALL.SCORE_MIN)

        _, selected, drop_reason = KB_RECALL._select_candidates_with_reason(
            results, set(), cwd=str(self.root), prompt=query
        )
        self.assertIsNone(drop_reason)
        self.assertEqual([item["doc_id"] for item in selected], ["ap/sqlite-busy-lock"])

    def test_route_negative_boundary_and_inconclusive_polarity_preserved(self) -> None:
        neg_query = "修改纯资源文件未触发 Android Gradle daemon 缓存损坏不适用清理策略"
        neg_results = kb_fts_fastpath.search_kb_sqlite_fts(
            self.db_path, neg_query, limit=5, platform="android", purpose="route"
        )
        self.assertGreaterEqual(len(neg_results), 1)
        self.assertEqual(neg_results[0]["doc_id"], "ap/gradle-boundary-skip")
        self.assertEqual(neg_results[0]["role"], "route_negative")
        self.assertEqual(neg_results[0]["applicability"], "skip")
        _, selected, reason = KB_RECALL._select_candidates_with_reason(
            neg_results, set(), cwd=str(self.root), prompt=neg_query, detected_platform="android"
        )
        self.assertEqual((selected, reason), ([], "route_negative_boundary"))

        inc_query = "排查证书链 TLS handshake 校验异常复现证据"
        inc_results = kb_fts_fastpath.search_kb_sqlite_fts(
            self.db_path, inc_query, limit=5, purpose="route"
        )
        self.assertEqual(inc_results[0]["doc_id"], "ap/inconclusive-sample")
        self.assertEqual(inc_results[0]["applicability"], "inconclusive")
        _, inc_sel, inc_reason = KB_RECALL._select_candidates_with_reason(
            inc_results, set(), cwd=str(self.root), prompt=inc_query
        )
        self.assertEqual((inc_sel, inc_reason), ([], "inconclusive_only"))

    def test_fts_only_cli_and_module_import_avoid_heavy_ml_libs(self) -> None:
        probe = (
            "import json, sys\n"
            f"sys.path.insert(0, {str(ROOT / 'tools' / 'kb-index')!r})\n"
            "import kb_fts_fastpath, search\n"
            f"res = search.search_results('SQLite busy_timeout 并发锁死', mode='fts_only')\n"
            "loaded = [m for m in ('jieba', 'numpy', 'fastembed') if m in sys.modules]\n"
            "print(json.dumps({'count': len(res), 'top': res[0]['doc_id'] if res else None, 'loaded': loaded}))\n"
        )
        env = {
            **os.environ,
            "SULDE_KB_HOME": str(self.home),
            "SULDE_RUNTIME_ROOT": str(ROOT),
            "PYTHONPATH": str(ROOT),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        proc = subprocess.run(
            [sys.executable, "-B", "-c", probe],
            cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["top"], "ap/sqlite-busy-lock")
        self.assertEqual(data["loaded"], [])

        cli = subprocess.run(
            [
                sys.executable, "-B", str(ROOT / "tools" / "kb-index" / "search.py"),
                "SQLite busy_timeout 并发锁死", "--fts-only", "--purpose", "route", "--json",
            ],
            cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
        )
        self.assertEqual(cli.returncode, 0, cli.stderr)
        cli_rows = json.loads(cli.stdout)
        self.assertEqual(cli_rows[0]["doc_id"], "ap/sqlite-busy-lock")
        self.assertEqual(cli_rows[0]["retrieval_mode"], "fts_only")
        self.assertGreaterEqual(cli_rows[0]["score"], KB_RECALL.SCORE_MIN)

        budget_cli = subprocess.run(
            [
                sys.executable, "-B", str(ROOT / "tools" / "kb-index" / "search.py"),
                "SQLite busy_timeout 并发锁死", "--vector-budget-ms", "0", "--purpose", "route", "--json",
            ],
            cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
        )
        self.assertEqual(budget_cli.returncode, 0, budget_cli.stderr)
        budget_rows = json.loads(budget_cli.stdout)
        self.assertEqual(budget_rows[0]["doc_id"], "ap/sqlite-busy-lock")
        self.assertEqual(budget_rows[0]["retrieval_mode"], "fts_fallback")
        self.assertEqual(budget_rows[0]["fallback_reason"], "vector_budget_exceeded")
        self.assertGreaterEqual(budget_rows[0]["score"], KB_RECALL.SCORE_MIN)


class SearchSubBudgetAndV4FaultInjectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-v0132-search-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "kb"
        self.db_path = _seed_kb_db(self.home / "kb.db", _standard_corpus(extra_noise=5))
        self.env = mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(self.home)})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_normal_hybrid_and_search_model_patch_hook(self) -> None:
        meta: dict[str, Any] = {}
        with mock.patch.dict(
            kb_search.search_results.__globals__, {"_search_model": lambda _name: _FastEmbedding()}
        ):
            results = kb_search.search_results(
                "SQLite busy_timeout 并发锁死", purpose="route", metadata_out=meta
            )
        self.assertGreaterEqual(len(results), 1)
        self.assertEqual(results[0]["doc_id"], "ap/sqlite-busy-lock")
        self.assertEqual(results[0]["retrieval_mode"], "hybrid")
        self.assertEqual(meta["mode"], "hybrid")
        self.assertIsNone(meta["fallback_reason"])
        self.assertGreaterEqual(meta["total_elapsed_ms"], 0.0)

    def test_mcp_server_direct_search_seam_and_env_budget(self) -> None:
        server = load_module(ROOT / "tools" / "kb-mcp" / "server.py", name="sulde_v0132_mcp_server")
        runtime = server._direct_runtime("search")
        with mock.patch.dict(
            runtime.search_results.__globals__, {"_search_model": lambda _name: _FastEmbedding()}
        ):
            resp = server.kb_search({"query": "SQLite busy_timeout 并发锁死"})
        self.assertFalse(resp.get("isError"), resp)
        rows = json.loads(resp["content"][0]["text"])
        self.assertEqual(rows[0]["doc_id"], "ap/sqlite-busy-lock")
        self.assertEqual(rows[0]["retrieval_mode"], "hybrid")

        with mock.patch.dict(os.environ, {"SULDE_KB_VECTOR_BUDGET_MS": "0"}, clear=False):
            fb_resp = server.kb_search({"query": "SQLite busy_timeout 并发锁死"})
        self.assertFalse(fb_resp.get("isError"), fb_resp)
        fb_rows = json.loads(fb_resp["content"][0]["text"])
        self.assertEqual(fb_rows[0]["doc_id"], "ap/sqlite-busy-lock")
        self.assertEqual(fb_rows[0]["retrieval_mode"], "fts_fallback")
        self.assertEqual(fb_rows[0]["fallback_reason"], "vector_budget_exceeded")

    def test_v4_slow_embedding_budget_exceeded_and_concurrent_vector_busy(self) -> None:
        query = "排查多副本 SQLite busy_timeout 并发锁死和配置契约漂移问题"
        release = threading.Event()
        started = threading.Event()
        slow_model = _BlockingEmbedding(release, started, max_wait=1.5)
        try:
            meta1: dict[str, Any] = {}
            t1 = time.perf_counter()
            res1 = kb_search.search_results(
                query,
                purpose="route",
                embedding_model=slow_model,
                vector_budget_ms=80,
                metadata_out=meta1,
            )
            elapsed1_ms = (time.perf_counter() - t1) * 1000.0
            self.assertLess(elapsed1_ms, 300.0, f"budget fallback took {elapsed1_ms:.1f}ms")
            self.assertEqual(meta1["mode"], "fts_fallback")
            self.assertEqual(meta1["fallback_reason"], "vector_budget_exceeded")
            self.assertEqual(meta1["vector_budget_ms"], 80)
            self.assertEqual(res1[0]["doc_id"], "ap/sqlite-busy-lock")
            self.assertEqual(res1[0]["retrieval_mode"], "fts_fallback")
            self.assertEqual(res1[0]["fallback_reason"], "vector_budget_exceeded")
            self.assertGreaterEqual(res1[0]["score"], KB_RECALL.SCORE_MIN)

            self.assertTrue(started.wait(timeout=0.5))
            meta2: dict[str, Any] = {}
            t2 = time.perf_counter()
            res2 = kb_search.search_results(
                query,
                purpose="route",
                embedding_model=slow_model,
                vector_budget_ms=80,
                metadata_out=meta2,
            )
            elapsed2_ms = (time.perf_counter() - t2) * 1000.0
            self.assertLess(elapsed2_ms, 50.0, f"vector_busy fallback took {elapsed2_ms:.1f}ms")
            self.assertEqual(meta2["mode"], "fts_fallback")
            self.assertEqual(meta2["fallback_reason"], "vector_busy")
            self.assertEqual(res2[0]["doc_id"], "ap/sqlite-busy-lock")
            self.assertEqual(res2[0]["fallback_reason"], "vector_busy")
            self.assertGreaterEqual(res2[0]["score"], KB_RECALL.SCORE_MIN)
        finally:
            release.set()
            # Wait briefly for daemon worker to release _VECTOR_LOCK cleanly.
            deadline = time.perf_counter() + 1.0
            while kb_search._VECTOR_LOCK.locked() and time.perf_counter() < deadline:
                time.sleep(0.01)

        meta3: dict[str, Any] = {}
        res3 = kb_search.search_results(
            query, purpose="route", embedding_model=_FastEmbedding(), metadata_out=meta3
        )
        self.assertEqual(meta3["mode"], "hybrid")
        self.assertEqual(res3[0]["doc_id"], "ap/sqlite-busy-lock")

    def test_embedding_unavailable_uses_calibrated_fts_fallback(self) -> None:
        meta: dict[str, Any] = {}
        with mock.patch.object(kb_search, "TextEmbedding", None):
            kb_search._MODEL_CACHE.clear()
            results = kb_search.search_results(
                "排查多副本 SQLite busy_timeout 并发锁死和配置契约漂移问题",
                purpose="route",
                metadata_out=meta,
            )
        self.assertEqual(meta["mode"], "fts_fallback")
        self.assertEqual(meta["fallback_reason"], "embedding_unavailable")
        self.assertEqual(results[0]["doc_id"], "ap/sqlite-busy-lock")
        self.assertGreaterEqual(results[0]["score"], KB_RECALL.SCORE_MIN)

    def test_premortem2_corrupt_db_raises_and_never_masks(self) -> None:
        corrupt_home = self.root / "corrupt-kb"
        corrupt_home.mkdir()
        corrupt_db = corrupt_home / "kb.db"
        corrupt_db.write_bytes(b"corrupted-not-a-sqlite-header" * 32)
        with self.assertRaises(sqlite3.DatabaseError):
            kb_fts_fastpath.search_kb_sqlite_fts(corrupt_db, "SQLite busy_timeout")
        with mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(corrupt_home)}):
            with self.assertRaises(sqlite3.DatabaseError):
                kb_search.search_results("SQLite busy_timeout", mode="fts_only")
            with self.assertRaises(sqlite3.DatabaseError):
                kb_search.search_results("SQLite busy_timeout", mode="auto")


class KbRecallHookFallbackAndIsolationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-v0132-hook-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "kb"
        self.workspace = self.root / "demo-py"
        self.workspace.mkdir()
        (self.workspace / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
        self.db_path = _seed_kb_db(self.home / "kb.db", _standard_corpus(extra_noise=10))

    def test_v4_hook_timeout_falls_back_inprocess_with_zero_contract_violations(self) -> None:
        prompt = "排查多副本 SQLite busy_timeout 并发锁死和配置契约漂移问题"
        timeout_res = KB_RECALL.kb_cli.CliResult("timeout", detail="timeout after 5s")
        with (
            mock.patch.dict(os.environ, {"SULDE_KB_RECALL_MODE": "cli_hybrid"}, clear=False),
            mock.patch.object(KB_RECALL.kb_cli, "run_cli", return_value=timeout_res) as run_cli,
        ):
            t0 = time.perf_counter()
            lines = KB_RECALL.collect(
                {"prompt": prompt, "cwd": str(self.workspace), "session_id": "agy:v4-timeout", "client": "agy"},
                home=self.home,
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(elapsed_ms, 300.0, f"hook fallback took {elapsed_ms:.1f}ms")
        cli_args = run_cli.call_args.args[3]
        self.assertIn("--vector-budget-ms", cli_args)
        self.assertEqual(cli_args[-2:], ["--purpose", "route"])
        self.assertEqual(len(lines), 1)
        self.assertIn("[sulde-kb]", lines[0])
        self.assertIn("ap/sqlite-busy-lock", lines[0])

        rows = [
            json.loads(line)
            for line in (self.home / RECALL_LOG.LOG_FILENAME).read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["cli_status"], "fts_fallback")
        self.assertIn("mode=fts_fallback", row["cli_detail"])
        self.assertIn("fallback_reason=cli_timeout_fts_fallback", row["cli_detail"])
        self.assertEqual(row["injected"], ["ap/sqlite-busy-lock"])
        self.assertNotIn("drop_reason", row)
        self.assertTrue(RECALL_LOG.validate_current_recall_record(row))

        snap = EVENT_OBSERVER.collect_snapshot(self.home, use_cache=False)
        self.assertEqual((snap["summary"]["contract_violations"], snap["summary"]["invalid_rows"]), (0, 0))

    def test_v4_hook_unavailable_falls_back_and_propagates_env_budget(self) -> None:
        prompt = "排查多副本 SQLite busy_timeout 并发锁死和配置契约漂移问题"
        unavail_res = KB_RECALL.kb_cli.CliResult("unavailable", detail="venv missing")
        with (
            mock.patch.dict(
                os.environ,
                {"SULDE_KB_RECALL_MODE": "cli_hybrid", "SULDE_KB_VECTOR_BUDGET_MS": "450"},
                clear=False,
            ),
            mock.patch.object(KB_RECALL.kb_cli, "run_cli", return_value=unavail_res) as run_cli,
        ):
            lines = KB_RECALL.collect(
                {"prompt": prompt, "cwd": str(self.workspace), "session_id": "agy:v4-unavail", "client": "agy"},
                home=self.home,
            )
        cli_args = run_cli.call_args.args[3]
        idx = cli_args.index("--vector-budget-ms")
        self.assertEqual(cli_args[idx + 1], "450")
        self.assertEqual(len(lines), 1)
        self.assertIn("ap/sqlite-busy-lock", lines[0])
        row = json.loads((self.home / RECALL_LOG.LOG_FILENAME).read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(row["cli_status"], "fts_fallback")
        self.assertIn("fallback_reason=cli_unavailable_fts_fallback", row["cli_detail"])
        self.assertTrue(RECALL_LOG.validate_current_recall_record(row))

    def test_fts_only_recall_mode_skips_cli_spawn(self) -> None:
        prompt = "排查多副本 SQLite busy_timeout 并发锁死和配置契约漂移问题"
        with (
            mock.patch.dict(os.environ, {"SULDE_KB_RECALL_MODE": "fts_only"}, clear=False),
            mock.patch.object(KB_RECALL.kb_cli, "run_cli", side_effect=AssertionError("CLI must not run")),
        ):
            lines = KB_RECALL.collect(
                {"prompt": prompt, "cwd": str(self.workspace), "session_id": "agy:v4-fts-only", "client": "agy"},
                home=self.home,
            )
        self.assertEqual(len(lines), 1)
        self.assertIn("ap/sqlite-busy-lock", lines[0])
        row = json.loads((self.home / RECALL_LOG.LOG_FILENAME).read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(row["cli_status"], "fts_only")
        self.assertTrue(RECALL_LOG.validate_current_recall_record(row))

    def test_premortem2_corrupt_db_logs_fts_fallback_error_truthfully(self) -> None:
        corrupt_home = self.root / "corrupt-hook"
        corrupt_home.mkdir()
        (corrupt_home / "kb.db").write_bytes(b"corrupted-kb-file" * 32)
        timeout_res = KB_RECALL.kb_cli.CliResult("timeout", detail="timeout after 5s")
        with (
            mock.patch.dict(os.environ, {"SULDE_KB_RECALL_MODE": "cli_hybrid"}, clear=False),
            mock.patch.object(KB_RECALL.kb_cli, "run_cli", return_value=timeout_res),
        ):
            lines = KB_RECALL.collect(
                {
                    "prompt": "排查多副本 SQLite busy_timeout 并发锁死问题",
                    "cwd": str(self.workspace),
                    "session_id": "agy:v4-corrupt",
                    "client": "agy",
                },
                home=corrupt_home,
            )
        self.assertEqual(lines, [])
        row = json.loads((corrupt_home / RECALL_LOG.LOG_FILENAME).read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(row["cli_status"], "fts_fallback_error")
        self.assertEqual(row["drop_reason"], "cli_failed")
        self.assertIn("sqlite_error:DatabaseError", row["cli_detail"])
        self.assertTrue(RECALL_LOG.validate_current_recall_record(row))

    def test_absent_db_launch_failed_symlink_and_postgres_preserve_semantics(self) -> None:
        prompt = "排查多副本 SQLite busy_timeout 并发锁死和配置契约漂移问题"

        # 1. Absent kb.db preserves exact cli_status="timeout", drop_reason="cli_timeout"
        absent_home = self.root / "absent-kb"
        absent_home.mkdir()
        timeout_res = KB_RECALL.kb_cli.CliResult("timeout", detail="timeout after 5s")
        with mock.patch.object(KB_RECALL.kb_cli, "run_cli", return_value=timeout_res):
            self.assertEqual(
                KB_RECALL.collect(
                    {"prompt": prompt, "cwd": str(self.workspace), "session_id": "agy:absent", "client": "agy"},
                    home=absent_home,
                ),
                [],
            )
        absent_row = json.loads((absent_home / RECALL_LOG.LOG_FILENAME).read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual((absent_row["cli_status"], absent_row["drop_reason"]), ("timeout", "cli_timeout"))

        # 2. launch_failed never triggers in-process FTS fallback even when kb.db exists
        launch_res = KB_RECALL.kb_cli.CliResult("launch_failed", detail="OSError: bad exe")
        with (
            mock.patch.dict(os.environ, {"SULDE_KB_RECALL_MODE": "cli_hybrid"}, clear=False),
            mock.patch.object(KB_RECALL.kb_cli, "run_cli", return_value=launch_res),
        ):
            self.assertEqual(
                KB_RECALL.collect(
                    {"prompt": prompt, "cwd": str(self.workspace), "session_id": "agy:launch", "client": "agy"},
                    home=self.home,
                ),
                [],
            )
        launch_row = json.loads((self.home / RECALL_LOG.LOG_FILENAME).read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual((launch_row["cli_status"], launch_row["drop_reason"]), ("launch_failed", "cli_failed"))

        # 3. Symlink/reparse point kb.db refuses in-process fallback
        with (
            mock.patch.object(KB_RECALL._PATH_GUARD, "is_reparse_or_symlink", return_value=True),
            mock.patch.object(KB_RECALL.kb_cli, "run_cli", return_value=timeout_res),
        ):
            self.assertEqual(
                KB_RECALL.collect(
                    {"prompt": prompt, "cwd": str(self.workspace), "session_id": "agy:symlink", "client": "agy"},
                    home=self.home,
                ),
                [],
            )
        sym_row = json.loads((self.home / RECALL_LOG.LOG_FILENAME).read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual((sym_row["cli_status"], sym_row["drop_reason"]), ("timeout", "cli_timeout"))

        with mock.patch.object(kb_fts_fastpath._PATH_GUARD, "is_reparse_or_symlink", return_value=True):
            with self.assertRaises(OSError):
                kb_fts_fastpath.search_kb_sqlite_fts(self.db_path, prompt)

        # 4. Postgres storage backend NEVER falls back to local SQLite kb.db
        pg_home = self.root / "pg-home"
        _seed_kb_db(pg_home / "kb.db", _standard_corpus(extra_noise=2))
        (pg_home / "storage.json").write_text(
            json.dumps(
                {
                    "schema": "sulde-storage-v1",
                    "backend": "postgres",
                    "store_id": "pg-test-store",
                    "routing_epoch": 1,
                    "dsn_env": "SULDE_TEST_PG_DSN",
                }
            ),
            encoding="utf-8",
        )
        with (
            mock.patch.dict(os.environ, {"SULDE_TEST_PG_DSN": "postgresql://localhost/test"}, clear=False),
            mock.patch.object(KB_RECALL.kb_cli, "run_cli", return_value=timeout_res),
        ):
            self.assertEqual(
                KB_RECALL.collect(
                    {"prompt": prompt, "cwd": str(self.workspace), "session_id": "agy:pg", "client": "agy"},
                    home=pg_home,
                ),
                [],
            )
        pg_row = json.loads((pg_home / RECALL_LOG.LOG_FILENAME).read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual((pg_row["cli_status"], pg_row["drop_reason"]), ("timeout", "cli_timeout"))


if __name__ == "__main__":
    unittest.main()
