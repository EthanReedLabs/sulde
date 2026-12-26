"""Real SQLite/stdio/permission boundaries; only embedding computation is injected."""
from __future__ import annotations

import json
import os
from pathlib import Path
import runpy
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools/kb-index"))
import build as builder
from tests.synthetic_sedimentation import write_examples
from tests.test_kb_independent_store import LocalEmbedding


def encoded(row):
    return (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")


def call(identity, name, **arguments):
    return {"jsonrpc": "2.0", "id": identity, "method": "tools/call",
            "params": {"name": name, "arguments": arguments}}


HANDSHAKE = (encoded({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
             + encoded({"jsonrpc": "2.0", "method": "notifications/initialized"}))


class KbMcpIngestTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.home = self.base / "service-kb"
        self.package = self.base / "package"
        self.project = self.base / "unrelated-project"
        self.project.mkdir()
        _, paths = write_examples(self.base / "synthetic")
        self.template = paths["work-model/synthetic-range-0"].read_text(encoding="utf-8")
        seed = self.entry("baseline")
        target = self.package / seed["source_path"]
        target.parent.mkdir(parents=True)
        target.write_text(seed["content"], encoding="utf-8")
        (self.package / "knowledge/INDEX.md").write_text("synthetic fixture\n", encoding="utf-8")
        patch = mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(self.home),
                                             "SULDE_MCP_OBSERVE_INITIALIZE": "0"})
        patch.start()
        self.addCleanup(patch.stop)
        with mock.patch.object(builder, "TextEmbedding", LocalEmbedding):
            builder.build_index(self.package)
        self.database = self.home / "kb.db"
        self.server = runpy.run_path(str(ROOT / "tools/kb-mcp/server.py"))
        self.server["_DIRECT_RUNTIMES"]["build"] = builder

    def entry(self, name="incoming", suffix=""):
        return {"source_path": f"knowledge/work-model/{name}.md",
                "content": self.template.replace("work-model/synthetic-range-0", f"work-model/{name}") + suffix,
                "source_ref": "constructed fixture; not production evidence"}

    def ingest(self, documents=None, *, embedding=LocalEmbedding, **arguments):
        with mock.patch.object(builder, "TextEmbedding", embedding):
            response = self.server["call_tool"]({"name": "kb_ingest", "arguments": {
                "documents": documents if documents is not None else [self.entry()], **arguments}})
        return response, json.loads(response["content"][0]["text"])

    def rows(self, sql, args=()):
        with sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True) as connection:
            return connection.execute(sql, args).fetchall()

    def snapshot(self):
        with sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True) as connection:
            return list(connection.iterdump())

    def assert_ok(self, response):
        self.assertFalse(response.get("isError"), response)

    def test_batch_persists_original_history_projections_and_readback(self):
        second = self.entry("second")
        second["content"] = second["content"].replace("container: work-model", "related: [work-model/incoming]\ncontainer: work-model")
        response, receipt = self.ingest([self.entry(), second])
        self.assert_ok(response)
        self.assertEqual(receipt["database"], str(self.database))
        self.assertEqual(receipt["commit_status"], "committed")
        self.assertEqual(receipt["counts"], {"inserted": 2, "updated": 0, "unchanged": 0})
        self.assertEqual(receipt["knowledge_revision"], 2)
        self.assertEqual(self.rows("select count(*) from knowledge_revisions"), [(3,)])
        self.assertEqual(self.rows("select count(*) from chunks"), self.rows("select count(*) from vectors"))
        self.assertEqual(self.rows("select count(*) from chunks"), self.rows("select count(*) from chunks_fts"))
        self.assertEqual(self.rows("select * from edges"), [("work-model/second", "work-model/incoming", "related")])
        result = self.server["kb_get"]({"doc_id": "work-model/incoming"})
        self.assert_ok(result)
        original = json.loads(result["content"][0]["text"])
        self.assertEqual(original["content"], self.entry()["content"])
        self.assertEqual(original["sha256"], receipt["imports"][0]["sha256"])
        self.assertFalse((ROOT / self.entry()["source_path"]).exists())
        self.assertEqual(self.rows("PRAGMA integrity_check"), [("ok",)])

    def test_preview_is_byte_identical_and_does_not_embed(self):
        before = self.database.read_bytes()
        response, receipt = self.ingest(dry_run=True, embedding=mock.Mock(side_effect=AssertionError("model loaded")))
        self.assert_ok(response)
        self.assertEqual(receipt["commit_status"], "not_started")
        self.assertEqual(receipt["counts"]["inserted"], 1)
        self.assertEqual(receipt["knowledge_revision"], 1)
        self.assertEqual(before, self.database.read_bytes())
        self.assertFalse((self.home / "fastembed_cache").exists())

    def test_existing_mcp_search_runtime_sees_new_document_after_commit(self):
        runtime = self.server["_direct_runtime"]("search")
        class QueryEmbedding(LocalEmbedding):
            def query_embed(self, query):
                return iter(self.embed([query]))
        with mock.patch.dict(runtime.search_results.__globals__, {"_search_model": lambda _name: QueryEmbedding()}):
            before = self.server["kb_search"]({"query": "ingestionneedle"})
            self.assert_ok(before)
            entry = self.entry()
            entry["content"] = entry["content"].replace("temperature range", "ingestionneedle")
            self.assert_ok(self.ingest([entry])[0])
            after = self.server["kb_search"]({"query": "ingestionneedle"})
            self.assert_ok(after)
        self.assertNotIn("work-model/incoming", [row["doc_id"] for row in json.loads(before["content"][0]["text"])])
        self.assertEqual(json.loads(after["content"][0]["text"])[0]["doc_id"], "work-model/incoming")

    def test_cli_null_import_is_rejected_without_writing(self):
        payload = self.project / "null.json"
        payload.write_text("null", encoding="utf-8")
        before = self.snapshot()
        with mock.patch.object(sys, "argv", ["build", "--repo-root", str(self.package), "--ingest", str(payload)]):
            with self.assertRaisesRegex(builder.store.StoreError, "invalid knowledge import schema"):
                builder.main()
        self.assertEqual(before, self.snapshot())

    def test_update_compare_and_swap_and_repeat_do_not_add_versions(self):
        _, first = self.ingest()
        entry = self.entry(suffix="\nUpdated evidence.\n")
        entry["expected_sha256"] = first["imports"][0]["sha256"]
        response, updated = self.ingest([entry])
        self.assert_ok(response)
        response, repeated = self.ingest([entry], embedding=mock.Mock(side_effect=AssertionError("model loaded")))
        self.assert_ok(response)
        self.assertEqual(updated["counts"]["updated"], 1)
        self.assertEqual(repeated["counts"]["unchanged"], 1)
        self.assertEqual(repeated["knowledge_revision"], updated["knowledge_revision"])
        self.assertEqual(self.rows("select count(*) from knowledge_revisions where doc_id='work-model/incoming'"), [(2,)])
        before = self.snapshot()
        entry["content"] += "\nStale competing edit.\n"
        response, failure = self.ingest([entry])
        self.assertTrue(response["isError"])
        self.assertIn("CAS conflict", failure["detail"])
        self.assertEqual(before, self.snapshot())

    def test_invalid_request_cannot_redirect_database_or_touch_files(self):
        before = self.snapshot()
        bad = [{"database": str(self.base / "other.db")}, {"root": str(self.project)},
               {"dry_run": "false"}, {"documents": []}, {"documents": [self.entry()] * 101},
               {"documents": [{**self.entry(), "content": "汉" * 333334}]},
               {"documents": [{**self.entry(), "expected_sha256": "not-a-digest"}]},
               {"documents": [{**self.entry(), "source_ref": " "}]},
               {"documents": [{**self.entry(), "command": "arbitrary"}]}]
        for path in ("/tmp/knowledge.md", "knowledge/../escape.md", "knowledge//work-model/a.md", "knowledge\\a.md"):
            bad.append({"documents": [{**self.entry(), "source_path": path}]})
        for arguments in bad:
            with self.subTest(arguments=list(arguments)):
                response, failure = self.ingest(**arguments)
                self.assertTrue(response["isError"])
                self.assertEqual(failure["commit_status"], "not_started")
                self.assertEqual(failure["error"], "invalid_arguments")
        self.assertEqual(before, self.snapshot())
        self.assertFalse((self.base / "other.db").exists())

    def test_semantic_failure_does_not_write_or_poison_next_request(self):
        before = self.snapshot()
        for entry in (self.entry(suffix=""), self.entry("bad")):
            entry["content"] = "---\ndoc_id: work-model/wrong\n---\n# incomplete\n"
            response, failure = self.ingest([entry])
            self.assertTrue(response["isError"])
            self.assertFalse(failure["automatic_retry"])
            self.assertEqual(before, self.snapshot())
        response, _ = self.ingest()
        self.assert_ok(response)

    def test_service_does_not_implicitly_initialize_or_repair_database(self):
        missing = self.base / "missing-home"
        for dry_run in (True, False):
            with mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(missing)}):
                response, _ = self.ingest(dry_run=dry_run)
            self.assertTrue(response["isError"])
            self.assertFalse(missing.exists())
        with sqlite3.connect(self.database) as connection:
            connection.execute("drop table knowledge_revisions")
        before = self.snapshot()
        response, failure = self.ingest()
        self.assertTrue(response["isError"])
        self.assertIn("incomplete knowledge store schema", failure["detail"])
        self.assertEqual(before, self.snapshot())

    def test_index_failure_rolls_back_whole_batch_and_does_not_fallback(self):
        before = self.snapshot()
        with mock.patch.object(builder, "insert_chunks", side_effect=sqlite3.OperationalError("injected disk full")) as insert:
            with mock.patch.object(self.server["kb_cli"], "run_cli", side_effect=AssertionError("writer replayed")):
                response, failure = self.ingest([self.entry(), self.entry("second")])
        self.assertTrue(response["isError"])
        self.assertEqual(failure["commit_status"], "unverified")
        insert.assert_called_once()
        self.assertEqual(before, self.snapshot())
        self.assert_ok(self.server["kb_get"]({"doc_id": "work-model/baseline"}))
        self.assert_ok(self.ingest()[0])

    def test_response_failure_after_commit_never_replays_write(self):
        original = builder.build_index
        def commit_then_lose_response(*args, **kwargs):
            original(*args, **kwargs)
            raise OSError("injected lost response")
        with mock.patch.object(builder, "build_index", side_effect=commit_then_lose_response) as write:
            response, failure = self.ingest()
        self.assertTrue(response["isError"])
        self.assertEqual(failure["commit_status"], "unverified")
        write.assert_called_once()
        self.assertEqual(self.rows("select count(*) from knowledge_revisions where doc_id='work-model/incoming'"), [(1,)])
        self.assert_ok(self.server["kb_get"]({"doc_id": "work-model/incoming"}))

    def test_concurrent_writer_keeps_its_revision_and_rejects_stale_plan(self):
        test = self
        class RacingEmbedding(LocalEmbedding):
            def embed(self, texts):
                test.assert_ok(test.ingest([test.entry("other-writer")])[0])
                return super().embed(texts)
        response, failure = self.ingest(embedding=RacingEmbedding)
        self.assertTrue(response["isError"])
        self.assertIn("changed concurrently", failure["detail"])
        self.assertEqual(self.rows("select doc_id from knowledge_documents order by doc_id"),
                         [("work-model/baseline",), ("work-model/other-writer",)])

    def server_command(self):
        # Real service/protocol/transactions; this bootstrap replaces only the
        # offline embedding computation, not the writer or SQLite permissions.
        boot = self.base / "test-service.py"
        boot.write_text(
            "import runpy, sys\nfrom pathlib import Path\n"
            f"sys.path.insert(0, {str(ROOT / 'tools/kb-index')!r})\n"
            "import build, numpy as np\n"
            "class Embedding:\n"
            "    def __init__(self, **kwargs): pass\n"
            "    def embed(self, texts): return [np.ones(4, dtype=np.float32) for _ in texts]\n"
            "build.TextEmbedding = Embedding\n"
            f"server = runpy.run_path({str(ROOT / 'tools/kb-mcp/server.py')!r})\n"
            "server['_DIRECT_RUNTIMES']['build'] = build\n"
            "raise SystemExit(server['main']())\n", encoding="utf-8")
        return [sys.executable, "-B", str(boot)]

    def rpc(self, frames, command=None):
        done = subprocess.run(command or self.server_command(), input=HANDSHAKE + frames,
                              cwd=self.project, env=os.environ.copy(), capture_output=True, timeout=25)
        self.assertEqual(done.returncode, 0, done.stderr.decode("utf-8", errors="replace"))
        return [json.loads(line) for line in done.stdout.splitlines()][1:]

    def test_stdio_large_document_is_accepted_and_discoverable_without_dependencies(self):
        entry = self.entry(suffix="\n" + "bounded specimen " * 5000 + "\n")
        request = encoded(call(3, "kb_ingest", documents=[entry], dry_run=True))
        self.assertGreater(len(request), 65536)
        before = self.database.read_bytes()
        rows = self.rpc(encoded({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}) + request)
        tool = next(item for item in rows[0]["result"]["tools"] if item["name"] == "kb_ingest")
        self.assertFalse(tool["annotations"]["readOnlyHint"])
        self.assertEqual(set(tool["inputSchema"]["properties"]), {"documents", "dry_run", "op_key"})
        self.assert_ok(rows[1]["result"])
        self.assertEqual(before, self.database.read_bytes())
        rows = self.rpc(encoded({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
                        [sys.executable, "-S", "-B", str(ROOT / "tools/kb-mcp/server.py")])
        self.assertIn("kb_ingest", [tool["name"] for tool in rows[0]["result"]["tools"]])

    def test_frame_limits_and_failed_write_leave_next_stdio_request_usable(self):
        oversized = encoded(call(2, "kb_ingest", documents=[self.entry(suffix="x" * (8 * 1024 * 1024))]))
        read_oversized = encoded(call(3, "kb_search", query="x" * 65536))
        rows = self.rpc(oversized + read_oversized
                        + encoded(call(4, "kb_ingest", documents=[{**self.entry(), "content": "invalid"}]))
                        + encoded(call(5, "kb_ingest", documents=[self.entry()]))
                        + encoded(call(6, "kb_get", doc_id="work-model/incoming")))
        self.assertEqual([row["error"]["code"] for row in rows[:2]], [-32600, -32600])
        self.assertTrue(rows[2]["result"]["isError"])
        self.assert_ok(rows[3]["result"])
        self.assert_ok(rows[4]["result"])

    def restricted_command(self, command, *, deny_fixture=True):
        production = Path(os.environ["SULDE_ISOLATED_TEST_PRODUCTION_ROOT"]).resolve()
        roots = [production, self.home] if deny_fixture else [production]
        profile = '(version 1) (allow default) ' + ' '.join(
            '(deny file-write* (subpath ' + json.dumps(str(root)) + '))' for root in roots)
        return [shutil.which("sandbox-exec"), "-p", profile, *command]

    def require_permission_driver(self):
        if os.environ.get("SULDE_KB_PERMISSION_PROOF") != "1":
            self.skipTest("native sandboxes cannot nest; run tests/kb_ingest_permission_proof.py separately")

    @unittest.skipUnless(sys.platform == "darwin" and shutil.which("sandbox-exec"), "requires macOS native sandbox")
    def test_service_without_directory_permission_reports_failure_but_can_still_read(self):
        self.require_permission_driver()
        before = self.snapshot()
        rows = self.rpc(encoded(call(2, "kb_ingest", documents=[self.entry()]))
                        + encoded(call(3, "kb_get", doc_id="work-model/baseline")),
                        self.restricted_command(self.server_command()))
        self.assertTrue(rows[0]["result"]["isError"])
        failure = json.loads(rows[0]["result"]["content"][0]["text"])
        self.assertIn(failure["error_type"], {"OperationalError", "PermissionError"})
        self.assertEqual(failure["commit_status"], "unverified")
        self.assertEqual(before, self.snapshot())
        self.assert_ok(rows[1]["result"])

    @unittest.skipUnless(sys.platform == "darwin" and shutil.which("sandbox-exec"), "requires macOS native sandbox")
    def test_restricted_project_submits_to_service_with_directory_permission(self):
        self.require_permission_driver()
        request_file = self.project / "requests.jsonl"
        request_file.write_bytes(HANDSHAKE + encoded(call(2, "kb_ingest", documents=[self.entry()])))
        client = self.project / "client.py"
        client.write_text(
            "import json, os, sqlite3, sys\nfrom pathlib import Path\n"
            "connection = sqlite3.connect(sys.argv[1])\n"
            "try:\n"
            "    connection.execute(\"INSERT INTO meta VALUES ('client-write-probe','forbidden')\")\n"
            "    raise AssertionError('client could write shared database')\n"
            "except sqlite3.OperationalError as error:\n"
            "    denial = str(error)\n"
            "finally:\n    connection.rollback()\n    connection.close()\n"
            "with os.fdopen(int(sys.argv[2]), 'wb') as writer:\n"
            "    writer.write(Path(sys.argv[4]).read_bytes())\n"
            "with os.fdopen(int(sys.argv[3]), 'rb') as reader:\n"
            "    rows = [json.loads(reader.readline()), json.loads(reader.readline())]\n"
            "print(json.dumps({'direct_write_denial': denial, 'service_response': rows[1]}))\n",
            encoding="utf-8")
        with subprocess.Popen(self.restricted_command(self.server_command(), deny_fixture=False),
                              cwd=self.base, env=os.environ.copy(),
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as service:
            try:
                command = [sys.executable, "-B", str(client), str(self.database),
                           str(service.stdin.fileno()), str(service.stdout.fileno()), str(request_file)]
                done = subprocess.run(self.restricted_command(command), cwd=self.project,
                    env=os.environ.copy(), capture_output=True, text=True, encoding="utf-8", errors="replace",
                    pass_fds=(service.stdin.fileno(), service.stdout.fileno()), timeout=25)
            finally:
                service.stdin.close()
                service.wait(timeout=10)
            stderr = service.stderr.read().decode("utf-8", errors="replace")
        self.assertEqual(done.returncode, 0, done.stderr + stderr)
        self.assertEqual(service.returncode, 0, stderr)
        proof = json.loads(done.stdout)
        self.assertIn("readonly", proof["direct_write_denial"])
        self.assert_ok(proof["service_response"]["result"])
        self.assertEqual(self.rows("select count(*) from knowledge_documents where doc_id='work-model/incoming'"), [(1,)])
        self.assertEqual(self.rows("select value from meta where key='client-write-probe'"), [])


if __name__ == "__main__":
    unittest.main()
