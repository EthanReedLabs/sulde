"""Versioned JSON-IPC contract and in-process SQLite FTS5 fast path for memory recall."""

from __future__ import annotations

import argparse, importlib.util, json, math, os, re, secrets, socket, sqlite3, sys, time
from contextlib import closing
from pathlib import Path
from typing import Any, BinaryIO, Mapping, Sequence

_ROOT, _HERE = Path(__file__).resolve().parents[2], Path(__file__).resolve().parent

try:
    from sulde.loader import load_module as _load_module
    from sulde.paths import kb_home as _kb_home
    from sulde.platform import path_guard as _PATH_GUARD
    from sulde.storage import routing as _STORAGE_ROUTING
except ImportError:
    _boot_spec = importlib.util.spec_from_file_location("_sulde_ipc_storage_boot", _ROOT / "tools" / "kb-index" / "storage.py")
    if _boot_spec is None or _boot_spec.loader is None:
        raise
    _boot_mod = importlib.util.module_from_spec(_boot_spec)
    _boot_spec.loader.exec_module(_boot_mod)
    from sulde.loader import load_module as _load_module
    from sulde.paths import kb_home as _kb_home
    from sulde.platform import path_guard as _PATH_GUARD
    from sulde.storage import routing as _STORAGE_ROUTING

_SESSION_IDENTITY = _load_module(_HERE / "session_identity.py", name="_sulde_hook_session_identity")
_MEMORY_SOURCE = _load_module(_HERE / "memory_source.py", name="_sulde_hook_memory_source")
_MEM_RECALL_FILTER = _load_module(_HERE / "mem_recall_filter.py", name="_sulde_hook_mem_recall_filter")
_MEMORY_CURRENT = _load_module(_ROOT / "tools" / "kb-index" / "memory_current.py", name="_sulde_memory_current")

SCHEMA, OP_RECALL = "sulde-mem-recall-ipc-v1", "recall"
MAX_LINE_BYTES, MAX_QUERY_CHARS, MAX_SCOPE_PROJECTS = 64 * 1024, 2000, 32
MAX_LIMIT, MAX_EXCLUDE_RECENT, DEFAULT_BUDGET_MS, MAX_IPC_TIMEOUT_MS = 50, 50, 400, 250
MAX_FTS_TERMS, FTS_CANDIDATE_LIMIT, SMALL_CORPUS_THRESHOLD, SINGLE_TERM_NOISE_CAP = 24, 80, 20, 0.44
VALID_RETRIEVAL_MODES = frozenset({"fast_fts", "ipc_warm", "fallback_cli", "degraded"})
VALID_BACKENDS = frozenset({"sqlite", "postgres", "ipc_warm"})
VALID_MODES = frozenset({"auto", "fast_fts", "ipc_warm", "cli_hybrid"})
_REQ_KEYS = frozenset({"schema", "op", "request_id", "query", "project", "scope_projects", "session_id", "source_host", "limit", "exclude_recent", "current_scope", "budget_ms", "mode"})
_RESP_KEYS = frozenset({"schema", "ok", "request_id", "retrieval_mode", "backend", "latency_ms", "results", "fallback_to_cli", "degraded_reason"})
_ASCII_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{1,63}")
_ASCII_SUB_RE = re.compile(r"[A-Za-z0-9_]{2,48}")
_CJK_RUN_RE = re.compile(r"[\u3400-\u9fff]+")
_EN_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "into", "about", "have", "will",
    "should", "could", "would", "what", "when", "where", "which", "their", "there", "these",
    "those", "your", "ours", "please", "check", "look", "also", "only", "just", "some", "more", "than", "then",
})
_CJK_STOPWORDS = frozenset({
    "问题", "这个", "那个", "一个", "我们", "你们", "他们", "怎么", "如何", "什么", "可以",
    "进行", "需要", "已经", "没有", "是否", "以及", "然后", "因为", "所以", "如果", "一下",
    "当前", "帮我", "请帮", "这里", "那里", "关于", "相关", "情况", "时候", "内容", "方式", "东西", "地方",
})
_CJK_UNI_STOP = frozenset("的了是在和与有不这那我你他也就能都而及或对为把被给从到中上下请看查")


def build_request(
    query: str, *, project: str = "", scope_projects: Sequence[str] | None = None,
    session_id: str = "", source_host: str = "unknown", limit: int = 5,
    exclude_recent: int = 5, current_scope: Mapping[str, Any] | None = None,
    budget_ms: int = DEFAULT_BUDGET_MS, mode: str = "auto", request_id: str | None = None,
) -> dict[str, Any]:
    """Build a canonical sulde-mem-recall-ipc-v1 request dictionary."""
    proj = str(project or "").strip()[:256]
    raw_scope = list(scope_projects) if scope_projects is not None else ([proj] if proj else [])
    dedup_scope = list(dict.fromkeys(str(p).strip() for p in raw_scope if isinstance(p, str) and p.strip()))
    req_id = request_id.strip()[:64] if isinstance(request_id, str) and request_id.strip() else secrets.token_hex(8)
    clean_scope = (
        {k: v.strip() for k in ("project", "task_id", "version") if isinstance(v := current_scope.get(k), str) and v.strip() and len(v.strip()) <= 256}
        if isinstance(current_scope, Mapping) else {}
    )
    return {
        "schema": SCHEMA, "op": OP_RECALL, "request_id": req_id,
        "query": str(query or "")[:MAX_QUERY_CHARS], "project": proj,
        "scope_projects": dedup_scope[:MAX_SCOPE_PROJECTS],
        "session_id": str(session_id or "").strip()[:256],
        "source_host": _SESSION_IDENTITY.normalize_source_host(source_host),
        "limit": max(1, min(int(limit), MAX_LIMIT)),
        "exclude_recent": max(0, min(int(exclude_recent), MAX_EXCLUDE_RECENT)),
        "current_scope": clean_scope, "budget_ms": max(50, min(int(budget_ms), 5000)),
        "mode": mode if mode in VALID_MODES else "auto",
    }

def validate_request(payload: Any) -> dict[str, Any]:
    """Strictly validate an incoming sulde-mem-recall-ipc-v1 request."""
    if not isinstance(payload, Mapping) or set(payload) - _REQ_KEYS or payload.get("schema") != SCHEMA or payload.get("op") != OP_RECALL:
        raise ValueError("invalid request envelope")
    req_id, query = payload.get("request_id"), payload.get("query")
    if not isinstance(req_id, str) or not req_id.strip() or len(req_id) > 64 or not isinstance(query, str) or len(query) > MAX_QUERY_CHARS:
        raise ValueError("invalid request_id or query")
    for key, cap in (("project", 256), ("session_id", 256), ("source_host", 32)):
        if not isinstance(payload.get(key, ""), str) or len(payload.get(key, "")) > cap:
            raise ValueError(f"invalid {key}")
    scope_projects = payload.get("scope_projects", [])
    if not isinstance(scope_projects, list) or len(scope_projects) > MAX_SCOPE_PROJECTS or any(not isinstance(x, str) or not x.strip() or len(x) > 256 for x in scope_projects):
        raise ValueError("invalid scope_projects")
    limit, excl, budget, mode = payload.get("limit", 5), payload.get("exclude_recent", 5), payload.get("budget_ms", DEFAULT_BUDGET_MS), payload.get("mode", "auto")
    if not (type(limit) is int and 1 <= limit <= MAX_LIMIT and type(excl) is int and 0 <= excl <= MAX_EXCLUDE_RECENT and type(budget) is int and 1 <= budget <= 10000 and mode in VALID_MODES):
        raise ValueError("invalid numeric bounds or mode")
    cscope = payload.get("current_scope")
    if cscope is not None and (not isinstance(cscope, Mapping) or set(cscope) - {"project", "task_id", "version"} or any(not isinstance(v, str) or not v.strip() or len(v) > 256 for v in cscope.values())):
        raise ValueError("invalid current_scope")
    return {
        "schema": SCHEMA, "op": OP_RECALL, "request_id": req_id.strip(), "query": query,
        "project": payload.get("project", ""), "scope_projects": list(scope_projects),
        "session_id": payload.get("session_id", ""),
        "source_host": _SESSION_IDENTITY.normalize_source_host(payload.get("source_host", "unknown")),
        "limit": limit, "exclude_recent": excl, "budget_ms": budget, "mode": mode,
        "current_scope": dict(cscope) if isinstance(cscope, Mapping) else {},
    }

def validate_response(payload: Any, *, expected_request_id: str | None = None) -> dict[str, Any]:
    """Strictly validate a sulde-mem-recall-ipc-v1 response."""
    if not isinstance(payload, Mapping) or set(payload) - _RESP_KEYS or payload.get("schema") != SCHEMA or not isinstance(payload.get("ok"), bool):
        raise ValueError("invalid response envelope")
    req_id = payload.get("request_id")
    if not isinstance(req_id, str) or not req_id.strip() or (expected_request_id is not None and req_id != expected_request_id):
        raise ValueError("invalid or mismatched response request_id")
    if payload.get("retrieval_mode") not in VALID_RETRIEVAL_MODES or payload.get("backend") not in VALID_BACKENDS:
        raise ValueError("invalid retrieval_mode or backend")
    latency, reason = payload.get("latency_ms"), payload.get("degraded_reason")
    if isinstance(latency, bool) or not isinstance(latency, (int, float)) or not math.isfinite(latency) or latency < 0:
        raise ValueError("invalid latency_ms")
    if not isinstance(payload.get("fallback_to_cli"), bool) or (reason is not None and (not isinstance(reason, str) or not reason.strip() or len(reason) > 128)):
        raise ValueError("invalid fallback_to_cli or degraded_reason")
    results = payload.get("results")
    if not isinstance(results, list):
        raise ValueError("results must be a list")
    for item in results:
        score = item.get("score") if isinstance(item, Mapping) else None
        if (not isinstance(item, Mapping) or type(item.get("id")) is not int
                or not isinstance(item.get("project"), str) or not isinstance(item.get("content"), str)
                or isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score)):
            raise ValueError("invalid result item schema")
    return dict(payload)

def encode_json_line(payload: Mapping[str, Any]) -> bytes:
    """Serialize a mapping as one bounded UTF-8 NDJSON line."""
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8") + b"\n"
    if len(encoded) > MAX_LINE_BYTES:
        raise ValueError(f"IPC line exceeds {MAX_LINE_BYTES} bytes")
    return encoded

def decode_json_line(raw: bytes | str) -> dict[str, Any]:
    """Decode one bounded UTF-8 NDJSON line into a dict."""
    data = raw.encode("utf-8") if isinstance(raw, str) else raw
    if not isinstance(data, (bytes, bytearray)) or len(data) > MAX_LINE_BYTES:
        raise ValueError("IPC line invalid or exceeds bound")
    text = bytes(data).decode("utf-8").rstrip("\r\n")
    if not text or "\n" in text or "\r" in text:
        raise ValueError("IPC line must be a single non-empty JSON line")
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("IPC payload must be a JSON object")
    return parsed


def _make_response(
    request_id: str, *, ok: bool, retrieval_mode: str, backend: str, started: float,
    results: list[dict[str, Any]] | None = None, fallback_to_cli: bool = False, degraded_reason: str | None = None,
) -> dict[str, Any]:
    return {
        "schema": SCHEMA, "ok": ok, "request_id": request_id, "retrieval_mode": retrieval_mode, "backend": backend,
        "latency_ms": round(max(0.0, (time.perf_counter() - started) * 1000.0), 3),
        "results": results if results is not None else [], "fallback_to_cli": fallback_to_cli, "degraded_reason": degraded_reason,
    }

def _parse_ipc_endpoint(raw: str) -> tuple[str, Any]:
    text = raw.strip()
    if text.startswith(("unix://", "unix:")):
        raw_path = text[7:] if text.startswith("unix://") else text[5:]
        if not raw_path.strip() or _PATH_GUARD.is_reparse_or_symlink(Path(raw_path).expanduser()):
            raise ValueError("invalid unix socket endpoint")
        return "unix", str(Path(raw_path).expanduser())
    host_port = text[6:] if text.startswith("tcp://") else text
    if ":" not in host_port:
        raise ValueError("endpoint must be loopback 127.0.0.1:<port> or unix:<path>")
    host, raw_port = host_port.rsplit(":", 1)
    if host != "127.0.0.1" or not (1 <= int(raw_port) <= 65535):
        raise ValueError("non-loopback IPC endpoint or port out of range")
    return "tcp", ("127.0.0.1", int(raw_port))

def _resolve_ipc_endpoint(home: Path, explicit: str | None = None) -> str | None:
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    if env_val := os.environ.get("SULDE_MEM_IPC_ENDPOINT", "").strip():
        return env_val
    cfg = home / "runtime" / "mem-recall-ipc.json"
    if not cfg.is_file() or _PATH_GUARD.is_reparse_or_symlink(home) or _PATH_GUARD.is_reparse_or_symlink(cfg):
        return None
    try:
        parsed = json.loads(_PATH_GUARD.read_bounded_regular_bytes(cfg, limit=4096, stop_at=home).decode("utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    ep = parsed.get("endpoint") if isinstance(parsed, dict) else None
    return ep.strip() if isinstance(ep, str) and ep.strip() else None

def query_warm_ipc(request: Mapping[str, Any], endpoint: str, *, timeout_ms: int = MAX_IPC_TIMEOUT_MS) -> dict[str, Any]:
    """Query a local loopback TCP or Unix socket sulde-mem-recall-ipc-v1 server."""
    validated, (kind, target) = validate_request(request), _parse_ipc_endpoint(endpoint)
    timeout_sec = max(0.02, min(float(timeout_ms), float(MAX_IPC_TIMEOUT_MS)) / 1000.0)
    wire_req = encode_json_line(validated)
    if kind == "unix" and not hasattr(socket, "AF_UNIX"):
        raise OSError("AF_UNIX unsupported on this platform")
    sock_cm = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) if kind == "unix" else socket.create_connection(target, timeout=timeout_sec)
    with sock_cm as sock:
        sock.settimeout(timeout_sec)
        if kind == "unix":
            sock.connect(target)
        sock.sendall(wire_req)
        chunks, total = [], 0
        while total < MAX_LINE_BYTES and (chunk := sock.recv(min(4096, MAX_LINE_BYTES - total))):
            chunks.append(chunk)
            total += len(chunk)
            if b"\n" in chunk:
                break
    data = b"".join(chunks)
    raw_line = data.split(b"\n", 1)[0] + b"\n" if b"\n" in data else data
    return validate_response(decode_json_line(raw_line), expected_request_id=validated["request_id"])


def build_fts_terms(query: str, *, max_terms: int = MAX_FTS_TERMS) -> list[str]:
    """Zero-dependency tokenizer matching both capture_terms() and jieba-segmented rows."""
    ascii_tokens: list[str] = []
    for raw in _ASCII_TOKEN_RE.findall(query):
        low = raw.lower().strip(".:/-_")
        if len(low) >= 2 and low not in _EN_STOPWORDS:
            ascii_tokens.append(low)
        ascii_tokens.extend(
            sub_low for sub in _ASCII_SUB_RE.findall(raw)
            if len(sub_low := sub.lower().strip("_")) >= 2 and sub_low != low and sub_low not in _EN_STOPWORDS
        )
    ascii_unique = sorted(dict.fromkeys(ascii_tokens), key=lambda t: (-len(t), t))
    bigrams, trigrams, unigrams = [], [], []
    for run in _CJK_RUN_RE.findall(query):
        if len(run) == 1:
            if run not in _CJK_UNI_STOP:
                unigrams.append(run)
            continue
        bigrams.extend(bg for i in range(len(run) - 1) if (bg := run[i : i + 2]) not in _CJK_STOPWORDS)
        trigrams.extend(tg for i in range(len(run) - 2) if (tg := run[i : i + 3]) not in _CJK_STOPWORDS)
    ordered = list(dict.fromkeys([*ascii_unique, *bigrams, *trigrams]))
    if len(ordered) < 4 and unigrams:
        ordered = list(dict.fromkeys([*ordered, *unigrams]))
    return ordered[: max(1, min(max_terms, MAX_FTS_TERMS))]


def build_fts_match_query(terms: Sequence[str]) -> str:
    """Build a safe double-quoted FTS5 OR query expression."""
    return " OR ".join('"' + tok.strip().replace('"', '""') + '"' for tok in terms if isinstance(tok, str) and tok.strip())


def _score_candidate(bm25_raw: float, content: str, role: str, query_terms: Sequence[str], *, total_rows: int) -> float:
    """Calibrated BM25 + coverage score keeping noise < 0.50 and genuine hits 0.55..0.98."""
    matched: list[str] = []
    content_lower = content.lower()
    for term in sorted(query_terms, key=lambda t: (-len(t), t)):
        if term not in content_lower or (not term.isascii() and any(term in prev for prev in matched if not prev.isascii())):
            continue
        matched.append(term)
    if not matched:
        return 0.0
    concept_count = sum(1 for t in query_terms if t.isascii() or len(t) <= 2)
    denom = max(1, min(concept_count or len(query_terms), 5))
    term_coverage = min(1.0, len(matched) / denom)
    abs_bm25 = max(abs(float(bm25_raw)), len(matched) * 2.5) if total_rows < SMALL_CORPUS_THRESHOLD else abs(float(bm25_raw))
    score = 0.55 * (1.0 - math.exp(-abs_bm25 / 6.0)) + 0.45 * term_coverage
    if role == "summary":
        score *= 1.2
    tok0 = matched[0]
    specific_code = tok0.isascii() and (len(tok0) >= 8 or any(ch in tok0 for ch in ("_", ".", "-", "/", ":")))
    if len(matched) == 1 and denom >= 3 and not specific_code:
        score = min(score * 0.75, SINGLE_TERM_NOISE_CAP)
    return round(min(1.0, max(0.0, score)), 6)


def _excluded_ids(conn: sqlite3.Connection, *, session_id: str, source_host: str, exclude_recent: int, current_scope: dict[str, str] | None) -> set[int]:
    excluded: set[int] = set()
    try:
        excluded.update(_MEMORY_CURRENT.exclusions(conn, scope=current_scope or None))
    except (OSError, ValueError, TypeError, sqlite3.Error):
        pass
    norm_sid, sid_host = _SESSION_IDENTITY.normalize_session_identity(session_id, source_host)
    if norm_sid and exclude_recent > 0:
        predicate, params = "session_id = ?", [norm_sid]
        if sid_host in _SESSION_IDENTITY.HOSTS and ":" in norm_sid:
            native_id = norm_sid.split(":", 1)[1]
            predicate = "(session_id IN (?, ?) OR (session_id = ? AND source_host = ?))"
            params = [norm_sid, f"{sid_host}_{native_id}", native_id, sid_host]
        rows = conn.execute(f"SELECT id FROM mem_entries WHERE {predicate} ORDER BY id DESC LIMIT ?", [*params, exclude_recent]).fetchall()
        excluded.update(int(row["id"]) for row in rows)
    return excluded


def _fetch_sources_batch(conn: sqlite3.Connection, entry_ids: Sequence[int]) -> dict[int, tuple[dict[str, Any] | None, bool]]:
    if not entry_ids or conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mem_entry_sources'").fetchone() is None:
        return {}
    placeholders = ",".join("?" for _ in entry_ids)
    out: dict[int, tuple[dict[str, Any] | None, bool]] = {}
    for row in conn.execute(f"SELECT entry_id, source_json FROM mem_entry_sources WHERE entry_id IN ({placeholders})", list(entry_ids)).fetchall():
        eid = int(row["entry_id"])
        try:
            parsed = json.loads(row["source_json"])
            out[eid] = (parsed, False) if isinstance(parsed, dict) else (None, True)
        except (ValueError, TypeError):
            out[eid] = (None, True)
    return out


def _assemble_results(conn: sqlite3.Connection, ranked: Sequence[tuple[float, int, sqlite3.Row]], *, limit: int, norm_sid: str, sid_host: str, current_scope: dict[str, str] | None) -> list[dict[str, Any]]:
    top = list(ranked[: max(limit, 0)])
    if not top:
        return []
    entry_ids = [int(row["id"]) for _, _, row in top]
    try:
        currentness = _MEMORY_CURRENT.read_projection(conn, entry_ids, scope=current_scope or None)
    except (OSError, ValueError, TypeError, sqlite3.Error):
        currentness = {}
    sources_map = _fetch_sources_batch(conn, entry_ids)
    results: list[dict[str, Any]] = []
    for score, _affinity, row in top:
        eid = int(row["id"])
        recalled_sid, recalled_host = _SESSION_IDENTITY.normalize_session_identity(row["session_id"], row["source_host"])
        both_known = sid_host in _SESSION_IDENTITY.HOSTS and recalled_host in _SESSION_IDENTITY.HOSTS
        relation = ("same_session" if recalled_sid == norm_sid else "other_session") if both_known else "not_compared"
        item: dict[str, Any] = {
            "id": eid, "project": str(row["project"]), "session_id": str(row["session_id"]),
            "source_host": str(row["source_host"]), "role": str(row["role"]), "content": str(row["content"]),
            "ts": str(row["ts"]), "score": score, "evidence_status": "historical_statement",
            "session_relation": relation, "cosine": 0.0, "currentness": currentness.get(eid, {}), "retrieval_mode": "fast_fts",
        }
        if eid in sources_map:
            src_dict, is_corrupt = sources_map[eid]
            if src_dict is not None:
                item["source"] = src_dict
            elif is_corrupt:
                item["source_status"] = "corrupt"
        results.append(item)
    return results


def _query_fts_entries(conn: sqlite3.Connection, req: dict[str, Any], total_rows: int) -> list[dict[str, Any]]:
    terms = build_fts_terms(req["query"])
    match_expr = build_fts_match_query(terms)
    if not match_expr:
        return []
    excluded = _excluded_ids(conn, session_id=req["session_id"], source_host=req["source_host"], exclude_recent=req["exclude_recent"], current_scope=req["current_scope"])
    scope_clause, params = "", [match_expr]
    if req["scope_projects"]:
        scope_clause += " AND e.project IN (" + ",".join("?" for _ in req["scope_projects"]) + ")"
        params.extend(req["scope_projects"])
    if excluded:
        scope_clause += " AND e.id NOT IN (" + ",".join("?" for _ in excluded) + ")"
        params.extend(sorted(excluded))
    fts_rows = conn.execute(
        f"SELECT e.id, bm25(mem_fts) AS rank FROM mem_fts JOIN mem_entries e ON e.id = mem_fts.rowid WHERE mem_fts MATCH ?{scope_clause} ORDER BY rank LIMIT {FTS_CANDIDATE_LIMIT}",
        params,
    ).fetchall()
    if not fts_rows:
        return []
    bm25_by_id = {int(r["id"]): float(r["rank"]) for r in fts_rows}
    entries = conn.execute("SELECT * FROM mem_entries WHERE id IN (" + ",".join("?" for _ in bm25_by_id) + ")", list(bm25_by_id)).fetchall()
    ranked = [
        (_score_candidate(bm25_by_id[int(r["id"])], str(r["content"]), str(r["role"]), terms, total_rows=total_rows), 1 if req["project"] and str(r["project"]) == req["project"] else 0, r)
        for r in entries
    ]
    ranked.sort(
        key=lambda item: (
            1 if item[0] >= 0.50 else 0,
            round(
                item[0]
                * float(_MEMORY_SOURCE.recall_value(dict(item[2]))["weight"])
                * _MEM_RECALL_FILTER.compute_memory_rank_multiplier(dict(item[2]), project=req["project"]),
                6,
            ),
            item[1],
            int(item[2]["id"]),
        ),
        reverse=True,
    )
    norm_sid, sid_host = _SESSION_IDENTITY.normalize_session_identity(req["session_id"], req["source_host"])
    return _assemble_results(conn, ranked, limit=req["limit"], norm_sid=norm_sid, sid_host=sid_host, current_scope=req["current_scope"])


def search_sqlite_fast_fts(home: Path, request: Mapping[str, Any]) -> dict[str, Any]:
    """Execute read-only in-process SQLite FTS5/BM25 fast-path memory recall."""
    started, req = time.perf_counter(), validate_request(request)
    req_id, resolved_home = req["request_id"], Path(home).expanduser()
    db_path = resolved_home / "memory.db"
    if _PATH_GUARD.is_reparse_or_symlink(resolved_home) or _PATH_GUARD.is_reparse_or_symlink(db_path):
        return _make_response(req_id, ok=False, retrieval_mode="degraded", backend="sqlite", started=started, degraded_reason="unsafe_symlink_path")
    if not db_path.is_file():
        return _make_response(req_id, ok=False, retrieval_mode="fallback_cli", backend="sqlite", started=started, fallback_to_cli=True, degraded_reason="empty_or_uninitialized")
    try:
        with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON")
            tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name IN ('mem_entries', 'mem_fts')")}
            if tables != {"mem_entries", "mem_fts"}:
                return _make_response(req_id, ok=False, retrieval_mode="fallback_cli", backend="sqlite", started=started, fallback_to_cli=True, degraded_reason="empty_or_uninitialized")
            total_row = conn.execute("SELECT COUNT(*) FROM mem_entries").fetchone()
            total_rows = int(total_row[0]) if total_row else 0
            if total_rows == 0:
                return _make_response(req_id, ok=False, retrieval_mode="fallback_cli", backend="sqlite", started=started, fallback_to_cli=True, degraded_reason="empty_or_uninitialized")
            return _make_response(req_id, ok=True, retrieval_mode="fast_fts", backend="sqlite", started=started, results=_query_fts_entries(conn, req, total_rows))
    except (OSError, sqlite3.Error, ValueError) as error:
        return _make_response(req_id, ok=False, retrieval_mode="degraded", backend="sqlite", started=started, degraded_reason=f"sqlite_error:{type(error).__name__}")


def recall(home: Path, request: Mapping[str, Any], *, endpoint: str | None = None) -> dict[str, Any]:
    """Execute cascaded memory recall: storage routing -> warm IPC -> direct SQLite FTS5."""
    started, req = time.perf_counter(), validate_request(request)
    req_id, resolved_home = req["request_id"], Path(home).expanduser()
    try:
        target = _STORAGE_ROUTING.resolve(resolved_home)
    except (OSError, ValueError, RuntimeError) as error:
        return _make_response(req_id, ok=False, retrieval_mode="degraded", backend="sqlite", started=started, degraded_reason=f"storage_routing:{type(error).__name__}")
    if req["mode"] == "cli_hybrid":
        return _make_response(req_id, ok=False, retrieval_mode="fallback_cli", backend=target.backend, started=started, fallback_to_cli=True, degraded_reason="cli_hybrid_requested")
    resolved_ep = _resolve_ipc_endpoint(resolved_home, explicit=endpoint)
    if resolved_ep is not None and req["mode"] in {"auto", "ipc_warm"}:
        try:
            return query_warm_ipc(req, resolved_ep, timeout_ms=min(int(req["budget_ms"]), MAX_IPC_TIMEOUT_MS))
        except (OSError, ValueError, TimeoutError):
            if req["mode"] == "ipc_warm":
                return _make_response(req_id, ok=False, retrieval_mode="degraded", backend="ipc_warm", started=started, degraded_reason="ipc_warm_unavailable")
    if target.backend == "postgres":
        return _make_response(req_id, ok=False, retrieval_mode="fallback_cli", backend="postgres", started=started, fallback_to_cli=True, degraded_reason="postgres_requires_cli")
    return search_sqlite_fast_fts(resolved_home, req)


def serve_stdio(home: Path, *, stdin: BinaryIO | None = None, stdout: BinaryIO | None = None) -> int:
    """Line-delimited JSON stdin->stdout server implementing sulde-mem-recall-ipc-v1."""
    in_stream = stdin if stdin is not None else sys.stdin.buffer
    out_stream = stdout if stdout is not None else sys.stdout.buffer
    while raw := in_stream.readline(MAX_LINE_BYTES + 1):
        if not raw.strip():
            continue
        started = time.perf_counter()
        try:
            resp = recall(home, validate_request(decode_json_line(raw)))
        except (OSError, UnicodeError, ValueError, RuntimeError) as error:
            resp = _make_response("invalid", ok=False, retrieval_mode="degraded", backend="sqlite", started=started, degraded_reason=f"invalid_request:{type(error).__name__}")
        out_stream.write(encode_json_line(resp))
        out_stream.flush()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serve-stdio", action="store_true", help="Serve NDJSON recall requests on stdin/stdout")
    parser.add_argument("--home", type=Path, help="KB home override")
    args = parser.parse_args()
    if args.serve_stdio:
        return serve_stdio(args.home or _kb_home())
    parser.error("--serve-stdio is required")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
