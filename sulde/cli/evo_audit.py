"""Stdout-only read-only CLI entrypoint for ``sulde-evo-audit``."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any, Sequence

sys.dont_write_bytecode = True
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")

from sulde.advisory.evo_audit import (
    MAX_WINDOW_DAYS,
    MIN_WINDOW_DAYS,
    render_markdown,
    run_evo_audit,
)

_MAX_PROPOSALS_BYTES = 2 * 1024 * 1024


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sulde-evo-audit",
        description="Strictly read-only Sulde self-evolution governance auditor (sulde-evo-audit-v1).",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="Override telemetry directory (defaults to $SULDE_KB_HOME or <HOME>/.sulde/data/kb).",
    )
    parser.add_argument(
        "--window-days",
        type=int,
        default=7,
        help=f"Audit lookback window in days ({MIN_WINDOW_DAYS}..{MAX_WINDOW_DAYS}, default: 7).",
    )
    fmt = parser.add_mutually_exclusive_group()
    fmt.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON report to stdout.")
    fmt.add_argument("--markdown", action="store_true", dest="as_markdown", help="Emit Markdown report to stdout (default).")
    parser.add_argument(
        "--proposals-file",
        type=Path,
        default=None,
        help="Optional read-only JSON array of candidate proposals to screen.",
    )
    parser.add_argument(
        "--now",
        type=str,
        default=None,
        help="Optional deterministic UTC ISO-8601 clock override.",
    )
    parser.add_argument(
        "--since-iso",
        type=str,
        default=None,
        help="Optional UTC ISO-8601 epoch watermark splitting pre-watermark vs current-epoch metrics.",
    )
    return parser


def _load_proposals_readonly(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        raise ValueError(f"proposals file not found: {path.name}")
    if path.stat().st_size > _MAX_PROPOSALS_BYTES:
        raise ValueError("proposals file exceeds 2 MiB safety limit")
    with path.open("rb") as fh:
        raw = fh.read(_MAX_PROPOSALS_BYTES)
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, list) or any(not isinstance(item, dict) for item in data):
        raise ValueError("proposals file must contain a JSON array of objects")
    return data


def _write_stdout_lf(text: str) -> None:
    clean = text.replace("\r\n", "\n").replace("\r", "\n")
    if not clean.endswith("\n"):
        clean += "\n"
    buf = getattr(sys.stdout, "buffer", None)
    if buf is not None:
        buf.write(clean.encode("utf-8"))
        buf.flush()
    else:
        sys.stdout.write(clean)
        sys.stdout.flush()


def main(argv: Sequence[str] | None = None) -> int:
    sys.dont_write_bytecode = True
    os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    parser = _build_parser()
    args = parser.parse_args(argv)
    if not (MIN_WINDOW_DAYS <= args.window_days <= MAX_WINDOW_DAYS):
        print(
            f"sulde-evo-audit: --window-days must be between {MIN_WINDOW_DAYS} and {MAX_WINDOW_DAYS}",
            file=sys.stderr,
        )
        return 2
    try:
        proposals = _load_proposals_readonly(args.proposals_file) if args.proposals_file is not None else None
        report = run_evo_audit(
            args.data_dir,
            window_days=args.window_days,
            now=args.now,
            since_iso=args.since_iso,
            proposals=proposals,
        )
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        print(f"sulde-evo-audit: {exc}", file=sys.stderr)
        return 2

    if args.as_json:
        _write_stdout_lf(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _write_stdout_lf(render_markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
