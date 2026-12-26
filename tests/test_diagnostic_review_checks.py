"""Source-pair candidates: real controls, external drift, no semantic verdict."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/kb"))
import diagnostic_chain as diagnosis
from engineering_contract import DEFAULT_LIMITS, EvaluationBudget, digest, validate_review_checks


class ReviewChecksTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="diagnosis-review-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def write(self, path, text):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def query(self, paths=None, budget=None):
        return diagnosis.query(self.root, {"paths": ["driver.py"] if paths is None else paths},
                               budget or EvaluationBudget(time.monotonic() + 2))

    def checks(self, view):
        projection = view["review_checks"]
        self.assertEqual(projection["schema"], "sulde-review-checks-v1")
        self.assertEqual(projection["coverage"], "partial")
        self.assertEqual(validate_review_checks(projection, sources=view["sources"]), projection)
        self.assertGreaterEqual(projection["omitted"], 0)
        self.assertLessEqual(len(projection["items"]), 6)
        self.assertFalse(view["business_authority"])
        self.assertFalse(view["agent_behavior_verified"])
        for item in projection["items"]:
            self.assertIn(item["kind"], {"effective_input", "state_precondition", "result_consumption",
                "recovery_release", "source_attribution", "ownership"})
            self.assertIsNone(item["consumer"])
            self.assertEqual(item["assessment"], "needs_source_review")
            self.assertEqual(item["sources"], sorted(item["sources"], key=lambda row: row["path"]))
            self.assertEqual(item["id"], digest({"kind": item["kind"], "sources": item["sources"]}))
            for source in item["sources"]:
                self.assertEqual(set(source), {"path", "sha256"})
                self.assertEqual(source["sha256"], hashlib.sha256((self.root / source["path"]).read_bytes()).hexdigest())
            self.assertTrue(item["question"])
            self.assertTrue(item["evidence_needed"])
        return projection

    def input(self, view):
        return next(item for item in self.checks(view)["items"] if item["kind"] == "effective_input")

    def fixture(self):
        self.write("driver.py", "import os\ndef select_target(configured):\n    return os.environ.get('SULDE_REVIEW_TARGET', configured)\n")
        self.write("consumer.py", "from driver import select_target\ndef run(configured):\n    return select_target(configured)\n")

    def probe(self, target=None):
        env = dict(os.environ)
        env.pop("SULDE_REVIEW_TARGET", None)
        if target is not None:
            env["SULDE_REVIEW_TARGET"] = target
        return subprocess.run([sys.executable, "-B", "-c",
            "from consumer import run; observed = run('isolated'); print(observed); assert observed == 'isolated'"],
            cwd=self.root, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5)

    def test_00_normal_then_actual_environment_override_and_recovery(self):
        self.fixture()
        normal = self.probe()
        self.assertEqual(normal.returncode, 0, normal.stderr)
        self.assertEqual(normal.stdout.strip(), "isolated")
        view = self.query()
        item = self.input(view)
        self.assertEqual({row["path"] for row in item["sources"]}, {"driver.py", "consumer.py"})
        # Same legal surface input; only the external environment changes the
        # value the consumer actually observes. Query offers review, not a fix.
        injected = self.probe("alternate")
        self.assertNotEqual(injected.returncode, 0)
        self.assertEqual(injected.stdout.strip(), "alternate")
        self.assertIn("AssertionError", injected.stderr)
        self.assertEqual(self.input(self.query())["id"], item["id"])
        recovered = self.probe()
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assertEqual(recovered.stdout.strip(), "isolated")
        self.assertFalse(list(self.root.rglob("__pycache__")))

    def test_six_review_kinds_keep_unknown_ownership_and_consumer(self):
        self.write("driver.py", "import os\nVERSION = 2\ndef run(state, resource, timeout=5):\n"
            "    configured = os.getenv('PRIVATE_TARGET', 'PRIVATE_LITERAL')\n"
            "    if not state.ready:\n        return None\n"
            "    try:\n        result = resource.acquire(configured, timeout=timeout)\n"
            "        return resource.save(result)\n    finally:\n        resource.release()\n")
        view = self.query()
        projection = self.checks(view)
        self.assertEqual({item["kind"] for item in projection["items"]}, {
            "effective_input", "state_precondition", "result_consumption", "recovery_release",
            "source_attribution", "ownership"})
        self.assertEqual(projection["omitted"], 0)
        output = json.dumps(view)
        for private in ("PRIVATE_TARGET", "PRIVATE_LITERAL", str(self.root), "resource.acquire("):
            self.assertNotIn(private, output)

    def test_known_source_candidates_over_limit_are_counted_and_stably_ordered(self):
        for index in range(9):
            self.write(f"entry{index}.py", f"def read_{index}(timeout=5):\n    return timeout\n")
        paths = [f"entry{index}.py" for index in range(9)]
        first = self.query(paths)
        projection = self.checks(first)
        self.assertEqual(len(projection["items"]), 6)
        self.assertEqual(projection["omitted"], 3)
        self.assertEqual({item["kind"] for item in projection["items"]}, {"effective_input"})
        self.assertEqual([item["sources"][0]["path"] for item in projection["items"]], paths[:6])
        self.assertEqual(projection, self.query(list(reversed(paths)))["review_checks"])

    def test_resource_ownership_alone_does_not_supply_version_attribution(self):
        self.write("driver.py", "def acquire(resource):\n    return resource.acquire()\n")
        kinds = {item["kind"] for item in self.checks(self.query())["items"]}
        self.assertIn("ownership", kinds)
        self.assertNotIn("source_attribution", kinds)

    def test_related_pairs_survive_the_40_relation_display_limit(self):
        self.write("seed.py", "def request(timeout=5):\n    return timeout\n")
        written = 0
        for count in (40, 41, 47):
            with self.subTest(callers=count):
                for index in range(written, count):
                    self.write(f"caller{index:02d}.py", "from seed import request\n"
                        f"def caller_{index:02d}():\n    return request()\n")
                written = count
                view = self.query(["seed.py"])
                self.assertEqual(view["status"], "located")
                self.assertTrue(view["inventory_complete"])
                self.assertEqual(view["omitted_paths"], 0)
                self.assertEqual(len(view["sources"]), count + 1)
                for path, source in view["sources"].items():
                    self.assertEqual(source["availability"], "available")
                    self.assertEqual(source["sha256"], hashlib.sha256((self.root / path).read_bytes()).hexdigest())
                projection = self.checks(view)
                self.assertEqual(len(projection["items"]), 6)
                self.assertEqual({item["kind"] for item in projection["items"]}, {"effective_input"})
                self.assertEqual(len(projection["items"]) + projection["omitted"], count)
                self.assertEqual(len(view["relations"]), 40)
                self.assertEqual(view["omitted_relations"], count - 40)
                self.assertEqual(any("display" in note and "40" in note for note in view["unknowns"]), count > 40)
        # Cancel at the shared contract boundary after the real projection was
        # built. Publication must withdraw both the display and its count.
        budget = EvaluationBudget(time.monotonic() + 2)
        original_validate = diagnosis.validate_review_checks
        def cancel_after_validation(*args, **options):
            projection = original_validate(*args, **options)
            self.assertEqual(len(projection["items"]) + projection["omitted"], 47)
            budget.cancel()
            return projection
        with patch.object(diagnosis, "validate_review_checks", side_effect=cancel_after_validation):
            cancelled = self.query(["seed.py"], budget=budget)
        self.assertEqual(cancelled["status"], "degraded")
        self.assertEqual(cancelled["relations"], [])
        self.assertEqual(cancelled["omitted_relations"], 0)
        self.assertEqual(cancelled["review_checks"]["items"], [])
        self.assertFalse(any("display" in note for note in cancelled["unknowns"]))

    def test_each_kind_keeps_a_slot_before_additional_same_kind_sources(self):
        for index in range(3):
            self.write(f"entry{index}.py", f"VERSION = {index}\ndef run_{index}(state, resource, timeout=5):\n"
                "    try:\n        result = resource.acquire(timeout)\n"
                "        return resource.save(result) if state.ready else None\n"
                "    finally:\n        resource.release()\n")
        projection = self.checks(self.query(["entry0.py", "entry1.py", "entry2.py"]))
        self.assertEqual(len({item["kind"] for item in projection["items"]}), 6)
        self.assertEqual(projection["omitted"], 12)

    def test_identity_tracks_related_consumer_bytes_but_not_unrelated_source(self):
        self.fixture()
        self.write("other.py", "VALUE = 1\n")
        first = self.input(self.query())
        self.write("other.py", "VALUE = 2\n")
        self.assertEqual(self.input(self.query()), first)
        self.write("consumer.py", "from driver import select_target\ndef run(configured):\n"
            "    selected = select_target(configured)\n    return selected\n")
        second = self.input(self.query())
        self.assertNotEqual(first["id"], second["id"])
        self.assertEqual({row["path"] for row in second["sources"]}, {"driver.py", "consumer.py"})

    def test_source_edit_and_membership_drift_discard_previously_valid_checks(self):
        self.fixture()
        self.assertTrue(self.input(self.query()))
        original_read = diagnosis.read_bytes
        edited = False
        def edit_after_read(root, path, budget, **options):
            nonlocal edited
            raw = original_read(root, path, budget, **options)
            if not edited and path == "driver.py":
                edited = True
                self.write("driver.py", "import os\ndef select_target(configured):\n    return configured\n")
            return raw
        with patch.object(diagnosis, "read_bytes", side_effect=edit_after_read):
            changed = self.query()
        self.assertEqual(changed["status"], "stale")
        self.assertEqual(changed["omitted_relations"], 0)
        self.assertEqual(self.checks(changed)["items"], [])
        self.fixture()
        self.assertTrue(self.input(self.query()))
        original_inventory = diagnosis.context.source_inventory
        calls = 0
        def add_after_inventory(*args, **options):
            nonlocal calls
            value = original_inventory(*args, **options)
            calls += 1
            if calls == 1:
                self.write("added.py", "from driver import select_target\nselect_target('isolated')\n")
            return value
        with patch.object(diagnosis.context, "source_inventory", side_effect=add_after_inventory):
            changed = self.query()
        self.assertEqual(changed["status"], "stale")
        self.assertEqual(self.checks(changed)["items"], [])

    def test_missing_unreadable_parse_failure_and_no_location_have_no_checks(self):
        self.write("driver.py", "def request(timeout=5):\n    return timeout\n")
        self.assertTrue(self.input(self.query()))
        (self.root / "driver.py").unlink()
        missing = self.query()
        self.assertEqual(missing["sources"]["driver.py"]["availability"], "missing")
        self.assertEqual(self.checks(missing)["items"], [])
        self.write("driver.py", "def request(timeout=5):\n    return timeout\n")
        with patch.object(diagnosis, "read_bytes", side_effect=PermissionError):
            unreadable = self.query()
        self.assertEqual(unreadable["sources"]["driver.py"]["availability"], "unreadable")
        self.assertEqual(self.checks(unreadable)["items"], [])
        self.write("driver.py", "def request(:\n")
        invalid = self.query()
        self.assertEqual(invalid["capabilities"]["driver.py"], "unavailable")
        self.assertEqual(self.checks(invalid)["items"], [])
        self.assertEqual(self.checks(self.query([]))["items"], [])

    def test_cancel_at_publication_discards_previously_valid_checks(self):
        self.fixture()
        self.assertTrue(self.input(self.query()))
        original_inventory = diagnosis.context.source_inventory
        budget = EvaluationBudget(time.monotonic() + 2)
        calls = 0
        def cancel_after_second_inventory(*args, **options):
            nonlocal calls
            value = original_inventory(*args, **options)
            calls += 1
            if calls == 2:
                budget.cancel()
            return value
        with patch.object(diagnosis.context, "source_inventory", side_effect=cancel_after_second_inventory):
            view = self.query(budget=budget)
        self.assertEqual(calls, 2)
        self.assertEqual(view["status"], "degraded")
        self.assertEqual(view["omitted_relations"], 0)
        self.assertEqual(self.checks(view)["items"], [])
        self.assertEqual(budget.reason, "observation_cancelled")

    def test_partial_inventory_keeps_only_revalidated_seed_without_more_reads(self):
        self.fixture()
        self.assertTrue(self.input(self.query()))
        budget = EvaluationBudget(time.monotonic() + 2)
        with patch.object(diagnosis.context, "source_inventory", side_effect=PermissionError("private detail")):
            with patch.object(diagnosis, "read_bytes", wraps=diagnosis.read_bytes) as reads:
                view = self.query(budget=budget)
        self.assertEqual([call.args[1] for call in reads.call_args_list], ["driver.py", "driver.py"])
        self.assertFalse(view["inventory_complete"])
        self.assertEqual(view["relations"], [])
        self.assertEqual(self.input(view)["sources"][0]["path"], "driver.py")
        self.assertTrue(all(row["path"] == "driver.py" for item in view["review_checks"]["items"] for row in item["sources"]))
        self.assertEqual(budget.limits, DEFAULT_LIMITS)
        self.assertIsNone(budget.reason)
        self.assertNotIn("private detail", json.dumps(view))

    def test_lexical_config_document_and_missing_parser_are_source_review_only(self):
        self.write("settings.ini", "[network]\nendpoint=PRIVATE_ENDPOINT\n")
        configuration = self.query(["settings.ini"])
        self.assertEqual(self.input(configuration)["sources"][0]["path"], "settings.ini")
        self.assertTrue(configuration["capabilities"]["settings.ini"].startswith("lexical:"))
        self.write("notes.md", "# Version 2\n## Owned resources\nsource attribution requires section review\nPRIVATE_SENTENCE\n")
        document = self.query(["notes.md"])
        attribution = next(row for row in self.checks(document)["items"] if row["kind"] == "source_attribution")
        self.assertIn("词法", attribution["question"])
        self.assertTrue(document["capabilities"]["notes.md"].startswith("lexical:"))
        self.write("entry.ts", "export function select(config: string) { return process.env.TARGET || config; }\n")
        with patch("reuse_languages._grammar", side_effect=ImportError):
            no_parser = self.query(["entry.ts"])
        self.assertEqual(no_parser["capabilities"]["entry.ts"], "lexical:parser_unavailable")
        self.assertTrue(self.input(no_parser))
        for view in (configuration, document, no_parser):
            for private in ("PRIVATE_ENDPOINT", "PRIVATE_SENTENCE", str(self.root), "process.env.TARGET"):
                self.assertNotIn(private, json.dumps(view))

    def test_comments_literals_and_private_files_do_not_create_python_checks(self):
        self.write("driver.py", "# timeout config VERSION owner PRIVATE_COMMENT\n"
            "VALUE = 'environment state resource PRIVATE_LITERAL'\ndef plain():\n    return 1\n")
        self.write(".env", "PRIVATE_SECRET=never-read\n")
        self.write("password.py", "def request(timeout=5):\n    return timeout\n")
        view = self.query()
        self.assertEqual(view["questions"], [])
        self.assertEqual(self.checks(view)["items"], [])
        private = self.query([".env", "password.py"])
        self.assertEqual(self.checks(private)["items"], [])
        for literal in ("PRIVATE_COMMENT", "PRIVATE_LITERAL", "PRIVATE_SECRET", "never-read"):
            self.assertNotIn(literal, json.dumps(view))
            self.assertNotIn(literal, json.dumps(private))


if __name__ == "__main__":
    unittest.main()
