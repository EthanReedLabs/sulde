"""Hermetic, anti-slop verification tests for Sulde B-17 Anti-Negative-Upgrade & Sealed Rollback."""

from __future__ import annotations

import os
import sys

sys.dont_write_bytecode = True
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")

import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from sulde.advisory import evo_audit, sealed_rollback as sr, upgrade_proof as up

ROOT = Path(__file__).resolve().parents[1]
CONFIGURE_GLOBAL = ROOT / "scripts" / "release" / "configure-global.py"
_CLONE_DIRS = ("sulde", "tests/golden_replay", "hooks/lib", "tools/kb-index", "scripts/kb")
_CLONE_FILES = ("sulde_no_bytecode.pth",)
_IGNORE_PYC = shutil.ignore_patterns("__pycache__", "*.pyc")
_FIXED_NOW = "2026-12-15T12:00:00Z"


def _base_metrics(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "probe_ok": True,
        "fp_rate": 0.0,
        "positive_recall": 1.0,
        "perf_resilience_ok": True,
        "anti_goodhart_ok": True,
        "p50_ms": 4.0,
        "p95_ms": 6.0,
        "peak_pre_invocation_chars": 420,
        "avg_pre_invocation_chars": 210.0,
        "verified_capabilities": 2,
        "capability_checks_passed": 2,
        "capability_checks_total": 2,
    }
    row.update(overrides)
    return row


def _clone_runtime(dst: Path) -> Path:
    dst.mkdir(parents=True, exist_ok=True)
    for rel in _CLONE_DIRS:
        shutil.copytree(ROOT / rel, dst / rel, ignore=_IGNORE_PYC)
    for rel in _CLONE_FILES:
        shutil.copy2(ROOT / rel, dst / rel)
    return dst


def _replace_once(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert old in text, f"mutation anchor missing in {path.name}"
    path.write_text(text.replace(old, new, 1), encoding="utf-8", newline="\n")


def _run_proof_cli(base: Path, cand: Path, *, rounds: int = 1, extra: list[str] | None = None) -> tuple[int, dict]:
    env = {k: v for k, v in os.environ.items() if k != "SULDE_ALLOW_BYTECODE"}
    env.update({"PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": str(ROOT), "SULDE_TEST_MODE": "1"})
    cmd = [
        sys.executable, "-B", "-m", "sulde.cli.upgrade_proof",
        "--base", str(base), "--candidate", str(cand),
        "--rounds", str(rounds), "--now", _FIXED_NOW, "--json",
        *(extra or []),
    ]
    proc = subprocess.run(cmd, cwd=str(ROOT), env=env, capture_output=True, text=True, encoding="utf-8", timeout=120)
    return proc.returncode, json.loads(proc.stdout)


def _run_cfg_cli(argv: list[str]) -> tuple[int, str, str]:
    env = {k: v for k, v in os.environ.items() if k != "SULDE_ALLOW_BYTECODE"}
    env.update({"PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": str(ROOT), "SULDE_TEST_MODE": "1"})
    proc = subprocess.run(
        [sys.executable, "-B", str(CONFIGURE_GLOBAL), *argv],
        cwd=str(ROOT), env=env, capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    return proc.returncode, proc.stdout, proc.stderr


class TestB17ParetoVerdictMatrix(unittest.TestCase):
    """Unit matrix for all 5 negative-upgrade classes, neutral churn, subtraction & capability lift."""

    def test_five_negative_regression_classes_caught_fail_closed(self) -> None:
        base, ok_judge = _base_metrics(), {"valid": True}
        cases = (
            ("fp_micro_increase", _base_metrics(fp_rate=0.01), ok_judge, "fp_rate_regression"),
            ("recall_drop", _base_metrics(positive_recall=0.95), ok_judge, "recall_regression"),
            ("peak_chars_over_900", _base_metrics(peak_pre_invocation_chars=901), ok_judge, "pre_invocation_budget_exceeded"),
            ("unjustified_avg_bloat", _base_metrics(avg_pre_invocation_chars=225.0), ok_judge, "unjustified_prompt_bloat"),
            ("p95_latency_spike", _base_metrics(p95_ms=8.0), ok_judge, "latency_regression"),
            ("golden_tampered", _base_metrics(), {"valid": False}, "golden_judge_tampered"),
            ("capability_self_check_fail", _base_metrics(verified_capabilities=3, capability_checks_passed=3, capability_checks_total=4), ok_judge, "capability_self_check_failed"),
        )
        for label, cand, judge, expected_reason in cases:
            with self.subTest(case=label):
                res = up.evaluate_pareto_verdict(base, cand, judge)
                self.assertEqual((res["verdict"], res["passed"], res["subtraction_upgrade"]), ("NEGATIVE_REGRESSION", False, False))
                self.assertIn(expected_reason, res["regression_reasons"])

        # Justified avg char increase when quality strictly improves & peak <= 900 is NOT bloat
        base_low = _base_metrics(positive_recall=0.92, avg_pre_invocation_chars=200.0)
        cand_lift = _base_metrics(positive_recall=0.98, avg_pre_invocation_chars=230.0, peak_pre_invocation_chars=520)
        justified = up.evaluate_pareto_verdict(base_low, cand_lift, ok_judge)
        self.assertEqual((justified["verdict"], justified["passed"]), ("NET_POSITIVE", True))
        self.assertEqual(justified["regression_reasons"], [])

        # P2-2: Non-physical negative / bool metrics must fail closed with invalid_metric_range
        for bad_lbl, bad_cand in (
            ("neg_fp", _base_metrics(fp_rate=-0.5)),
            ("neg_p50", _base_metrics(p50_ms=-1.0)),
            ("bool_caps", _base_metrics(verified_capabilities=True)),
        ):
            with self.subTest(case=bad_lbl):
                bad_res = up.evaluate_pareto_verdict(base, bad_cand, ok_judge)
                self.assertEqual((bad_res["verdict"], bad_res["passed"]), ("NEGATIVE_REGRESSION", False))
                self.assertIn("invalid_metric_range", bad_res["regression_reasons"])

        # P2-2: adoption_rate lift permits justified avg char growth AND emits adoption_rate_improved
        adopt_lift = up.evaluate_pareto_verdict(
            _base_metrics(adoption_rate=0.2, avg_pre_invocation_chars=200.0),
            _base_metrics(adoption_rate=0.5, avg_pre_invocation_chars=220.0),
            ok_judge,
        )
        self.assertEqual((adopt_lift["verdict"], adopt_lift["passed"]), ("NET_POSITIVE", True))
        self.assertIn("adoption_rate_improved", adopt_lift["lift_reasons"])

    def test_neutral_churn_subtraction_upgrade_and_capability_lift(self) -> None:
        base, ok_judge = _base_metrics(), {"valid": True}
        neutral = up.evaluate_pareto_verdict(base, _base_metrics(), ok_judge)
        self.assertEqual((neutral["verdict"], neutral["passed"], neutral["subtraction_upgrade"]), ("NEUTRAL_NO_LIFT", False, False))
        self.assertEqual((neutral["lift_reasons"], neutral["regression_reasons"]), ([], []))

        sub_chars = up.evaluate_pareto_verdict(base, _base_metrics(avg_pre_invocation_chars=185.0), ok_judge)
        self.assertEqual((sub_chars["verdict"], sub_chars["passed"], sub_chars["subtraction_upgrade"]), ("NET_POSITIVE", True, True))
        self.assertIn("pre_invocation_chars_reduced", sub_chars["lift_reasons"])

        # P1-3: Jitter inside noise band (< max(1.5ms, 10%)) or without paired majority stays NEUTRAL_NO_LIFT
        jitter = up.evaluate_pareto_verdict(base, _base_metrics(p95_ms=5.2), ok_judge)
        self.assertEqual(jitter["verdict"], "NEUTRAL_NO_LIFT")
        no_maj = up.evaluate_pareto_verdict(
            _base_metrics(p50_ms=6.0, p95_ms=8.0, round_latencies_ms=[6.0, 6.0, 8.0]),
            _base_metrics(p50_ms=4.0, p95_ms=6.0, round_latencies_ms=[6.1, 6.1, 4.0]),
            ok_judge,
        )
        self.assertEqual(no_maj["verdict"], "NEUTRAL_NO_LIFT")

        sub_lat = up.evaluate_pareto_verdict(
            _base_metrics(p50_ms=6.0, p95_ms=8.0, round_latencies_ms=[6.0, 6.2, 8.0]),
            _base_metrics(p50_ms=4.0, p95_ms=6.0, round_latencies_ms=[4.0, 4.1, 6.0]),
            ok_judge,
        )
        self.assertEqual((sub_lat["verdict"], sub_lat["passed"], sub_lat["subtraction_upgrade"]), ("NET_POSITIVE", True, True))
        self.assertIn("p95_latency_improved", sub_lat["lift_reasons"])

        sub_evict = up.evaluate_pareto_verdict(base, _base_metrics(), ok_judge, evicted_noise_count=2)
        self.assertEqual((sub_evict["verdict"], sub_evict["passed"], sub_evict["subtraction_upgrade"]), ("NET_POSITIVE", True, True))
        self.assertIn("low_adoption_noise_evicted", sub_evict["lift_reasons"])

        cap_lift = up.evaluate_pareto_verdict(
            base, _base_metrics(verified_capabilities=4, capability_checks_passed=4, capability_checks_total=4), ok_judge
        )
        self.assertEqual((cap_lift["verdict"], cap_lift["passed"], cap_lift["subtraction_upgrade"]), ("NET_POSITIVE", True, False))
        self.assertEqual(cap_lift["lift_reasons"], ["verified_capability_added"])


class TestB17RealMutationBenchmarks(unittest.TestCase):
    """End-to-end isolated CLI tests on real temp-copied candidate mutations (zero fake mocks)."""

    def test_real_candidate_mutations_fp_recall_bloat_and_latency(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sulde-b17-mut-") as tmp:
            troot = Path(tmp).resolve()
            base = _clone_runtime(troot / "base")

            # (1) FP rate micro-increase
            c_fp = _clone_runtime(troot / "cand_fp")
            _replace_once(
                c_fp / "sulde" / "advisory" / "problem_triage.py",
                'return TriageAssessment(should_emit=False, stage="none", skip_reason="bare_continuation")',
                'return TriageAssessment(should_emit=True, stage="coding", skip_reason="")',
            )
            rc, rep = _run_proof_cli(base, c_fp)
            self.assertEqual((rc, rep["verdict"], rep["passed"]), (1, "NEGATIVE_REGRESSION", False))
            self.assertIn("fp_rate_regression", rep["regression_reasons"])
            self.assertGreater(rep["benchmark"]["candidate"]["fp_rate"], 0.0)

            # (2) Positive recall drop
            c_rec = _clone_runtime(troot / "cand_rec")
            _replace_once(
                c_rec / "sulde" / "advisory" / "problem_triage.py",
                "    return TriageAssessment(\n        should_emit=True,",
                '    if 2 in matched_indices:\n        return TriageAssessment(should_emit=False, stage="none", skip_reason="mutated")\n    return TriageAssessment(\n        should_emit=True,',
            )
            rc, rep = _run_proof_cli(base, c_rec)
            self.assertEqual((rc, rep["verdict"], rep["passed"]), (1, "NEGATIVE_REGRESSION", False))
            self.assertIn("recall_regression", rep["regression_reasons"])
            self.assertLess(rep["benchmark"]["candidate"]["positive_recall"], 1.0)

            # (3) PreInvocation chars > 900 + unjustified avg-char bloat
            c_bloat = _clone_runtime(troot / "cand_bloat")
            _replace_once(
                c_bloat / "sulde" / "advisory" / "problem_triage.py",
                "    return render_triage_hint(assessment), assessment",
                '    hint = render_triage_hint(assessment)\n    return (hint + ("X" * 620) if hint else ""), assessment',
            )
            rc, rep = _run_proof_cli(base, c_bloat)
            self.assertEqual((rc, rep["verdict"], rep["passed"]), (1, "NEGATIVE_REGRESSION", False))
            self.assertIn("pre_invocation_budget_exceeded", rep["regression_reasons"])
            self.assertIn("unjustified_prompt_bloat", rep["regression_reasons"])
            self.assertGreater(rep["benchmark"]["candidate"]["peak_pre_invocation_chars"], 900)

            # (4) Hot-path slow blocking causing P95 latency regression
            c_slow = _clone_runtime(troot / "cand_slow")
            _replace_once(
                c_slow / "sulde" / "advisory" / "problem_triage.py",
                "    assessment = classify_prompt(prompt, tool_name=effective_tool)",
                "    import time as _t; _t.sleep(0.002)\n    assessment = classify_prompt(prompt, tool_name=effective_tool)",
            )
            rc, rep = _run_proof_cli(base, c_slow)
            self.assertEqual((rc, rep["verdict"], rep["passed"]), (1, "NEGATIVE_REGRESSION", False))
            self.assertIn("latency_regression", rep["regression_reasons"])
            self.assertGreater(rep["pareto"]["deltas"]["p95_ms_delta"], 1.5)

    def test_real_golden_judge_1byte_tamper_fixture_runner_and_manifest(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sulde-b17-tamper-") as tmp:
            troot = Path(tmp).resolve()
            base = _clone_runtime(troot / "base")
            targets = (
                ("fixture", "01_noise_negatives.json", "parity_mismatch:01_noise_negatives.json"),
                ("runner", "replay_runner.py", "parity_mismatch:replay_runner.py"),
                ("manifest", "MANIFEST.json", "parity_mismatch:MANIFEST.json"),
            )
            for tag, fname, expected_parity in targets:
                with self.subTest(tamper=tag):
                    cand = _clone_runtime(troot / f"cand_{tag}")
                    fpath = cand / "tests" / "golden_replay" / fname
                    raw = bytearray(fpath.read_bytes())
                    raw[-1] = ord(" ") if raw[-1] != ord(" ") else ord("\n")
                    fpath.write_bytes(bytes(raw))
                    rc, rep = _run_proof_cli(base, cand)
                    self.assertEqual((rc, rep["verdict"], rep["passed"]), (1, "NEGATIVE_REGRESSION", False))
                    self.assertIn("golden_judge_tampered", rep["regression_reasons"])
                    self.assertFalse(rep["judge_integrity"]["valid"])
                    self.assertIn(expected_parity, rep["judge_integrity"]["failure_reasons"])

    def test_real_neutral_subtraction_and_capability_lift_cli(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sulde-b17-pos-") as tmp:
            troot = Path(tmp).resolve()
            base = _clone_runtime(troot / "base")

            # Neutral churn: harmless comment only -> NEUTRAL_NO_LIFT (rc == 1)
            c_neutral = _clone_runtime(troot / "cand_neutral")
            pt = c_neutral / "sulde" / "advisory" / "problem_triage.py"
            pt.write_text(pt.read_text(encoding="utf-8") + "\n# harmless comment\n", encoding="utf-8", newline="\n")
            rc_n, rep_n = _run_proof_cli(base, c_neutral, rounds=2)
            self.assertEqual((rc_n, rep_n["verdict"], rep_n["passed"]), (1, "NEUTRAL_NO_LIFT", False))

            # Subtraction positive upgrade: shrink triage hint budget without quality drop -> NET_POSITIVE (rc == 0)
            c_sub = _clone_runtime(troot / "cand_sub")
            _replace_once(c_sub / "sulde" / "advisory" / "problem_triage.py", "MAX_HINT_CHARS = 480", "MAX_HINT_CHARS = 260")
            rc_s, rep_s = _run_proof_cli(base, c_sub, rounds=1)
            self.assertEqual((rc_s, rep_s["verdict"], rep_s["passed"], rep_s["subtraction_upgrade"]), (0, "NET_POSITIVE", True, True))
            self.assertIn("pre_invocation_chars_reduced", rep_s["lift_reasons"])
            self.assertLess(rep_s["pareto"]["deltas"]["avg_pre_invocation_chars_delta"], -10.0)

            # Capability lift: base lacks B-17 modules, candidate has all 4 verified -> NET_POSITIVE (rc == 0)
            b_old = _clone_runtime(troot / "base_old")
            (b_old / "sulde" / "advisory" / "upgrade_proof.py").unlink()
            (b_old / "sulde" / "advisory" / "sealed_rollback.py").unlink()
            out_json, out_md = troot / "receipt.json", troot / "receipt.md"
            rc_c, rep_c = _run_proof_cli(
                b_old, base, rounds=1, extra=["--output-json", str(out_json), "--output-markdown", str(out_md)]
            )
            self.assertEqual((rc_c, rep_c["verdict"], rep_c["passed"]), (0, "NET_POSITIVE", True))
            self.assertEqual(rep_c["pareto"]["deltas"]["verified_capabilities_delta"], 2)
            self.assertIn("verified_capability_added", rep_c["lift_reasons"])
            self.assertTrue(out_json.is_file() and out_md.is_file())
            self.assertNotIn(b"\r", out_json.read_bytes())
            self.assertNotIn(b"\r", out_md.read_bytes())

            # P1-4: 4-line no-op stub for sealed_rollback must NOT spoof verified_capabilities
            c_stub = _clone_runtime(troot / "cand_stub")
            (c_stub / "sulde" / "advisory" / "sealed_rollback.py").write_text(
                'SEALED_SNAPSHOT_SCHEMA = "sulde-sealed-snapshot-v1"\n'
                "snapshot_previous_release = lambda *a, **k: None\n"
                "rollback_to_snapshot = lambda *a, **k: None\n"
                "verify_snapshot_integrity = lambda *a, **k: None\n",
                encoding="utf-8", newline="\n",
            )
            rc_stub, rep_stub = _run_proof_cli(b_old, c_stub, rounds=1)
            self.assertEqual((rc_stub, rep_stub["verdict"], rep_stub["passed"]), (1, "NEGATIVE_REGRESSION", False))
            self.assertIn("capability_self_check_failed", rep_stub["regression_reasons"])

            # P1-5: Windows junction / POSIX symlink at candidate/tests must be rejected by verify_golden_judge_integrity
            c_junc = _clone_runtime(troot / "cand_junc")
            shutil.rmtree(c_junc / "tests")
            linked = False
            if os.name == "nt":
                res_j = subprocess.run(["cmd", "/c", "mklink", "/J", str(c_junc / "tests"), str(base / "tests")], capture_output=True)
                linked = res_j.returncode == 0
            else:
                os.symlink(base / "tests", c_junc / "tests", target_is_directory=True)
                linked = True
            if linked:
                self.assertFalse(up.verify_golden_judge_integrity(base, c_junc)["valid"])


class TestB17TelemetryEvictionAndRedaction(unittest.TestCase):
    """Read-only telemetry sampling, low-adoption eviction ratchet, and PII scrubbing."""

    def test_eviction_ratchet_readonly_and_pii_redaction(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sulde-b17-tel-") as tmp:
            data_dir = Path(tmp).resolve()
            (data_dir / "advisory").mkdir(parents=True)
            ts = "2026-12-14T10:00:00Z"
            secret_email = "user.sample" + "@example.com"
            secret_tok = "".join(("sk", "-", "fixture", "Token", "1234567890"))
            secret_path = "\\".join(("C:", "Users", "demo_user", "proj", "app.py"))

            recall_rows = [
                {"ts": ts, "entry_ids": [101], "injected_chars": 220, "query_len": 120, "session_id": "sess-secret-999"},
                *[{"ts": ts, "injected": [102], "query_head": f"prod recall probe {secret_email} " + ("x" * 90)} for _ in range(15)],
                *[{"ts": ts, "source": "kb", "injected": ["ap-0094"], "query_head": "short probe"} for _ in range(16)],
                *[{"ts": ts, "entry_ids": [104], "injected_chars": 150, "query_len": 60} for _ in range(14)],
                {"ts": ts, "drop_reason": f"readonly_suppressed {secret_email} {secret_path} {secret_tok}", "query_len": 50},
            ]
            adopt_rows = [
                *[{"ts": ts, "entry_id": 101, "adoption_verdict": "adopted"} for _ in range(2)],
                *[{"ts": ts, "entry_id": 101, "adoption_verdict": "not_adopted"} for _ in range(14)],
                *[{"ts": ts, "entry_id": 103, "adoption_verdict": "adopted"} for _ in range(10)],
                *[{"ts": ts, "entry_id": 103, "adoption_verdict": "not_adopted"} for _ in range(10)],
            ]
            t_ns = 1797242400_000_000_000  # 2026-12-14T10:00:00Z
            hyg_rows = [
                *[
                    {
                        "schema": "sulde-hygiene-adoption-v1", "event": "hygiene_hint_emitted",
                        "time_ns": t_ns + i * 1000, "session_sha256": f"sess{i:02d}", "file_sha256": f"file{i:02d}",
                        "call_sha256": f"call{i:02d}", "emitted": [{"kind": "stale_rule", "key_sha256": "k1", "metric": 10}],
                        "complete_active": True, "active": [{"kind": "stale_rule", "key_sha256": "k1", "metric": 10}],
                    }
                    for i in range(18)
                ],
                *[
                    {
                        "schema": "sulde-hygiene-adoption-v1", "event": "hygiene_edit_observed",
                        "time_ns": t_ns + 50_000 + i * 1000, "session_sha256": f"sess{i:02d}", "file_sha256": f"file{i:02d}",
                        "call_sha256": f"follow{i:02d}", "emitted": [], "complete_active": True,
                        "active": [] if i == 0 else [{"kind": "stale_rule", "key_sha256": "k1", "metric": 12}],
                    }
                    for i in range(18)
                ],
            ]
            files = {
                data_dir / "recall-log.jsonl": recall_rows,
                data_dir / "mem-adoption-log.jsonl": adopt_rows,
                data_dir / "mem-adoption-health.jsonl": [{"ts": ts, "status": "classified", "note": secret_tok}],
                data_dir / "advisory" / "hygiene-adoption.jsonl": hyg_rows,
            }
            for fpath, rows in files.items():
                fpath.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8", newline="\n")

            before = {p.relative_to(data_dir).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns) for p in data_dir.rglob("*") if p.is_file()}
            tel = up.sample_redacted_telemetry(data_dir, window_days=14, now=_FIXED_NOW)
            evict = up.diagnose_low_adoption_evictions(tel)
            after = {p.relative_to(data_dir).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns) for p in data_dir.rglob("*") if p.is_file()}
            self.assertEqual(before, after)

            ids = [c["item_id"] for c in evict["eviction_candidates"]]
            self.assertEqual(ids, ["hygiene:stale_rule", "kb:ap-0094", "entry:102", "entry:101"])
            by_id = {c["item_id"]: c for c in evict["eviction_candidates"]}
            self.assertEqual((by_id["kb:ap-0094"]["source_kind"], by_id["kb:ap-0094"]["zero_hit"], by_id["kb:ap-0094"]["recommended_action"]), ("kb_card", True, "evict_or_demote"))
            self.assertEqual((by_id["entry:102"]["zero_hit"], by_id["entry:102"]["recommended_action"]), (True, "evict_or_demote"))
            self.assertEqual((by_id["entry:101"]["adoption_rate"], by_id["entry:101"]["recommended_action"]), (0.125, "narrow_or_evict"))
            self.assertGreater(tel["recall_stats"]["query_length_buckets"].get("short_lt_80", 0), 0)
            self.assertGreater(tel["recall_stats"]["injected_items_stats"]["total_items"], 30)
            self.assertNotIn("entry:103", by_id)
            self.assertNotIn("entry:104", by_id)

            blob = json.dumps({"telemetry": tel, "eviction": evict}, ensure_ascii=False)
            for forbidden in (secret_email, secret_tok, "prod recall probe", "secretuser", "sess-secret-999", str(data_dir)):
                self.assertNotIn(forbidden, blob)


class TestB17SealedRollbackSandbox(unittest.TestCase):
    """Sandbox atomic sealed rollback across 4 targets + host-features.json + tamper & home guards."""

    def test_snapshot_mutate_rollback_tamper_and_test_mode_guard(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sulde-b17-rb-") as tmp:
            troot = Path(tmp).resolve()
            sulde_home, snap_dir = troot / "sulde-home", troot / "snapshots"
            sulde_home.mkdir()
            targets = {
                "python_site": troot / "targets" / "python_site",
                "codex_plugin": troot / "targets" / "codex_plugin",
                "claude_plugin": troot / "targets" / "claude_plugin",
                "agy_plugin": troot / "targets" / "agy_plugin",
            }
            for name, tdir in targets.items():
                (tdir / "nested").mkdir(parents=True)
                (tdir / "version.txt").write_text(f"{name}-v0.13.4\n", encoding="utf-8", newline="\n")
                (tdir / "nested" / "payload.json").write_text(json.dumps({"target": name, "rev": 1}) + "\n", encoding="utf-8", newline="\n")

            hf_path = sulde_home / "host-features.json"
            orig_hf = {"task_dispatch": {"agy": False, "claude": True, "codex": True}}
            hf_path.write_text(json.dumps(orig_hf, indent=2) + "\n", encoding="utf-8", newline="\n")
            orig_hf_sha = hashlib.sha256(hf_path.read_bytes()).hexdigest()
            orig_trees = {name: sr.compute_tree_manifest(tdir, ignore_pycache=False)[1] for name, tdir in targets.items()}

            common_flags = [
                "--snapshot-dir", str(snap_dir), "--sulde-home", str(sulde_home),
                "--python-site-root", str(targets["python_site"]),
                "--codex-plugin-root", str(targets["codex_plugin"]),
                "--claude-plugin-root", str(targets["claude_plugin"]),
                "--agy-plugin-root", str(targets["agy_plugin"]),
                "--json",
            ]
            rc_snap, out_snap, err_snap = _run_cfg_cli(["--snapshot-prev", "--label", "v0134", *common_flags])
            self.assertEqual(rc_snap, 0, err_snap)
            snap_doc = json.loads(out_snap)
            snap_id = snap_doc["snapshot_id"]
            self.assertTrue(sr.verify_snapshot_integrity(snap_dir, snapshot_id=snap_id)["valid"])

            # Mutate all 4 targets + flip host-features.json
            for name, tdir in targets.items():
                (tdir / "version.txt").write_text(f"{name}-v0.13.5-broken\n", encoding="utf-8", newline="\n")
                (tdir / "nested" / "payload.json").unlink()
                (tdir / "rogue.txt").write_text("bad\n", encoding="utf-8", newline="\n")
            hf_path.write_text(json.dumps({"task_dispatch": {"agy": True, "claude": False, "codex": False}}) + "\n", encoding="utf-8", newline="\n")

            rc_rb, out_rb, err_rb = _run_cfg_cli(["--rollback", *common_flags])
            self.assertEqual(rc_rb, 0, err_rb)
            self.assertEqual(json.loads(out_rb)["status"], "rolled_back")
            for name, tdir in targets.items():
                self.assertEqual(sr.compute_tree_manifest(tdir, ignore_pycache=False)[1], orig_trees[name])
                self.assertFalse((tdir / "rogue.txt").exists())
            self.assertEqual(hashlib.sha256(hf_path.read_bytes()).hexdigest(), orig_hf_sha)
            self.assertEqual(json.loads(hf_path.read_text(encoding="utf-8")), orig_hf)

            # Tamper 1 byte in archived snapshot -> rollback must fail closed without mutating targets
            (targets["agy_plugin"] / "version.txt").write_text("canary-state\n", encoding="utf-8", newline="\n")
            canary_trees = {name: sr.compute_tree_manifest(tdir, ignore_pycache=False)[1] for name, tdir in targets.items()}
            archived = snap_dir / snap_id / "targets" / "codex_plugin" / "version.txt"
            orig_archived = archived.read_bytes()
            archived.write_bytes(orig_archived[:-1] + b"!")
            rc_bad, _, err_bad = _run_cfg_cli(["--rollback", *common_flags])
            self.assertEqual(rc_bad, 1)
            self.assertIn("target_sha256_mismatch:codex_plugin", err_bad)
            for name, tdir in targets.items():
                self.assertEqual(sr.compute_tree_manifest(tdir, ignore_pycache=False)[1], canary_trees[name])
            archived.write_bytes(orig_archived)

            # P0-1: Explicit snapshot_id MANIFEST tamper, blank LATEST hash, non-dict LATEST, path traversal & drive escape
            mpath = snap_dir / snap_id / "MANIFEST.json"
            orig_m = mpath.read_bytes()
            tampered_m = json.loads(orig_m.decode("utf-8"))
            tampered_m["targets"]["codex_plugin"]["source_path"] = str(troot / "victim")
            mpath.write_text(json.dumps(tampered_m, indent=2) + "\n", encoding="utf-8", newline="\n")
            chk_exp = sr.verify_snapshot_integrity(snap_dir, snapshot_id=snap_id)
            self.assertFalse(chk_exp["valid"])
            self.assertIn("manifest_seal_sha256_mismatch", chk_exp["failure_reasons"])
            mpath.write_bytes(orig_m)

            lpath = snap_dir / "LATEST.json"
            orig_l = lpath.read_bytes()
            lpath.write_text(json.dumps({"snapshot_id": snap_id, "manifest_sha256": ""}), encoding="utf-8", newline="\n")
            self.assertFalse(sr.verify_snapshot_integrity(snap_dir)["valid"])
            lpath.write_text("[]", encoding="utf-8", newline="\n")
            self.assertFalse(sr.verify_snapshot_integrity(snap_dir)["valid"])
            lpath.write_bytes(orig_l)

            for bad_id in (".", "..", "C:escape", "../../../outside"):
                with self.assertRaises(sr.SealedRollbackError):
                    sr._safe_id(bad_id, "snapshot_id")

            # P1-1 & P2-1: Zero existing targets fails closed; _cleanup_tree removes regular files cleanly
            with self.assertRaises(sr.SealedRollbackError):
                sr.snapshot_previous_release(snap_dir, {"python_site": troot / "missing"}, sulde_home)
            reg_f = troot / "cleanup_file.tmp"
            reg_f.write_text("x\n", encoding="utf-8", newline="\n")
            c_errs: list[str] = []
            sr._cleanup_tree(reg_f, c_errs)
            self.assertEqual((reg_f.exists(), c_errs), (False, []))

            # SULDE_TEST_MODE=1 must refuse writing under real $HOME
            real_home_forbidden = sr._os_real_home() / ".sulde" / "b17-forbidden-test-probe"
            prev_test_mode = os.environ.get("SULDE_TEST_MODE")
            os.environ["SULDE_TEST_MODE"] = "1"
            try:
                with self.assertRaises(sr.SealedRollbackError):
                    sr.assert_test_mode_isolation([real_home_forbidden])
            finally:
                if prev_test_mode is None:
                    os.environ.pop("SULDE_TEST_MODE", None)
                else:
                    os.environ["SULDE_TEST_MODE"] = prev_test_mode
            self.assertFalse(real_home_forbidden.exists())

    def test_version_key_codex_metadata_and_default_rollback_snapshot_dir(self) -> None:
        from sulde.loader import load_module

        cfg = load_module(CONFIGURE_GLOBAL, name="sulde_test_configure_global_p23")
        expected_desc = [
            "0.13.10+codex.20261216000000-v01310",
            "0.13.5+codex.20261215213000-v0135-b16-b17-release",
            "0.13.4+codex.20261214190000-v0134-b",
            "0.13.4+codex.20261214184000-v0134-a",
            "0.13.4",
        ]
        shuffled = [Path(expected_desc[i]) for i in (4, 1, 3, 0, 2)]
        self.assertEqual([p.name for p in sorted(shuffled, key=cfg._version_key, reverse=True)], expected_desc)
        snap_help = next(a.help for a in cfg._build_parser()._actions if a.dest == "snapshot_dir")
        self.assertIn("<sulde-home>/rollback-snapshots", snap_help or "")

        with tempfile.TemporaryDirectory(prefix="sulde-b17-p23-") as tmp:
            troot = Path(tmp).resolve()
            cache = troot / "codex-cache"
            for name in expected_desc:
                (cache / name).mkdir(parents=True)
            self.assertEqual(cfg._newest_dir(cache).name, expected_desc[0])
            shutil.rmtree(cache / expected_desc[0])
            self.assertEqual(cfg._newest_dir(cache).name, expected_desc[1])
            shutil.rmtree(cache / expected_desc[1])
            self.assertEqual(cfg._newest_dir(cache).name, expected_desc[2])

            sulde_home = troot / "sulde-home"
            sulde_home.mkdir()
            (sulde_home / "host-features.json").write_text('{"task_dispatch": {"codex": true}}\n', encoding="utf-8", newline="\n")
            py_dir = troot / "py-site"
            py_dir.mkdir()
            (py_dir / "marker.txt").write_text("v0.13.4\n", encoding="utf-8", newline="\n")

            base_flags = ["--sulde-home", str(sulde_home), "--python-site-root", str(py_dir), "--json"]
            rc_s, out_s, err_s = _run_cfg_cli(["--snapshot-prev", *base_flags])
            self.assertEqual(rc_s, 0, err_s)
            snap_id = json.loads(out_s)["snapshot_id"]
            self.assertTrue((sulde_home / "rollback-snapshots" / "LATEST.json").is_file())
            self.assertTrue(sr.verify_snapshot_integrity(sulde_home / "rollback-snapshots", snapshot_id=snap_id)["valid"])
            self.assertFalse((sulde_home / "release-snapshots").exists())

            (py_dir / "marker.txt").write_text("v0.13.5-broken\n", encoding="utf-8", newline="\n")
            rc_r, out_r, err_r = _run_cfg_cli(["--rollback", *base_flags])
            self.assertEqual(rc_r, 0, err_r)
            self.assertEqual(json.loads(out_r)["status"], "rolled_back")
            self.assertEqual((py_dir / "marker.txt").read_text(encoding="utf-8"), "v0.13.4\n")

    def test_release_wrapper_subprocess_forwarding_and_sealed_runtime_resolution(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sulde-b17-fwd-") as tmp:
            troot = Path(tmp).resolve()
            sulde_home, kb_home = troot / "sulde-home", troot / "kb-home"
            claude_md, agents_md, agy_md = troot / "CLAUDE.md", troot / "AGENTS.md", troot / "AGY.md"
            sulde_home.mkdir()
            kb_home.mkdir()
            common = [
                "--sulde-home", str(sulde_home), "--kb-home", str(kb_home),
                "--claude-md", str(claude_md), "--agents-md", str(agents_md), "--agy-md", str(agy_md),
            ]
            rc_i, _, err_i = _run_cfg_cli(["--install", "--target", "all", *common])
            self.assertEqual(rc_i, 0, err_i)
            rc_c, out_c, err_c = _run_cfg_cli(["--check", "--target", "all", *common])
            self.assertEqual(rc_c, 0, err_c)
            self.assertIn("rule block OK", out_c)

            rt = troot / "sealed-rt"
            shutil.copytree(ROOT / "templates" / "global", rt / "templates" / "global")
            (rt / "knowledge").mkdir(parents=True)
            (rt / "knowledge" / "INDEX.md").write_text("# sealed index\n", encoding="utf-8", newline="\n")
            (kb_home / "deployment-generation.json").write_text(
                json.dumps({"runtime_root": str(rt)}) + "\n", encoding="utf-8", newline="\n",
            )
            rc_ia, _, err_ia = _run_cfg_cli(["--install", "--target", "agy", *common])
            self.assertEqual(rc_ia, 0, err_ia)
            self.assertIn(str(rt / "spec" / "task-authoring.md"), agy_md.read_text(encoding="utf-8"))
            rc_ca, out_ca, err_ca = _run_cfg_cli(["--check", "--target", "agy", *common])
            self.assertEqual(rc_ca, 0, err_ca)
            self.assertIn("agy: rule block OK", out_ca)

            rc_td, out_td, err_td = _run_cfg_cli(["--task-dispatch", "status", "--json", *common])
            self.assertEqual(rc_td, 0, err_td)
            self.assertEqual(set(json.loads(out_td)["hosts"]), {"claude", "codex", "agy"})

            rc_bad, _, _ = _run_cfg_cli(["--check", "--nonexistent-flag"])
            self.assertEqual(rc_bad, 2)


class TestB17GovernanceContract(unittest.TestCase):
    """Static checks: zero concrete LLM model names, canonical LF, and governance invariants."""

    def test_zero_concrete_llm_model_names_in_b17_files(self) -> None:
        b17_files = (
            "sulde/advisory/upgrade_proof.py",
            "sulde/advisory/upgrade_proof_probes.py",
            "sulde/cli/upgrade_proof.py",
            "sulde/advisory/sealed_rollback.py",
            "scripts/release/configure-global.py",
            "spec/self-evolution-governance.md",
            "tests/test_b17_upgrade_proof.py",
        )
        for rel in b17_files:
            raw = (ROOT / rel).read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf") or b"\r" in raw, f"LF/BOM error in {rel}")
            self.assertEqual(evo_audit._MODEL_TOKEN_RE.findall(raw.decode("utf-8")), [], f"forbidden model token in {rel}")
        self.assertEqual(up.MODEL_COUPLING, "none_external_only")
        self.assertEqual(up.EXECUTION_AUTHORITY, "none_advisory_v1")


if __name__ == "__main__":
    unittest.main()
