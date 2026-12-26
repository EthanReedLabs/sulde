"""v0.12.1 observability & resilience tests (Items 3, 4, 5, 6)."""

from __future__ import annotations

from contextlib import closing, redirect_stderr
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from typing import Any
import unittest
from unittest import mock

from sulde.loader import load_module

ROOT = Path(__file__).resolve().parents[1]
RECALL_LOG = load_module(ROOT / "hooks" / "lib" / "recall_log.py", name="_sulde_hook_recall_log")
SESSION_ID = load_module(ROOT / "hooks" / "lib" / "session_identity.py", name="_sulde_hook_session_identity")
MEM_CAPTURE = load_module(ROOT / "hooks" / "lib" / "mem_capture.py", name="sulde_test_v0121_mem_capture")
KB_CLI = load_module(ROOT / "hooks" / "lib" / "kb_cli.py", name="sulde_test_v0121_kb_cli")
KB_FRESHNESS = load_module(ROOT / "hooks" / "lib" / "kb_freshness.py", name="sulde_test_v0121_kb_freshness")
AGY_ADAPTER = load_module(ROOT / "hooks" / "lib" / "agy_adapter.py", name="sulde_test_v0121_agy_adapter")
EVENT_OBSERVER = load_module(ROOT / "scripts" / "kb" / "event_observer.py", name="sulde_test_v0121_observer")
HARVEST = load_module(ROOT / "scripts" / "kb" / "codex-harvest.py", name="sulde_test_v0121_codex_harvest")
MEMORY = load_module(ROOT / "tools" / "kb-index" / "memory.py", name="sulde_test_v0121_memory")
UPS_MOD = load_module(ROOT / "hooks" / "user_prompt_submit.py", name="sulde_test_v0121_ups")

UPS_SCRIPT = ROOT / "hooks" / "user_prompt_submit.py"
CODEX_UPS_SCRIPT = ROOT / "integrations" / "codex" / "plugins" / "sulde" / "scripts" / "user-prompt-submit.py"
HARVEST_SCRIPT = ROOT / "scripts" / "kb" / "codex-harvest.py"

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
FORBIDDEN_VETO_KEYS = frozenset({
    "permissionDecision",
    "permissionDecisionReason",
    "updatedInput",
    "continue",
    "stopReason",
})
UTC_ISO_KB_CLI_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?\+00:00 \[sulde-kb-cli\] "
)
SHORT_NON_PLEASANTRY = "检查当前配置状态"
MONITORING_PROMPT = (
    "执行 2h 窗口监控采样，统计 主动复用辅助 空候选与 sulde-status --json，更新 sulde-live-monitoring"
)


def _clean_env(**overrides: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in HOST_ENV_KEYS}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.update(overrides)
    return env


def _collect_keys(obj: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(obj, dict):
        for key, value in obj.items():
            found.add(str(key))
            found.update(_collect_keys(value))
    elif isinstance(obj, list):
        for item in obj:
            found.update(_collect_keys(item))
    return found


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _codex_message_bytes(text: str, *, role: str = "assistant", ts: str = "2026-12-01T08:00:00Z") -> bytes:
    row = {
        "timestamp": ts,
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": role,
            "channel": "final",
            "content": [{"type": "output_text", "text": text}],
        },
    }
    return (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")


def _build_mixed_codex_rollout(workspace: Path) -> tuple[bytes, list[int], list[int]]:
    """Return (bytes, start_offsets_for_9_lines, end_offsets_for_9_lines)."""
    lines: list[bytes] = [
        (json.dumps({
            "timestamp": "2026-12-01T08:00:00Z",
            "type": "session_meta",
            "payload": {"id": "00000000-0000-7000-8000-000000000001", "cwd": str(workspace)},
        }) + "\n").encode("utf-8"),
        _codex_message_bytes("Valid Codex assistant finding #1 before corrupt lines.", ts="2026-12-01T08:00:01Z"),
        b'{"secret":"RAW_UTF8_SECRET_\xff\xfe"}\n',
        b'{"type":"response_item","secret":"RAW_TRUNC_SECRET","payl\n',
        b'["RAW_ARRAY_SECRET", 1, 2, 3]\n',
        (json.dumps({
            "timestamp": "2026-12-01T08:00:05Z",
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": ["assistant"],
                "content": [{"type": "output_text", "text": "RAW_ROLE_SECRET"}],
            },
        }) + "\n").encode("utf-8"),
        (json.dumps({
            "timestamp": "2026-12-01T08:00:06Z",
            "type": "response_item",
            "payload": "RAW_PAYLOAD_SECRET",
        }) + "\n").encode("utf-8"),
        _codex_message_bytes("Valid Codex assistant finding #2 after corrupt lines.", ts="2026-12-01T08:00:07Z"),
        b'{"timestamp":"2026-12-01T08:00:08Z","type":"response_item","payload":{"type":"message","role":"assistant","content":"RAW_EOF_PARTIAL',
    ]
    starts: list[int] = []
    ends: list[int] = []
    cursor = 0
    for item in lines:
        starts.append(cursor)
        cursor += len(item)
        ends.append(cursor)
    return b"".join(lines), starts, ends


class TestItem3SuppressedEmptyHealthClassification(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-v0121-item3-")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve() / "kb"
        self.home.mkdir()
        self.db_path = MEMORY.initialize(self.home / "memory.db")

    def test_valid_drop_reasons_emit_suppressed_empty_and_zero_observer_violations(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            for idx, reason in enumerate(sorted(RECALL_LOG.VALID_DROP_REASONS)):
                recall = {
                    "opportunity_id": f"{idx:020x}",
                    "injected": [],
                    "drop_reason": reason,
                    "source_host": "codex",
                    "channel": "codex",
                }
                events = MEM_CAPTURE._classify_recall(
                    conn,
                    home=self.home,
                    recall=recall,
                    assistant_text="常规回复内容",
                    session_id=f"codex:s-{idx}",
                    write=True,
                    source_host="codex",
                )
                self.assertEqual(events, [])

            # End-to-end via recall-log.jsonl + detect_adoptions
            ok = RECALL_LOG.append_mem_recall(
                self.home,
                cwd="/work/demo",
                query="诊断配置路径异常原因",
                top_scores=[0.31],
                injected=[],
                session_id="claude:e2e-sup-1",
                channel="claude",
                source_host="claude",
                drop_reason="below_threshold",
            )
            self.assertTrue(ok)
            e2e_events = MEM_CAPTURE.detect_adoptions(
                conn,
                home=self.home,
                assistant_text="已检查配置路径并确认无回归。",
                assistant_ts=(datetime.now(timezone.utc) + timedelta(seconds=5)).isoformat(),
                session_id="claude:e2e-sup-1",
                cwd="/work/demo",
                source_host="claude",
            )
            self.assertEqual(e2e_events, [])

        health_rows = _read_jsonl(self.home / "mem-adoption-health.jsonl")
        self.assertEqual(len(health_rows), len(RECALL_LOG.VALID_DROP_REASONS) + 1)
        self.assertTrue(all(row["status"] == "skipped" for row in health_rows))
        self.assertTrue(all(row["skip_reason"] == "suppressed_empty" for row in health_rows))

        snapshot = EVENT_OBSERVER.collect_snapshot(self.home, use_cache=False)
        summary = snapshot["summary"]
        self.assertTrue(summary["contract_healthy"])
        self.assertEqual(summary["contract_violations"], 0)
        self.assertEqual(summary["unsupported_rows"], 0)
        self.assertEqual(summary["invalid_rows"], 0)
        health_events = [e for e in snapshot["events"] if e["type"] == "memory.adoption_health"]
        self.assertEqual(len(health_events), len(health_rows))
        self.assertTrue(all(e["attributes"]["skip_reason"] == "suppressed_empty" for e in health_events))

    def test_missing_invalid_drop_reason_or_non_list_injected_stays_empty_or_invalid_injected(self) -> None:
        bad_recalls: list[dict[str, Any]] = [
            {"opportunity_id": "a" * 20, "injected": [], "source_host": "claude"},
            {"opportunity_id": "b" * 20, "injected": [], "drop_reason": None, "source_host": "claude"},
            {"opportunity_id": "c" * 20, "injected": [], "drop_reason": "", "source_host": "claude"},
            {"opportunity_id": "d" * 20, "injected": [], "drop_reason": "bogus_reason", "source_host": "claude"},
            {"opportunity_id": "e" * 20, "injected": [], "drop_reason": 123, "source_host": "claude"},
            {"opportunity_id": "f" * 20, "injected": None, "drop_reason": "below_threshold", "source_host": "claude"},
            {"opportunity_id": "1" * 20, "injected": "not-a-list", "drop_reason": "below_threshold", "source_host": "claude"},
            {"opportunity_id": "2" * 20, "injected": {}, "drop_reason": "readonly_suppressed", "source_host": "claude"},
        ]
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            for idx, recall in enumerate(bad_recalls):
                events = MEM_CAPTURE._classify_recall(
                    conn,
                    home=self.home,
                    recall=recall,
                    assistant_text="任意回复",
                    session_id=f"claude:neg-{idx}",
                    write=True,
                    source_host="claude",
                )
                self.assertEqual(events, [])

        health_rows = _read_jsonl(self.home / "mem-adoption-health.jsonl")
        self.assertEqual(len(health_rows), len(bad_recalls))
        self.assertTrue(all(row["skip_reason"] == "empty_or_invalid_injected" for row in health_rows))

        snapshot = EVENT_OBSERVER.collect_snapshot(self.home, use_cache=False)
        self.assertEqual(snapshot["summary"]["contract_violations"], 0)


class TestItem4ThreeHostSessionIdPropagation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-v0121-item4-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "kb"
        self.work = self.root / "work"
        self.home.mkdir()
        self.work.mkdir()
        self.db_path = MEMORY.initialize(self.home / "memory.db")

    def _run_hook(
        self,
        script: Path,
        payload: dict[str, Any],
        *,
        args: tuple[str, ...] = (),
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = _clean_env(
            SULDE_KB_HOME=str(self.home),
            PYTHONPATH=str(ROOT),
            SULDE_TEST_MODE="1",
            SULDE_NOTIFY="off",
            **(extra_env or {}),
        )
        return subprocess.run(
            [sys.executable, "-B", str(script), *args],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(self.work),
            env=env,
            timeout=15,
            check=False,
        )

    def test_session_identity_nested_env_stem_and_generic_rejection(self) -> None:
        cases = [
            ({"session": {"id": "nest-s-1"}, "client": "claude"}, {}, "claude", "claude:nest-s-1"),
            ({"session": {"session_id": "nest-s-2"}, "client": "claude"}, {}, "claude", "claude:nest-s-2"),
            ({"session": {"sessionId": "codex:nest-s-3"}}, {}, "codex", "codex:nest-s-3"),
            ({"metadata": {"session_id": "meta-s-4"}, "client": "claude"}, {}, "claude", "claude:meta-s-4"),
            ({"metadata": {"conversationId": "agy:meta-s-5"}}, {}, "agy", "agy:meta-s-5"),
            ({}, {"CLAUDE_CONVERSATION_ID": "cl-conv-6"}, "claude", "claude:cl-conv-6"),
            ({}, {"CLAUDE_CODE_SESSION_ID": "cl-code-7"}, "claude", "claude:cl-code-7"),
            (
                {"transcript_path": 'C' ':\\tmp\\proj\\90ff24b0-1111-2222-3333-444455556666.jsonl'},
                {"CLAUDE_CODE_ENTRYPOINT": "cli"},
                "claude",
                "claude:90ff24b0-1111-2222-3333-444455556666",
            ),
            (
                {"client": "agy", "transcript_path": "/tmp/brain/conv-1/.system_generated/logs/transcript.jsonl"},
                {},
                "agy",
                None,
            ),
            (
                {"client": "claude", "transcript_path": "/tmp/logs/session.jsonl"},
                {},
                "claude",
                None,
            ),
        ]
        for payload, env_extra, exp_host, exp_sid in cases:
            with mock.patch.dict(os.environ, _clean_env(**env_extra), clear=True):
                self.assertEqual(SESSION_ID.infer_source_host(payload), exp_host)
                sid, host = SESSION_ID.resolve_payload_session_identity(payload)
                self.assertEqual((sid, host), (exp_sid, exp_host))

        # mem_capture.run resolves nested session.id & CLAUDE_CONVERSATION_ID
        with mock.patch.dict(os.environ, _clean_env(CLAUDE_CONVERSATION_ID="cap-env-99"), clear=True):
            inserted_env = MEM_CAPTURE.run(
                {"prompt": "记录一条通过环境变量解析会话 ID 的测试内容", "cwd": str(self.work)},
                home=self.home,
            )
        with mock.patch.dict(os.environ, _clean_env(), clear=True):
            inserted_nested = MEM_CAPTURE.run(
                {
                    "prompt": "记录一条通过嵌套 session.id 解析会话 ID 的测试内容",
                    "cwd": str(self.work),
                    "session": {"id": "cap-nest-88"},
                },
                home=self.home,
            )
        self.assertEqual((inserted_env, inserted_nested), (1, 1))
        with closing(sqlite3.connect(self.db_path)) as conn:
            sids = [r[0] for r in conn.execute("SELECT session_id FROM mem_entries ORDER BY id").fetchall()]
        self.assertEqual(sids, ["claude:cap-env-99", "claude:cap-nest-88"])

    def test_claude_codex_agy_e2e_kb_skipped_100pct_canonical_session_id(self) -> None:
        uuid_transcript = self.root / "90ff24b0-1111-2222-3333-444455556666.jsonl"
        uuid_transcript.write_bytes(b"")
        codex_rollout = self.root / "rollout-2026-12-01T10-00-00-abcd1234ef.jsonl"
        codex_rollout.write_bytes(b"")

        # 1. Claude subprocess E2E (full main() AND --optional-context)
        claude_cases: list[tuple[dict[str, Any], tuple[str, ...], dict[str, str], str, str]] = [
            ({"prompt": SHORT_NON_PLEASANTRY, "cwd": str(self.work), "session_id": "cl-top-1"}, (), {}, "trivial_or_noise", "claude:cl-top-1"),
            ({"prompt": SHORT_NON_PLEASANTRY, "cwd": str(self.work), "session": {"id": "cl-nest-2"}}, (), {}, "trivial_or_noise", "claude:cl-nest-2"),
            ({"prompt": SHORT_NON_PLEASANTRY, "cwd": str(self.work), "metadata": {"session_id": "cl-meta-3"}}, ("--optional-context",), {}, "trivial_or_noise", "claude:cl-meta-3"),
            ({"prompt": SHORT_NON_PLEASANTRY, "cwd": str(self.work)}, (), {"CLAUDE_CONVERSATION_ID": "cl-conv-4"}, "trivial_or_noise", "claude:cl-conv-4"),
            ({"prompt": SHORT_NON_PLEASANTRY, "cwd": str(self.work)}, ("--optional-context",), {"CLAUDE_CODE_SESSION_ID": "cl-code-5"}, "trivial_or_noise", "claude:cl-code-5"),
            ({"prompt": MONITORING_PROMPT, "cwd": str(self.work), "transcript_path": str(uuid_transcript)}, ("--optional-context",), {}, "readonly_suppressed", "claude:90ff24b0-1111-2222-3333-444455556666"),
        ]
        for payload, args, env_extra, _, _ in claude_cases:
            proc = self._run_hook(UPS_SCRIPT, payload, args=args, extra_env=env_extra)
            self.assertEqual(proc.returncode, 0, proc.stderr)

        # 2. Codex subprocess E2E
        codex_cases: list[tuple[dict[str, Any], dict[str, str], str, str]] = [
            ({"prompt": SHORT_NON_PLEASANTRY, "cwd": str(self.work), "session_id": "cx-top-1"}, {}, "trivial_or_noise", "codex:cx-top-1"),
            ({"prompt": SHORT_NON_PLEASANTRY, "cwd": str(self.work)}, {"CODEX_THREAD_ID": "cx-env-2"}, "trivial_or_noise", "codex:cx-env-2"),
            ({"prompt": MONITORING_PROMPT, "cwd": str(self.work), "transcript_path": str(codex_rollout)}, {}, "readonly_suppressed", "codex:abcd1234ef"),
        ]
        for payload, env_extra, _, _ in codex_cases:
            proc = self._run_hook(CODEX_UPS_SCRIPT, payload, extra_env=env_extra)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            parsed = json.loads(proc.stdout)
            self.assertFalse(_collect_keys(parsed) & FORBIDDEN_VETO_KEYS)

        # 3. AGY adapter E2E
        agy_cases: list[tuple[str, str, str]] = [
            ("agy-conv-1", SHORT_NON_PLEASANTRY, "trivial_or_noise"),
            ("agy-conv-2", MONITORING_PROMPT, "readonly_suppressed"),
        ]
        with mock.patch.dict(os.environ, _clean_env(SULDE_KB_HOME=str(self.home), SULDE_HOST_PROVIDER="agy"), clear=True):
            for conv_id, text, _ in agy_cases:
                resp = AGY_ADAPTER.handle_event(
                    "PreInvocation",
                    {
                        "conversationId": conv_id,
                        "workspacePath": str(self.work),
                        "initialNumSteps": 1,
                        "lastUserInput": text,
                    },
                    home=self.home,
                )
                self.assertFalse(_collect_keys(resp) & FORBIDDEN_VETO_KEYS)

        kb_rows = [row for row in _read_jsonl(self.home / RECALL_LOG.LOG_FILENAME) if row.get("source") == "kb"]
        expected = [
            *[("claude", dr, sid) for _, _, _, dr, sid in claude_cases],
            *[("codex", dr, sid) for _, _, dr, sid in codex_cases],
            *[("agy", dr, f"agy:{cid}") for cid, _, dr in agy_cases],
        ]
        self.assertEqual(len(kb_rows), len(expected))
        for row, (exp_host, exp_dr, exp_sid) in zip(kb_rows, expected):
            self.assertEqual(row["cli_status"], "skipped")
            self.assertEqual((row["source_host"], row["drop_reason"], row.get("session_id")), (exp_host, exp_dr, exp_sid))
            self.assertTrue(RECALL_LOG.validate_current_recall_record(row))

        snap = EVENT_OBSERVER.collect_snapshot(self.home, use_cache=False)
        self.assertEqual((snap["summary"]["contract_violations"], snap["summary"]["invalid_rows"]), (0, 0))

    def test_optional_context_non_mutation_and_cross_event_bare_session_stability(self) -> None:
        # optional_context must not mutate caller payload even when Claude env is present.
        payload = {"prompt": "检查组件加载失败的原因"}
        seen: list[tuple[str, dict[str, Any]]] = []
        stubs = {
            "mem_capture": SimpleNamespace(run=lambda p: seen.append(("capture", dict(p))) or 0),
            "kb_recall": SimpleNamespace(run=lambda p: seen.append(("kb", dict(p)))),
            "mem_recall": SimpleNamespace(run=lambda p: seen.append(("mem", dict(p)))),
            "yaml": SimpleNamespace(),
        }
        with (
            mock.patch.dict(os.environ, _clean_env(CLAUDE_CONVERSATION_ID="env-no-mutate"), clear=True),
            mock.patch.dict(sys.modules, stubs),
            mock.patch.object(UPS_MOD.sulde_common, "silent_exit_if_no_config", side_effect=SystemExit(0)),
        ):
            with self.assertRaises(SystemExit):
                UPS_MOD.optional_context(payload)
        self.assertEqual([name for name, _ in seen], ["capture", "kb", "mem"])
        self.assertEqual(payload, {"prompt": "检查组件加载失败的原因"})
        self.assertTrue(all("session_id" not in item and "client" not in item for _, item in seen))

        # Full main() keeps raw bare session_id for observe() while emitting canonical claude:* in recall-log.jsonl.
        bare_sid = "bare-cross-event-42"
        proc = self._run_hook(
            UPS_SCRIPT,
            {"prompt": SHORT_NON_PLEASANTRY, "cwd": str(self.work), "session_id": bare_sid},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        obs_rows = _read_jsonl(self.home / "advisory" / "observations.jsonl")
        self.assertGreaterEqual(len(obs_rows), 1)
        expected_bare_sha = hashlib.sha256(bare_sid.encode("utf-8")).hexdigest()
        self.assertEqual(obs_rows[-1]["session_sha256"], expected_bare_sha)
        kb_rows = [r for r in _read_jsonl(self.home / RECALL_LOG.LOG_FILENAME) if r.get("source") == "kb"]
        self.assertEqual(len(kb_rows), 1)
        self.assertEqual(kb_rows[0]["session_id"], f"claude:{bare_sid}")


class TestItem5KbCliUtcIso8601Timestamps(unittest.TestCase):
    def test_kb_cli_and_kb_freshness_diagnostics_emit_utc_iso8601_prefix(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sulde-v0121-item5-") as td:
            root = Path(td).resolve()
            cli_log = root / "mem-recall.log"
            fresh_log = root / "build.log"

            KB_CLI._append_diagnostic(
                cli_log,
                "mem-embed",
                KB_CLI.CliResult("timeout", detail="timeout after 5s"),
            )
            KB_CLI._append_diagnostic(
                cli_log,
                "mem-embed",
                KB_CLI.CliResult("nonzero_exit", returncode=2, detail="embed failed"),
            )
            KB_FRESHNESS._trace(fresh_log, "module_unavailable", "ImportError: missing kb_cli")
            KB_FRESHNESS._trace(fresh_log, "knowledge_state_unavailable", "OperationalError")

            cli_lines = cli_log.read_text(encoding="utf-8").splitlines()
            fresh_lines = fresh_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(cli_lines), 2)
            self.assertEqual(len(fresh_lines), 2)

            for line in (*cli_lines, *fresh_lines):
                self.assertRegex(line, UTC_ISO_KB_CLI_RE)
                ts_token = line.split(" ", 1)[0]
                parsed = datetime.fromisoformat(ts_token)
                self.assertEqual(parsed.utcoffset(), timedelta(0))

            self.assertIn("command=mem-embed status=timeout detail=timeout after 5s", cli_lines[0])
            self.assertIn("command=mem-embed status=nonzero_exit exit_code=2 detail=embed failed", cli_lines[1])
            self.assertIn("status=module_unavailable detail=ImportError: missing kb_cli", fresh_lines[0])
            self.assertIn("status=knowledge_state_unavailable detail=OperationalError", fresh_lines[1])


class TestItem6CodexResilientSingleLineSkipAndLocators(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-v0121-item6-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "kb"
        self.work = self.root / "workspace-alpha"
        self.home.mkdir()
        self.work.mkdir()
        self.db_path = MEMORY.initialize(self.home / "memory.db")

    def test_mem_capture_mixed_rollout_incremental_trailing_and_bounded_cap(self) -> None:
        rollout = self.root / "rollout-2026-12-01T08-00-00-01a22663.jsonl"
        content_bytes, starts, ends = _build_mixed_codex_rollout(self.work)
        rollout.write_bytes(content_bytes)
        payload = {
            "client": "codex",
            "session_id": "codex:01a22663",
            "cwd": str(self.work),
            "transcript_path": str(rollout),
        }

        inserted = MEM_CAPTURE.run(payload, home=self.home)
        self.assertEqual(inserted, 2)
        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            captured = [r[0] for r in conn.execute("SELECT content FROM mem_entries ORDER BY id").fetchall()]
            saved_offset = MEMORY.capture_offset(conn, str(rollout))
        self.assertEqual(
            captured,
            [
                "Valid Codex assistant finding #1 before corrupt lines.",
                "Valid Codex assistant finding #2 after corrupt lines.",
            ],
        )
        # Offset stops right after line 8 (index 7), leaving trailing incomplete line 9 untouched.
        self.assertEqual(saved_offset, ends[7])

        health_text = (self.home / "mem-adoption-health.jsonl").read_text(encoding="utf-8")
        for secret in (
            "RAW_UTF8_SECRET",
            "RAW_TRUNC_SECRET",
            "RAW_ARRAY_SECRET",
            "RAW_ROLE_SECRET",
            "RAW_PAYLOAD_SECRET",
            "RAW_EOF_PARTIAL",
            str(self.root),
        ):
            self.assertNotIn(secret, health_text)

        parse_events = [r for r in _read_jsonl(self.home / "mem-adoption-health.jsonl") if r.get("status") == "source_parse_error"]
        self.assertEqual(len(parse_events), 1)
        ev1 = parse_events[0]
        self.assertEqual(ev1["source_host"], "codex")
        self.assertEqual(ev1["complete_line_errors"], 5)
        self.assertEqual(
            ev1["skipped_lines"],
            [
                {"line": 3, "offset": starts[2], "reason": "invalid_utf8"},
                {"line": 4, "offset": starts[3], "reason": "invalid_json"},
                {"line": 5, "offset": starts[4], "reason": "non_dict_json"},
                {"line": 6, "offset": starts[5], "reason": "record_parse_error"},
                {"line": 7, "offset": starts[6], "reason": "record_parse_error"},
            ],
        )

        # Incremental scan (offset > 0) restores true 1-based line numbers (10, 11).
        l9_rest = b' completed cleanly after flush."}}\n'
        l10_bad = b'{broken_incremental_line\n'
        l11_bad_role = (json.dumps({
            "timestamp": "2026-12-01T08:00:11Z",
            "type": "response_item",
            "payload": {"type": "message", "role": ["assistant"], "content": "bad inc role"},
        }) + "\n").encode("utf-8")
        l12_good = _codex_message_bytes("Valid incremental Codex assistant finding #3.", ts="2026-12-01T08:00:12Z")
        with rollout.open("ab") as handle:
            handle.write(l9_rest + l10_bad + l11_bad_role + l12_good)
        l10_off = ends[8] + len(l9_rest)
        l11_off = l10_off + len(l10_bad)

        inserted_inc = MEM_CAPTURE.run(payload, home=self.home)
        self.assertEqual(inserted_inc, 2)
        parse_events = [r for r in _read_jsonl(self.home / "mem-adoption-health.jsonl") if r.get("status") == "source_parse_error"]
        self.assertEqual(len(parse_events), 2)
        ev2 = parse_events[1]
        self.assertEqual(ev2["complete_line_errors"], 2)
        self.assertEqual(
            ev2["skipped_lines"],
            [
                {"line": 10, "offset": l10_off, "reason": "invalid_json"},
                {"line": 11, "offset": l11_off, "reason": "record_parse_error"},
            ],
        )

        # Trailing-EOF-only rollout must NOT emit source_parse_error.
        trailing_only = self.root / "rollout-trailing-only.jsonl"
        trailing_only.write_bytes(
            _codex_message_bytes("Clean message before trailing partial line.") + b'{"type":"response_item","half'
        )
        before_err_count = len(parse_events)
        self.assertEqual(
            MEM_CAPTURE.run(
                {"client": "codex", "session_id": "codex:trail-only", "cwd": str(self.work), "transcript_path": str(trailing_only)},
                home=self.home,
            ),
            1,
        )
        after_err_count = len([r for r in _read_jsonl(self.home / "mem-adoption-health.jsonl") if r.get("status") == "source_parse_error"])
        self.assertEqual(after_err_count, before_err_count)

        # Bounded cap: >16 malformed lines reports exact count but caps skipped_lines at 16.
        capped_file = self.root / "rollout-capped.jsonl"
        capped_file.write_bytes((b"{bad}\n" * 22) + _codex_message_bytes("Valid after 22 malformed lines."))
        self.assertEqual(
            MEM_CAPTURE.run(
                {"client": "codex", "session_id": "codex:cap-22", "cwd": str(self.work), "transcript_path": str(capped_file)},
                home=self.home,
            ),
            1,
        )
        latest_err = [r for r in _read_jsonl(self.home / "mem-adoption-health.jsonl") if r.get("status") == "source_parse_error"][-1]
        self.assertEqual(latest_err["complete_line_errors"], 22)
        self.assertEqual(len(latest_err["skipped_lines"]), 16)

        snap = EVENT_OBSERVER.collect_snapshot(self.home, use_cache=False)
        self.assertTrue(snap["summary"]["contract_healthy"])
        self.assertEqual(snap["summary"]["contract_violations"], 0)

    def test_codex_harvest_run_truncation_reset_and_cli_scalar_stdout(self) -> None:
        fake_home = self.root / "fake-home"
        sessions_dir = fake_home / ".codex" / "sessions" / "2026" / "12" / "01"
        sessions_dir.mkdir(parents=True)
        rollout = sessions_dir / "rollout-2026-12-01T08-00-00-00000000-0000-7000-8000-000000000001.jsonl"
        content_bytes, starts, ends = _build_mixed_codex_rollout(self.work)
        rollout.write_bytes(content_bytes)

        # 1. Direct HARVEST.run() verification
        err_buf = io.StringIO()
        with (
            mock.patch.dict(os.environ, _clean_env(SULDE_KB_HOME=str(self.home)), clear=True),
            mock.patch.object(HARVEST, "rollout_files", return_value=[rollout]),
            redirect_stderr(err_buf),
        ):
            counters = HARVEST.run(7, False)

        self.assertEqual(
            (
                counters["new_entries"],
                counters["parsed_entries"],
                counters["parse_errors"],
                counters["skipped_lines_count"],
                counters["trailing_incomplete_lines"],
                counters["failed_files"],
            ),
            (2, 2, 5, 5, 1, 0),
        )
        self.assertEqual(
            counters["skipped_lines"],
            [
                {"file": rollout.name, "line": 3, "offset": starts[2], "reason": "invalid_utf8"},
                {"file": rollout.name, "line": 4, "offset": starts[3], "reason": "invalid_json"},
                {"file": rollout.name, "line": 5, "offset": starts[4], "reason": "non_dict_json"},
                {"file": rollout.name, "line": 6, "offset": starts[5], "reason": "record_parse_error"},
                {"file": rollout.name, "line": 7, "offset": starts[6], "reason": "record_parse_error"},
            ],
        )
        expected_prefixes = (
            b'{"secret":"RAW_UTF8_SECRET_',
            b'{"type":"response_item","secret":"RAW_TRUNC_SECRET"',
            b'["RAW_ARRAY_SECRET"',
            b'{"timestamp": "2026-12-01T08:00:05Z"',
            b'{"timestamp": "2026-12-01T08:00:06Z"',
        )
        for item, prefix in zip(counters["skipped_lines"], expected_prefixes):
            self.assertTrue(content_bytes[item["offset"]:].startswith(prefix))
        stderr_out = err_buf.getvalue()
        self.assertIn(f"file={rollout.name}", stderr_out)
        self.assertIn("count=5", stderr_out)
        for forbidden in (
            str(fake_home),
            str(sessions_dir),
            "RAW_UTF8_SECRET",
            "RAW_TRUNC_SECRET",
            "RAW_ARRAY_SECRET",
            "RAW_ROLE_SECRET",
            "RAW_PAYLOAD_SECRET",
            "RAW_EOF_PARTIAL",
        ):
            self.assertNotIn(forbidden, stderr_out)

        with closing(sqlite3.connect(self.db_path)) as conn:
            conn.row_factory = sqlite3.Row
            self.assertEqual(MEMORY.capture_offset(conn, f"codex-lines:{rollout}"), 8)
            self.assertEqual(MEMORY.capture_offset(conn, f"codex-bytes:{rollout}"), ends[7])

        # 2. Truncation rescan must clear skipped_out & reset trailing_incomplete_lines (no duplicates).
        trunc_file = self.root / "rollout-trunc-reset.jsonl"
        trunc_file.write_bytes(
            b"{bad_before_good}\n"
            + _codex_message_bytes("Valid row inside truncated rollout.")
            + b'{"incomplete_tail": 1'
        )
        skipped_out: list[dict[str, Any]] = []
        stats_out: dict[str, int] = {}
        t_entries, t_lines, t_errs, t_off = HARVEST._parse_file_stream(
            trunc_file, 50, start_byte=0, skipped_out=skipped_out, stats_out=stats_out
        )
        self.assertEqual((len(t_entries), t_lines, t_errs), (1, 2, 1))
        self.assertGreater(t_off, 0)
        self.assertEqual(len(skipped_out), 1)
        self.assertEqual((skipped_out[0]["line"], skipped_out[0]["offset"]), (1, 0))
        self.assertEqual(stats_out["trailing_incomplete_lines"], 1)

        # 3. CLI subprocess: scalar-only stdout tokens, zero raw content / absolute path in stderr.
        cli_kb = self.root / "cli-kb"
        cli_kb.mkdir()
        MEMORY.initialize(cli_kb / "memory.db")
        cli_env = _clean_env(
            SULDE_KB_HOME=str(cli_kb),
            HOME=str(fake_home),
            USERPROFILE=str(fake_home),
            PYTHONPATH=str(ROOT),
        )
        proc = subprocess.run(
            [sys.executable, "-B", str(HARVEST_SCRIPT), "--days", "7"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(ROOT),
            env=cli_env,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        stdout_line = proc.stdout.strip()
        self.assertNotIn("skipped_lines=", stdout_line)
        tokens = dict(tok.split("=", 1) for tok in stdout_line.split())
        self.assertEqual(tokens["scanned_files"], "1")
        self.assertEqual(tokens["new_entries"], "2")
        self.assertEqual(tokens["parse_errors"], "5")
        self.assertEqual(tokens["skipped_lines_count"], "5")
        self.assertEqual(tokens["trailing_incomplete_lines"], "1")
        self.assertEqual(tokens["failed_files"], "0")
        self.assertIn(f"file={rollout.name}", proc.stderr)
        self.assertNotIn(str(fake_home), proc.stderr)
        self.assertNotIn("RAW_ROLE_SECRET", proc.stderr)


if __name__ == "__main__":
    unittest.main()
