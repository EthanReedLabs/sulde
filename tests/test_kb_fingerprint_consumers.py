import importlib.util
import sys
import os
import sqlite3
import tempfile
import unittest
from unittest import mock
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
KB_INDEX = ROOT / "tools" / "kb-index"
sys.path.insert(0, str(KB_INDEX))

from corpus_manifest import build_manifest, write_manifest  # noqa: E402


def load_module(name: str, relative: Path):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {relative}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FingerprintConsumerTest(unittest.TestCase):
    def test_migrated_freshness_uses_database_revision_not_installed_corpus(self):
        freshness = load_module("independent_freshness", Path("hooks/lib/kb_freshness.py"))
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            database = home / "kb.db"
            with sqlite3.connect(database) as c:
                c.execute("CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT)")
                c.execute("CREATE TABLE knowledge_documents(doc_id TEXT)")
                c.execute("CREATE TABLE knowledge_revisions(doc_id TEXT)")
                c.executemany("INSERT INTO meta VALUES (?,?)", [
                    ("knowledge_store_schema", "1"), ("knowledge_revision", "2"),
                    ("knowledge_indexed_revision", "2"), ("schema_version", "3")])
            with mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(home)}), \
                    mock.patch.object(freshness, "_corpus_fingerprint", side_effect=AssertionError("package must not decide")), \
                    mock.patch.object(freshness.kb_cli, "spawn_cli") as spawn:
                freshness.run({})
                self.assertEqual([c.args[2] for c in spawn.call_args_list], ["search"])
                with sqlite3.connect(database) as c:
                    c.execute("UPDATE meta SET value='1' WHERE key='knowledge_indexed_revision'")
                spawn.reset_mock()
                freshness.run({})
                self.assertEqual([c.args[2] for c in spawn.call_args_list], ["build", "search"])

    def test_missing_migration_marker_is_unknown_and_does_not_rebuild_from_package(self):
        freshness = load_module("damaged_independent_freshness", Path("hooks/lib/kb_freshness.py"))
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            database = home / "kb.db"
            with sqlite3.connect(database) as c:
                c.execute("CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT)")
                c.execute("CREATE TABLE knowledge_documents(doc_id TEXT)")
                c.execute("CREATE TABLE knowledge_revisions(doc_id TEXT)")
            self.assertIsNone(freshness.kb_cli.independent_index_state(database))
            with sqlite3.connect(database) as c:
                c.execute("INSERT INTO knowledge_revisions VALUES ('preserved-history')")
            state = freshness.kb_cli.independent_index_state(database)
            self.assertIsNotNone(state)
            self.assertEqual(state["authority"], "unknown")
            with mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(home)}), \
                    mock.patch.object(freshness, "_corpus_fingerprint", side_effect=AssertionError("no legacy fallback")), \
                    mock.patch.object(freshness.kb_cli, "spawn_cli") as spawn:
                freshness.run({})
                self.assertEqual([call.args[2] for call in spawn.call_args_list], ["search"])

    def test_consumers_return_manifest_fingerprint_and_reject_changed_document(self) -> None:
        freshness = load_module("test_kb_freshness", Path("hooks/lib/kb_freshness.py"))
        status = load_module("test_sulde_status", Path("scripts/kb/sulde-status.py"))

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            relative = Path("knowledge/work-model/example.md")
            target = root / relative
            target.parent.mkdir(parents=True)
            target.write_text("fixture\n", encoding="utf-8")
            expected = build_manifest(root, [relative])
            write_manifest(root, expected)

            self.assertEqual(
                freshness._corpus_fingerprint(root), expected.corpus_sha256
            )
            self.assertEqual(status.current_fingerprint(root), expected.corpus_sha256)

            target.write_text("changed\n", encoding="utf-8")
            self.assertIsNone(freshness._corpus_fingerprint(root))
            self.assertIsNone(status.current_fingerprint(root))


if __name__ == "__main__":
    unittest.main()
