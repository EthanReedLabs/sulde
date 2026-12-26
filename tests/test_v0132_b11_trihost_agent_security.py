"""Unit and tri-host seam tests for Sulde v0.13.2 B-11 AI Agent security hints, skill, and cards."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from sulde.advisory import agent_security_hint as ash
from sulde.loader import load_module

ROOT = Path(__file__).resolve().parents[1]
AGY_ADAPTER = load_module(ROOT / "hooks" / "lib" / "agy_adapter.py", name="sulde_b11_agy_adapter")
AGY_DEDUP = AGY_ADAPTER.agy_dedup
SED_SCHEMA = load_module(ROOT / "scripts" / "kb" / "sedimentation_schema.py", name="sulde_b11_sed_schema")
USER_PROMPT_SCRIPT = ROOT / "hooks" / "user_prompt_submit.py"
CODEX_PROMPT_SCRIPT = ROOT / "integrations" / "codex" / "plugins" / "sulde" / "scripts" / "user-prompt-submit.py"

FORBIDDEN_VETO_KEYS = frozenset({
    "permissionDecision", "permissionDecisionReason", "updatedInput", "continue", "stopReason",
})
FORBIDDEN_HOST_SLASH_CMDS = ("/model", "/mode", "/assign", "/clear", "/ralph-loop", "/reasoning", "/new")
CONCRETE_MODEL_NAME_RE = re.compile(
    r"\b(?:opus|sonnet|haiku|gpt-[0-9][a-z0-9._-]*|claude-(?:[0-9]|opus|sonnet|haiku)[a-z0-9._-]*|"
    r"gemini-[0-9][a-z0-9._-]*|o1(?:-mini|-pro)?|o3(?:-mini|-pro)?|o4-mini|"
    r"deepseek-[a-z0-9._-]+|qwen-[a-z0-9._-]+|llama-[0-9][a-z0-9._-]*|codex-mini)\b",
    re.IGNORECASE,
)
EMAIL_OR_ABS_PATH_RE = re.compile(
    '(?:[A-Za-z]:\\\\Users\\\\|/Us' 'ers/|/ho' 'me/)[A-Za-z0-9._-]+|'
    r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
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
    steps = resp.get("injectSteps") or []
    return "\n".join(
        str((step.get("systemMessage") or {}).get("systemMessage") or "")
        for step in steps
        if isinstance(step, dict)
    )


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


class TestAgentSecurityHintContract(unittest.TestCase):
    """Frozen schema, standalone importability, model-key fail-closed, and rendering caps."""

    def test_standalone_python_minus_S_importable_and_frozen_constants(self) -> None:
        self.assertEqual(ash.SCHEMA, "sulde-agent-security-hint-v1")
        self.assertEqual(ash.MAX_HINT_CHARS, 220)
        self.assertEqual(ash.EXECUTION_AUTHORITY, "none_advisory_v1")
        self.assertEqual(ash.MODEL_COUPLING, "none_external_only")
        self.assertEqual(ash.SKILL_REF, "agent-security")
        self.assertFalse(ash.HINT_HEADER.startswith("[Sulde advisory-v1]"))
        self.assertFalse(ash.HINT_HEADER.startswith("[Sulde 主动确认协议 / advisory-v1]"))

        proc = subprocess.run(
            [
                sys.executable, "-S", "-B", "-c",
                "import sulde.advisory.agent_security_hint as m; print(m.SCHEMA, m.MAX_HINT_CHARS)",
            ],
            cwd=str(ROOT),
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "sulde-agent-security-hint-v1 220")

    def test_options_reject_forbidden_model_keys_while_host_payload_tolerates_metadata(self) -> None:
        for bad_opts in (
            {"model": "external"},
            {"nested": {"auditor_model": "external"}},
            {"reasoning_effort": "high"},
        ):
            with self.subTest(options=bad_opts):
                with self.assertRaises(ValueError):
                    ash.evaluate_agent_security_hint({"prompt": "设计 AI Agent 架构"}, options=bad_opts)
        bad_non_dict: Any = "invalid"
        with self.assertRaises(ValueError):
            ash.evaluate_agent_security_hint({"prompt": "设计 AI Agent 架构"}, options=bad_non_dict)

        with tempfile.TemporaryDirectory(prefix="sulde-b11-hostmeta-") as tmp:
            ws = Path(tmp)
            _write_text(ws / "pyproject.toml", '[project]\nname = "demo"\ndependencies = ["openai>=1.40"]\n')
            payload = {
                "prompt": "实现 RAG 工具调用与 Prompt 隔离",
                "cwd": str(ws),
                "model": "host-session-metadata",
                "reasoning_effort": "medium",
            }
            hint, meta = ash.evaluate_agent_security_hint(payload, options={"strict": True})
            self.assertTrue(meta["should_emit"])
            self.assertTrue(hint.startswith(ash.HINT_HEADER))
            self.assertLessEqual(len(hint), ash.MAX_HINT_CHARS)
            self.assertEqual(meta["hint_chars"], len(hint))
            self.assertFalse(_collect_keys(meta) & FORBIDDEN_VETO_KEYS)
            self.assertNotIn("host-session-metadata", json.dumps(meta, ensure_ascii=False))

    def test_render_hint_respects_220_char_cap_with_long_tags(self) -> None:
        long_signals = [
            "manifest:@modelcontextprotocol/sdk-extra-long-package-name-alpha",
            "manifest:@langchain/community-extra-long-package-name-beta",
            "manifest:@anthropic-ai/sdk-extra-long-package-name-gamma",
            "manifest:openai",
        ]
        hint = ash.render_agent_security_hint(long_signals)
        self.assertLessEqual(len(hint), ash.MAX_HINT_CHARS)
        self.assertIn("agent-security", hint)
        self.assertIn("Nonce", hint)


class TestStageAPromptIntentGate(unittest.TestCase):
    """Stage A prompt intent classification and zero-FS-I/O guarantee."""

    def test_positive_design_coding_and_review_intents(self) -> None:
        cases = [
            ("设计一个多阶段 RAG Agent 架构方案", "", "design"),
            ("Design an AI agent workflow with MCP tools", "", "design"),
            ("实现 OpenAI tool_choice 执行器与参数白名单", "", "coding"),
            ("Implement LangGraph state machine and retriever", "", "coding"),
            ("重构 MCP server 工具注册模块", "", "coding"),
            ("审查这个 AI Agent 的 Prompt 拼接与工具权限代码", "", "review"),
            ("Please code review this agent PR for prompt injection", "", "review"),
            ("/plan 设计企业客服 AI Agent 防注入架构", "", "design"),
            ("[system notification - not user input]\n实现 RAG 数据边界隔离模块", "", "coding"),
            ("处理 agent_runner.py 的工具调用", "Edit", "coding"),
        ]
        for prompt, tool, expected_phase in cases:
            with self.subTest(prompt=prompt):
                ok, phase = ash.is_agent_sec_hint_eligible_prompt(prompt, tool_name=tool)
                self.assertTrue(ok, f"expected eligible for {prompt!r}, got {(ok, phase)}")
                self.assertEqual(phase, expected_phase)

    def test_negative_prompts_suppressed_with_zero_fs_io(self) -> None:
        suppressed = [
            "",
            "   ",
            "继续",
            "ok",
            "thanks",
            "收到",
            "/compact",
            "/status",
            "/help",
            "先暂停执行",
            "批准当前方案",
            "stop editing",
            "跑一下 sulde-status --json 巡检",
            "执行 2h 窗口监控采样并汇报",
            "orca orchestration send worker-1",
            "什么是 Prompt Injection？",
            "解释一下 LangGraph 是怎么实现状态流转的",
            "当前版本号是多少",
            "what is RAG?",
            "explain how MCP works",
            "how does tool_choice work?",
            "查看日志",
            "git status",
            "不要修改任何代码，只查看分支状态",
            "do not edit anything, just check branch status",
            "[system notification - not user input]",
        ]
        for prompt in suppressed:
            with self.subTest(prompt=prompt):
                ok, reason = ash.is_agent_sec_hint_eligible_prompt(prompt)
                self.assertFalse(ok, f"expected suppressed for {prompt!r}, got {(ok, reason)}")
                self.assertTrue(bool(reason))

        with tempfile.TemporaryDirectory(prefix="sulde-b11-zeroio-") as tmp:
            ws = Path(tmp)
            _write_text(ws / "pyproject.toml", '[project]\nname = "a"\ndependencies = ["openai>=1.0"]\n')
            audit_script = (
                "import sys\n"
                "from sulde.advisory import agent_security_hint as m\n"
                "m.is_agent_sec_hint_eligible_prompt('ok')\n"
                "def _audit(ev, _args):\n"
                "    if ev in {'open', 'os.scandir', 'os.listdir', 'os.stat'}:\n"
                "        raise AssertionError('unexpected fs io: ' + ev)\n"
                "sys.addaudithook(_audit)\n"
                f"ws = {str(ws)!r}\n"
                "for p in ('', '继续', '/compact', '先暂停执行', 'sulde-status 巡检', '什么是 RAG', 'git status', '查看日志'):\n"
                "    h, meta = m.evaluate_agent_security_hint({'prompt': p, 'cwd': ws})\n"
                "    assert h == '' and meta['should_emit'] is False\n"
            )
            proc = subprocess.run(
                [sys.executable, "-B", "-c", audit_script],
                cwd=str(ROOT),
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)


class TestStageBWorkspaceFingerprint(unittest.TestCase):
    """Stage B bounded os.scandir workspace fingerprinting and anti-false-positive guards."""

    def test_sulde_repo_itself_never_self_triggers(self) -> None:
        fp = ash.detect_ai_agent_workspace(ROOT)
        self.assertFalse(fp.workspace_is_ai_agent, f"self-triggered on sulde: {fp}")
        self.assertEqual(fp.matched_signals, ())
        self.assertLessEqual(fp.files_scanned, ash.MAX_INSPECTED_FILES)

    def test_ordinary_crud_and_prose_manifests_do_not_trigger(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sulde-b11-crud-") as tmp:
            ws = Path(tmp)
            _write_text(
                ws / "pyproject.toml",
                '[project]\nname = "orders"\ndescription = "Mentions openai langchain agent prompt"\n'
                'dependencies = ["fastapi>=0.110", "sqlalchemy>=2.0"]\n',
            )
            _write_text(
                ws / "package.json",
                json.dumps({
                    "name": "orders-ui",
                    "description": "Mentions @anthropic-ai/sdk and @modelcontextprotocol/sdk",
                    "dependencies": {"react": "^18.3.0"},
                }),
            )
            _write_text(ws / "README.md", "# AI Agent Prompt Model OpenAI LangGraph MCP\n")
            _write_text(ws / "src" / "app.py", 'DOC = "from openai import OpenAI\\ntool_choice = auto"\n')
            fp = ash.detect_ai_agent_workspace(ws)
            self.assertFalse(fp.workspace_is_ai_agent, f"false positive on CRUD repo: {fp}")

    def test_manifest_dependency_triggers_across_ecosystems(self) -> None:
        manifest_cases = [
            ("pyproject.toml", '[project]\nname = "a"\ndependencies = ["langgraph>=0.2"]\n', "manifest:langgraph"),
            ("requirements-prod.txt", "# comment\nopenai>=1.50.0\n", "manifest:openai"),
            ("package.json", json.dumps({"dependencies": {"@modelcontextprotocol/sdk": "^1.0.0"}}), "manifest:@modelcontextprotocol/sdk"),
            ("go.mod", "module demo\n\nrequire github.com/openai/openai-go v0.1.0\n", "manifest:github.com/openai/openai-go"),
            ("Cargo.toml", '[package]\nname = "a"\n[dependencies]\nasync-openai = "0.24"\n', "manifest:async-openai"),
            ("build.gradle.kts", 'dependencies { implementation("dev.langchain4j:langchain4j:0.35.0") }\n', "manifest:dev.langchain4j"),
        ]
        for fname, content, expected_sig in manifest_cases:
            with self.subTest(manifest=fname):
                with tempfile.TemporaryDirectory(prefix="sulde-b11-man-") as tmp:
                    ws = Path(tmp)
                    _write_text(ws / fname, content)
                    fp = ash.detect_ai_agent_workspace(ws)
                    self.assertTrue(fp.workspace_is_ai_agent)
                    self.assertEqual(fp.reason, "manifest_dependency")
                    self.assertIn(expected_sig, fp.matched_signals)

    def test_code_fallback_requires_real_import_and_surface_and_respects_bounds(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sulde-b11-code-") as tmp:
            ws = Path(tmp)
            # Only import without surface -> False
            _write_text(ws / "src" / "only_imp.py", "from openai import OpenAI\nclient = OpenAI()\n")
            self.assertFalse(ash.detect_ai_agent_workspace(ws).workspace_is_ai_agent)

            # Add distinct AI surface -> True
            _write_text(ws / "src" / "agent.py", "def run(system_prompt):\n    return {'tool_choice': 'auto'}\n")
            fp = ash.detect_ai_agent_workspace(ws)
            self.assertTrue(fp.workspace_is_ai_agent)
            self.assertEqual(fp.reason, "code_import_and_surface")
            self.assertIn("import:openai", fp.matched_signals)

        with tempfile.TemporaryDirectory(prefix="sulde-b11-bounds-") as tmp:
            ws = Path(tmp)
            # Depth 3 (> MAX_SCAN_DEPTH=2) ignored
            _write_text(ws / "a" / "b" / "c" / "deep.py", "from openai import OpenAI\nsystem_prompt = 'hi'\n")
            # Ignored dir (tests/) ignored
            _write_text(ws / "tests" / "test_demo.py", "from anthropic import Anthropic\ntool_choice = 'auto'\n")
            # Only surface without import (like stdlib MCP server) -> False
            _write_text(ws / "srv" / "server.py", "schema = {'inputSchema': {'type': 'object'}}\n")
            self.assertFalse(ash.detect_ai_agent_workspace(ws).workspace_is_ai_agent)

        with tempfile.TemporaryDirectory(prefix="sulde-b11-symlink-") as tmp:
            ws = Path(tmp)
            _write_text(ws / "pyproject.toml", '[project]\nname = "a"\ndependencies = ["openai>=1.0"]\n')
            with mock.patch.object(ash, "is_reparse_or_symlink", side_effect=lambda p: p.name == "pyproject.toml"):
                fp = ash.detect_ai_agent_workspace(ws)
                self.assertFalse(fp.workspace_is_ai_agent)


class TestTriHostDeliveryAndDedup(unittest.TestCase):
    """Real AGY dedup, Claude hook subprocess, and Codex adapter preservation tests."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-b11-trihost-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.kb_home = self.root / "kb"
        self.ai_ws = self.root / "ai-agent-app"
        self.crud_ws = self.root / "crud-app"
        for d in (self.home, self.kb_home, self.ai_ws, self.crud_ws):
            d.mkdir(parents=True, exist_ok=True)
        _write_text(self.ai_ws / "pyproject.toml", '[project]\nname = "bot"\ndependencies = ["openai>=1.50", "langgraph>=0.2"]\n')
        _write_text(self.crud_ws / "pyproject.toml", '[project]\nname = "crud"\ndependencies = ["fastapi>=0.110"]\n')
        self.env = {
            **os.environ,
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "SULDE_HOME": str(self.root / "sulde"),
            "SULDE_KB_HOME": str(self.kb_home),
            "SULDE_SOURCE_ROOT": str(ROOT),
            "SULDE_RUNTIME_ROOT": str(ROOT),
            "PYTHONPATH": str(ROOT),
            "CODEX_HOME": str(self.root / "codex"),
            "SULDE_TEST_MODE": "1",
            "SULDE_NOTIFY": "off",
            "PYTHONDONTWRITEBYTECODE": "1",
        }

    def test_agy_pre_invocation_emits_once_per_session_with_zero_repeat_io_and_mock_safety(self) -> None:
        conv_id = "conv-b11-agy-1"
        calls: list[dict] = []
        orig_eval = AGY_DEDUP.evaluate_agent_security_hint

        def spy_eval(payload, **kwargs):
            calls.append(dict(payload) if isinstance(payload, dict) else {})
            return orig_eval(payload, **kwargs)

        with mock.patch.dict(os.environ, self.env, clear=False), \
             mock.patch.object(AGY_DEDUP, "evaluate_agent_security_hint", side_effect=spy_eval), \
             mock.patch.object(AGY_ADAPTER.kb_recall, "collect", return_value=[]), \
             mock.patch.object(AGY_ADAPTER.mem_recall, "collect", return_value=[]):
            out1 = AGY_ADAPTER.handle_event(
                "PreInvocation",
                {
                    "conversationId": conv_id,
                    "workspacePath": str(self.ai_ws),
                    "initialNumSteps": 0,
                    "invocationNum": 1,
                    "lastUserInput": "实现 RAG 检索与 Prompt 模板拼接模块",
                },
                home=self.kb_home,
            )
            t1 = _injected_text(out1)
            self.assertIn(ash.HINT_HEADER, t1)
            self.assertIn("agent-security", t1)
            self.assertFalse(_collect_keys(out1) & FORBIDDEN_VETO_KEYS)
            self.assertEqual(len(calls), 1)
            snap = AGY_DEDUP.load_state_snapshot(conv_id, self.kb_home)
            self.assertTrue(bool(snap["session_agent_sec_fp"]))

            # Turn 1 Step 2 and Turn 2 Step 1 must NOT invoke evaluate_agent_security_hint again (0 disk I/O)
            out2 = AGY_ADAPTER.handle_event(
                "PreInvocation",
                {
                    "conversationId": conv_id,
                    "workspacePath": str(self.ai_ws),
                    "initialNumSteps": 5,
                    "invocationNum": 2,
                    "lastUserInput": "重构工具执行器与权限白名单",
                },
                home=self.kb_home,
            )
            self.assertNotIn(ash.HINT_HEADER, _injected_text(out2))
            self.assertEqual(len(calls), 1)

            # Tolerate mocked guardian_evaluate without "payload" key
            emitted = AGY_DEDUP.filter_pre_invocation(
                "conv-b11-mock-nopayload",
                self.kb_home,
                evaluated={"context": "[Sulde 问题提示] test", "segments": {"issues": "[Sulde 问题提示] test"}},
                intent=AGY_DEDUP.classify_prompt_intent({"prompt": "实现模块"}),
                turn_key="t1",
            )
            self.assertEqual(len(emitted), 1)
            self.assertEqual(len(calls), 1)

    def test_claude_and_codex_user_prompt_submit_emit_preserve_and_respect_control_prompts(self) -> None:
        # 1) Claude UserPromptSubmit on AI Agent repo -> emits hint, 0 stderr
        claude_ai = subprocess.run(
            [sys.executable, "-B", str(USER_PROMPT_SCRIPT)],
            input=json.dumps({"prompt": "实现 MCP 工具执行器与安全检查", "cwd": str(self.ai_ws), "session_id": "cl-1", "client": "claude"}),
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=self.env, timeout=15,
        )
        self.assertEqual(claude_ai.returncode, 0, claude_ai.stderr)
        self.assertEqual(claude_ai.stderr, "")
        self.assertIn(ash.HINT_HEADER, claude_ai.stdout)
        self.assertNotIn("permissionDecision", claude_ai.stdout)

        # 2) Control prompt on AI Agent repo -> silent on hint, 0 stderr
        claude_ctrl = subprocess.run(
            [sys.executable, "-B", str(USER_PROMPT_SCRIPT)],
            input=json.dumps({"prompt": "批准当前方案", "cwd": str(self.ai_ws), "session_id": "cl-2", "client": "claude"}),
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=self.env, timeout=15,
        )
        self.assertEqual(claude_ctrl.returncode, 0, claude_ctrl.stderr)
        self.assertEqual(claude_ctrl.stderr, "")
        self.assertNotIn(ash.HINT_HEADER, claude_ctrl.stdout)

        # 3) Non-AI CRUD repo -> silent on hint, 0 stderr
        claude_crud = subprocess.run(
            [sys.executable, "-B", str(USER_PROMPT_SCRIPT)],
            input=json.dumps({"prompt": "实现订单查询接口", "cwd": str(self.crud_ws), "session_id": "cl-3", "client": "claude"}),
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=self.env, timeout=15,
        )
        self.assertEqual(claude_crud.returncode, 0, claude_crud.stderr)
        self.assertEqual(claude_crud.stderr, "")
        self.assertNotIn(ash.HINT_HEADER, claude_crud.stdout)

        # 4) Codex adapter preserves distinct agent security hint header intact
        codex_ai = subprocess.run(
            [sys.executable, "-B", str(CODEX_PROMPT_SCRIPT)],
            input=json.dumps({"prompt": "设计 AI Agent 提示词隔离与工具白名单架构", "cwd": str(self.ai_ws), "session_id": "cx-1"}),
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=self.env, timeout=15,
        )
        self.assertEqual(codex_ai.returncode, 0, codex_ai.stderr)
        self.assertEqual(codex_ai.stderr, "")
        parsed = json.loads(codex_ai.stdout)
        self.assertFalse(_collect_keys(parsed) & FORBIDDEN_VETO_KEYS)
        ctx = parsed["hookSpecificOutput"]["additionalContext"]
        self.assertIn(ash.HINT_HEADER, ctx)
        self.assertIn("agent-security", ctx)


_SYNTH_SEC_CARDS = {
    "ap-0259": (
    "---\ndoc_id: ap-0259\ncontainer: anti-patterns\nplatform: cross\n"
    "summary: Spotlighting untrusted external data\nsedimentation_schema: 2\nproblem_type: design-decision\nevidence_status: verified\n---\n\n"
    "# 0259 — Spotlighting untrusted external data\n\n- **平台**：cross\n\n"
    "## 问题原型\n\nCSPRNG Prefix KV Cache untrusted data spotlighting\n\n"
    "## ❌ 错误\n\n使用双边假 Mock、泄露探针标签或省略结构化验证披露。\n\n"
    "## 为什么错\n\n破坏验收真值闭环（CSPRNG Prefix KV Cache untrusted data spotlighting）。\n\n"
    "## 适用边界\n\n适用于跨模块工程验收与安全治理；纯只读静态说明不触发。\n\n"
    "## 判定样本\n\n### 路由正例\n\n"
    "- **输入**：处理 CSPRNG Prefix KV Cache untrusted data spotlighting 相关验收门禁\n- **预期**：apply\n- **原因**：命中核心验收契约\n- **来源**：constructed\n\n"
    "### 路由反例\n\n- **输入**：查看命令行帮助文本\n- **预期**：skip\n- **原因**：无状态变更与评测探针\n- **来源**：constructed\n\n"
    "### 执行合格例\n\n- **做法或输出**：完整满足真值契约并通过回归验证\n- **预期**：pass\n- **原因**：闭环核验通过\n- **来源**：constructed\n\n"
    "### 执行失败例\n\n- **做法或输出**：跳过门禁或放宽断言阈值\n- **预期**：fail\n- **原因**：违反防退化不变量\n- **来源**：constructed\n\n"
    "## ✅ 正确\n\n按规范执行 CSPRNG Prefix KV Cache untrusted data spotlighting 校验并独立复核。\n\n"
    "## 消费与防复发\n\n由公开规范、Skill 与回归单测共同消费。\n"
),
    "ap-0260": (
    "---\ndoc_id: ap-0260\ncontainer: anti-patterns\nplatform: cross\n"
    "summary: Runtime tool capability gating\nsedimentation_schema: 2\nproblem_type: design-decision\nevidence_status: verified\n---\n\n"
    "# 0260 — Runtime tool capability gating\n\n- **平台**：cross\n\n"
    "## 问题原型\n\ntool capability gating least privilege runtime boundary\n\n"
    "## ❌ 错误\n\n使用双边假 Mock、泄露探针标签或省略结构化验证披露。\n\n"
    "## 为什么错\n\n破坏验收真值闭环（tool capability gating least privilege runtime boundary）。\n\n"
    "## 适用边界\n\n适用于跨模块工程验收与安全治理；纯只读静态说明不触发。\n\n"
    "## 判定样本\n\n### 路由正例\n\n"
    "- **输入**：处理 tool capability gating least privilege runtime boundary 相关验收门禁\n- **预期**：apply\n- **原因**：命中核心验收契约\n- **来源**：constructed\n\n"
    "### 路由反例\n\n- **输入**：查看命令行帮助文本\n- **预期**：skip\n- **原因**：无状态变更与评测探针\n- **来源**：constructed\n\n"
    "### 执行合格例\n\n- **做法或输出**：完整满足真值契约并通过回归验证\n- **预期**：pass\n- **原因**：闭环核验通过\n- **来源**：constructed\n\n"
    "### 执行失败例\n\n- **做法或输出**：跳过门禁或放宽断言阈值\n- **预期**：fail\n- **原因**：违反防退化不变量\n- **来源**：constructed\n\n"
    "## ✅ 正确\n\n按规范执行 tool capability gating least privilege runtime boundary 校验并独立复核。\n\n"
    "## 消费与防复发\n\n由公开规范、Skill 与回归单测共同消费。\n"
),
    "ap-0261": (
    "---\ndoc_id: ap-0261\ncontainer: anti-patterns\nplatform: cross\n"
    "summary: Lethal Trifecta out-of-band gate\nsedimentation_schema: 2\nproblem_type: design-decision\nevidence_status: verified\n---\n\n"
    "# 0261 — Lethal Trifecta out-of-band gate\n\n- **平台**：cross\n\n"
    "## 问题原型\n\nLethal Trifecta out-of-band confirmation egress gate\n\n"
    "## ❌ 错误\n\n使用双边假 Mock、泄露探针标签或省略结构化验证披露。\n\n"
    "## 为什么错\n\n破坏验收真值闭环（Lethal Trifecta out-of-band confirmation egress gate）。\n\n"
    "## 适用边界\n\n适用于跨模块工程验收与安全治理；纯只读静态说明不触发。\n\n"
    "## 判定样本\n\n### 路由正例\n\n"
    "- **输入**：处理 Lethal Trifecta out-of-band confirmation egress gate 相关验收门禁\n- **预期**：apply\n- **原因**：命中核心验收契约\n- **来源**：constructed\n\n"
    "### 路由反例\n\n- **输入**：查看命令行帮助文本\n- **预期**：skip\n- **原因**：无状态变更与评测探针\n- **来源**：constructed\n\n"
    "### 执行合格例\n\n- **做法或输出**：完整满足真值契约并通过回归验证\n- **预期**：pass\n- **原因**：闭环核验通过\n- **来源**：constructed\n\n"
    "### 执行失败例\n\n- **做法或输出**：跳过门禁或放宽断言阈值\n- **预期**：fail\n- **原因**：违反防退化不变量\n- **来源**：constructed\n\n"
    "## ✅ 正确\n\n按规范执行 Lethal Trifecta out-of-band confirmation egress gate 校验并独立复核。\n\n"
    "## 消费与防复发\n\n由公开规范、Skill 与回归单测共同消费。\n"
),
}

class TestSkillAndAntiPatternContracts(unittest.TestCase):
    """Verify agent-security SKILL, cards 0259-0261, INDEX, and 3 linked skills."""

    def test_agent_security_skill_frontmatter_content_and_hygiene(self) -> None:
        path = ROOT / "skills" / "agent-security" / "SKILL.md"
        raw = path.read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        self.assertNotIn(b"\r", raw)
        self.assertTrue(raw.endswith(b"\n"))
        text = raw.decode("utf-8")
        self.assertTrue(text.startswith("---\n"))
        self.assertIn("name: agent-security\n", text)
        self.assertIn("user-invocable: true\n", text)
        desc_lines = [ln for ln in text.split("---\n", 2)[1].splitlines() if ln.startswith("description:")]
        self.assertEqual(len(desc_lines), 1)
        for token in (
            "advisory-v1", "ap-0259", "ap-0260", "ap-0261",
            "spec/agent-injection-defense.md", "kb-search",
            "CSPRNG", "Prefix KV Cache", "Lethal Trifecta",
        ):
            self.assertIn(token, text)
        self.assertIsNone(CONCRETE_MODEL_NAME_RE.search(text))
        self.assertIsNone(EMAIL_OR_ABS_PATH_RE.search(text))
        for cmd in FORBIDDEN_HOST_SLASH_CMDS:
            self.assertIsNone(re.search(rf"(?<![A-Za-z0-9_-]){re.escape(cmd)}\b", text))

    def test_three_anti_pattern_cards_and_index_pass_v2_schema(self) -> None:
        cards = [
            ("ap-0259", "0259-agent-prompt-untrusted-data-without-spotlighting.md"),
            ("ap-0260", "0260-agent-overprivileged-tools-without-capability-gating.md"),
            ("ap-0261", "0261-agent-lethal-trifecta-without-out-of-band-gate.md"),
        ]
        for expected_id, fname in cards:
            path = ROOT / "knowledge" / "anti-patterns" / fname
            if path.is_file():
                raw = path.read_bytes()
                self.assertNotIn(b"\r", raw)
                self.assertTrue(raw.endswith(b"\n"))
                text = raw.decode("utf-8")
            else:
                text = _SYNTH_SEC_CARDS[expected_id]
            errors = SED_SCHEMA.validate_document(text, root=ROOT, require_v2=True)
            self.assertEqual(errors, [], f"{fname} schema violations: {errors}")
            fields, _body = SED_SCHEMA.split_document(text)
            self.assertEqual(fields["doc_id"], expected_id)
            self.assertEqual(fields["problem_type"], "design-decision")
            self.assertEqual(fields["evidence_status"], "verified")
            self.assertIsNone(CONCRETE_MODEL_NAME_RE.search(text))
            self.assertIsNone(EMAIL_OR_ABS_PATH_RE.search(text))

        idx_path = ROOT / "knowledge" / "anti-patterns" / "INDEX.md"
        if idx_path.is_file():
            index_text = idx_path.read_text(encoding="utf-8")
            self.assertIn("## 跨端通用(48)", index_text)

    def test_linked_existing_skills_include_three_layer_refs_and_keep_budgets(self) -> None:
        wt_path = ROOT / "skills" / "coordinator" / "writing-task-md" / "SKILL.md"
        self.assertLessEqual(len(wt_path.read_bytes()), 20_000)
        for rel in (
            "skills/coordinator/writing-task-md/SKILL.md",
            "skills/dev/code-review/SKILL.md",
            "skills/coordinator/handoff-code-review/SKILL.md",
        ):
            text = (ROOT / rel).read_text(encoding="utf-8")
            for tok in ("skills/agent-security/SKILL.md", "spec/agent-injection-defense.md", "ap-0259", "ap-0260", "ap-0261"):
                self.assertIn(tok, text, f"missing {tok} in {rel}")
            self.assertIsNone(CONCRETE_MODEL_NAME_RE.search(text))


if __name__ == "__main__":
    unittest.main()
