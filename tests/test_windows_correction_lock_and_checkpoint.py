"""Cross-platform tests for correction_lock and prediction_checkpoint (Windows + POSIX)."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from sulde.loader import load_runtime_module
from sulde.platform import runtime as platform_runtime
from sulde.platform.correction_lock import correction_lock, exclusive_store_lock
from sulde.platform.runtime import PlatformUnavailable

ROOT = Path(__file__).resolve().parents[1]

for _mod in (
    "engineering_contract",
    "platform_runtime",
    "execution_judgment",
    "incremental_facts",
    "requirement_projection",
    "goal_feedback",
    "requirement_evidence",
    "pipe_readiness",
    "task_context",
    "prediction_checkpoint",
):
    load_runtime_module(f"scripts/kb/{_mod}.py", name=_mod)
if os.name == "nt":
    load_runtime_module("scripts/kb/windows_secure_store.py", name="windows_secure_store")
    load_runtime_module("scripts/kb/windows_source_io.py", name="windows_source_io")

from engineering_contract import EvaluationBudget, task_binding
import prediction_checkpoint as pc
from requirement_evidence import workspace_key


def _isolated_env(root: Path, *, pythonpath: Path | None = None) -> dict[str, str]:
    env = {
        **os.environ,
        "SULDE_HOME": str(root / "_sulde_home"),
        "SULDE_KB_HOME": str(root / "_sulde_kb"),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if pythonpath is not None:
        env["PYTHONPATH"] = str(pythonpath)
    else:
        env.pop("PYTHONPATH", None)
    return env


class DescribeCapabilityTests(unittest.TestCase):
    def test_live_describe_cli_exposes_available_prediction_and_lock_backends(self) -> None:
        with tempfile.TemporaryDirectory(prefix="describe-cli-") as tmp:
            root = Path(tmp).resolve()
            done = subprocess.run(
                [sys.executable, "-S", "-B", str(ROOT / "scripts/kb/engineering_entry.py"), "query", "describe"],
                cwd=root,
                env=_isolated_env(root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
            )
            self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
            body = json.loads(done.stdout)
            payload = body["payload"]
            self.assertFalse(payload["business_authority"])
            caps = payload["platform"]["capabilities"]
            expected_backend = "windows" if os.name == "nt" else "posix"
            expected_reason = "pinned_win32_backend" if os.name == "nt" else "descriptor_backend"
            for op in ("prediction_checkpoint", "correction_lock"):
                self.assertEqual(caps[op]["status"], "available")
                self.assertEqual(caps[op]["backend"], expected_backend)
                self.assertEqual(caps[op]["reason"], expected_reason)
                self.assertFalse(caps[op]["business_authority"])
            if sys.platform != "darwin" or sys.version_info[:2] != (3, 10):
                self.assertEqual(caps["sealed_projection"]["status"], "unavailable")
                self.assertEqual(caps["sealed_projection"]["reason"], "adapter_is_macos_cpython310_only")

    def test_sealed_projection_remains_darwin_cpython310_only(self) -> None:
        win_facts = {
            "os_name": "nt", "platform": "win32", "python": [3, 12],
            "implementation": "cpython", "flags": [], "dir_fd": False,
            "no_window": 0x08000000, "killpg": False,
        }
        linux_facts = {
            "os_name": "posix", "platform": "linux", "python": [3, 10],
            "implementation": "cpython", "flags": ["O_DIRECTORY", "O_NOFOLLOW", "O_NONBLOCK"],
            "dir_fd": True, "no_window": None, "killpg": True,
        }
        mac310_facts = {**linux_facts, "platform": "darwin"}
        self.assertEqual(platform_runtime.classify("sealed_projection", facts=win_facts)["status"], "unavailable")
        self.assertEqual(platform_runtime.classify("sealed_projection", facts=linux_facts)["status"], "unavailable")
        mac_res = platform_runtime.classify("sealed_projection", facts=mac310_facts)
        self.assertEqual((mac_res["status"], mac_res["backend"]), ("available", "macos-cpython310"))


class CorrectionLockTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="corr-lock-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def test_exclusive_acquire_release_reacquire_and_zero_handle_leak(self) -> None:
        rel = ".ai-workspace/lock-store"
        with correction_lock(self.root, rel) as (directory, handle):
            self.assertFalse(handle.closed)
            self.assertGreaterEqual(handle.fileno(), 0)
            if os.name == "nt":
                self.assertEqual(directory.path, self.root / rel)
                self.assertTrue(directory.handles)
            else:
                self.assertIsInstance(directory, int)
        self.assertTrue(handle.closed)
        if os.name == "nt":
            self.assertEqual(directory.handles, [])
        self.assertTrue((self.root / rel / ".guard.lock").is_file())
        with correction_lock(self.root, rel) as (_dir2, handle2):
            self.assertFalse(handle2.closed)
        self.assertTrue(handle2.closed)

    def test_concurrent_contention_same_process_thread_and_subprocess(self) -> None:
        rel = ".ai-workspace/contended-store"
        probe_code = (
            "import sys\n"
            "from pathlib import Path\n"
            "from sulde.platform.correction_lock import correction_lock\n"
            "try:\n"
            "    with correction_lock(Path(sys.argv[1]), sys.argv[2]):\n"
            "        print('LOCK_ACQUIRED')\n"
            "except BlockingIOError:\n"
            "    print('LOCK_BUSY')\n"
        )
        thread_errors: list[BaseException] = []

        def worker() -> None:
            try:
                with correction_lock(self.root, rel):
                    pass
            except BaseException as exc:
                thread_errors.append(exc)

        with correction_lock(self.root, rel):
            started = time.monotonic()
            with self.assertRaises(BlockingIOError):
                with correction_lock(self.root, rel):
                    pass
            self.assertLess(time.monotonic() - started, 1.0)

            t = threading.Thread(target=worker)
            t.start()
            t.join(timeout=5)
            self.assertEqual(len(thread_errors), 1)
            self.assertIsInstance(thread_errors[0], BlockingIOError)

            sub = subprocess.run(
                [sys.executable, "-B", "-c", probe_code, str(self.root), rel],
                env=_isolated_env(self.root, pythonpath=ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
            self.assertEqual(sub.returncode, 0, sub.stderr + sub.stdout)
            self.assertEqual(sub.stdout.strip(), "LOCK_BUSY")

        after = subprocess.run(
            [sys.executable, "-B", "-c", probe_code, str(self.root), rel],
            env=_isolated_env(self.root, pythonpath=ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        self.assertEqual(after.returncode, 0, after.stderr + after.stdout)
        self.assertEqual(after.stdout.strip(), "LOCK_ACQUIRED")

    def test_rejects_traversal_reserved_names_directory_and_symlinks(self) -> None:
        for bad_dir, bad_leaf in (
            ("../escape", ".guard.lock"),
            ("/abs/path", ".guard.lock"),
            ("a\\b", ".guard.lock"),
            ("ok", "../escape.lock"),
            ("ok", "CON"),
            ("ok", "bad."),
        ):
            with self.subTest(rel_dir=bad_dir, lock_name=bad_leaf):
                with self.assertRaises((ValueError, PermissionError)):
                    with exclusive_store_lock(self.root, bad_dir, bad_leaf):
                        pass

        # A directory planted at the lock leaf must fail closed.
        dir_leaf_store = self.root / "dir-leaf-store"
        (dir_leaf_store / ".guard.lock").mkdir(parents=True)
        with self.assertRaises(OSError):
            with correction_lock(self.root, "dir-leaf-store", create=False):
                pass

        # Symlink leaf and symlink ancestor must fail closed without modifying target.
        other = self.root / "other.txt"
        other.write_bytes(b"untouched")
        sym_dir = self.root / "symlink-store"
        sym_dir.mkdir()
        (sym_dir / ".guard.lock").symlink_to(other)
        with self.assertRaises(OSError):
            with correction_lock(self.root, "symlink-store", create=False):
                pass
        self.assertEqual(other.read_bytes(), b"untouched")

        outside = self.root / "real-outside"
        outside.mkdir()
        (self.root / "linked-dir").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(OSError):
            with correction_lock(self.root, "linked-dir/sub"):
                pass
        self.assertFalse((outside / "sub").exists())

    def test_rejects_hardlink_lock_leaf(self) -> None:
        hl_dir = self.root / "hardlink-store"
        hl_dir.mkdir()
        other = self.root / "other.txt"
        other.write_bytes(b"linked")
        try:
            os.link(other, hl_dir / ".guard.lock")
        except PermissionError:
            self.skipTest("host refuses hardlink fixture; verified on POSIX and unsandboxed Windows")
        with self.assertRaises(PermissionError):
            with correction_lock(self.root, "hardlink-store", create=False):
                pass

    def test_fails_closed_when_backend_unavailable_and_releases_on_body_error(self) -> None:
        unavailable_facts = {
            "os_name": "posix", "platform": "linux", "python": [3, 12],
            "implementation": "cpython", "flags": [], "dir_fd": False,
            "no_window": None, "killpg": True,
        }
        with mock.patch.object(platform_runtime, "runtime_facts", return_value=unavailable_facts):
            with self.assertRaises(PlatformUnavailable):
                with correction_lock(self.root, "never-created"):
                    pass
        self.assertFalse((self.root / "never-created").exists())

        rel = ".ai-workspace/error-recovery"
        captured_handle = None
        captured_dir = None
        with self.assertRaisesRegex(RuntimeError, "simulated writer failure"):
            with correction_lock(self.root, rel) as (directory, handle):
                captured_dir = directory
                captured_handle = handle
                raise RuntimeError("simulated writer failure")
        self.assertTrue(captured_handle.closed)
        if os.name == "nt":
            self.assertEqual(captured_dir.handles, [])
        with correction_lock(self.root, rel) as (_d, h2):
            self.assertFalse(h2.closed)


class PredictionCheckpointCrossPlatformTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="pred-xplat-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        for name in ("a.py", "b.py", "c.py", "basis.py"):
            (self.root / name).write_text("VALUE = 1\n", encoding="utf-8")
        for args in (
            ["init", "-q"],
            ["add", "."],
            ["-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-qm", "base"],
        ):
            subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True)
        self.oid = subprocess.check_output(
            ["git", "-C", str(self.root), "rev-parse", "HEAD"],
            text=True,
            encoding="utf-8",
            errors="replace",
        ).strip()
        self.binding = task_binding(
            project_key="project",
            workspace_key=workspace_key(self.root),
            task_id="xplat-task",
            task_version="1",
            definition_sha256="b" * 64,
            caller_instance="xplat-run",
            adapter="test",
        )
        self.definition = {
            "baseline": self.oid,
            "timing": "before_change",
            "expectations": [
                {"path": "a.py", "role": "required_change", "due_node": "after_logical_change_complete"},
                {"path": "b.py", "role": "conditional_change", "due_node": "after_logical_change_complete"},
                {"path": "basis.py", "role": "basis_only", "due_node": "after_logical_change_complete"},
            ],
        }

    def _budget(self) -> EvaluationBudget:
        return EvaluationBudget(time.monotonic() + 5)

    def _record(self, op: str, data: dict, request_id: str, expected_revision: int) -> dict:
        return pc.record(
            self.root,
            self.binding,
            op,
            {"request_id": request_id, "expected_revision": expected_revision, "data": data},
            self._budget(),
        )

    def test_full_lifecycle_open_checkpoint_judgment_feedback_revise_close(self) -> None:
        r1 = self._record("prediction", {"action": "open", "definition": self.definition}, "req-open", 0)
        self.assertEqual(r1["revision"], 1)
        self.assertTrue(r1["persisted"])

        (self.root / "a.py").write_text("VALUE = 2\n", encoding="utf-8")
        r2 = self._record(
            "checkpoint",
            {"prediction_version": 1, "trigger": "after_logical_change_complete"},
            "req-cp1",
            1,
        )
        self.assertEqual(r2["revision"], 2)
        self.assertEqual(r2["payload"]["status"], "checked")
        self.assertEqual(r2["payload"]["suggestion"], "as_predicted")

        r3 = self._record(
            "judgment",
            {
                "checkpoint_sha256": r2["sha256"],
                "disposition": "accept",
                "reason": "Scoped change matches prediction.",
            },
            "req-judge",
            2,
        )
        self.assertEqual(r3["revision"], 3)
        self.assertEqual(r3["payload"]["evidence_status"], "agent_statement")

        evidence = self.root / "probe-outcome.json"
        evidence.write_text('{"passed":true}\n', encoding="utf-8")
        r4 = self._record(
            "feedback-outcome",
            {
                "checkpoint_sha256": r2["sha256"],
                "references": [
                    {
                        "path": evidence.name,
                        "sha256": hashlib.sha256(evidence.read_bytes()).hexdigest(),
                    }
                ],
            },
            "req-outcome",
            3,
        )
        self.assertEqual(r4["revision"], 4)
        self.assertEqual(r4["payload"]["evidence_status"], "referenced_not_independently_verified")

        revised_def = {
            **self.definition,
            "expectations": [
                *self.definition["expectations"],
                {"path": "c.py", "role": "required_change", "due_node": "after_logical_change_complete"},
            ],
        }
        r5 = self._record("prediction", {"action": "revise", "definition": revised_def}, "req-revise", 4)
        self.assertEqual(r5["revision"], 5)
        self.assertEqual(r5["payload"]["version"], 2)

        (self.root / "c.py").write_text("VALUE = 2\n", encoding="utf-8")
        r6 = self._record(
            "checkpoint",
            {"prediction_version": 2, "trigger": "after_logical_change_complete"},
            "req-cp2",
            5,
        )
        self.assertEqual(r6["revision"], 6)
        self.assertEqual(r6["payload"]["prediction_version"], 2)
        self.assertEqual(r6["payload"]["suggestion"], "as_predicted")

        r7 = self._record("prediction", {"action": "close"}, "req-close", 6)
        self.assertEqual(r7["revision"], 7)

        history = pc.rows(self.root, self.binding, self._budget())
        self.assertEqual([row["revision"] for row in history], [1, 2, 3, 4, 5, 6, 7])
        self.assertEqual(pc.state(history)["status"], "closed")
        for idx in range(1, len(history)):
            self.assertEqual(history[idx]["previous_sha256"], history[idx - 1]["sha256"])

        with self.assertRaisesRegex(ValueError, "closed predictions cannot revive"):
            self._record("prediction", {"action": "revise", "definition": revised_def}, "req-revive", 7)

    def test_idempotency_identity_conflict_cas_conflict_lock_busy_and_failed_write_recovery(self) -> None:
        opened = self._record("prediction", {"action": "open", "definition": self.definition}, "req-open", 0)
        replayed = self._record("prediction", {"action": "open", "definition": self.definition}, "req-open", 0)
        self.assertEqual(replayed, opened)

        with self.assertRaisesRegex(ValueError, "request identity conflict"):
            self._record("prediction", {"action": "close"}, "req-open", 1)

        with self.assertRaisesRegex(ValueError, "prediction CAS conflict"):
            self._record("prediction", {"action": "close"}, "req-stale-cas", 0)

        store_rel = pc._store(self.root, self.binding)
        with correction_lock(self.root, store_rel):
            with self.assertRaises(BlockingIOError):
                self._record("prediction", {"action": "close"}, "req-while-locked", 1)
        self.assertEqual(len(pc.rows(self.root, self.binding, self._budget())), 1)

        with mock.patch.object(os, "fsync", side_effect=OSError("injected disk error")):
            with self.assertRaises(OSError):
                self._record("prediction", {"action": "close"}, "req-fail-disk", 1)

        store_dir = self.root / store_rel
        stray_temps = [p.name for p in store_dir.iterdir() if p.name.startswith((".publish-", ".pending-"))]
        self.assertEqual(stray_temps, [])
        self.assertEqual(len(pc.rows(self.root, self.binding, self._budget())), 1)

        closed = self._record("prediction", {"action": "close"}, "req-close-recover", 1)
        self.assertEqual(closed["revision"], 2)
        self.assertEqual(pc.state(pc.rows(self.root, self.binding, self._budget()))["status"], "closed")

    @unittest.skipUnless(os.name == "nt", "Windows Directory.verify_bytes + flush replay confirmation")
    def test_windows_idempotency_replay_verifies_bytes_and_flushes_directory(self) -> None:
        import windows_secure_store as wss

        opened = self._record("prediction", {"action": "open", "definition": self.definition}, "req-win-dup", 0)
        original_flush = wss.Directory.flush
        flush_calls = 0

        def failing_flush(directory_self) -> None:
            nonlocal flush_calls
            flush_calls += 1
            raise OSError("injected post-rename flush failure")

        with mock.patch.object(wss.Directory, "flush", failing_flush):
            with self.assertRaisesRegex(OSError, "post-rename flush"):
                self._record("prediction", {"action": "open", "definition": self.definition}, "req-win-dup", 0)
        self.assertGreaterEqual(flush_calls, 1)

        confirmed_flushes = 0

        def counting_flush(directory_self) -> None:
            nonlocal confirmed_flushes
            confirmed_flushes += 1
            original_flush(directory_self)

        with mock.patch.object(wss.Directory, "flush", counting_flush):
            replayed = self._record("prediction", {"action": "open", "definition": self.definition}, "req-win-dup", 0)
        self.assertEqual(replayed, opened)
        self.assertGreaterEqual(confirmed_flushes, 1)
        self.assertEqual(len(pc.rows(self.root, self.binding, self._budget())), 1)

    def test_isolated_cli_record_and_query_under_minus_s(self) -> None:
        entry = ROOT / "scripts/kb/engineering_entry.py"
        env = _isolated_env(self.root)

        def run_cli(action: str, op: str, params: dict) -> dict:
            done = subprocess.run(
                [
                    sys.executable, "-S", "-B", str(entry),
                    action, op, "--root", str(self.root),
                    "--input-json", json.dumps(params),
                ],
                cwd=self.root,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
            )
            self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
            return json.loads(done.stdout)["payload"]

        opened = run_cli(
            "record",
            "prediction",
            {
                "binding": self.binding,
                "request_id": "cli-open",
                "expected_revision": 0,
                "data": {"action": "open", "definition": self.definition},
            },
        )
        self.assertEqual(opened["revision"], 1)
        self.assertTrue(opened["persisted"])

        (self.root / "a.py").write_text("VALUE = 99\n", encoding="utf-8")
        checked = run_cli(
            "query",
            "checkpoint",
            {
                "binding": self.binding,
                "prediction_version": 1,
                "trigger": "after_logical_change_complete",
            },
        )
        self.assertEqual(checked["status"], "checked")
        self.assertEqual(checked["suggestion"], "as_predicted")
        self.assertFalse(checked["persisted"])

        receipt = run_cli(
            "query",
            "receipt",
            {"binding": self.binding, "domain": "prediction-v2", "request_id": "cli-open"},
        )
        self.assertEqual(receipt["status"], "recorded")
        self.assertEqual(receipt["receipt"]["sha256"], opened["sha256"])


if __name__ == "__main__":
    unittest.main()
