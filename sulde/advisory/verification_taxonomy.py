"""Unified V1-V7 Verification Taxonomy & S1/S2/S3 Pipeline Engine.

Single source of truth in code for Sulde's ``sulde-verification-taxonomy-v1``
contract: 7-class-to-7-layer canonical duality matrix, deterministic routing
and pruning, cross-worker seam detection, state/DDL boundary escalation, and
S1/S2/S3 multi-worker stage planning.

Design invariants:
- 100% Python stdlib, zero external dependencies, zero I/O, zero subprocesses.
- 100% zero model coupling: never stores, defaults, selects, or accepts
  concrete model names or model-selection parameters.
- Strictly advisory (``advisory-v1``): never grants execution authority or
  emits tool-interception veto keys.
"""

from __future__ import annotations

from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import PurePosixPath
import re
from typing import Any

SCHEMA = "sulde-verification-taxonomy-v1"
SPEC_PATH = "spec/verification-taxonomy.md"
MAX_COMPACT_CUE_CHARS = 92
LAYER_IDS: tuple[str, ...] = ("V1", "V2", "V3", "V4", "V5", "V6", "V7")
STAGE_IDS: tuple[str, ...] = ("S1", "S2", "S3")
MODEL_SELECTION_OWNER = "external_host_or_orchestrator"

FORBIDDEN_MODEL_KEYS: frozenset[str] = frozenset({
    "model", "models", "model_name", "auditor_model", "reviewer_model",
    "default_model", "allowed_models", "model_allowlist",
    "preferred_model", "reasoning_effort",
})

_MODEL_AGNOSTIC_ERROR = (
    "Sulde verification taxonomy is model-agnostic; "
    "model selection belongs strictly to the external host or orchestrator"
)


@dataclass(frozen=True)
class VerificationLayer:
    """One canonical verification layer in Sulde's V1-V7 taxonomy."""

    layer: str
    key: str
    size: str
    latency_hint: str
    dual_classes: tuple[int, ...]
    objective: str
    forbidden_shortcut: str


@dataclass(frozen=True)
class P0VetoRule:
    """One canonical P0 veto rule enforced strictly by independent/human review."""

    key: str
    rule: str


VERIFICATION_LAYERS: tuple[VerificationLayer, ...] = (
    VerificationLayer(
        "V1", "static_invariants", "Small", "ms", (1, 2, 3, 4, 5, 6, 7),
        "Type/compile check, config/doc schema, referenced path/line existence, PII/secret & line-ending scan",
        "Skipping static checks or claiming pass without verifying paths/schemas/redaction",
    ),
    VerificationLayer(
        "V2", "deterministic_unit", "Small", "ms~s", (1,),
        "Deterministic unit, boundary & property tests (normal + counterexamples + invariants; bugfix requires red-before-fix -> green-after-fix minimal repro)",
        "Relaxing/deleting old assertions to get green, or mistaking fixture setup errors for defect reproduction",
    ),
    VerificationLayer(
        "V3", "contract_seam", "Medium", "s", (3,),
        "Producer output <-> consumer parse real contract verification (API/SSE, cross-repo schema, ORM<->real DB, multi-worker seam)",
        'Bilateral hand-written fake mocks self-certifying "double green" across a seam',
    ),
    VerificationLayer(
        "V4", "consistency_resilience", "Medium", "s", (2, 4),
        "Timeout/disconnect/partial-failure rollback, TOCTOU concurrency race, retry idempotency, process restart recovery",
        "Happy-path-only checks, fixed sleep hiding races, or timeout/swallow-error patches without fault injection",
    ),
    VerificationLayer(
        "V5", "real_e2e_viewport", "Large", "s~min", (7,),
        "Real browser/terminal/app-bundle core journey across multiple business states & viewports, zero console/5xx errors with real captures",
        "Substituting JSDOM for real rendering or mutating business DOM in test scripts to fake screenshots",
    ),
    VerificationLayer(
        "V6", "packaging_migration_delivery", "Large", "min", (5,),
        "Deterministic offline build/packaging, zero test-stub leakage, DB migration & reversible rollback drill, target OS/container execution",
        "Relying on local machine ad-hoc scripts, skipping rollback rehearsal, or assuming cross-OS equivalence",
    ),
    VerificationLayer(
        "V7", "observability_zeroing", "Large", "min", (6,),
        "Consumer-side real metrics/SLI & alert fire/clear verification, 3-way artifact hash parity, read-only probe & transactional test-data cleanup zeroing",
        "Silent error swallowing, shipping without consumer alert proof, or leaving dirty test data behind",
    ),
)

# Canonical 7-class metadata aligned 1:1 with sulde.advisory.problem_triage.
_PROBLEM_CLASS_META: tuple[tuple[int, str, bool], ...] = (
    (1, "point_defect", False),
    (2, "architecture_topology", True),
    (3, "contract_drift", True),
    (4, "consistency_resilience", True),
    (5, "platform_delivery", False),
    (6, "observability_blindspot", True),
    (7, "cross_cutting_baseline", True),
)
_CLASS_META_BY_INDEX: dict[int, tuple[int, str, bool]] = {
    idx: (idx, key, systemic) for idx, key, systemic in _PROBLEM_CLASS_META
}
_CLASS_INDEX_BY_KEY: dict[str, int] = {
    key: idx for idx, key, _systemic in _PROBLEM_CLASS_META
}

PROBLEM_CLASS_TO_LAYERS: dict[int, tuple[str, ...]] = {
    1: ("V1", "V2"),
    2: ("V1", "V4"),
    3: ("V1", "V3"),
    4: ("V1", "V4"),
    5: ("V1", "V6"),
    6: ("V1", "V7"),
    7: ("V1", "V5"),
}

REQUIRED_FIVE_ARTIFACTS: tuple[str, ...] = (
    "original_acceptance_criteria",
    "coupling_seams_and_v1_v7_matrix",
    "real_git_diff_and_report",
    "s1_worker_fast_receipts",
    "s2_coordinator_joint_receipt",
)

P0_VETO_RULES: tuple[P0VetoRule, ...] = (
    P0VetoRule(
        "fake_mock_for_v3_seam",
        "Using bilateral hand-written fake mocks to self-certify a V3 contract/seam boundary instead of real producer-output to consumer-parse verification.",
    ),
    P0VetoRule(
        "missed_systemic_verification_layer",
        "Omitting any required V3-V7 systemic verification layer triggered by problem triage classes, cross-worker seams, or state/DDL boundaries without an explicit valid pruning basis.",
    ),
    P0VetoRule(
        "tampered_assertion_or_dom_green",
        "Relaxing or deleting pre-existing assertions, or mutating business DOM / test fixtures to fabricate a passing check or screenshot.",
    ),
    P0VetoRule(
        "sensitive_data_or_pii_leak",
        "Leaking secrets, credentials, raw private prompts, or PII into source, logs, reports, or staged artifacts.",
    ),
)

_S3_GATES: tuple[str, ...] = (
    "gate1_pre_execution_contract_audit",
    "gate2_pre_delivery_p0_veto_audit",
)
_COUPLING_SLUG_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")
_VALID_E2E_SURFACES = frozenset({"auto", "ui", "headless"})
_WORKER_SLICE_KEYS = frozenset({"name", "owned_paths", "exports", "consumes"})
_SEAM_DICT_KEYS = frozenset({"name", "producer", "consumer", "kind", "paths"})
_DOC_EXTENSIONS = (".md", ".txt")
_PROTOCOL_PREFIXES = ("spec/", "hooks/")
_CLASS_DIRECT_LAYER: dict[int, str] = {1: "V2", 2: "V4", 3: "V3", 4: "V4", 5: "V6", 6: "V7"}


def reject_forbidden_model_keys(obj: Any, *, context: str = "parameters") -> None:
    """Recursively reject concrete model-selection keys in dicts/lists/tuples."""
    del context
    seen: set[int] = set()
    stack: list[Any] = [obj]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            if id(item) in seen:
                continue
            seen.add(id(item))
            for key, value in item.items():
                if isinstance(key, str) and key.strip().lower() in FORBIDDEN_MODEL_KEYS:
                    raise ValueError(_MODEL_AGNOSTIC_ERROR)
                stack.append(value)
        elif isinstance(item, (list, tuple)):
            if id(item) in seen:
                continue
            seen.add(id(item))
            stack.extend(item)


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _validate_rel_posix_path(value: Any, *, field: str) -> str:
    if type(value) is not str or not value or len(value) > 1024:
        raise ValueError(f"invalid relative POSIX path in {field}")
    if (
        "\\" in value or ":" in value or value.startswith("/")
        or _has_control_chars(value)
        or any(part in ("", ".", "..") for part in value.split("/"))
    ):
        raise ValueError(f"path is not canonical relative POSIX in {field}")
    return value


def _validate_path_sequence(value: Any, *, field: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise ValueError(f"{field} must be a list or tuple of relative POSIX paths")
    return sorted({_validate_rel_posix_path(item, field=field) for item in value})


def _validate_state_pattern(value: Any) -> str:
    if type(value) is not str or not value or len(value) > 1024:
        raise ValueError("invalid state_paths pattern")
    if "\\" in value or ":" in value or value.startswith("/") or _has_control_chars(value):
        raise ValueError("unsafe state_paths pattern")
    stripped = value.rstrip("/")
    if not stripped or any(part in ("", "..") for part in stripped.split("/")):
        raise ValueError("unsafe state_paths pattern")
    return value


def _validate_state_patterns(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise ValueError("state_paths must be a list or tuple of POSIX glob patterns")
    return [_validate_state_pattern(item) for item in value]


def _matches_state_pattern(rel: str, pattern: str) -> bool:
    """Zero-I/O POSIX glob match mirroring sulde.hygiene.upgrade._gmatch."""
    norm = rel.removeprefix("./")
    while norm.startswith("./"):
        norm = norm[2:]
    pat = pattern
    while pat.startswith("./"):
        pat = pat[2:]
    pat = pat.rstrip("/")
    if not pat:
        return False
    if norm == pat or norm.startswith(f"{pat}/") or fnmatchcase(norm, pat):
        return True
    if pat.startswith("**/") and fnmatchcase(norm, pat[3:]):
        return True
    return PurePosixPath(norm).match(pat)


def _validate_token_sequence(value: Any, *, field: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise ValueError(f"{field} must be a list or tuple of non-empty strings")
    tokens: set[str] = set()
    for item in value:
        if type(item) is not str or not item.strip() or _has_control_chars(item):
            raise ValueError(f"invalid token in {field}")
        tokens.add(item.strip())
    return sorted(tokens)


def _validate_problem_classes(problem_classes: Any) -> list[int]:
    if problem_classes is None:
        return []
    if isinstance(problem_classes, (str, bytes)) or not isinstance(problem_classes, (list, tuple)):
        raise ValueError("problem_classes must be a list or tuple of class indices or keys")
    indices: set[int] = set()
    for item in problem_classes:
        if type(item) is int and item in _CLASS_META_BY_INDEX:
            indices.add(item)
        elif type(item) is str and item in _CLASS_INDEX_BY_KEY:
            indices.add(_CLASS_INDEX_BY_KEY[item])
        else:
            raise ValueError("problem_classes items must be int (1..7) or canonical key")
    return sorted(indices)


def _validate_worker_slices(worker_slices: Any) -> list[dict[str, Any]]:
    if worker_slices is None:
        return []
    if isinstance(worker_slices, (str, bytes)) or not isinstance(worker_slices, (list, tuple)):
        raise ValueError("worker_slices must be a list or tuple of slice dicts")
    seen_names: set[str] = set()
    normalized: list[dict[str, Any]] = []
    for raw in worker_slices:
        if type(raw) is not dict:
            raise ValueError("each worker_slice must be a dict")
        reject_forbidden_model_keys(raw, context="worker_slices")
        unknown = set(raw) - _WORKER_SLICE_KEYS
        if unknown:
            raise ValueError(f"unexpected worker_slice key(s): {', '.join(sorted(unknown))}")
        name = raw.get("name")
        if type(name) is not str or not name.strip() or _has_control_chars(name):
            raise ValueError("worker_slice.name must be a non-empty string")
        clean_name = name.strip()
        if clean_name in seen_names:
            raise ValueError(f"duplicate worker_slice name: {clean_name}")
        seen_names.add(clean_name)
        if "owned_paths" not in raw or raw["owned_paths"] is None:
            raise ValueError("worker_slice.owned_paths is required")
        normalized.append({
            "name": clean_name,
            "owned_paths": _validate_path_sequence(raw["owned_paths"], field="worker_slice.owned_paths"),
            "exports": _validate_token_sequence(raw.get("exports"), field="worker_slice.exports"),
            "consumes": _validate_token_sequence(raw.get("consumes"), field="worker_slice.consumes"),
        })
    normalized.sort(key=lambda item: item["name"])
    return normalized


def _validate_optional_text(value: Any, *, field: str, default: str = "") -> str:
    if value is None:
        return default
    if type(value) is not str or _has_control_chars(value):
        raise ValueError(f"{field} must be a string without control characters")
    stripped = value.strip()
    return stripped if stripped else default


def _validate_seams(seams: Any) -> list[dict[str, Any]]:
    if seams is None:
        return []
    if isinstance(seams, (str, bytes)) or not isinstance(seams, (list, tuple)):
        raise ValueError("seams must be a list or tuple of strings or seam dicts")
    normalized: list[dict[str, Any]] = []
    for raw in seams:
        if type(raw) is str:
            if not raw.strip() or _has_control_chars(raw):
                raise ValueError("seam name must be a non-empty string")
            normalized.append({"name": raw.strip(), "producer": "", "consumer": "", "kind": "declared", "paths": []})
        elif type(raw) is dict:
            reject_forbidden_model_keys(raw, context="seams")
            unknown = set(raw) - _SEAM_DICT_KEYS
            if unknown:
                raise ValueError(f"unexpected seam key(s): {', '.join(sorted(unknown))}")
            name = raw.get("name")
            if type(name) is not str or not name.strip() or _has_control_chars(name):
                raise ValueError("seam.name must be a non-empty string")
            normalized.append({
                "name": name.strip(),
                "producer": _validate_optional_text(raw.get("producer"), field="seam.producer"),
                "consumer": _validate_optional_text(raw.get("consumer"), field="seam.consumer"),
                "kind": _validate_optional_text(raw.get("kind"), field="seam.kind", default="declared"),
                "paths": _validate_path_sequence(raw.get("paths"), field="seam.paths"),
            })
        else:
            raise ValueError("seam entries must be non-empty strings or dicts")
    return normalized


def _validate_coupling(coupling: Any) -> tuple[str | None, str | None]:
    if coupling is None:
        return None, None
    if type(coupling) is not str:
        raise ValueError("coupling must be None, 'none', 'seam', or 'seam:<slug>'")
    if coupling in {"none", "seam"}:
        return coupling, None
    if coupling.startswith("seam:"):
        slug = coupling[5:]
        if slug and _COUPLING_SLUG_RE.fullmatch(slug):
            return "seam", slug
        raise ValueError("coupling 'seam:<slug>' requires a valid non-empty slug")
    raise ValueError("coupling must be None, 'none', 'seam', or 'seam:<slug>'")


def _paths_overlap(left: str, right: str) -> bool:
    return left == right or right.startswith(left + "/") or left.startswith(right + "/")


def _pair_path_overlaps(left_paths: list[str], right_paths: list[str]) -> list[str]:
    overlaps = {
        path
        for lp in left_paths
        for rp in right_paths
        if _paths_overlap(lp, rp)
        for path in (lp, rp)
    }
    return sorted(overlaps)


def _collect_required_seams(
    explicit_seams: list[dict[str, Any]],
    coupling_slug: str | None,
    slices: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = list(explicit_seams)
    if coupling_slug is not None:
        collected.append({"name": coupling_slug, "kind": "declared_coupling_seam", "producer": "", "consumer": "", "paths": []})
    for idx, left in enumerate(slices):
        for right in slices[idx + 1:]:
            overlaps = _pair_path_overlaps(left["owned_paths"], right["owned_paths"])
            if overlaps:
                collected.append({
                    "name": f"owned_path_overlap:{left['name']}:{right['name']}",
                    "kind": "owned_path_overlap",
                    "producer": left["name"],
                    "consumer": right["name"],
                    "paths": overlaps,
                })
    for producer in slices:
        exported = set(producer["exports"])
        if not exported:
            continue
        for consumer in slices:
            if consumer["name"] == producer["name"]:
                continue
            for token in sorted(exported & set(consumer["consumes"])):
                collected.append({
                    "name": f"export_consume:{token}",
                    "kind": "export_consume",
                    "producer": producer["name"],
                    "consumer": consumer["name"],
                    "paths": [],
                })
    deduped = {
        (s["name"], s["kind"], s["producer"], s["consumer"], tuple(s["paths"])): s
        for s in collected
    }
    return [deduped[key] for key in sorted(deduped)]


def _route_layers(
    norm_classes: list[int],
    norm_changed: list[str],
    *,
    readonly_audit: bool,
    e2e_surface: str,
    coupling_mode: str,
    effective_state_hits: list[str],
    upgrade_boundary_stale: bool,
) -> tuple[dict[str, list[str]], bool]:
    reasons: dict[str, list[str]] = {}

    def _add(layer_id: str, reason: str) -> None:
        bucket = reasons.setdefault(layer_id, [])
        if reason not in bucket:
            bucket.append(reason)

    _add("V1", "universal_static_baseline")
    if readonly_audit is True:
        _add("V3", "readonly_audit_contract_cross_check")
        return reasons, False

    for idx in norm_classes:
        _i, cls_key, _sys = _CLASS_META_BY_INDEX[idx]
        if idx in _CLASS_DIRECT_LAYER:
            _add(_CLASS_DIRECT_LAYER[idx], f"problem_class:{idx}:{cls_key}")
        elif e2e_surface in {"auto", "ui"}:
            _add("V5", f"problem_class:7:{cls_key}")
        else:
            _add("V3", "headless_cross_cutting_baseline_requires_contract_seam")

    if any(p.startswith(_PROTOCOL_PREFIXES) for p in norm_changed):
        _add("V3", "protocol_or_hook_boundary_change")
    if any(not p.lower().endswith(_DOC_EXTENSIONS) for p in norm_changed):
        _add("V2", "executable_code_change_requires_unit_coverage")

    is_doc_only = (
        bool(norm_changed)
        and all(p.lower().endswith(_DOC_EXTENSIONS) and not p.startswith(_PROTOCOL_PREFIXES) for p in norm_changed)
        and not norm_classes
        and coupling_mode == "none"
        and not effective_state_hits
        and not upgrade_boundary_stale
    )

    if coupling_mode == "seam":
        _add("V3", "cross_worker_seam_contract_verification")
    if effective_state_hits:
        _add("V4", "persistent_state_or_ddl_consistency_escalation")
        _add("V6", "persistent_state_or_ddl_migration_rollback_escalation")
    if upgrade_boundary_stale is True:
        _add("V4", "upgrade_boundary_stale_conservative_escalation")
        _add("V6", "upgrade_boundary_stale_conservative_escalation")
    return reasons, is_doc_only


def _build_pruned_layers(
    reasons: dict[str, list[str]],
    *,
    readonly_audit: bool,
    is_doc_only: bool,
    norm_classes: list[int],
    e2e_surface: str,
) -> list[dict[str, str]]:
    default_reasons = {
        "V2": "documentation_only_no_runtime_defect" if is_doc_only else "not_triggered_by_selected_problem_classes",
        "V3": "no_cross_component_contract_or_worker_seam",
        "V4": "no_topology_consistency_or_state_boundary_trigger",
        "V5": "headless_cross_cutting_no_ui_viewport" if (7 in norm_classes and e2e_surface == "headless") else "no_cross_cutting_e2e_or_viewport_trigger",
        "V6": "no_platform_packaging_or_migration_trigger",
        "V7": "no_observability_sli_or_live_zeroing_trigger",
    }
    return [
        {
            "layer": spec.layer,
            "key": spec.key,
            "size": spec.size,
            "reason": "readonly_audit_skips_heavy_or_mutating_verification" if readonly_audit else default_reasons[spec.layer],
        }
        for spec in VERIFICATION_LAYERS
        if spec.layer not in reasons
    ]


def _build_stage_plan(
    required_layers: list[str],
    *,
    coupling_mode: str,
    norm_slices: list[dict[str, Any]],
    required_seams: list[dict[str, Any]],
) -> dict[str, Any]:
    s1_layers = [lid for lid in required_layers if lid in ("V1", "V2")]
    s2_layers = [lid for lid in required_layers if lid in ("V3", "V4", "V5", "V6", "V7")]
    return {
        "S1": {
            "stage_name": "worker_local_fast_checks",
            "scope": "worker_isolated_small_only",
            "allowed_sizes": ["Small"],
            "layers": s1_layers,
            "forbidden_layers_in_parallel": ["V5", "V6", "V7"],
            "worker_slices": norm_slices,
        },
        "S2": {
            "stage_name": "coordinator_joint_seam_checks",
            "scope": "coordinator_post_merge_single_pass",
            "coupling_mode": coupling_mode,
            "layers": s2_layers,
            "required_seams": required_seams,
            "prune_joint_seam_run": bool(coupling_mode == "none" and not s2_layers),
            "runs_once_after_merge": True,
        },
        "S3": {
            "stage_name": "independent_clean_context_audit",
            "scope": "read_only_clean_context_auditor",
            "auditor_distinct_from_author_and_coordinator": True,
            "read_only": True,
            "context_isolation": "clean_context_five_artifacts_only",
            "model_selection_owner": MODEL_SELECTION_OWNER,
            "required_five_artifacts": list(REQUIRED_FIVE_ARTIFACTS),
            "gates": list(_S3_GATES),
            "p0_veto_rules": [{"key": rule.key, "rule": rule.rule} for rule in P0_VETO_RULES],
            "veto_ownership": "independent_review_and_human_acceptance_only",
            "execution_authority": "none_advisory_v1",
        },
    }


def plan_verification_taxonomy(
    problem_classes: list[int | str] | tuple[int | str, ...] | None = None,
    *,
    readonly_audit: bool = False,
    worker_slices: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
    seams: list[str | dict[str, Any]] | tuple[str | dict[str, Any], ...] | None = None,
    coupling: str | None = None,
    changed_paths: list[str] | tuple[str, ...] | None = None,
    state_paths: list[str] | tuple[str, ...] | None = None,
    upgrade_boundary_hits: list[str] | tuple[str, ...] | None = None,
    upgrade_boundary_stale: bool = False,
    e2e_surface: str = "auto",
    **extra: Any,
) -> dict[str, Any]:
    """Deterministically plan V1-V7 required/pruned layers and S1/S2/S3 stages."""
    reject_forbidden_model_keys(extra, context="plan_verification_taxonomy")
    if extra:
        raise ValueError(f"unexpected argument(s): {', '.join(sorted(extra))}")
    reject_forbidden_model_keys(
        {
            "problem_classes": problem_classes, "worker_slices": worker_slices,
            "seams": seams, "changed_paths": changed_paths,
            "state_paths": state_paths, "upgrade_boundary_hits": upgrade_boundary_hits,
        },
        context="plan_verification_taxonomy",
    )
    if type(readonly_audit) is not bool:
        raise ValueError("readonly_audit must be an explicit boolean")
    if type(upgrade_boundary_stale) is not bool:
        raise ValueError("upgrade_boundary_stale must be an explicit boolean")
    if type(e2e_surface) is not str or e2e_surface not in _VALID_E2E_SURFACES:
        raise ValueError("e2e_surface must be one of 'auto', 'ui', 'headless'")

    norm_classes = _validate_problem_classes(problem_classes)
    norm_slices = _validate_worker_slices(worker_slices)
    norm_seams = _validate_seams(seams)
    coupling_tag, coupling_slug = _validate_coupling(coupling)
    norm_changed = _validate_path_sequence(changed_paths, field="changed_paths")
    norm_upgrade_hits = _validate_path_sequence(upgrade_boundary_hits, field="upgrade_boundary_hits")
    norm_state_patterns = _validate_state_patterns(state_paths)

    required_seams = _collect_required_seams(norm_seams, coupling_slug, norm_slices)
    if coupling_tag == "none" and required_seams:
        raise ValueError("coupling='none' contradicts declared seams or cross-worker intersections")
    coupling_mode = "seam" if (coupling_tag == "seam" or bool(required_seams)) else "none"
    effective_state_hits = sorted(
        set(norm_upgrade_hits)
        | {p for p in norm_changed if any(_matches_state_pattern(p, pat) for pat in norm_state_patterns)}
    )

    reasons, is_doc_only = _route_layers(
        norm_classes, norm_changed,
        readonly_audit=readonly_audit, e2e_surface=e2e_surface,
        coupling_mode=coupling_mode, effective_state_hits=effective_state_hits,
        upgrade_boundary_stale=upgrade_boundary_stale,
    )
    required_layers = [lid for lid in LAYER_IDS if lid in reasons]
    required_layer_details = [
        {
            "layer": spec.layer, "key": spec.key, "size": spec.size,
            "latency_hint": spec.latency_hint, "reasons": list(reasons[spec.layer]),
            "forbidden_shortcut": spec.forbidden_shortcut,
        }
        for spec in VERIFICATION_LAYERS
        if spec.layer in reasons
    ]
    pruned_layers = _build_pruned_layers(
        reasons, readonly_audit=readonly_audit, is_doc_only=is_doc_only,
        norm_classes=norm_classes, e2e_surface=e2e_surface,
    )
    return {
        "schema": SCHEMA,
        "spec": SPEC_PATH,
        "business_authority": False,
        "execution_started": False,
        "execution_authority": "none_advisory_v1",
        "model_coupling": "none_external_only",
        "readonly_audit": readonly_audit,
        "e2e_surface": e2e_surface,
        "problem_classes": [
            {"index": idx, "key": key, "systemic": systemic}
            for idx, key, systemic in (_CLASS_META_BY_INDEX[i] for i in norm_classes)
        ],
        "coupling_mode": coupling_mode,
        "state_boundary_hits": effective_state_hits,
        "required_layers": required_layers,
        "required_layer_details": required_layer_details,
        "pruned_layers": pruned_layers,
        "stage_plan": _build_stage_plan(
            required_layers, coupling_mode=coupling_mode,
            norm_slices=norm_slices, required_seams=required_seams,
        ),
    }


def extract_plan_taxonomy_options(
    params: dict[str, Any],
) -> tuple[bool, dict[str, Any], list[str] | None]:
    """Validate verification_plan params fail-closed and return (enabled, opts, changed_paths)."""
    if type(params) is not dict:
        raise ValueError("parameters must be a dict")
    reject_forbidden_model_keys(params, context="verification_plan")
    if "verification_taxonomy" in params:
        raise ValueError("verification_taxonomy cannot be supplied by caller")
    taxonomy_flag = params.get("taxonomy") if "taxonomy" in params else None
    if "taxonomy" in params and type(taxonomy_flag) is not bool:
        raise ValueError("taxonomy must be an explicit boolean")
    if "readonly_audit" in params and type(params["readonly_audit"]) is not bool:
        raise ValueError("readonly_audit must be an explicit boolean")
    changed_paths = (
        _validate_path_sequence(params["changed_paths"], field="changed_paths")
        if ("changed_paths" in params and params["changed_paths"] is not None)
        else None
    )
    has_explicit = (
        params.get("problem_classes") is not None
        or params.get("seams") is not None
        or params.get("worker_slices") is not None
        or params.get("coupling") is not None
        or params.get("readonly_audit") is True
        or ("e2e_surface" in params and params["e2e_surface"] != "auto")
    )
    if taxonomy_flag is False and has_explicit:
        raise ValueError("taxonomy=False conflicts with explicit verification taxonomy options")
    enabled = bool(taxonomy_flag is True or (taxonomy_flag is None and has_explicit))
    opts = {
        "problem_classes": params.get("problem_classes"),
        "readonly_audit": bool(params.get("readonly_audit", False)),
        "worker_slices": params.get("worker_slices"),
        "seams": params.get("seams"),
        "coupling": params.get("coupling"),
        "e2e_surface": params["e2e_surface"] if "e2e_surface" in params else "auto",
    }
    return enabled, opts, changed_paths


def render_compact_cue(assessment: Any) -> str:
    """Render a compact (<= 92 chars), zero-I/O verification-layer cue for triage hints."""
    if assessment is None:
        return ""
    if isinstance(assessment, dict):
        should_emit = bool(assessment.get("should_emit"))
        stage = str(assessment.get("stage") or "")
        raw_classes = assessment.get("candidate_classes") or ()
    else:
        should_emit = bool(getattr(assessment, "should_emit", False))
        stage = str(getattr(assessment, "stage", "") or "")
        raw_classes = getattr(assessment, "candidate_classes", ()) or ()
    if not should_emit:
        return ""
    if stage == "readonly_rca":
        cue = "验证分层：只读审V1+V3（剪重型/改态层）；禁假Mock充V3，S3五件套独立审，零模型绑定。"
    else:
        valid_classes = sorted({
            idx for idx in raw_classes
            if type(idx) is int and idx in PROBLEM_CLASS_TO_LAYERS
        })
        if valid_classes:
            selected_set = {"V1", *(lid for idx in valid_classes for lid in PROBLEM_CLASS_TO_LAYERS[idx])}
            layers_str = "+".join(lid for lid in LAYER_IDS if lid in selected_set)
            if 7 in valid_classes:
                cue = f"验证分层：{layers_str}（无UI可headless剪V5保V3）；S1仅V1+V2，S2跑V3-V7，禁假Mock充V3，S3五件套。"
            else:
                cue = f"验证分层：{layers_str}（其余按定性剪枝）；S1仅V1+V2，S2合流跑V3-V7，禁假Mock充V3，S3五件套。"
        else:
            cue = "验证分层：V1底线+按7类选V2-V7与剪枝；S1仅V1+V2，S2合流跑V3-V7，禁假Mock充V3，S3五件套。"
    return cue if len(cue) <= MAX_COMPACT_CUE_CHARS else cue[: MAX_COMPACT_CUE_CHARS - 1] + "…"


def taxonomy_reference_line() -> str:
    """Single-line verification taxonomy summary consumed by execution_method projections."""
    return (
        "验证分层与流水线（spec/verification-taxonomy.md，sulde-verification-taxonomy-v1）："
        "V1为全任务静态底线，7类定性对偶映射V2–V7并按任务剪枝（只读审V1+V3，无UI横切可headless剪V5保V3，"
        "持久化/DDL/边界陈旧自动升格V4+V6）；并发Worker S1仅跑Small(V1+V2)，S2合流统一跑1次V3–V7，"
        "S3由独立只读干净上下文五件套审计（模型由外部宿主指定，Sulde零模型耦合）；"
        "假Mock充V3、漏跑系统层、删改断言/改DOM凑绿、PII泄漏均构成独立审查P0否决。"
    )
