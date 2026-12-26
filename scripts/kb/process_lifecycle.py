"""Backwards-compatible shim for canonical ``sulde.platform.process``."""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import sys

try:
    from sulde.platform import process as _process
except ImportError:
    _target = Path(__file__).resolve().parents[2] / "sulde" / "platform" / "process.py"
    _spec = importlib.util.spec_from_file_location("sulde.platform.process", _target)
    if _spec is None or _spec.loader is None:
        raise ImportError(f"cannot load {_target}")
    _process = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_process)

_child = _process._child
_spawn_windows = _process._spawn_windows
_start_spec = _process._start_spec
dispose_owned = _process.dispose_owned
finish_windows_job = _process.finish_windows_job
spawn_owned = _process.spawn_owned
stop_owned = _process.stop_owned
take_windows_job = _process.take_windows_job

if __name__ != "__main__" and __name__ in sys.modules:
    sys.modules[__name__] = _process

if __name__ == "__main__":
    if os.name != "nt" or len(sys.argv) != 3 or sys.argv[1] != "--owned-gate":
        raise SystemExit("explicit Windows owned-start handle required")
    raise SystemExit(_child(int(sys.argv[2])))
