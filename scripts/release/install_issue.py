"""Report a failed installer outcome through existing advisory issue records."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys
import uuid
import stat


def query_failure(error, *, kb_home, workspace):
    """Retain raw query output privately; shared issues carry only its digest."""
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if getattr(error, "query_diagnostic", None) is not None:
            break
        error = error.__cause__
    if error is None or getattr(error, "query_diagnostic", None) is None:
        return None
    if getattr(error, "query_diagnostic_record", None) is not None:
        return error.query_diagnostic_record
    home = Path(kb_home).expanduser().absolute()
    directory = home / "install-diagnostics"
    for path in (home, directory):
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not stat.S_ISDIR(path.lstat().st_mode) or path.is_symlink():
            raise OSError("unsafe_install_diagnostic_directory")
    path = directory / (uuid.uuid4().hex + ".json")
    raw = (json.dumps(error.query_diagnostic, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    if path.read_bytes() != raw:
        raise OSError("install_diagnostic_readback_differs")
    evidence = {"kind": "installation_query", "path": str(path.relative_to(home)),
                "sha256": hashlib.sha256(raw).hexdigest()}
    error.query_diagnostic_record = evidence
    print("sulde: install_query_diagnostic=" + evidence["path"] + "; sha256=" + evidence["sha256"],
          file=sys.stderr, flush=True)
    import task_issues
    from requirement_evidence import workspace_key

    session = os.environ.get("CODEX_THREAD_ID") or os.environ.get("CLAUDE_SESSION_ID")
    target = (task_issues.make_target(adapter="codex" if os.environ.get("CODEX_THREAD_ID") else "claude",
              workspace_key=workspace_key(Path(workspace)), session_id=session) if session else None)
    task_issues.record_issue(home, target=target, request_id="install-query-" + path.stem,
        kind="observation_failure", invariant="installation_query_evidence_preserved",
        summary="安装查询未能提供有效结果；已保留私有原始退出码和输出。查询失败不等于登记损坏，先检查证据，不自动重试安装。",
        evidence=[evidence], source_version=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        origin="unclassified")
    return evidence


def configuration_failure(error, *, kb_home, workspace, transaction_id=None):
    """Keep failure facts even if generation recovery subsequently succeeds.

    This observer cannot alter the installer result or restore configuration.
    The selected process environment identifies a caller, not an approval.
    """
    from codex_plugin_config import ConfigurationError

    if not isinstance(error, ConfigurationError):
        return None
    receipt, target = None, None
    try:
        import task_issues
        from requirement_evidence import workspace_key

        session = os.environ.get("CODEX_THREAD_ID") or os.environ.get("CLAUDE_SESSION_ID")
        adapter = "codex" if os.environ.get("CODEX_THREAD_ID") else "claude"
        if session:
            target = task_issues.make_target(adapter=adapter,
                workspace_key=workspace_key(Path(workspace)), session_id=session)
        facts = error.configuration_continuity
        refs = [{"kind": key, "sha256": value} for key in ("expected_sha256", "observed_sha256")
                if (value := facts.get(key)) is not None]
        request = hashlib.sha256(json.dumps({"transaction": transaction_id or uuid.uuid4().hex,
            "reason": error.reason_code, "evidence": refs}, sort_keys=True).encode("utf-8")).hexdigest()
        changed = error.reason_code == "plugin_configuration_continuity_changed"
        receipt = task_issues.record_issue(kb_home, target=target,
            request_id="install-" + request, kind="outcome_violation" if changed else "observation_failure",
            invariant="plugin_user_configuration_preserved",
            summary=("Codex 更新前后用户配置发生变化；安装完成目标尚未满足。核对实际配置及并发修改，勿覆盖整份旧配置或盲目重试。" if changed else
                     "Codex 更新的用户配置连续性无法核验；尚不能判断配置是否丢失。保留原始结果并检查观测来源，勿盲目重试。"),
            evidence=refs, source_version=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            origin="unclassified")
        issue = receipt["issue"]
    except Exception as recording_error:
        try:
            print("sulde: install_issue_record_unconfirmed (" + type(recording_error).__name__
                  + "); original_install_result_unchanged", file=sys.stderr, flush=True)
        except (OSError, ValueError):
            pass
        return None
    failed = None
    try:
        print("sulde: configuration outcome issue=" + issue["id"]
              + "; result_unverified; inspect_current_configuration_before_retry",
              file=sys.stderr, flush=True)
    except (OSError, ValueError):
        failed = "stderr_unconfirmed"
    if target is not None:
        try:
            task_issues.record_delivery(kb_home, target=target, issue_id=issue["id"],
                occurrence_id=issue["occurrence_id"],
                request_id="install-notice-" + request + ("-unknown" if failed else "-accepted"),
                state="unknown" if failed else "accepted", transport_scope="process_stderr")
        except Exception as delivery_error:
            # The durable issue remains open. Never replace the original
            # installation exception with an observation exception.
            try:
                print("sulde: install_issue_delivery_unconfirmed (" + type(delivery_error).__name__
                      + "); original_install_result_unchanged", file=sys.stderr, flush=True)
            except (OSError, ValueError):
                pass
    return receipt


def observe(error, *, kb_home, workspace=None, transaction=None):
    """A broken observer must never replace the original installer outcome."""
    try:
        # Bind the process caller, not the checkout that contains the installer.
        # A missing cwd remains unknown; source ROOT is never a recipient fallback.
        if workspace is None:
            workspace = Path.cwd()
        return query_failure(error, kb_home=kb_home, workspace=workspace) or configuration_failure(
            error, kb_home=kb_home, workspace=workspace,
            transaction_id=getattr(transaction, "transaction_id", None))
    except Exception:
        try:
            print("sulde: install_issue_observation_unavailable; original_install_result_unchanged",
                  file=sys.stderr, flush=True)
        except (OSError, ValueError):
            pass
        return None
