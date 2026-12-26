"""Managed-run observation without policy authority or legacy ledger access."""
from __future__ import annotations

import hashlib
import importlib
import json
import os
from pathlib import Path
from queue import Empty, Full, Queue
import subprocess
import stat
import sys
import threading
import time
from types import SimpleNamespace


def _load_sibling(name: str, script: str | None = None):
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name != name or name in sys.modules:
            raise
        loader = sys.modules.get("sulde.loader") or importlib.import_module("sulde.loader")
        return loader.load_module(Path(__file__).resolve().with_name(script or f"{name}.py"), name=name)

try:
    from sulde.advisory.guardian import GUIDANCE, observe
    from sulde.loader import load_runtime_module as _load_runtime_module
except ImportError:
    import sulde_paths as _bootstrap  # noqa: F401
    from sulde.advisory.guardian import GUIDANCE, observe
    from sulde.loader import load_runtime_module as _load_runtime_module

split_command_template = _load_runtime_module(
    "scripts/kb/command_template.py", name="command_template"
).split_command_template
_stream_verdict = _load_sibling("stream_verdict", "stream_verdict.py")


def _update_final_message(current: str, line: str, provider: str, delta_chunks: list[str]) -> str:
    try:
        record = json.loads(line)
    except (ValueError, TypeError):
        return current
    if not isinstance(record, dict):
        return current
    if provider == "agy":
        delta = _stream_verdict.extract_stream_delta_text(record)
        if delta:
            delta_chunks.append(delta)
    extracted = _stream_verdict.extract_stream_result_text(record, provider=provider)
    if extracted is not None:
        return extracted
    if provider == "agy" and (record.get("event") or record.get("type")) == "result" and delta_chunks:
        return "".join(delta_chunks)
    return current


def active_legacy_processes(root, slug):
    """Best-effort detection of a still-running legacy directory-lock owner.

    Legacy locks have no PID metadata. Recognizable live processes are a real
    duplicate-execution conflict; an empty/stale directory alone is not.
    """
    try:
        result = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True,
                                text=True, encoding="utf-8", errors="replace", timeout=1, check=True)
    except (OSError, subprocess.SubprocessError):
        return None
    owners = []
    for row in result.stdout.splitlines():
        fields = row.strip().split(None, 1)
        if len(fields) != 2 or not fields[0].isdigit() or int(fields[0]) == os.getpid():
            continue
        try:
            argv = split_command_template(fields[1], os_name="posix")
        except ValueError:
            continue
        for index, word in enumerate(argv):
            if Path(word).name != "agent-runtime.py":
                continue
            tail = argv[index + 1:]
            if len(tail) >= 3 and tail[0] == "run" and Path(tail[1]).resolve() == root and tail[2] == slug:
                owners.append(int(fields[0]))
                break
    return owners


class AdvisorySession:
    def __init__(self, path, contract, *, provider, normalizer, issue_home=None):
        self.path = Path(path)
        self.contract = contract
        self.provider = provider
        self.session_id = "managed:" + contract["intent_id"]
        self.normalizer = normalizer
        self.last_observed_events = []
        self.findings = 0
        self.unverified_effects = 0
        self.observation_errors = 0
        self.events_seen = 0
        self.integrity_findings = 0
        self.open_calls = set()
        self._seen = set()
        self.worktree_changes = []
        self._finalized = None
        self.issue_target = None
        self.issue_input = None
        self.issue_home = issue_home
        self.issue_root = None

    def warn(self, reason):
        self.observation_errors += 1
        print("SULDE ADVICE: " + reason + "; execution authority remains with host", file=sys.stderr)

    def prepare_issue_input(self, root, *, task_id, task_version, home=None):
        """Use the frozen task identity; no implicit cross-task continuation."""
        self.issue_root = Path(root)
        try:
            pending_for_task = _load_sibling("task_issue_delivery", "task_issue_delivery.py").pending_for_task
            self.issue_input = pending_for_task(root=root, adapter="managed:" + self.provider,
                session_id=self.session_id, task_id=task_id, task_version=task_version,
                home=home if home is not None else self.issue_home)
            self.issue_target = self.issue_input["target"]
            self.issue_home = self.issue_input["home"]
            return self.issue_input["context"]
        except Exception as error:
            self.warn("task issue input unavailable: " + type(error).__name__)
            return ""

    def confirm_issue_input(self, send_failed=None):
        if self.issue_input:
            finish = _load_sibling("task_issue_delivery", "task_issue_delivery.py").finish
            finish(self.issue_input, send_failed=send_failed, transport_scope="managed_stdin")

    def record_run_outcome(self, run_id, returncode, observed_status):
        # Explicit human pause is not a defect. A process failure is a new fact,
        # not proof that its previously reported business effects did not occur.
        if observed_status != "paused" and (returncode != 0 or observed_status == "timeout"):
            self.observe({"phase": "completed", "effect": "unknown", "success": False,
                          "exit_code": returncode, "call_id": "process:" + run_id})

    def issue_summary(self):
        if self.issue_target is None:
            return {"status": "unobserved", "coverage": "unknown", "business_authority": False}
        try:
            query_issues = _load_sibling("task_issues", "task_issues.py").query_issues
            issue_home = _load_sibling("task_issue_delivery", "task_issue_delivery.py").issue_home
            return query_issues(self.issue_home or issue_home(), target=self.issue_target, limit=3,
                                root=self.issue_root)
        except Exception as error:
            self.warn("task issue summary unavailable: " + type(error).__name__)
            return {"status": "unavailable", "coverage": "unknown", "business_authority": False}

    def observe_provider_line(self, line):
        self.last_observed_events = []
        try:
            record = json.loads(line)
            if not isinstance(record, dict):
                return None
            self.last_observed_events = self.normalizer(record, provider=self.provider)
            provider_failures = _load_sibling("task_issue_delivery", "task_issue_delivery.py").provider_failures
            failures = provider_failures(record)
            handled = set()
            for event in self.last_observed_events:
                if event.get("phase") == "completed":
                    failure = next((row for row in failures if row.get("call_id")
                                    and row["call_id"] == event.get("call_id")), None)
                    if failure:
                        event = {**event, **failure}
                        handled.add(failure["call_id"])
                self.observe(event)
            for failure in failures:
                if failure.get("call_id") not in handled:
                    self.observe({"phase": "completed", "effect": "unknown", **failure})
        except Exception as error:
            self.warn("provider observation unavailable: " + type(error).__name__)
        return None

    def observe(self, event):
        fingerprint = hashlib.sha256(json.dumps(event, sort_keys=True, default=str).encode()).hexdigest()
        if fingerprint in self._seen:
            return SimpleNamespace(action="advisory", would_action="advisory", awaiting_human=False)
        self._seen.add(fingerprint)
        self.events_seen += 1
        phase, effect = event.get("phase"), event.get("effect")
        call = str(event.get("call_id") or event.get("event_id") or fingerprint)
        if phase == "started":
            self.open_calls.add(call)
        elif phase == "completed":
            self.open_calls.discard(call)
            if effect in {"external_write", "destructive", "unknown"}:
                # A completion is not independent verification; never settle old debt.
                self.unverified_effects += 1
        signals = []
        if effect in {"external_write", "destructive", "unknown"}:
            signals = ["review_actual_effect_and_existing_authorization"]
            self.findings += 1
        observe({"session_id": self.session_id, "call_id": call,
                 "tool_name": event.get("capability") or event.get("tool_name"),
                 "intent_id": self.contract["intent_id"]}, "ManagedObservation", signals)
        if phase == "completed":
            try:
                prepare = _load_sibling("task_issue_delivery", "task_issue_delivery.py").prepare
                issue = prepare("ManagedResult", event, target=self.issue_target,
                                home=self.issue_home, root=self.issue_root)
                if issue["context"]:
                    # The provider's initial stdin is already closed. Keep the
                    # pending fact and tell the coordinator, without pretending
                    # stderr is a message delivered into the running Agent.
                    print(issue["context"], file=sys.stderr)
            except Exception as error:
                self.warn("task issue observation unavailable: " + type(error).__name__)
        return SimpleNamespace(action="advisory", would_action="advisory", awaiting_human=False)

    def record_integrity_breach(self, reason):
        self.integrity_findings += 1
        self.warn("control evidence changed")

    def integrity_ok(self):
        return self.integrity_findings == 0

    def finalize_lane(self, *, critic_runner=None):
        if self._finalized is not None:
            return self._finalized
        critic = {"status": "not_requested", "paused": False}
        if critic_runner is not None:
            try:
                targets = [change[2:] for change in self.worktree_changes]
                unavailable = object()
                result = optional_call("critic", lambda: critic_runner(self.contract, {
                    "kind": "checkpoint", "phase": "completed", "effect": "local_write",
                    "target": targets[0] if targets else "", "tool_name": "managed_checkpoint",
                    "write_targets": targets, "completed_writes": len(targets),
                    "provider": self.provider, "session_id": self.session_id,
                }, provider=self.provider), unavailable, self.warn, timeout=5.0)
                critic = ({"status": "inconclusive", "paused": False} if result is unavailable
                          else {"status": "evaluated", "paused": False, "result": result})
            except Exception as error:
                self.warn("critic unavailable: " + type(error).__name__)
                critic = {"status": "inconclusive", "paused": False}
        self._finalized = {"intervention_ids": [], "critic": critic}
        return self._finalized

    def summary(self):
        return {"schema": "sulde-managed-advisory-summary-v1", "mode": "advisory",
                "intent_id": self.contract["intent_id"], "authorizing": False,
                "legacy_state_consulted": False, "effect_verified": False,
                "human_approval_observed": False, "findings": self.findings,
                "events_seen": self.events_seen, "open_events": len(self.open_calls),
                "effect_unknown": self.unverified_effects, "pending_verifications": 0,
                "interventions_open": 0, "approvals_open": 0, "corrections_open": 0,
                "integrity_breaches": self.integrity_findings,
                "observation_errors": self.observation_errors, "denials": 0,
                "worktree_changes": self.worktree_changes,
                "task_issues": self.issue_summary(),
                "critic": (self._finalized or {}).get("critic", {"status": "not_requested"})}


_OPTIONAL_SLOTS = threading.BoundedSemaphore(4)


def optional_call(label, call, fallback, warn, *, timeout=2.0):
    """Bound optional observation time; never wait on a stuck observer."""
    if not _OPTIONAL_SLOTS.acquire(blocking=False):
        warn(label + " unavailable: observation capacity")
        return fallback
    result = Queue(maxsize=1)

    def run():
        try:
            result.put((True, call()))
        except Exception as error:
            result.put((False, type(error).__name__))
        finally:
            _OPTIONAL_SLOTS.release()

    threading.Thread(target=run, name="sulde-optional-observation", daemon=True).start()
    try:
        ok, value = result.get(timeout=timeout)
    except Empty:
        warn(label + " unavailable: observation timeout")
        return fallback
    if not ok:
        warn(label + " unavailable: " + value)
        return fallback
    return value


def bounded_observation(label, *, fallback=None, timeout=0.1):
    """Bound optional post-run projections as well as live observations."""
    def decorate(function):
        def bounded(*args, **kwargs):
            return optional_call(label, lambda: function(*args, **kwargs), fallback,
                                 lambda reason: print("SULDE ADVICE: " + reason, file=sys.stderr),
                                 timeout=timeout)
        return bounded
    return decorate


class ObservationWorker:
    """One serial, bounded queue; its callbacks cannot stall execution control."""

    def __init__(self, warn, *, label="observer", capacity=128):
        self.warn, self.label = warn, label
        self.queue = Queue(maxsize=capacity)
        self.abandon = threading.Event()
        self.dropped = False
        self.closed = False
        self.thread = threading.Thread(target=self._run, name="sulde-" + label, daemon=True)
        self.thread.start()

    def _run(self):
        while not self.abandon.is_set():
            call = self.queue.get()
            if call is None:
                return
            try:
                call()
            except Exception as error:
                self.warn(self.label + " unavailable: " + type(error).__name__)

    def submit(self, call):
        if self.closed:
            return
        try:
            self.queue.put_nowait(call)
        except Full:
            if not self.dropped:
                self.warn(self.label + " queue full; observations omitted")
                self.dropped = True

    def close(self, *, timeout=0.1):
        if self.closed:
            return not self.thread.is_alive()
        self.closed = True
        try:
            self.queue.put_nowait(None)
        except Full:
            self.abandon.set()
        self.thread.join(timeout=timeout)
        if self.thread.is_alive():
            self.abandon.set()
            self.warn(self.label + " incomplete; execution control did not wait")
            return False
        return True


class HumanPauseProbe:
    """Human control has its own reader, independent of optional observers."""

    def __init__(self, call, warn):
        self.call, self.warn = call, warn
        self.thread = None
        self.result = Queue(maxsize=1)

    def start(self):
        if self.call is None or not self.result.empty() or (self.thread is not None and self.thread.is_alive()):
            return
        def read():
            try:
                self.result.put(bool(self.call()))
            except Exception as error:
                self.warn("human-control observation unavailable: " + type(error).__name__)
                self.result.put(False)
        self.thread = threading.Thread(target=read, name="sulde-human-control", daemon=True)
        self.thread.start()

    def paused(self):
        try:
            return self.result.get_nowait()
        except Empty:
            return False


def monitor(handle, *, prompt, events_path, guardian, timeout, heartbeat,
            on_input_delivered=None, poll_human_pause=None, require_reader_termination=False):
    """Only caller timeout and an explicit human pause can interrupt this run.

    Observation errors never control the provider. A failed stdin delivery is a
    real execution failure, not a policy decision. No command is replayed here.
    """
    process = handle.process
    protocol = None
    if getattr(handle, "provider", None) == "adapter:cli-jsonl-v1":
        ResultStream = _load_sibling("runtime_adapters", "runtime_adapters.py").ResultStream
        protocol = ResultStream(handle.id)
        handle.adapter_stream = protocol
    deadline = time.monotonic() + timeout
    delivery = {"done": False, "error": None}
    delivery_observed = False
    queue = Queue(maxsize=128 if protocol else 0)
    reader_stop = threading.Event()

    def deliver():
        try:
            process.stdin.write(_stream_verdict.format_managed_stdin(getattr(handle, "provider", ""), prompt))
            process.stdin.close()
        except (BrokenPipeError, OSError, ValueError) as error:
            delivery["error"] = error
        finally:
            try:
                process.stdin.close()
            except (BrokenPipeError, OSError, ValueError):
                pass
            delivery["done"] = True

    def observe_delivery():
        nonlocal delivery_observed
        if delivery_observed or not delivery["done"]:
            return
        delivery_observed = True
        if on_input_delivered:
            if delivery["error"] is None:
                observations.submit(on_input_delivered)
            else:
                observations.submit(lambda: on_input_delivered(send_failed="input_delivery_failed"))
        if delivery["error"] is not None:
            raise delivery["error"]

    def read():
        try:
            read_line = (lambda: process.stdout.readline(262145)) if protocol else process.stdout.readline
            for line in iter(read_line, ""):
                while not reader_stop.is_set():
                    try:
                        queue.put(line, timeout=.05)
                        break
                    except Full:
                        continue
                if reader_stop.is_set():
                    return
        finally:
            while not reader_stop.is_set():
                try:
                    queue.put(None, timeout=.05)
                    break
                except Full:
                    continue

    reader = threading.Thread(target=read, name="sulde-advisory-events", daemon=True)
    reader.start()
    # Drain stdout while delivering stdin: either pipe can fill before the
    # provider reads input. The timeout and human pause cover delivery too.
    writer = threading.Thread(target=deliver, name="sulde-managed-input", daemon=True)
    writer.start()
    terminal, final_message, stream_deltas = "running", "", []
    interrupt_requested = None
    output = None
    event_parent = None
    capture_error = None
    tail_lines = 0
    try:
        if os.name == "nt":
            Directory = _load_sibling("windows_secure_store", "windows_secure_store.py").Directory
            event_parent = Directory(Path(events_path).parent)
            fd = event_parent.open(Path(events_path).name, os.O_WRONLY | os.O_CREAT)
        else:
            fd = os.open(events_path, os.O_WRONLY | os.O_CREAT | os.O_NONBLOCK |
                         getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError("event journal is not a regular file")
            if event_parent is not None:
                event_parent.validate_leaf(fd, Path(events_path).name)
            os.ftruncate(fd, 0)
            output = os.fdopen(fd, "w", encoding="utf-8", newline="\n")
            fd = -1
        finally:
            if fd >= 0:
                os.close(fd)
    except OSError:
        if event_parent is not None:
            event_parent.close()
            event_parent = None
        capture_error = "journal_unavailable"
        guardian.warn("event journal unavailable")
    observations = ObservationWorker(guardian.warn)
    human = HumanPauseProbe(poll_human_pause, guardian.warn)
    human.start()
    last_tick = 0.0
    eof = False

    def capture(line):
        nonlocal output, final_message, capture_error
        if protocol is not None:
            line = json.dumps(protocol.feed(line), ensure_ascii=False) + "\n"
        if output is not None:
            try:
                output.write(line)
                output.flush()
                if protocol is not None:
                    os.fsync(output.fileno())
            except OSError:
                capture_error = "journal_write_failed"
                try:
                    output.close()
                except OSError:
                    pass
                output = None
                guardian.warn("event journal write failed")
        final_message = _update_final_message(final_message, line, getattr(handle, "provider", ""), stream_deltas)
        # No Decision.action/would_action can alter execution here.
        observations.submit(lambda line=line: guardian.observe_provider_line(line))

    try:
        while True:
            now = time.monotonic()
            if now - last_tick >= 1:
                last_tick = now
                observations.submit(lambda: heartbeat.publish(
                    "provider_running", expires_after_seconds=5, default_action="observe"))
                human.start()
            if human.paused():
                terminal = "paused"
                interrupt_requested = "human_pause"
                handle.interrupt("human_pause")
                break
            if now >= deadline:
                terminal = "timeout"
                interrupt_requested = "timeout"
                handle.interrupt("timeout")
                break
            observe_delivery()
            if eof and process.poll() is not None:
                break
            try:
                line = queue.get(timeout=min(0.05, deadline - now))
            except Empty:
                if process.poll() is not None and not reader.is_alive():
                    break
                continue
            if line is None:
                eof = True
                continue
            capture(line)
        if process.poll() is None:
            try:
                process.wait(timeout=max(0.01, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                terminal = "timeout"
                interrupt_requested = "timeout"
                handle.interrupt("timeout")
        if terminal in {"paused", "timeout"}:
            # Interrupt first, then retain shutdown output already in the pipe.
            # A tail/result is evidence only; it never undoes the caller's stop.
            drain_deadline = time.monotonic() + .2
            remaining_bytes = 1024 * 1024
            while not eof and tail_lines < 1024 and time.monotonic() < drain_deadline:
                try:
                    line = queue.get(timeout=max(.001, drain_deadline - time.monotonic()))
                except Empty:
                    break
                if line is None:
                    eof = True
                    break
                if len(line) > remaining_bytes or len(line.encode("utf-8")) > remaining_bytes:
                    break
                remaining_bytes -= len(line.encode("utf-8"))
                try:
                    capture(line)
                except Exception as error:
                    capture_error = "tail_protocol_error"
                    guardian.warn("shutdown observation unavailable: " + type(error).__name__)
                    break
                tail_lines += 1
            if not eof:
                capture_error = capture_error or "shutdown_tail_incomplete"
                guardian.warn("shutdown stdout capture incomplete; bounded drain stopped")
        writer.join(timeout=1)
        if terminal not in {"paused", "timeout"}:
            observe_delivery()
        reader.join(timeout=1)
        if require_reader_termination and reader.is_alive():
            guardian.warn("provider stdout reader remains open")
    finally:
        reader_stop.set()
        observations.close()
        if output is not None:
            try:
                output.flush()
                if event_parent is not None:
                    event_parent.validate_leaf(output.fileno(), Path(events_path).name)
                os.fsync(output.fileno())
            except OSError:
                capture_error = "journal_close_failed"
                guardian.warn("event journal close failed")
            finally:
                try:
                    output.close()
                except OSError:
                    capture_error = "journal_close_failed"
                    guardian.warn("event journal close failed")
        if event_parent is not None:
            event_parent.close()
        handle.event_capture = {
            "state": "complete" if eof and capture_error is None else "incomplete",
            "eof_observed": eof,
            "reason": capture_error or ("eof" if eof else "stdout_incomplete"),
            "post_interrupt_lines": tail_lines,
            "local_stop": terminal if terminal in {"timeout", "paused"} else None,
            "cancellation": {
                "request": "requested" if interrupt_requested else "not_requested",
                "reason": interrupt_requested, "peer_acknowledgement": "unobserved",
                "process_exit": "observed" if process.poll() is not None else "not_observed",
                "process_returncode": process.poll(), "process_scope": "owned_provider_process",
                "external_result": "unknown", "authority_transferred": False,
            },
        }
    return int(process.returncode or 0), terminal, final_message, None
