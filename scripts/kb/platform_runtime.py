"""Backwards-compatible shim for canonical ``sulde.platform.runtime``."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

try:
    from sulde.platform import runtime as _runtime
except ImportError:
    _target = Path(__file__).resolve().parents[2] / "sulde" / "platform" / "runtime.py"
    _spec = importlib.util.spec_from_file_location("sulde.platform.runtime", _target)
    if _spec is None or _spec.loader is None:
        raise ImportError(f"cannot load {_target}")
    _runtime = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_runtime)

PYTHON_RANGE = _runtime.PYTHON_RANGE
SCHEMA = _runtime.SCHEMA
PlatformUnavailable = _runtime.PlatformUnavailable
_DIR_FD = _runtime._DIR_FD
_interfaces = _runtime._interfaces
_result = _runtime._result
classify = _runtime.classify
classify_failure = _runtime.classify_failure
emit_json = _runtime.emit_json
installation_profile = _runtime.installation_profile
platform_profile = _runtime.platform_profile
process_options = _runtime.process_options
require_backend = _runtime.require_backend
runtime_facts = _runtime.runtime_facts
toml_loads = _runtime.toml_loads
toml_parser = _runtime.toml_parser

if __name__ != "__main__" and __name__ in sys.modules:
    sys.modules[__name__] = _runtime
