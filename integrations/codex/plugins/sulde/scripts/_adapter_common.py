from __future__ import annotations

from contextlib import contextmanager
import json
import io
import os
import re
import runpy
import signal
import subprocess
import sys
import traceback
import time
from pathlib import Path
from typing import Any

sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
RUNTIME_ROOT = PLUGIN_ROOT / "runtime"


@contextmanager
def _execution_deadline(timeout: float, command: list[str]):
    """Preserve the former subprocess timeout for POSIX in-process Hooks."""
    if os.name == "nt" or not hasattr(signal, "setitimer"):
        yield
        return
    previous_handler = signal.getsignal(signal.SIGALRM)
    previous_timer = signal.getitimer(signal.ITIMER_REAL)

    def expired(_signum, _frame):
        raise subprocess.TimeoutExpired(command, timeout)

    started = time.monotonic()
    signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, min(timeout, previous_timer[0]) if previous_timer[0] else timeout)
    try:
        yield
    finally:
        signal.signal(signal.SIGALRM, previous_handler)
        remaining = max(0.000001, previous_timer[0] - (time.monotonic() - started)) if previous_timer[0] else 0
        signal.setitimer(signal.ITIMER_REAL, remaining, previous_timer[1])


def configure_utf8_stdio() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="strict")


def normalize_codex_session(payload: dict[str, Any]) -> dict[str, Any]:
    """Give every Codex Hook phase the same durable native session identity.

    Some Codex payload versions omit ``sessionId`` outside SessionStart while
    still exporting ``CODEX_THREAD_ID``.  Letting those phases fall back to an
    empty/workspace lane is what allowed two sessions in one checkout to share
    task state.  The environment value is a host identity hint only; contract
    routing remains owned by the persisted session-workspace mapping.
    """
    if not str(payload.get("session_id") or "").strip():
        selected = str(
            payload.get("sessionId") or os.environ.get("CODEX_THREAD_ID") or ""
        ).strip()
        if selected:
            payload["session_id"] = selected
    return payload


def runtime_root() -> Path:
    # 发布件形态:stage_plugin 把运行时拷进 plugin/runtime(自包含);
    # 开发机形态:无 staging,回退到仓库根(integrations/codex/plugins/sulde → 仓库),
    # 保持"改码即生效"
    if RUNTIME_ROOT.is_dir():
        return RUNTIME_ROOT
    configured = os.environ.get("SULDE_SOURCE_ROOT")
    if configured:
        candidate = Path(configured).expanduser()
        if (candidate / "scripts" / "kb").is_dir():
            return candidate
    # 本地 marketplace 会把裸 plugin 复制进 ~/.codex/plugins/cache，缓存内没有
    # staging 生成的 runtime/，也已失去相对仓库位置。此时从 Codex 配置中已登记的
    # local marketplace source 反查源码根；只接受同时含 scripts/kb 与 CANON.md 的祖先。
    codex_home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")).expanduser()
    try:
        config = (codex_home / "config.toml").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        config = ""
    for match in re.finditer(
        r"(?ms)^\[marketplaces\.[^\]]+\]\s*$\n(.*?)(?=^\[|\Z)", config
    ):
        block = match.group(1)
        if not re.search(r'(?m)^source_type\s*=\s*["\']local["\']\s*$', block):
            continue
        source_match = re.search(r'(?m)^source\s*=\s*("(?:[^"\\]|\\.)*")\s*$', block)
        if not source_match:
            continue
        try:
            source = Path(json.loads(source_match.group(1))).expanduser().resolve()
        except (TypeError, ValueError, OSError, json.JSONDecodeError):
            continue
        for candidate in (source, *list(source.parents)[:6]):
            if (candidate / "scripts" / "kb").is_dir() and (candidate / "CANON.md").is_file():
                return candidate
    repo_root = PLUGIN_ROOT.parents[3]
    if (repo_root / "scripts" / "kb").is_dir():
        return repo_root
    return RUNTIME_ROOT


_TRUSTED_INPROCESS_HOOKS = frozenset({
    "pre_tool_use.py",
    "post_tool_use.py",
    "user_prompt_submit.py",
    "session_start.py",
    "stop.py",
})


def _is_trusted_inprocess_hook(script: Path) -> bool:
    try:
        resolved = script.resolve()
        hooks_dir = (runtime_root() / "hooks").resolve()
        return resolved.parent == hooks_dir and resolved.name in _TRUSTED_INPROCESS_HOOKS
    except OSError:
        return False


def _extract_child_cwd(input_text: str | None) -> str | None:
    if not input_text:
        return None
    try:
        parsed = json.loads(input_text)
        if isinstance(parsed, dict):
            raw_cwd = parsed.get("cwd") or parsed.get("working_directory")
            if isinstance(raw_cwd, str) and raw_cwd.strip() and Path(raw_cwd.strip()).expanduser().is_dir():
                return str(Path(raw_cwd.strip()).expanduser().resolve())
    except (ValueError, OSError):
        return None
    return None


def run_runtime(
    script: Path,
    *,
    args: tuple[str, ...] = (),
    input_text: str | None = None,
    timeout: float,
) -> subprocess.CompletedProcess[str]:
    child_cwd = _extract_child_cwd(input_text)
    if os.environ.get("SULDE_CODEX_IN_PROCESS_HOOK", "1") != "0" and _is_trusted_inprocess_hook(script):
        old_argv = sys.argv
        old_stdin, old_stdout, old_stderr = sys.stdin, sys.stdout, sys.stderr
        old_path = list(sys.path)
        try:
            old_cwd: str | None = os.getcwd()
        except OSError:
            old_cwd = None
        stdin_bytes = io.BytesIO((input_text or "").encode("utf-8"))
        stdout_bytes = io.BytesIO()
        stderr_bytes = io.BytesIO()
        sys.stdin = io.TextIOWrapper(stdin_bytes, encoding="utf-8", errors="strict")
        sys.stdout = io.TextIOWrapper(stdout_bytes, encoding="utf-8", errors="strict")
        sys.stderr = io.TextIOWrapper(stderr_bytes, encoding="utf-8", errors="replace")
        sys.argv = [str(script), *args]
        command = [sys.executable, "-B", str(script), *args]
        returncode = 0
        try:
            if child_cwd:
                os.chdir(child_cwd)
            with _execution_deadline(timeout, command):
                runpy.run_path(str(script), run_name="__main__")
        except SystemExit as error:
            returncode = 0 if error.code in (None, 0) else (error.code if isinstance(error.code, int) else 1)
        except subprocess.TimeoutExpired:
            raise
        except BaseException:  # match a child Python process without killing the bridge
            traceback.print_exc(file=sys.stderr)
            returncode = 1
        finally:
            try:
                sys.stdout.flush()
                sys.stderr.flush()
            except (OSError, ValueError):  # closed or replaced TextIOWrapper
                pass
            stdout = stdout_bytes.getvalue().decode("utf-8", errors="replace")
            stderr = stderr_bytes.getvalue().decode("utf-8", errors="replace")
            sys.argv = old_argv
            sys.stdin, sys.stdout, sys.stderr = old_stdin, old_stdout, old_stderr
            sys.path[:] = old_path
            if old_cwd is not None:
                try:
                    os.chdir(old_cwd)
                except OSError:
                    pass
        return subprocess.CompletedProcess(
            command,
            returncode,
            stdout,
            stderr,
        )
    environment = os.environ.copy()
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    # Reconfiguring this adapter's streams does not configure its child. Match
    # the UTF-8 subprocess pipe contract even under a legacy Windows code page.
    environment["PYTHONUTF8"] = "1"
    environment["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [sys.executable, "-B", str(script), *args],
        input=input_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=child_cwd,
        env=environment,
        timeout=timeout,
        check=False,
    )

def confirmation_guidance(event: str = "SessionStart", payload: dict[str, Any] | None = None) -> str:
    """Available even when optional memory/status modules cannot start."""
    compact_fallback = (
        "[Sulde 主动确认协议 / advisory-v1]\n"
        "Sulde 仅提供旁路提示与记录，不改变宿主权限。常规读日志、搜索、本地开发测试及已授权范围 Git/传输直接继续；"
        "未授权的不可恢复删除、生产变更、发布/费用、私有数据外传或安全权限改动须事前向人确认。\n"
        "明确拒绝/取消与宿主拒绝均须遵守，不换入口绕过；未答复、超时、界面消失与 Hook 提示均非授权；"
        "结果未知先核对再行动，历史故障不作为执行门禁。"
    )
    anchor_fallback = (
        "[Sulde advisory-v1] 旁路提示不改宿主权限；用户已有明确授权范围直接继续，"
        "未授权不可逆/生产/外传变更须事前确认；明确拒绝须尊重，超时/提示非授权，未知结果先核对。"
    )
    try:
        with _execution_deadline(1.5, ["sulde-confirmation-guidance"]):
            sys.path.insert(0, str(runtime_root() / "scripts/kb"))
            from guardian_advisory import select_guidance
            return select_guidance(event, payload)
    except Exception:
        return compact_fallback if event == "SessionStart" else anchor_fallback
