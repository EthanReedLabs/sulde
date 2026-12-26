"""Lock-free multi-worktree conflict radar and independent atomic task claim files."""

from __future__ import annotations

import argparse, hashlib, json, os, subprocess, time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sulde.hygiene import Finding, HygieneConfig, HygieneConfigError, acquire_file_lock, config_from_mapping, register_section_parser
from sulde.paths import kb_home
from sulde.platform.file_lock import lock_exclusive_nonblocking, unlock
from sulde.platform.path_guard import open_regular_lock

_GIT_FLAGS = ("git", "--no-pager", "--no-lazy-fetch", "--no-optional-locks", "-c", "core.fsmonitor=")
_STRIP_GIT_ENV = frozenset({"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES"})


def _valid_ref(ref: str) -> bool:
    return bool(ref) and not ref.startswith("-") and not any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in ref)


@dataclass(frozen=True)
class WorktreeConfig:
    integration_branch: str = ""
    max_worktrees: int = 8
    claim_ttl_seconds: int = 3600


@dataclass(frozen=True)
class WorktreeRadarReport:
    integration_branch: str
    worktrees: tuple[dict[str, Any], ...]
    conflicts: tuple[dict[str, Any], ...]
    findings: tuple[Finding, ...]
    def to_dict(self) -> dict[str, Any]:
        return {"integration_branch": self.integration_branch, "worktrees": list(self.worktrees), "conflicts": list(self.conflicts), "findings": [f.to_dict() for f in self.findings]}


def register_cli_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--worktree-conflicts", action="store_true", help="Detect overlapping file edits across active git worktrees")


def parse_worktree_config(raw: Any) -> WorktreeConfig:
    if not raw:
        return WorktreeConfig()
    if not isinstance(raw, dict):
        raise HygieneConfigError("hygiene.worktree_radar must be a mapping")
    raw_ib, mw, ttl = raw.get("integration_branch"), raw.get("max_worktrees", 8), raw.get("claim_ttl_seconds", 3600)
    if (raw_ib is not None and (not isinstance(raw_ib, str) or (raw_ib and not _valid_ref(raw_ib)))) or isinstance(mw, bool) or not isinstance(mw, int) or mw <= 0 or isinstance(ttl, bool) or not isinstance(ttl, int) or ttl <= 0:
        raise HygieneConfigError("hygiene.worktree_radar invalid")
    return WorktreeConfig(raw_ib or "", mw, ttl)


register_section_parser("worktree_radar", parse_worktree_config)


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    env = {k: v for k, v in os.environ.items() if k not in _STRIP_GIT_ENV}
    env.update({"GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"})
    return subprocess.run([*_GIT_FLAGS, *args], cwd=cwd, capture_output=True, env=env, check=False, timeout=5)


def _resolve_git_common_dir(root: Path) -> Path | None:
    """Locate the git common dir without spawning a subprocess."""
    for parent in (root, *root.parents):
        dot_git = parent / ".git"
        if dot_git.is_dir():
            return dot_git
        if dot_git.is_file():
            try:
                line = dot_git.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                return None
            if not line.startswith("gitdir:"):
                return None
            raw = line.split(":", 1)[1].strip()
            git_dir = Path(raw) if Path(raw).is_absolute() else (parent / raw).resolve()
            commondir = git_dir / "commondir"
            if commondir.is_file():
                try:
                    cd = commondir.read_text(encoding="utf-8", errors="replace").strip()
                    return (Path(cd) if Path(cd).is_absolute() else (git_dir / cd)).resolve()
                except OSError:
                    return git_dir
            return git_dir
    return None


def _load_packed_refs(common_dir: Path) -> set[str]:
    pr_file = common_dir / "packed-refs"
    if not pr_file.is_file():
        return set()
    try:
        lines = pr_file.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return set()
    return {
        ln.split(" ", 1)[1].strip()
        for ln in lines
        if ln and not ln.startswith(("#", "^")) and " " in ln
    }


def detect_integration_branch(root: Path, configured: str = "") -> str:
    cands = ([configured] if _valid_ref(configured) else []) + ["dev", "main", "master"]
    common_dir = _resolve_git_common_dir(root)
    if common_dir is None:
        return next((c for c in cands if _git(root, "rev-parse", "--verify", "--quiet", "--end-of-options", f"refs/heads/{c}").returncode == 0), "HEAD")
    packed_refs: set[str] | None = None
    for cand in cands:
        if (common_dir / "refs" / "heads" / cand).is_file():
            return cand
        if packed_refs is None:
            packed_refs = _load_packed_refs(common_dir)
        if f"refs/heads/{cand}" in packed_refs:
            return cand
    return "HEAD"


def _touched_files(wt_path: Path, base: str) -> set[str]:
    touched: set[str] = set()
    if (st := _git(wt_path, "status", "--porcelain=v1", "--untracked-files=no", "-z")).returncode == 0:
        it = iter(st.stdout.split(b"\x00"))
        for rec in it:
            if len(rec) > 3:
                touched.add(rec[3:].decode("utf-8", errors="replace").replace("\\", "/"))
                if (b"R" in rec[:2] or b"C" in rec[:2]) and (orig := next(it, b"")):
                    touched.add(orig.decode("utf-8", errors="replace").replace("\\", "/"))
    if base and base != "HEAD" and _valid_ref(base) and (df := _git(wt_path, "diff", "--name-only", "--no-ext-diff", "--no-textconv", "-z", "--end-of-options", f"{base}...HEAD", "--")).returncode == 0:
        touched.update(r.decode("utf-8", errors="replace").replace("\\", "/") for r in df.stdout.split(b"\x00") if r)
    return touched


def list_active_claims(root: Path, *, home: Path | None = None, now: float | None = None) -> list[dict[str, Any]]:
    ts, claim_dir, active = (time.time() if now is None else now), _claim_file(root, "_", home).parent, []
    for p in (sorted(claim_dir.glob("*.json")) if claim_dir.is_dir() else ()):
        try:
            if isinstance(rec := json.loads(p.read_text(encoding="utf-8")), dict) and (ts - float(rec.get("heartbeat_at", 0))) < float(rec.get("ttl_seconds", 3600)):
                active.append(rec)
        except (OSError, ValueError, TypeError):
            continue
    return active


def scan_worktree_conflicts(root: Path, config: HygieneConfig | dict[str, Any] | None = None) -> WorktreeRadarReport:
    cfg = config if isinstance(config, HygieneConfig) else config_from_mapping(config)
    wcfg, root_res = (v if isinstance(v := cfg.sections.get("worktree_radar"), WorktreeConfig) else parse_worktree_config(v)), Path(root).resolve()
    if not any((p / ".git").exists() for p in (root_res, *root_res.parents)):
        return WorktreeRadarReport("HEAD", (), (), ())
    base, proc = detect_integration_branch(root_res, wcfg.integration_branch), _git(root_res, "-c", "core.quotePath=false", "worktree", "list", "--porcelain")
    if proc.returncode != 0:
        return WorktreeRadarReport(base, (), (), ())
    parsed, cur = [], {}
    for ln in proc.stdout.decode("utf-8", errors="replace").splitlines() + [""]:
        if not ln.strip():
            parsed.append(cur) if cur.get("worktree") else None
            cur = {}
        else:
            k, _, v = ln.partition(" ")
            cur[k] = v.strip()
    wts, owners = [], {}
    for wp, item in [(p, i) for i in parsed if (p := Path(i["worktree"])).is_dir()][: wcfg.max_worktrees]:
        branch, files = item.get("branch", "").removeprefix("refs/heads/") or "detached", sorted(_touched_files(wp, base))
        wts.append({"path": wp.as_posix(), "branch": branch, "touched_count": len(files)})
        [owners.setdefault(f, []).append({"path": wp.as_posix(), "branch": branch}) for f in files]
    conflicts = [{"path": f, "worktrees": refs} for f, refs in sorted(owners.items()) if len(refs) >= 2]
    findings = [Finding("worktree_radar", "worktree_file_conflict", c["path"], ", ".join(r["branch"] for r in c["worktrees"]), len(c["worktrees"]), 1, f"{c['path']} modified concurrently in {len(c['worktrees'])} worktrees ({', '.join(r['branch'] for r in c['worktrees'])})", "warning", 1) for c in conflicts]
    return WorktreeRadarReport(base, tuple(wts), tuple(conflicts), tuple(findings))


def _claim_file(root: Path, task_id: str, home: Path | None) -> Path:
    base = Path(home).expanduser().resolve() if home is not None else kb_home()
    return base / "claims" / hashlib.sha256(os.fsencode(Path(root).resolve())).hexdigest()[:16] / f"{hashlib.sha256(task_id.encode('utf-8')).hexdigest()[:16]}.json"


def claim_task(root: Path, task_id: str, owner: str, *, ttl_seconds: int = 3600, home: Path | None = None, now: float | None = None) -> dict[str, Any]:
    """Atomic CAS claim using file_lock + TTL heartbeat (zero os.kill, zero ACTIVE.md writes)."""
    ts, path = (time.time() if now is None else now), _claim_file(root, task_id, home)
    try:
        guard = open_regular_lock(path.with_suffix(".lock"))
    except OSError as err:
        return {"claimed": False, "task_id": task_id, "reason": f"unsafe_lock: {err}"}
    with guard:
        if not acquire_file_lock(guard, lock_exclusive_nonblocking):
            return {"claimed": False, "task_id": task_id, "reason": "lock_contended"}
        try:
            if path.is_file():
                try:
                    cur = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(cur, dict) and cur.get("owner") != owner and (rem := float(cur.get("ttl_seconds", ttl_seconds)) - (ts - float(cur.get("heartbeat_at", 0)))) > 0:
                        return {"claimed": False, "task_id": task_id, "holder": cur.get("owner"), "expires_in": int(rem)}
                except (OSError, ValueError, TypeError):
                    pass
            rec, tmp = {"task_id": task_id, "owner": owner, "heartbeat_at": ts, "ttl_seconds": ttl_seconds}, path.parent / f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp"
            tmp.write_text(json.dumps(rec, sort_keys=True) + "\n", encoding="utf-8")
            os.replace(tmp, path)
            return {"claimed": True, **rec}
        finally:
            unlock(guard)


def release_task_claim(root: Path, task_id: str, owner: str, *, home: Path | None = None) -> bool:
    if not (path := _claim_file(root, task_id, home)).is_file():
        return False
    try:
        guard = open_regular_lock(path.with_suffix(".lock"))
    except OSError:
        return False
    with guard:
        if not acquire_file_lock(guard, lock_exclusive_nonblocking):
            return False
        try:
            cur = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
            if isinstance(cur, dict) and cur.get("owner") == owner:
                path.unlink(missing_ok=True)
                return True
        except (OSError, ValueError, TypeError):
            return False
        finally:
            unlock(guard)
    return False
