from __future__ import annotations

import copy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "kb"))

from execution_backend import ExecutionBackend  # noqa: E402
from terminal_invariants import terminal_invariant_failures  # noqa: E402


class TerminalInvariantTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.ledger = self.root / "run.jsonl"
        backend = ExecutionBackend(cleanup_grace=0.2)
        handle = backend.start(
            [sys.executable, "-c", "print('done')"],
            cwd=self.root,
            ledger_path=self.ledger,
            provider="codex",
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        stdout, _ = handle.process.communicate(timeout=5)
        result = handle.settle(stop_reason="completed", output=stdout)
        cleanup = handle.dispose()
        self.guardian = {
            "schema": "sulde-managed-advisory-summary-v1",
            "mode": "advisory",
            "authorizing": False,
            "legacy_state_consulted": False,
            "integrity_breaches": 0,
            "findings": 2,
            "execution": {
                "run_id": result.run_id,
                "returncode": result.returncode,
                "stop_reason": result.stop_reason,
                "cleanup_quiescent": cleanup.quiescent,
                "cleanup_error_count": len(cleanup.errors),
            },
        }

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_advisory_summary_validates_schema_authority_and_integrity(self) -> None:
        self.assertEqual(
            terminal_invariant_failures(self.guardian, self.ledger), []
        )

        for label, mutation in (
            ("legacy_schema", {"schema": "sulde-guardian-summary-v1"}),
            ("authorizing_true", {"authorizing": True}),
            ("legacy_state_consulted", {"legacy_state_consulted": True}),
            ("integrity_breaches", {"integrity_breaches": 1}),
        ):
            with self.subTest(case=label):
                candidate = copy.deepcopy(self.guardian)
                candidate.update(mutation)
                self.assertTrue(
                    terminal_invariant_failures(candidate, self.ledger)
                )

    def test_summary_cannot_override_run_ledger_truth(self) -> None:
        candidate = copy.deepcopy(self.guardian)
        candidate["execution"]["run_id"] = "run-" + "f" * 24
        failures = terminal_invariant_failures(candidate, self.ledger)
        self.assertTrue(any("run id" in failure for failure in failures))

        rows = self.ledger.read_text().splitlines()
        self.ledger.write_text("\n".join(rows[:-1]) + "\n")
        failures = terminal_invariant_failures(self.guardian, self.ledger)
        self.assertTrue(any("no terminal cleanup" in failure for failure in failures))
        self.assertTrue(any("not publishable" in failure for failure in failures))


if __name__ == "__main__":
    unittest.main()
