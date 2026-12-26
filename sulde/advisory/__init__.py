"""Canonical advisory-v1 supervision, interception scope, and legacy inspection."""

from __future__ import annotations

import importlib

_LAZY_SUBMODULES = {
    "ai_eval_qa": "sulde.advisory.ai_eval_qa",
    "dispatch_toggle": "sulde.advisory.dispatch_toggle",
    "guardian_advisory": "sulde.advisory.guardian",
    "interception_scope": "sulde.advisory.interception",
    "legacy_ledger_inspect": "sulde.advisory.legacy_ledger",
    "managed_advisory": "sulde.advisory.managed_advisory",
    "provider_events": "sulde.advisory.provider_events",
    "sealed_rollback": "sulde.advisory.sealed_rollback",
    "upgrade_proof": "sulde.advisory.upgrade_proof",
}

__all__ = list(_LAZY_SUBMODULES)


def __getattr__(name: str):
    target = _LAZY_SUBMODULES.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = importlib.import_module(target)
    globals()[name] = module
    return module
