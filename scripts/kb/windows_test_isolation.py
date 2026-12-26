"""Native Windows test boundary using explicit Codex MXC, never an ACL fallback.

Only the disposable test tree and the test workspace are writable. A nested
production KB is explicitly read-only. No saved host configuration, local user,
firewall rule or production ACL is edited. The caller must prove native write
denial before running repository tests; unsupported MXC is a hard failure.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys


def build_command(codex: str, command: list[str], *, workspace: Path,
                  temporary: Path, protected: Path) -> list[str]:
    workspace, temporary, protected = (path.resolve() for path in (workspace, temporary, protected))
    if not command or not codex:
        raise ValueError("Windows isolation requires an explicit executable and command")
    for writable in (workspace, temporary):
        if writable.is_relative_to(protected) or writable == Path(writable.anchor):
            raise ValueError("writable isolation root overlaps or contains only protected/root authority")
    entries = {":root": "read", str(workspace): "write", str(temporary): "write", str(protected): "read"}
    filesystem = ",".join(json.dumps(path, ensure_ascii=True) + "=" + json.dumps(access)
                          for path, access in entries.items())
    return [str(codex), "sandbox", "-c", 'windows.sandbox="mxc"', "-c",
            "permissions.sulde-tests={filesystem={" + filesystem + "},network={enabled=false}}",
            "--include-managed-config", "--permission-profile", "sulde-tests",
            "--cd", str(workspace), "--", *command]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", required=True)
    parser.add_argument("--protected-root", required=True, type=Path)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if os.name != "nt":
        parser.error("Windows native isolation requested on another platform")
    temporary_value = os.environ.get("SULDE_ISOLATED_TEST_ROOT", "")
    codex_home = os.environ.get("CODEX_HOME", "")
    if not temporary_value or not codex_home:
        parser.error("disposable test root and CODEX_HOME are required")
    temporary = Path(temporary_value).resolve()
    if not Path(codex_home).resolve().is_relative_to(temporary):
        parser.error("CODEX_HOME must belong to this disposable test tree")
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    rendered = build_command(args.codex, command, workspace=Path.cwd(),
                             temporary=temporary, protected=args.protected_root)
    return subprocess.run(rendered, check=False).returncode


if __name__ == "__main__":
    raise SystemExit(main())
