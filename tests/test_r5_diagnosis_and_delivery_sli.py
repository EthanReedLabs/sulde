"""Regression tests for Sulde v0.10.8 R5-1 (diagnostic hint denoising) and R5-2 (cross-host delivery SLI)."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from sulde.advisory import guardian
from sulde.loader import load_module

ROOT = Path(__file__).resolve().parents[1]
EXECUTION_METHOD = load_module(
    ROOT / "scripts" / "kb" / "execution_method.py",
    name="sulde_test_r5_execution_method",
)
AGY_TRANSCRIPT = load_module(
    ROOT / "tools" / "kb-index" / "agy_transcript.py",
    name="sulde_test_r5_agy_transcript",
)
AGY_ADAPTER = load_module(
    ROOT / "hooks" / "lib" / "agy_adapter.py",
    name="sulde_test_r5_agy_adapter",
)
EVENT_OBSERVER = load_module(
    ROOT / "scripts" / "kb" / "event_observer.py",
    name="sulde_test_r5_event_observer",
)
EVENT_OBSERVER_FMT = load_module(
    ROOT / "scripts" / "kb" / "event_observer_fmt.py",
    name="sulde_test_r5_event_observer_fmt",
)
EVENT_SUMMARY = load_module(
    ROOT / "scripts" / "kb" / "event_summary.py",
    name="sulde_test_r5_event_summary",
)
TELEMETRY_AUDIT = load_module(
    ROOT / "scripts" / "kb" / "session_telemetry_audit.py",
    name="sulde_test_r5_session_telemetry_audit",
)

FORBIDDEN_VETO_KEYS = frozenset({
    "permissionDecision",
    "permissionDecisionReason",
    "updatedInput",
    "continue",
    "stopReason",
})


def _collect_keys(obj: object) -> set[str]:
    if isinstance(obj, dict):
        keys = set(obj.keys())
        for val in obj.values():
            keys |= _collect_keys(val)
        return keys
    if isinstance(obj, list):
        keys: set[str] = set()
        for item in obj:
            keys |= _collect_keys(item)
        return keys
    return set()


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n"
    path.write_bytes(data.encode("utf-8"))


def _read_jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _injected_text(resp: dict) -> str:
    steps = resp.get("injectSteps") or []
    return "\n".join(
        str((step.get("systemMessage") or {}).get("systemMessage") or "")
        for step in steps
        if isinstance(step, dict)
    )


def _sys_message(sender: str, body: str) -> str:
    return (
        "The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n"
        "<SYSTEM_MESSAGE>\n"
        f"[Message] timestamp=2026-11-30T10:00:00Z sender={sender} priority=MESSAGE_PRIORITY_HIGH content={body}\n"
        "</SYSTEM_MESSAGE>"
    )


def _user_row(step_index: int, text: str) -> dict:
    return {
        "step_index": step_index,
        "source": "USER_EXPLICIT",
        "type": "USER_INPUT",
        "status": "DONE",
        "created_at": "2026-11-30T10:00:00Z",
        "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>",
    }


def _msg_row(step_index: int, sender: str, body: str) -> dict:
    return {
        "step_index": step_index,
        "source": "SYSTEM",
        "type": "SYSTEM_MESSAGE",
        "status": "DONE",
        "created_at": "2026-11-30T10:00:01Z",
        "content": _sys_message(sender, body),
    }


class TestR5DiagnosticHintDenoisingAndBudget(unittest.TestCase):
    def test_admin_reports_changelogs_and_explicit_negations_are_suppressed(self) -> None:
        suppressed_prompts = (
            "帮我总结昨天修复的 bug 写进周报",
            "更新 CHANGELOG 记录本轮故障修复并发布说明",
            "汇总一下本周排查过的回归问题做复盘报告",
            "整理昨天的会议纪要，列出已修复的故障和 bug",
            "Summarize yesterday's bug fixes for the weekly report.",
            "Update CHANGELOG with the regression fixes and release notes.",
            "不需要调试也无需排查，先帮我整理一下会议日程",
            "不用修复也不用排查，帮我整理会议纪要",
            "No need to debug or fix anything, just draft the release notes.",
        )
        goal_anchor = EXECUTION_METHOD.goal_method_anchor()
        for prompt in suppressed_prompts:
            with self.subTest(prompt=prompt):
                self.assertEqual(EXECUTION_METHOD.diagnostic_hint(prompt, interactive=False), "")
                interactive_hint = EXECUTION_METHOD.diagnostic_hint(prompt, interactive=True)
                self.assertEqual(interactive_hint, goal_anchor)
                self.assertNotIn("[Sulde 主动诊断；", interactive_hint)

    def test_real_engineering_prompts_trigger_and_preserve_all_anchors(self) -> None:
        triggered_prompts = (
            "修复登录过期后无法继续的问题",
            "Fix the login recovery bug.",
            "只分析这次故障，不修改代码",
            "Diagnose only; do not edit code.",
            "请解释“停止修复，等我确认”的含义，不修改代码",
            "示例：取消当前修复。现在请排查问题",
            "不要停止修复",
            "取消按钮失效，请修复",
            'Explain "stop fixing"; debug only.',
            "Do not stop fixing the bug.",
            "cancel.currentTask() has a bug; please fix it.",
            "修复 CHANGELOG 生成脚本的 bug",
            "排查周报导出接口 500 故障，并把结论写进周报",
            "更新 CHANGELOG，顺便修复 login.py 的回归 bug",
            "不需要调试前端，请直接排查后端 503 故障",
        )
        required_anchors = (
            "[Sulde 主动诊断；",
            "只读任务只分析",
            "engineering_query(operation=diagnosis, root=当前项目, parameters={paths/symbols})",
            "query diagnosis",
            "--input-json '<paths/symbols>'",
            "engineering_entry.py",
            "--engineering-query",
            "describe 不传 root",
            "project root not explicitly configured",
            "已有项目只读授权",
            "宿主权限仍有效",
            "不重放 record",
            "送达不证明遵循，绿测不证明完整闭环。",
        )
        for prompt in triggered_prompts:
            with self.subTest(prompt=prompt):
                hint = EXECUTION_METHOD.diagnostic_hint(prompt, interactive=True)
                self.assertIn("[Sulde 目标对齐]", hint)
                for anchor in required_anchors:
                    self.assertIn(anchor, hint)

        # Fallback branch when launcher_home fails preserves 稳定入口不可定位 without leaking details.
        failing = mock.Mock(side_effect=OSError("secret_launcher_detail"))
        with mock.patch("sulde.paths.launcher_home", failing), mock.patch("sulde_paths.launcher_home", failing):
            fallback_hint = EXECUTION_METHOD.diagnostic_hint("fix timeout regression", interactive=False)
        for anchor in (
            "[Sulde 主动诊断；",
            "稳定入口不可定位",
            "describe 不传 root",
            "project root not explicitly configured",
            "已有项目只读授权",
            "宿主权限仍有效",
            "不重放 record",
            "送达不证明遵循，绿测不证明完整闭环。",
        ):
            self.assertIn(anchor, fallback_hint)
        self.assertNotIn("secret_launcher_detail", fallback_hint)

    def test_compressed_zero_io_and_pre_invocation_p95_within_1500_chars(self) -> None:
        # 1) Static compression check (strip dynamic paths).
        entry = Path(EXECUTION_METHOD.__file__).with_name("engineering_entry.py")
        command = shlex.quote(sys.executable) + " -B " + shlex.quote(str(entry))
        paths_mod = EXECUTION_METHOD._load_sibling("sulde_paths")
        fallback = shlex.quote(str(paths_mod.launcher_home(paths_mod.kb_home()) / "bin/sulde-kb-mcp")) + " --engineering-query"
        detail = EXECUTION_METHOD.diagnostic_hint("修复登录超时 bug", interactive=False)
        static_only = detail.replace(command, "").replace(fallback, "")
        self.assertLessEqual(len(static_only), 290, f"Static diagnostic hint too verbose: {len(static_only)}")

        # 2) Pure zero-I/O check under sys.addaudithook.
        audit_code = (
            "import sys\n"
            f"sys.path.insert(0, {str(ROOT / 'scripts' / 'kb')!r})\n"
            "from execution_method import diagnostic_hint\n"
            "diagnostic_hint('修复')\n"
            "def check(ev, args):\n"
            "    if ev in {'open', 'os.scandir', 'subprocess.Popen', 'os.mkdir', 'os.remove', 'os.rename'}:\n"
            "        raise AssertionError('unexpected I/O: ' + ev)\n"
            "sys.addaudithook(check)\n"
            "for p in ('帮我总结昨天修复的 bug 写进周报', '更新 CHANGELOG 记录本轮故障修复并发布说明',\n"
            "          '不需要调试也无需排查，先帮我整理一下会议日程', '只分析这次故障，不修改代码',\n"
            "          '修复登录超时 bug'):\n"
            "    diagnostic_hint(p, interactive=True)\n"
        )
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": str(ROOT)}
        proc = subprocess.run(
            [sys.executable, "-B", "-c", audit_code],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

        # 3) Combined PreInvocation p95 <= 1500 chars across diverse real prompts (0 veto keys).
        with tempfile.TemporaryDirectory(prefix="sulde-r5-budget-") as td:
            root = Path(td).resolve()
            kb_home, ws = root / "kb", root / "workspace"
            kb_home.mkdir()
            ws.mkdir()
            (ws / ".sulde-config.yaml").write_text("enabled: true\nenforcement_level: balanced\n", encoding="utf-8")
            (ws / "app.py").write_text("def handle_login(token):\n    return token\n", encoding="utf-8")
            prompts = [
                "修复登录过期后无法继续的问题",
                "Fix the login recovery bug in app.py.",
                "只分析这次故障，不修改代码",
                "Diagnose only; do not edit code.",
                "排查 503 根因并给出修复方案（不要修改任何文件）：多副本滚动发版 SQLite 锁死且 except 静默吞错",
                "排查超时回归问题并检查调用链",
                "帮我总结昨天修复的 bug 写进周报",
                "更新 CHANGELOG 记录本轮故障修复并发布说明",
                "汇总一下本周排查过的回归问题做复盘报告",
                "不需要调试也无需排查，先帮我整理一下会议日程",
                "修复 app.py 中 handle_login 的异常恢复漏验 bug",
                "调试 Windows 下 hook 失败回执不落盘的回归问题",
            ]
            lengths: list[int] = []
            with mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(kb_home), "SULDE_NOTIFY": "off"}, clear=False), \
                 mock.patch.object(AGY_ADAPTER.kb_recall, "collect", return_value=["[sulde-kb] id=k1 Login recovery note"]), \
                 mock.patch.object(AGY_ADAPTER.mem_recall, "collect", return_value=["[sulde-mem] id=m1 Prior timeout fix"]):
                os.environ.pop("SULDE_VERBOSE_GUIDANCE", None)
                for idx, prompt in enumerate(prompts):
                    resp = AGY_ADAPTER.handle_event(
                        "PreInvocation",
                        {
                            "conversationId": f"r5-budget-conv-{idx:02d}",
                            "workspacePath": str(ws),
                            "initialNumSteps": 1,
                            "lastUserInput": prompt,
                        },
                        home=kb_home,
                    )
                    self.assertFalse(_collect_keys(resp) & FORBIDDEN_VETO_KEYS)
                    text = _injected_text(resp)
                    lengths.append(len(text))
            lengths.sort()
            p95 = lengths[min(len(lengths) - 1, int((len(lengths) - 1) * 0.95))]
            self.assertLessEqual(p95, 1500, f"PreInvocation p95 exceeded 1500: {p95} ({lengths})")
            self.assertLessEqual(max(lengths), AGY_ADAPTER.MAX_PRE_INVOCATION_CHARS)


class TestR5CrossHostAttributionAndAgySessionType(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-r5-attr-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.kb_home = self.root / "kb"
        self.ws = self.root / "workspace"
        for d in (self.home, self.kb_home, self.ws):
            d.mkdir(parents=True, exist_ok=True)
        (self.ws / ".sulde-config.yaml").write_text("enabled: true\nenforcement_level: balanced\n", encoding="utf-8")

    def test_agy_transcript_detects_swarm_markers_without_extra_disk_io(self) -> None:
        top_tp = self.root / "top.jsonl"
        _write_jsonl(top_tp, [_user_row(0, "Inspect router logic")])
        sub_tp = self.root / "sub.jsonl"
        _write_jsonl(sub_tp, [_msg_row(2, "parent-1", "Investigate timeout bug")])

        for marker_name, content in (
            ("board", _sys_message("system", "[swarm] new board message #207")),
            ("tag", "<swarm_worker>\nYou are worker-1.\n</swarm_worker>"),
            ("wait", "Call swarm_wait(since=207) after posting."),
            ("read_board", "Use read_board(since=205) to catch up."),
            ("label", "Role: Swarm Worker assigned to R5."),
        ):
            with self.subTest(marker=marker_name):
                tp = self.root / f"swarm-{marker_name}.jsonl"
                _write_jsonl(
                    tp,
                    [
                        {
                            "step_index": 1,
                            "source": "SYSTEM",
                            "type": "SYSTEM_MESSAGE",
                            "status": "DONE",
                            "created_at": "2026-11-30T10:00:00Z",
                            "content": content,
                        }
                    ],
                )
                real_open = os.open
                open_count = 0

                def counting_open(*args, **kwargs):
                    nonlocal open_count
                    open_count += 1
                    return real_open(*args, **kwargs)

                with mock.patch.object(os, "open", side_effect=counting_open):
                    anchor = AGY_TRANSCRIPT.extract_latest_turn_anchor(tp)
                self.assertEqual(open_count, 1, "Swarm detection must reuse already-read buffer with 0 extra disk I/O")
                self.assertIsNotNone(anchor)
                assert anchor is not None
                self.assertTrue(anchor["has_swarm_marker"])

        top_anchor = AGY_TRANSCRIPT.extract_latest_turn_anchor(top_tp)
        sub_anchor = AGY_TRANSCRIPT.extract_latest_turn_anchor(sub_tp)
        self.assertIsNotNone(top_anchor)
        self.assertIsNotNone(sub_anchor)
        assert top_anchor is not None and sub_anchor is not None
        self.assertFalse(top_anchor["has_swarm_marker"])
        self.assertFalse(sub_anchor["has_swarm_marker"])

    def test_agy_session_type_persists_across_events_for_top_subagent_and_swarm(self) -> None:
        sentinel = "R5_PRIVATE_PROMPT_SENTINEL_99412"
        env = {
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "SULDE_KB_HOME": str(self.kb_home),
            "SULDE_HOST_PROVIDER": "agy",
            "SULDE_NOTIFY": "off",
        }
        top_tp = self.root / "top-life.jsonl"
        _write_jsonl(top_tp, [_user_row(0, f"查看架构状态 {sentinel}")])

        sub_tp = self.root / "sub-life.jsonl"
        _write_jsonl(sub_tp, [_msg_row(2, "parent-uuid", f"只读排查超时故障 {sentinel}")])

        swarm_tp = self.root / "swarm-life.jsonl"
        _write_jsonl(
            swarm_tp,
            [
                _msg_row(0, "system", "[swarm] new board message #207"),
                _msg_row(1, "coord-uuid", f"@worker-1 Swarm Worker task {sentinel}"),
            ],
        )

        # Coordinator has explicit USER_INPUT AND [swarm] board notification -> must remain top_level!
        coord_tp = self.root / "coord-life.jsonl"
        _write_jsonl(
            coord_tp,
            [
                _user_row(0, "协调本轮任务"),
                _msg_row(5, "system", "[swarm] new board message #207"),
            ],
        )

        cases = (
            ("conv-top-000001", "top_level", f"查看架构状态 {sentinel}", top_tp),
            ("conv-sub-000002", "invoke_subagent", "", sub_tp),
            ("conv-swm-000003", "swarm_worker", "", swarm_tp),
            ("conv-crd-000004", "top_level", "协调本轮任务", coord_tp),
        )
        with mock.patch.dict(os.environ, env, clear=False), \
             mock.patch.object(AGY_ADAPTER.kb_recall, "collect", return_value=[]), \
             mock.patch.object(AGY_ADAPTER.mem_recall, "collect", return_value=[]):
            for conv_id, expected_st, last_input, tp in cases:
                AGY_ADAPTER.handle_event(
                    "SessionStart",
                    {"conversationId": conv_id, "workspacePath": str(self.ws)},
                    home=self.kb_home,
                )
                pre_out = AGY_ADAPTER.handle_event(
                    "PreInvocation",
                    {
                        "conversationId": conv_id,
                        "workspacePath": str(self.ws),
                        "transcriptPath": str(tp),
                        "initialNumSteps": 2,
                        "lastUserInput": last_input,
                    },
                    home=self.kb_home,
                )
                self.assertFalse(_collect_keys(pre_out) & FORBIDDEN_VETO_KEYS)
                AGY_ADAPTER.handle_event(
                    "PostToolUse",
                    {
                        "conversationId": conv_id,
                        "workspacePath": str(self.ws),
                        "toolCall": {"name": "read_file", "args": {"Path": str(self.ws / "a.py")}, "id": "c1"},
                    },
                    home=self.kb_home,
                )
                AGY_ADAPTER.handle_event(
                    "PostInvocation",
                    {"conversationId": conv_id, "workspacePath": str(self.ws), "initialNumSteps": 2},
                    home=self.kb_home,
                )
                AGY_ADAPTER.handle_event(
                    "Stop",
                    {"conversationId": conv_id, "workspacePath": str(self.ws), "transcriptPath": str(tp)},
                    home=self.kb_home,
                )

            # Verify agy-session-meta.json persisted each session_type cleanly.
            meta = json.loads((self.kb_home / "runtime" / "agy-session-meta.json").read_text(encoding="utf-8"))
            for conv_id, expected_st, _, _ in cases:
                self.assertEqual(meta[conv_id]["session_type"], expected_st)

        obs_path = self.kb_home / "advisory" / "observations.jsonl"
        raw_obs_text = obs_path.read_text(encoding="utf-8")
        self.assertNotIn(sentinel, raw_obs_text)
        rows = _read_jsonl(obs_path)
        self.assertEqual(len(rows), 20)
        for row in rows:
            self.assertEqual(row["source_host"], "agy")
            self.assertIn(row["session_type"], guardian.VALID_SESSION_TYPES)
            self.assertFalse(_collect_keys(row) & FORBIDDEN_VETO_KEYS)

        # Group by session_sha256 and check PreInvocation..Stop continuity!
        for conv_id, expected_st, _, _ in cases:
            sid_sha = hashlib.sha256(conv_id.encode()).hexdigest()
            sess_rows = [r for r in rows if r["session_sha256"] == sid_sha]
            self.assertEqual([r["event"] for r in sess_rows], ["SessionStart", "PreInvocation", "PostToolUse", "PostInvocation", "Stop"])
            for post_start in sess_rows[1:]:
                self.assertEqual(
                    post_start["session_type"],
                    expected_st,
                    f"{conv_id} event {post_start['event']} lost session_type",
                )

    def test_guardian_observe_attribution_precedence_and_register_skill(self) -> None:
        # Clear SULDE_HOST_PROVIDER to test exact fallback precedence.
        clean_env = {k: v for k, v in os.environ.items() if k != "SULDE_HOST_PROVIDER"}
        with mock.patch.dict(os.environ, clean_env, clear=True):
            # 1) Explicit source_host beats client and env.
            guardian.observe({"source_host": "codex", "client": "claude", "session_id": "agy:s1"}, "UserPromptSubmit", home=self.kb_home)
            # 2) client beats session_id prefix.
            guardian.observe({"client": "agy", "session_id": "codex:s2"}, "PreInvocation", home=self.kb_home)
            # 3) session_id prefix when client missing.
            guardian.observe({"session_id": "codex:s3"}, "Stop", home=self.kb_home)
            # 4) Native Claude hook without client or prefix falls back to claude.
            guardian.observe({"session_id": "plain-claude-session"}, "UserPromptSubmit", home=self.kb_home)
            # 5) Out-of-whitelist values are never written; safe fallback applies.
            guardian.observe(
                {"source_host": "evil_host", "session_type": "evil_type", "client": "codex", "session_id": "s5"},
                "PreToolUse",
                home=self.kb_home,
            )
            # 6) Explicit unknown source_host -> session_type unknown.
            guardian.observe({"source_host": "unknown", "session_id": "s6"}, "PostToolUse", home=self.kb_home)

        with mock.patch.dict(os.environ, {**clean_env, "SULDE_HOST_PROVIDER": "agy"}, clear=True):
            # 7) Env SULDE_HOST_PROVIDER used when payload omits source_host/client.
            guardian.observe({"session_id": "env-s7"}, "SessionStart", home=self.kb_home)

            # 8) register_skill passes valid provider and safely falls back on invalid provider.
            skill_file = self.root / "SKILL.md"
            skill_file.write_text("# Demo skill\n", encoding="utf-8")
            for prov in ("codex", "invalid-provider"):
                args = SimpleNamespace(
                    skill_path=skill_file,
                    session_id=f"skill-{prov}",
                    name="demo",
                    contract="",
                    action="skill-start",
                    provider=prov,
                )
                self.assertEqual(guardian.register_skill(args, self.kb_home), 0)

        rows = _read_jsonl(self.kb_home / "advisory" / "observations.jsonl")
        observed_pairs = [(r["source_host"], r["session_type"]) for r in rows]
        self.assertEqual(
            observed_pairs,
            [
                ("codex", "codex"),
                ("agy", "top_level"),
                ("codex", "codex"),
                ("claude", "claude"),
                ("codex", "codex"),
                ("unknown", "unknown"),
                ("agy", "top_level"),
                ("codex", "codex"),
                ("agy", "top_level"),
            ],
        )


class TestR5EventObserverSummaryTruthAndAuditSLI(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-r5-sli-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.kb_home = self.root / "kb"
        self.kb_home.mkdir(parents=True)

    def _obs_row(self, event: str, ts_ns: int, *, source_host=None, session_type=None, include_host: bool = False, include_st: bool = False) -> dict:
        row: dict[str, object] = {
            "schema": "sulde-advice-observation-v1",
            "time_ns": ts_ns,
            "event": event,
            "signals": [],
            "authorizing": False,
            "effect_verified": False,
            "human_approval_observed": False,
            "session_sha256": "a" * 64,
            "callback_status": "not_applicable",
        }
        if include_host:
            row["source_host"] = source_host
        if include_st:
            row["session_type"] = session_type
        return row

    def _check_truth(self, *, persist: bool = True) -> dict:
        summary_res = EVENT_SUMMARY.collect_summary(self.kb_home, persist_cache=persist)
        truth = EVENT_OBSERVER.collect_snapshot(self.kb_home, use_cache=False, include_events=False)
        for key in ("summary", "sources", "asOfSeq", "sourceRevision", "privacy"):
            self.assertEqual(summary_res[key], truth[key], f"Truth drift on {key}")
        return summary_res

    def test_mixed_legacy_and_tri_host_check_truth_warm_and_tail_replay(self) -> None:
        base_ns = 1_760_000_000_000_000_000
        # Non-advisory source ensures host_delivery_sli ignores non-advisory events.
        _write_jsonl(self.kb_home / "notify-log.jsonl", [{"ts": "2026-10-21T00:00:00Z", "message": "ping"}])
        # Rotated archive with historical unattributed rows (no source_host / session_type).
        _write_jsonl(
            self.kb_home / "advisory" / "observations.01.jsonl",
            [
                self._obs_row("PreToolUse", base_ns),
                self._obs_row("PostToolUse", base_ns + 1_000_000),
            ],
        )
        # Active observations with new attributed rows across all three hosts + AGY session types + unknown.
        active = self.kb_home / "advisory" / "observations.jsonl"
        _write_jsonl(
            active,
            [
                self._obs_row("PreInvocation", base_ns + 2_000_000, source_host="agy", session_type="top_level", include_host=True, include_st=True),
                self._obs_row("PreInvocation", base_ns + 3_000_000, source_host="agy", session_type="invoke_subagent", include_host=True, include_st=True),
                self._obs_row("Stop", base_ns + 4_000_000, source_host="agy", session_type="swarm_worker", include_host=True, include_st=True),
                self._obs_row("UserPromptSubmit", base_ns + 5_000_000, source_host="codex", session_type="codex", include_host=True, include_st=True),
                self._obs_row("UserPromptSubmit", base_ns + 6_000_000, source_host="claude", session_type="claude", include_host=True, include_st=True),
                self._obs_row("PostToolUse", base_ns + 7_000_000, source_host="unknown", session_type="unknown", include_host=True, include_st=True),
            ],
        )

        # 1) Cold truth parity.
        cold = self._check_truth(persist=True)
        self.assertTrue(cold["summary"]["contract_healthy"])
        self.assertEqual(cold["summary"]["contract_violations"], 0)
        self.assertEqual(cold["summary"]["unsupported_rows"], 0)
        sli = cold["summary"]["host_delivery_sli"]
        self.assertEqual(sli["total_observations"], 8)
        self.assertEqual(sli["attributed_observations"], 6)
        self.assertEqual(sli["legacy_unattributed"], 2)
        self.assertEqual(sli["attribution_coverage_pct"], 75.0)
        self.assertEqual(sli["by_host"], {"agy": 3, "claude": 1, "codex": 1, "unknown": 1})
        self.assertEqual(
            sli["by_session_type"],
            {"claude": 1, "codex": 1, "invoke_subagent": 1, "swarm_worker": 1, "top_level": 1, "unknown": 1},
        )
        self.assertEqual(
            sli["by_host_event"],
            {
                "agy": {"PreInvocation": 2, "Stop": 1},
                "claude": {"UserPromptSubmit": 1},
                "codex": {"UserPromptSubmit": 1},
                "unknown": {"PostToolUse": 1},
            },
        )

        # Verify event providers: agy/codex/claude -> host; legacy & unknown -> system.
        snap = EVENT_OBSERVER.collect_snapshot(self.kb_home, use_cache=False, include_events=True)
        adv_events = [e for e in snap["events"] if e["type"] == "advisory.observation"]
        providers = sorted(e["provider"] for e in adv_events)
        self.assertEqual(providers, ["agy", "agy", "agy", "claude", "codex", "system", "system", "system"])

        # 2) Warm cache hit truth parity.
        warm = self._check_truth(persist=False)
        self.assertEqual(warm["projectionCache"]["status"], "hit")

        # 3) Tail replay truth parity after appending one more swarm_worker row.
        with active.open("ab") as handle:
            extra = self._obs_row(
                "PostInvocation",
                base_ns + 8_000_000,
                source_host="agy",
                session_type="swarm_worker",
                include_host=True,
                include_st=True,
            )
            handle.write((json.dumps(extra) + "\n").encode("utf-8"))
        tailed = self._check_truth(persist=True)
        self.assertEqual(tailed["projectionCache"]["status"], "tail_replay")
        self.assertEqual(tailed["summary"]["host_delivery_sli"]["total_observations"], 9)
        self.assertEqual(tailed["summary"]["host_delivery_sli"]["by_host"]["agy"], 4)
        self.assertEqual(tailed["summary"]["host_delivery_sli"]["by_session_type"]["swarm_worker"], 2)

        # 4) Privacy disabled snapshot exposes empty_host_delivery_sli().
        EVENT_OBSERVER._privacy.set_mode(self.kb_home, "disabled")
        disabled = EVENT_SUMMARY.collect_summary(self.kb_home, persist_cache=False)
        self.assertEqual(disabled["summary"]["host_delivery_sli"], EVENT_OBSERVER_FMT.empty_host_delivery_sli())

    def test_invalid_enums_raise_contract_error_and_tampered_sli_cache_rebuilds(self) -> None:
        base_ns = 1_760_000_000_000_000_000
        obs_path = self.kb_home / "advisory" / "observations.jsonl"
        bad_rows = [
            self._obs_row("PreInvocation", base_ns, source_host="evil_host", include_host=True),
            self._obs_row("PreInvocation", base_ns + 1, source_host=123, include_host=True),
            self._obs_row("PreInvocation", base_ns + 2, source_host=None, include_host=True),
            self._obs_row("PreInvocation", base_ns + 3, source_host="agy", session_type="evil_type", include_host=True, include_st=True),
            self._obs_row("PreInvocation", base_ns + 4, source_host="agy", session_type=["bad"], include_host=True, include_st=True),
        ]
        _write_jsonl(obs_path, bad_rows)
        snap = self._check_truth(persist=True)
        self.assertEqual(snap["summary"]["invalid_rows"], 5)
        self.assertEqual(snap["summary"]["contract_violations"], 5)
        self.assertEqual(snap["summary"]["events_total"], 0)

        # Replace with valid row, populate cache, tamper host_delivery_sli + recompute checksum -> must discard & rebuild!
        _write_jsonl(
            obs_path,
            [self._obs_row("PreInvocation", base_ns + 10, source_host="agy", session_type="swarm_worker", include_host=True, include_st=True)],
        )
        self._check_truth(persist=True)
        key = EVENT_OBSERVER._projection_cache.source_key("advisory-observation", "kb:advisory/observations.jsonl")
        cache_file = EVENT_SUMMARY.cache_directory(self.kb_home) / f"{key}.json"
        envelope = json.loads(cache_file.read_text(encoding="utf-8"))
        entry = envelope["sources"][key]
        entry["counts"]["host_delivery_sli"]["by_host"] = {"forged": 1}
        entry["checksum"] = EVENT_OBSERVER.value_digest({k: v for k, v in entry.items() if k != "checksum"})
        cache_file.write_text(json.dumps(envelope), encoding="utf-8")

        rebuilt = self._check_truth(persist=True)
        self.assertEqual(rebuilt["projectionCache"]["entriesDiscarded"], 1)
        self.assertEqual(rebuilt["summary"]["host_delivery_sli"]["by_host"], {"agy": 1})

    def test_session_telemetry_audit_reports_unified_sli_with_zero_leaks_and_zero_writes(self) -> None:
        now_ns = int(time.time() * 1e9)
        obs_path = self.kb_home / "advisory" / "observations.jsonl"
        _write_jsonl(
            obs_path,
            [
                self._obs_row("PreToolUse", now_ns - 5000),  # legacy unattributed
                self._obs_row("PreInvocation", now_ns - 4000, source_host="agy", session_type="top_level", include_host=True, include_st=True),
                self._obs_row("PreInvocation", now_ns - 3000, source_host="agy", session_type="invoke_subagent", include_host=True, include_st=True),
                self._obs_row("Stop", now_ns - 2000, source_host="agy", session_type="swarm_worker", include_host=True, include_st=True),
                self._obs_row("UserPromptSubmit", now_ns - 1000, source_host="codex", session_type="codex", include_host=True, include_st=True),
                self._obs_row("UserPromptSubmit", now_ns, source_host="claude", session_type="claude", include_host=True, include_st=True),
            ],
        )
        before_bytes = obs_path.read_bytes()

        report = TELEMETRY_AUDIT.run_audit(7, None, None, None, self.kb_home, 20)
        self.assertEqual(obs_path.read_bytes(), before_bytes)
        d5 = report["dimensions"]["5_health_errors_privacy"]
        self.assertIn("observations", d5)
        self.assertIn("host_delivery_observations", d5)
        self.assertIn("host_delivery_sli", d5)

        sli = d5["host_delivery_sli"]
        self.assertEqual(sli["total_observations"], 6)
        self.assertEqual(sli["attributed_observations"], 5)
        self.assertEqual(sli["legacy_unattributed"], 1)
        self.assertEqual(sli["attribution_coverage_pct"], 83.3)
        self.assertEqual(sli["by_host"], {"agy": 3, "claude": 1, "codex": 1})
        self.assertEqual(
            sli["by_session_type"],
            {"claude": 1, "codex": 1, "invoke_subagent": 1, "swarm_worker": 1, "top_level": 1},
        )
        self.assertEqual(
            sli["by_host_event"],
            {
                "agy": {"PreInvocation": 2, "Stop": 1},
                "claude": {"UserPromptSubmit": 1},
                "codex": {"UserPromptSubmit": 1},
            },
        )
        self.assertTrue(d5["privacy_compliance"]["veto_keys_zero"])
        self.assertTrue(d5["privacy_compliance"]["raw_prompt_leaks_zero"])

        md = TELEMETRY_AUDIT.render_markdown(report)
        self.assertIn("Unified Host Delivery SLI", md)
        self.assertIn("'agy': 3", md)
        self.assertIn("'swarm_worker': 1", md)


if __name__ == "__main__":
    unittest.main()
