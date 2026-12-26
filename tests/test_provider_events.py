#!/usr/bin/env python3
"""Unit tests for stateless provider stream normalization and brief summary parsing."""

from __future__ import annotations

import json
from pathlib import Path
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "kb"))

from managed_advisory import AdvisorySession  # noqa: E402
from provider_events import (  # noqa: E402
    BRIEF_SUMMARY_SCHEMA,
    EVENT_SCHEMA,
    extract_brief_summary,
    normalize_hook_event,
    normalize_provider_events,
)


class ProviderEventsTests(unittest.TestCase):
    def test_claude_assistant_tool_use_normalizes_multiple_blocks(self) -> None:
        record = {
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "text", "text": "inspecting files"},
                    {
                        "type": "tool_use",
                        "id": "toolu_read_1",
                        "name": "Read",
                        "input": {"file_path": "scripts/kb/provider_events.py"},
                    },
                    {
                        "type": "tool_use",
                        "id": "toolu_edit_2",
                        "name": "Edit",
                        "input": {"file_path": "scripts/kb/agent-runtime.py"},
                    },
                    {
                        "type": "tool_use",
                        "id": "toolu_mcp_3",
                        "name": "mcp__sulde_kb__search_kb",
                        "input": {"query": "advisory"},
                    },
                ]
            },
        }
        events = normalize_provider_events("claude", record)
        self.assertEqual(len(events), 3)
        self.assertEqual([e["call_id"] for e in events], ["toolu_read_1", "toolu_edit_2", "toolu_mcp_3"])
        self.assertEqual([e["effect"] for e in events], ["read", "local_write", "read"])
        self.assertEqual([e["phase"] for e in events], ["started", "started", "started"])
        self.assertEqual(events[2]["kind"], "mcp")
        self.assertEqual(events[2]["server"], "sulde_kb")
        self.assertEqual(events[2]["action"], "search_kb")
        self.assertEqual(events[0]["schema"], EVENT_SCHEMA)

    def test_both_calling_conventions_match(self) -> None:
        record = {
            "type": "item.completed",
            "item": {
                "id": "cmd_1",
                "type": "command_execution",
                "command": "git status",
                "status": "completed",
            },
        }
        a = normalize_provider_events("codex", record)
        b = normalize_provider_events(record, provider="codex")
        c = normalize_provider_events(provider="codex", record=record)
        self.assertEqual(len(a), 1)
        self.assertEqual(a[0]["effect"], "read")
        self.assertEqual(a[0]["phase"], "completed")
        self.assertEqual(a[0]["call_id"], b[0]["call_id"])
        self.assertEqual(a[0]["event_id"], c[0]["event_id"])

    def test_codex_command_effect_classification(self) -> None:
        destructive = normalize_provider_events(
            "codex",
            {
                "type": "item.started",
                "item": {"id": "c1", "type": "command_execution", "command": "rm -rf /tmp/demo"},
            },
        )
        self.assertEqual(destructive[0]["effect"], "destructive")

        external = normalize_provider_events(
            "codex",
            {
                "type": "item.started",
                "item": {"id": "c2", "type": "command_execution", "command": "git push origin dev"},
            },
        )
        self.assertEqual(external[0]["effect"], "external_write")

        opaque = normalize_provider_events(
            "codex",
            {
                "type": "item.completed",
                "item": {
                    "id": "c3",
                    "type": "command_execution",
                    "command": "python3 build.py",
                    "status": "failed",
                },
            },
        )
        self.assertEqual(opaque[0]["effect"], "unknown")
        self.assertFalse(opaque[0]["success"])

    def test_codex_file_changes_emit_one_event_per_path(self) -> None:
        record = {
            "type": "item.completed",
            "item": {
                "id": "fc_1",
                "type": "file_change",
                "status": "completed",
                "changes": [{"path": "a.py"}, {"path": "b.py"}],
            },
        }
        events = normalize_provider_events("codex", record)
        self.assertEqual(len(events), 2)
        self.assertEqual([e["target"] for e in events], ["a.py", "b.py"])
        self.assertTrue(all(e["effect"] == "local_write" and e["phase"] == "completed" for e in events))

    def test_codex_mcp_skill_and_function_call(self) -> None:
        mcp = normalize_provider_events(
            "codex",
            {
                "type": "item.started",
                "item": {
                    "id": "m1",
                    "type": "mcp_tool_call",
                    "server": "github",
                    "tool": "delete_branch",
                    "arguments": {"target": "feat/old"},
                },
            },
        )
        self.assertEqual(mcp[0]["kind"], "mcp")
        self.assertEqual(mcp[0]["effect"], "destructive")
        self.assertEqual(mcp[0]["capability"], "mcp:github:delete_branch")

        skill = normalize_provider_events(
            "codex",
            {
                "type": "item.started",
                "item": {"id": "s1", "type": "skill_call", "skill": "sulde:dispatch-task"},
            },
        )
        self.assertEqual(skill[0]["kind"], "skill")
        self.assertEqual(skill[0]["effect"], "read")

        fn = normalize_provider_events(
            "codex",
            {
                "type": "item.started",
                "item": {"id": "f1", "type": "function_call", "name": "write_file", "arguments": {"path": "x.txt"}},
            },
        )
        self.assertEqual(fn[0]["effect"], "local_write")
        self.assertEqual(fn[0]["target"], "x.txt")

    def test_ignored_and_malformed_records_return_empty(self) -> None:
        for ignored in (
            {"type": "thread.started"},
            {"type": "turn.completed"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "hi"}},
            {"type": "item.started", "item": {"type": "reasoning"}},
            {"type": "user", "message": {"content": []}},
        ):
            self.assertEqual(normalize_provider_events("codex", ignored), [])
        self.assertEqual(normalize_provider_events("codex", None), [])

    def test_normalize_hook_event_redacts_secret_keys_in_digest(self) -> None:
        a = normalize_hook_event(
            {"tool_name": "Bash", "tool_input": {"command": "echo hi", "api_key": "secret-1"}},
            phase="started",
            provider="claude",
        )
        b = normalize_hook_event(
            {"tool_name": "Bash", "tool_input": {"command": "echo hi", "api_key": "secret-2"}},
            phase="started",
            provider="claude",
        )
        self.assertEqual(a["arguments_digest"], b["arguments_digest"])
        self.assertEqual(a["provider"], "claude")

    def test_advisory_session_integration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            brief = root / "demo-task.md"
            brief.write_text("# Demo\n\n## 目标\n完成解耦测试\n", encoding="utf-8")
            summary_doc = extract_brief_summary(brief, root, slug="demo-task")
            session = AdvisorySession(
                root / "demo.advisory.json",
                summary_doc,
                provider="codex",
                normalizer=normalize_provider_events,
                issue_home=root / "issues",
            )
            with mock.patch.dict(os.environ, {"SULDE_HOME": str(root / "home"), "SULDE_KB_HOME": str(root / "kb")}):
                session.observe_provider_line(
                    json.dumps(
                        {
                            "type": "item.started",
                            "item": {"id": "c1", "type": "command_execution", "command": "git push origin main"},
                        }
                    )
                )
                session.observe_provider_line(
                    json.dumps(
                        {
                            "type": "item.completed",
                            "item": {
                                "id": "c1",
                                "type": "command_execution",
                                "command": "git push origin main",
                                "status": "completed",
                            },
                        }
                    )
                )
            result = session.summary()
            self.assertEqual(result["schema"], "sulde-managed-advisory-summary-v1")
            self.assertEqual(result["events_seen"], 2)
            self.assertEqual(result["open_events"], 0)
            self.assertEqual(result["findings"], 2)
            self.assertEqual(result["effect_unknown"], 1)
            self.assertFalse(result["authorizing"])
            self.assertFalse(result["legacy_state_consulted"])

    def test_extract_brief_summary_parses_sections_without_writing_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            brief = root / "task-01.md"
            brief.write_text(
                "# Task 01\n\n"
                "## 目标\n"
                "移除运行时旧模块依赖\n\n"
                "## 范围\n"
                "- 涉及路径：scripts/kb/agent-runtime.py, scripts/kb/self-repair.py\n"
                "- 禁止改动：docs/intent-guardian.md；sulde/cli.py\n\n"
                "## 完成标准\n"
                "- 所有隔离测试通过\n"
                "- 零旧模块导入\n",
                encoding="utf-8",
            )
            before = sorted(p.name for p in root.iterdir())
            summary = extract_brief_summary(brief, root)
            after = sorted(p.name for p in root.iterdir())
            self.assertEqual(before, after)
            self.assertEqual(summary["schema"], BRIEF_SUMMARY_SCHEMA)
            self.assertEqual(summary["intent_id"], "l3:task-01")
            self.assertEqual(summary["goal"], "移除运行时旧模块依赖")
            self.assertEqual(summary["objective"], "移除运行时旧模块依赖")
            self.assertEqual(summary["workspace"], str(root.resolve()))
            self.assertEqual(summary["mode"], "advisory")
            self.assertFalse(summary["authorizing"])
            self.assertEqual(
                summary["constraints"]["allowed_paths"],
                ["scripts/kb/agent-runtime.py", "scripts/kb/self-repair.py"],
            )
            self.assertEqual(
                summary["constraints"]["reject"],
                ["docs/intent-guardian.md", "sulde/cli.py"],
            )
            self.assertEqual(summary["acceptance_criteria"], ["所有隔离测试通过", "零旧模块导入"])
            self.assertEqual(len(summary["task_epoch"]), 16)

    def test_extract_brief_summary_handles_missing_brief_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            summary = extract_brief_summary(root / "missing.md", root, slug="fallback-slug")
            self.assertEqual(summary["intent_id"], "l3:fallback-slug")
            self.assertEqual(summary["goal"], "fallback-slug")
            self.assertEqual(summary["mode"], "advisory")


if __name__ == "__main__":
    unittest.main()
