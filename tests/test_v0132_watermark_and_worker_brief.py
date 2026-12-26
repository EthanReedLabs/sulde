"""v0.13.2 W3 S1 tests: controlled historical problem watermark & <=400-char S1 worker brief."""

from __future__ import annotations

from contextlib import closing, redirect_stdout
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import gc
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from sulde.advisory import worker_brief as wb
from sulde.loader import load_module

ROOT = Path(__file__).resolve().parents[1]
PWM = load_module(ROOT / "scripts/kb/problem_watermark.py", name="sulde_test_v0132_pwm")
LIFE_HEALTH = load_module(ROOT / "scripts/kb/life_health.py", name="sulde_test_v0132_life_health")
STATUS = load_module(ROOT / "scripts/kb/sulde-status.py", name="sulde_test_v0132_sulde_status")
LIFE_CLI = ROOT / "scripts/kb/life-health.py"
STATUS_CLI = ROOT / "scripts/kb/sulde-status.py"
ENTRY_CLI = ROOT / "scripts/kb/engineering_entry.py"

FORBIDDEN_VETO_KEYS = frozenset({
    "permissionDecision", "permissionDecisionReason", "updatedInput", "continue", "stopReason",
})


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _tree_state(root: Path) -> dict[str, tuple[object, ...]]:
    state: dict[str, tuple[object, ...]] = {}
    for path in [root, *sorted(root.rglob("*"))]:
        st = path.lstat()
        entry: tuple[object, ...] = (st.st_mode, st.st_ino, st.st_mtime_ns)
        if path.is_symlink():
            entry += (os.readlink(path),)
        elif path.is_file():
            entry += (_sha256(path),)
        state[str(path.relative_to(root))] = entry
    return state


def _clean_env(base: Path, home: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SULDE_", "CLAUDE_", "CODEX_"))}
    env.update(
        HOME=str(base / "userhome"),
        USERPROFILE=str(base / "userhome"),
        SULDE_HOME=str(base / "runtime"),
        SULDE_RUNTIME_ROOT=str(base / "runtime"),
        SULDE_KB_HOME=str(home),
        SULDE_TEST_MODE="1",
        SULDE_NOTIFY="off",
        PYTHONDONTWRITEBYTECODE="1",
    )
    env.pop("PYTHONPATH", None)
    return env


def _seed_healthy_home_with_202_problems(home: Path, now: datetime) -> dict[str, object]:
    """Build an isolated healthy home plus 202 historical open problems and 2 verified closed repairs."""
    home.mkdir(parents=True, exist_ok=True)
    digest = "b" * 64
    generation = f"v0132-test:{digest}"
    fp = STATUS.current_fingerprint(ROOT) or "f" * 64

    with closing(sqlite3.connect(home / "kb.db")) as conn, conn:
        conn.executescript(
            "CREATE TABLE chunks (doc_id TEXT); INSERT INTO chunks VALUES ('doc-1');"
            "CREATE TABLE edges (id INTEGER); INSERT INTO edges VALUES (1);"
            "CREATE TABLE meta (key TEXT, value TEXT);"
        )
        conn.execute("INSERT INTO meta VALUES ('corpus_fingerprint', ?)", (fp,))

    with closing(sqlite3.connect(home / "memory.db")) as conn, conn:
        conn.executescript(
            "CREATE TABLE mem_entries (id INTEGER PRIMARY KEY, ts TEXT, session_id TEXT, source_host TEXT, embedded INTEGER);"
            "CREATE INDEX mem_entries_pending ON mem_entries (embedded);"
        )
        conn.execute(
            "INSERT INTO mem_entries VALUES (1, ?, 'agy:v0132', 'agy', 1)",
            ((now - timedelta(minutes=5)).isoformat(),),
        )

    (home / "codex-harvest-state.json").write_text('{"ok": true}\n', encoding="utf-8")
    (home / "distill-state.json").write_text(
        json.dumps({"ts": (now - timedelta(minutes=10)).isoformat(), "last_id": 1}) + "\n", encoding="utf-8",
    )
    (home / "recall-log.jsonl").write_text("", encoding="utf-8")
    (home / "notify-log.jsonl").write_text(
        json.dumps({"ts": (now - timedelta(minutes=20)).isoformat(), "message": "ok", "cwd": str(home)}) + "\n",
        encoding="utf-8",
    )
    owner = {
        "status": "active", "provider": "codex", "scheduler": "launchd",
        "executable": sys.executable, "runtime_root": str(ROOT),
        "generation": generation, "runtime_tree_sha256": digest,
        "managed_labels": ["com.sulde.life-cycle"], "retired_labels": [],
    }
    (home / "runtime-owner.json").write_text(json.dumps(owner), encoding="utf-8")
    dep = home / "deployment-generation.json"
    dep.write_text(json.dumps({
        **owner, "schema": "sulde-installed-deployment-generation-v1",
        "schema_version": 1, "status": "generation_verified",
    }), encoding="utf-8")
    if os.name != "nt":
        dep.chmod(0o600)

    (home / "life").mkdir(parents=True, exist_ok=True)
    life_state = {
        "schema": "sulde-life-cycle-v2", "status": "ready",
        "generated_at": (now - timedelta(minutes=15)).isoformat(),
        "levels": {lvl: {"status": "ready"} for lvl in ("L2", "L3", "L4")},
        "evolution": {"status": "ready", "active": 0, "recommendations": 0},
        "closed_loop": {
            "dimensions": {d: True for d in ("sense", "persist", "decide", "act", "verify")},
            "readback": {r: True for r in ("l2", "l3", "l4", "evolution")},
        },
        "operational_readiness": {
            "readiness_scope": "scheduler", "status": "ready",
            "scheduler_readiness": {"status": "ready"},
            "artifact_generation_readiness": {"generation": generation},
        },
    }
    (home / "life/state.json").write_text(json.dumps(life_state), encoding="utf-8")

    # Seed observations.jsonl (must NEVER be mutated by watermark advance)
    obs_path = home / "life/problems/observations.jsonl"
    obs_path.parent.mkdir(parents=True, exist_ok=True)
    obs_path.write_text(
        json.dumps({"id": "obs-1", "at": (now - timedelta(hours=4)).isoformat(), "kind": "fixture"}) + "\n",
        encoding="utf-8",
    )

    # Seed 202 historical open problems + 2 verified closed problems
    with closing(LIFE_HEALTH.connect(home)) as conn, conn:
        for idx in range(202):
            pid = f"hist-open-{idx:03d}"
            ts = (now - timedelta(hours=3, seconds=202 - idx)).isoformat()
            row = {
                "id": pid, "status": "open", "error_category": "heartbeat_generation_degraded",
                "occurrences": 2, "first_seen": (now - timedelta(hours=5)).isoformat(),
                "last_seen": ts, "evidence_status": "observed",
                "repair_commit": None, "verification": None,
            }
            conn.execute("INSERT OR REPLACE INTO problems VALUES (?, ?)", (pid, json.dumps(row, sort_keys=True)))
        for idx in range(2):
            pid = f"hist-closed-{idx:02d}"
            ts = (now - timedelta(hours=6, seconds=idx)).isoformat()
            commit = f"{idx + 1}" * 40
            receipt = {
                "status": "passed", "sourceVersion": commit, "observed_at": ts,
                "generatorVersion": "sulde-life-problems-v1", "exit_code": 0,
                "verifier_argv_sha256": "a" * 64, "observation": {"before": "observed", "after": "observed"},
            }
            row = {
                "id": pid, "status": "closed", "error_category": "nonzero_exit",
                "occurrences": 1, "first_seen": ts, "last_seen": ts,
                "evidence_status": "verified", "repair_commit": commit, "verification": receipt,
            }
            conn.execute("INSERT OR REPLACE INTO problems VALUES (?, ?)", (pid, json.dumps(row, sort_keys=True)))

    ready_operational = {
        "schema": "sulde-operational-readiness-v1", "status": "ready",
        "readiness_scope": "scheduler", "reasons": [], "gates": {},
        "scheduler_readiness": {"status": "ready", "reasons": []},
        "artifact_generation_readiness": {"status": "ready", "generation": generation},
        "recovery_readiness": {"last_recovery_verified": True},
        "host_readiness": {"schema": "sulde-host-capability-contract-v1", "provider": "codex", "status": "ready"},
    }
    return {
        "generation": generation,
        "observations_path": obs_path,
        "ledger_path": home / "life/problems/ledger.sqlite3",
        "ready_operational": ready_operational,
    }


class WatermarkUnitAndEdgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-v0132-wm-unit-")
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name).resolve() / "kb"
        self.home.mkdir()

    def test_parse_utc_strict_and_cross_format_comparison(self) -> None:
        t_z = PWM.parse_utc("2026-12-03T07:00:00Z")
        t_off = PWM.parse_utc("2026-12-03T07:00:00+00:00")
        t_plus8 = PWM.parse_utc("2026-12-03T15:00:00+08:00")
        t_micro = PWM.parse_utc("2026-12-03T07:00:00.000001Z")
        self.assertIsNotNone(t_z)
        self.assertEqual(t_z, t_off)
        self.assertEqual(t_z, t_plus8)
        self.assertLess(t_z, t_micro)
        for bad in ("", "2026-12-03", "2026-12-03T07:00:00", " 2026-12-03T07:00:00Z ", None, 123, "not-a-ts"):
            with self.subTest(bad=bad):
                self.assertIsNone(PWM.parse_utc(bad))

    def test_partition_problems_non_mutating_recurrence_closed_and_unparseable(self) -> None:
        wm_state = {
            "status": "active",
            "watermark_dt": PWM.parse_utc("2026-12-03T07:00:00+00:00"),
            "watermark": {
                "schema": PWM.SCHEMA,
                "watermark_at": "2026-12-03T07:00:00+00:00",
                "recorded_at": "2026-12-03T07:00:00+00:00",
                "reason": "baseline",
                "execution_authority": False,
                "archived_last_seen": {
                    "p-archived": "2026-12-03T06:00:00Z",
                    "p-recurred-before-wm": "2026-12-03T05:00:00Z",
                    "p-recurred-after-wm": "2026-12-03T06:30:00Z",
                    "p-bad-ts": "2026-12-03T06:00:00Z",
                },
            },
        }
        rows = [
            {"id": "p-archived", "status": "open", "last_seen": "2026-12-03T06:00:00+00:00"},
            {"id": "p-recurred-before-wm", "status": "open", "last_seen": "2026-12-03T05:30:00Z"},
            {"id": "p-recurred-after-wm", "status": "open", "last_seen": "2026-12-03T07:00:01Z"},
            {"id": "p-new-unlisted", "status": "open", "last_seen": "2026-12-03T04:00:00Z"},
            {"id": "p-bad-ts", "status": "open", "last_seen": "2026-12-03T05:00:00"},
            {"id": "p-closed", "status": "closed", "last_seen": "2026-12-03T01:00:00Z"},
        ]
        snapshot = deepcopy(rows)
        part = PWM.partition_problems(rows, wm_state)
        self.assertEqual(rows, snapshot)
        self.assertTrue(part["watermark_active"])
        self.assertEqual(part["watermark_status"], "active")
        self.assertEqual([r["id"] for r in part["archived_rows"]], ["p-archived"])
        self.assertEqual(
            [r["id"] for r in part["active_rows"]],
            ["p-recurred-before-wm", "p-recurred-after-wm", "p-new-unlisted", "p-bad-ts", "p-closed"],
        )
        self.assertEqual(part["active_open_count"], 4)
        self.assertEqual(part["archived_historical_count"], 1)
        self.assertIsNotNone(part["watermark_summary"])
        self.assertNotIn("archived_last_seen", part["watermark_summary"])

        # Inactive watermark keeps all open rows active.
        inactive = PWM.partition_problems(rows, {"status": "invalid", "watermark": None})
        self.assertFalse(inactive["watermark_active"])
        self.assertEqual(inactive["watermark_status"], "invalid")
        self.assertEqual(inactive["active_open_count"], 5)
        self.assertEqual(inactive["archived_historical_count"], 0)

    def test_read_watermark_fail_closed_and_status_fields(self) -> None:
        self.assertEqual(PWM.read_watermark(self.home)["status"], "none")
        self.assertFalse((self.home / "life").exists())

        wm_path = PWM.watermark_path(self.home)
        wm_path.parent.mkdir(parents=True, exist_ok=True)
        bad_payloads = [
            "{broken-json",
            json.dumps([]),
            json.dumps({"schema": "wrong", "watermark_at": "2026-12-03T07:00:00Z", "archived_last_seen": {}, "execution_authority": False}),
            json.dumps({"schema": PWM.SCHEMA, "watermark_at": "2026-12-03T07:00:00", "archived_last_seen": {}, "execution_authority": False}),
            json.dumps({"schema": PWM.SCHEMA, "watermark_at": "2026-12-03T07:00:00Z", "archived_last_seen": {}, "execution_authority": True}),
            json.dumps({"schema": PWM.SCHEMA, "watermark_at": "2026-12-03T07:00:00Z", "archived_last_seen": {"a": "naive"}, "execution_authority": False}),
            json.dumps({"schema": PWM.SCHEMA, "watermark_at": "2026-12-03T07:00:00Z", "archived_last_seen": {}, "archived_historical_count": 3, "execution_authority": False}),
            " " * (PWM.MAX_WATERMARK_BYTES + 16),
        ]
        for raw in bad_payloads:
            wm_path.write_text(raw, encoding="utf-8")
            self.assertEqual(PWM.read_watermark(self.home)["status"], "invalid")

        # Symlink / reparse point fail-closed (both real symlink if OS permits and guard mock).
        with mock.patch.object(PWM._path_guard, "has_symlink_ancestor", return_value=True):
            self.assertEqual(PWM.read_watermark(self.home)["status"], "unsafe_path")
            with self.assertRaises(OSError):
                PWM.advance_watermark(self.home)
        target = self.home / "outside.json"
        target.write_text("{}", encoding="utf-8")
        wm_path.unlink()
        try:
            wm_path.symlink_to(target)
        except OSError:
            pass
        else:
            self.assertEqual(PWM.read_watermark(self.home)["status"], "unsafe_path")
            with self.assertRaises(OSError):
                PWM.advance_watermark(self.home)

        # Invalid arguments to advance_watermark fail closed.
        with self.assertRaises(ValueError):
            PWM.advance_watermark(self.home, at="2026-12-03T07:00:00")
        with self.assertRaises(ValueError):
            PWM.advance_watermark(self.home, reason="bad\nreason")

        # status_fields safe defaults and abnormal flags.
        self.assertEqual(
            PWM.status_fields({}),
            {"archived_historical_count": 0, "active_unsettled_count": 0, "problem_watermark_abnormal": False},
        )
        self.assertTrue(PWM.status_fields({"problems": {"active_open_count": 0, "archived_historical_count": 0, "watermark_status": "invalid"}})["problem_watermark_abnormal"])
        self.assertTrue(PWM.status_fields({"problems": {"active_open_count": 0, "archived_historical_count": 0, "watermark_status": "unsafe_path"}})["problem_watermark_abnormal"])


class WatermarkFullLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-v0132-wm-e2e-")
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(gc.collect)
        self.base = Path(self.tmp.name).resolve()
        self.home = self.base / "kb"
        self.now = datetime.now(timezone.utc)
        self.fixture = _seed_healthy_home_with_202_problems(self.home, self.now)
        self.env = _clean_env(self.base, self.home)

    def _run_status_inproc(self, *extra_args: str) -> tuple[int, dict[str, object], bytes]:
        argv = ["sulde-status.py", "--json", "--read-only", "--home", str(self.home), *extra_args]
        buf = io.StringIO()
        with (
            mock.patch.dict(os.environ, self.env, clear=True),
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(STATUS, "operational_readiness_projection", return_value=self.fixture["ready_operational"]),
            mock.patch.object(STATUS, "verify_launcher_installation", return_value={"healthy": True, "spec_version": 14, "issues": []}),
            mock.patch.object(STATUS, "read_fleet_summary", return_value={"fleet_running": 0, "fleet_stalled": 0, "worktree_conflicts": 0}),
            redirect_stdout(buf),
        ):
            rc = STATUS.main()
        raw = buf.getvalue().encode("utf-8")
        return rc, json.loads(raw.decode("utf-8")), raw

    def test_202_historical_open_problems_lifecycle_rc1_to_rc0_to_rc1_and_corrupt_fail_closed(self) -> None:
        obs_path: Path = self.fixture["observations_path"]
        ledger_path: Path = self.fixture["ledger_path"]
        obs_sha_before = _sha256(obs_path)
        ledger_sha_before = _sha256(ledger_path)

        # 1. Before watermark: rc=1, active_unsettled_count=202, archived_historical_count=0.
        rc_before, payload_before, _ = self._run_status_inproc()
        self.assertEqual(rc_before, 1)
        self.assertFalse(payload_before["ok"])
        self.assertEqual(payload_before["active_unsettled_count"], 202)
        self.assertEqual(payload_before["archived_historical_count"], 0)
        self.assertEqual(payload_before["health_domains"]["problems"]["watermark_status"], "none")

        # 2. Advance watermark via real life-health.py CLI subprocess.
        wm_at = (self.now - timedelta(minutes=1)).isoformat()
        adv = subprocess.run(
            [sys.executable, "-B", str(LIFE_CLI), "--home", str(self.home), "--advance-watermark", "--watermark-at", wm_at],
            env=self.env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
        )
        self.assertEqual(adv.returncode, 0, adv.stderr + adv.stdout)
        adv_json = json.loads(adv.stdout)
        self.assertEqual(adv_json["status"], "active")
        self.assertEqual(adv_json["archived_historical_count"], 202)
        self.assertIs(adv_json["execution_authority"], False)
        self.assertEqual(_sha256(obs_path), obs_sha_before)
        self.assertEqual(_sha256(ledger_path), ledger_sha_before)

        # 3. Post-watermark steady state: rc=0, ok=True, compact < 32 KiB, 0 disk writes, closed verified repairs preserved.
        tree_before = _tree_state(self.home)
        rc_after, compact_payload, compact_raw = self._run_status_inproc()
        self.assertEqual(rc_after, 0, compact_payload)
        self.assertTrue(compact_payload["ok"])
        self.assertFalse(compact_payload["warn"])
        self.assertEqual(compact_payload["archived_historical_count"], 202)
        self.assertEqual(compact_payload["active_unsettled_count"], 0)
        self.assertLess(len(compact_raw), 32_768)
        self.assertNotIn(b"archived_last_seen", compact_raw)
        prob_dom = compact_payload["health_domains"]["problems"]
        self.assertEqual(prob_dom["status"], "observed")
        self.assertEqual(prob_dom["watermark_status"], "active")
        self.assertEqual(prob_dom["assessment"]["archived_historical_count"], 202)
        self.assertEqual(len(prob_dom["assessment"]["verified_repairs"]), 2)
        self.assertEqual(_tree_state(self.home), tree_before)

        # 4. --verbose keeps identical top-level keys & rc=0; --include-historical restores all 202 historical open rows with 0 writes.
        rc_verbose, verbose_payload, _ = self._run_status_inproc("--verbose")
        self.assertEqual(rc_verbose, 0)
        self.assertEqual(set(compact_payload.keys()), set(verbose_payload.keys()))
        self.assertEqual(verbose_payload["archived_historical_count"], 202)
        self.assertEqual(verbose_payload["active_unsettled_count"], 0)

        rc_hist, hist_payload, _ = self._run_status_inproc("--include-historical")
        self.assertEqual(rc_hist, 0)
        self.assertTrue(hist_payload["ok"])
        self.assertEqual(hist_payload["archived_historical_count"], 202)
        self.assertEqual(hist_payload["active_unsettled_count"], 0)
        self.assertEqual(len(hist_payload["health_domains"]["problems"]["problems"]), 204)
        self.assertGreater(len(hist_payload["health_domains"]["problems"]["assessment"]["historical_unsettled"]), 0)
        self.assertEqual(_tree_state(self.home), tree_before)

        # Also verify real subprocess CLI for sulde-status.py & life-health.py --status --include-historical.
        cli_compact = subprocess.run(
            [sys.executable, "-B", str(STATUS_CLI), "--json", "--read-only", "--home", str(self.home)],
            env=self.env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
        )
        cli_compact_data = json.loads(cli_compact.stdout)
        self.assertEqual(cli_compact_data["archived_historical_count"], 202)
        self.assertEqual(cli_compact_data["active_unsettled_count"], 0)
        self.assertLess(len(cli_compact.stdout.encode("utf-8")), 32_768)
        self.assertEqual(_tree_state(self.home), tree_before)

        cli_life_hist = subprocess.run(
            [sys.executable, "-B", str(LIFE_CLI), "--home", str(self.home), "--status", "--include-historical"],
            env=self.env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
        )
        self.assertEqual(cli_life_hist.returncode, 0, cli_life_hist.stderr)
        life_hist_data = json.loads(cli_life_hist.stdout)
        self.assertEqual(len(life_hist_data["problems"]), 204)
        self.assertEqual(life_hist_data["archived_historical_count"], 202)
        self.assertEqual(life_hist_data["active_open_count"], 0)
        self.assertEqual(_tree_state(self.home), tree_before)

        # 5. Inject 1 post-watermark new open problem -> immediately flips to rc=1 (active_unsettled_count=1).
        post_ts = (self.now + timedelta(seconds=10)).isoformat()
        with closing(sqlite3.connect(ledger_path)) as conn, conn:
            new_row = {
                "id": "post-wm-new-001", "status": "open", "error_category": "nonzero_exit",
                "occurrences": 1, "first_seen": post_ts, "last_seen": post_ts,
                "evidence_status": "observed", "repair_commit": None, "verification": None,
            }
            conn.execute("INSERT INTO problems VALUES (?, ?)", (new_row["id"], json.dumps(new_row, sort_keys=True)))
        rc_new, new_payload, _ = self._run_status_inproc()
        self.assertEqual(rc_new, 1)
        self.assertFalse(new_payload["ok"])
        self.assertEqual(new_payload["active_unsettled_count"], 1)
        self.assertEqual(new_payload["archived_historical_count"], 202)

        # 6. Recurrence on an already-archived problem ID -> immediately flips to rc=1 (active=1, archived=201).
        with closing(sqlite3.connect(ledger_path)) as conn, conn:
            conn.execute("DELETE FROM problems WHERE id = ?", ("post-wm-new-001",))
            rec = json.loads(conn.execute("SELECT row FROM problems WHERE id = 'hist-open-000'").fetchone()[0])
            rec["last_seen"] = (self.now + timedelta(seconds=20)).isoformat()
            rec["occurrences"] = 3
            conn.execute("UPDATE problems SET row = ? WHERE id = 'hist-open-000'", (json.dumps(rec, sort_keys=True),))
        rc_rec, rec_payload, _ = self._run_status_inproc()
        self.assertEqual(rc_rec, 1)
        self.assertEqual(rec_payload["active_unsettled_count"], 1)
        self.assertEqual(rec_payload["archived_historical_count"], 201)

        # 7. Corrupt / unsafe watermark fails closed (rc=1) even when ledger has 0 open problems.
        with closing(sqlite3.connect(ledger_path)) as conn, conn:
            conn.execute("DELETE FROM problems")
        PWM.watermark_path(self.home).write_text("{corrupt", encoding="utf-8")
        rc_corrupt, corrupt_payload, _ = self._run_status_inproc()
        self.assertEqual(rc_corrupt, 1)
        self.assertEqual(corrupt_payload["health_domains"]["problems"]["watermark_status"], "invalid")

        with mock.patch.object(PWM._path_guard, "has_symlink_ancestor", return_value=True):
            rc_sym, sym_payload, _ = self._run_status_inproc()
        self.assertEqual(rc_sym, 1)
        self.assertEqual(sym_payload["health_domains"]["problems"]["watermark_status"], "unsafe_path")


class WorkerBriefTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-v0132-brief-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.project = self.base / "repo"
        self.project.mkdir()
        (self.project / ".sulde").mkdir()
        (self.project / ".sulde/lessons.md").write_text(
            "# Project Lessons\n\n"
            "## SQLite & Python Hygiene [python, sqlite]\n"
            "- [sqlite, watermark] 禁止改写观测日志与台账，所有只读查询须用 ?mode=ro 与 PRAGMA query_only=ON。\n"
            "- [python, hooks] 解析时间戳必须用时区感知 UTC datetime，禁止原始字符串比较 Z 与 +00:00。(tags: contract_drift)\n"
            "- 所有单测运行均需传 -B 防止污染工作树字节码。\n"
            "- [react, ui] 禁止在测试中修改业务 DOM 伪造截图通过。\n"
            "```python\n"
            "- [sqlite] fenced code line must never be parsed as a rule\n"
            "```\n",
            encoding="utf-8",
        )
        self.env = _clean_env(self.base, self.base / "kb")

    def test_direct_api_matching_circled_classes_bounds_and_sub_50ms_latency(self) -> None:
        params = {
            "paths": ["scripts/kb/problem_watermark.py", "hooks/lib/kb_recall.py"],
            "stack": ["python", "sqlite"],
            "problem_classes": ["③", "④", "point_defect"],
        }
        samples_ms: list[float] = []
        result = None
        for _ in range(20):
            start = time.perf_counter()
            result = wb.build_worker_brief(self.project, params)
            samples_ms.append((time.perf_counter() - start) * 1000.0)
        assert result is not None
        p95_ms = sorted(samples_ms)[18]
        self.assertLess(p95_ms, 50.0, f"worker brief p95 too slow: {p95_ms:.2f}ms")
        self.assertEqual(result["schema"], wb.SCHEMA)
        self.assertIs(result["business_authority"], False)
        self.assertEqual(result["execution_authority"], "none_advisory_v1")
        self.assertEqual(result["model_coupling"], "none_external_only")
        self.assertEqual(result["model_selection_owner"], "external_host_or_orchestrator")
        self.assertEqual(result["coverage"], "complete")
        self.assertEqual([c["index"] for c in result["problem_classes"]], [1, 3, 4])
        self.assertEqual(result["required_layers"], ["V1", "V2", "V3", "V4"])
        self.assertEqual(result["s2_deferred_layers"], ["V3", "V4"])
        self.assertGreaterEqual(len(result["matched_rules"]), 2)
        joined_rules = "\n".join(item["rule"] for item in result["matched_rules"])
        self.assertIn("?mode=ro", joined_rules)
        self.assertNotIn("fenced code line", joined_rules)
        self.assertNotIn("业务 DOM", joined_rules)
        snippet = result["snippet"]
        self.assertEqual(len(snippet), result["snippet_chars"])
        self.assertLessEqual(len(snippet), 400)
        self.assertIn("S1", snippet)
        self.assertIn("V1+V2", snippet)
        self.assertIn("S2:V3+V4", snippet)
        self.assertIn("禁止双边假Mock充V3", snippet)
        self.assertFalse(set(result.keys()) & FORBIDDEN_VETO_KEYS)

        # Tightest max_chars=120 with all 7 circled classes still preserves S1 V1+V2 & anti-mock footer.
        tight = wb.build_worker_brief(
            self.project,
            {"paths": ["scripts/kb/problem_watermark.py"], "problem_classes": ["①", "②", "③", "④", "⑤", "⑥", "⑦"], "max_chars": 120},
        )
        self.assertLessEqual(len(tight["snippet"]), 120)
        self.assertIn("V1+V2", tight["snippet"])
        self.assertIn("禁止双边假Mock充V3", tight["snippet"])

    def test_missing_lessons_degrades_cleanly_and_security_validation_fails_closed(self) -> None:
        empty_repo = self.base / "empty_repo"
        empty_repo.mkdir()
        degraded = wb.build_worker_brief(empty_repo, {"paths": ["app.py"], "problem_classes": ["③"]})
        self.assertEqual(degraded["lessons_source"]["availability"], "missing")
        self.assertEqual(degraded["coverage"], "partial")
        self.assertEqual(degraded["matched_rules"], [])
        self.assertLessEqual(len(degraded["snippet"]), 400)
        self.assertIn("V1+V2", degraded["snippet"])
        self.assertIn("禁止双边假Mock充V3", degraded["snippet"])

        for bad in (
            {"model": "forbidden"},
            {"auditor_model": "forbidden"},
            {"problem_classes": [True]},
            {"problem_classes": [9]},
            {"max_chars": True},
            {"max_chars": 80},
            {"max_chars": 401},
            {"lessons_path": "../escape.md"},
            {"lessons_path": "/etc/passwd"},
            {"lessons_path": ".git/config"},
            {"paths": ["../escape.py"]},
            {"unexpected": 1},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                wb.build_worker_brief(self.project, bad)

        # Oversized lessons file rejected.
        big = self.project / ".sulde/big.md"
        big.write_bytes(b"- rule\n" * (wb.MAX_LESSONS_BYTES // 6 + 10))
        with self.assertRaises(ValueError):
            wb.build_worker_brief(self.project, {"lessons_path": ".sulde/big.md"})

        # Symlink lessons_path rejected fail-closed.
        with mock.patch.object(wb._path_guard, "has_symlink_ancestor", return_value=True):
            with self.assertRaises(ValueError):
                wb.build_worker_brief(self.project, {"lessons_path": ".sulde/lessons.md"})
        outside = self.base / "outside_secret.md"
        outside.write_text("- secret\n", encoding="utf-8")
        sym = self.project / ".sulde/sym.md"
        try:
            sym.symlink_to(outside)
        except OSError:
            pass
        else:
            with self.assertRaises(ValueError):
                wb.build_worker_brief(self.project, {"lessons_path": ".sulde/sym.md"})

    def test_engineering_entry_python_S_standalone_and_module_cli(self) -> None:
        req = json.dumps({
            "paths": ["scripts/kb/problem_watermark.py"],
            "stack": "python,sqlite",
            "problem_classes": ["③", "⑥"],
        })
        proc = subprocess.run(
            [sys.executable, "-S", "-B", str(ENTRY_CLI), "query", "worker-brief", "--root", str(self.project), "--input-json", req],
            env=self.env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        view = json.loads(proc.stdout)
        self.assertEqual(view["schema"], "sulde-engineering-view-v1")
        self.assertEqual(view["coverage"], "complete")
        payload = view["payload"]
        self.assertEqual(payload["schema"], wb.SCHEMA)
        self.assertIs(payload["business_authority"], False)
        self.assertLessEqual(payload["snippet_chars"], 400)
        self.assertEqual(payload["snippet_chars"], len(payload["snippet"]))
        self.assertIn("V1+V2", payload["snippet"])
        self.assertIn("禁止双边假Mock", payload["snippet"])
        self.assertIn("?mode=ro", payload["snippet"])

        # Reject forbidden model key & traversal lessons_path fail-closed with rc=2 under python -S.
        for bad_req in ({"auditor_model": "x"}, {"lessons_path": "../secret.md"}):
            bad_proc = subprocess.run(
                [sys.executable, "-S", "-B", str(ENTRY_CLI), "query", "worker-brief", "--root", str(self.project), "--input-json", json.dumps(bad_req)],
                env=self.env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
            )
            self.assertEqual(bad_proc.returncode, 2)
            self.assertEqual(json.loads(bad_proc.stdout)["status"], "unavailable")

        # Direct thin module CLI works.
        mod_env = {**self.env, "PYTHONPATH": str(ROOT)}
        mod_proc = subprocess.run(
            [sys.executable, "-B", "-m", "sulde.advisory.worker_brief", "--root", str(self.project), "--input-json", req],
            env=mod_env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15,
        )
        self.assertEqual(mod_proc.returncode, 0, mod_proc.stderr + mod_proc.stdout)
        mod_data = json.loads(mod_proc.stdout)
        self.assertEqual(mod_data["schema"], wb.SCHEMA)
        self.assertLessEqual(mod_data["snippet_chars"], 400)


if __name__ == "__main__":
    unittest.main()
