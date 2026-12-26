#!/usr/bin/env python3
"""Backwards-compatible shim for canonical ``sulde.advisory.legacy_ledger``."""

from __future__ import annotations

import importlib
import os
from pathlib import Path
import sys

sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"


def _load_sibling(name: str):
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name != name or name in sys.modules:
            raise
        loader = sys.modules.get("sulde.loader") or importlib.import_module("sulde.loader")
        return loader.load_module(Path(__file__).resolve().with_name(f"{name}.py"), name=name)


try:
    from sulde.advisory import legacy_ledger as _legacy
except ImportError as _err:
    if isinstance(_err, ModuleNotFoundError) and _err.name in sys.modules and sys.modules[_err.name] is None:
        raise
    _load_sibling("sulde_paths")
    from sulde.advisory import legacy_ledger as _legacy

EXPORT_SCHEMA = _legacy.EXPORT_SCHEMA
INSPECT_SCHEMA = _legacy.INSPECT_SCHEMA
LEGACY_SUFFIXES = _legacy.LEGACY_SUFFIXES
MAX_FILE_BYTES = _legacy.MAX_FILE_BYTES
MAX_UNREADABLE_ROW_SAMPLES = _legacy.MAX_UNREADABLE_ROW_SAMPLES
SCOPES = _legacy.SCOPES
TIMESTAMP_KEYS = _legacy.TIMESTAMP_KEYS
LegacyInspectError = _legacy.LegacyInspectError
cli = _legacy.cli
export_redacted = _legacy.export_redacted
inspect_summary = _legacy.inspect_summary
main = _legacy.main

if __name__ != "__main__" and __name__ in sys.modules:
    sys.modules[__name__] = _legacy

if __name__ == "__main__":
    raise SystemExit(main())
