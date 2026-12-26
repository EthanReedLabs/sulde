"""CLI entrypoint for ``sulde-upgrade-proof`` (``sulde-upgrade-proof-v1``)."""

from __future__ import annotations

import os
import sys

sys.dont_write_bytecode = True
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")

import argparse
import json
from pathlib import Path
import tempfile
from typing import Sequence

from sulde.advisory.upgrade_proof import (
    DEFAULT_ROUNDS,
    DEFAULT_WINDOW_DAYS,
    MAX_ROUNDS,
    MAX_WINDOW_DAYS,
    MIN_ROUNDS,
    MIN_WINDOW_DAYS,
    VERDICT_NET_POSITIVE,
    render_net_lift_receipt_markdown,
    run_upgrade_proof,
)
from sulde.platform.path_guard import is_reparse_or_symlink


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sulde-upgrade-proof",
        description="Anti-Negative-Upgrade & Net-Lift Proof Gate (sulde-upgrade-proof-v1).",
    )
    parser.add_argument("--base", type=Path, required=True, help="Frozen base repository/worktree root.")
    parser.add_argument("--candidate", type=Path, required=True, help="Candidate repository/worktree root.")
    parser.add_argument("--data-dir", type=Path, default=None, help="Optional read-only telemetry root.")
    parser.add_argument(
        "--window-days",
        type=int,
        default=DEFAULT_WINDOW_DAYS,
        help=f"Telemetry lookback window in days ({MIN_WINDOW_DAYS}..{MAX_WINDOW_DAYS}, default: {DEFAULT_WINDOW_DAYS}).",
    )
    parser.add_argument(
        "--rounds",
        type=int,
        default=DEFAULT_ROUNDS,
        help=f"Interleaved A/B paired rounds ({MIN_ROUNDS}..{MAX_ROUNDS}, default: {DEFAULT_ROUNDS}).",
    )
    fmt = parser.add_mutually_exclusive_group()
    fmt.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON proof report to stdout.")
    fmt.add_argument(
        "--markdown",
        action="store_true",
        dest="as_markdown",
        help="Emit Markdown net-lift receipt to stdout (default).",
    )
    parser.add_argument("--output-json", type=Path, default=None, help="Optional atomic JSON output file.")
    parser.add_argument("--output-markdown", type=Path, default=None, help="Optional atomic Markdown output file.")
    parser.add_argument("--now", type=str, default=None, help="Optional deterministic UTC ISO-8601 clock override.")
    return parser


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


def _atomic_write_text_lf(path: Path, text: str) -> None:
    if is_reparse_or_symlink(path) or is_reparse_or_symlink(path.parent):
        raise OSError(f"refusing symlink or reparse output path: {path.name}")
    path.parent.mkdir(parents=True, exist_ok=True)
    if is_reparse_or_symlink(path.parent) or is_reparse_or_symlink(path):
        raise OSError(f"refusing symlink or reparse output path: {path.name}")
    clean = text.replace("\r\n", "\n").replace("\r", "\n")
    if not clean.endswith("\n"):
        clean += "\n"
    payload = clean.encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def main(argv: Sequence[str] | None = None) -> int:
    sys.dont_write_bytecode = True
    os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    parser = _build_parser()
    args = parser.parse_args(argv)
    if not (MIN_WINDOW_DAYS <= args.window_days <= MAX_WINDOW_DAYS):
        print(f"sulde-upgrade-proof: --window-days must be in {MIN_WINDOW_DAYS}..{MAX_WINDOW_DAYS}", file=sys.stderr)
        return 2
    if not (MIN_ROUNDS <= args.rounds <= MAX_ROUNDS):
        print(f"sulde-upgrade-proof: --rounds must be in {MIN_ROUNDS}..{MAX_ROUNDS}", file=sys.stderr)
        return 2

    try:
        report = run_upgrade_proof(
            args.base,
            args.candidate,
            data_dir=args.data_dir,
            window_days=args.window_days,
            rounds=args.rounds,
            now=args.now,
        )
        json_text = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False)
        md_text = render_net_lift_receipt_markdown(report)
        if args.output_json is not None:
            _atomic_write_text_lf(args.output_json, json_text)
        if args.output_markdown is not None:
            _atomic_write_text_lf(args.output_markdown, md_text)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        print(f"sulde-upgrade-proof: {exc}", file=sys.stderr)
        return 2

    _write_stdout_lf(json_text if args.as_json else md_text)
    return 0 if report.get("verdict") == VERDICT_NET_POSITIVE else 1


if __name__ == "__main__":
    raise SystemExit(main())
