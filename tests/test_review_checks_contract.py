"""Normal protocol plus corrupt/overclaimed/stale source counterexamples."""
import copy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts/kb"))
from engineering_contract import digest, validate_review_checks


class ReviewChecksContractTests(unittest.TestCase):
    def setUp(self):
        refs = [{"path": "src/client.py", "sha256": "a" * 64}]
        item = {"id": digest({"kind": "effective_input", "sources": refs}),
                "kind": "effective_input", "sources": refs, "consumer": None,
                "assessment": "needs_source_review", "question": "Inspect effective consumer input.",
                "evidence_needed": ["consumer_result", "normal", "counterexample"]}
        self.value = {"schema": "sulde-review-checks-v1", "coverage": "partial", "omitted": 0, "items": [item]}
        self.sources = {"src/client.py": {"availability": "available", "sha256": "a" * 64}}

    def test_valid_detached_projection_and_empty_unknown_are_not_certifications(self):
        result = validate_review_checks(self.value, sources=self.sources)
        self.assertEqual(result, self.value)
        result["items"][0]["question"] = "changed by caller"
        self.assertNotEqual(result, self.value)
        empty = {**self.value, "items": [], "omitted": 3}
        self.assertEqual(validate_review_checks(empty)["coverage"], "partial")

    def test_overclaim_corruption_and_source_drift_reject_the_projection(self):
        mutations = [
            lambda x: x.update(coverage="complete"),
            lambda x: x.update(omitted=True),
            lambda x: x["items"][0].update(assessment="verified"),
            lambda x: x["items"][0].update(consumer={"resolved": True}),
            lambda x: x["items"][0].update(id="b" * 64),
            lambda x: x["items"][0]["sources"][0].update(path="../outside.py"),
            lambda x: x["items"][0]["sources"][0].update(sha256="short"),
            lambda x: x["items"][0].update(question="source\ncommand"),
            lambda x: x["items"][0].update(evidence_needed=["verified"]),
            lambda x: x["items"].append(copy.deepcopy(x["items"][0])),
        ]
        for mutate in mutations:
            with self.subTest(mutation=mutations.index(mutate)):
                bad = copy.deepcopy(self.value)
                mutate(bad)
                with self.assertRaises(ValueError):
                    validate_review_checks(bad, sources=self.sources)
        with self.assertRaises(ValueError):
            validate_review_checks(self.value, sources={})
        with self.assertRaises(ValueError):
            validate_review_checks(self.value, sources={"src/client.py": {"availability": "available", "sha256": "b" * 64}})


if __name__ == "__main__":
    unittest.main()
