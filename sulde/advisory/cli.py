"""Console script entrypoint for ``sulde-guardian``."""

from __future__ import annotations

import os
import sys
from typing import Sequence

sys.dont_write_bytecode = True
if not os.environ.get("PYTHONDONTWRITEBYTECODE"):
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

from sulde.loader import load_runtime_module


def main(argv: Sequence[str] | None = None) -> int:
    sys.dont_write_bytecode = True
    if not os.environ.get("PYTHONDONTWRITEBYTECODE"):
        os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    try:
        module = load_runtime_module("scripts/kb/intent-guardian.py")
    except (RuntimeError, FileNotFoundError) as error:
        message = " ".join(str(error).splitlines())
        print(f"sulde-guardian: {message}", file=sys.stderr)
        return 2
    return int(module.main(argv))


if __name__ == "__main__":
    raise SystemExit(main())
