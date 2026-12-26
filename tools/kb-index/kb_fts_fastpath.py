"""Zero-dependency pure SQLite FTS5 fast path for the local T1.5 KB index."""

from __future__ import annotations

from contextlib import closing
import importlib.util
import math
from pathlib import Path
import re
import sqlite3
import sys
from typing import Any, Sequence

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parent.parent


def _load_by_path(mod_name: str, path: Path) -> Any:
    if (cached := sys.modules.get(mod_name)) is not None:
        return cached
    spec = importlib.util.spec_from_file_location(mod_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(mod_name, None)
        raise
    return module


try:
    from sulde.platform import path_guard as _PATH_GUARD
except ImportError:
    _PATH_GUARD = _load_by_path("_sulde_kb_fts_path_guard", _ROOT / "sulde" / "platform" / "path_guard.py")

if __package__:
    from .search_contract import applicability_for, filter_clause
else:
    try:
        from search_contract import applicability_for, filter_clause
    except ImportError:
        _CONTRACT = _load_by_path("_sulde_kb_fts_search_contract", _HERE / "search_contract.py")
        applicability_for, filter_clause = _CONTRACT.applicability_for, _CONTRACT.filter_clause

MAX_FTS_TERMS, FTS_CANDIDATE_LIMIT, SMALL_CORPUS_THRESHOLD, SINGLE_TERM_NOISE_CAP = 24, 60, 20, 0.44
_ASCII_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{1,63}")
_ASCII_SUB_RE = re.compile(r"[A-Za-z0-9_]{2,48}")
_ASCII_SEP_RE = re.compile(r"[_.:/-]+")
_CJK_RUN_RE = re.compile(r"[\u3400-\u9fff]+")
_EN_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "into", "about", "have",
    "will", "should", "could", "would", "what", "when", "where", "which", "their",
    "there", "these", "those", "your", "ours", "please", "check", "look", "also",
    "only", "just", "some", "more", "than", "then",
})
_CJK_STOPWORDS = frozenset({
    "问题", "这个", "那个", "一个", "我们", "你们", "他们", "怎么", "如何", "什么",
    "可以", "进行", "需要", "已经", "没有", "是否", "以及", "然后", "因为", "所以",
    "如果", "一下", "当前", "帮我", "请帮", "这里", "那里", "关于", "相关", "情况",
    "时候", "内容", "方式", "东西", "地方",
})
_CJK_UNI_STOP = frozenset("的了是在和与有不这那我你他也就能都而及或对为把被给从到中上下请看查")


def build_kb_fts_terms(query: str, *, max_terms: int = MAX_FTS_TERMS) -> list[str]:
    """Zero-dependency ASCII + CJK bigram/trigram tokenizer for chunks_fts."""
    if not isinstance(query, str) or not query.strip():
        return []
    cap = max(1, min(int(max_terms), MAX_FTS_TERMS))
    ascii_tokens: list[str] = []
    for raw in _ASCII_TOKEN_RE.findall(query):
        low = raw.lower().strip(".:/-_")
        if len(low) >= 2 and low not in _EN_STOPWORDS:
            ascii_tokens.append(low)
        ascii_tokens.extend(
            sub_low for sub in _ASCII_SUB_RE.findall(raw)
            if len(sub_low := sub.lower().strip("_")) >= 2 and sub_low != low and sub_low not in _EN_STOPWORDS
        )
    ascii_unique = sorted(dict.fromkeys(ascii_tokens), key=lambda tok: (-len(tok), tok))

    bigrams, trigrams, unigrams = [], [], []
    for run in _CJK_RUN_RE.findall(query):
        if len(run) == 1:
            if run not in _CJK_UNI_STOP:
                unigrams.append(run)
            continue
        bigrams.extend(bg for i in range(len(run) - 1) if (bg := run[i : i + 2]) not in _CJK_STOPWORDS)
        trigrams.extend(tg for i in range(len(run) - 2) if (tg := run[i : i + 3]) not in _CJK_STOPWORDS)

    cjk_unique = list(dict.fromkeys([*bigrams, *trigrams]))
    if ascii_unique and cjk_unique:
        ascii_head = ascii_unique[: max(1, cap // 2)]
        cjk_head = cjk_unique[: max(1, cap - len(ascii_head))]
        ordered = list(dict.fromkeys([*ascii_head, *cjk_head, *ascii_unique, *cjk_unique]))
    else:
        ordered = list(dict.fromkeys([*ascii_unique, *cjk_unique]))
    if len(ordered) < 4 and unigrams:
        ordered = list(dict.fromkeys([*ordered, *unigrams]))
    return ordered[:cap]


def build_kb_fts_match_query(terms: Sequence[str]) -> str:
    """Build a safe double-quoted FTS5 OR query expression."""
    return " OR ".join(
        '"' + tok.strip().replace('"', '""') + '"'
        for tok in terms if isinstance(tok, str) and tok.strip()
    )


def _match_terms(title: str, text: str, terms: Sequence[str]) -> tuple[list[str], int]:
    haystack, title_lower = f"{title}\n{text}".lower(), title.lower()
    norm_haystack, norm_title = _ASCII_SEP_RE.sub(" ", haystack), _ASCII_SEP_RE.sub(" ", title_lower)
    matched: list[str] = []
    title_hits = 0
    for term in sorted(dict.fromkeys(terms), key=lambda item: (-len(item), item)):
        if any(term in prev for prev in matched):
            continue
        if term.isascii():
            norm_term = _ASCII_SEP_RE.sub(" ", term)
            if term not in haystack and norm_term not in norm_haystack:
                continue
            title_hits += int(term in title_lower or norm_term in norm_title)
        elif term not in haystack:
            continue
        else:
            title_hits += int(term in title_lower)
        matched.append(term)
    return matched, title_hits


def _is_specific_identifier(token: str) -> bool:
    if not token.isascii():
        return False
    if any(ch in token for ch in ("_", ".", "-", "/", ":")) or len(token) >= 12:
        return True
    return len(token) >= 5 and any(c.isdigit() for c in token) and any(c.isalpha() for c in token)


def score_fts_candidate(
    bm25_raw: float, text: str, title: str, query_terms: Sequence[str], *, total_chunks: int
) -> float:
    """Calibrated [0.0, 1.0] BM25 + coverage score aligned with kb_recall gates."""
    terms = [tok.strip().lower() for tok in query_terms if isinstance(tok, str) and tok.strip()]
    if not terms:
        return 0.0
    matched, title_hits = _match_terms(title, text, terms)
    if not matched:
        return 0.0

    ascii_all = [tok for tok in terms if tok.isascii()]
    ascii_maximal = [
        tok for tok in dict.fromkeys(ascii_all) if not any(tok != other and tok in other for other in ascii_all)
    ]
    cjk_bigrams = [tok for tok in dict.fromkeys(terms) if not tok.isascii() and len(tok) <= 2]
    cjk_concepts = (len(cjk_bigrams) + 1) // 2 if cjk_bigrams else int(any(not t.isascii() for t in terms))
    denom = max(1, min((len(ascii_maximal) + cjk_concepts) or len(terms), 5))
    has_specific = any(_is_specific_identifier(tok) for tok in matched)

    raw_abs = abs(float(bm25_raw))
    raw_abs = raw_abs if math.isfinite(raw_abs) else 0.0
    floor = max(len(matched) * 2.5, 5.0 if has_specific else 0.0)
    abs_bm25 = max(raw_abs, floor) if total_chunks < SMALL_CORPUS_THRESHOLD else raw_abs

    term_coverage = min(1.0, len(matched) / denom)
    effective_cov = max(term_coverage, 0.70) if has_specific else term_coverage
    score = 0.55 * (1.0 - math.exp(-abs_bm25 / 6.0)) + 0.45 * effective_cov
    if title_hits > 0:
        score += min(0.06, 0.03 * title_hits)
    if len(matched) == 1 and not has_specific:
        if denom >= 3:
            score = min(score * 0.75, SINGLE_TERM_NOISE_CAP)
        elif denom == 2 and raw_abs < 6.0:
            score = min(score * 0.80, SINGLE_TERM_NOISE_CAP + 0.06)
        elif denom == 1 and len(matched[0]) <= 3 and raw_abs < 4.5:
            score = min(score, SINGLE_TERM_NOISE_CAP + 0.06)
    return round(min(1.0, max(0.0, score)), 6)


def _open_readonly_kb(db_path: Path) -> sqlite3.Connection:
    resolved = Path(db_path).expanduser()
    if _PATH_GUARD.is_reparse_or_symlink(resolved.parent) or _PATH_GUARD.is_reparse_or_symlink(resolved):
        raise OSError(f"unsafe reparse or symlink KB path: {resolved}")
    if not resolved.is_file():
        raise FileNotFoundError(f"KB index database not found: {resolved}")
    conn = sqlite3.connect(resolved.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


def _format_result(row: Any, score: float, retrieval_mode: str, fallback_reason: str | None) -> dict[str, Any]:
    role, evidence_status = str(row[6]), str(row[8] or "")
    item: dict[str, Any] = {
        "doc_id": str(row[1]), "title": str(row[2]), "source_path": str(row[3]),
        "container": str(row[4]), "platform": str(row[5]), "role": role,
        "applicability": applicability_for(role, evidence_status),
        "problem_type": str(row[7] or ""), "evidence_status": evidence_status or "legacy",
        "score": score, "hybrid_score": score, "cosine": 0.0,
        "excerpt": " ".join(str(row[9]).split())[:120], "tier": "T1.5", "retrieval_mode": retrieval_mode,
    }
    if fallback_reason is not None:
        item["fallback_reason"] = fallback_reason
    return item


def _run_fts_query(
    conn: sqlite3.Connection, query: str, *, limit: int, container: str | None,
    platform: str | None, purpose: str, retrieval_mode: str, fallback_reason: str | None,
) -> list[dict[str, Any]]:
    count_row = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()
    total_chunks = int(count_row[0]) if count_row else 0
    clause, parameters = filter_clause(container, platform, purpose)
    terms = build_kb_fts_terms(query)
    match_query = build_kb_fts_match_query(terms)
    if total_chunks == 0 or not match_query or limit <= 0:
        return []
    rows = conn.execute(
        f"SELECT c.chunk_id, c.doc_id, c.title, c.source_path, c.container, c.platform, c.role, "
        f"c.problem_type, c.evidence_status, c.text, bm25(chunks_fts) AS rank "
        f"FROM chunks_fts JOIN chunks c ON c.rowid = chunks_fts.rowid "
        f"WHERE chunks_fts MATCH ? {clause} ORDER BY rank LIMIT {FTS_CANDIDATE_LIMIT}",
        [match_query, *parameters],
    ).fetchall()
    scored = [
        (score_fts_candidate(float(r[10]), str(r[9]), str(r[2]), terms, total_chunks=total_chunks), float(r[10]), str(r[0]), r)
        for r in rows
    ]
    scored.sort(key=lambda entry: (-entry[0], entry[1], entry[2]))
    results, seen_docs = [], set()
    for score, _bm25_raw, _chunk_id, row in scored:
        doc_id = str(row[1])
        if doc_id in seen_docs:
            continue
        seen_docs.add(doc_id)
        results.append(_format_result(row, score, retrieval_mode, fallback_reason))
        if len(results) >= limit:
            break
    return results


def search_kb_sqlite_fts(
    db_path: Path, query: str, *, limit: int = 5, container: str | None = None,
    platform: str | None = None, purpose: str = "recall",
    connection: sqlite3.Connection | None = None,
    retrieval_mode: str = "fts_only", fallback_reason: str | None = None,
) -> list[dict[str, Any]]:
    """Run read-only pure SQLite FTS5 search with calibrated kb_recall scores."""
    if connection is not None:
        return _run_fts_query(
            connection, query, limit=max(limit, 0), container=container, platform=platform,
            purpose=purpose, retrieval_mode=retrieval_mode, fallback_reason=fallback_reason,
        )
    with closing(_open_readonly_kb(db_path)) as conn:
        return _run_fts_query(
            conn, query, limit=max(limit, 0), container=container, platform=platform,
            purpose=purpose, retrieval_mode=retrieval_mode, fallback_reason=fallback_reason,
        )
