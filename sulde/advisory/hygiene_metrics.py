"""Bounded, metadata-only hygiene hint adoption telemetry and summary CLI (P2-5)."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
import time
from typing import Any, Sequence
import uuid

from sulde.hygiene._cache import normalize_rel
from sulde.paths import kb_home
from sulde.platform.file_lock import lock_exclusive_nonblocking, unlock
from sulde.platform.path_guard import (
    has_symlink_ancestor,
    is_reparse_or_symlink,
    open_regular_lock,
    read_bounded_regular_bytes,
)

ADOPTION_SCHEMA = "sulde-hygiene-adoption-v1"
REPORT_SCHEMA = "sulde-hygiene-adoption-report-v1"
LOG_FILENAME = "hygiene-adoption.jsonl"
MAX_LOG_BYTES = 4 * 1024 * 1024
MAX_EMITTED_ITEMS = 32
MAX_ACTIVE_ITEMS = 64

_ALLOW_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("silent_fallback", re.compile(r"(?:#|//)\s*sulde:allow-fallback\(\s*reason\s*=\s*([^)\s][^)]*)\)")),
    ("test_assertion_weakened", re.compile(r"(?:#|//)\s*sulde:allow-test-(?:change|integrity)\(\s*reason\s*=\s*([^)\s][^)]*)\)")),
    ("unbounded_fs_walk", re.compile(r"(?:#|//)\s*sulde:allow-unbounded\s*\(\s*reason\s*=\s*([^)\s][^)]*)\)")),
)


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def detect_explicit_allow_kinds(text: str) -> list[str]:
    """Return sorted canonical finding kinds explicitly exempted with non-empty reason."""
    if not isinstance(text, str) or "sulde:allow-" not in text:
        return []
    return sorted({kind for kind, rx in _ALLOW_PATTERNS if rx.search(text)})


def _encode_items(findings: Sequence[Any], limit: int) -> list[dict[str, Any]]:
    seen: dict[str, dict[str, Any]] = {}
    for item in findings:
        kind = getattr(item, "kind", None)
        key_fn = getattr(item, "key", None)
        metric = getattr(item, "metric", 1)
        if not isinstance(kind, str) or not callable(key_fn):
            continue
        khash = _sha256(str(key_fn()))[:16]
        val = int(metric) if isinstance(metric, int) and not isinstance(metric, bool) else 1
        prev = seen.get(khash)
        if prev is None or val > prev["metric"]:
            seen[khash] = {"kind": kind, "key_sha256": khash, "metric": val}
        if len(seen) >= limit:
            break
    return list(seen.values())


def _has_partial_line(log_path: Path) -> bool:
    rflags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    if os.name != "nt":
        rflags |= os.O_NONBLOCK
    rfd = os.open(log_path, rflags)
    try:
        if not stat.S_ISREG(os.fstat(rfd).st_mode):
            raise OSError("adoption log is not a regular file")
        os.lseek(rfd, -1, os.SEEK_END)
        return os.read(rfd, 1) != b"\n"
    finally:
        os.close(rfd)


def _safe_append_row(root: Path, row: dict[str, Any]) -> bool:
    if is_reparse_or_symlink(root):
        return False
    directory = root / "advisory"
    if has_symlink_ancestor(directory, stop_at=root):
        return False
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if is_reparse_or_symlink(directory):
        return False
    data = (json.dumps(row, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")
    if len(data) > MAX_LOG_BYTES:
        return False
    lock_path = directory / ".hygiene-adoption.lock"
    with open_regular_lock(lock_path, stop_at=root) as guard:
        lock_exclusive_nonblocking(guard)
        try:
            log_path = directory / LOG_FILENAME
            if is_reparse_or_symlink(directory) or is_reparse_or_symlink(log_path):
                return False
            rotate = False
            hardlinked = False
            if log_path.exists():
                st = log_path.lstat()
                if not stat.S_ISREG(st.st_mode):
                    return False
                partial = st.st_size > 0 and _has_partial_line(log_path)
                hardlinked = st.st_nlink > 1
                if hardlinked or partial or (st.st_size > 0 and st.st_size + len(data) > MAX_LOG_BYTES):
                    rotate = True
            if rotate:
                archive = directory / f"hygiene-adoption.{uuid.uuid4().hex}.jsonl"
                if hardlinked:
                    log_path.unlink()
                elif os.name == "posix":
                    os.link(log_path, archive, follow_symlinks=False)
                    log_path.unlink()
                else:
                    os.replace(log_path, archive)
            wflags = (
                os.O_WRONLY
                | os.O_APPEND
                | os.O_CREAT
                | getattr(os, "O_NOFOLLOW", 0)
                | getattr(os, "O_BINARY", 0)
            )
            if os.name != "nt":
                wflags |= os.O_NONBLOCK
            fd = os.open(log_path, wflags, 0o600)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode) or is_reparse_or_symlink(log_path):
                    return False
                return os.write(fd, data) == len(data)
            finally:
                os.close(fd)
        finally:
            unlock(guard)


def record_edit_adoption(
    session_id: str,
    rel_path: str,
    *,
    emitted: Sequence[Any] = (),
    active: Sequence[Any] = (),
    after_text: str = "",
    event_source: str = "PostToolUse",
    call_id: str | None = None,
    complete_active: bool = True,
    home: Path | None = None,
    now_ns: int | None = None,
) -> bool:
    """Append one privacy-safe, metadata-only adoption row; fails open on I/O errors."""
    if not isinstance(session_id, str) or not session_id.strip() or not isinstance(rel_path, str) or not rel_path.strip():
        return False
    emitted_items = _encode_items(emitted, MAX_EMITTED_ITEMS)
    active_items = _encode_items(active, MAX_ACTIVE_ITEMS) if complete_active else []
    allow_kinds = detect_explicit_allow_kinds(after_text)
    row: dict[str, Any] = {
        "schema": ADOPTION_SCHEMA,
        "time_ns": time.time_ns() if now_ns is None else int(now_ns),
        "event": "hygiene_hint_emitted" if emitted_items else "hygiene_edit_observed",
        "event_source": event_source if event_source in {"PreToolUse", "PostToolUse"} else "PostToolUse",
        "session_sha256": _sha256(session_id.strip()),
        "file_sha256": _sha256(normalize_rel(rel_path)),
        "call_sha256": _sha256(call_id.strip())[:16] if isinstance(call_id, str) and call_id.strip() else "",
        "complete_active": bool(complete_active),
        "emitted": emitted_items,
        "active": active_items,
        "allow_kinds": allow_kinds,
    }
    try:
        root = Path(home).expanduser() if home is not None else kb_home()
        return _safe_append_row(root, row)
    except (OSError, ValueError, TypeError):
        return False


def _iter_log_files(directory: Path) -> list[Path]:
    if not directory.is_dir() or is_reparse_or_symlink(directory):
        return []
    files: list[Path] = []
    for entry in os.scandir(directory):
        name = entry.name
        if name != LOG_FILENAME and not (name.startswith("hygiene-adoption.") and name.endswith(".jsonl")):
            continue
        p = Path(entry.path)
        try:
            if is_reparse_or_symlink(p):
                continue
            st = p.lstat()
            if stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_size <= MAX_LOG_BYTES:
                files.append(p)
        except OSError:
            continue
    return sorted(files, key=lambda p: (p.name == LOG_FILENAME, p.name))


def _load_valid_rows(directory: Path, since_ns: int | None) -> tuple[list[dict[str, Any]], int]:
    rows: list[tuple[int, int, dict[str, Any]]] = []
    corrupt = 0
    seq = 0
    for path in _iter_log_files(directory):
        try:
            raw_text = read_bounded_regular_bytes(path, limit=MAX_LOG_BYTES).decode("utf-8", errors="replace")
        except OSError:
            continue
        for line in raw_text.splitlines():
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                corrupt += 1
                continue
            if not isinstance(obj, dict) or obj.get("schema") != ADOPTION_SCHEMA:
                corrupt += 1
                continue
            ts = obj.get("time_ns")
            if type(ts) is not int or ts < 0:
                corrupt += 1
                continue
            if since_ns is not None and ts < since_ns:
                continue
            rows.append((ts, seq, obj))
            seq += 1
    rows.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in rows], corrupt


def summarize_adoption(home: Path | None = None, *, since_ns: int | None = None) -> dict[str, Any]:
    """Aggregate ROLLOUT-PLAN §3.2 (P2-5) adoption indicators from sidecar JSONL logs."""
    root = Path(home).expanduser() if home is not None else kb_home()
    if is_reparse_or_symlink(root):
        rows, corrupt = [], 0
    else:
        rows, corrupt = _load_valid_rows(root / "advisory", since_ns)
    emitted_by_kind: dict[str, int] = {}
    emitted_calls_seen: set[tuple[str, str, str, str]] = set()
    first_emitted: dict[tuple[str, str, str], tuple[int, str, int, str]] = {}
    complete_obs: dict[tuple[str, str], list[tuple[int, str, dict[str, int]]]] = {}
    edits_seen: dict[tuple[str, str, str], set[str]] = {}

    for idx, row in enumerate(rows):
        sess = str(row.get("session_sha256") or "")
        fhash = str(row.get("file_sha256") or "")
        chash = str(row.get("call_sha256") or "")
        if not sess or not fhash:
            continue
        edit_id = (sess, fhash, chash if chash else f"seq:{idx}")
        allow_set = edits_seen.setdefault(edit_id, set())
        for kind in row.get("allow_kinds") or ():
            if isinstance(kind, str) and kind:
                allow_set.add(kind)
        if row.get("event") == "hygiene_hint_emitted":
            for item in row.get("emitted") or ():
                if not isinstance(item, dict):
                    continue
                kind, khash, metric = item.get("kind"), item.get("key_sha256"), item.get("metric", 1)
                if not isinstance(kind, str) or not isinstance(khash, str) or type(metric) is not int:
                    continue
                if chash:
                    call_item = (sess, fhash, chash, khash)
                    if call_item not in emitted_calls_seen:
                        emitted_calls_seen.add(call_item)
                        emitted_by_kind[kind] = emitted_by_kind.get(kind, 0) + 1
                else:
                    emitted_by_kind[kind] = emitted_by_kind.get(kind, 0) + 1
                first_emitted.setdefault((sess, fhash, khash), (idx, kind, metric, chash))
        if row.get("complete_active") is True:
            active_map: dict[str, int] = {}
            for item in row.get("active") or ():
                if isinstance(item, dict) and isinstance(item.get("key_sha256"), str) and type(item.get("metric")) is int:
                    active_map[item["key_sha256"]] = item["metric"]
            complete_obs.setdefault((sess, fhash), []).append((idx, chash, active_map))

    by_kind_stats: dict[str, dict[str, int]] = {}
    followed_up = remediated = eliminated = 0
    for (sess, fhash, khash), (first_idx, kind, emitted_metric, first_call) in first_emitted.items():
        slot = by_kind_stats.setdefault(kind, {"emitted_unique": 0, "followed_up": 0, "remediated": 0, "eliminated": 0})
        slot["emitted_unique"] += 1
        later = [
            obs for obs in complete_obs.get((sess, fhash), ())
            if obs[0] > first_idx and (not first_call or obs[1] != first_call)
        ]
        if not later:
            continue
        latest_metric = later[-1][2].get(khash, 0)
        followed_up += 1
        slot["followed_up"] += 1
        # ROLLOUT-PLAN §3.2: non-worsened (<= emitted_metric) counts as remediated; == 0 tracked separately as eliminated.
        if latest_metric <= emitted_metric:
            remediated += 1
            slot["remediated"] += 1
        if latest_metric == 0:
            eliminated += 1
            slot["eliminated"] += 1

    allow_by_kind: dict[str, int] = {}
    allow_edits = 0
    for kinds in edits_seen.values():
        if kinds:
            allow_edits += 1
            for kind in kinds:
                allow_by_kind[kind] = allow_by_kind.get(kind, 0) + 1

    total_edits = len(edits_seen)
    same_session_by_kind = {
        k: {**v, "rate": round(v["remediated"] / v["followed_up"], 4) if v["followed_up"] else None}
        for k, v in sorted(by_kind_stats.items())
    }
    allow_ratio = {
        k: round(allow_by_kind.get(k, 0) / cnt, 4) if cnt else None
        for k, cnt in sorted(emitted_by_kind.items())
    }
    return {
        "schema": REPORT_SCHEMA,
        "records_read": len(rows),
        "corrupt_lines": corrupt,
        "hygiene_hint_emitted": {"total": sum(emitted_by_kind.values()), "by_kind": dict(sorted(emitted_by_kind.items()))},
        "same_session_remediated_rate": round(remediated / followed_up, 4) if followed_up else None,
        "remediated_count": remediated,
        "eliminated_count": eliminated,
        "followed_up_count": followed_up,
        "emitted_unique_count": len(first_emitted),
        "same_session_by_kind": same_session_by_kind,
        "explicit_allow_comment_rate": round(allow_edits / total_edits, 4) if total_edits else None,
        "allow_comment_edits": allow_edits,
        "total_observed_edits": total_edits,
        "allow_comment_by_kind": dict(sorted(allow_by_kind.items())),
        "allow_to_emitted_ratio_by_kind": allow_ratio,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sulde-hygiene-metrics", description="Summarize sidecar hygiene adoption metrics (P2-5)")
    parser.add_argument("--home", type=Path, default=None, help="Override SULDE_KB_HOME directory")
    parser.add_argument("--since-days", type=float, default=None, help="Include records from the last N days")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON report")
    args = parser.parse_args(argv)
    since_ns = None
    if args.since_days is not None:
        if not math.isfinite(args.since_days) or args.since_days < 0:
            print("sulde-hygiene-metrics: --since-days must be a finite non-negative number", file=sys.stderr)
            return 2
        since_ns = time.time_ns() - int(args.since_days * 86_400 * 1_000_000_000)
    report = summarize_adoption(home=args.home, since_ns=since_ns)
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        rem = "n/a" if report["same_session_remediated_rate"] is None else f"{report['same_session_remediated_rate']:.2%}"
        alw = "n/a" if report["explicit_allow_comment_rate"] is None else f"{report['explicit_allow_comment_rate']:.2%}"
        print(
            f"hygiene-metrics: emitted={report['hygiene_hint_emitted']['total']} "
            f"remediated={rem} ({report['remediated_count']}/{report['followed_up_count']}) "
            f"allow_rate={alw} ({report['allow_comment_edits']}/{report['total_observed_edits']})"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
