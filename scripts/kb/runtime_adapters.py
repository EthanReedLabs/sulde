"""Explicit CLI protocol adapter. Process ownership stays in ExecutionBackend."""
from __future__ import annotations

import hashlib
import importlib
import json
import os
from pathlib import Path
import stat
import sys
import time
from datetime import datetime, timezone

from engineering_contract import canonical_bytes, digest, relative_path
from platform_runtime import require_backend


def _load_sibling(name: str, script: str | None = None):
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name != name or name in sys.modules:
            raise
        loader = sys.modules.get("sulde.loader") or importlib.import_module("sulde.loader")
        return loader.load_module(Path(__file__).resolve().with_name(script or f"{name}.py"), name=name)

PROVIDER = "adapter:cli-jsonl-v1"
CONFIG_SCHEMA = "sulde-runtime-adapter-v1"
PARSER_ID = "jsonl-result-v1"
MAX_LINE = 256 * 1024
MAX_REPORT = 1024 * 1024


def parser_identity() -> dict:
    return {"id": PARSER_ID, "version": 1,
            "sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}


def _read_file(path: Path, maximum: int) -> bytes:
    # Resolve is allowed for the selected installed interpreter; the config and
    # report themselves must not be redirectable symlinks.
    if require_backend("regular_file") == "windows":
        ec = _load_sibling("engineering_contract", "engineering_contract.py")
        DEFAULT_LIMITS, EvaluationBudget = ec.DEFAULT_LIMITS, ec.EvaluationBudget
        read_bytes = _load_sibling("windows_source_io", "windows_source_io.py").read_bytes
        selected = path.absolute()
        budget = EvaluationBudget(time.monotonic() + 2, limits={**DEFAULT_LIMITS, "read_bytes": maximum})
        return read_bytes(selected.parent, selected.name, budget,
                          max_bytes=maximum)[0]
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_size > maximum:
            raise ValueError("adapter input unsafe or oversized")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(maximum + 1)
        after = os.fstat(fd)
        if (len(raw) > maximum or (before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                != (after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)):
            raise ValueError("adapter input changed")
        return raw
    finally:
        os.close(fd)


def load_config(path: Path) -> dict:
    raw = _read_file(path, 65536)
    value = json.loads(raw)
    if type(value) is not dict or set(value) != {"schema", "id", "executable", "argv", "input", "report_relative_path", "parser"}:
        raise ValueError("invalid adapter fields")
    if value["schema"] != CONFIG_SCHEMA or value["id"] != "cli-jsonl-v1" or value["input"] != "stdin":
        raise ValueError("unsupported adapter")
    if value["parser"] != parser_identity():
        raise ValueError("parser implementation or version mismatch")
    relative_path(value["report_relative_path"])
    argv = value["argv"]
    if type(argv) is not list or len(argv) > 100 or any(type(a) is not str or not a or len(a) > 4096 or "\0" in a for a in argv):
        raise ValueError("literal bounded argv array required")
    executable = Path(value["executable"])
    if not executable.is_absolute() or not os.access(executable, os.X_OK):
        raise ValueError("explicit available executable required")
    executable = executable.resolve(strict=True)
    # No command-template expansion, plugin loading or hidden host fallback.
    exe_sha = hashlib.sha256(_read_file(executable, 128 * 1024 * 1024)).hexdigest()
    operation_capabilities = _load_sibling("host_capabilities", "host_capabilities.py").operation_capabilities
    content_identity = {"parser_sha256": parser_identity()["sha256"],
                        "config_sha256": hashlib.sha256(raw).hexdigest(), "executable_sha256": exe_sha}
    return {"configuration": value, "provider": PROVIDER, "executable": str(executable),
            "command": [str(executable), *argv], "report_relative_path": value["report_relative_path"],
            "identity": {"id": value["id"], "parser": parser_identity(), "config_sha256": hashlib.sha256(raw).hexdigest(),
                         "executable_sha256": exe_sha}, "capabilities": {
                "stdin": True, "events": "cli-jsonl-v1", "cancel": "owned-backend-handle",
                "tools": "unsupported", "mcp": "unsupported", "resume": "explicit-new-attempt"},
            "operation_capabilities": operation_capabilities(PROVIDER, identity=content_identity)}


def validate_identity(value: dict) -> None:
    if (type(value) is not dict or set(value) != {"id", "parser", "config_sha256", "executable_sha256"}
            or value["id"] != "cli-jsonl-v1" or value["parser"] != parser_identity()):
        raise ValueError("unsupported adapter identity")
    _sha = _load_sibling("engineering_contract", "engineering_contract.py")._sha
    _sha(value["config_sha256"])
    _sha(value["executable_sha256"])


class ResultStream:
    """One actual process namespace; payload session/run IDs never override it."""
    def __init__(self, run_id: str):
        self.run_id = run_id
        self.started = False
        self.result = None
        self.errors = []
        self.sequence = 0
        self._stream_digest = hashlib.sha256()
        self._usage_observed = False

    def _observed_event(self, event: dict) -> dict:
        # monitor persists these exact normalized UTF-8 lines. Bind evidence to
        # the readable journal, without retaining private raw provider payloads.
        self._stream_digest.update((json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8"))
        return event

    def feed(self, line: str) -> dict:
        self.sequence += 1
        try:
            raw = line.encode("utf-8")
            if len(raw) > MAX_LINE or not line.endswith("\n"):
                raise ValueError("line_bound_or_incomplete_tail")
            value = json.loads(line)
            if type(value) is not dict:
                raise ValueError("event_object_required")
            kind = value.get("type")
            # Ignore identity claims, not malformed state transitions.
            if kind not in {"started", "message", "usage", "result"} or self.result is not None:
                raise ValueError("invalid_event_order")
            if kind == "started":
                if self.started:
                    raise ValueError("duplicate_start")
                self.started = True
                payload = {}
            else:
                if not self.started:
                    raise ValueError("missing_start")
                if kind == "message":
                    if not isinstance(value.get("text"), str):
                        raise ValueError("message_text_required")
                    payload = {"text": value["text"]}
                elif kind == "usage":
                    usage = value.get("usage")
                    if (type(usage) is not dict or value.get("basis") not in {"cumulative", "fragment"}
                            or not usage or not set(usage) <= {"input_tokens", "output_tokens", "cached_input_tokens"}
                            or any(type(n) is not int or n < 0 for n in usage.values())):
                        raise ValueError("invalid_usage")
                    payload = {"usage": usage, "basis": value["basis"]}
                    self._usage_observed = True
                else:
                    if value.get("status") not in {"success", "failed"}:
                        raise ValueError("result_status_required")
                    relative_path(value["report"])
                    _sha = _load_sibling("engineering_contract", "engineering_contract.py")._sha
                    _sha(value["report_sha256"])
                    payload = {k: value[k] for k in ("status", "report", "report_sha256")}
                    self.result = payload
            return self._observed_event({"schema": "cli-jsonl-v1", "provider": PROVIDER, "run_id": self.run_id,
                    "sequence": self.sequence, "type": kind, **payload})
        except (ValueError, TypeError, KeyError, UnicodeError) as error:
            reason = str(error) if isinstance(error, ValueError) and not isinstance(error, json.JSONDecodeError) else type(error).__name__
            self.errors.append(reason[:120])
            self.errors = self.errors[:20]
            return self._observed_event({"schema": "cli-jsonl-v1", "provider": PROVIDER, "run_id": self.run_id,
                    "sequence": self.sequence, "type": "protocol_error", "reason": self.errors[-1]})

    def finish(self, *, root: Path, report: Path, returncode: int) -> dict:
        message, failure = "", None
        try:
            if self.errors or not self.started or self.result is None:
                raise ValueError("incomplete_or_invalid_protocol")
            expected = report.relative_to(root).as_posix()
            if self.result["report"] != expected or report.parent.resolve() != report.parent.absolute():
                raise ValueError("report_target_mismatch")
            raw = _read_file(report, MAX_REPORT)
            if not raw or hashlib.sha256(raw).hexdigest() != self.result["report_sha256"]:
                raise ValueError("report_bytes_mismatch")
            message = raw.decode("utf-8", errors="strict")
            if (self.result["status"] == "success") != (returncode == 0):
                raise ValueError("result_exit_contradiction")
        except (OSError, ValueError, UnicodeError) as error:
            failure = str(error) if type(error) is ValueError else type(error).__name__
        # Consumed by the existing runtime summary; these facts come from this
        # actual process stream, not a provider's self-reported session/identity.
        _hc = _load_sibling("host_capabilities", "host_capabilities.py")
        operation_capabilities, OPERATION_OBSERVATION_SCHEMA = _hc.operation_capabilities, _hc.OPERATION_OBSERVATION_SCHEMA
        observed_at = datetime.now(timezone.utc).isoformat()
        parser = {"parser_sha256": parser_identity()["sha256"]}
        observations = [{"schema": OPERATION_OBSERVATION_SCHEMA, "provider": PROVIDER,
                         "session_id": self.run_id, "identity": parser, "operation": operation,
                         "observed_at": observed_at, "availability": availability,
                         "source_sha256": self._stream_digest.hexdigest(), "evidence_level": "protocol_boundary"}
                        for operation, availability in (
                            ("events", "ready" if failure is None else "unavailable"),
                            ("usage", "ready" if failure is None and self._usage_observed else "unknown"))]
        operations = operation_capabilities(PROVIDER, session_id=self.run_id, identity=parser, observations=observations)
        operations["provenance"] = "in_process_result_stream_parser"
        for operation in ("events", "usage"):
            operations["operations"][operation]["provenance"] = "in_process_result_stream_parser"
        return {"schema": "sulde-adapter-result-v1", "run_id": self.run_id,
                "provider": PROVIDER, "protocol_valid": failure is None,
                "provider_status": self.result["status"] if self.result else "unknown",
                "process_returncode": returncode, "failure": failure, "message": message,
                "operation_capabilities": operations,
                "task_success": "not_inferred_from_protocol"}
