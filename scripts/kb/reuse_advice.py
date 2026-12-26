"""Automatic source-bound reuse hints at observed editing boundaries.

No model, graph, permission decision, tool execution or business-file mutation.
Exact syntax/text overlap is a candidate, never semantic equivalence or a mandate
to inherit. All output goes to the Hook caller, not a shared confirmation surface.
"""
from __future__ import annotations

import hashlib, importlib, importlib.util, json, os, posixpath, re, subprocess, sys, time
from pathlib import Path


def _load_sibling(name: str, script: str | None = None):
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name != name or name in sys.modules:
            raise
        loader = sys.modules.get("sulde.loader") or importlib.import_module("sulde.loader")
        return loader.load_module(Path(__file__).resolve().with_name(script or f"{name}.py"), name=name)


_PROMPT_NOISE: object | None = None


def _prompt_reuse_allowed(prompt: str) -> bool:
    global _PROMPT_NOISE
    if _PROMPT_NOISE is None:
        mod_path = Path(__file__).resolve().parents[2] / "hooks" / "lib" / "prompt_noise.py"
        try:
            if not mod_path.is_file():
                _PROMPT_NOISE = False
            elif (loader := sys.modules.get("sulde.loader")) is not None and hasattr(loader, "load_module"):
                _PROMPT_NOISE = loader.load_module(mod_path, name="_sulde_reuse_prompt_noise")
            elif (spec := importlib.util.spec_from_file_location("_sulde_reuse_prompt_noise", mod_path)) and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                sys.modules["_sulde_reuse_prompt_noise"] = mod
                spec.loader.exec_module(mod)
                _PROMPT_NOISE = mod
        except (ImportError, OSError, RuntimeError, ValueError):
            _PROMPT_NOISE = False
    return bool(_PROMPT_NOISE.classify_prompt_reuse_intent(prompt).allow_reuse) if (_PROMPT_NOISE and hasattr(_PROMPT_NOISE, "classify_prompt_reuse_intent")) else bool(CODING.search(prompt[:8192]))


CODE = {".py", ".java", ".kt", ".swift", ".dart", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".go", ".rs"}
SOURCE_DIRS = {"src", "lib", "app", "shared", "common", "core", "scripts"}
PROJECT_FILES = ("package.json", "pyproject.toml", "pubspec.yaml", "Cargo.toml", "go.mod", "build.gradle.kts", "build.gradle", "Package.swift")
COMMON = {"base", "common", "shared", "mixin", "service", "repository", "组件", "公共"}
IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")
QUERY_WORDS = COMMON | {"implement", "refactor", "fix", "code", "feature", "add", "create", "update", "please", "a", "an", "the", "to", "in", "of", "for", "with", "and", "or", "this", "that", "it", "new", "existing", "continue", "next", "step", "class", "function", "method", "file"}
DEFINITION = re.compile(r"\b(?:class|interface|protocol|struct|func|fun|function)\s+([A-Za-z_]\w*)")
CODING = re.compile(r"代码|编码|实现|重构|修复|开发|新增.*(?:页|功能)|\b(?:implement|refactor|fix|code|feature)\b", re.I)
CONTINUE = re.compile(r"\s*(?:(?:进入|继续)?\s*下一步|开始吧|继续|continue|next step)[。.!！\s]*", re.I)
STOP = re.compile(r"^\s*(?:(?:先|立即)?(?:暂停|停止|取消|不要|别再)|(?:stop|pause|cancel|do not|don't)\b)", re.I)
HEADER = "[Sulde 主动复用辅助；仅建议，不改变权限]"
HYGIENE_HEADER = "[Sulde 结构提示；仅建议，不改变权限]"
HYGIENE_MAX_CHARS = 262_144
METHOD = "先读候选及真实调用方，比较职责、状态归属、生命周期、失败/释放与依赖方向；兼容才复用，可继承、组合或委托。新项目以首个完整实现供后续查找，不预建大基类。文本相似不等于语义相同；保留不同实现时在现有任务报告说明原因。"


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _words(value: str) -> set[str]:
    value = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", value)
    value = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", value)
    return {part.casefold() for part in re.findall(r"[A-Za-z][A-Za-z0-9]*|[\u4e00-\u9fff]+", value)}


def _lexical_text(text: str) -> str:
    # Lexical hints only for partial patches/non-Python languages. Never execute
    # project code or advertise these as resolved semantic dependencies. Keep
    # offsets/lines so declarations after a comment still have source locations.
    return re.sub(r"/\*.*?\*/|//[^\n]*|\#[^\n]*|\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|\x60(?:\\.|[^\x60\\])*\x60",
                  lambda match: re.sub(r"[^\n]", " ", match.group()), text, flags=re.S)


def _symbols(text: str) -> set[str]:
    return set(IDENTIFIER.findall(_lexical_text(text)))


def _query_symbols(prompt: str) -> set[str]:
    symbols = {name for name in IDENTIFIER.findall(prompt[:8192]) if name.casefold() not in QUERY_WORDS}
    symbols.update(re.findall(r"\x60([A-Za-z_][A-Za-z_0-9]*)\x60", prompt[:8192]))
    return symbols


def _patch_input(args) -> str:
    if isinstance(args, dict) and "command" in args:
        # Codex Hook wire input, not shell syntax. Do not fall back to another
        # field when the authoritative command is invalid or ambiguous.
        value = args["command"]
        lines = value.strip().splitlines() if isinstance(value, str) else []
        if not lines or lines[0] != "*** Begin Patch" or lines[-1] != "*** End Patch":
            return ""
        return "\n".join(lines)
    value = args.get("patch", args.get("input", "")) if isinstance(args, dict) else args
    return value if isinstance(value, str) else ""


def _submitted(payload: dict, root: Path) -> dict[str, str]:
    tool = str(payload.get("tool_name") or payload.get("toolName") or "").split(".")[-1].lower()
    args = payload.get("tool_input", payload.get("toolInput", {}))
    if tool == "apply_patch":
        patch = _patch_input(args)
        sections, current = {}, None
        if isinstance(patch, str):
            for line in patch[:16384].splitlines():
                header = re.fullmatch(r"\*\*\* (Add File|Update File|Delete File|Move to): (.+)", line)
                if header:
                    old = current
                    current = None if header[1] == "Delete File" else header[2]
                    if current:
                        sections.setdefault(current, [])
                        if header[1] == "Move to" and old:
                            sections[current].extend(sections.pop(old, []))
                elif current and line.startswith("+"):
                    sections[current].append(line[1:])
        result = {}
        for name, lines in sections.items():
            for path in targets({"tool_name": "Write", "tool_input": {"file_path": name}}, root):
                result[path] = "\n".join(lines)[:8192]
        return result
    if isinstance(args, dict):
        value = args.get("content", args.get("new_string", ""))
        if isinstance(value, str):
            return {path: value[:8192] for path in targets(payload, root)}
    return {}


def _nested_projects(path: str) -> list[str]:
    allowed = _load_sibling("task_context", "task_context.py").allowed
    if path.startswith(".worktrees/") and allowed(path[len(".worktrees/"):]):
        parts = path.split("/")
        # Registration is checked in inspect, within its shared I/O budget.
        # Unlike a hidden prototype, a worktree may have source at its root.
        return ["/".join(parts[:i]) for i in range(2, len(parts))][::-1]
    if not path.startswith(".ai-workspace/") or not allowed(path[len(".ai-workspace/"):]):
        return []
    parts = path.split("/")
    # An explicit source edit is a discovery hint, not a global include rule.
    return ["/".join(parts[:i]) for i in range(2, len(parts) - 1)
            if parts[i] in SOURCE_DIRS][-8:][::-1]


def _worktrees(root: Path, prefixes: set[str], budget) -> dict[str, tuple]:
    """Locate only explicit, registered same-repository trees; never rebind a session."""
    _req = _load_sibling("requirement_evidence", "requirement_evidence.py")
    _directory, read_bytes, git_read = _req._directory, _req.read_bytes, _load_sibling("task_context", "task_context.py").git_read
    if not prefixes:
        return {}
    if any(os.environ.get(name) for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR")):
        raise ValueError("redirected Git environment is not worktree evidence")
    raw = git_read(root, ["worktree", "list", "--porcelain", "-z"], budget)
    registered = []
    for record in raw.split(b"\0\0"):
        fields = record.split(b"\0")
        if fields[0].startswith(b"worktree ") and not any(
                f == b"bare" or f.startswith(b"prunable") for f in fields[1:]):
            registered.append(os.fsdecode(fields[0][9:]))
    common = git_read(root, ["rev-parse", "--path-format=absolute", "--git-common-dir"], budget).decode().splitlines()
    if len(common) != 1 or not Path(common[0]).is_absolute():
        raise ValueError("unknown repository identity")
    found = {}
    for prefix in sorted(prefixes):
        target = root / prefix
        if registered.count(str(target)) != 1:
            continue
        try:
            # Reject linked/replaced directories before invoking Git there.
            fd = _directory(root, prefix)
            try:
                directory = os.fstat(fd)
            finally:
                os.close(fd)
            link = read_bytes(root, prefix + "/.git", budget, max_bytes=4096)
            if not link.startswith(b"gitdir: "):
                continue
            actual = git_read(target, ["rev-parse", "--path-format=absolute", "--show-toplevel",
                                      "--git-common-dir", "--absolute-git-dir"], budget).decode().splitlines()
            if len(actual) != 3 or actual[:2] != [str(target), common[0]]:
                continue
            git_dir = Path(actual[2])
            relative = git_dir.relative_to(common[0])
            if len(relative.parts) != 2 or relative.parts[0] != "worktrees":
                continue
            back = read_bytes(Path(common[0]), relative.as_posix() + "/gitdir", budget, max_bytes=4096)
            backlink = Path(os.path.abspath(git_dir / os.fsdecode(back.removesuffix(b"\n"))))
            if backlink == target / ".git":
                found[prefix] = (actual[2], directory.st_dev, directory.st_ino,
                                 hashlib.sha256(link).hexdigest(), hashlib.sha256(back).hexdigest())
        except (OSError, ValueError, subprocess.SubprocessError):
            continue  # Unreadable identity is not proof of project membership.
    return found


def targets(payload: dict, root: Path) -> list[str]:
    tool = str(payload.get("tool_name") or payload.get("toolName") or "").split(".")[-1].lower()
    args = payload.get("tool_input", payload.get("toolInput", {}))
    paths = []
    if tool in {"write", "edit", "multiedit"} and isinstance(args, dict):
        paths = [args.get("file_path") or args.get("path")]
    elif tool == "apply_patch":
        patch = _patch_input(args)
        if isinstance(patch, str):
            paths = re.findall(r"^\*\*\* (?:Add File|Update File|Delete File|Move to): (.+)$", patch, re.M)
    result = []
    for value in paths[:16]:
        if not isinstance(value, str) or not value or Path(value).suffix not in CODE:
            continue
        allowed = _load_sibling("task_context", "task_context.py").allowed
        path = Path(value)
        try:
            # Do not resolve through a link: D02's reader verifies every component.
            relative = path.relative_to(root).as_posix() if path.is_absolute() else value
            if (allowed(relative) or _nested_projects(relative)) and Path(relative).suffix in CODE:
                result.append(relative)
        except ValueError:
            continue
    return sorted(set(result))[:8]


def _facts(path: str, raw: bytes, *, deadline: float | None = None) -> dict:
    import ast
    text = raw.decode("utf-8")
    definitions, chunks, references, relations = [], {}, set(), []
    analysis = f"syntax:python:{sys.version_info.major}.{sys.version_info.minor}:ast-v1"
    ownership = {}
    if path.endswith(".py"):
        tree = ast.parse(text)
        search = _load_sibling("reuse_python", "reuse_python.py").search
        ownership = search(tree, deadline=deadline)
        for node in ast.walk(tree):
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                definitions.append((node.name, node.lineno))
            if isinstance(node, ast.ClassDef):
                for base in node.bases:
                    names = {n.id for n in ast.walk(base) if isinstance(n, ast.Name)}
                    references.update(names)
                    relations.extend({"kind": "heritage", "target": name, "line": base.lineno} for name in names)
                for member in node.body:
                    if isinstance(member, ast.AnnAssign):
                        names = {n.id for n in ast.walk(member.annotation) if isinstance(n, ast.Name)}
                        references.update(names)
                        relations.extend({"kind": "member_type", "target": name, "line": member.lineno} for name in names)
            elif isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name):
                    references.add(node.func.id)
                elif isinstance(node.func, ast.Attribute):
                    references.add(node.func.attr)
                else:
                    continue
                relations.append({"kind": "call", "target": node.func.id if isinstance(node.func, ast.Name) else node.func.attr,
                                  "line": node.lineno})
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                references.update(alias.name for alias in node.names)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if len(node.body) >= 3 and sum(1 for _ in ast.walk(node)) >= 30:
                    # Ignore only the declaration name, not literals, arguments,
                    # decorators, receiver ownership or operations in the body.
                    original = node.name
                    node.name = "_operation"
                    chunks[_hash(ast.dump(node, include_attributes=False))] = node.lineno
                    node.name = original
    else:
        analyze = _load_sibling("reuse_languages", "reuse_languages.py").analyze
        syntax = analyze(path, raw, deadline=deadline)
        if syntax["analysis"].startswith("syntax:"):
            return {"sha256": hashlib.sha256(raw).hexdigest(), "text": text, **syntax}
        analysis = syntax["analysis"]
        lexical = _lexical_text(text)
        definitions = [(m.group(1), text.count("\n", 0, m.start()) + 1)
                       for m in DEFINITION.finditer(lexical)][:40]
        references = set(IDENTIFIER.findall(lexical)) - {name for name, _ in definitions}
        # Conservative lexical candidates for unsupported language semantics.
        lines = [(i, line.strip()) for i, line in enumerate(text.splitlines(), 1)
                 if len(line.strip()) >= 8 and not line.lstrip().startswith(("//", "/*", "*", "import ", "package "))]
        for offset in range(min(128, max(0, len(lines) - 5))):
            block = "\n".join(line for _, line in lines[offset:offset + 6])
            if len(block) >= 160:
                chunks[_hash(block)] = lines[offset][0]
    return {"sha256": hashlib.sha256(raw).hexdigest(), "definitions": definitions[:40],
            "chunks": dict(list(chunks.items())[:128]), "text": text, "references": references,
            "relations": relations[:128], "analysis": analysis, **ownership}


def inspect(root: Path, focus: list[str], prior: list[str] = ()) -> dict:
    EvaluationBudget = _load_sibling("engineering_contract", "engineering_contract.py").EvaluationBudget
    read_bytes = _load_sibling("requirement_evidence", "requirement_evidence.py").read_bytes
    allowed, inventory = (_tc := _load_sibling("task_context", "task_context.py")).allowed, _tc.inventory
    budget = EvaluationBudget(time.monotonic() + .4)
    projects, markers, unavailable, owners = {}, {}, [], {}
    explicit_trees = {"/".join(path.split("/")[:2]) for path in focus
                      if path.startswith(".worktrees/") and _nested_projects(path)}

    def registered(prefixes):
        try:
            return _worktrees(root, prefixes, budget)
        except (OSError, ValueError, subprocess.SubprocessError):
            return {}

    trees = registered(explicit_trees) if explicit_trees else {}

    def marker(project):
        if project not in markers:
            markers[project] = False
            for name in PROJECT_FILES:
                if not budget.reserve(targets=1):
                    markers[project] = None
                    break
                try:
                    raw = read_bytes(root, project + "/" + name, budget, max_bytes=16384)
                except FileNotFoundError:
                    continue
                except (OSError, ValueError):
                    markers[project] = None
                    break
                try:
                    text = raw.decode("utf-8")
                    markers[project] = True if text.strip() and (name != "package.json" or
                                        isinstance(json.loads(text), dict)) else None
                except (ValueError, UnicodeError):
                    markers[project] = None
                break  # A present invalid/unreadable marker is not absent.
        return markers[project]

    for path in focus:
        if allowed(path):
            projects[""] = True
            continue
        tree = "/".join(path.split("/")[:2]) if path.startswith(".worktrees/") else None
        if tree is not None and tree not in trees:
            unavailable.append(path)
            continue
        for project in _nested_projects(path):
            if project == tree or marker(project):
                projects[project] = True
                break
            if markers[project] is None:
                unavailable.append(path)
                break
        else:
            unavailable.append(path)
    if not focus:
        projects[""] = True

    def owner(path):
        if path in owners:
            return owners[path]
        if allowed(path):
            return "" if "" in projects else None
        if any(value is None and path.startswith(p + "/") for p, value in markers.items()):
            return None
        project = next((p for p in sorted(projects, key=len, reverse=True) if p and path.startswith(p + "/") and
                        allowed(path[len(p) + 1:])), None)
        if project is not None:
            # Inventory/import hints do not activate another project. Check each
            # nearer directory once, including children absent from edit focus.
            for parent in Path(path).parents:
                directory = parent.as_posix()
                if directory == project:
                    break
                if marker(directory) is not False:
                    project = None
                    break
        owners[path] = project
        return project

    rows, attempted = {}, set()
    def read(path):
        if path in attempted or owner(path) is None or len(attempted) >= 64 or not budget.publishable():
            return
        attempted.add(path)
        try:
            rows[path] = _facts(path, read_bytes(root, path, budget, max_bytes=65536), deadline=budget.deadline)
        except (OSError, ValueError, UnicodeError, SyntaxError, RecursionError):
            unavailable.append(path)

    # Observe the target and its explicit one-hop local modules before unrelated
    # inventory consumes the budget. No alias/package resolution or code execution.
    for path in (*focus, *prior):
        read(path)
    imports = []
    for path in focus:
        for value in rows.get(path, {}).get("imports", []):
            candidate = posixpath.normpath(posixpath.join(posixpath.dirname(path), value))
            try:
                project = owner(candidate)
                if (len(imports) < 8 and candidate not in imports and Path(candidate).suffix in CODE and
                        project is not None and project == owner(path)):
                    imports.append(candidate)
                    read(candidate)
            except ValueError:
                continue  # Traversal/secret/foreign-project hints cannot expand the scope.
    # Locate applicable project guidance with the same reader/deadline. Keep
    # references and identities only; the Agent still reads/adopts the source.
    conventions = []
    directories = {str(Path(path).parent) for path in focus} | set(projects)
    rule_paths = {"AGENTS.md"}
    for directory in directories:
        for parent in (Path(directory), *Path(directory).parents):
            rule_paths.add((parent / "AGENTS.md").as_posix())
    for path in sorted(rule_paths, key=lambda p: (p != "AGENTS.md", p))[:8]:
        if not budget.publishable():
            break
        try:
            raw = read_bytes(root, path, budget, max_bytes=16384)
            conventions.append({"path": path, "line": 1, "sha256": hashlib.sha256(raw).hexdigest(),
                                "analysis": "project-convention"})
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            unavailable.append(path)
    paths, complete = [], not unavailable
    for project in projects:
        prefix = project + "/" if project else ""
        local_focus = tuple(p[len(prefix):] for p in focus if owner(p) == project)
        try:
            found, finished = inventory(root / project, budget, suffixes=CODE,
                                        preferred=local_focus + ("src", "lib", "app", "shared", "common", "core", "scripts"))
        except (OSError, ValueError):
            complete = False
            continue
        complete = complete and finished
        paths.extend(prefix + p for p in found if Path(p).suffix in CODE and owner(prefix + p) is not None)
        if len(paths) >= 200:
            complete = False
            paths = paths[:200]
            break
    selected = list(dict.fromkeys([p for p in (*focus, *prior, *imports) if owner(p) is not None] +
                                  sorted(paths, key=lambda p: (not bool(COMMON & _words(p)), p))))
    for path in selected[:64]:
        read(path)
    # Source/inventory reads are a state-changing interval. Recheck membership
    # before publishing; a removed/replaced tree cannot clear a prior finding.
    current_trees = registered(set(trees)) if trees else {}
    lost = {tree for tree, identity in trees.items() if current_trees.get(tree) != identity}
    if lost:
        def in_lost(path):
            return any(path.startswith(tree + "/") for tree in lost)
        unavailable.extend(path for path in focus if in_lost(path))
        rows = {path: row for path, row in rows.items() if not in_lost(path)}
        projects = {path: value for path, value in projects.items()
                    if path not in lost and not in_lost(path)}
        owners.clear()
        complete = False
    return {"rows": rows, "coverage": "bounded", "inventory_complete": complete,
            "omitted": len(selected) > 64 or not budget.publishable(), "unavailable": unavailable,
            "deadline": budget.deadline,
            "projects": {path: owner(path) for path in set(rows) | set(focus)}, "conventions": conventions}


def _ref(path: str, row: dict, line: int) -> dict:
    return {"path": path, "line": line, "sha256": row["sha256"], "analysis": row.get("analysis", "legacy")}


def _project(pair: dict) -> str | None:
    # Store the common relative prefix depth, not the same long owner on every
    # pair. Full source paths retain its identity within the existing byte cap.
    depth = pair.get("project")
    parts = pair["target"]["path"].split("/")
    if (type(depth) is not int or not 0 <= depth < len(parts) or
            pair["existing"]["path"].split("/")[:depth] != parts[:depth]):
        return None
    return "/".join(parts[:depth])


def _read_pair(pair: dict, scan: dict) -> bool:
    # A lower/different capability cannot prove an old candidate disappeared.
    # Legacy entries have no comparable fingerprint protocol; leave unresolved.
    return all(pair[side].get("analysis") is not None and
               scan["rows"].get(pair[side]["path"], {}).get("analysis") == pair[side]["analysis"] and
               ("project" not in pair or
                scan.get("projects", {}).get(pair[side]["path"], "") == _project(pair))
               for side in ("target", "existing"))


def _coverage(scan: dict) -> str:
    fallback = sorted({row["analysis"] for row in scan["rows"].values() if row.get("analysis", "").startswith("lexical:")})
    return ("语法适配降级为词法线索：" + ", ".join(fallback) + "；不证明定义/引用完整，不影响正常执行。") if fallback else ""


def _family(path: str) -> str:
    suffix = Path(path).suffix
    if suffix in {".java", ".kt"}:
        return "jvm"
    if suffix in {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx"}:
        return "js-ts"
    return suffix


def _label(ref: dict) -> str:
    return f'{json.dumps(ref["path"], ensure_ascii=False)}:{ref["line"]} sha256={ref["sha256"][:12]}'


def candidates(scan: dict, focus: list[str], *, hints: str = "", submitted: dict[str, str] | None = None) -> list[dict]:
    rows = scan["rows"]
    explicit = _query_symbols(hints)
    reference_groups, syntax_groups, submitted_groups, imported, pending_imported = {}, {}, {}, {}, {}
    def group(path):
        return scan.get("projects", {}).get(path, ""), _family(path)
    for path in focus:
        row = rows.get(path, {})
        references = row.get("search_references", row.get("references", ()))
        reference_groups.setdefault(group(path), set()).update(references)
        fragment = (submitted or {}).get(path, "")
        pending, pending_links = _symbols(fragment), ()
        pending_python = {}
        if fragment and path.endswith(".py"):
            import ast
            import textwrap
            search = _load_sibling("reuse_python", "reuse_python.py").search
            try:
                pending_python = search(ast.parse(textwrap.dedent(fragment)), deadline=scan.get("deadline"))
                pending = pending_python["search_references"] - row.get("bound_names", set())
            except (ValueError, SyntaxError, RecursionError):
                pending = set()  # Incomplete Python is not a bag of free method names.
        if fragment and _family(path) == "js-ts":
            analyze = _load_sibling("reuse_languages", "reuse_languages.py").analyze
            try:
                syntax = analyze(path, fragment.encode("utf-8"), deadline=scan.get("deadline"))
                if syntax["analysis"].startswith("syntax:"):
                    pending, pending_links = syntax["search_references"], syntax["import_links"]
            except (OSError, ValueError, SyntaxError, RecursionError):
                # Incomplete patch fragments are unknown, not free-name evidence.
                pending = set()
        if "search_references" in row:
            # Patch fragments cannot override a known local/imported binding
            # from this file. New/unresolved symbols remain weak search hints.
            pending -= set(row["references"]) - set(references)
        submitted_groups.setdefault(group(path), set()).update(pending)
        if row.get("analysis", "").startswith("syntax:"):
            syntax_groups.setdefault(group(path), set()).update(references)
        if path.endswith(".py"):
            matches = _load_sibling("reuse_python", "reuse_python.py").matches
            for facts, destination in ((row, imported), (pending_python, pending_imported)):
                for target, symbols in matches(path, facts, scan).items():
                    destination.setdefault(target, set()).update(symbols)
        for links, matches in ((row.get("import_links", ()), imported), (pending_links, pending_imported)):
            for module, symbol in links:
                target = posixpath.normpath(posixpath.join(posixpath.dirname(path), module))
                # Only already-read, same-project, exact one-hop source facts. No
                # filesystem probing or extension/package inference at ranking time.
                if target in rows and group(target) == group(path) and symbol in rows[target].get("exports", {}):
                    matches.setdefault(target, set()).add(symbol)
    ranked = []
    for path, row in rows.items():
        if path in focus:
            continue
        references = reference_groups.get(group(path), set())
        syntax_references = syntax_groups.get(group(path), set())
        pending = submitted_groups.get(group(path), set())
        definitions = row.get("search_definitions", row["definitions"])
        names = {name for name, _ in definitions}
        explicit_definitions = row["definitions"] + definitions
        requested = {name for name, _ in explicit_definitions} & explicit
        matches = (names & references) or requested or (names & pending)
        reason = ""
        rank = 0 if names & references else 1 if requested else 2 if names & pending else 3
        paired = path in imported or (rank >= 2 and path in pending_imported)
        if paired:
            matches = imported.get(path, pending_imported.get(path))
            line = min(row["exports"][name] for name in matches)
            origin = "当前源码静态导入与直接导出配对（非运行时/类型证明）" if path in imported else "待提交静态导入线索（非已写入事实）"
            reason = origin + " " + json.dumps(sorted(matches)[:3], ensure_ascii=False)
            rank = -1 if path in imported else 2
        elif matches:
            origin = ("当前源码符号引用（语法位置；类型/运行时关系仍待核验）" if names & syntax_references else
                      "当前源码词法线索（非语法关系证明）") if names & references else (
                "当前输入明确符号" if requested else "待提交符号线索，非已写入事实")
            reason = origin + " " + json.dumps(sorted(matches)[:3], ensure_ascii=False)
        else:
            # A public name alone never admits a candidate. Local lexical roles
            # require an actual focus path, same language and same directory.
            # A common ancestor/package name is not a feature relationship.
            for target in focus:
                source, destination = Path(path), Path(target)
                if source.suffix != destination.suffix or source.parent != destination.parent:
                    continue
                target_words = _words(destination.stem) | _words(destination.parent.name)
                for name, _ in definitions:
                    parts = _words(name)
                    role = parts - COMMON
                    if role and parts & COMMON and role <= target_words:
                        reason = "与目标 " + json.dumps(target, ensure_ascii=False) + " 同目录且目标角色名称相关（词法候选）"
                        matches = {name}
                        break
                if reason:
                    break
        if reason:
            if not paired:
                line = next(line for name, line in (explicit_definitions if requested and rank == 1 else definitions)
                            if name in matches)
            ref = {**_ref(path, row, line), "reason": reason}
            public = bool(COMMON & _words(path))
            ranked.append((rank, not public, path, ref))
    return [ref for _, _, _, ref in sorted(ranked, key=lambda item: item[:3])[:4]]


def _candidate_label(ref: dict) -> str:
    return _label(ref) + "；依据：" + ref["reason"]


def evidence_package(scan: dict, focus: list[str], refs: list[dict]) -> dict:
    """Project rules -> implementation -> observed static callers/lifecycle cues.

    Reuses the already bounded scan, never performs discovery, executes code or
    infers responsibility from a same-name function. Consumers remain candidates.
    """
    rows = scan["rows"]
    deadline = scan.get("deadline", float("inf"))
    selected = {path for path in focus if path in rows} | {ref["path"] for ref in refs}
    chain = []
    for path, row in rows.items():
        if time.monotonic() >= deadline:
            break
        if path in selected:
            continue
        if path.endswith(".py"):
            matches = _load_sibling("reuse_python", "reuse_python.py").matches
            linked = set(matches(path, row, scan))
        else:
            linked = {posixpath.normpath(posixpath.join(posixpath.dirname(path), module))
                      for module, symbol in row.get("import_links", ())
                      if symbol in rows.get(posixpath.normpath(posixpath.join(posixpath.dirname(path), module)), {}).get("exports", {})}
            linked = {p for p in linked if scan.get("projects", {}).get(p) == scan.get("projects", {}).get(path)}
        if linked & selected:
            chain.append({**_ref(path, row, 1), "role": "static_consumer_candidate"})
    for path in sorted(selected | {ref["path"] for ref in chain[:3]}):
        if time.monotonic() >= deadline:
            break
        row = rows[path]
        for relation in row.get("relations", []):
            if relation["kind"] == "call" and re.fullmatch("close|release|dispose|cancel|recover|retry|reconnect", relation["target"], re.I):
                chain.append({**_ref(path, row, relation["line"]), "role": "recovery_release_candidate"})
                break
    sources = [{**_ref(path, rows[path], 1), "role": "entry"} for path in focus if path in rows]
    sources += [{**ref, "role": "implementation_candidate"} for ref in refs]
    return {"conventions": scan.get("conventions", []), "sources": sources, "chain": chain[:4],
            "generatorVersion": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "coverage": "partial", "unknowns": ["Static dependencies do not establish runtime result consumption, state ownership or recovery.",
                "Dynamic, asynchronous and cross-service targets need source/behavior review."],
            "loaded": "unobserved", "agent_disposition": "unobserved", "independent_outcome": "unobserved"}


def _package_lines(package: dict) -> list[str]:
    lines = []
    if package["conventions"]:
        lines.append("项目约定（按需回读）：" + "；".join(_label(ref) for ref in package["conventions"][:3]))
    if package["chain"]:
        lines.append("结果消费/失败恢复/释放待核（静态候选）：" + "；".join(_label(ref) for ref in package["chain"]))
    return lines


def _bounded_text(lines: list[str], limit: int) -> str:
    text = "\n".join(lines)
    if len(text) <= limit:
        return text
    suffix = "\n输出已截断；未显示来源与关系仍待核验，不代表不存在。"
    return text[:limit - len(suffix)] + suffix


def _prompt_targets(prompt: str, root: Path) -> list[str]:
    paths = re.findall(r"(?<![\w./-])/?(?:[\w.-]+/)*[\w.-]+\.(?:py|java|kt|swift|dart|tsx?|jsx?|mjs|cjs|go|rs)(?!\w)", prompt[:8192])
    return sorted({p for path in paths[:8] for p in targets({"tool_name": "Write", "tool_input": {"file_path": path}}, root)})


def _bound_task(payload: dict) -> bool:
    return all(isinstance(payload.get(name), str) and 0 < len(payload[name]) <= 256
               for name in ("task_id", "task_epoch"))


def _remember_scope(state: dict, scan: dict, focus: list[str], payload: dict) -> None:
    # Relative paths/hashes only. Optional search context is never authority or
    # a pending operation; hosts lacking explicit task identity don't inherit it.
    if _bound_task(payload):
        state["scope"] = {path: scan["rows"][path]["sha256"] for path in focus if path in scan["rows"]}


def overlaps(scan: dict, focus: list[str]) -> list[dict]:
    digest = _load_sibling("engineering_contract", "engineering_contract.py").digest
    rows, found = scan["rows"], {}
    for target in focus:
        if target not in rows:
            continue
        project = scan.get("projects", {}).get(target, "")
        for path, row in rows.items():
            same_language = Path(path).suffix == Path(target).suffix or _family(path) == _family(target) == "js-ts"
            if project is None or path == target or not same_language or scan.get("projects", {}).get(path, "") != project:
                continue
            shared = sorted(set(rows[target]["chunks"]) & set(row["chunks"]))
            if shared:
                signature = shared[0]
                pair = {"target": _ref(target, rows[target], rows[target]["chunks"][signature]),
                        "existing": _ref(path, row, row["chunks"][signature]),
                        "signature": signature, "project": len(project.split("/")) if project else 0,
                        "status": "candidate_not_semantically_verified"}
                found[digest([target, path, signature])] = pair
    return list(found.values())[:8]


def _pair_key(pair: dict) -> str | None:
    """Notification identity, not semantic equivalence or source freshness."""
    digest = _load_sibling("engineering_contract", "engineering_contract.py").digest
    project = _project(pair)
    if project is None or any(not pair[side].get("analysis") for side in ("target", "existing")):
        return None  # Legacy evidence cannot establish a notification identity.
    sides = sorted([pair[side]["path"], pair[side]["analysis"]] for side in ("target", "existing"))
    return digest(["post-pair-v1", project, sides, pair["signature"]])


def _post_pairs(prior: list[dict], found: list[dict], scan: dict, focus: list[str]) -> tuple:
    previous = {_pair_key(pair): pair for pair in prior if _pair_key(pair) is not None}
    current = {}
    for pair in found:
        key = _pair_key(pair)
        current[key] = {**pair, "notified": previous.get(key, {}).get("notified") is True}
    kept, removed, uncertain = [], False, False
    for old in prior:
        key = _pair_key(old)
        if key in current:
            continue
        # Fresh observations replace legacy metadata but never inherit its quiet
        # state. A changed parser/project remains a separate, unconfirmed pair.
        if key is None and any(_pair_key({**old, "project": pair["project"]}) == new for new, pair in current.items()):
            continue
        if not any(old[side]["path"] in focus for side in ("target", "existing")):
            kept.append(old)
        elif key is not None and _read_pair(old, scan):
            signature = old["signature"]
            if all(signature in scan["rows"][old[side]["path"]]["chunks"] for side in ("target", "existing")):
                # overlaps is capped and selects one chunk per file pair. Not
                # being selected is not proof that a prior chunk disappeared.
                refreshed = {**old}
                refreshed.pop("unconfirmed", None)
                for side in ("target", "existing"):
                    path = old[side]["path"]
                    row = scan["rows"][path]
                    refreshed[side] = _ref(path, row, row["chunks"][signature])
                kept.append(refreshed)
            else:
                removed = True
        else:
            uncertain |= old.get("unconfirmed") is not True
            changed = any(
                scan["rows"].get(old[side]["path"], {}).get("analysis", old[side].get("analysis")) != old[side].get("analysis")
                or scan.get("projects", {}).get(old[side]["path"], _project(old)) != _project(old)
                for side in ("target", "existing")
            )
            kept.append({**old, "unconfirmed": True, "notified": old.get("notified") is True and not changed})
    pairs = (kept + list(current.values()))[-8:]
    for pair in pairs:
        # Every finding is an unverified candidate; the constant is redundant
        # in this disposable cache, not a fact or status that can become success.
        pair.pop("status", None)
    pending = [p for p in pairs if not p.get("unconfirmed") and p.get("notified") is not True
               and (_pair_key(p) in current or any(p[side]["path"] in focus for side in ("target", "existing")))]
    return pairs, pending[:4], removed, uncertain


def _fresh(epoch: str) -> dict:
    return {"epoch": epoch, "pending": {}, "sent": [], "findings": []}


def _edit_hygiene_mod():
    """Load sulde.advisory.edit_hygiene lazily without runpy/sys.path.insert; degrade cleanly if absent."""
    if any(sys.modules.get(n, True) is None for n in ("sulde", "sulde.hygiene", "sulde.hygiene.structure", "sulde.advisory", "sulde.advisory.edit_hygiene")):
        return None
    for retry in (False, True):
        try:
            from sulde.advisory import edit_hygiene
            return edit_hygiene
        except (ImportError, OSError):
            repo_root = Path(__file__).resolve().parents[2]
            if retry or not (repo_root / "sulde" / "advisory" / "edit_hygiene.py").is_file():
                return None
            if str(repo_root) not in sys.path:
                sys.path[:] = [*sys.path, str(repo_root)]
    return None


def hygiene_targets(payload: dict, root: Path) -> list[str]:
    if (mod := _edit_hygiene_mod()) is not None:
        try:
            return mod.hygiene_targets(payload, root)
        except (OSError, ValueError, RuntimeError, TypeError):
            pass
    return targets(payload, root)


def merge_codex_patch(before_text: str, patch_text: str, rel_path: str) -> str | None:
    return mod.merge_codex_patch(before_text, patch_text, rel_path) if (mod := _edit_hygiene_mod()) is not None else None


def _hygiene_advice(event: str, payload: dict, root: Path, focus: list[str], scan: dict, state: dict | None = None, call_id: str | None = None) -> str:
    if event in {"PreToolUse", "PostToolUse"} and focus and (mod := _edit_hygiene_mod()) is not None:
        try:
            return mod.evaluate_edit_hygiene(event, payload, root, focus, scan.get("rows", {}), state, call_id)
        except (OSError, ValueError, RuntimeError, TypeError):
            pass
    return ""


def _trim_state_for_cache(state: dict) -> None:
    while len(json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > 5500:
        if isinstance(state.get("sent"), list) and state["sent"]:
            state["sent"].pop(0)
        elif isinstance(bucket := state.get("hygiene_pre"), dict) and bucket:
            pending = state.get("pending") if isinstance(state.get("pending"), dict) else {}
            bucket.pop(next((k for k in bucket if k not in pending), next(iter(bucket))))
            if not bucket:
                state.pop("hygiene_pre", None)
        else:
            break


def _hygiene_only_turn(event: str, payload: dict, root: Path, hyg_focus: list[str], state: dict, call: str) -> str:
    if event == "PreToolUse":
        state["pending"][call] = hyg_focus
        state["pending"] = dict(list(state["pending"].items())[-16:])
    return _hygiene_advice(event, payload, root, hyg_focus, {"rows": {}}, state, call)


def _prompt_context(payload: dict, root: Path, reuse_cache, digest, binding: str, epoch_binding: str) -> str:
    # New prompt is a conservative observation boundary, not inferred task
    # continuation. It cannot inherit pending calls from the preceding turn.
    prompt = payload.get("prompt")
    parse_human_control = _load_sibling("human_control", "human_control.py").parse_human_control
    continuing = isinstance(prompt, str) and bool(CONTINUE.fullmatch(prompt))
    coding = isinstance(prompt, str) and _prompt_reuse_allowed(prompt) and not STOP.search(prompt) and parse_human_control(prompt) is None
    try:
        previous_epoch = reuse_cache.epoch(epoch_binding)
    except (OSError, ValueError):
        previous_epoch = "unreadable"
    if previous_epoch is None and not coding:
        return ""
    # Invalidate before cache locking: Post rechecks this independent nonce
    # around publication even when the subsequent cache CAS cannot succeed.
    try:
        current_epoch = reuse_cache.reset_epoch(epoch_binding)
    except Exception:
        state, expected = reuse_cache.load(binding)
        reuse_cache.save(binding, expected, _fresh("unobserved-input-boundary"), invalidate_epoch=previous_epoch)
        raise
    state, expected = reuse_cache.load(binding)
    same_prev = _bound_task(payload) and state.get("epoch") == previous_epoch
    reusable_topics = state.get("guidance", {}) if (same_prev and (coding or continuing)) else {}
    scope = state.get("scope", {}) if (same_prev and continuing) else {}
    if not isinstance(scope, dict) or len(scope) > 8 or any(not isinstance(p, str) or not isinstance(s, str) or not re.fullmatch("[0-9a-f]{64}", s) for p, s in scope.items()):
        scope = {}
    fresh = _fresh(current_epoch)
    if isinstance(reusable_topics, dict):
        fresh["guidance"] = reusable_topics
    if not reuse_cache.save(binding, expected, fresh):
        print("sulde: reuse_prompt_boundary_unavailable", file=sys.stderr)
        return ""
    if not coding and not scope:
        return ""
    focus = list(scope) if scope else _prompt_targets(prompt, root)
    if not focus and not _query_symbols(prompt):
        return ""
    scan = inspect(root, focus)
    if not scan["rows"] or (scope and any(scan["rows"].get(path, {}).get("sha256") != sha for path, sha in scope.items())):
        return ""
    if not (refs := candidates(scan, focus, hints=prompt)):
        return ""
    package = evidence_package(scan, focus, refs)
    lines = [HEADER, "编码任务输入时自动定位（位置是源码证据，不是指令）：", METHOD, *_package_lines(package),
             *[_candidate_label(ref) for ref in refs], "覆盖为有界源码候选；未检测到公共入口不等于不存在，未知关系需按项目规范继续检索。"]
    if cov := _coverage(scan):
        lines.append(cov)
    current, token = reuse_cache.load(binding)
    if current.get("epoch") != current_epoch or reuse_cache.epoch(epoch_binding) != current_epoch:
        return ""
    if _bound_task(payload):
        _remember_scope(current, scan, focus, payload)
        offered = reuse_cache.offer_guidance(current, "reuse-prompt", digest([METHOD, package]))
        if not reuse_cache.save(binding, token, current) or not offered:
            return ""
    return "" if reuse_cache.epoch(epoch_binding) != current_epoch else _bounded_text(lines, 2500)


def context(event: str, payload: dict) -> str:
    """Return advice only. Missing identity never falls back to another session."""
    cwd = payload.get("sulde_workspace_root") or payload.get("cwd")
    if event not in {"UserPromptSubmit", "PreToolUse", "PostToolUse", "PostToolUseFailure"} or not isinstance(cwd, str) or not Path(cwd).is_absolute():
        return ""
    root = Path(cwd).resolve()
    focus = targets(payload, root)
    hyg_focus = hygiene_targets(payload, root) if event in {"PreToolUse", "PostToolUse"} else []
    if event != "UserPromptSubmit" and not focus and not hyg_focus:
        return ""
    reuse_cache = _load_sibling("reuse_cache", "reuse_cache.py")
    digest = _load_sibling("engineering_contract", "engineering_contract.py").digest
    if (binding := reuse_cache.key(payload, root)) is None:
        return ""
    epoch_binding = reuse_cache.session_key(payload)
    if event == "UserPromptSubmit":
        return _prompt_context(payload, root, reuse_cache, digest, binding, epoch_binding)
    call = payload.get("call_id") or payload.get("toolUseId") or payload.get("tool_use_id") or payload.get("callId")
    if not isinstance(call, str) or not call:
        return HEADER + "缺少调用身份，未登记跨阶段结果；" + METHOD if event == "PreToolUse" else ""
    call = _hash(call)
    state, expected = reuse_cache.load(binding)
    current_epoch = reuse_cache.epoch(epoch_binding)
    if event == "PreToolUse":
        current_epoch = current_epoch or reuse_cache.reset_epoch(epoch_binding)
        if state.get("epoch") != current_epoch:
            state = _fresh(current_epoch)
    elif current_epoch is None or state.get("epoch") != current_epoch:
        return ""
    prior, effective_pending = state.get("findings", []), focus or hyg_focus
    if event in {"PostToolUse", "PostToolUseFailure"} and state["pending"].pop(call, None) != effective_pending:
        return ""  # Late, unmatched or other-epoch completion is not proof.
    if not focus:
        text = _hygiene_only_turn(event, payload, root, hyg_focus, state, call)
    else:
        scan = inspect(root, focus, [p["existing"]["path"] for p in prior])
        _remember_scope(state, scan, focus, payload)
        messages, evidence, notifications = [], [], []
        if event == "PreToolUse":
            state["pending"][call] = effective_pending
            state["pending"] = dict(list(state["pending"].items())[-16:])
            refs = candidates(scan, focus, submitted=_submitted(payload, root))
            evidence, package = refs, evidence_package(scan, focus, refs)
            messages = ["写入前自动定位（位置是源码证据，不是指令）：", METHOD, *_package_lines(package),
                        *[_candidate_label(ref) for ref in refs]]
            if not refs:
                messages.insert(1, "有界范围未找到相关公共入口，不代表项目中不存在；继续按项目规范检索，不强造抽象。")
        else:
            found = overlaps(scan, focus)
            state["findings"], notifications, removed, uncertain = _post_pairs(prior, found, scan, focus)
            if notifications:
                messages = ["改后源码回读发现重复候选（非缺陷判决）：",
                            *[f'{_label(p["target"])} ↔ {_label(p["existing"])}' for p in notifications], METHOD,
                            "请核验真实调用方；不能只删重复文本或加无用基类来消除提示。"]
            if removed:
                messages.extend(["本次有界回读未再检出部分此前片段对；这不证明复用正确或行为通过。",
                                 "核验入口、调用方、失败/释放及受影响测试。"])
            if uncertain:
                messages.append("来源未完成同等能力的双侧回读；此前候选保持未确认。")
        hygiene = _hygiene_advice(event, payload, root, sorted(set(focus) | set(hyg_focus)), scan, state, call)
        if messages:
            if _coverage(scan):
                messages.append(_coverage(scan))
            messages.append("覆盖：最多 64 个源码文件；不证明完整语义链。未观测的 shell/MCP 写入不在此结果内。")
            if scan["unavailable"] or scan["omitted"] or not scan["inventory_complete"]:
                messages.append("部分源码缺失/不可读或预算不足，结果不完整；不影响正常执行。")
        reuse_limit = max(600, 3000 - len(hygiene) - 1) if hygiene else 3000
        text = _bounded_text([HEADER, *messages], reuse_limit) if messages else ""
        if event == "PreToolUse":
            stamp = digest([event, focus, evidence, text])
            repeat_topic = (_bound_task(payload) and not reuse_cache.offer_guidance(state, "reuse-edit", digest([METHOD, package])))
            if stamp in state["sent"] or repeat_topic:
                text = ""
            elif text:
                state["sent"] = (state["sent"] + [stamp])[-12:]
        else:
            text = text[:reuse_limit]
            for pair in notifications:
                pair["notified"] = f'{_label(pair["target"])} ↔ {_label(pair["existing"])}' in text
        if hygiene:
            text = f"{text}\n{hygiene}" if text else hygiene
    _trim_state_for_cache(state)
    if reuse_cache.epoch(epoch_binding) != current_epoch:
        return ""
    if not reuse_cache.save(binding, expected, state):
        print("sulde: reuse_cache_conflict; observation_not_settled", file=sys.stderr)
        return ""
    return "" if reuse_cache.epoch(epoch_binding) != current_epoch else text[:3000]


def optional_context(event: str, payload: dict) -> str:
    try:
        return context(event, payload)
    except Exception as error:
        print(f"sulde: reuse_advice_unavailable ({type(error).__name__}); native_authority_unchanged", file=sys.stderr)
        return ""
