#!/usr/bin/env python3
"""Bounded Git diagnostics: never propagate a Sulde check as a commit veto."""
from __future__ import annotations

import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile

CHECKS = (
    "check_branch_protect.sh", "check_branch_format.sh", "check_commit_alias.sh",
    "check_ai_traces.sh", "check_kb_lint.sh",
)
HYGIENE_TIMEOUT = 1.0


def _hygiene_pythonpath(directory: Path, plugin_root: Path | None = None) -> str:
    candidates: list[Path] = []
    if plugin_root is not None:
        candidates.append(plugin_root.resolve())
    for env_key in ("CLAUDE_PLUGIN_ROOT", "PLUGIN_ROOT", "SULDE_SOURCE_ROOT"):
        if val := os.environ.get(env_key):
            candidates.append(Path(val).resolve())
    script_parents = Path(__file__).resolve().parents
    if len(script_parents) >= 3:
        candidates.append(script_parents[2])
    dir_parents = directory.resolve().parents
    if len(dir_parents) >= 2:
        candidates.append(dir_parents[1])
    existing = os.environ.get("PYTHONPATH", "")
    parts = [str(p) for p in dict.fromkeys(candidates) if p.is_dir()]
    if existing:
        parts.append(existing)
    return os.pathsep.join(parts)


def _terminate_timed_out(process: subprocess.Popen[bytes]) -> None:
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()
    except OSError:
        pass
    try:
        process.wait(timeout=1)
    except subprocess.TimeoutExpired:
        pass


def run_hygiene_check(
    directory: Path,
    *,
    repo_root: Path | None = None,
    plugin_root: Path | None = None,
    timeout: float = HYGIENE_TIMEOUT,
) -> int:
    """Run bounded staged hygiene checks; strictly advisory (always returns 0)."""
    cmd = [
        sys.executable, "-B", "-m", "sulde.hygiene.cli", "check",
        "--staged", "--repo", "--structure", "--fallbacks", "--test-integrity", "--migrations", "--scaling", "--deps",
    ]
    effective_root = repo_root if repo_root is not None else Path.cwd()
    if (effective_root / ".sulde-hygiene-baseline.json").is_file():
        cmd.append("--ratchet")
    if repo_root is not None:
        cmd.extend(["--root", str(repo_root)])
    env = {
        **os.environ,
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": _hygiene_pythonpath(directory, plugin_root),
    }
    try:
        with tempfile.TemporaryFile() as output:
            process = subprocess.Popen(
                cmd,
                cwd=str(repo_root) if repo_root is not None else None,
                env=env,
                stdout=output,
                stderr=output,
                start_new_session=(os.name == "posix"),
            )
            try:
                code = process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                _terminate_timed_out(process)
                code = None
            output.seek(0)
            rendered = output.read(8192).decode("utf-8", "replace")
            if code is None:
                print(f"sulde advice: sulde-hygiene timed out after {timeout:g}s; commit continues", file=sys.stderr)
            elif code != 0:
                if "No module named" in rendered:
                    print("sulde advice: sulde-hygiene unavailable; commit continues", file=sys.stderr)
                else:
                    if rendered.strip():
                        print(rendered, end="" if rendered.endswith("\n") else "\n", file=sys.stderr)
                    print(f"sulde advice: sulde-hygiene reported staged findings (exit={code}); commit continues", file=sys.stderr)
            elif "WARN" in rendered:
                print(rendered, end="" if rendered.endswith("\n") else "\n", file=sys.stderr)
    except Exception as error:
        print(f"sulde advice: sulde-hygiene unavailable ({type(error).__name__}); commit continues", file=sys.stderr)
    return 0


def run(directory: Path, timeout: float = 2.0, hygiene_timeout: float | None = None) -> int:
    for name in CHECKS:
        process = None
        try:
            path = directory / name
            if not path.is_file():
                print(f"sulde advice: {name} unavailable; commit continues", file=sys.stderr)
                continue
            with tempfile.TemporaryFile() as output:
                process = subprocess.Popen(
                    ["bash", str(path)], stdout=output, stderr=output,
                    start_new_session=(os.name == "posix"),
                )
                try:
                    code = process.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    # This group contains diagnostics only, never the Git operation.
                    _terminate_timed_out(process)
                    code = None
                output.seek(0)
                rendered = output.read(8192).decode("utf-8", "replace")
                if rendered:
                    print(rendered, end="" if rendered.endswith("\n") else "\n", file=sys.stderr)
                if code != 0:
                    print(f"sulde advice: {name} incomplete (exit={code}); commit continues", file=sys.stderr)
        except Exception as error:
            print(f"sulde advice: {name} unavailable ({type(error).__name__}); commit continues", file=sys.stderr)
    budget = min(HYGIENE_TIMEOUT, timeout) if hygiene_timeout is None else hygiene_timeout
    run_hygiene_check(directory, timeout=budget)
    return 0


if __name__ == "__main__":
    try:
        run(Path(__file__).resolve().parent)
    except Exception as error:
        print(f"sulde advice unavailable ({type(error).__name__}); commit continues", file=sys.stderr)
    raise SystemExit(0)
