#!/usr/bin/env python3
"""Newline-delimited stdio MCP server for the local Sulde knowledge base."""

from __future__ import annotations

from contextlib import redirect_stdout
import hashlib
import json
import os
import sqlite3
import stat
import subprocess
import sys
sys.dont_write_bytecode = True
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[2]
try:
    from sulde.loader import load_module as _load_module
    from sulde.paths import kb_home, launcher_home
except ImportError:
    if str(_REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT))
    from sulde.loader import load_module as _load_module
    from sulde.paths import kb_home, launcher_home


PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "sulde-kb"
SERVER_VERSION = "0.3.0"
READ_FRAME_BYTES = 65536
TOOL_NAMES = frozenset({"engineering_query", "engineering_record", "kb_status", "kb_search",
                       "kb_get", "kb_ingest", "kb_ingest_status", "kb_related", "memory_search", "memory_annotate", "memory_graph", "event_observe"})
CONTAINERS = ["anti-patterns", "platform-kb", "tech-docs", "case-studies", "work-model"]
PLATFORMS = ["android", "ios", "flutter", "harmonyos", "web", "cross", "none"]
SCRIPT_DIR = _REPO_ROOT / "scripts" / "kb"
KB_INDEX_DIR = Path(__file__).resolve().parents[1] / "kb-index"
_DIRECT_RUNTIMES: dict[str, Any] = {}


def _ensure_search_dir(directory: Path) -> None:
    text = str(directory)
    if text not in sys.path:
        sys.path.append(text)


class LazyRuntime:
    """Load code only for the requested capability, never at server startup."""
    def __init__(self, path: Path):
        self.path = path
        self.loaded = None

    def __getattr__(self, name: str):
        if self.loaded is None:
            _ensure_search_dir(SCRIPT_DIR)
            self.loaded = _load_module(self.path, name=self.path.stem)
        return getattr(self.loaded, name)


memory_annotation = LazyRuntime(SCRIPT_DIR / "memory_annotation.py")
ingest_contract = LazyRuntime(KB_INDEX_DIR / "ingest_contract.py")
_storage = LazyRuntime(KB_INDEX_DIR / "storage.py")

host_capabilities = LazyRuntime(SCRIPT_DIR / "host_capabilities.py")


def record_observation(**kwargs):
    return host_capabilities.record_mcp_initialize(**kwargs) if kwargs.get("hook_event") == "MCPInitialize" and "provenance" not in kwargs else host_capabilities.record_observation(**kwargs)

event_observer = LazyRuntime(SCRIPT_DIR / "event_observer.py")
event_query = LazyRuntime(SCRIPT_DIR / "event_query.py")
_event_contract = LazyRuntime(SCRIPT_DIR / "event_contract.py")


def collect_snapshot(*args, **kwargs):
    return event_observer.collect_snapshot(*args, **kwargs)

status_snapshot = LazyRuntime(SCRIPT_DIR / "sulde_status_snapshot.py")

kb_cli = LazyRuntime(_REPO_ROOT / "hooks" / "lib" / "kb_cli.py")


def _force_cli_backend() -> bool:
    return os.environ.get("SULDE_MCP_FORCE_CLI", "").strip().lower() in {
        "1", "true", "yes", "on"
    }


def _direct_runtime(name: str) -> Any:
    cached = _DIRECT_RUNTIMES.get(name)
    if cached is not None:
        return cached
    _ensure_search_dir(KB_INDEX_DIR)
    loaded = _load_module(KB_INDEX_DIR / f"{name}.py", name=name)
    _DIRECT_RUNTIMES[name] = loaded
    return loaded


def repo_root() -> Path:
    return _REPO_ROOT


def _connection_bytes(path: Path, limit: int) -> bytes:
    if path.is_symlink():
        raise ValueError("connection source is a symlink")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise ValueError("connection source is not bounded regular data")
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("connection source grew beyond limit")
    return raw


def _connection_source(root: Path) -> str:
    sources = {}
    for name in ("tools/kb-mcp/server.py", "scripts/kb/engineering_entry.py", "scripts/kb/engineering_contract.py",
                 "scripts/kb/platform_runtime.py"):
        sources[name] = hashlib.sha256(_connection_bytes(root / name, 256 * 1024)).hexdigest()
    return hashlib.sha256(json.dumps(sources, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


# This is the source snapshot at process start, not the host's cached tool list
# or proof that every optional module has loaded. Published runtimes are immutable.
try:
    _STARTED_SOURCE = _connection_source(repo_root())
except (OSError, ValueError):
    _STARTED_SOURCE = None


def _query_cli_argv(home: Path | None = None) -> list[str]:
    """Resolve the explicit query alternative without sampling a deployment."""
    try:
        return [str(launcher_home(home if home is not None else kb_home()) / "bin/sulde-kb-mcp"), "--engineering-query"]
    except (OSError, ValueError, RuntimeError):
        return []


def connection_observation() -> dict:
    """Explicit describe only: no reload, reconnect, scan, write or tool replay."""
    value = {"scope": "mcp-startup-and-installed-engineering-sources",
             "source_state": "unknown", "started_source_sha256": _STARTED_SOURCE,
             "installed_source_sha256": None, "host_catalog": "unverified",
             "automatic_reconnect": False, "automatic_replay": False,
             "refresh": "host_scoped_reconnect_and_rediscover_if_supported",
             "read_only_cli_argv": []}
    try:
        home = kb_home()
        value["read_only_cli_argv"] = _query_cli_argv(home)
    except (OSError, ValueError, RuntimeError):
        return value
    if not value["read_only_cli_argv"]:
        return value
    try:
        manifest = home / "deployment-generation.json"
        raw = _connection_bytes(manifest, 65536)
        installed = json.loads(raw)
        if (type(installed) is not dict or installed.get("status") != "generation_verified"
                or type(installed.get("runtime_root")) is not str
                or not 0 < len(installed["runtime_root"]) <= 4096
                or not Path(installed["runtime_root"]).is_absolute() or _STARTED_SOURCE is None):
            return value
        fingerprint = _connection_source(Path(installed["runtime_root"]))
        if _connection_bytes(manifest, 65536) != raw:
            return value
        value.update(installed_source_sha256=fingerprint,
                     source_state="matching" if fingerprint == _STARTED_SOURCE else "changed")
    except (OSError, ValueError, TypeError, RecursionError):
        pass  # Observation failure never turns a usable connection into a failure.
    return value


def tool_definitions() -> list[dict[str, Any]]:
    _ensure_search_dir(SCRIPT_DIR)
    from engineering_contract import QUERY_OPERATIONS, RECORD_OPERATIONS
    from_engineering = []
    for action, operations in (("query", QUERY_OPERATIONS), ("record", RECORD_OPERATIONS)):
        from_engineering.append({"name": "engineering_" + action,
            "description": ("Bounded read-only engineering query; no active state writes. "
                            "Use describe without root for runtime capabilities; it does not inspect a project. "
                            "Other queries require an explicitly configured project root." if action == "query"
                            else "Explicit engineering record; writes task-local artifacts, not business data.")
                           + " No business authorization or execution.",
            "inputSchema": {"type": "object", "properties": {
                "operation": {"type": "string", "enum": list(operations)}, "root": {"type": "string"},
                "parameters": {"type": "object"}}, "required": ["operation"], "additionalProperties": False}})
    CORRELATION_KEYS = _event_contract.CORRELATION_KEYS
    DOMAINS = _event_contract.DOMAINS
    return from_engineering + [
        {
            "name": "kb_status",
            "description": (
                "读取 Sulde 后台发布的有界健康快照；返回快照年龄和当前就绪摘要。"
                "深度事件、效果债务和调度诊断应显式运行 doctor，不进入 MCP 成功热路径。"
            ),
            "inputSchema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        },
        {
            "name": "kb_search",
            "description": (
                "在制定实现方案前、排查报错或异常行为时查询 Sulde 工程知识库。"
                "请用症状式查询词描述现象；命中后再用 kb_get 读取原文全文，"
                "不要只凭摘要采取行动。"
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "症状式查询词"},
                    "top_k": {"type": "integer", "default": 5, "minimum": 1, "maximum": 50},
                    "container": {"type": "string", "enum": CONTAINERS},
                    "platform": {"type": "string", "enum": PLATFORMS},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
        {
            "name": "kb_get",
            "description": (
                "按 kb_search 返回的 doc_id 读取知识原文全文。用于在采纳报错排查、"
                "已知坑或实现方案建议前核对完整依据。"
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "doc_id": {"type": "string", "description": "稳定唯一的知识文档 ID"},
                    "revision": {"type": "integer", "minimum": 1, "description": "可选历史修订；省略读取当前版本"}
                },
                "required": ["doc_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "kb_ingest",
            "description": (
                "将已获用户授权、完成审阅的知识正文提交到服务配置的共享 kb.db。"
                "无需项目进程直接写共享目录。每批 1..100 篇、单篇最多 1,000,000 UTF-8 字节，"
                "整个 JSON 请求最多 8 MiB。支持 dry_run；原文、历史和索引同事务提交。"
                "同内容重复提交不增加版本；更新须 expected_sha256。"
                "服务需具有目标目录的宿主写权限。报错或响应丢失时先用 kb_get 核对，禁止盲重试；"
                "不自动切换写入入口，也不以 Sulde 历史记录阻止后续操作。"
            ),
            "inputSchema": ingest_contract.input_schema(),
            "annotations": {"readOnlyHint": False, "destructiveHint": False,
                            "idempotentHint": True, "openWorldHint": False},
        },
        {
            "name": "kb_ingest_status",
            "description": "按op_key只读核对发布回执，不重放写入；原稿可按revision读取历史。",
            "inputSchema": {"type": "object", "properties": {"op_key": {"type": "string", "minLength": 1, "maxLength": 128}},
                            "required": ["op_key"], "additionalProperties": False},
            "annotations": {"readOnlyHint": True, "openWorldHint": False},
        },
        {
            "name": "kb_related",
            "description": "按 frontmatter related 确定性边查询一跳关联知识。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "doc_id": {"type": "string", "description": "稳定唯一的知识文档 ID"},
                    "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 50},
                },
                "required": ["doc_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": "memory_search",
            "description": "检索本地原始会话记忆，含来源宿主、会话、时间、项目、角色与原文。结果是历史陈述，非独立验证；采纳前回查当前来源，未命中不证明能力不存在。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "要召回的历史主题或原文"},
                    "project": {"type": "string", "description": "优先返回的项目显示名；Git 项目使用主仓库名称。不是严格过滤或授权身份"},
                    "scope_projects": {"type": "array", "items": {"type": "string", "minLength": 1}, "minItems": 1, "maxItems": 32, "description": "显式候选范围；非授权身份"},
                    "session_id": {"type": "string", "description": "可选的当前宿主限定会话标识，如 codex:<id>；仅声明比较，非身份认证或授权。省略时不判断同会话"},
                    "limit": {"type": "integer", "default": 5, "minimum": 1, "maximum": 50},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
        {
            "name": "memory_annotate",
            "description": "批量写入 Claude/Codex 已抽取的记忆实体与关系边。",
            "inputSchema": memory_annotation.input_schema(),
        },
        {
            "name": "memory_graph",
            "description": "只读查询记忆关系声明；可显式按来源项目过滤，结果不是默认事实。",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "entity": {"type": "string"},
                    "project": {"type": "string", "minLength": 1},
                    "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 50},
                },
                "required": ["entity"],
                "additionalProperties": False,
            },
        },
        {
            "name": "event_observe",
            "description": (
                "有界只读查询 Sulde 已声明事件源的脱敏投影；coverage 披露未覆盖来源与预算。"
                "Hook SQLite 不在此入口内，空结果不能证明没有 Hook；历史全局诊断独立返回。"
                "受 local / approved-export / disabled 隐私策略约束；"
                "不会读取 L3 原始 provider payload，不会修改、迁移或修复任何事实源。"
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "domains": {
                        "type": "array",
                        "items": {"type": "string", "enum": sorted(DOMAINS)},
                        "uniqueItems": True,
                    },
                    "providers": {
                        "type": "array",
                        "items": {
                            "type": "string",
                            "enum": ["claude", "codex", "agy", "import", "system", "unknown"],
                        },
                        "uniqueItems": True,
                    },
                    "correlation": {
                        "type": "object",
                        "properties": {
                            key: {"type": "string", "minLength": 1}
                            for key in sorted(CORRELATION_KEYS)
                        },
                        "additionalProperties": False,
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 200,
                        "default": 50,
                    },
                    "include_events": {"type": "boolean", "default": False},
                    "include_sources": {"type": "boolean", "default": False},
                    "source_offset": {"type": "integer", "minimum": 0, "default": 0},
                },
                "additionalProperties": False,
            },
        },
    ]


def rpc_result(request_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def rpc_error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    # Early error paths have not necessarily validated the request identity.
    if type(request_id) not in (str, int, type(None)):
        request_id = None
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message},
    }


def tool_result(value: Any) -> dict[str, Any]:
    return {
        "content": [
            {"type": "text", "text": json.dumps(value, ensure_ascii=False)}
        ]
    }


def tool_error(message: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": message}], "isError": True}


def storage_request(function):
    """This stdio server executes calls sequentially; bind direct and CLI reads."""
    from functools import wraps
    @wraps(function)
    def bound(arguments):
        previous = os.environ.get("SULDE_STORAGE_EXPECTED")
        try:
            target = _storage.resolve(kb_home())
            os.environ["SULDE_STORAGE_EXPECTED"] = json.dumps(_storage.request_identity(target))
            return function(arguments)
        except Exception as error:
            return tool_error(f"storage request unavailable ({type(error).__name__}); no backend fallback")
        finally:
            if previous is None:
                os.environ.pop("SULDE_STORAGE_EXPECTED",None)
            else:
                os.environ["SULDE_STORAGE_EXPECTED"] = previous
    return bound


@storage_request
def kb_ingest(arguments: Any) -> dict[str, Any]:
    """One write attempt using only the service's configured destination."""
    database = (kb_home() / "kb.db").resolve()

    def failed(code: str, error: Exception, commit_status: str) -> dict[str, Any]:
        return {**tool_result({
            "schema": "sulde-kb-ingest-result-v1", "database": str(database),
            "error": code, "detail": str(error)[:2000], "error_type": type(error).__name__,
            "commit_status": commit_status, "automatic_retry": False,
            "next_step": ("Correct the request or service configuration."
                          if commit_status == "not_started" else
                          "Read submitted doc_ids with kb_get before another write; do not blindly retry."),
        }), "isError": True}

    try:
        payload, dry_run = ingest_contract.normalize_arguments(arguments)
    except (ValueError, TypeError, UnicodeError) as error:
        return failed("invalid_arguments", error, "not_started")
    try:
        # Third-party imports/model logs cannot contaminate the JSON-RPC stream.
        with redirect_stdout(sys.stderr):
            runtime = _direct_runtime("build")
    except Exception as error:
        return failed("backend_unavailable", error, "not_started")
    try:
        with redirect_stdout(sys.stderr):
            result = runtime.build_index(repo_root(), path=database, payload=payload,
                                         dry_run=dry_run, require_existing=True,
                                         **({"op_key": arguments["op_key"]} if "op_key" in arguments else {}))
        return tool_result({"schema": "sulde-kb-ingest-result-v1", **result})
    except Exception as error:
        # Never replay through CLI after entering the writer, even when the
        # commit outcome is unknown. Errors are local to this call, not a lock.
        return failed("ingest_failed", error, "not_started" if dry_run else "unverified")


@storage_request
def kb_ingest_status(arguments: Any) -> dict[str, Any]:
    if (not isinstance(arguments, dict) or set(arguments) != {"op_key"}
            or not isinstance(arguments["op_key"], str) or not 1 <= len(arguments["op_key"]) <= 128):
        return tool_error("kb_ingest_status needs one bounded op_key")
    try:
        with redirect_stdout(sys.stderr):
            result = _direct_runtime("document_store").op_status(kb_home()/"kb.db", arguments["op_key"])
        return tool_result(result)
    except Exception as error:
        return {**tool_result({"state": "unavailable", "op_key": arguments["op_key"],
                             "error_type": type(error).__name__, "automatic_retry": False}), "isError": True}


def run_cli_json(
    tool_name: str,
    subcommand: str,
    arguments: list[str],
    *,
    timeout: float,
    expected_type: type,
    expected_label: str,
) -> tuple[Any, dict[str, Any] | None]:
    result = kb_cli.run_cli(
        repo_root(),
        kb_home(),
        subcommand,
        arguments,
        timeout=timeout,
    )
    if not result.ok:
        detail = (
            result.stderr.strip()
            or result.stdout.strip()
            or result.detail
            or result.status
        )
        if result.returncode is not None:
            return None, tool_error(
                f"{tool_name} backend failed (exit {result.returncode}): {detail}"
            )
        return None, tool_error(f"{tool_name} backend unavailable: {detail}")
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None, tool_error(f"{tool_name} backend returned invalid JSON")
    if not isinstance(payload, expected_type):
        return None, tool_error(
            f"{tool_name} backend returned a non-{expected_label} result"
        )
    return payload, None


def validate_search_arguments(arguments: Any) -> tuple[str, int, str | None, str | None]:
    if not isinstance(arguments, dict):
        raise ValueError("kb_search arguments must be an object")
    query = arguments.get("query")
    if not isinstance(query, str) or not query.strip():
        raise ValueError("kb_search query must be a non-empty string")
    top_k = arguments.get("top_k", 5)
    if isinstance(top_k, bool) or not isinstance(top_k, int) or not 1 <= top_k <= 50:
        raise ValueError("kb_search top_k must be an integer between 1 and 50")
    container = arguments.get("container")
    platform = arguments.get("platform")
    if container is not None and container not in CONTAINERS:
        raise ValueError("kb_search container is not a controlled value")
    if platform is not None and platform not in PLATFORMS:
        raise ValueError("kb_search platform is not a controlled value")
    return query.strip(), top_k, container, platform


@storage_request
def kb_search(arguments: Any) -> dict[str, Any]:
    try:
        query, top_k, container, platform = validate_search_arguments(arguments)
    except ValueError as error:
        return tool_error(str(error))
    if not _force_cli_backend():
        try:
            results = _direct_runtime("search").search_results(
                query,
                limit=top_k,
                container=container,
                platform=platform,
            )
            return tool_result(results)
        except Exception as error:
            print(
                f"sulde-kb direct search unavailable; using CLI fallback: {type(error).__name__}",
                file=sys.stderr,
            )
    cli_arguments = [
        query,
        "-k",
        str(top_k),
        "--json",
    ]
    if container:
        cli_arguments.extend(["--container", container])
    if platform:
        cli_arguments.extend(["--platform", platform])
    results, error = run_cli_json(
        "kb_search",
        "search",
        cli_arguments,
        timeout=10,
        expected_type=list,
        expected_label="array",
    )
    if error is not None:
        return error
    return tool_result(results)


def kb_status(arguments: Any) -> dict[str, Any]:
    if not isinstance(arguments, dict) or arguments:
        return tool_error("kb_status takes no arguments")
    try:
        with redirect_stdout(sys.stderr):
            storage = _direct_runtime("storage")
            target = storage.resolve(kb_home())
            if target.backend == "postgres":
                connection = storage.connect_pg(target, readonly=True)
                try:
                    docs = connection.execute("SELECT count(*) AS n FROM knowledge.knowledge_documents").fetchone()["n"]
                    meta = {r["key"]: r["value"] for r in connection.execute("SELECT * FROM knowledge.meta")}
                    ready = meta.get("knowledge_indexed_revision", "0") == meta.get("knowledge_revision")
                    return tool_result({**target.describe(), "status": "ready" if ready else "degraded", "ok": ready,
                                        "authority": "knowledge_database", "documents": docs, "knowledge_revision": meta.get("knowledge_revision")})
                finally:
                    connection.close()
    except Exception as error:
        return {**tool_result({"status": "degraded", "ok": False, "storage_error": type(error).__name__, "automatic_fallback": False}), "isError": True}
    snapshot = status_snapshot.read_snapshot(kb_home())
    ready = bool(
        snapshot.get("snapshot_status") == "fresh"
        and snapshot.get("healthy") is True
    )
    return tool_result(
        {
            "schema": "sulde-kb-status-readiness-v1",
            "status": "ready" if ready else "degraded",
            "ok": ready,
            "warn": not ready,
            "authority": "bounded_background_status_snapshot",
            **snapshot,
        }
    )


@storage_request
def kb_get(arguments: Any) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        return tool_error("kb_get arguments must be an object")
    doc_id = arguments.get("doc_id")
    if not isinstance(doc_id, str) or not doc_id.strip():
        return tool_error("kb_get doc_id must be a non-empty string")
    root = repo_root()
    database = kb_home() / "kb.db"
    revision = arguments.get("revision")
    if revision is not None and (type(revision) is not int or revision < 1):
        return tool_error("kb_get revision must be a positive integer")
    try:
        storage = _direct_runtime("storage")
        target = storage.resolve(kb_home())
        if target.backend == "sqlite" and not database.is_file():
            return tool_error("KB index database not found; run kb-index build first")
        stored = _direct_runtime("document_store").read_document(database, doc_id.strip(), **({"revision": revision} if revision is not None else {}))
        if stored is not None:
            return tool_result(stored)
    except Exception as error:
        return tool_error(f"kb_get original read failed: {error}")
    if revision is not None:
        return tool_error("legacy index has no historical originals")
    try:
        connection = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            """
            SELECT doc_id, title, container, platform, source_path
            FROM chunks WHERE doc_id = ? ORDER BY chunk_id LIMIT 1
            """,
            (doc_id.strip(),),
        ).fetchone()
        connection.close()
    except sqlite3.Error as error:
        return tool_error(f"kb_get database error: {error}")
    if row is None:
        return tool_error(f"kb_get doc_id not found: {doc_id.strip()}")
    try:
        source = (root / row["source_path"]).resolve(strict=True)
        source.relative_to(root.resolve())
        content = source.read_text(encoding="utf-8")
        with sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True) as check:
            digest = check.execute("SELECT sha256 FROM manifest WHERE path=?", (row["source_path"],)).fetchone()
        if digest is None or _direct_runtime("document_store").document_sha256(content.encode("utf-8")) != digest[0]:
            raise ValueError("legacy source digest differs from indexed knowledge")
    except (OSError, UnicodeError, ValueError) as error:
        return tool_error(f"kb_get source read failed: {error}")
    return tool_result(
        {
            "doc_id": row["doc_id"],
            "container": row["container"],
            "platform": row["platform"],
            "title": row["title"],
            "source_path": row["source_path"],
            "content": content,
        }
    )


@storage_request
def kb_related(arguments: Any) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        return tool_error("kb_related arguments must be an object")
    doc_id = arguments.get("doc_id")
    if not isinstance(doc_id, str) or not doc_id.strip():
        return tool_error("kb_related doc_id must be a non-empty string")
    limit = arguments.get("limit", 10)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 50:
        return tool_error("kb_related limit must be an integer between 1 and 50")
    if not _force_cli_backend():
        try:
            return tool_result(
                _direct_runtime("search").related_results(doc_id.strip(), limit)
            )
        except Exception as error:
            print(
                f"sulde-kb direct related unavailable; using CLI fallback: {type(error).__name__}",
                file=sys.stderr,
            )
    results, error = run_cli_json(
        "kb_related",
        "related",
        [
            doc_id.strip(),
            "-k",
            str(limit),
            "--json",
        ],
        timeout=10,
        expected_type=list,
        expected_label="array",
    )
    if error is not None:
        return error
    return tool_result(results)


@storage_request
def memory_search(arguments: Any) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        return tool_error("memory_search arguments must be an object")
    query = arguments.get("query")
    if not isinstance(query, str) or not query.strip():
        return tool_error("memory_search query must be a non-empty string")
    project = arguments.get("project")
    if project is not None and (not isinstance(project, str) or not project.strip()):
        return tool_error("memory_search project must be a non-empty string")
    session_id = arguments.get("session_id")
    if session_id is not None and (not isinstance(session_id, str) or not session_id.strip()):
        return tool_error("memory_search session_id must be a non-empty string")
    scope_projects = arguments.get("scope_projects")
    if scope_projects is not None and (not isinstance(scope_projects,list) or not 1 <= len(scope_projects) <= 32
                                       or any(not isinstance(p,str) or not p.strip() for p in scope_projects)):
        return tool_error("scope_projects must contain 1..32 project names")
    limit = arguments.get("limit", 5)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 50:
        return tool_error("memory_search limit must be an integer between 1 and 50")
    if not _force_cli_backend():
        connection = None
        try:
            memory = _direct_runtime("memory")
            connection = memory.connect_readonly()
            results = memory.search_memory(
                query.strip(),
                project=project.strip() if project else None,
                session_id=session_id.strip() if session_id else None,
                limit=limit,
                connection=connection,
                embed_pending_entries=False,
                **({"scope_projects": scope_projects} if scope_projects is not None else {}),
            )
            return tool_result(results)
        except Exception as error:
            print(
                f"sulde-kb direct memory search unavailable; using CLI fallback: {type(error).__name__}",
                file=sys.stderr,
            )
        finally:
            if connection is not None:
                connection.close()
    cli_arguments = [
        query.strip(),
        "-k",
        str(limit),
        "--json",
    ]
    if project:
        cli_arguments.extend(["--project", project.strip()])
    if session_id:
        cli_arguments.extend(["--session-id", session_id.strip()])
    for scope in scope_projects or []:
        cli_arguments.extend(["--scope-project", scope])
    results, error = run_cli_json(
        "memory_search",
        "mem-search",
        cli_arguments,
        timeout=120,
        expected_type=list,
        expected_label="array",
    )
    if error is not None:
        return error
    return tool_result(results)


@storage_request
def memory_annotate(arguments: Any) -> dict[str, Any]:
    try:
        memory_annotation.normalize(arguments, bounded=True)
    except (ValueError, TypeError) as error:
        return tool_error(f"memory_annotation_invalid: {error}")
    if not _force_cli_backend():
        try:
            memory = _direct_runtime("memory")
        except (ImportError, FileNotFoundError) as error:
            # Nothing has entered the writer. A compatibility backend is safe.
            print(
                f"sulde-kb direct memory annotate unavailable; using CLI fallback: {type(error).__name__}",
                file=sys.stderr,
            )
        else:
            connection = None
            try:
                connection = memory.connect()
                return tool_result(memory.annotate_memory(connection, arguments))
            except ValueError as error:
                return tool_error(f"{getattr(error, 'code', 'memory_annotation_invalid')}: {error}")
            except Exception as error:
                # A writer/commit may have been reached. Never repeat the write
                # through another transport; the independent verifier owns recovery.
                return tool_error(f"memory_annotation_unverified: {type(error).__name__}; independent read required")
            finally:
                if connection is not None:
                    connection.close()
    result, error = run_cli_json(
        "memory_annotate",
        "mem-annotate",
        ["--json", json.dumps(arguments, ensure_ascii=False)],
        timeout=10,
        expected_type=dict,
        expected_label="object",
    )
    if error is not None:
        return error
    return tool_result(result)


@storage_request
def memory_graph(arguments: Any) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        return tool_error("memory_graph arguments must be an object")
    entity = arguments.get("entity")
    if not isinstance(entity, str) or not entity.strip():
        return tool_error("memory_graph entity must be a non-empty string")
    project = arguments.get("project")
    if project is not None and (not isinstance(project, str) or not project.strip()):
        return tool_error("memory_graph project must be a non-empty string")
    limit = arguments.get("limit", 10)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 50:
        return tool_error("memory_graph limit must be an integer between 1 and 50")
    if not _force_cli_backend():
        connection = None
        try:
            memory = _direct_runtime("memory")
            connection = memory.connect_readonly()
            return tool_result(memory.memory_graph(connection, entity.strip(), limit=limit,
                                                   project=project.strip() if project else None))
        except Exception as error:
            print(
                f"sulde-kb direct memory graph unavailable; using CLI fallback: {type(error).__name__}",
                file=sys.stderr,
            )
        finally:
            if connection is not None:
                connection.close()
    results, error = run_cli_json(
        "memory_graph",
        "mem-graph",
        [
            entity.strip(),
            "-k",
            str(limit),
        ] + (["--project", project.strip()] if project else []),
        timeout=10,
        expected_type=list,
        expected_label="array",
    )
    if error is not None:
        return error
    return tool_result(results)


def event_observe(arguments: Any) -> dict[str, Any]:
    DOMAINS = _event_contract.DOMAINS
    CORRELATION_KEYS = _event_contract.CORRELATION_KEYS
    if not isinstance(arguments, dict):
        return tool_error("event_observe arguments must be an object")
    allowed = {"domains", "providers", "correlation", "limit", "include_events", "include_sources", "source_offset"}
    if set(arguments) - allowed:
        return tool_error("event_observe received unknown arguments")
    domains = arguments.get("domains", [])
    providers = arguments.get("providers", [])
    correlation = arguments.get("correlation", {})
    limit = arguments.get("limit", 50)
    include_events = arguments.get("include_events", False)
    include_sources = arguments.get("include_sources", False)
    source_offset = arguments.get("source_offset", 0)
    if not isinstance(domains, list) or any(domain not in DOMAINS for domain in domains):
        return tool_error("event_observe domains must contain controlled values")
    if not isinstance(providers, list) or any(
        provider not in {"claude", "codex", "agy", "import", "system", "unknown"}
        for provider in providers
    ):
        return tool_error("event_observe providers must contain controlled values")
    if not isinstance(correlation, dict) or set(correlation) - CORRELATION_KEYS:
        return tool_error("event_observe correlation contains an unknown key")
    if any(not isinstance(value, str) or not value.strip() for value in correlation.values()):
        return tool_error("event_observe correlation values must be non-empty strings")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
        return tool_error("event_observe limit must be an integer between 1 and 200")
    if not isinstance(include_events, bool):
        return tool_error("event_observe include_events must be a boolean")
    if not isinstance(include_sources, bool):
        return tool_error("event_observe include_sources must be a boolean")
    if type(source_offset) is not int or source_offset < 0:
        return tool_error("event_observe source_offset must be a nonnegative integer")
    try:
        result = event_query.collect_query(
            kb_home(),
            domains=domains,
            providers=providers,
            correlations=correlation,
            limit=limit,
            include_events=include_events,
            include_sources=include_sources,
            source_offset=source_offset,
        )
    except (OSError, UnicodeError, ValueError) as error:
        return tool_error(f"event_observe projection failed: {type(error).__name__}")
    return tool_result(result)


def call_tool(params: Any) -> dict[str, Any]:
    if not isinstance(params, dict):
        return tool_error("tools/call params must be an object")
    name = params.get("name")
    arguments = params.get("arguments", {})
    if name in {"engineering_query", "engineering_record"}:
        return engineering_tool(str(name).split("_")[1], arguments)
    if name == "kb_status":
        return kb_status(arguments)
    if name == "kb_search":
        return kb_search(arguments)
    if name == "kb_get":
        return kb_get(arguments)
    if name == "kb_ingest":
        return kb_ingest(arguments)
    if name == "kb_ingest_status":
        return kb_ingest_status(arguments)
    if name == "kb_related":
        return kb_related(arguments)
    if name == "memory_search":
        return memory_search(arguments)
    if name == "memory_annotate":
        return memory_annotate(arguments)
    if name == "memory_graph":
        return memory_graph(arguments)
    if name == "event_observe":
        return event_observe(arguments)
    return tool_error(f"unknown tool: {name}")


def validate_engineering_arguments(action: str, arguments: Any) -> None:
    _ensure_search_dir(SCRIPT_DIR)
    from engineering_contract import QUERY_OPERATIONS, RECORD_OPERATIONS
    operations = QUERY_OPERATIONS if action == "query" else RECORD_OPERATIONS
    if (type(arguments) is not dict or set(arguments) - {"operation", "root", "parameters"}
            or type(arguments.get("operation")) is not str or arguments["operation"] not in operations
            or type(arguments.get("parameters", {})) is not dict
            or "root" in arguments and (type(arguments["root"]) is not str
                or not arguments["root"] or len(arguments["root"]) > 4096 or "\0" in arguments["root"])):
        raise ValueError("invalid engineering arguments")


def engineering_tool(action: str, arguments: Any) -> dict[str, Any]:
    try:
        validate_engineering_arguments(action, arguments)
    except ValueError:
        return tool_error("invalid engineering arguments")
    from engineering_entry import safe_evaluate
    operation = arguments["operation"]

    def root_error(reason: str, message: str) -> dict:
        if action != "query":
            return tool_error(message)  # No record/write recovery route.
        return {**tool_result({"schema": "sulde-engineering-error-v1", "status": "unavailable",
            "action": action, "operation": operation, "reason": reason, "message": message,
            "persisted": False, "business_authority": False, "automatic_replay": False,
            "recovery": "authorized-read-only-cli-or-source",
            "recovery_scope": "existing-project-read-authorization-and-native-permissions",
            "read_only_cli_argv": _query_cli_argv()}), "isError": True}

    root = None
    # Declaration-only describe never opens caller roots. Task usage follows
    # the same configured-root boundary as every other project observation.
    parameters = arguments.get("parameters", {})
    declaration = (action == "query" and operation == "describe"
                   and (not parameters or set(parameters) == {"guide"}))
    if arguments.get("root") and not declaration:
        requested = Path(arguments["root"]).absolute()
        # Server-launch configuration is the authority boundary; request roots are not.
        configured = os.environ.get("SULDE_ENGINEERING_ROOTS", "[]")
        try:
            roots = json.loads(configured)
            if not isinstance(roots, list) or not all(isinstance(p, str) for p in roots):
                raise ValueError("invalid roots")
            if str(requested) not in {str(Path(p).absolute()) for p in roots}:
                return root_error("project_root_not_configured", "project root not explicitly configured for this server")
        except (ValueError, TypeError):
            return root_error("engineering_root_configuration_unavailable", "engineering root configuration unavailable")
        root = requested
    result = safe_evaluate(action, operation, arguments.get("parameters", {}), root=root)
    if action == "query" and operation == "describe" and "payload" in result:
        # Transport state is not part of the core engineering source proof.
        result["payload"]["connection"] = connection_observation()
    return {**tool_result(result), "isError": result.get("schema") == "sulde-engineering-error-v1"}


def _observe_initialize(message: dict[str, Any]) -> None:
    """Record only a provider-identifiable MCP boundary; never affect RPC."""
    try:
        provider = str(os.environ.get("SULDE_HOST_PROVIDER") or "").strip().lower()
        # clientInfo is a peer's declaration, never the launcher's observed host.
        # Generic callers still use engineering tools; the legacy observation
        # schema is not extended by disguising their identity as a built-in host.
        if provider in {"claude", "codex", "agy"}:
            record_observation(
                provider=provider,
                hook_event="MCPInitialize",
                source=os.environ.get("SULDE_HOOK_OBSERVATION_SOURCE"),
                home=kb_home(),
            )
    except Exception:
        return


def dispatch(message: Any, state: dict | None = None) -> dict[str, Any] | None:
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        request_id = message.get("id") if isinstance(message, dict) else None
        return rpc_error(request_id, -32600, "Invalid Request")
    if not isinstance(message.get("method"), str) or ("id" in message and type(message["id"]) not in (str, int, type(None))):
        return rpc_error(None, -32600, "Invalid Request")
    if "id" not in message:
        if state is not None and message.get("method") == "notifications/initialized" and state.get("phase") == "initialized":
            state["phase"] = "ready"
        return None
    request_id = message["id"]
    method = message.get("method")
    if method == "initialize":
        if not isinstance(message.get("params", {}), dict):
            return rpc_error(request_id, -32602, "Invalid initialize params")
        if state is not None:
            if state.get("phase", "new") != "new":
                return rpc_error(request_id, -32600, "Already initialized")
            state["phase"] = "initialized"
        if os.environ.get("SULDE_MCP_OBSERVE_INITIALIZE") != "0":
            _observe_initialize(message)
        return rpc_result(
            request_id,
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        )
    if state is not None and state.get("phase") != "ready" and method != "ping":
        return rpc_error(request_id, -32002, "Server not initialized")
    if method == "tools/list":
        return rpc_result(request_id, {"tools": tool_definitions()})
    if method == "tools/call":
        params = message.get("params")
        if (type(params) is not dict or type(params.get("name")) is not str
                or params["name"] not in TOOL_NAMES or type(params.get("arguments", {})) is not dict):
            return rpc_error(request_id, -32602, "Invalid tool name or arguments")
        if params["name"] in {"engineering_query", "engineering_record"}:
            try:
                validate_engineering_arguments(params["name"].split("_")[1], params.get("arguments", {}))
            except ValueError:
                return rpc_error(request_id, -32602, "Invalid engineering arguments")
        return rpc_result(request_id, call_tool(params))
    if method == "ping":
        return rpc_result(request_id, {})
    return rpc_error(request_id, -32601, "Method not found")


def write_message(message: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(message, ensure_ascii=True, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def _bound_json_depth(raw: bytes, limit: int = 1000) -> None:
    """Keep parser work bounded independently of platform C-stack limits."""
    depth, quoted, escaped = 0, False, False
    for byte in raw:
        if quoted:
            if escaped:
                escaped = False
            elif byte == 92:
                escaped = True
            elif byte == 34:
                quoted = False
        elif byte == 34:
            quoted = True
        elif byte in (91, 123):
            depth += 1
            if depth > limit:
                raise ValueError("JSON nesting exceeds parser budget")
        elif byte in (93, 125):
            depth -= 1


def main() -> int:
    state = {"phase": "new"}
    stream = sys.stdin.buffer
    while True:
        # Bound bytes before decoding. A TextIOWrapper may decode a later bad
        # line while filling its buffer, losing even preceding valid requests.
        frame_limit = ingest_contract.MAX_FRAME_BYTES
        raw_line = stream.readline(frame_limit + 1)
        if not raw_line:
            break
        if len(raw_line) > frame_limit:
            while raw_line and not raw_line.endswith(b"\n"):
                raw_line = stream.readline(frame_limit + 1)
            write_message(rpc_error(None, -32600, "Request exceeds byte budget"))
            continue
        if not raw_line.strip():
            continue
        try:
            if not raw_line.endswith(b"\n"):
                raise ValueError("incomplete frame")
            _bound_json_depth(raw_line)
            message = json.loads(raw_line.decode("utf-8", errors="strict"))
        except (ValueError, UnicodeError, RecursionError):
            oversized = len(raw_line) > READ_FRAME_BYTES
            write_message(rpc_error(None, -32600 if oversized else -32700,
                                    "Request exceeds byte budget" if oversized else "Parse error"))
            continue
        if len(raw_line) > READ_FRAME_BYTES and not (
            isinstance(message, dict) and message.get("method") == "tools/call"
            and isinstance(message.get("params"), dict)
            and message["params"].get("name") == "kb_ingest"
        ):
            write_message(rpc_error(None, -32600, "Request exceeds byte budget"))
            continue
        try:
            # Reject escaped lone surrogates and non-JSON numbers without
            # echoing the invalid identity or private request content.
            json.dumps(message, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (ValueError, UnicodeError, RecursionError):
            write_message(rpc_error(None, -32600, "Invalid Request"))
            continue
        try:
            response = dispatch(message, state)
        except Exception as error:  # Protocol loop must survive malformed requests.
            request_id = message.get("id") if isinstance(message, dict) else None
            print(f"sulde-kb internal error: {type(error).__name__}", file=sys.stderr)
            response = rpc_error(request_id, -32603, "Internal error")
        if response is not None:
            write_message(response)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
