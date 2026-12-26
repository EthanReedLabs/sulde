"""Cross-language (<50ms) AST + lexical AI-slop hygiene scanner."""

from __future__ import annotations

import argparse, ast, bisect, re
from fnmatch import fnmatch
from pathlib import Path
from typing import Any, Iterable

from sulde.hygiene import Finding, HygieneConfig, config_from_mapping
from sulde.hygiene._cache import ALL_CODE_EXTS, ParsedFileCache, classify_hygiene_path, normalize_rel, parse_ast_safe

ANTI_SLOP_KINDS: tuple[str, ...] = ("anti_slop_trash_module", "anti_slop_swallowed_or_escape", "anti_slop_loop_io_or_quad", "anti_slop_async_blocking")
TRASH_MODULE_STEMS = frozenset({"utils", "util", "helpers", "helper", "misc", "common", "temp", "tmp", "stuff", "shared_utils"})
_TEST_DIR_PARTS = frozenset({"tests", "test", "__tests__", "specs", "__mocks__"})
_TS_EXTS = frozenset({".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"})
_CLEANUP_CALLS = frozenset({"close", "unlink", "remove", "kill", "killpg", "terminate", "unlock", "release", "dispose", "shutdown"})
_LOOP_RW_ATTRS = frozenset({"read_text", "read_bytes", "write_text", "write_bytes"})
_LOOP_SYNC_CALLS = frozenset({"subprocess.run", "subprocess.check_output", "subprocess.check_call", "sqlite3.connect"})
_ASYNC_BLOCK_CALLS = _LOOP_SYNC_CALLS | frozenset({"time.sleep", "subprocess.call", "os.system", "urllib.request.urlopen", "requests.get", "requests.post", "requests.put", "requests.delete", "requests.patch", "requests.head", "requests.request"})
_ALLOW_PY_RE = re.compile(r"#\s*sulde:allow-slop\(\s*reason\s*=\s*[^)\s][^)]*\)")
_ALLOW_BRACE_RE = re.compile(r"//\s*sulde:allow-slop\(\s*reason\s*=\s*[^)\s][^)]*\)")
_GO_STRIP_RE = re.compile(r"//[^\n]*|/\*[\s\S]*?\*/|`[^`]*`|\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'")
_TS_CODE_TOK_RE = re.compile(r"//[^\n]*|/\*[\s\S]*?\*/|\"(?:\\.|[^\"\\\n])*\"|'(?:\\.|[^'\\\n])*'|[`{}]")
_TS_TMPL_TOK_RE = re.compile(r"\\[\s\S]|`|\$\{")
_TS_ESCAPE_RE = re.compile(r"\bas\s+unknown\s+as\b|\bas\s+any\b")
_TS_CATCH_RE = re.compile(r"\bcatch\s*(?:\([^)]*\))?\s*\{")
_TS_LOOP_RE = re.compile(r"\b(?:for|while)\s*\(")
_TS_LOOP_IO_RE = re.compile(r"\b(?:readFileSync|writeFileSync|execSync|spawnSync|execFileSync)\s*\(")
_TS_REDUCE_RE = re.compile(r"\.reduce\s*\(")
_TS_SPREAD_RE = re.compile(r"\[\s*\.\.\.|\{\s*\.\.\.")
_TS_ASYNC_BLOCK_RE = re.compile(r"\b(?:readFileSync|writeFileSync|existsSync|readdirSync|statSync|mkdirSync|rmSync|unlinkSync|execSync|spawnSync|execFileSync)\s*\(")
_TS_ASYNC_OPEN_RE = re.compile(r"\basync\s+function\b[^{;]*\{|\basync\s*(?:\([^)]*\)|[A-Za-z_$][A-Za-z0-9_$]*)\s*(?::[^{=;]*)?=>\s*\{|(?:^|[;{}\n])(?:[ \t]*(?:public|private|protected|static|override|readonly)\b)*[ \t]*\basync\s+(?!function\b)[A-Za-z_$][A-Za-z0-9_$]*\s*(?:<[^>]*>)?\s*\([^)]*\)[^{;]*\{")
_TS_ASYNC_ARROW_BLOCK_RE = re.compile(r"\basync\s*(?:\([^)]*\)|[A-Za-z_$][A-Za-z0-9_$]*)\s*(?::[^\n={;]*)?=>\s*(?!\{)[^\n;]*\b(?:readFileSync|writeFileSync|existsSync|readdirSync|statSync|mkdirSync|rmSync|unlinkSync|execSync|spawnSync|execFileSync)\s*\(")
_GO_SWALLOW_RE = re.compile(r"(?:^|[;{\n])[ \t]*_\s*=\s*err\b")
_GO_IF_ERR_RE = re.compile(r"\bif\s+err\s*!=\s*nil\s*\{")
_GO_FOR_RE = re.compile(r"\bfor\b[^{\n]*\{")
_GO_LOOP_IO_RE = re.compile(r"\b(?:os\.ReadFile|os\.WriteFile|exec\.Command|sql\.Open|sort\.Slice)\s*\(")


def register_cli_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--anti-slop", action="store_true", help="Detect AI-slop patterns (trash modules, swallowed errors, loop I/O, async blocking)")

def _strip_go_code(content: str) -> str:
    return _GO_STRIP_RE.sub(lambda m: " " if "\n" not in (s := m.group(0)) else " " + "\n" * s.count("\n") + " ", content)

def _strip_ts_code(content: str) -> str:
    out, pos, n, in_tmpl, tmpl_braces = [], 0, len(content), False, []
    while pos < n:
        if not in_tmpl:
            if (m := _TS_CODE_TOK_RE.search(content, pos)) is None:
                out.append(content[pos:]); break
            out.append(content[pos : m.start()]); tok, pos = m.group(0), m.end()
            if tok == "{":
                out.append("{")
                if tmpl_braces: tmpl_braces[-1] += 1
            elif tok == "}":
                if tmpl_braces and tmpl_braces[-1] == 0:
                    out.append(" "); tmpl_braces.pop(); in_tmpl = True
                else:
                    out.append("}")
                    if tmpl_braces: tmpl_braces[-1] -= 1
            elif tok == "`":
                out.append(" "); in_tmpl = True
            else:
                out.append(" " if "\n" not in tok else " " + "\n" * tok.count("\n") + " ")
        else:
            if (m := _TS_TMPL_TOK_RE.search(content, pos)) is None:
                out.append("\n" * content[pos:].count("\n")); break
            if "\n" in (span := content[pos : m.start()]):
                out.append("\n" * span.count("\n"))
            tok, pos = m.group(0), m.end()
            if tok[0] == "\\":
                out.append("\n") if tok == "\\\n" else None
            elif tok == "`":
                out.append(" "); in_tmpl = False
            else:
                out.append(" "); tmpl_braces.append(0); in_tmpl = False
    return "".join(out)

def _match_delim(text: str, start: int, o: str, c: str) -> int:
    depth = 0
    for i in range(start, len(text)):
        depth += (text[i] == o) - (text[i] == c)
        if depth == 0:
            return i
    return -1

def _brace_exempt(lines: tuple[str, ...], start_ln: int, end_ln: int | None = None) -> bool:
    return any(_ALLOW_BRACE_RE.search(lines[i - 1]) for i in range(max(1, start_ln - 1), min(len(lines), end_ln or start_ln) + 1))

def _has_raw_comment(lines: tuple[str, ...], start_ln: int, end_ln: int) -> bool:
    return any("//" in lines[i - 1] or "/*" in lines[i - 1] for i in range(max(1, start_ln), min(len(lines), end_ln) + 1))

def _dotted(expr: ast.AST) -> str:
    parts, cur = [], expr
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr); cur = cur.value
    return ".".join(reversed(parts + [cur.id])) if isinstance(cur, ast.Name) else ""

def _expr_names(node: ast.AST) -> set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}

def _is_broad_except(h: ast.ExceptHandler) -> bool:
    items = () if h.type is None else (h.type.elts if isinstance(h.type, ast.Tuple) else (h.type,))
    return h.type is None or any((isinstance(x, ast.Name) and x.id in {"Exception", "BaseException"}) or (isinstance(x, ast.Attribute) and x.attr in {"Exception", "BaseException"}) for x in items)

def _is_cleanup_try(node: ast.Try) -> bool:
    stmt = node.body[0] if len(node.body) == 1 else None
    val = (stmt.value.value if isinstance(stmt.value, ast.Await) else stmt.value) if isinstance(stmt, (ast.Expr, ast.Assign)) else None
    return isinstance(val, ast.Call) and ((isinstance(val.func, ast.Attribute) and val.func.attr.lower() in _CLEANUP_CALLS) or (isinstance(val.func, ast.Name) and val.func.id.lower() in _CLEANUP_CALLS))

def _is_trivial_loop(node: ast.For | ast.AsyncFor | ast.While) -> bool:
    if isinstance(node, ast.While):
        return False
    it = node.iter
    if isinstance(it, (ast.Tuple, ast.List, ast.Set)):
        return len(it.elts) <= 12
    if isinstance(it, ast.Call) and isinstance(it.func, ast.Name) and it.func.id == "range" and 1 <= len(it.args) <= 2:
        a = it.args
        return (len(a) == 1 and isinstance(a[0], ast.Constant) and isinstance(a[0].value, int) and a[0].value <= 12) or (len(a) == 2 and all(isinstance(x, ast.Constant) and isinstance(x.value, int) for x in a) and (a[1].value - a[0].value) <= 12)
    return False

def _emit_grouped(rel: str, hits: dict[tuple[str, str], list[int]]) -> list[Finding]:
    return [Finding("anti_slop", k, rel, sym, len(lns := sorted(set(raw))), 0, f"{rel}:{lns[0]} {sym} triggered {k} ({len(lns)}x)", "warning" if k == "anti_slop_loop_io_or_quad" else "error", lns[0]) for (k, sym), raw in sorted(hits.items())]


def _inspect_python_slop(rel: str, content: str, lines: tuple[str, ...], cache: ParsedFileCache | None) -> list[Finding]:
    has_exc, has_cast, has_c, has_d = ("except" in content), ("cast(" in content), ("for " in content or "while " in content), ("async def" in content)
    if not (has_exc or has_cast or has_c or has_d) or (tree := cache.get_ast(rel) if cache is not None else parse_ast_safe(content, rel)) is None:
        return []
    hits: dict[tuple[str, str], list[int]] = {}

    def rec(kind: str, sym: str, ln: int) -> None:
        if not any(_ALLOW_PY_RE.search(lines[i - 1]) for i in range(max(1, ln - 1), min(len(lines), ln) + 1)):
            hits.setdefault((kind, sym), []).append(ln)

    def scan_expr(expr: ast.AST | None, scope: str, loop_d: int, loop_t: set[str], fresh: set[str], in_async: bool) -> None:
        if expr is None or (not has_cast and loop_d == 0 and not in_async):
            return
        for n in ast.walk(expr):
            if loop_d > 0 and isinstance(n, ast.NamedExpr) and (_expr_names(n.value) & loop_t):
                loop_t.add(n.target.id)
            elif isinstance(n, ast.Call):
                dot, attr = _dotted(n.func), (n.func.attr if isinstance(n.func, ast.Attribute) else "")
                if has_cast and dot in {"cast", "typing.cast"} and n.args and (_dotted(n.args[0]) in {"Any", "typing.Any"} or (isinstance(n.args[0], ast.Constant) and n.args[0].value in {"Any", "typing.Any"})):
                    rec("anti_slop_swallowed_or_escape", scope, n.lineno)
                if in_async and (dot in _ASYNC_BLOCK_CALLS or (isinstance(n.func, ast.Name) and n.func.id == "open") or attr in _LOOP_RW_ATTRS):
                    rec("anti_slop_async_blocking", scope, n.lineno)
                if loop_d > 0:
                    if dot in _LOOP_SYNC_CALLS or dot in {"copy.deepcopy", "deepcopy"}:
                        rec("anti_slop_loop_io_or_quad", scope, n.lineno)
                    elif attr in _LOOP_RW_ATTRS and (loop_d >= 2 or not (_expr_names(n.func.value) & loop_t)):
                        rec("anti_slop_loop_io_or_quad", scope, n.lineno)
                    elif attr == "sort" and isinstance(n.func, ast.Attribute) and isinstance(n.func.value, ast.Name) and n.func.value.id not in fresh:
                        rec("anti_slop_loop_io_or_quad", scope, n.lineno)

    def visit(stmts: list[ast.stmt], scope: str, loop_d: int, loop_t: frozenset[str], fresh: set[str], in_async: bool) -> None:
        cur_t, cur_fresh = set(loop_t), set(fresh)
        for s in stmts:
            if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                visit(s.body, s.name if scope == "<module>" else f"{scope}.{s.name}", 0, frozenset(), set(), isinstance(s, ast.AsyncFunctionDef))
                continue
            if isinstance(s, ast.Try) and has_exc:
                for h in s.handlers:
                    if _is_broad_except(h) and h.body and all(isinstance(x, ast.Pass) or (isinstance(x, ast.Expr) and isinstance(x.value, ast.Constant) and x.value.value is Ellipsis) for x in h.body) and not _is_cleanup_try(s) and not any("#" in lines[i - 1] for i in range(max(1, h.lineno), min(len(lines), h.body[-1].lineno) + 1)):
                        rec("anti_slop_swallowed_or_escape", scope, h.lineno)
            if isinstance(s, (ast.For, ast.AsyncFor, ast.While)):
                scan_expr(s.test if isinstance(s, ast.While) else s.iter, scope, loop_d, cur_t, cur_fresh, in_async)
                nxt_d = loop_d if _is_trivial_loop(s) else loop_d + 1
                visit(s.body, scope, nxt_d, frozenset(cur_t if isinstance(s, ast.While) else (cur_t | _expr_names(s.target))), set(), in_async)
                visit(s.orelse, scope, loop_d, frozenset(cur_t), cur_fresh, in_async)
                continue
            if loop_d > 0 and isinstance(s, (ast.Assign, ast.AnnAssign)):
                tgt = s.targets[0] if isinstance(s, ast.Assign) and len(s.targets) == 1 else (s.target if isinstance(s, ast.AnnAssign) else None)
                if isinstance(tgt, ast.Name) and (v := s.value) is not None:
                    tname = tgt.id
                    if tname not in cur_fresh and ((isinstance(v, ast.Call) and isinstance(v.func, ast.Name) and v.func.id == "sorted" and v.args and isinstance(v.args[0], ast.Name) and v.args[0].id == tname) or (isinstance(v, ast.BinOp) and isinstance(v.op, ast.Add) and ((isinstance(v.left, ast.Name) and v.left.id == tname and isinstance(v.right, (ast.List, ast.Tuple))) or (isinstance(v.right, ast.Name) and v.right.id == tname and isinstance(v.left, (ast.List, ast.Tuple))))) or (isinstance(v, (ast.List, ast.Tuple)) and any(isinstance(e, ast.Starred) and isinstance(e.value, ast.Name) and e.value.id == tname for e in v.elts))):
                        rec("anti_slop_loop_io_or_quad", scope, s.lineno)
                    if isinstance(v, (ast.List, ast.Tuple, ast.Set, ast.Dict)) and not any(isinstance(n, ast.Name) and n.id == tname for n in ast.walk(v)):
                        cur_fresh.add(tname)
                    if _expr_names(v) & cur_t:
                        cur_t.add(tname)
            for fn in ("value", "test", "iter", "exc", "cause", "subject"):
                scan_expr(sub, scope, loop_d, cur_t, cur_fresh, in_async) if isinstance(sub := getattr(s, fn, None), ast.AST) else None
            [scan_expr(it.context_expr, scope, loop_d, cur_t, cur_fresh, in_async) for it in (getattr(s, "items", ()) or ())]
            [visit(ch, scope, loop_d, frozenset(cur_t), cur_fresh, in_async) for attr in ("body", "orelse", "finalbody") if isinstance(ch := getattr(s, attr, None), list)]
            [visit(h.body, scope, loop_d, frozenset(cur_t), cur_fresh, in_async) for h in (getattr(s, "handlers", ()) or ())]
            [visit(c.body, scope, loop_d, frozenset(cur_t), cur_fresh, in_async) for c in (getattr(s, "cases", ()) or ())]

    visit(tree.body, "<module>", 0, frozenset(), set(), False)
    return _emit_grouped(rel, hits)


def _inspect_ts_slop(rel: str, content: str, lines: tuple[str, ...]) -> list[Finding]:
    cleaned, hits = _strip_ts_code(content), {}
    nl = [i for i, ch in enumerate(cleaned) if ch == "\n"]
    ln_at = lambda idx: bisect.bisect_left(nl, idx) + 1
    rec = lambda k, ln: hits.setdefault((k, "<module>"), []).append(ln) if not _brace_exempt(lines, ln) else None
    for m in _TS_ESCAPE_RE.finditer(cleaned):
        rec("anti_slop_swallowed_or_escape", ln_at(m.start()))
    for m in _TS_CATCH_RE.finditer(cleaned):
        if (cb := _match_delim(cleaned, m.end() - 1, "{", "}")) > 0 and cleaned[m.end() : cb].strip(" \t\r\n;") == "":
            s_ln, e_ln = ln_at(m.end() - 1), ln_at(cb)
            if not _has_raw_comment(lines, s_ln, e_ln) and not _brace_exempt(lines, s_ln, e_ln):
                hits.setdefault(("anti_slop_swallowed_or_escape", "<module>"), []).append(s_ln)
    for m in _TS_LOOP_RE.finditer(cleaned):
        if (cp := _match_delim(cleaned, m.end() - 1, "(", ")")) > 0:
            ws = len(cleaned[cp + 1 :]) - len(cleaned[cp + 1 :].lstrip())
            if cp + 1 + ws < len(cleaned) and cleaned[cp + 1 + ws] == "{" and (cb := _match_delim(cleaned, cp + 1 + ws, "{", "}")) > 0:
                [rec("anti_slop_loop_io_or_quad", ln_at(x.start())) for x in _TS_LOOP_IO_RE.finditer(cleaned, cp + 2 + ws, cb)]
    for m in _TS_REDUCE_RE.finditer(cleaned):
        if (cp := _match_delim(cleaned, m.end() - 1, "(", ")")) > 0:
            [rec("anti_slop_loop_io_or_quad", ln_at(x.start())) for x in _TS_SPREAD_RE.finditer(cleaned, m.end(), cp)]
    for m in _TS_ASYNC_OPEN_RE.finditer(cleaned):
        if (cb := _match_delim(cleaned, m.end() - 1, "{", "}")) > 0:
            [rec("anti_slop_async_blocking", ln_at(x.start())) for x in _TS_ASYNC_BLOCK_RE.finditer(cleaned, m.end(), cb)]
    [rec("anti_slop_async_blocking", ln_at(m.start())) for m in _TS_ASYNC_ARROW_BLOCK_RE.finditer(cleaned)]
    return _emit_grouped(rel, hits)


def _inspect_go_slop(rel: str, content: str, lines: tuple[str, ...]) -> list[Finding]:
    cleaned, hits = _strip_go_code(content), {}
    nl = [i for i, ch in enumerate(cleaned) if ch == "\n"]
    ln_at = lambda idx: bisect.bisect_left(nl, idx) + 1
    rec = lambda k, ln: hits.setdefault((k, "<module>"), []).append(ln) if not _brace_exempt(lines, ln) else None
    [rec("anti_slop_swallowed_or_escape", ln_at(m.end() - 1)) for m in _GO_SWALLOW_RE.finditer(cleaned)]
    for m in _GO_IF_ERR_RE.finditer(cleaned):
        if (cb := _match_delim(cleaned, m.end() - 1, "{", "}")) > 0 and cleaned[m.end() : cb].strip(" \t\r\n;") == "":
            s_ln, e_ln = ln_at(m.end() - 1), ln_at(cb)
            if not _has_raw_comment(lines, s_ln, e_ln) and not _brace_exempt(lines, s_ln, e_ln):
                hits.setdefault(("anti_slop_swallowed_or_escape", "<module>"), []).append(s_ln)
    for m in _GO_FOR_RE.finditer(cleaned):
        if (cb := _match_delim(cleaned, m.end() - 1, "{", "}")) > 0:
            [rec("anti_slop_loop_io_or_quad", ln_at(x.start())) for x in _GO_LOOP_IO_RE.finditer(cleaned, m.end(), cb)]
    return _emit_grouped(rel, hits)


def inspect_anti_slop_text(rel: str, content: str, cfg: HygieneConfig, cache: ParsedFileCache | None = None) -> list[Finding]:
    norm = normalize_rel(rel)
    if not cfg.enable_anti_slop or classify_hygiene_path(norm) != "code" or any(fnmatch(norm, p) or norm == p for p in cfg.anti_slop_allowlist):
        return []
    p, lines = Path(norm), (cache.get_lines(norm) if cache is not None else tuple(content.splitlines()))
    ext, findings = p.suffix.lower(), []
    if p.stem.lower() in TRASH_MODULE_STEMS and not ({x.lower() for x in p.parts[:-1]} & _TEST_DIR_PARTS):
        if not any((_ALLOW_PY_RE if ext == ".py" else _ALLOW_BRACE_RE).search(ln) for ln in lines[:5]):
            findings.append(Finding("anti_slop", "anti_slop_trash_module", norm, p.stem.lower(), 1, 0, f"{norm} uses generic trash module name '{p.stem}'", "error", 1))
    if ext == ".py":
        findings.extend(_inspect_python_slop(norm, content, lines, cache))
    elif ext in _TS_EXTS:
        findings.extend(_inspect_ts_slop(norm, content, lines))
    elif ext == ".go":
        findings.extend(_inspect_go_slop(norm, content, lines))
    return findings


def scan_anti_slop(root: Path, config: HygieneConfig | dict[str, Any] | None = None, files: Iterable[Path | str] | None = None, *, cache: ParsedFileCache | None = None) -> list[Finding]:
    cfg = config if isinstance(config, HygieneConfig) else config_from_mapping(config)
    if not cfg.enable_anti_slop:
        return []
    fc = cache or ParsedFileCache(root)
    rels = sorted({normalize_rel(Path(f).resolve().relative_to(fc.root) if Path(f).is_absolute() else f) for f in files}) if files is not None else sorted(p.relative_to(fc.root).as_posix() for p in fc.walk(set(cfg.exclude_dirs)) if p.suffix.lower() in ALL_CODE_EXTS)
    return sorted((item for rel in rels if (text := fc.get_text(rel)) is not None for item in inspect_anti_slop_text(rel, text, cfg, fc)), key=lambda f: (f.path, f.line, f.kind, f.symbol))
