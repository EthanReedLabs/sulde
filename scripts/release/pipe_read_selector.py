"""Compatibility entry for the shared runtime subprocess pipe selector."""
import importlib.util as _iu
from pathlib import Path
import sys as _sys

_target = (Path(__file__).resolve().parents[1] / "kb" / "pipe_readiness.py").resolve()
_existing = _sys.modules.get("pipe_readiness")
if _existing is not None and getattr(_existing, "__file__", None) and Path(_existing.__file__).resolve() == _target:
    _mod = _existing
else:
    _spec = _iu.spec_from_file_location("pipe_readiness", _target)
    assert _spec is not None and _spec.loader is not None
    _mod = _iu.module_from_spec(_spec)
    _sys.modules["pipe_readiness"] = _mod
    _spec.loader.exec_module(_mod)
pipe_read_selector = _mod.pipe_read_selector
_WindowsPipeSelector = _mod._WindowsPipeSelector
