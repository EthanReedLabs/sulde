"""v0.12.1 dual-sided regression tests: Item 1 (reuse zero-candidate silence) & Item 2 (cross-platform KB filter)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
from typing import Any, Callable
import unittest
from unittest import mock

from sulde.loader import load_module


ROOT = Path(__file__).resolve().parents[1]
REUSE_ADVICE = load_module(ROOT / "scripts" / "kb" / "reuse_advice.py", name="sulde_v0121_reuse_advice")
STACK_AFFINITY = load_module(ROOT / "hooks" / "lib" / "stack_affinity.py", name="sulde_v0121_stack_affinity")
RECALL_LOG = load_module(ROOT / "hooks" / "lib" / "recall_log.py", name="_sulde_hook_recall_log")
KB_RECALL = load_module(ROOT / "hooks" / "lib" / "kb_recall.py", name="sulde_v0121_kb_recall")
EVENT_OBSERVER = load_module(ROOT / "scripts" / "kb" / "event_observer.py", name="sulde_v0121_event_observer")

HOST_ENV_KEYS = (
    "SULDE_HOST_PROVIDER",
    "ANTIGRAVITY_CONVERSATION_ID",
    "CODEX_THREAD_ID",
    "CLAUDE_PROJECT_DIR",
    "CLAUDECODE",
    "CLAUDE_SESSION_ID",
    "CLAUDE_CONVERSATION_ID",
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_CODE_ENTRYPOINT",
)

SHARED_PY = (
    "def normalize_items(values):\n"
    "    result = []\n"
    "    for value in values:\n"
    "        if value is not None:\n"
    "            result.append(str(value).strip().lower())\n"
    "    return result\n"
)

PAGE_PY = (
    "from shared import normalize_items\n\n"
    "def render_page(values):\n"
    "    return normalize_items(values)\n"
)

ITEM1_NEGATIVE_PROMPTS: tuple[str, ...] = (
    "方案B",
    "A",
    "好的，继续按计划推进",
    "你是只读独立审计员，请核验本次补齐方案并输出审计报告，不要修改任何代码",
    "请做严格只读审查，对比 src/page.py 的改动范围，禁止编辑任何文件",
    "使用 orca orchestration send 给 Codex 派单修复 hooks/lib/kb_recall.py 并在结束后进度同步",
    "收到回调 bot: v0.12.0 巡检完成，主动复用辅助 误触发已记录，请起草审批摘要向主人汇报",
    "Sulde主 汇总状态汇报并更新监控记忆，跟踪 Item #42 进度",
    "实现一个全新的业务模块",
    "修复 NonExistentWidget 的边界逻辑",
    "重构 shared.py",
)

ITEM1_POSITIVE_PROMPTS: tuple[str, ...] = (
    "修复 page.py 的边界逻辑",
    "修复 normalize_items 在空列表输入时的边界 bug",
    "实现调用 normalize_items 的新表单校验逻辑",
    "Refactor page.py to clean up normalize_items invocation",
    "查找可复用的 normalize_items 辅助函数",
    "在 page.py 中修改 render_page 对 normalize_items 的调用",
)


def _clean_env(**overrides: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in HOST_ENV_KEYS}
    env.update(overrides)
    return env


def _kb_item(
    doc_id: str,
    score: float,
    *,
    platform: str = "none",
    source_path: str = "",
    title: str = "",
) -> dict[str, Any]:
    return {
        "doc_id": doc_id,
        "title": title or f"Doc {doc_id}",
        "source_path": source_path or f"knowledge/general/{doc_id}.md",
        "platform": platform,
        "score": score,
        "applicability": "apply",
        "evidence_status": "verified",
        "role": "route_positive",
    }


def _mobile_and_neutral_candidates() -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    mobile = [
        _kb_item(
            "harm-1", 0.94, platform="harmonyos",
            source_path="knowledge/platform-kb/harmony/build-toolchain.md",
            title="HarmonyOS ArkUI hvigor build toolchain",
        ),
        _kb_item(
            "ios-1", 0.91, platform="ios",
            source_path="knowledge/platform-kb/ios/swiftui-state.md",
            title="iOS SwiftUI State Lifecycle",
        ),
        _kb_item(
            "and-1", 0.90, platform="android",
            source_path="knowledge/platform-kb/android/gradle-daemon.md",
            title="Android Gradle Dependency Resolution",
        ),
        _kb_item(
            "flt-1", 0.88, platform="flutter",
            source_path="knowledge/platform-kb/flutter/dart-isolates.md",
            title="Flutter Dart Isolate Memory Guard",
        ),
    ]
    neutral = [
        _kb_item(
            "gen-none", 0.80, platform="none",
            source_path="knowledge/work-model/session-contract.md",
            title="Session identity and audit contract",
        ),
        _kb_item(
            "gen-cross", 0.76, platform="cross",
            source_path="knowledge/engineering/http-retry-policy.md",
            title="Cross-platform HTTP retry policy",
        ),
    ]
    mobile_generic = _kb_item(
        "ap-0094", 0.89, platform="none",
        source_path="knowledge/anti-patterns/0094-wizard-viewmodel-threadid-random-uuid-not-flowuuid.md",
        title="Wizard ViewModel threadId random UUID",
    )
    return mobile, neutral, mobile_generic


def evaluate_reuse_dual_gate(emits_fn: Callable[[str], bool]) -> dict[str, Any]:
    fp_hits = [p for p in ITEM1_NEGATIVE_PROMPTS if emits_fn(p)]
    tp_hits = [p for p in ITEM1_POSITIVE_PROMPTS if emits_fn(p)]
    fp_rate = round(100.0 * len(fp_hits) / len(ITEM1_NEGATIVE_PROMPTS), 2)
    tp_rate = round(100.0 * len(tp_hits) / len(ITEM1_POSITIVE_PROMPTS), 2)
    return {
        "fp_count": len(fp_hits),
        "fp_rate_pct": fp_rate,
        "tp_count": len(tp_hits),
        "tp_rate_pct": tp_rate,
        "passed": fp_rate < 5.0 and tp_rate >= 95.0,
    }


class TestV0121Item1ReuseEmptyCandidateSilence(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-v0121-item1-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.kb_home = self.root / "kb"
        self.project = self.root / "project"
        self.empty_project = self.root / "empty_project"
        for directory in (self.home, self.kb_home, self.project, self.empty_project):
            directory.mkdir(parents=True, exist_ok=True)
        (self.project / "shared.py").write_text(SHARED_PY, encoding="utf-8")
        (self.project / "page.py").write_text(PAGE_PY, encoding="utf-8")
        self.env_patch = mock.patch.dict(
            os.environ,
            _clean_env(
                HOME=str(self.home),
                USERPROFILE=str(self.home),
                SULDE_HOME=str(self.root / "sulde"),
                SULDE_KB_HOME=str(self.kb_home),
                SULDE_NOTIFY="off",
                PYTHONDONTWRITEBYTECODE="1",
            ),
            clear=True,
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def _prompt_advice(self, prompt: str, *, cwd: Path | None = None, sid: str = "s1") -> str:
        return REUSE_ADVICE.optional_context(
            "UserPromptSubmit",
            {"client": "agy", "session_id": sid, "cwd": str(cwd or self.project), "prompt": prompt},
        )

    def test_negative_cases_and_empty_workspace_stay_strictly_silent(self) -> None:
        for idx, prompt in enumerate(ITEM1_NEGATIVE_PROMPTS):
            with self.subTest(prompt=prompt):
                self.assertEqual(self._prompt_advice(prompt, sid=f"neg-{idx}"), "")

        for idx, prompt in enumerate(("方案B", "实现一个新功能", "修复 MissingModule 的边界问题")):
            with self.subTest(empty_prompt=prompt):
                self.assertEqual(
                    self._prompt_advice(prompt, cwd=self.empty_project, sid=f"empty-{idx}"),
                    "",
                )

    def test_positive_candidates_inject_reuse_header_and_dual_gate_anti_gaming(self) -> None:
        for idx, prompt in enumerate(ITEM1_POSITIVE_PROMPTS):
            with self.subTest(prompt=prompt):
                out = self._prompt_advice(prompt, sid=f"pos-{idx}")
                self.assertIn(REUSE_ADVICE.HEADER, out)
                self.assertIn("任务输入时自动定位", out)
                self.assertIn('"shared.py":', out)

        counter = {"idx": 0}

        def real_emits(prompt: str) -> bool:
            counter["idx"] += 1
            return REUSE_ADVICE.HEADER in self._prompt_advice(prompt, sid=f"gate-{counter['idx']}")

        real = evaluate_reuse_dual_gate(real_emits)
        self.assertTrue(real["passed"], real)
        self.assertEqual((real["fp_count"], real["tp_rate_pct"]), (0, 100.0))
        self.assertFalse(evaluate_reuse_dual_gate(lambda _p: False)["passed"])
        self.assertFalse(evaluate_reuse_dual_gate(lambda _p: True)["passed"])

    def test_pre_tool_use_write_boundary_and_epoch_invalidation_preserved(self) -> None:
        # 1) PreToolUse write boundary MUST remain active even in an empty repo with 0 candidates.
        empty_pre = REUSE_ADVICE.optional_context(
            "PreToolUse",
            {
                "client": "codex",
                "session_id": "pre-empty-1",
                "call_id": "call-empty-1",
                "cwd": str(self.empty_project),
                "tool_name": "apply_patch",
                "tool_input": "*** Begin Patch\n*** Add File: fresh.py\n+def fresh(): pass\n*** End Patch",
            },
        )
        self.assertIn(REUSE_ADVICE.HEADER, empty_pre)
        self.assertIn("不强造抽象", empty_pre)

        # 2) PreToolUse with real candidate injects candidate evidence.
        payload = {
            "client": "codex",
            "session_id": "epoch-1",
            "call_id": "call-pre-1",
            "cwd": str(self.project),
            "tool_name": "apply_patch",
            "tool_input": "*** Begin Patch\n*** Add File: new_page.py\n+from shared import normalize_items\n*** End Patch",
        }
        pre_out = REUSE_ADVICE.optional_context("PreToolUse", payload)
        self.assertIn(REUSE_ADVICE.HEADER, pre_out)
        self.assertIn('"shared.py":', pre_out)

        # 3) Zero-candidate UserPromptSubmit returns "" yet MUST still invalidate previous epoch.
        silent_turn = REUSE_ADVICE.optional_context(
            "UserPromptSubmit",
            {"client": "codex", "session_id": "epoch-1", "cwd": str(self.project), "prompt": "实现一个新功能"},
        )
        self.assertEqual(silent_turn, "")
        (self.project / "new_page.py").write_text(SHARED_PY.replace("normalize_items", "new_page"), encoding="utf-8")
        self.assertEqual(REUSE_ADVICE.optional_context("PostToolUse", payload), "")


class TestV0121Item2CrossPlatformUnknownFilter(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-v0121-item2-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "kb"
        self.home.mkdir(parents=True, exist_ok=True)
        self.mobile, self.neutral, self.mobile_generic = _mobile_and_neutral_candidates()

    def test_monorepo_one_level_subdir_detection_and_cross_stack_exclusion(self) -> None:
        web_mono = self.root / "web-monorepo"
        (web_mono / "frontend").mkdir(parents=True)
        (web_mono / "frontend" / "package.json").write_text('{"name":"fe","private":true}\n', encoding="utf-8")
        self.assertEqual(STACK_AFFINITY.detect_workspace_stacks(web_mono), frozenset({"node", "web"}))

        kept, dropped = STACK_AFFINITY.filter_cross_stack_candidates(
            [*self.mobile, self.mobile_generic, *self.neutral],
            cwd=web_mono,
            prompt="排查前端构建缓存与路由配置问题",
        )
        self.assertEqual(([x["doc_id"] for x in kept], dropped), (["gen-none", "gen-cross"], 5))

        multi_mono = self.root / "multi-monorepo"
        (multi_mono / "backend").mkdir(parents=True)
        (multi_mono / "backend" / "pyproject.toml").write_text("[project]\nname='api'\n", encoding="utf-8")
        (multi_mono / "web").mkdir(parents=True)
        (multi_mono / "web" / "package.json").write_text('{"dependencies":{"@tarojs/taro":"4.0.0"}}\n', encoding="utf-8")
        (multi_mono / "server").mkdir(parents=True)
        (multi_mono / "server" / "go.mod").write_text("module demo\n", encoding="utf-8")
        self.assertEqual(
            STACK_AFFINITY.detect_workspace_stacks(multi_mono),
            frozenset({"python", "node", "web", "taro", "go"}),
        )

    def test_monorepo_subdir_symlink_and_reparse_safety_guardrail(self) -> None:
        outside = self.root / "outside_evil"
        outside.mkdir()
        (outside / "package.json").write_text('{"dependencies":{"@tarojs/taro":"4.0.0"}}\n', encoding="utf-8")
        (outside / "module.json5").write_text("{}\n", encoding="utf-8")

        # 1) Always-on mocked reparse/junction guard (works regardless of OS symlink privilege).
        guarded_repo = self.root / "guarded-repo"
        (guarded_repo / "frontend").mkdir(parents=True)
        (guarded_repo / "frontend" / "package.json").write_text('{"name":"fake-reparse"}\n', encoding="utf-8")
        orig_unsafe = STACK_AFFINITY._unsafe_path
        with mock.patch.object(
            STACK_AFFINITY,
            "_unsafe_path",
            side_effect=lambda p: Path(p) == (guarded_repo / "frontend") or orig_unsafe(p),
        ):
            self.assertEqual(STACK_AFFINITY.detect_workspace_stacks(guarded_repo), frozenset())

        # 2) Verify _read_bounded_text keeps stop_at locked to workspace root for subdir manifests.
        real_mono = self.root / "bounded-mono"
        (real_mono / "frontend").mkdir(parents=True)
        (real_mono / "frontend" / "package.json").write_text('{"name":"safe-fe"}\n', encoding="utf-8")
        with mock.patch.object(STACK_AFFINITY, "_read_bounded_text", wraps=STACK_AFFINITY._read_bounded_text) as spy:
            self.assertEqual(STACK_AFFINITY.detect_workspace_stacks(real_mono), frozenset({"node", "web"}))
            spy.assert_called_once_with(real_mono / "frontend" / "package.json", real_mono)

        # 3) Real filesystem symlink test when the host permits symlink creation.
        sym_repo = self.root / "symlink-mono"
        sym_repo.mkdir()
        try:
            (sym_repo / "frontend").symlink_to(outside, target_is_directory=True)
        except OSError:
            return
        self.assertEqual(STACK_AFFINITY.detect_workspace_stacks(sym_repo), frozenset())

    def test_manifestless_existing_dir_and_kb_recall_platform_none_exclude_mobile_kb(self) -> None:
        empty_ws = self.root / "manifestless-workspace"
        empty_ws.mkdir()
        self.assertEqual(STACK_AFFINITY.detect_workspace_stacks(empty_ws), frozenset())

        # Existing safe dir without manifests excludes platform-exclusive mobile KB by default.
        kept, dropped = STACK_AFFINITY.filter_cross_stack_candidates(
            [*self.mobile, *self.neutral], cwd=empty_ws, prompt="排查通用环境配置与构建缓存问题",
        )
        self.assertEqual(([x["doc_id"] for x in kept], dropped), (["gen-none", "gen-cross"], 4))

        # Synthetic missing path retains backward-compatible default (False) and filters when opted-in (True).
        kept_default, drop_default = STACK_AFFINITY.filter_cross_stack_candidates(
            self.mobile, cwd="/work/synthetic-missing", prompt="generic query",
        )
        self.assertEqual((len(kept_default), drop_default), (4, 0))
        kept_optin, drop_optin = STACK_AFFINITY.filter_cross_stack_candidates(
            [*self.mobile, *self.neutral],
            cwd="/work/synthetic-missing",
            prompt="generic query",
            exclude_unknown_platform_kb=True,
        )
        self.assertEqual(([x["doc_id"] for x in kept_optin], drop_optin), (["gen-none", "gen-cross"], 4))

        # End-to-end kb_recall.collect with detected_platform=None excludes mobile-only candidates
        # on BOTH a real manifest-less directory AND a non-existent synthetic cwd (via exclude_unknown_platform_kb=True).
        cli_mobile_only = KB_RECALL.kb_cli.CliResult("ok", stdout=json.dumps(self.mobile))
        with (
            mock.patch.dict(os.environ, _clean_env(), clear=True),
            mock.patch.object(KB_RECALL.kb_cli, "run_cli", return_value=cli_mobile_only),
        ):
            out = KB_RECALL.collect(
                {
                    "prompt": "排查当前仓库通用构建缓存和部署脚本执行异常",
                    "cwd": str(empty_ws),
                    "session_id": "sess-unk-1",
                    "client": "agy",
                },
                home=self.home,
            )
            out_synth = KB_RECALL.collect(
                {
                    "prompt": "排查未知工作区通用构建缓存和部署脚本执行异常",
                    "cwd": "/work/synthetic-none",
                    "session_id": "sess-unk-2",
                    "client": "codex",
                },
                home=self.home,
            )
        self.assertEqual((out, out_synth), ([], []))
        rows = [
            json.loads(line)
            for line in (self.home / RECALL_LOG.LOG_FILENAME).read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual((row["platform"], row["injected"], row["drop_reason"]), (None, [], "cross_stack_filtered"))
            self.assertTrue(RECALL_LOG.validate_current_recall_record(row))
        snap = EVENT_OBSERVER.collect_snapshot(self.home, use_cache=False)
        self.assertEqual((snap["summary"]["contract_violations"], snap["summary"]["invalid_rows"]), (0, 0))

    def test_explicit_platform_queries_mobile_repos_and_neutral_docs_preserved(self) -> None:
        empty_ws = self.root / "plain-ws"
        empty_ws.mkdir()

        explicit_cases = (
            ("排查 HarmonyOS ArkUI 构建工具链报错", "harm-1"),
            ("排查 Android Gradle 依赖冲突问题", "and-1"),
            ("排查 iOS SwiftUI 页面状态同步问题", "ios-1"),
            ("排查 Flutter Dart isolate 内存异常", "flt-1"),
        )
        for prompt, expected_id in explicit_cases:
            with self.subTest(explicit_prompt=prompt):
                kept, dropped = STACK_AFFINITY.filter_cross_stack_candidates(
                    self.mobile, cwd=empty_ws, prompt=prompt, exclude_unknown_platform_kb=True,
                )
                self.assertEqual(([x["doc_id"] for x in kept], dropped), ([expected_id], 3))

        # Mobile repos retain their own platform + neutral docs while dropping other mobile platforms.
        mobile_repos = (
            ("harmony-app", "module.json5", "harmonyos", "harm-1"),
            ("android-app", "build.gradle.kts", "android", "and-1"),
            ("ios-app", "Podfile", "ios", "ios-1"),
        )
        for name, manifest, det_plat, expected_id in mobile_repos:
            with self.subTest(mobile_repo=name):
                repo = self.root / name
                repo.mkdir()
                (repo / manifest).write_text("// manifest\n", encoding="utf-8")
                kept, dropped = STACK_AFFINITY.filter_cross_stack_candidates(
                    [*self.mobile, *self.neutral],
                    cwd=repo,
                    prompt="排查当前工程编译构建与状态管理问题",
                    detected_platform=det_plat,
                )
                self.assertEqual(([x["doc_id"] for x in kept], dropped), ([expected_id, "gen-none", "gen-cross"], 3))

        # kb_recall.collect with platform=None still injects neutral docs & explicit HarmonyOS queries.
        cli_mix = KB_RECALL.kb_cli.CliResult("ok", stdout=json.dumps([self.mobile[0], self.neutral[0]]))
        with (
            mock.patch.dict(os.environ, _clean_env(), clear=True),
            mock.patch.object(KB_RECALL.kb_cli, "run_cli", return_value=cli_mix),
        ):
            neutral_lines = KB_RECALL.collect(
                {
                    "prompt": "排查通用会话身份契约和日志格式一致性问题",
                    "cwd": str(empty_ws),
                    "session_id": "sess-neutral-1",
                    "client": "codex",
                },
                home=self.home,
            )
            harmony_lines = KB_RECALL.collect(
                {
                    "prompt": "排查 HarmonyOS ArkUI 构建工具链和签名配置报错",
                    "cwd": str(empty_ws),
                    "session_id": "sess-harm-1",
                    "client": "claude",
                },
                home=self.home,
            )
        self.assertEqual(len(neutral_lines), 1)
        self.assertIn("gen-none", neutral_lines[0])
        self.assertNotIn("harm-1", neutral_lines[0])
        self.assertGreaterEqual(len(harmony_lines), 1)
        self.assertIn("harm-1", harmony_lines[0])


if __name__ == "__main__":
    unittest.main()
