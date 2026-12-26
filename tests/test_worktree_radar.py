from __future__ import annotations

import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from sulde.hygiene import HygieneConfigError
from sulde.hygiene.cli import main as cli_main
from sulde.hygiene.worktree_radar import (
    _git as radar_git,
    _touched_files,
    claim_task,
    detect_integration_branch,
    list_active_claims,
    parse_worktree_config,
    release_task_claim,
    scan_worktree_conflicts,
)


def _git(cwd: Path, *args: str) -> None:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr}")


class WorktreeRadarAndClaimsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="worktree-radar-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.repo = self.base / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        _git(self.repo, "config", "user.email", "test@example.com")
        _git(self.repo, "config", "user.name", "Test User")
        (self.repo / "shared.py").write_text("X = 1\n", encoding="utf-8")
        (self.repo / "only_a.py").write_text("A = 1\n", encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "init")

    def test_detects_dual_worktree_conflict_uses_lockfree_flags_and_auto_integration_branch(self) -> None:
        self.assertEqual(detect_integration_branch(self.repo), "main")
        _git(self.repo, "branch", "dev")
        self.assertEqual(detect_integration_branch(self.repo), "dev")

        wt1 = self.base / "wt-a"
        wt2 = self.base / "wt-b"
        _git(self.repo, "worktree", "add", "-b", "task/a", str(wt1), "dev")
        _git(self.repo, "worktree", "add", "-b", "task/b", str(wt2), "dev")

        (wt1 / "shared.py").write_text("X = 2\n", encoding="utf-8")
        (wt1 / "only_a.py").write_text("A = 2\n", encoding="utf-8")
        (wt2 / "shared.py").write_text("X = 3\n", encoding="utf-8")

        seen_cmds: list[list[str]] = []
        real_run = subprocess.run

        def spy_run(cmd, *args, **kwargs):
            seen_cmds.append(list(cmd))
            return real_run(cmd, *args, **kwargs)

        with mock.patch("sulde.hygiene.worktree_radar.subprocess.run", side_effect=spy_run):
            rep = scan_worktree_conflicts(self.repo)

        self.assertEqual(rep.integration_branch, "dev")
        self.assertEqual([c["path"] for c in rep.conflicts], ["shared.py"])
        self.assertEqual(len(rep.findings), 1)
        self.assertEqual(rep.findings[0].kind, "worktree_file_conflict")
        self.assertTrue(seen_cmds)
        for cmd in seen_cmds:
            self.assertIn("--no-optional-locks", cmd)
            self.assertIn("--no-lazy-fetch", cmd)
            self.assertIn("core.fsmonitor=", cmd)
        status_cmds = [c for c in seen_cmds if "status" in c]
        self.assertTrue(status_cmds)
        for cmd in status_cmds:
            self.assertIn("--untracked-files=no", cmd)

    def test_independent_task_claims_lock_ttl_takeover_and_never_touches_active_md(self) -> None:
        kb_home = self.base / "kb"
        active_md = self.repo / ".codex-agent" / "ACTIVE.md"
        active_md.parent.mkdir(parents=True)
        active_md.write_text("# Active\n- manual row\n", encoding="utf-8")

        c1 = claim_task(self.repo, "task-01", "agent-a", ttl_seconds=60, home=kb_home, now=1000.0)
        self.assertTrue(c1["claimed"])

        # Competing agent rejected while TTL active
        c2 = claim_task(self.repo, "task-01", "agent-b", ttl_seconds=60, home=kb_home, now=1020.0)
        self.assertFalse(c2["claimed"])
        self.assertEqual(c2["holder"], "agent-a")
        self.assertEqual(len(list_active_claims(self.repo, home=kb_home, now=1020.0)), 1)

        # After TTL expiration, agent-b cleanly takes over
        c3 = claim_task(self.repo, "task-01", "agent-b", ttl_seconds=60, home=kb_home, now=1065.0)
        self.assertTrue(c3["claimed"])
        self.assertEqual(c3["owner"], "agent-b")

        self.assertFalse(release_task_claim(self.repo, "task-01", "agent-a", home=kb_home))
        self.assertTrue(release_task_claim(self.repo, "task-01", "agent-b", home=kb_home))
        self.assertEqual(list_active_claims(self.repo, home=kb_home, now=1070.0), [])
        self.assertEqual(active_md.read_text(encoding="utf-8"), "# Active\n- manual row\n")

    def test_porcelain_z_rename_preserves_both_paths_and_claim_handles_lock_contention(self) -> None:
        wt1 = self.base / "wt-ren-a"
        wt2 = self.base / "wt-ren-b"
        _git(self.repo, "worktree", "add", "-b", "task/ren-a", str(wt1), "main")
        _git(self.repo, "worktree", "add", "-b", "task/ren-b", str(wt2), "main")
        # Rename shared.py -> renamed.py in wt1 (staged) while wt2 edits shared.py
        _git(wt1, "mv", "shared.py", "renamed.py")
        (wt2 / "shared.py").write_text("X = 99\n", encoding="utf-8")
        rep = scan_worktree_conflicts(self.repo)
        self.assertEqual([c["path"] for c in rep.conflicts], ["shared.py"])

        # Contended lock retries cleanly and returns lock_contended on exhaustion
        kb_home = self.base / "kb-contend"
        with mock.patch("sulde.hygiene.worktree_radar.lock_exclusive_nonblocking", side_effect=BlockingIOError("busy")), mock.patch("sulde.hygiene.worktree_radar.time.sleep"):
            res = claim_task(self.repo, "task-busy", "agent-a", home=kb_home, now=1000.0)
        self.assertEqual(res, {"claimed": False, "task_id": "task-busy", "reason": "lock_contended"})

        calls = {"n": 0}
        from sulde.platform.file_lock import lock_exclusive_nonblocking as real_lock

        def flaky_lock(g):
            calls["n"] += 1
            if calls["n"] < 3:
                raise BlockingIOError("brief contention")
            return real_lock(g)

        with mock.patch("sulde.hygiene.worktree_radar.lock_exclusive_nonblocking", side_effect=flaky_lock), mock.patch("sulde.hygiene.worktree_radar.time.sleep"):
            res_ok = claim_task(self.repo, "task-retry", "agent-a", home=kb_home, now=1000.0)
            self.assertTrue(res_ok["claimed"])
        with mock.patch("sulde.hygiene.worktree_radar.lock_exclusive_nonblocking", side_effect=BlockingIOError("busy")), mock.patch("sulde.hygiene.worktree_radar.time.sleep"):
            self.assertFalse(release_task_claim(self.repo, "task-retry", "agent-a", home=kb_home))

    def test_option_injection_rejected_cli_worktree_conflicts_max_worktrees_and_corrupt_claims(self) -> None:
        # 1. Option injection & whitespace/control chars rejected in config, detect_integration_branch, and _touched_files
        for bad in ("--output=pwned", "-n", "bad branch", "bad\nref"):
            with self.assertRaises(HygieneConfigError):
                parse_worktree_config({"integration_branch": bad})
        self.assertEqual(detect_integration_branch(self.repo, "--output=pwned"), "main")
        self.assertNotIn("pwned", _touched_files(self.repo, "--output=pwned"))
        self.assertFalse((self.repo / "pwned").exists())

        # 2. _git strips inherited GIT_DIR/GIT_WORK_TREE/GIT_INDEX_FILE/GIT_COMMON_DIR and sets GIT_TERMINAL_PROMPT=0
        seen_env: dict[str, str] = {}
        real_sub_run = subprocess.run

        def spy_env(cmd, *args, **kwargs):
            seen_env.update(kwargs.get("env") or {})
            return real_sub_run(cmd, *args, **kwargs)

        with (
            mock.patch.dict(os.environ, {"GIT_DIR": "/bad/git", "GIT_WORK_TREE": "/bad/wt", "GIT_INDEX_FILE": "/bad/idx", "GIT_COMMON_DIR": "/bad/common"}, clear=False),
            mock.patch("sulde.hygiene.worktree_radar.subprocess.run", side_effect=spy_env),
        ):
            radar_git(self.repo, "rev-parse", "--git-dir")
        for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
            self.assertNotIn(k, seen_env)
        self.assertEqual(seen_env["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(seen_env["GIT_OPTIONAL_LOCKS"], "0")

        # 3. max_worktrees applies AFTER filtering missing directories, and CLI --worktree-conflicts works
        wt1 = self.base / "wt-cli-1"
        wt2 = self.base / "wt-cli-2"
        _git(self.repo, "worktree", "add", "-b", "task/c1", str(wt1), "main")
        _git(self.repo, "worktree", "add", "-b", "task/c2", str(wt2), "main")
        (wt1 / "shared.py").write_text("X = 11\n", encoding="utf-8")
        (wt2 / "shared.py").write_text("X = 22\n", encoding="utf-8")

        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = cli_main(["check", "--root", str(self.repo), "--worktree-conflicts", "--json"])
        self.assertEqual(rc, 0)
        wt_rep = json.loads(buf.getvalue())["checks"]["worktree_conflicts"]
        self.assertEqual([c["path"] for c in wt_rep["conflicts"]], ["shared.py"])

        missing_wt = self.base / "deleted-wt"
        porcelain = f"worktree {missing_wt}\nbranch refs/heads/gone\n\nworktree {wt1}\nbranch refs/heads/task/c1\n\nworktree {wt2}\nbranch refs/heads/task/c2\n\n"
        real_radar_git = radar_git

        def fake_git(cwd, *args):
            if "worktree" in args and "list" in args:
                return mock.Mock(returncode=0, stdout=porcelain.encode("utf-8"))
            return real_radar_git(cwd, *args)

        with mock.patch("sulde.hygiene.worktree_radar._git", side_effect=fake_git):
            capped = scan_worktree_conflicts(self.repo, {"worktree_radar": {"max_worktrees": 2}})
        self.assertEqual(len(capped.worktrees), 2)
        self.assertEqual([c["path"] for c in capped.conflicts], ["shared.py"])

        # 4. Corrupt claim JSON recovery in claim_task, release_task_claim, list_active_claims
        kb_home = self.base / "kb-corrupt"
        from sulde.hygiene.worktree_radar import _claim_file
        cfile = _claim_file(self.repo, "task-bad", kb_home)
        cfile.parent.mkdir(parents=True, exist_ok=True)
        cfile.write_text("{not-json", encoding="utf-8")
        self.assertFalse(release_task_claim(self.repo, "task-bad", "other", home=kb_home))
        for bad_json in ("{not-json", '{"owner": "other", "heartbeat_at": "bad-float"}', '{"owner": "other", "heartbeat_at": null}'):
            cfile.write_text(bad_json, encoding="utf-8")
            self.assertEqual(list_active_claims(self.repo, home=kb_home, now=1000.0), [])
            self.assertFalse(release_task_claim(self.repo, "task-bad", "agent-z", home=kb_home))
            claimed = claim_task(self.repo, "task-bad", "agent-z", home=kb_home, now=1000.0)
            self.assertTrue(claimed["claimed"])

        # 5. Directory at claim .lock file fails cleanly via open_regular_lock
        lock_dir_claim = _claim_file(self.repo, "task-lockdir", kb_home).with_suffix(".lock")
        lock_dir_claim.mkdir(parents=True, exist_ok=True)
        res_ld = claim_task(self.repo, "task-lockdir", "agent-z", home=kb_home, now=1000.0)
        self.assertFalse(res_ld["claimed"])
        self.assertIn("unsafe_lock", res_ld["reason"])
        _claim_file(self.repo, "task-lockdir", kb_home).write_text('{"owner":"agent-z"}', encoding="utf-8")
        self.assertFalse(release_task_claim(self.repo, "task-lockdir", "agent-z", home=kb_home))


if __name__ == "__main__":
    unittest.main()
