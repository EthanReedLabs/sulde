"""Tests for v0.13.1-dev AC-1 (host envelope stripping) and AC-3 (0 .pyc packaging)."""

from __future__ import annotations

import ast
from contextlib import closing
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from types import ModuleType, SimpleNamespace
from typing import Any
import unittest
from unittest import mock

from sulde.advisory.host_envelope import (
    MAX_ENVELOPE_SCAN_CHARS,
    starts_with_host_envelope,
    starts_with_orca_header,
    strip_host_envelope,
)
from sulde.advisory import problem_triage as pt
from sulde.loader import load_module

ROOT = Path(__file__).resolve().parents[1]

PROMPT_NOISE = load_module(ROOT / "hooks" / "lib" / "prompt_noise.py", name="sulde_v0131_prompt_noise")
MEM_FILTER = load_module(ROOT / "hooks" / "lib" / "mem_recall_filter.py", name="sulde_v0131_mem_filter")
RECALL_LOG = load_module(ROOT / "hooks" / "lib" / "recall_log.py", name="_sulde_hook_recall_log")
AGY_ADAPTER = load_module(ROOT / "hooks" / "lib" / "agy_adapter.py", name="sulde_v0131_agy_adapter")
AGY_DEDUP = AGY_ADAPTER.agy_dedup
KB_RECALL = AGY_ADAPTER.kb_recall
MEM_RECALL = AGY_ADAPTER.mem_recall
EXEC_METHOD = load_module(ROOT / "scripts" / "kb" / "execution_method.py", name="sulde_v0131_exec_method")
MEMORY = load_module(ROOT / "tools" / "kb-index" / "memory.py", name="sulde_v0131_memory")

FORBIDDEN_VETO_KEYS = frozenset({
    "permissionDecision",
    "permissionDecisionReason",
    "updatedInput",
    "continue",
    "stopReason",
})

HOST_ENV_KEYS = (
    "SULDE_HOST_PROVIDER",
    "ANTIGRAVITY_CONVERSATION_ID",
    "CODEX_THREAD_ID",
    "CLAUDE_PROJECT_DIR",
    "CLAUDECODE",
    "CLAUDE_SESSION_ID",
    "CLAUDE_CODE_ENTRYPOINT",
)


def _build_8kb_orca_envelope() -> str:
    """Build a realistic > 8.5 KB Orca wrapper packed with triage/diag/monitoring terms."""
    soul_body = (
        "SOUL rules: watch multi-replica rolling deploy, shared SQLite locks, Nacos watch(), "
        "deduct_quota billing idempotency, except Exception silent swallow, RBAC global baseline, "
        "排查故障与根因分析，修复 bug regression debug diagnose。\n"
    ) * 28
    rules_body = (
        "Orca rules: coordinate via orca orchestration send; track sulde-live-monitoring 2h 窗口 "
        "sulde-status --json; report 主动复用辅助 空候选与 故障诊断。\n"
    ) * 28
    return (
        "<ADDITIONAL_METADATA>{\"workspace\":\"/demo\",\"turn\":1}</ADDITIONAL_METADATA>\n"
        "[Your SOUL.md was updated]\n"
        f"<<<\n{soul_body}>>>\n\n"
        "[Orca rules update: orchestration policy v2]\n"
        f"<<<\n{rules_body}>>>\n\n"
        "[Your MEMORY.md changed]\n<<<\nSQLite busy_timeout=5000 notes\n>>>\n\n"
        "[Your memory/2026-12-02.md updated]\n<<<\nItem #53 progress\n>>>\n\n"
        "[Since your last message: 2 background updates completed]\n\n"
        "[Orca: Item 49..52 [v0.13.0] [Needs you]; your other chats active in the last 48 h. "
        "Use orca orchestration send to coordinate.]"
    )


def _clean_env(**overrides: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in HOST_ENV_KEYS}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.update(overrides)
    return env


def _collect_keys(obj: Any) -> set[str]:
    found: set[str] = set()
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            found.update(str(k) for k in cur)
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)
    return found


def _injected_text(resp: dict[str, Any]) -> str:
    return "\n".join(
        str((step.get("systemMessage") or {}).get("systemMessage") or "")
        for step in (resp.get("injectSteps") or [])
        if isinstance(step, dict)
    )


def _find_bytecode(root: Path) -> list[str]:
    found: list[str] = []
    for path in sorted(root.rglob("*")):
        if path.name == "__pycache__" or path.suffix.casefold() == ".pyc":
            found.append(path.relative_to(root).as_posix())
    return found


class TestHostEnvelopeParser(unittest.TestCase):
    def test_8kb_orca_multi_envelope_extracts_exact_user_prompt_and_suppresses_false_triggers(self) -> None:
        envelope = _build_8kb_orca_envelope()
        user_query = "看一下 Sulde 下一步任务"
        raw = f"{envelope}\n\n{user_query}"
        self.assertGreater(len(raw), 8500)
        self.assertEqual(strip_host_envelope(raw), user_query)
        self.assertTrue(starts_with_host_envelope(raw))
        self.assertTrue(starts_with_orca_header("[Orca rules update: rules]"))
        self.assertTrue(starts_with_orca_header("[Your SOUL.md was updated]"))

        hint_interactive = EXEC_METHOD.diagnostic_hint(raw, interactive=True)
        self.assertNotIn("[Sulde 主动诊断", hint_interactive)
        self.assertEqual(hint_interactive, EXEC_METHOD.goal_method_anchor())
        self.assertEqual(EXEC_METHOD.diagnostic_hint(raw, interactive=False), "")

        assessment = pt.classify_prompt(raw)
        self.assertFalse(assessment.should_emit)
        self.assertEqual(assessment.candidate_classes, ())
        triage_text, triage_eval = pt.evaluate_triage_hint(raw)
        self.assertEqual(triage_text, "")
        self.assertFalse(triage_eval.should_emit)

        intent = AGY_DEDUP.classify_prompt_intent({"prompt": raw})
        self.assertFalse(intent.allow_diagnosis)
        self.assertFalse(intent.allow_triage)
        self.assertFalse(intent.allow_reuse)
        self.assertTrue(intent.is_read_only)

        reuse_intent = PROMPT_NOISE.classify_prompt_reuse_intent(raw)
        self.assertFalse(reuse_intent.allow_reuse)
        self.assertTrue(reuse_intent.is_readonly)
        self.assertFalse(PROMPT_NOISE.should_suppress_kb_monitoring_prompt(raw))

    def test_g3_8kb_envelope_before_genuine_diagnosis_prompt_does_not_truncate_user_tail(self) -> None:
        envelope = _build_8kb_orca_envelope()
        user_query = "排查多副本 SQLite 锁死与计费重复扣款，先做根因分析"
        raw = f"{envelope}\n\n{user_query}"
        self.assertGreater(raw.index(user_query), 8192)

        assessment = pt.classify_prompt(raw)
        self.assertTrue(assessment.should_emit)
        self.assertEqual(assessment.stage, "readonly_rca")
        self.assertIn(2, assessment.candidate_classes)
        self.assertIn(4, assessment.candidate_classes)

        hint = EXEC_METHOD.diagnostic_hint(raw, interactive=True)
        self.assertIn("[Sulde 主动诊断", hint)

        intent = AGY_DEDUP.classify_prompt_intent({"prompt": raw})
        self.assertTrue(intent.allow_diagnosis)
        self.assertTrue(intent.allow_triage)

        # execution_method_prompt() byte budget invariant must stay strictly < 1500 B.
        self.assertLess(len(EXEC_METHOD.execution_method_prompt().encode("utf-8")), 1500)

    def test_pure_host_envelopes_return_empty_and_stay_silent(self) -> None:
        pure_cases = (
            "[Orca: your items in Needs you: #53]",
            "[Orca rules update: rules]\n<<<\nSQLite error debug fix\n>>>",
            "[Your SOUL.md was updated]\n<<<\n排查故障 多副本\n>>>",
            "[Your MEMORY.md changed]\n<<<\n计费退款 幂等\n>>>",
            "[Your memory/2026-12-02.md was updated]\n<<<\nlog\n>>>",
            "[Since your last message: 3 chats updated]",
            "[System notification - not user input] background job finished",
            "<ADDITIONAL_METADATA>{\"k\":1}</ADDITIONAL_METADATA>",
            _build_8kb_orca_envelope(),
        )
        for sample in pure_cases:
            with self.subTest(sample=sample[:48]):
                self.assertEqual(strip_host_envelope(sample), "")
                self.assertEqual(EXEC_METHOD.diagnostic_hint(sample, interactive=True), "")
                self.assertFalse(pt.classify_prompt(sample).should_emit)
                self.assertTrue(PROMPT_NOISE.is_trivial_recall_prompt(sample))
                self.assertTrue(PROMPT_NOISE.is_recall_noise(sample))

    def test_premortem2_preserves_interior_brackets_stack_traces_and_user_angle_blocks(self) -> None:
        trace_prompt = (
            "排查以下崩溃并修复：\n"
            "[ERROR] failed at arr[0] and items[i] in SQLite worker\n"
            "Traceback (most recent call last):\n"
            "  File \"app.py\", line 42, in handle\n"
            "<<<\n"
            "local conflict marker [0] and [INFO] line\n"
            ">>>\n"
            "日志里还包含引号中的 \"[Orca: quoted literal]\" 字符串"
        )
        self.assertEqual(strip_host_envelope(trace_prompt), trace_prompt)
        self.assertIn("[Sulde 主动诊断", EXEC_METHOD.diagnostic_hint(trace_prompt, interactive=True))
        assessment = pt.classify_prompt(trace_prompt)
        self.assertTrue(assessment.should_emit)
        self.assertIn(2, assessment.candidate_classes)

        same_line_quote = "解释日志里为什么出现 [Orca: active chats]"
        self.assertEqual(strip_host_envelope(same_line_quote), same_line_quote)

        leading_error = "[ERROR] arr[0] IndexError during startup, 请排查根因"
        self.assertEqual(strip_host_envelope(leading_error), leading_error)
        self.assertTrue(pt.classify_prompt(leading_error).should_emit)

        meta_plus_user_angle = (
            "<ADDITIONAL_METADATA>{\"cwd\":\"/repo\"}</ADDITIONAL_METADATA>\n"
            "<<<\nuser heredoc block\n>>>\n排查报错"
        )
        self.assertEqual(
            strip_host_envelope(meta_plus_user_angle),
            "<<<\nuser heredoc block\n>>>\n排查报错",
        )

    def test_nested_unclosed_trailing_and_linear_time_bounds(self) -> None:
        nested = "[Orca: Item [49] [v0.13.0 [beta]] done]\n\nReal user prompt"
        self.assertEqual(strip_host_envelope(nested), "Real user prompt")

        unclosed_with_para = "[Orca: truncated header [nested\n\nReal user prompt"
        self.assertEqual(strip_host_envelope(unclosed_with_para), "Real user prompt")
        self.assertEqual(strip_host_envelope("[Orca: truncated header without break"), "")

        repl_inside_angle = (
            "[Your SOUL.md was updated]\n"
            "<<<\n"
            "Example:\n"
            ">>> 1 + 1\n"
            "2\n"
            ">>>\n\n"
            "Real prompt after repl"
        )
        self.assertEqual(strip_host_envelope(repl_inside_angle), "Real prompt after repl")

        trailing_cases = (
            "Real query\n\n[Orca: your other chats active in the last 48 h]",
            "Real query\n\n[Your MEMORY.md changed]\n<<<\nmem details\n>>>",
            "Real query\n<ADDITIONAL_METADATA>{\"tail\":true}</ADDITIONAL_METADATA>",
            "Real query\n\n[System notification - not user input] heartbeat ok",
        )
        for sample in trailing_cases:
            with self.subTest(sample=sample[:48]):
                self.assertEqual(strip_host_envelope(sample), "Real query")

        already_closed_then_user_gt = (
            "User note:\n"
            "[Your MEMORY.md changed]\n"
            "<<<\n"
            "first\n"
            ">>>\n"
            "user repl tail\n"
            ">>>"
        )
        self.assertEqual(strip_host_envelope(already_closed_then_user_gt), already_closed_then_user_gt)

        started = time.perf_counter()
        self.assertEqual(strip_host_envelope("[Orca: " + ("[" * 40000)), "")
        self.assertEqual(strip_host_envelope("[" * 40000 + "tail"), "[" * 40000 + "tail")
        self.assertLess(time.perf_counter() - started, 1.0)
        self.assertEqual(MAX_ENVELOPE_SCAN_CHARS, 32768)
        self.assertEqual(MEM_FILTER._MAX_ENVELOPE_SCAN_CHARS, 32768)

    def test_g4_prompt_noise_subset_copy_imports_cleanly_without_sulde_advisory(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sulde-v0131-g4-") as td:
            isolated = Path(td)
            lib_dir = isolated / "hooks" / "lib"
            lib_dir.mkdir(parents=True)
            shutil.copy2(ROOT / "hooks" / "lib" / "prompt_noise.py", lib_dir / "prompt_noise.py")
            # Simulate test_auto_sediment layout where sulde/ exists without sulde/advisory/.
            (isolated / "sulde").mkdir()
            (isolated / "sulde" / "__init__.py").write_text("", encoding="utf-8")
            code = (
                "import sys\n"
                f"sys.path = [{str(isolated)!r}, {str(lib_dir)!r}] + [p for p in sys.path if {str(ROOT.resolve())!r} not in p]\n"
                "import prompt_noise as pn\n"
                "assert pn.strip_host_envelope('[Orca: x]\\n\\nhello') == 'hello'\n"
                "assert pn.strip_host_envelope('<ADDITIONAL_METADATA>m</ADDITIONAL_METADATA>\\nhi') == 'hi'\n"
                "assert pn.strip_host_envelope('[System notification - not user input] ok\\n\\nbody') == 'body'\n"
                "print('G4_OK')\n"
            )
            proc = subprocess.run(
                [sys.executable, "-B", "-c", code],
                cwd=isolated,
                env=_clean_env(PYTHONPATH=""),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(proc.stdout.strip(), "G4_OK")


class TestHookAndRecallPipelineEnvelopeSanitization(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-v0131-pipe-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.home = self.base / "kb"
        self.workspace = self.base / "demo"
        self.home.mkdir()
        self.workspace.mkdir()
        (self.workspace / ".sulde-config.yaml").write_text(
            "enabled: true\nenforcement_level: balanced\n",
            encoding="utf-8",
        )

    def test_agy_adapter_pre_invocation_and_transcript_anchor_strip_envelopes(self) -> None:
        envelope = _build_8kb_orca_envelope()
        raw_prompt = f"{envelope}\n\n看一下 Sulde 下一步任务"
        payload = {
            "conversationId": "conv-v0131-orca-1",
            "workspacePath": str(self.workspace),
            "initialNumSteps": 0,
            "lastUserInput": raw_prompt,
        }
        with mock.patch.object(AGY_ADAPTER.kb_recall, "collect", return_value=[]), \
             mock.patch.object(AGY_ADAPTER.mem_recall, "collect", return_value=[]):
            resp = AGY_ADAPTER.handle_event("PreInvocation", payload, home=self.home)
        text = _injected_text(resp)
        self.assertNotIn("[Sulde 主动诊断", text)
        self.assertNotIn("[Sulde 问题定性分诊", text)
        self.assertFalse(_collect_keys(resp) & FORBIDDEN_VETO_KEYS)

        # Subprocess contract for agy_adapter.py PreInvocation
        env = _clean_env(
            PYTHONPATH=str(ROOT),
            SULDE_RUNTIME_ROOT=str(ROOT),
            SULDE_KB_HOME=str(self.home),
            SULDE_HOME=str(self.base / "sulde"),
            SULDE_NOTIFY="off",
        )
        proc = subprocess.run(
            [sys.executable, "-B", str(ROOT / "hooks" / "lib" / "agy_adapter.py"), "PreInvocation"],
            input=json.dumps({**payload, "conversationId": "conv-v0131-subproc-1"}),
            cwd=self.workspace,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        sub_resp = json.loads(proc.stdout)
        sub_text = _injected_text(sub_resp)
        self.assertNotIn("[Sulde 主动诊断", sub_text)
        self.assertNotIn("[Sulde 问题定性分诊", sub_text)
        self.assertFalse(_collect_keys(sub_resp) & FORBIDDEN_VETO_KEYS)

        # Transcript anchor message fallback also strips envelopes, while pure envelope stays empty.
        transcript = self.base / "transcript.jsonl"
        msg_row = {
            "step_index": 3,
            "source": "SYSTEM",
            "type": "SYSTEM_MESSAGE",
            "status": "DONE",
            "created_at": "2026-12-02T01:00:00Z",
            "content": (
                "The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n"
                "<SYSTEM_MESSAGE>\n"
                "[Message] timestamp=2026-12-02T01:00:00Z sender=peer-1 content="
                "[Orca: active chats]\n\n看一下 Sulde 下一步任务\n"
                "</SYSTEM_MESSAGE>"
            ),
        }
        transcript.write_text(json.dumps(msg_row, ensure_ascii=False) + "\n", encoding="utf-8")
        norm_from_msg = AGY_ADAPTER.normalize_agy_payload(
            "PreInvocation",
            {
                "conversationId": "conv-v0131-msg-1",
                "workspacePath": str(self.workspace),
                "transcriptPath": str(transcript),
                "lastUserInput": "",
            },
        )
        self.assertEqual(norm_from_msg["prompt"], "看一下 Sulde 下一步任务")

        norm_pure_env = AGY_ADAPTER.normalize_agy_payload(
            "PreInvocation",
            {
                "conversationId": "conv-v0131-pure-1",
                "workspacePath": str(self.workspace),
                "transcriptPath": str(transcript),
                "lastUserInput": "[Orca: pure notification only]",
            },
        )
        self.assertEqual(norm_pure_env["prompt"], "")

    def test_user_prompt_submit_subprocess_strips_envelope_for_triage_diag_and_reuse(self) -> None:
        envelope = _build_8kb_orca_envelope()
        env = _clean_env(
            PYTHONPATH=str(ROOT),
            SULDE_RUNTIME_ROOT=str(ROOT),
            SULDE_KB_HOME=str(self.home),
            SULDE_HOME=str(self.base / "sulde"),
            SULDE_NOTIFY="off",
        )
        benign_payload = {
            "session_id": "ups-v0131-benign",
            "cwd": str(self.workspace),
            "prompt": f"{envelope}\n\n看一下 Sulde 下一步任务",
        }
        benign = subprocess.run(
            [sys.executable, "-B", str(ROOT / "hooks" / "user_prompt_submit.py")],
            input=json.dumps(benign_payload, ensure_ascii=False),
            cwd=self.workspace,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            check=False,
        )
        self.assertEqual(benign.returncode, 0, benign.stderr)
        self.assertNotIn("[Sulde 主动诊断", benign.stdout)
        self.assertNotIn("[Sulde 问题定性分诊", benign.stdout)

        rca_payload = {
            "session_id": "ups-v0131-rca",
            "cwd": str(self.workspace),
            "prompt": f"{envelope}\n\n排查多副本 SQLite 锁死，先做根因分析",
        }
        rca = subprocess.run(
            [sys.executable, "-B", str(ROOT / "hooks" / "user_prompt_submit.py")],
            input=json.dumps(rca_payload, ensure_ascii=False),
            cwd=self.workspace,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            check=False,
        )
        self.assertEqual(rca.returncode, 0, rca.stderr)
        self.assertIn("[Sulde 主动诊断", rca.stdout)
        self.assertIn("[Sulde 问题定性分诊", rca.stdout)

    def test_kb_recall_and_mem_recall_log_clean_query_head_and_suppress_pure_envelope(self) -> None:
        envelope = _build_8kb_orca_envelope()
        captured_queries: list[str] = []

        def fake_run_cli(_root, _home, _cmd, arguments, **_kw):
            captured_queries.append(arguments[0])
            return SimpleNamespace(ok=True, stdout="[]", stderr="", status="ok", detail="", returncode=0)

        with mock.patch.object(KB_RECALL.kb_cli, "run_cli", side_effect=fake_run_cli):
            KB_RECALL.collect(
                {
                    "prompt": f"{envelope}\n\n看一下 Sulde 下一步任务",
                    "cwd": str(self.workspace),
                    "session_id": "agy:kb-clean-1",
                    "client": "agy",
                },
                home=self.home,
            )
            KB_RECALL.collect(
                {
                    "prompt": envelope,
                    "cwd": str(self.workspace),
                    "session_id": "agy:kb-pure-1",
                    "client": "agy",
                },
                home=self.home,
            )
            KB_RECALL.collect(
                {
                    "prompt": f"{envelope}\n\n执行 2h 窗口监控采样，统计 sulde-status --json",
                    "cwd": str(self.workspace),
                    "session_id": "agy:kb-mon-1",
                    "client": "agy",
                },
                home=self.home,
            )

        self.assertEqual(captured_queries, ["看一下 Sulde 下一步任务"])
        kb_rows = [
            json.loads(line)
            for line in (self.home / RECALL_LOG.LOG_FILENAME).read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual(len(kb_rows), 3)
        self.assertEqual(kb_rows[0]["query_head"], "看一下 Sulde 下一步任务")
        self.assertEqual((kb_rows[1]["query_head"], kb_rows[1]["drop_reason"]), ("", "trivial_or_noise"))
        self.assertTrue(kb_rows[2]["query_head"].startswith("执行 2h 窗口监控采样"))
        self.assertEqual(kb_rows[2]["drop_reason"], "readonly_suppressed")
        for row in kb_rows:
            self.assertNotIn("[Orca", row["query_head"])
            self.assertNotIn("[Your SOUL.md", row["query_head"])
            self.assertTrue(RECALL_LOG.validate_current_recall_record(row), row)

        # Seed real memory.db and verify mem_recall sanitizes query_head on both normal and monitoring turns.
        db_path = MEMORY.initialize(self.home / "memory.db")
        with closing(MEMORY.connect(db_path)) as conn:
            MEMORY.add_entry(
                conn,
                project="demo",
                session_id="agy:hist-1",
                source_host="agy",
                role="assistant",
                content="根因结论: Windows SQLite busy_timeout=5000 可避免多会话并发读锁超时。",
                ts="2026-12-01T06:00:00Z",
            )
            conn.commit()

        with mock.patch.object(MEM_RECALL.kb_cli, "run_cli", side_effect=AssertionError("CLI must not run")):
            self.assertEqual(
                MEM_RECALL.collect(
                    {"prompt": envelope, "cwd": str(self.workspace), "session_id": "agy:m-pure", "client": "agy"},
                    home=self.home,
                ),
                [],
            )
            self.assertEqual(
                MEM_RECALL.collect(
                    {
                        "prompt": f"{envelope}\n\n开始本轮 sulde-live-monitoring 定时巡检并记录巡检结果",
                        "cwd": str(self.workspace),
                        "session_id": "agy:m-mon",
                        "client": "agy",
                    },
                    home=self.home,
                ),
                [],
            )
            mem_lines = MEM_RECALL.collect(
                {
                    "prompt": f"{envelope}\n\n修复 Windows SQLite 并发读锁超时 busy_timeout",
                    "cwd": str(self.workspace),
                    "session_id": "agy:m-real",
                    "client": "agy",
                },
                home=self.home,
            )
        self.assertEqual(len(mem_lines), 1)
        all_rows = [
            json.loads(line)
            for line in (self.home / RECALL_LOG.LOG_FILENAME).read_text(encoding="utf-8").splitlines()
        ]
        mem_rows = [row for row in all_rows if row.get("source") == "mem"]
        self.assertEqual(len(mem_rows), 2)
        self.assertTrue(mem_rows[0]["query_head"].startswith("开始本轮 sulde-live-monitoring"))
        self.assertEqual(mem_rows[0]["drop_reason"], "readonly_suppressed")
        self.assertTrue(mem_rows[1]["query_head"].startswith("修复 Windows SQLite"))
        for row in mem_rows:
            self.assertNotIn("[Orca", row["query_head"])
            self.assertNotIn("[Your SOUL.md", row["query_head"])
            self.assertTrue(RECALL_LOG.validate_current_recall_record(row), row)


class TestAc3PackageNoBytecodeAndPthHook(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-v0131-nopyc-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.site_dir = self.base / "site_packages"
        self.site_dir.mkdir()
        shutil.copytree(
            ROOT / "sulde",
            self.site_dir / "sulde",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        shutil.copy2(ROOT / "sulde_no_bytecode.pth", self.site_dir / "sulde_no_bytecode.pth")

    def _run_py(self, code: str, *, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, "PYTHONPATH": str(self.site_dir)}
        env.pop("PYTHONDONTWRITEBYTECODE", None)
        env.pop("SULDE_ALLOW_BYTECODE", None)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, "-c", code],
            cwd=self.base,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            check=False,
        )

    def test_sulde_init_disables_bytecode_and_honors_allow_opt_out(self) -> None:
        proc = self._run_py(
            "import os, sys, sulde, sulde.paths\n"
            "assert sys.dont_write_bytecode is True\n"
            "assert os.environ.get('PYTHONDONTWRITEBYTECODE') == '1'\n"
            "print('INIT_OK')\n"
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stdout.strip(), "INIT_OK")
        # Submodules imported after sulde/__init__.py line 1 must produce zero .pyc.
        pycs = _find_bytecode(self.site_dir / "sulde")
        self.assertFalse(any("paths" in item for item in pycs), pycs)

        opt_out = self._run_py(
            "import sys, sulde\n"
            "assert sys.dont_write_bytecode is False\n"
            "print('ALLOW_OK')\n",
            extra_env={"SULDE_ALLOW_BYTECODE": "1"},
        )
        self.assertEqual(opt_out.returncode, 0, opt_out.stdout + opt_out.stderr)
        self.assertEqual(opt_out.stdout.strip(), "ALLOW_OK")

    def test_sulde_no_bytecode_pth_scoping_empty_argv_and_zero_init_pyc(self) -> None:
        pth_bytes = (ROOT / "sulde_no_bytecode.pth").read_bytes()
        self.assertNotIn(b"\r", pth_bytes)
        pth_text = pth_bytes.decode("utf-8")
        lines = pth_text.splitlines()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("import "))

        # Execute the exact .pth hook via site.addsitedir before importing sulde under various argv/env shapes.
        cases = (
            (['C' ':\\venv\\Scripts\\sulde-status.exe'], {}, True, "1", True),
            (["/usr/local/bin/sulde-hygiene"], {"PYTHONDONTWRITEBYTECODE": ""}, True, "1", True),
            ([], {}, False, None, False),
            (["-c"], {}, False, None, False),
            (["app.py"], {}, False, None, False),
            (["sulde-status.exe"], {"SULDE_ALLOW_BYTECODE": "1"}, False, None, False),
        )
        for argv_val, extra_env, exp_dwb, exp_env_val, check_zero_pyc in cases:
            with self.subTest(argv=argv_val, env=extra_env):
                # Clean any __pycache__ before each isolated check.
                for cache_dir in list((self.site_dir / "sulde").rglob("__pycache__")):
                    shutil.rmtree(cache_dir)
                import_line = "import sulde, sulde.paths\n" if check_zero_pyc else ""
                code = (
                    "import os, site, sys\n"
                    f"sys.argv = {argv_val!r}\n"
                    f"site.addsitedir({str(self.site_dir)!r})\n"
                    f"assert sys.dont_write_bytecode is {exp_dwb!r}, sys.dont_write_bytecode\n"
                    f"assert os.environ.get('PYTHONDONTWRITEBYTECODE') == {exp_env_val!r}, os.environ.get('PYTHONDONTWRITEBYTECODE')\n"
                    f"{import_line}"
                    "print('PTH_OK')\n"
                )
                proc = self._run_py(code, extra_env=extra_env)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(proc.stdout.strip(), "PTH_OK")
                if check_zero_pyc:
                    self.assertEqual(_find_bytecode(self.site_dir / "sulde"), [])

    def test_setup_py_build_py_packages_pth_and_supports_fallback(self) -> None:
        setup_path = ROOT / "setup.py"
        setup_bytes = setup_path.read_bytes()
        self.assertNotIn(b"\r", setup_bytes)
        setup_src = setup_bytes.decode("utf-8")
        ast.parse(setup_src, filename=str(setup_path))

        # Stub setuptools so this unit test runs identically with or without setuptools installed.
        stub_setuptools = ModuleType("setuptools")
        stub_setuptools.setup = lambda **kw: kw
        stub_cmd_pkg = ModuleType("setuptools.command")
        stub_build_py_mod = ModuleType("setuptools.command.build_py")

        class _FakeBuildPy:
            def __init__(self, build_lib: str, dry_run: bool = False) -> None:
                self.build_lib = build_lib
                self.dry_run = dry_run

            def run(self) -> None:
                Path(self.build_lib).mkdir(parents=True, exist_ok=True)

            def get_outputs(self, include_bytecode: bool = True) -> list[str]:
                return [str(Path(self.build_lib) / "sulde" / "__init__.py")]

        stub_build_py_mod.build_py = _FakeBuildPy
        fake_mods = {
            "setuptools": stub_setuptools,
            "setuptools.command": stub_cmd_pkg,
            "setuptools.command.build_py": stub_build_py_mod,
        }
        with mock.patch.dict(sys.modules, fake_mods):
            spec = importlib.util.spec_from_file_location("_sulde_test_setup_py", setup_path)
            assert spec is not None and spec.loader is not None
            setup_mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(setup_mod)

        pth_src = (ROOT / "sulde_no_bytecode.pth").read_text(encoding="utf-8")
        self.assertEqual(setup_mod._PTH_FALLBACK_LINE, pth_src)

        build_lib = self.base / "build_lib_1"
        cmd = setup_mod._BuildPyWithNoBytecodePth(str(build_lib))
        cmd.run()
        packaged = build_lib / "sulde_no_bytecode.pth"
        self.assertTrue(packaged.is_file())
        self.assertEqual(packaged.read_bytes(), pth_src.encode("utf-8"))
        self.assertIn(str(packaged), cmd.get_outputs())

        # Fallback path when sulde_no_bytecode.pth is absent next to setup.py
        alt_dir = self.base / "no_pth_src"
        alt_dir.mkdir()
        alt_setup = alt_dir / "setup.py"
        shutil.copy2(setup_path, alt_setup)
        with mock.patch.dict(sys.modules, fake_mods):
            spec2 = importlib.util.spec_from_file_location("_sulde_test_setup_py_fb", alt_setup)
            assert spec2 is not None and spec2.loader is not None
            setup_mod2 = importlib.util.module_from_spec(spec2)
            spec2.loader.exec_module(setup_mod2)
        build_lib2 = self.base / "build_lib_2"
        cmd2 = setup_mod2._BuildPyWithNoBytecodePth(str(build_lib2))
        cmd2.run()
        packaged2 = build_lib2 / "sulde_no_bytecode.pth"
        self.assertTrue(packaged2.is_file())
        self.assertEqual(packaged2.read_bytes(), pth_src.encode("utf-8"))


if __name__ == "__main__":
    unittest.main()
