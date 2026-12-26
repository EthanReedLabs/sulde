"""Fault/recovery assertions against the production summary reader and writer."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts/kb"))
import event_observer as observer
import event_summary as summary

ROW = b'{"ts":"2026-10-21T00:00:00Z","message":"private-fixture"}\n'


def tree_state(root):
    result = {}
    for path in sorted(root.rglob("*")):
        info = path.lstat()
        data = os.readlink(path) if path.is_symlink() else (
            hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None)
        result[str(path.relative_to(root))] = (info.st_ino, info.st_mtime_ns, info.st_mode, data)
    return result


class SummaryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name) / "kb"
        self.home.mkdir()
        self.source = self.home / "notify-log.jsonl"
        self.source.write_bytes(ROW)

    def cache(self):
        key = observer._projection_cache.source_key("notification", "kb:notify-log.jsonl")
        return summary.cache_directory(self.home) / f"{key}.json"

    def check_truth(self, *, persist=True):
        value = summary.collect_summary(self.home, persist_cache=persist)
        truth = observer.collect_snapshot(self.home, use_cache=False, include_events=False)
        for key in ("summary", "sources", "asOfSeq", "sourceRevision", "privacy"):
            self.assertEqual(value[key], truth[key], key)
        return value

    def test_complete_bad_and_unsupported_rows_remain_visible_and_cacheable(self):
        self.source.write_bytes(ROW + b'{bad}\n[]\n' + ROW)
        advisory = self.home / "advisory/observations.jsonl"
        advisory.parent.mkdir(parents=True)
        advisory.write_bytes(b'{"schema":"future-advice-v99","time_ns":1761004800000000000}\n')
        self.check_truth()
        with mock.patch.object(observer, "_read_source_from_payload", side_effect=AssertionError("replay")), \
                mock.patch.object(observer, "_parse_source_text", side_effect=AssertionError("replay")):
            warm = summary.collect_summary(self.home, persist_cache=False)
        self.assertEqual(warm["summary"]["contract_violations"], 3)
        self.assertEqual(warm["projectionCache"]["rowsReplayed"], 0)

    def test_partial_final_line_not_sealed_then_completed_without_ghost_error(self):
        self.check_truth()
        accepted = self.cache().read_bytes()
        with self.source.open("ab") as stream:
            stream.write(b'{"ts":')
        torn = self.check_truth()
        self.assertEqual(torn["summary"]["invalid_rows"], 1)
        self.assertEqual(self.cache().read_bytes(), accepted)
        with self.source.open("ab") as stream:
            stream.write(b'"2026-10-21T00:00:02Z"}\n')
        recovered = self.check_truth()
        self.assertEqual(recovered["summary"]["invalid_rows"], 0)
        self.assertEqual(recovered["projectionCache"]["rowsReplayed"], 1)
        self.assertEqual(self.check_truth()["projectionCache"]["status"], "hit")

    def test_valid_unterminated_row_is_not_lost_or_counted_twice(self):
        self.source.write_bytes(ROW + ROW.rstrip(b"\n"))
        self.assertEqual(self.check_truth()["summary"]["events_total"], 2)
        with self.source.open("ab") as stream:
            stream.write(b"\n" + ROW)
        self.assertEqual(self.check_truth()["summary"]["events_total"], 3)

    def test_truncated_utf8_tail_preserves_whole_source_unreadable_semantics(self):
        self.check_truth()
        original = self.cache().read_bytes()
        self.source.write_bytes(ROW + b'{"message":"\xe4')
        failed = self.check_truth()
        self.assertEqual(failed["summary"]["sources_unreadable"], 1)
        self.assertEqual(failed["summary"]["events_total"], 0)
        self.assertEqual(self.cache().read_bytes(), original)
        self.source.write_bytes(ROW + ROW)
        self.assertTrue(self.check_truth()["summary"]["contract_healthy"])

    def test_empty_blank_crlf_and_unicode_line_positions(self):
        for data in (b"", b"\n\r\n", ROW.replace(b"\n", b"\r\n") + b'\n{bad}\r\n' + ROW,
                     ROW + '{"message":"中","ts":"2026-10-21T00:00:03Z"}\n'.encode("utf-8")):
            with self.subTest(data=data):
                self.source.write_bytes(data)
                self.check_truth()
                self.check_truth(persist=False)

    def test_rewrite_truncate_remove_restore_do_not_keep_ghost_counts(self):
        self.source.write_bytes(ROW * 30)
        self.check_truth()
        for data in (b'{bad}\n', ROW, b""):
            self.source.write_bytes(data)
            self.check_truth()
        self.source.unlink()
        self.assertEqual(self.check_truth()["summary"]["events_total"], 0)
        self.source.write_bytes(ROW * 2)
        self.assertEqual(self.check_truth()["summary"]["events_total"], 2)

    def test_unreadable_source_never_uses_cached_health_then_recovers(self):
        self.check_truth()
        before = tree_state(self.home)
        read = Path.read_bytes

        def denied(path):
            if path == self.source:
                raise PermissionError("injected source read failure")
            return read(path)

        with mock.patch.object(Path, "read_bytes", denied):
            failed = self.check_truth(persist=False)
        self.assertFalse(failed["summary"]["contract_healthy"])
        self.assertEqual(tree_state(self.home), before)
        self.assertTrue(self.check_truth()["summary"]["contract_healthy"])

    def test_json_document_exact_hash_reuse_and_replacement(self):
        path = self.home / "self-repair/pending.json"
        path.parent.mkdir()
        for raw in ('[]', '[{}]', '{broken'):
            path.write_text(raw, encoding="utf-8")
            self.check_truth()
            with mock.patch.object(observer, "_parse_document_payload", side_effect=AssertionError("replay")):
                self.assertEqual(summary.collect_summary(self.home)["projectionCache"]["status"], "hit")

    def test_settlement_added_removed_and_source_replaced_recomputes_open_truth(self):
        self.source.write_bytes(ROW + b"{bad}\n")
        first = self.check_truth()
        fingerprint = first["sources"][0]["violation_fingerprints"][0]
        path = self.home / "projections/event-settlements.jsonl"
        row = {"schema": "sulde-observation-settlement-v1", "at": "2026-10-21T00:01:00Z",
               "outcome": "superseded", "original_category": "invalid",
               "target_fingerprint": fingerprint, "actor": "human"}
        path.write_text(json.dumps(row) + "\n", encoding="utf-8")
        settled = self.check_truth()
        self.assertEqual(settled["summary"]["settled_contract_violations"], 1)
        self.assertTrue(settled["summary"]["contract_healthy"])
        self.check_truth(persist=False)
        path.unlink()
        self.assertFalse(self.check_truth()["summary"]["contract_healthy"])
        path.write_text(json.dumps(row) + "\n", encoding="utf-8")
        self.source.write_bytes(ROW + b"{different bad}\n")
        self.assertFalse(self.check_truth()["summary"]["contract_healthy"])

    def test_corrupt_version_generator_and_structural_cache_are_rebuilt(self):
        self.check_truth()
        original = self.cache().read_bytes()
        for field, value in (("version", 900), ("generator", "0" * 64), ("offset", True),
                             ("counts", []), ("report", {}), ("targets", [{}]),
                             ("lines", -1), ("prefix", "0" * 64), ("checksum", "0" * 64)):
            with self.subTest(field=field):
                envelope = json.loads(original)
                entry = next(iter(envelope["sources"].values()))
                entry[field] = value
                # Structural validation must not depend only on its corruption checksum.
                if field != "checksum":
                    entry["checksum"] = observer.value_digest({k: v for k, v in entry.items() if k != "checksum"})
                self.cache().write_text(json.dumps(envelope), encoding="utf-8")
                result = self.check_truth()
                self.assertEqual(result["projectionCache"]["entriesDiscarded"], 1)
        self.cache().write_bytes(b"{broken cache")
        self.assertEqual(self.check_truth()["projectionCache"]["readStatuses"], {"invalid": 1})

    def test_write_failure_then_recovery_is_local_to_cache(self):
        before = self.source.read_bytes()
        with mock.patch.object(observer._projection_cache.tempfile, "mkstemp", side_effect=PermissionError("injected")):
            failed = self.check_truth()
        self.assertEqual(failed["projectionCache"]["writeStatuses"], {"write_failed": 1})
        self.assertEqual(self.source.read_bytes(), before)
        self.assertEqual(self.check_truth()["projectionCache"]["writeStatuses"], {"written": 1})
        self.assertEqual(self.check_truth()["projectionCache"]["status"], "hit")

    def test_one_oversized_summary_does_not_prevent_another_source_advancing(self):
        bad = self.home / "feedback-log.jsonl"
        bad.write_bytes(b"{bad}\n" * 200)
        globals_ = observer._projection_cache.write_cache.__globals__
        with mock.patch.dict(globals_, {"MAX_CACHE_BYTES": 8192}):
            value = self.check_truth()
            self.assertEqual(value["projectionCache"]["writeStatuses"], {"written": 1, "oversized": 1})
            with self.source.open("ab") as stream:
                stream.write(ROW)
            self.check_truth()
            value = self.check_truth(persist=False)
            self.assertEqual(value["projectionCache"]["sourcesReused"], 1)
            self.assertEqual(value["projectionCache"]["rowsReplayed"], 200)
        self.assertEqual(self.check_truth()["projectionCache"]["writeStatuses"], {"written": 1, "unchanged": 1})
        self.assertEqual(self.check_truth()["projectionCache"]["status"], "hit")

    def test_read_only_cold_warm_bad_cache_and_tail_never_write(self):
        before = tree_state(self.home)
        self.check_truth(persist=False)
        self.assertEqual(tree_state(self.home), before)
        self.check_truth()
        for change in ("warm", "tail", "bad_cache"):
            if change == "tail":
                self.source.write_bytes(ROW * 3 + b"{bad}\n")
            if change == "bad_cache":
                self.cache().write_bytes(b"{bad cache")
            before = tree_state(self.home)
            with mock.patch.object(observer._projection_cache, "write_cache", side_effect=AssertionError("write")):
                self.check_truth(persist=False)
            self.assertEqual(tree_state(self.home), before)

    def test_concurrent_refresh_leaves_whole_independent_checkpoints(self):
        self.source.write_bytes(ROW * 40 + b"{bad}\n")
        with ThreadPoolExecutor(max_workers=4) as pool:
            values = list(pool.map(lambda _: summary.collect_summary(self.home), range(12)))
        self.assertTrue(all(value["summary"] == values[0]["summary"] for value in values))
        self.assertEqual(self.check_truth()["projectionCache"]["status"], "hit")

    @unittest.skipIf(os.name == "nt", "symlink privilege depends on Windows configuration")
    def test_symlink_cache_root_directory_or_entry_never_touches_target(self):
        for level in ("root", "directory", "entry"):
            with self.subTest(level=level), tempfile.TemporaryDirectory() as temp:
                home = Path(temp) / "home"
                home.mkdir()
                (home / "notify-log.jsonl").write_bytes(ROW)
                outside = Path(temp) / "outside"
                outside.mkdir()
                target = home / "projections"
                if level != "root":
                    target.mkdir()
                    target = summary.cache_directory(home)
                if level == "entry":
                    target.mkdir()
                    key = observer._projection_cache.source_key("notification", "kb:notify-log.jsonl")
                    target = target / f"{key}.json"
                    outside = outside / "keep.json"
                    outside.write_bytes(b"untouched")
                target.symlink_to(outside)
                before = tree_state(Path(temp))
                value = summary.collect_summary(home)
                self.assertEqual(value["projectionCache"]["writeStatuses"], {"unsafe_path": 1})
                self.assertEqual(value["summary"]["events_total"], 1)
                self.assertEqual(tree_state(Path(temp)), before)

    def test_cache_is_not_a_directory_failure_is_fail_soft(self):
        (self.home / "projections").write_bytes(b"not a directory")
        value = self.check_truth()
        self.assertEqual(value["projectionCache"]["writeStatuses"], {"write_failed": 1})

    def test_cache_metadata_permission_failure_falls_back_to_source_truth(self):
        is_symlink = Path.is_symlink

        def denied(path):
            if path == summary.cache_directory(self.home):
                raise PermissionError("injected cache metadata access failure")
            return is_symlink(path)

        before = tree_state(self.home)
        with mock.patch.object(Path, "is_symlink", denied):
            value = self.check_truth()
        self.assertEqual(value["projectionCache"]["readStatuses"], {"unsafe_path": 1})
        self.assertTrue(value["summary"]["contract_healthy"])
        self.assertEqual(tree_state(self.home), before)

    def test_summary_contains_no_event_payload_or_private_message(self):
        self.check_truth()
        contents = self.cache().read_text(encoding="utf-8")
        self.assertNotIn("private-fixture", contents)
        self.assertNotIn('"attributes"', contents)
        self.assertNotIn(str(self.home), contents)
        self.assertLess(len(contents), 8192)

    def test_privacy_disable_purges_only_derived_summaries_and_enable_rebuilds(self):
        self.check_truth()
        original = self.source.read_bytes()
        settlement = self.home / "projections/event-settlements.jsonl"
        settlement.write_bytes(b"{historical fact}\n")
        sentinel = summary.cache_directory(self.home) / "unknown.keep"
        sentinel.write_bytes(b"not our cache")
        result = observer._privacy.set_mode(self.home, "disabled")
        self.assertEqual(result["cleanup"]["status"], "completed")
        self.assertFalse(self.cache().exists())
        self.assertEqual(self.source.read_bytes(), original)
        self.assertEqual(settlement.read_bytes(), b"{historical fact}\n")
        self.assertEqual(sentinel.read_bytes(), b"not our cache")
        before = tree_state(self.home)
        with mock.patch.object(observer, "discover_sources", side_effect=AssertionError("read while disabled")):
            value = observer.status_projection(self.home)
        self.assertIsNone(value["event_contract_healthy"])
        self.assertEqual(value["event_summary_cache_status"], "privacy_disabled")
        self.assertEqual(tree_state(self.home), before)
        observer._privacy.set_mode(self.home, "local")
        self.assertEqual(self.check_truth()["projectionCache"]["status"], "full_rebuild")

    @unittest.skipIf(os.name == "nt", "symlink privilege depends on Windows configuration")
    def test_privacy_disable_does_not_follow_summary_symlink(self):
        outside = self.home.parent / "outside"
        outside.mkdir()
        sentinel = outside / ("a" * 64 + ".json")
        sentinel.write_bytes(b"not ours")
        (self.home / "projections").mkdir()
        summary.cache_directory(self.home).symlink_to(outside)
        result = observer._privacy.set_mode(self.home, "disabled")
        self.assertEqual(result["cleanup"]["status"], "incomplete")
        self.assertEqual(sentinel.read_bytes(), b"not ours")

    def test_privacy_cleanup_metadata_failure_is_reported_and_retryable(self):
        for location, methods in (("directory", ("exists", "is_symlink", "is_dir")),
                                  ("entry", ("exists", "is_symlink", "is_file"))):
            for method in methods:
                with self.subTest(location=location, method=method):
                    observer._privacy.set_mode(self.home, "local")
                    self.check_truth()
                    target = summary.cache_directory(self.home) if location == "directory" else self.cache()
                    original = self.cache().read_bytes()
                    sibling = self.cache().with_name("0" * 64 + ".json")
                    sibling.write_bytes(b"other derived cache")
                    call = getattr(Path, method)

                    def denied(path):
                        if path == target:
                            raise PermissionError("injected summary metadata failure")
                        return call(path)

                    with mock.patch.object(Path, method, denied):
                        result = observer._privacy.set_mode(self.home, "disabled")
                    self.assertEqual(result["mode"], "disabled")
                    self.assertEqual(result["cleanup"]["status"], "incomplete")
                    self.assertEqual(result["cleanup"]["derivedFilesFailed"], 1)
                    self.assertEqual(self.cache().read_bytes(), original)
                    if location == "entry":
                        self.assertFalse(sibling.exists())
                    recovered = observer._privacy.set_mode(self.home, "disabled")
                    self.assertEqual(recovered["cleanup"]["status"], "completed")
                    self.assertFalse(self.cache().exists())
                    self.assertFalse(sibling.exists())
                    self.assertEqual(self.source.read_bytes(), ROW)

    @unittest.skipIf(os.name == "nt" or getattr(os, "geteuid", lambda: 0)() == 0,
                     "requires unprivileged POSIX directory permissions")
    def test_privacy_cleanup_unsearchable_directory_then_permission_recovery(self):
        self.check_truth()
        directory = summary.cache_directory(self.home)
        original = self.cache().read_bytes()
        mode = directory.stat().st_mode & 0o777
        try:
            directory.chmod(0o444)
            result = observer._privacy.set_mode(self.home, "disabled")
            self.assertEqual(result["mode"], "disabled")
            self.assertEqual(result["cleanup"]["status"], "incomplete")
            self.assertEqual(result["cleanup"]["derivedFilesFailed"], 1)
            self.assertEqual(observer._privacy.load_policy(self.home)["mode"], "disabled")
        finally:
            directory.chmod(mode)
        self.assertEqual(self.cache().read_bytes(), original)
        result = observer._privacy.set_mode(self.home, "disabled")
        self.assertEqual(result["cleanup"]["status"], "completed")
        self.assertFalse(self.cache().exists())
        self.assertEqual(self.source.read_bytes(), ROW)


if __name__ == "__main__":
    unittest.main()
