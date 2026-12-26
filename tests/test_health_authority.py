"""The same normal/injected cases run against SULDE_HEALTH_TEST_ROOT."""
from contextlib import ExitStack, redirect_stdout
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import io
import json
import os
import subprocess
import sys
from unittest import mock
import unittest

from tests import test_sulde_health_scopes as scopes
import operational_readiness as operational

STATUS = scopes.STATUS


class HealthAuthorityTests(scopes.LifeScopeTests):
    def scheduler_domain(self, output, *, owner_changes=None, retired=(), platform="darwin"):
        """Inject installation/OS facts, not the production projection functions."""
        root = self.home.resolve()
        owner = {
            "status": "active", "provider": "codex", "scheduler": "launchd",
            "executable": sys.executable, "runtime_root": str(root),
            "runtime_tree_sha256": "fixture", "generation": "fixture:fixture",
            "managed_labels": ["com.sulde.status-notify", "com.sulde.auto-sediment"],
            "retired_labels": list(retired),
        }
        deployment = {**owner, "status": "installed_live_unverified"}
        owner.update(owner_changes or {})
        with (
            mock.patch.object(operational, "_read_json_object", side_effect=lambda path:
                              owner if path.name == operational.RUNTIME_OWNER_NAME else deployment),
            mock.patch.object(operational, "_execution_runtime_root", return_value=root),
            mock.patch.object(operational, "_module_runtime_root", return_value=root),
            mock.patch.object(operational, "runtime_tree_digest", return_value="fixture"),
            mock.patch.object(operational, "_advisory_module_generation", return_value="fixture"),
            mock.patch.dict(os.environ, {"SULDE_RUNTIME_GENERATION": ""}),
        ):
            probe = operational.scheduler_process_projection(
                owner, platform_name=platform, launchctl_list_output=output)
            artifact, domain = operational._deployment_readiness(root, "codex", probe)
        self.assertEqual(artifact["status"], "ready", artifact)
        return domain

    def scheduler_status(self, domain):
        result = self.status()
        result.update(
            kb_home=str(self.home), scheduler_health=domain,
            operational_readiness={"readiness_scope": "scheduler", "status": domain["status"],
                                   "reasons": domain["reasons"]},
            ok=domain["status"] == "ready", warn=domain["status"] != "ready",
        )
        return result

    def test_real_scheduler_normal_control(self):
        domain = self.scheduler_domain(
            "-\t0\tcom.sulde.status-notify\n-\t0\tcom.sulde.auto-sediment\n")
        self.assertEqual(domain["status"], "ready")
        self.assertEqual(domain["reasons"], [])
        result = self.scheduler_status(domain)
        self.assertEqual(STATUS.statusline_scheduler_issues(result), [])
        self.assertTrue(STATUS.statusline_healthy(result))

    def test_real_scheduler_observer_history_preserves_domain_truth(self):
        domain = self.scheduler_domain(
            "-\t1\tcom.sulde.status-notify\n-\t0\tcom.sulde.auto-sediment\n")
        before = deepcopy(domain)
        self.assertEqual(domain["status"], "degraded")
        self.assertEqual(domain["reasons"], [
            "scheduler_process_ready", "scheduler_probe:managed_actor_last_exit_nonzero"])
        result = self.scheduler_status(domain)
        self.assertEqual(STATUS.statusline_scheduler_issues(result), [])
        self.assertTrue(STATUS.statusline_healthy(result))
        self.assertNotIn("调度降级", STATUS.statusline(result))
        self.assertEqual(domain, before, "presentation must not rewrite authoritative facts")

    def test_real_scheduler_other_faults_are_not_suppressed(self):
        observer = "-\t1\tcom.sulde.status-notify\n"
        normal_actor = "-\t0\tcom.sulde.auto-sediment\n"
        cases = [
            ("actor", observer + "-\t2\tcom.sulde.auto-sediment\n", {},
             "failed:com.sulde.auto-sediment"),
            ("missing", observer, {}, "missing:com.sulde.auto-sediment"),
            ("retired", observer + normal_actor + "-\t0\tcom.sulde.retired\n",
             {"retired": ["com.sulde.retired"]}, "retired:com.sulde.retired"),
            ("owner", observer + normal_actor,
             {"owner_changes": {"generation": "other:fixture"}}, "generation_matches"),
            ("unobserved", observer + normal_actor, {"platform": "linux"},
             "scheduler_probe:launchd_runtime_unavailable"),
        ]
        for name, output, options, expected in cases:
            with self.subTest(case=name):
                domain = self.scheduler_domain(output, **options)
                result = self.scheduler_status(domain)
                self.assertIn(expected, STATUS.statusline_scheduler_issues(result))
                self.assertFalse(STATUS.statusline_healthy(result))
                self.assertIn("调度降级", STATUS.statusline(result))

    def test_real_scheduler_history_reaches_snapshot_entry(self):
        domain = self.scheduler_domain(
            "-\t1\tcom.sulde.status-notify\n-\t0\tcom.sulde.auto-sediment\n")
        result = self.scheduler_status(domain)
        with (
            mock.patch.object(STATUS, "collect", return_value=result),
            mock.patch.object(sys, "argv", ["sulde-status.py", "--json"]),
            redirect_stdout(io.StringIO()) as output,
        ):
            # The full operational JSON truth stays degraded; only the bounded
            # statusline interpretation excludes the observer's old warning.
            self.assertEqual(STATUS.main(), 1)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["scheduler_health"], domain)
        self.assertTrue(payload["statusline_snapshot_published"])
        actual = subprocess.run(
            [sys.executable, "-B", str(scopes.ROOT / "scripts/kb/sulde-status.py"),
             "--statusline", "--home", str(self.home)],
            env={**os.environ, "SULDE_HOME": str(self.home / "isolated-runtime")},
            capture_output=True, text=True, encoding="utf-8", errors='replace', timeout=30,
        )
        self.assertEqual(actual.returncode, 0, actual.stderr + actual.stdout)
        self.assertNotIn("调度降级", actual.stdout)
        self.assertNotIn("交互可用", actual.stdout)

    def warnings(self, state=None):
        result = self.status(state)
        result["kb_home"] = str(self.home)
        return STATUS.notification_warnings(result)

    def test_notification_normal_and_background_scope(self):
        for global_status in ("ready", "degraded"):
            with self.subTest(global_status=global_status):
                state = deepcopy(self.state)
                state["status"] = global_status
                warnings = self.warnings(state)
                self.assertFalse(any("生命周期" in warning for warning in warnings), warnings)

    def test_notification_retains_real_faults_and_legacy(self):
        for scope in ("scheduler", "interactive"):
            with self.subTest(scope=scope):
                state = deepcopy(self.state)
                state["operational_readiness"]["readiness_scope"] = scope
                state["closed_loop"]["readback"]["l3"] = False
                self.assertTrue(any("生命周期" in warning for warning in self.warnings(state)))
        self.assertTrue(any("生命周期" in w for w in STATUS.notification_warnings(
            {"kb_home": str(self.home), "life_status": "degraded"})))

    def test_partial_projection_never_claims_ready(self):
        result = self.status()
        result["kb_home"] = str(self.home)
        for value in ({}, {"background_status": None}, {"background_status": "unknown"}):
            with self.subTest(projection=value):
                result["life_projection"] = value
                self.assertFalse(STATUS.statusline_healthy(result))
                self.assertTrue(any("生命周期" in w for w in STATUS.notification_warnings(result)))

    def test_scheduler_raw_and_nested_shapes_match(self):
        probe = {
            "status": "degraded",
            "failed_labels": {"com.sulde.auto-sediment": 2},
            "missing_labels": ["com.sulde.missing"],
            "retired_loaded_labels": ["com.sulde.retired"],
            "reasons": ["managed_actor_last_exit_nonzero"],
        }
        expected = ["missing:com.sulde.missing", "failed:com.sulde.auto-sediment",
                    "retired:com.sulde.retired"]
        for health in (probe, {"status": "degraded", "reasons": ["scheduler_process_ready"],
                               "process_probe": probe}):
            self.assertEqual(STATUS.statusline_scheduler_issues({"scheduler_health": health}), expected)
        # The domain remains authoritative, not a stale OS probe.
        self.assertEqual(STATUS.statusline_scheduler_issues({"scheduler_health": {
            "status": "ready", "process_probe": probe}}), [])

    def test_observer_history_only_is_ignored_but_not_other_domain_failures(self):
        probe = {"status": "degraded", "failed_labels": {"com.sulde.status-notify": 1},
                 "reasons": ["managed_actor_last_exit_nonzero"]}
        domain = {"status": "degraded", "reasons": ["scheduler_process_ready"], "process_probe": probe}
        self.assertEqual(STATUS.statusline_scheduler_issues({"scheduler_health": probe}), [])
        self.assertEqual(STATUS.statusline_scheduler_issues({"scheduler_health": domain}), [])
        domain["reasons"].append("scheduler_owner_generation")
        self.assertIn("scheduler_owner_generation",
                      STATUS.statusline_scheduler_issues({"scheduler_health": domain}))
        domain["process_probe"] = None
        self.assertIn("scheduler_process_ready",
                      STATUS.statusline_scheduler_issues({"scheduler_health": domain}))

    def test_collect_clock_is_sampled_after_concurrent_life_publish(self):
        path = self.home / "life/state.json"
        path.parent.mkdir()
        start = self.now
        published = start + timedelta(milliseconds=1)
        observed = published + timedelta(milliseconds=1)

        class Clock(datetime):
            calls = 0

            @classmethod
            def now(cls, tz=None):
                cls.calls += 1
                return start if cls.calls == 1 else observed

        def publish(*_args):
            state = deepcopy(self.state)
            state["generated_at"] = published.isoformat()
            pending = path.with_suffix(".tmp")
            pending.write_text(json.dumps(state), encoding="utf-8")
            pending.replace(path)
            return {"mem_pending_embedding": 0, "mem_last_capture_age_seconds": 0}

        operational = {"status": "ready", "readiness_scope": "scheduler",
                       "scheduler_readiness": {"status": "ready"}}
        values = {
            "read_kb": {"kb_index_fingerprint": "fixture"},
            "read_file_time": {"harvest_age_seconds": 0},
            "read_distill": {}, "read_recall": {}, "read_event_observation": {},
            "read_fleet_summary": {},
            "read_runtime_owner": {"runtime_available": True},
            "current_fingerprint": "fixture", "independent_index_state": None,
            "verify_launcher_installation": {"healthy": True, "spec_version": 1, "issues": []},
            "operational_readiness_projection": operational,
            "health_domains": {},
        }
        with ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(self.home)}))
            stack.enter_context(mock.patch.object(STATUS, "datetime", Clock))
            stack.enter_context(mock.patch.object(STATUS, "read_memory", side_effect=publish))
            for name, value in values.items():
                stack.enter_context(mock.patch.object(STATUS, name, return_value=value))
            result = STATUS.collect()
        self.assertEqual(result["life_projection"]["background_status"], "ready", result["life_projection"])
        self.assertEqual(result["life_projection"]["interactive_status"], "unobserved")
        self.assertEqual(result["life_age_seconds"], 0)

    def test_actual_read_only_cli_preserves_scope_and_writes_no_snapshot(self):
        path = self.home / "life/state.json"
        path.parent.mkdir()
        path.write_text(json.dumps(self.state), encoding="utf-8")
        result = subprocess.run(
            [sys.executable, "-B", str(scopes.ROOT / "scripts/kb/sulde-status.py"),
             "--json", "--read-only", "--home", str(self.home)],
            env={**os.environ, "SULDE_HOME": str(self.home / "isolated-runtime")},
            capture_output=True, text=True, encoding="utf-8", errors='replace', timeout=30,
        )
        # The empty temporary home lacks other domains; do not claim all healthy.
        self.assertEqual(result.returncode, 1, result.stderr + result.stdout)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["life_projection"]["background_status"], "ready")
        self.assertEqual(payload["life_projection"]["interactive_status"], "unobserved")
        self.assertEqual(payload["life_status"], "degraded")
        self.assertFalse(payload["statusline_snapshot_published"])
        self.assertFalse(scopes.SNAPSHOT.snapshot_path(self.home).exists())
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), self.state)
        # H5 now suppresses the derived cache as well as the statusline snapshot.
        self.assertFalse((self.home / "projections").exists())


if __name__ == "__main__":
    unittest.main()
