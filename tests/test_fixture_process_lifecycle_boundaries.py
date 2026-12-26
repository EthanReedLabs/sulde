"""Owned-process controls and OS-boundary failures for disposable test hosts."""
from __future__ import annotations

import errno
import importlib.util
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "release"))

# A task capture can run these exact assertions against the frozen source file.
# This selects real source, never a substitute implementation of finish().
source = os.environ.get("T01_FIXTURE_SOURCE")
if source:
    spec = importlib.util.spec_from_file_location("fixture_process_lifecycle", source)
    lifecycle = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = lifecycle
    spec.loader.exec_module(lifecycle)
else:
    import fixture_process_lifecycle as lifecycle


@unittest.skipUnless(os.name == "posix", "fixture process groups require POSIX")
class FixtureProcessLifecycleBoundaryTests(unittest.TestCase):
    def _process(self, group=2_000_000_000):
        return SimpleNamespace(pid=group, _sulde_fixture_group=group,
                               _sulde_fixture_closed=False, poll=mock.Mock(return_value=0))

    def _permission_failure(self, index, expected):
        process = self._process()
        denied = PermissionError(errno.EPERM, "injected group permission failure")
        effects = [None] * index + [denied]
        with mock.patch.object(lifecycle.os, "killpg", side_effect=effects) as boundary:
            with self.assertRaises(PermissionError) as raised:
                lifecycle.finish_fixture_process_group(process)
        self.assertIs(raised.exception, denied)
        self.assertEqual(raised.exception.errno, errno.EPERM)
        self.assertFalse(process._sulde_fixture_closed)
        self.assertEqual(boundary.call_args_list,
                         [mock.call(process.pid, action) for action in expected])

    def test_first_probe_eperm_is_unknown_and_not_closed(self):
        self._permission_failure(0, [0])

    def test_polling_probe_eperm_is_unknown_and_not_closed(self):
        self._unconfirmed_post_signal_probe(False)

    def test_signal_eperm_is_unknown_and_not_closed(self):
        self._permission_failure(1, [0, signal.SIGTERM])

    def _unconfirmed_post_signal_probe(self, visible_again):
        process = self._process()
        denied = PermissionError(errno.EPERM, "first injected group permission failure")
        later = None if visible_again else PermissionError(errno.EPERM, "later permission failure")
        with mock.patch.object(lifecycle.os, "killpg", side_effect=[None, None, denied, later]) as boundary, \
                mock.patch.object(lifecycle.time, "monotonic", side_effect=[0, 1, 3]), \
                mock.patch.object(lifecycle.time, "sleep") as sleep:
            with self.assertRaises(PermissionError) as raised:
                lifecycle.finish_fixture_process_group(process)
        self.assertIs(raised.exception, denied)
        self.assertFalse(process._sulde_fixture_closed)
        self.assertEqual(boundary.call_args_list,
                         [mock.call(process.pid, action) for action in (0, signal.SIGTERM, 0, 0)])
        sleep.assert_called_once_with(0.02)

    def test_eperm_then_visible_group_cannot_escalate_without_confirming_absence(self):
        self._unconfirmed_post_signal_probe(True)

    def test_post_term_transient_eperm_requires_esrch_before_closed(self):
        process = self._process()
        denied = PermissionError(errno.EPERM, "injected group permission failure")
        absent = ProcessLookupError(errno.ESRCH, "injected missing group")
        with mock.patch.object(lifecycle.os, "killpg", side_effect=[None, None, denied, absent]) as boundary, \
                mock.patch.object(lifecycle.time, "monotonic", side_effect=[0, 1]), \
                mock.patch.object(lifecycle.time, "sleep") as sleep:
            lifecycle.finish_fixture_process_group(process)
        self.assertTrue(process._sulde_fixture_closed)
        self.assertEqual(boundary.call_args_list,
                         [mock.call(process.pid, action) for action in (0, signal.SIGTERM, 0, 0)])
        sleep.assert_called_once_with(0.02)

    def test_post_kill_transient_eperm_requires_esrch_before_closed(self):
        process = self._process()
        denied = PermissionError(errno.EPERM, "injected group permission failure")
        absent = ProcessLookupError(errno.ESRCH, "injected missing group")
        actions = (0, signal.SIGTERM, 0, 0, signal.SIGKILL, 0, 0)
        effects = [None, None, None, None, None, denied, absent]
        with mock.patch.object(lifecycle.os, "killpg", side_effect=effects) as boundary, \
                mock.patch.object(lifecycle.time, "monotonic", side_effect=[0, 4, 4, 5]), \
                mock.patch.object(lifecycle.time, "sleep") as sleep:
            lifecycle.finish_fixture_process_group(process)
        self.assertTrue(process._sulde_fixture_closed)
        self.assertEqual(boundary.call_args_list,
                         [mock.call(process.pid, action) for action in actions])
        sleep.assert_called_once_with(0.02)

    def test_unowned_invalid_and_callers_group_are_rejected_before_os_boundary(self):
        cases = [SimpleNamespace(pid=os.getpgrp()), self._process(0), self._process(1),
                 self._process(os.getpgrp()), self._process()]
        cases[-1]._sulde_fixture_group -= 1
        for process in cases:
            with self.subTest(group=getattr(process, "_sulde_fixture_group", None)):
                with mock.patch.object(lifecycle.os, "killpg") as boundary:
                    with self.assertRaisesRegex(AssertionError, "non-isolated"):
                        lifecycle.finish_fixture_process_group(process)
                    boundary.assert_not_called()

    def test_esrch_confirms_absence_and_successful_repeat_sends_nothing(self):
        process = self._process()
        absent = ProcessLookupError(errno.ESRCH, "injected missing group")
        with mock.patch.object(lifecycle.os, "killpg", side_effect=absent) as boundary:
            lifecycle.finish_fixture_process_group(process)
        self.assertTrue(process._sulde_fixture_closed)
        self.assertEqual(boundary.call_args_list, [mock.call(process.pid, 0)] * 2)
        with mock.patch.object(lifecycle.os, "killpg") as boundary:
            lifecycle.finish_fixture_process_group(process)
            boundary.assert_not_called()

    def _bounded_shutdown(self, disappears):
        process = self._process()
        actions = [0, signal.SIGTERM, 0, 0, signal.SIGKILL, 0, 0]
        effects = [None] * len(actions)
        if disappears:
            effects[-1] = ProcessLookupError(errno.ESRCH, "injected missing group")
        with mock.patch.object(lifecycle.os, "killpg", side_effect=effects) as boundary, \
                mock.patch.object(lifecycle.time, "monotonic", side_effect=[0, 4, 4, 8]), \
                mock.patch.object(lifecycle.time, "sleep") as sleep:
            if disappears:
                lifecycle.finish_fixture_process_group(process)
            else:
                with self.assertRaisesRegex(AssertionError, "survived bounded shutdown"):
                    lifecycle.finish_fixture_process_group(process)
            sleep.assert_not_called()
        self.assertEqual(boundary.call_args_list,
                         [mock.call(process.pid, action) for action in actions])
        self.assertEqual(process._sulde_fixture_closed, disappears)

    def test_term_survival_escalates_to_kill_and_confirms_absence(self):
        self._bounded_shutdown(True)

    def test_final_unconfirmed_survival_is_bounded_and_not_closed(self):
        self._bounded_shutdown(False)

    def _owned_snapshot(self, owned, ready):
        """Read only this invocation's held PIDs; diagnostics never mask finish."""
        pids = [owned.pid]
        if ready is not None:
            pids.append(ready["child"]["pid"])
        rows = []
        for pid in pids:
            row = dict(pid=pid)
            for name, operation in (("pgid", os.getpgid), ("sid", os.getsid)):
                try:
                    row[name] = operation(pid)
                except OSError as error:
                    row[name + "_errno"] = error.errno
            try:
                os.kill(pid, 0)
                row["pid_probe"] = "success"
            except OSError as error:
                row["pid_probe_errno"] = error.errno
            rows.append(row)
        return dict(monotonic=time.monotonic(), processes=rows,
                    kernel_release=os.uname().release, kernel_version=os.uname().version)

    def _real_orphan(self, ignore_term):
        child = ("import json, os, signal, time; "
                 + ("signal.signal(signal.SIGTERM, signal.SIG_IGN); " if ignore_term else "")
                 + "print(json.dumps(dict(pid=os.getpid(), pgid=os.getpgrp(), sid=os.getsid(0))), flush=True); "
                   "time.sleep(60)")
        leader = ("import json, os, subprocess, sys; "
                  "child=subprocess.Popen([sys.executable, '-B', '-c', sys.argv[1]], "
                  "stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, "
                  "encoding='utf-8', errors='replace'); "
                  "ready=json.loads(child.stdout.readline()); child.stdout.close(); "
                  "print(json.dumps(dict(pid=os.getpid(), pgid=os.getpgrp(), sid=os.getsid(0), child=ready)), flush=True)")
        events = []
        real_killpg = os.killpg
        with subprocess.Popen([sys.executable, "-B", "-c", "import time; time.sleep(60)"],
                              start_new_session=True) as unrelated:
            try:
                with lifecycle.start_fixture_process([sys.executable, "-B", "-c", leader, child],
                        stdout=subprocess.PIPE, text=True, encoding="utf-8", errors="replace") as owned:
                    ready = primary = cleanup_error = None
                    finish_attempted = False
                    try:
                        output, _ = owned.communicate(timeout=5)
                        ready = json.loads(output)
                        self.assertEqual(owned.returncode, 0)
                        self.assertEqual(ready["pid"], owned.pid)
                        self.assertEqual(ready["pgid"], owned.pid)
                        self.assertEqual(ready["sid"], owned.pid)
                        self.assertEqual(ready["child"]["pgid"], owned.pid)
                        self.assertEqual(ready["child"]["sid"], owned.pid)
                        self.assertEqual(os.getpgid(ready["child"]["pid"]), owned.pid)

                        def observed(group, action):
                            row = dict(monotonic=time.monotonic(), group=group,
                                       phase={0: "probe", signal.SIGTERM: "TERM", signal.SIGKILL: "KILL"}[action],
                                       leader_returncode=owned.poll())
                            try:
                                return real_killpg(group, action)
                            except OSError as error:
                                row["errno"] = error.errno
                                row["owned_snapshot"] = self._owned_snapshot(owned, ready)
                                raise
                            finally:
                                events.append(row)

                        with mock.patch.object(lifecycle.os, "killpg", side_effect=observed):
                            finish_attempted = True
                            lifecycle.finish_fixture_process_group(owned)
                        self.assertTrue(owned._sulde_fixture_closed)
                        with self.assertRaises(ProcessLookupError):
                            real_killpg(owned.pid, 0)
                        self.assertIsNone(unrelated.poll())
                        sent = [event["phase"] for event in events if event["phase"] != "probe"]
                        self.assertEqual(sent, ["TERM", "KILL"] if ignore_term else ["TERM"])
                        with mock.patch.object(lifecycle.os, "killpg") as boundary:
                            lifecycle.finish_fixture_process_group(owned)
                            boundary.assert_not_called()
                    except BaseException as error:
                        primary = error
                        raise
                    finally:
                        # A failed finish is unresolved. Do not replay it in teardown.
                        # Setup failures still get one cleanup attempt for the held group.
                        if not finish_attempted:
                            try:
                                lifecycle.finish_fixture_process_group(owned)
                            except BaseException as error:
                                cleanup_error = error
                        print("T01_PROCESS_OBSERVATION " + json.dumps(dict(
                            caller_pgid=os.getpgrp(), source=str(Path(lifecycle.__file__).resolve()),
                            ignore_term=ignore_term, ready=ready,
                            unrelated_pid=unrelated.pid, unrelated_alive=unrelated.poll() is None,
                            closed=owned._sulde_fixture_closed, finish_attempted=finish_attempted,
                            primary=None if primary is None else dict(error=type(primary).__name__,
                                errno=getattr(primary, "errno", None), detail=str(primary)),
                            cleanup=None if cleanup_error is None else dict(error=type(cleanup_error).__name__,
                                errno=getattr(cleanup_error, "errno", None), detail=str(cleanup_error)),
                            final_snapshot=self._owned_snapshot(owned, ready), events=events)), flush=True)
                        if cleanup_error is not None and primary is None:
                            raise cleanup_error
            finally:
                unrelated.terminate()
                unrelated.wait(timeout=5)

    def test_real_exited_leader_child_and_unrelated_group(self):
        self._real_orphan(False)

    @unittest.skipUnless(os.environ.get("T01_ORPHAN_DIAGNOSTIC") == "1",
                         "explicit T01_ORPHAN_DIAGNOSTIC=1 diagnostic only")
    def test_orphan_probe_bounded_diagnostic_stops_at_first_error(self):
        # One finite diagnostic batch with failure-time PID/group comparison.
        # Each sample owns new processes; _real_orphan re-raises the first error.
        for sample in range(1, 5):
            print("T01_DIAGNOSTIC_SAMPLE " + json.dumps(dict(sample=sample, maximum=4)), flush=True)
            self._real_orphan(False)

    def test_real_term_ignoring_child_requires_kill(self):
        self._real_orphan(True)

    def test_startup_primary_and_os_permission_cleanup_error_release_other_resources(self):
        import native_advisory_canary as native
        with tempfile.TemporaryDirectory() as temporary:
            isolated = Path(temporary).resolve() / "isolated"
            codex_home = isolated / "codex"
            codex_home.mkdir(parents=True)
            config = codex_home / "config.toml"
            config.write_bytes(b"# original fixture config\n")
            environment = {"CODEX_HOME": str(codex_home), "SULDE_HOME": str(isolated / "sulde")}
            host = native.NativeCanary("fixture", isolated, environment)
            server = native.http.server.ThreadingHTTPServer(("127.0.0.1", 0), host.response_handler())
            primary = native.NativeCanaryError("startup failed")
            denied = PermissionError(errno.EPERM, "injected group permission failure")
            with lifecycle.start_fixture_process([sys.executable, "-B", "-c", "pass"],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                    encoding="utf-8", errors="replace") as owned:
                owned.wait(timeout=5)
                try:
                    with mock.patch.object(native.http.server, "ThreadingHTTPServer", return_value=server), \
                            mock.patch.object(native, "start_fixture_process", return_value=owned), \
                            mock.patch.object(host, "rpc", side_effect=primary), \
                            mock.patch.object(lifecycle.os, "killpg", side_effect=denied) as boundary:
                        with self.assertRaises(native.NativeCanaryError) as raised:
                            with host.start():
                                self.fail("startup cannot succeed")
                    self.assertIs(raised.exception, primary)
                    self.assertEqual(primary.cleanup_errors, [dict(stage="process", error="PermissionError",
                                                                  detail=str(denied))])
                    self.assertEqual(boundary.call_args_list, [mock.call(owned.pid, 0)])
                    self.assertFalse(owned._sulde_fixture_closed)
                    self.assertEqual(config.read_bytes(), b"# original fixture config\n")
                    self.assertTrue(owned.stdin.closed)
                    self.assertTrue(owned.stdout.closed)
                    self.assertEqual(server.fileno(), -1)
                    self.assertTrue(server._BaseServer__is_shut_down.is_set())
                    self.assertFalse(host._reader.is_alive())
                    print("T01_CLEANUP_OBSERVATION " + json.dumps(dict(
                        primary=type(primary).__name__, cleanup_errors=primary.cleanup_errors,
                        closed=owned._sulde_fixture_closed, streams_closed=True, http_closed=True,
                        reader_alive=False)), flush=True)
                finally:
                    lifecycle.finish_fixture_process_group(owned)
                    server.server_close()
