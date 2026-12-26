"""Targeted revert-red regression tests for Sulde v0.13.7 (B-18) noise & speed patches."""

from __future__ import annotations

import os
import sys

sys.dont_write_bytecode = True
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")

from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

from sulde.advisory import evo_audit, host_envelope as he, problem_triage as pt
from sulde.loader import load_module, load_runtime_module

ROOT = Path(__file__).resolve().parents[1]

PROMPT_NOISE = load_module(ROOT / "hooks" / "lib" / "prompt_noise.py", name="sulde_b18_prompt_noise")
AGY_ADAPTER = load_module(ROOT / "hooks" / "lib" / "agy_adapter.py", name="sulde_b18_agy_adapter")
KB_RECALL = load_module(ROOT / "hooks" / "lib" / "kb_recall.py", name="sulde_b18_kb_recall")
STACK_AFFINITY = load_module(ROOT / "hooks" / "lib" / "stack_affinity.py", name="sulde_b18_stack_affinity")
MEM_FILTER = load_module(ROOT / "hooks" / "lib" / "mem_recall_filter.py", name="sulde_b18_mem_filter")
MEM_RECALL = load_module(ROOT / "hooks" / "lib" / "mem_recall.py", name="sulde_b18_mem_recall")
MEM_IPC = load_module(ROOT / "hooks" / "lib" / "mem_recall_ipc.py", name="sulde_b18_mem_ipc")
EXEC_METHOD = load_module(ROOT / "scripts" / "kb" / "execution_method.py", name="sulde_b18_exec_method")
HOST_CAPS = load_runtime_module("scripts/kb/host_capabilities.py", name="sulde_b18_host_caps")
KB_COMMON = load_runtime_module("tools/kb-index/common.py", name="sulde_b18_kb_common")


def _seed_kb(db_path: Path, rows: list[dict[str, str]]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(KB_COMMON.connect(db_path)) as conn:
        KB_COMMON.create_schema(conn)
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', '3')")
        for idx, row in enumerate(rows):
            cur = conn.execute(
                "INSERT INTO chunks(chunk_id, doc_id, title, section, role, container, platform, "
                "problem_type, evidence_status, source_path, text) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    f"{row['doc_id']}#{idx:04d}", row["doc_id"], row["title"], "适用信号",
                    row.get("role", "route_positive"), row.get("container", "anti-patterns"),
                    row.get("platform", "cross"), row.get("problem_type", "general"),
                    row.get("evidence_status", "verified"), row["source_path"], row["text"],
                ),
            )
            conn.execute("INSERT INTO chunks_fts(rowid, seg_text) VALUES (?, ?)", (cur.lastrowid, f"{row['title']} {row['text']}"))
        conn.commit()


class TestB18EnvelopeAndShortApproval(unittest.TestCase):
    def test_structworker_orca_sent_and_reply_quote_stripping(self) -> None:
        wrapped = (
            "──── From: STRUCTWORKER_01 (completed) ────\n"
            "Subject: Multi-replica SQLite lock architecture plan ready\n"
            "[Payload: /tmp/demo.json]\n"
            "────────────────────────\n\n"
            "[Orca sent automated update for Item 190]\n"
            "> Replying to the earlier message from Leo:\n"
            "> 请确认是否按此架构改造方案实施修复\n\n"
            "按照建议来实施"
        )
        self.assertTrue(he.starts_with_orca_status_mail(wrapped))
        self.assertTrue(he.starts_with_host_envelope(wrapped))
        self.assertEqual(he.strip_host_envelope(wrapped), "按照建议来实施")
        self.assertTrue(he.is_short_approval_or_continuation(wrapped))

        # Interior markdown blockquote in real prompt must remain untouched
        interior = "排查配置解析异常：\n> quote inside user prose\n修复 parser.py 边界条件"
        self.assertEqual(he.strip_host_envelope(interior), interior)
        self.assertFalse(he.is_short_approval_or_continuation(interior))

    def test_short_approval_zero_injection_in_pre_invocation_and_positive_retention(self) -> None:
        approvals = (
            "A",
            "方案 A",
            "确认",
            "继续",
            "按照建议来实施",
            "同意，按方案 A 推进吧",
            "[Orca sent status]\n> Replying to the earlier message from owner\n> 请确认\n\n方案 A",
        )
        for text in approvals:
            with self.subTest(approval=text[:30]):
                self.assertTrue(he.is_short_approval_or_continuation(text))
                self.assertTrue(PROMPT_NOISE.is_trivial_recall_prompt(text))
                self.assertEqual(pt.evaluate_triage_hint(text)[0], "")
                self.assertEqual(EXEC_METHOD.diagnostic_hint(text, interactive=True), "")

        non_approvals = (
            "修复 auth.py 中的登录超时报错",
            "排查多副本 SQLite 锁死根因",
            "方案 A 为什么会导致内存泄漏？",
            "按方案 A 重构 hooks/lib/kb_recall.py",
        )
        for text in non_approvals:
            with self.subTest(real_prompt=text):
                self.assertFalse(he.is_short_approval_or_continuation(text))

        with tempfile.TemporaryDirectory(prefix="sulde-b18-preinv-") as td:
            home, ws = Path(td) / "kb", Path(td) / "ws"
            home.mkdir(); ws.mkdir()
            (ws / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
            with mock.patch.object(AGY_ADAPTER, "guardian_observe") as obs:
                resp = AGY_ADAPTER.handle_event(
                    "PreInvocation",
                    {
                        "conversationId": "conv-b18-short-1",
                        "workspacePath": str(ws),
                        "lastUserInput": (
                            "──── From: STRUCTWORKER_42 ────\n"
                            "Subject: 架构改造方案已就绪\n"
                            "────────────────────────\n"
                            "> Replying to the earlier message from coordinator\n"
                            "> 请确认是否实施\n\n按照建议来实施"
                        ),
                    },
                    home=home,
                )
            self.assertEqual(resp, {"terminationBehavior": ""})
            self.assertNotIn("injectSteps", resp)
            obs.assert_called_once()


class TestB18KbFastpathCrossStackAndCooldown(unittest.TestCase):
    def test_kb_auto_fastpath_cross_stack_ap0264_0269_and_session_cooldown(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sulde-b18-kb-") as td:
            root = Path(td).resolve()
            home, py_ws = root / "kb", root / "web-py"
            py_ws.mkdir()
            (py_ws / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
            corpus = [
                {
                    "doc_id": "tech-docs/案例研究/01-Android媒体与性能工程/视频列表四类典型缺陷",
                    "title": "视频列表四类典型缺陷与离屏渲染架构",
                    "platform": "none",
                    "container": "case-studies",
                    "source_path": "knowledge/tech-docs/案例研究/01-Android媒体与性能工程/视频列表四类典型缺陷与离屏渲染架构.md",
                    "text": "离屏渲染 视频列表 widescreen layout 性能优化 排查卡顿",
                },
                {
                    "doc_id": "tech-docs/案例研究/06-HarmonyOS-ArkUI工程/SSE流式响应",
                    "title": "SSE流式响应的生命周期与分帧",
                    "platform": "none",
                    "container": "case-studies",
                    "source_path": "knowledge/tech-docs/案例研究/06-HarmonyOS-ArkUI工程/SSE流式响应的生命周期与分帧.md",
                    "text": "SSE 流式响应 分帧 生命周期 宽屏 prose 校验",
                },
                {
                    "doc_id": "ap-0269",
                    "title": "Widescreen Web Narrow Prose Mismatch",
                    "platform": "web",
                    "container": "anti-patterns",
                    "source_path": "knowledge/anti-patterns/0269-widescreen-web-narrow-prose-mismatch-and-cached-verify.md",
                    "text": "widescreen web narrow prose mismatch cached verify layout 宽屏排版校验",
                },
                {
                    "doc_id": "work-model/task-schema-v3",
                    "title": "Task / Handoff Schema v3",
                    "platform": "none",
                    "container": "work-model",
                    "source_path": "knowledge/work-model/task-schema-v3.md",
                    "text": "task-schema-v3 handoff schema dispatch payload validation contract",
                },
            ]
            _seed_kb(home / "kb.db", corpus)

            # 1) Non-mobile workspace filters 01-Android* and 06-HarmonyOS* while keeping ap-0269
            with mock.patch.object(KB_RECALL.kb_cli, "run_cli", side_effect=AssertionError("CLI must not spawn in default fastpath")):
                t0 = time.perf_counter()
                lines = KB_RECALL.collect(
                    {
                        "prompt": "排查 widescreen web narrow prose mismatch 宽屏排版校验 与 离屏渲染 视频列表",
                        "cwd": str(py_ws),
                        "session_id": "agy:b18-fast-1",
                        "client": "agy",
                    },
                    home=home,
                    now_ts=10_000.0,
                )
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.assertLess(elapsed_ms, 150.0)
            self.assertEqual(len(lines), 1)
            self.assertIn("ap-0269", lines[0])

            # 2) Same-session cooldown suppresses task-schema-v3 within window, allows after window, preserves mem:* keys
            sess_file = home / "session-recall" / "agy_b18-cool.json"
            sess_file.parent.mkdir(parents=True, exist_ok=True)
            sess_file.write_text(json.dumps({"injected": ["mem:42"]}), encoding="utf-8")
            with mock.patch.object(KB_RECALL.kb_cli, "run_cli", side_effect=AssertionError("CLI must not spawn")):
                first = KB_RECALL.collect(
                    {"prompt": "检查 task-schema-v3 handoff schema dispatch payload validation contract", "cwd": str(py_ws), "session_id": "agy:b18-cool", "client": "agy"},
                    home=home, cooldown_seconds=1800, now_ts=20_000.0,
                )
                second = KB_RECALL.collect(
                    {"prompt": "检查 task-schema-v3 handoff schema dispatch payload validation contract", "cwd": str(py_ws), "session_id": "agy:b18-cool", "client": "agy"},
                    home=home, cooldown_seconds=1800, now_ts=20_300.0,
                )
                third = KB_RECALL.collect(
                    {"prompt": "检查 task-schema-v3 handoff schema dispatch payload validation contract", "cwd": str(py_ws), "session_id": "agy:b18-cool", "client": "agy"},
                    home=home, cooldown_seconds=1800, now_ts=22_000.0,
                )
            self.assertEqual(len(first), 1)
            self.assertIn("work-model/task-schema-v3", first[0])
            self.assertEqual(second, [])
            self.assertEqual(len(third), 1)
            saved = json.loads(sess_file.read_text(encoding="utf-8"))
            self.assertIn("mem:42", saved["injected"])

            # P1-1: Expired KB doc pruned when a second doc is injected MUST NOT become permanently suppressed
            sess_multi = home / "session-recall" / "agy_b18-multi.json"
            sess_multi.write_text(json.dumps({"injected": ["mem:99"]}), encoding="utf-8")
            with mock.patch.object(KB_RECALL.kb_cli, "run_cli", side_effect=AssertionError("CLI must not spawn")):
                a1 = KB_RECALL.collect(
                    {"prompt": "排查 widescreen web narrow prose mismatch 宽屏排版校验", "cwd": str(py_ws), "session_id": "agy:b18-multi", "client": "agy"},
                    home=home, cooldown_seconds=1800, now_ts=30_000.0,
                )
                b1 = KB_RECALL.collect(
                    {"prompt": "检查 task-schema-v3 handoff schema dispatch payload validation contract", "cwd": str(py_ws), "session_id": "agy:b18-multi", "client": "agy"},
                    home=home, cooldown_seconds=1800, now_ts=32_000.0,
                )
                a2 = KB_RECALL.collect(
                    {"prompt": "排查 widescreen web narrow prose mismatch 宽屏排版校验", "cwd": str(py_ws), "session_id": "agy:b18-multi", "client": "agy"},
                    home=home, cooldown_seconds=1800, now_ts=32_001.0,
                )
            self.assertEqual((len(a1), len(b1), len(a2)), (1, 1, 1))
            self.assertIn("ap-0269", a2[0])
            self.assertIn("mem:99", json.loads(sess_multi.read_text(encoding="utf-8"))["injected"])

            # P1-2: Dual-platform mobile docs classify as mobile_generic (kept on iOS & Android, dropped on Python)
            dual_docs = [
                {"doc_id": "platform-kb/mobile-android-ios/api", "platform": "cross", "source_path": "knowledge/platform-kb/mobile-android-ios/平台API速查表.md", "title": "API"},
                {"doc_id": "ap-0102", "platform": "cross", "source_path": "knowledge/anti-patterns/0102-android-ios-webview-evaluatejavascript-localstorage-injection.md", "title": "WebView"},
            ]
            for d in dual_docs:
                self.assertEqual(STACK_AFFINITY.candidate_mobile_platform(d), "mobile_generic")
            ios_ws = root / "ios-app"
            ios_ws.mkdir(); (ios_ws / "Podfile").write_text("platform :ios, '16.0'\n", encoding="utf-8")
            kept_ios, dropped_ios = STACK_AFFINITY.filter_cross_stack_candidates(dual_docs, cwd=ios_ws, prompt="排查页面问题")
            kept_py, dropped_py = STACK_AFFINITY.filter_cross_stack_candidates(dual_docs, cwd=py_ws, prompt="排查页面问题")
            self.assertEqual((len(kept_ios), dropped_ios), (2, 0))
            self.assertEqual((len(kept_py), dropped_py), (0, 2))


class TestB18MemProjectWeightAndTimeDecay(unittest.TestCase):
    def test_current_project_boost_and_old_resolved_or_user_decay(self) -> None:
        now = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)
        fresh_same = {
            "id": 1, "project": "sulde", "role": "assistant", "score": 0.80,
            "ts": (now - timedelta(days=2)).isoformat(),
            "content": "sulde hook fastpath invariant keeps kb recall under 20ms.",
        }
        fresh_sibling = {
            "id": 2, "project": "sibling-proj", "role": "assistant", "score": 0.85,
            "ts": (now - timedelta(days=2)).isoformat(),
            "content": "sibling-proj hook fastpath note for another service.",
        }
        old_resolved = {
            "id": 3, "project": "sulde", "role": "assistant", "score": 0.90,
            "ts": (now - timedelta(days=40)).isoformat(),
            "content": "已解决历史部署超时故障，问题已闭合并结案。",
        }
        old_user_q = {
            "id": 4, "project": "sulde", "role": "user", "score": 0.88,
            "ts": (now - timedelta(days=35)).isoformat(),
            "content": "请问为什么当时 hook 触发比较慢，怎么排查？",
        }
        durable_summary = {
            "id": 5, "project": "sulde", "role": "summary", "score": 0.80,
            "ts": (now - timedelta(days=60)).isoformat(),
            "content": "核心架构摘要：保持纯 LF 与 0 .pyc 交付不变量。",
        }

        m_same = MEM_FILTER.compute_memory_rank_multiplier(fresh_same, project="sulde", now=now)
        m_sib = MEM_FILTER.compute_memory_rank_multiplier(fresh_sibling, project="sulde", now=now)
        m_res = MEM_FILTER.compute_memory_rank_multiplier(old_resolved, project="sulde", now=now)
        m_user = MEM_FILTER.compute_memory_rank_multiplier(old_user_q, project="sulde", now=now)
        m_sum = MEM_FILTER.compute_memory_rank_multiplier(durable_summary, project="sulde", now=now)

        self.assertGreater(m_same, m_sib)
        self.assertGreater(m_same, m_res)
        self.assertGreater(m_same, m_user)
        self.assertEqual(m_sum, MEM_FILTER.PROJECT_MATCH_BOOST)

        with mock.patch.object(MEM_RECALL, "_project_group", return_value=frozenset({"sulde", "sibling-proj"})):
            selected = MEM_RECALL.select_recall_items(
                "排查 hook 延迟与快路径约束",
                "sulde",
                [old_resolved, old_user_q, fresh_sibling, fresh_same],
                now=now,
            )
        self.assertEqual(selected[0]["id"], 1)

        # P1-3: mem_recall_ipc must not let <0.50 below-threshold noise evict >=0.80 memories before limit truncation
        with tempfile.TemporaryDirectory(prefix="sulde-b18-memipc-") as td:
            mhome = Path(td)
            mdb = mhome / "memory.db"
            with closing(sqlite3.connect(mdb)) as conn:
                conn.executescript(
                    "CREATE TABLE mem_entries (id INTEGER PRIMARY KEY, project TEXT, session_id TEXT, source_host TEXT, role TEXT, content TEXT, ts TEXT);"
                    "CREATE VIRTUAL TABLE mem_fts USING fts5(content);"
                )
                old_ts = (now - timedelta(days=35)).isoformat()
                fresh_ts = (now - timedelta(days=1)).isoformat()
                rows = [
                    (1, "sulde", "s-old", "agy", "assistant", "kb_recall fastpath cooldown sqlite fts5 精确诊断记录与配置约定", old_ts),
                    (2, "sulde", "s-new", "agy", "assistant", "kb_recall 必须 仅提及单个词的普通日志行", fresh_ts),
                    (3, "sulde", "s-new2", "agy", "assistant", "kb_recall 禁止 仅提及单个词的另一条普通行", fresh_ts),
                ]
                for r in rows:
                    conn.execute("INSERT INTO mem_entries VALUES (?, ?, ?, ?, ?, ?, ?)", r)
                    conn.execute("INSERT INTO mem_fts(rowid, content) VALUES (?, ?)", (r[0], r[5]))
                conn.commit()
            req = MEM_IPC.build_request("kb_recall fastpath cooldown sqlite fts5", project="sulde", scope_projects=["sulde"], limit=1, exclude_recent=0)
            resp = MEM_IPC.search_sqlite_fast_fts(mhome, req)
            self.assertTrue(resp["ok"])
            self.assertEqual([item["id"] for item in resp["results"]], [1])


class TestB18HostCapabilitiesFingerprintDedup(unittest.TestCase):
    def test_duplicate_fingerprint_zero_append_changed_and_corrupt_tail_append(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sulde-b18-hc-") as td:
            home = Path(td) / "kb"
            ws1 = Path(td) / "ws1"
            ws2 = Path(td) / "ws2"
            ws1.mkdir(); ws2.mkdir()
            t0 = datetime(2026, 12, 25, 10, 0, tzinfo=timezone.utc)
            log_path = HOST_CAPS.observation_path(home)

            def _rec(event: str, *, ws: Path = ws1, at: datetime = t0, call_id: str = "") -> dict:
                HOST_CAPS.provision_provenance_key(home)
                proof = HOST_CAPS.issue_host_provenance(
                    provider="agy", hook_event=event, session_id="s-b18",
                    workspace=ws, call_id=call_id, home=home, now=at,
                )
                return HOST_CAPS.record_observation(
                    provider="agy", hook_event=event, session_id="s-b18",
                    workspace=ws, call_id=call_id, source="live_host_hook",
                    home=home, provenance=proof, now=at,
                )

            # Repeated alternating PreInvocation / PostToolUse / PostInvocation in same turn -> 3 lines total, not 15
            for i in range(5):
                _rec("PreInvocation", at=t0 + timedelta(seconds=i * 10))
                _rec("PostToolUse", at=t0 + timedelta(seconds=i * 10 + 1), call_id=f"c-{i}")
                _rec("PostInvocation", at=t0 + timedelta(seconds=i * 10 + 2))
            lines_before = log_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines_before), 3)

            # Changed capability fingerprint (different workspace) -> appends 1 line immediately
            _rec("PreInvocation", ws=ws2, at=t0 + timedelta(seconds=60))
            self.assertEqual(len(log_path.read_text(encoding="utf-8").splitlines()), 4)

            # Empty / corrupted tail forces 1 recovery append
            log_path.write_bytes(b"{corrupt-tail")
            _rec("PreInvocation", ws=ws2, at=t0 + timedelta(seconds=70))
            self.assertIn("PreInvocation", log_path.read_text(encoding="utf-8", errors="replace"))

            # P1-4a: Unverified / wrong-key tail MUST NOT suppress a validly signed observation
            home_rot = Path(td) / "kb-rot"
            HOST_CAPS.provision_provenance_key(home_rot)
            proof_ok = HOST_CAPS.issue_host_provenance(
                provider="agy", hook_event="SessionStart", session_id="s-rot",
                workspace=ws1, home=home_rot, now=t0,
            )
            HOST_CAPS.record_observation(
                provider="agy", hook_event="SessionStart", session_id="s-rot",
                workspace=ws1, source="live_host_hook", home=home_rot, provenance=proof_ok, now=t0,
            )
            # Rotate key so previous tail row becomes invalid under current key
            HOST_CAPS.provenance_key_path(home_rot).write_bytes(b"\xab" * 32)
            proof_new = HOST_CAPS.issue_host_provenance(
                provider="agy", hook_event="SessionStart", session_id="s-rot",
                workspace=ws1, home=home_rot, now=t0 + timedelta(seconds=5),
            )
            HOST_CAPS.record_observation(
                provider="agy", hook_event="SessionStart", session_id="s-rot",
                workspace=ws1, source="live_host_hook", home=home_rot, provenance=proof_new, now=t0 + timedelta(seconds=5),
            )
            self.assertEqual(len(HOST_CAPS.observation_path(home_rot).read_text(encoding="utf-8").splitlines()), 2)

            # P1-4b: Interleaved c-1 fail -> c-2 ok -> c-1 retry MUST append recovery observation
            home_rec = Path(td) / "kb-rec"
            HOST_CAPS.provision_provenance_key(home_rec)
            def _rec_tool(ev: str, call_id: str, at: datetime) -> None:
                pr = HOST_CAPS.issue_host_provenance(
                    provider="codex", hook_event=ev, session_id="s-rec",
                    workspace=ws1, call_id=call_id, home=home_rec, now=at,
                )
                HOST_CAPS.record_observation(
                    provider="codex", hook_event=ev, session_id="s-rec",
                    workspace=ws1, call_id=call_id, source="live_host_hook", home=home_rec, provenance=pr, now=at,
                )
            _rec_tool("PreToolUse", "c-0", t0)
            _rec_tool("PostToolUse", "c-0", t0 + timedelta(seconds=1))
            HOST_CAPS.record_hook_failure(
                provider="codex", hook_event="PostToolUse", stage="runtime", error_kind="RuntimeError",
                session_id="s-rec", workspace=ws1, call_id="c-1", exit_code=1, home=home_rec, now=t0 + timedelta(seconds=5),
            )
            _rec_tool("PostToolUse", "c-2", t0 + timedelta(seconds=6))
            _rec_tool("PostToolUse", "c-1", t0 + timedelta(seconds=7))
            proj = HOST_CAPS.hook_failure_projection(home_rec, provider="codex", session_id="s-rec", workspace=ws1)
            self.assertEqual(proj["current_lane"][0]["status"], "callback_recovered")


class TestB18LfAndZeroModelCoupling(unittest.TestCase):
    def test_modified_b18_files_are_pure_lf_and_zero_model_names(self) -> None:
        files = (
            "sulde/advisory/host_envelope.py",
            "sulde/advisory/problem_triage.py",
            "sulde/advisory/upgrade_proof_probes.py",
            "hooks/lib/prompt_noise.py",
            "hooks/lib/agy_adapter.py",
            "hooks/lib/kb_recall.py",
            "hooks/lib/stack_affinity.py",
            "hooks/lib/mem_recall_filter.py",
            "hooks/lib/mem_recall.py",
            "hooks/lib/mem_recall_ipc.py",
            "hooks/user_prompt_submit.py",
            "scripts/kb/execution_method.py",
            "scripts/kb/host_capabilities.py",
            "tests/test_v0137_b18_noise_speed.py",
        )
        for rel in files:
            raw = (ROOT / rel).read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf") or b"\r" in raw, f"LF/BOM error in {rel}")
            self.assertEqual(evo_audit._MODEL_TOKEN_RE.findall(raw.decode("utf-8")), [], f"model name in {rel}")


if __name__ == "__main__":
    unittest.main()
