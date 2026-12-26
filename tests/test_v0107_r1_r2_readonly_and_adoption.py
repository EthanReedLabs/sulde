"""Comprehensive tests for v0.10.7 P0-R1 (read-only reuse precision) and P0-R2 (3-host adoption)."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from sulde.loader import load_module

ROOT = Path(__file__).resolve().parents[1]
REUSE_ADVICE = load_module(ROOT / "scripts" / "kb" / "reuse_advice.py", name="sulde_v0107_reuse_advice")
AGY_ADAPTER = load_module(ROOT / "hooks" / "lib" / "agy_adapter.py", name="sulde_v0107_agy_adapter")
AGY_DEDUP = AGY_ADAPTER.agy_dedup
TRANSCRIPT_LOCATOR = load_module(ROOT / "hooks" / "lib" / "transcript_locator.py", name="sulde_v0107_transcript_locator")
MEM_CAPTURE = AGY_ADAPTER.mem_capture
MEMORY = load_module(ROOT / "tools" / "kb-index" / "memory.py", name="sulde_v0107_memory")
STOP_HOOK = load_module(ROOT / "hooks" / "stop.py", name="sulde_v0107_stop_hook")
CODEX_STOP_SCRIPT = ROOT / "integrations" / "codex" / "plugins" / "sulde" / "scripts" / "stop.py"

FORBIDDEN_VETO_KEYS = frozenset({
    "permissionDecision", "permissionDecisionReason", "updatedInput", "continue", "stopReason",
})

READONLY_AUDIT_CASES = (
    "请做严格只读审计，检查升级方案和补齐计划是否有遗漏，不要修改任何代码",
    "只读复核这套改造方案与重构路线图的可行性",
    "帮我分析这个修复方案和迁移计划的风险与影响",
    "审查当前代码改动和最近修复记录",
    "解释 src/shared.py 的 normalize 实现原理和逻辑",
    "查看 dev 和 main 的 git status、branch、diff 和 commit 历史",
    "仅审查不修改：检查本次 PR 代码质量和边界条件",
    "audit-only review of the code changes and refactor proposal",
    "strictly read-only analysis of upgrade roadmap, do not edit any files",
    "Explain how normalize works in shared.py without modifying any code",
    "请只分析不改代码，对比新旧架构实现方式差异",
    "检查线上遥测指标与错误日志分布",
    "查看历史修改记录并总结改造方案影响",
    "read-only inspection of the current implementation and diff",
    "不要改动任何源码，帮我走查这段代码逻辑",
    "只看不改：评估这个性能优化方案的收益",
    "你是只读独立审计员，请对本次补齐方案出具审计报告",
    "review the code and explain why tests timed out",
)

GENUINE_EDIT_AND_REUSE_CASES = (
    "在 .worktrees/dev 修复 page.py 调用 normalize 的边界 bug，严禁修改 main 或线上插件",
    "重构 page.py 的 normalize 调用逻辑并补单测，不要修改 main 分支和生产 KB",
    "Implement retry guard in page.py for normalize without touching main",
    "修改 page.py 的 normalize 实现，禁止改动线上环境",
    "新增支持空列表的 normalize 辅助逻辑并更新 page.py",
    "查找可复用的 normalize 辅助函数",
    "check for reusable helper for normalize before writing",
)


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


def _injected_text(resp: dict) -> str:
    return "\n".join(
        str((step.get("systemMessage") or {}).get("systemMessage") or "")
        for step in (resp.get("injectSteps") or [])
        if isinstance(step, dict)
    )


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n").encode("utf-8"))


def _opportunity_id(channel: str, session_id: str, cwd: str, ts: str) -> str:
    return hashlib.sha256(f"{channel}\0{session_id}\0{cwd}\0{ts}".encode("utf-8")).hexdigest()[:20]


def _mem_recall_row(
    *, ts: str, cwd: str, session_id: str, channel: str, source_host: str, injected: list[int],
) -> dict:
    return {
        "ts": ts, "cwd": cwd, "query_head": "fixture recall query", "platform": None,
        "top_scores": [0.91] if injected else [], "injected": injected, "source": "mem",
        "session_id": session_id, "channel": channel, "source_host": source_host,
        "opportunity_id": _opportunity_id(channel, session_id, cwd, ts),
    }


class TestV0107R1ReadOnlyPrecisionAndRecall(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-v0107-r1-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.kb_home = self.root / "kb"
        self.project = self.root / "project"
        for d in (self.home, self.kb_home, self.project):
            d.mkdir(parents=True, exist_ok=True)
        (self.project / "shared.py").write_text(
            "def normalize(values):\n    return [str(v).strip().lower() for v in values if v is not None]\n",
            encoding="utf-8",
        )
        (self.project / ".sulde-config.yaml").write_text(
            "enabled: true\nenforcement_level: balanced\n", encoding="utf-8"
        )
        MEMORY.initialize(self.kb_home / "memory.db")
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "USERPROFILE": str(self.home),
                "SULDE_HOME": str(self.root / "sulde"),
                "SULDE_KB_HOME": str(self.kb_home),
                "SULDE_NOTIFY": "off",
                "PYTHONDONTWRITEBYTECODE": "1",
            },
            clear=False,
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def test_readonly_and_audit_prompts_zero_false_positives_across_reuse_advice_and_agy(self) -> None:
        with mock.patch.object(AGY_ADAPTER.kb_recall, "collect", return_value=[]), \
             mock.patch.object(AGY_ADAPTER.mem_recall, "collect", return_value=[]):
            for idx, prompt in enumerate(READONLY_AUDIT_CASES):
                with self.subTest(prompt=prompt):
                    ra_out = REUSE_ADVICE.optional_context(
                        "UserPromptSubmit",
                        {"client": "claude", "session_id": f"ro-cl-{idx}", "cwd": str(self.project), "prompt": prompt},
                    )
                    self.assertEqual(ra_out, "", f"reuse_advice false positive on: {prompt}")

                    intent = AGY_DEDUP.classify_prompt_intent({"prompt": prompt})
                    self.assertFalse(intent.allow_reuse, f"agy_dedup false positive on: {prompt}")

                    agy_out = AGY_ADAPTER.handle_event(
                        "PreInvocation",
                        {
                            "conversationId": f"conv-ro-r1-{idx:03d}",
                            "workspacePath": str(self.project),
                            "initialNumSteps": 0,
                            "lastUserInput": prompt,
                        },
                        home=self.kb_home,
                    )
                    self.assertFalse(_collect_keys(agy_out) & FORBIDDEN_VETO_KEYS)
                    self.assertNotIn("[Sulde 主动复用辅助", _injected_text(agy_out))

    def test_readonly_diagnosis_and_triage_preserved_while_reuse_suppressed(self) -> None:
        prompt = (
            "请做只读排障并给出一份升级方案（不要修改任何代码或文件）："
            "多副本滚动发版共享 SQLite 锁死，契约漂移且 except Exception 静默吞错 0 告警。"
        )
        intent = AGY_DEDUP.classify_prompt_intent({"prompt": prompt})
        self.assertFalse(intent.allow_reuse)
        self.assertTrue(intent.allow_diagnosis)
        self.assertTrue(intent.allow_triage)
        self.assertEqual(
            REUSE_ADVICE.optional_context(
                "UserPromptSubmit",
                {"client": "codex", "session_id": "ro-diag-1", "cwd": str(self.project), "prompt": prompt},
            ),
            "",
        )

    def test_genuine_edit_scoped_guardrail_and_explicit_reuse_100pct_recall(self) -> None:
        for idx, prompt in enumerate(GENUINE_EDIT_AND_REUSE_CASES):
            with self.subTest(prompt=prompt):
                ra_out = REUSE_ADVICE.optional_context(
                    "UserPromptSubmit",
                    {"client": "codex", "session_id": f"ed-cdx-{idx}", "cwd": str(self.project), "prompt": prompt},
                )
                self.assertIn(REUSE_ADVICE.HEADER, ra_out, f"reuse_advice missed: {prompt}")
                self.assertIn('"shared.py":', ra_out, f"reuse_advice missed candidate on: {prompt}")

                intent = AGY_DEDUP.classify_prompt_intent({"prompt": prompt})
                self.assertTrue(intent.allow_reuse, f"agy_dedup missed: {prompt}")

    def test_edit_tool_override_takes_precedence_over_readonly_prompt(self) -> None:
        ro_prompt = "严格只读审计：不要修改任何代码"
        for tool in ("Edit", "Write", "apply_patch"):
            with self.subTest(tool=tool):
                intent = AGY_DEDUP.classify_prompt_intent(
                    {"prompt": ro_prompt, "tool_name": tool, "tool_input": {"file_path": "shared.py"}}
                )
                self.assertTrue(intent.has_edit_tool)
                self.assertTrue(intent.allow_reuse)
                self.assertFalse(intent.is_read_only)


class TestV0107R2TranscriptLocatorAndCodexParser(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-v0107-loc-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.codex_home = self.root / "codex_home"
        self.claude_dir = self.root / "claude_dir"
        for d in (self.home, self.codex_home, self.claude_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "USERPROFILE": str(self.home),
                "CODEX_HOME": str(self.codex_home),
                "CLAUDE_CONFIG_DIR": str(self.claude_dir),
            },
            clear=False,
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def test_normalize_cwd_key_windows_and_posix(self) -> None:
        self.assertEqual(
            TRANSCRIPT_LOCATOR.normalize_cwd_key('C' ':\\workspace\\synthetic-repo\\.worktrees\\dev\\\\'),
            TRANSCRIPT_LOCATOR.normalize_cwd_key('c' ':/workspace/synthetic-repo/.worktrees/dev'),
        )
        self.assertEqual(TRANSCRIPT_LOCATOR.normalize_cwd_key('C' ':\\\\'), 'c' ':/')
        self.assertEqual(TRANSCRIPT_LOCATOR.normalize_cwd_key("/tmp/ProjectA///"), "/tmp/ProjectA")
        self.assertNotEqual(
            TRANSCRIPT_LOCATOR.normalize_cwd_key("/tmp/ProjectA"),
            TRANSCRIPT_LOCATOR.normalize_cwd_key("/tmp/projecta"),
        )

    def test_resolve_transcript_path_three_hosts_and_security_guards(self) -> None:
        agy_id = "11223344-5566-7788-99aa-bbccddeeff00"
        agy_file = (
            self.home / ".gemini" / "antigravity-cli" / "brain" / agy_id
            / ".system_generated" / "logs" / "transcript.jsonl"
        )
        _write_jsonl(agy_file, [{"step_index": 1, "type": "PLANNER_RESPONSE", "source": "MODEL", "content": "ok"}])

        codex_id = "00000000-0000-7000-8000-000000000001"
        codex_file = (
            self.codex_home / "sessions" / "2026" / "11" / "30"
            / f"rollout-2026-11-30T07-10-00-{codex_id}.jsonl"
        )
        _write_jsonl(codex_file, [{"type": "session_meta", "payload": {"id": codex_id}}])

        claude_id = "claude-sess-998877"
        claude_file = self.claude_dir / "projects" / "D--GitHub-demo" / f"{claude_id}.jsonl"
        _write_jsonl(claude_file, [{"message": {"role": "assistant", "content": "ok"}}])

        self.assertEqual(
            TRANSCRIPT_LOCATOR.resolve_transcript_path({}, f"agy:{agy_id}", "agy"),
            agy_file,
        )
        self.assertEqual(
            TRANSCRIPT_LOCATOR.resolve_transcript_path({}, f"codex:{codex_id}", "codex"),
            codex_file,
        )
        self.assertEqual(
            TRANSCRIPT_LOCATOR.resolve_transcript_path({}, f"claude:{claude_id}", "claude"),
            claude_file,
        )
        # Path traversal session IDs are strictly refused.
        self.assertIsNone(TRANSCRIPT_LOCATOR.resolve_transcript_path({}, "../../etc/passwd", "agy"))
        self.assertIsNone(TRANSCRIPT_LOCATOR.resolve_transcript_path({}, "..\\secret", "codex"))
        # Symlink / reparse explicit path is strictly refused.
        with mock.patch.object(
            TRANSCRIPT_LOCATOR._PATH_GUARD,
            "is_reparse_or_symlink",
            side_effect=lambda p: Path(p) == codex_file,
        ):
            self.assertIsNone(
                TRANSCRIPT_LOCATOR.resolve_transcript_path(
                    {"transcript_path": str(codex_file)}, f"codex:{codex_id}", "codex"
                )
            )

    def test_parse_codex_record_visible_and_hard_drops_private_and_tool_noise(self) -> None:
        visible = {
            "type": "response_item",
            "timestamp": "2026-11-30T07:20:00Z",
            "payload": {
                "type": "message",
                "role": "assistant",
                "phase": "final_answer",
                "id": "msg-vis-1",
                "content": [
                    {"type": "reasoning", "text": "INTERNAL_SECRET_THOUGHT_MUST_DROP"},
                    {"type": "output_text", "text": "最终结论：已验证发布前隔离测试摘要通过。"},
                ],
            },
        }
        parsed = TRANSCRIPT_LOCATOR.parse_codex_record(visible)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["role"], "assistant")
        self.assertEqual(parsed["text"], "最终结论：已验证发布前隔离测试摘要通过。")
        self.assertNotIn("INTERNAL_SECRET_THOUGHT_MUST_DROP", parsed["text"])

        user_rec = {
            "type": "response_item",
            "timestamp": "2026-11-30T07:19:00Z",
            "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "请检查隔离测试结果"}]},
        }
        self.assertIsNone(TRANSCRIPT_LOCATOR.parse_codex_record(user_rec, include_user=False))
        parsed_user = TRANSCRIPT_LOCATOR.parse_codex_record(user_rec, include_user=True)
        self.assertIsNotNone(parsed_user)
        assert parsed_user is not None
        self.assertEqual(parsed_user["role"], "user")

        dropped_cases = [
            {"type": "world_state", "payload": {"type": "message", "role": "assistant", "content": "world state noise"}},
            {"type": "response_item", "payload": {"type": "function_call", "name": "shell", "arguments": "{}"}},
            {"type": "response_item", "payload": {"type": "reasoning", "content": "private reasoning"}},
            {"type": "response_item", "payload": {"type": "message", "role": "developer", "content": "dev prompt"}},
            {"type": "response_item", "channel": "analysis", "payload": {"type": "message", "role": "assistant", "content": "analysis text"}},
            {"type": "response_item", "payload": {"type": "message", "role": "assistant", "channel": "reasoning", "content": "reasoning text"}},
            {"type": "response_item", "payload": {"type": "message", "role": "assistant", "channel": "thought", "content": "thought text"}},
            {"type": "response_item", "payload": {"type": "message", "role": "assistant", "channel": "thinking", "content": "thinking text"}},
            {"type": "response_item", "payload": {"type": "message", "role": "assistant", "phase": "commentary", "content": "commentary text"}},
            {"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": "<environment_context>env</environment_context>"}},
        ]
        for row in dropped_cases:
            with self.subTest(row=row):
                self.assertIsNone(TRANSCRIPT_LOCATOR.parse_codex_record(row, include_user=True))


class TestV0107R2ThreeHostAdoptionStopAndRecallBudget(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-v0107-r2-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.kb_home = self.root / "kb"
        self.codex_home = self.root / "codex_home"
        self.claude_dir = self.root / "claude_dir"
        self.workspace = self.root / "repo"
        self.worktree = self.workspace / ".worktrees" / "dev"
        for d in (self.home, self.kb_home, self.codex_home, self.claude_dir, self.workspace, self.worktree):
            d.mkdir(parents=True, exist_ok=True)
        self.db_path = MEMORY.initialize(self.kb_home / "memory.db")
        with closing(MEMORY.connect(self.db_path)) as conn:
            self.entry_adopted_id = MEMORY.add_entry(
                conn, project="repo", session_id="agy:seed", source_host="agy", role="assistant",
                content="发布前必须运行隔离测试并核对完整输出摘要", ts="2026-11-30T06:00:00+00:00",
            )
            self.entry_ignored_id = MEMORY.add_entry(
                conn, project="repo", session_id="agy:seed", source_host="agy", role="assistant",
                content="量子退火调度器仅适用于离线批量任务队列", ts="2026-11-30T06:01:00+00:00",
            )
            conn.commit()
        assert self.entry_adopted_id is not None and self.entry_ignored_id is not None
        self.base_env = {
            **os.environ, "HOME": str(self.home), "USERPROFILE": str(self.home),
            "CODEX_HOME": str(self.codex_home), "CLAUDE_CONFIG_DIR": str(self.claude_dir),
            "SULDE_HOME": str(self.root / "sulde"), "SULDE_KB_HOME": str(self.kb_home),
            "SULDE_NOTIFY": "off", "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1",
        }
        for key in ("SULDE_HOST_PROVIDER", "ANTIGRAVITY_CONVERSATION_ID", "CODEX_THREAD_ID", "CLAUDE_PROJECT_DIR", "CLAUDECODE"):
            self.base_env.pop(key, None)
        self.env_patch = mock.patch.dict(os.environ, self.base_env, clear=True)
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def _read_jsonl(self, path: Path) -> list[dict]:
        if not path.is_file():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_agy_stop_omitted_transcript_path_auto_probes_and_classifies_adopted_and_ignored(self) -> None:
        conv_id = "aa11bb22-cc33-dd44-ee55-ff6677889900"
        recall_ts = datetime(2026, 11, 30, 7, 0, tzinfo=timezone.utc)
        reply_ts = recall_ts + timedelta(minutes=12)
        _write_jsonl(
            self.kb_home / "recall-log.jsonl",
            [
                _mem_recall_row(
                    ts=recall_ts.isoformat(),
                    cwd=str(self.workspace),
                    session_id=f"agy:{conv_id}",
                    channel="agy",
                    source_host="agy",
                    injected=[self.entry_adopted_id, self.entry_ignored_id],
                )
            ],
        )
        agy_transcript = (
            self.home / ".gemini" / "antigravity-cli" / "brain" / conv_id
            / ".system_generated" / "logs" / "transcript.jsonl"
        )
        _write_jsonl(
            agy_transcript,
            [
                {
                    "step_index": 2,
                    "type": "PLANNER_RESPONSE",
                    "source": "MODEL",
                    "created_at": reply_ts.isoformat(),
                    "content": "结论确认：发布前必须运行隔离测试并核对完整输出摘要，随后提交验证。",
                }
            ],
        )
        # normalize_agy_payload("Stop") auto-populates missing transcript_path.
        norm = AGY_ADAPTER.normalize_agy_payload(
            "Stop", {"conversationId": conv_id, "workspacePath": str(self.workspace)}
        )
        self.assertEqual(Path(norm["transcript_path"]), agy_transcript)

        # End-to-end AGY Stop without transcriptPath evaluates both adopted and ignored entries.
        resp = AGY_ADAPTER.handle_event(
            "Stop", {"conversationId": conv_id, "workspacePath": str(self.workspace)}, home=self.kb_home
        )
        self.assertEqual(resp, {"decision": ""})
        self.assertFalse(_collect_keys(resp) & FORBIDDEN_VETO_KEYS)

        adoptions = self._read_jsonl(self.kb_home / "mem-adoption-log.jsonl")
        self.assertEqual(len(adoptions), 2)
        by_id = {row["entry_id"]: row for row in adoptions}
        self.assertEqual(by_id[self.entry_adopted_id]["verdict"], "adopted")
        self.assertEqual(by_id[self.entry_adopted_id]["adoption_verdict"], "adopted")
        self.assertEqual(by_id[self.entry_adopted_id]["source_host"], "agy")
        self.assertEqual(by_id[self.entry_ignored_id]["verdict"], "ignored")
        self.assertEqual(by_id[self.entry_ignored_id]["adoption_verdict"], "not_adopted")
        self.assertEqual(by_id[self.entry_ignored_id]["source_host"], "agy")

        health = self._read_jsonl(self.kb_home / "mem-adoption-health.jsonl")
        classified = [h for h in health if h.get("status") == "classified"]
        self.assertEqual(len(classified), 1)
        self.assertEqual(classified[0]["event_count"], 2)
        self.assertEqual(classified[0]["adopted_count"], 1)
        self.assertEqual(classified[0]["not_adopted_count"], 1)
        self.assertEqual(classified[0]["source_host"], "agy")

    def test_codex_stop_hook_subprocess_omitted_transcript_windows_cwd_worktree_and_zero_stdout(self) -> None:
        codex_id = "00000000-0000-7000-8000-000000000002"
        recall_ts = datetime(2026, 11, 30, 7, 10, tzinfo=timezone.utc)
        reply_ts = recall_ts + timedelta(minutes=8)
        # Deliberately flip drive-letter case and slash style on recall cwd vs worktree Stop cwd.
        recall_cwd = str(self.workspace).replace("\\", "/")
        if len(recall_cwd) >= 2 and recall_cwd[1] == ":":
            recall_cwd = (recall_cwd[0].lower() if recall_cwd[0].isupper() else recall_cwd[0].upper()) + recall_cwd[1:]
        _write_jsonl(
            self.kb_home / "recall-log.jsonl",
            [
                _mem_recall_row(
                    ts=recall_ts.isoformat(),
                    cwd=recall_cwd,
                    session_id=codex_id,  # raw unprefixed session_id
                    channel="codex",
                    source_host="codex",
                    injected=[self.entry_adopted_id],
                )
            ],
        )
        codex_rollout = (
            self.codex_home / "sessions" / "2026" / "11" / "30"
            / f"rollout-2026-11-30T07-10-00-{codex_id}.jsonl"
        )
        _write_jsonl(
            codex_rollout,
            [
                {"type": "world_state", "payload": {"type": "message", "role": "assistant", "content": "WORLD_STATE_DROP"}},
                {
                    "type": "response_item",
                    "timestamp": (recall_ts + timedelta(minutes=7)).isoformat(),
                    "payload": {"type": "message", "role": "assistant", "phase": "commentary", "content": "PRIVATE_COMMENTARY_DROP"},
                },
                {
                    "type": "response_item",
                    "timestamp": reply_ts.isoformat(),
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "phase": "final_answer",
                        "content": [
                            {"type": "reasoning", "text": "PRIVATE_REASONING_DROP"},
                            {"type": "output_text", "text": "已完成核验：发布前必须运行隔离测试并核对完整输出摘要。"},
                        ],
                    },
                },
            ],
        )
        payload = {"client": "codex", "session_id": f"codex:{codex_id}", "cwd": str(self.worktree), "hook_event_name": "Stop"}
        proc = subprocess.run(
            [sys.executable, "-B", str(ROOT / "hooks" / "stop.py")],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self.base_env,
            timeout=5,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "")

        adoptions = self._read_jsonl(self.kb_home / "mem-adoption-log.jsonl")
        self.assertEqual(len(adoptions), 1)
        self.assertEqual(adoptions[0]["verdict"], "adopted")
        self.assertEqual(adoptions[0]["adoption_verdict"], "adopted")
        self.assertEqual(adoptions[0]["source_host"], "codex")

        health = self._read_jsonl(self.kb_home / "mem-adoption-health.jsonl")
        self.assertTrue(any(h.get("status") == "classified" and h.get("source_host") == "codex" and h.get("adopted_count") == 1 for h in health))

        with closing(sqlite3.connect(self.db_path)) as conn:
            stored_text = "\n".join(row[0] for row in conn.execute("SELECT content FROM mem_entries").fetchall())
        for secret in ("WORLD_STATE_DROP", "PRIVATE_COMMENTARY_DROP", "PRIVATE_REASONING_DROP"):
            self.assertNotIn(secret, stored_text)

    def test_claude_stop_hook_subprocess_omitted_transcript_and_zero_stdout(self) -> None:
        claude_id = "claude-stop-sess-001"
        recall_ts = datetime(2026, 11, 30, 7, 20, tzinfo=timezone.utc)
        reply_ts = recall_ts + timedelta(minutes=5)
        _write_jsonl(
            self.kb_home / "recall-log.jsonl",
            [
                _mem_recall_row(
                    ts=recall_ts.isoformat(),
                    cwd=str(self.workspace),
                    session_id=claude_id,
                    channel="claude",
                    source_host="claude",
                    injected=[self.entry_ignored_id],
                )
            ],
        )
        claude_file = self.claude_dir / "projects" / "demo-project" / f"{claude_id}.jsonl"
        _write_jsonl(
            claude_file,
            [
                {
                    "timestamp": reply_ts.isoformat(),
                    "uuid": "msg-cl-1",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "已完成当前目录结构与配置文件检查，一切正常且未引用离线队列策略。"}],
                    },
                }
            ],
        )
        payload = {"client": "claude", "session_id": claude_id, "cwd": str(self.workspace), "hook_event_name": "Stop"}
        proc = subprocess.run(
            [sys.executable, "-B", str(ROOT / "hooks" / "stop.py")],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self.base_env,
            timeout=5,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "")
        adoptions = self._read_jsonl(self.kb_home / "mem-adoption-log.jsonl")
        self.assertEqual(len(adoptions), 1)
        self.assertEqual(adoptions[0]["verdict"], "ignored")
        self.assertEqual(adoptions[0]["adoption_verdict"], "not_adopted")
        self.assertEqual(adoptions[0]["source_host"], "claude")
        health = self._read_jsonl(self.kb_home / "mem-adoption-health.jsonl")
        self.assertTrue(any(h.get("status") == "classified" and h.get("source_host") == "claude" and h.get("not_adopted_count") == 1 for h in health))

    def test_latest_recall_out_of_order_prefers_unclassified_non_empty_and_honest_skip_reasons(self) -> None:
        base_ts = datetime(2026, 11, 30, 8, 0, tzinfo=timezone.utc)
        sid = "codex:ooo-sess-1"
        cwd = str(self.workspace)
        # Out-of-order: an older stale row (>30m ago) sits AFTER a valid in-window non-empty row,
        # and a trailing empty injected=[] row sits latest in the window.
        valid_row = _mem_recall_row(
            ts=(base_ts - timedelta(minutes=15)).isoformat(), cwd=cwd, session_id=sid, channel="codex", source_host="codex", injected=[self.entry_adopted_id]
        )
        stale_row = _mem_recall_row(
            ts=(base_ts - timedelta(minutes=45)).isoformat(), cwd=cwd, session_id=sid, channel="codex", source_host="codex", injected=[self.entry_ignored_id]
        )
        empty_row = _mem_recall_row(
            ts=(base_ts - timedelta(minutes=2)).isoformat(), cwd=cwd, session_id=sid, channel="codex", source_host="codex", injected=[]
        )
        _write_jsonl(self.kb_home / "recall-log.jsonl", [valid_row, stale_row, empty_row])

        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            # First evaluation prefers the unclassified non-empty injected=[101] row (not masked by stale_row or empty_row!).
            ev1 = MEM_CAPTURE.detect_adoptions(
                conn, home=self.kb_home, assistant_text="发布前必须运行隔离测试并核对完整输出摘要",
                assistant_ts=base_ts.isoformat(), session_id=sid, cwd=cwd, source_host="codex",
            )
            self.assertEqual(len(ev1), 1)
            self.assertEqual(ev1[0]["verdict"], "adopted")

            # Second evaluation: valid_row is already classified, so fallback hits empty_row -> empty_or_invalid_injected.
            ev2 = MEM_CAPTURE.detect_adoptions(
                conn, home=self.kb_home, assistant_text="第二轮回复",
                assistant_ts=(base_ts + timedelta(minutes=1)).isoformat(), session_id=sid, cwd=cwd, source_host="codex",
            )
            self.assertEqual(ev2, [])

            # Different session with zero recalls -> no_latest_recall with source_host.
            ev3 = MEM_CAPTURE.detect_adoptions(
                conn, home=self.kb_home, assistant_text="无召回会话回复",
                assistant_ts=base_ts.isoformat(), session_id="claude:no-recall-99", cwd=cwd, source_host="claude",
            )
            self.assertEqual(ev3, [])

        # Missing transcript -> no_transcript with source_host.
        MEM_CAPTURE.run({"client": "codex", "session_id": "codex:missing-tp-99", "cwd": cwd}, home=self.kb_home)
        health = self._read_jsonl(self.kb_home / "mem-adoption-health.jsonl")
        skips = {(h.get("skip_reason"), h.get("source_host")) for h in health if h.get("status") == "skipped"}
        self.assertIn(("empty_or_invalid_injected", "codex"), skips)
        self.assertIn(("no_latest_recall", "claude"), skips)
        self.assertIn(("no_transcript", "codex"), skips)

    def test_stop_hook_fail_soft_and_codex_stop_timeout_budget(self) -> None:
        # hooks/stop.py fails soft with stderr hint, zero stdout, rc=0 when mem_capture errors.
        fake_mod = mock.Mock()
        fake_mod.run.side_effect = RuntimeError("db unavailable")
        err_buf = io.StringIO()
        out_buf = io.StringIO()
        with mock.patch.dict(sys.modules, {"_sulde_stop_mem_capture": fake_mod}), \
             mock.patch.object(sys, "stderr", err_buf), \
             mock.patch.object(sys, "stdout", out_buf):
            STOP_HOOK._run_stop_mem_capture({"client": "codex", "session_id": "s1"})
        self.assertEqual(out_buf.getvalue(), "")
        self.assertIn("stop_mem_capture_unavailable", err_buf.getvalue())

        # Codex stop wrapper uses timeout=3 and zero stdout forwarding.
        codex_stop_text = CODEX_STOP_SCRIPT.read_text(encoding="utf-8")
        self.assertIn("timeout=3", codex_stop_text)

    def test_pre_invocation_trivial_noise_gate_and_bounded_recall_budget_marker(self) -> None:
        with mock.patch.object(AGY_ADAPTER.kb_recall, "collect") as kb_col, \
             mock.patch.object(AGY_ADAPTER.mem_recall, "collect") as mem_col:
            for idx, trivial in enumerate(("继续", "好的", "/compact", "lgtm", "ok")):
                AGY_ADAPTER.handle_event(
                    "PreInvocation",
                    {
                        "conversationId": f"conv-triv-{idx}",
                        "workspacePath": str(self.workspace),
                        "initialNumSteps": 0,
                        "lastUserInput": trivial,
                    },
                    home=self.kb_home,
                )
            kb_col.assert_not_called()
            mem_col.assert_not_called()

        huge_kb = ["[sulde-kb] " + ("K" * 1800)]
        huge_mem = ["[sulde-mem] " + ("M" * 1800)]
        packed = AGY_DEDUP.pack_pre_invocation_recall(huge_kb + huge_mem)
        self.assertEqual(len(packed), 1)
        self.assertLessEqual(len(packed[0]), AGY_DEDUP.DEFAULT_PRE_INVOCATION_RECALL_MAX_CHARS)
        self.assertIn("[sulde-truncated:", packed[0])

        with mock.patch.object(AGY_ADAPTER.kb_recall, "collect", return_value=huge_kb), \
             mock.patch.object(AGY_ADAPTER.mem_recall, "collect", return_value=huge_mem):
            resp = AGY_ADAPTER.handle_event(
                "PreInvocation",
                {
                    "conversationId": "conv-budget-v0107",
                    "workspacePath": str(self.workspace),
                    "initialNumSteps": 0,
                    "lastUserInput": "查看 sqlite 锁竞争与采纳率观测日志",
                },
                home=self.kb_home,
            )
        self.assertFalse(_collect_keys(resp) & FORBIDDEN_VETO_KEYS)
        injected = _injected_text(resp)
        self.assertIn("[sulde-truncated:", injected)
        self.assertLessEqual(len(injected), AGY_ADAPTER.MAX_PRE_INVOCATION_CHARS)

    def test_short_assistant_reply_evaluates_adoption_without_polluting_mem_entries(self) -> None:
        with closing(MEMORY.connect(self.db_path)) as conn:
            answer_entry_id = MEMORY.add_entry(
                conn, project="repo", session_id="agy:seed", source_host="agy", role="assistant",
                content="青铜门压缩验证的答案是 42。", ts="2026-11-30T06:02:00+00:00",
            )
            conn.commit()
        assert answer_entry_id is not None
        recall_ts = datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc)
        reply_ts, codex_id = recall_ts + timedelta(minutes=2), "short-reply-codex-001"
        _write_jsonl(self.kb_home / "recall-log.jsonl", [
            _mem_recall_row(ts=recall_ts.isoformat(), cwd=str(self.workspace), session_id=f"codex:{codex_id}", channel="codex", source_host="codex", injected=[answer_entry_id])
        ])
        rollout = self.codex_home / "sessions" / "2026" / "11" / "30" / f"rollout-2026-11-30T09-00-00-{codex_id}.jsonl"
        short_reply = "答案是 42，已确认。"
        self.assertLess(len(short_reply), 20)
        _write_jsonl(rollout, [
            {"type": "response_item", "timestamp": reply_ts.isoformat(), "payload": {"type": "message", "role": "assistant", "content": short_reply}},
            {"type": "response_item", "timestamp": (reply_ts + timedelta(seconds=5)).isoformat(), "payload": {"type": "message", "role": "assistant", "content": "[Image #1]"}},
        ])
        with closing(sqlite3.connect(self.db_path)) as conn:
            before_count = conn.execute("SELECT COUNT(*) FROM mem_entries").fetchone()[0]
        self.assertEqual(MEM_CAPTURE.run({"client": "codex", "session_id": f"codex:{codex_id}", "cwd": str(self.workspace)}, home=self.kb_home), 0)
        with closing(sqlite3.connect(self.db_path)) as conn:
            after_count = conn.execute("SELECT COUNT(*) FROM mem_entries").fetchone()[0]
            stored = [r[0] for r in conn.execute("SELECT content FROM mem_entries").fetchall()]
        self.assertEqual(after_count, before_count)
        self.assertNotIn(short_reply, stored)
        adoptions = self._read_jsonl(self.kb_home / "mem-adoption-log.jsonl")
        self.assertEqual(len(adoptions), 1)
        self.assertEqual((adoptions[0]["entry_id"], adoptions[0]["verdict"], adoptions[0]["matched_by"], adoptions[0]["source_host"]), (answer_entry_id, "adopted", "answer_token", "codex"))

    def test_full_loaded_pre_invocation_stays_within_1480_chars_with_truncation_marker(self) -> None:
        (self.workspace / ".sulde-config.yaml").write_text("enabled: true\nenforcement_level: balanced\n", encoding="utf-8")
        src = self.workspace / "src"
        src.mkdir(parents=True, exist_ok=True)
        (src / "shared.py").write_text("def normalize_quota(x):\n    return x\n", encoding="utf-8")
        (src / "quota.py").write_text("from shared import normalize_quota\ndef run(x):\n    return normalize_quota(x)\n", encoding="utf-8")
        full_prompt = "修复 src/quota.py 的 normalize_quota 多副本滚动发版共享 SQLite 锁死回归，解决 policy-hub /v1/watch 契约漂移与 except Exception 静默吞错 0 告警导致重复扣款 bug。"
        big_kb = ["[sulde-kb] " + ("SQLite locking playbook detail " * 30)]
        big_mem = ["[sulde-mem] " + ("Prior memory observation detail " * 30)]
        with mock.patch.object(AGY_ADAPTER.kb_recall, "collect", return_value=big_kb), \
             mock.patch.object(AGY_ADAPTER.mem_recall, "collect", return_value=big_mem):
            resp = AGY_ADAPTER.handle_event(
                "PreInvocation",
                {"conversationId": "conv-fullload-1480", "workspacePath": str(self.workspace), "initialNumSteps": 0, "lastUserInput": full_prompt},
                home=self.kb_home,
            )
        self.assertFalse(_collect_keys(resp) & FORBIDDEN_VETO_KEYS)
        text = _injected_text(resp)
        self.assertLessEqual(len(text), 1480)
        self.assertIn("[Sulde advisory-v1]", text)
        self.assertIn("[sulde-truncated:", text)
        with mock.patch.object(AGY_ADAPTER.kb_recall, "collect", return_value=[]), \
             mock.patch.object(AGY_ADAPTER.mem_recall, "collect", return_value=[]):
            risk_resp = AGY_ADAPTER.handle_event(
                "PreInvocation",
                {"conversationId": "conv-fullload-risk", "workspacePath": str(self.workspace), "initialNumSteps": 0, "lastUserInput": full_prompt, "toolCall": {"name": "run_command", "args": {"CommandLine": "rm -rf /tmp/old"}, "id": "rc-risk"}},
                home=self.kb_home,
            )
        self.assertIn("[Sulde 风险提示", _injected_text(risk_resp))
        self.assertLessEqual(len(_injected_text(risk_resp)), AGY_ADAPTER.MAX_DELIVERY_CHARS)


if __name__ == "__main__":
    unittest.main()
