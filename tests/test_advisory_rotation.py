"""Boundary injection before entry/regression: preserve history and native authority."""
from contextlib import redirect_stderr
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

SOURCE = Path(os.environ.get("SULDE_DIAGNOSTICS_SOURCE_ROOT", str(Path(__file__).resolve().parents[1])))
CAP = 4 * 1024 * 1024


class AdvisoryRotationTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(SOURCE / "scripts/kb"))
        spec = importlib.util.spec_from_file_location("rotation_advice", SOURCE / "scripts/kb/guardian_advisory.py")
        self.advice = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.advice)
        self.temp = tempfile.TemporaryDirectory(prefix="sulde-advisory-rotation-")
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name).resolve()
        self.directory = self.home / "advisory"
        self.directory.mkdir()
        self.log = self.directory / "observations.jsonl"

    def seed(self, size=CAP):
        head, tail = b'{"history":"', b'"}\n'
        raw = head + b"x" * (size - len(head) - len(tail)) + tail
        self.log.write_bytes(raw)
        return raw

    def observe(self, event="skill-start", **payload):
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            self.advice.observe(payload, event, home=self.home)
        return stderr.getvalue()

    def assert_archived(self, raw):
        archives = list(self.directory.glob("observations.*.jsonl"))
        self.assertEqual(len(archives), 1)
        self.assertEqual(archives[0].read_bytes(), raw)
        return archives[0]

    def test_normal_append_preserves_redaction_and_metadata_contract(self):
        self.assertEqual(self.observe(session_id="one", call_id="a", tool_input={"secret": "private"}), "")
        self.assertEqual(self.observe(session_id="two", call_id="b"), "")
        rows = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1]["call_sha256"], hashlib.sha256(b"b").hexdigest())
        for row in rows:
            self.assertIs(row["authorizing"], False)
            self.assertIs(row["effect_verified"], False)
            self.assertIs(row["human_approval_observed"], False)
        self.assertNotIn("private", self.log.read_text())

    def test_full_and_near_full_log_preserve_bytes_and_keep_recording(self):
        for size in (CAP, CAP - 10):
            with self.subTest(size=size):
                for path in self.directory.iterdir():
                    path.unlink()
                raw = self.seed(size)
                self.assertNotIn("unavailable", self.observe(call_id="new"))
                old = self.assert_archived(raw)
                old_digest = hashlib.sha256(old.read_bytes()).hexdigest()
                rows = [json.loads(line) for line in self.log.read_text().splitlines()]
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["call_sha256"], hashlib.sha256(b"new").hexdigest())
                self.observe(call_id="next")
                self.assertEqual(len(self.log.read_text().splitlines()), 2)
                self.assertEqual(hashlib.sha256(old.read_bytes()).hexdigest(), old_digest)

    def test_unfinished_tail_is_preserved_instead_of_joining_next_row(self):
        raw = b'{"old":"interrupted'
        self.log.write_bytes(raw)
        self.assertNotIn("unavailable", self.observe(call_id="after-interruption"))
        self.assert_archived(raw)
        self.assertEqual(json.loads(self.log.read_text())["call_sha256"],
                         hashlib.sha256(b"after-interruption").hexdigest())

    @unittest.skipIf(os.name == "nt", "POSIX archive/lock rotation; native Windows uses pinned bounded append")
    def test_archive_failure_keeps_original_and_later_append_recovers(self):
        raw = self.seed()
        with mock.patch.object(self.advice.os, "link", side_effect=OSError("archive unavailable")):
            self.assertIn("advisory_observation_unavailable", self.observe())
        self.assertEqual(self.log.read_bytes(), raw)
        self.assertNotIn("unavailable", self.observe(call_id="recovered"))
        self.assert_archived(raw)
        self.assertEqual(len(self.log.read_text().splitlines()), 1)

    def test_short_write_is_retained_then_next_observation_recovers(self):
        write = self.advice.os.write
        def partial(fd, raw):
            return write(fd, raw[:10])
        with mock.patch.object(self.advice.os, "write", side_effect=partial):
            self.assertIn("unavailable", self.observe(call_id="partial"))
        raw = self.log.read_bytes()
        self.assertEqual(len(raw), 10)
        self.assertNotIn("unavailable", self.observe(call_id="next"))
        self.assert_archived(raw)
        self.assertEqual(json.loads(self.log.read_text())["call_sha256"], hashlib.sha256(b"next").hexdigest())

    @unittest.skipIf(os.name == "nt", "POSIX archive/lock rotation; native Windows uses pinned bounded append")
    def test_interruption_after_archive_link_retains_history_and_can_resume(self):
        raw = self.seed()
        unlink = Path.unlink
        def fail_source(path, *args, **kwargs):
            if path == self.log:
                raise OSError("interrupted before source unlink")
            return unlink(path, *args, **kwargs)
        with mock.patch.object(Path, "unlink", fail_source):
            self.assertIn("unavailable", self.observe(call_id="interrupted"))
        self.assertEqual(self.log.read_bytes(), raw)
        self.assert_archived(raw)
        self.assertNotIn("unavailable", self.observe(call_id="resumed"))
        archives = list(self.directory.glob("observations.*.jsonl"))
        self.assertEqual(len(archives), 2)
        self.assertTrue(all(path.read_bytes() == raw for path in archives))
        self.assertEqual(len(self.log.read_text().splitlines()), 1)

    @unittest.skipIf(os.name == "nt", "POSIX archive/lock rotation; native Windows uses pinned bounded append")
    def test_interruption_after_rotation_keeps_archive_and_next_call_recovers(self):
        raw = self.seed()
        opened = self.advice.os.open
        def fail_new(path, flags, *args, **kwargs):
            if Path(path) == self.log and flags & os.O_WRONLY:
                raise PermissionError("new file temporarily unavailable")
            return opened(path, flags, *args, **kwargs)
        with mock.patch.object(self.advice.os, "open", side_effect=fail_new):
            self.assertIn("unavailable", self.observe(call_id="interrupted"))
        self.assertFalse(self.log.exists())
        self.assert_archived(raw)
        self.assertNotIn("unavailable", self.observe(call_id="resumed"))
        self.assertEqual(len(self.log.read_text().splitlines()), 1)

    @unittest.skipIf(os.name == "nt", "POSIX archive/lock rotation; native Windows uses pinned bounded append")
    def test_shorter_record_after_interrupted_rotation_cannot_mutate_archive(self):
        raw = self.seed(CAP - 600)
        unlink = Path.unlink
        def fail_source(path, *args, **kwargs):
            if path == self.log:
                raise OSError("interrupted before unlink")
            return unlink(path, *args, **kwargs)
        stderr = io.StringIO()
        with mock.patch.object(Path, "unlink", fail_source), redirect_stderr(stderr):
            self.advice.observe({"call_id": "long"}, "skill-start", ["x" * 700], home=self.home)
        self.assertIn("unavailable", stderr.getvalue())
        old = self.assert_archived(raw)
        self.assertEqual(old.stat().st_nlink, 2)
        self.assertNotIn("unavailable", self.observe(call_id="short"))
        self.assertEqual(old.read_bytes(), raw)
        self.assertEqual(len(self.log.read_text().splitlines()), 1)

    @unittest.skipIf(os.name == "nt", "POSIX link/FIFO injection")
    def test_unsafe_log_and_lock_are_not_followed_or_waited_on(self):
        target = self.home / "target"
        target.write_text("unchanged")
        for name in ("observations.jsonl", ".observations.lock"):
            with self.subTest(name=name):
                path = self.directory / name
                if path.exists() or path.is_symlink():
                    path.unlink()
                path.symlink_to(target)
                self.assertIn("unavailable", self.observe())
                self.assertEqual(target.read_text(), "unchanged")
                path.unlink()
        if self.log.exists():
            self.log.unlink()
        os.mkfifo(self.log)
        started = time.monotonic()
        self.assertIn("unavailable", self.observe())
        self.assertLess(time.monotonic() - started, 0.5)

    def test_log_failure_does_not_skip_independent_host_observation(self):
        self.log.mkdir()
        with mock.patch("host_capabilities.record_hook_delivery", return_value=True) as delivery:
            stderr = self.observe(event="PreToolUse", client="codex", call_id="x")
        self.assertIn("advisory_observation_unavailable", stderr)
        delivery.assert_called_once()

    def test_busy_lock_is_nonblocking_and_next_observation_can_resume(self):
        from file_lock import lock_exclusive_nonblocking, unlock
        with (self.directory / ".observations.lock").open("w+") as guard:
            lock_exclusive_nonblocking(guard)
            try:
                started = time.monotonic()
                self.assertIn("unavailable", self.observe(call_id="busy"))
                self.assertLess(time.monotonic() - started, 0.25)
                self.assertFalse(self.log.exists())
            finally:
                unlock(guard)
        self.assertNotIn("unavailable", self.observe(call_id="resumed"))
        self.assertEqual(len(self.log.read_text().splitlines()), 1)

    @unittest.skipIf(os.name == "nt", "POSIX directory permissions")
    def test_read_only_directory_is_reported_and_recovery_keeps_history(self):
        raw = self.seed()
        self.directory.chmod(0o500)
        try:
            self.assertIn("unavailable", self.observe(call_id="readonly"))
            self.assertEqual(self.log.read_bytes(), raw)
        finally:
            self.directory.chmod(0o700)
        self.assertNotIn("unavailable", self.observe(call_id="resumed"))
        self.assert_archived(raw)

    def test_concurrent_rotation_accounts_for_records_or_visible_contention(self):
        raw = self.seed()
        code = ("import sys;sys.path.insert(0,sys.argv[1]);from pathlib import Path;"
                "import guardian_advisory as a;"
                "a.observe({'call_id':sys.argv[3]},'skill-start',home=Path(sys.argv[2]))")
        children = [subprocess.Popen([sys.executable, "-B", "-c", code,
                     str(SOURCE / "scripts/kb"), str(self.home), str(index)],
                     stdout=subprocess.PIPE, stderr=subprocess.PIPE) for index in range(8)]
        self.addCleanup(lambda: [child.kill() for child in children if child.poll() is None])
        failures = 0
        for child in children:
            out, err = child.communicate(timeout=5)
            self.assertEqual(child.returncode, 0, err)
            self.assertEqual(out, b"")
            failures += int(b"advisory_observation_unavailable" in err)
        self.assert_archived(raw)
        rows = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual(len({row["call_sha256"] for row in rows}), len(rows))
        self.assertEqual(len(rows) + failures, len(children))
        self.assertGreater(len(rows), 0)


class AdvisoryEntryTests(unittest.TestCase):
    def test_full_log_through_declared_host_owners_and_skill_entry(self):
        with tempfile.TemporaryDirectory(prefix="sulde-rotation-entry-") as temp:
            root = Path(temp).resolve()
            home = root / "kb"
            directory = home / "advisory"
            directory.mkdir(parents=True)
            log = directory / "observations.jsonl"
            raw = b" " * (CAP - 1) + b"\n"
            log.write_bytes(raw)
            skill = root / "SKILL.md"
            skill.write_text("# Fixture instruction\n")
            env = {**os.environ, "HOME": str(root / "user"), "SULDE_KB_HOME": str(home),
                   "SULDE_HOME": str(root / "sulde"), "CODEX_HOME": str(root / "codex"),
                   "CLAUDE_CONFIG_DIR": str(root / "claude"), "CLAUDE_PLUGIN_ROOT": str(SOURCE),
                   "SULDE_SOURCE_ROOT": str(SOURCE), "SULDE_ACTIVE_RUNTIME_ROOT": str(SOURCE),
                   "SULDE_TEST_MODE": "1", "PYTHONDONTWRITEBYTECODE": "1"}
            for key in ("SULDE_INTENT_CONTRACT", "SULDE_INTENT_ID", "CODEX_THREAD_ID", "CLAUDE_SESSION_ID"):
                env.pop(key, None)
            payload = {"client": "claude", "session_id": "rotation-entry", "call_id": "entry-call",
                       "cwd": str(root), "prompt": "继续当前任务", "tool_name": "Bash",
                       "tool_input": {"command": "git status --short"}}
            entries = [
                ("UserPromptSubmit", [str(SOURCE / "hooks/run_hook.py"), "user_prompt_submit.py"]),
                ("PreToolUse", [str(SOURCE / "hooks/run_hook.py"), "pre_tool_use.py"]),
                ("PostToolUse", [str(SOURCE / "hooks/run_hook.py"), "post_tool_use.py"]),
                ("UserPromptSubmit", [str(SOURCE / "integrations/codex/plugins/sulde/scripts/user-prompt-submit.py")]),
                ("PreToolUse", [str(SOURCE / "integrations/codex/plugins/sulde/scripts/pre-tool-use.py")]),
                ("PostToolUse", [str(SOURCE / "integrations/codex/plugins/sulde/scripts/post-tool-use.py")]),
                ("skill-start", [str(SOURCE / "scripts/kb/intent-guardian.py"), "skill-start", "fixture",
                    "--skill-path", str(skill), "--provider", "codex", "--session-id", "rotation-entry",
                    "--home", str(home)]),
            ]
            for index, (event, args) in enumerate(entries):
                with self.subTest(event=event, index=index):
                    payload["call_id"] = "entry-call-" + str(index)
                    result = subprocess.run([sys.executable, "-B", *args], cwd=root, env=env,
                        input=json.dumps(payload), capture_output=True, text=True, timeout=8, encoding="utf-8", errors="replace")
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertNotIn("permissionDecision", result.stdout)
                    self.assertNotIn("advisory_observation_unavailable", result.stderr)
                    rows = [json.loads(line) for line in log.read_text().splitlines()]
                    self.assertEqual(len(rows), index + 1)
                    self.assertEqual(rows[-1]["event"], event)
                    self.assertFalse(rows[-1]["authorizing"])
            archives = list(directory.glob("observations.*.jsonl"))
            self.assertEqual(len(archives), 1)
            self.assertEqual(archives[0].read_bytes(), raw)


if __name__ == "__main__":
    unittest.main()
