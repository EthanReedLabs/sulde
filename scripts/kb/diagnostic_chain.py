"""Source-bound questions for an affected behavior, not a defect detector.

No project execution, automatic tests, persistent state or authority. Syntax and
name matches help an Agent choose what to read; neither proves runtime ownership.
"""
from __future__ import annotations

import ast
import importlib.util
from pathlib import Path
import re
import subprocess
import sys

from engineering_contract import digest, relative_path, validate_review_checks
from requirement_evidence import _load_sibling, identity, read_bytes, source_sha256, workspace_key
import task_context as context

try:
    from sulde.advisory.problem_triage import (
        PRE_PLAN_QUESTIONS,
        TOPOLOGY_CHECKS,
        TOPOLOGY_PATTERNS,
        TOPOLOGY_SCHEMA,
    )
except ModuleNotFoundError:
    _boot_spec = importlib.util.spec_from_file_location(
        "_sulde_diag_boot_paths", Path(__file__).resolve().with_name("sulde_paths.py")
    )
    if _boot_spec is None or _boot_spec.loader is None:
        raise
    _boot_mod = importlib.util.module_from_spec(_boot_spec)
    sys.modules[_boot_spec.name] = _boot_mod
    _boot_spec.loader.exec_module(_boot_mod)
    from sulde.advisory.problem_triage import (
        PRE_PLAN_QUESTIONS,
        TOPOLOGY_CHECKS,
        TOPOLOGY_PATTERNS,
        TOPOLOGY_SCHEMA,
    )

SCHEMA = "sulde-diagnostic-chain-v1"
REVIEW_SCHEMA = "sulde-review-checks-v1"
# Two existing bounded Git probes per pass, and at most two membership passes.
DISCOVERY_BYTES = 4 * (262144 + 65536)
CODE = (context.TEXT - {".md", ".txt"}) | {".cpp", ".hpp", ".cs", ".php", ".rb", ".ex", ".exs", ".scala", ".vue", ".cfg", ".ini", ".properties", ".xml"}
PATTERNS = {
    "timeout": r"timeout|deadline",
    "pagination": r"page_size|pagesize|page_token|pagetoken|next_page|nextpage|cursor|offset|limit|has_more|hasmore",
    "session": r"unauthorized|unauthenticated|expired|expiry|expire|refresh_token|refreshtoken|logout|401",
    "recovery": r"refresh|relogin|login|recover|reconnect|retry",
    "release": r"cancel|dispose|close|release|finally|defer",
    "effect": r"save|persist|insert|update|delete|post|refund|deploy|commit",
    "async": r"await|async|callback|then",
}
MATCH = {name: re.compile(r"(?:" + pattern + r")", re.I) for name, pattern in PATTERNS.items()}
# Additional location cues belong only to the optional review projection. Keep
# the existing questions' selection and meaning unchanged. Names and lexical
# matches do not establish the configuration, state or owner used at runtime.
REVIEW_PATTERNS = {
    "configuration": r"config|setting|environ|(?:^|_)env(?:_|$)|getenv|override|feature_?flag",
    "state": r"state|status|ready|valid|lifecycle|generation|initiali[sz]|mounted|disposed|active",
    "consumption": r"result|response|outcome|consum|callback",
    "attribution": r"version|revision|provenance|schema|artifact|manifest|checksum|sha256|(?:^|_)source(?:_|$)",
    "ownership": r"owner|acquir|release|mutex|semaphore|lock|lease|borrow|retain|refcount|destroy|dispos|resource",
}
REVIEW_MATCH = {name: re.compile(r"(?:" + pattern + r")", re.I) for name, pattern in REVIEW_PATTERNS.items()}
TOPOLOGY_MATCH = {name: re.compile(r"(?:" + pattern + r")", re.I) for name, pattern in TOPOLOGY_PATTERNS.items()}
_DEPLOY_MANIFEST_RE = re.compile(
    r"(?:^|/)(?:docker-compose[^/]*\.ya?ml|compose\.ya?ml|dockerfile(?:\.[^/]+)?|"
    r"k8s[^/]*\.ya?ml|deployment[^/]*\.ya?ml)$",
    re.I,
)
REVIEW_KINDS = {
    "effective_input": ({"timeout", "configuration"},
        "核对这些入口的配置、环境和默认值最终由哪个执行点消费；校验目标与实际使用值是否一致？",
        ["consumer_result", "normal", "counterexample"]),
    "state_precondition": ({"session", "async", "state"},
        "核对操作前置状态以及异步/回调后的有效性；状态改变、取消或晚返回由谁处理？",
        ["consumer_result", "normal", "counterexample", "recovery"]),
    "result_consumption": ({"pagination", "effect", "consumption"},
        "核对返回/回调由哪个调用方消费并形成可见结果；部分成功、失败和未知结果如何区分？",
        ["consumer_result", "normal", "counterexample"]),
    "recovery_release": ({"session", "recovery", "release"},
        "核对正常、失败和取消后的恢复及释放路径；未知效果先回读，恢复不能自动重放业务写入。",
        ["consumer_result", "normal", "counterexample", "recovery"]),
    "source_attribution": ({"attribution"},
        "条目与结论是否属于同一版本、分节和适用前提？名称/词法位置只供回读，不证明归属。",
        ["source_context", "consumer_result", "counterexample"]),
    "ownership": ({"ownership"},
        "核对资源取得、持有、复用与销毁的所有者；检查与使用之间的交错是否仍满足同一协议？",
        ["consumer_result", "normal", "counterexample", "recovery"]),
}
QUESTIONS = {
    "timeout": ("configuration_propagation", "核对各入口的参数、默认值和适配层是否把超时传到实际请求；超时后取消与晚返回由谁处理？"),
    "pagination": ("data_boundary", "沿查询到结果消费核对分页终止、数量边界、排序/重复和中途失败；部分结果会否被当成完整结果？"),
    "session": ("recovery_owner", "凭证失效后谁负责刷新或重新登录，失败如何退出，原操作如何恢复且不串账号？"),
    "recovery": ("retry_outcome", "恢复/重试消费的是哪一种失败？先核对未知效果；写操作需结果回读或幂等依据，不自动重放。"),
    "release": ("cleanup_owner", "正常、失败、取消和晚返回分别由谁释放资源或清理状态？跨回调检查仍有效吗？"),
    "effect": ("result_consumer", "入口是否区分已接受、已执行、已持久化？失败和不确定结果由哪个调用方消费？"),
    "async": ("state_boundary", "异步/回调前后的状态、账号和生命周期是否仍属于同一操作？检查取消、晚返回及清理。"),
}


def _empty_topology_checks() -> dict:
    return {"schema": TOPOLOGY_SCHEMA, "coverage": "single_repo_bounded", "omitted": 0, "items": []}


def _is_silent_except_handler(handler: ast.ExceptHandler) -> bool:
    """Return True for bare or broad Exception handlers that silently swallow errors."""
    if handler.type is not None:
        if isinstance(handler.type, ast.Name):
            if handler.type.id not in {"Exception", "BaseException"}:
                return False
        elif isinstance(handler.type, ast.Tuple):
            names = {elt.id for elt in handler.type.elts if isinstance(elt, ast.Name)}
            if not (names & {"Exception", "BaseException"}):
                return False
        else:
            return False
    if not handler.body or len(handler.body) > 2:
        return False
    for stmt in handler.body:
        if isinstance(stmt, (ast.Pass, ast.Continue)):
            continue
        if isinstance(stmt, ast.Return) and (
            stmt.value is None or (isinstance(stmt.value, ast.Constant) and stmt.value.value is None)
        ):
            continue
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and stmt.value.value is Ellipsis:
            continue
        return False
    return True


def _facts(path: str, raw: bytes, budget) -> dict:
    """Only names/locations, never literal values or source snippets in the view."""
    text = raw.decode("utf-8")
    definitions, calls, tokens = [], [], []
    topology_cues: set[str] = set()
    adapter = "lexical:unsupported_language"
    if path.endswith(".py"):
        tree = ast.parse(text, filename=path)
        adapter = "python-ast"
        for count, node in enumerate(ast.walk(tree)):
            if count >= 20000 or not budget.publishable():
                raise ValueError("syntax budget exhausted")
            line = getattr(node, "lineno", 1)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                definitions.append({"name": node.name, "line": line})
            if isinstance(node, ast.Call):
                name = node.func.id if isinstance(node.func, ast.Name) else node.func.attr if isinstance(node.func, ast.Attribute) else None
                if name:
                    calls.append({"name": name, "line": line})
            if isinstance(node, (ast.Name, ast.arg, ast.Attribute, ast.keyword)):
                name = getattr(node, "id", None) or getattr(node, "arg", None) or getattr(node, "attr", None)
                if name:
                    tokens.append((name, line))
            elif isinstance(node, (ast.Await, ast.AsyncFunctionDef)):
                tokens.append(("await", line))
            elif isinstance(node, ast.Try) and node.finalbody:
                tokens.append(("finally", node.finalbody[0].lineno))
            elif isinstance(node, ast.ExceptHandler) and _is_silent_except_handler(node):
                topology_cues.add("observability_swallow")
            elif isinstance(node, ast.Constant) and type(node.value) is int and node.value == 401:
                tokens.append(("401", line))  # A review cue, not proof this integer is an HTTP status.
    else:
        syntax = _load_sibling("reuse_languages").analyze(path, raw, deadline=budget.deadline)
        adapter = syntax["analysis"]
        definitions = [{"name": name, "line": line} for name, line in syntax.get("definitions", [])]
        calls = [{"name": row["target"], "line": row["line"]} for row in syntax.get("relations", []) if row["kind"] == "call"]
        # Lexical hints are explicitly not syntax/type evidence. Strings/comments
        # may match; the Agent must read the source before adopting a question.
        for line, value in enumerate(text.splitlines(), 1):
            if not budget.publishable():
                raise ValueError("lexical budget exhausted")
            tokens.extend((match.group(), line) for match in re.finditer(r"[A-Za-z_][A-Za-z_0-9]*|\b401\b", value))
    cues = []
    for kind, pattern in MATCH.items():
        lines = sorted({line for token, line in tokens if pattern.search(token)})
        cues.extend({"kind": kind, "line": line,
                     "evidence": "syntax" if adapter == "python-ast" else "lexical"} for line in lines[:4])
    review_tokens = tokens + [(row["name"], row["line"]) for row in definitions]
    review_cues = {kind for kind, pattern in REVIEW_MATCH.items()
                   if any(pattern.search(token) for token, _ in review_tokens)}
    if re.search(r"config|settings|environment|pyproject|appsettings", path, re.I):
        review_cues.add("configuration")
    for kind, pattern in TOPOLOGY_MATCH.items():
        if pattern.search(path) or any(pattern.search(token) for token, _ in review_tokens):
            topology_cues.add(kind)
    return {"adapter": adapter, "definitions": definitions[:40], "calls": calls[:80], "cues": cues,
            "review_cues": review_cues, "topology_cues": topology_cues,
            "truncated": len(definitions) > 40 or len(calls) > 80,
            "unknown": "aliases, types, dynamic dispatch and cross-project ownership require source review"}


def _inputs(params: dict) -> tuple[list[str], list[str]]:
    paths, symbols = params.get("paths", []), params.get("symbols", [])
    if (type(paths) is not list or len(paths) > 20 or type(symbols) is not list or len(symbols) > 20
            or any(type(s) is not str or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]{0,119}", s) for s in symbols)):
        raise ValueError("diagnosis needs bounded paths or identifier seeds")
    return sorted({relative_path(p) for p in paths}), sorted(set(symbols))


def _read(root, paths, budget, rows, facts, sizes, *, discovery_reserve=0, stop_at=None):
    for path in paths:
        if not budget.publishable() or len(rows) >= 48:
            break
        if stop_at is not None and budget.clock() >= stop_at:
            break
        if not context.allowed(path):
            rows[path] = {"availability": "excluded"}
            continue
        remaining = budget.remaining
        # Keep one reread for every observed source. Optional discovery must
        # not consume that reserve; neither this nor a local limit resets it.
        if min(remaining["paths"], remaining["references"]) < len(sizes) + 2:
            break
        allowance = max(0, (remaining["read_bytes"] - sum(sizes.values()) - discovery_reserve) // 2)
        if not allowance:
            break
        try:
            raw = read_bytes(root, path, budget, max_bytes=min(128 * 1024, allowance))
            sizes[path] = len(raw)
            rows[path] = {"availability": "available", "sha256": source_sha256(root, path, raw)}
            try:
                facts[path] = _facts(path, raw, budget)
            except (ValueError, SyntaxError, UnicodeError, TimeoutError, RecursionError):
                facts[path] = {"adapter": "unavailable", "definitions": [], "calls": [], "cues": [], "topology_cues": set(), "truncated": True}
        except FileNotFoundError:
            rows[path] = {"availability": "missing"}
        except (OSError, ValueError):
            rows[path] = {"availability": "unreadable"}
        if not budget.publishable():
            break


def _discover(root, budget, paths, allowance, reread_bytes):
    if (not allowance or not budget.publishable()
            or budget.remaining["read_bytes"] < reread_bytes + DISCOVERY_BYTES // 2):
        return [], False
    try:
        return context.source_inventory(root, {}, budget, suffixes=CODE,
                                        preferred=tuple(paths), max_targets=allowance)
    except (OSError, ValueError, subprocess.SubprocessError):
        # Discovery is optional; a hard budget failure still survives at the
        # common publication check. Do not expose private exception messages.
        return [], False


def _relations(facts: dict) -> list[dict]:
    names = {}
    for path, row in facts.items():
        for definition in row["definitions"]:
            names.setdefault(definition["name"], []).append({"path": path, "line": definition["line"]})
    edges = []
    for path, row in facts.items():
        for call in row["calls"]:
            for target in names.get(call["name"], [])[:8]:
                edges.append({"source": {"path": path, "line": call["line"]}, "target": target,
                              "symbol": call["name"], "evidence": "name_candidate", "resolved": False})
                if len(edges) >= 160:
                    return edges
    return edges


def _review_checks(facts: dict, current: dict, relevant: set, edges: list,
                   paths: list, seeds: set, budget) -> dict:
    """Bounded source pairs to review, without inferring a consumer or verdict."""
    projection = {"schema": REVIEW_SCHEMA, "coverage": "partial", "omitted": 0, "items": []}
    # Membership and byte identities have already been checked by query. A
    # missing/unparsed source cannot supply a cue or survive as an endpoint.
    available = {p for p in relevant if current[p]["availability"] == "available"
                 and facts[p]["adapter"] != "unavailable"}
    neighbors = {p: set() for p in available}
    for edge in edges:
        left, right = edge["source"]["path"], edge["target"]["path"]
        if left in available and right in available:
            neighbors[left].add(right)
            neighbors[right].add(left)
    grouped = []
    for kind, (cue_types, question, evidence) in REVIEW_KINDS.items():
        pairs = set()
        for path in sorted(available):
            if not budget.publishable():
                return projection
            cues = {row["kind"] for row in facts[path]["cues"]} | facts[path].get("review_cues", set())
            if cues & cue_types:
                pairs.update(tuple(sorted({path, other})) for other in neighbors[path] or {path})
        ordered = sorted(pairs, key=lambda pair: (not any(p in paths for p in pair),
                         not any(p in seeds for p in pair), pair))
        items = []
        for pair in ordered:
            sources = [{"path": p, "sha256": current[p]["sha256"]} for p in pair]
            items.append({"id": digest({"kind": kind, "sources": sources}), "kind": kind,
                "sources": sources, "consumer": None, "assessment": "needs_source_review",
                "question": question, "evidence_needed": list(evidence)})
        grouped.append(items)
    # A single common cue cannot consume all six slots before another kind is
    # shown. Count omitted concrete pairs, rather than aggregating by kind and
    # presenting that aggregation as complete coverage.
    candidates = [items[index] for index in range(max(map(len, grouped), default=0))
                  for items in grouped if index < len(items)]
    if budget.publishable():
        projection.update(items=candidates[:6], omitted=max(0, len(candidates) - 6))
    return validate_review_checks(projection, sources=current)


def _topology_checks(
    facts: dict,
    current: dict,
    relevant: set,
    paths: list,
    seeds: set,
    budget,
    *,
    include_manifests: bool = False,
) -> dict:
    """Bounded single-repo cross-service/deployment self-check cues."""
    projection = _empty_topology_checks()
    available = {
        p for p in relevant
        if current[p]["availability"] == "available" and facts[p]["adapter"] != "unavailable"
    }
    if include_manifests and any(facts[p].get("topology_cues") for p in available):
        for path, meta in current.items():
            if (
                meta.get("availability") == "available"
                and path in facts
                and facts[path]["adapter"] != "unavailable"
                and _DEPLOY_MANIFEST_RE.search(path)
            ):
                available.add(path)
    grouped = []
    for kind, (triage_class, _label, question) in TOPOLOGY_CHECKS.items():
        matched = []
        for path in sorted(available):
            if not budget.publishable():
                return projection
            if kind in facts[path].get("topology_cues", set()):
                matched.append(path)
        ordered = sorted(matched, key=lambda p: (p not in paths, p not in seeds, p))
        items = []
        for path in ordered:
            sources = [{"path": path, "sha256": current[path]["sha256"]}]
            items.append({
                "id": digest({"kind": kind, "sources": sources}),
                "kind": kind,
                "triage_class": triage_class,
                "sources": sources,
                "assessment": "needs_cross_service_review",
                "question": question,
                "pre_plan_questions": list(PRE_PLAN_QUESTIONS),
            })
        grouped.append(items)
    candidates = [
        items[index]
        for index in range(max(map(len, grouped), default=0))
        for items in grouped
        if index < len(items)
    ]
    if budget.publishable():
        projection.update(items=candidates[:6], omitted=max(0, len(candidates) - 6))
    return projection


def query(root: Path, params: dict, budget) -> dict:
    paths, symbols = _inputs(params)
    workspace = workspace_key(root)
    binding = params.get("binding")
    if binding is not None:
        identity(binding)  # Validate without dropping caller/adapter from this observation's identity.
    if binding and binding["workspace_key"] != workspace:
        raise ValueError("diagnosis workspace mismatch")
    if params.get("revision"):
        raise ValueError("diagnosis observes current sources; use an isolated checkout for a baseline")
    result = {"schema": SCHEMA, "status": "needs_location", "coverage": "partial", "persisted": False,
              "business_authority": False, "agent_behavior_verified": False, "workspace_key": workspace,
              "questions": [], "relations": [], "omitted_relations": 0,
              "sources": {}, "unknowns": [], "max_hops": 2,
              "review_checks": {"schema": REVIEW_SCHEMA, "coverage": "partial", "omitted": 0, "items": []},
              "topology_checks": _empty_topology_checks()}
    if not paths and not symbols:
        result["unknowns"] = ["Locate the symptom's entry or symbol with existing source search; no whole-project diagnosis inferred."]
        return result
    rows, facts, sizes = {}, {}, {}
    _read(root, paths, budget, rows, facts, sizes)
    # One allowance for each pass, inside the original shared budget. Hitting
    # this local bound cannot erase already-read explicit seeds.
    allowance = budget.remaining["targets"] // 2
    names, complete = _discover(root, budget, paths, allowance, sum(sizes.values()))
    # Prefer supplied entries and their directories. Discovery remains bounded;
    # omitted files are never treated as having no consumers.
    parents = {str(Path(p).parent) for p in paths}
    ordered = sorted(set(names) - set(paths), key=lambda p: (str(Path(p).parent) not in parents, Path(p).suffix in {".json", ".toml", ".yaml", ".yml"}, p))
    located_symbols = {d["name"] for f in facts.values() for d in f["definitions"] + f["calls"]}
    # Partial membership cannot support caller expansion. Only look further if
    # a requested symbol is still unlocated; a redundant symbol is not a request
    # to parse the whole discovered subset and then discard its relations.
    if complete or set(symbols) - located_symbols:
        now = budget.clock()
        # Optional work gets half the time still available, not a fresh budget.
        # Stop between files, leaving the rest for rereads/publication. A single
        # slow operation can still exhaust the hard deadline; never suppress it.
        _read(root, ordered, budget, rows, facts, sizes, discovery_reserve=DISCOVERY_BYTES // 2,
              stop_at=now + max(0, budget.deadline - now) / 2)
    selected = list(rows)
    edges = _relations(facts)
    seeds = set(paths) & set(facts)
    seeds.update(p for p, f in facts.items() if any(d["name"] in symbols for d in f["definitions"] + f["calls"]))
    relevant = set(seeds)
    for _ in range(2):
        adjacent = {edge[end]["path"] for edge in edges for end in ("source", "target")
                    if edge["source"]["path"] in relevant or edge["target"]["path"] in relevant}
        relevant |= adjacent
    # Read again at publication: a disappearing/edited source or membership drift
    # invalidates the entire relation projection, not just one printed reference.
    current = {}
    for path in selected:
        try:
            if not context.allowed(path):
                current[path] = {"availability": "excluded"}
                continue
            raw = read_bytes(root, path, budget, max_bytes=sizes.get(path, 0))
            current[path] = {"availability": "available", "sha256": source_sha256(root, path, raw)}
        except FileNotFoundError:
            current[path] = {"availability": "missing"}
        except (OSError, ValueError):
            current[path] = {"availability": "unreadable"}
        if not budget.publishable():
            break
    current_names, current_complete = (_discover(root, budget, paths, allowance, 0)
                                       if complete else ([], False))
    changed = [p for p in rows if rows[p] != current.get(p)]
    result.update(sources=current, inventory_complete=complete and current_complete,
                  omitted_paths=max(0, len(set(names) | set(paths)) - len(selected)), stale_paths=changed,
                  capabilities={p: row["adapter"] for p, row in facts.items()},
                  coverage_scope="bounded candidate chain; not runtime reachability, complete consumers or defect proof")
    membership_changed = complete and current_complete and names != current_names
    if changed or membership_changed or not budget.publishable():
        result.update(status="stale" if changed or membership_changed else "degraded",
                      unknowns=[budget.reason or "source_or_membership_changed"])
        return result
    if not result["inventory_complete"]:
        # Only the seeds themselves were revalidated. Partial inventories do
        # not prove stable membership or justify expanding candidate callers.
        relevant = seeds
        edges = []
    result["status"] = "located"
    related_edges = [e for e in edges if e["source"]["path"] in relevant and e["target"]["path"] in relevant]
    result["relations"] = related_edges[:40]
    result["omitted_relations"] = len(related_edges) - len(result["relations"])
    result["unknowns"] = ["Runtime ownership, configuration propagation, unobserved callers and recovery behavior need Agent review."]
    if result["omitted_relations"]:
        result["unknowns"].append(f"Relation display limited to 40; {result['omitted_relations']} located related candidates omitted from display. Review checks use all located related candidates; runtime reachability remains unknown.")
    if not result["inventory_complete"]:
        result["unknowns"].append("Discovery incomplete; membership stability and additional callers are unknown. Only revalidated seed questions are published.")
    if not complete or result["omitted_paths"] or len(edges) >= 160 or any(f["truncated"] for f in facts.values()):
        result["unknowns"].append("Inventory, syntax or relation limit reached; narrow seeds or inspect additional sources explicitly.")
    unavailable = [p for p, row in current.items() if row["availability"] != "available" or facts.get(p, {}).get("adapter") == "unavailable"]
    if unavailable:
        result["unknowns"].append("Some sources could not be read/parsed; absence is not proof of no callers or recovery.")
    if not relevant:
        result["status"] = "needs_location"
        return result
    for kind, (check, question) in QUESTIONS.items():
        # A common name (e.g. main) can introduce many weak candidates. Keep a
        # direct source from each explicit entry before allocating extra slots;
        # neither lexical path order nor repeated cues should crowd it out.
        ordered = sorted(relevant, key=lambda p: (p not in paths, p not in seeds, p))
        by_path = [[{"path": p, "line": c["line"], "sha256": current[p]["sha256"], "evidence": c["evidence"]}
                    for c in facts[p]["cues"] if c["kind"] == kind] for p in ordered]
        basis = [rows[0] for rows in by_path if rows] + [row for rows in by_path for row in rows[1:]]
        if basis:
            result["questions"].append({"kind": check, "assessment": "unverified", "question": question,
                "basis": basis[:6], "basis_omitted": max(0, len(basis) - 6),
                "next_step": "Read the cited source and candidate callers; adopt, dismiss with a reason, or retain unknown in the existing task report."})
    if not result["questions"]:
        result["unknowns"].append("No recognized question cues; this is not a clean bill of health. Review entry/result/failure ownership directly.")
    result["review_checks"] = _review_checks(facts, current, relevant, related_edges, paths, seeds, budget)
    result["topology_checks"] = _topology_checks(
        facts, current, relevant, paths, seeds, budget, include_manifests=result["inventory_complete"]
    )
    if not budget.publishable():
        result.update(status="degraded", questions=[], relations=[], omitted_relations=0,
                      review_checks={"schema": REVIEW_SCHEMA, "coverage": "partial", "omitted": 0, "items": []},
                      topology_checks=_empty_topology_checks(),
                      unknowns=[budget.reason or "observation_unavailable"])
        return result
    result["sourceVersion"] = digest({p: current[p] for p in sorted(relevant)})
    result["observation_id"] = digest({"workspace": workspace, "binding": binding, "seeds": [paths, symbols],
        "sources": result["sourceVersion"], "relations": result["relations"], "questions": result["questions"],
        "review_checks": result["review_checks"], "topology_checks": result["topology_checks"],
        "unknowns": result["unknowns"], "capabilities": {p: facts[p]["adapter"] for p in sorted(relevant)}})
    result["changed_since_previous"] = params.get("previous_observation_id") != result["observation_id"]
    return result
