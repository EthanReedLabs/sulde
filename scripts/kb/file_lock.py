#!/usr/bin/env python3
"""Backwards-compatible shim for canonical ``sulde.platform.file_lock``."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

try:
    from sulde.platform import file_lock as _file_lock
except ImportError:
    _target = Path(__file__).resolve().parents[2] / "sulde" / "platform" / "file_lock.py"
    _spec = importlib.util.spec_from_file_location("sulde.platform.file_lock", _target)
    if _spec is None or _spec.loader is None:
        raise ImportError(f"cannot load {_target}")
    _file_lock = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_file_lock)

lock_exclusive_nonblocking = _file_lock.lock_exclusive_nonblocking
unlock = _file_lock.unlock

__all__ = ["lock_exclusive_nonblocking", "unlock"]

if __name__ != "__main__" and __name__ in sys.modules:
    sys.modules[__name__] = _file_lock
