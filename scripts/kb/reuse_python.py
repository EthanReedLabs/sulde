"""Bounded Python search ownership, not import execution or type inference."""
from __future__ import annotations

import ast
import posixpath
import time

DEFS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


def search(tree: ast.Module, *, deadline: float | None = None) -> dict:
    deadline = min(deadline or float("inf"), time.monotonic() + .03)
    remaining = 20000
    references, links, bound = set(), set(), set()

    def tick():
        nonlocal remaining
        remaining -= 1
        if remaining < 0 or time.monotonic() > deadline:
            raise ValueError("Python ownership scan budget exhausted")

    def bindings(nodes, arguments=None):
        found = {}

        def add(name, value=None):
            bound.add(name)
            # Repeated imports of the same package are not a rebinding.
            same_import = isinstance(value, tuple) and found.get(name) == value
            found[name] = None if name in found and not same_import else value

        def collect(node, direct=False):
            tick()
            if isinstance(node, DEFS):
                add(node.name, node)
                return
            if isinstance(node, ast.Lambda):
                return
            if isinstance(node, COMPREHENSIONS):
                # Assignment expressions bind in the enclosing scope, unlike
                # iteration targets. Do not cross a lambda's own scope.
                pending = [node]
                while pending:
                    child = pending.pop()
                    tick()
                    if isinstance(child, ast.Lambda):
                        continue
                    if isinstance(child, ast.NamedExpr):
                        collect(child.target)
                    pending.extend(ast.iter_child_nodes(child))
                return
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    if isinstance(node, ast.Import):
                        name = alias.asname or alias.name.split(".")[0]
                        value = (alias.name if alias.asname else name, 0, "")
                    else:
                        name = alias.asname or alias.name
                        value = (node.module or "", node.level, alias.name)
                    add(name, value if direct and name != "*" else None)
                return
            if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
                add(node.id)
            elif isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del)):
                receiver = node.value
                while isinstance(receiver, ast.Attribute):
                    receiver = receiver.value
                if isinstance(receiver, ast.Name):
                    add(receiver.id)  # Known mutation invalidates borrowed ownership.
            elif isinstance(node, ast.ExceptHandler) and node.name:
                add(node.name)
            elif isinstance(node, (ast.Global, ast.Nonlocal)):
                for name in node.names:
                    add(name)  # Dynamic outer mutation is outside this search proof.
            elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
                add(node.name)
            elif isinstance(node, ast.MatchMapping) and node.rest:
                add(node.rest)
            for child in ast.iter_child_nodes(node):
                collect(child)

        if arguments:
            for arg in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs,
                        *([arguments.vararg] if arguments.vararg else []),
                        *([arguments.kwarg] if arguments.kwarg else [])):
                add(arg.arg)
        for node in nodes:
            collect(node, True)
        return found

    module = bindings(tree.body)
    exports = {}
    for node in tree.body:
        if isinstance(node, DEFS) and module.get(node.name) is node and "*" not in module:
            exports[node.name] = node.lineno
            if isinstance(node, ast.ClassDef):
                members = bindings(node.body)
                for member in node.body:
                    if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)) and members.get(member.name) is member:
                        exports[node.name + "." + member.name] = member.lineno

    def resolve(expression, scopes):
        parts = []
        while isinstance(expression, ast.Attribute):
            parts.insert(0, expression.attr)
            expression = expression.value
        if not isinstance(expression, ast.Name):
            return
        name = expression.id
        for scope in reversed(scopes):
            if "*" in scope:
                return  # A wildcard can also overwrite an explicit module alias.
            if name in scope:
                link = scope[name]
                if isinstance(link, tuple):
                    module_name, level, symbol = link
                    qualified = ".".join(([symbol] if symbol else []) + parts)
                    if qualified:
                        links.add((module_name, level, qualified))
                return
        if not parts:
            references.add(name)  # Free-name discovery, never an object-method proof.

    def visit(node, scopes, closure):
        tick()
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            # A direct import is itself a dependency hint, even if not called.
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name != "*":
                        links.add((node.module or "", node.level, alias.name))
            return
        if isinstance(node, ast.ClassDef):
            for expr in (*node.bases, *node.decorator_list):
                resolve(expr, scopes)
                visit(expr, scopes, closure)
            local = bindings(node.body)
            for child in node.body:
                visit(child, closure + [local], closure)
            return
        if isinstance(node, FUNCTIONS):
            args = node.args
            for expr in (*getattr(node, "decorator_list", []), *args.defaults,
                         *(x for x in args.kw_defaults if x is not None)):
                visit(expr, scopes, closure)
            body = [node.body] if isinstance(node, ast.Lambda) else node.body
            local = bindings(body, args)
            nested = closure + [local]  # Class dictionaries do not enclose method bodies.
            for child in body:
                visit(child, nested, nested)
            return
        if isinstance(node, COMPREHENSIONS):
            # Targets are local to the comprehension, never free API names.
            local = bindings([g.target for g in node.generators])
            nested = closure + [local]
            for i, gen in enumerate(node.generators):
                visit(gen.iter, scopes if i == 0 else nested, closure if i == 0 else nested)
                for condition in gen.ifs:
                    visit(condition, nested, nested)
            for value in ([node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]):
                visit(value, nested, nested)
            return
        if isinstance(node, ast.Call):
            resolve(node.func, scopes)
        elif isinstance(node, ast.AnnAssign):
            resolve(node.annotation, scopes)
        for child in ast.iter_child_nodes(node):
            visit(child, scopes, closure)

    for node in tree.body:
        visit(node, [module], [module])
    return {"search_definitions": [(name, line) for name, line in exports.items() if "." not in name][:40],
            "search_references": references, "python_links": sorted(links)[:128],
            "bound_names": bound, "module_names": set(module), "exports": exports}


def matches(path: str, facts: dict, scan: dict) -> dict[str, set[str]]:
    """Pair only already observed same-project modules, never probe or import."""
    project = scan.get("projects", {}).get(path, "")
    if project is None:
        return {}
    prefix = project + "/" if project else ""
    rows = {p[len(prefix):]: row for p, row in scan["rows"].items()
            if p.endswith(".py") and scan.get("projects", {}).get(p, "") == project}
    known = set(rows) | {p[len(prefix):] for p in scan.get("unavailable", ()) if p.startswith(prefix)}
    found = {}
    for module, level, symbol in facts.get("python_links", ()):
        if level:
            parent = posixpath.dirname(path[len(prefix):]).split("/")
            if level > len(parent):
                continue
            base = parent[:len(parent) - level + 1] + (module.split(".") if module else [])
            roots = ["/".join(base)]
        else:
            roots = [module.replace(".", "/"), "src/" + module.replace(".", "/")]
            if "." not in module:
                roots.append(posixpath.join(posixpath.dirname(path[len(prefix):]), module))
        # An imported symbol can itself be a module (from package import module).
        parts = symbol.split(".")
        choices = []
        for split in range(len(parts)):
            for root in dict.fromkeys(roots):
                target = "/".join([root, *parts[:split]]).strip("/")
                names = [target + ".py", target + "/__init__.py"]
                for name in names:
                    if name in known:
                        package = rows.get(name, {})
                        if name.endswith("/__init__.py") and "module_names" in package and names[0] not in known:
                            declared = package["module_names"]
                            if not {parts[split], "*", "__getattr__"} & declared:
                                continue  # Empty package is not a competing attribute.
                        choices.append((name, ".".join(parts[split:])))
        # Multiple possible layouts/packages remain unresolved; no sys.path guess.
        if len(choices) != 1:
            continue
        target, name = choices[0]
        if name in rows.get(target, {}).get("exports", {}):
            found.setdefault(prefix + target, set()).add(name)
    return found
