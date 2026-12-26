"""Shared backend selection, not permission or proof that an operation succeeded."""

from __future__ import annotations

import errno
import io
import json
import os
import subprocess
import sys

SCHEMA = "sulde-platform-profile-v1"
PYTHON_RANGE = ((3, 10), (3, 14))
_DIR_FD = os.open in getattr(os, "supports_dir_fd", ())


class PlatformUnavailable(ValueError):
    def __init__(self, classification):
        self.classification = classification
        super().__init__(classification["operation"] + ": " + classification["reason"])


def _interfaces():
    # Constant-time interpreter facts, no filesystem or subprocess probes.
    # Callers reuse one snapshot for a batch; dynamic target state stays outside.
    flags = tuple(
        name for name in ("O_DIRECTORY", "O_NOFOLLOW", "O_NONBLOCK") if hasattr(os, name)
    )
    return (
        os.name,
        sys.platform,
        tuple(sys.version_info[:2]),
        sys.implementation.name,
        flags,
        _DIR_FD,
        getattr(subprocess, "CREATE_NO_WINDOW", None),
        hasattr(os, "killpg"),
    )


def runtime_facts():
    name, platform, version, implementation, flags, dir_fd, no_window, killpg = _interfaces()
    return {
        "os_name": name,
        "platform": platform,
        "python": list(version),
        "implementation": implementation,
        "flags": list(flags),
        "dir_fd": dir_fd,
        "no_window": no_window,
        "killpg": killpg,
    }


def _result(operation, status, backend, reason):
    return {
        "operation": operation,
        "status": status,
        "backend": backend,
        "reason": reason,
        "scope": "backend-selection",
        "operation_verified": False,
        "business_authority": False,
    }


def classify(operation, *, facts=None):
    facts = runtime_facts() if facts is None else facts
    version = facts.get("python", ()) if isinstance(facts, dict) else ()
    if (
        not isinstance(version, (tuple, list))
        or len(version) != 2
        or any(type(n) is not int for n in version)
        or not isinstance(facts.get("os_name"), str)
        or facts["os_name"] not in {"nt", "posix"}
    ):
        return _result(operation, "unknown", None, "runtime_properties_unclassified")
    windows = facts["os_name"] == "nt"
    if operation == "python":
        supported = PYTHON_RANGE[0] <= tuple(version) <= PYTHON_RANGE[1]
        return _result(
            operation,
            "available" if supported else "unavailable",
            "python" if supported else None,
            "supported_python" if supported else "python_version_unsupported",
        )
    if operation in {"source_io", "regular_file"}:
        if windows:
            return _result(operation, "available", "windows", "pinned_win32_backend")
        needed = {"O_NOFOLLOW", "O_NONBLOCK"}
        if operation == "source_io":
            needed.add("O_DIRECTORY")
        flags = facts.get("flags", ())
        if not isinstance(flags, (tuple, list, set)) or any(
            type(flag) is not str for flag in flags
        ):
            return _result(operation, "unknown", None, "runtime_properties_unclassified")
        if not needed.issubset(flags) or (
            operation == "source_io" and facts.get("dir_fd") is not True
        ):
            return _result(operation, "unavailable", None, "secure_posix_interfaces_missing")
        return _result(operation, "available", "posix", "descriptor_backend")
    if operation == "process":
        ready = (
            type(facts.get("no_window")) is int and facts["no_window"] > 0
            if windows
            else facts.get("killpg") is True
        )
        return _result(
            operation,
            "available" if ready else "unavailable",
            ("windows" if windows else "posix") if ready else None,
            "owned_process_backend" if ready else "process_lifecycle_interfaces_missing",
        )
    if operation in {"prediction_checkpoint", "correction_lock", "context_cache_write", "assistance_write"}:
        return classify("source_io", facts=facts) | {"operation": operation}
    if operation == "scheduler":
        if windows or facts.get("platform") == "darwin":
            return _result(
                operation,
                "available",
                "windows-task-scheduler" if windows else "launchd",
                "scheduler_backend_selected_native_execution_unverified",
            )
        platform = facts.get("platform")
        return _result(
            operation,
            "unavailable" if isinstance(platform, str) else "unknown",
            None,
            "linux_scheduler_not_integrated"
            if isinstance(platform, str) and platform.startswith("linux")
            else "scheduler_platform_unclassified",
        )
    if operation == "sealed_projection":
        ready = (
            facts.get("platform") == "darwin"
            and facts.get("implementation") == "cpython"
            and tuple(version) == (3, 10)
        )
        return _result(
            operation,
            "available" if ready else "unavailable",
            "macos-cpython310" if ready else None,
            "native_probe_still_required" if ready else "adapter_is_macos_cpython310_only",
        )
    if operation == "toml":
        return _result(
            operation,
            "available" if tuple(version) >= (3, 11) else "unknown",
            "tomllib" if tuple(version) >= (3, 11) else None,
            "stdlib_interface" if tuple(version) >= (3, 11) else "optional_backport_not_loaded",
        )
    return _result(operation, "unknown", None, "operation_unclassified")


def require_backend(operation):
    result = classify(operation)
    if result["status"] not in {"available", "alternative"}:
        raise PlatformUnavailable(result)
    return result["backend"]


def platform_profile():
    facts = runtime_facts()
    operations = (
        "python",
        "source_io",
        "regular_file",
        "process",
        "toml",
        "prediction_checkpoint",
        "correction_lock",
        "sealed_projection",
        "context_cache_write",
        "assistance_write",
        "scheduler",
    )
    return {
        "schema": SCHEMA,
        "runtime": facts,
        "capabilities": {op: classify(op, facts=facts) for op in operations},
        "protocol": {"encoding": "utf-8", "payload_transport": "stdin"},
        "dynamic_state": "checked-by-operation-owner",
        "business_authority": False,
    }


def installation_profile(target, *, scheduler_override=False):
    profile = platform_profile()
    expected = {"nt": "windows", "posix": "posix"}.get(profile["runtime"]["os_name"])
    required = {
        op: profile["capabilities"][op]
        for op in ("python", "source_io", "process", "scheduler")
    }
    if scheduler_override and profile["runtime"]["os_name"] == "posix":
        required["scheduler"] = _result(
            "scheduler",
            "alternative",
            "configured-launchctl",
            "explicit_controller_requires_actual_preflight",
        )
    statuses = {row["status"] for row in required.values()}
    status = (
        "unavailable"
        if "unavailable" in statuses
        else "unknown"
        if "unknown" in statuses
        else "available"
    )
    reason = "native_interfaces_selected"
    if target not in {"windows", "posix"}:
        status, reason = "unknown", "target_platform_unclassified"
    elif expected is None:
        status, reason = "unknown", "runtime_properties_unclassified"
    elif target != expected:
        status, reason = "unavailable", "target_platform_mismatch"
    elif status != "available":
        reason = "required_platform_capability_unavailable"
    return {
        "schema": SCHEMA,
        "target": target,
        "runtime": profile["runtime"],
        "status": status,
        "reason": reason,
        "required": required,
        "cache_strategy": "sealed-retained-directory" if target == "windows" else "retired-alias",
        "dynamic_state": "revalidate-at-transaction-boundaries",
        "operation_verified": False,
    }


def process_options():
    facts = runtime_facts()
    selected = classify("process", facts=facts)
    if selected["status"] != "available":
        raise PlatformUnavailable(selected)
    windows = selected["backend"] == "windows"
    return {
        "start_new_session": not windows,
        "creationflags": facts["no_window"] if windows else 0,
    }


def toml_parser():
    try:
        import tomllib

        return tomllib, _result("toml", "available", "tomllib", "stdlib_loaded")
    except ImportError:
        try:
            from pip._vendor import tomli

            return tomli, _result("toml", "alternative", "pip-vendored-tomli", "managed_backport_loaded")
        except ImportError as error:
            raise PlatformUnavailable(
                _result("toml", "unavailable", None, "toml_parser_unavailable")
            ) from error


def toml_loads(text):
    parser, _classification = toml_parser()
    return parser.loads(text)


def emit_json(value, stream=None):
    stream = sys.stdout if stream is None else stream
    encoding = getattr(stream, "encoding", None)
    utf8 = isinstance(encoding, str) and encoding.lower().replace("_", "-") in {
        "utf-8",
        "utf8",
    }
    text = json.dumps(value, ensure_ascii=False) + "\n"
    if utf8 or isinstance(stream, io.StringIO):
        stream.write(text)
        result = _result("json", "available", "unicode-utf8", "compatible_stream")
    elif getattr(stream, "buffer", None) is not None:
        stream.flush()
        stream.buffer.write(text.encode("utf-8"))
        stream.buffer.flush()
        result = _result("json", "alternative", "utf8-buffer", "text_codec_bypassed")
    else:
        stream.write(json.dumps(value, ensure_ascii=True) + "\n")
        result = _result("json", "alternative", "ascii-json", "encoding_independent_json")
    stream.flush()
    return result


def classify_failure(error, operation, *, started=None):
    category = "unknown"
    winerror, code = getattr(error, "winerror", None), getattr(error, "errno", None)
    if isinstance(error, PlatformUnavailable):
        category = "unsupported_operation"
    elif isinstance(error, UnicodeError):
        category = "encoding"
    elif isinstance(error, ImportError):
        category = "missing_dependency"
    elif winerror in {32, 33}:
        category = "occupied_path"
    elif winerror == 206:
        category = "argument_limit"
    elif code in {errno.EACCES, errno.EPERM} or winerror == 5:
        category = "access_denied"
    elif code == errno.ENOENT:
        category = "missing_path"
    elif code in {errno.ENOSYS, getattr(errno, "EOPNOTSUPP", errno.ENOSYS)}:
        category = "unsupported_operation"
    return {
        "operation": operation,
        "category": category,
        "error_type": type(error).__name__,
        "reason": error.classification["reason"]
        if isinstance(error, PlatformUnavailable)
        else category,
        "errno": code,
        "winerror": winerror,
        "effect": "not_started" if started is False else "unknown",
        "automatic_retry": False,
        "business_authority": False,
    }
