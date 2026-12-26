#!/usr/bin/env python3
"""Backwards-compatible shim for canonical ``sulde.advisory.provider_events``."""

from __future__ import annotations

import importlib
from pathlib import Path
import sys


def _load_sibling(name: str):
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name != name or name in sys.modules:
            raise
        loader = sys.modules.get("sulde.loader") or importlib.import_module("sulde.loader")
        return loader.load_module(Path(__file__).resolve().with_name(f"{name}.py"), name=name)


try:
    from sulde.advisory import provider_events as _provider_events
except ImportError as _err:
    if isinstance(_err, ModuleNotFoundError) and _err.name in sys.modules and sys.modules[_err.name] is None:
        raise
    _load_sibling("sulde_paths")
    from sulde.advisory import provider_events as _provider_events

BRIEF_SUMMARY_SCHEMA = _provider_events.BRIEF_SUMMARY_SCHEMA
EVENT_SCHEMA = _provider_events.EVENT_SCHEMA
extract_brief_summary = _provider_events.extract_brief_summary
normalize_hook_event = _provider_events.normalize_hook_event
normalize_provider_events = _provider_events.normalize_provider_events

if __name__ != "__main__" and __name__ in sys.modules:
    sys.modules[__name__] = _provider_events
