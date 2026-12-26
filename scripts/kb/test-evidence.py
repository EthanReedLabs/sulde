#!/usr/bin/env python3
"""Plan, run, reuse and expire exact Sulde test evidence."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import re
import runpy
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Iterable


sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "scripts" / "kb" / "run-isolated-tests.py"
SCHEMA = "sulde-test-evidence-v2"
LEGACY_SCHEMAS = frozenset({"sulde-test-evidence-v1", SCHEMA})
V3_SCHEMA = "sulde-test-evidence-v3"
DEFAULT_TTL_DAYS = 30
DEFAULT_MAX_RECORDS = 250
GC_INTERVAL_SECONDS = 24 * 60 * 60
DEPENDENCY_MAX_FILES = 16384
DEPENDENCY_MAX_BYTES = 512 * 1024 * 1024
DEPENDENCY_MAX_SECONDS = 1.0
SOURCE_BYTECODE_ROOTS = (
    "hooks",
    "integrations/codex/plugins/sulde",
    "scripts",
    "tests",
)

_REFACTOR_PREFIXES = (
    "sulde/",
    "scripts/kb/guardian_advisory.py",
    "scripts/kb/run-isolated-tests.py",
    "scripts/release/install_codex_plugin.py",
    "scripts/release/candidate_codex_plugin.py",
    "integrations/codex/plugins/sulde/scripts/",
    "hooks/",
)

_QUERY_TESTS = ("tests.test_event_query_bounds", "tests.test_event_query_recovery", "tests.test_event_query_entry")

_EXECUTION_INPUT_TESTS = (
    "tests.test_outcome_execution_method", "tests.test_goal_method_alignment",
    "tests.test_execution_input_adaptation", "tests.test_execution_input_boundaries",
    "tests.test_diagnostic_prompt", "tests.test_diagnostic_entry",
    "tests.test_prediction_checkpoint", "tests.test_guardian_s2_runtime",
    "tests.test_guardian_s2_dispatch", "tests.test_engineering_phase2",
    "tests.test_global_advisory", "tests.test_mcp_connection",
    "tests.test_stage_plugin", "tests.test_stage_release_inventory",
)

_GOAL_TESTS = (
    "tests.test_goal_feedback", "tests.test_goal_method_alignment",
    "tests.test_outcome_result_closure", "tests.test_interactive_feedback",
    "tests.test_read_set_limits", "tests.test_completion_boundary",
    "tests.test_engineering_entry", "tests.test_mcp_connection",
)

_IMPACT_MAP = {
    "scripts/kb/legacy_ledger_inspect.py": ("tests.test_legacy_ledger_inspect",),
    "scripts/kb/provider_events.py": ("tests.test_provider_events",),
    "scripts/kb/life-cycle.py": ("tests.test_life_cycle", "tests.test_operational_readiness"),
    "scripts/kb/self-repair.py": ("tests.test_self_repair", "tests.test_life_cycle"),
    "scripts/kb/organ-evolution.py": ("tests.test_organ_evolution", "tests.test_life_cycle"),
    "scripts/kb/event_contract.py": ("tests.test_event_observer", "tests.test_event_summary", "tests.test_status_read_only") + _QUERY_TESTS,
    "scripts/kb/event_observer.py": ("tests.test_event_observer", "tests.test_event_summary", "tests.test_status_read_only") + _QUERY_TESTS,
    "scripts/kb/event-observer.py": ("tests.test_event_observer",) + _QUERY_TESTS,
    "scripts/kb/event_projection_cache.py": ("tests.test_event_observer", "tests.test_event_summary", "tests.test_status_read_only") + _QUERY_TESTS,
    "scripts/kb/event_summary.py": (
        "tests.test_event_summary_baseline", "tests.test_event_summary",
        "tests.test_status_read_only", "tests.test_event_observer",
    ) + _QUERY_TESTS,
    "scripts/kb/event_query.py": _QUERY_TESTS + ("tests.test_kb_mcp_entry",),
    "tools/kb-mcp/server.py": ("tests.test_kb_mcp_entry",) + _QUERY_TESTS,
    "scripts/kb/observation_privacy.py": ("tests.test_observation_privacy", "tests.test_event_summary") + _QUERY_TESTS,
    "scripts/kb/agent-experience.py": ("tests.test_agent_experience", "tests.test_test_evidence"),
    "scripts/kb/agent-runtime.py": ("tests.test_agent_runtime",),
    "scripts/kb/test-evidence.py": ("tests.test_test_evidence", "tests.test_test_selection", "tests.test_verification_reuse_diagnostics",
        "tests.test_dependency_content_reuse", "tests.test_experience_test_selection_entry"),
    "scripts/kb/execution_method.py": _EXECUTION_INPUT_TESTS,
    "scripts/kb/goal_feedback.py": _GOAL_TESTS,
    "scripts/kb/prediction_checkpoint.py": (
        "tests.test_prediction_checkpoint", "tests.test_execution_input_boundaries",
        "tests.test_r3_real_entry_chain", "tests.test_runtime_adapters",
        "tests.test_execution_assistance", "tests.test_task_context",
        "tests.test_engineering_assembly", "tests.test_engineering_entry",
    ),
    "skills/intent-guardian/SKILL.md": _EXECUTION_INPUT_TESTS + ("tests.test_agent_owned_human_decisions",),
    "skills/dispatch-task/SKILL.md": _EXECUTION_INPUT_TESTS + ("tests.test_model_dispatch_contract",),
    "spec/task-authoring.md": _EXECUTION_INPUT_TESTS + (
        "tests.test_model_dispatch_contract", "tests.test_task_authoring_contract"),
    "spec/requirement-evidence.md": _GOAL_TESTS + (
        "tests.test_stage_plugin", "tests.test_stage_release_inventory"),
    "scripts/kb/run-isolated-tests.py": ("tests.test_isolated_test_runner",),
    "scripts/release/candidate_codex_plugin.py": ("tests.test_candidate_codex_plugin",),
    "scripts/release/install_codex_plugin.py": ("tests.test_codex_plugin_install",),
    "scripts/release/install_claude_plugin.py": ("tests.test_install_claude_plugin",),
    "scripts/kb/claude_statusline.py": ("tests.test_configure_statusline", "tests.test_status_read_only", "tests.test_cli_packaging", "tests.test_install_claude_plugin", "tests.test_launcher_stale_hint"),
    "scripts/kb/launcher_contract.py": ("tests.test_launcher_contract", "tests.test_launcher_stale_hint", "tests.test_bootstrap_windows", "tests.test_cli_packaging", "tests.test_install_claude_plugin"),
    "scripts/kb/configure-statusline.py": ("tests.test_configure_statusline", "tests.test_install_claude_plugin"),
    "scripts/kb/bootstrap.sh": ("tests.test_configure_statusline", "tests.test_bootstrap_windows", "tests.test_launcher_contract"),
    "scripts/release/install_transaction_journal.py": (
        "tests.test_install_transaction_journal", "tests.test_codex_plugin_install",
        "tests.test_guardian_u01_recovery",
    ),
    "scripts/kb/generation_fence.py": (
        "tests.test_orchestration_r3f", "tests.test_orchestration_r3_closeout",
        "tests.test_guardian_u01_recovery", "tests.test_codex_plugin_install",
    ),
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def evidence_root(kb_home: Path | None = None) -> Path:
    configured = os.environ.get("SULDE_TEST_EVIDENCE_HOME")
    if configured:
        return Path(configured).expanduser().resolve()
    selected_home = kb_home or os.environ.get("SULDE_KB_HOME")
    if selected_home:
        return Path(selected_home).expanduser().resolve().parent / "test-evidence"
    sulde_home = Path(os.environ.get("SULDE_HOME") or Path.home() / ".sulde")
    return (sulde_home / "data" / "test-evidence").expanduser().resolve()


def clean_source_bytecode(root: Path = ROOT) -> dict[str, int]:
    """Remove only derived Python bytecode from repository source roots.

    ``python -B`` prevents import caches, but ``py_compile`` writes bytecode
    explicitly and ignores that import setting.  Keeping this cleanup inside
    the supported test runner prevents those derived files from surviving an
    Agent validation pass or leaking into a staged plugin.
    """
    files_removed = 0
    directories: set[Path] = set()
    for relative in SOURCE_BYTECODE_ROOTS:
        base = root / relative
        if not base.is_dir() or base.is_symlink():
            continue
        for path in base.rglob("*"):
            if path.is_symlink():
                continue
            if path.is_dir() and path.name == "__pycache__":
                directories.add(path)
                continue
            if path.is_file() and path.suffix.casefold() in {".pyc", ".pyo"}:
                path.unlink()
                files_removed += 1
                if path.parent.name == "__pycache__":
                    directories.add(path.parent)
    directories_removed = 0
    for path in sorted(directories, key=lambda item: len(item.parts), reverse=True):
        try:
            path.rmdir()
        except OSError:
            continue
        directories_removed += 1
    return {
        "files_removed": files_removed,
        "directories_removed": directories_removed,
    }


def _git(*arguments: str, check: bool = True) -> str:
    completed = subprocess.run(
        ["git", "-C", str(ROOT), *arguments],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if check and completed.returncode != 0:
        raise RuntimeError((completed.stderr or completed.stdout).strip())
    return completed.stdout


def changed_paths(base: str) -> list[str]:
    values = {name for name in _git("diff", "--name-only", "--no-renames", "-z", f"{base}...HEAD").split("\0") if name}
    entries = iter(_git("status", "--porcelain=v1", "-z", "--untracked-files=all").split("\0"))
    for entry in entries:
        if not entry:
            continue
        values.add(entry[3:])
        if "R" in entry[:2] or "C" in entry[:2]:
            original = next(entries, "")
            if not original:
                raise ValueError("incomplete Git rename record")
            values.add(original)
    return sorted(values)


def _test_module(path: str) -> str | None:
    candidate = Path(path)
    if candidate.parent == Path("tests") and candidate.name.startswith("test_") and candidate.suffix == ".py":
        return ".".join(candidate.with_suffix("").parts)
    return None


def classify(paths: Iterable[str], *, requested: str = "auto") -> str:
    selected = tuple(sorted(set(paths)))
    # Companion tests and prose still participate in selection and identity;
    # their directory names alone do not make implementation breadth larger.
    implementation = tuple(path for path in selected
        if not path.startswith(("docs/", "tests/"))
        and Path(path).suffix.lower() not in {".md", ".txt", ".rst"})
    if (
        len(implementation) > 12
        or any(path.startswith(_REFACTOR_PREFIXES) for path in selected)
        or len({Path(path).parts[0] for path in implementation if Path(path).parts}) > 3
    ):
        inferred = "refactor"
    elif any(_unknown_executable(path) for path in selected):
        inferred = "refactor"
    else:
        inferred = "small" if len(selected) <= 3 else "medium"
    ranks = {"small": 0, "medium": 1, "refactor": 2}
    if requested == "auto":
        return inferred
    if requested not in ranks:
        raise ValueError("unknown test risk")
    return max((inferred, requested), key=ranks.__getitem__)


def _unknown_executable(path: str) -> bool:
    candidate = Path(path)
    executable = candidate.suffix.lower() in {".py", ".sh", ".bash", ".zsh", ".ps1", ".js", ".ts", ".tsx", ".mjs", ".cjs"}
    executable = executable or (bool(candidate.parts) and candidate.parts[0] in {"scripts", "hooks", "tools", "integrations"})
    known = path in _IMPACT_MAP or _test_module(path) is not None
    known = known or path.startswith("integrations/codex/plugins/sulde/scripts/")
    known = known or (ROOT / "tests" / f"test_{candidate.stem.replace('-', '_')}.py").is_file()
    return executable and not known


def impacted_tests(paths: Iterable[str], risk: str) -> list[str]:
    paths = tuple(paths)
    if risk == "refactor" or any(_unknown_executable(path) for path in paths):
        return []
    selected: set[str] = set()
    for path in paths:
        module = _test_module(path)
        if module:
            selected.add(module)
        selected.update(_IMPACT_MAP.get(path, ()))
        stem = Path(path).stem.replace("-", "_")
        candidate = ROOT / "tests" / f"test_{stem}.py"
        if candidate.is_file():
            selected.add(f"tests.test_{stem}")
        if path.startswith("integrations/codex/plugins/sulde/scripts/"):
            selected.update(
                {
                    "tests.test_codex_user_prompt_adapter",
                    "tests.test_codex_hook_bridge",
                }
            )
        if path.startswith("sulde/hygiene/"):
            selected.update(
                {
                    "tests.test_hygiene_structure",
                    "tests.test_hygiene_dead_modules",
                    "tests.test_hygiene_repo",
                    "tests.test_hygiene_doc_reality",
                }
            )
    if not selected:
        selected.add("tests.test_stage_release_inventory")
    return sorted(selected)


def experience_test_hints(paths: Iterable[str]) -> dict[str, Any]:
    """Only verified experience may add tests; weaker records stay diagnostic."""
    home_value = os.environ.get("SULDE_KB_HOME")
    if not home_value:
        return {
            "strategy": {"source": "default", "recommended_tests": [], "experience_ids": []},
            "diagnostic_hints": [],
            "unresolved_retained": 0,
            "matched": 0,
        }
    try:
        try:
            from sulde.loader import load_module as _load_module
        except ImportError:
            import sulde_paths as _bootstrap  # noqa: F401
            from sulde.loader import load_module as _load_module
        module = _load_module(Path(__file__).with_name("agent-experience.py"))
        return module.recall(
            Path(home_value).expanduser(),
            problem_type="test_selection",
            symptom=" ".join(paths),
            affected_components=paths,
            ttl_seconds=DEFAULT_TTL_DAYS * 86400,
            root=ROOT,
        )
    except (ImportError, OSError, ValueError):
        return {
            "strategy": {"source": "default", "recommended_tests": [], "experience_ids": []},
            "diagnostic_hints": [],
            "unresolved_retained": 0,
            "matched": 0,
        }


def plan(base: str, *, requested: str = "auto") -> dict[str, Any]:
    paths = changed_paths(base)
    risk = classify(paths, requested=requested)
    impact_graph = {path: impacted_tests([path], "medium") for path in paths}
    tests = (sorted({target for targets in impact_graph.values() for target in targets})
             if paths and risk != "refactor" else impacted_tests(paths, risk))
    experience = experience_test_hints(paths)
    if risk != "refactor" and tests:
        for module in experience["strategy"]["recommended_tests"]:
            candidate = ROOT / f"{module.replace('.', '/')}.py"
            if module.startswith("tests.test_") and candidate.is_file():
                tests.append(module)
        tests = sorted(set(tests))
    return {
        "schema": "sulde-test-plan-v1",
        "base": base,
        "baseline_commit": _git("rev-parse", base).strip(),
        "head": _git("rev-parse", "HEAD").strip(),
        "risk": risk,
        "changed_paths": paths,
        "tests": tests,
        "impact_graph": impact_graph,
        "consumer_coverage": "repository-map-and-filename-candidates-not-semantic-closure",
        "experience_recall": experience,
        "scope": {
            "changed_paths": paths,
            "selected_tests": tests,
            "selection": "full" if not tests else "impact_graph",
        },
        "suite": "full" if not tests else "targeted",
        "runner": str(RUNNER),
        "rationale": {
            "small": "leaf change: run direct mapped tests",
            "medium": "cross-file change: run dependency/ownership impact set",
            "refactor": "control/runtime/refactor change: run the full isolated suite",
        }[risk],
    }


def _workspace_digest() -> str:
    # Bind executable inputs and their fixtures, not commits or unrelated output.
    # Root dependency manifests are included; report/log-only commits stay reusable.
    source_roots = {"scripts", "hooks", "integrations", "tools", "tests", "templates", "template", "commands", "docs",
                    "config", "skills", "spec", "knowledge", ".codex-plugin", ".claude-plugin"}
    root_inputs = {"AGENTS.md", "CANON.md", "LICENSE", "docs/dual-runtime-contract.md",
                   "docs/event-observability.md", "docs/intent-guardian.md", "pyproject.toml", "uv.lock", "poetry.lock",
                   "package.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock"}
    inventory = _git("ls-files", "--cached", "--others", "--exclude-standard", "-z")
    rows: list[dict[str, Any]] = []
    for path in sorted(set(inventory.split("\0")) - {""}):
        parts = Path(path).parts
        if not parts or (parts[0] not in source_roots and path not in root_inputs
                         and not path.startswith("requirements")):
            continue
        if "__pycache__" in parts or path.endswith((".pyc", ".pyo")):
            continue
        candidate = ROOT / path
        try:
            metadata = candidate.lstat()
            if candidate.is_symlink():
                entry = {
                    "type": "symlink",
                    "target": os.readlink(candidate),
                }
            elif candidate.is_file():
                entry = {
                    "type": "file",
                    "mode": metadata.st_mode & 0o777,
                    "sha256": hashlib.sha256(candidate.read_bytes()).hexdigest(),
                }
            elif candidate.is_dir():
                entry = {"type": "directory", "mode": metadata.st_mode & 0o777}
            else:
                entry = {"type": "special", "mode": metadata.st_mode & 0o777}
        except FileNotFoundError:
            entry = {"type": "missing"}
        except OSError:
            entry = {"type": "unreadable"}
        rows.append({"path": path, **entry})
    return _digest({"input_policy": "source-dependencies-fixtures-docs-v3", "inputs": rows})


def _dependency_contents() -> dict[str, Any]:
    """Bound installed file contents; incomplete knowledge only disables reuse."""
    started = time.monotonic()
    checksum = hashlib.sha256()
    count = size = 0
    manifest_files: set[Path] = set()
    manifest_directories: set[Path] = set()

    def resolve_path(path: Path) -> Path:
        try:
            return path.resolve()
        except RuntimeError as error:
            # Python 3.10 reports a symlink loop as RuntimeError here. Keep
            # that filesystem observation failure in the existing miss path.
            raise OSError("dependency path resolution unavailable") from error

    try:
        allowed = (resolve_path(ROOT), resolve_path(Path(__file__)).parents[2],
                   resolve_path(Path(sys.prefix)), resolve_path(Path(sys.base_prefix)))
        search_paths = [*sys.path, *os.environ.get("PYTHONPATH", "").split(os.pathsep)]
        if len(search_paths) > 256:
            return {"status": "unproven", "reason": "dependency_scan_budget"}
        if any(not any(resolve_path(Path(path or os.getcwd())).is_relative_to(root) for root in allowed)
               for path in search_paths):
            return {"status": "unproven", "reason": "external_python_search_root"}
        for directory in {resolve_path(Path(path or os.getcwd())) for path in search_paths}:
            if not directory.is_dir():
                continue
            with os.scandir(directory) as entries:
                for index, entry in enumerate(entries):
                    if index >= 512 or time.monotonic() - started > DEPENDENCY_MAX_SECONDS:
                        return {"status": "unproven", "reason": "dependency_scan_budget"}
                    if entry.name.lower().endswith((".pth", ".egg-link")):
                        return {"status": "unproven", "reason": "dependency_search_indirection"}
        distributions = []
        for distribution in importlib.metadata.distributions():
            if len(distributions) >= 512 or time.monotonic() - started > DEPENDENCY_MAX_SECONDS:
                return {"status": "unproven", "reason": "dependency_scan_budget"}
            distributions.append(((distribution.metadata.get("Name", "unknown"), distribution.version,
                                   str(Path(distribution.locate_file("")).absolute())), distribution))
        for label, distribution in sorted(distributions, key=lambda item: item[0]):
            distribution_root = resolve_path(Path(distribution.locate_file("")))
            manifest_directories.add(distribution_root)
            metadata = getattr(distribution, "_path", None)
            if not isinstance(metadata, Path) or metadata.is_symlink():
                return {"status": "unproven", "reason": "dependency_metadata_backend_unproven"}
            if (metadata / "direct_url.json").exists():
                return {"status": "unproven", "reason": "direct_url_dependency_unproven"}
            for manifest in (metadata / "RECORD", metadata / "SOURCES.txt"):
                if manifest.exists() and (manifest.is_symlink() or manifest.stat().st_size > 2 * 1024 * 1024):
                    return {"status": "unproven", "reason": "dependency_manifest_unproven"}
            files = distribution.files
            if not files:
                return {"status": "unproven", "reason": "dependency_manifest_unavailable"}
            if any(str(name).lower().endswith((".pth", ".egg-link")) for name in files):
                return {"status": "unproven", "reason": "dependency_search_indirection"}
            for name in sorted(files, key=str):
                if count >= DEPENDENCY_MAX_FILES or time.monotonic() - started > DEPENDENCY_MAX_SECONDS:
                    return {"status": "unproven", "reason": "dependency_scan_budget"}
                path = Path(distribution.locate_file(name))
                before = path.lstat()
                if not stat.S_ISREG(before.st_mode):
                    return {"status": "unproven", "reason": "dependency_file_not_regular"}
                if not any(resolve_path(path).is_relative_to(root) for root in allowed):
                    return {"status": "unproven", "reason": "external_dependency_file"}
                if before.st_size > DEPENDENCY_MAX_BYTES - size:
                    return {"status": "unproven", "reason": "dependency_scan_budget"}
                content = hashlib.sha256()
                with path.open("rb") as handle:
                    opened = os.fstat(handle.fileno())
                    if (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
                        return {"status": "unproven", "reason": "dependency_changed_during_scan"}
                    for block in iter(lambda: handle.read(65536), b""):
                        size += len(block)
                        if size > DEPENDENCY_MAX_BYTES or time.monotonic() - started > DEPENDENCY_MAX_SECONDS:
                            return {"status": "unproven", "reason": "dependency_scan_budget"}
                        content.update(block)
                    after = os.fstat(handle.fileno())
                if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
                    after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns
                ):
                    return {"status": "unproven", "reason": "dependency_changed_during_scan"}
                checksum.update(_canonical([*label,
                    str(name), before.st_mode & 0o777, content.hexdigest()]))
                resolved = resolve_path(path)
                manifest_files.add(resolved)
                parent = resolved.parent
                while True:
                    if count + len(manifest_directories) >= DEPENDENCY_MAX_FILES or time.monotonic() - started > DEPENDENCY_MAX_SECONDS:
                        return {"status": "unproven", "reason": "dependency_scan_budget"}
                    manifest_directories.add(parent)
                    if parent == distribution_root or not parent.is_relative_to(distribution_root):
                        break
                    parent = parent.parent
                count += 1
        members = 0
        for directory in sorted(manifest_directories):
            with os.scandir(directory) as entries:
                names = []
                for entry in entries:
                    if count + members >= DEPENDENCY_MAX_FILES or time.monotonic() - started > DEPENDENCY_MAX_SECONDS:
                        return {"status": "unproven", "reason": "dependency_scan_budget"}
                    path = directory / entry.name
                    if path not in manifest_files and path not in manifest_directories:
                        return {"status": "unproven", "reason": "dependency_directory_membership_unproven"}
                    names.append(entry.name)
                    members += 1
                checksum.update(_canonical([str(directory), sorted(names)]))
        return {"status": "complete", "policy": "installed-distribution-files-and-membership-v2",
                "sha256": checksum.hexdigest(), "files": count, "directory_entries": members, "bytes": size}
    except (OSError, ValueError):
        return {"status": "unproven", "reason": "dependency_file_unavailable"}


def input_identity(selected_plan: dict[str, Any], *, python_runtime: dict[str, Any] | None = None) -> dict[str, Any]:
    # Bind the entire environment with one digest, never values or per-variable
    # digests. No volatile exclusions: even credentials can affect test inputs;
    # conservative cache misses are preferable to assuming irrelevance.
    environment_digest = _digest(dict(os.environ))
    runtime = _runner_python() if python_runtime is None else python_runtime
    facts = json.loads(_canonical(runtime.get("environment", {})))
    return {
            "repository": str(ROOT.resolve()),
            "workspace_sha256": _workspace_digest(),
            "risk": selected_plan["risk"],
            "tests": selected_plan["tests"],
            "runner_sha256": hashlib.sha256(RUNNER.read_bytes()).hexdigest(),
            "python": str(Path(sys.executable).resolve()),
            "python_invocation": str(Path(sys.executable).absolute()),
            "python_prefix": str(Path(sys.prefix).resolve()),
            "python_runtime": {**{key: runtime.get(key) for key in ("schema", "executable", "executable_sha256")},
                "environment": {key: facts.get(key) for key in
                    ("version", "implementation", "cache_tag", "prefix", "base_prefix")}},
            "python_required_dependencies": facts.get("dependencies"),
            "platform_profile": facts.get("platform_profile"),
            "dependency_contents": _dependency_contents(),
            "python_version": platform.python_version(),
            "python_dependencies": sorted(
                (distribution.metadata.get("Name", "unknown"), distribution.version)
                for distribution in importlib.metadata.distributions()
            ),
            "platform": platform.platform(),
            "environment_sha256": environment_digest,
        }


def evidence_key(selected_plan: dict[str, Any]) -> str:
    return _digest(input_identity(selected_plan))


def _records(root: Path, *, strict: bool = False) -> list[tuple[Path, dict[str, Any]]]:
    values: list[tuple[Path, dict[str, Any]]] = []
    if not root.is_dir():
        return values
    paths = sorted([*root.glob("*.json"), *root.glob("*/evidence.json"), *root.glob("*/pending.json")])
    for path in paths:
        if path.name == "gc-state.json":
            continue
        try:
            if strict and (path.is_symlink() or not path.is_file()):
                raise ValueError("unsafe evidence record")
            row = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            if strict:
                raise ValueError("unattributable damaged evidence record")
            continue
        if isinstance(row, dict) and row.get("schema") == V3_SCHEMA:
            if strict and not isinstance(row.get("plan_sha256"), str):
                raise ValueError("unattributable v3 plan")
            values.append((path, row))
        elif isinstance(row, dict) and row.get("schema") in LEGACY_SCHEMAS:
            if strict and (not isinstance(row.get("evidence_key"), str)
                           or not re.fullmatch(r"[0-9a-f]{64}", row["evidence_key"])):
                raise ValueError("unattributable evidence key")
            values.append((path, row))
        elif strict:
            raise ValueError("unattributable evidence record")
    return values


def _aware_time(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError("timestamp must be explicit")
    value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must be timezone aware")
    return value


def _passing_record(root: Path, row: dict[str, Any], key: str, current: datetime) -> bool:
    try:
        started, ended, expires = (_aware_time(row[name]) for name in ("started_at", "ended_at", "expires_at"))
        result = row["result"]
        before, after = row["input_identity_before"], row["input_identity_after"]
        if not (
            row.get("schema") == SCHEMA and row.get("status") == "passed"
            and isinstance(row.get("run_id"), str) and bool(row["run_id"])
            and row.get("partial") is False and type(row.get("exit_code")) is int and row["exit_code"] == 0
            and isinstance(result, dict) and result.get("complete") is True and result.get("verdict") == "passed"
            and type(result.get("exit_code")) is int and result["exit_code"] == 0
            and started <= ended <= current < expires <= ended + timedelta(days=DEFAULT_TTL_DAYS)
            and isinstance(before, dict) and before == after and _digest(before) == key
            and before.get("dependency_contents", {}).get("status") != "unproven"
            and all(row.get(name) == before.get(name) for name in ("workspace_sha256", "risk", "tests", "runner_sha256"))
        ):
            return False
        name = row["log"]
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+\.log", name):
            return False
        path = root / name
        metadata = path.lstat()
        if root.is_symlink() or not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            return False
        checksum = hashlib.sha256()
        with path.open("rb") as handle:
            opened = os.fstat(handle.fileno())
            if (opened.st_dev, opened.st_ino) != (metadata.st_dev, metadata.st_ino):
                return False
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                checksum.update(block)
            final = os.fstat(handle.fileno())
            if (final.st_dev, final.st_ino, final.st_size, final.st_mtime_ns, final.st_ctime_ns) != (
                opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns
            ):
                return False
        return checksum.hexdigest() == row.get("log_sha256")
    except (OSError, KeyError, TypeError, ValueError, OverflowError):
        return False


def reuse_check(
    root: Path, key: str, *, current: datetime, identity: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Explain conservative misses without exposing environment names or values."""
    detail: dict[str, Any] = {"status": "miss", "reason": "no_evidence", "records_checked": 0,
                              "same_input_records": 0, "changed_inputs": []}

    def miss(reason: str):
        return None, {**detail, "reason": reason}

    if identity is not None and identity.get("dependency_contents", {}).get("status") == "unproven":
        detail["dependency_reason"] = identity["dependency_contents"]["reason"]
        return miss("dependency_closure_unproven")
    if current.tzinfo is None:
        return miss("invalid_observation_time")
    matches = []
    try:
        records = _records(root, strict=True)
    except (OSError, ValueError):
        return miss("damaged_or_unattributed_evidence")
    detail["records_checked"] = len(records)
    for _path, row in records:
        if row.get("schema") == V3_SCHEMA:
            # v3 cannot yet prove equivalence to a v2 input key. Recognizing its
            # format must not weaken the old unknown-record no-reuse rule.
            return miss("unproven_v3_identity")
        if row.get("evidence_key") != key:
            continue
        if row.get("status") == "pending":
            return miss("pending_same_input")
        try:
            ended = _aware_time(row["ended_at"])
        except (KeyError, TypeError, ValueError):
            return miss("invalid_record_time")
        if ended > current:
            return miss("future_record_time")
        matches.append((ended, row))
    detail["same_input_records"] = len(matches)
    if not matches:
        if records and identity is not None:
            # A key mismatch is never evidence of equivalence. These categories
            # only locate the next inspection; no per-key environment digests.
            prior = max((row for _path, row in records),
                        key=lambda row: str(row.get("ended_at") or ""))
            before = prior.get("input_identity_before")
            if isinstance(before, dict):
                fields = {"repository": ("repository",), "workspace": ("workspace_sha256",),
                          "risk": ("risk",), "tests": ("tests",), "runner": ("runner_sha256",),
                          "python": ("python", "python_invocation", "python_prefix", "python_version", "python_runtime"),
                          "dependencies": ("python_dependencies", "python_required_dependencies", "dependency_contents"),
                          "platform": ("platform", "platform_profile"),
                          "environment": ("environment_sha256",)}
                detail["changed_inputs"] = [label for label, keys in fields.items()
                    if any(before.get(name) != identity.get(name) for name in keys)]
        return miss("input_identity_changed" if records else "no_evidence")
    newest = max(ended for ended, _row in matches)
    rows = [row for ended, row in matches if ended == newest]
    if all(_passing_record(root, row, key, current) for row in rows):
        row = rows[-1]
        return row, {**detail, "status": "hit", "reason": "exact_unexpired_pass",
                     "source_run_id": row["run_id"], "source_evidence_key": key}
    if any(row.get("input_drift") or row.get("input_identity_before") != row.get("input_identity_after") for row in rows):
        return miss("latest_input_drift")
    if any(row.get("status") != "passed" for row in rows):
        return miss("latest_not_passed")
    try:
        if any(_aware_time(row["expires_at"]) <= current for row in rows):
            return miss("latest_expired")
    except (KeyError, TypeError, ValueError):
        pass
    return miss("latest_incomplete_or_damaged")


def reusable_record(root: Path, key: str, *, current: datetime) -> dict[str, Any] | None:
    """Compatibility reader; only the newest same-input conclusion can be reused."""
    return reuse_check(root, key, current=current)[0]


def _execution_summary(selected_plan: dict[str, Any], *, executed: int = 0,
                       reused: int = 0, not_run: int = 0) -> dict[str, Any]:
    # Count a suite invocation once. A selected module or cache query is not a
    # test case, and full-suite selection does not provide a known module count.
    return {"unit": "suite_invocations", "executed": executed, "reused": reused,
            "not_run": not_run, "selected_modules": len(selected_plan["tests"]) or None,
            "test_case_count": None}


def _runner_python() -> dict[str, Any]:
    try:
        from sulde.loader import load_module as _load_module
    except ImportError:
        import sulde_paths as _bootstrap  # noqa: F401
        from sulde.loader import load_module as _load_module
    mod = _load_module(
        Path(__file__).resolve().parents[1] / "release" / "python_environment.py",
        name="python_environment",
    )
    return mod.invoking_environment()


def _atomic_record(path: Path, record: dict[str, Any]) -> None:
    descriptor, temporary_name = tempfile.mkstemp(prefix=".evidence-", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(_canonical(record) + b"\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        descriptor = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        temporary.unlink(missing_ok=True)


def run_plan(selected_plan: dict[str, Any], *, reuse: bool = True) -> tuple[int, dict[str, Any]]:
    if selected_plan.get("schema") == "sulde-verification-plan-v2":
        from verification_plan import run_v3
        execution = dict(selected_plan)
        project_root = Path(execution.pop("project_root"))
        output_root = Path(execution.pop("evidence_dir"))
        if execution.get("reuse_mode") == "sealed-python-macos-v1" and execution.get("reuse_target") == "requirement-projection-v1":
            from sealed_projection import run
            return run(execution, root=project_root, evidence_dir=output_root, reuse=reuse)
        return run_v3(execution, root=project_root, evidence_dir=output_root)
    try:
        python_preflight = _runner_python()
    except RuntimeError as error:
        from python_environment import PythonEnvironmentError
        if not isinstance(error, PythonEnvironmentError):
            raise
        return 3, {"schema": SCHEMA, "status": "environment_failed", "partial": True,
                   "reason": "python_preflight_failed", "message": str(error),
                   "execution_summary": _execution_summary(selected_plan, not_run=1), "reused": False}
    root = evidence_root()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    before = input_identity(selected_plan, python_runtime=python_preflight)
    key = _digest(before)
    current = _now()
    decision = {"status": "disabled", "reason": "reuse_disabled"}
    if reuse:
        prior, decision = reuse_check(root, key, current=current, identity=before)
        if prior is not None:
            return 0, {**prior, "reused": True, "reuse_decision": decision,
                       "execution_summary": _execution_summary(selected_plan, reused=1),
                       "avoided_runner_seconds": prior.get("runner_duration_seconds"),
                       "avoided_time_basis": "source runner wall clock; not measured current-run savings"}
    run_id = current.strftime("%Y%m%dT%H%M%S.%f") + "-" + key[:12]
    pending_path = root / f"{run_id}.pending.json"
    _atomic_record(pending_path, {"schema": SCHEMA, "run_id": run_id,
        "evidence_key": key, "status": "pending", "partial": True,
        "started_at": current.isoformat(), "ended_at": current.isoformat(),
        "input_identity_before": before, "result": {"complete": False}})
    cleanup_before = clean_source_bytecode()
    log_path = root / f"{run_id}.log"
    command = [sys.executable, "-B", str(RUNNER), *selected_plan["tests"]]
    started = time.monotonic()
    completed = None
    execution_error = None
    try:
        with log_path.open("wb") as output:
            completed = subprocess.run(
                command,
                cwd=ROOT,
                stdout=output,
                stderr=subprocess.STDOUT,
                check=False,
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            )
    except (OSError, subprocess.TimeoutExpired) as error:
        execution_error = "runner_timeout" if isinstance(error, subprocess.TimeoutExpired) else "runner_start_failed"
    finally:
        runner_duration = time.monotonic() - started
        cleanup_after = clean_source_bytecode()
    ended = _now()
    try:
        after_python = _runner_python()
    except RuntimeError as error:
        from python_environment import PythonEnvironmentError
        if not isinstance(error, PythonEnvironmentError):
            raise
        after_python = {"schema": "python-preflight-unavailable"}
    after = input_identity(selected_plan, python_runtime=after_python)
    dependencies_proven = all(value.get("dependency_contents", {}).get("status") != "unproven" for value in (before, after))
    stable = (before == after if dependencies_proven else
              {key: value for key, value in before.items() if key != "dependency_contents"} ==
              {key: value for key, value in after.items() if key != "dependency_contents"})
    exit_code = completed.returncode if stable and completed is not None else 1
    verdict = ("passed" if completed.returncode == 0 else "failed") if stable and completed is not None else "inconclusive"
    record = {
        "schema": SCHEMA,
        "run_id": run_id,
        "evidence_key": key,
        "repository": str(ROOT.resolve()),
        "base": selected_plan["base"],
        "head": selected_plan["head"],
        "workspace_sha256": before["workspace_sha256"],
        "input_identity_before": before,
        "input_identity_after": after,
        "input_drift": not stable,
        "input_stability": ("stable" if stable else "changed") if dependencies_proven else "dependency_closure_unproven",
        "risk": selected_plan["risk"],
        "suite": selected_plan["suite"],
        "tests": selected_plan["tests"],
        "scope": selected_plan.get("scope", {
            "changed_paths": selected_plan.get("changed_paths", []),
            "selected_tests": selected_plan["tests"],
            "selection": selected_plan["suite"],
        }),
        "baseline": {
            "ref": selected_plan["base"],
            "commit": selected_plan.get("baseline_commit", selected_plan["head"]),
        },
        "command": command,
        "command_sha256": _digest(command),
        "runner_sha256": hashlib.sha256(RUNNER.read_bytes()).hexdigest(),
        "python": str(Path(sys.executable).resolve()),
        "python_version": platform.python_version(),
        "platform": platform.platform(),
        "started_at": current.isoformat(),
        "ended_at": ended.isoformat(),
        "expires_at": (ended + timedelta(days=DEFAULT_TTL_DAYS)).isoformat(),
        "duration_seconds": round(time.monotonic() - started, 3),
        "runner_duration_seconds": round(runner_duration, 3),
        "exit_code": exit_code,
        "runner_exit_code": completed.returncode if completed is not None else None,
        "execution_error": execution_error,
        "status": verdict,
        "partial": not stable or completed is None,
        "result": {
            "complete": stable and completed is not None,
            "verdict": verdict,
            "exit_code": exit_code,
        },
        "environment": {
            "python": str(Path(sys.executable).resolve()),
            "python_version": platform.python_version(),
            "platform": platform.platform(),
            "bytecode_disabled": True,
            "runner_sha256": hashlib.sha256(RUNNER.read_bytes()).hexdigest(),
        },
        "log": log_path.name,
        "log_sha256": hashlib.sha256(log_path.read_bytes()).hexdigest(),
        "reused": False,
        "reuse_decision": decision,
        "python_preflight": python_preflight,
        "reuse_eligible": stable and dependencies_proven,
        "execution_summary": _execution_summary(selected_plan,
            executed=int(execution_error != "runner_start_failed"),
            not_run=int(execution_error == "runner_start_failed")),
        "source_bytecode_cleanup": {
            "before": cleanup_before,
            "after": cleanup_after,
        },
    }
    record_path = root / f"{run_id}.json"
    _atomic_record(record_path, record)
    if _canonical(json.loads(record_path.read_text(encoding="utf-8"))) != _canonical(record):
        raise ValueError("terminal evidence readback differs")
    pending_path.unlink()  # Only the successfully replaced pending transport.
    return exit_code, record


def gc_records(
    root: Path,
    *,
    current: datetime | None = None,
    scheduled: bool = False,
    ttl_days: int = DEFAULT_TTL_DAYS,
    max_records: int = DEFAULT_MAX_RECORDS,
) -> dict[str, Any]:
    """Project retention candidates without deleting evidence (P2 owns deletion)."""
    current = (current or _now()).astimezone(timezone.utc)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    state_path = root / "gc-state.json"
    if scheduled and state_path.is_file():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
            last = datetime.fromisoformat(str(state["last_run_at"]).replace("Z", "+00:00"))
        except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
            last = datetime.min.replace(tzinfo=timezone.utc)
        if (current - last).total_seconds() < GC_INTERVAL_SECONDS:
            return {
                "status": "skipped",
                "reason": "interval",
                "removed": 0,
                "deletion_performed": False,
            }
    records = _records(root)
    full_passes: list[tuple[Path, dict[str, Any]]] = []
    for path, row in records:
        if row.get("status") == "passed" and row.get("suite") == "full":
            full_passes.append((path, row))
    capacity = max(1, max_records)
    protected: set[Path] = {path for path, row in records
                           if row.get("schema") == V3_SCHEMA or row.get("status") != "passed"}
    if full_passes:
        protected.add(max(full_passes, key=lambda item: str(item[1].get("ended_at")))[0])
    cutoff = current - timedelta(days=max(1, ttl_days))
    ordered = sorted(
        records,
        key=lambda item: str(item[1].get("ended_at") or ""),
        reverse=True,
    )
    retained = set(protected)
    for path, row in ordered:
        if len(retained) >= capacity:
            break
        try:
            ended = datetime.fromisoformat(str(row["ended_at"]).replace("Z", "+00:00"))
        except (KeyError, TypeError, ValueError):
            continue
        if ended >= cutoff:
            retained.add(path)
    candidates = [
        {
            "record": path.name,
            "log": str(row.get("log") or ""),
            "reason": "expired_or_over_capacity",
            "record_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        }
        for path, row in records
        if path not in retained
    ]
    protected_logs = {str(row.get("log")) for path, row in records if path in retained}
    reclaimable: set[Path] = {path for path, _row in records if path not in retained}
    for item in candidates:
        name = item["log"]
        if re.fullmatch(r"[A-Za-z0-9_.-]+\.log", name) and name not in protected_logs:
            reclaimable.add(root / name)
    reclaimable_bytes = sum(path.stat().st_size for path in reclaimable
                            if not path.is_symlink() and path.is_file())
    state = {
        "schema": "sulde-test-evidence-retention-plan-v1",
        "last_run_at": current.isoformat(),
        "removed": 0,
        "retained": len(records),
        "candidate_count": len(candidates),
        "candidates": candidates,
        "protected_count": len(protected),
        "protected_records": sorted(path.name for path in protected),
        "protected_policy": "non-passing raw evidence, v3 authority and latest full baseline",
        "estimated_reclaimable_bytes": reclaimable_bytes,
        "deletion_performed": False,
        "policy": "evidence recall only; automatic deletion is deferred to P2",
    }
    state_path.write_text(
        json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return {"status": "planned", **state}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="action", required=True)
    for action in ("plan", "run"):
        selected = subparsers.add_parser(action)
        selected.add_argument("--base", default="dev")
        selected.add_argument(
            "--risk", choices=("auto", "small", "medium", "refactor"), default="auto"
        )
        if action == "run":
            selected.add_argument("--no-reuse", action="store_true")
            selected.add_argument("--plan-file", type=Path)
    gc = subparsers.add_parser("gc")
    gc.add_argument("--scheduled", action="store_true")
    gc.add_argument("--ttl-days", type=int, default=DEFAULT_TTL_DAYS)
    gc.add_argument("--max-records", type=int, default=DEFAULT_MAX_RECORDS)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.action == "gc":
        result = gc_records(
            evidence_root(),
            scheduled=args.scheduled,
            ttl_days=args.ttl_days,
            max_records=args.max_records,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    if args.action == "run" and args.plan_file is not None:
        selected_plan = json.loads(args.plan_file.read_text(encoding="utf-8"))
    else:
        selected_plan = plan(args.base, requested=args.risk)
    if args.action == "plan":
        print(json.dumps(selected_plan, ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    return_code, record = run_plan(selected_plan, reuse=not args.no_reuse)
    print(json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True))
    return return_code


if __name__ == "__main__":
    raise SystemExit(main())
