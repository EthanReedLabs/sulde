"""Backwards-compatible shim for canonical ``sulde.storage.routing``."""

from __future__ import annotations

from pathlib import Path
import sys

try:
    from sulde.storage import routing as _routing
except ImportError:
    _root = str(Path(__file__).resolve().parents[2])
    if _root not in sys.path:
        sys.path.insert(0, _root)
    from sulde.storage import routing as _routing

StorageError = _routing.StorageError
Target = _routing.Target
_expected = _routing._expected
assert_current = _routing.assert_current
connect_pg = _routing.connect_pg
ensure_pg = _routing.ensure_pg
is_postgres = _routing.is_postgres
main = _routing.main
request_identity = _routing.request_identity
resolve = _routing.resolve

if __name__ != "__main__" and __name__ in sys.modules:
    sys.modules[__name__] = _routing

if __name__ == "__main__":
    raise SystemExit(main())
