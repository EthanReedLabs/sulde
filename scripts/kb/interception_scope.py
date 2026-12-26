"""Backwards-compatible shim for canonical ``sulde.advisory.interception``."""

from __future__ import annotations

import sys

try:
    from sulde.advisory import interception as _interception
except ImportError:
    import sulde_paths as _bootstrap  # noqa: F401
    from sulde.advisory import interception as _interception

RULES = _interception.RULES
SCHEMA = _interception.SCHEMA
command_rules = _interception.command_rules
event_rules = _interception.event_rules
payload_rules = _interception.payload_rules
protected_path = _interception.protected_path

if __name__ != "__main__" and __name__ in sys.modules:
    sys.modules[__name__] = _interception
