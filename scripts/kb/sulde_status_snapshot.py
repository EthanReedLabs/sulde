#!/usr/bin/env python3
"""Small, fail-soft status snapshot shared by interactive status readers."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from typing import Any


SCHEMA = "sulde-statusline-snapshot-v1"
SNAPSHOT_RELATIVE = Path("projections") / "sulde-statusline-v1.json"
MAX_SNAPSHOT_BYTES = 16 * 1024
MAX_LINE_LENGTH = 240
MAX_AGE_SECONDS = 3 * 60 * 60
MAX_FUTURE_SKEW_SECONDS = 5 * 60
MAX_LIFE_AGE_SECONDS = 12 * 60 * 60
MAX_DEPLOYMENT_BYTES = 64 * 1024
DEPLOYMENT_NAME = "deployment-generation.json"
DEPLOYMENT_SCHEMA = "sulde-installed-deployment-generation-v1"
_ANSI_LIGHT = re.compile(r"\x1b\[(?:31|32|33)m●\x1b\[0m")
_GENERATION = re.compile(r"[^:\s\x00-\x1f\x7f]{1,160}:[0-9a-f]{64}")


def snapshot_path(home: Path) -> Path:
    # Do not resolve aliases here: doing so before validation would turn a
    # symlinked ``projections`` directory into an apparently safe outside path.
    return Path(os.path.abspath(os.fspath(home.expanduser()))) / SNAPSHOT_RELATIVE


def _unsafe_container(home: Path, path: Path) -> bool:
    root = path.parent.parent
    try:
        return root.is_symlink() or path.parent.is_symlink()
    except OSError:
        return True


def _bounded_bytes(home: Path) -> tuple[bytes | None, str]:
    path = snapshot_path(home)
    if _unsafe_container(home, path):
        return None, "unsafe"
    return _file_bytes(path, MAX_SNAPSHOT_BYTES)


def _file_bytes(path: Path, limit: int) -> tuple[bytes | None, str]:
    """Read bounded owner data, including a replacement at the open boundary."""
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return None, "missing"
    except OSError:
        return None, "unreadable"
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        return None, "unsafe"
    if os.name != "nt":
        if stat.S_IMODE(metadata.st_mode) & 0o077:
            return None, "unsafe"
        getuid = getattr(os, "getuid", None)
        if callable(getuid) and metadata.st_uid != getuid():
            return None, "unsafe"
    if metadata.st_size > limit:
        return None, "invalid"
    descriptor = -1
    try:
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        descriptor = os.open(path, flags)
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode):
            return None, "unsafe"
        if os.name != "nt" and (stat.S_IMODE(opened.st_mode) & 0o077 or (
            callable(getattr(os, "getuid", None)) and opened.st_uid != os.getuid()
        )):
            return None, "unsafe"
        payload = os.read(descriptor, limit + 1)
        if len(payload) > limit:
            return None, "invalid"
        return payload, "fresh"
    except OSError:
        return None, "unreadable"
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _generation(value: object) -> str | None:
    return value if isinstance(value, str) and _GENERATION.fullmatch(value) else None


def read_generation(home: Path) -> dict[str, Any]:
    """Observe installed identity only; this is neither a digest scan nor authority."""
    root = Path(os.path.abspath(os.fspath(home.expanduser())))
    if root.is_symlink():
        return {"state": "unsafe", "generation": None}
    encoded, state = _file_bytes(root / DEPLOYMENT_NAME, MAX_DEPLOYMENT_BYTES)
    result: dict[str, Any] = {"state": state, "generation": None}
    if encoded is None:
        return result
    result["source_sha256"] = hashlib.sha256(encoded).hexdigest()
    try:
        value = json.loads(encoded)
    except (UnicodeError, ValueError, RecursionError):
        result["state"] = "invalid"
        return result
    generation = _generation(value.get("generation")) if isinstance(value, dict) else None
    if (not isinstance(value, dict) or value.get("schema") != DEPLOYMENT_SCHEMA
            or value.get("schema_version") != 1 or generation is None
            or value.get("runtime_tree_sha256") != generation.rsplit(":", 1)[1]):
        result["state"] = "invalid"
        return result
    result.update(generation=generation, state=(
        "observed" if value.get("status") == "generation_verified" else "unverified"
    ))
    return result


def generation_projection(
    deployment: dict[str, Any],
    *,
    publisher: object,
    life: object,
    previous: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Keep provenance matching separate from age and runtime health."""
    expected = deployment.get("generation")
    sources = {"publisher": _generation(publisher), "life": _generation(life)}
    reasons = []
    changed = previous is not None and deployment != previous
    if changed:
        reasons.append("deployment_changed_during_read")
    if deployment.get("state") != "observed":
        reasons.append(f"deployment_{deployment.get('state', 'unknown')}")
    for name, source in sources.items():
        if source is None:
            reasons.append(f"{name}_generation_unobserved")
        elif expected is not None and source != expected:
            reasons.append(f"{name}_generation_mismatch")
    status = ("changing" if changed else "unknown" if deployment.get("state") != "observed"
              else "mismatch" if any(reason.endswith("_mismatch") for reason in reasons)
              else "unknown" if reasons else "current")
    return {"status": status, "deployment": expected, **sources, "reasons": reasons}


def generation_label(value: dict[str, Any]) -> str | None:
    return {"mismatch": "生命周期代际待刷新", "unknown": "状态代际未观测",
            "changing": "状态代际切换中"}.get(value.get("status"))


def generation_line(line: str, value: dict[str, Any], *, source_healthy: bool) -> str:
    """Retain real faults; make a provenance-only warning visible at the front."""
    label = generation_label(value)
    if label is None or label in line:
        return line
    if source_healthy:
        detail = _ANSI_LIGHT.sub("", line[6:]).strip()
        return f"sulde \033[33m●\033[0m {label} {detail}"[:MAX_LINE_LENGTH]
    line = line.replace("\033[32m●\033[0m", "\033[33m●\033[0m")
    return f"{line}·{label}"[:MAX_LINE_LENGTH]


def _timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _safe_line(value: object) -> str | None:
    if not isinstance(value, str) or not value.startswith("sulde "):
        return None
    if not value or len(value) > MAX_LINE_LENGTH or "\n" in value or "\r" in value:
        return None
    without_lights = _ANSI_LIGHT.sub("●", value)
    if "\x1b" in without_lights:
        return None
    if any(ord(character) < 32 for character in without_lights):
        return None
    return value


def _fallback(reason: str) -> dict[str, Any]:
    labels = {
        "missing": "状态快照待刷新",
        "invalid": "状态快照无效",
        "unsafe": "状态快照路径不安全",
        "stale": "状态快照已过期",
        "unreadable": "状态快照不可读",
    }
    label = labels.get(reason, "状态快照不可用")
    return {
        "line": f"sulde \033[33m●\033[0m {label}",
        "healthy": False,
        "snapshot_status": reason,
        "generation": {"status": "unknown", "deployment": None,
                       "publisher": None, "life": None,
                       "reasons": [f"snapshot_{reason}"]},
    }


def unobserved_life_projection(
    home: Path,
    *,
    operational: dict[str, Any] | None = None,
    scheduler: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Emit a structured modern LIFE projection when life/state.json is absent or invalid."""
    life_path = Path(os.path.abspath(os.fspath(home.expanduser()))) / "life" / "state.json"
    try:
        present = life_path.exists() or life_path.is_symlink()
    except OSError:
        present = True
    reason = "life_state_invalid" if present else "life_state_missing"
    op_reasons = operational.get("reasons", []) if isinstance(operational, dict) else []
    sched_reasons = scheduler.get("reasons", []) if isinstance(scheduler, dict) else []
    return {
        "global_status": "unknown",
        "background_status": "unknown",
        "interactive_status": "unobserved",
        "source_scope": "unknown",
        "generated_at": None,
        "generation": None,
        "background_reasons": [reason],
        "source_reasons": {
            "global": [reason],
            "operational": [str(item) for item in op_reasons[:16]] if isinstance(op_reasons, list) else [],
            "scheduler": [str(item) for item in sched_reasons[:16]] if isinstance(sched_reasons, list) else [],
        },
    }


def _life_projection(value: object) -> dict[str, Any] | None:
    """Validate the optional v1 extension; legacy snapshots prove no LIFE scope."""
    if value is None:
        return {
            "global_status": "unknown", "background_status": "unknown",
            "interactive_status": "unobserved", "source_scope": "unknown",
            "generated_at": None, "generation": None,
            "background_reasons": ["legacy_snapshot_without_life_scope"],
            "source_reasons": {},
        }
    if not isinstance(value, dict):
        return None
    required = {"global_status", "background_status", "interactive_status", "source_scope", "generated_at", "generation", "background_reasons", "source_reasons"}
    if set(value) != required:
        return None
    if any(not isinstance(value[key], str) for key in ("global_status", "background_status", "interactive_status", "source_scope")):
        return None
    if value["background_status"] not in {"ready", "degraded", "unknown"}:
        return None
    if value["source_scope"] not in {"scheduler", "interactive", "unknown"}:
        return None
    if value["generated_at"] is not None and _timestamp(value["generated_at"]) is None:
        return None
    if value["generation"] is not None and not isinstance(value["generation"], str):
        return None
    if not isinstance(value["source_reasons"], dict) or not isinstance(value["background_reasons"], list) or any(not isinstance(reason, str) for reason in value["background_reasons"]):
        return None
    if value["background_status"] == "ready" and (value["background_reasons"] or value["generated_at"] is None or value["source_scope"] == "unknown"):
        return None
    return value


def read_snapshot(
    home: Path,
    *,
    now: datetime | None = None,
    max_age_seconds: int = MAX_AGE_SECONDS,
) -> dict[str, Any]:
    """Read one bounded snapshot without touching event or historical ledger logs."""
    before = read_generation(home)
    encoded, state = _bounded_bytes(home)
    if encoded is None:
        return _fallback(state)
    try:
        payload = json.loads(encoded.decode("utf-8", errors="strict"))
    except (UnicodeError, ValueError, RecursionError):
        return _fallback("unreadable")
    if not isinstance(payload, dict) or payload.get("schema") != SCHEMA:
        return _fallback("invalid")
    line = _safe_line(payload.get("line"))
    generated_at = _timestamp(payload.get("generated_at"))
    healthy = payload.get("healthy")
    life = _life_projection(payload.get("life"))
    if line is None or generated_at is None or not isinstance(healthy, bool) or life is None:
        return _fallback("invalid")
    if payload.get("life") is not None and healthy and life["background_status"] != "ready":
        return _fallback("invalid")
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    delta = int((current - generated_at).total_seconds())
    if delta < -MAX_FUTURE_SKEW_SECONDS:
        return _fallback("invalid")
    age = max(0, delta)
    generation = generation_projection(read_generation(home),
        publisher=payload.get("publisher_generation"), life=life.get("generation"), previous=before)
    if age > max_age_seconds:
        result = _fallback("stale")
        result["snapshot_age_seconds"] = age
        result["generation"] = generation
        return result
    life_generated = _timestamp(life.get("generated_at"))
    if payload.get("life") is not None and life["background_status"] == "ready":
        if life_generated is None or life_generated > current:
            return _fallback("invalid")
        if (current - life_generated).total_seconds() > MAX_LIFE_AGE_SECONDS:
            return {**_fallback("stale"), "generation": generation}
    return {
        "line": generation_line(line, generation, source_healthy=healthy),
        "healthy": healthy and generation["status"] == "current",
        "snapshot_status": "fresh",
        "snapshot_age_seconds": age,
        "generated_at": generated_at.isoformat(),
        "scope": str(payload.get("scope") or "background_runtime"),
        "life": life,
        "generation": generation,
    }


def write_snapshot(
    home: Path,
    *,
    line: str,
    healthy: bool,
    scope: str = "background_runtime",
    life: dict[str, Any] | None = None,
    publisher_generation: str | None = None,
    now: datetime | None = None,
) -> bool:
    """Atomically publish a bounded owner-only projection of a full status run."""
    safe_line = _safe_line(line)
    if safe_line is None or not isinstance(healthy, bool):
        return False
    if publisher_generation is not None and _generation(publisher_generation) is None:
        return False
    if _life_projection(life) is None or (life is not None and healthy and life["background_status"] != "ready"):
        return False
    path = snapshot_path(home)
    parent = path.parent
    try:
        if _unsafe_container(home, path):
            return False
        parent.mkdir(parents=True, exist_ok=True)
        if _unsafe_container(home, path):
            return False
        if path.exists() and path.is_symlink():
            return False
        payload = {
            "schema": SCHEMA,
            "generated_at": (now or datetime.now(timezone.utc))
            .astimezone(timezone.utc)
            .isoformat()
            .replace("+00:00", "Z"),
            "healthy": healthy,
            "scope": scope,
            "line": safe_line,
        }
        if life is not None:
            payload["life"] = life
        if publisher_generation is not None:
            payload["publisher_generation"] = publisher_generation
        encoded = (
            json.dumps(
                payload,
                ensure_ascii=False,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            + "\n"
        ).encode("utf-8")
        if len(encoded) > MAX_SNAPSHOT_BYTES:
            return False
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=str(parent)
        )
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                if os.name != "nt":
                    os.fchmod(handle.fileno(), 0o600)
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
        return True
    except (OSError, TypeError, ValueError, OverflowError):
        return False
