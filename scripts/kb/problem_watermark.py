"""Controlled read-only baseline watermark for historical unsettled problems."""

from __future__ import annotations

from contextlib import closing, suppress
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from typing import Any

try:
    from sulde.platform import path_guard as _path_guard
except ImportError:
    _pg_path = Path(__file__).resolve().parents[2] / "sulde/platform/path_guard.py"
    _pg_spec = importlib.util.spec_from_file_location("sulde.platform.path_guard", _pg_path)
    if _pg_spec is None or _pg_spec.loader is None:
        raise ImportError(f"cannot load path_guard: {_pg_path}")
    _path_guard = importlib.util.module_from_spec(_pg_spec)
    sys.modules[_pg_spec.name] = _path_guard
    _pg_spec.loader.exec_module(_path_guard)

SCHEMA = "sulde-problem-watermark-v1"
MAX_WATERMARK_BYTES = 512 * 1024
_DEFAULT_REASON = "operator_historical_baseline"


def watermark_path(home: Path) -> Path:
    return Path(home) / "life" / "problems" / "watermark.json"


def parse_utc(value: Any) -> datetime | None:
    """Strictly parse a timezone-aware ISO-8601 string into UTC datetime."""
    if type(value) is not str or not value or value != value.strip():
        return None
    norm = f"{value[:-1]}+00:00" if value.endswith(("Z", "z")) else value
    try:
        parsed = datetime.fromisoformat(norm)
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def _has_unsafe_components(home: Path, target: Path) -> bool:
    return _path_guard.has_symlink_ancestor(target, stop_at=home)


def _validate_payload(data: Any) -> tuple[dict[str, Any], datetime] | None:
    if type(data) is not dict or data.get("schema") != SCHEMA or data.get("execution_authority") is not False:
        return None
    wm_dt = parse_utc(data.get("watermark_at"))
    archived = data.get("archived_last_seen")
    if wm_dt is None or type(archived) is not dict:
        return None
    for pid, ts_val in archived.items():
        if type(pid) is not str or not pid or parse_utc(ts_val) is None:
            return None
    declared = data.get("archived_historical_count")
    if declared is not None and (type(declared) is not int or declared != len(archived)):
        return None
    return data, wm_dt


def read_watermark(home: Path) -> dict[str, Any]:
    """Read and validate <home>/life/problems/watermark.json fail-closed."""
    home_path = Path(home)
    wm_path = watermark_path(home_path)
    if _has_unsafe_components(home_path, wm_path):
        return {"status": "unsafe_path", "watermark": None}
    try:
        wm_path.lstat()
        raw = _path_guard.read_bounded_regular_bytes(wm_path, limit=MAX_WATERMARK_BYTES, stop_at=home_path)
    except FileNotFoundError:
        return {"status": "none", "watermark": None}
    except OSError as exc:
        return {"status": "unsafe_path" if "unsafe" in str(exc).lower() else "invalid", "watermark": None}
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError, ValueError):
        return {"status": "invalid", "watermark": None}
    validated = _validate_payload(parsed)
    if validated is None:
        return {"status": "invalid", "watermark": None}
    return {"status": "active", "watermark": validated[0], "watermark_dt": validated[1]}


def _snapshot_ledger_open_rows(home_path: Path, wm_dt: datetime) -> tuple[dict[str, str], str | None]:
    ledger = home_path / "life" / "problems" / "ledger.sqlite3"
    if _has_unsafe_components(home_path, ledger):
        raise OSError("unsafe problem ledger path")
    if not ledger.exists():
        return {}, None
    archived: dict[str, str] = {}
    digest = hashlib.sha256()
    uri = ledger.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=0.2)) as conn:
        conn.execute("PRAGMA query_only=ON")
        raw_rows = conn.execute("SELECT id, row FROM problems ORDER BY id").fetchall()
    for pid, raw_row in raw_rows:
        digest.update(f"{pid}\0{raw_row}\n".encode("utf-8"))
        row = json.loads(raw_row)
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            raise ValueError("invalid problem row in ledger")
        if row.get("status") != "open":
            continue
        row_dt = parse_utc(row.get("last_seen"))
        if row_dt is not None and row_dt <= wm_dt:
            archived[row["id"]] = row["last_seen"]
    return archived, digest.hexdigest()


def _atomic_write_json(home_path: Path, wm_path: Path, payload: dict[str, Any]) -> None:
    if _has_unsafe_components(home_path, wm_path):
        raise OSError("unsafe problem watermark path")
    wm_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if _has_unsafe_components(home_path, wm_path):
        raise OSError("unsafe problem watermark path")
    encoded = (json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(dir=wm_path.parent, prefix=".watermark.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        if _has_unsafe_components(home_path, wm_path):
            raise OSError("unsafe problem watermark path")
        os.replace(tmp_path, wm_path)
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def advance_watermark(home: Path, *, at: str | None = None, reason: str = _DEFAULT_REASON) -> dict[str, Any]:
    """Snapshot current open problems <= watermark_at without touching ledger or observations."""
    if type(reason) is not str or not reason.strip() or len(reason.strip()) > 256 or any(ord(c) < 32 or ord(c) == 127 for c in reason):
        raise ValueError("watermark reason must be a non-empty printable string <= 256 chars")
    wm_dt = datetime.now(timezone.utc) if at is None else parse_utc(at)
    if wm_dt is None:
        raise ValueError("watermark_at must be a timezone-aware ISO-8601 UTC timestamp")
    home_path = Path(home)
    wm_path = watermark_path(home_path)
    if _has_unsafe_components(home_path, wm_path):
        raise OSError("unsafe problem watermark path")
    archived_last_seen, ledger_sha = _snapshot_ledger_open_rows(home_path, wm_dt)
    payload = {
        "schema": SCHEMA,
        "watermark_at": wm_dt.isoformat(),
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "reason": reason.strip(),
        "archived_historical_count": len(archived_last_seen),
        "ledger_problems_sha256": ledger_sha,
        "execution_authority": False,
        "archived_last_seen": archived_last_seen,
    }
    _atomic_write_json(home_path, wm_path, payload)
    return {**payload, "status": "active"}


def watermark_summary(watermark_state: dict[str, Any]) -> dict[str, Any] | None:
    """Compact summary omitting archived_last_seen so status JSON stays well under 32 KiB."""
    if not isinstance(watermark_state, dict) or watermark_state.get("status") != "active":
        return None
    wm = watermark_state.get("watermark")
    if not isinstance(wm, dict):
        return None
    archived = wm.get("archived_last_seen")
    return {
        "schema": wm.get("schema"),
        "watermark_at": wm.get("watermark_at"),
        "recorded_at": wm.get("recorded_at"),
        "reason": wm.get("reason"),
        "archived_historical_count": len(archived) if isinstance(archived, dict) else 0,
        "ledger_problems_sha256": wm.get("ledger_problems_sha256"),
        "execution_authority": False,
    }


def partition_problems(rows: list[dict[str, Any]], watermark_state: dict[str, Any]) -> dict[str, Any]:
    """Partition rows into active vs archived without mutating any row dict."""
    wm_status = str(watermark_state.get("status") or "none") if isinstance(watermark_state, dict) else "none"
    wm = watermark_state.get("watermark") if isinstance(watermark_state, dict) else None
    wm_dt = (watermark_state.get("watermark_dt") or parse_utc(wm.get("watermark_at"))) if wm_status == "active" and isinstance(wm, dict) else None
    archived_map = wm.get("archived_last_seen") if isinstance(wm, dict) else None
    if wm_status != "active" or wm_dt is None or not isinstance(archived_map, dict):
        return {
            "active_rows": list(rows), "archived_rows": [],
            "active_open_count": sum(1 for row in rows if row.get("status") == "open"),
            "archived_historical_count": 0, "watermark_active": False,
            "watermark_status": "invalid" if wm_status == "active" else wm_status,
            "watermark_summary": None,
        }
    active_rows: list[dict[str, Any]] = []
    archived_rows: list[dict[str, Any]] = []
    for row in rows:
        if row.get("status") != "open":
            active_rows.append(row)
            continue
        pid = row.get("id")
        snap_dt = parse_utc(archived_map.get(pid)) if isinstance(pid, str) else None
        row_dt = parse_utc(row.get("last_seen"))
        if snap_dt is not None and row_dt is not None and row_dt <= wm_dt and row_dt <= snap_dt:
            archived_rows.append(row)
        else:
            active_rows.append(row)
    return {
        "active_rows": active_rows, "archived_rows": archived_rows,
        "active_open_count": sum(1 for row in active_rows if row.get("status") == "open"),
        "archived_historical_count": len(archived_rows),
        "watermark_active": True, "watermark_status": "active",
        "watermark_summary": watermark_summary(watermark_state),
    }


def status_fields(domains: Any) -> dict[str, Any]:
    """Extract top-level sulde-status watermark counts and abnormal flag safely."""
    problems = domains.get("problems") if isinstance(domains, dict) else None
    if not isinstance(problems, dict):
        return {"archived_historical_count": 0, "active_unsettled_count": 0, "problem_watermark_abnormal": False}
    archived = problems.get("archived_historical_count")
    active = problems.get("active_open_count")
    archived_count = archived if type(archived) is int and archived >= 0 else 0
    active_count = active if type(active) is int and active >= 0 else 0
    return {
        "archived_historical_count": archived_count,
        "active_unsettled_count": active_count,
        "problem_watermark_abnormal": active_count > 0 or problems.get("watermark_status") in {"invalid", "unsafe_path"},
    }
