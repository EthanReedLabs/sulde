"""S1 (V1+V2) tests for B-14 P1-3, P2-1, and P2-2: telemetry, fast check_truth, project tags, KB/budget calibration."""

from __future__ import annotations

import contextlib
import hashlib
import inspect
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

from sulde.advisory.evo_audit_readers import read_distill_candidates
from sulde.loader import load_module, load_runtime_module

ROOT = Path(__file__).resolve().parents[1]

RECALL_LOG = load_module(ROOT / "hooks" / "lib" / "recall_log.py", name="_sulde_hook_recall_log")
KB_RECALL = load_module(ROOT / "hooks" / "lib" / "kb_recall.py", name="sulde_b14_kb_recall")
MEM_RECALL = load_module(ROOT / "hooks" / "lib" / "mem_recall.py", name="sulde_b14_mem_recall")
AGY_ADAPTER = load_module(ROOT / "hooks" / "lib" / "agy_adapter.py", name="sulde_b14_agy_adapter")
STATUS_SCRIPT = load_runtime_module("scripts/kb/sulde-status.py", name="sulde_b14_status")
EVENT_OBSERVER = load_runtime_module("scripts/kb/event_observer.py", name="event_observer")
EVENT_SUMMARY = load_runtime_module("scripts/kb/event_summary.py", name="event_summary")

HEX64 = "a" * 64


def _tree_state(root: Path) -> dict[str, tuple[int, int, str | None]]:
    out: dict[str, tuple[int, int, str | None]] = {}
    for p in sorted(root.rglob("*")):
        st = p.lstat()
        digest = hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None
        out[str(p.relative_to(root))] = (st.st_mtime_ns, st.st_size, digest)
    return out


def _hc_row(**overrides: object) -> str:
    row: dict[str, object] = {
        "at": "2026-12-08T10:00:00.123456+00:00",
        "capability_id": "turn_reconcile",
        "contract_version": 1,
        "event_id": HEX64,
        "hook_event": "Stop",
        "outcome": "observed",
        "provenance": {"nonce": "n1", "provider": "agy", "schema": "v1"},
        "provider": "agy",
        "runtime_sha256": HEX64,
        "schema": "sulde-host-capability-observation-v1",
        "session_id": "sess-001",
        "source": "live_host_hook",
        "workspace_id": "sha256:" + "b" * 24,
    }
    row.update(overrides)
    return json.dumps(row, sort_keys=True, ensure_ascii=False)


def _obs_row(*, include_host: bool = True, include_st: bool = True, **overrides: object) -> str:
    row: dict[str, object] = {
        "schema": "sulde-advice-observation-v1",
        "time_ns": 1_796_700_770_282_045_000,
        "event": "PreInvocation",
    }
    if include_host:
        row["source_host"] = "agy"
    if include_st:
        row["session_type"] = "top_level"
    row.update({
        "signals": ["sig-a"],
        "authorizing": False,
        "effect_verified": False,
        "human_approval_observed": False,
        "session_sha256": HEX64,
        "call_sha256": HEX64,
        "tool_sha256": HEX64,
        "callback_status": "not_applicable",
    })
    row.update(overrides)
    return json.dumps(row, separators=(",", ":"), ensure_ascii=False)


def _kb_item(doc_id: str, score: float, *, role: str = "general", platform: str = "none", container: str = "tech-docs", source_path: str = "") -> dict[str, object]:
    return {
        "doc_id": doc_id, "title": doc_id, "role": role, "platform": platform,
        "container": container, "source_path": source_path or f"knowledge/{container}/{doc_id}.md",
        "score": score, "applicability": "apply", "evidence_status": "verified",
    }


class TestP13RecallLogElapsedMs(unittest.TestCase):
    def test_elapsed_ms_contract_kwonly_validation_and_observer_parity(self) -> None:
        self.assertEqual(len(RECALL_LOG.VALID_DROP_REASONS), 16)
        for fn in (RECALL_LOG.append_kb_recall, RECALL_LOG.append_mem_recall, KB_RECALL._log, MEM_RECALL._log):
            param = inspect.signature(fn).parameters["elapsed_ms"]
            self.assertEqual(param.kind, inspect.Parameter.KEYWORD_ONLY, fn.__name__)
            self.assertIsNone(param.default)

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self.assertTrue(RECALL_LOG.append_kb_recall(home, cwd="/repo", query="real query", platform=None, top_scores=[0.9], injected=["d1"], cli_status="ok", source_host="agy", elapsed_ms=0))
            self.assertTrue(RECALL_LOG.append_kb_recall(home, cwd="/repo", query="none elapsed", platform=None, top_scores=[], injected=[], cli_status="skipped", source_host="agy", drop_reason="trivial_or_noise"))
            self.assertTrue(RECALL_LOG.append_mem_recall(home, cwd="/repo", query="mem query", top_scores=[0.8], injected=[7], session_id="agy:s1", channel="agy", source_host="agy", elapsed_ms=42))
            for bad in (True, False, -1, 1.5, "5"):
                with self.subTest(bad=bad):
                    self.assertFalse(RECALL_LOG.append_kb_recall(home, cwd="/repo", query="bad", platform=None, top_scores=[], injected=[], cli_status="ok", elapsed_ms=bad))
                    self.assertFalse(RECALL_LOG.append_mem_recall(home, cwd="/repo", query="bad", top_scores=[], injected=[], session_id="agy:s1", channel="agy", elapsed_ms=bad))

            rows = [json.loads(ln) for ln in (home / RECALL_LOG.LOG_FILENAME).read_text(encoding="utf-8").splitlines()]
            self.assertEqual([len(rows), rows[0]["elapsed_ms"], "elapsed_ms" in rows[1], rows[2]["elapsed_ms"]], [3, 0, False, 42])
            for row in rows:
                self.assertIn(RECALL_LOG.classify_recall_source(row), {"kb", "mem"})
                self.assertTrue(RECALL_LOG.validate_current_recall_record(row))
            # Source-less v0 legacy KB row MUST still reject elapsed_ms
            v0_row = {k: v for k, v in rows[0].items() if k not in {"source", "source_host"}}
            self.assertIsNone(RECALL_LOG.classify_recall_source(v0_row))
            # Invalid elapsed_ms values rejected by both classifier and validator
            for bad in (True, -1, 1.5, "5", None):
                bad_row = {**rows[0], "elapsed_ms": bad}
                self.assertIsNone(RECALL_LOG.classify_recall_source(bad_row))
                self.assertFalse(RECALL_LOG.validate_current_recall_record(bad_row))

            snap = EVENT_OBSERVER.collect_snapshot(home, use_cache=False, include_events=False)
            self.assertEqual((snap["summary"]["contract_violations"], snap["summary"]["invalid_rows"]), (0, 0))
            from datetime import datetime, timezone
            counts = STATUS_SCRIPT.read_recall(home / RECALL_LOG.LOG_FILENAME, datetime.now(timezone.utc))
            self.assertEqual(counts["recall_today_unclassified_rows"], 0)

    def test_kb_and_mem_collect_emit_nonneg_int_elapsed_ms(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self.assertEqual(KB_RECALL.collect({"prompt": "ok", "cwd": "/repo", "client": "agy"}, home=home), [])
            with mock.patch.object(MEM_RECALL, "_memory_enabled", return_value=True):
                self.assertEqual(MEM_RECALL.collect({"prompt": "执行 2h 窗口监控采样，统计 sulde-status --json", "cwd": "/repo", "client": "agy", "session_id": "agy:m1"}, home=home), [])
            rows = [json.loads(ln) for ln in (home / RECALL_LOG.LOG_FILENAME).read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(rows), 2)
            for row in rows:
                self.assertIs(type(row.get("elapsed_ms")), int)
                self.assertGreaterEqual(row["elapsed_ms"], 0)
                self.assertTrue(RECALL_LOG.validate_current_recall_record(row))


class TestP13EventSummaryFiveGuardsAndSpeed(unittest.TestCase):
    def _check_truth(self, home: Path, *, persist: bool = False) -> dict:
        fast = EVENT_SUMMARY.collect_summary(home, persist_cache=persist)
        truth = EVENT_OBSERVER.collect_snapshot(home, use_cache=False, include_events=False)
        for key in ("summary", "sources", "asOfSeq", "sourceRevision", "privacy"):
            self.assertEqual(fast[key], truth[key], key)
        return fast

    def test_five_gate1_soundness_guards_and_zero_write_readonly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            (home / "advisory").mkdir()
            # Guard 1 (escapes), Guard 2 (provenance NaN/nested/bad/>512), Guard 3 (leap-year/bad dates + float time_ns),
            # Guard 4 (null/>256 sid, uppercase AGY, source_host="unknown" vs absent)
            hc_lines = [
                _hc_row(),
                _hc_row(at="2024-02-29T23:59:59.000000+00:00", provenance=None, session_id=None, workspace_id=None),
                _hc_row(at="2025-02-29T10:00:00.000000Z"),
                _hc_row(at="2026-02-30T10:00:00.000000Z"),
                _hc_row(event_id="ctrl-\u0001-esc"),
                _hc_row(provider="AGY"),
                _hc_row(session_id="x" * 257),
                _hc_row(capability_id="c" * 513),
                _hc_row(provenance={"nested": {"a": "b"}}),
                '{"a' 't":"2026-12-08T10:00:00.000000Z","capability_id":"c","contract_version":1,"event_id":"e","hook_event":"Stop","outcome":"observed","provenance":NaN,"provider":"agy","runtime_sha256":"r","schema":"sulde-host-capability-observation-v1","session_id":"s","source":"s","workspace_id":"w"}',
                "{malformed-json",
            ]
            (home / "host-capabilities.jsonl").write_bytes(("\n".join(hc_lines) + "\n").encode("utf-8"))

            obs_lines = [
                _obs_row(time_ns=1_796_700_770_000_000_000, source_host="agy", session_type="top_level"),
                _obs_row(time_ns=1_796_700_771_999_999_400, source_host="unknown", session_type="unknown", event="Stop"),
                _obs_row(time_ns=1_796_700_772_123_456_700, include_host=False, include_st=False, session_sha256=""),
                _obs_row(time_ns=1_796_700_773_000_000_000, event="bad\u0001ev"),
                _obs_row(time_ns=1_796_700_774_000_000_000, source_host="AGY"),
            ]
            (home / "advisory" / "observations.jsonl").write_bytes(("\n".join(obs_lines) + "\n").encode("utf-8"))

            before = _tree_state(home)
            with mock.patch.object(EVENT_OBSERVER._projection_cache, "write_cache", side_effect=AssertionError("ro write")):
                ro = self._check_truth(home, persist=False)
            self.assertEqual(_tree_state(home), before)
            self.assertEqual(ro["projectionCache"]["writeStatuses"], {"read_only": 2})
            sli = ro["summary"]["host_delivery_sli"]
            self.assertEqual(sli["by_host"].get("unknown"), 1)
            self.assertEqual(sli["by_host_event"].get("unknown", {}).get("Stop"), 1)
            self.assertEqual(sli["legacy_unattributed"], 1)
            self.assertEqual(ro["summary"]["by_provider"].get("system", 0), 2)

            # Guard 5: valid cache -> tail replay (prefix_hasher.copy()), then corrupt candidate -> safe fallback
            self._check_truth(home, persist=True)
            with (home / "host-capabilities.jsonl").open("ab") as fh:
                fh.write((_hc_row(at="2026-12-08T11:00:00.000000+00:00") + "\n").encode("utf-8"))
            tailed = self._check_truth(home, persist=False)
            self.assertEqual(tailed["projectionCache"]["sourcesTailReplayed"], 1)
            cache_files = list(EVENT_SUMMARY.cache_directory(home).glob("*.json"))
            env_obj = json.loads(cache_files[0].read_text(encoding="utf-8"))
            entry = next(iter(env_obj["sources"].values()))
            entry["offset"] = 999_999_999
            cache_files[0].write_text(json.dumps(env_obj), encoding="utf-8")
            rebuilt = self._check_truth(home, persist=False)
            self.assertEqual(rebuilt["projectionCache"]["entriesDiscarded"], 1)

    def test_fast_canonical_replay_benchmark_under_300ms(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            (home / "advisory").mkdir()
            (home / "host-capabilities.jsonl").write_bytes(((_hc_row() + "\n") * 3000).encode("utf-8"))
            (home / "advisory" / "observations.jsonl").write_bytes(((_obs_row() + "\n") * 3000).encode("utf-8"))
            t0 = time.perf_counter()
            res = EVENT_SUMMARY.collect_summary(home, persist_cache=False)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertEqual(res["summary"]["events_total"], 6000)
            self.assertLess(elapsed_ms, 300.0, f"6000-row fast replay took {elapsed_ms:.1f}ms")

    def test_read_only_tail_bytes_windowed_prior_gen_and_worktree_fastpath(self) -> None:
        from sulde.hygiene import worktree_radar

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            (home / "advisory").mkdir()
            rows = [_hc_row(event_id=f"ev-{i:04d}") for i in range(40)]
            hc = home / "host-capabilities.jsonl"
            hc.write_bytes(("\n".join(rows) + "\n").encode("utf-8"))
            before = _tree_state(home)
            # 1) Uncached file > cap -> bounded tail window, partial leading line discarded, 0 writes
            with mock.patch.object(EVENT_OBSERVER._projection_cache, "write_cache", side_effect=AssertionError("ro write")):
                win = EVENT_SUMMARY.collect_summary(home, persist_cache=False, read_only_tail_bytes=2048)
                proj = EVENT_OBSERVER.status_projection(home, persist_cache=False, read_only_tail_bytes=2048)
            self.assertEqual(_tree_state(home), before)
            self.assertTrue(win["projectionCache"].get("windowed"))
            self.assertEqual(win["projectionCache"].get("mode"), "windowed")
            self.assertEqual(win["sources"][0].get("mode"), "windowed")
            self.assertTrue(win["sources"][0].get("windowed"))
            self.assertGreater(win["summary"]["events_total"], 0)
            self.assertLess(win["summary"]["events_total"], 40)
            self.assertEqual(proj["event_contract_violations"], 0)
            # 2) read_only_tail_bytes=None stays 100% lossless
            full = EVENT_SUMMARY.collect_summary(home, persist_cache=False)
            self.assertEqual(full["summary"]["events_total"], 40)
            self.assertFalse(full["projectionCache"].get("windowed", False))
            # 3) Prior-generator cache reuse + incremental tail replay in bounded read-only mode (0 writes)
            EVENT_SUMMARY.collect_summary(home, persist_cache=True)
            cache_file = next(EVENT_SUMMARY.cache_directory(home).glob("*.json"))
            env = json.loads(cache_file.read_text(encoding="utf-8"))
            entry = next(iter(env["sources"].values()))
            entry["generator"] = "a" * 64
            entry["checksum"] = EVENT_OBSERVER.value_digest({k: v for k, v in entry.items() if k != "checksum"})
            cache_file.write_text(json.dumps(env), encoding="utf-8")
            snap = _tree_state(home)
            with mock.patch.object(EVENT_OBSERVER._projection_cache, "write_cache", side_effect=AssertionError("ro write")):
                reused = EVENT_SUMMARY.collect_summary(home, persist_cache=False, read_only_tail_bytes=2048)
            self.assertEqual(_tree_state(home), snap)
            self.assertEqual(reused["projectionCache"]["sourcesReused"], 1)
            self.assertEqual(reused["sources"][0].get("mode"), "reused")
            self.assertEqual(reused["summary"]["events_total"], 40)
            with hc.open("ab") as fh:
                fh.write((_hc_row(event_id="ev-0040") + "\n").encode("utf-8"))
            snap2 = _tree_state(home)
            with mock.patch.object(EVENT_OBSERVER._projection_cache, "write_cache", side_effect=AssertionError("ro write")):
                inc = EVENT_SUMMARY.collect_summary(home, persist_cache=False, read_only_tail_bytes=2048)
            self.assertEqual(_tree_state(home), snap2)
            self.assertEqual(inc["projectionCache"]["sourcesTailReplayed"], 1)
            self.assertEqual(inc["sources"][0].get("mode"), "incremental")
            self.assertEqual(inc["summary"]["events_total"], 41)
            # 4) Non-git directory spawns 0 git subprocesses in worktree_radar
            non_git = home / "plain-dir"
            non_git.mkdir()
            with mock.patch.object(worktree_radar, "_git", side_effect=AssertionError("unexpected git spawn")):
                report = worktree_radar.scan_worktree_conflicts(non_git)
            self.assertEqual(report.conflicts, ())
            self.assertEqual(report.worktrees, ())


class TestP21DistillProjectTagResolution(unittest.TestCase):
    def test_multi_tier_resolution_immutable_ro_and_zero_phantom_date_collisions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            kb = Path(td)
            db_path = kb / "memory.db"
            with contextlib.closing(sqlite3.connect(db_path)) as conn:
                conn.execute("CREATE TABLE mem_entries (id INTEGER PRIMARY KEY, project TEXT)")
                conn.executemany(
                    "INSERT INTO mem_entries (id, project) VALUES (?, ?)",
                    [
                        (5, "phantom-5"), (11, "phantom-11"), (23, "phantom-23"),
                        (30, "phantom-30"), (42, "proj-tagged"), (2026, "phantom-year"),
                        (101, "proj-alpha"), (102, "proj-beta"), (103, "proj-alpha"), (104, "unknown"),
                    ],
                )
                conn.commit()
            (kb / "distill-candidates.md").write_text(
                "### Layer1 问题卡 1\n- **证据状态**：verified\n- **问题类型**：bug-fix\n- **一手证据 entry_id**：101, 102, 103, 104\n- **沉淀候选**：core1\n\n"
                "### Layer1 问题卡 2\n- **证据状态**：verified\n- **问题类型**：bug-fix\n- **一手证据**：日志确认 entry_id=42 复现\n- **沉淀候选**：core2\n\n"
                "### Layer1 问题卡 3\n- **证据状态**：verified\n- **问题类型**：platform-fact\n- **任务目标**：排查定时上传进程树\n- **一手证据**：采样 2026-11-30 23:05 line 42 与 22:59\n- **沉淀候选**：core3\n\n"
                "### [proj-head] Layer1 问题卡 4\n- **证据状态**：verified\n- **问题类型**：workflow\n- **沉淀候选**：core4\n\n"
                "### Layer1 问题卡 5\n- **证据状态**：verified\n- **问题类型**：workflow\n- **任务与触发场景**：Sulde hook 延迟排查\n- **沉淀候选**：core5\n",
                encoding="utf-8",
            )
            res = read_distill_candidates(kb / "distill-candidates.md")
            self.assertEqual([c["project_tag"] for c in res["cards"]], ["proj-alpha", "proj-tagged", "", "proj-head", "sulde"])
            self.assertFalse(kb.joinpath("memory.db-wal").exists())
            self.assertFalse(kb.joinpath("memory.db-shm").exists())

        tmpl = (ROOT / "templates" / "knowledge" / "problem-card.md").read_text(encoding="utf-8")
        section = tmpl.split("## 任务与意图", 1)[1].lstrip().splitlines()[0]
        self.assertTrue(section.startswith("- **项目**："), section)


class TestP22KbCalibrationAndOrdinaryBudget(unittest.TestCase):
    def test_effective_score_presort_nonneg_gap_and_general_cap(self) -> None:
        sel = KB_RECALL._select_candidates_with_reason
        # Low-relevance general prose (0.64) dropped; structured role (0.58) kept
        self.assertEqual(sel([_kb_item("gen-low", 0.64, role="general")], set())[1:], ([], "below_threshold"))
        self.assertEqual(([x["doc_id"] for x in sel([_kb_item("str-ok", 0.58, role="route_positive")], set())[1]]), ["str-ok"])
        # Bonus-promoted ap-* (0.645, eff=0.685) beats general (0.680, eff=0.680) for top_platform & top-1
        _, win_plat, rsn_plat = sel(
            [_kb_item("gen-ios", 0.680, role="general", platform="ios"), _kb_item("ap-and", 0.645, role="general", platform="android", container="anti-patterns")],
            set(), detected_platform="android",
        )
        self.assertEqual(([x["doc_id"] for x in win_plat], rsn_plat), (["ap-and"], None))
        # Same-platform bonus-promoted ap-* (0.660, eff=0.700) above general (0.680) has gap=0.02 >= 0 and wins top-1
        _, win_same, rsn_same = sel(
            [_kb_item("gen-1", 0.680, role="general"), _kb_item("ap-1", 0.660, role="general", container="anti-patterns")],
            set(),
        )
        self.assertEqual(([x["doc_id"] for x in win_same], rsn_same), (["ap-1"], None))
        # MAX_GENERAL_INJECTED = 1: two high-scoring non-ap general docs inject only 1
        _, gen_cap, _ = sel([_kb_item("g1", 0.95, role="general"), _kb_item("g2", 0.80, role="general")], set())
        self.assertEqual([x["doc_id"] for x in gen_cap], ["g1"])
        # High-scoring general (0.95) + structured secondary (0.78, eff=0.82 -> gap=0.13 >= 0.12) injects 2 (<= 1 general)
        _, gen_mix, _ = sel([_kb_item("g1", 0.95, role="general"), _kb_item("s2", 0.78, role="route_positive")], set())
        self.assertEqual([x["doc_id"] for x in gen_mix], ["g1", "s2"])

    def test_ordinary_pre_invocation_clamped_to_900_and_stacked_p1_keeps_1480(self) -> None:
        self.assertEqual(AGY_ADAPTER.ORDINARY_PRE_INVOCATION_CHARS, 900)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, ws = root / "kb", root / "demo"
            home.mkdir()
            ws.mkdir()
            (ws / ".sulde-config.yaml").write_text("enabled: true\nenforcement_level: balanced\n", encoding="utf-8")
            big_kb = [
                f"[sulde-kb] 沉淀条目 {i}: {'K' * 240} [role=route_positive] → knowledge/kb-{i}.md"
                for i in range(4)
            ]
            with mock.patch.object(AGY_ADAPTER.kb_recall, "collect", return_value=big_kb), \
                 mock.patch.object(AGY_ADAPTER.mem_recall, "collect", return_value=[]):
                resp = AGY_ADAPTER.handle_event(
                    "PreInvocation",
                    {"conversationId": "conv-b14-ord-01", "workspacePath": str(ws), "initialNumSteps": 0, "lastUserInput": "查询普通开发问题并检查召回预算限制"},
                    home=home,
                )
            text = "\n".join(s["systemMessage"]["systemMessage"] for s in resp.get("injectSteps", []))
            self.assertGreater(len(text), 0)
            self.assertLessEqual(len(text), AGY_ADAPTER.ORDINARY_PRE_INVOCATION_CHARS)
            self.assertNotIn("[sulde-truncated:", text)
            self.assertEqual(text.count("["), text.count("]"))

            # Stacked heavy_p1_count >= 2 keeps MAX_PRE_INVOCATION_CHARS = 1480
            stacked_eval = {
                "context": "[Sulde 主动诊断] " + ("D" * 480) + "\n[Sulde 问题分流] " + ("T" * 420),
                "segments": {
                    "guidance": "", "guidance_tier": "", "guidance_reason": "", "goal": "", "issues": "", "risk": "",
                    "diagnosis": "[Sulde 主动诊断] " + ("D" * 480),
                    "triage": "[Sulde 问题分流] " + ("T" * 420),
                    "reuse": "",
                },
            }
            with mock.patch.object(AGY_ADAPTER, "guardian_evaluate", return_value=stacked_eval), \
                 mock.patch.object(AGY_ADAPTER.agy_dedup, "extract_segments", return_value=stacked_eval["segments"]), \
                 mock.patch.object(AGY_ADAPTER.agy_dedup, "filter_pre_invocation", return_value=[(1, stacked_eval["segments"]["diagnosis"]), (1, stacked_eval["segments"]["triage"])]), \
                 mock.patch.object(AGY_ADAPTER.kb_recall, "collect", return_value=[big_kb[0]]), \
                 mock.patch.object(AGY_ADAPTER.mem_recall, "collect", return_value=[]):
                resp2 = AGY_ADAPTER.handle_event(
                    "PreInvocation",
                    {"conversationId": "conv-b14-stack-02", "workspacePath": str(ws), "initialNumSteps": 0, "lastUserInput": "请排障并修复严重并发故障"},
                    home=home,
                )
            text2 = "\n".join(s["systemMessage"]["systemMessage"] for s in resp2.get("injectSteps", []))
            self.assertGreater(len(text2), AGY_ADAPTER.ORDINARY_PRE_INVOCATION_CHARS)
            self.assertLessEqual(len(text2), AGY_ADAPTER.MAX_PRE_INVOCATION_CHARS)
            self.assertNotIn("[sulde-truncated:", text2)


if __name__ == "__main__":
    unittest.main()
