"""Unified CLI for the Sulde anti-bloat and semantic hygiene engine."""

from __future__ import annotations

import os
import sys

sys.dont_write_bytecode = True
if not os.environ.get("PYTHONDONTWRITEBYTECODE"):
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

import argparse, json
from pathlib import Path, PurePosixPath
from typing import Any

from sulde.hygiene import Finding, HygieneConfig, HygieneConfigError, load_config
from sulde.hygiene._cache import ParsedFileCache, classify_hygiene_path, load_staged_snapshots, normalize_rel, staged_meta
from sulde.hygiene.anti_slop import ANTI_SLOP_KINDS, register_cli_args as reg_slop, scan_anti_slop
from sulde.hygiene.dead_modules import scan_dead_modules
from sulde.hygiene.deps import inspect_manifest_diff, register_cli_args as reg_deps, scan_deps
from sulde.hygiene.doc_reality import scan_doc_reality
from sulde.hygiene.fallbacks import FALLBACK_KINDS, register_cli_args as reg_fb, scan_fallbacks
from sulde.hygiene.init_project import init_hygiene_config
from sulde.hygiene.layers import LAYER_KINDS, inspect_layers_text, register_cli_args as reg_layers, scan_layers
from sulde.hygiene.migrations import MIGRATION_RATCHET_KINDS, matches_any_migration_target, register_cli_args as reg_mig, scan_migrations
from sulde.hygiene.repo_hygiene import git_paths, scan_repo_hygiene
from sulde.hygiene.scaling import SCALING_KINDS, register_cli_args as reg_scaling, run_perf_budgets, scan_scaling
from sulde.hygiene.structure import BYPASS_RATCHET_KINDS, LEGACY_STRUCTURE_KINDS, baseline_recorded_kinds, build_baseline, evaluate_ratchet, load_baseline, prune_baseline, save_baseline, scan_structure
from sulde.hygiene.test_integrity import TEST_INTEGRITY_KINDS, inspect_test_diff, register_cli_args as reg_ti, scan_test_integrity
from sulde.hygiene.upgrade import UPGRADE_KINDS, run_upgrade_verify, scan_upgrade
from sulde.hygiene.worktree_radar import register_cli_args as reg_wt, scan_worktree_conflicts

_CLI_REGISTRARS = (reg_fb, reg_ti, reg_mig, reg_layers, reg_scaling, reg_deps, reg_wt, reg_slop)


def _emit(text: str, stream: Any = None) -> None:
    out = sys.stdout if stream is None else stream
    try:
        print(text, file=out)
    except UnicodeEncodeError:
        enc = getattr(out, "encoding", None) or "ascii"
        print(text.encode(enc, errors="replace").decode(enc, errors="replace"), file=out)


def _require_root(raw: Path) -> Path | None:
    return root if (root := raw.resolve()).is_dir() else (_emit(f"sulde-hygiene: root directory does not exist: {root}", sys.stderr) or None)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sulde-hygiene", description="Sulde universal anti-bloat hygiene CLI")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, hlp, opts in (
        ("check", "Run hygiene checks", (("--root", {"type": Path, "default": Path(".")}), ("--staged", {"action": "store_true"}), ("--structure", {"action": "store_true"}), ("--ratchet", {"action": "store_true"}), ("--strict-unbaselined", {"action": "store_true"}), ("--fail-on-stale", {"action": "store_true"}), ("--prune-stale", {"action": "store_true"}), ("--baseline", {"type": Path, "default": None}), ("--dead-modules", {"action": "store_true"}), ("--repo", {"action": "store_true"}), ("--doc-reality", {"action": "store_true"}), ("--json", {"action": "store_true", "dest": "as_json"}))),
        ("update-baseline", "Generate or update the hygiene ratchet baseline", (("--root", {"type": Path, "default": Path(".")}), ("--output", {"type": Path, "default": None}))),
        ("run-trusted", "Run configured trusted commands verified by command fingerprint", (("--root", {"type": Path, "default": Path(".")}), ("--perf-budgets", {"action": "store_true"}), ("--upgrade", {"action": "store_true"}), ("--trust-config", {"action": "store_true"}), ("--save-trust", {"action": "store_true"}), ("--json", {"action": "store_true", "dest": "as_json"}))),
        ("init", "Detect project stacks and losslessly add a hygiene config section", (("--root", {"type": Path, "default": Path(".")}), ("--apply", {"action": "store_true"}), ("--no-baseline", {"action": "store_true"}), ("--json", {"action": "store_true", "dest": "as_json"}))),
    ):
        p = sub.add_parser(name, help=hlp)
        [p.add_argument(flag, **kw) for flag, kw in opts]
        [reg(p) for reg in (_CLI_REGISTRARS if name == "check" else ())]
    return parser


def _scan_bundle(root: Path, cfg: HygieneConfig, files: list[str] | None, cache: ParsedFileCache, flags: tuple[bool, bool, bool, bool, bool, bool]) -> tuple[list[Finding], dict[str, list[Finding]]]:
    specs = (("structure", scan_structure, flags[0]), ("fallbacks", scan_fallbacks, flags[1]), ("test_integrity", scan_test_integrity, flags[2]), ("migrations", scan_migrations, flags[3]), ("scaling", scan_scaling, flags[4]), ("upgrade", scan_upgrade, flags[4]), ("anti_slop", scan_anti_slop, flags[5]))
    by_check = {name: fn(root, cfg, files=files, cache=cache) for name, fn, on in specs if on}
    return [f for items in by_check.values() for f in items], by_check


def _active_ratchet_kinds(cfg: HygieneConfig, flags: tuple[bool, bool, bool, bool, bool, bool], run_layers: bool, *, staged: bool = False) -> set[str]:
    return (
        (set(LEGACY_STRUCTURE_KINDS) if flags[0] else set())
        | (set(FALLBACK_KINDS) if flags[1] and cfg.enable_fallback_check else set())
        | (set(TEST_INTEGRITY_KINDS) if flags[2] and cfg.enable_test_integrity else set())
        | (set(MIGRATION_RATCHET_KINDS) if flags[3] and bool(cfg.migrations) else set())
        | ((set(SCALING_KINDS) | set(UPGRADE_KINDS)) if flags[4] else set())
        | (set(ANTI_SLOP_KINDS) if flags[5] and cfg.enable_anti_slop else set())
        | (({"layer_violation"} if staged else set(LAYER_KINDS)) if run_layers else set())
    )


def _apply_ratchet(baseline_path: Path, baseline: dict[str, Any], ratchet: Any, args: argparse.Namespace, delta: list[Finding] | None = None) -> tuple[dict[str, Any], list[Finding]]:
    stale_findings, passed, rdict = list(ratchet.stale_findings), ratchet.passed, ratchet.to_dict()
    if args.prune_stale:
        pruned = 0
        if ratchet.stale_entries:
            updated, pruned = prune_baseline(baseline, ratchet.stale_entries)
            if pruned > 0:
                save_baseline(baseline_path, updated)
        stale_findings = []
        passed = not any(f.severity == "error" for f in ratchet.new_violations) and not any(f.severity == "error" for f, _ in ratchet.regressed_violations)
        rdict["pruned_count"] = pruned
    if delta is not None:
        rdict["staged_delta_violations"] = [f.to_dict() for f in delta]
        passed = passed and not any(f.severity == "error" for f in delta)
    rdict["passed"] = passed
    return rdict, stale_findings


def _append_sev(items: list[Finding], errors: list[Finding], warnings: list[Finding]) -> None:
    for f in items:
        (errors if f.severity == "error" else warnings).append(f)


def _eval_staged(root: Path, cfg: HygieneConfig, args: argparse.Namespace, flags: tuple[bool, bool, bool, bool, bool, bool], run_layers: bool, active_kinds: set[str], report: dict[str, Any], errors: list[Finding], warnings: list[Finding]) -> None:
    excl = set(cfg.exclude_dirs)
    renames, symlinks = staged_meta(root)
    staged_paths = [r for r in git_paths(root, staged=True) if normalize_rel(r) not in symlinks and not (set(PurePosixPath(normalize_rel(r)).parts[:-1]) & excl) and (classify_hygiene_path(r) != "other" or matches_any_migration_target(r, cfg))]
    staged_texts, head_texts = load_staged_snapshots(root, staged_paths, renames=renames, symlinks=symlinks)
    target_files, staged_fc = sorted(staged_texts), ParsedFileCache(root, overrides=staged_texts)
    combined, by_check = _scan_bundle(root, cfg, target_files, staged_fc, flags)
    for key, extra in (
        ("layers", [f for r in target_files if run_layers and classify_hygiene_path(r) == "code" for f in inspect_layers_text(root, r, staged_texts[r], cfg, staged_fc)]),
        ("test_integrity", [d for r in target_files if flags[2] and r in head_texts for d in inspect_test_diff(r, head_texts[r], staged_texts[r], cfg, is_complete_pair=True)]),
        ("deps", [d for r in target_files if args.deps and classify_hygiene_path(r) == "manifest" for d in inspect_manifest_diff(r, head_texts.get(r), staged_texts[r], cfg)]),
    ):
        if extra:
            by_check.setdefault(key, []).extend(extra)
            combined.extend(extra)
    before_metrics: dict[str, int] | None = None

    def _before() -> dict[str, int]:
        nonlocal before_metrics
        if before_metrics is None:
            hfiles, hfc = [r for r in target_files if r in head_texts], ParsedFileCache(root, overrides=head_texts)
            b_items = _scan_bundle(root, cfg, hfiles, hfc, flags)[0] + ([f for r in hfiles if classify_hygiene_path(r) == "code" for f in inspect_layers_text(root, r, head_texts[r], cfg, hfc)] if run_layers else [])
            before_metrics = {f.key(): f.metric for f in b_items}
        return before_metrics

    if args.ratchet:
        baseline_path = args.baseline or (root / cfg.baseline_file)
        baseline = load_baseline(baseline_path)
        rec, fail_stale = baseline_recorded_kinds(baseline), bool(args.fail_on_stale or cfg.fail_on_stale)
        ratchet = evaluate_ratchet([f for f in combined if f.kind in rec or f.kind in BYPASS_RATCHET_KINDS], baseline, strict_unbaselined=args.strict_unbaselined, fail_on_stale=fail_stale, scoped_kinds=active_kinds, scoped_paths=set(target_files))
        delta = [f for f in combined if f.kind not in rec and f.kind not in BYPASS_RATCHET_KINDS and (f.path not in head_texts or f.metric > _before().get(f.key(), 0))]
        report["checks"]["ratchet"], stale_findings = _apply_ratchet(baseline_path, baseline, ratchet, args, delta=delta)
        _append_sev(list(ratchet.new_violations) + [i for i, _ in ratchet.regressed_violations] + delta + stale_findings, errors, warnings)
    else:
        kept = {f for f in combined if f.kind in BYPASS_RATCHET_KINDS or f.path not in head_texts or f.metric > _before().get(f.key(), 0)}
        report["checks"].update({n: [f.to_dict() for f in items if f in kept] for n, items in by_check.items()})
        _append_sev([f for f in combined if f in kept], errors, warnings)


def _run_check(args: argparse.Namespace) -> int:
    if (root := _require_root(args.root)) is None:
        return 2
    cfg, fc = load_config(root), ParsedFileCache(root)
    explicit_code = any((args.structure, args.fallbacks, args.test_integrity, args.migrations, args.scaling, args.layers, args.deps, args.anti_slop))
    explicit_any = explicit_code or any((args.ratchet, args.dead_modules, args.repo, args.doc_reality, args.worktree_conflicts))
    bundle = (args.ratchet and not explicit_code) or not explicit_any
    run_layers = args.layers or bundle
    flags = (args.structure or bundle, args.fallbacks or (bundle and cfg.enable_fallback_check), args.test_integrity or (bundle and cfg.enable_test_integrity), args.migrations or (bundle and bool(cfg.migrations)), args.scaling or bundle, args.anti_slop or (bundle and cfg.enable_anti_slop))
    active_kinds = _active_ratchet_kinds(cfg, flags, run_layers, staged=bool(args.staged))
    if args.prune_stale and not args.ratchet:
        return (_emit("sulde-hygiene: --prune-stale requires --ratchet", sys.stderr) or 2)
    if args.prune_stale and not active_kinds:
        return (_emit("sulde-hygiene: --prune-stale requires at least one enabled ratchetable check", sys.stderr) or 2)
    errors, warnings, report, unbaselined_hint = [], [], {"root": str(root), "checks": {}}, False
    if any(flags) or run_layers or (args.staged and args.deps):
        if args.staged:
            _eval_staged(root, cfg, args, flags, run_layers, active_kinds, report, errors, warnings)
        else:
            combined, by_check = _scan_bundle(root, cfg, None, fc, flags)
            if run_layers:
                lrep = scan_layers(root, cfg, cache=fc)
                if args.layers or not args.ratchet:
                    report["checks"]["layers"] = lrep.to_dict()
                combined.extend(lrep.findings)
            if args.ratchet:
                baseline_path = args.baseline or (root / cfg.baseline_file)
                baseline = load_baseline(baseline_path)
                ratchet = evaluate_ratchet(combined, baseline, strict_unbaselined=args.strict_unbaselined, fail_on_stale=bool(args.fail_on_stale or cfg.fail_on_stale), scoped_kinds=active_kinds)
                report["checks"]["ratchet"], stale_findings = _apply_ratchet(baseline_path, baseline, ratchet, args)
                _append_sev(list(ratchet.new_violations) + [i for i, _ in ratchet.regressed_violations] + stale_findings, errors, warnings)
                warnings.extend(ratchet.unbaselined)
                unbaselined_hint = bool(ratchet.unbaselined)
            else:
                report["checks"].update({n: [f.to_dict() for f in items] for n, items in by_check.items()})
                _append_sev(combined, errors, warnings)
    if args.deps and not args.staged:
        report["checks"]["deps"] = (drep := scan_deps(root, cfg, cache=fc)).to_dict()
        _append_sev(list(drep.findings), errors, warnings)
    if args.worktree_conflicts:
        report["checks"]["worktree_conflicts"] = (wt := scan_worktree_conflicts(root, cfg)).to_dict()
        _append_sev(list(wt.findings), errors, warnings)
    if args.dead_modules:
        report["checks"]["dead_modules"] = (dead := scan_dead_modules(root, cfg, cache=fc)).to_dict()
        errors.extend(dead.to_findings())
    if args.repo or not explicit_any:
        repo = scan_repo_hygiene(root, cfg, staged=args.staged)
        report["checks"]["repo"] = [f.to_dict() for f in repo]
        _append_sev(repo, errors, warnings)
    if args.doc_reality or (not explicit_any and not args.staged):
        doc = scan_doc_reality(root, cfg)
        report["checks"]["doc_reality"] = [f.to_dict() for f in doc]
        _append_sev(doc, errors, warnings)
    report.update(ok=not errors, error_count=len(errors), warning_count=len(warnings))
    if args.as_json:
        _emit(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        [_emit(f"{sev} [{i.check}:{i.kind}] {i.message}") for sev, items in (("ERROR", errors), ("WARN ", warnings)) for i in items]
        _emit("sulde-hygiene: unbaselined finding kind(s) reported as WARN; run 'sulde-hygiene update-baseline' to ratchet them.") if unbaselined_hint else None
        _emit(f"sulde-hygiene: PASS ({len(warnings)} warning(s))") if not errors else None
    return 0 if not errors else 1

def _run_update_baseline(args: argparse.Namespace) -> int:
    if (root := _require_root(args.root)) is None:
        return 2
    cfg, fc = load_config(root), ParsedFileCache(root)
    flags = (True, cfg.enable_fallback_check, cfg.enable_test_integrity, bool(cfg.migrations), True, cfg.enable_anti_slop)
    combined = _scan_bundle(root, cfg, None, fc, flags)[0] + list(scan_layers(root, cfg, cache=fc).findings)
    recorded = _active_ratchet_kinds(cfg, flags, True)
    output, baseline = args.output or (root / cfg.baseline_file), build_baseline(combined, recorded_kinds=recorded)
    save_baseline(output, baseline)
    _emit(f"sulde-hygiene: wrote {len(baseline['entries'])} baseline entry(s) to {output}")
    return 0

def _run_trusted(args: argparse.Namespace) -> int:
    if (root := _require_root(args.root)) is None:
        return 2
    if not args.perf_budgets and not args.upgrade:
        return (_emit("sulde-hygiene: run-trusted requires --perf-budgets and/or --upgrade", sys.stderr) or 2)
    cfg = load_config(root)
    results = (run_perf_budgets(root, cfg, trust_config=args.trust_config, save_trust=args.save_trust) if args.perf_budgets else []) + (run_upgrade_verify(root, cfg, trust_config=args.trust_config, save_trust=args.save_trust) if args.upgrade else [])
    ok = bool(results) and all(r.get("ok") for r in results)
    _emit(json.dumps({"root": str(root), "ok": ok, "results": results}, ensure_ascii=False, indent=2)) if args.as_json else [_emit(f"{'PASS' if r.get('ok') else 'FAIL'} [{r['kind']}:{r['id']}] {r.get('error') or str(r.get('elapsed_ms', 0)) + 'ms'}") for r in results]
    return 0 if ok else 1

def _run_init(args: argparse.Namespace) -> int:
    if (root := _require_root(args.root)) is None:
        return 2
    res = init_hygiene_config(root, apply=args.apply, update_baseline=not args.no_baseline)
    _emit(json.dumps(res, ensure_ascii=False, indent=2)) if args.as_json else _emit(f"sulde-hygiene init: action={res['action']} applied={res['applied']} stacks={','.join(res['stacks'])}")
    return 0

def main(argv: list[str] | None = None) -> int:
    sys.dont_write_bytecode = True
    if not os.environ.get("PYTHONDONTWRITEBYTECODE"):
        os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    for s in (sys.stdout, sys.stderr):
        if hasattr(s, "reconfigure") and (getattr(s, "encoding", None) or "").lower() != "utf-8":
            try:
                s.reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, OSError, ValueError):
                continue
    try:
        return {"check": _run_check, "update-baseline": _run_update_baseline, "run-trusted": _run_trusted, "init": _run_init}[(args := _build_parser().parse_args(argv)).command](args)
    except (HygieneConfigError, RuntimeError) as error:
        return (_emit(f"sulde-hygiene: configuration error: {error}", sys.stderr) or 2)


if __name__ == "__main__":
    raise SystemExit(main())
