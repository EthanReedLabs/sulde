"""Sulde — host-neutral, protocol-driven Agent Harness package."""

from __future__ import annotations

import os
import sys

if os.environ.get("SULDE_ALLOW_BYTECODE") != "1":
    sys.dont_write_bytecode = True
    if not os.environ.get("PYTHONDONTWRITEBYTECODE"):
        os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

from sulde.paths import (
    SuldeLayout,
    SuldePathError,
    kb_home,
    launcher_home,
    layout,
    sulde_home,
    sync_repository_path,
)

__version__ = "0.13.7"

__all__ = [
    "SuldeLayout",
    "SuldePathError",
    "__version__",
    "kb_home",
    "launcher_home",
    "layout",
    "sulde_home",
    "sync_repository_path",
]
