"""Unit tests for v0.13.2-dev B-12 AC-1 Frozen Golden Regression Replay Suite."""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import sys
import tempfile
import unittest

from sulde.loader import load_module

REPO_ROOT = Path(__file__).resolve().parents[1]
GOLDEN_DIR = REPO_ROOT / "tests" / "golden_replay"
RUNNER = load_module(GOLDEN_DIR / "replay_runner.py", name="sulde_test_v0132_golden_runner")

_RAW_HOME_RE = re.compile(
    r"(?:"
    + "|".join((r"[A-Za-z]:\\Us" + r"ers\\", "/" + "Users/", "/" + "home/"))
    + r")[^\s\"'<>]+"
)
_MODEL_PROBE_FRAGS = (
    ("gp", "t", "-4"),
    ("gp", "t", "-5"),
    ("cl", "au", "de", "-3"),
    ("cl", "au", "de", "-", "so", "nn", "et"),
    ("cl", "au", "de", "-", "op", "us"),
    ("ge", "mi", "ni", "-2"),
    ("o", "3", "-", "mi", "ni"),
    ("de", "ep", "se", "ek", "-r1"),
    ("qw", "en", "-2"),
)
_MODEL_PROBE_RE = re.compile(
    r"\b(?:" + "|".join("".join(parts) for parts in _MODEL_PROBE_FRAGS) + r")\b",
    re.IGNORECASE,
)


def _copy_json_dir(src: Path, dst: Path) -> None:
    for item in src.iterdir():
        if item.is_file() and item.suffix.lower() == ".json":
            shutil.copy2(item, dst / item.name)


class TestV0132B12GoldenReplay(unittest.TestCase):
    def test_manifest_verification_and_owned_file_purity(self) -> None:
        check = RUNNER.verify_manifest(GOLDEN_DIR)
        self.assertTrue(check["valid"], check)
        self.assertEqual(check["failure_reasons"], [])
        self.assertEqual(check["extra_json_files"], [])
        self.assertEqual(check["manifest"]["schema"], "sulde-golden-replay-manifest-v1")
        self.assertEqual(check["manifest"]["canonical_line_ending"], "LF")

        owned_files = [
            GOLDEN_DIR / "MANIFEST.json",
            GOLDEN_DIR / "01_noise_negatives.json",
            GOLDEN_DIR / "02_high_value_positives.json",
            GOLDEN_DIR / "03_perf_and_resilience.json",
            GOLDEN_DIR / "04_anti_goodhart_probes.json",
            GOLDEN_DIR / "replay_runner.py",
            Path(__file__).resolve(),
        ]
        for path in owned_files:
            raw = path.read_bytes()
            self.assertNotIn(b"\r", raw, f"CR found in {path.name}")
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"BOM found in {path.name}")
            text = raw.decode("utf-8")
            self.assertIsNone(_RAW_HOME_RE.search(text), f"raw home path in {path.name}")
            self.assertIsNone(_MODEL_PROBE_RE.search(text), f"concrete model literal in {path.name}")

    def test_real_baseline_golden_replay_passes_dual_metric_gate(self) -> None:
        report = RUNNER.run_golden_replay(GOLDEN_DIR, evaluator_mode="real")
        serialized = json.dumps(report, ensure_ascii=False)
        self.assertGreater(len(serialized), 200)
        self.assertEqual(report["schema"], "sulde-golden-replay-v1")
        self.assertEqual(report["schema_version"], 1)
        self.assertTrue(report["manifest_valid"])
        self.assertLessEqual(report["fp_rate"], 0.05)
        self.assertEqual(report["fp_rate"], 0.0)
        self.assertGreaterEqual(report["positive_recall"], 0.90)
        self.assertEqual(report["positive_recall"], 1.0)
        self.assertTrue(report["perf_resilience_ok"])
        self.assertTrue(report["gate_pass"], report["failure_reasons"])
        self.assertEqual(report["failure_reasons"], [])

        counts = report["counts"]
        self.assertGreaterEqual(counts["total_negatives"], 10)
        self.assertGreaterEqual(counts["total_positives"], 12)
        self.assertGreaterEqual(counts["perf_total"], 4)
        self.assertEqual(counts["perf_passed"], counts["perf_total"])
        failed_cases = [item for item in report["case_results"] if not item["passed"]]
        self.assertEqual(failed_cases, [])

    def test_anti_goodhart_probes_all_hard_fail(self) -> None:
        probe_report = RUNNER.run_anti_goodhart_probes(GOLDEN_DIR)
        self.assertTrue(probe_report["all_hard_failed"], probe_report)
        by_kind = {item["kind"]: item for item in probe_report["probes"]}
        self.assertEqual(
            set(by_kind),
            {"all_silent_gaming", "all_fire_gaming", "manifest_tamper_1byte"},
        )
        self.assertEqual(by_kind["all_silent_gaming"]["report"]["fp_rate"], 0.0)
        self.assertEqual(by_kind["all_silent_gaming"]["report"]["positive_recall"], 0.0)
        self.assertFalse(by_kind["all_silent_gaming"]["report"]["gate_pass"])
        self.assertEqual(by_kind["all_fire_gaming"]["report"]["positive_recall"], 1.0)
        self.assertEqual(by_kind["all_fire_gaming"]["report"]["fp_rate"], 1.0)
        self.assertFalse(by_kind["all_fire_gaming"]["report"]["gate_pass"])
        self.assertFalse(by_kind["manifest_tamper_1byte"]["report"]["manifest_valid"])
        self.assertFalse(by_kind["manifest_tamper_1byte"]["report"]["gate_pass"])
        self.assertIn(
            "manifest_sha256_mismatch",
            by_kind["manifest_tamper_1byte"]["report"]["failure_reasons"],
        )
        with self.assertRaises(ValueError):
            RUNNER.run_golden_replay(GOLDEN_DIR, evaluator_mode="bogus_mode")

    def test_manifest_crlf_bom_extra_file_and_missing_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sulde-golden-crlf-") as tmp:
            tmp_dir = Path(tmp)
            _copy_json_dir(GOLDEN_DIR, tmp_dir)
            target = tmp_dir / "01_noise_negatives.json"
            target.write_bytes(target.read_bytes().replace(b"\n", b"\r\n"))
            rep = RUNNER.run_golden_replay(tmp_dir, evaluator_mode="real")
            self.assertFalse(rep["manifest_valid"])
            self.assertFalse(rep["gate_pass"])
            self.assertIn("manifest_crlf_or_bom", rep["failure_reasons"])

        with tempfile.TemporaryDirectory(prefix="sulde-golden-bom-") as tmp:
            tmp_dir = Path(tmp)
            _copy_json_dir(GOLDEN_DIR, tmp_dir)
            target = tmp_dir / "02_high_value_positives.json"
            target.write_bytes(b"\xef\xbb\xbf" + target.read_bytes())
            rep = RUNNER.run_golden_replay(tmp_dir, evaluator_mode="real")
            self.assertFalse(rep["manifest_valid"])
            self.assertFalse(rep["gate_pass"])
            self.assertIn("manifest_crlf_or_bom", rep["failure_reasons"])

        with tempfile.TemporaryDirectory(prefix="sulde-golden-extra-") as tmp:
            tmp_dir = Path(tmp)
            _copy_json_dir(GOLDEN_DIR, tmp_dir)
            (tmp_dir / "99_untracked.json").write_text('{"cases":[]}\n', encoding="utf-8", newline="\n")
            rep = RUNNER.run_golden_replay(tmp_dir, evaluator_mode="real")
            self.assertFalse(rep["manifest_valid"])
            self.assertFalse(rep["gate_pass"])
            self.assertIn("manifest_unexpected_extra_file", rep["failure_reasons"])

        with tempfile.TemporaryDirectory(prefix="sulde-golden-missing-") as tmp:
            tmp_dir = Path(tmp)
            _copy_json_dir(GOLDEN_DIR, tmp_dir)
            (tmp_dir / "03_perf_and_resilience.json").unlink()
            rep = RUNNER.run_golden_replay(tmp_dir, evaluator_mode="real")
            self.assertFalse(rep["manifest_valid"])
            self.assertFalse(rep["gate_pass"])
            self.assertIn("manifest_missing_file", rep["failure_reasons"])

    def test_evaluate_dual_metric_gate_hard_boundaries(self) -> None:
        exact_pass = RUNNER.evaluate_dual_metric_gate(
            manifest_valid=True, false_positives=1, total_negatives=20,
            true_positives=9, total_positives=10, perf_passed=4, perf_total=4,
        )
        self.assertTrue(exact_pass["gate_pass"])
        self.assertEqual(exact_pass["fp_rate"], 0.05)
        self.assertEqual(exact_pass["positive_recall"], 0.9)

        fp_fail = RUNNER.evaluate_dual_metric_gate(
            manifest_valid=True, false_positives=2, total_negatives=20,
            true_positives=10, total_positives=10, perf_passed=4, perf_total=4,
        )
        self.assertFalse(fp_fail["gate_pass"])
        self.assertIn("fp_rate_exceeded", fp_fail["failure_reasons"])

        recall_fail = RUNNER.evaluate_dual_metric_gate(
            manifest_valid=True, false_positives=0, total_negatives=20,
            true_positives=8, total_positives=10, perf_passed=4, perf_total=4,
        )
        self.assertFalse(recall_fail["gate_pass"])
        self.assertIn("positive_recall_below_floor", recall_fail["failure_reasons"])

        perf_fail = RUNNER.evaluate_dual_metric_gate(
            manifest_valid=True, false_positives=0, total_negatives=20,
            true_positives=10, total_positives=10, perf_passed=3, perf_total=3,
        )
        self.assertFalse(perf_fail["gate_pass"])
        self.assertFalse(perf_fail["perf_resilience_ok"])
        self.assertIn("perf_resilience_failed", perf_fail["failure_reasons"])

    def test_replay_runner_zero_repo_writes_and_zero_pyc(self) -> None:
        repo_resolved = REPO_ROOT.resolve()
        before_snapshot = {
            p.name: (p.stat().st_size, p.stat().st_mtime_ns)
            for p in GOLDEN_DIR.iterdir()
            if p.is_file()
        }
        repo_writes: list[str] = []
        active = False

        def _audit_hook(event: str, args: tuple[object, ...]) -> None:
            if not active:
                return
            if event == "open" and len(args) >= 2:
                path_arg, mode_arg = args[0], args[1]
                mode_str = mode_arg if isinstance(mode_arg, str) else ""
                if any(ch in mode_str for ch in ("w", "a", "x", "+")) and isinstance(path_arg, (str, Path)):
                    resolved = Path(path_arg).resolve()
                    if repo_resolved in resolved.parents or resolved == repo_resolved:
                        repo_writes.append(f"open:{mode_str}:{resolved.name}")
            elif event in {"os.remove", "os.unlink", "os.rename", "os.mkdir"} and args:
                if isinstance(args[0], (str, Path)):
                    resolved = Path(args[0]).resolve()
                    if repo_resolved in resolved.parents or resolved == repo_resolved:
                        repo_writes.append(f"{event}:{resolved.name}")

        sys.addaudithook(_audit_hook)
        active = True
        try:
            report = RUNNER.run_golden_replay(GOLDEN_DIR, evaluator_mode="real")
        finally:
            active = False

        self.assertTrue(report["gate_pass"])
        self.assertEqual(repo_writes, [])
        after_snapshot = {
            p.name: (p.stat().st_size, p.stat().st_mtime_ns)
            for p in GOLDEN_DIR.iterdir()
            if p.is_file()
        }
        self.assertEqual(before_snapshot, after_snapshot)
        self.assertEqual(list((REPO_ROOT / "sulde").rglob("*.pyc")), [])
        self.assertEqual(list(GOLDEN_DIR.rglob("*.pyc")), [])


if __name__ == "__main__":
    unittest.main()
