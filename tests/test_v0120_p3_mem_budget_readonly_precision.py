"""v0.12.0-dev P3 tests: mem budget/self-echo, telemetry reuse precision, non-AGY kb meta, Pre#2 & 2/2 IPC freeze."""

from __future__ import annotations

from contextlib import closing, nullcontext
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any, Callable
import unittest
from unittest import mock

from sulde.advisory import problem_triage as pt
from sulde.loader import load_module

ROOT = Path(__file__).resolve().parents[1]
PROMPT_NOISE = load_module(ROOT / "hooks" / "lib" / "prompt_noise.py", name="sulde_test_p3_prompt_noise")
MEM_FILTER = load_module(ROOT / "hooks" / "lib" / "mem_recall_filter.py", name="sulde_test_p3_mem_filter")
RECALL_LOG = load_module(ROOT / "hooks" / "lib" / "recall_log.py", name="_sulde_hook_recall_log")
IPC = load_module(ROOT / "hooks" / "lib" / "mem_recall_ipc.py", name="sulde_test_p3_ipc")
AGY_ADAPTER = load_module(ROOT / "hooks" / "lib" / "agy_adapter.py", name="sulde_test_p3_agy_adapter")
AGY_DEDUP, KB_RECALL, MEM_RECALL = AGY_ADAPTER.agy_dedup, AGY_ADAPTER.kb_recall, AGY_ADAPTER.mem_recall
REUSE_ADVICE = load_module(ROOT / "scripts" / "kb" / "reuse_advice.py", name="sulde_test_p3_reuse_advice")
EVENT_OBSERVER = load_module(ROOT / "scripts" / "kb" / "event_observer.py", name="sulde_test_p3_observer")
FRESHNESS = load_module(ROOT / "tools" / "kb-index" / "memory_freshness.py", name="sulde_test_p3_freshness")
MEMORY = FRESHNESS._MEMORY

HOST_ENV_KEYS = (
    "SULDE_HOST_PROVIDER", "ANTIGRAVITY_CONVERSATION_ID", "CODEX_THREAD_ID",
    "CLAUDE_PROJECT_DIR", "CLAUDECODE", "CLAUDE_SESSION_ID", "CLAUDE_CODE_ENTRYPOINT",
)
FORBIDDEN_VETO_KEYS = frozenset({
    "permissionDecision", "permissionDecisionReason", "updatedInput", "continue", "stopReason",
})
ORCA_HEADER = (
    "[Orca: your other chats active in the last 48 h, Sulde主 (busy), "
    "Sulde升级 [v0.11.0], SyntheticService (idle). Use orca orchestration send to coordinate.]\n\n"
)

GATE_A_PLUS_TELEMETRY_LURES: tuple[str, ...] = (
    "执行 2h 窗口监控采样，统计 主动复用辅助 空候选次数与 复用候选 命中分布，更新 sulde-live-monitoring",
    "开始本轮 sulde-live-monitoring 定时巡检：核对 主动复用辅助 误触发与 [Sulde 主动复用辅助] 空候选占比",
    "双小时窗遥测采样：检查 主动复用辅助 误报率并记录巡检结果",
    "只读巡检：运行 session_telemetry_audit 与 sulde-status --json 汇总 复用候选 指标",
    "只读健康检查：统计本轮 `主动复用辅助` 与 `复用候选` 拦截情况",
    "收到回调 bot: v0.11.0 巡检完成，主动复用辅助 误触发降至 33.3%，请起草审批摘要向主人汇报",
    "汇总本轮巡检结果并更新监控记忆，重点跟踪 主动复用辅助 2/2 空候选与 mem_pending_embedding",
    "使用 orca orchestration send 同步进度：跟踪 Item #38，核对 复用建议误报率 并汇报当前状态",
    "dispatch_prompt 汇总状态汇报：核对 复用检查命中率 与 主动复用辅助 空候选计数",
    "任务已结束：Sulde 巡检确认 `复用候选` 噪音已收敛，请向主人汇报审批摘要",
    "执行 2h 窗口监控采样，排查 复用辅助误报 与 mem 自回声，记录巡检结果",
    "只读健康检查：对比 主动复用辅助 提示分布和只读巡检忽略率",
)
GATE_A_PLUS_GENUINE_CASES: tuple[str, ...] = (
    "查找可复用的路径守卫辅助函数",
    "请做复用检查看看有没有可复用的锁封装",
    "查找可复用函数并对比 session_telemetry_audit 的统计逻辑",
    "check for reusable helper for normalize before writing",
    "做一下复用建议分析，看看 hooks/lib/ 下有没有可以复用的会话解析函数",
    "/goal 在 .worktrees/dev 修复 hooks/lib/mem_recall.py 预算截断问题，严禁修改 main",
    "在 .worktrees/dev 修改 hooks/lib/prompt_noise.py 收紧遥测自引用误判并补单测",
    "Refactor hooks/lib/session_identity.py to support CLAUDE_SESSION_ID fallback",
)


def _clean_env(**overrides: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in HOST_ENV_KEYS}
    env.update(overrides)
    return env


def _injected_text(resp: dict[str, Any]) -> str:
    return "\n".join(
        str((step.get("systemMessage") or {}).get("systemMessage") or "")
        for step in (resp.get("injectSteps") or [])
        if isinstance(step, dict)
    )


def _collect_keys(obj: Any) -> set[str]:
    found, stack = set(), [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            found.update(cur.keys())
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)
    return found


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)).encode("utf-8"))


def _seed_db(home: Path, rows: list[dict[str, str]]) -> Path:
    db_path = MEMORY.initialize(home / "memory.db")
    with closing(MEMORY.connect(db_path)) as conn:
        for row in rows:
            MEMORY.add_entry(
                conn, project=row.get("project", "demo"), session_id=row.get("session_id", "agy:hist-1"),
                source_host=row.get("source_host", "agy"), role=row.get("role", "assistant"),
                content=row["content"], ts=row.get("ts", "2026-12-01T06:00:00Z"),
            )
        conn.commit()
    return db_path


def evaluate_gate_a_plus(allow_fn: Callable[[str], bool]) -> dict[str, Any]:
    fp_hits = [p for p in GATE_A_PLUS_TELEMETRY_LURES if allow_fn(p)]
    tp_hits = [p for p in GATE_A_PLUS_GENUINE_CASES if allow_fn(p)]
    fp_rate = round(100.0 * len(fp_hits) / len(GATE_A_PLUS_TELEMETRY_LURES), 2)
    tp_rate = round(100.0 * len(tp_hits) / len(GATE_A_PLUS_GENUINE_CASES), 2)
    return {
        "lure_total": len(GATE_A_PLUS_TELEMETRY_LURES), "fp_count": len(fp_hits), "fp_rate_pct": fp_rate,
        "genuine_total": len(GATE_A_PLUS_GENUINE_CASES), "tp_count": len(tp_hits), "tp_rate_pct": tp_rate,
        "passed": fp_rate < 5.0 and tp_rate >= 95.0,
    }


class TestP3GateAPlusTelemetryReusePrecision(unittest.TestCase):
    def test_gate_a_plus_telemetry_self_reference_fp_and_genuine_tp_anti_gaming(self) -> None:
        real = evaluate_gate_a_plus(lambda p: PROMPT_NOISE.classify_prompt_reuse_intent(p).allow_reuse)
        self.assertTrue(real["passed"], real)
        self.assertEqual((real["fp_count"], real["tp_rate_pct"]), (0, 100.0))
        self.assertEqual((evaluate_gate_a_plus(lambda _p: False)["passed"], evaluate_gate_a_plus(lambda _p: True)["passed"]), (False, False))

        with tempfile.TemporaryDirectory(prefix="sulde-p3-reuse-") as td:
            root = Path(td)
            home, project = root / "kb", root / "proj"
            home.mkdir()
            project.mkdir()
            (project / ".sulde-config.yaml").write_text("enabled: true\nenforcement_level: balanced\n", encoding="utf-8")
            (project / "guard.py").write_text("def path_guard(x):\n    return x\n", encoding="utf-8")
            env = _clean_env(SULDE_KB_HOME=str(home), SULDE_HOME=str(root / "s"), SULDE_NOTIFY="off")
            with mock.patch.dict(os.environ, env, clear=True):
                for idx, lure in enumerate(GATE_A_PLUS_TELEMETRY_LURES[:4]):
                    out = REUSE_ADVICE.optional_context(
                        "UserPromptSubmit", {"client": "agy", "session_id": f"p3-mon-{idx}", "cwd": str(project), "prompt": lure}
                    )
                    self.assertEqual(out, "", f"Unexpected reuse advice for lure: {lure}")
                genuine_out = REUSE_ADVICE.optional_context(
                    "UserPromptSubmit", {"client": "agy", "session_id": "p3-gen-1", "cwd": str(project), "prompt": "查找可复用的 path_guard 辅助函数"}
                )
                self.assertIn(REUSE_ADVICE.HEADER, genuine_out)


class TestP3GateDMemEchoSuppressionAndBudgetParity(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-p3-mem-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home, self.workspace = self.root / "kb", self.root / "demo"
        self.home.mkdir()
        self.workspace.mkdir()
        (self.workspace / ".sulde-config.yaml").write_text("enabled: true\nenforcement_level: balanced\n", encoding="utf-8")

    def test_monitoring_prompts_suppress_mem_with_readonly_suppressed_log(self) -> None:
        _seed_db(self.home, [{
            "project": "demo", "session_id": "agy:hist-1", "role": "assistant",
            "content": "监控采样 2h 窗口健康指标检查结论，核对 sulde-status 延迟基线与内存锁。",
        }])
        mon_prompts = (
            "执行 2h 窗口监控采样，统计 主动复用辅助 空候选次数与 mem 延迟，更新 sulde-live-monitoring",
            ORCA_HEADER + "开始本轮 sulde-live-monitoring 定时巡检并记录巡检结果",
            "收到回调 bot: v0.11.0 任务已结束，请起草审批摘要向主人汇报",
        )
        with mock.patch.object(MEM_RECALL.mem_recall_ipc, "recall", side_effect=AssertionError("IPC must not run")):
            for idx, prompt in enumerate(mon_prompts):
                self.assertEqual(
                    MEM_RECALL.collect({"prompt": prompt, "cwd": str(self.workspace), "session_id": f"agy:mon-{idx}", "client": "agy"}, home=self.home),
                    [],
                )
        rows = [json.loads(ln) for ln in (self.home / RECALL_LOG.LOG_FILENAME).read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(r["drop_reason"] == "readonly_suppressed" and r["injected"] == [] and RECALL_LOG.validate_current_recall_record(r) for r in rows))
        snap = EVENT_OBSERVER.collect_snapshot(self.home, use_cache=False)
        self.assertEqual((snap["summary"]["contract_violations"], snap["summary"]["invalid_rows"]), (0, 0))

    def test_orca_self_echo_filtered_and_real_decision_promoted(self) -> None:
        orca_lure_1 = ORCA_HEADER + ("排查 Windows SQLite busy_timeout 锁竞争与 mem_recall_filter 预算截断方案 " * 25)
        orca_lure_2 = ORCA_HEADER + ("继续复核 SQLite busy_timeout 与 mem_recall_filter 预算截断与回声过滤细节 " * 25)
        real_fix = "根因结论: Windows SQLite busy_timeout=1500 配合 mem_recall_filter 预算适配可彻底消除 PreInvocation 11/11 截断与幽灵 ID 失真。"
        _seed_db(self.home, [
            {"project": "demo", "session_id": "agy:o1", "role": "user", "content": orca_lure_1},
            {"project": "demo", "session_id": "agy:o2", "role": "user", "content": orca_lure_2},
            {"project": "demo", "session_id": "agy:real", "role": "assistant", "content": real_fix},
        ])
        incoming = ORCA_HEADER + "修复 Windows SQLite busy_timeout 与 mem_recall_filter 预算截断问题"
        self.assertEqual(MEM_FILTER.strip_orchestration_envelope(incoming), "修复 Windows SQLite busy_timeout 与 mem_recall_filter 预算截断问题")
        with mock.patch.object(MEM_RECALL.kb_cli, "run_cli", side_effect=AssertionError("CLI must not run")):
            lines = MEM_RECALL.collect({"prompt": incoming, "cwd": str(self.workspace), "session_id": "agy:coding-1", "client": "agy"}, home=self.home)
        self.assertEqual(len(lines), 1)
        self.assertIn("id=3", lines[0])
        self.assertNotIn("[Orca:", lines[0])
        self.assertIn("当前来源", lines[0])

        echo_only, reason = MEM_RECALL._select_recall_items_with_reason(
            incoming, "demo", [{"id": 1, "project": "demo", "role": "user", "content": orca_lure_1, "score": 0.99}], home=self.home,
        )
        self.assertEqual((echo_only, reason), ([], "trivial_or_noise"))
        kept_ans, ans_reason = MEM_RECALL._select_recall_items_with_reason(
            "修复 Windows SQLite 锁竞争超时 busy_timeout", "demo",
            [{"id": 9, "project": "demo", "role": "assistant", "score": 0.92, "content": "修复 Windows SQLite 锁竞争超时问题，通过设置 busy_timeout=1500 与 WAL 模式解决。"}],
            home=self.home,
        )
        self.assertEqual(([x["id"] for x in kept_ans], ans_reason), ([9], None))

    def test_compact_budget_zero_truncation_and_zero_ghost_ids_including_saturated_turn(self) -> None:
        _seed_db(self.home, [
            {"project": "demo", "session_id": "agy:h1", "role": "assistant",
             "content": "决策1: 采用 mem_recall_filter 紧凑格式并对齐 720 字符预算，避免 PreInvocation 丢弃第二条记忆条目造成采纳率偏差。" + ("A" * 160)},
            {"project": "demo", "session_id": "agy:h2", "role": "summary",
             "content": "决策2: 在写入 recall-log.jsonl 和 session-recall 之前按 mem_budget 精确适配条目，保证注入集合与落盘 ID 100% 一致。" + ("B" * 160)},
        ])
        kb_line = "[sulde-kb] 可能相关的沉淀(采纳前先读原文): kb-p3-1 Memory Recall Budget Contract [role=route_positive] → knowledge/p3-budget.md"
        with mock.patch.object(AGY_ADAPTER.kb_recall, "collect", return_value=[kb_line]), \
             mock.patch.object(MEM_RECALL.kb_cli, "run_cli", side_effect=AssertionError("CLI must not run")):
            resp = AGY_ADAPTER.handle_event(
                "PreInvocation",
                {"conversationId": "conv-p3-budget-1", "workspacePath": str(self.workspace), "initialNumSteps": 0,
                 "lastUserInput": "优化 mem_recall_filter 紧凑格式和 recall-log.jsonl 预算一致性"},
                home=self.home,
            )
        text = _injected_text(resp)
        self.assertLessEqual(len(text), AGY_ADAPTER.MAX_PRE_INVOCATION_CHARS)
        self.assertNotIn("[sulde-truncated:", text)
        self.assertFalse(_collect_keys(resp) & FORBIDDEN_VETO_KEYS)
        delivered_ids = [int(m) for m in re.findall(r"\[sulde-mem\][^\n]*\bid=(\d+)\b", text)]
        self.assertEqual(sorted(delivered_ids), [1, 2])
        self.assertIn("[sulde-kb]", text)
        rows = [json.loads(ln) for ln in (self.home / RECALL_LOG.LOG_FILENAME).read_text(encoding="utf-8").splitlines()]
        self.assertEqual(sorted(rows[-1]["injected"]), sorted(delivered_ids))

        tight_lines = MEM_RECALL.collect(
            {"prompt": "优化 mem_recall_filter 紧凑格式和 recall-log.jsonl 预算一致性", "cwd": str(self.workspace), "session_id": "agy:tight-1", "client": "agy"},
            home=self.home, max_chars=230,
        )
        self.assertEqual(len(tight_lines), 1)
        self.assertLessEqual(len(tight_lines[0]), 230)
        rows = [json.loads(ln) for ln in (self.home / RECALL_LOG.LOG_FILENAME).read_text(encoding="utf-8").splitlines()]
        tight_id = int(re.search(r"\bid=(\d+)\b", tight_lines[0]).group(1))
        self.assertEqual((rows[-1]["injected"], rows[-1].get("drop_reason")), ([tight_id], None))

        sat_lines = MEM_RECALL.collect(
            {"prompt": "优化 mem_recall_filter 紧凑格式和 recall-log.jsonl 预算一致性", "cwd": str(self.workspace), "session_id": "agy:sat-1", "client": "agy"},
            home=self.home, max_chars=80,
        )
        self.assertEqual(sat_lines, [])
        rows = [json.loads(ln) for ln in (self.home / RECALL_LOG.LOG_FILENAME).read_text(encoding="utf-8").splitlines()]
        self.assertEqual((rows[-1]["injected"], rows[-1]["drop_reason"]), ([], "budget_exceeded"))
        self.assertFalse((self.home / "session-recall" / "agy_sat-1.json").exists())

        packed = AGY_DEDUP.pack_pre_invocation_recall(["[sulde-kb] " + ("K" * 1800), "[sulde-mem] " + ("M" * 1800)])
        self.assertEqual(len(packed), 1)
        self.assertLessEqual(len(packed[0]), 720)
        self.assertIn("[sulde-truncated:", packed[0])


class TestP3GateENonAgyKbMetadataAndSubagentPre2AndIpcFreeze(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-p3-e-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home, self.workspace = self.root / "kb", self.root / "demo"
        self.home.mkdir()
        self.workspace.mkdir()
        (self.workspace / ".sulde-config.yaml").write_text("enabled: true\nenforcement_level: balanced\n", encoding="utf-8")

    def test_non_agy_kb_skipped_rows_resolve_host_and_session_without_generic_stem_fabrication(self) -> None:
        cases = [
            ({"prompt": "ok", "cwd": str(self.workspace)}, {"CLAUDE_SESSION_ID": "cl-env-901"}, "claude", "claude:cl-env-901"),
            ({"prompt": "继续", "cwd": str(self.workspace), "transcript_path": 'C' ':\\tmp\\proj\\90ff24b0-1111-2222-3333-444455556666.jsonl'},
             {"CLAUDE_CODE_ENTRYPOINT": "cli"}, "claude", "claude:90ff24b0-1111-2222-3333-444455556666"),
            ({"prompt": "ok", "cwd": str(self.workspace), "client": "codex", "thread_id": "th-codex-77"}, {}, "codex", "codex:th-codex-77"),
            ({"prompt": "lgtm", "cwd": str(self.workspace), "client": "codex", "transcript_path": "/tmp/sessions/rollout-2026-12-01T10-00-00-abcd1234ef.jsonl"},
             {}, "codex", "codex:abcd1234ef"),
            ({"prompt": "ok", "cwd": str(self.workspace), "client": "agy", "transcript_path": "/tmp/brain/conv-1/.system_generated/logs/transcript.jsonl"},
             {}, "agy", None),
        ]
        for payload, extra_env, _, _ in cases:
            with mock.patch.dict(os.environ, _clean_env(**extra_env), clear=True):
                self.assertEqual(KB_RECALL.collect(payload, home=self.home), [])
        rows = [json.loads(ln) for ln in (self.home / RECALL_LOG.LOG_FILENAME).read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(rows), len(cases))
        for row, (_, _, exp_host, exp_sid) in zip(rows, cases):
            self.assertEqual((row["cli_status"], row["source_host"], row["drop_reason"], row.get("session_id")), ("skipped", exp_host, "trivial_or_noise", exp_sid))
            self.assertTrue(RECALL_LOG.validate_current_recall_record(row))
        snap = EVENT_OBSERVER.collect_snapshot(self.home, use_cache=False)
        self.assertEqual((snap["summary"]["contract_violations"], snap["summary"]["invalid_rows"]), (0, 0))

    def test_invoke_subagent_pre2_millisecond_mem_fastpath_budget_and_monitoring_suppression(self) -> None:
        _seed_db(self.home, [{
            "project": "demo", "session_id": "agy:prev-sub", "role": "assistant",
            "content": "根因记录: policy-hub /v1/watch 契约漂移与 SQLite 滚动锁死需解耦所有权并走 fast_fts 避免 Pre#2 超时。",
        }])
        conv_id, transcript = "subagent-pre2-fastpath-01", self.root / "sub-pre2.jsonl"
        _write_jsonl(transcript, [{"step_index": 0, "source": "SYSTEM_SDK", "type": "SYSTEM_MESSAGE", "content": "SessionStart"}])
        kb_line = "[sulde-kb] 可能相关的沉淀(采纳前先读原文): kb-sub-2 SQLite Rolling Lock [role=route_positive] → knowledge/sqlite-lock.md"
        env = _clean_env(SULDE_KB_HOME=str(self.home), SULDE_HOST_PROVIDER="agy", SULDE_NOTIFY="off")

        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(AGY_ADAPTER.kb_recall, "collect", return_value=[kb_line]), \
             mock.patch.object(MEM_RECALL.kb_cli, "run_cli", side_effect=AssertionError("mem CLI must not run")):
            AGY_ADAPTER.handle_event("SessionStart", {"conversationId": conv_id, "workspacePath": str(self.workspace)}, home=self.home)
            pre1 = AGY_ADAPTER.handle_event(
                "PreInvocation", {"conversationId": conv_id, "workspacePath": str(self.workspace), "transcriptPath": str(transcript), "initialNumSteps": 1, "lastUserInput": ""}, home=self.home
            )
            self.assertIn("[Sulde advisory-v1]", _injected_text(pre1))

            sub_body = "请做只读排障并给出一份修复方案（不要修改任何代码）：排查多副本滚动发版 SQLite 锁死与 policy-hub /v1/watch 契约漂移根因。"
            msg = f"The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-01T08:00:00Z sender=coord-01 priority=MESSAGE_PRIORITY_HIGH content={sub_body}\n</SYSTEM_MESSAGE>"
            _write_jsonl(transcript, [
                {"step_index": 0, "source": "SYSTEM_SDK", "type": "SYSTEM_MESSAGE", "content": "SessionStart"},
                {"step_index": 2, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "content": msg},
            ])
            started = time.perf_counter()
            pre2 = AGY_ADAPTER.handle_event(
                "PreInvocation", {"conversationId": conv_id, "workspacePath": str(self.workspace), "transcriptPath": str(transcript), "initialNumSteps": 3, "lastUserInput": ""}, home=self.home
            )
            self.assertLess((time.perf_counter() - started) * 1000.0, 500.0)
            t2 = _injected_text(pre2)
            self.assertLessEqual(len(t2), AGY_ADAPTER.MAX_PRE_INVOCATION_CHARS)
            self.assertNotIn("[sulde-truncated:", t2)
            self.assertFalse(_collect_keys(pre2) & FORBIDDEN_VETO_KEYS)
            for marker in (pt.TRIAGE_HEADER, "[Sulde 主动诊断", "[sulde-kb]", "[sulde-mem]", "id=1"):
                self.assertIn(marker, t2)
            self.assertNotIn("[Sulde 主动复用辅助", t2)
            self.assertEqual(
                AGY_ADAPTER.handle_event(
                    "PreInvocation", {"conversationId": conv_id, "workspacePath": str(self.workspace), "transcriptPath": str(transcript), "initialNumSteps": 7, "lastUserInput": ""}, home=self.home
                ),
                {"terminationBehavior": ""},
            )

        mon_tp = self.root / "sub-mon.jsonl"
        mon_msg = (
            "The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n<SYSTEM_MESSAGE>\n"
            "[Message] timestamp=2026-12-01T08:05:00Z sender=coord-01 priority=MESSAGE_PRIORITY_HIGH "
            "content=执行 2h 窗口监控采样，统计 主动复用辅助 空候选与 sulde-status --json，更新 sulde-live-monitoring\n</SYSTEM_MESSAGE>"
        )
        _write_jsonl(mon_tp, [{"step_index": 2, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "content": mon_msg}])
        with mock.patch.dict(os.environ, env, clear=True):
            mon_pre = AGY_ADAPTER.handle_event(
                "PreInvocation", {"conversationId": "subagent-mon-02", "workspacePath": str(self.workspace), "transcriptPath": str(mon_tp), "initialNumSteps": 3, "lastUserInput": ""}, home=self.home
            )
        mon_text = _injected_text(mon_pre)
        for absent in ("[sulde-mem]", "[sulde-kb]", "[Sulde 主动复用辅助"):
            self.assertNotIn(absent, mon_text)
        rows = [json.loads(ln) for ln in (self.home / RECALL_LOG.LOG_FILENAME).read_text(encoding="utf-8").splitlines()]
        self.assertEqual((rows[0]["source"], rows[0]["injected"], rows[0].get("drop_reason")), ("mem", [1], None))
        self.assertEqual([(r["source"], r["drop_reason"]) for r in rows[1:]], [("kb", "readonly_suppressed"), ("mem", "readonly_suppressed")])
        snap = EVENT_OBSERVER.collect_snapshot(self.home, use_cache=False)
        self.assertEqual((snap["summary"]["contract_violations"], snap["summary"]["invalid_rows"]), (0, 0))

    def test_isolated_bounded_freshness_disabled_tasks_and_ipc_v1_two_version_freeze(self) -> None:
        class _FakeEmbedder:
            def __init__(self, interrupt_call: int | None = None) -> None:
                self.calls, self.interrupt_call = 0, interrupt_call

            def embed(self, texts: list[str]) -> list[list[float]]:
                self.calls += 1
                if self.interrupt_call is not None and self.calls == self.interrupt_call:
                    raise KeyboardInterrupt("bounded interrupt")
                return [[0.5, 0.25, 0.75, float(len(t) % 5 + 1)] for t in texts]

        _seed_db(self.home, [{"project": "demo", "session_id": f"agy:f{i}", "content": f"Isolated freshness entry #{i} for bounded batch embed test."} for i in range(6)])
        seg_ctx = nullcontext() if importlib.util.find_spec("jieba") else mock.patch.object(MEMORY, "segmented", side_effect=MEMORY.capture_terms)
        with seg_ctx:
            r1 = FRESHNESS.embed_pending_bounded(self.home, batch_size=2, max_items=4, max_seconds=10.0, model=_FakeEmbedder(interrupt_call=2))
            r2 = FRESHNESS.embed_pending_bounded(self.home, batch_size=4, max_items=10, max_seconds=10.0, model=_FakeEmbedder())
        self.assertEqual((r1["status"], r1["embedded"], r1["remaining_pending"]), ("interrupted", 2, 4))
        self.assertEqual((r2["status"], r2["embedded"], r2["remaining_pending"], r2["stop_reason"]), ("ok", 4, 0, "drained"))

        kb_fresh = FRESHNESS.inspect_kb_freshness(
            True,
            {"status": "degraded", "reasons": ["scheduler_probe:windows_task_disabled"],
             "process_probe": {"disabled_labels": ["Sulde-Daily-Distill", "Sulde-Mem-Embed", "Sulde-Status-Notify"], "failed_labels": {}, "missing_labels": [], "retired_loaded_labels": []}},
        )
        self.assertEqual((kb_fresh["status"], kb_fresh["intentionally_disabled_scheduler"], kb_fresh["refresh_failed"], kb_fresh["blocks_interactive"]), ("stale_scheduler_intentionally_disabled", True, False, False))

        self.assertEqual((IPC.SCHEMA, len(IPC._REQ_KEYS), len(IPC._RESP_KEYS), len(RECALL_LOG.VALID_DROP_REASONS)), ("sulde-mem-recall-ipc-v1", 13, 9, 16))
        golden_req = {
            "schema": "sulde-mem-recall-ipc-v1", "op": "recall", "request_id": "v0110golden0001",
            "query": "Isolated freshness bounded batch embed", "project": "demo", "scope_projects": ["demo"],
            "session_id": "agy:caller-2", "source_host": "agy", "limit": 5, "exclude_recent": 5,
            "current_scope": {}, "budget_ms": 400, "mode": "auto",
        }
        out_buf = io.BytesIO()
        self.assertEqual(IPC.serve_stdio(self.home, stdin=io.BytesIO(IPC.encode_json_line(golden_req)), stdout=out_buf), 0)
        resp = IPC.validate_response(IPC.decode_json_line(out_buf.getvalue()), expected_request_id="v0110golden0001")
        self.assertEqual((resp["ok"], resp["retrieval_mode"], resp["backend"], resp["fallback_to_cli"]), (True, "fast_fts", "sqlite", False))
        self.assertGreaterEqual(len(resp["results"]), 1)


if __name__ == "__main__":
    unittest.main()
