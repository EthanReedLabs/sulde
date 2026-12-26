"""Shared single-parse file cache, pure path classifier, and git cat-file --batch reader."""

from __future__ import annotations

import ast, io, os, re, subprocess, tokenize
from pathlib import Path
from typing import Any, Iterable

from sulde.hygiene import walk_files

NON_PYTHON_EXTS = frozenset({".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".kt", ".swift", ".dart", ".go", ".rs", ".java"})
ALL_CODE_EXTS = NON_PYTHON_EXTS | {".py"}
MANIFEST_NAMES = frozenset({"pyproject.toml", "package.json", "cargo.toml", "go.mod", "pubspec.yaml", "libs.versions.toml", "package.swift", "build.gradle", "build.gradle.kts"})
RULE_NAMES = frozenset({"claude.md", "agents.md", "skill.md"})
TEST_SUPPORT_STEMS = frozenset({"conftest", "fixtures", "helpers"})
_BRACE_STRIP_RE = re.compile(r"/\*.*?\*/|//[^\n]*|\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`", re.S)
_BRACE_COMMENTS_RE = re.compile(r"(\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`)|/\*.*?\*/|//[^\n]*", re.S)
_HASH_COMMENT_RE = re.compile(r"(?m)#[^\n]*")
_MAX_BLOB_BYTES = 2 * 1024 * 1024
_UNSET = object()


def parse_ast_safe(content: str, filename: str = "<unknown>") -> ast.Module | None:
    try:
        return ast.parse(content, filename=filename)
    except (SyntaxError, ValueError):
        return None


def normalize_rel(path: str | Path) -> str:
    rel = str(path).replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    return rel


def classify_hygiene_path(rel_path: str) -> str:
    """Classify a repo-relative path into 'test', 'code', 'manifest', 'rule', or 'other'."""
    p = Path(normalize_rel(rel_path))
    name, stem, ext, parts = p.name.lower(), p.stem.lower(), p.suffix.lower(), tuple(x.lower() for x in p.parts[:-1])
    if name in MANIFEST_NAMES or (name.startswith("requirements") and ext == ".txt"):
        return "manifest"
    if name in RULE_NAMES or (ext == ".md" and parts[:2] == (".claude", "rules")):
        return "rule"
    if ext not in ALL_CODE_EXTS:
        return "other"
    if stem in TEST_SUPPORT_STEMS or stem.endswith(("_fixture", "_fixtures", "_helper", "_helpers")):
        return "code"
    if ext == ".py":
        return "test" if (name.startswith("test_") or name.endswith("_test.py") or ("tests" in parts and not name.startswith("__"))) else "code"
    return "test" if (name.endswith(("_test.go", "_test.dart", "test.kt", "tests.swift")) or ".test." in name or ".spec." in name or "tests" in parts or "__tests__" in parts) else "code"


def strip_brace_code(content: str) -> tuple[str, ...]:
    return tuple(_BRACE_STRIP_RE.sub(lambda m: "\n" * m.group(0).count("\n"), content).splitlines())


def _strip_py_comments(content: str) -> str:
    out, offsets = list(content), [0]
    for ln in content.splitlines(keepends=True):
        offsets.append(offsets[-1] + len(ln))
    try:
        for tok in tokenize.generate_tokens(io.StringIO(content).readline):
            if tok.type == tokenize.COMMENT:
                s, e = offsets[tok.start[0] - 1] + tok.start[1], min(offsets[tok.end[0] - 1] + tok.end[1], len(out))
                out[s:e] = ["\n" if ch == "\n" else " " for ch in out[s:e]]
        return "".join(out)
    except (tokenize.TokenError, IndentationError):
        return _HASH_COMMENT_RE.sub("", content)


def strip_comments_preserve_lines(rel_path: str, content: str) -> str:
    ext = Path(rel_path).suffix.lower()
    if ext == ".py":
        return _strip_py_comments(content)
    if ext in NON_PYTHON_EXTS:
        return _BRACE_COMMENTS_RE.sub(lambda m: m.group(1) if m.group(1) is not None else "\n" * m.group(0).count("\n"), content)
    return _HASH_COMMENT_RE.sub("", content) if ext in {".sh", ".yaml", ".yml", ".toml"} else content


class ParsedFileCache:
    """Per-scan file cache guaranteeing single disk read and single AST parse per file."""

    def __init__(self, root: Path, overrides: dict[str, str] | None = None) -> None:
        self.root, self._overrides = root.resolve(), {normalize_rel(k): v for k, v in (overrides or {}).items()}
        self._texts, self._lines, self._asts, self._brace, self._stripped, self._walks = {}, {}, {}, {}, {}, {}

    def walk(self, excluded: set[str]) -> list[Path]:
        if (key := frozenset(excluded)) not in self._walks:
            self._walks[key] = walk_files(self.root, excluded)
        return self._walks[key]

    def get_text(self, rel_path: str) -> str | None:
        if (rel := normalize_rel(rel_path)) in self._overrides:
            return self._overrides[rel]
        if rel not in self._texts:
            full = self.root / rel
            try:
                self._texts[rel] = None if (full.is_symlink() or not full.is_file()) else full.read_text(encoding="utf-8", errors="replace")
            except OSError:
                self._texts[rel] = None
        return self._texts[rel]

    def get_lines(self, rel_path: str) -> tuple[str, ...]:
        if (rel := normalize_rel(rel_path)) not in self._lines:
            self._lines[rel] = tuple(t.splitlines()) if (t := self.get_text(rel)) is not None else ()
        return self._lines[rel]

    def get_ast(self, rel_path: str) -> ast.Module | None:
        if (cached := self._asts.get(rel := normalize_rel(rel_path), _UNSET)) is not _UNSET:
            return cached
        self._asts[rel] = (tree := parse_ast_safe(text, rel) if (text := self.get_text(rel)) is not None else None)
        return tree

    def get_brace_cleaned(self, rel_path: str) -> tuple[str, ...]:
        if (rel := normalize_rel(rel_path)) not in self._brace:
            self._brace[rel] = strip_brace_code(text) if (text := self.get_text(rel)) is not None else ()
        return self._brace[rel]

    def get_comment_stripped(self, rel_path: str) -> str:
        if (rel := normalize_rel(rel_path)) not in self._stripped:
            self._stripped[rel] = strip_comments_preserve_lines(rel, text) if (text := self.get_text(rel)) is not None else ""
        return self._stripped[rel]


def git_cat_file_batch(root: Path, specs: Iterable[str]) -> dict[str, str | None]:
    """Read multiple git objects via a single lock-free `git cat-file --batch` subprocess."""
    if not (ordered := [s for s in dict.fromkeys(specs) if "\n" not in s and "\r" not in s]):
        return {}
    cmd = ["git", "--no-pager", "--no-lazy-fetch", "--no-optional-locks", "-c", "core.fsmonitor=", "cat-file", "--batch"]
    proc = subprocess.run(cmd, cwd=root, input=("\n".join(ordered) + "\n").encode("utf-8"), capture_output=True, env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"}, check=False)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.decode("utf-8", errors="replace").strip() or "git cat-file --batch failed")
    out, pos, total, results = proc.stdout, 0, len(proc.stdout), {}
    for spec in ordered:
        if (nl := out.find(b"\n", pos) if pos < total else -1) == -1:
            results[spec] = None
            continue
        header, pos = out[pos:nl].decode("utf-8", errors="replace"), nl + 1
        parts = header.split(" ")
        if header.endswith((" missing", " ambiguous", " excluded")) or len(parts) != 3 or parts[1] not in {"blob", "tree", "commit", "tag"} or not parts[2].isdigit():
            results[spec] = None
            continue
        size = int(parts[2])
        results[spec] = out[pos : pos + size].decode("utf-8", errors="replace") if parts[1] == "blob" and size <= _MAX_BLOB_BYTES else None
        pos += size + 1
    return results


def staged_meta(root: Path) -> tuple[dict[str, str], set[str]]:
    """Return (renames_new_to_old, staged_symlink_paths) from staged git index diff."""
    cmd = ["git", "--no-pager", "--no-lazy-fetch", "--no-optional-locks", "-c", "core.fsmonitor=", "diff", "--cached", "-M", "--raw", "--diff-filter=ACMR", "-z"]
    proc = subprocess.run(cmd, cwd=root, capture_output=True, env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"}, check=False)
    if proc.returncode != 0:
        return {}, set()
    renames, symlinks, it = {}, set(), iter(proc.stdout.split(b"\x00"))
    for rec in it:
        if len(fields := rec.decode("utf-8", errors="replace").lstrip(":").split()) < 5:
            continue
        new_mode, status, p1 = fields[1], fields[4], normalize_rel(next(it, b"").decode("utf-8", errors="replace"))
        if status.startswith(("R", "C")):
            p2 = normalize_rel(next(it, b"").decode("utf-8", errors="replace"))
            (symlinks.add(p2) if new_mode == "120000" else renames.__setitem__(p2, p1) if status.startswith("R") and p1 else None) if p2 else None
        elif new_mode == "120000" and p1:
            symlinks.add(p1)
    return renames, symlinks


def load_staged_snapshots(root: Path, rel_paths: Iterable[str], *, renames: dict[str, str] | None = None, symlinks: set[str] | None = None) -> tuple[dict[str, str], dict[str, str]]:
    """Return (staged_texts, head_texts) for staged paths using one git cat-file --batch call."""
    if renames is None or symlinks is None:
        d_ren, d_sym = staged_meta(root)
        renames, symlinks = (d_ren if renames is None else renames), (d_sym if symlinks is None else symlinks)
    if not (norm := sorted({normalize_rel(p) for p in rel_paths if p} - symlinks)):
        return {}, {}
    hmap = {p: renames.get(p, p) for p in norm}
    blobs = git_cat_file_batch(root, [f":{p}" for p in norm] + [f"HEAD:{h}" for h in hmap.values()])
    return ({p: t for p in norm if (t := blobs.get(f":{p}")) is not None}, {p: t for p, h in hmap.items() if (t := blobs.get(f"HEAD:{h}")) is not None})
