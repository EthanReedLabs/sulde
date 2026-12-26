#!/usr/bin/env python3
"""Backwards-compatible shim for canonical ``sulde.paths``."""

from __future__ import annotations

import os  # noqa: F401 - retained for tests patching sulde_paths.os.*
from pathlib import Path
import sys

try:
    from sulde import paths as _paths
except ImportError:
    _root = str(Path(__file__).resolve().parents[2])
    if _root not in sys.path:
        sys.path.insert(0, _root)
    from sulde import paths as _paths

from sulde.paths import (  # noqa: E402, F401
    CONTRACT_IDENTITY_FILE,
    CONTRACT_IDENTITY_SCHEMA,
    CURRENT_HOME_SCHEMA,
    SuldeLayout,
    SuldePathError,
    _SHA256_RE,
    _absolute,
    _path_digest,
    _protected_json,
    contract_identity_digest,
    kb_home,
    launcher_home,
    layout,
    sulde_home,
    sync_repository_path,
)

__all__ = [
    "CONTRACT_IDENTITY_FILE",
    "CONTRACT_IDENTITY_SCHEMA",
    "CURRENT_HOME_SCHEMA",
    "SuldeLayout",
    "SuldePathError",
    "contract_identity_digest",
    "kb_home",
    "launcher_home",
    "layout",
    "sulde_home",
    "sync_repository_path",
]
