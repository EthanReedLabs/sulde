"""Bounded problem observations and caller-scoped advice; never execution control.

Only structured failure signals are interpreted. Missing task identity permits
the current callback's warning, not replay into an inferred later task. A write
to stdout/stdin records transport acceptance only, never model consumption.
"""
from __future__ import annotations

import hashlib
from functools import lru_cache
import importlib
import json
import os
from pathlib import Path
import sys
import stat
import time
import uuid

def _load_sibling(name: str, script: str | None = None):
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name != name or name in sys.modules:
            raise
        loader = sys.modules.get("sulde.loader") or importlib.import_module("sulde.loader")
        return loader.load_module(Path(__file__).resolve().with_name(script or f"{name}.py"), name=name)


try:
    from sulde.advisory.context_packer import P1, pack_text
except ModuleNotFoundError:
    _load_sibling("sulde_paths")
    from sulde.advisory.context_packer import P1, pack_text


MAX_ISSUES = 3
MAX_CONTEXT = 1600
OBSERVATION_SECONDS = .08
_EVENTS = {"SessionStart", "UserPromptSubmit", "PreInvocation", "PreToolUse",
           "PostToolUse", "PostToolUseFailure", "PostInvocation", "Stop", "ManagedInput"}

READONLY_TOOLS: frozenset[str] = frozenset({
    "read", "read_file", "view_file", "view_file_outline", "view_code_item",
    "grep", "grep_search", "ripgrep", "rg",
    "glob", "find_by_name", "list", "ls", "list_dir", "list_directory",
    "list_resources", "read_resource", "listmcpresourcestool", "readmcpresourcetool",
    "toolsearch",
    "kb_search", "kb_get", "kb_status", "kb_related", "kb_ingest_status",
    "memory_search", "memory_graph", "event_observe", "engineering_query",
})
READONLY_TOOL_PREFIXES: tuple[str, ...] = (
    "default_api:", "mcp__sulde-kb__", "mcp__sulde__", "sulde-kb:",
)


def _normalize_tool_token(name) -> str:
    token = str(name or "").strip().lower()
    for prefix in READONLY_TOOL_PREFIXES:
        if token.startswith(prefix):
            return token[len(prefix) :]
    return token


def classify_tool_side_effect(payload) -> str:
    """Return 'readonly' strictly for known zero-mutation tools, else 'mutating_or_unknown'."""
    if not isinstance(payload, dict):
        return "mutating_or_unknown"
    raw_tok = _normalize_tool_token(payload.get("raw_tool_name"))
    canon_tok = _normalize_tool_token(payload.get("tool_name") or payload.get("toolName"))
    if raw_tok:
        if raw_tok in READONLY_TOOLS and (not canon_tok or canon_tok in READONLY_TOOLS):
            return "readonly"
        return "mutating_or_unknown"
    if canon_tok and canon_tok in READONLY_TOOLS:
        return "readonly"
    return "mutating_or_unknown"


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                    separators=(",", ":")).encode()).hexdigest()


@lru_cache(maxsize=2)
def _source_version(source_file=__file__):
    # Failure-only local producer identity, not a whole-runtime scan or proof
    # that a host loaded this exact file. Native runtime proofs remain separate.
    with Path(source_file).open("rb") as source:
        raw = source.read(128 * 1024 + 1)
    if len(raw) > 128 * 1024:
        raise ValueError("issue_producer_source_limit")
    return "module-sha256:" + hashlib.sha256(raw).hexdigest()


def issue_home():
    neutral = Path(os.environ.get("SULDE_HOME") or Path.home() / ".sulde")
    return Path(os.environ.get("SULDE_KB_HOME") or neutral / "data/kb")


def _warn(kind, error):
    try:
        print(f"sulde: {kind} ({type(error).__name__}); action_not_retried", file=sys.stderr)
    except (OSError, ValueError):
        pass


def target_from_payload(payload, *, core=None):
    """Bind actual adapter metadata; a directory never selects its own recipient."""
    if core is None:
        core = _load_sibling("task_issues", "task_issues.py")
    session = payload.get("session_id") or payload.get("sessionId")
    cwd = payload.get("cwd") or payload.get("working_directory")
    adapter = payload.get("client") or payload.get("provider") or "claude"
    if not all(isinstance(value, str) and value.strip() for value in (session, cwd, adapter)):
        return None
    root = Path(cwd)
    if not root.is_absolute() or not root.is_dir():
        return None
    task = payload.get("task_id")
    version = payload.get("task_version") or payload.get("task_epoch")
    # Do not infer a task from a prompt, directory, old contract or environment.
    if not (isinstance(task, str) and task and isinstance(version, str) and version):
        task, version = "", ""
    workspace_key = _load_sibling("requirement_evidence", "requirement_evidence.py").workspace_key
    return core.make_target(adapter=adapter, workspace_key=workspace_key(root), session_id=session,
        task_id=task, task_version=version)


def failure_signal(event, payload):
    """No stderr/command parsing or arbitrary payload capture."""
    if event not in {"PostToolUse", "PostToolUseFailure", "ManagedResult"}:
        return None
    if event == "PostToolUseFailure":
        return {"reason": "host_failure_callback", "exit_code": None}
    records = [payload]
    records.extend(payload[name] for name in ("tool_response", "toolResponse", "result", "output")
                   if isinstance(payload.get(name), dict))
    for row in records:
        for field in ("exit_code", "exitCode", "returncode", "return_code"):
            value = row.get(field)
            if type(value) is int and value != 0:
                return {"reason": "nonzero_exit", "exit_code": value}
        if row.get("isError") is True or row.get("is_error") is True or row.get("success") is False:
            return {"reason": "structured_failure", "exit_code": None}
        if row.get("error") is not None:
            return {"reason": "error_reported", "exit_code": None}
    return None


def _failure_text(signal):
    code = signal.get("exit_code")
    detail = f"（退出码 {code}）" if code is not None else ""
    return f"宿主报告工具调用失败{detail}；实际效果、原因及是否为预期失败尚未验证。"


def provider_failures(record):
    """Small protocol projections before a legacy normalizer can drop exit data."""
    candidates = []
    if record.get("type") == "item.completed" and isinstance(record.get("item"), dict):
        item = record["item"]
        candidates.append({"call_id": item.get("id"), "tool_response": item,
                           "success": False if item.get("status") in {"failed", "error"} else None})
    if record.get("type") == "user":
        message = record.get("message")
        blocks = message.get("content") if isinstance(message, dict) else None
        if isinstance(blocks, list):
            candidates.extend({"call_id": block.get("tool_use_id"), "tool_response": block}
                for block in blocks[:20] if isinstance(block, dict) and block.get("type") == "tool_result")
    if record.get("schema") == "cli-jsonl-v1" and record.get("type") == "result" and record.get("status") == "failed":
        candidates.append({"call_id": record.get("run_id"), "success": False})
    result = []
    for payload in candidates:
        signal = failure_signal("ManagedResult", payload)
        if signal is not None:
            result.append({"call_id": payload.get("call_id"), "success": False,
                           "exit_code": signal["exit_code"]})
    return result


def _notification(event):
    boundary = {"PreToolUse": "execution", "PostToolUse": "execution",
                "PostToolUseFailure": "execution"}.get(event, event)
    return {"boundary_key": _digest(boundary),
            "transport_scope": "managed_stdin" if event == "ManagedInput" else "runtime_stdout"}


def _notice_request(target, row, notification):
    return "notice-v2-" + _digest([target, row["id"], row["occurrence_id"], notification])


NATIVE_TAIL_BYTES = 256 * 1024
NATIVE_HEADER_BYTES = 128 * 1024


def _observe_codex_results(event, payload):
    result = {"failures": [], "coverage": "not_required", "bytes_read": 0}
    if payload.get("client") != "codex" or event not in {"PreToolUse", "Stop"}:
        return result
    result["coverage"] = "unconfirmed"
    session, turn, source = (payload.get(k) for k in ("session_id", "turn_id", "transcript_path"))
    if not all(isinstance(s, str) and s for s in (session, turn, source)):
        return result
    try:
        path = Path(source)
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve()
        if not path.is_absolute() or path.resolve(strict=True) != path or not path.is_relative_to(home / "sessions"):
            return result
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or (os.name != "nt" and info.st_uid != os.getuid()):
                return result
            header = stream.readline(NATIVE_HEADER_BYTES + 1)
            if len(header) > NATIVE_HEADER_BYTES or not header.endswith(b"\n"):
                return result
            start = max(len(header), info.st_size - NATIVE_TAIL_BYTES)
            stream.seek(start)
            raw = stream.read(min(NATIVE_TAIL_BYTES, info.st_size - start))
            if start > len(header):
                raw = raw.partition(b"\n")[2]  # discard a potentially partial row
            result["bytes_read"] = len(header) + len(raw)
            after = os.fstat(stream.fileno())
            current = path.stat(follow_symlinks=False)
            if ((current.st_dev, current.st_ino) != (info.st_dev, info.st_ino)
                    or not stat.S_ISREG(current.st_mode) or after.st_size < info.st_size
                    or (after.st_size == info.st_size and after.st_mtime_ns != info.st_mtime_ns)):
                return result
        # Negative filter for the audited host's serialized envelope. It never
        # establishes failure or success: any candidate still needs the full
        # session/turn/call/header checks below. Command output can only cause
        # extra checking, never a failure classification.
        native = raw
        for zero in (b'"exit_code":0,', b'"exit_code": 0,', b'"exit_code":0}', b'"exit_code": 0}'):
            native = native.replace(zero, b"")
        completed_candidate = (b'"item_completed"' in raw and
            (b'"exit_code":' in native or b'"status":"failed"' in raw or b'"status": "failed"' in raw))
        if (not completed_candidate
                and b"Process exited with code " not in raw.replace(b"Process exited with code 0\\n", b"")):
            result["coverage"] = "partial" if b'"custom_tool_call' in raw else "no_failure_candidate"
            return result
        # Ordinary callbacks do not compile/import the failure-only decoder.
        codex_tool_results = _load_sibling("codex_tool_results", "codex_tool_results.py")
        result.update(codex_tool_results.decode(header, raw, payload, limit=MAX_ISSUES))
        for failure in result["failures"]:
            failure["source_version"] = _source_version(codex_tool_results.__file__)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        result.update(failures=[], coverage="unconfirmed")
    return result


def prepare(event, payload, *, home=None, target=None, root=None, core=None):
    """Join current callback advice with bounded same-turn native readback."""
    current = _prepare(event, payload, home=home, target=target, root=root, core=core)
    if payload.get("client") != "codex" or event not in {"PreToolUse", "Stop"}:
        return current
    observed = _observe_codex_results(event, payload)
    current["native_result_coverage"] = observed["coverage"]
    current["children"] = []
    for fact in observed["failures"]:
        # Turn identity permits same-turn delivery, not inferring a task binding
        # from whichever task happens to be current at this later callback.
        origin = {k: payload[k] for k in ("client", "cwd", "session_id") if k in payload}
        origin.update(call_id=_digest([fact["turn_id"], fact["call_id"]]), turn_id=fact["turn_id"],
                      tool_response={"exit_code": fact["exit_code"]})
        child = _prepare("PostToolUse", origin, home=home, root=root, core=core, observation=fact)
        context = "\n".join(p for p in (current["context"], child["context"]) if p)
        if len(context) <= MAX_CONTEXT:
            current["context"] = context
            current["children"].append(child)
    if observed["coverage"] in {"partial", "unconfirmed"}:
        print("sulde: native_tool_result_coverage_unconfirmed; action_not_retried", file=sys.stderr)
    return current


def _prepare(event, payload, *, home=None, target=None, root=None, core=None, observation=None):
    """Prepare current advice; no receipt claims transport before actual output."""
    delivery = {"context": "", "items": [], "target": target, "home": home,
                "status": "not_required", "business_authority": False,
                "notification": _notification(event)}
    signal = failure_signal(event, payload)
    side_effect = classify_tool_side_effect(payload)
    if event not in _EVENTS and signal is None:
        return delivery
    # Ordinary unbound callbacks need no store import/query or task registration.
    explicit_task = bool(payload.get("task_id") and (payload.get("task_version") or payload.get("task_epoch")))
    if signal is None and target is None and not explicit_task:
        return delivery
    try:
        if core is None:
            core = _load_sibling("task_issues", "task_issues.py")
        home = Path(home) if home is not None else issue_home()
        deadline = time.monotonic() + OBSERVATION_SECONDS
        target = target if target is not None else target_from_payload(payload, core=core)
        root = root or payload.get("cwd") or payload.get("working_directory")
        root = Path(root) if isinstance(root, (str, Path)) and str(root) else None
        delivery.update(home=home, target=target)
        fresh = []
        replayed = False
        if signal:
            call = payload.get("call_id") or payload.get("toolUseId") or payload.get("tool_use_id")
            source_version = _source_version()
            evidence = ()
            if observation is not None:
                source_version = "native-codex-0164:" + _digest([source_version, observation["source_version"]])
                evidence = [{"kind": "native_tool_result", "sha256": observation["sha256"],
                             "record_id": observation["record_id"]}]
            if target is not None and isinstance(call, str) and call:
                receipt = core.record_tool_failure(home, target=target, event=event, call=call,
                    signal=signal, turn=payload.get("turn_id") or None, summary=_failure_text(signal),
                    evidence=evidence, source_version=source_version, deadline=deadline)
            else:
                receipt = core.record_issue(home, target=target, request_id="tool-" + uuid.uuid4().hex,
                    kind="execution_failure", invariant="tool_result_reported_failure",
                    summary=_failure_text(signal), evidence=evidence, origin="unclassified",
                    source_version=source_version, deadline=deadline)
            fresh = [receipt["issue"]]
            replayed = receipt.get("status") == "replayed"
        task_bound = bool(target and target.get("task_key") and target.get("task_version_key"))
        partial = False
        if task_bound:
            result = core.query_issues(home, target=target, limit=MAX_ISSUES, open_only=True,
                root=root, notification=delivery["notification"], deadline=deadline)
            if result.get("status") == "unavailable":
                raise ValueError("issue_query_unavailable")
            rows = result.get("issues", [])
            partial = result.get("coverage") == "partial"
            # A busy target must still receive the failure from this callback.
            # Replayed receipts are historical snapshots, so do not reuse their
            # old pending delivery projection over the current stored state.
            if fresh and not replayed:
                rows = fresh + [row for row in rows if row.get("id") != fresh[0]["id"]]
        else:
            # A session-only fact remains queryable explicitly. Never inject it
            # into the next prompt/task just because the same terminal is open.
            rows = fresh
            if fresh and target and replayed:
                current = core.query_issues(home, target=target, limit=MAX_ISSUES, open_only=True,
                    root=root, notification=delivery["notification"], deadline=deadline).get("issues", [])
                rows = [row for row in current if row.get("id") == fresh[0]["id"]
                        and row.get("occurrence_id") == fresh[0]["occurrence_id"]]
        lines = []
        for row in rows[:MAX_ISSUES]:
            request = _notice_request(target, row, delivery["notification"])
            previous = row.get("delivery") or {}
            if previous.get("state") == "unknown" and previous.get("occurrence_id") == row.get("occurrence_id"):
                # The receiver's result is unknown. Preserve for explicit
                # readback/pull, never automatically resend the same notice.
                continue
            if (previous.get("state") == "received"
                    and previous.get("occurrence_id") == row.get("occurrence_id")):
                # Receiver acknowledgment has its own request identity. It is
                # stronger than our per-boundary sender receipt, but still not
                # evidence that the issue has been processed or resolved.
                continue
            if target:
                prior = core.lookup_delivery(home, target=target, issue_id=row["id"],
                    occurrence_id=row["occurrence_id"], **delivery["notification"], deadline=deadline)
                if prior.get("status") != "unobserved":
                    partial = partial or prior.get("status") == "unavailable"
                    continue
            prefix = "历史结算依据需回读；" if row.get("status") == "closed" else ""
            line = f"{row['id']}: {prefix}{str(row.get('summary') or '')[:260]}"
            lines.append(line)
            if target:
                delivery["items"].append({"issue_id": row["id"], "occurrence_id": row["occurrence_id"],
                                          "request_id": request})
        if partial:
            lines.append("本次问题列表覆盖不完整；请通过 engineering_query issues 按当前身份回读剩余问题。")
        if lines:
            scope = "同一回合已完成调用；未推断任务归属" if observation is not None else (
                "当前任务" if task_bound else "当前调用；未推断任务归属")
            readonly_single = (
                side_effect == "readonly"
                and observation is None
                and not partial
                and len(rows[:MAX_ISSUES]) == 1
                and bool(fresh)
                and rows[0]["id"] == fresh[0]["id"]
            )
            footer = (
                "\n只读调用未产生写入副作用；请核对目标路径、行号范围或查询参数后再读取。已处理需记录依据。"
                if readonly_single
                else "\n先核对真实结果与恢复路径；不要盲目重放写入。已处理需记录依据，命令成功不代表问题解决。"
            )
            raw_context = f"[Sulde 问题提示；{scope}；不改变执行权限]\n" + "\n".join(lines) + footer
            delivery["context"] = pack_text(raw_context, MAX_CONTEXT, priority=P1)
            delivery["status"] = "prepared"
        return delivery
    except Exception as error:
        # Keep the immediate useful warning when its durable recording failed.
        delivery.update(status="unavailable", items=[])
        if signal:
            suffix = (
                " 只读调用未产生写入副作用，请核对路径或参数后再读取。"
                if side_effect == "readonly" and observation is None
                else " 请核对实际结果，不要盲目重放写入。"
            )
            delivery["context"] = (
                "[Sulde 问题提示；记录未确认；不改变执行权限] " + _failure_text(signal) + suffix
            )
        _warn("task_issue_observation_unavailable", error)
        return delivery


def finish(delivery, *, send_failed=None, transport_scope=None, core=None):
    """Actual stream handoff is only transport evidence; never Agent processing."""
    for child in (delivery or {}).get("children", []):
        finish(child, send_failed=send_failed, core=core, transport_scope=transport_scope)
    if not delivery or not delivery.get("items") or not delivery.get("target"):
        return
    try:
        if core is None:
            core = _load_sibling("task_issues", "task_issues.py")
        deadline = time.monotonic() + OBSERVATION_SECONDS
        notification = delivery["notification"]
        transport_scope = transport_scope or notification["transport_scope"]
        for item in delivery["items"]:
            core.record_delivery(delivery["home"], target=delivery["target"],
                issue_id=item["issue_id"], occurrence_id=item["occurrence_id"],
                request_id=item["request_id"] + ("-unknown" if send_failed else "-accepted"),
                state="unknown" if send_failed else "accepted", transport_scope=transport_scope,
                boundary_key=notification["boundary_key"], deadline=deadline)
    except Exception as error:
        _warn("task_issue_delivery_unconfirmed", error)


def serialize_delivery_token(delivery):
    """Convert a prepared delivery token into a strictly JSON-serializable dict."""
    if not isinstance(delivery, dict):
        return None
    home_val = delivery.get("home")
    serialized = {
        "items": [dict(item) for item in (delivery.get("items") or []) if isinstance(item, dict)],
        "target": delivery.get("target"),
        "home": str(home_val) if home_val is not None else None,
        "status": delivery.get("status", "not_required"),
        "business_authority": bool(delivery.get("business_authority", False)),
        "notification": dict(delivery.get("notification") or {}),
    }
    children = delivery.get("children")
    if isinstance(children, list) and children:
        serialized["children"] = [
            token for child in children if (token := serialize_delivery_token(child)) is not None
        ]
    return serialized


def deserialize_delivery_token(data):
    """Restore a serialized delivery token (converting home paths back to Path)."""
    if not isinstance(data, dict):
        return None
    home_raw = data.get("home")
    restored = {
        "context": "",
        "items": [dict(item) for item in (data.get("items") or []) if isinstance(item, dict)],
        "target": data.get("target"),
        "home": Path(home_raw) if isinstance(home_raw, str) and home_raw else None,
        "status": data.get("status", "not_required"),
        "business_authority": bool(data.get("business_authority", False)),
        "notification": dict(data.get("notification") or {}),
    }
    children = data.get("children")
    if isinstance(children, list) and children:
        restored["children"] = [
            token for child in children if (token := deserialize_delivery_token(child)) is not None
        ]
    return restored


def pending_for_task(*, root, adapter, session_id, task_id, task_version, home=None):
    """Managed callers already own explicit task identity; no new contract."""
    return prepare("ManagedInput", {"cwd": str(root), "client": adapter, "session_id": session_id,
        "task_id": task_id, "task_version": task_version}, home=home)
