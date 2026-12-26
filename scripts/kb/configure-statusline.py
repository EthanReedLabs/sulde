#!/usr/bin/env python3
"""Safely install, inspect, and check Sulde's stable Claude Code status-line command."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any

from claude_statusline import (
    DEFAULT_BACKUP_LIMIT,
    MISSING,
    SCHEMA,
    SETTINGS_ENV,
    STATUS_LAUNCHER,
    ConfigError,
    assert_safe_settings_path,
    atomic_write,
    backup_path,
    default_kb_home,
    default_settings_path,
    desired_status_line,
    inspect_statusline,
    is_sulde_status_line,
    lexical_path,
    observe_claude_statusline,
    prune_generated_backups,
    quote_path,
    read_settings,
    resolve_runtime,
    run_statusline_check,
    serialized,
)


def configure_utf8_stdio() -> None:
    """Keep all CLI output safe and UTF-8 when the inherited console is cp936."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            pass


def absolute_path(value: str | os.PathLike[str]) -> Path:
    return Path(value).expanduser().resolve(strict=False)


def install(args: argparse.Namespace, settings_path: Path, kb_home: Path) -> int:
    python_path, launcher_path = resolve_runtime(kb_home, args.python_path)
    wanted = desired_status_line(python_path, launcher_path)
    settings, original = read_settings(settings_path)
    current = settings.get("statusLine", MISSING)

    if current == wanted:
        print(f"statusLine is already up to date: {wanted['command']}")
        return 0
    if current is not MISSING and not is_sulde_status_line(current) and not args.force:
        raise ConfigError(
            "refusing to overwrite a non-Sulde statusLine; use --install --force to replace it"
        )

    updated = dict(settings)
    updated["statusLine"] = wanted
    content = serialized(updated)
    if args.dry_run:
        print(f"dry-run: would write {settings_path}:\n{content}", end="")
        return 0
    backup = atomic_write(settings_path, content, original, args.backup_limit)
    backup_note = f"; backup: {backup}" if backup else ""
    print(f"statusLine installed: {wanted['command']}{backup_note}")
    return 0


def uninstall(args: argparse.Namespace, settings_path: Path) -> int:
    settings, original = read_settings(settings_path)
    current = settings.get("statusLine", MISSING)
    if current is MISSING:
        print("statusLine is already absent")
        return 0
    if not is_sulde_status_line(current):
        raise ConfigError("refusing to remove a non-Sulde statusLine")

    updated = dict(settings)
    del updated["statusLine"]
    content = serialized(updated)
    if args.dry_run:
        print(f"dry-run: would write {settings_path}:\n{content}", end="")
        return 0
    backup = atomic_write(settings_path, content, original, args.backup_limit)
    print(f"Sulde statusLine removed; backup: {backup}")
    return 0


def check(args: argparse.Namespace, settings_path: Path, kb_home: Path) -> int:
    python_path, launcher_path = resolve_runtime(kb_home, args.python_path)
    settings, _ = read_settings(settings_path)
    wanted = desired_status_line(python_path, launcher_path)
    if settings.get("statusLine") != wanted:
        raise ConfigError(
            f"statusLine is not installed with the expected command: {wanted['command']}"
        )
    checked = run_statusline_check(python_path, launcher_path, timeout=args.timeout)
    if args.as_json:
        payload: dict[str, Any] = {
            "schema": SCHEMA,
            "status": "healthy",
            "elapsed_ms": round(checked["elapsed_ms"], 1),
            "output": checked["output"],
            "probe": checked["probe"],
        }
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    else:
        print(f"statusLine check OK ({checked['elapsed_ms']:.1f} ms): {checked['output']}")
    return 0


def inspect_command(args: argparse.Namespace, settings_path: Path | None, kb_home: Path) -> int:
    if args.observer_isolated and settings_path is None:
        report = observe_claude_statusline(
            kb_home,
            run_probe=args.probe,
            timeout=args.timeout,
            python_override=args.python_path,
        )
    else:
        target = settings_path if settings_path is not None else default_settings_path()
        report = inspect_statusline(
            target,
            kb_home,
            python_override=args.python_path,
            run_probe=args.probe,
            timeout=args.timeout,
        )
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    else:
        print(
            f"statusLine inspect: status={report['status']} "
            f"managed={report['is_sulde_managed']} "
            f"needs_attention={report['needs_attention']} "
            f"settings={report['settings_path']}"
        )
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--install", action="store_true", help="install or update Sulde statusLine")
    action.add_argument("--check", action="store_true", help="validate and execute Sulde statusLine")
    action.add_argument("--inspect", action="store_true", help="inspect statusLine state without writing")
    action.add_argument("--uninstall", action="store_true", help="remove Sulde's statusLine only")
    parser.add_argument("--force", action="store_true", help="replace a non-Sulde statusLine on install")
    parser.add_argument("--dry-run", action="store_true", help="show changes without writing")
    parser.add_argument("--json", dest="as_json", action="store_true", help="emit JSON output")
    parser.add_argument(
        "--observer-isolated",
        action="store_true",
        help="use read-only observer isolation guard when inspecting",
    )
    parser.add_argument("--probe", action="store_true", help="execute launcher probe during --inspect")
    parser.add_argument("--kb-home", help="override SULDE_KB_HOME")
    parser.add_argument("--settings", help=f"override settings path (or set {SETTINGS_ENV})")
    parser.add_argument("--python", dest="python_path", help="override venv Python (primarily for tests)")
    parser.add_argument("--timeout", type=float, default=3.0, help="check timeout in seconds")
    parser.add_argument(
        "--backup-limit",
        type=int,
        default=DEFAULT_BACKUP_LIMIT,
        help=(
            "maximum generated settings backups to retain after writes "
            f"(default: {DEFAULT_BACKUP_LIMIT}; 0 disables pruning)"
        ),
    )
    args = parser.parse_args(argv)
    if args.force and not args.install:
        parser.error("--force is only valid with --install")
    if args.dry_run and (args.check or args.inspect):
        parser.error("--dry-run is only valid with --install or --uninstall")
    if args.observer_isolated and not args.inspect:
        parser.error("--observer-isolated is only valid with --inspect")
    if args.probe and not args.inspect:
        parser.error("--probe is only valid with --inspect")
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    if args.backup_limit < 0:
        parser.error("--backup-limit must be non-negative")
    return args


def main(argv: list[str] | None = None) -> int:
    configure_utf8_stdio()
    args = parse_args(argv)
    explicit_settings = lexical_path(args.settings) if args.settings else None
    settings_path = explicit_settings if explicit_settings is not None else default_settings_path()
    kb_home = absolute_path(args.kb_home) if args.kb_home else default_kb_home()
    try:
        if args.inspect:
            return inspect_command(args, explicit_settings, kb_home)
        if args.install:
            return install(args, settings_path, kb_home)
        if args.uninstall:
            return uninstall(args, settings_path)
        return check(args, settings_path, kb_home)
    except ConfigError as exc:
        print(f"configure-statusline: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"configure-statusline: filesystem error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
