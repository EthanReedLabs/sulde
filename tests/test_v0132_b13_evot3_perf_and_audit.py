"""Regression tests for Evo-T3 in-process hooks, recall_log fast path, and evo_audit epochs."""
from __future__ import annotations

import contextlib, importlib.util, io, json, os, shutil, sqlite3, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "integrations" / "codex" / "plugins" / "sulde" / "scripts"
sys.path.insert(0, str(ROOT / "hooks" / "lib"))
sys.path.insert(0, str(SCRIPTS))

import _adapter_common as adapter_common
import recall_log
from sulde.advisory.evo_audit import run_evo_audit
from sulde.cli.evo_audit import main as evo_cli_main

FIXED_NOW, WATERMARK = "2026-12-07T12:00:00+00:00", "2026-12-03T11:08:00+00:00"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _wrapped_idle_snapshot(**overrides: object) -> dict[str, object]:
    life: dict[str, object] = {
        "global_status": "unknown", "background_status": "unknown", "interactive_status": "unobserved",
        "background_reasons": ["life_state_missing"],
        "source_reasons": {"scheduler": ["scheduler_process_ready", "scheduler_probe:windows_task_disabled"],
                           "operational": ["scheduler_process_ready", "scheduler_probe:windows_task_disabled"]},
    }
    return {"schema": "sulde-statusline-snapshot-v1", "generated_at": "2026-12-03T05:31:45Z",
            "scope": "background_runtime", "healthy": False, "life": life, **overrides}


class EvoT3PerfAndAuditTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sulde-evot3-")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name).resolve()
        self.proj, self.kb = self.base / "proj", self.base / "kb"
        self.proj.mkdir()

    def test_inprocess_hooks_systemexit_cwd_restore_and_no_pyc(self) -> None:
        orig_cwd, ups = os.getcwd(), _load("evot3_ups", ROOT / "hooks" / "user_prompt_submit.py")
        orig_path, seen = list(sys.path), []

        def fake_opt(_payload):
            seen.append(str(Path(os.getcwd()).resolve()))
            sys.path.append("__evot3_sentinel__")
            print("recalled-snippet")
            raise SystemExit(0)

        with mock.patch.object(ups, "optional_context", side_effect=fake_opt):
            res0 = ups._run_optional_context_inprocess({"prompt": "hi"}, str(self.proj))
        self.assertEqual((res0.returncode, res0.stdout.strip(), seen, os.getcwd(), sys.path),
                         (0, "recalled-snippet", [str(self.proj)], orig_cwd, orig_path))
        with mock.patch.object(ups, "optional_context", side_effect=SystemExit(2)):
            self.assertEqual(ups._run_optional_context_inprocess({}, str(self.proj)).returncode, 1)
        ptu = _load("evot3_ptu", ROOT / "hooks" / "post_tool_use.py")
        for code, exp in ((0, 0), (1, 1)):
            with mock.patch("kb_feedback.run", side_effect=SystemExit(code)):
                self.assertEqual(ptu._run_feedback_inprocess({"tool_name": "Read"}, str(self.proj)).returncode, exp)
        self.assertEqual(os.getcwd(), orig_cwd)
        ss = _load("evot3_ss", ROOT / "hooks" / "session_start.py")
        with mock.patch.object(ss, "optional_context", side_effect=fake_opt):
            res_ss = ss._run_optional_context_inprocess({"cwd": str(self.proj)}, str(self.proj))
        self.assertEqual((res_ss.returncode, res_ss.stdout.strip()), (0, "recalled-snippet"))
        (self.proj / ".sulde-config.yaml").write_text("enabled: true\nsession_baseline:\n  check: baseline.py\n", encoding="utf-8")
        with mock.patch.object(ss.os, "name", "nt"):
            self.assertTrue(ss._needs_windows_baseline_subprocess(str(self.proj)))
        with mock.patch.object(ss.os, "name", "posix"):
            self.assertFalse(ss._needs_windows_baseline_subprocess(str(self.proj)))

        iso_hooks = self.base / "iso_hooks"
        shutil.copytree(ROOT / "hooks", iso_hooks, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        env = {k: v for k, v in os.environ.items() if k not in {"PYTHONDONTWRITEBYTECODE", "SULDE_ALLOW_BYTECODE"}}
        env.update({"HOME": str(self.base), "USERPROFILE": str(self.base), "SULDE_KB_HOME": str(self.kb),
                    "SULDE_RUNTIME_ROOT": str(ROOT), "PYTHONPATH": os.pathsep.join((str(ROOT), str(ROOT / "scripts" / "kb")))})
        for name, payload in (("user_prompt_submit.py", {"prompt": "hi", "cwd": str(self.proj)}),
                              ("session_start.py", {"cwd": str(self.proj)}),
                              ("post_tool_use.py", {"tool_name": "Read", "cwd": str(self.proj)})):
            p = subprocess.run([sys.executable, str(iso_hooks / name)], input=json.dumps(payload),
                               capture_output=True, text=True, encoding="utf-8", env=env, cwd=self.proj, timeout=15)
            self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(list(iso_hooks.rglob("*.pyc")), [])

    def test_codex_adapter_inprocess_cwd_and_fallback(self) -> None:
        orig_cwd, orig_path, hook_script, captured_cwd = os.getcwd(), list(sys.path), ROOT / "hooks" / "pre_tool_use.py", []

        def fake_run_path(_path, run_name=None):
            captured_cwd.append(str(Path(os.getcwd()).resolve()))
            sys.path.append("__adapter_sentinel__")
            print("ok-inproc")
            raise SystemExit(0)

        with mock.patch.dict(os.environ, {"SULDE_SOURCE_ROOT": str(ROOT)}, clear=False), \
             mock.patch.object(adapter_common.subprocess, "run", side_effect=AssertionError("unexpected subprocess")), \
             mock.patch.object(adapter_common.runpy, "run_path", side_effect=fake_run_path):
            os.environ.pop("SULDE_CODEX_IN_PROCESS_HOOK", None)
            res = adapter_common.run_runtime(hook_script, input_text=json.dumps({"cwd": str(self.proj)}), timeout=2)
        self.assertEqual((res.returncode, res.stdout.strip(), captured_cwd, os.getcwd(), sys.path),
                         (0, "ok-inproc", [str(self.proj)], orig_cwd, orig_path))
        unknown = self.base / "other.py"
        unknown.write_text("print('sub')\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"SULDE_SOURCE_ROOT": str(ROOT)}, clear=False):
            self.assertEqual(adapter_common.run_runtime(unknown, timeout=5).stdout.strip(), "sub")
            with mock.patch.dict(os.environ, {"SULDE_CODEX_IN_PROCESS_HOOK": "0"}, clear=False), \
                 mock.patch.object(adapter_common.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "fb", "")) as sp:
                self.assertEqual(adapter_common.run_runtime(hook_script, timeout=2).stdout, "fb")
                sp.assert_called_once()

    def test_recall_log_fast_path_parity_and_cache_recovery(self) -> None:
        kb_dir = self.base / "rl_kb"
        self.assertTrue(recall_log.append_kb_recall(kb_dir, cwd="/p", query="q", platform="py", top_scores=[0.5], injected=["a"], cli_status="ok", source_host="claude"))
        self.assertTrue(recall_log.append_mem_recall(kb_dir, cwd="/p", query="q", top_scores=[0.5], injected=[1], session_id="s1", channel="claude", source_host="claude"))
        shutil.rmtree(kb_dir)
        self.assertTrue(recall_log.append_kb_recall(kb_dir, cwd="/p", query="after-rm", platform=None, top_scores=[], injected=[], cli_status="ok", drop_reason="no_candidates"))
        lines = (kb_dir / recall_log.LOG_FILENAME).read_bytes().decode("utf-8").splitlines()
        self.assertTrue(all(recall_log.validate_current_recall_record(json.loads(ln)) for ln in lines))
        for bad in (dict(cwd=123), dict(platform=1), dict(top_scores=[float("nan")]), dict(top_scores=[True]),
                    dict(injected=[1]), dict(cli_status=""), dict(injected=["a"], drop_reason="below_threshold")):
            kw = {"cwd": "/p", "query": "q", "platform": None, "top_scores": [], "injected": [], "cli_status": "ok", **bad}
            self.assertFalse(recall_log.append_kb_recall(kb_dir, **kw), bad)
        self.assertFalse(recall_log.append_mem_recall(kb_dir, cwd="/p", query="q", top_scores=[], injected=[1], session_id="s", channel="claude", drop_reason="no_candidates"))
        self.assertFalse(recall_log.append_mem_recall(kb_dir, cwd="/p", query="q", top_scores=[float("inf")], injected=[], session_id="s", channel="claude"))

    def test_evo_audit_wrapped_idle_and_since_iso_epoch_split(self) -> None:
        sl_path = self.kb / "projections" / "sulde-statusline-v1.json"
        sl_path.parent.mkdir(parents=True, exist_ok=True)
        sl_path.write_text(json.dumps(_wrapped_idle_snapshot()), encoding="utf-8")
        db_path = self.kb / "hook-observer" / "observations.sqlite3"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.closing(sqlite3.connect(db_path)) as conn:
            conn.execute("CREATE TABLE observations (id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, row TEXT)")
            conn.executemany("INSERT INTO observations (at, row) VALUES (?, ?)", [
                ("2026-12-01T10:00:00+00:00", json.dumps({"schema": "bad", "at": "2026-12-01T10:00:00+00:00", "duration_ms": 600.0, "error_category": "timeout"})),
                ("2026-12-05T10:00:00+00:00", json.dumps({"schema": "hook-observer-v1", "at": "2026-12-05T10:00:00+00:00", "duration_ms": 18.0, "error_category": "normal"})),
            ])
            conn.commit()
        (self.kb / "recall-log.jsonl").write_bytes(
            (json.dumps({"ts": "2026-12-01T10:00:00+00:00", "cli_status": "timeout"}) + "\n" + json.dumps({"ts": "2026-12-05T10:00:00+00:00", "cli_status": "ok"}) + "\n").encode("utf-8"))
        rep = run_evo_audit(self.kb, window_days=7, now=FIXED_NOW, since_iso=WATERMARK)
        t3 = rep["sense_triggers"]["perf_or_contract_breach"]
        self.assertEqual((rep["epoch_watermark_iso"], t3["statusline_state"], t3["statusline_healthy"], t3["breaches"], t3["status"]),
                         (WATERMARK, "wrapped_idle", False, [], "healthy"))
        self.assertIn("scheduler_probe:windows_task_disabled", t3["statusline_idle_reasons"])
        self.assertTrue(rep["sources"]["statusline_projection"]["stale"])
        self.assertEqual((t3["epoch_breakdown"]["pre_watermark"]["cli_timeout_count"], t3["epoch_breakdown"]["pre_watermark"]["event_contract_violations"],
                          t3["epoch_breakdown"]["current_epoch"]["event_contract_violations"]), (1, 2, 0))
        self.assertIn("hook_latency_budget", t3["historical_pre_watermark_breaches"])
        for raw_sl in (json.dumps({"schema": "sulde-statusline-snapshot-v1", "healthy": False, "line": "degraded"}),
                       json.dumps(_wrapped_idle_snapshot(life={**_wrapped_idle_snapshot()["life"], "background_reasons": ["life_state_invalid"]})),
                       json.dumps(_wrapped_idle_snapshot(life={**_wrapped_idle_snapshot()["life"], "source_reasons": {"scheduler": ["scheduler_probe:windows_task_disabled", "scheduler_corrupt"]}})),
                       "{corrupt"):
            sl_path.write_text(raw_sl, encoding="utf-8")
            bad_t3 = run_evo_audit(self.kb, window_days=7, now=FIXED_NOW, since_iso=WATERMARK)["sense_triggers"]["perf_or_contract_breach"]
            self.assertEqual(bad_t3["statusline_state"], "unhealthy")
            self.assertIn("statusline_unhealthy", bad_t3["breaches"])
        for bad_since in ("not-a-date", "2026-12-08T00:00:00+00:00"):
            with self.assertRaises(ValueError):
                run_evo_audit(self.kb, window_days=7, now=FIXED_NOW, since_iso=bad_since)
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(evo_cli_main(["--data-dir", str(self.kb), "--json", "--now", FIXED_NOW, "--since-iso", bad_since]), 2)


if __name__ == "__main__":
    unittest.main()
