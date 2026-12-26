"""Actual auto-sediment CLI with synthetic originals; no paid/model calls."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest
from unittest import mock
import runpy

from tests import test_auto_sediment as fixtures

ROOT = Path(os.environ.get("SULDE_HEALTH_TEST_ROOT", fixtures.ROOT))
sys.path.insert(0, str(ROOT / "tools/kb-index"))
import document_store as store
from common import create_schema


class DatabaseSedimentTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.AutoSedimentIntegrationTests("runTest")
        original_root = fixtures.ROOT
        fixtures.ROOT = ROOT
        try:
            self.fixture.setUp()
        finally:
            fixtures.ROOT = original_root
        self.addCleanup(self.fixture.tearDown)
        self.home = self.fixture.home
        self.repo = self.fixture.repo
        self.fixture.mock_kb_root = self.repo / "tools/kb-index"
        (self.fixture.mock_kb_root / "search.py").write_text(fixtures.MOCK_KB_INDEX, encoding="utf-8")
        self.source_path = self.repo / "knowledge/anti-patterns/0028-synthetic-existing.md"
        self.original = self.source_path.read_text(encoding="utf-8")
        self.originals = {}
        self.database = self.home / "kb.db"
        with closing(sqlite3.connect(self.database)) as connection, connection:
            create_schema(connection)
            store.create_store(connection)
        self.put("ap-0028")

    def put(self, doc_id, suffix=""):
        number = doc_id.removeprefix("ap-")
        content = self.original.replace("ap-0028", doc_id) + suffix
        relative = f"knowledge/anti-patterns/{number}-synthetic-existing.md"
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.row_factory = sqlite3.Row
            originals = store.load(connection)
            old = originals.get(doc_id)
            item = store.original(relative, content, "curated", "synthetic-test",
                                  old.revision + 1 if old else 1)
            originals[doc_id] = item
            revision = store.persist(connection, store.version(connection), originals)
            connection.executemany("INSERT OR REPLACE INTO meta VALUES (?,?)",
                                   [("knowledge_indexed_revision", str(revision)), ("schema_version", "3")])
        self.originals[doc_id] = item

    def decide(self, lesson="MERGE_CANDIDATE"):
        self.fixture.write_candidates(lesson)
        result = self.fixture.run_auto(extra_arguments=["--decide-only"])
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        paths = list((self.home / "sediment-runs").glob("decisions-*.jsonl"))
        self.assertEqual(len(paths), 1)
        return paths[0].stem.removeprefix("decisions-")

    def apply(self, run_id):
        return self.fixture.run_auto(extra_arguments=["--apply", run_id])

    def payload(self, run_id):
        path = self.home / "sediment-runs" / f"import-{run_id}.json"
        self.assertTrue(path.is_file(), "review import must exist, not only a source branch")
        return json.loads(path.read_text(encoding="utf-8"))

    def platform_provider(self):
        branch = '''if "PLATFORM_DIRECTORY_" in prompt:
    directory = ("cross" if "PLATFORM_DIRECTORY_INVALID" in prompt else
                 "mobile-android-ios" if "PLATFORM_DIRECTORY_MOBILE" in prompt else "android")
    platform = "android" if directory == "android" else "cross"
    identity = f"platform-kb/{directory}/synthetic-platform"
    markdown = v2_document(
        "Synthetic platform path", "Synthetic platform path contract",
        "平台目录不符合实际消费者约定。", "目录和元数据枚举混用",
        "按实际目录规范保留候选并校验结果", doc_id=identity,
    ).replace("container: anti-patterns", "container: platform-kb").replace(
        "platform: cross", f"platform: {platform}")
    emit("new", "platform-kb", doc_id=identity, markdown=markdown)
elif "SLOW_CANDIDATE" in prompt:'''
        self.fixture.mock_llm.write_text(fixtures.MOCK_LLM.replace(
            'if "SLOW_CANDIDATE" in prompt:', branch), encoding="utf-8")

    def test_platform_directory_normal_control(self):
        self.platform_provider()
        self.fixture.write_candidates("PLATFORM_DIRECTORY_ANDROID")
        before = self.database.read_bytes()
        result = self.fixture.run_auto()
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        run_id = self.fixture.run_id(result.stdout)
        proposed = store.apply_import(self.originals, self.payload(run_id))
        item = proposed["platform-kb/android/synthetic-platform"]
        self.assertEqual(item.document.platform, "android")
        self.assertEqual(self.database.read_bytes(), before)

    def test_invalid_platform_directory_is_unsure_without_repeating_provider(self):
        self.platform_provider()
        self.fixture.write_candidates("PLATFORM_DIRECTORY_INVALID", "NEW_CANDIDATE")
        counter = self.home / "provider-count.txt"
        environment = {"MOCK_LLM_COUNT": str(counter)}
        before = self.database.read_bytes()
        result = self.fixture.run_auto(extra_environment=environment)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("new=1 merge=0 skip=0 unsure=1", result.stdout)
        run_id = self.fixture.run_id(result.stdout)
        records = self.fixture.decision_records(run_id)
        self.assertEqual(records[0]["decision"]["action"], "unsure")
        self.assertIn("unsupported platform directory: cross", records[0]["decision"]["reason"])
        self.assertIn("draft_sha256=", records[0]["decision"]["reason"])
        payload = self.payload(run_id)
        self.assertFalse(any("platform-kb/cross/" in d["source_path"] for d in payload["documents"]))
        proposed = store.apply_import(self.originals, payload)
        self.assertIn("ap-0029", proposed)
        self.assertEqual(self.database.read_bytes(), before)
        candidates = (self.home / "distill-candidates.md").read_text(encoding="utf-8")
        self.assertIn("PLATFORM_DIRECTORY_INVALID（❓ 证据不足待裁决）", candidates)
        self.assertEqual(counter.read_text(encoding="utf-8"), "2")
        again = self.fixture.run_auto(extra_environment=environment)
        self.assertEqual(again.returncode, 0, again.stderr + again.stdout)
        self.assertIn("无待处理", again.stdout)
        self.assertEqual(counter.read_text(encoding="utf-8"), "2")
        self.assertEqual(self.database.read_bytes(), before)

    def test_platform_directory_alias_uses_canonical_metadata(self):
        self.platform_provider()
        self.fixture.write_candidates("PLATFORM_DIRECTORY_MOBILE")
        before = self.database.read_bytes()
        result = self.fixture.run_auto()
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        run_id = self.fixture.run_id(result.stdout)
        proposed = store.apply_import(self.originals, self.payload(run_id))
        item = proposed["platform-kb/mobile-android-ios/synthetic-platform"]
        self.assertEqual(item.document.platform, "cross")
        self.assertEqual(self.database.read_bytes(), before)

    def test_missing_platform_contract_is_failure_not_candidate_uncertainty(self):
        self.platform_provider()
        self.fixture.write_candidates("PLATFORM_DIRECTORY_ANDROID")
        (self.repo / "scripts/kb/lint-frontmatter.py").unlink()
        counter = self.home / "provider-count.txt"
        candidates = self.home / "distill-candidates.md"
        before_candidates = candidates.read_bytes()
        before_database = self.database.read_bytes()
        result = self.fixture.run_auto(extra_environment={"MOCK_LLM_COUNT": str(counter)})
        self.assertEqual(result.returncode, 2, result.stderr + result.stdout)
        self.assertIn("lint-frontmatter.py", result.stderr)
        self.assertFalse(counter.exists(), "unavailable contract must fail before provider execution")
        self.assertEqual(candidates.read_bytes(), before_candidates)
        self.assertEqual(self.database.read_bytes(), before_database)

    def test_legacy_platform_alias_uses_canonical_metadata(self):
        self.platform_provider()
        self.database.unlink()  # Exercise the existing source/Git workflow.
        self.fixture.write_candidates("PLATFORM_DIRECTORY_MOBILE")
        before = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo)
        result = self.fixture.run_auto()
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        branch = self.fixture.surgery_branch(result.stdout)
        relative = "knowledge/platform-kb/mobile-android-ios/synthetic-platform.md"
        content = subprocess.check_output(["git", "show", f"{branch}:{relative}"],
                                          cwd=self.repo).decode("utf-8")
        item = store.original(relative, content, "package", "synthetic-legacy")
        self.assertEqual(item.document.platform, "cross")
        self.assertEqual(subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo), before)
        self.assertFalse(self.database.exists())

    def test_cached_invalid_platform_decision_is_preserved_and_rejected(self):
        self.platform_provider()
        run_id = self.decide("PLATFORM_DIRECTORY_ANDROID")
        path = self.home / "sediment-runs" / f"decisions-{run_id}.jsonl"
        record = json.loads(path.read_text(encoding="utf-8"))
        decision = record["decision"]
        decision["doc_id"] = decision["doc_id"].replace("/android/", "/cross/")
        decision["markdown"] = decision["markdown"].replace("/android/", "/cross/")
        path.write_text(json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")
        before_decisions = path.read_bytes()
        candidates = self.home / "distill-candidates.md"
        before_candidates = candidates.read_bytes()
        before_database = self.database.read_bytes()
        counter = self.home / "apply-provider-count.txt"
        result = self.fixture.run_auto(extra_arguments=["--apply", run_id],
                                       extra_environment={"MOCK_LLM_COUNT": str(counter)})
        self.assertEqual(result.returncode, 2, result.stderr + result.stdout)
        self.assertIn("unsupported platform directory: cross", result.stderr)
        self.assertIn("candidate_line_index=", result.stderr)
        self.assertIn("draft_sha256=", result.stderr)
        self.assertEqual(path.read_bytes(), before_decisions)
        self.assertEqual(candidates.read_bytes(), before_candidates)
        self.assertEqual(self.database.read_bytes(), before_database)
        self.assertFalse(counter.exists())
        self.assertFalse((self.home / "sediment-runs" / f"import-{run_id}.json").exists())

    def test_fixture_connections_commit_and_release_database_handles(self):
        self.put("ap-0029")
        with closing(sqlite3.connect(self.database)) as connection:
            connection.row_factory = sqlite3.Row
            originals = store.load(connection)
            self.assertEqual(set(originals), {"ap-0028", "ap-0029"})
        moved = self.database.with_suffix(".fixture-moved")
        self.database.rename(moved)
        moved.rename(self.database)
        with closing(sqlite3.connect(self.database)) as connection:
            connection.row_factory = sqlite3.Row
            self.assertEqual(set(store.load(connection)), {"ap-0028", "ap-0029"})

    def test_database_only_target_and_dependency_use_formal_identity(self):
        self.put("ap-0029")
        # Source omits the target; both target and relation remain in the DB.
        subprocess.run(["git", "rm", str(self.source_path.relative_to(self.repo))],
                       cwd=self.repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-qm", "fixture: source no longer owns originals"],
                       cwd=self.repo, check=True)
        self.fixture.mock_llm.write_text(fixtures.MOCK_LLM.replace(
            'doc_id="ap-0028",', 'doc_id="ap-0028", related="ap-0029",'), encoding="utf-8")
        before = self.database.read_bytes()
        run_id = self.decide()
        result = self.apply(run_id)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("merge=1", result.stdout)
        payload = self.payload(run_id)
        merged = store.apply_import(self.originals, payload)["ap-0028"]
        self.assertIn("ap-0029", merged.document.related)
        self.assertEqual(payload["documents"][0]["expected_sha256"],
                         self.originals["ap-0028"].document.sha256)
        self.assertEqual(self.database.read_bytes(), before)
        self.assertFalse(self.source_path.exists())
        self.assertIn("database_ingested=false", result.stdout)

    def test_occupied_number_is_not_reallocated(self):
        self.put("ap-0029")
        run_id = self.decide("NEW_CANDIDATE")
        result = self.apply(run_id)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        candidates = (self.home / "distill-candidates.md").read_text(encoding="utf-8")
        self.assertIn("候选已成文待入库 ap-0030", candidates)
        applied = store.apply_import(self.originals, self.payload(run_id))
        self.assertEqual(applied["ap-0029"], self.originals["ap-0029"])
        self.assertIn("ap-0030", applied)

    def test_database_only_dependency_does_not_fail_source_lint(self):
        self.put("ap-0029")
        self.fixture.mock_llm.write_text(fixtures.MOCK_LLM.replace(
            'doc_id="ap-0028",', 'doc_id="ap-0028", related="ap-0029",'), encoding="utf-8")
        before_source = self.source_path.read_bytes()
        before_db = self.database.read_bytes()
        run_id = self.decide()
        result = self.apply(run_id)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        payload = self.payload(run_id)
        self.assertIn("ap-0029", payload["documents"][0]["content"])
        self.assertEqual(self.source_path.read_bytes(), before_source)
        self.assertEqual(self.database.read_bytes(), before_db)

        # Existing public ingestion entry can validate the artifact without a
        # model/embedding or DB write. Production ingest remains a separate action.
        dry_run = subprocess.run(
            [sys.executable, "-B", str(ROOT / "tools/kb-index/build.py"),
             "--repo-root", str(self.repo), "--ingest",
             str(self.home / "sediment-runs" / f"import-{run_id}.json"), "--dry-run"],
            env={**os.environ, "SULDE_KB_HOME": str(self.home)},
            capture_output=True, text=True, encoding="utf-8", errors='replace', timeout=30,
        )
        self.assertEqual(dry_run.returncode, 0, dry_run.stderr)
        plan = json.loads(dry_run.stdout)
        self.assertEqual(plan["commit_status"], "not_started")
        self.assertEqual(plan["counts"]["updated"], 1)
        self.assertEqual(self.database.read_bytes(), before_db)

    def legacy_original(self):
        self.original = ("---\ndoc_id: ap-0028\ncontainer: anti-patterns\nplatform: cross\n"
                         "summary: Existing reviewed legacy text\n---\n\n# Existing\n\nKeep this exact body.\n")
        self.put("ap-0028")
        return self.originals["ap-0028"]

    def test_valid_new_draft_can_add_backlink_to_unchanged_legacy_document(self):
        old = self.legacy_original()
        before_db, before_source = self.database.read_bytes(), self.source_path.read_bytes()
        run_id = self.decide("NEW_CANDIDATE")
        result = self.apply(run_id)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        payload = self.payload(run_id)
        proposed = store.apply_import(self.originals, payload)
        self.assertIn("ap-0029", proposed["ap-0028"].document.related)
        self.assertIn("ap-0028", proposed["ap-0029"].document.related)
        self.assertEqual(proposed["ap-0028"].content.split("---", 2)[2], old.content.split("---", 2)[2])
        self.assertNotIn("sedimentation_schema:", proposed["ap-0028"].content)
        self.assertEqual(proposed["ap-0028"].revision, old.revision + 1)
        self.assertEqual(store.apply_import(proposed, payload), proposed)
        self.assertEqual(self.database.read_bytes(), before_db)
        self.assertEqual(self.source_path.read_bytes(), before_source)
        dry = subprocess.run([sys.executable, "-B", str(ROOT / "tools/kb-index/build.py"),
            "--repo-root", str(self.repo), "--ingest", str(self.home / "sediment-runs" / f"import-{run_id}.json"),
            "--dry-run"], env={**os.environ, "SULDE_KB_HOME": str(self.home)}, capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=30)
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertEqual(self.database.read_bytes(), before_db)

    def test_legacy_backlink_exception_never_accepts_body_edits_new_legacy_or_wrong_cas(self):
        old = self.legacy_original()
        auto = runpy.run_path(str(ROOT / "scripts/kb/auto-sediment.py"))
        related = auto["reverse_link_text"](old.content, "ap-0029")
        # Fixture provider text is a real function in a subprocess; the existing
        # reviewed source document supplies this independent valid v2 control.
        content = self.fixture.repo.joinpath("knowledge/anti-patterns/0028-synthetic-existing.md").read_text(encoding="utf-8")
        new = store.original("knowledge/anti-patterns/0029-synthetic-new.md", content.replace("ap-0028", "ap-0029"), "curated", "synthetic-test")
        originals = {**self.originals, "ap-0029": new}
        entry = {"source_path": old.document.path.as_posix(), "content": related,
                 "source_ref": "synthetic-backlink", "expected_sha256": old.document.sha256}
        variants = [
            {**entry, "content": related.replace("Keep this exact body.", "Changed body.")},
            {**entry, "expected_sha256": "0" * 64},
            {**entry, "source_path": "knowledge/anti-patterns/0030-synthetic-legacy.md",
             "content": old.content.replace("ap-0028", "ap-0030"), "expected_sha256": None},
            {**entry, "content": related.replace("Existing reviewed legacy text", "A changed summary")},
            {**entry, "content": related.replace("related: [ap-0029]", "related: [ap-0999]")},
        ]
        for variant in variants:
            with self.subTest(variant=variant["source_path"]), self.assertRaises(store.StoreError):
                store.apply_import(originals, {"schema": "sulde-knowledge-import-v1", "documents": [variant]})

    def test_reverse_link_preserves_legacy_body_bytes_and_existing_relations(self):
        old = self.legacy_original()
        auto = runpy.run_path(str(ROOT / "scripts/kb/auto-sediment.py"))
        for original in (old.content, old.content.rstrip("\n"), old.content.replace("\n", "\r\n")):
            with self.subTest(ending=repr(original[-2:])):
                added = auto["reverse_link_text"](original, "ap-0029")
                self.assertEqual(added.split("---", 2)[2], original.split("---", 2)[2])
                before = store.original(old.document.path.as_posix(), original, "curated", "synthetic-test")
                after = store.original(old.document.path.as_posix(), added, "curated", "synthetic-test")
                self.assertTrue(store._legacy_relation_append(before, after))
                again = auto["reverse_link_text"](added, "ap-0030")
                self.assertEqual(again.split("---", 2)[2], original.split("---", 2)[2])
                self.assertIn("ap-0029", store.original(old.document.path.as_posix(), again, "curated", "synthetic-test").document.related)
                self.assertFalse(store._legacy_relation_append(after, before))

    def test_legacy_backlink_uses_existing_parser_delimiter_rules(self):
        self.legacy_original()
        self.put("ap-0029")
        old = store.original("knowledge/anti-patterns/0028-synthetic-existing.md",
            self.original.replace("---\n", "--- \n", 2), "curated", "synthetic-original")
        auto = runpy.run_path(str(ROOT / "scripts/kb/auto-sediment.py"))
        content = auto["reverse_link_text"](old.content, "ap-0029")
        result = store.apply_import({**self.originals, "ap-0028": old}, {
            "schema": "sulde-knowledge-import-v1", "documents": [{
                "source_path": old.document.path.as_posix(), "content": content,
                "expected_sha256": old.document.sha256, "source_ref": "synthetic-backlink"}]})
        self.assertEqual(result["ap-0028"].document.related, ("ap-0029",))
        self.assertEqual(result["ap-0028"].content, content)
        self.assertNotIn("sedimentation_schema:", result["ap-0028"].content)

    def test_stale_target_preserves_decision_candidates_and_database(self):
        run_id = self.decide()
        decisions = self.home / "sediment-runs" / f"decisions-{run_id}.jsonl"
        before_decisions = decisions.read_bytes()
        candidates = self.home / "distill-candidates.md"
        before_candidates = candidates.read_bytes()
        self.put("ap-0028", "\nConcurrent update.\n")
        before_db = self.database.read_bytes()
        result = self.apply(run_id)
        self.assertEqual(result.returncode, 2, result.stderr + result.stdout)
        self.assertIn("changed", result.stderr)
        self.assertEqual(decisions.read_bytes(), before_decisions)
        self.assertEqual(candidates.read_bytes(), before_candidates)
        self.assertEqual(self.database.read_bytes(), before_db)
        self.assertFalse((self.home / "sediment-runs" / f"import-{run_id}.json").exists())

    def test_unrelated_revision_does_not_invalidate_draft(self):
        run_id = self.decide()
        self.put("ap-0040")
        result = self.apply(run_id)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("merge=1", result.stdout)

    def test_missing_dependency_does_not_publish_or_mark_done(self):
        self.fixture.mock_llm.write_text(fixtures.MOCK_LLM.replace(
            'doc_id="ap-0028",', 'doc_id="ap-0028", related="ap-0999",'), encoding="utf-8")
        run_id = self.decide()
        before = self.database.read_bytes()
        candidates = self.home / "distill-candidates.md"
        before_candidates = candidates.read_bytes()
        result = self.apply(run_id)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ap-0999", result.stderr)
        self.assertIn(f"run_id={run_id}", result.stderr)
        self.assertIn("candidate_line_index=", result.stderr)
        self.assertIn("draft_sha256=", result.stderr)
        self.assertEqual(candidates.read_bytes(), before_candidates)
        self.assertEqual(self.database.read_bytes(), before)

    def test_corrupt_database_preflight_has_zero_model_calls(self):
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("UPDATE knowledge_documents SET sha256=?", ("0" * 64,))
        counter = self.home / "model-count.txt"
        self.fixture.write_candidates("MERGE_CANDIDATE")
        result = self.fixture.run_auto(extra_arguments=["--decide-only"],
                                       extra_environment={"MOCK_LLM_COUNT": str(counter)})
        self.assertEqual(result.returncode, 2, result.stderr + result.stdout)
        self.assertFalse(counter.exists())

    def test_missing_binding_or_digest_mismatch_never_creates_review(self):
        run_id = self.decide()
        path = self.home / "sediment-runs" / f"decisions-{run_id}.jsonl"
        row = json.loads(path.read_text(encoding="utf-8"))
        original = json.loads(json.dumps(row))
        variants = []
        row.pop("knowledge_base", None)
        variants.append(row)
        incomplete = json.loads(json.dumps(original))
        incomplete["knowledge_base"]["documents"] = {}
        variants.append(incomplete)
        corrupt = json.loads(json.dumps(original))
        corrupt["knowledge_base"]["documents"]["ap-0028"]["sha256"] = "0" * 64
        variants.append(corrupt)
        for variant in variants:
            with self.subTest(variant=variant.get("knowledge_base")):
                path.write_text(json.dumps(variant) + "\n", encoding="utf-8")
                before = path.read_bytes()
                result = self.apply(run_id)
                self.assertEqual(result.returncode, 2, result.stderr + result.stdout)
                self.assertEqual(path.read_bytes(), before)
                self.assertFalse((self.home / "sediment-runs" / f"import-{run_id}.json").exists())

    def test_review_replay_is_exclusive_and_never_ingests(self):
        run_id = self.decide()
        candidates = self.home / "distill-candidates.md"
        pending = candidates.read_bytes()
        before_db = self.database.read_bytes()
        first = self.apply(run_id)
        self.assertEqual(first.returncode, 0, first.stderr)
        path = self.home / "sediment-runs" / f"import-{run_id}.json"
        reviewed = path.read_bytes()
        # Simulate interruption after artifact publication, before marker update.
        candidates.write_bytes(pending)
        second = self.apply(run_id)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(path.read_bytes(), reviewed)
        self.assertEqual(self.database.read_bytes(), before_db)
        candidates.write_bytes(pending)
        path.write_text("different preserved review\n", encoding="utf-8")
        conflict = self.apply(run_id)
        self.assertEqual(conflict.returncode, 2, conflict.stderr)
        self.assertEqual(path.read_text(encoding="utf-8"), "different preserved review\n")
        self.assertEqual(candidates.read_bytes(), pending)

    @unittest.skipUnless(os.name == "nt", "native Windows directory sync failure")
    def test_failed_review_sync_preserves_pending_then_exact_retry_acknowledges(self):
        import windows_secure_store as native
        run_id = self.decide()
        runtime = runpy.run_path(str(ROOT / "scripts/kb/auto-sediment.py"))
        run_apply = runtime["run_apply_phase"]
        candidates = self.home / "distill-candidates.md"
        before_candidates, before_db = candidates.read_bytes(), self.database.read_bytes()
        artifact = self.home / "sediment-runs" / f"import-{run_id}.json"
        original = native.Directory.flush
        def fail(directory):
            if directory.path == artifact.parent:
                raise OSError("fixture review sync failure")
            return original(directory)
        logged = mock.Mock(wraps=runtime["append_log"])
        with mock.patch.dict(run_apply.__globals__, {"append_log": logged}):
            with mock.patch.object(native.Directory, "flush", autospec=True, side_effect=fail):
                for _ in range(2):
                    with self.assertRaisesRegex(OSError, "fixture review sync failure"):
                        run_apply(None, self.home, candidates, run_id)
                    self.assertEqual(candidates.read_bytes(), before_candidates)
                    self.assertEqual(self.database.read_bytes(), before_db)
                    self.assertTrue(artifact.is_file())
                    self.assertEqual(logged.call_count, 0)
            exact = artifact.read_bytes(), artifact.stat().st_ino
            self.assertEqual(run_apply(None, self.home, candidates, run_id), 0)
            self.assertEqual(logged.call_count, 1)
            self.assertEqual((artifact.read_bytes(), artifact.stat().st_ino), exact)
            self.assertEqual(self.database.read_bytes(), before_db)
            self.assertNotEqual(candidates.read_bytes(), before_candidates)

    def test_concurrent_update_during_validation_and_final_ingest_cas(self):
        run_id = self.decide()
        sys.path.insert(0, str(ROOT / "scripts/kb"))
        runtime = runpy.run_path(str(ROOT / "scripts/kb/auto-sediment.py"))
        run_apply = runtime["run_apply_phase"]
        execute = runtime["run_command"]
        before_candidates = (self.home / "distill-candidates.md").read_bytes()

        def update_during_lint(arguments, **kwargs):
            result = execute(arguments, **kwargs)
            if any("kb-deny-lint.py" in item for item in arguments):
                self.put("ap-0028", "\nChanged during validation.\n")
            return result

        with mock.patch.dict(run_apply.__globals__, {"run_command": update_during_lint}):
            with self.assertRaisesRegex(runtime["SedimentError"], f"run_id={run_id} .*changed"):
                run_apply(None, self.home, self.home / "distill-candidates.md", run_id)
        self.assertEqual((self.home / "distill-candidates.md").read_bytes(), before_candidates)
        self.assertFalse((self.home / "sediment-runs" / f"import-{run_id}.json").exists())

    def test_reviewed_import_cannot_overwrite_later_change(self):
        run_id = self.decide()
        result = self.apply(run_id)
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = self.payload(run_id)
        self.put("ap-0028", "\nChanged after preview; formal ingest must check again.\n")
        with self.assertRaisesRegex(store.StoreError, "CAS conflict"):
            store.apply_import(self.originals, payload)

    def test_secret_rejection_preserves_pending_data(self):
        run_id = self.decide("SECRET_CANDIDATE")
        candidates = self.home / "distill-candidates.md"
        before = candidates.read_bytes()
        result = self.apply(run_id)
        self.assertEqual(result.returncode, 1, result.stderr + result.stdout)
        self.assertEqual(candidates.read_bytes(), before)
        self.assertFalse((self.home / "sediment-runs" / f"import-{run_id}.json").exists())

    def test_database_review_does_not_require_source_checkout_or_binding(self):
        self.fixture.write_candidates("NEW_CANDIDATE")
        runtime = self.fixture.package_runtime()
        before = self.database.read_bytes()
        result = self.fixture.run_auto(runtime=runtime)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("new=1", result.stdout)
        self.assertIn("branch=none", result.stdout)
        self.assertEqual(self.database.read_bytes(), before)

    def test_malformed_draft_is_retained_without_advancing_candidate(self):
        self.fixture.mock_llm.write_text(fixtures.MOCK_LLM.replace(
            'return f"""---', 'return f"""not-frontmatter'), encoding="utf-8")
        run_id = self.decide()
        path = self.home / "sediment-runs" / f"decisions-{run_id}.jsonl"
        before = path.read_bytes()
        candidates = self.home / "distill-candidates.md"
        pending = candidates.read_bytes()
        result = self.apply(run_id)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("frontmatter", result.stderr)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(candidates.read_bytes(), pending)

    def test_block_list_old_run_recovers_without_regeneration(self):
        self.fixture.mock_llm.write_text(fixtures.MOCK_LLM.replace(
            'f"related: [{related}]\\n"', 'f"related:\\n  - {related}\\n"'), encoding="utf-8")
        run_id = self.decide("NEW_CANDIDATE")
        path = self.home / "sediment-runs" / f"decisions-{run_id}.jsonl"
        original = path.read_bytes()
        self.assertIn("related:\\n  - ap-0028", original.decode('utf-8'))
        before_db = self.database.read_bytes()
        counter = self.home / 'forbidden-model-call'
        applied = self.fixture.run_auto(extra_arguments=['--apply', run_id],
                                       extra_environment={'MOCK_LLM_COUNT': str(counter)})
        self.assertEqual(applied.returncode, 0, applied.stderr + applied.stdout)
        self.assertFalse(counter.exists())
        self.assertEqual(path.read_bytes(), original)
        payload = self.payload(run_id)
        reviewed = store.apply_import(self.originals, payload)
        self.assertIn('ap-0028', reviewed['ap-0029'].document.related)
        self.assertIn('ap-0029', reviewed['ap-0028'].document.related)
        dry_run = subprocess.run(
            [sys.executable, '-B', str(ROOT / 'tools/kb-index/build.py'),
             '--repo-root', str(self.repo), '--ingest',
             str(self.home / 'sediment-runs' / f'import-{run_id}.json'), '--dry-run'],
            env={**os.environ, 'SULDE_KB_HOME': str(self.home)},
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=30,
        )
        self.assertEqual(dry_run.returncode, 0, dry_run.stderr)
        self.assertEqual(json.loads(dry_run.stdout)['commit_status'], 'not_started')
        self.assertEqual(self.database.read_bytes(), before_db)
        self.assertIn('database_ingested=false', applied.stdout)

    def test_draft_failure_identifies_run_candidate_and_digest(self):
        run_id = self.decide('NEW_CANDIDATE')
        path = self.home / 'sediment-runs' / f'decisions-{run_id}.jsonl'
        row = json.loads(path.read_text(encoding='utf-8'))
        row['decision']['markdown'] = row['decision']['markdown'].replace(
            'related: [ap-0028]', 'related:\n  - invalid: mapping')
        path.write_text(json.dumps(row, ensure_ascii=False) + '\n', encoding='utf-8')
        original = path.read_bytes()
        candidates = self.home / 'distill-candidates.md'
        before_candidates = candidates.read_bytes()
        before_db = self.database.read_bytes()
        result = self.apply(run_id)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn(f'run_id={run_id}', result.stderr)
        self.assertIn(f'candidate_line_index={row["candidate_line_index"]}', result.stderr)
        self.assertIn(hashlib.sha256(row['decision']['markdown'].encode()).hexdigest(), result.stderr)
        self.assertNotIn('invalid: mapping', result.stderr)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(candidates.read_bytes(), before_candidates)
        self.assertEqual(self.database.read_bytes(), before_db)
        self.assertFalse((self.home / 'sediment-runs' / f'import-{run_id}.json').exists())

    def test_invalid_middle_draft_never_publishes_partial_batch(self):
        self.fixture.write_candidates('NEW_CANDIDATE first', 'NEW_CANDIDATE middle',
                                      'NEW_CANDIDATE last')
        decided = self.fixture.run_auto(extra_arguments=['--decide-only'])
        self.assertEqual(decided.returncode, 0, decided.stderr)
        run_id = self.fixture.run_id(decided.stdout)
        path = self.home / 'sediment-runs' / f'decisions-{run_id}.jsonl'
        rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]
        self.assertEqual(len(rows), 3)
        draft = rows[1]['decision']['markdown']
        candidates = self.home / 'distill-candidates.md'
        before_candidates = candidates.read_bytes()
        before_db = self.database.read_bytes()
        valid_block = draft.replace('related: [ap-0028]', 'related:\n  - ap-0028')
        variants = {
            'syntax': draft.replace('related: [ap-0028]', 'related:\n  - bad: mapping'),
            'unbound_relation': draft.replace('related: [ap-0028]', 'related:\n  - ap-0999'),
            'quality': valid_block.replace('### 执行失败例', '### missing required example'),
        }
        counter = self.home / 'forbidden-model-call'
        for failure, content in variants.items():
            with self.subTest(failure=failure):
                rows[1]['decision']['markdown'] = content
                path.write_text(''.join(json.dumps(row, ensure_ascii=False) + '\n'
                                        for row in rows), encoding='utf-8')
                before_decisions = path.read_bytes()
                result = self.fixture.run_auto(extra_arguments=['--apply', run_id],
                    extra_environment={'MOCK_LLM_COUNT': str(counter)})
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn(f'run_id={run_id}', result.stderr)
                self.assertIn(f'candidate_line_index={rows[1]["candidate_line_index"]}', result.stderr)
                self.assertIn(hashlib.sha256(content.encode('utf-8')).hexdigest(), result.stderr)
                self.assertFalse(counter.exists())
                self.assertFalse((self.home / 'sediment-runs' / f'import-{run_id}.json').exists())
                self.assertEqual(path.read_bytes(), before_decisions)
                self.assertEqual(candidates.read_bytes(), before_candidates)
                self.assertEqual(self.database.read_bytes(), before_db)


if __name__ == "__main__":
    unittest.main()
