"""Unit and integration tests for v0.11.0 P2-Precision2 and P2-R6 (Swarm boundary)."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

from sulde.loader import load_module


ROOT = Path(__file__).resolve().parents[1]
PROMPT_NOISE = load_module(ROOT / "hooks" / "lib" / "prompt_noise.py", name="sulde_test_v0110_prompt_noise")
STACK_AFFINITY = load_module(ROOT / "hooks" / "lib" / "stack_affinity.py", name="sulde_test_v0110_stack_affinity")
RECALL_LOG = load_module(ROOT / "hooks" / "lib" / "recall_log.py", name="_sulde_hook_recall_log")
KB_RECALL = load_module(ROOT / "hooks" / "lib" / "kb_recall.py", name="sulde_test_v0110_kb_recall")
EVENT_OBSERVER = load_module(ROOT / "scripts" / "kb" / "event_observer.py", name="sulde_test_v0110_observer")
EVENT_OBSERVER_FMT = load_module(ROOT / "scripts" / "kb" / "event_observer_fmt.py", name="sulde_test_v0110_obs_fmt")
TELEMETRY_BOUNDARY = load_module(ROOT / "scripts" / "kb" / "telemetry_boundary.py", name="sulde_test_v0110_boundary")
AUDIT = load_module(ROOT / "scripts" / "kb" / "session_telemetry_audit.py", name="sulde_test_v0110_audit")

HOST_ENV_KEYS = (
    "SULDE_HOST_PROVIDER",
    "ANTIGRAVITY_CONVERSATION_ID",
    "CODEX_THREAD_ID",
    "CLAUDE_PROJECT_DIR",
    "CLAUDECODE",
)
NOW_ISO = "2026-12-01T02:00:00+00:00"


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
) -> dict[str, object]:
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


def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8",
    )


class TestPromptNoiseMonitoringAndDispatch(unittest.TestCase):
    def test_monitoring_and_dispatch_prompts_suppressed_with_exact_reason(self) -> None:
        prompts = (
            "执行 2h 窗口监控采样，运行 session_telemetry_audit 和 sulde-status --json 更新监控记忆",
            "开始本轮 sulde-live-monitoring 定时巡检并记录巡检结果",
            "双小时窗遥测采样：检查 mem timeout 并汇报当前状态",
            "收到回调 bot: v0.11.0 修复任务已结束（改动了 hooks/lib/kb_recall.py），起草审批摘要向主人汇报",
            "使用 orca orchestration send 派发子任务并跟踪 Item #36 进度同步",
            "dispatch_prompt 汇总状态汇报并更新监控记忆",
            "只读健康检查：检查当前召回指标和健康采样窗口",
        )
        for text in prompts:
            with self.subTest(prompt=text):
                self.assertTrue(PROMPT_NOISE.is_monitoring_or_dispatch_prompt(text))
                intent = PROMPT_NOISE.classify_prompt_reuse_intent(text)
                self.assertFalse(intent.allow_reuse)
                self.assertTrue(intent.is_readonly)
                self.assertIn(intent.reason, {"monitoring_or_dispatch", "global_readonly"})

    def test_edit_tool_explicit_reuse_and_code_file_edit_overrides_preserved(self) -> None:
        mon = "执行 2h 窗口监控采样并更新监控记忆"
        self.assertEqual(
            PROMPT_NOISE.classify_prompt_reuse_intent(mon, tool_name="Edit").reason,
            "edit_tool",
        )
        self.assertTrue(
            PROMPT_NOISE.classify_prompt_reuse_intent(mon, tool_name="apply_patch").allow_reuse
        )
        explicit_reuse = "查找可复用函数并对比 session_telemetry_audit 的统计逻辑"
        reuse_res = PROMPT_NOISE.classify_prompt_reuse_intent(explicit_reuse)
        self.assertTrue(reuse_res.allow_reuse)
        self.assertEqual(reuse_res.reason, "explicit_reuse")

        direct_edits = (
            "在 .worktrees/dev 修复 scripts/kb/session_telemetry_audit.py 的 swarm_worker 覆盖率统计",
            "/goal 在 .worktrees/dev 修复 hooks/lib/kb_recall.py 跨栈噪声并补单测，严禁修改 main",
            "Edit scripts/kb/session_telemetry_audit.py to isolate swarm_worker boundary",
        )
        for prompt in direct_edits:
            with self.subTest(prompt=prompt):
                res = PROMPT_NOISE.classify_prompt_reuse_intent(prompt)
                self.assertTrue(res.allow_reuse)
                self.assertFalse(res.is_readonly)


class TestStackAffinityAndKbRecall(unittest.TestCase):
    def test_detect_workspace_stacks_covers_manifests_and_empty_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            py_taro = root / "py-taro"
            py_taro.mkdir()
            (py_taro / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
            (py_taro / "package.json").write_text(
                '{"dependencies": {"@tarojs/taro": "4.0.0"}}', encoding="utf-8"
            )
            self.assertEqual(
                STACK_AFFINITY.detect_workspace_stacks(py_taro),
                frozenset({"python", "node", "web", "taro"}),
            )

            multi = root / "mobile-mix"
            multi.mkdir()
            (multi / "Cargo.toml").write_text("[package]\nname='x'\n", encoding="utf-8")
            (multi / "go.mod").write_text("module x\n", encoding="utf-8")
            (multi / "build.gradle.kts").write_text("// gradle\n", encoding="utf-8")
            (multi / "Package.swift").write_text("// swift\n", encoding="utf-8")
            (multi / "pubspec.yaml").write_text("name: app\n", encoding="utf-8")
            (multi / "oh-package.json5").write_text("{}\n", encoding="utf-8")
            self.assertEqual(
                STACK_AFFINITY.detect_workspace_stacks(multi),
                frozenset({"rust", "go", "android", "ios", "flutter", "harmonyos"}),
            )

            empty = root / "empty"
            empty.mkdir()
            self.assertEqual(STACK_AFFINITY.detect_workspace_stacks(empty), frozenset())
            self.assertEqual(STACK_AFFINITY.detect_workspace_stacks(root / "missing"), frozenset())

    def test_candidate_classification_and_cross_stack_filtering(self) -> None:
        harmony = _kb_item(
            "harm-1", 0.92, platform="harmonyos",
            source_path="knowledge/platform-kb/harmony/build-toolchain.md",
            title="HarmonyOS hvigor build toolchain",
        )
        ap0094 = _kb_item(
            "ap-0094", 0.89, platform="none",
            source_path="knowledge/anti-patterns/0094-wizard-viewmodel-threadid-random-uuid-not-flowuuid.md",
            title="Wizard ViewModel threadId random UUID",
        )
        ios_tca = _kb_item(
            "ios-1", 0.86, platform="none",
            source_path="knowledge/02-iOS-TCA/store-reducer.md",
            title="SwiftUI TCA Store",
        )
        generic_py = _kb_item(
            "gen-1", 0.78, platform="cross",
            source_path="knowledge/engineering/python-session-id.md",
            title="Cross-platform session identity contract",
        )
        self.assertEqual(STACK_AFFINITY.candidate_mobile_platform(harmony), "harmonyos")
        self.assertEqual(STACK_AFFINITY.candidate_mobile_platform(ap0094), "mobile_generic")
        self.assertEqual(STACK_AFFINITY.candidate_mobile_platform(ios_tca), "ios")
        self.assertIsNone(STACK_AFFINITY.candidate_mobile_platform(generic_py))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            py_repo = root / "py-repo"
            py_repo.mkdir()
            (py_repo / "pyproject.toml").write_text("[project]\nname='svc'\n", encoding="utf-8")

            kept, dropped = STACK_AFFINITY.filter_cross_stack_candidates(
                [harmony, ap0094, ios_tca, generic_py],
                cwd=py_repo,
                prompt="修复 Python 后端 build toolchain 和 session_id 问题",
            )
            self.assertEqual(([x["doc_id"] for x in kept], dropped), (["gen-1"], 3))

            kept_explicit, dropped_explicit = STACK_AFFINITY.filter_cross_stack_candidates(
                [harmony, ios_tca, generic_py],
                cwd=py_repo,
                prompt="排查 HarmonyOS ArkUI build toolchain 报错",
            )
            self.assertEqual(([x["doc_id"] for x in kept_explicit], dropped_explicit), (["harm-1", "gen-1"], 1))

            android_repo = root / "android-repo"
            android_repo.mkdir()
            (android_repo / "build.gradle.kts").write_text("// android\n", encoding="utf-8")
            kept_and, dropped_and = STACK_AFFINITY.filter_cross_stack_candidates(
                [harmony, ios_tca, ap0094, generic_py],
                cwd=android_repo,
                prompt="排查 Kotlin 页面状态同步问题",
                detected_platform="android",
            )
            self.assertEqual(([x["doc_id"] for x in kept_and], dropped_and), (["ap-0094", "gen-1"], 2))

            kept_unk, dropped_unk = STACK_AFFINITY.filter_cross_stack_candidates(
                [harmony, ap0094], cwd="/work/synthetic-missing", prompt="generic query",
            )
            self.assertEqual((len(kept_unk), dropped_unk), (2, 0))

    def test_kb_recall_logs_session_id_suppresses_monitoring_and_emits_zero_contract_violations(self) -> None:
        harmony_only = [
            _kb_item(
                "harm-1", 0.91, platform="harmonyos",
                source_path="knowledge/platform-kb/harmony/build-toolchain.md",
                title="HarmonyOS build toolchain",
            ),
            _kb_item(
                "ap-0094", 0.87, platform="none",
                source_path="knowledge/anti-patterns/0094-wizard-viewmodel-threadid-random-uuid-not-flowuuid.md",
                title="Wizard ViewModel",
            ),
        ]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, repo = root / "kb", root / "tianjige"
            home.mkdir()
            repo.mkdir()
            (repo / "pyproject.toml").write_text("[project]\nname='tianjige'\n", encoding="utf-8")
            (repo / "package.json").write_text('{"dependencies":{"@tarojs/taro":"4.0.0"}}', encoding="utf-8")

            cli_lure = KB_RECALL.kb_cli.CliResult("ok", stdout=json.dumps(harmony_only))
            with (
                mock.patch.dict(os.environ, _clean_env(), clear=True),
                mock.patch.object(KB_RECALL.kb_cli, "run_cli", return_value=cli_lure) as run_cli,
            ):
                mon_out = KB_RECALL.collect(
                    {
                        "prompt": "执行 2h 窗口监控采样，运行 sulde-status --json 检查健康指标并更新监控记忆",
                        "cwd": str(repo),
                        "session_id": "sess-mon-1",
                        "client": "agy",
                    },
                    home=home,
                )
                self.assertEqual(mon_out, [])
                run_cli.assert_not_called()

                lure_out = KB_RECALL.collect(
                    {
                        "prompt": "排查SyntheticService Python 服务 build toolchain 构建失败原因",
                        "cwd": str(repo),
                        "session_id": "sess-py-2",
                        "client": "codex",
                    },
                    home=home,
                )
                self.assertEqual(lure_out, [])
                self.assertEqual(run_cli.call_count, 1)

            rows = [
                json.loads(line)
                for line in (home / RECALL_LOG.LOG_FILENAME).read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(len(rows), 2)
            self.assertEqual(
                (rows[0]["session_id"], rows[0]["source_host"], rows[0]["drop_reason"]),
                ("agy:sess-mon-1", "agy", "readonly_suppressed"),
            )
            self.assertEqual(
                (rows[1]["session_id"], rows[1]["source_host"], rows[1]["drop_reason"]),
                ("codex:sess-py-2", "codex", "cross_stack_filtered"),
            )
            self.assertTrue(all(RECALL_LOG.validate_current_recall_record(row) for row in rows))
            self.assertTrue(all(RECALL_LOG.classify_recall_source(row) == "kb" for row in rows))

            snapshot = EVENT_OBSERVER.collect_snapshot(home, use_cache=False)
            self.assertEqual(snapshot["summary"]["contract_violations"], 0)
            self.assertEqual(snapshot["summary"]["invalid_rows"], 0)
            self.assertEqual(snapshot["summary"]["events_total"], 2)


class TestRecallLogKbSessionIdContract(unittest.TestCase):
    def test_kb_session_id_optional_validation_and_legacy_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self.assertTrue(
                RECALL_LOG.append_kb_recall(
                    home, cwd="/work/p", query="valid sid", platform=None, top_scores=[0.8],
                    injected=["d1"], cli_status="ok", source_host="agy", session_id="agy:conv-9",
                )
            )
            self.assertTrue(
                RECALL_LOG.append_kb_recall(
                    home, cwd="/work/p", query="empty sid omitted", platform=None, top_scores=[],
                    injected=[], cli_status="ok", source_host="claude", drop_reason="cross_stack_filtered",
                    session_id="",
                )
            )
            for bad_sid in ("   ", "a" * 257, "bad\nline", "bad\x00nul", 123, ["x"]):
                self.assertFalse(
                    RECALL_LOG.append_kb_recall(
                        home, cwd="/work/p", query="bad sid", platform=None, top_scores=[],
                        injected=[], cli_status="ok", source_host="agy", session_id=bad_sid,
                    )
                )
            rows = [
                json.loads(line)
                for line in (home / RECALL_LOG.LOG_FILENAME).read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["session_id"], "agy:conv-9")
            self.assertNotIn("session_id", rows[1])

        legacy_with_sid = {
            "ts": NOW_ISO, "cwd": "/work/p", "query_head": "legacy", "platform": None,
            "top_scores": [], "injected": [], "session_id": "looks-like-mem",
        }
        self.assertIsNone(RECALL_LOG.classify_recall_source(legacy_with_sid))


class TestR6SwarmZeroHookBoundary(unittest.TestCase):
    def test_telemetry_boundary_separates_hook_capable_and_swarm_without_leaks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home, fake_ws = root / "Users" / "secret_alice", root / "workspace"
            (fake_home / ".gemini").mkdir(parents=True)
            (fake_home / ".gemini" / "GEMINI.md").write_text("# global rules\n", encoding="utf-8")
            (fake_ws / ".claude" / "rules").mkdir(parents=True)
            (fake_ws / ".claude" / "rules" / "sulde.md").write_text("# plugin rule\n", encoding="utf-8")
            (fake_ws / "AGENTS.md").write_text("# agents\n", encoding="utf-8")

            cov_types = {
                "top_level": {"sessions": 4, "hook_covered_sessions": 4},
                "invoke_subagent": {"sessions": 3, "hook_covered_sessions": 3},
                "swarm_worker": {"sessions": 8, "hook_covered_sessions": 0},
                "codex": {"sessions": 2, "hook_covered_sessions": 2},
                "claude": {"sessions": 1, "hook_covered_sessions": 1},
            }
            summary = TELEMETRY_BOUNDARY.build_swarm_boundary_summary(
                cov_types, home_dir=fake_home, workspace_root=fake_ws,
            )
            self.assertEqual(
                summary["hook_capable_coverage"],
                {"sessions": 10, "hook_covered_sessions": 10, "coverage_rate_pct": 100.0},
            )
            sw = summary["swarm_worker_boundary"]
            self.assertTrue(sw["zero_hook_host_boundary"])
            self.assertTrue(sw["alarm_suppressed_by_host_boundary"])
            self.assertEqual((sw["sessions"], sw["agy_total_sessions"], sw["share_of_agy_pct"]), (8, 15, 53.3))
            self.assertEqual(
                sw["static_rules_fallback"],
                {
                    "checked": True,
                    "global_rules_present": True,
                    "plugin_rules_present": True,
                    "project_agents_md_present": True,
                    "fallback_mode": "static_rules_and_coordinator_gate",
                },
            )
            self.assertNotIn("secret_alice", json.dumps(summary, ensure_ascii=False))

    def test_event_observer_fmt_keeps_exact_7_sli_keys_and_audit_wires_r6_readonly(self) -> None:
        self.assertEqual(
            EVENT_OBSERVER_FMT._SLI_KEYS,
            frozenset({
                "total_observations", "attributed_observations", "legacy_unattributed",
                "attribution_coverage_pct", "by_host", "by_session_type", "by_host_event",
            }),
        )
        sli = EVENT_OBSERVER_FMT.empty_host_delivery_sli()
        self.assertTrue(EVENT_OBSERVER_FMT.valid_host_delivery_sli(sli))
        boundary = EVENT_OBSERVER_FMT.host_capability_boundary_summary(
            {"by_host": {"agy": 5, "codex": 2}, "by_session_type": {"top_level": 5, "codex": 2}}
        )
        self.assertEqual(boundary["hook_capable_observations"], 7)
        self.assertTrue(boundary["agy_swarm_worker_boundary"]["zero_hook_host_boundary"])

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            brain, kb = root / "brain", root / "kb"
            _write_jsonl(
                brain / "top11111" / ".system_generated" / "logs" / "transcript.jsonl",
                [
                    {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "Fix hooks/lib/kb_recall.py"},
                    {"type": "SYSTEM_MESSAGE", "source": "SYSTEM_SDK", "content": "injected by a PreInvocation hook:\n[Sulde advisory-v1]"},
                ],
            )
            for idx in range(3):
                _write_jsonl(
                    brain / f"swm0000{idx}" / ".system_generated" / "logs" / "transcript.jsonl",
                    [{"type": "SYSTEM_MESSAGE", "source": "SYSTEM", "content": "<swarm_worker> worker slice"}],
                )
            obs_file = kb / "advisory" / "observations.jsonl"
            _write_jsonl(
                obs_file,
                [{"schema": "sulde-advisory-v1", "event": "PreInvocation", "time_ns": int(time.time() * 1e9), "source_host": "agy", "session_type": "top_level"}],
            )
            before_sha = hashlib.sha256(obs_file.read_bytes()).hexdigest()
            report = AUDIT.run_audit(7, brain, None, None, kb, 20, home_dir=root / "h", workspace_root=ROOT)
            self.assertEqual(hashlib.sha256(obs_file.read_bytes()).hexdigest(), before_sha)
            d1 = report["dimensions"]["1_hook_coverage"]
            self.assertEqual(d1["hook_capable_coverage"], {"sessions": 1, "hook_covered_sessions": 1, "coverage_rate_pct": 100.0})
            self.assertEqual(d1["swarm_worker_boundary"]["sessions"], 3)
            self.assertEqual(d1["swarm_worker_boundary"]["share_of_agy_pct"], 75.0)
            self.assertTrue(d1["swarm_worker_boundary"]["alarm_suppressed_by_host_boundary"])
            d5_sli = report["dimensions"]["5_health_errors_privacy"]["host_delivery_sli"]
            self.assertTrue(d5_sli["host_capability_boundaries"]["agy_swarm_worker_boundary"]["zero_hook_host_boundary"])
            md = AUDIT.render_markdown(report)
            self.assertIn("Hook-Capable Coverage (Excl. `/swarm`)", md)
            self.assertIn("Swarm Zero-Hook Host Boundary", md)


if __name__ == "__main__":
    unittest.main()
