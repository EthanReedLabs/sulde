"""v0.10.7 P0-R3 tests: recall drop_reason, host attribution, calibration, pre-spawn, and audit compat."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest import mock

from sulde.loader import load_module


ROOT = Path(__file__).resolve().parents[1]
UPS_SCRIPT = ROOT / "hooks" / "user_prompt_submit.py"
RECALL_LOG = load_module(ROOT / "hooks" / "lib" / "recall_log.py", name="_sulde_hook_recall_log")
KB_RECALL = load_module(ROOT / "hooks" / "lib" / "kb_recall.py", name="sulde_test_v0107_kb_recall")
MEM_RECALL = load_module(ROOT / "hooks" / "lib" / "mem_recall.py", name="sulde_test_v0107_mem_recall")
UPS = load_module(UPS_SCRIPT, name="sulde_test_v0107_ups")
EVENT_OBSERVER = load_module(ROOT / "scripts" / "kb" / "event_observer.py", name="sulde_test_v0107_observer")
AUDIT = load_module(ROOT / "scripts" / "kb" / "session_telemetry_audit.py", name="sulde_test_v0107_audit")

NOW_ISO = "2026-11-30T07:00:00+00:00"
HOST_ENV_KEYS = (
    "SULDE_HOST_PROVIDER",
    "ANTIGRAVITY_CONVERSATION_ID",
    "CODEX_THREAD_ID",
    "CLAUDE_PROJECT_DIR",
    "CLAUDECODE",
)
EXPECTED_DROP_REASONS = frozenset({
    "below_threshold", "margin_ambiguous", "route_negative_boundary", "inconclusive_only",
    "dedup_suppressed", "budget_exceeded", "readonly_suppressed", "trivial_or_noise",
    "no_candidates", "project_group_isolated", "content_too_short", "superseded_or_retracted",
    "cross_stack_filtered", "cli_timeout", "cli_failed", "invalid_output",
})


def _clean_env(**overrides: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in HOST_ENV_KEYS}
    env.update(overrides)
    return env


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


def _kb_item(
    doc_id: str,
    score: float,
    *,
    applicability: str = "apply",
    evidence_status: str = "verified",
    role: str = "route_positive",
    platform: str = "none",
) -> dict[str, Any]:
    return {
        "doc_id": doc_id, "title": f"Title {doc_id}", "source_path": f"knowledge/{doc_id}.md",
        "platform": platform, "score": score, "applicability": applicability,
        "evidence_status": evidence_status, "role": role,
    }


def _mem_item(
    entry_id: int,
    *,
    project: str = "demo",
    score: float = 0.80,
    content: str | None = None,
    rerank_score: float | None = None,
    currentness: dict[str, Any] | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": entry_id, "project": project, "score": score, "source_host": "claude",
        "role": "user", "ts": NOW_ISO,
        "content": content if content is not None else f"durable engineering decision content for entry {entry_id}",
    }
    if rerank_score is not None:
        item["rerank_score"] = rerank_score
    if currentness is not None:
        item["currentness"] = currentness
    return item


def _make_mem_row(
    *,
    injected: list[int],
    session_id: str = "agy:sess-1",
    channel: str = "agy",
    source_host: str = "agy",
    cwd: str = "/work/demo",
    ts: str = NOW_ISO,
    drop_reason: str | None = None,
) -> dict[str, Any]:
    opp = hashlib.sha256(f"{channel}\0{session_id}\0{cwd}\0{ts}".encode("utf-8")).hexdigest()[:20]
    row: dict[str, Any] = {
        "ts": ts, "cwd": cwd, "query_head": "sample query", "platform": None,
        "top_scores": [0.7] if injected else [], "injected": injected, "source": "mem",
        "session_id": session_id, "channel": channel, "source_host": source_host, "opportunity_id": opp,
    }
    if drop_reason is not None:
        row["drop_reason"] = drop_reason
    return row


class RecallLogDropReasonContractTests(unittest.TestCase):
    def test_valid_drop_reasons_accepted_for_kb_and_mem_when_uninjected(self) -> None:
        self.assertEqual(RECALL_LOG.VALID_DROP_REASONS, EXPECTED_DROP_REASONS)
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            for reason in sorted(EXPECTED_DROP_REASONS):
                self.assertTrue(RECALL_LOG.append_kb_recall(
                    home, cwd="/work/demo", query="kb test query", platform=None,
                    top_scores=[0.50], injected=[], cli_status="ok", source_host="claude", drop_reason=reason,
                ))
                self.assertTrue(RECALL_LOG.append_mem_recall(
                    home, cwd="/work/demo", query="mem test query", top_scores=[], injected=[],
                    session_id="codex:s1", channel="codex", source_host="codex", drop_reason=reason,
                ))
            rows = [json.loads(ln) for ln in (home / RECALL_LOG.LOG_FILENAME).read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(rows), len(EXPECTED_DROP_REASONS) * 2)
            for row in rows:
                self.assertIn(row["drop_reason"], EXPECTED_DROP_REASONS)
                self.assertEqual(row["injected"], [])
                self.assertEqual(RECALL_LOG.classify_recall_source(row), row["source"])
                self.assertTrue(RECALL_LOG.validate_current_recall_record(row))

    def test_invalid_drop_reason_and_nonempty_injected_with_drop_reason_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            for bad_reason in ("bogus_reason", "", 123, True):
                self.assertFalse(RECALL_LOG.append_kb_recall(
                    home, cwd="/work/demo", query="bad kb", platform=None, top_scores=[],
                    injected=[], cli_status="ok", source_host="agy", drop_reason=bad_reason,
                ))
                self.assertFalse(RECALL_LOG.append_mem_recall(
                    home, cwd="/work/demo", query="bad mem", top_scores=[], injected=[],
                    session_id="agy:s1", channel="agy", source_host="agy", drop_reason=bad_reason,
                ))
            self.assertFalse(RECALL_LOG.append_kb_recall(
                home, cwd="/work/demo", query="kb inj+drop", platform=None, top_scores=[0.9],
                injected=["doc-1"], cli_status="ok", source_host="agy", drop_reason="below_threshold",
            ))
            self.assertFalse(RECALL_LOG.append_mem_recall(
                home, cwd="/work/demo", query="mem inj+drop", top_scores=[0.9], injected=[7],
                session_id="agy:s1", channel="agy", source_host="agy", drop_reason="below_threshold",
            ))
            self.assertFalse((home / RECALL_LOG.LOG_FILENAME).exists())

        bad_kb = {
            "ts": NOW_ISO, "cwd": "/work/demo", "query_head": "q", "platform": None,
            "top_scores": [0.9], "injected": ["doc-1"], "source": "kb", "cli_status": "ok",
            "source_host": "claude", "drop_reason": "below_threshold",
        }
        bad_mem = _make_mem_row(injected=[1], drop_reason="below_threshold")
        self.assertIsNone(RECALL_LOG.classify_recall_source(bad_kb))
        self.assertFalse(RECALL_LOG.validate_current_recall_record(bad_kb))
        self.assertIsNone(RECALL_LOG.classify_recall_source(bad_mem))
        self.assertFalse(RECALL_LOG.validate_current_recall_record(bad_mem))
        legacy_mem_no_drop = _make_mem_row(injected=[], drop_reason=None)
        self.assertEqual(RECALL_LOG.classify_recall_source(legacy_mem_no_drop), "mem")
        self.assertTrue(RECALL_LOG.validate_current_recall_record(legacy_mem_no_drop))


class KbRecallR3AttributionAndCalibrationTests(unittest.TestCase):
    def test_three_host_attribution_has_zero_unknown(self) -> None:
        q = "检查 Windows KB 召回索引构建失败问题"
        cases = [
            ({"prompt": q, "cwd": "/work/a", "client": "claude"}, {}, "claude"),
            ({"prompt": q, "cwd": "/work/a", "session_id": "claude:c1"}, {}, "claude"),
            ({"prompt": q, "cwd": "/work/a"}, {"CLAUDE_PROJECT_DIR": "/work/a"}, "claude"),
            ({"prompt": q, "cwd": "/work/a", "client": "codex"}, {}, "codex"),
            ({"prompt": q, "cwd": "/work/a", "session_id": "codex:x1"}, {}, "codex"),
            ({"prompt": q, "cwd": "/work/a"}, {"CODEX_THREAD_ID": "th-1"}, "codex"),
            ({"prompt": q, "cwd": "/work/a", "client": "agy"}, {}, "agy"),
            ({"prompt": q, "cwd": "/work/a", "session_id": "agy:a1"}, {}, "agy"),
            ({"prompt": q, "cwd": "/work/a"}, {"ANTIGRAVITY_CONVERSATION_ID": "conv-1"}, "agy"),
        ]
        cli_ok = KB_RECALL.kb_cli.CliResult("ok", stdout=json.dumps([_kb_item("d1", 0.82)]))
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            for payload, extra_env, _ in cases:
                with (
                    mock.patch.dict(os.environ, _clean_env(**extra_env), clear=True),
                    mock.patch.object(KB_RECALL, "_detect_platform", return_value=("/work/a", None)),
                    mock.patch.object(KB_RECALL.kb_cli, "run_cli", return_value=cli_ok),
                ):
                    KB_RECALL.collect(payload, home=home)
            rows = [json.loads(ln) for ln in (home / RECALL_LOG.LOG_FILENAME).read_text(encoding="utf-8").splitlines()]
            self.assertEqual([r.get("source_host") for r in rows], [exp for _, _, exp in cases])
            self.assertEqual(sum(1 for r in rows if r.get("source_host") in (None, "unknown")), 0)
            self.assertTrue(all(RECALL_LOG.validate_current_recall_record(r) for r in rows))

    def test_goal_and_plan_slash_prefixes_rescued_while_control_slashes_skipped(self) -> None:
        cli_ok = KB_RECALL.kb_cli.CliResult("ok", stdout=json.dumps([_kb_item("d-goal", 0.81)]))
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            with (
                mock.patch.dict(os.environ, _clean_env(), clear=True),
                mock.patch.object(KB_RECALL, "_detect_platform", return_value=("/work/a", None)),
                mock.patch.object(KB_RECALL.kb_cli, "run_cli", return_value=cli_ok) as run_cli,
            ):
                g_lines = KB_RECALL.collect({"prompt": "/goal 定位并修复 Windows 召回超时问题", "cwd": "/work/a", "client": "agy"}, home=home)
                p_lines = KB_RECALL.collect({"prompt": "/plan 设计 recall_log drop_reason 向后兼容方案", "cwd": "/work/a", "client": "agy"}, home=home)
            self.assertEqual((len(g_lines), len(p_lines), run_cli.call_count), (1, 1, 2))
            self.assertEqual(run_cli.call_args_list[0].args[3][0], "定位并修复 Windows 召回超时问题")
            self.assertEqual(run_cli.call_args_list[1].args[3][0], "设计 recall_log drop_reason 向后兼容方案")

            with (
                mock.patch.dict(os.environ, _clean_env(), clear=True),
                mock.patch.object(KB_RECALL, "_detect_platform", return_value=("/work/a", None)),
                mock.patch.object(KB_RECALL.kb_cli, "run_cli", return_value=cli_ok) as run_cli_skip,
            ):
                for trivial in ("/compact", "/clear", "/goal", "/goal 太短了", "继续"):
                    self.assertEqual(KB_RECALL.collect({"prompt": trivial, "cwd": "/work/a", "client": "agy"}, home=home), [])
            run_cli_skip.assert_not_called()

            rows = [json.loads(ln) for ln in (home / RECALL_LOG.LOG_FILENAME).read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(rows), 7)
            self.assertNotIn("drop_reason", rows[0])
            self.assertNotIn("drop_reason", rows[1])
            for skipped_row in rows[2:]:
                self.assertEqual((skipped_row["cli_status"], skipped_row["drop_reason"]), ("skipped", "trivial_or_noise"))
                self.assertTrue(RECALL_LOG.validate_current_recall_record(skipped_row))

    def test_empirical_calibration_and_safety_guardrails(self) -> None:
        sel_fn = KB_RECALL._select_candidates_with_reason
        self.assertEqual(sel_fn([_kb_item("low", 0.50)], set())[1:], ([], "below_threshold"))
        _, sel, rsn = sel_fn([_kb_item("hi1", 0.72), _kb_item("hi2", 0.70)], set())
        self.assertEqual(([x["doc_id"] for x in sel], rsn), (["hi1"], None))
        _, sel, rsn = sel_fn([_kb_item("hi1", 0.80), _kb_item("hi2", 0.68)], set())
        self.assertEqual(([x["doc_id"] for x in sel], rsn), (["hi1", "hi2"], None))
        self.assertEqual(sel_fn([_kb_item("m1", 0.60), _kb_item("m2", 0.57)], set())[1:], ([], "margin_ambiguous"))
        _, sel, rsn = sel_fn([_kb_item("m1", 0.62), _kb_item("m2", 0.56)], set())
        self.assertEqual(([x["doc_id"] for x in sel], rsn), (["m1"], None))
        self.assertEqual(
            sel_fn([_kb_item("neg", 0.95, applicability="skip", role="route_negative"), _kb_item("pos", 0.85)], set())[1:],
            ([], "route_negative_boundary"),
        )
        self.assertEqual(
            sel_fn([_kb_item("inc", 0.95, applicability="inconclusive", evidence_status="inconclusive")], set())[1:],
            ([], "inconclusive_only"),
        )
        self.assertEqual(
            sel_fn([_kb_item("inc2", 0.90, applicability="apply", evidence_status="inconclusive")], set())[1:],
            ([], "inconclusive_only"),
        )
        self.assertEqual(sel_fn([], set())[1:], ([], "no_candidates"))
        self.assertEqual(sel_fn([_kb_item("seen1", 0.80)], {"seen1"})[1:], ([], "dedup_suppressed"))
        scores, sel2 = KB_RECALL._select_candidates([_kb_item("hi1", 0.72), _kb_item("hi2", 0.70)], set())
        self.assertEqual((scores, [x["doc_id"] for x in sel2]), ([0.72, 0.7], ["hi1"]))

    def test_cli_timeout_failure_and_invalid_output_drop_reasons(self) -> None:
        scenarios = [
            (KB_RECALL.kb_cli.CliResult("timeout", detail="timeout after 5s"), "timeout", "cli_timeout"),
            (KB_RECALL.kb_cli.CliResult("nonzero_exit", returncode=2, detail="stderr err"), "nonzero_exit", "cli_failed"),
            (KB_RECALL.kb_cli.CliResult("ok", stdout="{not-a-list}"), "invalid_output", "invalid_output"),
        ]
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            for cli_res, _, _ in scenarios:
                with (
                    mock.patch.dict(os.environ, _clean_env(), clear=True),
                    mock.patch.object(KB_RECALL, "_detect_platform", return_value=("/work/a", None)),
                    mock.patch.object(KB_RECALL.kb_cli, "run_cli", return_value=cli_res),
                ):
                    KB_RECALL.collect({"prompt": "诊断 KB CLI 超时与异常输出场景问题", "cwd": "/work/a", "client": "codex"}, home=home)
            rows = [json.loads(ln) for ln in (home / RECALL_LOG.LOG_FILENAME).read_text(encoding="utf-8").splitlines()]
            self.assertEqual(
                [(r["cli_status"], r["drop_reason"], r["source_host"]) for r in rows],
                [(st, dr, "codex") for _, st, dr in scenarios],
            )
            self.assertTrue(all(RECALL_LOG.validate_current_recall_record(r) for r in rows))


class MemRecallR3DropReasonsAndAttributionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.group_patch = mock.patch.object(MEM_RECALL, "_project_group", return_value=frozenset({"demo"}))
        self.group_patch.start()
        self.addCleanup(self.group_patch.stop)

    def test_select_recall_items_with_reason_covers_every_branch(self) -> None:
        fn = MEM_RECALL._select_recall_items_with_reason
        self.assertEqual(fn("/compact", "demo", [_mem_item(1)]), ([], "trivial_or_noise"))
        self.assertEqual(fn("检查内存召回门禁逻辑", "demo", []), ([], "no_candidates"))
        self.assertEqual(fn("检查内存召回门禁逻辑", "demo", [_mem_item(1, project="other")]), ([], "project_group_isolated"))
        self.assertEqual(
            fn("检查内存召回门禁逻辑", "demo", [_mem_item(1, currentness={"applicable": True, "currentness": "superseded"})]),
            ([], "superseded_or_retracted"),
        )
        self.assertEqual(
            fn("检查内存召回门禁逻辑", "demo", [_mem_item(2, currentness={"applicable": True, "currentness": "retracted"})]),
            ([], "superseded_or_retracted"),
        )
        self.assertEqual(fn("检查内存召回门禁逻辑", "demo", [_mem_item(1, content="short note")]), ([], "content_too_short"))
        self.assertEqual(fn("检查内存召回门禁逻辑", "demo", [_mem_item(1, score=0.49)]), ([], "below_threshold"))
        self.assertEqual(fn("检查内存召回门禁逻辑", "demo", [_mem_item(1, score=0.95, rerank_score=-0.2)]), ([], "below_threshold"))
        self.assertEqual(fn("检查内存召回门禁逻辑", "demo", [_mem_item(9, score=0.90)], seen={"mem:9"}), ([], "dedup_suppressed"))
        sel, reason = fn("/goal 检查内存召回历史约束", "demo", [_mem_item(11, score=0.85)])
        self.assertEqual(([x["id"] for x in sel], reason), ([11], None))
        pub = MEM_RECALL.select_recall_items("/goal 检查内存召回历史约束", "demo", [_mem_item(11, score=0.85)])
        self.assertEqual([x["id"] for x in pub], [11])

    def test_collect_records_cli_timeout_cli_failed_invalid_output_and_hosts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            (home / "memory.db").write_bytes(b"")
            scenarios = [
                ({"prompt": "检查 AGY 记忆搜索超时处理", "cwd": "/work/demo", "session_id": "s1", "client": "agy"}, {},
                 MEM_RECALL.kb_cli.CliResult("timeout", detail="timeout after 5s"), "agy", "cli_timeout", []),
                ({"prompt": "检查 Codex 记忆搜索失败处理", "cwd": "/work/demo", "session_id": "s2"}, {"CODEX_THREAD_ID": "t-codex"},
                 MEM_RECALL.kb_cli.CliResult("launch_failed", detail="missing venv"), "codex", "cli_failed", []),
                ({"prompt": "检查 Claude 记忆非法输出处理", "cwd": "/work/demo", "session_id": "s3"}, {},
                 MEM_RECALL.kb_cli.CliResult("ok", stdout="not-json"), "claude", "invalid_output", []),
                ({"prompt": "/plan 检索已沉淀的超时修复约束", "cwd": "/work/demo", "session_id": "s4", "client": "agy"}, {},
                 MEM_RECALL.kb_cli.CliResult("ok", stdout=json.dumps([_mem_item(42, score=0.88)])), "agy", None, [42]),
            ]
            for payload, extra_env, cli_res, _, _, _ in scenarios:
                with (
                    mock.patch.dict(os.environ, _clean_env(**extra_env), clear=True),
                    mock.patch.object(MEM_RECALL, "_memory_enabled", return_value=True),
                    mock.patch.object(MEM_RECALL, "_associations", return_value=[]),
                    mock.patch.object(MEM_RECALL.kb_cli, "run_cli", return_value=cli_res) as run_cli,
                ):
                    MEM_RECALL.collect(payload, home=home)
                    if payload["prompt"].startswith("/plan "):
                        self.assertEqual(run_cli.call_args.args[3][0], "检索已沉淀的超时修复约束")

            rows = [json.loads(ln) for ln in (home / RECALL_LOG.LOG_FILENAME).read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(rows), len(scenarios))
            for row, (_, _, _, exp_host, exp_reason, exp_inj) in zip(rows, scenarios):
                self.assertEqual((row["source_host"], row["injected"], row.get("drop_reason")), (exp_host, exp_inj, exp_reason))
                self.assertTrue(RECALL_LOG.validate_current_recall_record(row))


class UserPromptSubmitPreSpawnAndClientTests(unittest.TestCase):
    @staticmethod
    def _run_ups_optional(payload: dict[str, Any], home: Path, cwd: Path) -> subprocess.CompletedProcess[str]:
        env = _clean_env(SULDE_KB_HOME=str(home), PYTHONPATH=str(ROOT), SULDE_TEST_MODE="1")
        return subprocess.run(
            [sys.executable, "-B", str(UPS_SCRIPT), "--optional-context"],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            cwd=str(cwd), env=env, timeout=10,
        )

    def test_pre_spawn_skips_trivial_prompts_while_keeping_mem_capture(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, work = root / "kb", root / "work"
            home.mkdir()
            work.mkdir()
            with closing(sqlite3.connect(home / "memory.db")) as con:
                con.execute("CREATE TABLE mem_entries(id INTEGER PRIMARY KEY, project TEXT, content TEXT, ts TEXT)")
                con.commit()
            trivial_prompts = [
                "", "   ", "继续", "好的", "ok", "lgtm", "/compact", "/clear", "/goal", "12345",
                "你是 /sediment 的 headless 合并成文器。只输出裸 JSON，契约严格为：",
            ]
            for text in trivial_prompts:
                proc = self._run_ups_optional({"prompt": text, "session_id": "sess-1", "cwd": str(work)}, home, work)
                self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertFalse((home / RECALL_LOG.LOG_FILENAME).exists())
            health_path = home / "mem-adoption-health.jsonl"
            self.assertTrue(health_path.is_file())
            health_rows = [json.loads(ln) for ln in health_path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(health_rows), len(trivial_prompts))

    def test_eleven_char_chinese_and_goal_prompts_pass_without_mutating_payload(self) -> None:
        import kb_recall  # noqa: E402
        import mem_capture  # noqa: E402
        import mem_recall  # noqa: E402
        import sulde_common  # noqa: E402

        for text in ("检查组件加载失败的原因", "/goal 检查召回超时原因"):
            payload = {"prompt": text}
            called: list[tuple[str, dict[str, Any]]] = []
            with (
                mock.patch.object(mem_capture, "run", side_effect=lambda p: called.append(("capture", dict(p)))),
                mock.patch.object(kb_recall, "run", side_effect=lambda p: called.append(("kb", dict(p)))),
                mock.patch.object(mem_recall, "run", side_effect=lambda p: called.append(("mem", dict(p)))),
                mock.patch.object(sulde_common, "silent_exit_if_no_config", side_effect=SystemExit(0)),
            ):
                with self.assertRaises(SystemExit):
                    UPS.optional_context(payload)
            self.assertEqual([name for name, _ in called], ["capture", "kb", "mem"])
            self.assertEqual(payload, {"prompt": text})
            self.assertTrue(all("client" not in seen for _, seen in called))

    def test_main_defaults_missing_client_to_claude_and_preserves_codex(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home, work = root / "kb", root / "work"
            home.mkdir()
            work.mkdir()
            p1 = self._run_ups_optional({"prompt": "诊断 Windows KB 召回索引超时原因", "session_id": "s1", "cwd": str(work)}, home, work)
            p2 = self._run_ups_optional({"prompt": "诊断 Windows KB 召回索引超时原因", "session_id": "s2", "cwd": str(work), "client": "codex"}, home, work)
            self.assertEqual((p1.returncode, p2.returncode), (0, 0), p1.stderr + p2.stderr)
            rows = [json.loads(ln) for ln in (home / RECALL_LOG.LOG_FILENAME).read_text(encoding="utf-8").splitlines()]
            self.assertEqual([(r["source"], r["source_host"], r["drop_reason"]) for r in rows], [
                ("kb", "claude", "cli_failed"),
                ("kb", "codex", "cli_failed"),
            ])
            self.assertTrue(all(RECALL_LOG.validate_current_recall_record(r) for r in rows))


class EventObserverV0107CompatTests(unittest.TestCase):
    def test_mixed_legacy_and_v0107_rows_produce_zero_contract_violations(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            _write_jsonl(home / "recall-log.jsonl", [
                {"ts": NOW_ISO, "cwd": "/work/demo", "query_head": "legacy kb", "platform": None, "top_scores": [0.42], "injected": [], "source": "kb", "cli_status": "ok"},
                {"ts": NOW_ISO, "cwd": "/work/demo", "query_head": "new kb", "platform": None, "top_scores": [0.60, 0.58], "injected": [], "source": "kb", "cli_status": "ok", "source_host": "agy", "drop_reason": "margin_ambiguous"},
                {"ts": NOW_ISO, "cwd": "/work/demo", "query_head": "blank drop", "platform": None, "top_scores": [], "injected": [], "source": "kb", "cli_status": "ok", "source_host": "claude", "drop_reason": "   "},
                _make_mem_row(injected=[9], source_host="codex", channel="codex", session_id="codex:s1"),
                _make_mem_row(injected=[], source_host="agy", channel="agy", session_id="agy:s2", drop_reason="cli_timeout"),
            ])
            _write_jsonl(home / "mem-adoption-health.jsonl", [
                {"ts": NOW_ISO, "status": "skipped", "skip_reason": "no_transcript", "session_id": "legacy-1"},
                {"ts": NOW_ISO, "opportunity_id": "a" * 20, "status": "classified", "session_id": "agy:s2", "source_host": "agy", "event_count": 2, "adopted_count": 1, "not_adopted_count": 1},
                {"ts": NOW_ISO, "status": "skipped", "skip_reason": "no_latest_recall", "session_id": "codex:s1", "source_host": "codex"},
            ])
            snapshot = EVENT_OBSERVER.collect_snapshot(home, use_cache=False)
            summary = snapshot["summary"]
            self.assertTrue(summary["contract_healthy"])
            self.assertEqual((summary["contract_violations"], summary["invalid_rows"], summary["unsupported_rows"], summary["events_total"]), (0, 0, 0, 8))
            recall_events = [e for e in snapshot["events"] if e["type"].endswith(".recall")]
            self.assertEqual(sorted(str(e["attributes"]["drop_reason"]) for e in recall_events), ["None", "None", "None", "cli_timeout", "margin_ambiguous"])
            classified = [e for e in snapshot["events"] if e["type"] == "memory.adoption_health" and e["outcome"] == "classified"][0]
            self.assertEqual((classified["attributes"]["adopted_count"], classified["attributes"]["not_adopted_count"], classified["attributes"]["source_host"]), (1, 1, "agy"))
            status = EVENT_OBSERVER.status_projection(home, persist_cache=False)
            self.assertTrue(status["event_contract_healthy"])
            self.assertEqual(status["event_contract_violations"], 0)

    def test_adoption_health_rejects_invalid_counts_and_source_host(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            source = EVENT_OBSERVER.EventSource(
                root=home, path=home / "mem-adoption-health.jsonl",
                logical_name="kb:mem-adoption-health.jsonl", kind="memory-adoption-health",
                adapter=EVENT_OBSERVER.adapt_memory_adoption_health,
            )
            bad_rows = [
                {"ts": NOW_ISO, "status": "classified", "adopted_count": -1},
                {"ts": NOW_ISO, "status": "classified", "adopted_count": True},
                {"ts": NOW_ISO, "status": "classified", "adopted_count": "1"},
                {"ts": NOW_ISO, "status": "classified", "not_adopted_count": -2},
                {"ts": NOW_ISO, "status": "classified", "not_adopted_count": False},
                {"ts": NOW_ISO, "status": "classified", "source_host": "bogus"},
            ]
            for row in bad_rows:
                with self.subTest(row=row), self.assertRaises(EVENT_OBSERVER.EventContractError):
                    EVENT_OBSERVER.adapt_memory_adoption_health(row, source, 1)


class SessionTelemetryAuditCompatTests(unittest.TestCase):
    def test_readonly_alignment_and_standalone_fallback_protect_scoped_edit_prompts(self) -> None:
        edit_guard = "修复 dev，严禁修改 main"
        edit_plugin = "在 .worktrees/dev 修复召回超时并补单测，严禁修改 main 或线上插件"
        strict_ro = "请只读审计修复方案，不要修改任何代码"
        self.assertFalse(AUDIT._is_readonly_prompt(edit_guard))
        self.assertFalse(AUDIT._is_readonly_prompt(edit_plugin))
        self.assertTrue(AUDIT._is_readonly_prompt(strict_ro))
        with mock.patch.object(AUDIT, "_PROMPT_NOISE_READONLY", None):
            self.assertFalse(AUDIT._is_readonly_prompt(edit_guard))
            self.assertFalse(AUDIT._is_readonly_prompt(edit_plugin))
            self.assertTrue(AUDIT._is_readonly_prompt(strict_ro))
        with tempfile.TemporaryDirectory() as td:
            brain = Path(td) / "brain"
            _write_jsonl(brain / "conv1111" / ".system_generated" / "logs" / "transcript.jsonl", [
                {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": edit_guard},
                {"type": "SYSTEM_MESSAGE", "source": "SYSTEM_SDK", "content": "The following system message was injected by a PreInvocation hook:\n[Sulde 主动复用辅助；仅建议，不改变权限]"},
            ])
            rep = AUDIT.run_audit(14, brain, None, None, None, 10)
            self.assertEqual(rep["dimensions"]["2_precision_dedup_overhead"]["readonly_reuse_fp_events"], 0)

    def test_audit_parses_both_legacy_and_v0107_formats_with_rc_zero(self) -> None:
        now_iso = datetime.fromtimestamp(time.time(), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            legacy_kb = root / "legacy-kb"
            _write_jsonl(legacy_kb / "recall-log.jsonl", [
                {"ts": now_iso, "source": "kb", "injected": ["doc-1"], "top_scores": [0.85], "cli_status": "ok"},
                {"ts": now_iso, "source": "kb", "injected": [], "top_scores": [0.51], "cli_status": "ok"},
                {"ts": now_iso, "source": "kb", "injected": [], "top_scores": [], "cli_status": "skipped"},
            ])
            _write_jsonl(legacy_kb / "mem-adoption-health.jsonl", [{"ts": now_iso, "status": "skipped", "skip_reason": "no_transcript"}])
            buf_legacy = io.StringIO()
            with redirect_stdout(buf_legacy):
                rc_legacy = AUDIT.main(["--days", "14", "--kb-home", str(legacy_kb), "--format", "json"])
            self.assertEqual(rc_legacy, 0)
            rep_leg = json.loads(buf_legacy.getvalue())
            rl_leg, ma_leg = rep_leg["dimensions"]["4_memory_and_recall"]["recall_log"], rep_leg["dimensions"]["4_memory_and_recall"]["mem_adoption_health"]
            self.assertEqual((rl_leg["by_drop_reason"], rl_leg["eligible_count"], rl_leg["eligible_hit_rate_pct"]), ({"legacy_unset": 2}, 2, 50.0))
            self.assertEqual((ma_leg["by_source_host"], ma_leg["classified_count"], ma_leg["adoption_log"]["exists"]), ({"unknown": 1}, 0, False))
            self.assertIn("cannot prove internal model reasoning", ma_leg["adoption_log"]["observable_boundary"])

            new_kb = root / "new-kb"
            _write_jsonl(new_kb / "recall-log.jsonl", [
                {"ts": now_iso, "source": "kb", "source_host": "agy", "injected": ["doc-1"], "top_scores": [0.78], "cli_status": "ok"},
                {"ts": now_iso, "source": "kb", "source_host": "claude", "injected": [], "top_scores": [0.51], "cli_status": "ok", "drop_reason": "below_threshold"},
                {"ts": now_iso, "source": "kb", "source_host": "codex", "injected": [], "top_scores": [0.60, 0.58], "cli_status": "ok", "drop_reason": "margin_ambiguous"},
                {"ts": now_iso, "source": "kb", "source_host": "agy", "injected": [], "top_scores": [], "cli_status": "skipped", "drop_reason": "trivial_or_noise"},
                {"ts": now_iso, "source": "mem", "source_host": "agy", "injected": [], "top_scores": [], "drop_reason": "cli_timeout"},
            ])
            _write_jsonl(new_kb / "mem-adoption-health.jsonl", [
                {"ts": now_iso, "status": "classified", "source_host": "agy", "event_count": 2, "adopted_count": 2, "not_adopted_count": 0},
                {"ts": now_iso, "status": "classified", "source_host": "codex", "event_count": 1, "adopted_count": 0, "not_adopted_count": 1},
                {"ts": now_iso, "status": "skipped", "source_host": "claude", "skip_reason": "no_latest_recall"},
            ])
            _write_jsonl(new_kb / "mem-adoption-log.jsonl", [
                {"ts": now_iso, "verdict": "adopted", "adoption_verdict": "adopted", "source_host": "agy", "entry_id": 1},
                {"ts": now_iso, "verdict": "adopted", "adoption_verdict": "adopted", "source_host": "agy", "entry_id": 2},
                {"ts": now_iso, "verdict": "ignored", "adoption_verdict": "not_adopted", "source_host": "codex", "entry_id": 3},
            ])
            json_out, md_out = root / "new-report.json", root / "new-report.md"
            self.assertEqual(AUDIT.main(["--days", "14", "--kb-home", str(new_kb), "--json-out", str(json_out), "--md-out", str(md_out)]), 0)
            rep_new = json.loads(json_out.read_text(encoding="utf-8"))
            rl_new, ma_new = rep_new["dimensions"]["4_memory_and_recall"]["recall_log"], rep_new["dimensions"]["4_memory_and_recall"]["mem_adoption_health"]
            self.assertEqual(rl_new["by_drop_reason"], {"below_threshold": 1, "margin_ambiguous": 1, "trivial_or_noise": 1, "cli_timeout": 1})
            self.assertEqual((rl_new["eligible_count"], rl_new["eligible_hit_rate_pct"]), (4, 25.0))
            self.assertEqual((ma_new["by_source_host"], ma_new["classified_count"], ma_new["adopted_count"], ma_new["not_adopted_count"]), ({"agy": 1, "codex": 1, "claude": 1}, 2, 2, 1))
            al = ma_new["adoption_log"]
            self.assertEqual((al["exists"], al["total"], al["adopted"], al["ignored"], al["observable_adoption_rate_pct"]), (True, 3, 2, 1, 66.7))
            self.assertIn("cannot prove internal model reasoning", al["observable_boundary"])
            md_text = md_out.read_text(encoding="utf-8")
            self.assertIn("by_drop_reason", md_text)
            self.assertIn("eligible hit rate", md_text)
            self.assertIn("mem-adoption-log.jsonl", md_text)
            self.assertIn("observable rate `66.7%`", md_text)


if __name__ == "__main__":
    unittest.main()
