"""Fixed-target normal controls first; faults mutate real records, not verdicts.

Native cases are explicitly separate from nested/unsupported host environments.
SULDE_NATIVE_SEALED_TEST=1 requests real Seatbelt executions; it proves nothing
by itself. Each run still performs the positive and four negative native probes.
"""
import copy
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import errno
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(os.environ.get("SULDE_ENGINEERING_SOURCE_ROOT", str(Path(__file__).resolve().parents[1]))).resolve()
sys.path.insert(0, str(ROOT / "scripts/kb"))
import sealed_projection as sealed
import requirement_evidence as evidence
from engineering_contract import EvaluationBudget, digest, task_binding
from requirement_projection import assess_clause
from verification_plan import PLAN_SCHEMA


def fixture():
    observed = {"evidence_sha256": "a" * 64, "scope_matched": True, "requirement_version": "1",
                "validity": "current", "outcome": "passed", "supersedes": [], "supersedes_reason": None}
    return {"schema": "sulde-requirement-projection-fixture-v1", "cases": [
        {"id": "normal", "version": "1", "observations": [observed],
         "expected": {"assessment": "supported", "superseded": []}},
        {"id": "counterexample", "version": "1", "observations": [dict(observed, outcome="failed")],
         "expected": {"assessment": "contradicted", "superseded": []}},
        {"id": "version-change", "version": "2", "observations": [observed],
         "expected": {"assessment": "unverified", "superseded": []}},
    ]}


def plan(root):
    binding = task_binding(project_key="sealed-test", workspace_key=evidence.workspace_key(root),
        task_id="projection", task_version="1", definition_sha256=digest("fixed projection"),
        caller_instance="test", adapter="cli")
    return {"schema": PLAN_SCHEMA, "binding": binding, "reuse_mode": sealed.MODE,
            "reuse_target": sealed.TARGET, "adapter": "projection-assert-v1", "fixture": "fixture.json",
            "inputs": ["fixture.json"], "targets": [sealed.TARGET], "cwd": ".", "risk": "small",
            "argv": [sys.executable, "-S", "-B", str(ROOT / "scripts/kb/sealed_projection_driver.py"), "fixture.json"]}


def collect_cli_pair(command, directory):
    """Collect every started child before asserting; never lose the second side."""
    children, result = [], {"launch_error": None, "children": []}
    with ExitStack() as streams:
        try:
            for index in range(2):
                out = streams.enter_context((directory / f"child-{index}.stdout").open("xb"))
                err = streams.enter_context((directory / f"child-{index}.stderr").open("xb"))
                child = subprocess.Popen(command, stdout=out, stderr=err)
                children.append(child)
        except OSError as error:
            result["launch_error"] = repr(error)
        finally:
            for child in children:
                row = {"pid": child.pid, "wait_error": None, "kill_error": None,
                       "recovery_wait_error": None, "final_wait_error": None}
                result["children"].append(row)
                try:
                    child.wait(timeout=0 if result["launch_error"] else 30)
                except (subprocess.TimeoutExpired, OSError) as error:
                    row["wait_error"] = repr(error)
                    if child.returncode is None:
                        try:
                            child.kill()
                        except ProcessLookupError:
                            pass
                        except OSError as error:
                            row["kill_error"] = repr(error)
                    try:
                        child.wait(timeout=3)
                    except (subprocess.TimeoutExpired, OSError) as error:
                        row["recovery_wait_error"] = repr(error)
            # One bounded final sweep, only after every child has been visited.
            # A failed observer is not proof of reaping; preserve an unknown exit.
            for child, row in zip(children, result["children"]):
                if child.returncode is None:
                    try:
                        child.wait(timeout=1)
                    except (subprocess.TimeoutExpired, OSError) as error:
                        row["final_wait_error"] = repr(error)
                row.update(returncode=child.returncode, reaped=child.returncode is not None)
    for index, row in enumerate(result["children"]):
        row.update(stdout=(directory / f"child-{index}.stdout").read_text(encoding="utf-8"),
                   stderr=(directory / f"child-{index}.stderr").read_text(encoding="utf-8"))
    with (directory / "children.json").open("x", encoding="utf-8") as stream:
        json.dump(result, stream, indent=2)
    return result


class ConcurrentFixtureTests(unittest.TestCase):
    def test_normal_pair_both_results_collected(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = collect_cli_pair([sys.executable, "-B", "-c", "print('complete')"], Path(tmp))
        self.assertIsNone(result["launch_error"])
        self.assertEqual(len(result["children"]), 2)
        self.assertTrue(all(r["reaped"] and r["returncode"] == 0 and r["stdout"] == "complete\n"
                            for r in result["children"]), result)

    def test_first_failure_preserves_second_output(self):
        real, started = subprocess.Popen, []
        def spawn(command, **kwargs):
            script = "print('first failed'); raise SystemExit(7)" if not started else "print('second complete')"
            child = real([sys.executable, "-B", "-c", script], **kwargs)
            started.append(child)
            return child
        with tempfile.TemporaryDirectory() as tmp, patch.object(subprocess, "Popen", side_effect=spawn):
            result = collect_cli_pair([], Path(tmp))
        self.assertEqual([r["returncode"] for r in result["children"]], [7, 0])
        self.assertTrue(all(r["reaped"] for r in result["children"]))
        self.assertEqual(result["children"][1]["stdout"], "second complete\n")

    def test_partial_spawn_failure_reaps_started_child(self):
        real, started = subprocess.Popen, []
        def spawn(command, **kwargs):
            if started:
                raise OSError("injected second spawn failure")
            child = real([sys.executable, "-B", "-c", "import time; time.sleep(30)"], **kwargs)
            started.append(child)
            return child
        with tempfile.TemporaryDirectory() as tmp, patch.object(subprocess, "Popen", side_effect=spawn):
            result = collect_cli_pair([], Path(tmp))
        self.assertIn("second spawn", result["launch_error"])
        self.assertEqual(len(result["children"]), 1)
        self.assertTrue(result["children"][0]["reaped"])
        self.assertIsNotNone(started[0].returncode)

    def test_wait_failure_reaps_both_children(self):
        real, injected = subprocess.Popen.wait, []
        def wait(child, timeout=None, **kwargs):
            if timeout == 30 and not injected:
                injected.append(child.pid)
                raise subprocess.TimeoutExpired(child.args, timeout)
            return real(child, timeout=timeout, **kwargs)
        with tempfile.TemporaryDirectory() as tmp, patch.object(subprocess.Popen, "wait", wait):
            result = collect_cli_pair([sys.executable, "-B", "-c", "print('complete')"], Path(tmp))
        self.assertEqual(len(injected), 1)
        self.assertTrue(all(r["reaped"] for r in result["children"]))
        self.assertIsNotNone(result["children"][0]["wait_error"])
        self.assertEqual(result["children"][1]["returncode"], 0)

    def test_cleanup_errors_do_not_skip_second_child_or_receipt(self):
        real_spawn, real_wait, real_kill = subprocess.Popen, subprocess.Popen.wait, subprocess.Popen.kill
        for failure in ("recovery-timeout", "recovery-oserror", "kill-oserror"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as tmp:
                children, visits = [], []
                def spawn(command, **kwargs):
                    child = real_spawn(command, **kwargs)
                    children.append(child)
                    return child
                def wait(child, timeout=None, **kwargs):
                    visits.append(child.pid)
                    if child is children[0]:
                        if timeout == 30 or (timeout == 3 and failure == "recovery-timeout"):
                            raise subprocess.TimeoutExpired(child.args, timeout)
                        if timeout == 3 and failure == "recovery-oserror":
                            raise OSError("injected recovery wait error")
                    return real_wait(child, timeout=timeout, **kwargs)
                def kill(child):
                    if child is children[0] and failure == "kill-oserror":
                        raise OSError("injected kill error")
                    return real_kill(child)
                try:
                    with patch.object(subprocess, "Popen", side_effect=spawn), \
                         patch.object(real_spawn, "wait", wait), patch.object(real_spawn, "kill", kill):
                        result = collect_cli_pair([sys.executable, "-B", "-c", "print('complete')"], Path(tmp))
                    self.assertIn(children[1].pid, visits)
                    self.assertEqual(len(result["children"]), 2)
                    self.assertTrue(all(row["reaped"] for row in result["children"]), result)
                    field = "kill_error" if failure == "kill-oserror" else "recovery_wait_error"
                    self.assertIsNotNone(result["children"][0][field])
                    self.assertEqual(result["children"][1]["returncode"], 0)
                    self.assertEqual(result["children"][1]["stdout"], "complete\n")
                    self.assertEqual(json.loads((Path(tmp) / "children.json").read_text()), result)
                finally:
                    for child in children:
                        if child.poll() is None:
                            real_kill(child)
                        real_wait(child, timeout=3)

    def test_unconfirmed_final_reap_is_recorded_not_success(self):
        real_spawn, real_wait = subprocess.Popen, subprocess.Popen.wait
        children = []
        def spawn(command, **kwargs):
            if not children:
                command = [sys.executable, "-B", "-c", "import time; time.sleep(30)"]
            child = real_spawn(command, **kwargs)
            children.append(child)
            return child
        def wait(child, timeout=None, **kwargs):
            if child is children[0]:
                raise subprocess.TimeoutExpired(child.args, timeout)
            return real_wait(child, timeout=timeout, **kwargs)
        with tempfile.TemporaryDirectory() as tmp:
            try:
                with patch.object(subprocess, "Popen", side_effect=spawn), patch.object(real_spawn, "wait", wait):
                    result = collect_cli_pair([sys.executable, "-B", "-c", "print('complete')"], Path(tmp))
                self.assertFalse(result["children"][0]["reaped"])
                self.assertIsNone(result["children"][0]["returncode"])
                self.assertIsNotNone(result["children"][0]["final_wait_error"])
                self.assertTrue(result["children"][1]["reaped"])
                self.assertEqual(result["children"][1]["stdout"], "complete\n")
                self.assertEqual(json.loads((Path(tmp) / "children.json").read_text()), result)
            finally:
                for child in children:
                    if child.poll() is None:
                        child.kill()
                    real_wait(child, timeout=3)


class ProjectionUnitTests(unittest.TestCase):
    def test_shared_projection_normal_conflict_supersede_and_version(self):
        for case in fixture()["cases"]:
            self.assertEqual(assess_clause(case["version"], case["observations"]), case["expected"])
        a = fixture()["cases"][0]["observations"][0]
        b = dict(a, evidence_sha256="b" * 64, outcome="failed")
        self.assertEqual(assess_clause("1", [a, b])["assessment"], "conflicting")
        c = dict(a, evidence_sha256="c" * 64, supersedes=[b["evidence_sha256"]], supersedes_reason="corrected")
        self.assertEqual(assess_clause("1", [a, b, c]),
                         {"assessment": "supported", "superseded": [b["evidence_sha256"]]})

    def test_reviewed_target_registration_matches_real_bytes(self):
        for name, checksum in sealed.REGISTERED.items():
            self.assertEqual(sealed.sha((ROOT / "scripts/kb" / name).read_bytes()), checksum)

    def test_snapshot_rejects_same_size_same_mtime_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "input"
            files = sealed.snapshot(directory, {}, b"aa")
            source = directory / "fixture.json"
            before = source.stat()
            source.chmod(0o600)
            source.write_bytes(b"bb")
            os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
            self.assertFalse(sealed.unchanged(directory, files))

    def test_snapshot_rejects_new_file_and_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "input"
            files = sealed.snapshot(directory, {}, b"aa")
            (directory / "new").write_bytes(b"new")
            self.assertFalse(sealed.unchanged(directory, files))
            (directory / "new").unlink()
            if os.name == "nt":
                # Undo only this disposable fixture's DOS read-only attribute
                # so the same alias-substitution fault can reach the reader.
                (directory / "fixture.json").chmod(0o600)
            (directory / "fixture.json").unlink()
            (directory / "fixture.json").symlink_to(directory / "readable-canary.txt")
            with self.assertRaises(OSError):
                sealed.unchanged(directory, files)

    def test_unsupported_host_is_unavailable_not_a_pass(self):
        with patch.object(sys, "platform", "unsupported"):
            with self.assertRaises(sealed.Unavailable):
                sealed.toolchain()


@unittest.skipUnless(os.environ.get("SULDE_NATIVE_SEALED_TEST") == "1", "separate real native isolation suite")
class NativeProjectionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="sulde-projection-test-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.destination = self.root / "evidence"
        self.input = fixture()
        self.write_fixture()
        self.plan = plan(self.root)

    def write_fixture(self):
        (self.root / "fixture.json").write_bytes(sealed.canonical(self.input))

    def run_target(self, **kwargs):
        code, row = sealed.run(self.plan, root=self.root, evidence_dir=self.destination, **kwargs)
        self.assertEqual(code, 0, row)
        return row

    def load_latest(self, row):
        return sealed._latest(self.root, self.destination, row["sealed_key"],
                              row["input_identity_before"], datetime.now(timezone.utc))

    def test_normal_then_reuse_preserves_original_run_and_bytes(self):
        original = self.run_target()
        self.assertFalse(original["reused"])
        self.assertEqual(original["case_count"], 3)
        self.assertEqual(original["restricted_reuse"]["preflight"], sealed._PROOF)
        path = self.destination / original["run_id"] / "evidence.json"
        before = path.read_bytes()
        reused = self.run_target()
        self.assertTrue(reused["reused"])
        self.assertEqual(reused["original_run_reused"], original["run_id"])
        self.assertEqual(reused["execution_count_increment"], 0)
        self.assertEqual(before, path.read_bytes())
        self.assertEqual(len(list(self.destination.glob("*/evidence.json"))), 1)
        self.assertEqual(len(list((self.destination / "checks").glob("*.json"))), 1)
        forced = self.run_target(reuse=False)
        self.assertNotEqual(forced["run_id"], original["run_id"])
        self.assertEqual(forced["execution_count_increment"], 1)

    def test_fixture_same_size_timestamp_change_executes_again(self):
        original = self.run_target()
        path = self.root / "fixture.json"
        before = path.stat()
        self.input["cases"][0]["observations"][0]["evidence_sha256"] = "b" * 64
        self.write_fixture()
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertEqual(path.stat().st_size, before.st_size)
        changed = self.run_target()
        self.assertFalse(changed["reused"])
        self.assertNotEqual(original["sealed_key"], changed["sealed_key"])

    def test_damaged_newest_records_never_fall_back_to_old_green(self):
        original = self.run_target()
        newest = self.run_target(reuse=False)
        path = self.destination / newest["run_id"] / "evidence.json"
        pristine = path.read_bytes()
        for change in ({"status": "failed"}, {"complete": False}, {"exit_code": 1},
                       {"collection_complete": False}, {"input_stable": False},
                       {"expires_at": (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()},
                       {"cases": []}, {"restricted_reuse": []}):
            with self.subTest(change=change):
                path.write_bytes(sealed.canonical({**newest, **change}))
                self.assertIsNone(self.load_latest(original)[0])
        path.write_bytes(pristine)
        self.assertEqual(self.load_latest(original)[0]["run_id"], newest["run_id"])
        for bad in (b"{broken", b"[]"):
            path.write_bytes(bad)
            self.assertIsNone(self.load_latest(original)[0])
        path.unlink()
        self.assertEqual(self.load_latest(original)[1], "pending_execution")
        path.symlink_to(self.destination / original["run_id"] / "evidence.json")
        self.assertIsNone(self.load_latest(original)[0])

    def test_corrupt_log_and_pending_are_not_reusable(self):
        row = self.run_target()
        log = self.root / row["log"]["path"]
        before = log.read_bytes()
        log.write_bytes(b"{}")
        self.assertEqual(self.load_latest(row)[1], "log_changed")
        log.unlink()
        self.assertIsNone(self.load_latest(row)[0])
        log.write_bytes(before)
        self.assertIsNotNone(self.load_latest(row)[0])
        pending = log.parent / "pending.json"
        pending.write_bytes(b"[]")
        self.assertIsNone(self.load_latest(row)[0])

    def test_malformed_pending_identity_cannot_hide_behind_different_key(self):
        original = self.run_target()
        foreign = self.destination / ("f" * 32)
        foreign.mkdir()
        pending = json.loads((self.destination / original["run_id"] / "pending.json").read_bytes())
        for value in (17, "not-a-digest", "f" * 64):
            with self.subTest(value=value):
                # Includes a syntactically valid but content-inconsistent key.
                (foreign / "pending.json").write_bytes(sealed.canonical({**pending, "run_id": foreign.name, "sealed_key": value}))
                self.assertIsNone(self.load_latest(original)[0])

    def test_external_binding_mismatch_is_not_another_tasks_success(self):
        original = self.run_target()
        path = self.destination / original["run_id"] / "evidence.json"
        altered = copy.deepcopy(original)
        altered["binding"]["task_id"] = "different-task"
        path.write_bytes(sealed.canonical(altered))
        fresh = self.run_target()
        self.assertFalse(fresh["reused"])
        self.assertEqual(fresh["binding"]["task_id"], "projection")

    def test_log_drift_after_lookup_is_rechecked_before_reuse(self):
        original = self.run_target()
        real = sealed._latest
        def changed(*args, **kwargs):
            result = real(*args, **kwargs)
            self.assertIsNotNone(result[0])
            (self.root / original["log"]["path"]).write_bytes(b"changed after lookup")
            return result
        with patch.object(sealed, "_latest", side_effect=changed):
            fresh = self.run_target()
        self.assertFalse(fresh["reused"])
        self.assertNotEqual(original["run_id"], fresh["run_id"])

    def test_new_pending_member_after_lookup_does_not_reuse(self):
        self.run_target()
        real = sealed._latest
        def changed(*args, **kwargs):
            result = real(*args, **kwargs)
            (self.destination / ("f" * 32)).mkdir()
            return result
        with patch.object(sealed, "_latest", side_effect=changed):
            fresh = self.run_target()
        self.assertFalse(fresh["reused"])

    def test_changed_registered_source_unavailable_not_cached(self):
        self.run_target()
        real = sealed.file_bytes
        def source_change(path, *args):
            data = real(path, *args)
            if Path(path).name == "requirement_projection.py":
                return data + b"\n# changed source\n"
            return data
        with patch.object(sealed, "file_bytes", side_effect=source_change):
            code, row = sealed.run(self.plan, root=self.root, evidence_dir=self.destination)
        self.assertEqual(code, 2)
        self.assertEqual(row["execution_count_increment"], 0)
        self.assertIn("registration changed", row["reuse_check"]["reason"])

    def test_real_transitive_source_drift_and_controlled_environment(self):
        original = self.run_target()
        # The inherited parent environment is not an execution input: the child
        # receives a fully replaced environment, not a filtered copy of it.
        with patch.dict(os.environ, {"PYTHONHASHSEED": "999", "PYTHONPATH": "/not-readable", "LC_ALL": "other"}):
            self.assertTrue(self.run_target()["reused"])
        stdlib = Path(sealed.sysconfig.get_path("stdlib"))
        replacement = self.root / "stdlib-copy"
        for name in sealed.STDLIB:
            target = replacement / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((stdlib / name).read_bytes())
        target = replacement / "lib-dynload"
        target.mkdir()
        for path in (stdlib / "lib-dynload").glob("_socket.*.so"):
            shutil.copyfile(path, target / path.name)
        path = replacement / "keyword.py"
        path.write_bytes(path.read_bytes() + b"\n# isolated transitive source change\n")
        with patch.object(sealed.sysconfig, "get_path", return_value=str(replacement)):
            changed = self.run_target()
        self.assertFalse(changed["reused"])
        self.assertNotEqual(changed["sealed_key"], original["sealed_key"])
        self.assertNotEqual(changed["input_identity_before"]["runtime"]["files"]["lib/python3.10/keyword.py"],
                            original["input_identity_before"]["runtime"]["files"]["lib/python3.10/keyword.py"])

    def test_current_boundary_or_input_drift_cannot_reuse_old_success(self):
        self.run_target()
        with patch.object(sealed, "preflight", side_effect=PermissionError("native isolation unavailable")):
            code, row = sealed.run(self.plan, root=self.root, evidence_dir=self.destination)
        self.assertEqual(code, 2)
        self.assertFalse(row["reuse_allowed"])
        self.assertEqual(row["execution_count_increment"], 0)
        real = sealed.preflight
        def changed(*args):
            proof = real(*args)
            self.input["cases"][0]["observations"][0]["evidence_sha256"] = "b" * 64
            self.write_fixture()
            return proof
        with patch.object(sealed, "preflight", side_effect=changed):
            code, row = sealed.run(self.plan, root=self.root, evidence_dir=self.destination)
        self.assertEqual(code, 2)
        self.assertIn("inputs changed", row["reuse_check"]["reason"])

    def test_os_environment_and_native_dependency_changes_invalidate(self):
        original = self.run_target()
        inputs = original["input_identity_before"]
        for part, change in (("os_build", "changed-build"), ("python", "changed-toolchain"),
                             ("environment", {"LC_ALL": "changed"}), ("binaries", {}), ("files", {})):
            with self.subTest(part=part):
                current = copy.deepcopy(inputs)
                current["runtime"][part] = change
                key = sealed.sha(sealed.canonical(current))
                self.assertIsNone(sealed._latest(self.root, self.destination, key, current,
                                                datetime.now(timezone.utc))[0])

    def test_target_timeout_retains_pending_and_does_not_claim_zero_cost(self):
        real = sealed.execute
        def interrupted(directory, policy, executable, *args):
            if args[0] != "--probe":
                raise subprocess.TimeoutExpired("injected external process interruption", 5)
            return real(directory, policy, executable, *args)
        with patch.object(sealed, "execute", side_effect=interrupted):
            code, row = sealed.run(self.plan, root=self.root, evidence_dir=self.destination)
        self.assertEqual(code, 2)
        self.assertIsNone(row["execution_count_increment"])
        self.assertEqual(len(list(self.destination.glob("*/pending.json"))), 1)
        self.assertEqual(len(list(self.destination.glob("*/evidence.json"))), 0)

    def test_actual_wait_timeout_retains_output_and_native_returncode(self):
        real = subprocess.Popen.wait
        saw = []
        def wait(process, timeout=None, **kwargs):
            if (timeout == 5 and isinstance(process.args, list) and "sandbox-exec" in process.args[0]
                    and "--probe" not in process.args and not saw):
                # The child really completes/writes, but the external wait
                # boundary delivers timeout instead of its completion callback.
                real(process, timeout=timeout, **kwargs)
                saw.append(True)
                raise subprocess.TimeoutExpired(process.args, timeout)
            return real(process, timeout=timeout, **kwargs)
        with patch.object(subprocess.Popen, "wait", wait):
            code, row = sealed.run(self.plan, root=self.root, evidence_dir=self.destination)
        self.assertEqual(saw, [True])
        self.assertNotEqual(code, 0)
        self.assertEqual(row["diagnostic"], "timeout")
        self.assertFalse(row["complete"])
        self.assertEqual(row["exit_code"], 0, "do not rewrite the actual native result")
        self.assertTrue((self.root / row["log"]["path"]).read_bytes())
        self.assertIsNone(self.load_latest(row)[0])

    def test_actual_cli_entries_and_d03_consumer(self):
        selected = {**self.plan, "project_root": str(self.root), "evidence_dir": str(self.destination)}
        location = self.root / "plan.json"
        location.write_bytes(sealed.canonical(selected))
        commands = [[sys.executable, "-B", str(ROOT / "scripts/kb/test-evidence.py"), "run", "--plan-file", str(location)],
                    [sys.executable, "-B", str(ROOT / "scripts/kb/run-isolated-tests.py"), "--sealed-plan", str(location)]]
        rows = []
        for argv in commands:
            completed = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
            self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
            rows.append(json.loads(completed.stdout))
        self.assertFalse(rows[0]["reused"])
        self.assertTrue(rows[1]["reused"])
        row = rows[0]
        path = "evidence/" + row["run_id"] + "/evidence.json"
        source = {"path": "fixture.json", "sha256": sealed.sha((self.root / "fixture.json").read_bytes())}
        definition = {"binding": self.plan["binding"], "requirements": [{"id": "R1", "version": "1", "required": True,
            "scope": "fixed projection assertion", "description": "projection normal case", "source": source}],
            "associations": [{"requirement_id": "R1", "requirement_version": "1", "path": path,
                "sha256": sealed.sha((self.root / path).read_bytes()), "case_id": sealed.TARGET + ".normal",
                "assertion": {"method": "assertEqual", "expected_sha256": digest({"assessment": "supported", "superseded": []})}}]}
        view = evidence.project(self.root, definition, EvaluationBudget(time.monotonic() + 5))
        self.assertEqual(view["requirements"][0]["assessment"], "supported", view)
        command = [sys.executable, "-B", str(ROOT / "scripts/kb/engineering_entry.py"), "query", "requirements",
                   "--root", str(self.root), "--input-json", json.dumps({"binding": self.plan["binding"], "definition": definition})]
        actual = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
        self.assertEqual(actual.returncode, 0, actual.stderr + actual.stdout)
        self.assertEqual(json.loads(actual.stdout)["payload"]["requirements"][0]["assessment"], "supported")

    def test_concurrent_cli_calls_share_one_execution_not_mixed_receipts(self):
        selected = {**self.plan, "project_root": str(self.root), "evidence_dir": str(self.destination)}
        path = self.root / "plan.json"
        path.write_bytes(sealed.canonical(selected))
        command = [sys.executable, "-B", str(ROOT / "scripts/kb/test-evidence.py"), "run", "--plan-file", str(path)]
        collection = collect_cli_pair(command, self.root)
        # Successful and failing raw results remain in the enclosing run log.
        print("CONCURRENT_CLI " + json.dumps(collection), flush=True)
        self.assertIsNone(collection["launch_error"], collection)
        self.assertEqual(len(collection["children"]), 2, collection)
        rows = []
        for child in collection["children"]:
            self.assertTrue(child["reaped"], collection)
            self.assertIsNone(child["wait_error"], collection)
            self.assertEqual(child["returncode"], 0, collection)
            rows.append(json.loads(child["stdout"]))
        self.assertEqual(sum(r["execution_count_increment"] for r in rows), 1)
        self.assertEqual(len({r["run_id"] for r in rows}), 1)
        self.assertEqual(len(list(self.destination.glob("*/evidence.json"))), 1)

    def test_competing_first_create_uses_existing_peer_lock(self):
        self.assertEqual(Path(sealed.__file__).resolve(), ROOT / "scripts/kb/sealed_projection.py")
        print("LOCK_PROTOCOL_SOURCE " + sealed.sha(Path(sealed.__file__).read_bytes()), flush=True)
        real, observations = os.open, []
        def peer_create(path, flags, mode=0o777, *, dir_fd=None):
            if str(path).endswith(".lock") and flags & os.O_CREAT:
                peer = real(path, flags | os.O_EXCL, 0o600, dir_fd=dir_fd)
                peer_identity = os.fstat(peer)
                os.close(peer)
                observations.append((peer_identity.st_dev, peer_identity.st_ino))
                # Captured host behavior for the old non-exclusive O_CREAT;
                # the peer/file is real, only the syscall error is injected.
                if not flags & os.O_EXCL:
                    raise FileNotFoundError(errno.ENOENT, "observed competing-create result", path)
            fd = real(path, flags, mode, dir_fd=dir_fd)
            if str(path).endswith(".lock"):
                actual = os.fstat(fd)
                self.assertEqual((actual.st_dev, actual.st_ino), observations[-1])
            return fd
        with patch.object(os, "open", side_effect=peer_create):
            code, row = sealed.run(self.plan, root=self.root, evidence_dir=self.destination)
        self.assertEqual(len(observations), 1)
        self.assertEqual(code, 0, row)
        self.assertFalse(row["reused"])
        self.assertEqual(row["execution_count_increment"], 1)
        self.assertTrue(self.run_target()["reused"])

    def test_removed_or_unsafe_peer_lock_never_becomes_success(self):
        real = os.open
        for kind in ("missing", "symlink", "hardlink", "directory", "fifo"):
            with self.subTest(kind=kind):
                destination = self.root / ("evidence-" + kind)
                observed = []
                def changed(path, flags, mode=0o777, *, dir_fd=None):
                    if str(path).endswith(".lock") and flags & os.O_CREAT:
                        lock = destination / ".reuse-locks" / path
                        target = self.root / (kind + "-target")
                        target.write_bytes(b"unchanged")
                        if kind == "symlink":
                            lock.symlink_to(target)
                        elif kind == "hardlink":
                            os.link(target, lock)
                        elif kind == "directory":
                            lock.mkdir()
                        elif kind == "fifo":
                            os.mkfifo(lock)
                        else:
                            lock.write_bytes(b"")
                            lock.unlink()
                        observed.append(True)
                        raise FileExistsError(errno.EEXIST, "peer existed at create boundary", path)
                    return real(path, flags, mode, dir_fd=dir_fd)
                with patch.object(os, "open", side_effect=changed):
                    code, row = sealed.run(self.plan, root=self.root, evidence_dir=destination)
                self.assertEqual(observed, [True])
                self.assertEqual(code, 2, row)
                self.assertFalse(row["reuse_allowed"])
                self.assertEqual(row["execution_count_increment"], 0)
                self.assertEqual(list(destination.glob("*/pending.json")), [])
                self.assertEqual(list(destination.glob("*/evidence.json")), [])
                self.assertEqual((self.root / (kind + "-target")).read_bytes(), b"unchanged")

    def test_staged_bundles_execute_fixed_target_in_fresh_processes(self):
        for target in ("codex", "claude"):
            with self.subTest(target=target):
                artifact = self.root / ("artifact-" + target)
                stage = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/release/stage_plugin.py"),
                                        "--target", target, "--output", str(artifact)],
                                       capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
                self.assertEqual(stage.returncode, 0, stage.stderr)
                runtime = artifact / "plugins/sulde/runtime" if target == "codex" else artifact
                selected = copy.deepcopy(self.plan)
                selected["argv"][3] = str(runtime / "scripts/kb/sealed_projection_driver.py")
                selected.update(project_root=str(self.root), evidence_dir=str(self.root / ("evidence-" + target)))
                path = self.root / ("plan-" + target + ".json")
                path.write_bytes(sealed.canonical(selected))
                command = [sys.executable, "-B", str(runtime / "scripts/kb/test-evidence.py"), "run", "--plan-file", str(path)]
                first, second = [subprocess.run(command, cwd=runtime, capture_output=True, text=True,
                                 encoding="utf-8", errors="replace", timeout=30) for _ in range(2)]
                for result in (first, second):
                    self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
                original, reused = json.loads(first.stdout), json.loads(second.stdout)
                self.assertFalse(original["reused"])
                self.assertTrue(reused["reused"])
                self.assertEqual(original["run_id"], reused["run_id"])
                self.assertEqual(original["restricted_reuse"]["preflight"], sealed._PROOF)
                for source in original["runtime_inputs"]:
                    self.assertEqual(source["sha256"], sealed.sha((runtime / source["path"]).read_bytes()))
                # Only the new platform dependency changes in this disposable
                # bundle. A fresh process must not repeatedly return a receipt
                # that the evidence consumer correctly rejects as stale.
                adapter = (runtime / "scripts/kb/sealed_projection.py").read_bytes()
                rules = runtime / "scripts/kb/platform_runtime.py"
                rules.write_bytes(rules.read_bytes() + b"\n# isolated platform rules drift\n")
                changed = subprocess.run(command, cwd=runtime, capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=30)
                self.assertEqual(changed.returncode, 0, changed.stderr + changed.stdout)
                current = json.loads(changed.stdout)
                self.assertFalse(current["reused"])
                self.assertNotEqual(current["run_id"], original["run_id"])
                self.assertNotEqual(current["sealed_key"], original["sealed_key"])
                self.assertEqual((runtime / "scripts/kb/sealed_projection.py").read_bytes(), adapter)
                self.assertEqual(next(row["sha256"] for row in current["runtime_inputs"]
                    if row["path"] == "scripts/kb/platform_runtime.py"), sealed.sha(rules.read_bytes()))
                validator = runtime / "scripts/kb/verification_plan.py"
                validator.write_bytes(validator.read_bytes() + b"\n# isolated validator drift\n")
                changed_again = subprocess.run(command, cwd=runtime, capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=30)
                self.assertEqual(changed_again.returncode, 0, changed_again.stderr + changed_again.stdout)
                validated = json.loads(changed_again.stdout)
                self.assertFalse(validated["reused"])
                self.assertNotEqual(validated["run_id"], current["run_id"])
                self.assertNotEqual(validated["sealed_key"], current["sealed_key"])
                self.assertEqual(validated["validator_sha256"], sealed.sha(validator.read_bytes()))
                self.assertFalse(any(runtime.rglob("*.pyc")))


if __name__ == "__main__":
    unittest.main()
