"""Atomic sealed release snapshot and fail-closed rollback (``sulde-sealed-snapshot-v1``)."""

from __future__ import annotations

import os, sys

sys.dont_write_bytecode = True
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")

from datetime import datetime, timezone
import hashlib, json, re, secrets, shutil, stat, sysconfig, tempfile
from pathlib import Path
from typing import Any, Mapping, Sequence

from sulde.platform.path_guard import has_symlink_ancestor, is_reparse_or_symlink, safe_relative_under

SEALED_SNAPSHOT_SCHEMA, SCHEMA_VERSION = "sulde-sealed-snapshot-v1", 1
TARGET_NAMES: tuple[str, ...] = ("python_site", "codex_plugin", "claude_plugin", "agy_plugin")
HOST_FEATURES_FILENAME = "host-features.json"
MANIFEST_FILENAME, MANIFEST_SHA_FILENAME, LATEST_FILENAME = "MANIFEST.json", "MANIFEST.sha256", "LATEST.json"
_SAFE_LABEL_RE = re.compile(r"[^a-zA-Z0-9_.-]+")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


class SealedRollbackError(RuntimeError):
    """Expected, actionable failure during snapshot sealing or rollback."""


def _os_real_home() -> Path:
    if os.name == "nt" and (d := os.environ.get("HOMEDRIVE", "")) and (p := os.environ.get("HOMEPATH", "")):
        return Path(d + p).resolve()
    if os.name != "nt":
        try:
            import pwd
            return Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
        except (ImportError, KeyError, OSError):
            return Path.home().resolve()
    return Path.home().resolve()


def _live_site_packages_roots() -> tuple[Path, ...]:
    roots: list[Path] = []
    for key in ("purelib", "platlib"):
        raw = sysconfig.get_paths().get(key)
        if raw:
            p = Path(raw).resolve(strict=False)
            if p not in roots:
                roots.append(p)
    return tuple(roots)


def assert_test_mode_isolation(paths: Sequence[Path]) -> None:
    """Under SULDE_TEST_MODE=1, refuse writes under real OS home or live site-packages."""
    if os.environ.get("SULDE_TEST_MODE", "").strip().lower() not in {"1", "true", "yes", "on"}:
        return
    temp_dir, real_home = Path(tempfile.gettempdir()).resolve(), _os_real_home()
    site_roots = _live_site_packages_roots()
    for path in paths:
        resolved = path.expanduser().resolve(strict=False)
        if resolved.is_relative_to(temp_dir):
            continue
        if resolved.is_relative_to(real_home):
            raise SealedRollbackError(f"SULDE_TEST_MODE=1 refuses writing under real home: {path}")
        if any(resolved.is_relative_to(sr) for sr in site_roots):
            raise SealedRollbackError(f"SULDE_TEST_MODE=1 refuses writing under live site-packages: {path}")


def _safe_id(value: Any, label: str) -> str:
    if not isinstance(value, str) or value != value.strip() or not _SAFE_ID_RE.fullmatch(value):
        raise SealedRollbackError(f"invalid {label}: {value!r}")
    if value in {".", ".."} or ".." in value or any(ch in value for ch in ("/", "\\", ":")):
        raise SealedRollbackError(f"invalid {label}: {value!r}")
    return value


def _require_safe(path: Path, label: str, *, stop_at: Path | None = None) -> None:
    if is_reparse_or_symlink(path) or is_reparse_or_symlink(path.parent) or has_symlink_ancestor(path, stop_at=stop_at):
        raise SealedRollbackError(f"refusing symlink or reparse {label}: {path}")


def _sha256_file(path: Path) -> tuple[str, int]:
    digest, size = hashlib.sha256(), 0
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk); size += len(chunk)
    return digest.hexdigest(), size


def _read_regular_file(path: Path) -> bytes:
    if is_reparse_or_symlink(path) or not stat.S_ISREG(path.lstat().st_mode):
        raise SealedRollbackError(f"refusing symlink or non-regular file: {path}")
    with path.open("rb") as fh:
        return fh.read()


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    _require_safe(path, "write target")
    path.parent.mkdir(parents=True, exist_ok=True)
    _require_safe(path, "write target")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data); fh.flush(); os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> str:
    raw = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
    _atomic_write_bytes(path, raw)
    return hashlib.sha256(raw).hexdigest()


def _compute_tree_digest(files: Mapping[str, Mapping[str, Any]]) -> str:
    digest = hashlib.sha256()
    for rel in sorted(files):
        rel_b = rel.encode("utf-8")
        digest.update(len(rel_b).to_bytes(8, "big") + rel_b + str(files[rel]["sha256"]).encode("ascii") + b"\n")
    return digest.hexdigest()


def compute_tree_manifest(root: Path, *, ignore_pycache: bool = True) -> tuple[dict[str, dict[str, Any]], str]:
    """Walk *root* refusing symlinks/reparse points and compute per-file SHA-256 + tree digest."""
    if is_reparse_or_symlink(root) or has_symlink_ancestor(root) or not root.is_dir():
        raise SealedRollbackError(f"invalid or symlinked tree root: {root}")
    files: dict[str, dict[str, Any]] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        cur = Path(dirpath)
        if cur != root and (is_reparse_or_symlink(cur) or has_symlink_ancestor(cur, stop_at=root)):
            raise SealedRollbackError(f"refusing symlink or reparse directory: {cur}")
        dirnames[:] = [d for d in sorted(dirnames) if not (ignore_pycache and d == "__pycache__")]
        if bad_d := next((cur / d for d in dirnames if is_reparse_or_symlink(cur / d)), None):
            raise SealedRollbackError(f"refusing symlink or reparse directory: {bad_d}")
        for fname in sorted(filenames):
            if ignore_pycache and fname.casefold().endswith(".pyc"):
                continue
            fpath = cur / fname
            if is_reparse_or_symlink(fpath) or not stat.S_ISREG(fpath.lstat().st_mode):
                raise SealedRollbackError(f"refusing symlink or non-regular file: {fpath}")
            sha, size = _sha256_file(fpath)
            files[fpath.relative_to(root).as_posix()] = {"sha256": sha, "bytes": size}
    return files, _compute_tree_digest(files)


def _copy_regular_tree(src: Path, dst: Path, *, ignore_pycache: bool = True) -> tuple[dict[str, dict[str, Any]], str]:
    if is_reparse_or_symlink(src) or has_symlink_ancestor(src) or not src.is_dir() or os.path.lexists(dst):
        raise SealedRollbackError(f"invalid source or existing destination: {src} -> {dst}")
    dst.mkdir(parents=True, exist_ok=False)
    src_files, src_sha = compute_tree_manifest(src, ignore_pycache=ignore_pycache)
    for rel in sorted(src_files):
        dfile = dst / rel; dfile.parent.mkdir(parents=True, exist_ok=True); shutil.copy2(src / rel, dfile)
    dst_files, dst_sha = compute_tree_manifest(dst, ignore_pycache=False)
    if dst_sha != src_sha or dst_files != src_files:
        raise SealedRollbackError(f"copy verification mismatch for {src.name}")
    return dst_files, dst_sha


def _absent_entry(source_path: str | None) -> dict[str, Any]:
    return {"present": False, "source_path": source_path, "file_count": 0, "tree_sha256": None, "files": {}}


def _invalid_verify(snap_id: str | None, snap_path: str | None, reason: str, manifest: Any = None) -> dict[str, Any]:
    return {"valid": False, "snapshot_id": snap_id, "snapshot_path": snap_path, "manifest": manifest, "failure_reasons": [reason]}


def _cleanup_tree(path: Path | None, errors: list[str]) -> None:
    if path is None or not os.path.lexists(path):
        return
    try:
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode) and not stat.S_ISLNK(mode):
            shutil.rmtree(path)
        else:
            path.unlink()
    except OSError as exc:
        errors.append(f"cleanup_error:{path.name}:{type(exc).__name__}")


def snapshot_previous_release(
    snapshot_dir: Path | str, targets: Mapping[str, Path | str | None], sulde_home: Path | str, *, label: str | None = None
) -> dict[str, Any]:
    """Seal an atomic SHA-256 verified snapshot of release targets and host-features.json."""
    snap_base, home_root = Path(snapshot_dir).expanduser(), Path(sulde_home).expanduser()
    assert_test_mode_isolation([snap_base])
    _require_safe(snap_base, "snapshot_dir")
    _require_safe(home_root, "sulde_home")
    snap_base.mkdir(parents=True, exist_ok=True)
    now_dt = datetime.now(timezone.utc)
    clean_lbl = _SAFE_LABEL_RE.sub("-", label.strip()).strip("-")[:32] if isinstance(label, str) and label.strip() else None
    snap_id = _safe_id(f"{now_dt.strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(4)}" + (f"-{clean_lbl}" if clean_lbl else ""), "snapshot_id")
    snap_root = snap_base / snap_id
    snap_root.mkdir(parents=True, exist_ok=False)

    t_manifest: dict[str, Any] = {}
    try:
        for name in sorted(targets):
            _safe_id(name, "target name")
            if (raw_p := targets[name]) is None:
                t_manifest[name] = _absent_entry(None); continue
            src = Path(raw_p).expanduser()
            _require_safe(src, f"target {name}")
            if not src.exists():
                t_manifest[name] = _absent_entry(str(src.resolve(strict=False))); continue
            files, tree_sha = _copy_regular_tree(src, snap_root / "targets" / name, ignore_pycache=True)
            t_manifest[name] = {"present": True, "source_path": str(src.resolve()), "file_count": len(files), "tree_sha256": tree_sha, "files": files}
        if not any(item.get("present") for item in t_manifest.values()):
            raise SealedRollbackError("no existing release targets found to snapshot")

        hf_src = home_root / HOST_FEATURES_FILENAME
        _require_safe(hf_src, "host-features.json")
        if hf_src.is_file():
            hf_raw = _read_regular_file(hf_src)
            _atomic_write_bytes(snap_root / HOST_FEATURES_FILENAME, hf_raw)
            hf_meta: dict[str, Any] = {"present": True, "source_path": str(hf_src.resolve()), "sha256": hashlib.sha256(hf_raw).hexdigest(), "bytes": len(hf_raw)}
        else:
            hf_meta = {"present": False, "source_path": str(hf_src.resolve(strict=False)), "sha256": None, "bytes": 0}

        manifest = {"schema": SEALED_SNAPSHOT_SCHEMA, "schema_version": SCHEMA_VERSION, "snapshot_id": snap_id, "label": clean_lbl, "created_at": now_dt.isoformat(), "targets": t_manifest, "host_features": hf_meta}
        msha = _atomic_write_json(snap_root / MANIFEST_FILENAME, manifest)
        _atomic_write_bytes(snap_root / MANIFEST_SHA_FILENAME, f"{msha}\n".encode("ascii"))
        _atomic_write_json(snap_base / LATEST_FILENAME, {"schema": SEALED_SNAPSHOT_SCHEMA, "schema_version": SCHEMA_VERSION, "snapshot_id": snap_id, "manifest_sha256": msha, "created_at": now_dt.isoformat(), "label": clean_lbl})
    except BaseException:
        _cleanup_tree(snap_root, [])
        raise
    return {**manifest, "snapshot_path": str(snap_root), "manifest_sha256": msha}


def _verify_targets_and_hf(snap_root: Path, manifest: Mapping[str, Any], reasons: list[str]) -> None:
    targets = manifest.get("targets")
    if not isinstance(targets, dict) or not targets:
        reasons.append("manifest_targets_invalid")
    else:
        targets_root = snap_root / "targets"
        for name, meta in sorted(targets.items()):
            try:
                _safe_id(name, "target name")
            except SealedRollbackError:
                reasons.append("invalid_target_key"); continue
            if not isinstance(meta, dict) or type(meta.get("present")) is not bool:
                reasons.append(f"invalid_target_meta:{name}"); continue
            if not meta["present"]:
                continue
            if not isinstance(meta.get("files"), dict) or not isinstance(meta.get("tree_sha256"), str) or not _SHA256_HEX_RE.fullmatch(meta["tree_sha256"]):
                reasons.append(f"invalid_target_meta:{name}"); continue
            checked = safe_relative_under(name, targets_root) if targets_root.is_dir() else None
            if checked is None:
                reasons.append(f"target_path_escape:{name}"); continue
            try:
                files, tree_sha = compute_tree_manifest(checked[1], ignore_pycache=False)
            except (SealedRollbackError, OSError):
                reasons.append(f"target_unreadable:{name}"); continue
            if files != meta["files"] or tree_sha != meta["tree_sha256"]:
                reasons.append(f"target_sha256_mismatch:{name}")

    hf = manifest.get("host_features")
    if not isinstance(hf, dict) or type(hf.get("present")) is not bool:
        reasons.append("invalid_host_features_meta")
    elif hf["present"]:
        hpath = snap_root / HOST_FEATURES_FILENAME
        if not hpath.is_file() or is_reparse_or_symlink(hpath):
            reasons.append("host_features_missing_or_unsafe")
        elif hashlib.sha256(hraw := _read_regular_file(hpath)).hexdigest() != hf.get("sha256") or len(hraw) != hf.get("bytes"):
            reasons.append("host_features_sha256_mismatch")


def verify_snapshot_integrity(snapshot_dir: Path | str, *, snapshot_id: str | None = None) -> dict[str, Any]:
    """Verify MANIFEST.sha256, MANIFEST.json, and every archived file SHA-256 fail-closed."""
    snap_base, reasons, exp_msha = Path(snapshot_dir).expanduser(), [], None
    if not snap_base.is_dir() or is_reparse_or_symlink(snap_base) or has_symlink_ancestor(snap_base):
        return _invalid_verify(None, None, "snapshot_dir_missing_or_unsafe")
    if snapshot_id is None:
        lpath = snap_base / LATEST_FILENAME
        if not lpath.is_file() or is_reparse_or_symlink(lpath):
            return _invalid_verify(None, None, "latest_pointer_missing_or_unsafe")
        try:
            latest = json.loads(_read_regular_file(lpath).decode("utf-8"))
            if not isinstance(latest, dict):
                return _invalid_verify(None, None, "latest_not_dict")
            snapshot_id = _safe_id(latest.get("snapshot_id"), "snapshot_id")
            raw_msha = latest.get("manifest_sha256")
            if not isinstance(raw_msha, str) or not _SHA256_HEX_RE.fullmatch(raw_msha):
                return _invalid_verify(snapshot_id, None, "latest_manifest_sha256_invalid")
            exp_msha = raw_msha
        except (SealedRollbackError, OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            return _invalid_verify(None, None, f"latest_invalid:{type(exc).__name__}")
    else:
        try:
            snapshot_id = _safe_id(snapshot_id, "snapshot_id")
        except SealedRollbackError:
            return _invalid_verify(None, None, "invalid_snapshot_id")

    checked_snap = safe_relative_under(snapshot_id, snap_base)
    if checked_snap is None:
        return _invalid_verify(snapshot_id, None, "snapshot_path_escape")
    snap_root = checked_snap[1]
    mpath, spath = snap_root / MANIFEST_FILENAME, snap_root / MANIFEST_SHA_FILENAME
    if not snap_root.is_dir() or not mpath.is_file() or is_reparse_or_symlink(mpath):
        return _invalid_verify(snapshot_id, str(snap_root), "manifest_missing_or_unsafe")

    mraw = _read_regular_file(mpath)
    actual_msha = hashlib.sha256(mraw).hexdigest()
    if not spath.is_file() or is_reparse_or_symlink(spath):
        reasons.append("manifest_seal_missing_or_unsafe")
    else:
        sealed_sha = _read_regular_file(spath).decode("ascii", errors="replace").strip()
        if not _SHA256_HEX_RE.fullmatch(sealed_sha) or sealed_sha != actual_msha:
            reasons.append("manifest_seal_sha256_mismatch")
    if exp_msha is not None and actual_msha != exp_msha:
        reasons.append("latest_manifest_sha256_mismatch")
    try:
        manifest = json.loads(mraw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return _invalid_verify(snapshot_id, str(snap_root), "manifest_invalid_json")
    if not isinstance(manifest, dict) or manifest.get("schema") != SEALED_SNAPSHOT_SCHEMA or manifest.get("schema_version") != SCHEMA_VERSION:
        return _invalid_verify(snapshot_id, str(snap_root), "manifest_schema_invalid", manifest)
    _verify_targets_and_hf(snap_root, manifest, reasons)
    return {"valid": not reasons, "snapshot_id": snapshot_id, "snapshot_path": str(snap_root), "manifest_sha256": actual_msha, "manifest": manifest, "failure_reasons": reasons}


def _swap_target_dir(dst: Path, staged: Path | None, prev: Path, expected_sha: str | None, swapped: list[tuple[Path, Path | None]]) -> None:
    moved_prev: Path | None = None
    if os.path.lexists(dst):
        os.replace(dst, prev); moved_prev = prev
    else:
        dst.parent.mkdir(parents=True, exist_ok=True)
    swapped.append((dst, moved_prev))
    if staged is not None:
        os.replace(staged, dst)
        if compute_tree_manifest(dst, ignore_pycache=False)[1] != expected_sha:
            raise SealedRollbackError(f"post-rollback tree_sha256 mismatch at {dst}")


def _abort_restore(swapped: list[tuple[Path, Path | None]], staged_items: Sequence[Any], hf_dst: Path | None, hf_prev: bytes | None, hf_mod: bool, nonce: str) -> list[str]:
    errs: list[str] = []
    if hf_mod and hf_dst is not None:
        try:
            _atomic_write_bytes(hf_dst, hf_prev) if hf_prev is not None else hf_dst.unlink(missing_ok=True)
        except (SealedRollbackError, OSError) as exc:
            errs.append(f"restore_hf_error:{type(exc).__name__}")
    for dst, prev_path in reversed(swapped):
        failed_tmp = dst.parent / f".rollback-failed-{dst.name}-{nonce}"
        try:
            if os.path.lexists(dst):
                os.replace(dst, failed_tmp)
        except OSError as exc:
            errs.append(f"restore_move_failed:{dst.name}:{type(exc).__name__}")
        try:
            if prev_path is not None and os.path.lexists(prev_path) and not os.path.lexists(dst):
                os.replace(prev_path, dst)
        except OSError as exc:
            errs.append(f"restore_prev_failed:{dst.name}:{type(exc).__name__}")
        _cleanup_tree(failed_tmp, errs)
    for _, _, staged_dir, _, _ in staged_items:
        _cleanup_tree(staged_dir, errs)
    return errs


def rollback_to_snapshot(
    snapshot_dir: Path | str, *, snapshot_id: str | None = None,
    targets: Mapping[str, Path | str | None] | None = None, sulde_home: Path | str | None = None, dry_run: bool = False,
) -> dict[str, Any]:
    """Verify sealed snapshot integrity and atomically roll back targets + host-features.json."""
    check = verify_snapshot_integrity(snapshot_dir, snapshot_id=snapshot_id)
    if not check["valid"]:
        raise SealedRollbackError(f"snapshot integrity check failed: {', '.join(check['failure_reasons'])}")
    manifest, snap_root, overrides = check["manifest"], Path(check["snapshot_path"]), targets or {}
    plan: list[tuple[str, Path, dict[str, Any]]] = []
    for name, meta in sorted((manifest.get("targets") or {}).items()):
        _safe_id(name, "target name")
        if (dst_raw := overrides.get(name) if name in overrides else meta.get("source_path")) is None:
            continue
        dst = Path(dst_raw).expanduser(); _require_safe(dst, "rollback destination")
        plan.append((name, dst, meta))
    if not plan or not any(m.get("present") for _, _, m in plan):
        raise SealedRollbackError("no targets configured or present for rollback")

    hf_meta = manifest.get("host_features") or {}
    hf_dst = (Path(sulde_home).expanduser() / HOST_FEATURES_FILENAME) if sulde_home is not None else (Path(hf_meta["source_path"]).expanduser() if hf_meta.get("source_path") else None)
    if hf_dst is not None:
        _require_safe(hf_dst, "host-features destination")
    if not dry_run:
        assert_test_mode_isolation([dst for _, dst, _ in plan] + ([hf_dst] if hf_dst is not None else []))
    if dry_run:
        return {"schema": SEALED_SNAPSHOT_SCHEMA, "status": "dry_run", "snapshot_id": check["snapshot_id"], "verified_snapshot": True, "targets": {n: {"destination": str(d), "present": bool(m.get("present")), "tree_sha256": m.get("tree_sha256")} for n, d, m in plan}, "host_features": {"destination": str(hf_dst) if hf_dst else None, "present": bool(hf_meta.get("present")), "sha256": hf_meta.get("sha256")}}

    nonce, staged_items, swapped, hf_prev, hf_mod = secrets.token_hex(4), [], [], None, False
    try:
        for name, dst, meta in plan:
            dst.parent.mkdir(parents=True, exist_ok=True)
            prev_p, staged_dir = dst.parent / f".rollback-prev-{name}-{nonce}", None
            if meta.get("present"):
                checked_src = safe_relative_under(name, snap_root / "targets")
                if checked_src is None:
                    raise SealedRollbackError(f"archived target path escape: {name}")
                staged_dir = dst.parent / f".rollback-stage-{name}-{nonce}"
                if _copy_regular_tree(checked_src[1], staged_dir, ignore_pycache=False)[1] != meta.get("tree_sha256"):
                    raise SealedRollbackError(f"staged tree_sha256 mismatch for {name}")
            staged_items.append((name, dst, staged_dir, prev_p, meta))
        for _name, dst, staged_dir, prev_p, meta in staged_items:
            _swap_target_dir(dst, staged_dir, prev_p, meta.get("tree_sha256"), swapped)
        if hf_dst is not None:
            hf_prev = _read_regular_file(hf_dst) if hf_dst.is_file() else None
            if hf_meta.get("present"):
                _atomic_write_bytes(hf_dst, _read_regular_file(snap_root / HOST_FEATURES_FILENAME)); hf_mod = True
                if hashlib.sha256(_read_regular_file(hf_dst)).hexdigest() != hf_meta.get("sha256"):
                    raise SealedRollbackError("post-rollback host-features.json sha256 mismatch")
            elif hf_dst.is_file():
                hf_dst.unlink(); hf_mod = True
    except BaseException:
        _abort_restore(swapped, staged_items, hf_dst, hf_prev, hf_mod, nonce); raise

    cleanup_errors: list[str] = []
    for _, prev_path in swapped:
        _cleanup_tree(prev_path, cleanup_errors)
    return {"schema": SEALED_SNAPSHOT_SCHEMA, "status": "rolled_back", "snapshot_id": check["snapshot_id"], "verified_post_rollback": True, "cleanup_errors": cleanup_errors, "targets": {n: {"destination": str(d), "present": bool(m.get("present")), "tree_sha256": m.get("tree_sha256"), "file_count": int(m.get("file_count", 0))} for n, d, m in plan}, "host_features": {"destination": str(hf_dst) if hf_dst else None, "present": bool(hf_meta.get("present")), "sha256": hf_meta.get("sha256")}}
