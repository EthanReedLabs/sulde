"""Unit tests for sulde.advisory.rework_guard (CASE 03 3-round rework circuit breaker)."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from sulde.advisory.rework_guard import (
    classify_command,
    extract_command_outcome,
    normalize_shell_command,
    observe_tool_event,
)

ROOT = Path(__file__).resolve().parents[1]


class ReworkGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-rework-")
        self.addCleanup(self.tmp.cleanup)
        self.kb_home = Path(self.tmp.name).resolve() / "kb"

    def test_pipe_masking_readonly_and_dual_host_outcome_extraction(self) -> None:
        # Unprotected pipe exiting 0 -> unknown (prevents pytest | tee from falsely clearing streak)
        p_pipe = {"tool_name": "Bash", "tool_input": {"command": "pytest tests/test_a.py | tee out.log"}, "tool_response": {"exit_code": 0}}
        self.assertEqual(extract_command_outcome("PostToolUse", p_pipe), "unknown")

        # Protected pipe with pipefail exiting 0 -> passed
        p_pipefail = {"tool_name": "Bash", "tool_input": {"command": "set -o pipefail; pytest tests/test_a.py | tee out.log"}, "tool_response": {"exit_code": 0}}
        self.assertEqual(extract_command_outcome("PostToolUse", p_pipefail), "passed")

        # Wrapped cd && env + Codex native exit header
        codex_fail = {
            "tool_name": "exec_command",
            "tool_input": {"cmd": "cd /repo && PYTHONDONTWRITEBYTECODE=1 pytest tests/test_a.py"},
            "tool_response": "Chunk ID: abcd12\nWall time: 0.4 seconds\nProcess exited with code 1\nOutput:\nFAILED\n",
        }
        self.assertEqual(extract_command_outcome("PostToolUse", codex_fail), "failed")
        _, toks, _ = normalize_shell_command(codex_fail["tool_input"]["cmd"])
        self.assertEqual(classify_command(toks)[0], "verify")

        # Arbitrary printed stdout without native header -> unknown
        fake_stdout = {
            "tool_name": "exec_command",
            "tool_input": {"cmd": "pytest"},
            "tool_response": "Process exited with code 1\nprinted text only",
        }
        self.assertEqual(extract_command_outcome("PostToolUse", fake_stdout), "unknown")

        # Claude PostToolUseFailure -> failed
        claude_fail = {"tool_name": "Bash", "tool_input": {"command": "pytest"}, "error": "exit 1"}
        self.assertEqual(extract_command_outcome("PostToolUseFailure", claude_fail), "failed")

    def test_readonly_and_pipe_never_corrupt_streak_and_3_rounds_trip_breaker(self) -> None:
        sid = "rework-sess-1"
        edit_ev = {"session_id": sid, "tool_name": "Edit", "tool_input": {"file_path": "src/app.py"}}
        fail_ev = {"session_id": sid, "tool_name": "Bash", "tool_input": {"command": "pytest tests/test_app.py"}, "tool_response": {"exit_code": 1}}
        git_status = {"session_id": sid, "tool_name": "Bash", "tool_input": {"command": "git status"}, "tool_response": {"exit_code": 0}}
        grep_miss = {"session_id": sid, "tool_name": "Bash", "tool_input": {"command": "grep foo src/app.py"}, "tool_response": {"exit_code": 1}}
        piped_zero = {"session_id": sid, "tool_name": "Bash", "tool_input": {"command": "pytest tests/test_app.py | tee log"}, "tool_response": {"exit_code": 0}}
        pass_ev = {"session_id": sid, "tool_name": "Bash", "tool_input": {"command": "pytest tests/test_app.py"}, "tool_response": {"exit_code": 0}}

        # Round 1 & 2: no alert yet
        self.assertEqual(observe_tool_event("PostToolUse", edit_ev, home=self.kb_home), "")
        self.assertEqual(observe_tool_event("PostToolUse", fail_ev, home=self.kb_home), "")
        # Read-only git status (0) must NOT reset fail_streak; grep (1) must NOT inflate; piped pytest|tee (0) must NOT reset!
        self.assertEqual(observe_tool_event("PostToolUse", git_status, home=self.kb_home), "")
        self.assertEqual(observe_tool_event("PostToolUse", grep_miss, home=self.kb_home), "")
        self.assertEqual(observe_tool_event("PostToolUse", piped_zero, home=self.kb_home), "")
        self.assertEqual(observe_tool_event("PostToolUse", edit_ev, home=self.kb_home), "")
        self.assertEqual(observe_tool_event("PostToolUse", fail_ev, home=self.kb_home), "")

        # Round 3: edit_streak==3 and fail_streak==3 on 1 file -> trips circuit breaker!
        self.assertEqual(observe_tool_event("PostToolUse", edit_ev, home=self.kb_home), "")
        hint = observe_tool_event("PostToolUse", fail_ev, home=self.kb_home)
        self.assertIn("返工熔断提示", hint)
        self.assertLessEqual(len(hint), 220)

        # Cooldown suppresses immediate next repeat
        self.assertEqual(observe_tool_event("PostToolUse", fail_ev, home=self.kb_home), "")

        # Passing test clears streak
        self.assertEqual(observe_tool_event("PostToolUse", pass_ev, home=self.kb_home), "")
        self.assertEqual(observe_tool_event("PostToolUse", fail_ev, home=self.kb_home), "")

    def test_lock_contention_degrades_silently_without_blocking(self) -> None:
        fail_ev = {"session_id": "locked", "tool_name": "Bash", "tool_input": {"command": "pytest"}, "tool_response": {"exit_code": 1}}
        with mock.patch("sulde.advisory.rework_guard.lock_exclusive_nonblocking", side_effect=BlockingIOError("busy")):
            self.assertEqual(observe_tool_event("PostToolUse", fail_ev, home=self.kb_home), "")

    def test_pipefail_filename_does_not_bypass_pipe_mask_and_preamble_unwraps(self) -> None:
        # Filename containing 'pipefail' must NOT disable pipe-masking protection
        pipe_filename = {
            "tool_name": "Bash",
            "tool_input": {"command": "pytest tests/test_pipefail.py | tee log"},
            "tool_response": {"exit_code": 0},
        }
        self.assertEqual(extract_command_outcome("PostToolUse", pipe_filename), "unknown")

        # Leading shell preamble statements unwrap so pytest is classified as verify
        _, toks, unprot = normalize_shell_command("set -o pipefail; pytest tests/test_a.py | tee out.log")
        self.assertEqual(toks[:2], ["pytest", "tests/test_a.py"])
        self.assertFalse(unprot)
        self.assertEqual(classify_command(toks)[0], "verify")

        _, toks2, unprot2 = normalize_shell_command('export FOO=1 && unset BAR; source .venv/bin/activate && pytest -k "foo|bar"')
        self.assertEqual(toks2, ["pytest", "-k", "foo|bar"])
        self.assertFalse(unprot2)
        self.assertEqual(classify_command(toks2)[0], "verify")

        # Subshell wrapper piped to tee unwraps inner verify command AND flags unprotected pipe
        _, toks3, unprot3 = normalize_shell_command('bash -lc "pytest tests/test_a.py" | tee out.log')
        self.assertEqual(toks3, ["pytest", "tests/test_a.py"])
        self.assertTrue(unprot3)
        self.assertEqual(
            extract_command_outcome(
                "PostToolUse",
                {"tool_name": "Bash", "tool_input": {"command": 'bash -lc "pytest tests/test_a.py" | tee out.log'}, "tool_response": {"exit_code": 0}},
            ),
            "unknown",
        )

    def test_write_targets_crlf_none_command_and_corrupted_state_json_recovery(self) -> None:
        sid = "corrupt-state-sess"
        state_file = self.kb_home / "advisory" / "rework" / f"{hashlib.sha256(sid.encode('utf-8')).hexdigest()}.json"
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(
            json.dumps({"turn": None, "active_files": 42, "edit_streak": "bad", "fail_streaks": ["bad"], "last_alert_turn": True}),
            encoding="utf-8",
        )
        patch_ev = {
            "session_id": sid,
            "tool_name": "apply_patch",
            "tool_input": {"command": None, "patch": "*** Begin Patch\r\n*** Update File: src/app.py\r\n@@\r\n*** End Patch\r\n"},
        }
        self.assertEqual(observe_tool_event("PostToolUse", patch_ev, home=self.kb_home), "")
        healed = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertEqual(healed["active_files"], ["src/app.py"])
        self.assertEqual(healed["edit_streak"], 1)
        self.assertEqual(healed["turn"], 1)

    def test_windows_backslash_quoted_pipefail_wrapper_unwrapping_and_symlink_lock(self) -> None:
        # 1. Windows backslash paths preserved (no POSIX escape eating \S or \t)
        _, win_toks, win_unprot = normalize_shell_command(
            r".venv\Scripts\python.exe -m pytest tests\test_a.py"
        )
        self.assertEqual(win_toks, [r".venv\Scripts\python.exe", "-m", "pytest", r"tests\test_a.py"])
        self.assertFalse(win_unprot)
        self.assertEqual(classify_command(win_toks), ("verify", "python -m pytest"))

        _, win_q_toks, _ = normalize_shell_command(
            '"C' ':\\Program Files\\Python313\\python.exe" -m pytest "tests\\my test.py"'
        )
        self.assertEqual(
            win_q_toks,
            ['C' ':\\Program Files\\Python313\\python.exe', "-m", "pytest", r"tests\my test.py"],
        )
        self.assertEqual(classify_command(win_q_toks), ("verify", "python -m pytest"))

        # 2. Quoted 'set -o pipefail' MUST NOT disable pipe masking on the outer pipeline
        for cmd in (
            'bash -lc "set -o pipefail; pytest" | tee log',
            'bash -lc " set -o pipefail; pytest" | tee log',
            'echo "set -o pipefail" && pytest | tee log',
            'echo " set -o pipefail" && pytest | tee log',
            "set -o pipefail; set +o pipefail; pytest | tee log",
        ):
            with self.subTest(cmd=cmd):
                self.assertEqual(
                    extract_command_outcome(
                        "PostToolUse",
                        {"tool_name": "Bash", "tool_input": {"command": cmd}, "tool_response": {"exit_code": 0}},
                    ),
                    "unknown",
                )

        # 3. Shell wrapper unwrapping with chained operators and -o <opt>
        _, toks_chain, unprot_chain = normalize_shell_command('bash -lc "pytest" && echo "done"')
        self.assertEqual(toks_chain, ["pytest"])
        self.assertFalse(unprot_chain)
        self.assertEqual(classify_command(toks_chain), ("verify", "pytest"))

        _, toks_opt, unprot_opt = normalize_shell_command('bash -o pipefail -c "pytest"')
        self.assertEqual(toks_opt, ["pytest"])
        self.assertFalse(unprot_opt)
        self.assertEqual(classify_command(toks_opt), ("verify", "pytest"))

        _, toks_combined_opt, unprot_combined_opt = normalize_shell_command('bash -eo pipefail -c "pytest"')
        self.assertEqual(toks_combined_opt, ["pytest"])
        self.assertFalse(unprot_combined_opt)
        self.assertEqual(classify_command(toks_combined_opt), ("verify", "pytest"))

        _, toks_combined_pipe, unprot_combined_pipe = normalize_shell_command('bash -euo pipefail -c "pytest | tee log"')
        self.assertEqual(toks_combined_pipe, ["pytest"])
        self.assertFalse(unprot_combined_pipe)

        _, toks_plus_opt, unprot_plus_opt = normalize_shell_command('bash +eo pipefail -c "pytest | tee log"')
        self.assertEqual(toks_plus_opt, ["pytest"])
        self.assertTrue(unprot_plus_opt)

        _, toks_inner_pipe, unprot_inner_pipe = normalize_shell_command('bash -o pipefail -c "pytest | tee log"')
        self.assertEqual(toks_inner_pipe, ["pytest"])
        self.assertFalse(unprot_inner_pipe)

        # 4. Symlinked lock path degrades silently without touching target
        outside_lock = Path(self.tmp.name).resolve() / "outside.txt"
        outside_lock.write_text("KEEP", encoding="utf-8")
        sid = "sym-lock-sess"
        digest = hashlib.sha256(sid.encode("utf-8")).hexdigest()
        lock_path = self.kb_home / "advisory" / "rework" / f"{digest}.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            lock_path.symlink_to(outside_lock)
        except OSError:
            pass
        else:
            ev = {"session_id": sid, "tool_name": "Bash", "tool_input": {"command": "pytest"}, "tool_response": {"exit_code": 1}}
            self.assertEqual(observe_tool_event("PostToolUse", ev, home=self.kb_home), "")
            self.assertEqual(outside_lock.read_text(encoding="utf-8"), "KEEP")

    def test_fail_streak_4_without_edits_and_live_post_tool_use_hook_entry(self) -> None:
        # 4 consecutive verify failures on distinct/no edits trips at 4th failure
        sid = "fail-streak-4"
        fail_ev = {"session_id": sid, "tool_name": "Bash", "tool_input": {"command": "pytest"}, "tool_response": {"exit_code": 1}}
        for idx in range(3):
            self.assertEqual(observe_tool_event("PostToolUse", fail_ev, home=self.kb_home), "", f"round {idx + 1}")
        hint4 = observe_tool_event("PostToolUse", fail_ev, home=self.kb_home)
        self.assertIn("返工熔断提示", hint4)
        self.assertIn("验证连续失败(4次)", hint4)

        # Live hooks/post_tool_use.py integration across 3 edit+fail rounds
        base = Path(self.tmp.name).resolve()
        env = {
            **os.environ,
            "HOME": str(base),
            "USERPROFILE": str(base),
            "SULDE_HOME": str(base / "sulde_home"),
            "SULDE_KB_HOME": str(self.kb_home),
            "CODEX_HOME": str(base / "codex_home"),
            "SULDE_SOURCE_ROOT": str(ROOT),
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUTF8": "1",
        }
        hook_sid = "live-hook-rework-1"
        proj = base / "proj"
        proj.mkdir(exist_ok=True)
        (proj / "app.py").write_text("X = 1\n", encoding="utf-8")
        events = [
            {"session_id": hook_sid, "cwd": str(proj), "tool_name": "Edit", "tool_input": {"file_path": "app.py"}},
            {"session_id": hook_sid, "cwd": str(proj), "tool_name": "Bash", "tool_input": {"command": "pytest"}, "tool_response": {"exit_code": 1}},
        ] * 3
        last_out = ""
        for idx, ev in enumerate(events):
            proc = subprocess.run(
                [sys.executable, "-B", str(ROOT / "hooks" / "post_tool_use.py")],
                input=json.dumps({**ev, "call_id": f"c-{idx}"}),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertNotIn("permissionDecision", proc.stdout)
            last_out = proc.stdout
        parsed = json.loads(last_out)
        ctx = parsed["hookSpecificOutput"]["additionalContext"]
        self.assertIn("返工熔断提示", ctx)


if __name__ == "__main__":
    unittest.main()
