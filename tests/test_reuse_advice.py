"""Unit tests for Phase 4B edit-boundary structural hygiene probe in reuse_advice."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts/kb") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts/kb"))

import reuse_advice as advice  # noqa: E402


CLEAN_SHARED = """def normalize(values):
    return [str(v).strip().lower() for v in values if v is not None]
"""


def _giant_function(name: str = "monolith", body_lines: int = 160) -> str:
    lines = [f"def {name}(x):"]
    lines.extend(f"    v{i} = x + {i}" for i in range(body_lines))
    lines.append(f"    return v{body_lines - 1}")
    return "\n".join(lines) + "\n"


def _deep_nesting_function(name: str = "nested") -> str:
    return (
        f"def {name}(a, b, c, d, e, f):\n"
        '    if a' ':\n'
        "        for i in range(b):\n"
        '            while c' ':\n'
        '                if d' ':\n'
        '                    if e' ':\n'
        '                        if f' ':\n'
        "                            return i\n"
        "    return 0\n"
    )


class ReuseAdviceEditHygieneTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-edit-hygiene-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.project = self.base / "project"
        self.project.mkdir()
        self.env = {
            **os.environ,
            "HOME": str(self.base),
            "SULDE_HOME": str(self.base / "sulde-home"),
            "SULDE_KB_HOME": str(self.base / "kb"),
            "CODEX_HOME": str(self.base / "codex"),
            "SULDE_TEST_MODE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        self.patch_env = mock.patch.dict(os.environ, self.env, clear=False)
        self.patch_env.start()
        self.addCleanup(self.patch_env.stop)
        (self.project / "shared.py").write_text(CLEAN_SHARED, encoding="utf-8")
        self.seq = 0

    def _payload(self, *, tool_name: str, tool_input: dict | str, call_id: str | None = None) -> dict:
        if call_id is None:
            self.seq += 1
            call_id = f"call-{self.seq}"
        return {
            "client": "codex",
            "session_id": "hygiene-session",
            "call_id": call_id,
            "cwd": str(self.project),
            "tool_name": tool_name,
            "tool_input": tool_input,
        }

    def test_clean_small_file_emits_zero_hygiene_noise(self) -> None:
        clean_code = "from shared import normalize\n\ndef run(items):\n    return normalize(items)\n"
        payload = self._payload(
            tool_name="Write",
            tool_input={"file_path": "app.py", "content": clean_code},
        )
        pre = advice.optional_context("PreToolUse", payload)
        self.assertIn(advice.HEADER, pre)
        self.assertNotIn(advice.HYGIENE_HEADER, pre)
        (self.project / "app.py").write_text(clean_code, encoding="utf-8")
        post = advice.optional_context("PostToolUse", payload)
        self.assertNotIn(advice.HYGIENE_HEADER, post)

    def test_giant_function_triggers_pre_and_post_hygiene_advisory(self) -> None:
        big_code = "from shared import normalize\n\n" + _giant_function("huge_handler", 160)
        payload = self._payload(
            tool_name="Write",
            tool_input={"file_path": "service.py", "content": big_code},
        )
        pre = advice.optional_context("PreToolUse", payload)
        self.assertIn(advice.HYGIENE_HEADER, pre)
        self.assertIn("function_too_long", pre)
        self.assertIn("huge_handler", pre)
        self.assertIn('"shared.py":', pre)
        self.assertLessEqual(len(pre), 3000)

        (self.project / "service.py").write_text(big_code, encoding="utf-8")
        post = advice.optional_context("PostToolUse", payload)
        self.assertIn(advice.HYGIENE_HEADER, post)
        self.assertIn("function_too_long", post)
        self.assertIn("huge_handler", post)
        self.assertLessEqual(len(post), 3000)

    def test_deep_nesting_and_oversized_file_trigger_advisory(self) -> None:
        deep_code = _deep_nesting_function("too_deep")
        payload = self._payload(
            tool_name="Write",
            tool_input={"file_path": "deep.py", "content": deep_code},
        )
        pre = advice.optional_context("PreToolUse", payload)
        self.assertIn(advice.HYGIENE_HEADER, pre)
        self.assertIn("nesting_too_deep", pre)

        huge_file = "\n".join(f"CONST_{i} = {i}" for i in range(820)) + "\n"
        payload2 = self._payload(
            tool_name="Write",
            tool_input={"file_path": "long_mod.py", "content": huge_file},
        )
        pre2 = advice.optional_context("PreToolUse", payload2)
        self.assertIn(advice.HYGIENE_HEADER, pre2)
        self.assertIn("file_too_long", pre2)

    def test_forbidden_stitching_runpy_and_sys_path_insert_alert(self) -> None:
        bad_code = (
            "import runpy\n"
            "import sys\n"
            "from shared import normalize\n"
            "sys.path.insert(0, '/tmp/extra')\n"
            "def load():\n"
            "    return runpy.run_path('other.py'), normalize(['a'])\n"
        )
        patch = "*** Begin Patch\n*** Add File: loader.py\n" + "\n".join(f"+{ln}" for ln in bad_code.splitlines()) + "\n*** End Patch"
        payload = self._payload(tool_name="apply_patch", tool_input=patch)
        pre = advice.optional_context("PreToolUse", payload)
        self.assertIn(advice.HYGIENE_HEADER, pre)
        self.assertIn("forbidden_stitching", pre)
        self.assertIn("runpy.run_path", pre)
        self.assertIn("sys.path.insert", pre)
        self.assertIn('"shared.py":', pre)

    def test_duplicate_canonical_helpers_from_sulde_config(self) -> None:
        (self.project / ".sulde-config.yaml").write_text(
            "hygiene:\n  canonical_helpers:\n    kb_home: sulde.paths\n",
            encoding="utf-8",
        )
        # Non-owner redefinition -> alert
        dup_code = "def kb_home():\n    return '/tmp/copy'\n"
        dup_payload = self._payload(
            tool_name="Write",
            tool_input={"file_path": "pkg/helper_copy.py", "content": dup_code},
        )
        pre_dup = advice.optional_context("PreToolUse", dup_payload)
        self.assertIn(advice.HYGIENE_HEADER, pre_dup)
        self.assertIn("duplicate_helper", pre_dup)
        self.assertIn("kb_home", pre_dup)
        self.assertIn("sulde.paths", pre_dup)

        # Canonical owner -> zero hygiene alert
        owner_payload = self._payload(
            tool_name="Write",
            tool_input={"file_path": "sulde/paths.py", "content": dup_code},
        )
        pre_owner = advice.optional_context("PreToolUse", owner_payload)
        self.assertNotIn(advice.HYGIENE_HEADER, pre_owner)

    def test_latency_under_200ms(self) -> None:
        big_code = _giant_function("perf_check", 170)
        payload = self._payload(
            tool_name="Write",
            tool_input={"file_path": "perf.py", "content": big_code},
        )
        # Warm import once so test measures steady-state hook probe latency
        advice.optional_context("PreToolUse", payload)
        payload2 = self._payload(
            tool_name="Write",
            tool_input={"file_path": "perf2.py", "content": big_code},
        )
        started = time.monotonic()
        out = advice.optional_context("PreToolUse", payload2)
        elapsed_ms = (time.monotonic() - started) * 1000.0
        self.assertIn(advice.HYGIENE_HEADER, out)
        self.assertLess(elapsed_ms, 200.0, f"edit hygiene probe took {elapsed_ms:.1f}ms (>= 200ms)")

    def test_graceful_degradation_when_sulde_import_fails(self) -> None:
        bad_code = "import runpy\nfrom shared import normalize\nrunpy.run_path('x.py')\nnormalize(['a'])\n"
        payload = self._payload(
            tool_name="Write",
            tool_input={"file_path": "degraded.py", "content": bad_code},
        )
        with mock.patch.dict(sys.modules, {"sulde": None, "sulde.hygiene": None, "sulde.hygiene.structure": None}):
            out = advice.optional_context("PreToolUse", payload)
        self.assertIn(advice.HEADER, out)
        self.assertIn('"shared.py":', out)
        self.assertNotIn(advice.HYGIENE_HEADER, out)

    def test_pre_tool_use_hook_is_pure_advisory_never_blocks(self) -> None:
        bad_code = _giant_function("giant_hook_fn", 160)
        payload = self._payload(
            tool_name="Write",
            tool_input={"file_path": "hooked.py", "content": bad_code},
        )
        proc = subprocess.run(
            [sys.executable, "-B", str(ROOT / "hooks/pre_tool_use.py")],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self.env,
            timeout=5,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertNotIn("permissionDecision", proc.stdout)
        body = json.loads(proc.stdout)
        ctx = body["hookSpecificOutput"]["additionalContext"]
        self.assertIn(advice.HYGIENE_HEADER, ctx)
        self.assertIn("giant_hook_fn", ctx)

    def test_claude_edit_pre_and_codex_apply_patch_post_incremental_delta(self) -> None:
        # 1. Existing file with 1 pre-existing silent fallback + 2 test assertions
        legacy_src = "def old():\n    try:\n        go()\n    except Exception:\n        pass\n\ndef ok():\n    return 1\n"
        (self.project / "service.py").write_text(legacy_src, encoding="utf-8")

        # Claude Edit adding a clean line: must NOT re-alert on untouched legacy silent_fallback
        claude_clean = self._payload(
            tool_name="Edit",
            tool_input={"file_path": "service.py", "old_string": "return 1", "new_string": "return 2"},
        )
        claude_clean["client"] = "claude"
        pre_clean = advice.optional_context("PreToolUse", claude_clean)
        self.assertNotIn("silent_fallback", pre_clean)

        # Claude Edit adding a brand new silent_fallback -> PreToolUse alerts immediately
        claude_bad = self._payload(
            tool_name="Edit",
            tool_input={
                "file_path": "service.py",
                "old_string": "return 1",
                "new_string": "try:\n        return 1\n    except Exception:\n        return None",
            },
        )
        claude_bad["client"] = "claude"
        pre_bad = advice.optional_context("PreToolUse", claude_bad)
        self.assertIn(advice.HYGIENE_HEADER, pre_bad)
        self.assertIn("silent_fallback", pre_bad)
        self.assertIn("ok", pre_bad)

        # 2. Codex apply_patch Update File on a test file:
        # PreToolUse stores pre-snapshot & defers partial hunk checks; PostToolUse reads full disk file and catches weakening!
        test_before = "def test_calc():\n    assert 1 + 1 == 2\n    assert 2 + 2 == 4\n"
        test_after = "def test_calc():\n    assert 1 + 1 == 2\n"
        (self.project / "tests").mkdir(exist_ok=True)
        (self.project / "tests" / "test_calc.py").write_text(test_before, encoding="utf-8")
        patch = (
            "*** Begin Patch\n"
            "*** Update File: tests/test_calc.py\n"
            "@@\n"
            " def test_calc():\n"
            "     assert 1 + 1 == 2\n"
            "-    assert 2 + 2 == 4\n"
            "*** End Patch"
        )
        codex_payload = self._payload(tool_name="apply_patch", tool_input={"command": patch})
        pre_codex = advice.optional_context("PreToolUse", codex_payload)
        self.assertNotIn("test_assertion_weakened", pre_codex)
        # Host applies patch to disk, then PostToolUse runs
        (self.project / "tests" / "test_calc.py").write_text(test_after, encoding="utf-8")
        post_codex = advice.optional_context("PostToolUse", codex_payload)
        self.assertIn(advice.HYGIENE_HEADER, post_codex)
        self.assertIn("test_assertion_weakened", post_codex)

        # 3. hygiene_targets admits non-CODE files (manifests, rules, migration globs) & merge_codex_patch works
        self.assertEqual(
            advice.hygiene_targets({"tool_name": "Write", "tool_input": {"file_path": "pyproject.toml"}}, self.project),
            ["pyproject.toml"],
        )
        self.assertEqual(
            advice.hygiene_targets({"tool_name": "Write", "tool_input": {"file_path": "AGENTS.md"}}, self.project),
            ["AGENTS.md"],
        )
        merged = advice.merge_codex_patch(test_before, patch, "tests/test_calc.py")
        self.assertEqual(merged, test_after)

    def test_crlf_edit_replace_all_move_to_snapshot_no_truncation_and_missing_presnap_guard(self) -> None:
        # 1. CRLF existing + replace_all in Edit & MultiEdit
        crlf_src = "def old():\r\n    try:\r\n        go()\r\n    except Exception:\r\n        pass\r\n\r\nX = 1\r\nY = 1\r\n"
        (self.project / "crlf.py").write_bytes(crlf_src.encode("utf-8"))
        edit_p = self._payload(
            tool_name="Edit",
            tool_input={"file_path": "crlf.py", "old_string": "= 1", "new_string": "= 2", "replace_all": True},
        )
        edit_p["client"] = "claude"
        # Clean edit on CRLF file must NOT re-emit pre-existing silent_fallback
        self.assertNotIn("silent_fallback", advice.optional_context("PreToolUse", edit_p))

        # 2. Codex apply_patch Move to: snapshots source path before rename
        (self.project / "old_mod.py").write_text("def legacy():\n    try:\n        go()\n    except Exception:\n        pass\n", encoding="utf-8")
        mv_patch = "*** Begin Patch\n*** Update File: old_mod.py\n*** Move to: new_mod.py\n@@\n def legacy():\n     try:\n         go()\n     except Exception:\n         pass\n+X = 1\n*** End Patch"
        mv_payload = self._payload(tool_name="apply_patch", tool_input={"command": mv_patch})
        advice.optional_context("PreToolUse", mv_payload)
        (self.project / "old_mod.py").unlink()
        (self.project / "new_mod.py").write_text("def legacy():\n    try:\n        go()\n    except Exception:\n        pass\nX = 1\n", encoding="utf-8")
        mv_post = advice.optional_context("PostToolUse", mv_payload)
        self.assertNotIn("silent_fallback", mv_post)

        # 3. >48 findings file does NOT truncate snapshot metrics
        many = "\n".join(f"def f_{i}():\n    try:\n        x()\n    except Exception:\n        pass\n" for i in range(60))
        (self.project / "many.py").write_text(many, encoding="utf-8")
        p_many = self._payload(tool_name="Edit", tool_input={"file_path": "many.py", "old_string": "def f_59():", "new_string": "def f_59():\n    _ = 1"})
        p_many["client"] = "claude"
        self.assertNotIn("silent_fallback", advice.optional_context("PreToolUse", p_many))

        # 4. _trim_state_for_cache trims sent/non-pending before active pending; PostToolUse without pre_snap does not dump legacy findings
        state = {
            "pending": {"c_active": ["many.py"]},
            "sent": ["x" * 200] * 12,
            "hygiene_pre": {
                "c_stale": {"a.py": {"m": {f"stale{i:04d}": 1 for i in range(180)}}},
                "c_active": {"many.py": {"m": {f"actv{i:04d}": 1 for i in range(280)}}},
            },
        }
        advice._trim_state_for_cache(state)
        self.assertEqual(state["sent"], [])
        self.assertIn("c_active", state.get("hygiene_pre", {}))
        self.assertNotIn("c_stale", state.get("hygiene_pre", {}))

        from sulde.advisory.edit_hygiene import evaluate_edit_hygiene
        post_missing = evaluate_edit_hygiene("PostToolUse", p_many, self.project, ["many.py"], {}, state={"hygiene_pre": {}}, call_id="lost-call")
        self.assertEqual(post_missing, "")

        # 5. symlink_unsafe_path_eq live in edit_hygiene
        sym_hint = evaluate_edit_hygiene(
            "PreToolUse",
            {"tool_name": "Write", "tool_input": {"file_path": "check_path.py", "content": "def eq(root_dir, target_path):\n    return target_path == root_dir\n"}},
            self.project, ["check_path.py"], {},
        )
        self.assertIn("symlink_unsafe_path_eq", sym_hint)

    def test_edit_hygiene_path_guard_and_checkpoint_hint_security_boundaries(self) -> None:
        from sulde.advisory.checkpoint_hint import (
            MAX_CHECKPOINT_BYTES,
            _extract_target,
            _is_write_failure,
            continuation_hint,
            record_write_checkpoint,
        )
        from sulde.advisory.edit_hygiene import _read_disk_text, _safe_rel, hygiene_targets
        from sulde.platform.path_guard import (
            has_symlink_ancestor,
            is_reparse_or_symlink,
            open_regular_lock,
            safe_relative_under,
        )

        # 1. Reject Windows drive-relative, root-relative, traversal, NUL, and .git in edit_hygiene & path_guard
        for bad in ("", "a\x00b.py", "C:outside.py", "/etc/passwd", r"\Windows\win.ini", "../outside.py", ".git/config"):
            with self.subTest(bad=bad):
                self.assertIsNone(safe_relative_under(bad, self.project))
                self.assertIsNone(_safe_rel(bad, self.project))
                self.assertEqual(
                    hygiene_targets({"tool_name": "Write", "tool_input": {"file_path": bad}}, self.project),
                    [],
                )

        # 2. Symlink and Windows junction refusal in path_guard and _read_disk_text
        outside_dir = self.base / "outside_dir"
        outside_dir.mkdir()
        (outside_dir / "secret.py").write_text("SECRET = 1\n", encoding="utf-8")
        sym_sub = self.project / "sym_sub"
        sym_created = False
        try:
            sym_sub.symlink_to(outside_dir, target_is_directory=True)
            sym_created = True
        except OSError:
            pass
        if sym_created:
            self.assertTrue(is_reparse_or_symlink(sym_sub))
            self.assertTrue(has_symlink_ancestor(sym_sub / "secret.py", stop_at=self.project))
            self.assertIsNone(safe_relative_under("sym_sub/secret.py", self.project))
            self.assertIsNone(_read_disk_text(self.project, "sym_sub/secret.py"))

        if os.name == "nt":
            import _winapi
            junc = self.project / "junc_sub"
            try:
                _winapi.CreateJunction(str(outside_dir), str(junc))
            except OSError:
                pass
            else:
                self.assertTrue(is_reparse_or_symlink(junc))
                self.assertTrue(has_symlink_ancestor(junc / "secret.py", stop_at=self.project))
                self.assertIsNone(safe_relative_under("junc_sub/secret.py", self.project))
                self.assertIsNone(_read_disk_text(self.project, "junc_sub/secret.py"))

            # Also verify Windows FILE_ATTRIBUTE_REPARSE_POINT detection deterministically
            reparse_dir = self.project / "reparse_sub"
            (reparse_dir).mkdir()
            (reparse_dir / "a.py").write_text("X = 1\n", encoding="utf-8")
            import stat
            from types import SimpleNamespace
            orig_lstat = Path.lstat

            def fake_lstat(p_self, *args, **kwargs):
                if p_self == reparse_dir:
                    return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
                return orig_lstat(p_self, *args, **kwargs)

            with mock.patch.object(Path, "lstat", fake_lstat):
                self.assertTrue(is_reparse_or_symlink(reparse_dir))
                self.assertTrue(has_symlink_ancestor(reparse_dir / "a.py", stop_at=self.project))
                self.assertIsNone(safe_relative_under("reparse_sub/a.py", self.project))
                self.assertIsNone(_read_disk_text(self.project, "reparse_sub/a.py"))

        lock_f = self.base / "safe.lock"
        with open_regular_lock(lock_f, stop_at=self.base) as fh:
            self.assertFalse(fh.closed)

        # 3. checkpoint_hint: cross-cwd isolation, traversal refusal, oversized JSON refusal
        kb = Path(self.env["SULDE_KB_HOME"])
        cwd_a = self.base / "proj_a"
        cwd_b = self.base / "proj_b"
        cwd_a.mkdir()
        cwd_b.mkdir()
        (self.base / "outside_ckpt.py").write_text("X = 1\n", encoding="utf-8")
        record_write_checkpoint(
            "PostToolUseFailure",
            {"session_id": "s-trav", "tool_name": "Write", "cwd": str(cwd_a), "tool_input": {"file_path": "../outside_ckpt.py"}},
            home=kb,
        )
        self.assertEqual(continuation_hint({"session_id": "s-trav", "cwd": str(cwd_b), "prompt": "继续"}, home=kb), "")

        record_write_checkpoint(
            "PostToolUseFailure",
            {"session_id": "s-cwd", "tool_name": "Write", "cwd": str(cwd_a), "tool_input": {"file_path": "a.py"}},
            home=kb,
        )
        # Wrong cwd must neither show hint nor clear proj_a's checkpoint
        self.assertEqual(continuation_hint({"session_id": "s-cwd", "cwd": str(cwd_b), "prompt": "继续"}, home=kb), "")
        record_write_checkpoint(
            "PostToolUse",
            {"session_id": "s-cwd", "tool_name": "Write", "cwd": str(cwd_b), "tool_input": {"file_path": "a.py"}},
            home=kb,
        )
        self.assertIn("a.py", continuation_hint({"session_id": "s-cwd", "cwd": str(cwd_a), "prompt": "继续"}, home=kb))

        # Oversized checkpoint JSON is ignored safely
        import hashlib
        ckpt_file = kb / "advisory" / "checkpoints" / f"{hashlib.sha256(b's-big').hexdigest()}.json"
        ckpt_file.parent.mkdir(parents=True, exist_ok=True)
        ckpt_file.write_text('{"target":"a.py","cwd":"' + str(cwd_a).replace("\\", "\\\\") + '","pad":"' + ("x" * (MAX_CHECKPOINT_BYTES + 64)) + '"}', encoding="utf-8")
        self.assertEqual(continuation_hint({"session_id": "s-big", "cwd": str(cwd_a), "prompt": "继续"}, home=kb), "")

        # 4. checkpoint_hint Codex raw-string tool_input, multi-file patch, and success=False/status=error
        raw_patch = "*** Begin Patch\n*** Add File: one.py\n+a = 1\n*** Add File: two.py\n+b = 2\n*** End Patch"
        self.assertEqual(_extract_target({"tool_name": "apply_patch", "tool_input": raw_patch}), "one.py")
        self.assertTrue(_is_write_failure("PostToolUse", {"success": False}))
        self.assertTrue(_is_write_failure("PostToolUse", {"status": "error"}))
        record_write_checkpoint(
            "PostToolUse",
            {"session_id": "s-multi", "tool_name": "apply_patch", "cwd": str(cwd_a), "tool_input": raw_patch, "status": "error"},
            home=kb,
        )
        hint_multi = continuation_hint({"session_id": "s-multi", "cwd": str(cwd_a), "prompt": "继续"}, home=kb)
        self.assertIn("one.py", hint_multi)
        self.assertIn("2个文件", hint_multi)
        # Completing one.py keeps two.py pending; completing two.py clears checkpoint
        (cwd_a / "one.py").write_text("a = 1\n", encoding="utf-8")
        record_write_checkpoint(
            "PostToolUse",
            {"session_id": "s-multi", "tool_name": "Write", "cwd": str(cwd_a), "tool_input": {"file_path": "one.py"}},
            home=kb,
        )
        hint_rem = continuation_hint({"session_id": "s-multi", "cwd": str(cwd_a), "prompt": "继续"}, home=kb)
        self.assertIn("two.py", hint_rem)
        self.assertNotIn("one.py", hint_rem)
        (cwd_a / "two.py").write_text("b = 2\n", encoding="utf-8")
        self.assertEqual(continuation_hint({"session_id": "s-multi", "cwd": str(cwd_a), "prompt": "继续"}, home=kb), "")


if __name__ == "__main__":
    unittest.main()
