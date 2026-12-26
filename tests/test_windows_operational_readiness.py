"""Cross-platform Windows Task Scheduler and POSIX launchd readiness tests."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

from sulde.loader import load_module


ROOT = Path(__file__).resolve().parents[1]
OP = load_module(ROOT / "scripts" / "kb" / "operational_readiness.py", name="sulde_test_win_op_readiness")
STATUS = load_module(ROOT / "scripts" / "kb" / "sulde-status.py", name="sulde_test_win_op_status")

WIN_MANAGED = ["Sulde-Codex-Harvest", "Sulde-Daily-Distill", "Sulde-Memory-Embed"]
WIN_RETIRED = ["Sulde-Claude-Harvest", "Sulde-Claude-Distill", "Sulde-Status-Refresh"]
POSIX_MANAGED = ["com.sulde.status-notify", "com.sulde.auto-sediment"]
POSIX_RETIRED = ["com.sulde.retired-fixture"]


def _win_task(
    name: str,
    *,
    path: str = "\\",
    enabled: bool = True,
    state: str = "Ready",
    last_task_result: int | None = 0,
) -> dict[str, object]:
    return {
        "name": name,
        "path": path,
        "enabled": enabled,
        "state": state,
        "last_task_result": last_task_result,
    }


class WindowsOperationalReadinessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="sulde-win-readiness-")
        self.addCleanup(self.temporary.cleanup)
        base = Path(self.temporary.name)
        self.home = base / "kb"
        self.runtime_root = base / "runtime"
        self.home.mkdir()
        self.runtime_root.mkdir()
        (self.runtime_root / "runtime.txt").write_text("fixture\n", encoding="utf-8")
        advisory = self.runtime_root / "scripts" / "kb" / "guardian_advisory.py"
        advisory.parent.mkdir(parents=True)
        advisory.write_text("# fixture\n", encoding="utf-8")
        self.runtime_digest = OP.runtime_tree_digest(self.runtime_root)
        self.generation = f"fixture:{self.runtime_digest}"
        self._write_windows_seals(disabled_labels=WIN_MANAGED)
        env = mock.patch.dict(
            os.environ,
            {
                "SULDE_RUNTIME_ROOT": str(self.runtime_root),
                "SULDE_RUNTIME_GENERATION": self.generation,
                "SULDE_TEST_MODE": "1",
                "SULDE_KB_HOME": str(self.home),
            },
            clear=False,
        )
        env.start()
        self.addCleanup(env.stop)
        for key in ("SULDE_HOST_SESSION_ID", "CODEX_THREAD_ID", "CLAUDE_SESSION_ID", "ANTIGRAVITY_CONVERSATION_ID"):
            os.environ.pop(key, None)

    def _write_windows_seals(
        self,
        *,
        managed: list[str] | None = None,
        retired: list[str] | None = None,
        disabled_labels: list[str] | None = None,
    ) -> None:
        managed_list = list(WIN_MANAGED if managed is None else managed)
        retired_list = list(WIN_RETIRED if retired is None else retired)
        (self.home / "deployment-generation.json").write_text(
            json.dumps({
                "schema_version": 1,
                "status": "generation_verified",
                "provider": "codex",
                "runtime_root": str(self.runtime_root.resolve()),
                "runtime_tree_sha256": self.runtime_digest,
                "generation": self.generation,
                "managed_labels": managed_list,
                "retired_labels": retired_list,
            }),
            encoding="utf-8",
        )
        (self.home / "runtime-owner.json").write_text(
            json.dumps({
                "schema_version": 2,
                "status": "active",
                "provider": "codex",
                "scheduler": "windows-task-scheduler",
                "executable": sys.executable,
                "runtime_root": str(self.runtime_root.resolve()),
                "runtime_tree_sha256": self.runtime_digest,
                "generation": self.generation,
                "managed_labels": managed_list,
                "retired_labels": retired_list,
                "disabled_labels": list(disabled_labels or []),
            }),
            encoding="utf-8",
        )

    def _status_payload(self, readiness: dict[str, object]) -> dict[str, object]:
        return {
            "ok": readiness["status"] == "ready",
            "warn": readiness["status"] != "ready",
            "kb_home": str(self.home),
            "missing_sources": [],
            "kb_docs": 10,
            "kb_edges": 5,
            "mem_total": 100,
            "mem_today": 1,
            "mem_pending_embedding": 0,
            "harvest_age_seconds": 10,
            "distill_age_seconds": 10,
            "mem_last_capture_age_seconds": 10,
            "life_status": "ready",
            "life_evolution_status": "ready",
            "life_age_seconds": 10,
            "life_levels": {"L2": "ready", "L3": "ready", "L4": "ready"},
            "runtime_available": True,
            "launcher_contract_healthy": True,
            "kb_index_stale": False,
            "event_contract_violations": 0,
            "fleet_stalled": 0,
            "scheduler_health": readiness["scheduler_readiness"],
            "operational_readiness": readiness,
        }

    def test_windows_all_disabled_reports_honest_degraded_and_clean_statusline(self) -> None:
        tasks = [_win_task(name, enabled=False, state="Disabled", last_task_result=267011) for name in WIN_MANAGED]
        probe = OP.scheduler_process_projection(
            self.home, platform_name="win32", windows_tasks_output=json.dumps(tasks),
        )
        self.assertEqual(probe["authority"], "windows_task_scheduler_truth")
        self.assertEqual(probe["status"], "degraded")
        self.assertEqual(probe["probe_status"], "observed")
        self.assertEqual(probe["managed"], 3)
        self.assertEqual(probe["loaded"], 0)
        self.assertEqual(probe["disabled_labels"], sorted(WIN_MANAGED))
        self.assertEqual(probe["missing_labels"], [])
        self.assertEqual(probe["failed_labels"], {})
        self.assertEqual(probe["reasons"], ["windows_task_disabled"])
        self.assertFalse(any(r.startswith("launchd_") for r in probe["reasons"]))
        self.assertNotIn("managed_actor_inventory_missing", probe["reasons"])

        readiness = OP.project(self.home, provider="codex", scheduler_probe=probe)
        self.assertEqual(readiness["status"], "degraded")
        self.assertEqual(readiness["scheduler_readiness"]["status"], "degraded")
        self.assertFalse(readiness["scheduler_readiness"]["gates"]["scheduler_process_ready"])
        self.assertTrue(readiness["scheduler_readiness"]["gates"]["managed_actor_inventory_matches"])
        self.assertIn("scheduler_probe:windows_task_disabled", readiness["reasons"])

        status = self._status_payload(readiness)
        self.assertFalse(STATUS.statusline_healthy(status))
        rendered = STATUS.statusline(status)
        self.assertIn("后台视图·调度降级:windows_task_disabled", rendered)
        self.assertNotIn("scheduler_process_ready", rendered)

    def test_windows_partially_enabled_stays_honestly_degraded(self) -> None:
        tasks = [
            _win_task("Sulde-Codex-Harvest", enabled=True, state="Ready", last_task_result=0),
            _win_task("Sulde-Daily-Distill", enabled=False, state="Disabled", last_task_result=267011),
            _win_task("Sulde-Memory-Embed", enabled=False, state="Disabled", last_task_result=267010),
        ]
        probe = OP.scheduler_process_projection(self.home, platform_name="win32", windows_tasks=tasks)
        self.assertEqual(probe["status"], "degraded")
        self.assertEqual(probe["managed"], 3)
        self.assertEqual(probe["loaded"], 1)
        self.assertEqual(probe["disabled_labels"], ["Sulde-Daily-Distill", "Sulde-Memory-Embed"])
        self.assertEqual(probe["failed_labels"], {})

        readiness = OP.project(self.home, provider="codex", scheduler_probe=probe)
        self.assertEqual(readiness["status"], "degraded")
        self.assertFalse(readiness["scheduler_readiness"]["gates"]["scheduler_process_ready"])
        self.assertFalse(STATUS.statusline_healthy(self._status_payload(readiness)))

    def test_windows_missing_and_nested_tasks_report_missing_labels(self) -> None:
        tasks = [
            _win_task("Sulde-Codex-Harvest", enabled=True, state="Ready", last_task_result=0),
            _win_task("Sulde-Daily-Distill", enabled=True, state="Ready", last_task_result=0),
            _win_task("Sulde-Memory-Embed", path="\\nested\\", enabled=True, state="Ready", last_task_result=0),
        ]
        probe = OP.scheduler_process_projection(self.home, platform_name="win32", windows_tasks=tasks)
        self.assertEqual(probe["status"], "degraded")
        self.assertEqual(probe["missing_labels"], ["Sulde-Memory-Embed"])
        self.assertTrue(probe["missing_observed"])
        self.assertEqual(probe["loaded"], 2)
        self.assertIn("managed_actors_missing", probe["reasons"])

        readiness = OP.project(self.home, provider="codex", scheduler_probe=probe)
        rendered = STATUS.statusline(self._status_payload(readiness))
        self.assertIn("missing:Sulde-Memory-Embed", rendered)
        self.assertFalse(STATUS.statusline_healthy(self._status_payload(readiness)))

    def test_windows_all_enabled_ready_with_allowed_results_is_ready(self) -> None:
        self._write_windows_seals(disabled_labels=[])
        tasks = [
            _win_task("Sulde-Codex-Harvest", enabled=True, state="Ready", last_task_result=0),
            _win_task("Sulde-Daily-Distill", enabled=True, state="Ready", last_task_result=267008),
            _win_task("Sulde-Memory-Embed", enabled=True, state="Ready", last_task_result=267011),
        ]
        probe = OP.scheduler_process_projection(
            self.home, platform_name="win32", windows_tasks_output="\ufeff" + json.dumps(tasks),
        )
        self.assertEqual(probe["status"], "ready")
        self.assertEqual(probe["probe_status"], "observed")
        self.assertEqual(probe["authority"], "windows_task_scheduler_truth")
        self.assertEqual(probe["managed"], 3)
        self.assertEqual(probe["loaded"], 3)
        self.assertEqual(probe["disabled_labels"], [])
        self.assertEqual(probe["failed_labels"], {})
        self.assertEqual(probe["reasons"], [])

        readiness = OP.project(self.home, provider="codex", scheduler_probe=probe)
        self.assertEqual(readiness["status"], "ready")
        self.assertTrue(readiness["scheduler_readiness"]["gates"]["scheduler_process_ready"])
        self.assertTrue(STATUS.statusline_healthy(self._status_payload(readiness)))

    def test_windows_nonzero_exit_running_exemption_and_retired_loaded(self) -> None:
        self._write_windows_seals(disabled_labels=[])
        failed_tasks = [
            _win_task("Sulde-Codex-Harvest", enabled=True, state="Ready", last_task_result=1),
            _win_task("Sulde-Daily-Distill", enabled=True, state="Running", last_task_result=2),
            _win_task("Sulde-Memory-Embed", enabled=True, state="Queued", last_task_result=3),
        ]
        failed_probe = OP.scheduler_process_projection(
            self.home, platform_name="win32", windows_tasks=failed_tasks,
        )
        self.assertEqual(failed_probe["status"], "degraded")
        self.assertEqual(failed_probe["failed_labels"], {"Sulde-Codex-Harvest": "1"})
        self.assertEqual(failed_probe["reasons"], ["managed_actor_last_exit_nonzero"])
        rendered_failed = STATUS.statusline(
            self._status_payload(OP.project(self.home, provider="codex", scheduler_probe=failed_probe))
        )
        self.assertIn("failed:Sulde-Codex-Harvest", rendered_failed)

        retired_tasks = [
            *[_win_task(name, enabled=True, state="Ready", last_task_result=0) for name in WIN_MANAGED],
            _win_task("Sulde-Status-Refresh", enabled=False, state="Disabled", last_task_result=0),
        ]
        retired_probe = OP.scheduler_process_projection(
            self.home, platform_name="win32", windows_tasks=retired_tasks,
        )
        self.assertEqual(retired_probe["status"], "degraded")
        self.assertEqual(retired_probe["retired_loaded_labels"], ["Sulde-Status-Refresh"])
        self.assertIn("retired_actors_loaded", retired_probe["reasons"])

    def test_windows_runner_query_unavailable_non_windows_and_missing_owner_never_emit_launchd(self) -> None:
        calls: list[tuple[list[str], dict[str, object]]] = []

        def ok_runner(argv: list[str], **kwargs: object) -> object:
            calls.append((argv, kwargs))
            rows = [_win_task(name, enabled=True, state="Ready", last_task_result=0) for name in WIN_MANAGED]
            return types.SimpleNamespace(returncode=0, stdout=json.dumps(rows))

        via_runner = OP.scheduler_process_projection(self.home, platform_name="win32", runner=ok_runner)
        self.assertEqual(via_runner["status"], "ready")
        self.assertEqual(len(calls), 1)
        argv, kwargs = calls[0]
        self.assertTrue(argv[0].lower().endswith("powershell.exe"))
        self.assertEqual(argv[1:4], ["-NoProfile", "-NonInteractive", "-Command"])
        self.assertIn("Get-ScheduledTask", argv[4])
        self.assertIn("Get-ScheduledTaskInfo", argv[4])
        for forbidden in ("Enable-ScheduledTask", "Disable-ScheduledTask", "Register-ScheduledTask", "Unregister-ScheduledTask"):
            self.assertNotIn(forbidden, argv[4])
        self.assertEqual(kwargs.get("timeout"), 5)
        self.assertEqual(kwargs.get("creationflags"), getattr(subprocess, "CREATE_NO_WINDOW", 0))

        # Test-mode fail-closed without runner injection.
        uninjected = OP.scheduler_process_projection(self.home, platform_name="win32")
        self.assertEqual(uninjected["probe_status"], "unobserved")
        self.assertEqual(uninjected["authority"], "windows_task_scheduler_truth")
        self.assertIn("scheduler_probe_not_injected", uninjected["reasons"])
        self.assertFalse(any(r.startswith("launchd_") for r in uninjected["reasons"]))

        # Bad runner returncode / timeout / non-list JSON -> windows_scheduler_query_unavailable.
        for case_name, probe in (
            ("nonzero", OP.scheduler_process_projection(
                self.home, platform_name="win32",
                runner=lambda *a, **k: types.SimpleNamespace(returncode=1, stdout=""),
            )),
            ("timeout", OP.scheduler_process_projection(
                self.home, platform_name="win32",
                runner=mock.Mock(side_effect=subprocess.TimeoutExpired("powershell.exe", 5)),
            )),
            ("bad_json", OP.scheduler_process_projection(
                self.home, platform_name="win32", windows_tasks_output="not-json",
            )),
            ("bare_object", OP.scheduler_process_projection(
                self.home, platform_name="win32", windows_tasks_output="{}",
            )),
        ):
            with self.subTest(case=case_name):
                self.assertEqual(probe["status"], "degraded")
                self.assertEqual(probe["probe_status"], "unobserved")
                self.assertEqual(probe["authority"], "windows_task_scheduler_truth")
                self.assertIn("windows_scheduler_query_unavailable", probe["reasons"])
                self.assertFalse(any(r.startswith("launchd_") for r in probe["reasons"]))

        # Non-Windows platform with windows-task-scheduler owner.
        non_win = OP.scheduler_process_projection(self.home, platform_name="linux")
        self.assertEqual(non_win["probe_status"], "unobserved")
        self.assertEqual(non_win["authority"], "windows_task_scheduler_truth")
        self.assertIn("windows_scheduler_runtime_unavailable", non_win["reasons"])
        self.assertFalse(any(r.startswith("launchd_") for r in non_win["reasons"]))

        # Windows with missing runtime-owner.json -> windows_scheduler_not_configured, NEVER launchd_*.
        (self.home / "runtime-owner.json").unlink()
        missing_owner = OP.scheduler_process_projection(self.home, platform_name="win32")
        self.assertEqual(missing_owner["probe_status"], "unobserved")
        self.assertEqual(missing_owner["authority"], "windows_task_scheduler_truth")
        self.assertIn("windows_scheduler_not_configured", missing_owner["reasons"])
        self.assertFalse(any(r.startswith("launchd_") for r in missing_owner["reasons"]))

    def test_macos_launchd_path_remains_intact(self) -> None:
        owner = {
            "status": "active",
            "scheduler": "launchd",
            "executable": sys.executable,
            "managed_labels": POSIX_MANAGED,
            "retired_labels": POSIX_RETIRED,
        }
        ready = OP.scheduler_process_projection(
            owner,
            platform_name="darwin",
            launchctl_list_output="-\t0\tcom.sulde.status-notify\n-\t0\tcom.sulde.auto-sediment\n",
        )
        self.assertEqual(ready["status"], "ready")
        self.assertEqual(ready["authority"], "launchctl_list_process_truth")
        self.assertEqual(ready["loaded"], 2)

        linux = OP.scheduler_process_projection(owner, platform_name="linux")
        self.assertEqual(linux["status"], "degraded")
        self.assertEqual(linux["authority"], "launchctl_list_process_truth")
        self.assertIn("launchd_runtime_unavailable", linux["reasons"])


if __name__ == "__main__":
    unittest.main()
