"""Sulde CLI console script entrypoints."""

from __future__ import annotations

import os
import sys

sys.dont_write_bytecode = True
if not os.environ.get("PYTHONDONTWRITEBYTECODE"):
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import importlib

_LAZY_SUBMODULES = {
    "status": "sulde.cli.status",
}

__all__ = ["status"]


def __getattr__(name: str):
    target = _LAZY_SUBMODULES.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = importlib.import_module(target)
    globals()[name] = module
    return module
