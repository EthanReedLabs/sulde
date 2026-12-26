"""Tests for advisory-v1 operational readiness across artifact, scheduler, and interactive domains."""

from __future__ import annotations

import contextlib
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "kb"))

STATUS_SPEC = importlib.util.spec_from_file_location(
    "sulde_status_readiness_test",
    ROOT / "scripts" / "kb" / "sulde-status.py",
)
assert STATUS_SPEC is not None and STATUS_SPEC.loader is not None
STATUS = importlib.util.module_from_spec(STATUS_SPEC)
STATUS_SPEC.loader.exec_module(STATUS)

LIFE_SPEC = importlib.util.spec_from_file_location(
    "sulde_life_cycle_readiness_test",
    ROOT / "scripts" / "kb" / "life-cycle.py",
)
assert LIFE_SPEC is not None and LIFE_SPEC.loader is not None
LIFE = importlib.util.module_from_spec(LIFE_SPEC)
LIFE_SPEC.loader.exec_module(LIFE)

from host_capabilities import (  # noqa: E402
    issue_host_provenance,
    provision_provenance_key,
    record_observation,
    workspace_identifier,
)
from operational_readiness import (  # noqa: E402
    project,
    runtime_tree_digest,
    scheduler_process_projection,
)


class OperationalReadinessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.home = Path(self.temporary.name) / "kb"
        self.workspace = Path(self.temporary.name) / "project"
        self.runtime_root = Path(self.temporary.name) / "runtime"
        self.runtime_root.mkdir()
        (self.runtime_root / "runtime.txt").write_text("fixture\n", encoding="utf-8")
        advisory_module = self.runtime_root / "scripts/kb/guardian_advisory.py"
        advisory_module.parent.mkdir(parents=True)
        advisory_module.write_text("# advisory module fixture\n", encoding="utf-8")
        self.loaded_module_generation = hashlib.sha256(
            advisory_module.read_bytes()
        ).hexdigest()
        self.runtime_digest = runtime_tree_digest(self.runtime_root)
        self.generation = f"fixture:{self.runtime_digest}"
        labels = [f"com.sulde.fixture-{index:02d}" for index in range(1, 16)]
        self.labels = labels
        self.retired_labels = ["com.sulde.retired-fixture"]
        self.ready_scheduler_probe = {
            "status": "ready",
            "reasons": [],
            "managed": len(labels),
            "loaded": len(labels),
            "missing_labels": [],
            "failed_labels": {},
            "retired_loaded_labels": [],
            "probe_status": "observed",
            "inventory_sha256": hashlib.sha256(
                (
                    "managed\0"
                    + "\0".join(sorted(labels))
                    + "\nretired\0"
                    + "\0".join(sorted(self.retired_labels))
                ).encode("utf-8")
            ).hexdigest(),
        }
        self.home.mkdir()
        (self.home / "deployment-generation.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "status": "installed_live_unverified",
                    "provider": "codex",
                    "runtime_root": str(self.runtime_root.resolve()),
                    "runtime_tree_sha256": self.runtime_digest,
                    "generation": self.generation,
                    "managed_labels": labels,
                    "retired_labels": self.retired_labels,
                }
            ),
            encoding="utf-8",
        )
        (self.home / "runtime-owner.json").write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "status": "active",
                    "provider": "codex",
                    "scheduler": "launchd",
                    "executable": sys.executable,
                    "runtime_root": str(self.runtime_root.resolve()),
                    "runtime_tree_sha256": self.runtime_digest,
                    "generation": self.generation,
                    "managed_labels": labels,
                    "retired_labels": self.retired_labels,
                }
            ),
            encoding="utf-8",
        )
        self.environment = mock.patch.dict(
            os.environ,
            {
                "SULDE_RUNTIME_ROOT": str(self.runtime_root),
                "SULDE_RUNTIME_GENERATION": self.generation,
                "SULDE_TEST_MODE": "1",
                "SULDE_KB_HOME": str(self.home),
                "SULDE_GUARDIAN_STREAM_OWNER": "",
            },
            clear=False,
        )
        self.environment.start()
        for name in ("SULDE_HOST_SESSION_ID", "CODEX_THREAD_ID", "CLAUDE_SESSION_ID"):
            os.environ.pop(name, None)
        (self.workspace / ".git").mkdir(parents=True)
        key = workspace_identifier(self.workspace).split(":", 1)[1]
        self.contract_path = (
            self.home / "intent" / "workspaces" / f"{key}.active.json"
        )
        self.contract_path.parent.mkdir(parents=True)
        provision_provenance_key(self.home)

    def tearDown(self) -> None:
        self.environment.stop()
        self.temporary.cleanup()

    def observe(
        self,
        event: str,
        *,
        source: str = "live_host_hook",
        session_id: str = "session-one",
        now: datetime | None = None,
        call_id: str = "",
        runtime_sha256: str | None = None,
    ) -> None:
        def record() -> None:
            proof = (
                issue_host_provenance(
                    provider="codex",
                    hook_event=event,
                    session_id=session_id,
                    workspace=self.workspace,
                    call_id=call_id,
                    source=source,
                    home=self.home,
                    now=now,
                )
                if source == "live_host_hook"
                else None
            )
            record_observation(
                provider="codex",
                hook_event=event,
                session_id=session_id,
                workspace=self.workspace,
                call_id=call_id,
                source=source,
                provenance=proof,
                home=self.home,
                now=now,
            )

        if runtime_sha256 is None:
            record()
            return
        with mock.patch(
            "host_capabilities.runtime_identity", return_value=runtime_sha256
        ):
            record()

    def readiness(self, *, session_id: str = "session-one") -> dict:
        return project(
            self.home,
            provider="codex",
            session_id=session_id,
            workspace=self.workspace,
            scheduler_probe=self.ready_scheduler_probe,
        )

    def projected(self, **kwargs: object) -> dict:
        kwargs.setdefault("provider", "codex")
        kwargs.setdefault("scheduler_probe", self.ready_scheduler_probe)
        return project(self.home, **kwargs)

    def launchctl_output(
        self,
        *,
        missing: str = "",
        failed: str = "",
        retired_loaded: bool = False,
    ) -> str:
        rows = []
        for index, label in enumerate(self.labels):
            if label == missing:
                continue
            status = "7" if label == failed else "0"
            pid = "-" if label == failed else str(1000 + index)
            rows.append(f"{pid}\t{status}\t{label}")
        if retired_loaded:
            rows.append(f"-\t0\t{self.retired_labels[0]}")
        return "\n".join(rows)

    def observe_operational_cycle(self, *, session_id: str = "session-one") -> None:
        for event in (
            "SessionStart",
            "UserPromptSubmit",
            "PreToolUse",
            "PostToolUse",
            "Stop",
        ):
            self.observe(event, session_id=session_id)

    def test_fresh_live_session_is_ready_without_contract(self) -> None:
        self.observe_operational_cycle()
        readiness = self.readiness()
        self.assertEqual(readiness["status"], "ready")
        self.assertEqual(readiness["supervision_mode"], "advisory-v1")
        self.assertFalse(readiness["approval_required"])
        self.assertTrue(all(readiness["gates"].values()))

    def test_scheduler_failure_does_not_reclassify_live_interactive_supervision(self) -> None:
        self.observe_operational_cycle()
        readiness = self.projected(
            provider="codex",
            session_id="session-one",
            workspace=self.workspace,
            scheduler_probe={
                "status": "degraded",
                "reasons": ["managed_actor_last_exit_nonzero"],
            },
        )
        self.assertEqual(readiness["status"], "ready")
        self.assertEqual(readiness["readiness_scope"], "interactive")
        self.assertEqual(readiness["interactive_readiness"]["status"], "ready")
        self.assertEqual(readiness["scheduler_readiness"]["status"], "degraded")
        self.assertNotIn("scheduler_ready", readiness["gates"])
        self.assertNotIn("scheduler_generation_ready", readiness["gates"])

    def test_long_lived_active_session_does_not_require_restart(self) -> None:
        started = datetime(2026, 8, 17, 1, 0, tzinfo=timezone.utc)
        self.observe("SessionStart", now=started)
        for event in ("UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop"):
            self.observe(event, now=started + timedelta(hours=3))
        readiness = self.projected(
            provider="codex",
            session_id="session-one",
            workspace=self.workspace,
            now=started + timedelta(hours=3, minutes=1),
        )
        self.assertEqual(readiness["status"], "ready")
        self.assertTrue(readiness["gates"]["host_interactive_fresh"])
        self.assertTrue(readiness["gates"]["host_supervision_fresh"])

    def test_hot_rebound_active_turn_is_operational_without_a_restart_or_stop(self) -> None:
        started = datetime(2026, 8, 17, 1, 0, tzinfo=timezone.utc)
        previous_runtime = "7" * 64
        current_runtime = "8" * 64
        self.observe("SessionStart", now=started, runtime_sha256=previous_runtime)
        self.observe(
            "UserPromptSubmit",
            now=started + timedelta(minutes=1),
            runtime_sha256=previous_runtime,
        )
        self.observe(
            "PreToolUse",
            now=started + timedelta(hours=2),
            call_id="hot-roundtrip",
            runtime_sha256=current_runtime,
        )
        self.observe(
            "PostToolUse",
            now=started + timedelta(hours=2, seconds=1),
            call_id="hot-roundtrip",
            runtime_sha256=current_runtime,
        )
        readiness = self.projected(
            provider="codex",
            session_id="session-one",
            workspace=self.workspace,
            expected_runtime_sha256=current_runtime,
            now=started + timedelta(hours=2, minutes=1),
        )
        self.assertEqual(readiness["status"], "ready")
        self.assertEqual(
            readiness["host_readiness"]["runtime_continuity"]["status"],
            "verified",
        )
        self.assertEqual(
            readiness["host_readiness"]["capabilities"]["turn_reconcile"]["status"],
            "unobserved",
        )
        self.assertTrue(readiness["gates"]["host_interactive_fresh"])
        self.assertTrue(readiness["gates"]["host_supervision_fresh"])

    def test_background_scheduler_can_be_ready_without_claiming_interactive_ready(self) -> None:
        probe = scheduler_process_projection(
            self.home,
            platform_name="darwin",
            launchctl_list_output=self.launchctl_output(),
        )
        readiness = project(self.home, provider="codex", scheduler_probe=probe)
        self.assertEqual(readiness["readiness_scope"], "scheduler")
        self.assertEqual(readiness["status"], "ready")
        self.assertEqual(readiness["scheduler_readiness"]["status"], "ready")
        self.assertEqual(readiness["interactive_readiness"]["status"], "unobserved")
        self.assertEqual(readiness["host_readiness"]["status"], "unobserved")
        self.assertEqual(readiness["artifact_generation_readiness"]["status"], "ready")
        self.assertEqual(probe["loaded"], 15)
        self.assertEqual(
            set(readiness["domains"]),
            {"artifact_generation", "scheduler", "interactive"},
        )

    def test_project_without_explicit_probe_is_never_scheduler_ready(self) -> None:
        with mock.patch("operational_readiness.sys.platform", "linux"):
            readiness = project(self.home, provider="codex")
        self.assertEqual(readiness["artifact_generation_readiness"]["status"], "ready")
        self.assertEqual(readiness["scheduler_readiness"]["status"], "degraded")
        self.assertEqual(readiness["status"], "degraded")
        self.assertIn(
            "scheduler_probe:launchd_runtime_unavailable",
            readiness["reasons"],
        )

    def test_installed_live_unverified_is_not_live_process_truth(self) -> None:
        probe = scheduler_process_projection(
            self.home,
            platform_name="darwin",
            runner=lambda *args, **kwargs: types.SimpleNamespace(
                returncode=1,
                stdout="",
            ),
            aqua_session_available=True,
        )
        readiness = project(self.home, provider="codex", scheduler_probe=probe)
        self.assertEqual(
            readiness["artifact_generation_readiness"]["deployment_status"],
            "installed_live_unverified",
        )
        self.assertEqual(readiness["artifact_generation_readiness"]["status"], "ready")
        self.assertEqual(readiness["scheduler_readiness"]["status"], "degraded")
        self.assertIn("launchctl_list_unavailable", probe["reasons"])
        self.assertIsNone(probe["loaded"])
        self.assertEqual(probe["missing_labels"], [])
        self.assertFalse(probe["missing_observed"])

    def test_live_probe_invokes_only_minimal_launchctl_list(self) -> None:
        calls = []

        def runner(arguments: list[str], **kwargs: object) -> object:
            calls.append((arguments, kwargs))
            return types.SimpleNamespace(
                returncode=0,
                stdout=self.launchctl_output(),
            )

        probe = scheduler_process_projection(
            self.home,
            platform_name="darwin",
            runner=runner,
            aqua_session_available=True,
        )
        self.assertEqual(probe["status"], "ready")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], ["launchctl", "list"])
        self.assertNotIn("env", calls[0][1])

    def test_live_probe_ignores_historical_exit_for_running_actor(self) -> None:
        label = self.labels[0]
        running_rows = self.launchctl_output().replace(
            f"1000\t0\t{label}", f"1000\t7\t{label}"
        )
        running = scheduler_process_projection(
            self.home,
            platform_name="darwin",
            runner=lambda *args, **kwargs: types.SimpleNamespace(
                returncode=0,
                stdout=running_rows,
            ),
            aqua_session_available=True,
        )
        self.assertEqual(running["status"], "ready")
        self.assertEqual(running["failed_labels"], {})

        exited_rows = running_rows.replace(
            f"1000\t7\t{label}", f"-\t7\t{label}"
        )
        exited = scheduler_process_projection(
            self.home,
            platform_name="darwin",
            runner=lambda *args, **kwargs: types.SimpleNamespace(
                returncode=0,
                stdout=exited_rows,
            ),
            aqua_session_available=True,
        )
        self.assertEqual(exited["status"], "degraded")
        self.assertEqual(exited["failed_labels"], {label: "7"})

    def test_life_cycle_fails_closed_for_each_scheduler_process_failure(self) -> None:
        fake_l2 = types.SimpleNamespace(
            build_registry=lambda _home: {"status": "ready", "channels": {}}
        )
        fake_evolution = types.SimpleNamespace(
            reconcile=lambda _home, _l2, _l3, _apply: {
                "status": "ready",
                "active": 0,
                "recommendations": 0,
            }
        )

        def load_module(_name: str, path: Path) -> object:
            return fake_l2 if path == LIFE.L2_SCRIPT else fake_evolution

        unavailable = scheduler_process_projection(
            self.home,
            platform_name="darwin",
            runner=lambda *args, **kwargs: types.SimpleNamespace(
                returncode=1,
                stdout="",
            ),
            aqua_session_available=True,
        )
        failures = (
            scheduler_process_projection(
                self.home,
                platform_name="darwin",
                launchctl_list_output=self.launchctl_output(
                    missing=self.labels[-1]
                ),
            ),
            scheduler_process_projection(
                self.home,
                platform_name="darwin",
                launchctl_list_output=self.launchctl_output(
                    failed=self.labels[-1]
                ),
            ),
            unavailable,
        )
        with mock.patch.object(LIFE, "load_module", side_effect=load_module), mock.patch.object(
            LIFE,
            "l3_projection",
            return_value={"status": "ready", "counts": {}, "items": []},
        ):
            for probe in failures:
                reason = probe["reasons"][-1]
                with self.subTest(reason=reason):
                    state = LIFE.build(self.home, scheduler_probe=probe)
                    self.assertEqual(state["status"], "degraded")
                    self.assertEqual(
                        state["operational_readiness"]["status"],
                        "degraded",
                    )
                    self.assertIn(
                        f"scheduler_probe:{reason}",
                        state["operational_readiness"]["reasons"],
                    )

    def test_status_and_life_cycle_share_one_injected_probe_truth(self) -> None:
        probe = {
            **self.ready_scheduler_probe,
            "status": "degraded",
            "reasons": ["retired_actors_loaded"],
            "retired_loaded_labels": self.retired_labels,
        }
        status = STATUS.collect(scheduler_probe=probe)
        status_projection = status["operational_readiness"]
        fake_l2 = types.SimpleNamespace(
            build_registry=lambda _home: {"status": "ready", "channels": {}}
        )
        fake_evolution = types.SimpleNamespace(
            reconcile=lambda _home, _l2, _l3, _apply: {
                "status": "ready",
                "active": 0,
                "recommendations": 0,
            }
        )

        def load_module(_name: str, path: Path) -> object:
            return fake_l2 if path == LIFE.L2_SCRIPT else fake_evolution

        with mock.patch.object(LIFE, "load_module", side_effect=load_module), mock.patch.object(
            LIFE,
            "l3_projection",
            return_value={"status": "ready", "counts": {}, "items": []},
        ):
            life = LIFE.build(self.home, scheduler_probe=probe)
        self.assertEqual(status_projection["status"], "degraded")
        self.assertEqual(status["scheduler_health"]["status"], "degraded")
        self.assertEqual(life["status"], "degraded")
        self.assertEqual(life["operational_readiness"], status_projection)

    def test_background_scheduler_process_failure_is_not_hidden_by_artifact_pass(self) -> None:
        readiness = self.projected(
            provider="codex",
            scheduler_probe={
                "status": "degraded",
                "reasons": ["managed_actors_missing"],
            },
        )
        self.assertEqual(readiness["artifact_generation_readiness"]["status"], "ready")
        self.assertEqual(readiness["scheduler_readiness"]["status"], "degraded")
        self.assertEqual(readiness["interactive_readiness"]["status"], "unobserved")
        self.assertEqual(readiness["status"], "degraded")
        self.assertIn(
            "scheduler_probe:managed_actors_missing",
            readiness["reasons"],
        )

    def test_interactive_provider_does_not_rewrite_scheduler_owner_truth(self) -> None:
        readiness = self.projected(
            provider="claude",
            session_id="claude-session",
            workspace=self.workspace,
        )
        self.assertEqual(readiness["scheduler_readiness"]["status"], "ready")
        self.assertEqual(readiness["scheduler_readiness"]["provider"], "codex")
        self.assertEqual(readiness["provider"], "claude")
        self.assertEqual(readiness["interactive_readiness"]["status"], "degraded")

    def test_status_cli_surfaces_share_projection_and_nonzero_exit(self) -> None:
        operational = self.projected(
            provider="codex",
            scheduler_probe={
                "status": "degraded",
                "reasons": ["managed_actor_last_exit_nonzero"],
            },
        )
        status = {
            "ok": False,
            "warn": True,
            "kb_home": str(self.home),
            "missing_sources": [],
            "kb_docs": 1,
            "kb_edges": 1,
            "mem_total": 1,
            "mem_today": 0,
            "mem_pending_embedding": 0,
            "harvest_age_seconds": 0,
            "distill_age_seconds": 0,
            "mem_last_capture_age_seconds": 0,
            "life_status": "ready",
            "life_evolution_status": "ready",
            "life_age_seconds": 0,
            "runtime_available": True,
            "launcher_contract_healthy": True,
            "launcher_contract_issues": [],
            "kb_index_stale": False,
            "event_contract_violations": 0,
            "fleet_stalled": 0,
            "scheduler_health": operational["scheduler_readiness"],
            "operational_readiness": operational,
        }

        with mock.patch.object(STATUS, "collect", return_value=status), mock.patch.object(
            sys, "argv", ["sulde-status.py", "--json"]
        ), io.StringIO() as output, contextlib.redirect_stdout(output):
            json_exit = STATUS.main()
            json_payload = json.loads(output.getvalue())
        self.assertEqual(json_exit, 1)
        self.assertEqual(json_payload["operational_readiness"], operational)

        with mock.patch.object(
            STATUS, "kb_home", return_value=self.home
        ), mock.patch.object(
            STATUS, "collect", side_effect=AssertionError("statusline performed full scan")
        ), mock.patch.object(
            sys, "argv", ["sulde-status.py", "--statusline"]
        ), io.StringIO() as output, contextlib.redirect_stdout(output):
            statusline_exit = STATUS.main()
            rendered = output.getvalue()
        self.assertEqual(statusline_exit, 1)
        self.assertEqual(operational["readiness_scope"], "scheduler")
        self.assertIn("后台视图·调度降级:managed_actor_last_exit_nonzero", rendered)
        self.assertNotIn("交互可用", rendered)
        self.assertNotIn("调度降级:scheduler_process_ready", rendered)

        with mock.patch.object(STATUS, "collect", return_value=status), mock.patch.object(
            STATUS, "notify"
        ) as notify, mock.patch.object(
            sys, "argv", ["sulde-status.py", "--notify"]
        ):
            notify_exit = STATUS.main()
        self.assertEqual(notify_exit, 0)
        notify.assert_called_once_with(status)
        warnings = STATUS.notification_warnings(status)
        self.assertTrue(
            any(
                warning.startswith("后台调度未就绪: scheduler_process_ready")
                for warning in warnings
            )
        )

        self.observe_operational_cycle()
        interactive = self.readiness()
        interactive_status = {
            **status,
            "operational_readiness": interactive,
            "scheduler_health": interactive["scheduler_readiness"],
        }
        self.assertNotIn("交互未就绪", STATUS.statusline(interactive_status))
        self.assertFalse(
            any(
                warning.startswith("当前交互未就绪:")
                for warning in STATUS.notification_warnings(interactive_status)
            )
        )

    def test_delivery_generation_failures_are_fail_closed(self) -> None:
        deployment = self.home / "deployment-generation.json"
        owner = self.home / "runtime-owner.json"
        original_deployment = json.loads(deployment.read_text(encoding="utf-8"))
        original_owner = json.loads(owner.read_text(encoding="utf-8"))
        cases = (
            *(
                (
                    deployment,
                    {**original_deployment, "status": state},
                    "deployment_state_eligible",
                )
                for state in ("activating", "degraded", "stale")
            ),
            (
                owner,
                {**original_owner, "generation": "stale-generation"},
                "generation_matches",
            ),
            (
                owner,
                {**original_owner, "status": "degraded"},
                "runtime_owner_active",
            ),
            (
                owner,
                {**original_owner, "provider": "claude"},
                "provider_matches",
            ),
            (
                owner,
                {
                    **original_owner,
                    "runtime_root": str(Path(self.temporary.name) / "other-runtime"),
                },
                "runtime_root_matches",
            ),
            (
                owner,
                {**original_owner, "managed_labels": ["com.sulde.other"]},
                "managed_actor_inventory_matches",
            ),
        )
        for path, payload, expected_reason in cases:
            with self.subTest(expected_reason=expected_reason):
                deployment.write_text(json.dumps(original_deployment), encoding="utf-8")
                owner.write_text(json.dumps(original_owner), encoding="utf-8")
                path.write_text(json.dumps(payload), encoding="utf-8")
                readiness = self.projected()
                self.assertEqual(readiness["status"], "degraded")
                self.assertIn(
                    expected_reason,
                    readiness["scheduler_readiness"]["reasons"],
                )

        deployment.write_text(json.dumps(original_deployment), encoding="utf-8")
        owner.write_text(json.dumps(original_owner), encoding="utf-8")
        (self.runtime_root / "runtime.txt").write_text("tampered\n", encoding="utf-8")
        readiness = self.projected()
        self.assertEqual(readiness["status"], "degraded")
        self.assertIn(
            "runtime_tree_digest_matches",
            readiness["scheduler_readiness"]["reasons"],
        )

    def test_missing_advisory_module_fails_closed(self) -> None:
        (self.runtime_root / "scripts/kb/guardian_advisory.py").unlink()
        readiness = self.projected()
        self.assertEqual(readiness["status"], "degraded")
        self.assertIn(
            "loaded_advisory_module_present",
            readiness["artifact_generation_readiness"]["reasons"],
        )

    def test_prompt_capture_without_tool_result_and_stop_is_not_operational(self) -> None:
        self.observe("SessionStart")
        self.observe("UserPromptSubmit")
        readiness = self.readiness()
        self.assertTrue(readiness["gates"]["host_interactive_fresh"])
        self.assertFalse(readiness["gates"]["host_supervision_fresh"])
        self.assertEqual(readiness["status"], "degraded")

    def test_synthetic_session_never_authorizes_operational_readiness(self) -> None:
        self.observe("SessionStart", source="synthetic_smoke")
        self.observe("UserPromptSubmit", source="synthetic_smoke")
        readiness = self.readiness()
        self.assertEqual(
            readiness["host_readiness"]["interactive_status"],
            "synthetic_only",
        )
        self.assertFalse(readiness["gates"]["host_interactive_fresh"])
        self.assertEqual(readiness["status"], "degraded")

    def test_cross_host_installed_claude_observer_verifies_active_codex_runtime(self) -> None:
        claude_cache = Path(self.temporary.name) / "claude-cache" / "0.9.0"
        (claude_cache / ".claude-plugin").mkdir(parents=True)
        (claude_cache / ".claude-plugin" / "plugin.json").write_text(
            '{"name":"sulde-cc","version":"0.9.0"}\n', encoding="utf-8"
        )
        codex_gen = self.runtime_root.parent / ".codex-plugin" / "generation.json"
        codex_gen.parent.mkdir(parents=True, exist_ok=True)
        codex_gen.write_text(
            json.dumps({
                "schema": "sulde-delivery-generation-v1",
                "schema_version": 1,
                "provider": "codex",
                "plugin_version": "0.2.5",
                "runtime_tree_sha256": self.runtime_digest,
                "generation": self.generation,
            }),
            encoding="utf-8",
        )
        with (
            mock.patch.dict(os.environ, {"SULDE_RUNTIME_ROOT": "", "SULDE_TEST_MODE": "0"}),
            mock.patch("operational_readiness._module_runtime_root", return_value=claude_cache),
            mock.patch("operational_readiness._execution_runtime_root", return_value=claude_cache),
        ):
            ready = self.projected(provider="codex")
            self.assertEqual(ready["artifact_generation_readiness"]["status"], "ready")
            self.assertEqual(
                ready["artifact_generation_readiness"]["observer_scope"],
                "cross_host_codex_owner",
            )
            self.assertEqual(ready["scheduler_readiness"]["status"], "ready")

            # Tampering Codex runtime bytes still fails closed!
            (self.runtime_root / "runtime.txt").write_text("tampered\n", encoding="utf-8")
            tampered = self.projected(provider="codex")
            self.assertEqual(tampered["artifact_generation_readiness"]["status"], "degraded")
            self.assertIn(
                "deployment_tree_digest_matches",
                tampered["artifact_generation_readiness"]["reasons"],
            )
            self.assertEqual(tampered["scheduler_readiness"]["status"], "degraded")

            # Missing Codex generation descriptor refuses cross-host redirection.
            (self.runtime_root / "runtime.txt").write_text("fixture\n", encoding="utf-8")
            codex_gen.unlink()
            unsealed = self.projected(provider="codex")
            self.assertEqual(
                unsealed["artifact_generation_readiness"]["observer_scope"],
                "local_runtime",
            )
            self.assertEqual(unsealed["artifact_generation_readiness"]["status"], "degraded")


if __name__ == "__main__":
    unittest.main()
