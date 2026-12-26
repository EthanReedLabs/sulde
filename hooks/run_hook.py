#!/usr/bin/env python3
"""Select Sulde's Python before a Claude Hook reads input or produces effects."""
from pathlib import Path
import os
import subprocess
import sys

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from sulde.loader import load_module as _load_module
    from sulde.paths import kb_home
    resolve_venv_python = _load_module(HERE / "lib" / "kb_cli.py", name="kb_cli").resolve_venv_python
except ImportError:
    import importlib.util

    def kb_home() -> Path:
        raw = os.environ.get("SULDE_KB_HOME")
        if raw:
            return Path(raw).expanduser()
        return Path.home() / ".sulde" / "data" / "kb"

    _spec = importlib.util.spec_from_file_location("kb_cli", HERE / "lib" / "kb_cli.py")
    assert _spec is not None and _spec.loader is not None
    _kb_cli = importlib.util.module_from_spec(_spec)
    sys.modules["kb_cli"] = _kb_cli
    _spec.loader.exec_module(_kb_cli)
    resolve_venv_python = _kb_cli.resolve_venv_python


ENTRIES = frozenset({
    "pre_tool_use.py", "post_tool_use.py", "user_prompt_submit.py",
    "canon_inject.py", "session_start.py", "pre_compact.py", "notification.py", "stop.py",
})


def _execute(command, environment):
    if os.name == "nt":
        # Windows execve is not POSIX process replacement. Wait for exactly one
        # child and preserve its exit status and inherited, unread stdio. Do not
        # create a console when called by a windowless host.
        return subprocess.run(command, env=environment, check=False,
                              stdin=sys.stdin, stdout=sys.stdout, stderr=sys.stderr,
                              creationflags=subprocess.CREATE_NO_WINDOW).returncode
    os.execve(command[0], command, environment)
    return 0


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in ENTRIES:
        print("sulde: hook_entry_unavailable; native_authority_unchanged", file=sys.stderr)
        return 0
    try:
        python = resolve_venv_python(kb_home(), require_executable=True)
    except (OSError, RuntimeError, ValueError):
        python = None
    if python is None:
        print("sulde: hook_python_degraded; using host Python without managed dependencies", file=sys.stderr)
        python = Path(sys.executable)
    try:
        existing_py = os.environ.get("PYTHONPATH", "")
        py_path = f"{ROOT}{os.pathsep}{existing_py}" if existing_py else str(ROOT)
        return _execute([str(python), "-B", str(HERE / sys.argv[1])],
                        {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": py_path})
    except OSError as error:
        print(f"sulde: hook_python_unavailable ({type(error).__name__}); no replay; native_authority_unchanged",
              file=sys.stderr)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
