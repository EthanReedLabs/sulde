"""Unit tests for Batch 2 dual-host context budget, compaction refresh, and periodic Codex refresh."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from sulde.advisory.guardian import (
    CODEX_REFRESH_TURNS,
    CODEX_TRANSCRIPT_STEP_BYTES,
    GUIDANCE,
    GUIDANCE_ANCHOR,
    GUIDANCE_COMPACT,
    select_guidance,
)

ROOT = Path(__file__).resolve().parents[1]


def _load_kb_compact():
    spec = importlib.util.spec_from_file_location("sulde_kb_compact_test", ROOT / "hooks" / "lib" / "kb_compact.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class HookContextBudgetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-ctx-budget-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.project = self.base / "project"
        self.project.mkdir()
        self.kb_home = self.base / "kb"
        self.env = {
            **os.environ,
            "HOME": str(self.base),
            "SULDE_HOME": str(self.base / "sulde"),
            "SULDE_KB_HOME": str(self.kb_home),
            "CODEX_HOME": str(self.base / "codex"),
            "SULDE_SOURCE_ROOT": str(ROOT),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUTF8": "1",
        }
        self.env.pop("SULDE_VERBOSE_GUIDANCE", None)

    def test_ordinary_prompt_budget_under_140_chars_on_both_hosts(self) -> None:
        self.assertLessEqual(len(GUIDANCE_ANCHOR), 95)
        self.assertLessEqual(len(GUIDANCE_COMPACT), 360)
        self.assertTrue(GUIDANCE_COMPACT.startswith("[Sulde 主动确认协议 / advisory-v1]"))

        # Claude UserPromptSubmit
        claude = subprocess.run(
            [sys.executable, "-B", str(ROOT / "hooks/user_prompt_submit.py")],
            input=json.dumps({"prompt": "你好", "cwd": str(self.project), "session_id": "budget-claude"}),
            env=self.env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
        )
        self.assertEqual(claude.returncode, 0, claude.stderr)
        claude_ctx = claude.stdout.strip()
        self.assertLessEqual(len(claude_ctx), 140, f"Claude ordinary context too long ({len(claude_ctx)}): {claude_ctx}")
        self.assertIn("advisory-v1", claude_ctx)
        self.assertIn("明确拒绝须尊重", claude_ctx)
        self.assertIn("超时/提示非授权", claude_ctx)
        self.assertIn("[Sulde 目标对齐]", claude_ctx)

        # Codex UserPromptSubmit
        codex = subprocess.run(
            [sys.executable, "-B", str(ROOT / "integrations/codex/plugins/sulde/scripts/user-prompt-submit.py")],
            input=json.dumps({"prompt": "你好", "cwd": str(self.project), "session_id": "budget-codex"}),
            env=self.env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
        )
        self.assertEqual(codex.returncode, 0, codex.stderr)
        codex_ctx = json.loads(codex.stdout)["hookSpecificOutput"]["additionalContext"].strip()
        self.assertLessEqual(len(codex_ctx), 140, f"Codex ordinary context too long ({len(codex_ctx)}): {codex_ctx}")
        self.assertIn("advisory-v1", codex_ctx)
        self.assertIn("[Sulde 目标对齐]", codex_ctx)

    def test_claude_compaction_and_codex_periodic_and_transcript_refresh(self) -> None:
        compact_mod = _load_kb_compact()
        with mock.patch.dict(os.environ, self.env, clear=False):
            # Claude PreCompact writes flag -> next UserPromptSubmit gets GUIDANCE_COMPACT once
            compact_mod.run({"session_id": "claude-cmp-1"})
            g1 = select_guidance("UserPromptSubmit", {"session_id": "claude-cmp-1", "client": "claude"}, home=self.kb_home)
            g2 = select_guidance("UserPromptSubmit", {"session_id": "claude-cmp-1", "client": "claude"}, home=self.kb_home)
            self.assertEqual(g1, GUIDANCE_COMPACT)
            self.assertEqual(g2, GUIDANCE_ANCHOR)

            # SessionStart consumes any pending compact flag to prevent double refresh
            compact_mod.run({"session_id": "claude-cmp-2"})
            s1 = select_guidance("SessionStart", {"session_id": "claude-cmp-2", "source": "compact"}, home=self.kb_home)
            u1 = select_guidance("UserPromptSubmit", {"session_id": "claude-cmp-2", "client": "claude"}, home=self.kb_home)
            self.assertEqual(s1, GUIDANCE_COMPACT)
            self.assertEqual(u1, GUIDANCE_ANCHOR)

            # Codex periodic refresh every 20 turns
            for i in range(1, CODEX_REFRESH_TURNS):
                g = select_guidance("UserPromptSubmit", {"session_id": "codex-turn", "client": "codex"}, home=self.kb_home)
                self.assertEqual(g, GUIDANCE_ANCHOR, f"turn {i} should stay anchor")
            g20 = select_guidance("UserPromptSubmit", {"session_id": "codex-turn", "client": "codex"}, home=self.kb_home)
            self.assertEqual(g20, GUIDANCE_COMPACT)

            # Codex transcript byte-step refresh across 128 KiB
            transcript = self.base / "rollout.jsonl"
            transcript.write_bytes(b"a" * 1024)
            self.assertEqual(
                select_guidance("UserPromptSubmit", {"session_id": "codex-bytes", "client": "codex", "transcript_path": str(transcript)}, home=self.kb_home),
                GUIDANCE_ANCHOR,
            )
            transcript.write_bytes(b"a" * (CODEX_TRANSCRIPT_STEP_BYTES + 100))
            self.assertEqual(
                select_guidance("UserPromptSubmit", {"session_id": "codex-bytes", "client": "codex", "transcript_path": str(transcript)}, home=self.kb_home),
                GUIDANCE_COMPACT,
            )

        # Verbose opt-in restores full GUIDANCE
        with mock.patch.dict(os.environ, {**self.env, "SULDE_VERBOSE_GUIDANCE": "1"}, clear=False):
            self.assertEqual(select_guidance("UserPromptSubmit", {"session_id": "v"}, home=self.kb_home), GUIDANCE)

    def test_preselected_verbose_codex_turn_one_kb_compact_sulde_home_and_adapter_dedup(self) -> None:
        compact_mod = _load_kb_compact()

        # 1. _sulde_guidance_preselected MUST suppress guidance even under SULDE_VERBOSE_GUIDANCE=1
        with mock.patch.dict(os.environ, {**self.env, "SULDE_VERBOSE_GUIDANCE": "1"}, clear=False):
            self.assertEqual(
                select_guidance(
                    "UserPromptSubmit",
                    {"session_id": "v-pre", "client": "codex", "_sulde_guidance_preselected": True},
                    home=self.kb_home,
                ),
                "",
            )
            # Without preselected, verbose mode still consumes .flag so switching off verbose doesn't double-refresh
            compact_mod.run({"sessionId": "v-flag"})
            self.assertEqual(
                select_guidance("UserPromptSubmit", {"session_id": "v-flag", "client": "claude"}, home=self.kb_home),
                GUIDANCE,
            )
        with mock.patch.dict(os.environ, self.env, clear=False):
            self.assertEqual(
                select_guidance("UserPromptSubmit", {"session_id": "v-flag", "client": "claude"}, home=self.kb_home),
                GUIDANCE_ANCHOR,
            )

            # 2. Codex turn 1 with pre-existing large transcript records initial bucket without immediate refresh
            big_rollout = self.base / "big-rollout.jsonl"
            big_rollout.write_bytes(b"x" * (CODEX_TRANSCRIPT_STEP_BYTES + 2048))
            self.assertEqual(
                select_guidance(
                    "UserPromptSubmit",
                    {"session_id": "codex-t1", "client": "codex", "transcript_path": str(big_rollout)},
                    home=self.kb_home,
                ),
                GUIDANCE_ANCHOR,
            )
            big_rollout.write_bytes(b"x" * (2 * CODEX_TRANSCRIPT_STEP_BYTES + 2048))
            self.assertEqual(
                select_guidance(
                    "UserPromptSubmit",
                    {"session_id": "codex-t1", "client": "codex", "transcript_path": str(big_rollout)},
                    home=self.kb_home,
                ),
                GUIDANCE_COMPACT,
            )

        # 3. kb_compact honors SULDE_HOME when SULDE_KB_HOME is unset and reads sessionId
        sulde_only_env = {k: v for k, v in self.env.items() if k != "SULDE_KB_HOME"}
        with mock.patch.dict(os.environ, sulde_only_env, clear=True):
            compact_mod.run({"sessionId": "sulde-home-sess"})
            expected_kb = Path(sulde_only_env["SULDE_HOME"]) / "data" / "kb"
            self.assertEqual(
                select_guidance("UserPromptSubmit", {"session_id": "sulde-home-sess", "client": "claude"}, home=expected_kb),
                GUIDANCE_COMPACT,
            )

        # 4. Codex user-prompt-submit strips full multi-line GUIDANCE without duplicating under SULDE_VERBOSE_GUIDANCE=1
        verbose_env = {**self.env, "SULDE_VERBOSE_GUIDANCE": "1"}
        codex_verbose = subprocess.run(
            [sys.executable, "-B", str(ROOT / "integrations/codex/plugins/sulde/scripts/user-prompt-submit.py")],
            input=json.dumps({"prompt": "你好", "cwd": str(self.project), "session_id": "codex-verb"}),
            env=verbose_env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
        )
        self.assertEqual(codex_verbose.returncode, 0, codex_verbose.stderr)
        ctx_verb = json.loads(codex_verbose.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(ctx_verb.count("[Sulde 主动确认协议 / advisory-v1]"), 1)
        self.assertEqual(ctx_verb.count("PreToolUse 提示发生在调用发起后"), 1)

        # 5. Codex session-start normalizes session_id from CODEX_THREAD_ID
        ss_spec = importlib.util.spec_from_file_location(
            "codex_ss_test_mod", ROOT / "integrations/codex/plugins/sulde/scripts/session-start.py",
        )
        assert ss_spec and ss_spec.loader
        adapter_common_spec = importlib.util.spec_from_file_location(
            "_adapter_common", ROOT / "integrations/codex/plugins/sulde/scripts/_adapter_common.py",
        )
        assert adapter_common_spec and adapter_common_spec.loader
        adapter_common_mod = importlib.util.module_from_spec(adapter_common_spec)
        with mock.patch.dict(sys.modules, {"_adapter_common": adapter_common_mod}):
            adapter_common_spec.loader.exec_module(adapter_common_mod)
            ss_mod = importlib.util.module_from_spec(ss_spec)
            ss_spec.loader.exec_module(ss_mod)
            with mock.patch.object(sys, "stdin", __import__("io").StringIO(json.dumps({"cwd": str(self.project)}))), \
                 mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "codex-ss-thread"}, clear=False):
                norm = ss_mod._payload()
        self.assertEqual(norm["session_id"], "codex-ss-thread")

    def test_session_brief_zero_git_subprocess_and_quiet_early_return(self) -> None:
        spec = importlib.util.spec_from_file_location("sulde_session_brief_test", ROOT / "hooks" / "lib" / "session_brief.py")
        assert spec and spec.loader
        brief_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(brief_mod)

        # 1. Unrelated repo with zero project signals: NO global candidate/fleet scan and NO git subprocess
        quiet_repo = self.base / "quiet-repo"
        quiet_repo.mkdir()
        with mock.patch.dict(os.environ, self.env, clear=False), \
             mock.patch.object(brief_mod, "_pending_candidates", side_effect=AssertionError("must not scan candidates")) as pc, \
             mock.patch.object(brief_mod, "_fleet_stalled", side_effect=AssertionError("must not scan fleet")) as fs, \
             mock.patch.object(subprocess, "run", side_effect=AssertionError("must not spawn git")):
            self.assertEqual(brief_mod.build(quiet_repo), "")
        pc.assert_not_called()
        fs.assert_not_called()

        # 2. Active git repo and linked worktree resolve project name purely via .git without subprocess
        main_repo = self.base / "canonical-proj"
        main_repo.mkdir()
        (main_repo / ".git").mkdir()
        (main_repo / ".codex-agent").mkdir()
        (main_repo / ".codex-agent" / "ACTIVE.md").write_text("- task-a | 进行中\n", encoding="utf-8")

        wt_repo = self.base / "wt-checkout"
        (wt_repo / "sub").mkdir(parents=True)
        wt_git_dir = main_repo / ".git" / "worktrees" / "wt-checkout"
        wt_git_dir.mkdir(parents=True)
        (wt_git_dir / "commondir").write_text("../..\n", encoding="utf-8")
        (wt_repo / ".git").write_text(f"gitdir: {wt_git_dir}\n", encoding="utf-8")
        (wt_repo / ".codex-agent").mkdir()
        (wt_repo / ".codex-agent" / "ACTIVE.md").write_text("- task-b | 进行中\n", encoding="utf-8")

        import sqlite3
        self.kb_home.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.kb_home / "memory.db") as conn:
            conn.execute("CREATE TABLE mem_entries (id INTEGER PRIMARY KEY, project TEXT, role TEXT, content TEXT, ts TEXT)")
            conn.execute("CREATE TABLE mem_edges (id INTEGER PRIMARY KEY, entry_id INTEGER, src TEXT, rel TEXT, dst TEXT, ts TEXT)")
            conn.execute(
                "INSERT INTO mem_entries VALUES (1, 'canonical-proj', 'assistant', 'Verified canonical brief from worktree subdir.', '2026-11-26T00:00:00Z')"
            )
            conn.commit()
        conn.close()

        with mock.patch.dict(os.environ, self.env, clear=False), \
             mock.patch.object(brief_mod, "_pending_candidates", return_value=2), \
             mock.patch.object(brief_mod, "_fleet_stalled", return_value=1), \
             mock.patch.object(subprocess, "run", side_effect=AssertionError("must not spawn git")):
            out_main = brief_mod.build(main_repo)
            out_wt = brief_mod.build(wt_repo)
            out_wt_sub = brief_mod.build(wt_repo / "sub")
        self.assertIn("项目 canonical-proj", out_main)
        self.assertIn("项目 canonical-proj", out_wt)
        self.assertIn("项目 canonical-proj", out_wt_sub)
        self.assertIn("Verified canonical brief", out_wt_sub)
        self.assertIn("候选2条·滞留1", out_wt)


if __name__ == "__main__":
    unittest.main()
