#!/usr/bin/env python3
"""Prepare pending knowledge for review: DB import payload, or legacy Git branch."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from functools import lru_cache
from importlib import import_module
from importlib.machinery import ModuleSpec
from importlib.util import module_from_spec
from pathlib import Path, PurePosixPath
from typing import Any

sys.dont_write_bytecode = True

try:
    from sulde.loader import load_module as _load_module, load_runtime_module as _load_runtime_module
    from sulde.paths import kb_home
    from sulde.platform.file_lock import lock_exclusive_nonblocking, unlock
except ImportError:
    import sulde_paths as _bootstrap  # noqa: F401
    from sulde.loader import load_module as _load_module, load_runtime_module as _load_runtime_module
    from sulde.paths import kb_home
    from sulde.platform.file_lock import lock_exclusive_nonblocking, unlock

from sedimentation_schema import validate_document


RUNTIME_ROOT = Path(__file__).resolve().parents[2]
REPO_ROOT = RUNTIME_ROOT
kb_cli = _load_runtime_module("hooks/lib/kb_cli.py", name="kb_cli")
_command_template = _load_module(Path(__file__).with_name("command_template.py"), name="command_template")
split_command_template = _command_template.split_command_template
SKILL_PATH = RUNTIME_ROOT / "skills" / "sediment" / "SKILL.md"
KB_INDEX_ROOT = RUNTIME_ROOT / "tools" / "kb-index"
DEFAULT_LLM_CMD = _command_template.default_llm_command()
RESULT_FIELDS = {"action", "container", "target_doc_id", "doc_id", "slug", "markdown", "reason"}
ACTIONS = {"new", "merge", "skip", "unsure"}
CONTAINERS = {"anti-patterns", "platform-kb", "tech-docs", "case-studies", "work-model"}
PLATFORMS = {"android", "ios", "flutter", "harmonyos", "web", "cross", "none"}
CANDIDATE_RE = re.compile(
    r"^(?P<prefix>\s*-\s+(?:\*\*沉淀候选\*\*\s*[：:]\s*)?)"
    r"(?P<lesson>.+?)（待 /sediment (?:处理|人工处理)）(?P<trailing>\s*)$"
)
MANUAL_CANDIDATE_RE = re.compile(
    r"^(?P<prefix>\s*-\s+(?:\*\*沉淀候选\*\*\s*[：:]\s*)?)"
    r"(?P<lesson>.+?)（❓ (?:证据不足待裁决|存疑留人工)）(?P<trailing>\s*)$"
)
RESOLVED_CANDIDATE_RE = re.compile(
    r"^(?P<prefix>\s*-\s+(?:\*\*沉淀候选\*\*\s*[：:]\s*)?)(?P<lesson>.+?)"
    r"(?P<marker>（✅ (?:已沉淀|候选已成文待入库|判重放弃:已有) .+?）)(?P<trailing>\s*)$"
)
FRONTMATTER_KEY_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*):(?:\s*(.*))?$")
ANTI_INDEX_RE = re.compile(r"^- ap-(\d{4})\b")
RUN_ID_RE = re.compile(r"^\d{8}-\d{6}(?:-[0-9a-f]{32})?$")
ISOLATED_RUN_ENV = "SULDE_AUTO_SEDIMENT_ISOLATED"
MANUAL_ACTIONS = {"new", "merge", "skip"}
MANUAL_RESOLUTION_FIELDS = {
    "candidate_line_index",
    "lesson",
    "action",
    "target",
    "reason",
}


class SedimentError(RuntimeError):
    """Controlled runtime failure (exit 2 unless it is a deny interception)."""


class DenyInterception(SedimentError):
    """Generated knowledge was rejected by the deny lint (exit 1)."""


class CandidateTimeout(SedimentError):
    """One candidate exhausted its LLM time budget."""


class ProviderFailure(SedimentError):
    """A provider could not run, independent of the candidate's knowledge value."""
    def __init__(self, message, *, kind="provider_unavailable"):
        super().__init__(message)
        self.kind = kind


@dataclass(frozen=True)
class KbIndexCli:
    home: Path
    root: Path
    python: Path | None = None

    def command(self, name: str, *arguments: str) -> list[str]:
        if name == "build":
            arguments = ("--repo-root", str(REPO_ROOT), *arguments)
        try:
            return kb_cli.build_command(
                RUNTIME_ROOT,
                self.home,
                name,
                arguments,
                python=self.python,
                entry_root=self.root,
            )
        except (kb_cli.CliUnavailableError, ValueError) as error:
            raise SedimentError(str(error)) from error


@dataclass(frozen=True)
class Candidate:
    line_index: int
    lesson: str
    context: str = ""
    context_sha256: str = ""
    knowledge_base: dict[str, Any] | None = None
    evidence: dict[str, Any] | None = None


@dataclass
class Disposition:
    candidate: Candidate
    action: str
    doc_id: str | None
    reason: str
    changed_paths: tuple[Path, ...] = ()
    published: bool = False
    reservation: dict[str, str] | None = None


@dataclass(frozen=True)
class ManualResolution:
    candidate: Candidate
    action: str
    target: str
    reason: str


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_run_id() -> str:
    return datetime.now().astimezone().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex


def validate_run_id(run_id: str) -> str:
    if RUN_ID_RE.fullmatch(run_id) is None:
        raise SedimentError("run_id must use YYYYmmdd-HHMMSS with an optional 32-hex suffix")
    return run_id


def decisions_path(home: Path, run_id: str) -> Path:
    return home / "sediment-runs" / f"decisions-{validate_run_id(run_id)}.jsonl"


def manual_resolutions_path(home: Path, run_id: str) -> Path:
    return home / "sediment-runs" / f"manual-resolutions-{validate_run_id(run_id)}.json"


def run_command(
    arguments: list[str],
    *,
    cwd: Path | None = None,
    input_text: str | None = None,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            arguments,
            cwd=REPO_ROOT if cwd is None else cwd,
            input=input_text,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        raise CandidateTimeout(
            f"LLM command timed out after {timeout:g}s"
        ) from error
    except OSError as error:
        raise SedimentError(f"command failed to start ({arguments[0]}): {error}") from error


def require_success(arguments: list[str], label: str) -> str:
    completed = run_command(arguments)
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip()
        raise SedimentError(f"{label} exited {completed.returncode}: {detail[:1000]}")
    if completed.stdout.strip():
        print(completed.stdout.strip())
    return completed.stdout


def run_llm(command_template: str, prompt: str, timeout: float | None = None) -> str:
    try:
        arguments = split_command_template(command_template)
    except ValueError as error:
        raise SedimentError(f"invalid --llm-cmd: {error}") from error
    if not arguments:
        raise SedimentError("--llm-cmd cannot be empty")
    stdin_prompt: str | None = prompt
    expanded: list[str] = []
    for argument in arguments:
        if argument == "{prompt}":
            continue
        if "{prompt}" in argument:
            argument = argument.replace("{prompt}", prompt)
            stdin_prompt = None
        expanded.append(argument)
    try:
        completed = run_command(expanded, input_text=stdin_prompt, timeout=timeout)
    except CandidateTimeout:
        raise
    except SedimentError as error:
        raise ProviderFailure(str(error), kind="host_denied" if isinstance(error.__cause__, PermissionError)
                              else "provider_unavailable") from error
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip()
        raise ProviderFailure(f"LLM command exited {completed.returncode}: {detail[:500]}",
                              kind="host_denied" if completed.returncode in {77, 126} else "provider_unavailable")
    return completed.stdout


def strip_json_fence(raw: str) -> str:
    text = raw.strip()
    if text.startswith("```") and text.endswith("```"):
        lines = text.splitlines()
        if len(lines) >= 2 and lines[0].strip().lower() in {"```", "```json"}:
            return "\n".join(lines[1:-1]).strip()
    return text


def parse_result(raw: str) -> dict[str, Any]:
    try:
        payload = json.loads(strip_json_fence(raw))
        json.dumps(payload, allow_nan=False)
    except (json.JSONDecodeError, ValueError) as error:
        raise SedimentError(f"invalid LLM JSON: {error}") from error
    if not isinstance(payload, dict) or not set(payload) <= RESULT_FIELDS | {"review", "processing"} \
            or not (RESULT_FIELDS - {"slug"}) <= set(payload):
        raise SedimentError("LLM JSON has invalid fields")
    payload.setdefault("slug", None)
    for optional in ("review", "processing"):
        if optional in payload and not isinstance(payload[optional], dict):
            raise SedimentError(f"{optional} must be an object")
    if not isinstance(payload["action"], str) or payload["action"] not in ACTIONS:
        raise SedimentError(f"invalid action: {payload['action']}")
    for key in RESULT_FIELDS - {"target_doc_id", "doc_id", "slug"}:
        if not isinstance(payload[key], str):
            raise SedimentError(f"{key} must be a string")
    for key in ("target_doc_id", "doc_id", "slug"):
        if payload.get(key) is not None and not isinstance(payload[key], str):
            raise SedimentError(f"{key} must be a string or null")
    if payload["container"] and payload["container"] not in CONTAINERS:
        raise SedimentError(f"invalid container: {payload['container']}")
    action = payload["action"]
    if action == "new" and (not payload["container"] or not payload["markdown"].strip()):
        raise SedimentError("new requires container and markdown")
    if action in {"merge", "skip"} and not str(payload["target_doc_id"] or "").strip():
        raise SedimentError(f"{action} requires target_doc_id")
    return payload


def call_llm(
    command_template: str,
    prompt: str,
    *,
    deadline: float | None = None,
    attempts: int = 2,
) -> dict[str, Any]:
    errors: list[str] = []
    for attempt in range(attempts):
        actual_prompt = prompt
        if attempt:
            actual_prompt += "\n\n上次输出无法解析。只输出满足指定契约的裸 JSON。"
        try:
            timeout = None if deadline is None else deadline - time.monotonic()
            if timeout is not None and timeout <= 0:
                raise CandidateTimeout("candidate LLM time budget exhausted")
            return parse_result(run_llm(command_template, actual_prompt, timeout))
        except CandidateTimeout:
            raise
        except ProviderFailure:
            raise
        except SedimentError as error:
            errors.append(str(error))
    raise SedimentError("LLM output invalid after retry: " + " | ".join(errors))


def load_candidates_from_lines(lines: list[str], maximum: int = sys.maxsize) -> list[Candidate]:
    candidates: list[Candidate] = []
    for index, line in enumerate(lines):
        match = CANDIDATE_RE.match(line.rstrip("\r\n"))
        if match:
            start = index
            for cursor in range(index - 1, -1, -1):
                stripped = lines[cursor].strip()
                if stripped == "### Layer1 问题卡":
                    start = cursor
                    break
                if stripped.startswith(("## ", "### ")):
                    break
            context = "".join(lines[start:index]).strip() if start < index else ""
            digest = hashlib.sha256(context.encode("utf-8")).hexdigest() if context else ""
            candidates.append(
                Candidate(index, match.group("lesson").strip(), context, digest)
            )
            if len(candidates) >= maximum:
                break
    return candidates


def load_candidates(path: Path, maximum: int) -> tuple[list[str], list[Candidate]]:
    try:
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    except (OSError, UnicodeError) as error:
        raise SedimentError(f"cannot read candidates: {error}") from error
    return lines, load_candidates_from_lines(lines, maximum)


def candidate_input(candidate: Candidate) -> dict[str, Any]:
    """Stable review identity; private locations never become public provenance."""
    evidence = candidate.evidence or {}
    return {"lesson": candidate.lesson, "context_sha256": candidate.context_sha256,
            "claim_type": evidence.get("claim_type", "engineering_fix"),
            "sources": sorted([{key: item.get(key) for key in ("source_id", "kind", "sha256", "version")}
                               for item in evidence.get("sources", [])], key=lambda item: str(item.get("source_id", ""))),
            "memory_provenance": evidence.get("memory_provenance", {})}


def attach_evidence(candidate: Candidate, *, home: Path, lines: list[str],
                    evidence_file: Path | None = None, extra_roots=()) -> Candidate:
    """Use an adapter-owned source bundle, and retain captured memory provenance.

    The default manifest is optional. A managed evidence adapter may publish it
    automatically; the LLM cannot invent a source kind/path in its response.
    Memory source IDs alone remain statements, never independent execution proof.
    """
    evidence: dict[str, Any] = {"sources": [], "claim_type": "engineering_fix"}
    matches = []
    path = evidence_file or home / "sediment-evidence.json"
    if path.exists():
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 1_000_000:
            raise SedimentError("evidence adapter manifest must be bounded regular data")
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
            if manifest.get("schema") != "sulde-sediment-evidence-v1" or not isinstance(manifest.get("candidates"), list):
                raise ValueError("invalid manifest")
            matches = [item for item in manifest["candidates"] if isinstance(item, dict)
                       and item.get("lesson_sha256") == hashlib.sha256(candidate.lesson.encode("utf-8")).hexdigest()
                       and item.get("context_sha256", "") == candidate.context_sha256]
            if len(matches) > 1:
                raise ValueError("ambiguous candidate evidence")
            if matches:
                evidence.update({key: matches[0][key] for key in ("claim_type", "sources") if key in matches[0]})
                if (not isinstance(evidence["sources"], list) or len(evidence["sources"]) > 32
                        or any(not isinstance(item, dict) for item in evidence["sources"])):
                    raise ValueError("invalid sources")
        except (AttributeError, TypeError, ValueError, UnicodeError) as error:
            raise SedimentError("invalid evidence adapter manifest") from error
    # The distiller publishes a stable work marker after each delivered block.
    # Resolve only that work, without scanning all historical tasks or raw logs.
    for line in lines[candidate.line_index + 1:]:
        if line.startswith("## "):
            break
        match = re.fullmatch(r"<!-- distill-work:([a-zA-Z0-9_-]+) sha256:[0-9a-f]{64} -->", line.strip())
        if match:
            try:
                from distill_state import Store
                job = Store(home, initialize=False).get(match.group(1))
            except (ImportError, OSError, ValueError, RuntimeError, sqlite3.Error) as error:
                evidence["memory_provenance"] = {"work_key": match.group(1), "status": "unavailable",
                                                  "error_kind": type(error).__name__}
                break
            if job:
                def decoded(value):
                    return json.loads(value) if isinstance(value, str) else value
                evidence["memory_provenance"] = {
                    "work_key": match.group(1),
                    "sources": decoded(job.get("sources_json", job.get("sources", []))),
                    "scope": decoded(job.get("scope_json", job.get("scope", {}))),
                    "proof_scope": "captured_memory_statements_not_execution_verification",
                }
                try:
                    from sediment_sources import collect
                    automatic = collect(home, job, candidate.lesson, explicit_roots=extra_roots, context=candidate.context)
                    evidence["sources"] = list({item["source_id"]: item for item in [
                        *evidence["sources"], *automatic["sources"]]}.values())[:32]
                    evidence["source_adapter"] = automatic["adapter"]
                    if "claim_type" in automatic and not matches:
                        evidence["claim_type"] = automatic["claim_type"]
                except (ImportError, OSError, ValueError, RuntimeError, KeyError, TypeError, sqlite3.Error) as error:
                    evidence["source_adapter_error"] = type(error).__name__
            break
    return replace(candidate, evidence=evidence)


def qualification_prompt(candidate: Candidate, allowed_roots) -> str:
    from memory_review import review_context, assessment_instructions
    value = candidate_input(candidate)
    dossier = review_context(value, sources=(candidate.evidence or {}).get("sources", []),
                             allowed_roots=allowed_roots)
    return ("\n正式通用知识发布模式：来源不足可留待证，不新增人工口令或业务否决。"
            "只读审阅以下材料，字段和来源标签由采集适配器提供；不把记忆声明当执行结果。\n"
            + assessment_instructions(value) + "\n来源材料（私有上下文，不复制到通用正文）：\n"
            + json.dumps(dossier, ensure_ascii=False))


def evidence_roots(home: Path, explicit=()):
    from sediment_sources import source_roots
    return [home, *explicit, *source_roots(home, explicit)]


def append_decision(path: Path, candidate: Candidate, decision: dict[str, Any]) -> None:
    record = {
        "candidate_line_index": candidate.line_index,
        "lesson": candidate.lesson,
        "context_sha256": candidate.context_sha256,
        "decision": decision,
        "ts": utc_now(),
    }
    if candidate.knowledge_base is not None:
        record["knowledge_base"] = candidate.knowledge_base
    if candidate.evidence is not None:
        record["evidence"] = candidate.evidence
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as error:
        raise SedimentError(f"cannot append decision: {error}") from error


def load_decisions(
    path: Path, *, recover_truncated_tail: bool = False
) -> list[tuple[Candidate, dict[str, Any]]]:
    try:
        chunks = path.read_bytes().splitlines(keepends=True)
    except FileNotFoundError as error:
        raise SedimentError(f"decisions file does not exist: {path}") from error
    except OSError as error:
        raise SedimentError(f"cannot read decisions file: {error}") from error
    decisions: list[tuple[Candidate, dict[str, Any]]] = []
    seen: set[int] = set()
    valid_bytes = 0
    for number, chunk in enumerate(chunks, 1):
        try:
            raw = chunk.decode("utf-8").rstrip("\r\n")
            record = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            is_truncated_tail = number == len(chunks) and not chunk.endswith((b"\n", b"\r"))
            if recover_truncated_tail and is_truncated_tail:
                try:
                    with path.open("r+b") as handle:
                        handle.truncate(valid_bytes)
                        handle.flush()
                        os.fsync(handle.fileno())
                except OSError as truncate_error:
                    raise SedimentError(
                        f"cannot repair truncated decisions tail: {truncate_error}"
                    ) from truncate_error
                break
            raise SedimentError(f"invalid decisions JSONL line {number}: {error}") from error
        allowed_fields = {
            "candidate_line_index", "lesson", "context_sha256", "decision", "ts"
        }
        if (
            not isinstance(record, dict)
            or not (allowed_fields - {"context_sha256"}) <= set(record)
            or set(record) - allowed_fields - {"knowledge_base", "evidence"}
        ):
            raise SedimentError(f"invalid decisions record at line {number}")
        line_index = record["candidate_line_index"]
        lesson = record["lesson"]
        if not isinstance(line_index, int) or line_index < 0 or not isinstance(lesson, str):
            raise SedimentError(f"invalid candidate identity at decisions line {number}")
        if line_index in seen:
            raise SedimentError(f"duplicate candidate_line_index in decisions: {line_index}")
        seen.add(line_index)
        decision = parse_result(json.dumps(record["decision"], ensure_ascii=False))
        context_sha256 = record.get("context_sha256", "")
        if not isinstance(context_sha256, str):
            raise SedimentError(f"invalid context_sha256 at decisions line {number}")
        knowledge_base = record.get("knowledge_base")
        if knowledge_base is not None and not isinstance(knowledge_base, dict):
            raise SedimentError(f"invalid knowledge_base at decisions line {number}")
        evidence = record.get("evidence")
        if evidence is not None and not isinstance(evidence, dict):
            raise SedimentError(f"invalid evidence binding at decisions line {number}")
        decisions.append((Candidate(line_index, lesson, "", context_sha256, knowledge_base, evidence), decision))
        valid_bytes += len(chunk)
    return decisions


def load_manual_resolutions(path: Path) -> list[ManualResolution]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise SedimentError(f"manual resolution file does not exist: {path}") from error
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise SedimentError(f"cannot read manual resolution file: {error}") from error
    if not isinstance(payload, list) or not payload:
        raise SedimentError("manual resolution file must be a non-empty JSON array")
    resolutions: list[ManualResolution] = []
    seen: set[int] = set()
    for number, record in enumerate(payload, 1):
        if not isinstance(record, dict) or set(record) != MANUAL_RESOLUTION_FIELDS:
            raise SedimentError(f"invalid manual resolution record at item {number}")
        line_index = record["candidate_line_index"]
        lesson = record["lesson"]
        action = record["action"]
        target = record["target"]
        reason = record["reason"]
        if not isinstance(line_index, int) or line_index < 0:
            raise SedimentError(f"invalid candidate_line_index at item {number}")
        if line_index in seen:
            raise SedimentError(
                f"duplicate candidate_line_index in manual resolutions: {line_index}"
            )
        seen.add(line_index)
        if not isinstance(lesson, str) or not lesson.strip():
            raise SedimentError(f"manual resolution lesson must be non-empty at item {number}")
        if action not in MANUAL_ACTIONS:
            raise SedimentError(f"invalid manual resolution action at item {number}: {action}")
        if not isinstance(target, str) or not target.strip():
            raise SedimentError(f"manual resolution target must be non-empty at item {number}")
        if not isinstance(reason, str) or not reason.strip():
            raise SedimentError(f"manual resolution reason must be non-empty at item {number}")
        resolutions.append(
            ManualResolution(
                Candidate(line_index, lesson.strip()),
                action,
                target.strip(),
                reason.strip(),
            )
        )
    return resolutions


def validate_decision_candidates(
    lines: list[str], decisions: list[tuple[Candidate, dict[str, Any]]]
) -> None:
    current_by_line = {
        candidate.line_index: candidate
        for candidate in load_candidates_from_lines(lines)
    }
    for candidate, _ in decisions:
        if candidate.line_index >= len(lines):
            raise SedimentError(
                f"candidate line no longer exists: {candidate.line_index}"
            )
        content = lines[candidate.line_index].rstrip("\r\n")
        match = CANDIDATE_RE.match(content)
        if match is None or match.group("lesson").strip() != candidate.lesson:
            raise SedimentError(
                f"candidate changed since decide: line {candidate.line_index}"
            )
        current = current_by_line.get(candidate.line_index)
        if (
            candidate.context_sha256
            and (current is None or current.context_sha256 != candidate.context_sha256)
        ):
            raise SedimentError(
                f"candidate problem-card context changed since decide: line {candidate.line_index}"
            )


def atomic_write(path: Path, text: str) -> None:
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def acquire_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+", encoding="utf-8")
    try:
        lock_exclusive_nonblocking(handle)
    except BlockingIOError as error:
        handle.close()
        raise SedimentError("another auto-sediment instance is running") from error
    handle.seek(0)
    handle.truncate()
    handle.write(f"pid={os.getpid()} started={utc_now()}\n")
    handle.flush()
    return handle


@dataclass(frozen=True)
class SourceBinding:
    root: Path
    common_dir: Path
    head: str


def resolve_source_binding(args: argparse.Namespace, home: Path) -> SourceBinding:
    """Read an explicit authoring binding; never infer it from the caller's cwd."""
    expected_common: Path | None = None
    selected = args.source_root
    config = home / "auto-sediment-source.json"
    if selected is None and config.exists():
        try:
            payload = json.loads(config.read_text(encoding="utf-8"))
            if (
                not isinstance(payload, dict)
                or payload.get("schema") != "sulde-auto-sediment-source-v1"
            ):
                raise ValueError("unsupported source binding schema")
            selected = Path(payload["source_root"])
            expected_common = Path(payload["git_common_dir"])
            if not expected_common.is_absolute():
                raise ValueError("git_common_dir must be absolute")
        except (KeyError, TypeError, ValueError) as error:
            raise SedimentError(f"invalid auto-sediment source binding: {error}") from error
    if selected is None:
        if not (RUNTIME_ROOT / ".git").exists():
            raise SedimentError(
                "source binding required: installed runtime is not an authoring repository; "
                "set --source-root or SULDE_KB_HOME/auto-sediment-source.json"
            )
        selected = RUNTIME_ROOT
    if not selected.is_absolute():
        raise SedimentError("source_root must be absolute")
    root = selected.resolve(strict=True)
    git_path_overrides = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE")
    if any(os.environ.get(key) for key in git_path_overrides):
        raise SedimentError("source binding rejects ambient Git path overrides")
    top = run_command(["git", "rev-parse", "--show-toplevel"], cwd=root)
    if top.returncode != 0 or Path(top.stdout.strip()).resolve() != root:
        raise SedimentError("source_root must be the exact root of a non-bare Git checkout")
    common = run_command(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=root
    )
    head = run_command(["git", "rev-parse", "--verify", "HEAD^{commit}"], cwd=root)
    if common.returncode != 0 or head.returncode != 0:
        raise SedimentError("source binding requires a Git common directory and committed HEAD")
    common_dir = Path(common.stdout.strip()).resolve(strict=True)
    if expected_common is not None and common_dir != expected_common.resolve(strict=True):
        raise SedimentError("source binding git_common_dir mismatch")
    knowledge = root / "knowledge"
    if not knowledge.is_dir() or knowledge.is_symlink():
        raise SedimentError("source binding requires a local knowledge directory")
    if any(path.is_symlink() for path in knowledge.rglob("*")):
        raise SedimentError("source binding rejects symlinks inside knowledge")
    if os.environ.get(ISOLATED_RUN_ENV) == "1" and (
        root.parent != common_dir.parent / ".worktrees"
        or not root.name.startswith("auto-sediment-runtime-")
        or not (root / ".git").is_file()
    ):
        raise SedimentError("isolated execution requires an auto-sediment worktree")
    return SourceBinding(root, common_dir, head.stdout.strip())


def require_source_not_relocating(home: Path, binding: SourceBinding) -> None:
    if not binding.root.is_dir() or not binding.common_dir.is_dir():
        raise SedimentError("source binding changed before execution; resolve again on the next run")


def run_in_isolated_worktree(home: Path, binding: SourceBinding) -> int:
    """Run Git-writing modes away from the caller's possibly dirty worktree."""
    launch_lock = acquire_lock(home / "auto-sediment-launch.lock")
    worktree: Path | None = None
    try:
        require_source_not_relocating(home, binding)
        runtime_root = binding.common_dir.parent / ".worktrees"
        runtime_root.mkdir(parents=True, exist_ok=True)
        worktree = runtime_root / (
            f"auto-sediment-runtime-{os.getpid()}-{time.time_ns()}"
        )
        added = run_command(
            ["git", "worktree", "add", "--detach", str(worktree), binding.head]
        )
        if added.returncode != 0:
            detail = added.stderr.strip() or added.stdout.strip()
            raise SedimentError(f"cannot create isolated worktree: {detail[:500]}")
        environment = os.environ.copy()
        environment[ISOLATED_RUN_ENV] = "1"
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        try:
            completed = subprocess.run(
                [
                    sys.executable, str(Path(__file__).resolve()), *sys.argv[1:],
                    "--source-root", str(worktree),
                ],
                cwd=worktree,
                env=environment,
                check=False,
            )
        except OSError as error:
            raise SedimentError(f"cannot start isolated auto-sediment: {error}") from error
        return completed.returncode
    finally:
        cleanup_error: str | None = None
        if worktree is not None and worktree.exists():
            removed = run_command(
                ["git", "worktree", "remove", "--force", str(worktree)]
            )
            if removed.returncode != 0:
                cleanup_error = removed.stderr.strip() or removed.stdout.strip()
        try:
            unlock(launch_lock)
            launch_lock.close()
        except OSError:
            pass
        if cleanup_error:
            raise SedimentError(
                f"cannot remove isolated worktree: {cleanup_error[:500]}"
            )


def extract_skill_truth() -> str:
    try:
        text = SKILL_PATH.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise SedimentError(f"cannot read sediment skill: {error}") from error
    start = text.find("## 1. 收集素材")
    end = text.find("## 4. 收尾", start)
    if start < 0 or end < 0:
        raise SedimentError("sediment skill is missing §1 or §4")
    templates_root = RUNTIME_ROOT / "templates" / "knowledge"
    template_paths = [templates_root / "schema.json"] + sorted(
        path for path in templates_root.glob("*.md") if path.name != "problem-card.md"
    )
    blocks = [text[start:end].rstrip()]
    for path in template_paths:
        try:
            blocks.append(
                f"--- BEGIN {path.relative_to(RUNTIME_ROOT)} ---\n"
                f"{path.read_text(encoding='utf-8').rstrip()}\n"
                f"--- END {path.relative_to(RUNTIME_ROOT)} ---"
            )
        except (OSError, UnicodeError) as error:
            raise SedimentError(f"cannot read sedimentation template {path}: {error}") from error
    return "\n\n".join(blocks)


def root_cause_query(lesson: str, context: str = "") -> str:
    match = re.search(
        r"\*\*根因与证据缺口\*\*\s*[：:]\s*(.+)", context
    )
    if match and match.group(1).strip():
        return match.group(1).strip()
    for marker in ("根因：", "根因:", "因为", "原因：", "原因:"):
        if marker in lesson:
            value = lesson.split(marker, 1)[1].strip()
            if value:
                return value
    return lesson


def parse_search_output(raw: str) -> list[dict[str, Any]]:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as error:
        raise SedimentError(f"invalid kb-index search JSON: {error}") from error
    if not isinstance(payload, list):
        raise SedimentError("kb-index search JSON must be an array")
    return [item for item in payload if isinstance(item, dict)]


def kb_search(kb_index: KbIndexCli, query: str) -> list[dict[str, Any]]:
    arguments = kb_index.command("search", query, "-k", "5", "--json")
    completed = run_command(arguments)
    if completed.returncode != 0:
        if kb_cli.independent_index_state(kb_index.home / "kb.db") is not None:
            raise SedimentError("authoritative knowledge search unavailable; no implicit rebuild")
        built = run_command(kb_index.command("build"))
        if built.returncode != 0:
            detail = built.stderr.strip() or completed.stderr.strip()
            raise SedimentError(f"kb-index search/build failed: {detail[:1000]}")
        completed = run_command(arguments)
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip()
        raise SedimentError(f"kb-index search exited {completed.returncode}: {detail[:1000]}")
    return parse_search_output(completed.stdout)


def safe_source_path(raw: Any) -> Path:
    if not isinstance(raw, str) or not raw.strip():
        raise SedimentError("kb-index hit has no source_path")
    candidate = Path(raw)
    path = candidate if candidate.is_absolute() else REPO_ROOT / candidate
    try:
        resolved = path.resolve(strict=True)
        resolved.relative_to((REPO_ROOT / "knowledge").resolve())
    except (OSError, ValueError) as error:
        raise SedimentError(f"unsafe or missing search source_path: {raw}") from error
    return resolved


def database_fulltext(kb_index: KbIndexCli, doc_id: str) -> str | None:
    state = kb_cli.independent_index_state(kb_index.home / "kb.db")
    if state is None:
        return None
    if state.get("authority") != "knowledge_database":
        raise SedimentError("authoritative knowledge database is unreadable")
    result = run_command(kb_index.command("get", doc_id, "--json"))
    if result.returncode:
        raise SedimentError("cannot read authoritative knowledge original")
    try:
        payload = json.loads(result.stdout)
        if (payload["doc_id"] != doc_id or payload["authority"] != "knowledge_database"
                or not isinstance(payload["content"], str)):
            raise ValueError("original identity differs")
        return payload["content"]
    except (ValueError, KeyError, TypeError) as error:
        raise SedimentError("invalid knowledge original response") from error


@lru_cache(maxsize=1)
def knowledge_store():
    # Keep sibling imports inside this immutable runtime generation. A bare
    # document_store may already belong to another runtime in this process.
    name = "_sulde_knowledge_" + hashlib.sha256(str(KB_INDEX_ROOT).encode("utf-8")).hexdigest()
    created = name not in sys.modules
    if created:
        spec = ModuleSpec(name, loader=None, is_package=True)
        spec.submodule_search_locations = [str(KB_INDEX_ROOT), str(KB_INDEX_ROOT.parents[1] / "scripts/kb")]
        sys.modules[name] = module_from_spec(spec)
    try:
        return import_module(".document_store", name)
    except BaseException:
        if created:
            for key in list(sys.modules):
                if key == name or key.startswith(name + "."):
                    del sys.modules[key]
        raise


def knowledge_snapshot(home: Path):
    try:
        return knowledge_store().read_snapshot(home / "kb.db")
    except (ValueError, OSError, sqlite3.Error) as error:
        raise SedimentError(f"authoritative knowledge snapshot unavailable: {error}") from error


def platform_directories() -> dict[str, str]:
    return knowledge_store().metadata_contract()["PLATFORM_DIRS"]


def document_identity(item) -> dict[str, Any] | None:
    if item is None:
        return None
    return {"source_path": item.document.path.as_posix(),
            "sha256": item.document.sha256, "revision": item.revision}


def bind_knowledge(snapshot, doc_ids: set[str]) -> dict[str, Any]:
    version, originals = snapshot
    return {"authority": "knowledge_database", "revision": version,
            "documents": {key: document_identity(originals.get(key)) for key in sorted(doc_ids)}}


def check_knowledge(candidate: Candidate, originals, decision: dict[str, Any]) -> None:
    bound = candidate.knowledge_base
    if (not isinstance(bound, dict) or bound.get("authority") != "knowledge_database"
            or set(bound) != {"authority", "revision", "documents"}
            or type(bound.get("revision")) is not int or bound["revision"] < 0
            or not isinstance(bound.get("documents"), dict)):
        raise SedimentError("decision has no verified database basis; retain it for review")
    required = set()
    if decision["action"] in {"merge", "skip"}:
        required.add(str(decision["target_doc_id"]))
    if decision["action"] in {"merge", "new"}:
        required.update(related_ids(decision["markdown"]))
    if not required <= set(bound["documents"]):
        raise SedimentError("decision database basis is incomplete; retain it for review")
    for key, expected in bound["documents"].items():
        if (not isinstance(key, str)
                or (expected is not None and (not isinstance(expected, dict)
                    or type(expected.get("revision")) is not int))
                or expected != document_identity(originals.get(key))):
            raise SedimentError(f"knowledge source changed since decide: {key}")


def render_hits(groups: list[tuple[str, list[dict[str, Any]]]], kb_index: KbIndexCli,
                *, originals=None, read_ids: set[str] | None = None) -> str:
    blocks: list[str] = []
    seen: set[str] = set()
    for label, hits in groups:
        blocks.append(f"### {label}检索 JSON\n{json.dumps(hits, ensure_ascii=False, indent=2)}")
        for hit in hits:
            identity = str(hit.get("doc_id") or "")
            if identity in seen:
                continue
            seen.add(identity)
            if originals is not None:
                item = originals.get(identity)
                if item is None:
                    raise SedimentError(f"search target missing from authoritative snapshot: {identity}")
                full_text = item.content
                if read_ids is not None:
                    read_ids.add(identity)
            else:
                full_text = database_fulltext(kb_index, identity)
            if full_text is None:
                source = safe_source_path(hit.get("source_path"))
                try:
                    full_text = source.read_text(encoding="utf-8")
                except (OSError, UnicodeError) as error:
                    raise SedimentError(f"cannot read search hit {source}: {error}") from error
            blocks.append(
                f"### 命中全文 {identity}\n{full_text.rstrip()}"
            )
    return "\n\n".join(blocks)


def decision_prompt(candidate: Candidate, skill_truth: str, hits: str) -> str:
    return f"""你是 /sediment 的 headless 执行器。只输出裸 JSON，契约严格为：
{{"action":"new|merge|skip|unsure","container":"...","target_doc_id":null,"doc_id":null,"slug":"kebab-english-slug(new anti-patterns 必填)","markdown":"...","reason":"..."}}
doc_id 规则：new anti-patterns 置 null（自动取号）；platform-kb 使用 platform-kb/<platform>/<slug>；tech-docs/work-model/case-studies 必须提供与容器匹配的 doc_id。
platform-kb 的目录仅允许：{', '.join(sorted(platform_directories()))}。cross/none 是元数据值，不是目录；使用与内容相符的既有目录/容器，无法可靠归类时 action=unsure，不虚构目录。
不得输出额外字段或解释。markdown 必须是完整、自包含、已脱敏的 Markdown 文档；new 时必须包含完整 frontmatter 与正文。无法可靠判断时 action=unsure。
frontmatter 使用平面字段；related 使用字符串 ID 的行内列表，不使用嵌套对象、标签或别名。

候选原文：
{candidate.lesson}

Layer1 问题卡（为空表示旧候选；缺失信息不得编造，可 action=unsure）：
{candidate.context or '(legacy candidate: no structured problem card)'}

以下是 skills/sediment/SKILL.md 的原文真源，必须直接遵守：
--- BEGIN SKILL 原文 ---
{skill_truth}
--- END SKILL 原文 ---

两路判重命中（每个 source_path 的全文已附）：
{hits}
"""


def merge_prompt(
    candidate: Candidate,
    decision: dict[str, Any],
    target_text: str,
    skill_truth: str,
) -> str:
    return f"""你是 /sediment 的 headless 合并成文器。只输出裸 JSON，字段严格为：
{{"action":"merge","container":"...","target_doc_id":"...","doc_id":null,"markdown":"完整合并稿","reason":"..."}}
保留目标 doc_id、文件名和既有结构；markdown 必须包含完整 frontmatter 和全文，只加入候选带来的通用化增量。
frontmatter 使用平面字段；related 使用字符串 ID 的行内列表，不使用嵌套对象、标签或别名。

候选原文：
{candidate.lesson}

Layer1 问题卡：
{candidate.context or '(legacy candidate: no structured problem card)'}

首次判定：
{json.dumps(decision, ensure_ascii=False)}

以下是 skills/sediment/SKILL.md 的原文真源，必须直接遵守：
--- BEGIN SKILL 原文 ---
{skill_truth}
--- END SKILL 原文 ---

目标全文：
--- BEGIN TARGET ---
{target_text.rstrip()}
--- END TARGET ---
"""


def unsure_decision(reason: str) -> dict[str, Any]:
    return {
        "action": "unsure",
        "container": "",
        "target_doc_id": None,
        "doc_id": None,
        "slug": None,
        "markdown": "",
        "reason": reason,
    }


def decide_candidate(
    candidate: Candidate,
    *,
    llm_cmd: str,
    kb_index: KbIndexCli,
    skill_truth: str,
    timeout: float,
    documents: dict[str, Path],
    originals=None,
    read_ids: set[str] | None = None,
    qualification_roots=None,
) -> dict[str, Any]:
    symptom_hits = kb_search(kb_index, candidate.lesson)
    cause_hits = kb_search(kb_index, root_cause_query(candidate.lesson, candidate.context))
    hits = render_hits([("症状", symptom_hits), ("根因", cause_hits)], kb_index,
                       originals=originals, read_ids=read_ids)
    prompt = decision_prompt(candidate, skill_truth, hits)
    review_prompt = (qualification_prompt(candidate, qualification_roots)
                     if qualification_roots is not None else "")
    prompt += review_prompt
    if qualification_roots is not None:
        prompt += "\n本次只启动一次提供方。merge也须在当前JSON给出完整合并稿，已有命中全文可用；不安排第二次成文调用。"
    deadline = time.monotonic() + timeout
    try:
        decision = call_llm(
            llm_cmd,
            prompt,
            deadline=deadline,
            attempts=1 if qualification_roots is not None else 2,
        )
        if qualification_roots is not None and decision["action"] in {"new", "merge"} and "review" not in decision:
            decision["processing"] = {"status": "processing_failed", "kind": "invalid_output", "retryable": True}
            decision["reason"] = "本次提供方未返回已约定的来源审阅；保留候选供有界格式修复"
            return decision
        if decision["action"] == "merge":
            target_id = str(decision["target_doc_id"])
            target = documents.get(target_id)
            if target is None:
                raise SedimentError(f"merge target does not exist: {target_id}")
            if qualification_roots is not None:
                if not decision["markdown"].strip():
                    raise SedimentError("single-call merge requires complete markdown")
                return decision
            original = (originals[target_id].content if originals is not None
                        else database_fulltext(kb_index, target_id))
            if original is None:
                original = target.read_text(encoding="utf-8")
            merged = call_llm(
                llm_cmd,
                merge_prompt(candidate, decision, original, skill_truth) + review_prompt,
                deadline=deadline,
            )
            if merged["action"] != "merge" or merged["target_doc_id"] != target_id:
                raise SedimentError("merge drafting call changed action or target_doc_id")
            if not merged["markdown"].strip():
                raise SedimentError("merge drafting call returned empty markdown")
            decision = merged
        if (
            decision["action"] == "new"
            and decision.get("container") != "anti-patterns"
            and not str(decision.get("doc_id") or "").strip()
        ):
            return unsure_decision("new 非反模式缺 doc_id,降级存疑")
        if decision["action"] == "new" and decision["container"] == "platform-kb":
            try:
                new_path_and_id(decision, None)
            except SedimentError as error:
                digest = hashlib.sha256(decision["markdown"].encode("utf-8")).hexdigest()
                return unsure_decision(f"路径校验失败 draft_sha256={digest}: {error}")
        return decision
    except CandidateTimeout as error:
        result = unsure_decision(f"判定超时降级: {str(error)[:200]}")
        if qualification_roots is not None:
            result["processing"] = {"status": "processing_failed", "kind": "provider_timeout", "retryable": True}
        return result
    except ProviderFailure as error:
        result = unsure_decision("知识提供方暂不可用；候选保留，可恢复处理" if qualification_roots is not None
                                 else f"判定失败降级: {str(error)[:200]}")
        if qualification_roots is not None:
            result["processing"] = {"status": "processing_failed", "kind": error.kind,
                                    "retryable": error.kind != "host_denied"}
        return result
    except (SedimentError, OSError, UnicodeError) as error:
        # 单条判定失败降级存疑,不拦整批(希波克拉底:不确定就不动)
        result = unsure_decision(f"判定失败降级: {str(error)[:200]}")
        if qualification_roots is not None:
            # Error output may contain prompts, local paths or credentials.
            # Keep only a typed recoverable processing fact in publish mode.
            result["reason"] = "知识处理失败；候选保留，可在有界预算内重新处理"
            result["processing"] = {"status": "processing_failed", "kind": "invalid_output", "retryable": True}
        return result


def git_clean() -> None:
    completed = run_command(["git", "status", "--porcelain=v1"])
    if completed.returncode != 0:
        raise SedimentError("cannot inspect git worktree")
    if completed.stdout:
        raise SedimentError("git worktree must be clean before auto-sediment")


def create_branch(branch: str) -> str:
    exists = run_command(
        ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"]
    )
    if exists.returncode == 0:
        raise SedimentError(f"run already applied; branch exists: {branch}")
    completed = run_command(["git", "switch", "-c", branch])
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip()
        raise SedimentError(f"cannot create branch {branch}: {detail[:500]}")
    return branch


def restore_checkout(original_branch: str, original_head: str) -> None:
    arguments = (
        ["git", "checkout", original_branch]
        if original_branch
        else ["git", "checkout", "--detach", original_head]
    )
    completed = run_command(arguments)
    if completed.returncode == 0:
        return
    detail = completed.stderr.strip() or completed.stdout.strip()
    fallback = run_command(["git", "checkout", "--detach", original_head])
    if fallback.returncode != 0:
        fallback_detail = fallback.stderr.strip() or fallback.stdout.strip()
        raise SedimentError(
            f"cannot restore original checkout: {detail[:500]}; "
            f"detached fallback failed: {fallback_detail[:500]}"
        )
    raise SedimentError(
        f"cannot restore original branch {original_branch}: {detail[:500]}; "
        "restored original HEAD in detached mode"
    )


def tracked_doc_map() -> dict[str, Path]:
    completed = run_command(["git", "ls-files", "-z", "--", "knowledge"])
    if completed.returncode != 0:
        raise SedimentError("cannot enumerate knowledge documents")
    result: dict[str, Path] = {}
    container_dirs = {"anti-patterns", "platform-kb", "tech-docs", "work-model"}
    for raw in completed.stdout.encode("utf-8").split(b"\0"):
        if not raw:
            continue
        relative = Path(raw.decode("utf-8"))
        if (
            relative.suffix != ".md"
            or len(relative.parts) < 3
            or relative.parts[0] != "knowledge"
            or relative.parts[1] not in container_dirs
        ):
            continue
        text = (REPO_ROOT / relative).read_text(encoding="utf-8")
        fields, _ = split_frontmatter(text)
        doc_id = fields.get("doc_id", "").strip("'\"")
        if doc_id:
            result[doc_id] = REPO_ROOT / relative
    return result


def frontmatter_lines(markdown: str) -> tuple[list[str], int]:
    """Adapt only literal related-ID sequences to the existing flat contract.

    No general YAML evaluation: anchors, tags, nested values and ambiguous IDs
    remain errors. The source draft is never rewritten by this adapter.
    """
    lines = markdown.replace("\r\n", "\n").splitlines()
    if not lines or lines[0].strip() != "---":
        raise SedimentError("generated markdown has no frontmatter")
    try:
        end = next(index for index, line in enumerate(lines[1:], 1) if line.strip() == "---")
    except StopIteration as error:
        raise SedimentError("generated markdown frontmatter is not closed") from error
    index = 1
    while index < end:
        match = FRONTMATTER_KEY_RE.match(lines[index])
        if match and match.group(1) == "related" and not (match.group(2) or "").strip():
            cursor = index + 1
            items: list[str] = []
            comments: list[str] = []
            indentation: int | None = None
            while cursor < end:
                line = lines[cursor]
                if not line.strip() or line.lstrip().startswith("#"):
                    comments.append(line)
                    cursor += 1
                    continue
                item = re.fullmatch(r"( *)- (.+)", line)
                if item is None:
                    break
                width = len(item.group(1))
                if indentation is not None and width != indentation:
                    raise SedimentError(f"related list indentation differs at line {cursor + 1}")
                indentation = width
                value = scalar_value(item.group(2))
                if (not re.fullmatch(r"[\w.-]+(?:/[\w.-]+)*", value)
                        or any(part in {".", ".."} for part in value.split("/"))):
                    raise SedimentError(f"related list requires literal document IDs at line {cursor + 1}")
                items.append(value)
                cursor += 1
            if items:
                replacement = ["related: " + json.dumps(items, ensure_ascii=False), *comments]
                end -= cursor - index - len(replacement)
                lines[index:cursor] = replacement
        index += 1
    return lines, end


def split_frontmatter(markdown: str) -> tuple[dict[str, str], str]:
    lines, end = frontmatter_lines(markdown)
    fields: dict[str, str] = {}
    for line in lines[1:end]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = FRONTMATTER_KEY_RE.match(line)
        if not match:
            raise SedimentError("generated frontmatter must use flat fields")
        key, value = match.groups()
        if key in fields:
            raise SedimentError(f"generated frontmatter duplicates {key}")
        fields[key] = (value or "").strip()
    body = "\n".join(lines[end + 1 :]).strip()
    if not body:
        raise SedimentError("generated markdown body is empty")
    return fields, body


def scalar_value(raw: str) -> str:
    value = raw.strip()
    if value.startswith('"'):
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError as error:
            raise SedimentError("invalid quoted frontmatter scalar") from error
        return str(decoded)
    if len(value) >= 2 and value.startswith("'") and value.endswith("'"):
        return value[1:-1].replace("''", "'")
    return value


def render_document(
    markdown: str,
    *,
    doc_id: str,
    container: str,
    expected_platform: str | None = None,
    base_markdown: str | None = None,
    strict_identity: bool = False,
    stamp_auto: bool = True,
) -> str:
    fields, body = split_frontmatter(markdown)
    base_fields: dict[str, str] = {}
    if base_markdown is not None:
        base_fields, _ = split_frontmatter(base_markdown)
    combined = {**base_fields, **fields}
    if strict_identity:
        generated_id = scalar_value(fields.get("doc_id", ""))
        generated_container = scalar_value(fields.get("container", ""))
        if generated_id and generated_id != doc_id:
            raise SedimentError("merge draft changed doc_id")
        if generated_container and generated_container != container:
            raise SedimentError("merge draft changed container")
    summary = scalar_value(combined.get("summary", ""))
    platform = expected_platform or scalar_value(combined.get("platform", ""))
    if not summary:
        raise SedimentError("generated markdown is missing summary")
    if platform not in PLATFORMS:
        raise SedimentError(f"generated markdown has invalid platform: {platform}")
    lines = [
        "---",
        f"doc_id: {json.dumps(doc_id, ensure_ascii=False)}",
        f"container: {container}",
        f"platform: {platform}",
        f"summary: {json.dumps(summary, ensure_ascii=False)}",
    ]
    for key, raw_value in combined.items():
        if key in {"doc_id", "container", "platform", "summary", "sedimented_by"}:
            continue
        if key == "related" and not (
            raw_value.startswith("[") and raw_value.endswith("]")
        ):
            raise SedimentError("generated related must be an inline list")
        lines.append(f"{key}: {raw_value}")
    if stamp_auto:
        lines.append("sedimented_by: auto")
    elif "sedimented_by" in base_fields:
        lines.append(f"sedimented_by: {base_fields['sedimented_by']}")
    lines.extend(["---", "", body, ""])
    rendered = "\n".join(lines)
    semantic_errors = validate_document(rendered, root=RUNTIME_ROOT, require_v2=True)
    if semantic_errors:
        raise SedimentError(
            "generated markdown violates sedimentation-v2: " + "; ".join(semantic_errors)
        )
    return rendered


def next_anti_number(documents: dict[str, Path]) -> int:
    try:
        lines = (REPO_ROOT / "knowledge" / "INDEX.md").read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as error:
        raise SedimentError(f"cannot read knowledge/INDEX.md: {error}") from error
    in_section = False
    numbers: list[int] = []
    for line in lines:
        if line.startswith("## "):
            if in_section:
                break
            in_section = line.strip() == "## anti-patterns"
            continue
        if in_section:
            match = ANTI_INDEX_RE.match(line)
            if match:
                numbers.append(int(match.group(1)))
    if not numbers:
        raise SedimentError("anti-patterns section has no numbered entry")
    number = numbers[-1] + 1
    anti_root = REPO_ROOT / "knowledge" / "anti-patterns"
    while f"ap-{number:04d}" in documents or any(anti_root.glob(f"{number:04d}-*.md")):
        number += 1
    return number


def safe_doc_parts(doc_id: str) -> PurePosixPath:
    path = PurePosixPath(doc_id)
    if path.is_absolute() or not path.parts or any(part in {"", ".", ".."} for part in path.parts):
        raise SedimentError(f"unsafe doc_id: {doc_id}")
    if any(not re.fullmatch(r"[\w.-]+", part) for part in path.parts):
        raise SedimentError(f"doc_id has unsafe characters: {doc_id}")
    return path


def new_path_and_id(result: dict[str, Any], anti_number: int | None) -> tuple[Path, str]:
    container = result["container"]
    proposed = str(result.get("doc_id") or "").strip()
    if container == "anti-patterns":
        if anti_number is None:
            raise SedimentError("anti-pattern number was not allocated")
        import re as _re
        slug = _re.sub(r"[^a-z0-9-]", "", str(result.get("slug") or "").lower().replace("_", "-"))[:60] or "auto-sediment"
        return (
            REPO_ROOT / "knowledge" / "anti-patterns" / f"{anti_number:04d}-{slug}.md",
            f"ap-{anti_number:04d}",
        )
    if not proposed:
        raise SedimentError(f"new {container} result requires doc_id")
    parts = safe_doc_parts(proposed)
    if container == "platform-kb":
        if len(parts.parts) < 3 or parts.parts[0] != "platform-kb":
            raise SedimentError("platform-kb doc_id must be platform-kb/<platform>/<slug>")
        if parts.parts[1] not in platform_directories():
            raise SedimentError(f"unsupported platform directory: {parts.parts[1]}")
        return REPO_ROOT / "knowledge" / Path(*parts.parts).with_suffix(".md"), proposed
    if container == "tech-docs":
        if parts.parts[0] != "tech-docs":
            raise SedimentError("tech-docs doc_id must start with tech-docs/")
        return REPO_ROOT / "knowledge" / Path(*parts.parts).with_suffix(".md"), proposed
    if container == "work-model":
        if parts.parts[0] != "work-model":
            raise SedimentError("work-model doc_id must start with work-model/")
        return REPO_ROOT / "knowledge" / Path(*parts.parts).with_suffix(".md"), proposed
    if container == "case-studies":
        if len(parts.parts) < 3 or parts.parts[:2] != ("tech-docs", "案例研究"):
            raise SedimentError("case-studies doc_id must be tech-docs/案例研究/<domain>/<slug>")
        return REPO_ROOT / "knowledge" / Path(*parts.parts).with_suffix(".md"), proposed
    raise SedimentError(f"unsupported new container: {container}")


def write_new(result: dict[str, Any], anti_number: int | None) -> tuple[Path, str]:
    path, doc_id = new_path_and_id(result, anti_number)
    if path.exists():
        raise SedimentError(f"new document path already exists: {path.relative_to(REPO_ROOT)}")
    expected_platform = None
    if result["container"] == "platform-kb":
        platform_dir = path.relative_to(REPO_ROOT / "knowledge" / "platform-kb").parts[0]
        expected_platform = platform_directories()[platform_dir]
    rendered = render_document(
        result["markdown"],
        doc_id=doc_id,
        container=result["container"],
        expected_platform=expected_platform,
    )
    if anti_number is not None:
        # 同 run 一次取号逐条递增,LLM 正文里的编号可能是陈旧号——机械强制对齐
        import re as _re
        rendered = _re.sub(r"^# \d{4} ", f"# {anti_number:04d} ", rendered, count=1, flags=_re.M)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(rendered, encoding="utf-8")
    return path, doc_id


def related_ids(markdown: str) -> list[str]:
    fields, _ = split_frontmatter(markdown)
    raw = fields.get("related")
    if raw is None:
        return []
    if not (raw.startswith("[") and raw.endswith("]")):
        raise SedimentError("related must be an inline list")
    return [item.strip().strip("'\"") for item in raw[1:-1].split(",") if item.strip()]


def add_reverse_link(path: Path, new_doc_id: str) -> bool:
    with path.open(encoding="utf-8", newline="") as handle:
        original = handle.read()
    rendered = reverse_link_text(original, new_doc_id)
    if rendered == original:
        return False
    with path.open("w", encoding="utf-8", newline="") as handle:
        handle.write(rendered)
    return True


def reverse_link_text(original: str, new_doc_id: str) -> str:
    fields, _ = split_frontmatter(original)
    existing = related_ids(original)
    if new_doc_id in existing:
        return original
    existing.append(new_doc_id)
    rendered_related = "[" + ", ".join(existing) + "]"
    lines = original.splitlines(keepends=True)
    # The parser normalizes block lists, so its closing-line index belongs to
    # different text. Edit the already validated original span instead.
    end = next(index for index, line in enumerate(lines[1:], 1) if line.strip() == "---")
    newline = "\r\n" if lines[0].endswith("\r\n") else "\n"
    if "related" in fields:
        for index in range(1, end):
            match = FRONTMATTER_KEY_RE.match(lines[index])
            if match and match.group(1) == "related":
                ending = lines[index][len(lines[index].rstrip("\r\n")):]
                cursor, comments = index + 1, []
                if not (match.group(2) or "").strip():
                    while cursor < end:
                        line = lines[cursor]
                        if not line.strip() or line.lstrip().startswith("#"):
                            comments.append(line)
                        elif re.fullmatch(r" *- .+", line.rstrip("\r\n")) is None:
                            break
                        cursor += 1
                lines[index:cursor] = [f"related: {rendered_related}" + ending, *comments]
                break
    else:
        lines.insert(end, f"related: {rendered_related}" + newline)
    return "".join(lines)


def apply_merge(
    candidate: Candidate,
    decision: dict[str, Any],
    documents: dict[str, Path],
) -> tuple[Path, str, str]:
    target_id = str(decision["target_doc_id"])
    target = documents.get(target_id)
    if target is None:
        raise SedimentError(f"merge target does not exist: {target_id}")
    original = target.read_text(encoding="utf-8")
    existing_fields, _ = split_frontmatter(original)
    container = scalar_value(existing_fields.get("container", ""))
    platform = scalar_value(existing_fields.get("platform", ""))
    rendered = render_document(
        decision["markdown"],
        doc_id=target_id,
        container=container,
        expected_platform=platform,
        stamp_auto=False,
        base_markdown=original,
        strict_identity=True,
    )
    target.write_text(rendered, encoding="utf-8")
    return target, target_id, str(decision["reason"])


def git_changed_knowledge() -> list[Path]:
    completed = run_command(
        ["git", "-c", "core.quotePath=false", "diff", "--cached", "--name-only", "--diff-filter=AM", "--", "knowledge"]
    )
    if completed.returncode != 0:
        raise SedimentError("cannot enumerate changed knowledge files")
    return [REPO_ROOT / line for line in completed.stdout.splitlines() if line]


def validation_command(script: str, *arguments: str) -> list[str]:
    """Execute this runtime's validator against the bound authoring data."""
    return [
        sys.executable, str(RUNTIME_ROOT / "scripts" / "kb" / script),
        "--repo-root", str(REPO_ROOT), *arguments,
    ]


def validate_and_commit(dispositions: list[Disposition], kb_index: KbIndexCli) -> str:
    document_paths = sorted(
        {path for item in dispositions for path in item.changed_paths},
        key=lambda path: str(path),
    )
    if document_paths:
        require_success(
            ["git", "add", "--", *[str(path.relative_to(REPO_ROOT)) for path in document_paths]],
            "git add generated documents",
        )
    require_success(validation_command("lint-frontmatter.py"), "lint-frontmatter")
    require_success(
        validation_command("lint-sedimentation.py"),
        "lint-sedimentation",
    )
    require_success(validation_command("build-index-md.py"), "build-index-md")
    require_success(
        validation_command("build-corpus-manifest.py"),
        "build-corpus-manifest",
    )
    index_path = REPO_ROOT / "knowledge" / "INDEX.md"
    manifest_path = REPO_ROOT / "knowledge" / "MANIFEST.json"
    require_success(
        [
            "git",
            "add",
            "--",
            str(index_path.relative_to(REPO_ROOT)),
            str(manifest_path.relative_to(REPO_ROOT)),
        ],
        "git add generated catalogs",
    )
    changed = git_changed_knowledge()
    deny = run_command(
        validation_command("kb-deny-lint.py", *[str(path) for path in changed])
    )
    if deny.stdout.strip():
        print(deny.stdout.strip())
    if deny.returncode == 1:
        raise DenyInterception("deny lint rejected generated knowledge")
    if deny.returncode != 0:
        detail = deny.stderr.strip() or deny.stdout.strip()
        raise SedimentError(f"deny lint exited {deny.returncode}: {detail[:1000]}")
    # A review branch is not formal DB authority. Validate without publishing it.
    require_success(kb_index.command("build", "--dry-run"), "kb-index build")

    lines = ["chore(kb): auto-sediment candidates", ""]
    for item in dispositions:
        label = "MERGE" if item.action == "merge" else item.action.upper()
        target = item.doc_id or "manual"
        lines.append(f"{label}: {item.candidate.lesson} -> {target}")
    message = "\n".join(lines)
    require_success(["git", "commit", "-m", message], "git commit")
    return message


def marker(item: Disposition) -> str:
    if item.published:
        return f"（✅ 已沉淀 {item.doc_id}）"
    if item.action in {"new", "merge"}:
        return f"（✅ 候选已成文待入库 {item.doc_id}）"
    if item.action == "skip":
        return f"（✅ 判重放弃:已有 {item.doc_id}）"
    return "（❓ 证据不足待裁决）"


def no_change_dispositions(
    decisions: list[tuple[Candidate, dict[str, Any]]]
) -> list[Disposition]:
    documents = tracked_doc_map()
    dispositions: list[Disposition] = []
    for candidate, decision in decisions:
        action = decision["action"]
        if action in {"new", "merge"}:
            raise SedimentError("content-changing decision requires a review branch")
        if action == "skip":
            target_id = str(decision["target_doc_id"])
            if target_id not in documents:
                raise SedimentError(f"skip target does not exist: {target_id}")
            dispositions.append(
                Disposition(candidate, action, target_id, str(decision["reason"]))
            )
        else:
            dispositions.append(
                Disposition(candidate, action, None, str(decision["reason"]))
            )
    return dispositions


@contextmanager
def candidate_update_lock(path: Path):
    lock_path = path.with_name(".distill-candidates.lock")
    with lock_path.open("a+", encoding="utf-8") as stream:
        if lock_path.stat().st_size == 0:
            stream.write("0")
            stream.flush()
        stream.seek(0)
        lock_exclusive_nonblocking(stream)
        try:
            yield
        finally:
            unlock(stream)


def update_candidates(path: Path, lines: list[str], dispositions: list[Disposition]) -> None:
    with candidate_update_lock(path):
        _update_candidates_locked(path, lines, dispositions)


def _update_candidates_locked(path: Path, lines: list[str], dispositions: list[Disposition]) -> None:
    try:
        current = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise SedimentError(f"cannot re-read candidates before atomic update: {error}") from error
    if current != "".join(lines):
        raise SedimentError("candidate file changed during run; refusing to advance markers")
    for item in dispositions:
        original = lines[item.candidate.line_index]
        ending = "\r\n" if original.endswith("\r\n") else "\n" if original.endswith("\n") else ""
        content = original[: -len(ending)] if ending else original
        match = CANDIDATE_RE.match(content)
        if match is None:
            raise SedimentError("candidate file changed during run; refusing to advance markers")
        lines[item.candidate.line_index] = (
            f"{match.group('prefix')}{item.candidate.lesson}{marker(item)}{match.group('trailing')}{ending}"
        )
    try:
        atomic_write(path, "".join(lines))
    except OSError as error:
        raise SedimentError(f"cannot atomically update candidates: {error}") from error


def update_manual_candidates(path: Path, resolutions: list[ManualResolution]) -> None:
    with candidate_update_lock(path):
        _update_manual_candidates_locked(path, resolutions)


def _update_manual_candidates_locked(
    path: Path, resolutions: list[ManualResolution]
) -> None:
    try:
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    except (OSError, UnicodeError) as error:
        raise SedimentError(f"cannot read manual candidates: {error}") from error
    changed = False
    for resolution in resolutions:
        candidate = resolution.candidate
        if candidate.line_index >= len(lines):
            raise SedimentError(
                f"manual candidate line no longer exists: {candidate.line_index}"
            )
        original = lines[candidate.line_index]
        ending = "\r\n" if original.endswith("\r\n") else "\n" if original.endswith("\n") else ""
        content = original[: -len(ending)] if ending else original
        expected_marker = marker(
            Disposition(candidate, resolution.action, resolution.target, resolution.reason)
        )
        pending = MANUAL_CANDIDATE_RE.match(content)
        if pending is not None and pending.group("lesson").strip() == candidate.lesson:
            lines[candidate.line_index] = (
                f"{pending.group('prefix')}{candidate.lesson}{expected_marker}"
                f"{pending.group('trailing')}{ending}"
            )
            changed = True
            continue
        resolved = RESOLVED_CANDIDATE_RE.match(content)
        if (
            resolved is not None
            and resolved.group("lesson").strip() == candidate.lesson
            and resolved.group("marker") == expected_marker
        ):
            continue
        raise SedimentError(
            f"manual candidate changed since review: line {candidate.line_index}"
        )
    if changed:
        try:
            atomic_write(path, "".join(lines))
        except OSError as error:
            raise SedimentError(f"cannot atomically update manual candidates: {error}") from error


def append_log(
    home: Path, run_id: str, branch: str, dispositions: list[Disposition]
) -> None:
    counts = {action: 0 for action in ("new", "merge", "skip", "unsure")}
    for item in dispositions:
        counts[item.action] += 1
    detail = {
        "timestamp": utc_now(),
        "run_id": run_id,
        "phase": "apply",
        "branch": branch,
        "summary": counts,
        "details": [
            {
                "candidate": item.candidate.lesson,
                "action": item.action,
                "doc_id": item.doc_id,
                "reason": item.reason,
            }
            for item in dispositions
        ],
    }
    path = home / "auto-sediment.log"
    try:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(detail, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as error:
        raise SedimentError(f"cannot append auto-sediment log: {error}") from error


def manual_resolution_payload(
    run_id: str,
    approved_by: str,
    resolutions: list[ManualResolution],
) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "approved_by": approved_by,
        "resolutions": [
            {
                "candidate_line_index": item.candidate.line_index,
                "lesson": item.candidate.lesson,
                "action": item.action,
                "target": item.target,
                "reason": item.reason,
            }
            for item in resolutions
        ],
    }


def persist_manual_resolutions(
    home: Path,
    run_id: str,
    approved_by: str,
    resolutions: list[ManualResolution],
) -> Path:
    path = manual_resolutions_path(home, run_id)
    payload = manual_resolution_payload(run_id, approved_by, resolutions)
    rendered = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    try:
        if path.exists():
            existing = json.loads(path.read_text(encoding="utf-8"))
            if existing != payload:
                raise SedimentError(
                    f"manual resolutions already exist with different content: {path}"
                )
            return path
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(path, rendered)
    except SedimentError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise SedimentError(f"cannot persist manual resolutions: {error}") from error
    return path


def manual_resolution_logged(home: Path, run_id: str) -> bool:
    path = home / "auto-sediment.log"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return False
    except (OSError, UnicodeError) as error:
        raise SedimentError(f"cannot read auto-sediment log: {error}") from error
    for line in lines:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if (
            isinstance(record, dict)
            and record.get("run_id") == run_id
            and record.get("phase") == "manual_resolve"
        ):
            return True
    return False


def append_manual_resolution_log(
    home: Path,
    run_id: str,
    approved_by: str,
    resolutions: list[ManualResolution],
) -> None:
    counts = {action: 0 for action in ("new", "merge", "skip")}
    for item in resolutions:
        counts[item.action] += 1
    detail = {
        "timestamp": utc_now(),
        "run_id": run_id,
        "phase": "manual_resolve",
        "branch": "none",
        "approved_by": approved_by,
        "summary": counts,
        "details": [
            {
                "candidate_line_index": item.candidate.line_index,
                "candidate": item.candidate.lesson,
                "action": item.action,
                "target": item.target,
                "reason": item.reason,
            }
            for item in resolutions
        ],
    }
    path = home / "auto-sediment.log"
    try:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(detail, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as error:
        raise SedimentError(f"cannot append manual resolution log: {error}") from error


def print_apply_summary(
    run_id: str, branch: str, dispositions: list[Disposition]
) -> None:
    counts = {action: 0 for action in ("new", "merge", "skip", "unsure")}
    for item in dispositions:
        counts[item.action] += 1
    print(
        "auto-sediment: "
        + f"run_id={run_id} phase=apply applied={len(dispositions)} "
        + " ".join(f"{action}={counts[action]}" for action in counts)
        + f" branch={branch}"
        + f" database_ingested={str(any(item.published for item in dispositions)).lower()}"
    )


def print_decide_summary(
    run_id: str,
    *,
    decided: int,
    skipped: int,
    total: int,
    decision_file: Path,
) -> None:
    print(
        "auto-sediment: "
        f"run_id={run_id} phase=decide decided={decided} "
        f"resume_skipped={skipped} total={total} branch=none "
        f"decisions={decision_file}"
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--decide-only", action="store_true")
    mode.add_argument("--apply", metavar="RUN_ID")
    mode.add_argument("--resume", metavar="RUN_ID")
    mode.add_argument("--resolve-manual", metavar="RUN_ID")
    mode.add_argument("--recover-publication", metavar="OP_KEY",
                      help="read back an unknown publication without repeating any write")
    mode.add_argument("--scheduled", action="store_true",
                      help="use an explicitly enabled, target-bound scheduled publication policy")
    parser.add_argument("--publish", action="store_true",
                        help="qualify and formally publish in the same run; default remains draft review")
    parser.add_argument("--evidence-file", type=Path,
                        help="optional adapter-produced source bundle (default: KB home/sediment-evidence.json)")
    parser.add_argument("--evidence-root", type=Path, action="append", default=[],
                        help="explicit authorized source root; repeat for multiple roots (KB home is always included)")
    parser.add_argument(
        "--source-root", type=Path,
        help="absolute authoring checkout (otherwise use auto-sediment-source.json or this source checkout)",
    )
    parser.add_argument(
        "--resolution-file",
        type=Path,
        help="human-approved JSON array used with --resolve-manual",
    )
    parser.add_argument(
        "--approved-by",
        help="auditable approver identity used with --resolve-manual",
    )
    parser.add_argument("--max-candidates", type=int, default=5)
    parser.add_argument("--per-candidate-timeout", type=float, default=180.0)
    parser.add_argument(
        "--llm-cmd",
        default=DEFAULT_LLM_CMD,
        help="command template; a standalone {prompt} is delivered through stdin",
    )
    parser.add_argument(
        "--kb-index-root",
        type=Path,
        default=KB_INDEX_ROOT,
        help="directory containing kb-index Python entry points",
    )
    parser.add_argument(
        "--kb-index-python",
        type=Path,
        help="Python interpreter for kb-index (defaults to SULDE_KB_HOME/venv)",
    )
    args = parser.parse_args()
    if args.max_candidates <= 0:
        parser.error("--max-candidates must be > 0")
    if args.per_candidate_timeout <= 0:
        parser.error("--per-candidate-timeout must be > 0")
    if args.resolve_manual:
        if args.resolution_file is None:
            parser.error("--resolve-manual requires --resolution-file")
        if not str(args.approved_by or "").strip():
            parser.error("--resolve-manual requires --approved-by")
    elif args.resolution_file is not None or args.approved_by is not None:
        parser.error("--resolution-file/--approved-by require --resolve-manual")
    if args.publish and args.resolve_manual:
        parser.error("--publish cannot use the legacy manual-resolution path")
    if args.publish and args.scheduled:
        parser.error("--scheduled cannot be combined with --publish")
    return args


def run_decide_phase(
    args: argparse.Namespace,
    home: Path,
    candidate_path: Path,
    run_id: str,
    *,
    resume: bool,
) -> tuple[list[tuple[Candidate, dict[str, Any]]], int]:
    path = decisions_path(home, run_id)
    snapshot = getattr(args, "knowledge_snapshot", None)
    originals = snapshot[1] if snapshot is not None else None
    existing = load_decisions(path, recover_truncated_tail=True) if resume else []
    if originals is not None:
        for candidate, decision in existing:
            if decision["action"] != "unsure":
                check_knowledge(candidate, originals, decision)
    publish_mode = getattr(args, "publish", False)
    lines, candidates = load_candidates(candidate_path, sys.maxsize if publish_mode else args.max_candidates)
    queue = None
    roots = None
    if publish_mode:
        from sediment_state import State
        queue = State(home)
        roots = evidence_roots(home, getattr(args, "evidence_root", []))
    if not resume and candidates:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch(exist_ok=False)
        except FileExistsError as error:
            raise SedimentError(f"decisions file already exists: {path}") from error
        except OSError as error:
            raise SedimentError(f"cannot create decisions file: {error}") from error
    validate_decision_candidates(lines, existing)
    decided_indices = {candidate.line_index for candidate, _ in existing}
    pending = [candidate for candidate in candidates if candidate.line_index not in decided_indices]
    decided_now = 0
    if pending:
        skill_truth = extract_skill_truth()
        documents = ({key: item.document.path for key, item in originals.items()}
                     if originals is not None else tracked_doc_map())
        for candidate in pending:
            if decided_now >= args.max_candidates:
                break
            reservation = None
            cached = None
            if publish_mode:
                candidate = attach_evidence(candidate, home=home, lines=lines,
                                            evidence_file=getattr(args, "evidence_file", None),
                                            extra_roots=getattr(args, "evidence_root", []))
                target = queue.store.target
                target_binding = ({key: getattr(target, key) for key in ("backend", "store_id", "routing_epoch")}
                                  if target is not None else None)
                bound = qualification_identity(candidate, roots, target=target_binding)
                due = queue.due(**bound)
                if not due["due"]:
                    cached = due.get("result") if due.get("status") == "qualified" else None
                    if not cached:
                        continue
                    if cached.get("publication"):
                        try:
                            recover_publication(home, candidate_path, cached["publication"]["op_key"])
                        except (OSError, ValueError, KeyError, RuntimeError, sqlite3.Error) as error:
                            print(f"auto-sediment: cached publication deferred ({type(error).__name__}); no replay")
                        continue
                    candidate = replace(candidate, knowledge_base=cached.get("knowledge_base"))
                    try:
                        check_knowledge(candidate, originals, cached["decision"])
                    except SedimentError:
                        from memory_review import digest
                        consumed = (candidate.knowledge_base or {}).get("documents", {})
                        bound["source_digest"] = digest({"source": bound["source_digest"],
                            "knowledge": {key: document_identity(originals.get(key)) for key in consumed}})
                        due = queue.due(**bound)
                        cached = due.get("result") if not due["due"] and due.get("status") == "qualified" else None
                        if not due["due"] and not cached:
                            continue
                if not cached:
                    reservation = queue.reserve_call(**bound, wake_id=str(getattr(args, "qualification_wake_id", run_id)))
                    if not reservation["reserved"]:
                        continue
                candidate = replace(candidate, evidence={**candidate.evidence, "qualification_queue": bound})
            read_ids: set[str] = set()
            decision = cached["decision"] if cached else decide_candidate(
                candidate,
                llm_cmd=args.llm_cmd,
                kb_index=args.kb_index,
                skill_truth=skill_truth,
                timeout=args.per_candidate_timeout,
                documents=documents,
                originals=originals,
                read_ids=read_ids,
                qualification_roots=roots,
            )
            if snapshot is not None and not cached:
                if decision["action"] in {"merge", "skip"}:
                    read_ids.add(str(decision["target_doc_id"]))
                    original = originals.get(str(decision["target_doc_id"]))
                    if original is not None:
                        read_ids.update(original.document.related)
                if decision["action"] in {"new", "merge"}:
                    try:
                        read_ids.update(related_ids(decision["markdown"]))
                    except SedimentError:
                        # Preserve malformed drafts too; apply will report the
                        # validation error without paying to regenerate evidence.
                        pass
                candidate = replace(candidate, knowledge_base=bind_knowledge(snapshot, read_ids))
            if reservation is not None:
                qualified = qualify_decision(candidate, decision, roots)
                if qualified["status"] == "qualified":
                    try:
                        preview_publication_draft(decision, originals)
                    except (SedimentError, ValueError, KeyError, TypeError):
                        decision = {**decision, "processing": {"status": "processing_failed",
                                    "kind": "invalid_output", "retryable": True},
                                    "reason": "正式成文预检未通过；核对目标身份、容器、目录和完整v2稿件后有界重试；未取号或写入"}
                        qualified = qualify_decision(candidate, decision, roots)
                queue.finish(reservation, qualified["status"], result={"decision": decision,
                    "knowledge_base": candidate.knowledge_base, "qualification": qualified},
                    failure_kind=qualified.get("failure_kind"))
            append_decision(path, candidate, decision)
            existing.append((candidate, decision))
            decided_now += 1
            if publish_mode and (decision.get("processing") or {}).get("kind") in {"host_denied", "budget_exhausted"}:
                break
    print_decide_summary(
        run_id,
        decided=decided_now,
        skipped=len(candidates) - len(pending),
        total=len(existing),
        decision_file=path,
    )
    return existing, len(candidates)


def qualification_identity(candidate, roots, *, target=None):
    from memory_review import digest, review_context
    value = candidate_input(candidate)
    dossier = review_context(value, sources=(candidate.evidence or {}).get("sources", []), allowed_roots=roots)
    available = [{key: item[key] for key in ("source_id", "kind", "sha256", "version", "status", "reason") if key in item}
                 for item in dossier["sources"]]
    version = lambda names: digest([hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest() for name in names])
    return {"candidate_digest": digest({"lesson": candidate.lesson, "context_sha256": candidate.context_sha256}),
            "source_digest": digest({"input": value, "availability": available,
                                      "knowledge_target": target,
                                      "adapter_error": (candidate.evidence or {}).get("source_adapter_error")}),
            "rule_version": version(["memory_review.py", "sedimentation_schema.py"]),
            "generator_version": version(["auto-sediment.py", "sediment_sources.py", "sediment_state.py"])}


def draft_location(candidate: Candidate, decision: dict[str, Any]) -> str:
    digest = hashlib.sha256(decision.get("markdown", "").encode("utf-8")).hexdigest()
    return f"candidate_line_index={candidate.line_index} draft_sha256={digest}"


@contextmanager
def draft_context(run_id: str, candidate: Candidate, decision: dict[str, Any]):
    """Locate a failed draft without echoing its private content or changing exit semantics."""
    try:
        yield
    except SedimentError as error:
        raise type(error)(
            f"run_id={run_id} {draft_location(candidate, decision)}: {error}"
        ) from error


def _publish_review_import(destination: Path, rendered: str) -> None:
    """No-clobber review artifact; exact replay must sync before acknowledgment."""
    if os.name == "nt":
        import windows_secure_store as store
        parent = store.Directory(destination.parent)
        raw = rendered.encode("utf-8")
        try:
            try:
                parent.publish(destination.name, raw)
            except FileExistsError:
                def verify_existing():
                    try:
                        return parent.verify_bytes(destination.name, raw)
                    except (OSError, ValueError) as error:
                        raise SedimentError("review artifact already exists with different content or unsafe state") from error
                before = verify_existing()
                # A prior rename could be visible after a failed directory
                # sync. Exact bytes alone do not acknowledge that publication.
                parent.flush()
                if verify_existing() != before:
                    raise SedimentError("review artifact changed during directory sync")
        finally:
            parent.close()
        return
    descriptor, temporary = tempfile.mkstemp(prefix=".import-", dir=destination.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(rendered)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, destination)
        except FileExistsError:
            if destination.read_text(encoding="utf-8") != rendered:
                raise SedimentError("review artifact already exists with different content")
    finally:
        Path(temporary).unlink(missing_ok=True)


def qualify_decision(candidate, decision, allowed_roots):
    from memory_review import qualify_candidate
    if decision["action"] == "skip":
        from memory_review import digest
        result = {"schema": "sulde-memory-review-v1", "status": "low_increment", "project_value": "unknown",
                  "candidate_sha256": digest(candidate_input(candidate)), "evidence_status": "inconclusive",
                  "knowledge_eligibility": "not_eligible", "knowledge_write_performed": False, "business_authority": False}
        return {**result, "qualification_sha256": digest(result)}
    return qualify_candidate(candidate_input(candidate), sources=(candidate.evidence or {}).get("sources", []),
        assessment=decision.get("review"), allowed_roots=allowed_roots,
        markdown=decision["markdown"], processing_error=decision.get("processing"),
        public_metadata={"source_ref": "memory-review:" + hashlib.sha256(candidate.lesson.encode()).hexdigest()})


def preview_publication_draft(decision, originals):
    """Reuse formal render/identity/v2 invariants before caching qualification.

    Previewing a new anti-pattern uses only the snapshot's prospective number;
    it neither reserves a number nor writes a draft, database or source file.
    Shared batch links/CAS remain the formal transaction's responsibility.
    """
    if decision["action"] == "merge":
        target = str(decision["target_doc_id"])
        old = originals.get(target)
        if old is None:
            raise SedimentError("merge target does not exist")
        render_document(decision["markdown"], doc_id=target, container=old.document.container,
                        expected_platform=old.document.platform, stamp_auto=False,
                        base_markdown=old.content, strict_identity=True)
    elif decision["action"] == "new":
        number = (max((int(key[3:]) for key in originals if re.fullmatch(r"ap-\d{4}", key)), default=0) + 1
                  if decision["container"] == "anti-patterns" else None)
        path, identity = new_path_and_id(decision, number)
        if identity in originals:
            raise SedimentError("new identity already exists")
        platform = (platform_directories()[path.relative_to(REPO_ROOT).parts[2]]
                    if decision["container"] == "platform-kb" else None)
        render_document(decision["markdown"], doc_id=identity,
                        container=decision["container"], expected_platform=platform)


def qualify_decisions(home, run_id, decisions, allowed_roots):
    """Keep processing failures and semantic evidence gaps distinct and resumable."""
    from memory_review import qualify_candidate
    eligible, qualifications = [], []
    audit = home / "sediment-runs" / f"qualifications-{run_id}.jsonl"
    audit.parent.mkdir(parents=True, exist_ok=True)
    for candidate, decision in decisions:
        if decision["action"] == "skip":
            eligible.append((candidate, decision))
            continue
        result = qualify_decision(candidate, decision, allowed_roots)
        with audit.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"line_index": candidate.line_index, "qualification": result,
                                     "ts": utc_now()}, ensure_ascii=False, allow_nan=False) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        print(f"auto-sediment: candidate={candidate.line_index} qualification={result['status']}")
        if result["status"] == "qualified" and decision["action"] in {"new", "merge"}:
            eligible.append((candidate, decision))
            qualifications.append(result)
    return eligible, qualifications


def publication_backend(home):
    store = knowledge_store()
    package = store.__package__
    target = import_module(".storage", package).resolve(home)
    pg = import_module(".pg_store", package) if target.backend == "postgres" else None

    def observe(op_key, canonical_payload):
        state = (pg.op_status(target, op_key) if pg is not None
                 else store.op_status(home / "kb.db", op_key))
        if state.get("state") != "committed":
            return {"status": "unknown", "operation_state": state.get("state", "unknown")}
        from memory_review import digest
        if state.get("import_digest") != digest(canonical_payload):
            return {"status": "unknown", "operation_state": "receipt_payload_mismatch"}
        expected = {item.document.doc_id: item for item in (
            store.original(entry["source_path"], entry["content"], "curated", entry["source_ref"])
            for entry in canonical_payload["documents"])}
        receipt = state.get("result") or {}
        rows = receipt.get("documents", receipt.get("imports", []))
        if (not isinstance(rows, list) or len(rows) != len(expected)
                or {row.get("doc_id") for row in rows} != set(expected)):
            return {"status": "unknown", "operation_state": "receipt_documents_mismatch"}
        current = True
        for row in rows:
            item = expected[row["doc_id"]]
            if row.get("sha256") != item.document.sha256 or type(row.get("revision")) is not int:
                return {"status": "unknown", "operation_state": "receipt_revision_mismatch"}
            historical = (pg.read_document(target, row["doc_id"], revision=row["revision"]) if pg is not None
                          else store.read_document(home / "kb.db", row["doc_id"], revision=row["revision"]))
            if historical.get("sha256") != item.document.sha256 or historical.get("content") != item.content:
                return {"status": "unknown", "operation_state": "history_content_mismatch"}
            current = current and historical.get("is_current", True)
        if not current:
            return {"status": "complete", "operation_state": "committed",
                    "scope": "historical_publication", "originals_and_history": "verified",
                    "index": "atomic_commit_receipt_not_current_retrieval_probe",
                    "current_retrieval_claimed": False}
        verified = store.verify_import(home / "kb.db", canonical_payload)
        return {"status": "complete" if verified.get("status") == "complete" else "unknown",
                "operation_state": "committed", "verification": verified}

    return target, pg, observe


def formal_publish(home, run_id, payload, decisions, qualifications, dispositions):
    """Use the existing store/index transaction and independent same-target reads."""
    from memory_review import digest
    from knowledge_publish import publish
    store = knowledge_store()
    package = store.__package__
    target, pg, observe = publication_backend(home)
    source_keys = sorted(digest(candidate_input(candidate)) for candidate, decision in decisions
                         if decision["action"] in {"new", "merge"})
    work_key = "sediment:" + digest(source_keys)
    aggregate = {"status": "qualified", "qualification_sha256": digest(qualifications),
                 "qualifications": qualifications}
    owner = f"auto-sediment:{run_id}:{os.getpid()}"
    reservations = {item.doc_id: item.reservation for item in dispositions if item.reservation is not None}
    binding = {"work_key": work_key, "qualification_revision": 1,
               "qualification_sha256": aggregate["qualification_sha256"], "owner": owner,
               "reservations": reservations}
    builder = import_module(".build", package)

    def write(op_key, operation_binding):
        job_binding = (pg.prepare_publication(target, work_key=work_key, qualification=aggregate,
                                             revision=1, owner=owner) if pg is not None else binding)
        job_binding = {**job_binding, "reservations": reservations}
        return builder.build_index(REPO_ROOT, payload=payload, path=home / "kb.db",
                                   require_existing=True, op_key=op_key, work_binding=job_binding)

    return publish(home, payload=payload, work_binding={"work_key": work_key,
                   "qualification_sha256": aggregate["qualification_sha256"], "reservations": reservations},
                   qualifications=qualifications, target=target.describe(), writer=write, observe=observe,
                   context={"run_id": run_id, "decisions_sha256": hashlib.sha256(decisions_path(home, run_id).read_bytes()).hexdigest(),
                            "dispositions": [{"line_index": item.candidate.line_index, "doc_id": item.doc_id,
                                              "action": item.action} for item in dispositions]})


def recover_publication(home, candidate_path, op_key):
    from knowledge_publish import recover
    from memory_review import digest
    target, _, observe = publication_backend(home)
    try:
        result = recover(home, op_key, target=target.describe(), observe=observe)
    except (ValueError, KeyError, TypeError) as error:
        raise SedimentError("publication recovery binding unavailable or invalid") from error
    print(f"auto-sediment: recovery={result['status']} op_key={op_key} readback_only=true")
    if result["status"] != "verified":
        return 2
    context = result["context"]
    run_id = validate_run_id(context["run_id"])
    path = decisions_path(home, run_id)
    if hashlib.sha256(path.read_bytes()).hexdigest() != context["decisions_sha256"]:
        raise SedimentError("publication recovery decisions changed; keep verified operation without advancing markers")
    decisions = dict((candidate.line_index, (candidate, decision)) for candidate, decision in load_decisions(path))
    selected = [decisions[item["line_index"]] for item in context["dispositions"]]
    keys = sorted(digest(candidate_input(candidate)) for candidate, decision in selected
                  if decision["action"] in {"new", "merge"})
    if "sediment:" + digest(keys) != result["binding"]["work"]["work_key"]:
        raise SedimentError("publication recovery input identity mismatch")
    lines = candidate_path.read_text(encoding="utf-8").splitlines(keepends=True)
    current_candidates = load_candidates_from_lines(lines)
    pending = []
    for entry in context["dispositions"]:
        candidate, decision = decisions[entry["line_index"]]
        located = [current for current in current_candidates if current.lesson == candidate.lesson
                   and current.context_sha256 == candidate.context_sha256]
        if len(located) == 1:
            candidate = replace(candidate, line_index=located[0].line_index)
        if decision["action"] != entry["action"]:
            raise SedimentError("publication recovery action mismatch")
        disposition = Disposition(candidate, entry["action"], entry["doc_id"], decision["reason"],
                                  published=entry["action"] in {"new", "merge"})
        resolved = RESOLVED_CANDIDATE_RE.match(lines[candidate.line_index].rstrip("\r\n"))
        if resolved and resolved.group("lesson").strip() == candidate.lesson and resolved.group("marker") == marker(disposition):
            continue
        validate_decision_candidates(lines, [(candidate, decision)])
        pending.append(disposition)
    from sediment_state import State
    state = State(home)
    for candidate, decision in selected:
        bound = (candidate.evidence or {}).get("qualification_queue")
        if bound and decision["action"] in {"new", "merge"}:
            cached = state.due(**bound)
            if cached.get("status") == "qualified" and (cached.get("result") or {}).get("qualification"):
                state.note_publication(**bound, op_key=op_key,
                    qualification_sha256=cached["result"]["qualification"]["qualification_sha256"])
    if pending:
        update_candidates(candidate_path, lines, pending)
    from knowledge_publish import acknowledge_projection
    acknowledge_projection(home, op_key)
    print(f"auto-sediment: publication markers recovered={len(pending)}; database_write=false")
    return 0


def recover_pending_publications(home, candidate_path):
    """Bounded readback of started/unknown delivery, independent of model budget."""
    directory = home / "sediment-runs/pending-publications"
    if not directory.is_dir():
        return
    for path in sorted(directory.glob("*.json"))[:10]:
        try:
            pointer = json.loads(path.read_text(encoding="utf-8"))
            recover_publication(home, candidate_path, pointer["op_key"])
        except (OSError, ValueError, KeyError, RuntimeError, sqlite3.Error) as error:
            print(f"auto-sediment: publication recovery deferred ({type(error).__name__}); audit retained")


def database_review(home, run_id, decisions, lines, candidate_path, snapshot, *,
                    publish=False, allowed_roots=()) -> int:
    """Prepare the existing ingest payload, never mutate originals or Git sources."""
    originals = snapshot[1]
    qualifications = []
    if publish:
        decisions, qualifications = qualify_decisions(home, run_id, decisions, allowed_roots)
        if not decisions:
            print("auto-sediment: no qualified publication; candidates retained for bounded recovery")
            return 0
    changes: dict[str, dict[str, Any]] = {}
    dispositions: list[Disposition] = []
    reverse_links: list[tuple[Candidate, dict[str, Any], str, str]] = []
    next_number = max((int(key[3:]) for key in originals
                       if re.fullmatch(r"ap-\d{4}", key)), default=0) + 1
    source_ref = "auto-sediment:" + run_id + ":decisions-sha256:" + hashlib.sha256(
        decisions_path(home, run_id).read_bytes()).hexdigest()
    if publish:
        from memory_review import digest
        source_ref = "memory-review:" + digest(qualifications)

    for candidate, decision in decisions:
        with draft_context(run_id, candidate, decision):
            action = decision["action"]
            reservation = None
            if action != "unsure":
                check_knowledge(candidate, originals, decision)
            doc_id = str(decision.get("target_doc_id") or "")
            if action in {"merge", "skip"} and doc_id not in originals:
                raise SedimentError(f"{action} target does not exist: {doc_id}")
            if action == "new":
                number = next_number if decision["container"] == "anti-patterns" else None
                if number is not None and publish:
                    from memory_review import digest
                    target, pg, _ = publication_backend(home)
                    reservation = {"reservation_key": "sediment:" + digest(candidate_input(candidate)),
                                   "draft_digest": hashlib.sha256(decision["markdown"].encode("utf-8")).hexdigest()}
                    reserved = (pg.reserve_number(target, **reservation) if pg is not None
                                else knowledge_store().reserve_number(home / "kb.db", **reservation))
                    number = int(reserved.removeprefix("ap-"))
                path, doc_id = new_path_and_id(decision, number)
                if doc_id in originals or doc_id in changes:
                    raise SedimentError(f"new identity already exists: {doc_id}")
                if number is not None:
                    next_number += 1
                path = path.relative_to(REPO_ROOT)
                platform = None
                if decision["container"] == "platform-kb":
                    platform = platform_directories()[path.parts[2]]
                content = render_document(decision["markdown"], doc_id=doc_id,
                                          container=decision["container"], expected_platform=platform)
                if number is not None:
                    content = re.sub(r"^# \d{4} ", f"# {number:04d} ", content, count=1, flags=re.M)
                relations = related_ids(content)
                if relations:
                    reverse_links.append((candidate, decision, relations[0], doc_id))
            elif action == "merge":
                if doc_id in changes:
                    raise SedimentError(f"multiple drafts target one identity; consolidate for review: {doc_id}")
                old = originals[doc_id]
                path = old.document.path
                content = render_document(decision["markdown"], doc_id=doc_id,
                                          container=old.document.container,
                                          expected_platform=old.document.platform, stamp_auto=False,
                                          base_markdown=old.content, strict_identity=True)
            if action in {"new", "merge"}:
                changes[doc_id] = {"source_path": path.as_posix(), "content": content, "source_ref": source_ref}
                if doc_id in originals:
                    changes[doc_id]["expected_sha256"] = originals[doc_id].document.sha256
            dispositions.append(Disposition(candidate, action, doc_id or None, str(decision["reason"]), reservation=reservation))

    for candidate, decision, target, new_id in reverse_links:
        with draft_context(run_id, candidate, decision):
            if target not in changes:
                old = originals.get(target)
                if old is None:
                    raise SedimentError(f"related target does not exist: {target}")
                changes[target] = {"source_path": old.document.path.as_posix(), "content": old.content,
                                   "source_ref": source_ref, "expected_sha256": old.document.sha256}
            changes[target]["content"] = reverse_link_text(changes[target]["content"], new_id)

    payload = {"schema": "sulde-knowledge-import-v1", "documents": list(changes.values())}
    try:
        if changes:
            knowledge_store().apply_import(originals, payload)
            # Reuse the normal secret/deny validator on candidate-only scratch data.
            with tempfile.TemporaryDirectory(prefix="sulde-sediment-review-") as scratch:
                root = Path(scratch)
                paths = []
                for entry in payload["documents"]:
                    path = root / entry["source_path"]
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(entry["content"], encoding="utf-8")
                    paths.append(str(path))
                denied = run_command([sys.executable, str(RUNTIME_ROOT / "scripts/kb/kb-deny-lint.py"),
                                      "--repo-root", str(root), *paths])
                if denied.returncode == 1:
                    raise DenyInterception("deny lint rejected generated knowledge")
                if denied.returncode:
                    raise SedimentError("deny lint unavailable: " + denied.stderr[:1000])
        # Draft generation is an unstable interval. Recheck only consumed identities;
        # formal ingest independently performs CAS again (this preview reserves nothing).
        current = knowledge_snapshot(home)
        if current is None:
            raise SedimentError("knowledge authority changed during review")
        for candidate, decision in decisions:
            with draft_context(run_id, candidate, decision):
                if decision["action"] != "unsure":
                    check_knowledge(candidate, current[1], decision)
        if changes:
            knowledge_store().apply_import(current[1], payload)
    except (ValueError, sqlite3.Error) as error:
        # The store validates cross-document constraints as a batch. Include its
        # document-to-draft map without guessing which draft caused the failure.
        locations = "; ".join(
            f"doc_id={item.doc_id} {draft_location(candidate, decision)}"
            for item, (candidate, decision) in zip(dispositions, decisions)
            if item.action in {"new", "merge"}
        )
        raise SedimentError(f"run_id={run_id} batch_validation [{locations}]: {error}") from error

    if changes:
        destination = home / "sediment-runs" / f"import-{run_id}.json"
        rendered = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        # Publish exclusively. An interrupted marker update can reuse the exact
        # artifact, but no replay may overwrite another review with this run id.
        _publish_review_import(destination, rendered)
        print(f"auto-sediment: review_import={destination} knowledge_revision={snapshot[0]}")
        if publish:
            publication = formal_publish(home, run_id, payload, decisions, qualifications, dispositions)
            print("auto-sediment: publication=" + json.dumps(publication, ensure_ascii=False))
            if publication["status"] != "verified":
                # Preserve the pending source marker. Recovery observes this op;
                # it never invokes the writer again to guess whether it committed.
                return 2
            from sediment_state import State
            state = State(home)
            by_candidate = {item["candidate_sha256"]: item for item in qualifications}
            from memory_review import digest
            for candidate, decision in decisions:
                bound = (candidate.evidence or {}).get("qualification_queue")
                qualified = by_candidate.get(digest(candidate_input(candidate)))
                if bound and qualified:
                    state.note_publication(**bound, op_key=publication["op_key"],
                                           qualification_sha256=qualified["qualification_sha256"])
            dispositions = [replace(item, published=True) if item.action in {"new", "merge"} else item
                            for item in dispositions]
    append_log(home, run_id, "none", dispositions)
    update_candidates(candidate_path, lines, dispositions)
    if changes and publish:
        from knowledge_publish import acknowledge_projection
        acknowledge_projection(home, publication["op_key"])
    print_apply_summary(run_id, "none", dispositions)
    return 0


def run_apply_phase(
    args: argparse.Namespace,
    home: Path,
    candidate_path: Path,
    run_id: str,
    decisions: list[tuple[Candidate, dict[str, Any]]] | None = None,
) -> int:
    if decisions is None:
        decisions = load_decisions(decisions_path(home, run_id))
    if not decisions:
        print_apply_summary(run_id, "none", [])
        print("auto-sediment: 无待处理")
        return 0
    lines, _ = load_candidates(candidate_path, sys.maxsize)
    validate_decision_candidates(lines, decisions)
    snapshot = knowledge_snapshot(home)
    if snapshot is not None:
        return database_review(home, run_id, decisions, lines, candidate_path, snapshot,
                               publish=getattr(args, "publish", False),
                               allowed_roots=(evidence_roots(home, getattr(args, "evidence_root", []))
                                              if getattr(args, "publish", False) else [home]))
    if getattr(args, "publish", False):
        raise SedimentError("formal publication requires an initialized knowledge database")
    if any(candidate.knowledge_base is not None for candidate, _ in decisions):
        raise SedimentError("database authority missing; decisions cannot fall back to source")
    if not any(decision["action"] in {"new", "merge"} for _, decision in decisions):
        dispositions = no_change_dispositions(decisions)
        append_log(home, run_id, "none", dispositions)
        update_candidates(candidate_path, lines, dispositions)
        print_apply_summary(run_id, "none", dispositions)
        return 0
    git_clean()
    branch = f"auto-sediment/{run_id}"
    branch_result = run_command(["git", "branch", "--show-current"])
    head_result = run_command(["git", "rev-parse", "HEAD"])
    if branch_result.returncode != 0 or head_result.returncode != 0:
        raise SedimentError("cannot capture original git checkout")
    original_branch = branch_result.stdout.strip()
    original_head = head_result.stdout.strip()
    branch = create_branch(branch)
    try:
        return _apply_and_finish(
            args,
            home,
            run_id,
            branch,
            decisions,
            candidate_path,
            lines,
            original_branch,
            original_head,
        )
    except BaseException:
        # 半成品绝不带出手术室:清本分支工作区并切回原分支
        run_command(["git", "reset", "--hard", "HEAD"])
        run_command(["git", "clean", "-fd", "--", "knowledge"])
        restore_checkout(original_branch, original_head)
        raise


def run_manual_resolution(
    args: argparse.Namespace,
    home: Path,
    candidate_path: Path,
    run_id: str,
) -> int:
    decisions = load_decisions(decisions_path(home, run_id))
    unsure = {
        candidate.line_index: candidate
        for candidate, decision in decisions
        if decision["action"] == "unsure"
    }
    if not unsure:
        raise SedimentError(f"run has no unsure candidates to resolve: {run_id}")
    resolutions = load_manual_resolutions(args.resolution_file)
    supplied = {item.candidate.line_index: item for item in resolutions}
    if set(supplied) != set(unsure):
        missing = sorted(set(unsure) - set(supplied))
        extra = sorted(set(supplied) - set(unsure))
        raise SedimentError(
            "manual resolutions must cover every unsure candidate exactly once: "
            f"missing={missing} extra={extra}"
        )
    snapshot = knowledge_snapshot(home)
    documents = snapshot[1] if snapshot is not None else tracked_doc_map()
    for line_index, resolution in supplied.items():
        candidate = unsure[line_index]
        if resolution.candidate.lesson != candidate.lesson:
            raise SedimentError(
                f"manual resolution lesson mismatch at line {line_index}"
            )
        if resolution.action in {"new", "merge"} and resolution.target not in documents:
            raise SedimentError(
                f"manual {resolution.action} target does not exist: {resolution.target}"
            )

    approved_by = str(args.approved_by).strip()
    audit_path = persist_manual_resolutions(
        home, run_id, approved_by, resolutions
    )
    update_manual_candidates(candidate_path, resolutions)
    if not manual_resolution_logged(home, run_id):
        append_manual_resolution_log(
            home, run_id, approved_by, resolutions
        )
    counts = {action: 0 for action in ("new", "merge", "skip")}
    for item in resolutions:
        counts[item.action] += 1
    print(
        "auto-sediment: "
        f"run_id={run_id} phase=manual-resolve resolved={len(resolutions)} "
        + " ".join(f"{action}={counts[action]}" for action in counts)
        + f" branch=none audit={audit_path}"
    )
    return 0


def scheduled_target(home: Path, args):
    """Worker opt-in, separate from installing code and from business authority."""
    state = _load_module(Path(__file__).with_name("sediment_state.py"), name="sediment_state")
    try:
        policy = state.publication_policy(home)
    except state.StateError as error:
        raise SedimentError(str(error)) from error
    if policy is None:
        return None
    limit = policy.get("max_candidates")
    storage = import_module(".storage", knowledge_store().__package__)
    target = storage.resolve(home)
    if any(policy.get(key) != getattr(target, key) for key in ("backend", "store_id", "routing_epoch")):
        raise SedimentError("scheduled publication policy target differs from current storage")
    args.publish = True
    args.max_candidates = min(args.max_candidates, limit)
    return storage.request_identity(target)


def main() -> int:
    args = parse_args()
    home = kb_home()
    if not args.scheduled:
        return run_work(args, home)
    try:
        identity = scheduled_target(home, args)
    except (SedimentError, OSError, RuntimeError, ImportError) as error:
        print(f"auto-sediment: scheduled publication unavailable ({type(error).__name__}); no work started",
              file=sys.stderr)
        return 2
    if identity is None:
        print(json.dumps({"status": "disabled", "worker": "auto-sediment",
                          "reason": "scheduled_publication_not_enabled", "work_started": False}))
        return 0
    previous = os.environ.get("SULDE_STORAGE_EXPECTED")
    os.environ["SULDE_STORAGE_EXPECTED"] = json.dumps(identity)
    try:
        return run_work(args, home)
    finally:
        if previous is None:
            os.environ.pop("SULDE_STORAGE_EXPECTED", None)
        else:
            os.environ["SULDE_STORAGE_EXPECTED"] = previous


def run_work(args, home: Path) -> int:
    global REPO_ROOT
    try:
        args.knowledge_snapshot = knowledge_snapshot(home)
        binding = None
        if args.knowledge_snapshot is None:
            binding = resolve_source_binding(args, home)
            REPO_ROOT = binding.root
    except (SedimentError, OSError, UnicodeError) as error:
        print(f"auto-sediment: {error}", file=sys.stderr)
        return 2
    home.mkdir(parents=True, exist_ok=True)
    if (
        not args.decide_only
        and not args.resolve_manual
        and binding is not None
        and os.environ.get(ISOLATED_RUN_ENV) != "1"
    ):
        try:
            return run_in_isolated_worktree(home, binding)
        except (SedimentError, OSError, UnicodeError) as error:
            print(f"auto-sediment: {error}", file=sys.stderr)
            return 2
    args.kb_index = KbIndexCli(home, args.kb_index_root, args.kb_index_python)
    candidate_path = home / "distill-candidates.md"
    if not args.publish and not args.apply and not args.resume and not args.resolve_manual and not args.recover_publication:
        _, pending = load_candidates(candidate_path, args.max_candidates)
        if not pending:
            run_id = new_run_id()
            print_decide_summary(
                run_id,
                decided=0,
                skipped=0,
                total=0,
                decision_file=decisions_path(home, run_id),
            )
            print("auto-sediment: 无待处理")
            return 0
    lock_handle = None
    try:
        lock_handle = acquire_lock(home / "auto-sediment.lock")
        if binding is not None:
            require_source_not_relocating(home, binding)
        if args.publish:
            from distill_state import Store
            if not candidate_path.exists() or (home / "memory.db").exists() or os.environ.get("SULDE_STORAGE_CONFIG") or (home / "storage.json").exists():
                try:
                    runtime = _load_module(Path(__file__).with_name("auto-distill.py"))
                    runtime.rebuild_candidate_projection(home)
                except (OSError, ValueError, RuntimeError, ImportError, KeyError, sqlite3.Error) as error:
                    if not candidate_path.exists():
                        raise SedimentError("candidate source projection unavailable") from error
            recover_pending_publications(home, candidate_path)
        if args.recover_publication:
            return recover_publication(home, candidate_path, args.recover_publication)
        if args.resolve_manual:
            return run_manual_resolution(
                args,
                home,
                candidate_path,
                validate_run_id(args.resolve_manual),
            )
        if args.apply:
            return run_apply_phase(
                args, home, candidate_path, validate_run_id(args.apply)
            )

        run_id = validate_run_id(args.resume) if args.resume else new_run_id()
        decisions, candidate_count = run_decide_phase(
            args,
            home,
            candidate_path,
            run_id,
            resume=bool(args.resume),
        )
        if args.decide_only:
            if candidate_count == 0:
                print("auto-sediment: 无待处理")
            return 0
        if candidate_count == 0 and not decisions:
            print("auto-sediment: 无待处理")
            return 0
        return run_apply_phase(args, home, candidate_path, run_id, decisions)
    except DenyInterception as error:
        print(f"auto-sediment: {error}", file=sys.stderr)
        return 1
    except (SedimentError, OSError, UnicodeError) as error:
        print(f"auto-sediment: {error}", file=sys.stderr)
        return 2
    finally:
        if lock_handle is not None:
            try:
                unlock(lock_handle)
                lock_handle.close()
            except OSError:
                pass


def _apply_and_finish(
    args, home, run_id, branch, decisions, candidate_path, lines,
    original_branch, original_head,
) -> int:
    documents = tracked_doc_map()
    anti_number = next_anti_number(documents)
    dispositions: list[Disposition] = []
    for candidate, decision in decisions:
        with draft_context(run_id, candidate, decision):
            action = decision["action"]
            if action == "new":
                number = anti_number if decision["container"] == "anti-patterns" else None
                if number is not None:
                    anti_root = REPO_ROOT / "knowledge" / "anti-patterns"
                    while f"ap-{number:04d}" in documents or any(
                        anti_root.glob(f"{number:04d}-*.md")
                    ):
                        number += 1
                path, doc_id = write_new(decision, number)
                if number is not None:
                    anti_number = number + 1
                documents[doc_id] = path
                changed_paths = [path]
                relations = related_ids(path.read_text(encoding="utf-8"))
                if relations:
                    related_target = documents.get(relations[0])
                    if related_target is None:
                        raise SedimentError(f"related target does not exist: {relations[0]}")
                    if add_reverse_link(related_target, doc_id):
                        changed_paths.append(related_target)
                dispositions.append(
                    Disposition(
                        candidate,
                        action,
                        doc_id,
                        str(decision["reason"]),
                        tuple(changed_paths),
                    )
                )
            elif action == "merge":
                path, doc_id, reason = apply_merge(candidate, decision, documents)
                dispositions.append(Disposition(candidate, action, doc_id, reason, (path,)))
            elif action == "skip":
                target_id = str(decision["target_doc_id"])
                if target_id not in documents:
                    raise SedimentError(f"skip target does not exist: {target_id}")
                dispositions.append(
                    Disposition(candidate, action, target_id, str(decision["reason"]))
                )
            else:
                dispositions.append(
                    Disposition(candidate, action, None, str(decision["reason"]))
                )

    validate_and_commit(dispositions, args.kb_index)
    append_log(home, run_id, branch, dispositions)
    update_candidates(candidate_path, lines, dispositions)
    restore_checkout(original_branch, original_head)
    print_apply_summary(run_id, branch, dispositions)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
