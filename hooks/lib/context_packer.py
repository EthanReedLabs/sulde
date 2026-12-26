"""Hook-side re-export of canonical ``sulde.advisory.context_packer``."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

try:
    from sulde.advisory import context_packer as _impl
except ModuleNotFoundError:
    _name = "_sulde_hook_context_packer"
    _impl = sys.modules.get(_name)
    if _impl is None:
        _target = Path(__file__).resolve().parents[2] / "sulde" / "advisory" / "context_packer.py"
        _spec = importlib.util.spec_from_file_location(_name, _target)
        if _spec is None or _spec.loader is None:
            raise
        _impl = importlib.util.module_from_spec(_spec)
        sys.modules[_name] = _impl
        _spec.loader.exec_module(_impl)

P0 = _impl.P0
P1 = _impl.P1
P2 = _impl.P2
P3 = _impl.P3
ContextSegment = _impl.ContextSegment
pack_segments = _impl.pack_segments
pack_text = _impl.pack_text
pack_with_base = _impl.pack_with_base
unwrap_hook_json_lines = _impl.unwrap_hook_json_lines
valid_payload_cwd = _impl.valid_payload_cwd
