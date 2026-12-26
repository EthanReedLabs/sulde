from __future__ import annotations

import json
from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]


class DistributedTaskContractTests(unittest.TestCase):
    def example(self):
        text = (ROOT / "spec/task-contract.md").read_text(encoding="utf-8")
        blocks = re.findall(r"```json\n(.*?)\n```", text, re.S)
        self.assertEqual(len(blocks), 1)
        return json.loads(blocks[0])

    def test_distributed_example_has_required_task_contract_fields(self):
        example = self.example()
        self.assertEqual(example.get("schema"), "sulde-guardian-program-task-v1")
        self.assertTrue(example.get("task_id"))
        self.assertTrue(example.get("owned_paths"))
        self.assertNotIn("grant", example)

    def test_public_authoring_references_are_present_without_formal_corpus(self):
        spec = ROOT / "spec/task-authoring.md"
        references = re.findall(r"\]\(([^)]+)\)", spec.read_text(encoding="utf-8"))
        self.assertTrue({"platform-runtime.md", "task-contract.md",
            "../template/_project/docs-hub/00_shared-rules/task-brief.md.template"}.issubset(references))
        for relative in references:
            target = (spec.parent / relative).resolve()
            self.assertTrue(target.is_relative_to(ROOT))
            self.assertTrue(target.is_file())
            self.assertNotIn("knowledge", target.relative_to(ROOT).parts)


if __name__ == "__main__":
    unittest.main()
