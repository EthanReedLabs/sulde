"""Dual-track migration ratchet (`ratchet` vs `ban`) and O(1) baseline backlog summary."""

from __future__ import annotations

import argparse, json, re
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path
from typing import Any, Iterable

from sulde.hygiene import Finding, HygieneConfig, HygieneConfigError, config_from_mapping
from sulde.hygiene._cache import ParsedFileCache, normalize_rel, strip_comments_preserve_lines

MIGRATION_RATCHET_KINDS: tuple[str, ...] = ("migration_legacy_ref",)
MIGRATION_BAN_KINDS: tuple[str, ...] = ("migration_banned_ref",)


@dataclass(frozen=True)
class MigrationRule:
    id: str
    pattern: re.Pattern[str]
    replacement: str = ""
    include_globs: tuple[str, ...] = ("**/*.py",)
    exclude_paths: tuple[str, ...] = ()
    mode: str = "ratchet"
    target_count: int = 0


def register_cli_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--migrations", action="store_true", help="Check configured dual-track migration rules")


def parse_migrations(raw_rules: Iterable[dict[str, Any]]) -> tuple[MigrationRule, ...]:
    parsed: list[MigrationRule] = []
    for idx, item in enumerate(raw_rules):
        if not isinstance(item, dict):
            raise HygieneConfigError(f"hygiene.migrations[{idx}] must be a mapping")
        rid, pat, mode = item.get("id"), item.get("pattern"), item.get("mode", "ratchet")
        if not isinstance(rid, str) or not rid.strip() or not isinstance(pat, str) or not pat or mode not in {"ratchet", "ban"}:
            raise HygieneConfigError(f"hygiene.migrations[{idx}] invalid id/pattern/mode")
        try:
            rx = re.compile(pat)
        except re.error as err:
            raise HygieneConfigError(f"hygiene.migrations[{idx}].pattern invalid regex: {err}") from err
        inc, exc, tgt = item.get("include_globs", ["**/*.py"]), item.get("exclude_paths", []), item.get("target_count", 0)
        if not isinstance(inc, list) or any(not isinstance(g, str) for g in inc) or not isinstance(exc, list) or any(not isinstance(g, str) for g in exc) or isinstance(tgt, bool) or not isinstance(tgt, int) or tgt < 0:
            raise HygieneConfigError(f"hygiene.migrations[{idx}] invalid globs or target_count")
        parsed.append(MigrationRule(rid.strip(), rx, str(item.get("replacement", "")), tuple(inc), tuple(exc), mode, tgt))
    return tuple(parsed)


def _glob_match(rel: str, pattern: str) -> bool:
    norm, pat = normalize_rel(rel), normalize_rel(pattern)
    if not pat:
        return False
    if norm == pat or fnmatch(norm, pat):
        return True
    if "**" in pat:
        rx = re.escape(pat).replace(r"\*\*/", "(?:.*/)?").replace(r"/\*\*", "(?:/.*)?").replace(r"\*\*", ".*").replace(r"\*", "[^/]*").replace(r"\?", "[^/]")
        return bool(re.fullmatch(rx, norm))
    return False


def matches_any_migration_target(rel: str, cfg: HygieneConfig) -> bool:
    return bool(cfg.migrations) and any(any(_glob_match(rel, g) for g in r.include_globs) and not any(_glob_match(rel, e) for e in r.exclude_paths) for r in parse_migrations(cfg.migrations))


def inspect_migrations_text(rel: str, content: str, cfg: HygieneConfig, cache: ParsedFileCache | None = None, rules: tuple[MigrationRule, ...] | None = None) -> list[Finding]:
    active = rules if rules is not None else parse_migrations(cfg.migrations)
    if not active:
        return []
    norm, stripped, findings = normalize_rel(rel), None, []
    for rule in active:
        if not any(_glob_match(norm, g) for g in rule.include_globs) or any(_glob_match(norm, e) for e in rule.exclude_paths):
            continue
        if stripped is None:
            stripped = cache.get_comment_stripped(norm) if cache is not None else strip_comments_preserve_lines(norm, content)
        if not (matches := list(rule.pattern.finditer(stripped))):
            continue
        line = stripped.count("\n", 0, matches[0].start()) + 1
        hint = f"; use {rule.replacement}" if rule.replacement else ""
        kind = "migration_banned_ref" if rule.mode == "ban" else "migration_legacy_ref"
        msg = f"{norm}:{line} uses {'banned' if rule.mode == 'ban' else 'legacy'} pattern '{rule.id}' ({len(matches)}x){hint}"
        findings.append(Finding("migrations", kind, norm, rule.id, len(matches), 0 if rule.mode == "ban" else rule.target_count, msg, "error", line))
    return findings


def scan_migrations(root: Path, config: HygieneConfig | dict[str, Any] | None = None, files: Iterable[Path | str] | None = None, *, cache: ParsedFileCache | None = None) -> list[Finding]:
    cfg = config if isinstance(config, HygieneConfig) else config_from_mapping(config)
    if not (rules := parse_migrations(cfg.migrations)):
        return []
    fc = cache or ParsedFileCache(root)
    rels = sorted({normalize_rel(Path(f).resolve().relative_to(fc.root) if Path(f).is_absolute() else f) for f in files}) if files is not None else sorted(p.relative_to(fc.root).as_posix() for p in fc.walk(set(cfg.exclude_dirs)))
    return sorted((item for rel in rels if any(any(_glob_match(rel, g) for g in r.include_globs) and not any(_glob_match(rel, e) for e in r.exclude_paths) for r in rules) and (text := fc.get_text(rel)) is not None for item in inspect_migrations_text(rel, text, cfg, fc, rules)), key=lambda f: (f.path, f.line, f.kind, f.symbol))


def summarize_baseline_migrations(baseline_path: Path) -> dict[str, int]:
    """O(1) baseline read returning remaining ratchet counts grouped by migration id."""
    try:
        if baseline_path.is_symlink() or not baseline_path.is_file() or baseline_path.stat().st_size > 4 * 1024 * 1024:
            return {}
        entries = json.loads(baseline_path.read_text(encoding="utf-8")).get("entries")
    except (OSError, UnicodeError, json.JSONDecodeError, AttributeError):
        return {}
    totals: dict[str, int] = {}
    for e in (entries.values() if isinstance(entries, dict) else ()):
        if isinstance(e, dict) and e.get("kind") == "migration_legacy_ref" and isinstance(e.get("symbol"), str) and e["symbol"] and not isinstance(e.get("metric"), bool) and isinstance(e.get("metric"), int) and e["metric"] > 0:
            totals[e["symbol"]] = totals.get(e["symbol"], 0) + e["metric"]
    return dict(sorted(totals.items()))
