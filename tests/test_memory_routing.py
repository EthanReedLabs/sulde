"""Shared-memory contracts; use SULDE_TEST_ROOT for identical old/new probes."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import runpy
import sqlite3
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock


ROOT = Path(os.environ.get("SULDE_TEST_ROOT", Path(__file__).resolve().parents[1]))
CAPTURE = runpy.run_path(str(ROOT / "hooks/lib/mem_capture.py"))
RECALL = runpy.run_path(str(ROOT / "hooks/lib/mem_recall.py"))
HARVEST = runpy.run_path(str(ROOT / "scripts/kb/codex-harvest.py"))
BRIEF = runpy.run_path(str(ROOT / "hooks/lib/session_brief.py"))
MEMORY = runpy.run_path(str(ROOT / "tools/kb-index/memory.py"))
SERVER = runpy.run_path(str(ROOT / "tools/kb-mcp/server.py"))


class MemoryRoutingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.project = self.base / "example-project"
        self.project.mkdir()
        self.git("init", "-q", str(self.project))
        self.git("-C", str(self.project), "-c", "user.name=Fixture", "-c",
                 "user.email=fixture@example.com", "commit", "--allow-empty", "-qm", "base")
        self.worktree = self.base / "task-checkout"
        self.git("-C", str(self.project), "worktree", "add", "--detach", "-q", str(self.worktree))
        self.cwd = self.worktree / "apps/api"
        self.cwd.mkdir(parents=True)
        self.home = self.base / "kb-home"
        self.home.mkdir()
        self.database = self.home / "memory.db"
        MEMORY["initialize"](self.database)

    @staticmethod
    def git(*args):
        return subprocess.run(["git", *args], check=True, capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=10)

    def capture(self, cwd, client="claude"):
        with mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(self.home)}):
            return CAPTURE["run"]({"client": client, "session_id": "fixture",
                "cwd": str(cwd), "prompt": "Diagnose the current maintenance capability and inspect its source."})

    def test_normal_root_capture_and_harvest_agree(self):
        self.assertEqual(self.capture(self.project), 1)
        with sqlite3.connect(self.database) as db:
            self.assertEqual(db.execute("SELECT project FROM mem_entries").fetchone()[0], "example-project")
        self.assertEqual(HARVEST["project_name"](str(self.project)), "example-project")

    def test_worktree_subdirectory_capture_and_harvest_agree(self):
        for client in ("claude", "codex"):
            self.assertEqual(self.capture(self.cwd, client), 1)
        with sqlite3.connect(self.database) as db:
            self.assertEqual(db.execute("SELECT DISTINCT project FROM mem_entries").fetchall(), [("example-project",)])
        self.assertEqual(HARVEST["project_name"](str(self.cwd)), "example-project")

    def test_historical_basename_is_not_rewritten(self):
        db = MEMORY["connect"](self.database)
        try:
            MEMORY["add_entry"](db, project="api", session_id="old", role="assistant",
                content="An old statement with an unresolved project identity.", ts="2026-01-01T00:00:00Z")
            db.commit()
        finally:
            db.close()
        self.capture(self.cwd)
        with sqlite3.connect(self.database) as db:
            self.assertEqual(db.execute("SELECT project FROM mem_entries WHERE session_id='old'").fetchone()[0], "api")

    def recall(self, cwd, item):
        output = io.StringIO()
        runner = RECALL["run"].__globals__
        response = SimpleNamespace(ok=True, stdout=json.dumps([item]), stderr="", detail="", status="ok")
        with mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(self.home)}), \
             mock.patch.object(runner["kb_cli"], "run_cli", return_value=response) as search, \
             mock.patch.dict(runner, {"_associations": lambda *args: []}), contextlib.redirect_stdout(output):
            RECALL["run"]({"client":"claude", "session_id":"fixture", "cwd":str(cwd),
                "prompt":"Diagnose the current maintenance capability and inspect its source."})
        return search.call_args.args[3], output.getvalue()

    @staticmethod
    def item(session="claude:fixture"):
        return {"id":1, "project":"example-project", "content":"A previous claim about the maintenance account, not independent verification.",
                "score":1.0, "ts":"2026-01-01T00:00:00Z", "source_host":"claude", "role":"assistant", "session_id":session}

    def test_normal_root_recall_reaches_consumer(self):
        arguments, output = self.recall(self.project, self.item())
        self.assertEqual(arguments[arguments.index("--project") + 1], "example-project")
        self.assertIn("A previous claim", output)

    def test_subdirectory_recall_uses_same_project_and_labels_self_statement(self):
        arguments, output = self.recall(self.cwd, self.item())
        self.assertEqual(arguments[arguments.index("--project") + 1], "example-project")
        self.assertIn("A previous claim", output)
        self.assertIn("本会话陈述", output)
        self.assertIn("claude/assistant", output)
        self.assertIn("当前来源", output)

    def test_other_session_is_still_only_history(self):
        _, output = self.recall(self.project, self.item("codex:other"))
        self.assertIn("历史陈述", output)
        self.assertNotIn("本会话陈述", output)
        self.assertIn("当前来源", output)

    def test_session_brief_reads_canonical_project_history(self):
        self.capture(self.project)
        db = MEMORY["connect"](self.database)
        try:
            MEMORY["add_entry"](db, project="example-project", session_id="codex:old", role="assistant",
                source_host="codex", content="Existing historical pointer to the current project runbook.", ts="2026-01-01T00:00:00Z")
            db.commit()
        finally:
            db.close()
        with mock.patch.dict(os.environ, {"SULDE_KB_HOME":str(self.home)}):
            conclusion, _, _ = BRIEF["_memory"](self.cwd)
            brief = BRIEF["build"](self.cwd)
        self.assertIn("Existing historical pointer", conclusion)
        self.assertIn("Existing historical pointer", brief)
        self.assertIn("项目 example-project", brief)
        self.assertIn("上次会话陈述", brief)

    def test_search_labels_raw_statements_and_declared_session_relation(self):
        db = MEMORY["connect"](self.database)
        try:
            for session in ("claude:fixture", "codex:other"):
                MEMORY["add_entry"](db, project="example-project", session_id=session, role="assistant",
                    content="A maintenance account statement requiring current source verification.", ts="2026-01-01T00:00:00Z")
            db.commit()
            model = SimpleNamespace(query_embed=lambda query:iter([[1.0, 0.0]]))
            globals_dict = MEMORY["search_memory"].__globals__
            with mock.patch.dict(globals_dict, {"_model":lambda:model, "_rerank_enabled":lambda:False,
                                               "segmented_query":lambda query:""}):
                for row in db.execute("SELECT id FROM mem_entries"):
                    import numpy as np
                    db.execute("INSERT INTO mem_vectors(id,dim,vector) VALUES(?,?,?)", (row[0],2,np.array([1.,0.], dtype=np.float32).tobytes()))
                db.commit()
                result = MEMORY["search_memory"]("account", session_id="claude_fixture", exclude_recent=0,
                                                 connection=db, embed_pending_entries=False)
                unbound = MEMORY["search_memory"]("account", connection=db, embed_pending_entries=False)
            by_session = {row["session_id"]:row for row in result}
            self.assertEqual(by_session["claude:fixture"].get("evidence_status"), "historical_statement")
            self.assertEqual(by_session["claude:fixture"].get("session_relation"), "same_session")
            self.assertEqual(by_session["codex:other"].get("session_relation"), "other_session")
            self.assertTrue(all(row.get("session_relation") == "not_compared" for row in unbound))
        finally:
            db.close()

    def test_mcp_forwards_optional_declared_session_to_both_backends(self):
        globals_dict = SERVER["memory_search"].__globals__
        db = SimpleNamespace(close=mock.Mock())
        backend = SimpleNamespace(connect_readonly=mock.Mock(return_value=db), search_memory=mock.Mock(return_value=[]))
        with mock.patch.dict(globals_dict, {"_direct_runtime":lambda _:backend, "_force_cli_backend":lambda:False}):
            self.assertFalse(SERVER["memory_search"]({"query":"maintenance", "session_id":"claude:fixture"}).get("isError",False))
        self.assertEqual(backend.search_memory.call_args.kwargs.get("session_id"), "claude:fixture")
        cli = mock.Mock(return_value=([], None))
        with mock.patch.dict(globals_dict, {"_force_cli_backend":lambda:True, "run_cli_json":cli}):
            SERVER["memory_search"]({"query":"maintenance", "session_id":"claude:fixture"})
        arguments = cli.call_args.args[2]
        self.assertEqual(arguments[arguments.index("--session-id") + 1], "claude:fixture")

    def test_legacy_session_spellings_preserve_exclusion_and_self_relation(self):
        import numpy as np
        for stored, declared, host in (("codex_fixture", "codex_fixture", "codex"),
                ("claude_fixture", "claude:fixture", "claude"),
                ("codex:fixture", "codex_fixture", "codex"),
                ("fixture", "codex:fixture", "codex")):
            with self.subTest(stored=stored,declared=declared):
                db = MEMORY["connect"](":memory:")
                try:
                    # Direct insertion deliberately retains an old spelling;
                    # the public writer already normalizes new entries.
                    db.execute("INSERT INTO mem_entries(project,session_id,source_host,role,content,content_hash,ts) VALUES(?,?,?,?,?,?,?)",
                        ("example-project",stored,host,"assistant","An unchanged old account statement.","fixture-hash","2026-01-01T00:00:00Z"))
                    db.execute("INSERT INTO mem_vectors(id,dim,vector) VALUES(?,?,?)",(1,2,np.array([1.,0.],dtype=np.float32).tobytes()))
                    db.commit()
                    before = db.execute("SELECT * FROM mem_entries").fetchall()
                    model = SimpleNamespace(query_embed=lambda query:iter([[1.,0.]]))
                    with mock.patch.dict(MEMORY["search_memory"].__globals__, {"_model":lambda:model,
                            "_rerank_enabled":lambda:False,"segmented_query":lambda query:""}):
                        excluded = MEMORY["search_memory"]("account",session_id=declared,connection=db,embed_pending_entries=False)
                        visible = MEMORY["search_memory"]("account",session_id=declared,exclude_recent=0,connection=db,embed_pending_entries=False)
                    self.assertEqual(excluded, [])
                    self.assertEqual(visible[0].get("session_relation"), "same_session")
                    self.assertEqual(db.execute("SELECT * FROM mem_entries").fetchall(), before)
                finally:
                    db.close()

    def test_unqualified_unknown_host_cannot_claim_a_different_session(self):
        import numpy as np
        db = MEMORY["connect"](":memory:")
        try:
            db.execute("INSERT INTO mem_entries(project,session_id,source_host,role,content,content_hash,ts) VALUES(?,?,?,?,?,?,?)",
                ("example-project","fixture","unknown","assistant","An unqualified old account statement.","fixture-hash","2026-01-01T00:00:00Z"))
            db.execute("INSERT INTO mem_vectors(id,dim,vector) VALUES(?,?,?)",(1,2,np.array([1.,0.],dtype=np.float32).tobytes()))
            db.commit()
            model = SimpleNamespace(query_embed=lambda query:iter([[1.,0.]]))
            with mock.patch.dict(MEMORY["search_memory"].__globals__, {"_model":lambda:model,
                    "_rerank_enabled":lambda:False,"segmented_query":lambda query:""}):
                result = MEMORY["search_memory"]("account",session_id="codex:fixture",connection=db,embed_pending_entries=False)
            self.assertEqual(len(result),1)
            self.assertEqual(result[0].get("session_relation"), "not_compared")
        finally:
            db.close()

    def test_bad_declared_session_does_not_query_or_retry(self):
        globals_dict = SERVER["memory_search"].__globals__
        backend = mock.Mock(side_effect=AssertionError("invalid input reached a backend"))
        with mock.patch.dict(globals_dict, {"_direct_runtime":backend, "run_cli_json":backend}):
            for bad in (False, 1, "", [], "  "):
                self.assertTrue(SERVER["memory_search"]({"query":"maintenance", "session_id":bad})["isError"])

    def test_mcp_stdio_describes_session_hint_and_accepts_empty_read(self):
        requests = [
            {"jsonrpc":"2.0", "id":1, "method":"initialize", "params":{"protocolVersion":"2024-11-05", "capabilities":{}, "clientInfo":{"name":"fixture", "version":"1"}}},
            {"jsonrpc":"2.0", "method":"notifications/initialized"},
            {"jsonrpc":"2.0", "id":2, "method":"tools/list"},
            {"jsonrpc":"2.0", "id":3, "method":"tools/call", "params":{"name":"memory_search", "arguments":{"query":"maintenance", "session_id":"codex:fixture"}}},
        ]
        result = subprocess.run([os.sys.executable, "-B", str(ROOT / "tools/kb-mcp/server.py")],
            input="".join(json.dumps(row) + "\n" for row in requests), capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=10,
            env={**os.environ, "SULDE_KB_HOME":str(self.home), "SULDE_MCP_OBSERVE_INITIALIZE":"0", "PYTHONDONTWRITEBYTECODE":"1"})
        self.assertEqual(result.returncode, 0, result.stderr)
        replies = {row["id"]:row for row in map(json.loads, result.stdout.splitlines())}
        tool = next(row for row in replies[2]["result"]["tools"] if row["name"] == "memory_search")
        self.assertIn("session_id", tool["inputSchema"]["properties"])
        self.assertIn("历史陈述", tool["description"])
        self.assertNotIn("error", replies[3])
        self.assertFalse(replies[3]["result"].get("isError", False))
        self.assertEqual(json.loads(replies[3]["result"]["content"][0]["text"]), [])


@unittest.skipUnless((ROOT / "hooks/lib/project_identity.py").is_file(), "new shared observer contract")
class ProjectObservationTests(unittest.TestCase):
    def setUp(self):
        self.observer = runpy.run_path(str(ROOT / "hooks/lib/project_identity.py"))["project_name"]

    def test_no_git_and_deleted_paths_keep_legacy_name_without_spawning(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with mock.patch.object(self.observer.__globals__["subprocess"], "run") as run:
                self.assertEqual(self.observer(root), root.name)
                self.assertEqual(self.observer(root / "deleted"), "deleted")
                self.assertEqual(self.observer(None), "unknown")
            run.assert_not_called()

    def test_timeout_unavailable_and_bad_git_results_do_not_block(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".git").mkdir()
            boundary = self.observer.__globals__["subprocess"]
            for error in (FileNotFoundError(), PermissionError(), subprocess.TimeoutExpired("git", .3)):
                with self.subTest(error=type(error).__name__), mock.patch.object(boundary,"run",side_effect=error):
                    self.assertEqual(self.observer(root), root.name)
            for output in ("", "relative\nroot\n", "one-line\n"):
                with mock.patch.object(boundary,"run",return_value=SimpleNamespace(returncode=0,stdout=output)):
                    self.assertEqual(self.observer(root), root.name)

    def test_git_redirect_environment_cannot_select_another_project(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".git").mkdir()
            with mock.patch.dict(os.environ, {"GIT_DIR":"/other", "GIT_COMMON_DIR":"/other", "GIT_WORK_TREE":"/other", "GIT_CONFIG_COUNT":"1"}), \
                 mock.patch.object(self.observer.__globals__["subprocess"],"run",return_value=SimpleNamespace(returncode=1,stdout="")) as run:
                self.assertEqual(self.observer(root), root.name)
            env = run.call_args.kwargs["env"]
            self.assertFalse({"GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_CONFIG_COUNT"} & env.keys())
            self.assertEqual(env["GIT_OPTIONAL_LOCKS"], "0")
            self.assertLessEqual(run.call_args.kwargs["timeout"], .3)


if __name__ == "__main__":
    unittest.main()
