"""Optional, bounded source syntax facts. Never resolves types or executes code.

Python remains on the stdlib AST path. Other adapters project pinned upstream
grammars into the same facts; an absent dependency is an explicit capability
fallback, not a reason to block an edit. No installation/network occurs here.
"""
from __future__ import annotations

from functools import lru_cache
import hashlib
import importlib
from importlib import metadata
import json
from pathlib import Path
import time
import warnings


LANGUAGES = {
    ".java": ("java", "0.23.5", "language"),
    ".kt": ("kotlin", "1.1.0", "language"),
    ".swift": ("swift", "0.7.3", "language"),
    ".dart": ("dart", "0.1.0", "language"),
    ".js": ("javascript", "0.25.0", "language"),
    ".jsx": ("javascript", "0.25.0", "language"),
    ".mjs": ("javascript", "0.25.0", "language"),
    ".cjs": ("javascript", "0.25.0", "language"),
    ".ts": ("typescript", "0.23.2", "language_typescript"),
    ".tsx": ("typescript", "0.23.2", "language_tsx"),
    ".go": ("go", "0.25.0", "language"),
    ".rs": ("rust", "0.24.2", "language"),
}
DECLARATIONS = {
    "java": {"class_declaration", "interface_declaration", "enum_declaration", "record_declaration", "method_declaration"},
    "kotlin": {"class_declaration", "object_declaration", "function_declaration", "type_alias"},
    "swift": {"class_declaration", "protocol_declaration", "function_declaration", "typealias_declaration"},
    "dart": {"class_definition", "mixin_declaration", "enum_declaration", "function_signature"},
    "javascript": {"class_declaration", "function_declaration", "generator_function_declaration", "method_definition"},
    "typescript": {"class_declaration", "interface_declaration", "type_alias_declaration", "function_declaration", "method_definition", "method_signature"},
    "go": {"type_spec", "function_declaration", "method_declaration"},
    "rust": {"struct_item", "enum_item", "trait_item", "type_item", "function_item"},
}
NAMES = {"identifier", "type_identifier", "simple_identifier", "property_identifier", "field_identifier"}
CALLS = {"call_expression", "method_invocation", "new_expression", "object_creation_expression", "constructor_invocation"}
HERITAGE = {"superclass", "super_interfaces", "interfaces", "inheritance_specifier", "delegation_specifiers", "class_heritage"}
MEMBERS = {"field_declaration", "property_declaration", "public_field_definition", "field_definition", "declaration"}
FUNCTIONS = {"function_declaration", "generator_function_declaration", "method_declaration", "method_definition", "function_item", "function_signature"}


@lru_cache(maxsize=len(LANGUAGES))
def _grammar(suffix: str):
    name, version, entry = LANGUAGES[suffix]
    for package, expected in (("tree-sitter", "0.25.2"), ("tree-sitter-" + name, version)):
        if metadata.version(package) != expected:
            raise ImportError("parser_version_mismatch")
    from tree_sitter import Language, Parser
    module = importlib.import_module("tree_sitter_" + name)
    return Parser, Language(getattr(module, entry)())


def _literal(node) -> bool:
    return node.is_named and ("string" in node.type or node.type in {"character_literal", "char_literal"})


def _walk(node, deadline: float, limit: int = 20000, *, opaque_literals: bool = False):
    stack, count = [node], 0
    while stack:
        item = stack.pop()
        count += 1
        if count > limit or time.monotonic() >= deadline:
            raise TimeoutError("reuse_syntax_budget")
        if "comment" in item.type:
            continue
        yield item
        if not (opaque_literals and _literal(item)):
            stack.extend(reversed(item.children))


def _names(node, raw: bytes, deadline: float) -> list[str]:
    return [raw[n.start_byte:n.end_byte].decode("utf-8") for n in _walk(node, deadline) if n.type in NAMES]


def _callee(node):
    """Only a syntactic callee, never arbitrary names from call arguments."""
    for field in ("function", "constructor", "name", "type"):
        part = node.child_by_field_name(field)
        if part is not None:
            return part
    return node.named_children[0] if node.named_children else None


def _call_name(node, raw: bytes) -> str | None:
    if node is None:
        return None
    if node.type in NAMES:
        return raw[node.start_byte:node.end_byte].decode("utf-8")
    fields = {"member_expression": "property", "selector_expression": "field", "field_expression": "field",
              "scoped_identifier": "name", "qualified_type": "name"}
    if node.type in fields:
        return _call_name(node.child_by_field_name(fields[node.type]), raw)
    if node.type in {"navigation_expression", "navigation_suffix", "unconditional_assignable_selector"}:
        return _call_name(node.named_children[-1], raw) if node.named_children else None
    if node.type in {"user_type", "generic_type"}:
        return _call_name(node.named_children[0], raw) if node.named_children else None
    # Computed keys, chained call results, macros and dynamic dispatch need
    # semantic analysis. Do not label an index/argument as the called method.
    return None


def _function(node):
    name = node.child_by_field_name("name")
    if node.type == "variable_declarator":
        value = node.child_by_field_name("value")
        if value is None or value.type not in {"arrow_function", "function_expression", "generator_function"}:
            return None, []
    elif node.type not in FUNCTIONS:
        return None, []
    # Dart separates the signature (optionally wrapped in method_signature)
    # from its sibling body. An abstract signature isn't an implementation.
    if node.type == "function_signature":
        wrapper = node.parent if node.parent.type == "method_signature" else node
        body = wrapper.next_named_sibling
        return (name, [node, body]) if body is not None and body.type == "function_body" else (name, [])
    body = node.child_by_field_name("body")
    if body is None:
        body = next((child for child in node.named_children if child.type == "function_body"), None)
    if node.type == "variable_declarator":
        body = node.child_by_field_name("value").child_by_field_name("body")
    return name, [node] if body is not None else []


def _js_search(root, raw: bytes, deadline: float, suffix: str, imports: list[str]) -> dict:
    """Bounded lexical binding, not type/receiver or module-loader resolution.

    Keep complete definitions/fingerprints separate: a nested implementation can
    be a duplication candidate without being callable from a different file.
    """
    nodes = list(_walk(root, deadline))
    functions = {"function_declaration", "generator_function_declaration", "function_expression",
                 "generator_function", "arrow_function", "method_definition"}
    scope_types = functions | {"program", "statement_block", "class", "class_body", "catch_clause",
                               "for_statement", "for_in_statement", "switch_body"}
    bindings, top, positions = {}, {}, {}
    text = lambda node: raw[node.start_byte:node.end_byte].decode("utf-8")

    def scope(node, *, function=False):
        while node is not None:
            if time.monotonic() >= deadline:
                raise TimeoutError("reuse_syntax_budget")
            if node.type in (functions | {"program"} if function else scope_types):
                return node
            node = node.parent
        return root

    def patterns(node):
        stack = [node] if node is not None else []
        while stack:
            if time.monotonic() >= deadline:
                raise TimeoutError("reuse_syntax_budget")
            part = stack.pop()
            if part.type in {"identifier", "shorthand_property_identifier_pattern"}:
                yield text(part)
            elif part.type in {"pair_pattern", "assignment_pattern", "object_assignment_pattern"}:
                child = part.child_by_field_name("value" if part.type == "pair_pattern" else "left")
                if child is not None:
                    stack.append(child)
            elif part.type in {"required_parameter", "optional_parameter"}:
                child = part.child_by_field_name("pattern") or part.child_by_field_name("name")
                if child is not None:
                    stack.append(child)
            elif part.type in {"formal_parameters", "object_pattern", "array_pattern", "rest_pattern"}:
                stack.extend(part.named_children)

    def bind(owner, name, imported=None):
        table = bindings.setdefault(owner.id, {})
        # Duplicate bindings are ambiguous, never evidence for one import owner.
        table[name] = imported if name not in table else None

    for node in nodes:
        name = node.child_by_field_name("name")
        function_name, _ = _function(node)
        declaration = node.type in DECLARATIONS["typescript"] | {"generator_function_declaration"}
        if declaration and name is not None and name.type in NAMES and node.type not in {"method_definition", "method_signature"}:
            owner = scope(node.parent)
            bind(owner, text(name))
            if owner == root:
                top[text(name)] = name.start_point.row + 1
                positions[text(name)] = name.start_byte
        if node.type == "variable_declarator":
            owner = scope(node.parent, function=node.parent.type == "variable_declaration")
            for local in patterns(name):
                bind(owner, local)
            if owner == root and function_name is not None and name.type in NAMES:
                top[text(name)] = name.start_point.row + 1
                positions[text(name)] = name.start_byte
        if node.type in functions:
            parameters = node.child_by_field_name("parameters") or node.child_by_field_name("parameter")
            for local in patterns(parameters):
                bind(node, local)
            if node.type in {"function_expression", "generator_function"} and name is not None:
                bind(node, text(name))
        if node.type == "catch_clause":
            for local in patterns(node.child_by_field_name("parameter")):
                bind(node, local)
        if node.type == "class" and name is not None:
            bind(node, text(name))  # A named class expression owns its internal name.
        if node.type == "for_in_statement":
            kind = next((n.type for n in node.children if n.type in {"const", "let", "var"}), None)
            if kind is not None:  # An assignment-form loop introduces no declaration.
                owner = scope(node.parent, function=True) if kind == "var" else node
                for local in patterns(node.child_by_field_name("left")):
                    bind(owner, local)
        if node.type == "import_statement":
            source = node.child_by_field_name("source")
            if source is None:
                continue
            module = text(source)[1:-1]
            for part in _walk(node, deadline):
                if part.type == "import_specifier":
                    imported = part.child_by_field_name("name")
                    local = part.child_by_field_name("alias") or imported
                    if imported is not None and local is not None:
                        bind(root, text(local), (module, text(imported)))
                elif part.type == "namespace_import" and part.named_children:
                    bind(root, text(part.named_children[0]), (module, "*"))
                elif part.type == "identifier" and part.parent.type == "import_clause":
                    bind(root, text(part), (module, "default"))

    def lookup(name, node):
        while node is not None:
            if time.monotonic() >= deadline:
                raise TimeoutError("reuse_syntax_budget")
            table = bindings.get(node.id, {})
            if name in table:
                return True, table[name]
            node = node.parent
        return False, None

    references, links = set(), set()
    def reference(part):
        if part is None:
            return
        if part.type in NAMES:
            found, imported = lookup(text(part), part)
            if not found:
                references.add(text(part))
            elif imported is not None and imported[0] in imports and imported[1] != "*":
                links.add(imported)
        elif part.type == "member_expression":
            receiver, member = part.child_by_field_name("object"), part.child_by_field_name("property")
            if receiver is not None and receiver.type == "identifier" and member is not None and member.type in NAMES:
                _, imported = lookup(text(receiver), receiver)
                if imported is not None and imported[0] in imports and imported[1] == "*":
                    links.add((imported[0], text(member)))
            # An arbitrary receiver's method is not a free function of that name.

    for node in nodes:
        if node.type in CALLS:
            reference(_callee(node))
        elif node.type == "type_identifier" and node.parent.child_by_field_name("name") != node:
            reference(node)
        elif node.type == "extends_clause":
            reference(node.child_by_field_name("value"))
        elif node.type == "class_heritage":
            for part in node.named_children:
                if part.type == "identifier":
                    reference(part)
        elif node.type in {"jsx_opening_element", "jsx_self_closing_element"}:
            part = node.child_by_field_name("name")
            if part is not None and (part.type == "member_expression" or text(part)[:1].isupper()):
                reference(part)

    exports = {}
    module = suffix == ".mjs" or any(n.type in {"import_statement", "export_statement"} for n in root.named_children)
    for node in root.named_children:
        if node.type != "export_statement" or node.child_by_field_name("source") is not None:
            continue  # Re-export chains are outside the one-hop proof.
        declaration = node.child_by_field_name("declaration")
        if any(child.type == "default" for child in node.children):
            value = declaration or node.child_by_field_name("value")
            if value is not None:
                if value.type in functions | {"class_declaration", "class"}:
                    exports["default"] = value.start_point.row + 1
                elif value.type == "identifier" and text(value) in top:
                    exports["default"] = top[text(value)]
        elif declaration is not None:
            exports.update((name, line) for name, line in top.items()
                           if declaration.start_byte <= positions[name] < declaration.end_byte)
        else:
            for part in _walk(node, deadline):
                if part.type == "export_specifier":
                    local = part.child_by_field_name("name")
                    public = part.child_by_field_name("alias") or local
                    if local is not None and public is not None and text(local) in top:
                        exports[text(public)] = top[text(local)]
    visible = exports if module else top
    return {"search_definitions": [(name, line) for name, line in visible.items() if name != "default"][:40],
            "search_references": references, "import_links": sorted(links)[:128], "exports": exports}


def analyze(path: str, raw: bytes, *, deadline: float | None = None) -> dict:
    """Dependency failure returns lexical capability; invalid input raises.

    Fresh parsers avoid resuming a previous timed-out parse on another file.
    Explicit syntax failure leaves the source unavailable to Post reconciliation.
    """
    suffix = Path(path).suffix
    if suffix not in LANGUAGES:
        return {"analysis": "lexical:unsupported_language"}
    language, version, _ = LANGUAGES[suffix]
    try:
        Parser, grammar = _grammar(suffix)
    except (ImportError, OSError, ValueError, AttributeError) as error:
        reason = "version_mismatch" if str(error) == "parser_version_mismatch" else "parser_unavailable"
        return {"analysis": "lexical:" + reason}
    limit = min(deadline if deadline is not None else float("inf"), time.monotonic() + .03)
    if time.monotonic() >= limit:
        raise TimeoutError("reuse_syntax_budget")
    # 0.25 supports this bounded parser API; pinning avoids changing semantics
    # silently when the optional dependency is upgraded outside a release.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        parser = Parser(grammar, timeout_micros=max(1, int((limit - time.monotonic()) * 1_000_000)))
    tree = parser.parse(raw)
    if tree is None or tree.root_node.has_error:
        raise SyntaxError("reuse_incomplete_syntax")
    definitions, references, relations, chunks, imports = [], set(), [], {}, []
    analysis = f"syntax:{language}:{version}:v1"
    for node in _walk(tree.root_node, limit):
        if language in {"javascript", "typescript"} and len(imports) < 8:
            source = node.child_by_field_name("source") if node.type in {"import_statement", "export_statement"} else None
            if node.type == "call_expression":
                function = node.child_by_field_name("function")
                arguments = node.child_by_field_name("arguments")
                if (function is not None and function.type == "identifier" and
                        raw[function.start_byte:function.end_byte] == b"require" and
                        arguments is not None and len(arguments.named_children) == 1):
                    source = arguments.named_children[0]
            if source is not None and source.type == "string":
                literal = raw[source.start_byte:source.end_byte].decode("utf-8")
                value = literal[1:-1]
                if (literal[0] in "\"'" and literal[-1] == literal[0] and
                        value.startswith(("./", "../")) and len(value) <= 512 and
                        not any(c in value for c in ("\\", "\n", "\r", "\0")) and value not in imports):
                    imports.append(value)  # A local search hint, never module execution/resolution.
        name = node.child_by_field_name("name")
        function_name, implementation = _function(node)
        if node.type in DECLARATIONS[language] or (node.type == "variable_declarator" and function_name is not None):
            if name is not None and name.type in NAMES:
                definitions.append((raw[name.start_byte:name.end_byte].decode("utf-8"), name.start_point.row + 1))
        if implementation and function_name is not None:
            tokens = [(n.type, "_operation" if n == function_name else raw[n.start_byte:n.end_byte].decode("utf-8"))
                      for part in implementation for n in _walk(part, limit, opaque_literals=True) if not n.children or _literal(n)]
            if len(tokens) >= 40 and sum(part.end_byte - part.start_byte for part in implementation) >= 160:
                signature = hashlib.sha256(json.dumps([analysis, tokens], ensure_ascii=False).encode()).hexdigest()
                chunks[signature] = node.start_point.row + 1
        # Type positions are source references, not proof of resolved ownership.
        declaration_name = node.parent is not None and node.parent.type in DECLARATIONS[language] and node.parent.child_by_field_name("name") == node
        if node.type in {"type_identifier", "user_type"} and not declaration_name:
            references.update(_names(node, raw, limit))
        if node.type in CALLS:
            target = _call_name(_callee(node), raw)
            if target:
                references.add(target)
                relations.append({"kind": "call", "target": target, "line": node.start_point.row + 1})
        if language == "dart" and node.type == "argument_part" and node.parent.type == "selector":
            part = node.parent.prev_named_sibling
            target = _call_name(part.named_children[0] if part is not None and part.type == "selector" else part, raw)
            if target:
                references.add(target)
                relations.append({"kind": "call", "target": target, "line": node.start_point.row + 1})
        if node.type in HERITAGE:
            # Ignore constructor arguments: only explicit type positions, or a
            # JS/TS extends expression that is itself a simple identifier.
            parts = [n for n in _walk(node, limit) if n.type in {"type_identifier", "user_type"}]
            if language in {"javascript", "typescript"}:
                parts += [n for n in node.named_children if n.type == "identifier"]
                parts += [n.child_by_field_name("value") for n in node.named_children if n.type == "extends_clause"]
            for part in parts:
                if part is not None and part.type in NAMES | {"user_type"}:
                    for target in _names(part, raw, limit):
                        references.add(target)
                        relations.append({"kind": "heritage", "target": target, "line": part.start_point.row + 1})
        if node.type == "impl_item" and node.child_by_field_name("trait") is not None:
            for target in _names(node.child_by_field_name("trait"), raw, limit):
                references.add(target)
                relations.append({"kind": "implements", "target": target, "line": node.start_point.row + 1})
        if node.type in MEMBERS and node.parent.type in {"class_body", "field_declaration_list"}:
            parts = [node.child_by_field_name("type")]
            value = node.child_by_field_name("value")
            if value is not None and value.type == "new_expression":
                target = _call_name(value.child_by_field_name("constructor"), raw)
                if target:
                    references.add(target)
                    relations.append({"kind": "member_type", "target": target, "line": value.start_point.row + 1})
            # Kotlin/Swift/Dart store member types inside declaration wrappers.
            # Never descend into initializers, accessor bodies or local types.
            if language == "kotlin":
                parts = [part for child in node.named_children if child.type == "variable_declaration"
                         for part in child.named_children if part.type in {"user_type", "nullable_type", "function_type"}]
            elif language == "swift":
                parts = [child for child in node.named_children if child.type == "type_annotation"]
            elif language == "dart":
                parts = [child for child in node.named_children if child.type in {"type_identifier", "type_arguments", "function_type"}]
            kind = "embeds" if language == "go" and node.child_by_field_name("name") is None else "member_type"
            for part in parts:
                if part is not None:
                    for target in _names(part, raw, limit):
                        references.add(target)
                        relations.append({"kind": kind, "target": target, "line": part.start_point.row + 1})
        if node.type in {"jsx_opening_element", "jsx_self_closing_element"}:
            part = node.child_by_field_name("name")
            if part is not None and (part.type == "member_expression" or
                                     raw[part.start_byte:part.end_byte].decode("utf-8")[:1].isupper()):
                references.update(_names(part, raw, limit))
    unique = {(r["kind"], r["target"], r["line"]): r for r in relations}
    search = _js_search(tree.root_node, raw, limit, suffix, imports) if language in {"javascript", "typescript"} else {}
    return {"definitions": definitions[:40], "references": references, "relations": list(unique.values())[:128],
            "chunks": dict(list(chunks.items())[:128]), "analysis": analysis, "imports": imports, **search}
