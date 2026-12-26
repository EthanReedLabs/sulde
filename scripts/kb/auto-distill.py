#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Distill recent session memories into graph annotations and lesson candidates."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from sulde.loader import load_module as _load_module, load_runtime_module as _load_runtime_module
    from sulde.paths import kb_home
    from sulde.platform.file_lock import lock_exclusive_nonblocking, unlock
except ImportError:
    import sulde_paths as _bootstrap  # noqa: F401
    from sulde.loader import load_module as _load_module, load_runtime_module as _load_runtime_module
    from sulde.paths import kb_home
    from sulde.platform.file_lock import lock_exclusive_nonblocking, unlock


REPO_ROOT = Path(__file__).resolve().parents[2]
kb_cli = _load_runtime_module("hooks/lib/kb_cli.py", name="kb_cli")
_command_template = _load_module(Path(__file__).with_name("command_template.py"), name="command_template")
split_command_template = _command_template.split_command_template
DEFAULT_LLM_CMD = _command_template.default_llm_command()
_llm_diagnostics = vars(_load_module(Path(__file__).with_name("llm_diagnostics.py"), name="llm_diagnostics"))
WINDOWS_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
MAX_ENTRIES = 300
MAX_CHARS = 40_000
MIN_ENTRIES = 20
ROLES = ("user", "assistant", "summary")
# Mirrors memory_annotation.CONFLICT_EXIT_CODE. Deliberately a literal: this
# script must still start under a minimal LaunchAgent environment, so it does
# not load the annotation module. test_distill_conflict_resilience binds them.
ANNOTATION_CONFLICT_EXIT = 3
ENTITY_TYPES = (
    "组件", "工具", "配置", "数据", "接口", "流程", "约束",
    "缺陷", "现象", "根因", "决策", "任务", "环境", "角色",
)

EXTRACTION_INSTRUCTIONS = """\
对窗口内容做三类提炼，只输出一个 JSON：
{"entities":[{"name":"实体中文短名词","type":"__ENTITY_TYPES__"}],"edges":[{"src":"源实体","rel":"关系","dst":"目标实体","entry_id":123,"confidence":0.95}],"lessons":[{"text":"下次会再用到的通用教训","problem_type":"bug-fix|regression|performance|intent-drift|skill-mcp-misuse|host-inconsistency|workflow|platform-fact|design-decision|other","task_context":"什么任务和约束下发生","symptom":"可观察症状及期望/实际差异","root_cause":"已确认根因；不足时明确写 inconclusive 和缺失证据","evidence_status":"verified|inconclusive","evidence_entry_ids":[123],"route_positive":{"text":"应该召回的输入","reason":"命中哪些必要条件","source":"observed|constructed"},"route_negative":{"text":"最相似但不应召回的输入","reason":"缺少哪个必要条件","source":"observed|constructed"},"outcome_positive":{"text":"真正完成的做法或输出","reason":"满足哪些验收不变量","source":"observed|constructed"},"outcome_negative":{"text":"看似完成但仍错误的做法或输出","reason":"违反哪个验收不变量","source":"observed|constructed"}}]}
抽取纪律：
- 实体用中文短名词，同一事物全窗口统一叫法，做好共指消解。
- type 只能取 entities.type 列出的枚举之一，不得自创；拿不准时选最接近的一个。
- 边必须能从原文支撑，entry_id 标出处；推断的边 confidence 不高于 0.7。
- 宁缺毋滥，一次蒸馏 5-15 条边是健康量，不要为凑数建边。
- lessons 只收“下次会再用到”的内容，一次不超过 5 条；每条必须按 Layer1 问题卡结构输出。
- evidence_entry_ids 只引用本窗口 id。没有一手证据时 evidence_status=inconclusive，禁止猜根因。
- 四类样本不可混用：route 决定 apply/skip，outcome 决定 pass/fail；真实样本标 observed，
  为划边界构造的样本标 constructed，不得把 constructed 写成真实事故。
- 顶层必须且只能包含 entities、edges、lessons；只输出裸 JSON，不要解释。
"""

PROBLEM_TYPES = {
    "bug-fix", "regression", "performance", "intent-drift", "skill-mcp-misuse",
    "host-inconsistency", "workflow", "platform-fact", "design-decision", "other",
}
EVIDENCE_STATUSES = {"verified", "inconclusive"}
SAMPLE_SOURCES = {"observed", "constructed"}
LESSON_FIELDS = {
    "text", "problem_type", "task_context", "symptom", "root_cause",
    "evidence_status", "evidence_entry_ids", "route_positive", "route_negative",
    "outcome_positive", "outcome_negative",
}
SAMPLE_FIELDS = {"text", "reason", "source"}


class AnnotationRejected(Exception):
    """One unusable sample, not a pipeline failure: the watermark still advances."""


class DistillError(RuntimeError):
    """A controlled failure that must leave the watermark unchanged."""


@dataclass(frozen=True)
class Entry:
    id: int
    role: str
    content: str
    project: str = "unknown"
    session_id: str = "unknown"
    source_host: str = "unknown"
    ts: str = "unknown"
    content_hash: str = ""
    task_id: str = "unknown"
    task_version: str = "unknown"


@dataclass(frozen=True)
class Window:
    entries: list[Entry]
    skipped: tuple[int, int] | None


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def append_log(home: Path, message: str) -> None:
    home.mkdir(parents=True, exist_ok=True)
    with (home / "auto-distill.log").open("a", encoding="utf-8") as handle:
        handle.write(f"{utc_now()} {message}\n")


def load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"last_id": 0}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("state must be an object")
        value = payload.get("last_id")
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("last_id must be a non-negative integer")
        return payload
    except (OSError, UnicodeError, json.JSONDecodeError, AttributeError, ValueError) as error:
        raise DistillError(f"invalid distill state: {error}") from error


def load_last_id(path: Path) -> int:
    return int(load_state(path)["last_id"])


def _state_runtime():
    # Keep --help usable in a minimal scheduler bootstrap. No model or DB opens
    # just because the script is imported.
    return _load_module(Path(__file__).with_name("distill_state.py"), name="distill_state")


def _entry(row: dict[str, Any]) -> Entry:
    return Entry(int(row["id"]), str(row["role"]), str(row["content"]),
                 *(str(row.get(key) or "unknown") for key in
                   ("project", "session_id", "source_host", "ts")),
                 str(row.get("content_hash") or ""),
                 str(row.get("task_id") or "unknown"), str(row.get("task_version") or "unknown"))


def source_metadata(connection, store, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Preserve known task provenance; never infer it from remembered prose."""
    if not rows:
        return rows
    table = "memory.mem_entry_sources" if store.pg else "mem_entry_sources"
    if not store.pg and not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='mem_entry_sources'").fetchone():
        return rows
    placeholders = ",".join("?" for _ in rows)
    metadata = {}
    for item in connection.execute(store.sql(
            f"SELECT entry_id,source_json FROM {table} WHERE entry_id IN ({placeholders})"),
            [row["id"] for row in rows]):
        try:
            value = json.loads(item["source_json"])
            if not isinstance(value, dict):
                raise ValueError("invalid source metadata")
            metadata[int(item["entry_id"])] = value
        except (ValueError, TypeError):
            raise DistillError("invalid source metadata; source not grouped") from None
    for row in rows:
        known = metadata.get(int(row["id"]), {})
        scope = known.get("scope", {})
        if not isinstance(scope, dict) or (scope.get("project") and scope["project"] != row["project"]):
            raise DistillError("source scope conflicts with captured project")
        for key, nested in (("task_id", "task_id"), ("task_version", "version")):
            value, legacy = scope.get(nested), known.get(key)
            if value is not None and legacy is not None and str(value) != str(legacy):
                raise DistillError("source task scope has conflicting versions")
            if value is not None or legacy is not None:
                row[key] = str(value if value is not None else legacy)
    return rows


def read_rows(database: Path, start: int, *, end: int | None = None,
              newest: bool = False, limit: int = MAX_ENTRIES + 1) -> list[dict[str, Any]]:
    store = _state_runtime().Store(database.parent, initialize=False)
    connection = store.connect(readonly=True)
    try:
        table = "memory.mem_entries" if store.pg else "mem_entries"
        query = f"SELECT * FROM {table} WHERE id>? AND role IN (?,?,?)"
        parameters: list[Any] = [start, *ROLES]
        if end is not None:
            query += " AND id<=?"
            parameters.append(end)
        query += " ORDER BY id " + ("DESC" if newest else "ASC") + " LIMIT ?"
        parameters.append(limit)
        return source_metadata(connection, store, [dict(row) for row in connection.execute(store.sql(query), parameters)])
    finally:
        connection.close()


def select_window(database: Path, last_id: int) -> Window:
    try:
        rows = read_rows(database, last_id, newest=True)
        selected: list[Entry] = []
        chars = 0
        for row in rows:
            if len(selected) >= MAX_ENTRIES:
                break
            entry = _entry(row)
            if chars + len(entry.content) > MAX_CHARS:
                if not selected:
                    # Persist this source as deferred, without a model call or
                    # silent truncation; smaller historical sources can proceed.
                    selected.append(entry)
                break
            selected.append(entry)
            chars += len(entry.content)
        skipped = None
        if selected:
            # Metadata-only bounds; the complete skipped range is persisted in
            # the same transaction as the scan cursor before it can advance.
            store = _state_runtime().Store(database.parent, initialize=False)
            connection = store.connect(readonly=True)
            try:
                table = "memory.mem_entries" if store.pg else "mem_entries"
                bound = connection.execute(store.sql(
                    f"SELECT MIN(id) AS first_id,MAX(id) AS last_id FROM {table} "
                    "WHERE id>? AND id<? AND role IN (?,?,?)"),
                    (last_id, selected[-1].id, *ROLES)).fetchone()
                if bound["first_id"] is not None:
                    skipped = (int(bound["first_id"]), int(bound["last_id"]))
            finally:
                connection.close()
        return Window(list(reversed(selected)), skipped)
    except (OSError, sqlite3.Error) as error:
        raise DistillError(f"cannot read memory window: {type(error).__name__}") from None


def select_backfill_window(database: Path, cursor: int, end: int) -> Window:
    selected: list[Entry] = []
    chars = 0
    for row in read_rows(database, cursor, end=end):
        if len(selected) >= MAX_ENTRIES:
            break
        entry = _entry(row)
        if chars + len(entry.content) > MAX_CHARS:
            if not selected:
                selected.append(entry)
            break
        selected.append(entry)
        chars += len(entry.content)
    return Window(selected, None)


def _entry_row(entry: Entry) -> dict[str, Any]:
    return {name: getattr(entry, name) for name in Entry.__dataclass_fields__}


def build_prompt(entries: list[Entry], retry: bool = False) -> str:
    rendered = "\n\n".join(
        f"[id={entry.id} role={entry.role} source="
        + json.dumps({key: getattr(entry, key) for key in ("project", "session_id", "source_host", "ts", "task_id", "task_version")}, ensure_ascii=False, sort_keys=True)
        + f"]\n{entry.content}" for entry in entries
    )
    instructions = EXTRACTION_INSTRUCTIONS.replace(
        "__ENTITY_TYPES__", "|".join(ENTITY_TYPES)
    )
    prompt = f"{instructions}\n待蒸馏窗口：\n{rendered}"
    if retry:
        prompt += "\n\n上次输出无法解析。只输出裸 JSON，不要 Markdown 围栏或任何解释。"
    return prompt


def run_llm(command_template: str, prompt: str) -> str:
    try:
        arguments = split_command_template(command_template)
    except ValueError:
        arguments = []
    # Raise outside the handler: ``from None`` only hides the raw context.
    if not arguments:
        raise DistillError(_llm_diagnostics["startup_failure"]())

    stdin_prompt: str | None = prompt
    expanded: list[str] = []
    for argument in arguments:
        if argument == "{prompt}":
            # A standalone placeholder is intentionally supplied over stdin.
            continue
        if "{prompt}" in argument:
            argument = argument.replace("{prompt}", prompt)
            stdin_prompt = None
        expanded.append(argument)
    try:
        completed = subprocess.run(
            expanded,
            input=stdin_prompt,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            check=False,
            timeout=300,
            creationflags=WINDOWS_CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except subprocess.TimeoutExpired:
        failure = _llm_diagnostics["timeout_failure"]()
    except OSError as error:
        failure = _llm_diagnostics["startup_failure"](error)
    else:
        failure = None
    # Raise outside the handler: no raw command/output exception in the chain.
    if failure is not None:
        raise DistillError(failure)
    if completed.returncode != 0:
        raise DistillError(
            _llm_diagnostics["process_failure"](completed.stderr, completed.stdout, completed.returncode, prompt)
        )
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
        return _parse_result(raw)
    except DistillError as error:
        message = str(error)
    except (TypeError, ValueError, RecursionError):
        message = "malformed LLM schema; raw_output=omitted"
    # The validators only produce fixed schema messages/indices. Do not retain
    # JSONDecodeError.doc or the original parsing exception as a chained cause.
    if not message.startswith("[invalid_output]"):
        message = "[invalid_output] " + message
    raise DistillError(message)


def _parse_result(raw: str) -> dict[str, Any]:
    try:
        payload = json.loads(strip_json_fence(raw))
    except json.JSONDecodeError as error:
        raise DistillError(f"[invalid_output] invalid LLM JSON: line={error.lineno} column={error.colno}; raw_output=omitted") from None
    if not isinstance(payload, dict):
        raise DistillError("LLM JSON must be an object")
    if set(payload) != {"entities", "edges", "lessons"}:
        raise DistillError("LLM JSON must contain only entities, edges, and lessons")
    if not all(isinstance(payload[key], list) for key in payload):
        raise DistillError("entities, edges, and lessons must be arrays")
    for index, entity in enumerate(payload["entities"]):
        if not isinstance(entity, dict) or set(entity) != {"name", "type"}:
            raise DistillError(f"entities[{index}] must contain name and type")
        if not all(isinstance(entity[key], str) and entity[key].strip() for key in entity):
            raise DistillError(f"entities[{index}] fields must be non-empty strings")
    for index, edge in enumerate(payload["edges"]):
        required = {"src", "rel", "dst", "entry_id", "confidence"}
        if not isinstance(edge, dict) or set(edge) != required:
            raise DistillError(f"edges[{index}] has invalid fields")
        if not all(isinstance(edge[key], str) and edge[key].strip() for key in ("src", "rel", "dst")):
            raise DistillError(f"edges[{index}] text fields must be non-empty strings")
        entry_id = edge["entry_id"]
        if entry_id is not None and (isinstance(entry_id, bool) or not isinstance(entry_id, int)):
            raise DistillError(f"edges[{index}].entry_id must be an integer or null")
        confidence = edge["confidence"]
        if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
            raise DistillError(f"edges[{index}].confidence must be a number")
    for index, lesson in enumerate(payload["lessons"]):
        if not isinstance(lesson, dict) or set(lesson) != LESSON_FIELDS:
            raise DistillError(f"lessons[{index}] must follow the Layer1 problem-card schema")
        for key in ("text", "task_context", "symptom", "root_cause"):
            if not isinstance(lesson[key], str) or not lesson[key].strip():
                raise DistillError(f"lessons[{index}].{key} must be a non-empty string")
        if lesson["problem_type"] not in PROBLEM_TYPES:
            raise DistillError(f"lessons[{index}].problem_type is invalid")
        if lesson["evidence_status"] not in EVIDENCE_STATUSES:
            raise DistillError(f"lessons[{index}].evidence_status is invalid")
        evidence_ids = lesson["evidence_entry_ids"]
        if not isinstance(evidence_ids, list) or any(
            isinstance(item, bool) or not isinstance(item, int) or item < 1
            for item in evidence_ids
        ):
            raise DistillError(f"lessons[{index}].evidence_entry_ids must be positive integers")
        for role in ("route_positive", "route_negative", "outcome_positive", "outcome_negative"):
            sample = lesson[role]
            if not isinstance(sample, dict) or set(sample) != SAMPLE_FIELDS:
                raise DistillError(
                    f"lessons[{index}].{role} must contain text, reason, and source"
                )
            for key in ("text", "reason"):
                if not isinstance(sample[key], str) or not sample[key].strip():
                    raise DistillError(
                        f"lessons[{index}].{role}.{key} must be non-empty"
                    )
            if sample["source"] not in SAMPLE_SOURCES:
                raise DistillError(f"lessons[{index}].{role}.source is invalid")
    return payload


def annotate(payload: dict[str, Any]) -> dict[str, int]:
    # This is a background import of extracted assertions, not an implicitly
    # Claude-owned interactive write. Individual source entries keep their host.
    annotation = {"entities": payload["entities"], "edges": payload["edges"], "extracted_by": "import"}
    completed = kb_cli.run_cli(
        REPO_ROOT,
        kb_home(),
        "mem-annotate",
        [
            "--json",
            json.dumps(annotation, ensure_ascii=False),
        ],
        timeout=120,
    )
    if not completed.ok:
        detail = completed.stderr.strip() or completed.stdout.strip() or completed.detail
        if completed.returncode == ANNOTATION_CONFLICT_EXIT:
            raise AnnotationRejected(detail[:500])
        if completed.returncode is not None:
            raise DistillError(
                f"mem-annotate exited {completed.returncode}: {detail[:500]}"
            )
        raise DistillError(
            f"mem-annotate failed ({completed.status}): {detail[:500]}"
        )
    try:
        result = json.loads(completed.stdout)
    except json.JSONDecodeError as error:
        raise DistillError(f"invalid mem-annotate response: {error}") from error
    if not isinstance(result, dict):
        raise DistillError("invalid mem-annotate response object")
    return {
        "entities_inserted": int(result.get("entities_inserted", 0)),
        "inserted": int(result.get("inserted", 0)),
    }


def _one_line(value: Any) -> str:
    return " ".join(str(value).strip().split())


def append_candidates(path: Path, lessons: list[dict[str, Any]]) -> None:
    if not lessons:
        return
    with path.open("a", encoding="utf-8") as handle:
        render_candidates(handle, lessons)


def render_candidates(handle, lessons: list[dict[str, Any]]) -> None:
    handle.write(f"\n## {datetime.now().astimezone().date().isoformat()}\n\n")
    for lesson in lessons:
        ids = ", ".join(str(item) for item in lesson["evidence_entry_ids"]) or "无"
        handle.write("### Layer1 问题卡\n\n")
        handle.write(f"- **问题类型**：{lesson['problem_type']}\n")
        handle.write(f"- **任务与触发场景**：{_one_line(lesson['task_context'])}\n")
        handle.write(f"- **症状与差异**：{_one_line(lesson['symptom'])}\n")
        handle.write(f"- **根因与证据缺口**：{_one_line(lesson['root_cause'])}\n")
        handle.write(f"- **证据状态**：{lesson['evidence_status']}\n")
        handle.write(f"- **一手证据 entry_id**：{ids}\n")
        for label, key in (
            ("路由正例", "route_positive"),
            ("路由反例", "route_negative"),
            ("执行合格例", "outcome_positive"),
            ("执行失败例", "outcome_negative"),
        ):
            sample = lesson[key]
            handle.write(
                f"- **{label}**（{sample['source']}）：{_one_line(sample['text'])}\n"
            )
            handle.write(f"  - **判定原因**：{_one_line(sample['reason'])}\n")
        handle.write(
            f"- **沉淀候选**：{_one_line(lesson['text'])}"
            "（待 /sediment 处理）\n\n"
        )

def write_state(path: Path, payload: dict[str, Any]) -> None:
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def notify(message: str) -> None:
    try:
        notifier = _load_runtime_module("hooks/lib/kb_notify.py", name="kb_notify")
        notifier.run({"message": message})
    except Exception:
        return


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--status", action="store_true",
                        help="read durable coverage as JSON; no initialization, model or delivery")
    parser.add_argument(
        "--llm-cmd",
        default=DEFAULT_LLM_CMD,
        help="command template; a standalone {prompt} is delivered through stdin",
    )
    parser.add_argument(
        "--backfill",
        nargs=2,
        type=int,
        metavar=("START", "END"),
        help="distill the historical interval (START, END] oldest first",
    )
    parser.add_argument(
        "--backfill-batches",
        type=int,
        default=0,
        help="number of backfill windows to process after the normal window (default: 0)",
    )
    args = parser.parse_args()
    if args.backfill_batches < 0:
        parser.error("--backfill-batches must be >= 0")
    if args.backfill is not None:
        start, end = args.backfill
        if start < 0 or end < 0 or start > end:
            parser.error("--backfill requires 0 <= START <= END")
    if args.status and (args.backfill is not None or args.backfill_batches
                        or args.llm_cmd != DEFAULT_LLM_CMD):
        parser.error("--status cannot be combined with processing options")
    return args


def record_rejected_annotation(home: Path, parsed: dict[str, Any], reason: str) -> None:
    """Keep an unusable sample reviewable instead of replaying it forever."""
    record = {
        "ts": utc_now(),
        "reason": reason,
        "entities": parsed["entities"],
        "edges": parsed["edges"],
    }
    with (home / "distill-rejected.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def extract_window(home: Path, llm_cmd: str, window: Window) -> dict[str, Any]:
    parsed: dict[str, Any] | None = None
    parse_errors: list[str] = []
    for attempt in range(2):
        raw = run_llm(llm_cmd, build_prompt(window.entries, retry=attempt == 1))
        try:
            parsed = parse_result(raw)
            break
        except DistillError as error:
            parse_errors.append(str(error))
            append_log(home, f"LLM parse attempt={attempt + 1} failed: {error}")
    if parsed is None:
        raise DistillError(f"LLM JSON parsing failed twice: {'; '.join(parse_errors)}")

    valid_ids = {entry.id for entry in window.entries}
    for edge in parsed["edges"]:
        if edge["entry_id"] not in valid_ids:
            edge["entry_id"] = None
    for lesson in parsed["lessons"]:
        lesson["evidence_entry_ids"] = [
            entry_id for entry_id in lesson["evidence_entry_ids"] if entry_id in valid_ids
        ]
        if lesson["evidence_status"] == "verified" and not lesson["evidence_entry_ids"]:
            lesson["evidence_status"] = "inconclusive"
            lesson["root_cause"] = (
                f"inconclusive：窗口内没有可回读的一手 entry_id；{lesson['root_cause']}"
            )

    return parsed


def distill_window(
    home: Path, llm_cmd: str, window: Window
) -> tuple[dict[str, int], int, str | None]:
    # Legacy in-process callers retain their contract. The scheduled entry uses
    # durable extraction before these independently recoverable projections.
    parsed = extract_window(home, llm_cmd, window)
    rejection: str | None = None
    try:
        counts = annotate(parsed)
    except AnnotationRejected as error:
        rejection = str(error)
        counts = {"entities_inserted": 0, "inserted": 0}
        record_rejected_annotation(home, parsed, rejection)
    # Lessons do not depend on graph annotation; a rejected sample must not take
    # the window's sedimentation candidates down with it.
    append_candidates(home / "distill-candidates.md", parsed["lessons"])
    return counts, len(parsed["lessons"]), rejection


def notify_result(
    counts: dict[str, int], lesson_count: int, rejection: str | None = None
) -> None:
    # A rejected sample reads as "0 entities, 0 edges". Say why, so a silent
    # rejection cannot masquerade as a window with nothing worth extracting.
    detail = ";图谱标注被拒,样本已留待复核" if rejection else ""
    notify(
        f"自动蒸馏:{counts['entities_inserted']}实体 "
        f"{counts['inserted']}边入图,{lesson_count}条沉淀候选{detail}"
    )


def load_backfill(state: dict[str, Any]) -> tuple[int, int]:
    backfill = state.get("backfill")
    if not isinstance(backfill, dict) or set(backfill) != {"cursor", "end"}:
        raise DistillError("invalid distill state: backfill must contain cursor and end")
    cursor = backfill["cursor"]
    end = backfill["end"]
    if (
        isinstance(cursor, bool)
        or not isinstance(cursor, int)
        or isinstance(end, bool)
        or not isinstance(end, int)
        or cursor < 0
        or end < 0
        or cursor > end
    ):
        raise DistillError("invalid distill state: backfill cursor/end are invalid")
    return cursor, end


def project_candidates(path: Path, work_key: str, lessons: list[dict[str, Any]], *, repair_invalid: bool = False) -> None:
    """Preserve existing reviews while publishing one stable work block."""
    output = io.StringIO()
    if lessons:
        render_candidates(output, lessons)
    block = output.getvalue()
    marker = f"<!-- distill-work:{work_key} sha256:{hashlib.sha256(block.encode()).hexdigest()} -->"
    lock_path = path.with_name(".distill-candidates.lock")
    with lock_path.open("a+", encoding="utf-8") as lock:
        if lock_path.stat().st_size == 0:
            lock.write("0")
            lock.flush()
        lock.seek(0)
        lock_exclusive_nonblocking(lock)
        try:
            try:
                previous = path.read_text(encoding="utf-8") if path.exists() else ""
            except UnicodeError:
                if not repair_invalid:
                    raise
                original = path.read_bytes()
                preserved = path.with_name("distill-candidates.invalid." + hashlib.sha256(original).hexdigest() + ".md")
                if not preserved.exists():
                    with preserved.open("xb") as handle:
                        preserved.chmod(0o600)
                        handle.write(original)
                        handle.flush()
                        os.fsync(handle.fileno())
                elif preserved.read_bytes() != original:
                    raise DistillError("invalid projection preservation conflict")
                previous = ""  # Invalid original bytes remain available above.
            # Work identity, rather than date-dependent rendering, owns delivery.
            if f"<!-- distill-work:{work_key} " in previous:
                return
            descriptor, temporary = tempfile.mkstemp(prefix=".distill-candidates.", dir=path.parent)
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                    handle.write(previous + block + "\n" + marker + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(temporary, path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
        finally:
            unlock(lock)


def rebuild_candidate_projection(home: Path, max_jobs: int = 100, include_job=None) -> dict[str, Any]:
    """Recover source candidates from committed results, never publication truth.

    Existing handwritten lines remain intact. State/operation readers downstream
    still decide whether a rediscovered source needs qualification/publication.
    No graph or model call occurs, including for previously delivered results.
    """
    if type(max_jobs) is not int or not 1 <= max_jobs <= 1000:
        raise DistillError("projection recovery budget must be 1..1000 jobs")
    home = Path(home)
    runtime = _state_runtime()
    store = runtime.Store(home, initialize=False)
    result = {"status": "recovered_source_projection", "restored": 0, "existing": 0, "filtered": 0,
              "source_scan_complete": True, "publication_verified": False}
    if not store.pg and not os.path.lexists(home / "memory.db"):
        return {**result, "status": "no_durable_source"}
    path = home / "distill-candidates.md"
    try:
        previous = path.read_text(encoding="utf-8") if path.exists() else ""
    except UnicodeError:
        previous = ""
    seen = set(re.findall(r"<!-- distill-work:([0-9a-f]{64}) ", previous))
    # Include already present markers so subsequent bounded invocations can
    # continue beyond a reconstructed prefix without repeating its model work.
    limit = min(10_000, max_jobs + len(seen) + 1)
    try:
        jobs = store.completed(limit=limit, include_delivered=True)
    except Exception as error:
        missing = getattr(error, "sqlstate", None) in {"42P01", "3F000"} if store.pg else (
            isinstance(error, sqlite3.OperationalError) and "no such table" in str(error))
        if not missing:
            raise
        return {**result, "status": "no_durable_source"}
    result["source_scan_complete"] = len(jobs) < limit
    for job in jobs:
        if job["work_key"] in seen:
            result["existing"] += 1
            continue
        if include_job is not None and not include_job(job):
            result["filtered"] += 1
            continue
        if result["restored"] >= max_jobs:
            result["source_scan_complete"] = False
            break
        project_candidates(path, job["work_key"], job["result"]["lessons"], repair_invalid=True)
        result["restored"] += 1
    return result


def deliver_results(home: Path, store) -> None:
    for job in store.completed():
        key, payload, delivery = job["work_key"], job["result"], job["delivery"]
        if not delivery.get("graph"):
            # Persist started before the call; a crash/unknown response cannot
            # cause an automatic graph write replay on the next scheduled run.
            if store.delivery(key, expected=delivery, graph="started"):
                try:
                    counts = annotate(payload)
                except AnnotationRejected as error:
                    record_rejected_annotation(home, payload, str(error))
                    store.delivery(key, graph="rejected")
                except Exception as error:
                    store.delivery(key, graph="unknown")
                    append_log(home, f"graph unknown work={key} error={type(error).__name__}; no automatic replay")
                else:
                    store.delivery(key, graph="committed", graph_counts=counts)
        # A graph failure does not hide durable lesson candidates.
        try:
            project_candidates(home / "distill-candidates.md", key, payload["lessons"])
        except (OSError, ValueError) as error:
            append_log(home, f"candidate projection deferred work={key} error={type(error).__name__}")
        else:
            store.delivery(key, markdown="done")


def job_window(home: Path, store, job: dict[str, Any]) -> Window:
    refs = job["sources"]
    connection = store.connect(readonly=True)
    try:
        table = "memory.mem_entries" if store.pg else "mem_entries"
        placeholders = ",".join("?" for _ in refs)
        rows = source_metadata(connection, store, [dict(row) for row in connection.execute(store.sql(
            f"SELECT * FROM {table} WHERE id IN ({placeholders}) ORDER BY id"),
            [ref["id"] for ref in refs])])
    finally:
        connection.close()
    runtime = _state_runtime()
    if [runtime.source(row) for row in rows] != refs:
        raise DistillError("source snapshot changed or missing; extraction not attempted")
    expected_scope = tuple(json.loads(job["scope_json"]))
    if any(runtime.scope(row) != expected_scope for row in rows):
        raise DistillError("source scope changed; extraction not attempted")
    return Window([_entry(row) for row in rows], None)


def coverage_status(home: Path) -> dict[str, Any]:
    """Inspect the selected queue without creating a store or repairing projections."""
    store = _state_runtime().Store(home, initialize=False)
    if store.storage is None or store.target is None:
        raise DistillError("storage resolver unavailable; no fallback selected")
    report = {"schema": "sulde-distill-coverage-status-v1", "backend": "postgres" if store.pg else "sqlite",
              "status": "uninitialized", "authority": "unknown", "coverage": "unknown", "summary": None,
              "legacy_projection_present": (home / "distill-state.json").is_file()}
    if not store.pg:
        database = home / "memory.db"
        try:
            mode = database.stat().st_mode
        except FileNotFoundError:
            if database.is_symlink():
                raise DistillError("memory database is an unresolved link") from None
            return report
        if not stat.S_ISREG(mode):
            raise DistillError("memory database path is not a regular file")
    try:
        summary = store.summary(include_stages=True)
    except Exception as error:
        missing = (getattr(error, "sqlstate", None) in {"42P01", "3F000"} if store.pg else
                   isinstance(error, sqlite3.OperationalError) and "no such table" in str(error))
        if not missing:
            raise
        connection = store.connect(readonly=True)
        try:
            if store.pg:
                rows = connection.execute("SELECT table_name AS name FROM information_schema.tables "
                                          "WHERE table_schema='curation'")
            else:
                rows = connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
            present = {row["name"] for row in rows} & {"distill_meta", "distill_jobs", "distill_coverage"}
        finally:
            connection.close()
        if present:
            raise DistillError("incomplete distillation schema; read-only status did not repair it") from error
        return report
    # Use the publication worker's own policy parser; inspecting never runs it.
    worker = _load_module(Path(__file__).with_name("sediment_state.py"), name="sediment_state")
    try:
        policy = worker.publication_policy(home)
        if policy and any(policy.get(k) != getattr(store.target, k) for k in ("backend", "store_id", "routing_epoch")):
            raise DistillError("publication target differs from current storage")
        enabled = policy is not None
        publication = {"status": "enabled" if enabled else "disabled", "work_started": False}
    except Exception as error:
        publication = {"status": "unavailable", "error": type(error).__name__, "work_started": False}
    summary["stages"]["publication"] = publication
    return {**report, "status": "ready", "authority": "durable_queue",
            "meaning": "readable snapshot; not proof of completed distillation or knowledge publication",
            "coverage": "registered_sources_only", "summary": summary}


def main() -> int:
    args = parse_args()
    home = kb_home()
    if args.status:
        try:
            report = coverage_status(home)
        except Exception as error:
            report = {"schema": "sulde-distill-coverage-status-v1", "status": "unavailable",
                      "authority": "unknown", "coverage": "unknown", "summary": None,
                      "error": type(error).__name__}
        print(json.dumps(report, ensure_ascii=False))
        return 2 if report["status"] == "unavailable" else 0
    home.mkdir(parents=True, exist_ok=True)
    state_path = home / "distill-state.json"
    try:
        runtime = _state_runtime()
        store = runtime.Store(home)
        try:
            legacy = load_state(state_path)
        except DistillError:
            # A failed compatibility projection cannot strand durable work.
            # Preserve the unparseable bytes for diagnosis before rebuilding it.
            raw = state_path.read_bytes()
            snapshot = home / ("distill-state.invalid." + hashlib.sha256(raw).hexdigest() + ".json")
            if not snapshot.exists():
                with snapshot.open("xb") as handle:
                    snapshot.chmod(0o600)
                    handle.write(raw)
            legacy = {"last_id": 0}
            append_log(home, "invalid state projection preserved; durable queue remains authoritative")
        cursor = store.initialize_cursor(int(legacy["last_id"]))
        window = select_window(home / "memory.db", cursor)
        if window.entries:
            skipped = ((window.skipped[0] - 1, window.skipped[1]) if window.skipped else None)
            store.enqueue_rows([_entry_row(entry) for entry in window.entries],
                               scan_to=window.entries[-1].id, skipped=skipped,
                               max_entries=MAX_ENTRIES, max_chars=MAX_CHARS)
        # Existing explicit historical ranges are imported once. Their old JSON
        # cursor cannot silently replace the durable queue on subsequent runs.
        if args.backfill is not None:
            store.register_range(*args.backfill)
        elif "backfill" in legacy and not store.ranges(include_complete=True):
            store.register_range(*load_backfill(legacy))
        for range_key, start, end in store.ranges()[:max(1, args.backfill_batches)]:
            historical = select_backfill_window(home / "memory.db", start, end)
            store.enqueue_rows([_entry_row(entry) for entry in historical.entries], lane="backfill",
                               max_entries=MAX_ENTRIES, max_chars=MAX_CHARS)
            store.advance_range(range_key, historical.entries[-1].id if historical.entries else end, end)
        failures = 0
        budget = 1 + (args.backfill_batches or (1 if args.backfill is not None else 0))
        for index in range(budget):
            preferred = store.preferred_lane() if index == 0 else "backfill"
            job = store.claim(lane=preferred) or store.claim(lane="recent" if preferred == "backfill" else "backfill")
            if job is None:
                break
            key, token = job["work_key"], job["lease_token"]
            try:
                selected = job_window(home, store, job)
                # Small project/session tails are reviewed by the next scheduled
                # bounded slot; MIN_ENTRIES is no longer a permanent discard gate.
                parsed = extract_window(home, args.llm_cmd, selected)
                store.finish(key, token, parsed)
                append_log(home, f"extraction persisted work={key} entries={len(selected.entries)} lessons={len(parsed['lessons'])}")
            except Exception as error:
                failures += 1
                store.fail(key, token, type(error).__name__)
                append_log(home, f"processing failed work={key} error={type(error).__name__}; source stays queued for bounded recovery")
        deliver_results(home, store)
        summary = store.summary()
        # This is explicitly a compatibility projection, not coverage authority.
        state = {**legacy, "schema": "sulde-distill-state-v2", "last_id": summary["processed_id"],
                 "scan_id": summary["scan_id"], "jobs": summary["jobs"],
                 "pending_ranges": summary["pending_ranges"],
                 "coverage": summary["coverage"], "coverage_scope": summary["coverage_scope"],
                 "legacy_coverage_unknown_through": summary["legacy_coverage_unknown_through"], "ts": utc_now()}
        write_state(state_path, state)
        append_log(home, "coverage " + json.dumps(summary, ensure_ascii=False, sort_keys=True))
        return 2 if failures else 0
    except Exception as error:
        # Errors report processing failure; they never broaden business authority.
        append_log(home, f"failure: {type(error).__name__}; durable queue retained")
        print(f"auto-distill: processing failed ({type(error).__name__})", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
