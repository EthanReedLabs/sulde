"""Unit, 0-write audit-hook, CLI, and no-pyc tests for sulde-evo-audit-v1 (B-12 AC-2)."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from sulde.advisory.evo_audit import (
    EVO_AUDIT_SCHEMA,
    EXECUTION_AUTHORITY,
    FROZEN_FORBIDDEN_MODEL_KEYS,
    MODEL_COUPLING,
    MODEL_SELECTION_OWNER,
    RING1_DECISION,
    RING2_DECISION,
    RING3_DECISION,
    classify_target_ring,
    evaluate_north_star_filter,
    run_evo_audit,
)
from sulde.advisory.evo_audit_readers import MAX_TAIL_BYTES
from sulde.cli.evo_audit import main as cli_main

ROOT = Path(__file__).resolve().parents[1]
FIXED_NOW = "2026-12-07T12:00:00+00:00"
FIXED_NS = 1_796_644_800_000_000_000  # 2026-12-07T12:00:00Z
_WRITE_AUDIT_EVENTS = frozenset({
    "os.remove",
    "os.unlink",
    "os.rename",
    "os.replace",
    "os.mkdir",
    "os.makedirs",
})
_ACTIVE_WRITE_LOG: list[tuple[str, str]] | None = None
_AUDIT_HOOK_INSTALLED = False


def _evo_write_audit_hook(event: str, args: tuple[object, ...]) -> None:
    if _ACTIVE_WRITE_LOG is None:
        return
    if event == "open" and len(args) >= 2:
        mode = args[1]
        if isinstance(mode, str) and any(ch in mode for ch in ("w", "a", "x", "+")):
            _ACTIVE_WRITE_LOG.append((event, f"{args[0]}:{mode}"))
    elif event in _WRITE_AUDIT_EVENTS:
        _ACTIVE_WRITE_LOG.append((event, str(args[0]) if args else ""))


def _ensure_audit_hook() -> None:
    global _AUDIT_HOOK_INSTALLED
    if not _AUDIT_HOOK_INSTALLED:
        sys.addaudithook(_evo_write_audit_hook)
        _AUDIT_HOOK_INSTALLED = True


def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n"
    path.write_bytes(text.encode("utf-8"))


def _make_hook_db(path: Path, rows: list[tuple[str, dict[str, object]]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE observations (id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, row TEXT)")
        conn.executemany(
            "INSERT INTO observations (at, row) VALUES (?, ?)",
            [(at, json.dumps(obj)) for at, obj in rows],
        )
        conn.commit()


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _win_user_path(user: str, tail: str) -> str:
    return 'C' ':\\' + "Us" + "ers\\" + user + "\\" + tail


class EvoAuditTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sulde-evo-audit-")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name).resolve()
        self.kb = self.base / "kb"
        self.kb.mkdir()

    def test_audit_hook_zero_write_proof_engine_and_cli(self) -> None:
        _ensure_audit_hook()
        _write_jsonl(self.kb / "recall-log.jsonl", [
            {"ts": "2026-12-07T10:00:00+00:00", "drop_reason": "readonly_suppressed", "cwd": _win_user_path("alice", "repo"), "query_head": "secret"},
        ])
        db_path = self.kb / "hook-observer" / "observations.sqlite3"
        _make_hook_db(db_path, [
            ("2026-12-07T10:00:00+00:00", {"schema": "hook-observer-v1", "at": "2026-12-07T10:00:00+00:00", "duration_ms": 12.5, "error_category": "normal"}),
        ])
        sl_path = self.kb / "projections" / "sulde-statusline-v1.json"
        sl_path.parent.mkdir(parents=True, exist_ok=True)
        sl_path.write_text(json.dumps({"schema": "sulde-statusline-snapshot-v1", "healthy": True, "line": "ok"}), encoding="utf-8")
        prop_path = self.base / "proposals.json"
        prop_path.write_text(json.dumps([
            {"target_path": "CANON.md", "summary": "blocked", "evidence_refs": ["recall-log.jsonl"]},
            {"target_path": "sulde/advisory/evo_audit.py", "summary": "safe change", "evidence_status": "verified", "evidence_refs": ["recall-log.jsonl"]},
        ]), encoding="utf-8")

        pre_sha, pre_mtime = _sha256_file(db_path), db_path.stat().st_mtime_ns
        global _ACTIVE_WRITE_LOG
        write_events: list[tuple[str, str]] = []
        _ACTIVE_WRITE_LOG = write_events
        try:
            report = run_evo_audit(self.kb, window_days=7, now=FIXED_NOW)
            buf_json, buf_md = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(buf_json):
                rc_json = cli_main(["--data-dir", str(self.kb), "--json", "--now", FIXED_NOW, "--proposals-file", str(prop_path)])
            with contextlib.redirect_stdout(buf_md):
                rc_md = cli_main(["--data-dir", str(self.kb), "--markdown", "--now", FIXED_NOW])
        finally:
            _ACTIVE_WRITE_LOG = None

        self.assertEqual(write_events, [], f"unexpected write audit events: {write_events}")
        self.assertEqual(rc_json, 0)
        self.assertEqual(rc_md, 0)
        self.assertEqual(_sha256_file(db_path), pre_sha)
        self.assertEqual(db_path.stat().st_mtime_ns, pre_mtime)
        self.assertFalse(db_path.with_name("observations.sqlite3-wal").exists())
        self.assertFalse(db_path.with_name("observations.sqlite3-shm").exists())
        parsed = json.loads(buf_json.getvalue())
        self.assertEqual(parsed["schema"], EVO_AUDIT_SCHEMA)
        self.assertEqual(parsed["execution_authority"], EXECUTION_AUTHORITY)
        self.assertEqual(parsed["model_coupling"], MODEL_COUPLING)
        self.assertEqual(parsed["model_selection_owner"], MODEL_SELECTION_OWNER)
        self.assertTrue(parsed["readonly_enforced"])
        self.assertEqual(report["sense_triggers"]["perf_or_contract_breach"]["event_contract_violations"], 0)
        self.assertEqual(len(parsed["candidates"]), 1)
        self.assertEqual(parsed["rejected_or_blocked"][0]["decision"], RING1_DECISION)
        self.assertNotIn("alice", buf_json.getvalue())
        self.assertIn("sulde-evo-audit-v1", buf_md.getvalue())

    def test_three_ring_classifier_and_traversal_fail_closed(self) -> None:
        ring1_paths = (
            "CANON.md", "canon.md", "hooks/hooks.json", "HOOKS/RUN_HOOK.PY",
            "integrations/codex/plugins/sulde/hooks.json",
            "integrations/agy/plugins/sulde/scripts/run-hook.sh",
            "sulde_no_bytecode.pth", "Sulde_No_Bytecode.pth",
            "sulde/loader.py", "Sulde/Loader.py",
            "scripts/release/install_agy_plugin.py", "Scripts/Release/install_agy_plugin.py",
            "scripts/kb/delivery_seal.py", "Scripts/KB/delivery_seal.py",
            "scripts/kb/sealed_projection_driver.py", "scripts/kb/secret_scan.py",
            "tests/golden_replay/MANIFEST.json", "Tests/Golden_Replay/MANIFEST.json",
            "../CANON.md", "sulde/../../etc/passwd", _win_user_path("bob", "file.py"), "/etc/passwd", "",
        )
        for p in ring1_paths:
            res = classify_target_ring(p)
            self.assertEqual(res["ring"], 1, p)
            self.assertEqual(res["decision"], RING1_DECISION, p)

        for p in (
            "knowledge/anti-patterns/foo.md",
            "knowledge/problem-cards/bar.md",
            "templates/knowledge/problem-card.md",
            "knowledge/vocab/terms.json",
        ):
            res = classify_target_ring(p)
            self.assertEqual(res["ring"], 3, p)
            self.assertEqual(res["decision"], RING3_DECISION, p)

        for p in ("./sulde/advisory/evo_audit.py", "skills/demo/SKILL.md", "hooks/lib/recall_log.py", "unmatched/new_file.py"):
            res = classify_target_ring(p)
            self.assertEqual(res["ring"], 2, p)
            self.assertEqual(res["decision"], RING2_DECISION, p)


    def test_sense_triggers_t1_t2_t3_t4_and_tail_seek(self) -> None:
        # T1 anti-confusion: drop_reason suppressions alone -> insufficient_data
        _write_jsonl(self.kb / "recall-log.jsonl", [
            {"ts": "2026-12-07T02:00:00+00:00", "drop_reason": r}
            for r in ("readonly_suppressed", "below_threshold", "dedup_suppressed", "trivial_or_noise", "cross_stack_filtered")
        ] * 4)
        base_rep = run_evo_audit(self.kb, window_days=7, now=FIXED_NOW)
        self.assertEqual(base_rep["sense_triggers"]["snr_fp_degradation"]["status"], "insufficient_data")
        self.assertEqual(base_rep["sense_triggers"]["snr_fp_degradation"]["suppressed_true_negatives"], 20)

        # Populate T1 (2 consecutive 4h windows > 5% FP) + T3 cli_timeout
        recall_rows = [
            {"ts": "2026-12-07T01:00:00+00:00", "false_positive": i == 0} for i in range(6)
        ] + [
            {"ts": "2026-12-07T05:00:00+00:00", "fp_verdict": "fp" if i == 0 else "true_positive"} for i in range(6)
        ] + [
            {"ts": "2026-12-07T06:00:00+00:00", "cli_status": "timeout"},
        ]
        _write_jsonl(self.kb / "recall-log.jsonl", recall_rows)

        # T2: mem-adoption-log (1/16 adopted) + hygiene-adoption list[dict] (0/16 remediated)
        _write_jsonl(self.kb / "mem-adoption-log.jsonl", [
            {"ts": "2026-12-07T08:00:00+00:00", "entry_id": 77, "adoption_verdict": "adopted" if i == 0 else "not_adopted"}
            for i in range(16)
        ])
        hyg_rows: list[dict[str, object]] = []
        for i in range(16):
            kh = f"k{i:015d}"
            hyg_rows.append({"schema": "sulde-hygiene-adoption-v1", "time_ns": FIXED_NS - 3600_000_000_000 + i * 2, "event": "hygiene_hint_emitted", "session_sha256": f"s{i}", "file_sha256": f"f{i}", "call_sha256": f"c{i}a", "complete_active": False, "emitted": [{"key_sha256": kh, "kind": "silent_fallback", "metric": 1}], "active": [], "allow_kinds": []})
            hyg_rows.append({"schema": "sulde-hygiene-adoption-v1", "time_ns": FIXED_NS - 3600_000_000_000 + i * 2 + 1, "event": "hygiene_edit_observed", "session_sha256": f"s{i}", "file_sha256": f"f{i}", "call_sha256": f"c{i}b", "complete_active": True, "emitted": [], "active": [{"key_sha256": kh, "kind": "silent_fallback", "metric": 2}], "allow_kinds": []})
        _write_jsonl(self.kb / "advisory" / "hygiene-adoption.jsonl", hyg_rows)

        # T3: SQLite normal error_category + >50ms median, unhealthy statusline, >2 MiB host-capabilities tail seek
        _make_hook_db(self.kb / "hook-observer" / "observations.sqlite3", [
            ("2026-12-07T09:00:00+00:00", {"schema": "hook-observer-v1", "at": "2026-12-07T09:00:00+00:00", "duration_ms": 65.0, "error_category": "normal"}),
            ("2026-12-07T09:01:00+00:00", {"schema": "hook-observer-v1", "at": "2026-12-07T09:01:00+00:00", "duration_ms": 450.0, "error_category": "normal"}),
        ])
        sl = self.kb / "projections" / "sulde-statusline-v1.json"
        sl.parent.mkdir(parents=True, exist_ok=True)
        sl.write_text(json.dumps({"schema": "sulde-statusline-snapshot-v1", "healthy": False, "line": "degraded"}), encoding="utf-8")
        cap_path = self.kb / "host-capabilities.jsonl"
        filler = json.dumps({"schema": "sulde-host-capability-observation-v1", "at": "2026-12-07T09:00:00+00:00", "provider": "agy", "hook_event": "Stop", "outcome": "observed", "contract_version": 1, "provenance": {"pad": "x" * 900}}) + "\n"
        bad_row = json.dumps({"schema": "sulde-host-capability-observation-v1", "at": "2026-12-07T10:00:00+00:00", "provider": "agy", "hook_event": "Stop", "outcome": "violation", "contract_version": 1, "provenance": {}}) + "\n"
        cap_path.write_bytes((filler * 2400 + bad_row).encode("utf-8"))

        # T4: distill-candidates with 2 verified cross-project cards + 1 inconclusive excluded
        (self.kb / "distill-candidates.md").write_text(
            f"### Layer1 问题卡 A\n- **证据状态**：verified\n- **问题类型**：contract_drift\n- **项目**：proj-alpha\n- **沉淀候选**：Avoid path {_win_user_path('eve_secret_user', 'x')}\n\n"
            "### Layer1 问题卡 B\n- **证据状态**：已实证\n- **问题类型**：contract_drift\n- **project**：proj-beta\n- **可跨项目复用的内核**：Keep schema parity\n\n"
            "### Layer1 问题卡 C\n- **证据状态**：inconclusive\n- **问题类型**：other_bug\n- **项目**：proj-gamma\n- **沉淀候选**：Unverified guess\n",
            encoding="utf-8",
        )
        rep = run_evo_audit(self.kb, window_days=7, now=FIXED_NOW)
        self.assertEqual(rep["overall_status"], "proposals_generated")
        self.assertTrue(rep["sources"]["host_capabilities"]["truncated_to_tail"])
        self.assertLessEqual(rep["sources"]["host_capabilities"]["tail_bytes_read"], MAX_TAIL_BYTES)
        tr = rep["sense_triggers"]
        self.assertEqual(tr["snr_fp_degradation"]["status"], "triggered")
        self.assertEqual(tr["low_adoption_rule_bloat"]["status"], "triggered")
        self.assertEqual(len(tr["low_adoption_rule_bloat"]["low_adoption_entries"]), 1)
        self.assertEqual(len(tr["low_adoption_rule_bloat"]["low_adoption_hygiene_kinds"]), 1)
        self.assertEqual(tr["perf_or_contract_breach"]["status"], "triggered")
        self.assertEqual(tr["perf_or_contract_breach"]["cli_timeout_count"], 1)
        self.assertEqual(tr["perf_or_contract_breach"]["event_contract_violations"], 1)
        self.assertEqual(tr["cross_project_verified_pattern"]["status"], "triggered")
        self.assertEqual(tr["cross_project_verified_pattern"]["inconclusive_cards_excluded"], 1)
        self.assertNotIn("eve_secret_user", json.dumps(rep))

    def test_north_star_five_questions_fragment_built_q1(self) -> None:
        clean = {"target_path": "sulde/advisory/evo_audit.py", "summary": "tighten filter", "evidence_status": "verified", "evidence_refs": ["recall-log.jsonl"], "pre_invocation_chars_before": 700, "pre_invocation_chars_after": 720, "snr_delta": 0.08, "core_net_loc_delta": 350, "architecture_justification": "Splits bounded readers from engine with explicit contract."}
        self.assertTrue(evaluate_north_star_filter(clean)["passed"])

        # Q1: all 10 frozen keys + dynamically assembled concrete model tokens (zero literals in source!)
        for key in FROZEN_FORBIDDEN_MODEL_KEYS:
            res = evaluate_north_star_filter({**clean, "nested": {key: "auto"}})
            self.assertIn("Q1_ZERO_MODEL_COUPLING", res["reject_codes"], key)
        for token in ("".join(("cl", "au", "de")) + "-" + "".join(("so", "nn", "et")) + "-4", "".join(("gp", "t")) + "-4", "".join(("gp", "t")) + "-4" + "o", "".join(("ge", "mi", "ni")) + "-2.5"):
            res = evaluate_north_star_filter({**clean, "diff_text": f"+ use {token} for review"})
            self.assertIn("Q1_ZERO_MODEL_COUPLING", res["reject_codes"], token)

        # Q2..Q5 rejections
        self.assertIn("Q2_NO_SCHEMA_MUTATION_OR_DAEMON", evaluate_north_star_filter({**clean, "mutates_top_level_tool_schema": True})["reject_codes"])
        self.assertIn("Q2_NO_SCHEMA_MUTATION_OR_DAEMON", evaluate_north_star_filter({**clean, "diff_text": "while True:\n    time.sleep(5)"})["reject_codes"])
        self.assertIn("Q3_JSON_IPC_AND_NO_PRIVATE_PATH", evaluate_north_star_filter({**clean, "ipc_format": "yaml"})["reject_codes"])
        self.assertIn("Q3_JSON_IPC_AND_NO_PRIVATE_PATH", evaluate_north_star_filter({**clean, "summary": f"Read {_win_user_path('alice', 'data')}"})["reject_codes"])
        self.assertIn("Q4_ANTI_BLOAT_CAPACITY_RATCHET", evaluate_north_star_filter({**clean, "pre_invocation_chars_after": 950})["reject_codes"])
        self.assertIn("Q4_ANTI_BLOAT_CAPACITY_RATCHET", evaluate_north_star_filter({**clean, "core_net_loc_delta": 350, "architecture_justification": "short"})["reject_codes"])
        self.assertIn("Q5_VERIFIED_TELEMETRY_PROVENANCE", evaluate_north_star_filter({**clean, "source_type": "web_page"})["reject_codes"])
        self.assertIn("Q5_VERIFIED_TELEMETRY_PROVENANCE", evaluate_north_star_filter({**clean, "evidence_refs": []})["reject_codes"])

    def test_cli_flags_empty_dir_and_isolated_no_pyc(self) -> None:
        empty_dir = self.base / "empty_kb"
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cli_main(["--data-dir", str(empty_dir), "--json", "--now", FIXED_NOW])
        self.assertEqual(rc, 0)
        empty_rep = json.loads(out.getvalue())
        self.assertEqual(empty_rep["overall_status"], "insufficient_data")
        self.assertEqual(empty_rep["candidates"], [])

        for bad_argv in (["--window-days", "0"], ["--window-days", "91"], ["--now", "not-a-date"]):
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(cli_main(bad_argv), 2, bad_argv)
        for argparse_bad in (["--json", "--markdown"], ["--output", "x.json"]):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
                cli_main(argparse_bad)
            self.assertEqual(ctx.exception.code, 2)

        # G2: isolated temp bare no-`-B` sulde-evo-audit run via sulde_no_bytecode.pth -> 0 .pyc
        site_dir = self.base / "site"
        shutil.copytree(ROOT / "sulde", site_dir / "sulde", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        shutil.copy2(ROOT / "sulde_no_bytecode.pth", site_dir / "sulde_no_bytecode.pth")
        env = {k: v for k, v in os.environ.items() if k not in {"PYTHONDONTWRITEBYTECODE", "SULDE_ALLOW_BYTECODE"}}
        env["PYTHONPATH"] = str(site_dir)
        code = (
            "import site, sys\n"
            f"sys.argv = ['sulde-evo-audit', '--data-dir', {str(empty_dir)!r}, '--json', '--now', {FIXED_NOW!r}]\n"
            f"site.addsitedir({str(site_dir)!r})\n"
            "from sulde.cli.evo_audit import main\n"
            "raise SystemExit(main(sys.argv[1:]))\n"
        )
        proc = subprocess.run([sys.executable, "-c", code], cwd=self.base, env=env, capture_output=True, text=True, encoding="utf-8", timeout=30, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["overall_status"], "insufficient_data")
        self.assertEqual(list((site_dir / "sulde").rglob("*.pyc")), [])
        self.assertEqual(list((site_dir / "sulde").rglob("__pycache__")), [])


if __name__ == "__main__":
    unittest.main()
