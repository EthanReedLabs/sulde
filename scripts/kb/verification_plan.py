"""Risk-based plans and an explicit, project-local v3 test evidence producer."""
from __future__ import annotations

import sys
sys.dont_write_bytecode = True
import argparse
from contextlib import ExitStack, closing
from datetime import datetime, timezone
import hashlib, importlib.util, json, os, platform, subprocess, time, unittest, uuid
from pathlib import Path
import xml.etree.ElementTree as ET
import xml.parsers.expat as expat
from platform_runtime import PlatformUnavailable, classify, classify_failure, process_options
from process_lifecycle import spawn_owned, stop_owned, dispose_owned
from engineering_contract import DEFAULT_LIMITS, EvaluationBudget, _sha, canonical_bytes, digest, relative_path, validate_review_checks
from requirement_evidence import _BudgetExhausted, _load_sibling, identity, read_bytes, workspace_key, source_sha256
try:
    from sulde.hygiene import config_from_mapping as _config_from_hygiene_mapping
    from sulde.hygiene.upgrade import matches_upgrade_boundary as _matches_upgrade_boundary
except ImportError:
    try:
        import sulde_paths as _bootstrap  # noqa: F401
        from sulde.hygiene import config_from_mapping as _config_from_hygiene_mapping
        from sulde.hygiene.upgrade import matches_upgrade_boundary as _matches_upgrade_boundary
    except ImportError:
        _config_from_hygiene_mapping, _matches_upgrade_boundary = None, None
try:
    from sulde.advisory import verification_taxonomy as _taxonomy_mod
except ImportError:
    _tax_spec = importlib.util.spec_from_file_location("sulde.advisory.verification_taxonomy", Path(__file__).resolve().parents[2] / "sulde/advisory/verification_taxonomy.py")
    _taxonomy_mod = importlib.util.module_from_spec(_tax_spec)
    sys.modules[_tax_spec.name] = _taxonomy_mod
    _tax_spec.loader.exec_module(_taxonomy_mod)

PLAN_SCHEMA, EVIDENCE_SCHEMA = "sulde-verification-plan-v2", "sulde-test-evidence-v3"
CASE_SCHEMA, CASE_PAGE_SCHEMA = "sulde-test-case-collection-v1", "sulde-test-case-page-v1"
CASE_PAGE_BYTES, CASE_TOTAL_BYTES, CASE_MAX_PAGES, CASE_MAX_COUNT, JUNIT_MAX_BYTES = 48 * 1024, 6 * 1024 * 1024, 128, 20000, 10 * 1024 * 1024


def _reject_xml_doctype_or_entity(raw: bytes) -> None:
    def _reject(*_args): raise ValueError("unsafe xml doctype or entity rejected")
    parser = expat.ParserCreate()
    for attr in ("StartDoctypeDeclHandler", "EntityDeclHandler", "UnparsedEntityDeclHandler", "ExternalEntityRefHandler"):
        setattr(parser, attr, _reject)
    try:
        parser.Parse(raw, True)
    except expat.ExpatError as err:
        raise ValueError(f"invalid junit xml: {err}") from err


def parse_junit_xml_bytes(raw: bytes) -> list[dict]:
    """Safely parse JUnit XML bytes with 10 MiB cap and hard DOCTYPE/ENTITY rejection."""
    if not isinstance(raw, (bytes, bytearray)) or len(raw) > JUNIT_MAX_BYTES:
        raise ValueError("junit xml exceeds 10 MiB limit")
    data = bytes(raw)
    lowered = data.lower()
    if b"<!doctype" in lowered or b"<!entity" in lowered:
        raise ValueError("unsafe xml doctype or entity rejected")
    _reject_xml_doctype_or_entity(data)
    try:
        root_el = ET.fromstring(data)
    except ET.ParseError as err:
        raise ValueError(f"invalid junit xml: {err}") from err
    cases = []
    for tc in root_el.iter():
        if (tc.tag.rsplit("}", 1)[-1] if isinstance(tc.tag, str) else "") != "testcase":
            continue
        name = str(tc.attrib.get("name") or "").strip()
        cls = str(tc.attrib.get("classname") or "").strip()
        if not name:
            continue
        case_id = f"{cls}::{name}" if cls else name
        tags = {ch.tag.rsplit("}", 1)[-1] for ch in tc if isinstance(ch.tag, str)}
        outcome = "failed" if "failure" in tags else "error" if "error" in tags else "skipped" if "skipped" in tags else "passed"
        cases.append({"id": case_id, "outcome": outcome, "assertions": []})
    return cases


def _case_key(case_id: str) -> str:
    if type(case_id) is not str or not 0 < len(case_id) <= 1024:
        raise ValueError("invalid case identity")
    return hashlib.sha256(case_id.encode("utf-8")).hexdigest()


def publish_cases(path: Path, cases: list[dict], environment: dict, *, complete: bool, tests_run: int) -> dict:
    """Small collections stay inline; larger ones publish bounded immutable pages first."""
    if path.exists() or path.is_symlink():
        raise FileExistsError(path)
    rows = {}
    rank = {"passed": 0, "skipped": 1, "failed": 2, "error": 3}
    diagnostic = None if complete else "case_collection_budget_exhausted"
    def severity(case):
        return rank[case["outcome"]], any(a.get("passed") is False for a in case.get("assertions", []))

    for case in cases:
        key = _case_key(case["id"])
        previous = rows.get(key)
        if previous and previous["id"] != case["id"]:
            raise ValueError("case identity collision")
        if previous is not None and previous != case:
            complete = False
            diagnostic = "case_duplicate_observations_differ"
        if previous is None or severity(case) > severity(previous):
            rows[key] = case
    ordered = [rows[key] for key in sorted(rows)]
    if len(ordered) > CASE_MAX_COUNT:
        ordered = ordered[:CASE_MAX_COUNT]
        complete = False
        diagnostic = diagnostic or "case_collection_budget_exhausted"
    observation = {"schema": CASE_SCHEMA, "cases": ordered, "case_count": len(ordered),
                   "tests_run": tests_run, "collection_complete": complete,
                   "case_coverage": "observed-cases" if complete and ordered else "unknown",
                   "execution_environment": environment}
    if not complete:
        observation["diagnostic"] = diagnostic
    try:
        canonical_bytes(observation, max_bytes=24 * 1024)
    except ValueError:
        directory = path.with_name(path.name + ".pages")
        directory.mkdir(mode=0o700)
        pages, group, size, total_bytes, total_count = [], [], 128, 0, 0

        def flush():
            nonlocal total_bytes, total_count
            if not group:
                return True
            if len(pages) >= CASE_MAX_PAGES or total_count + len(group) > CASE_MAX_COUNT:
                return False
            value = {"schema": CASE_PAGE_SCHEMA, "cases": list(group)}
            raw = canonical_bytes(value, max_bytes=CASE_PAGE_BYTES) + b"\n"
            if total_bytes + len(raw) > CASE_TOTAL_BYTES:
                return False
            name = f"{len(pages):04d}.json"
            _publish(directory / name, value)
            pages.append({"path": directory.name + "/" + name, "count": len(group),
                          "first": _case_key(group[0]["id"]), "last": _case_key(group[-1]["id"]),
                          "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()})
            total_bytes += len(raw)
            total_count += len(group)
            return True

        for case in ordered:
            amount = len(canonical_bytes(case, max_bytes=CASE_PAGE_BYTES - 256)) + 1
            if group and (size + amount > CASE_PAGE_BYTES or len(group) >= 250):
                if not flush():
                    complete = False
                    group = []
                    break
                group, size = [], 128
            group.append(case)
            size += amount
        if not flush():
            complete = False
        observation.update(cases=[], case_pages={"schema": CASE_SCHEMA, "pages": pages},
                           case_count=sum(page["count"] for page in pages), collection_complete=complete,
                           case_coverage="observed-cases" if complete else "unknown")
        if not complete:
            observation["diagnostic"] = diagnostic or "case_collection_budget_exhausted"
    _publish(path, observation)
    return observation


def observed_case(row: dict, case_id: str, root: Path, read) -> dict | None:
    """Read only the relevant page; every consumed byte joins D03's read/revalidation set."""
    if row.get("collection_complete", True) is not True:
        raise ValueError("case collection is incomplete")
    reference = row.get("cases_ref")
    if reference is None:
        cases = [case for case in row["cases"] if case["id"] == case_id]
        return cases[0] if len(cases) == 1 else None
    if row.get("cases") or row.get("case_coverage") != "observed-cases":
        raise ValueError("mixed or incomplete case representation")
    location = relative_path(reference["path"])
    raw = read(root, location, max_bytes=65536)
    if source_sha256(root, location, raw) != _sha(reference["sha256"]):
        raise ValueError("case collection digest changed")
    collection = json.loads(raw)
    canonical_bytes(collection)
    if (collection.get("schema") != CASE_SCHEMA or collection.get("cases") != []
            or collection.get("collection_complete") is not True
            or collection.get("case_coverage") != "observed-cases"
            or type(collection.get("case_count")) is not int
            or collection["case_count"] != row.get("case_count")):
        raise ValueError("invalid case collection")
    index = collection["case_pages"]
    pages = index["pages"]
    if index.get("schema") != CASE_SCHEMA or type(pages) is not list or not 0 < len(pages) <= CASE_MAX_PAGES:
        raise ValueError("invalid case page index")
    key, previous, count, total_bytes, selected = _case_key(case_id), None, 0, 0, None
    for number, page in enumerate(pages):
        first, last = _sha(page["first"]), _sha(page["last"])
        if (first > last or previous is not None and first <= previous
                or type(page["count"]) is not int or not 0 < page["count"] <= 250
                or type(page["bytes"]) is not int or not 0 < page["bytes"] <= CASE_PAGE_BYTES + 1
                or page["path"] != Path(location).name + f".pages/{number:04d}.json"):
            raise ValueError("invalid or overlapping case page range")
        _sha(page["sha256"])
        previous, count, total_bytes = last, count + page["count"], total_bytes + page["bytes"]
        if first <= key <= last:
            selected = page
    if count != collection["case_count"] or count > CASE_MAX_COUNT or total_bytes > CASE_TOTAL_BYTES:
        raise ValueError("case collection count or size mismatch")
    if selected is None:
        return None
    page_path = (Path(location).parent / selected["path"]).as_posix()
    raw = read(root, relative_path(page_path), max_bytes=selected["bytes"])
    if len(raw) != selected["bytes"] or source_sha256(root, page_path, raw) != selected["sha256"]:
        raise ValueError("case page digest changed")
    page = json.loads(raw)
    canonical_bytes(page, max_bytes=CASE_PAGE_BYTES)
    cases = page["cases"]
    if page.get("schema") != CASE_PAGE_SCHEMA or type(cases) is not list or len(cases) != selected["count"]:
        raise ValueError("invalid case page")
    keys = [_case_key(case["id"]) for case in cases]
    if (keys != sorted(set(keys)) or keys[0] != selected["first"] or keys[-1] != selected["last"]):
        raise ValueError("case page contents do not match index")
    matches = [case for case in cases if case["id"] == case_id]
    return matches[0] if len(matches) == 1 else None


def restricted_reuse_capability(mode: str, target: str) -> dict:
    """Conservative capability, not a caller-supplied input-closure assertion.

    A query cannot claim an unobserved native execution boundary. The explicit
    fixed-target runner supplies its own current preflight and input identities;
    arbitrary Python and ordinary v3 remain unsealed.
    """
    if mode != "sealed-python-macos-v1" or target != "requirement-projection-v1":
        return {"status": "unsupported", "reuse_allowed": False, "fallback": "execute-v3"}
    return {"status": "unavailable", "reuse_allowed": False, "mode": mode, "target": target,
            "reason": "explicit_fixed_target_runtime_preflight_required",
            "fallback": "execute-v3", "original_run_reused": None, "execution_count_increment": 0}


def _validate_state_paths(state_paths: list[str] | tuple[str, ...] | None) -> None:
    if state_paths is not None and (isinstance(state_paths, (str, bytes)) or not isinstance(state_paths, (list, tuple)) or any(not isinstance(x, str) for x in state_paths)):
        raise ValueError("invalid state_paths")


def _load_cfg_with_reader(root: Path, reader):
    try:
        raw = reader(root, ".sulde-config.yaml")
        import yaml
        try:
            data = yaml.safe_load(raw.decode("utf-8"))
        except yaml.YAMLError as err:
            raise ValueError(str(err)) from err
        if data is not None and not isinstance(data, dict):
            raise ValueError("invalid .sulde-config.yaml root")
        return _config_from_hygiene_mapping(data.get("hygiene")) if isinstance(data, dict) and _config_from_hygiene_mapping else None
    except _BudgetExhausted:
        raise
    except (ImportError, OSError, UnicodeError, ValueError):
        return None


def _upgrade_boundary_paths(paths: list[str], root: Path | None, state_paths: list[str] | tuple[str, ...] | None, *, reader=None) -> set[str]:
    _validate_state_paths(state_paths)
    if (root is None and not state_paths) or _matches_upgrade_boundary is None:
        return set()
    cfg = None
    if root is not None:
        if reader is None:
            local_budget = EvaluationBudget(time.monotonic() + 2)
            reader = lambda read_root, rel, **kw: read_bytes(read_root, rel, local_budget, **kw)
        cfg = _load_cfg_with_reader(root, reader)
    try:
        return set(_matches_upgrade_boundary(paths, root=root, state_paths=state_paths or (), cfg=cfg, reader=reader))
    except _BudgetExhausted:
        raise
    except (OSError, ValueError):
        return set()


def plan_taxonomy(problem_classes=None, *, paths=None, changed_paths=None, readonly_audit: bool = False, worker_slices=None, seams=None, coupling: str | None = None, root: Path | None = None, state_paths: list[str] | tuple[str, ...] | None = None, upgrade_boundary_hits: list[str] | tuple[str, ...] | None = None, upgrade_boundary_stale: bool = False, e2e_surface: str = "auto", _upgrade_hits: set[str] | None = None, **extra) -> dict:
    """Opt-in V1-V7 taxonomy planner reusing upgrade-boundary & DDL detection when root/state_paths are given."""
    _taxonomy_mod.reject_forbidden_model_keys(extra, context="verification_plan.plan_taxonomy")
    _validate_state_paths(state_paths)
    for label, seq in (("paths", paths), ("changed_paths", changed_paths), ("upgrade_boundary_hits", upgrade_boundary_hits)):
        if seq is not None and (isinstance(seq, (str, bytes)) or not isinstance(seq, (list, tuple))):
            raise ValueError(f"invalid {label}")
    merged = sorted({relative_path(p) for p in (*(paths or ()), *(changed_paths or ()))})
    hits = set(_upgrade_hits) if _upgrade_hits is not None else (_upgrade_boundary_paths(merged, root, state_paths) if merged else set())
    if upgrade_boundary_hits is not None:
        hits.update(relative_path(p) for p in upgrade_boundary_hits)
    return _taxonomy_mod.plan_verification_taxonomy(problem_classes, readonly_audit=readonly_audit, worker_slices=worker_slices, seams=seams, coupling=coupling, changed_paths=merged, state_paths=state_paths, upgrade_boundary_hits=sorted(hits), upgrade_boundary_stale=upgrade_boundary_stale, e2e_surface=e2e_surface, **extra)


def plan(paths: list[str], consumers: dict, requested_risk: str = "small", *, root: Path | None = None, state_paths: list[str] | None = None, _upgrade_hits: set[str] | None = None, taxonomy: bool | None = None, problem_classes=None, readonly_audit: bool | None = None, worker_slices=None, seams=None, coupling: str | None = None, e2e_surface: str | None = None, upgrade_boundary_stale: bool = False, **extra) -> dict:
    _taxonomy_mod.reject_forbidden_model_keys(extra, context="verification_plan.plan")
    if extra:
        raise ValueError(f"unexpected argument(s): {', '.join(sorted(extra))}")
    tax_params = {k: v for k, v in (("taxonomy", taxonomy), ("problem_classes", problem_classes), ("readonly_audit", readonly_audit), ("worker_slices", worker_slices), ("seams", seams), ("coupling", coupling), ("e2e_surface", e2e_surface)) if v is not None}
    tax_enabled, tax_opts, _ = _taxonomy_mod.extract_plan_taxonomy_options(tax_params)
    if type(upgrade_boundary_stale) is not bool:
        raise ValueError("upgrade_boundary_stale must be an explicit boolean")
    _validate_state_paths(state_paths)
    if requested_risk not in {"small", "medium", "refactor"} or len(paths) > 200:
        raise ValueError("invalid verification plan")
    paths = sorted({relative_path(p) for p in paths})
    upgrade_hits = _upgrade_boundary_paths(paths, root, state_paths) if _upgrade_hits is None else _upgrade_hits
    reasons, targets, rank = [], set(), 0
    for path in paths:
        if path in upgrade_hits:
            rank = 2
            reasons.append({"path": path, "reason": "persistent_state_or_upgrade_boundary"})
        elif path.startswith(("spec/", "hooks/")) or any(word in path for word in ("agent-runtime", "engineering_contract", "test-evidence", "kb-mcp", "install_", "schema")):
            rank = 2
            reasons.append({"path": path, "reason": "shared_protocol_or_execution_boundary"})
        elif path.startswith(("skills/", "templates/", "commands/")):
            rank = max(rank, 1)
            targets.add("instruction-contract")
            reasons.append({"path": path, "reason": "behavioral_input"})
        elif path.endswith((".md", ".txt")):
            targets.add("document-links-and-diff")
            reasons.append({"path": path, "reason": "documentation"})
        elif path not in consumers or not consumers[path]:
            rank = 2
            reasons.append({"path": path, "reason": "consumer_coverage_unknown"})
        else:
            rank = max(rank, 1 if len(consumers[path]) > 1 else 0)
            reasons.append({"path": path, "reason": "explicit_consumers"})
        if path in consumers:
            if type(consumers[path]) is not list or len(consumers[path]) > 100:
                raise ValueError("invalid consumers")
            for target in consumers[path]:
                if not isinstance(target, str) or len(target) > 1024:
                    raise ValueError("invalid test target")
                targets.add(target)
    rank = max(rank, ("small", "medium", "refactor").index(requested_risk))
    result = {"schema": PLAN_SCHEMA, "risk": ("small", "medium", "refactor")[rank],
              "paths": paths, "targets": sorted(targets), "reasons": reasons,
              "scope": "full" if rank == 2 else "affected", "reuse": "unsupported",
              "execution_started": False, "consumer_coverage": "declared-not-proven"}
    if tax_enabled:
        result["verification_taxonomy"] = _taxonomy_mod.plan_verification_taxonomy(**tax_opts, changed_paths=paths, state_paths=state_paths, upgrade_boundary_hits=sorted(upgrade_hits), upgrade_boundary_stale=upgrade_boundary_stale)
    return result


def _collect_fact_paths(params: dict, context: dict, checkpoint: dict) -> tuple[list[str], set[str]]:
    paths = set(params.get("paths", []))
    if context.get("diff", {}).get("status") == "observed":
        paths.update(context["diff"]["changed_paths"])
    if checkpoint.get("status") == "checked":
        paths.update(checkpoint["facts"]["changed_paths"])
    # Graph links are candidates, not a caller- or Agent-supplied closure proof.
    inferred = set()
    for edge in context.get("graph", {}).get("edges", []):
        if {edge["source"], edge["target"]} & paths:
            inferred.update((edge["source"], edge["target"]))
    paths.update(inferred)
    return sorted(paths), inferred


def plan_from_facts(params: dict, facts: dict, *, root: Path | None = None, state_paths: list[str] | None = None, _upgrade_hits: set[str] | None = None) -> dict:
    """Pure advisory selection. Evidence support is not proof of input closure."""
    tax_enabled, tax_opts, changed_paths = _taxonomy_mod.extract_plan_taxonomy_options(params)
    _validate_state_paths(state_paths)
    _validate_state_paths(params.get("state_paths"))
    eff = {**params, "paths": list(changed_paths)} if ("paths" not in params and changed_paths is not None) else params
    context, requirements, checkpoint = (facts[name] for name in ("context", "requirements", "checkpoint"))
    paths, inferred = _collect_fact_paths(eff, context, checkpoint)
    effective_state_paths = state_paths if state_paths is not None else eff.get("state_paths")
    hits = _upgrade_boundary_paths(sorted({relative_path(p) for p in paths}), root, effective_state_paths) if _upgrade_hits is None and len(paths) <= 200 else _upgrade_hits
    result = plan(paths, eff.get("consumers", {}), eff.get("risk", "small"), root=root, state_paths=effective_state_paths, _upgrade_hits=hits)
    result.update(assembly=facts, coverage="partial", persisted=False, business_authority=False,
                  not_selected=[], requirement_gaps=[], risk_basis="observed-paths-and-declared-consumers-not-semantic-closure")
    targets = set(result["targets"])
    for clause in requirements.get("requirements", []):
        if not clause["required"]:
            continue
        if clause["assessment"] == "supported":
            result["not_selected"].append({"requirement_id": clause["id"],
                "reason": "current_support_no_additional_gap_test_not_cache_reuse"})
        else:
            cases = sorted({o["case_id"] for o in clause["observations"] if o.get("case_id")})
            targets.update(cases)
            result["requirement_gaps"].append({"requirement_id": clause["id"], "assessment": clause["assessment"],
                                                "suggested_cases": cases, "needs_mapping": not bool(cases)})
    if not requirements.get("requirements"):
        result["reasons"].append({"reason": "requirements_unknown_not_complete"})
    if inferred:
        result["reasons"].append({"reason": "graph_candidates_not_proven", "paths": sorted(inferred)})
    if checkpoint.get("suggestion") in {"larger_than_predicted", "due_gap"}:
        result["reasons"].append({"reason": checkpoint["suggestion"], "paths": checkpoint["outside_expected"] + checkpoint["due_gaps"]})
    if result["requirement_gaps"] or checkpoint.get("suggestion") in {"larger_than_predicted", "due_gap"}:
        if result["risk"] == "small":
            result["risk"] = "medium"
    executable = any(not p.endswith((".md", ".txt")) for p in paths)
    if executable and context.get("coverage") != "complete" and result["risk"] == "small":
        result["risk"] = "medium"
        result["reasons"].append({"reason": "relationship_coverage_partial_not_proven_low_risk"})
    # Retained paths cannot prove a documentation-only scope after impact drift.
    if (context.get("status") != "located" or not context.get("inventory_complete")
            or context.get("omitted_paths") or context.get("stale_paths")
            or context.get("diff", {}).get("status") in {"unavailable", "partial"}
            or checkpoint.get("status") in {"stale", "unavailable"}):
        result.update(risk="refactor", scope="full")
        result["reasons"].append({"reason": "impact_observation_incomplete"})
    if facts.get("upgrade_boundary_stale"):
        result.update(risk="refactor", scope="full")
        result["reasons"].append({"reason": "source_changed_during_assembly"})
    result["targets"] = sorted(targets)
    if params.get("review_checks") is True:
        diagnosis = facts.get("diagnosis", {})
        checks = diagnosis.get("review_checks")
        reason = (diagnosis.get("reason", "diagnosis_not_located") if diagnosis.get("status") != "located"
                  else "producer_not_provided" if checks is None else None)
        if reason is None:
            try:
                checks = validate_review_checks(checks, sources=diagnosis.get("sources", {}))
            except ValueError:
                reason = "invalid_review_checks"
        result["review_checks"] = ({"schema": "sulde-review-checks-v1", "coverage": "partial", "omitted": 0,
                                   "items": []} if reason else checks)
        result["review_status"] = ({"status": "unavailable", "reason": reason} if reason else
                                   {"status": "needs_source_review"})
        result["review_gaps"] = []
        for check in result["review_checks"]["items"]:
            # Mapping to a declared target is a place to add/assert the required
            # behavior, never evidence that the question has been answered.
            source_paths = {source["path"] for source in check["sources"]}
            mapped = {path: sorted(set(params.get("consumers", {}).get(path, [])) & targets)
                      for path in sorted(source_paths)}
            missing = [path for path, selected in mapped.items() if not selected]
            result["review_gaps"].append({"check_id": check["id"], "assessment": "needs_source_review",
                "evidence_needed": check["evidence_needed"], "targets": sorted({t for row in mapped.values() for t in row}),
                "target_basis": "declared-not-proven", "needs_mapping": bool(missing), "unmapped_sources": missing,
                "reason": "source_has_no_selected_target" if missing else "behavior_assertions_need_review"})
    if tax_enabled:
        tax_paths = sorted(set(result["paths"]) | set(changed_paths or ()))
        extra_changed = [p for p in (changed_paths or ()) if p not in set(result["paths"])]
        tax_hits = set(hits or ()) | (_upgrade_boundary_paths(extra_changed, root, effective_state_paths) if extra_changed and _upgrade_hits is None else set())
        result["verification_taxonomy"] = _taxonomy_mod.plan_verification_taxonomy(**tax_opts, changed_paths=tax_paths, state_paths=effective_state_paths, upgrade_boundary_hits=sorted(tax_hits), upgrade_boundary_stale=bool(facts.get("upgrade_boundary_stale")))
    return result


def assemble(root: Path, params: dict, budget: EvaluationBudget) -> dict:
    """D02/D03/optional D04 to D07, using original readers and one read set."""
    _, _, changed_paths = _taxonomy_mod.extract_plan_taxonomy_options(params)
    eff = {**params, "paths": list(changed_paths)} if ("paths" not in params and changed_paths is not None) else params
    re_mod = _load_sibling("requirement_evidence")
    FrozenReadSet, project, receipts, assess_results = re_mod.FrozenReadSet, re_mod.project, re_mod.receipts, re_mod.assess_results
    assess_clause = _load_sibling("requirement_projection").assess_clause
    query = _load_sibling("task_context").query
    query_checkpoint = _load_sibling("prediction_checkpoint").checkpoint
    _validate_state_paths(eff.get("state_paths"))
    if "review_checks" in eff and type(eff["review_checks"]) is not bool:
        raise ValueError("review_checks must be an explicit boolean, not a supplied assessment")
    binding = eff.get("binding")
    if binding is not None and identity(binding)["workspace_key"] != workspace_key(root):
        raise ValueError("plan workspace identity mismatch")
    facts = {"schema": "sulde-verification-assembly-v1"}
    with FrozenReadSet(budget) as shared:
        with shared.domain("context"):
            facts["context"] = query(root, {k: eff[k] for k in ("binding", "paths", "symbols", "baseline", "graph", "fingerprints") if k in eff}, budget)
        if eff.get("review_checks") is True:
            diagnose = _load_sibling("diagnostic_chain").query
            with shared.domain("diagnosis"):
                try:
                    facts["diagnosis"] = diagnose(root, {k: eff[k] for k in ("binding", "paths", "symbols") if k in eff}, budget)
                except (OSError, ValueError, KeyError, TypeError):
                    facts["diagnosis"] = {"status": "unavailable", "coverage": "partial", "reason": "diagnosis_unavailable"}
        with shared.domain("requirements"):
            try:
                definition = eff.get("definition")
                if definition is None and binding is not None:
                    history = receipts(root, binding, budget)
                    definition = next((r["payload"] for r in reversed(history) if r["operation"] == "requirements"), None)
                if definition is None or binding is None:
                    facts["requirements"] = {"status": "unknown", "reason": "requirements_or_binding_missing", "requirements": []}
                else:
                    if identity(definition["binding"]) != identity(binding):
                        raise ValueError("definition identity mismatch")
                    facts["requirements"] = project(root, definition, budget)
            except (OSError, ValueError, KeyError, TypeError):
                facts["requirements"] = {"status": "unavailable", "reason": "requirements_unreadable", "requirements": []}
        with shared.domain("checkpoint"):
            facts["checkpoint"] = {"status": "not_requested", "persisted": False}
            if "checkpoint" in eff:
                try:
                    facts["checkpoint"] = (query_checkpoint(root, binding, eff["checkpoint"], budget) if binding
                                           else {"status": "unavailable", "reason": "task_mapping_missing"})
                except (OSError, ValueError, KeyError, TypeError):
                    facts["checkpoint"] = {"status": "unavailable", "reason": "checkpoint_unreadable"}
        candidate_paths, _ = _collect_fact_paths(eff, facts["context"], facts["checkpoint"])
        upgrade_hits = None
        if len(candidate_paths) <= 200:
            normalized_candidates = sorted({relative_path(p) for p in candidate_paths})
            bounded_read = lambda read_root, rel, **kw: read_bytes(read_root, rel, budget, **kw)
            with shared.domain("upgrade_boundary"):
                try:
                    upgrade_hits = _upgrade_boundary_paths(normalized_candidates, root, eff.get("state_paths"), reader=bounded_read)
                except _BudgetExhausted:
                    facts["upgrade_boundary_stale"], upgrade_hits = True, set()
        observed = shared.finish()
    changed = observed["changed_domains"]
    context = facts["context"]
    if "context" in changed:
        context.update(status="stale", entries={}, snippets=[], graph={"status": "stale", "edges": []})
        context["diff"] = {"status": "unavailable", "changed_paths": []}
    requirements = facts["requirements"]
    for clause in requirements.get("requirements", []):
        if "requirements" in changed or "requirement:" + clause["id"] in changed:
            for observation in clause["observations"]:
                observation.update(validity="stale", reason="source_changed_during_assembly")
            clause.update(assess_clause(clause["version"], clause["observations"]))
            assess_results(clause)
    if any(name == "requirements" or name.startswith("requirement:") for name in changed):
        requirements.update(source_consistency="changed", coverage="unknown")
        alignment = requirements.get("goal_alignment")
        if alignment is not None:
            _load_sibling("goal_feedback").retract(alignment)
    if "checkpoint" in changed:
        facts["checkpoint"] = {"status": "stale", "reason": "source_changed_during_assembly", "suggestion": None}
    if "diagnosis" in changed:
        facts["diagnosis"].update(status="stale", reason="source_changed_during_assembly", relations=[], questions=[],
            review_checks={"schema": "sulde-review-checks-v1", "coverage": "partial", "omitted": 0, "items": []})
    if "upgrade_boundary" in changed:
        facts["upgrade_boundary_stale"] = True
    # D02's prose/snippets are retrievable separately. This projection only needs
    # source identities and relation candidates, not repeated source text.
    facts["context"] = {k: context[k] for k in ("status", "coverage", "sourceVersion", "sources", "diff", "graph", "stale_paths", "inventory_complete", "omitted_paths")}
    facts["snapshot"] = observed
    return plan_from_facts(eff, facts, root=root, state_paths=eff.get("state_paths"), _upgrade_hits=upgrade_hits)


def _snapshot(root: Path, paths: list[str]) -> list[dict]:
    budget = EvaluationBudget(time.monotonic() + 5)
    return [{"path": p, "sha256": hashlib.sha256(read_bytes(root, p, budget)).hexdigest()} for p in sorted(set(paths))]


def _publish(path: Path, value: dict) -> None:
    # The run directory was exclusively created by this producer.
    if os.name == "nt":
        Directory = _load_sibling("windows_secure_store").Directory
        with closing(Directory(path.parent)) as directory:
            directory.publish(path.name, canonical_bytes(value) + b"\n")
        return
    with path.open("xb") as stream:
        stream.write(canonical_bytes(value) + b"\n")
        stream.flush()
        os.fsync(stream.fileno())


def run_v3(selected: dict, *, root: Path, evidence_dir: Path) -> tuple[int, dict]:
    """Explicit execution, never called by query; legacy v2 reuse is not involved."""
    with ExitStack() as resources:
        return _run_v3(selected, root=root, evidence_dir=evidence_dir, resources=resources)


def _pytest_command(argv: list[str], junit_path: Path) -> list[str]:
    if any(arg == "--junitxml" or arg.startswith("--junitxml=") for arg in argv):
        raise ValueError("pytest adapter manages --junitxml destination")
    flag = f"--junitxml={junit_path}"
    if "--" in argv:
        idx = argv.index("--")
        return [*argv[:idx], flag, *argv[idx:]]
    return [*argv, flag]


def _read_junit_xml_bytes(adapter: str, selected: dict, root: Path, junit_path: Path) -> bytes:
    raw_rel = selected.get("junit_xml") if adapter == "junit-xml" else None
    if raw_rel is not None and type(raw_rel) is not str:
        raise ValueError("invalid junit_xml path")
    rel = relative_path(raw_rel) if raw_rel is not None else relative_path(junit_path.relative_to(root).as_posix())
    junit_budget = EvaluationBudget(time.monotonic() + 5, limits={**DEFAULT_LIMITS, "read_bytes": JUNIT_MAX_BYTES})
    return read_bytes(root, rel, junit_budget, max_bytes=JUNIT_MAX_BYTES)


def _collect_junit_cases(adapter: str, selected: dict, root: Path, junit_path: Path, case_path: Path, execution_environment: dict) -> tuple[list[dict], dict, bytes, str | None]:
    try:
        raw_xml = _read_junit_xml_bytes(adapter, selected, root, junit_path)
        parsed_cases = parse_junit_xml_bytes(raw_xml)
        collected = publish_cases(case_path, parsed_cases, execution_environment, complete=True, tests_run=len(parsed_cases))
        data = read_bytes(root, case_path.relative_to(root).as_posix(), EvaluationBudget(time.monotonic() + 1))
        return collected["cases"], collected, data, None
    except FileNotFoundError:
        return [], {}, b"", "junit_xml_missing"
    except (OSError, ValueError):
        return [], {}, b"", "junit_xml_invalid"


def _executor_inputs():
    base = Path(__file__).resolve().parent
    return [{"path": "scripts/kb/" + name, "sha256": hashlib.sha256((base / name).read_bytes()).hexdigest()} for name in ("platform_runtime.py", "process_lifecycle.py", "execution_backend.py")]


def _run_v3(selected: dict, *, root: Path, evidence_dir: Path, resources: ExitStack) -> tuple[int, dict]:
    root = root.absolute()
    if selected.get("schema") != PLAN_SCHEMA or identity(selected["binding"])["workspace_key"] != workspace_key(root):
        raise ValueError("v3 plan/root identity mismatch")
    argv = selected["argv"]
    if (type(argv) is not list or not argv or len(argv) > 200
            or any(type(arg) is not str or not arg or len(arg) > 4096 for arg in argv)):
        raise ValueError("invalid explicit argv")
    cwd = root if selected.get("cwd", ".") == "." else root / relative_path(selected["cwd"])
    if cwd.resolve() != cwd.absolute() or not cwd.is_dir():
        raise ValueError("unsafe execution cwd")
    paths = selected["inputs"]
    if type(paths) is not list or not paths or len(paths) > 200:
        raise ValueError("explicit test inputs required")
    before = _snapshot(root, paths)
    timeout = selected.get("timeout_seconds", 60)
    if type(timeout) not in (float, int) or not 0 < timeout <= 3600:
        raise ValueError("invalid execution timeout")
    adapter = selected.get("adapter", "exit-only")
    if adapter not in {"unittest", "exit-only", "junit-xml", "pytest"}:
        raise ValueError("unsupported test adapter")
    if adapter == "unittest" and (len(argv) < 3 or argv[1:3] != ["-m", "unittest"]):
        raise ValueError("unittest adapter needs explicit Python -m unittest argv")
    if adapter == "pytest":
        _pytest_command(argv, Path("junit.xml"))
    # Evidence is a caller-selected descendant of the explicit project, not an arbitrary target.
    evidence_dir = evidence_dir.absolute()
    rel_dir = relative_path(evidence_dir.relative_to(root).as_posix())
    if os.name == "nt":
        ws = _load_sibling("windows_secure_store")
        resources.enter_context(closing(ws.ensure_private_directory(evidence_dir)))
    else:
        os.close(_load_sibling("requirement_evidence")._directory(root, rel_dir, create=True))
    run_id = uuid.uuid4().hex
    run_dir = evidence_dir / run_id
    run_dir.mkdir(mode=0o700)
    if os.name == "nt":
        resources.enter_context(closing(ws.Directory(run_dir)))
    started = time.monotonic()
    now = lambda: datetime.now(timezone.utc).isoformat()
    row = {"schema": EVIDENCE_SCHEMA, "run_id": run_id, "binding": selected["binding"],
           "plan_sha256": digest(selected), "command_sha256": digest(argv),
           "cwd": selected.get("cwd", "."), "inputs": before, "input_closure": "declared-not-proven",
           "validator_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
           "executor_inputs": _executor_inputs(),
           "adapter": adapter, "started_at": now(), "status": "pending", "complete": False,
           "case_coverage": "unknown", "assertion_semantics": "not_inferred", "reuse": "unsupported",
           "risk": selected.get("risk", "unknown"), "tests": selected.get("targets", [])}
    if selected.get("reuse_mode"):
        row["restricted_reuse"] = restricted_reuse_capability(selected["reuse_mode"], selected.get("reuse_target", ""))
    _publish(run_dir / "pending.json", row)
    command = argv
    case_path = run_dir / "cases.json"
    junit_path = run_dir / "junit.xml"
    if adapter == "unittest":
        command = [argv[0], "-B", str(Path(__file__).absolute()), "--collect-unittest", str(case_path), *argv[3:]]
    elif adapter == "pytest":
        command = _pytest_command(argv, junit_path)
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    log_path = run_dir / "output.log"
    returncode, diagnostic, platform_failure = 1, None, None
    row["platform"] = classify("process")
    if os.name == "nt":
        output = _load_sibling("windows_source_io").open_new_file(log_path)
    else:
        output = log_path.open("xb")
    process = None
    with output as log:
        try:
            with spawn_owned(command, cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT, **process_options()) as process:
                try:
                    returncode = process.wait(timeout=timeout)
                except (subprocess.TimeoutExpired, KeyboardInterrupt) as error:
                    diagnostic = "timeout" if isinstance(error, subprocess.TimeoutExpired) else "cancelled"
                    returncode = stop_owned(process)
        except (OSError, PlatformUnavailable) as error:
            diagnostic = "spawn_failed" if process is None else "process_cleanup_failed"
            platform_failure = classify_failure(error, "process", started=False if isinstance(error, PlatformUnavailable) else None)
        finally:
            if process is not None:
                try:
                    dispose_owned(process)
                except OSError as error:
                    diagnostic = "process_cleanup_failed"
                    platform_failure = classify_failure(error, "process")
        log.flush()
        os.fsync(log.fileno())
    cases, collected, data = [], {}, b""
    execution_environment = {"status": "unknown", "reason": "not_reported_by_test_process"}
    if adapter == "unittest" and case_path.is_file():
        data = read_bytes(root, case_path.relative_to(root).as_posix(), EvaluationBudget(time.monotonic() + 1))
        collected = json.loads(data)
        cases = collected["cases"]
        execution_environment = collected.get("execution_environment", execution_environment)
    elif adapter in {"junit-xml", "pytest"}:
        cases, collected, data, junit_diag = _collect_junit_cases(adapter, selected, root, junit_path, case_path, execution_environment)
        if junit_diag is None:
            row["assertion_observation"] = "case_outcome_only"
        elif diagnostic is None:
            diagnostic = junit_diag
    try:
        stable = before == _snapshot(root, paths) and row["executor_inputs"] == _executor_inputs()
    except (OSError, ValueError):
        stable = False
    if diagnostic in {"junit_xml_invalid", "junit_xml_missing"}:
        status = "inconclusive"
    else:
        status = "passed" if returncode == 0 and stable and diagnostic is None else "failed" if returncode else "inconclusive"
    if "case_pages" in collected:
        row["cases_ref"] = {"path": case_path.relative_to(root).as_posix(), "sha256": hashlib.sha256(data).hexdigest()}
    row.update(status=status, complete=diagnostic is None, input_stable=stable, cases=cases,
               case_coverage=collected.get("case_coverage", "observed-cases" if cases else "unknown"),
               case_count=collected.get("case_count", len(cases)),
               collection_complete=collected.get("collection_complete", bool(cases)),
               case_diagnostic=collected.get("diagnostic"), exit_code=returncode,
               ended_at=now(), duration_seconds=time.monotonic() - started, diagnostic=diagnostic,
               execution_environment=execution_environment,
               log={"path": log_path.relative_to(root).as_posix(), "sha256": hashlib.sha256(log_path.read_bytes()).hexdigest()})
    if platform_failure is not None:
        row["platform_failure"] = platform_failure
    _publish(run_dir / "evidence.json", row)
    # Pending history remains immutable; terminal record explicitly resolves it.
    return (0 if status == "passed" else returncode or 1), row


class CaseResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.cases, self.case_bytes, self.collection_complete = [], 0, True

    def _add(self, test, outcome):
        case = {"id": test.id(), "outcome": outcome, "assertions": list(getattr(test, "_sulde_assertions", []))}
        try:
            _case_key(case["id"])
            size = len(canonical_bytes(case, max_bytes=CASE_PAGE_BYTES - 256)) + 1
            # Reserve page/index framing inside the fixed 6 MiB capture budget.
            if self.case_bytes + size > CASE_TOTAL_BYTES - CASE_MAX_PAGES * 256 or len(self.cases) >= CASE_MAX_COUNT:
                raise ValueError("case collection capacity")
            self.case_bytes += size
            self.cases.append(case)
        except ValueError:
            self.collection_complete = False

    def startTest(self, test):
        super().startTest(test)
        test._sulde_assertions, test._sulde_original_assertions = [], {}
        for name in ("assertEqual", "assertNotEqual", "assertTrue", "assertFalse"):
            original = getattr(test, name)
            test._sulde_original_assertions[name] = original
            def observed(*args, _method=name, _original=original, **kwargs):
                outcome = False
                try:
                    result = _original(*args, **kwargs)
                    outcome = True
                    return result
                finally:
                    if len(test._sulde_assertions) < 100 and args:
                        try:
                            expected = args[1] if _method in {"assertEqual", "assertNotEqual"} else _method == "assertTrue"
                            test._sulde_assertions.append({"method": _method, "actual_sha256": digest(args[0]),
                                "expected_sha256": digest(expected), "passed": outcome})
                        except (ValueError, IndexError):
                            pass  # Unobservable assertion arguments remain unknown.
            setattr(test, name, observed)

    def stopTest(self, test):
        for name, original in getattr(test, "_sulde_original_assertions", {}).items():
            setattr(test, name, original)
        super().stopTest(test)

    def addSuccess(self, test): super().addSuccess(test); self._add(test, "passed")
    def addFailure(self, test, err): super().addFailure(test, err); self._add(test, "failed")
    def addError(self, test, err): super().addError(test, err); self._add(test, "error")
    def addSkip(self, test, reason): super().addSkip(test, reason); self._add(test, "skipped")
    def addExpectedFailure(self, test, err): super().addExpectedFailure(test, err); self._add(test, "skipped")
    def addUnexpectedSuccess(self, test): super().addUnexpectedSuccess(test); self._add(test, "failed")
    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        if err is not None:
            self._add(test, "failed")


def collect(path: Path, arguments: list[str]) -> int:
    # Preserve project import resolution when the collector lives in the Sulde runtime.
    sys.path.insert(0, str(Path.cwd()))
    # Capture the actual child, before tests can alter its environment. Never
    # publish raw variables, individual secret hashes or private executable paths.
    environment = {"status": "observed", "python_version": platform.python_version(),
                   "implementation": sys.implementation.name, "platform": sys.platform,
                   "toolchain_coverage": "interpreter-only-not-dependency-closure"}
    try:
        environment["effective_environment_sha256"] = digest(dict(os.environ))
    except ValueError:
        environment.update(status="partial", effective_environment_sha256=None)
    try:
        environment["interpreter_sha256"] = hashlib.sha256(Path(sys.executable).read_bytes()).hexdigest()
    except OSError:
        environment["interpreter_sha256"] = None
    runner = unittest.TextTestRunner(verbosity=2, resultclass=CaseResult)
    program = unittest.main(module=None, argv=["unittest", *arguments], testRunner=runner, exit=False)
    publish_cases(path, program.result.cases, environment, complete=program.result.collection_complete, tests_run=program.result.testsRun)
    return 0 if program.result.wasSuccessful() else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--collect-unittest", required=True, type=Path)
    args, rest = parser.parse_known_args()
    raise SystemExit(collect(args.collect_unittest, rest))
