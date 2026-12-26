"""Canonical cross-platform locking, runtime profile, and owned process helpers."""

from __future__ import annotations

from sulde.platform import file_lock, process as process_lifecycle, runtime as platform_runtime
from sulde.platform.file_lock import lock_exclusive_nonblocking, unlock
from sulde.platform.process import (
    dispose_owned,
    finish_windows_job,
    spawn_owned,
    stop_owned,
    take_windows_job,
)
from sulde.platform.runtime import (
    PYTHON_RANGE,
    SCHEMA,
    PlatformUnavailable,
    classify,
    classify_failure,
    emit_json,
    installation_profile,
    platform_profile,
    process_options,
    require_backend,
    runtime_facts,
    toml_loads,
    toml_parser,
)

__all__ = [
    "PYTHON_RANGE",
    "PlatformUnavailable",
    "SCHEMA",
    "classify",
    "classify_failure",
    "dispose_owned",
    "emit_json",
    "file_lock",
    "finish_windows_job",
    "installation_profile",
    "lock_exclusive_nonblocking",
    "platform_profile",
    "platform_runtime",
    "process_lifecycle",
    "process_options",
    "require_backend",
    "runtime_facts",
    "spawn_owned",
    "stop_owned",
    "take_windows_job",
    "toml_loads",
    "toml_parser",
    "unlock",
]
