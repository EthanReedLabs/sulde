"""Console script entrypoint for ``sulde-status``."""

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
        module = load_runtime_module("scripts/kb/sulde-status.py")
    except (RuntimeError, FileNotFoundError) as error:
        message = " ".join(str(error).splitlines())
        print(f"sulde-status: {message}", file=sys.stderr)
        return 2
    if argv is None:
        return int(module.main())
    previous = sys.argv
    sys.argv = [previous[0] if previous else "sulde-status", *argv]
    try:
        return int(module.main())
    finally:
        sys.argv = previous


if __name__ == "__main__":
    raise SystemExit(main())
