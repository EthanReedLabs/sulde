"""Unit tests for Batch 2 memory dead-ref 3-gate staleness check and offline derived stale cache."""

from __future__ import annotations

import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class MemRecallStalenessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-mem-stale-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.kb_home = self.base / "kb"
        self.kb_home.mkdir()
        self.repo = self.base / "myproj"
        self.repo.mkdir()
        self.mem_recall = _load("sulde_mem_recall_stale_test", "hooks/lib/mem_recall.py")
        self.audit_mod = _load("sulde_mem_stale_audit_test", "tools/kb-index/mem_stale_audit.py")
        self.patch_env = mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(self.kb_home)}, clear=False)
        self.patch_env.start()
        self.addCleanup(self.patch_env.stop)

    def _init_git(self, branch: str = "dev") -> None:
        subprocess.run(["git", "init", "-q", "-b", branch], cwd=self.repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=self.repo, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=self.repo, check=True, capture_output=True)
        (self.repo / "src").mkdir(exist_ok=True)
        (self.repo / "src" / "live.py").write_text("X = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=self.repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=self.repo, check=True, capture_output=True)

    def test_three_safety_gates_same_project_mainline_and_tombstone_exemption(self) -> None:
        self._init_git(branch="dev")
        # Recall group with sibling project
        (self.kb_home / "recall-groups.json").write_text(
            json.dumps({"groups": [["myproj", "sibling-repo"]]}), encoding="utf-8",
        )

        # 1. Same-project stale reference on mainline -> weight x0.5 + stale warning
        stale_item = {"id": 1, "project": "myproj", "score": 0.9, "content": "See src/deleted_old.py for the parser logic and retry behavior."}
        w1, lbl1 = self.mem_recall.check_item_staleness(stale_item, "myproj", self.repo)
        self.assertEqual(w1, 0.5)
        self.assertIn("失效预警", lbl1 or "")
        self.assertIn("src/deleted_old.py", lbl1 or "")

        # 2. Sibling project in recall-groups -> ZERO false downgrade or stale warning!
        sibling_item = {"id": 2, "project": "sibling-repo", "score": 0.9, "content": "See src/only_in_sibling.py for shared auth flow."}
        w2, lbl2 = self.mem_recall.check_item_staleness(sibling_item, "myproj", self.repo)
        self.assertEqual(w2, 1.0)
        self.assertIsNone(lbl2)

        # 3. Tombstone / deletion memory -> NEVER downgraded, tagged [历史变更记录]!
        tombstone = {"id": 3, "project": "myproj", "score": 0.9, "content": "已删除 src/old_router.py 改用 src/live.py，勿复活旧路由。"}
        w3, lbl3 = self.mem_recall.check_item_staleness(tombstone, "myproj", self.repo)
        self.assertEqual(w3, 1.0)
        self.assertEqual(lbl3, "历史变更记录")

        # 4. Feature branch -> weight NOT downgraded (1.0)
        subprocess.run(["git", "checkout", "-q", "-b", "feat/exp"], cwd=self.repo, check=True, capture_output=True)
        w4, lbl4 = self.mem_recall.check_item_staleness(stale_item, "myproj", self.repo)
        self.assertEqual(w4, 1.0)
        self.assertIn("特性分支", lbl4 or "")

        # 5. Live existing file on mainline -> weight 1.0, no warning
        subprocess.run(["git", "checkout", "-q", "dev"], cwd=self.repo, check=True, capture_output=True)
        live_item = {"id": 4, "project": "myproj", "score": 0.9, "content": "Main logic lives in src/live.py and handles parsing."}
        w5, lbl5 = self.mem_recall.check_item_staleness(live_item, "myproj", self.repo)
        self.assertEqual(w5, 1.0)
        self.assertIsNone(lbl5)

    def test_offline_mem_audit_stale_writes_disposable_cache_without_mutating_db(self) -> None:
        self._init_git(branch="main")
        db = self.kb_home / "memory.db"
        conn = sqlite3.connect(db)
        try:
            conn.execute("CREATE TABLE mem_entries (id INTEGER PRIMARY KEY, project TEXT, content TEXT, ts TEXT)")
            conn.execute("INSERT INTO mem_entries VALUES (10, 'myproj', 'Check src/gone.py for config loading details', '2026-11-01T00:00:00Z')")
            conn.execute("INSERT INTO mem_entries VALUES (11, 'myproj', '已删除 src/legacy.py 替换为 src/live.py', '2026-11-02T00:00:00Z')")
            conn.execute("INSERT INTO mem_entries VALUES (12, 'myproj', 'Active entry referencing src/live.py cleanly', '2026-11-03T00:00:00Z')")
            conn.commit()
        finally:
            conn.close()
        before_bytes = db.read_bytes()

        report = self.audit_mod.audit_project_memories(self.repo, "myproj", home=self.kb_home, write_cache=True)
        self.assertEqual(report["scanned_entries"], 3)
        self.assertEqual(report["stale_count"], 1)
        self.assertEqual(report["tombstone_exempt_count"], 1)
        self.assertEqual(report["stale_entries"], {"10": ["src/gone.py"]})
        # DB bytes MUST be 100% untouched (zero schema migration / zero mutation)
        self.assertEqual(db.read_bytes(), before_bytes)

        # Disposable cache file exists and can be deleted and rebuilt
        cache_path = Path(report["cache_path"])
        self.assertTrue(cache_path.is_file())
        cache_path.unlink()
        self.assertEqual(self.mem_recall._load_stale_cache("myproj"), {})
        self.audit_mod.audit_project_memories(self.repo, "myproj", home=self.kb_home, write_cache=True)
        self.assertEqual(self.mem_recall._load_stale_cache("myproj"), {"10": ["src/gone.py"]})

    def test_dot_paths_parent_traversal_detached_head_and_subdirectory_cwd(self) -> None:
        self._init_git(branch="dev")
        (self.repo / ".github" / "workflows").mkdir(parents=True)
        (self.repo / ".github" / "workflows" / "ci.yml").write_text("name: ci\n", encoding="utf-8")
        subdir = self.repo / "src" / "nested"
        subdir.mkdir(parents=True)

        # Dot-prefixed paths preserved, explicit ./ stripped, ../ blocked in BOTH modules
        sample = "Check .github/workflows/ci.yml, .claude/rules/a.md, ./src/live.py, and ../other/a.py"
        expected = [".github/workflows/ci.yml", ".claude/rules/a.md", "src/live.py"]
        self.assertEqual(self.mem_recall._extract_memory_paths(sample), expected)
        self.assertEqual(self.audit_mod._extract_paths(sample), expected)

        # Existing dot-prefixed file is NOT flagged stale
        dot_item = {"id": 20, "project": "myproj", "score": 0.9, "content": "CI runs from .github/workflows/ci.yml on push."}
        self.assertEqual(self.mem_recall.check_item_staleness(dot_item, "myproj", self.repo), (1.0, None))

        # Subdirectory cwd resolves against repo_root so repo-relative live paths stay valid
        sub_item = {"id": 21, "project": "myproj", "score": 0.9, "content": "See src/live.py for core logic."}
        self.assertEqual(self.mem_recall.check_item_staleness(sub_item, "myproj", subdir), (1.0, None))

        # Detached HEAD must NOT fail open into mainline downgrade
        subprocess.run(["git", "checkout", "-q", "--detach", "HEAD"], cwd=self.repo, check=True, capture_output=True)
        branch, root = self.mem_recall._current_branch(subdir)
        self.assertEqual(branch, "<detached>")
        self.assertEqual(root, self.repo.resolve())
        missing_item = {"id": 22, "project": "myproj", "score": 0.9, "content": "See src/absent_on_detached.py for helper."}
        w_det, lbl_det = self.mem_recall.check_item_staleness(missing_item, "myproj", subdir)
        self.assertEqual(w_det, 1.0)
        self.assertIn("分支路径提示", lbl_det or "")

    def test_mem_stale_audit_sulde_home_empty_db_worktree_project_and_pg_routing(self) -> None:
        self._init_git(branch="main")
        # 1. SULDE_HOME resolution when SULDE_KB_HOME is unset
        sulde_home = self.base / "sulde_home"
        with mock.patch.dict(os.environ, {"SULDE_HOME": str(sulde_home)}, clear=False):
            os.environ.pop("SULDE_KB_HOME", None)
            self.assertEqual(self.audit_mod._kb_home(), (sulde_home / "data" / "kb").resolve())

        # 2. Empty SQLite memory.db without mem_entries table returns cleanly
        empty_kb = self.base / "empty_kb"
        empty_kb.mkdir()
        sqlite3.connect(empty_kb / "memory.db").close()
        empty_report = self.audit_mod.audit_project_memories(self.repo, "myproj", home=empty_kb)
        self.assertEqual(empty_report["scanned_entries"], 0)
        self.assertEqual(empty_report["stale_count"], 0)

        # 3. Worktree resolves project name to main repo via --git-common-dir
        wt_dir = self.base / "wt-feature-branch"
        subprocess.run(["git", "worktree", "add", "-q", "-b", "wt-test", str(wt_dir)], cwd=self.repo, check=True, capture_output=True)
        try:
            self.assertEqual(self.audit_mod._resolve_project_name(wt_dir), "myproj")
        finally:
            subprocess.run(["git", "worktree", "remove", "--force", str(wt_dir)], cwd=self.repo, check=False, capture_output=True)

        # 4. PostgreSQL routing uses connect_pg(target, readonly=True) on memory.mem_entries
        fake_rows = [{"id": 99, "project": "myproj", "content": "See src/missing_pg.py for pg note.", "ts": "2026-11-05T00:00:00Z"}]
        fake_conn = mock.MagicMock()
        fake_conn.execute.return_value.fetchall.return_value = fake_rows
        fake_routing = mock.MagicMock()
        fake_routing.resolve.return_value = mock.MagicMock(backend="postgres")
        fake_routing.connect_pg.return_value = fake_conn
        with mock.patch.object(self.audit_mod, "_storage_routing", return_value=fake_routing):
            pg_report = self.audit_mod.audit_project_memories(self.repo, "myproj", home=self.kb_home)
        fake_routing.connect_pg.assert_called_once_with(fake_routing.resolve.return_value, readonly=True)
        fake_conn.close.assert_called_once()
        self.assertEqual(pg_report["stale_entries"], {"99": ["src/missing_pg.py"]})

    def test_nongit_nonpenalty_malicious_stale_cache_select_run_and_audit_hardening(self) -> None:
        # 1. Non-git directory (active_branch is None) -> weight stays 1.0, label ""
        nongit = self.base / "nongit-dir"
        nongit.mkdir()
        item = {"id": 1, "project": "nongit-dir", "score": 0.9, "content": "See src/missing.py for logic."}
        self.assertEqual(self.mem_recall.check_item_staleness(item, "nongit-dir", nongit), (1.0, ""))

        # 2. Malicious stale_cache paths are sanitized & rejected (never escape repo or symlink)
        self._init_git(branch="dev")
        outside = self.base / "outside_secret.py"
        outside.write_text("SECRET = 1\n", encoding="utf-8")
        sym_dir = self.repo / "sym_escape"
        try:
            sym_dir.symlink_to(self.base, target_is_directory=True)
        except OSError:
            pass
        malicious_cache = {
            "50": [
                "../../outside_secret.py",
                "/etc/passwd",
                "C:outside.py",
                r"\Windows\win.ini",
                ".git/HEAD",
                "sym_escape/outside_secret.py",
            ]
        }
        clean_item = {"id": 50, "project": "myproj", "score": 0.9, "content": "General architecture note without file refs."}
        self.assertEqual(
            self.mem_recall.check_item_staleness(clean_item, "myproj", self.repo, stale_cache=malicious_cache),
            (1.0, None),
        )

        # 3. End-to-end select_recall_items() + mem_recall.run() downweights stale item behind live item
        live_item = {
            "id": 60, "project": "myproj", "score": 0.85, "source_host": "claude", "role": "assistant",
            "ts": "2026-11-01T00:00:00Z", "session_id": "claude:other",
            "content": "Live entry uses src/live.py as the canonical implementation module.",
        }
        stale_item = {
            "id": 61, "project": "myproj", "score": 0.95, "source_host": "claude", "role": "assistant",
            "ts": "2026-11-01T00:00:00Z", "session_id": "claude:other",
            "content": "Old entry references src/deleted_impl.py for request parsing.",
        }
        selected = self.mem_recall.select_recall_items(
            "Check parser implementation details", "myproj", [stale_item, live_item], cwd=self.repo
        )
        self.assertEqual([it["id"] for it in selected], [60, 61])

        (self.kb_home / "memory.db").touch()
        fake_resp = SimpleNamespace(ok=True, stdout=json.dumps([stale_item, live_item]), stderr="", detail="", status="ok")
        buf = io.StringIO()
        with mock.patch.object(self.mem_recall.kb_cli, "run_cli", return_value=fake_resp), \
             mock.patch.object(self.mem_recall, "_associations", return_value=[]), \
             mock.patch.object(self.mem_recall, "_log"), \
             mock.patch("sys.stdout", buf):
            self.mem_recall.run(
                {"cwd": str(self.repo), "session_id": "s-e2e", "client": "claude", "prompt": "Check parser implementation details"}
            )
        out = buf.getvalue()
        self.assertIn("失效预警: 引用路径 src/deleted_impl.py", out)
        self.assertLess(out.index("id=60"), out.index("id=61"))

        # 4. mem_stale_audit strips inherited GIT_* in _tracked_files and refuses symlink cache target
        captured_envs = []
        orig_run = subprocess.run

        def spy_run(cmd, *args, **kwargs):
            if isinstance(cmd, list) and "ls-files" in cmd:
                captured_envs.append(dict(kwargs.get("env") or {}))
            return orig_run(cmd, *args, **kwargs)

        with mock.patch.dict(os.environ, {"GIT_DIR": "/hijack/.git", "GIT_WORK_TREE": "/hijack", "GIT_INDEX_FILE": "/hijack/idx"}, clear=False), \
             mock.patch.object(self.audit_mod.subprocess, "run", side_effect=spy_run):
            files = self.audit_mod._tracked_files(self.repo)
        self.assertIn("src/live.py", files)
        self.assertTrue(captured_envs)
        self.assertNotIn("GIT_DIR", captured_envs[0])
        self.assertNotIn("GIT_WORK_TREE", captured_envs[0])
        self.assertNotIn("GIT_INDEX_FILE", captured_envs[0])
        self.assertEqual(captured_envs[0].get("GIT_TERMINAL_PROMPT"), "0")
        self.assertEqual(captured_envs[0].get("GIT_OPTIONAL_LOCKS"), "0")

        import hashlib
        key = hashlib.sha256(b"myproj").hexdigest()[:16]
        cache_dir = self.kb_home / "stale-cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_file = cache_dir / f"{key}.json"
        if cache_file.exists():
            cache_file.unlink()
        outside_json = self.base / "keep_cache.json"
        outside_json.write_text("KEEP", encoding="utf-8")
        try:
            cache_file.symlink_to(outside_json)
        except OSError:
            pass
        else:
            self.audit_mod.audit_project_memories(self.repo, "myproj", home=self.kb_home, write_cache=True)
            self.assertEqual(outside_json.read_text(encoding="utf-8"), "KEEP")


if __name__ == "__main__":
    unittest.main()
