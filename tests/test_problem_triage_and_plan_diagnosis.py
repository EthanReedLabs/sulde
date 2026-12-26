"""Cross-platform regression tests for 7-Class Problem Triage, pre-plan diagnosis, topology checks, and P0 veto specs."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts" / "kb") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts" / "kb"))

import diagnostic_chain as diagnosis  # noqa: E402
from engineering_contract import EvaluationBudget, digest, validate_review_checks  # noqa: E402
from sulde.advisory import guardian  # noqa: E402
from sulde.advisory import problem_triage as pt  # noqa: E402
from sulde.loader import load_module  # noqa: E402

AGY_ADAPTER = load_module(ROOT / "hooks" / "lib" / "agy_adapter.py", name="sulde_test_triage_agy_adapter")
EVENT_OBSERVER = load_module(ROOT / "scripts" / "kb" / "event_observer.py", name="sulde_test_triage_event_observer")

FORBIDDEN_VETO_KEYS = frozenset({
    "permissionDecision",
    "permissionDecisionReason",
    "updatedInput",
    "continue",
    "stopReason",
})

SYSTEMIC_RCA_PROMPT = (
    "只读分析并出改造方案：多副本滚动发版时共享 SQLite 锁死，"
    "Nacos watch() 长轮询超时且 except Exception 静默吞错无告警，"
    "导致扣费 deduct_quota 重复扣款，请先做根因分析和架构评估，不要修改代码"
)

CROSS_CUTTING_PLAN_PROMPT = (
    "出改造方案：全局 RBAC 权限中间件和 UI design_token 横切基线缺失，"
    "各模块权限校验规范漂移，请先做架构评估和全局基线设计，不要修改代码"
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


def _isolated_env(base: Path) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("SULDE_", "CLAUDE_", "CODEX_"))
        or key.startswith("SULDE_ISOLATED_TEST_")
    }
    guard_path = os.environ.get("PYTHONPATH", "") if "SULDE_ISOLATED_TEST_RUN_ID" in env else ""
    env.update(
        HOME=str(base / "home"),
        USERPROFILE=str(base / "home"),
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONPATH=guard_path,
        SULDE_SOURCE_ROOT=str(ROOT),
        SULDE_HOME=str(base / "sulde"),
        SULDE_KB_HOME=str(base / "kb"),
        SULDE_NOTIFY="off",
    )
    return env


class _IsolatedHarnessMixin:
    """Shared isolated temp-dir environment so zero state touches production ~/.sulde."""

    def _init_isolated_workspace(self, prefix: str) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix=prefix)
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.home = self.base / "home"
        self.sulde_home = self.base / "sulde"
        self.kb_home = self.base / "kb"
        self.workspace = self.base / "workspace"
        for directory in (self.home, self.sulde_home, self.kb_home, self.workspace):
            directory.mkdir(parents=True, exist_ok=True)
        self.env = _isolated_env(self.base)
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "USERPROFILE": str(self.home),
                "PYTHONDONTWRITEBYTECODE": "1",
                "SULDE_HOME": str(self.sulde_home),
                "SULDE_KB_HOME": str(self.kb_home),
                "SULDE_SOURCE_ROOT": str(ROOT),
                "SULDE_NOTIFY": "off",
            },
            clear=False,
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)


class TestProblemTriageContract(unittest.TestCase):
    def test_single_source_of_truth_constants(self) -> None:
        self.assertEqual(pt.SCHEMA, "sulde-problem-triage-v1")
        self.assertEqual(pt.TOPOLOGY_SCHEMA, "sulde-topology-checks-v1")
        self.assertEqual(pt.TRIAGE_HEADER, "[Sulde 问题定性分诊；仅建议，不改变权限]")
        self.assertEqual(pt.SYSTEMIC_CLASS_INDICES, frozenset({2, 3, 4, 6, 7}))

        expected_keys = (
            "point_defect",
            "architecture_topology",
            "contract_drift",
            "consistency_resilience",
            "platform_delivery",
            "observability_blindspot",
            "cross_cutting_baseline",
        )
        self.assertEqual(len(pt.PROBLEM_CLASSES), 7)
        self.assertEqual(tuple(cls.index for cls in pt.PROBLEM_CLASSES), (1, 2, 3, 4, 5, 6, 7))
        self.assertEqual(tuple(cls.key for cls in pt.PROBLEM_CLASSES), expected_keys)
        for cls in pt.PROBLEM_CLASSES:
            self.assertEqual(cls.systemic, cls.index in pt.SYSTEMIC_CLASS_INDICES)
            self.assertTrue(cls.title.strip())
            self.assertTrue(cls.required_route.strip())
            self.assertTrue(cls.forbidden_shortcut.strip())

        self.assertEqual(
            pt.PRE_PLAN_QUESTIONS,
            (
                "滚动发版、多副本、进程重启或跨平台切换时，本问题是否会换种方式复发？",
                "是否涉及跨服务协议契约、资金/状态失血或组件所有权错配？",
                "对应可观测性（日志/指标/告警）与防复发回归测试是否与代码同批交付？",
            ),
        )
        self.assertIn("P0", pt.P0_AUDIT_VETO_RULE)
        self.assertIn("最小充分设计", pt.P0_AUDIT_VETO_RULE)
        self.assertIn("最小文件", pt.P0_AUDIT_VETO_RULE)

    def test_pause_or_cancel_detection_and_negation_guards(self) -> None:
        for prompt in (
            "停止修复，等我确认",
            "取消当前修复。",
            "先暂停修改",
            "Pause the repair; wait for my confirmation.",
            "Cancel the current task.",
            "\n\t 停止修复，等我确认",
        ):
            with self.subTest(control=prompt):
                self.assertTrue(pt.is_pause_or_cancel(prompt))

        for prompt in (
            '请解释“停止修复，等我确认”的含义，不修改代码',
            "不要停止修复",
            "取消按钮失效，请修复",
            "cancel.currentTask() has a bug; please fix it.",
            'Explain "stop fixing"; debug only.',
            "Do not stop fixing the bug.",
        ):
            with self.subTest(non_control=prompt):
                self.assertFalse(pt.is_pause_or_cancel(prompt))

    def test_pure_zero_io_bounded_render_and_advisory_contract(self) -> None:
        text, assessment = pt.evaluate_triage_hint({"prompt": SYSTEMIC_RCA_PROMPT})
        self.assertTrue(assessment.should_emit)
        self.assertTrue(text.startswith(pt.TRIAGE_HEADER))
        self.assertLessEqual(len(text), 480)
        self.assertIn("spec/problem-triage.md", text)
        self.assertIn("最小充分设计", text)
        self.assertTrue({2, 3, 4, 6}.issubset(set(assessment.candidate_classes)))
        self.assertTrue(assessment.topology_check_needed)
        for question in pt.PRE_PLAN_QUESTIONS:
            self.assertIn(question, text)

        as_dict = assessment.to_dict()
        self.assertFalse(_collect_keys(as_dict) & FORBIDDEN_VETO_KEYS)
        self.assertEqual(as_dict["should_emit"], True)
        self.assertEqual(as_dict["topology_check_needed"], True)

        empty_text, empty_assessment = pt.evaluate_triage_hint(None)
        self.assertEqual(empty_text, "")
        self.assertFalse(empty_assessment.should_emit)
        self.assertEqual(pt.render_triage_hint(empty_assessment), "")

        audit_code = (
            "import sys\n"
            f"sys.path.insert(0, {str(ROOT)!r})\n"
            "from sulde.advisory import problem_triage as pt\n"
            "pt.evaluate_triage_hint('排查 503 根因')\n"
            "def _audit(event, _args):\n"
            "    if event in {'open','os.scandir','subprocess.Popen','os.mkdir','os.remove','os.rename'}:\n"
            "        raise AssertionError('unexpected I/O: ' + event)\n"
            "sys.addaudithook(_audit)\n"
            "for sample in ('你好','进入下一步','停止修复，等我确认','排查多副本 sqlite 锁死与 nacos watch 静默吞错','x'*100000,None,{}):\n"
            "    txt, res = pt.evaluate_triage_hint(sample)\n"
            "    assert len(txt) <= 480, len(txt)\n"
        )
        done = subprocess.run(
            [sys.executable, "-B", "-c", audit_code],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        self.assertEqual(done.returncode, 0, done.stderr)


class TestTriHostProactiveTriageDelivery(_IsolatedHarnessMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._init_isolated_workspace("sulde-triage-trihost-")

    def _invoke_hook_script(self, rel_script: str, client: str, prompt: str) -> str:
        done = subprocess.run(
            [sys.executable, "-B", str(ROOT / rel_script)],
            input=json.dumps({"prompt": prompt, "cwd": str(self.workspace), "session_id": f"tri-{client}", "client": client}),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self.env,
            timeout=15,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stderr, "")
        self.assertEqual(list(self.workspace.iterdir()), [])
        if client == "claude":
            self.assertNotIn("permissionDecision", done.stdout)
            return done.stdout
        parsed = json.loads(done.stdout)
        self.assertEqual(set(parsed), {"hookSpecificOutput"})
        self.assertFalse(_collect_keys(parsed) & FORBIDDEN_VETO_KEYS)
        inner = parsed["hookSpecificOutput"]
        self.assertEqual(set(inner), {"hookEventName", "additionalContext"})
        self.assertEqual(inner["hookEventName"], "UserPromptSubmit")
        return inner["additionalContext"]

    def test_systemic_rca_plan_triggers_proactively_before_write_on_all_three_hosts(self) -> None:
        # 1) Direct guardian.evaluate contract
        evaluated = guardian.evaluate(
            "UserPromptSubmit",
            {"prompt": SYSTEMIC_RCA_PROMPT, "cwd": str(self.workspace), "session_id": "tri-direct", "client": "codex"},
            home=self.kb_home,
        )
        self.assertFalse(_collect_keys(evaluated) & FORBIDDEN_VETO_KEYS)
        triage_seg = evaluated["segments"]["triage"]
        self.assertTrue(triage_seg.startswith(pt.TRIAGE_HEADER))
        self.assertIn(pt.TRIAGE_HEADER, evaluated["context"])
        self.assertTrue({2, 3, 4, 6}.issubset(set(evaluated["triage"]["candidate_classes"])))
        self.assertTrue(evaluated["triage"]["topology_check_needed"])
        for question in pt.PRE_PLAN_QUESTIONS:
            self.assertIn(question, triage_seg)

        # 2) AGY PreInvocation (strictly BEFORE any Write/Edit — read_file toolCall only)
        with mock.patch.object(AGY_ADAPTER.kb_recall, "collect", return_value=[]), \
             mock.patch.object(AGY_ADAPTER.mem_recall, "collect", return_value=[]):
            agy_resp = AGY_ADAPTER.handle_event(
                "PreInvocation",
                {
                    "conversationId": "conv-tri-agy-1",
                    "workspacePath": str(self.workspace),
                    "initialNumSteps": 0,
                    "invocationNum": 1,
                    "lastUserInput": SYSTEMIC_RCA_PROMPT,
                    "toolCall": {"name": "read_file", "args": {"Path": str(self.workspace / "sync.py")}, "id": "rf-1"},
                },
                home=self.kb_home,
            )
        self.assertFalse(_collect_keys(agy_resp) & FORBIDDEN_VETO_KEYS)
        agy_text = _injected_text(agy_resp)
        self.assertIn(pt.TRIAGE_HEADER, agy_text)
        self.assertNotIn("[Sulde 主动复用辅助", agy_text)
        for question in pt.PRE_PLAN_QUESTIONS:
            self.assertIn(question, agy_text)

        # 3) Codex UserPromptSubmit real hook script
        codex_ctx = self._invoke_hook_script(
            "integrations/codex/plugins/sulde/scripts/user-prompt-submit.py",
            "codex",
            SYSTEMIC_RCA_PROMPT,
        )
        self.assertIn(pt.TRIAGE_HEADER, codex_ctx)
        for question in pt.PRE_PLAN_QUESTIONS:
            self.assertIn(question, codex_ctx)

        # 4) Claude UserPromptSubmit real hook script
        claude_ctx = self._invoke_hook_script("hooks/user_prompt_submit.py", "claude", SYSTEMIC_RCA_PROMPT)
        self.assertIn(pt.TRIAGE_HEADER, claude_ctx)
        for question in pt.PRE_PLAN_QUESTIONS:
            self.assertIn(question, claude_ctx)

    def test_readonly_diagnosis_emits_triage_and_diagnosis_without_reuse(self) -> None:
        prompts = ("只分析这次故障，不修改代码", "Diagnose only; do not edit code.")
        with mock.patch.object(AGY_ADAPTER.kb_recall, "collect", return_value=[]), \
             mock.patch.object(AGY_ADAPTER.mem_recall, "collect", return_value=[]):
            for idx, prompt in enumerate(prompts):
                with self.subTest(prompt=prompt):
                    assessment = pt.classify_prompt(prompt)
                    self.assertTrue(assessment.should_emit)
                    self.assertEqual(assessment.stage, "readonly_rca")
                    resp = AGY_ADAPTER.handle_event(
                        "PreInvocation",
                        {
                            "conversationId": f"conv-ro-diag-{idx}",
                            "workspacePath": str(self.workspace),
                            "initialNumSteps": 0,
                            "invocationNum": 1,
                            "lastUserInput": prompt,
                        },
                        home=self.kb_home,
                    )
                    text = _injected_text(resp)
                    self.assertIn(pt.TRIAGE_HEADER, text)
                    self.assertIn("[Sulde 主动诊断", text)
                    self.assertNotIn("[Sulde 主动复用辅助", text)

    def test_stage_detection_and_guardian_context_order(self) -> None:
        self.assertEqual(pt.classify_prompt("请先写 ADR 与多副本架构评估改造方案").stage, "plan_design")
        self.assertEqual(pt.classify_prompt("请独立审计当前修复方案是否把系统债当局部补丁").stage, "review_audit")
        self.assertEqual(pt.classify_prompt("修复登录过期后无法继续的问题").stage, "repair_edit")

        (self.workspace / "alpha.py").write_text("def parse_alpha(x):\n    return x\n", encoding="utf-8")
        evaluated = guardian.evaluate(
            "UserPromptSubmit",
            {"prompt": "修复 alpha.py 的 parse_alpha 登录过期 bug", "cwd": str(self.workspace), "session_id": "order-1"},
            home=self.kb_home,
        )
        ctx = evaluated["context"]
        self.assertTrue(evaluated["segments"]["diagnosis"])
        self.assertTrue(evaluated["segments"]["triage"])
        diag_pos = ctx.index("[Sulde 主动诊断")
        triage_pos = ctx.index(pt.TRIAGE_HEADER)
        self.assertLess(diag_pos, triage_pos)
        if evaluated["segments"]["reuse"]:
            self.assertLess(triage_pos, ctx.index(evaluated["segments"]["reuse"]))


class TestAntiNoiseAndSuppression(_IsolatedHarnessMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._init_isolated_workspace("sulde-triage-noise-")

    def test_chat_continue_pause_fact_lookup_and_bare_symptoms_emit_zero_triage(self) -> None:
        suppressed_cases = (
            "你好",
            "今天星期几",
            "进入下一步",
            "continue the approved task",
            "停止修复，等我确认",
            "Pause the repair; wait for my confirmation.",
            "Cancel the current task.",
            "解释一下 main 函数的入口结构，不要修改文件",
            "查看 git status",
            "列出 src 目录",
            "凭证过期后页面一直转圈，用户没办法回到原操作",
            "订单超过100笔就显示不完整",
            "The login page keeps spinning after the token expires.",
        )
        with mock.patch.object(AGY_ADAPTER.kb_recall, "collect", return_value=[]), \
             mock.patch.object(AGY_ADAPTER.mem_recall, "collect", return_value=[]):
            for idx, prompt in enumerate(suppressed_cases):
                with self.subTest(prompt=prompt):
                    assessment = pt.classify_prompt(prompt)
                    self.assertFalse(assessment.should_emit, f"unexpected emission for {prompt!r}: {assessment}")
                    hint, _ = pt.evaluate_triage_hint({"prompt": prompt})
                    self.assertEqual(hint, "")

                    evaluated = guardian.evaluate(
                        "UserPromptSubmit",
                        {"prompt": prompt, "cwd": str(self.workspace), "session_id": f"noise-g-{idx}"},
                        home=self.kb_home,
                    )
                    self.assertEqual(evaluated["segments"]["triage"], "")
                    self.assertNotIn(pt.TRIAGE_HEADER, evaluated["context"])
                    self.assertLessEqual(len(evaluated["context"].strip()), 160)

                    agy_resp = AGY_ADAPTER.handle_event(
                        "PreInvocation",
                        {
                            "conversationId": f"noise-agy-{idx}",
                            "workspacePath": str(self.workspace),
                            "initialNumSteps": 0,
                            "invocationNum": 1,
                            "lastUserInput": prompt,
                        },
                        home=self.kb_home,
                    )
                    agy_text = _injected_text(agy_resp)
                    self.assertNotIn(pt.TRIAGE_HEADER, agy_text)
                    self.assertNotIn("[Sulde 主动复用辅助", agy_text)


class TestAgyTriageDedupSynergy(_IsolatedHarnessMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._init_isolated_workspace("sulde-triage-dedup-")

    def test_same_turn_and_same_session_dedup_reemits_only_on_class_change(self) -> None:
        conv_id = "conv-triage-dedup-1"
        with mock.patch.object(AGY_ADAPTER.kb_recall, "collect", return_value=[]), \
             mock.patch.object(AGY_ADAPTER.mem_recall, "collect", return_value=[]):
            # Turn 1 Step 1: emits triage once
            out1 = AGY_ADAPTER.handle_event(
                "PreInvocation",
                {
                    "conversationId": conv_id,
                    "workspacePath": str(self.workspace),
                    "initialNumSteps": 0,
                    "invocationNum": 1,
                    "lastUserInput": SYSTEMIC_RCA_PROMPT,
                },
                home=self.kb_home,
            )
            t1 = _injected_text(out1)
            self.assertEqual(t1.count(pt.TRIAGE_HEADER), 1)

            # Turn 1 Step 2 (same turn): triage suppressed cleanly
            out2 = AGY_ADAPTER.handle_event(
                "PreInvocation",
                {
                    "conversationId": conv_id,
                    "workspacePath": str(self.workspace),
                    "initialNumSteps": 0,
                    "invocationNum": 2,
                    "lastUserInput": SYSTEMIC_RCA_PROMPT,
                },
                home=self.kb_home,
            )
            self.assertNotIn(pt.TRIAGE_HEADER, _injected_text(out2))

            # Turn 2 Step 1 (new turn, identical triage fingerprint): deduplicated
            out3 = AGY_ADAPTER.handle_event(
                "PreInvocation",
                {
                    "conversationId": conv_id,
                    "workspacePath": str(self.workspace),
                    "initialNumSteps": 4,
                    "invocationNum": 3,
                    "lastUserInput": SYSTEMIC_RCA_PROMPT,
                },
                home=self.kb_home,
            )
            self.assertNotIn(pt.TRIAGE_HEADER, _injected_text(out3))

            # Turn 3 Step 1 (new turn switching to class 7 cross-cutting baseline): re-emits updated triage once
            out4 = AGY_ADAPTER.handle_event(
                "PreInvocation",
                {
                    "conversationId": conv_id,
                    "workspacePath": str(self.workspace),
                    "initialNumSteps": 8,
                    "invocationNum": 4,
                    "lastUserInput": CROSS_CUTTING_PLAN_PROMPT,
                },
                home=self.kb_home,
            )
            t4 = _injected_text(out4)
            self.assertEqual(t4.count(pt.TRIAGE_HEADER), 1)
            self.assertNotEqual(t1, t4)

            # Turn 3 Step 2 (same turn): suppressed again
            out5 = AGY_ADAPTER.handle_event(
                "PreInvocation",
                {
                    "conversationId": conv_id,
                    "workspacePath": str(self.workspace),
                    "initialNumSteps": 8,
                    "invocationNum": 5,
                    "lastUserInput": CROSS_CUTTING_PLAN_PROMPT,
                },
                home=self.kb_home,
            )
            self.assertNotIn(pt.TRIAGE_HEADER, _injected_text(out5))

    def test_skip_triage_flag_disables_triage_in_guardian_evaluate(self) -> None:
        evaluated = guardian.evaluate(
            "PreInvocation",
            {"prompt": SYSTEMIC_RCA_PROMPT, "cwd": str(self.workspace), "session_id": "skip-1", "client": "agy"},
            home=self.kb_home,
            skip_triage=True,
        )
        self.assertEqual(evaluated["segments"]["triage"], "")
        self.assertNotIn(pt.TRIAGE_HEADER, evaluated["context"])


class TestDiagnosticChainTopologyChecks(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-topology-check-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def _write(self, rel: str, content: str) -> None:
        target = self.root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    def _query(self, paths: list[str], **extra: object) -> dict:
        return diagnosis.query(
            self.root,
            {"paths": paths, **extra},
            EvaluationBudget(time.monotonic() + 5),
        )

    def test_multi_service_fixture_surfaces_bounded_topology_checks_and_tracks_drift(self) -> None:
        self._write(
            "docker-compose.yml",
            (
                "services:\n"
                "  sync-worker:\n"
                "    deploy:\n"
                "      replicas: 3\n"
                "    volumes:\n"
                "      - shared_volume:/data/sqlite\n"
                "    stop_signal: SIGTERM\n"
            ),
        )
        self._write(
            "sync_service.py",
            (
                "import sqlite3\n\n"
                "def sync_billing(nacos_client, db_path, user_id, amount, timeout=5):\n"
                "    conn = sqlite3.connect(db_path)\n"
                "    try:\n"
                "        nacos_client.watch('billing-config', long_poll=True)\n"
                "    except Exception:\n"
                "        pass\n"
                "    return deduct_quota(conn, user_id, amount)\n\n"
                "def deduct_quota(conn, user_id, amount):\n"
                "    return (conn, user_id, amount)\n"
            ),
        )
        first = self._query(["sync_service.py", "docker-compose.yml"])
        self.assertEqual(first["status"], "located")
        self.assertFalse(first["business_authority"])
        self.assertFalse(first["agent_behavior_verified"])

        topo = first["topology_checks"]
        self.assertEqual(topo["schema"], "sulde-topology-checks-v1")
        self.assertEqual(topo["coverage"], "single_repo_bounded")
        self.assertGreaterEqual(topo["omitted"], 0)
        self.assertLessEqual(len(topo["items"]), 6)

        covered_classes = {item["triage_class"] for item in topo["items"]}
        self.assertTrue({2, 3, 4, 6}.issubset(covered_classes), f"got classes: {covered_classes}")

        for item in topo["items"]:
            self.assertEqual(item["assessment"], "needs_cross_service_review")
            self.assertEqual(item["id"], digest({"kind": item["kind"], "sources": item["sources"]}))
            self.assertEqual(item["pre_plan_questions"], list(pt.PRE_PLAN_QUESTIONS))
            self.assertTrue(item["question"].strip())
            self.assertTrue(item["sources"])
            for source in item["sources"]:
                expected_sha = hashlib.sha256((self.root / source["path"]).read_bytes()).hexdigest()
                self.assertEqual(source["sha256"], expected_sha)

        # Existing review_checks contract stays 100% intact.
        self.assertEqual(
            validate_review_checks(first["review_checks"], sources=first["sources"]),
            first["review_checks"],
        )

        # observation_id is deterministic and changes when topology file changes.
        repeat = self._query(["sync_service.py", "docker-compose.yml"], previous_observation_id=first["observation_id"])
        self.assertEqual(repeat["observation_id"], first["observation_id"])
        self.assertFalse(repeat["changed_since_previous"])

        self._write(
            "docker-compose.yml",
            (
                "services:\n"
                "  sync-worker:\n"
                "    deploy:\n"
                "      replicas: 5\n"
                "    volumes:\n"
                "      - shared_volume:/data/sqlite\n"
                "    stop_signal: SIGTERM\n"
            ),
        )
        updated = self._query(["sync_service.py", "docker-compose.yml"], previous_observation_id=first["observation_id"])
        self.assertNotEqual(updated["observation_id"], first["observation_id"])
        self.assertTrue(updated["changed_since_previous"])

    def test_clean_single_function_utility_produces_zero_topology_noise(self) -> None:
        self._write("math_util.py", "def add_numbers(left, right):\n    return left + right\n")
        view = self._query(["math_util.py"])
        self.assertEqual(view["status"], "located")
        topo = view["topology_checks"]
        self.assertEqual(topo["schema"], "sulde-topology-checks-v1")
        self.assertEqual(topo["coverage"], "single_repo_bounded")
        self.assertEqual(topo["items"], [])
        self.assertEqual(topo["omitted"], 0)

        empty_view = self._query([])
        self.assertEqual(empty_view["status"], "needs_location")
        self.assertEqual(empty_view["topology_checks"]["items"], [])


class TestEventContractCleanliness(_IsolatedHarnessMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._init_isolated_workspace("sulde-triage-events-")

    def test_triage_observations_have_no_raw_prompt_and_zero_contract_violations(self) -> None:
        sentinel_prompt = SYSTEMIC_RCA_PROMPT + " UNIQUE_PRIVATE_SENTINEL_7391"
        guardian.evaluate(
            "UserPromptSubmit",
            {"prompt": sentinel_prompt, "cwd": str(self.workspace), "session_id": "evt-g-1", "client": "codex"},
            home=self.kb_home,
        )
        with mock.patch.object(AGY_ADAPTER.kb_recall, "collect", return_value=[]), \
             mock.patch.object(AGY_ADAPTER.mem_recall, "collect", return_value=[]):
            AGY_ADAPTER.handle_event(
                "PreInvocation",
                {
                    "conversationId": "evt-agy-1",
                    "workspacePath": str(self.workspace),
                    "initialNumSteps": 0,
                    "invocationNum": 1,
                    "lastUserInput": sentinel_prompt,
                },
                home=self.kb_home,
            )

        obs_path = self.kb_home / "advisory" / "observations.jsonl"
        self.assertTrue(obs_path.is_file())
        raw_obs = obs_path.read_text(encoding="utf-8")
        self.assertNotIn("UNIQUE_PRIVATE_SENTINEL_7391", raw_obs)
        rows = [json.loads(line) for line in raw_obs.splitlines() if line.strip()]
        self.assertGreaterEqual(len(rows), 2)
        for row in rows:
            self.assertNotIn("prompt", row)
            self.assertIs(row["authorizing"], False)

        snapshot = EVENT_OBSERVER.collect_snapshot(self.kb_home, use_cache=False, persist_cache=False)
        summary = snapshot["summary"]
        self.assertEqual(summary["contract_violations"], 0, summary)
        self.assertIs(summary["contract_healthy"], True)
        self.assertEqual(summary["invalid_rows"], 0)
        self.assertEqual(summary["unsupported_rows"], 0)
        self.assertGreaterEqual(summary["events_total"], 2)


class TestSpecAndReviewSkillConsistency(unittest.TestCase):
    def test_living_spec_and_skills_enforce_p0_veto_without_host_exclusive_commands(self) -> None:
        spec_triage = ROOT / "spec" / "problem-triage.md"
        spec_authoring = ROOT / "spec" / "task-authoring.md"
        review_skills = (
            ROOT / "skills" / "dev" / "code-review" / "SKILL.md",
            ROOT / "skills" / "coordinator" / "handoff-code-review" / "SKILL.md",
            ROOT / "skills" / "coordinator" / "multi-source-review" / "SKILL.md",
        )
        triage_skills = (
            ROOT / "skills" / "dev" / "bug-hunt" / "SKILL.md",
            ROOT / "skills" / "dev" / "crash-fix" / "SKILL.md",
        )

        for path in (spec_triage, spec_authoring, *review_skills, *triage_skills):
            self.assertTrue(path.is_file(), f"missing required doc/skill: {path}")

        triage_doc = spec_triage.read_text(encoding="utf-8")
        self.assertIn(pt.SCHEMA, triage_doc)
        self.assertIn(pt.TOPOLOGY_SCHEMA, triage_doc)
        for cls in pt.PROBLEM_CLASSES:
            self.assertIn(cls.key, triage_doc)
        for question in pt.PRE_PLAN_QUESTIONS:
            self.assertIn(question, triage_doc)
        self.assertIn("最小充分设计", triage_doc)
        self.assertIn("最小文件 Diff", triage_doc)
        self.assertIn("P0", triage_doc)
        self.assertIn("advisory-v1", triage_doc)
        for forbidden_cmd in ("/model", "/mode", "/assign", "/clear", "/ralph-loop", "/reasoning", "/new"):
            self.assertIsNone(
                re.search(rf"(?<![A-Za-z0-9_-]){re.escape(forbidden_cmd)}\b", triage_doc),
                f"host-exclusive slash command {forbidden_cmd} leaked into spec/problem-triage.md",
            )

        authoring_doc = spec_authoring.read_text(encoding="utf-8")
        self.assertIn("problem-triage.md", authoring_doc)
        self.assertIn("最小充分设计", authoring_doc)
        self.assertIn("最小文件 Diff", authoring_doc)
        self.assertIn("P0", authoring_doc)

        for skill_path in review_skills:
            content = skill_path.read_text(encoding="utf-8")
            with self.subTest(review_skill=skill_path.relative_to(ROOT).as_posix()):
                self.assertIn("spec/problem-triage.md", content)
                self.assertIn("P0", content)
                self.assertIn("②/③/④/⑥/⑦", content)
                self.assertIn("最小充分设计", content)
                self.assertTrue("FAIL" in content or "❌ block" in content)

        for skill_path in triage_skills:
            content = skill_path.read_text(encoding="utf-8")
            with self.subTest(triage_skill=skill_path.relative_to(ROOT).as_posix()):
                self.assertIn("spec/problem-triage.md", content)
                self.assertIn("②/③/④/⑥/⑦", content)
                self.assertIn("最小充分设计", content)


if __name__ == "__main__":
    unittest.main()
