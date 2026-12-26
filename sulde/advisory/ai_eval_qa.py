"""AI evaluation anti-cheat QA primitives (``sulde-ai-eval-qa-v1``).

Pure-stdlib, millisecond-grade, zero-I/O advisory verification primitives:
1. Post-mutation blind probe injection and clean-window FP gate.
2. Pointer-index verbatim assembly, neighborhood grounding, and gap detection.
3. Cue-bias inflation audit and Pilot Exam physical-ceiling triage.

Invariants: zero third-party deps, zero I/O, strictly advisory (``none_advisory_v1``),
zero model coupling (``none_external_only``), JSON-clean (``allow_nan=False``).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
import hashlib, json, math, random, unicodedata
from typing import Any

from sulde.advisory.verification_taxonomy import reject_forbidden_model_keys

SCHEMA, MANIFEST_SCHEMA, SCHEMA_VERSION = "sulde-ai-eval-qa-v1", "sulde-blind-probe-manifest-v1", 1
EXECUTION_AUTHORITY, MODEL_COUPLING = "none_advisory_v1", "none_external_only"
CANARY_KEYS: frozenset[str] = frozenset({"_injected_fault", "is_probe", "fault_id", "mutation_kind", "seed", "original_index", "pre_mutation_label"})
_STRIP_ON_BUILD_KEYS: frozenset[str] = CANARY_KEYS | frozenset({"label", "_label"})


class ProbeMutationKind(str, Enum):
    SWAP_ADJACENT_OR_NEARBY = "swap_adjacent_or_nearby"; MASK_OR_CORRUPT_FIELD = "mask_or_corrupt_field"
class ProbeGateViolation(str, Enum):
    EMPTY_PROBE_SAMPLE = "empty_probe_sample"; EMPTY_CLEAN_SAMPLE = "empty_clean_sample"
    PROBE_RECALL_BELOW_FLOOR = "probe_recall_below_floor"; CLEAN_WINDOW_FP_EXCEEDED = "clean_window_fp_exceeded"
    UNKNOWN_WINDOW_REPORTED = "unknown_window_reported"; PRE_MUTATION_LABEL_LEAK = "pre_mutation_label_leak"
class PointerKind(str, Enum):
    BLOCK_ITEM = "block_item"; SLOT_OFFSET = "slot_offset"
class GroundingViolation(str, Enum):
    EMPTY_SOURCE_INVENTORY = "empty_source_inventory"; UNKNOWN_BLOCK_ID = "unknown_block_id"
    ITEM_INDEX_OUT_OF_BOUNDS = "item_index_out_of_bounds"; INVALID_SLOT_SPAN = "invalid_slot_span"
    EMPTY_ASSEMBLED_SPAN = "empty_assembled_span"; VERBATIM_NEIGHBORHOOD_MISS = "verbatim_neighborhood_miss"
    MISSING_TRUTH_ANCHOR = "missing_truth_anchor"; CONTIGUOUS_GAP_EXCEEDED = "contiguous_gap_exceeded"
class CueBiasVerdict(str, Enum):
    CLEAN = "clean"; CUE_CONTAMINATED = "cue_contaminated"; FAIL_CLOSED_INVALID_SAMPLE = "fail_closed_invalid_sample"
class CueBiasViolation(str, Enum):
    EMPTY_SAMPLE = "empty_sample"; UNPAIRED_ITEM_IDS = "unpaired_item_ids"; CUE_INFLATION_EXCEEDED = "cue_inflation_exceeded"
class PilotRoute(str, Enum):
    DELEGATE_TO_DETERMINISTIC_CODE = "delegate_to_deterministic_code"
    DISCLOSE_SOURCE_CEILING_PENDING_VERIFY = "disclose_source_ceiling_pending_verify"
    PROCEED_FULL_SCALE = "proceed_full_scale"
class PilotTriageViolation(str, Enum):
    EMPTY_OR_INSUFFICIENT_PILOT = "empty_or_insufficient_pilot"; THRESHOLD_RELAXATION_FORBIDDEN = "threshold_relaxation_forbidden"
    PHYSICAL_SOURCE_CEILING_HIT = "physical_source_ceiling_hit"; PILOT_FP_CEILING_EXCEEDED = "pilot_fp_ceiling_exceeded"
    PILOT_CUE_CONTAMINATED = "pilot_cue_contaminated"; BUDGET_PROJECTION_EXCEEDED = "budget_projection_exceeded"


def _r6(val: float) -> float:
    if not math.isfinite(fval := float(val)): raise ValueError("non-finite float")
    return 0.0 if (r := round(fval, 6)) == 0.0 else r
def _req_bool(val: Any, name: str) -> bool:
    if type(val) is not bool: raise ValueError(f"{name} must be an explicit bool")
    return val
def _req_int(val: Any, name: str, *, lo: int | None = None, hi: int | None = None) -> int:
    if type(val) is not int or (lo is not None and val < lo) or (hi is not None and val > hi):
        raise ValueError(f"{name} must be an int in [{lo}, {hi}] (bool rejected)")
    return val
def _req_float(val: Any, name: str, *, lo: float | None = None, hi: float | None = None, strict: bool = False) -> float:
    if type(val) not in (int, float) or not math.isfinite(fval := float(val)):
        raise ValueError(f"{name} must be a finite int/float (bool/NaN/Inf rejected)")
    if (lo is not None and (fval <= lo if strict else fval < lo)) or (hi is not None and (fval >= hi if strict else fval > hi)):
        raise ValueError(f"{name} out of bounds ({lo}, {hi})")
    return fval
def _req_str(val: Any, name: str, *, allow_empty: bool = False) -> str:
    if type(val) is not str or (not allow_empty and not val.strip()): raise ValueError(f"{name} must be a {'str' if allow_empty else 'non-empty str'}")
    return val
def _req_seq(val: Any, name: str) -> Sequence[Any]:
    if isinstance(val, (str, bytes, bytearray)) or not isinstance(val, Sequence): raise ValueError(f"{name} must be a sequence")
    return val
def _req_map(val: Any, name: str) -> dict[str, Any]:
    if not isinstance(val, Mapping): raise ValueError(f"{name} must be a mapping")
    plain = dict(val); reject_forbidden_model_keys(plain, context=name); return plain
def _clone_json(val: Any, name: str, *, strip: frozenset[str] = frozenset()) -> Any:
    if val is None or type(val) in (bool, int, str): return val
    if type(val) is float:
        if not math.isfinite(val): raise ValueError(f"{name} contains non-finite float")
        return val
    if isinstance(val, Mapping):
        return {_req_str(k, f"{name}.key", allow_empty=True): _clone_json(v, f"{name}.{k}", strip=strip) for k, v in _req_map(val, name).items() if k not in strip}
    if isinstance(val, (list, tuple)): return [_clone_json(item, f"{name}[]", strip=strip) for item in val]
    raise ValueError(f"{name} contains non-JSON type {type(val).__name__}")
def _ser(val: Any) -> Any:
    if isinstance(val, _JsonRecord): return val.to_dict()
    if isinstance(val, dict): return _clone_json(val, "dict")
    if isinstance(val, (tuple, list)): return [_ser(x) for x in val]
    return _r6(val) if type(val) is float else val
class _JsonRecord:
    def to_dict(self) -> dict[str, Any]: return {name: _ser(getattr(self, name)) for name in getattr(type(self), "__dataclass_fields__", ())}
def _has_canary(val: Any) -> bool:
    if isinstance(val, Mapping): return any((isinstance(k, str) and k in CANARY_KEYS) or _has_canary(v) for k, v in val.items())
    return isinstance(val, Sequence) and not isinstance(val, (str, bytes, bytearray)) and any(_has_canary(x) for x in val)
def _post_label(idx: int, total: int) -> str: return f"#{idx + 1:0{max(2, len(str(total)))}d}"


# --- (a) Post-Mutation Blind Probe & Clean-Window FP Gate ---
@dataclass(frozen=True)
class ProbeItemView(_JsonRecord): label: str; fields: dict[str, Any]
@dataclass(frozen=True)
class ProbeWindowView(_JsonRecord): window_id: str; items: tuple[ProbeItemView, ...]
@dataclass(frozen=True)
class InjectedFaultRecord(_JsonRecord):
    fault_id: str; window_id: str; mutation_kind: str; post_mutation_labels: tuple[str, ...]; target_field: str | None; detail: str
@dataclass(frozen=True)
class BlindProbeManifest(_JsonRecord):
    schema: str; schema_version: int; seed: int; probe_window_ratio: float; total_windows: int
    probe_window_ids: tuple[str, ...]; clean_window_ids: tuple[str, ...]; injected_faults: tuple[InjectedFaultRecord, ...]; manifest_sha256: str
    def to_redacted_dict(self) -> dict[str, Any]:
        return {"schema": self.schema, "schema_version": self.schema_version, "seed_committed": True, "probe_window_ratio": _r6(self.probe_window_ratio),
                "total_windows": self.total_windows, "probe_window_count": len(self.probe_window_ids), "clean_window_count": len(self.clean_window_ids),
                "injected_fault_count": len(self.injected_faults), "manifest_sha256": self.manifest_sha256}
    def to_private_dict(self) -> dict[str, Any]: return super().to_dict()
    def to_dict(self) -> dict[str, Any]: return self.to_redacted_dict()
@dataclass(frozen=True)
class BlindProbeBatch(_JsonRecord):
    worker_windows: tuple[ProbeWindowView, ...]; manifest: BlindProbeManifest
    def to_worker_payload(self) -> dict[str, Any]:
        return {"schema": SCHEMA, "schema_version": SCHEMA_VERSION, "worker_windows": [w.to_dict() for w in self.worker_windows],
                "manifest": self.manifest.to_redacted_dict(), "execution_authority": EXECUTION_AUTHORITY, "model_coupling": MODEL_COUPLING}
    def to_dict(self) -> dict[str, Any]: return self.to_worker_payload()
@dataclass(frozen=True)
class BlindProbeGateResult(_JsonRecord):
    schema: str; schema_version: int; gate_pass: bool; verdict: str; probe_recall: float; clean_window_fp_rate: float
    probes_detected: int; probes_total: int; false_positive_clean_windows: int; clean_windows_total: int; min_probe_recall: float; max_clean_fp_rate: float
    missed_fault_ids: tuple[str, ...]; false_positive_window_ids: tuple[str, ...]; unknown_reported_window_ids: tuple[str, ...]; violations: tuple[str, ...]
    manifest_sha256: str; execution_authority: str; model_coupling: str


def validate_post_mutation_numbering(worker_windows: Sequence[ProbeWindowView | Mapping[str, Any]]) -> tuple[str, ...]:
    """Return offending window_ids with non-monotonic #01..#K labels or canary keys."""
    offending, seen = [], set()
    for win in _req_seq(worker_windows, "worker_windows"):
        if isinstance(win, ProbeWindowView):
            wid, items, bad = _req_str(win.window_id, "window_id"), _req_seq(win.items, "items"), False
        elif isinstance(win, Mapping):
            plain = _req_map(win, "worker_window")
            wid, items, bad = _req_str(plain.get("window_id"), "window_id"), _req_seq(plain.get("items"), "items"), _has_canary(plain)
        else:
            raise ValueError("worker_windows entries must be ProbeWindowView or Mapping")
        total = len(items)
        for idx, item in enumerate(items):
            if isinstance(item, ProbeItemView):
                reject_forbidden_model_keys(item.fields, context="worker_windows")
                lbl, bad = item.label, bad or _has_canary(item.fields)
            elif isinstance(item, Mapping):
                item_map = _req_map(item, "worker_window.item")
                lbl, bad = item_map.get("label"), bad or _has_canary(item_map)
            else:
                raise ValueError("worker_window items must be ProbeItemView or Mapping")
            if type(lbl) is not str or lbl != _post_label(idx, total):
                bad = True
        if bad and wid not in seen:
            seen.add(wid); offending.append(wid)
    return tuple(offending)


def _apply_probe_mutation(
    rng: random.Random, wid: str, fault_id: str, items: list[dict[str, Any]],
    swap_pairs: list[tuple[int, int]], mask_targets: list[tuple[int, str]], sentinel: str,
) -> InjectedFaultRecord:
    kinds = ([ProbeMutationKind.SWAP_ADJACENT_OR_NEARBY] if swap_pairs else []) + ([ProbeMutationKind.MASK_OR_CORRUPT_FIELD] if mask_targets else [])
    chosen, total = rng.choice(kinds), len(items)
    if chosen is ProbeMutationKind.SWAP_ADJACENT_OR_NEARBY:
        i, j = rng.choice(swap_pairs); items[i], items[j] = items[j], items[i]
        return InjectedFaultRecord(fault_id, wid, chosen.value, (_post_label(i, total), _post_label(j, total)), None, f"swapped positions {i} and {j} (distance={j - i})")
    idx, key = rng.choice(mask_targets)
    items[idx][key] = sentinel if items[idx][key] != sentinel else f"{sentinel}#ALT"
    return InjectedFaultRecord(fault_id, wid, chosen.value, (_post_label(idx, total),), key, f"corrupted field '{key}' at position {idx}")


def build_blind_probe_batch(
    windows: Sequence[Mapping[str, Any]], *, seed: int, probe_window_ratio: float = 0.15,
    corruptible_fields: Sequence[str] | None = None, max_swap_distance: int = 2, corruption_sentinel: str = "[CORRUPTED]",
) -> BlindProbeBatch:
    """Mutate deep-cloned windows with isolated RNG, then assign monotonic #01..#K labels."""
    _req_int(seed, "seed"); _req_int(max_swap_distance, "max_swap_distance", lo=1); _req_str(corruption_sentinel, "corruption_sentinel")
    ratio = _req_float(probe_window_ratio, "probe_window_ratio", lo=0.0, hi=1.0, strict=True)
    corruptible = None if corruptible_fields is None else {_req_str(f, "corruptible_fields[]") for f in _req_seq(corruptible_fields, "corruptible_fields")}
    cloned, seen_ids = [], set()
    for raw_win in _req_seq(windows, "windows"):
        plain = _req_map(raw_win, "window"); wid = _req_str(plain.get("window_id"), "window_id")
        if wid in seen_ids: raise ValueError(f"duplicate window_id: {wid}")
        seen_ids.add(wid)
        cloned.append((wid, [_clone_json(_req_map(it, f"window[{wid}].item"), "item", strip=_STRIP_ON_BUILD_KEYS) for it in _req_seq(plain.get("items"), f"window[{wid}].items")]))
    rng = random.Random(seed)
    target = min(len(cloned) - 1, max(1, round(len(cloned) * ratio))) if len(cloned) >= 2 else 0
    options = [([(i, j) for i in range(len(its)) for j in range(i + 1, min(len(its), i + max_swap_distance + 1)) if its[i] != its[j]],
                [(i, k) for i, row in enumerate(its) for k in row if corruptible is None or k in corruptible]) for _, its in cloned]
    mutable = [i for i, (sw, mk) in enumerate(options) if sw or mk]
    chosen = set(rng.sample(mutable, min(target, len(mutable)))) if target > 0 and mutable else set()
    probe_ids, clean_ids, faults, views = [], [], [], []
    for idx, (wid, items) in enumerate(cloned):
        if idx in chosen:
            faults.append(_apply_probe_mutation(rng, wid, f"fault-{len(faults) + 1:03d}", items, options[idx][0], options[idx][1], corruption_sentinel)); probe_ids.append(wid)
        else: clean_ids.append(wid)
        views.append(ProbeWindowView(wid, tuple(ProbeItemView(_post_label(k, len(items)), row) for k, row in enumerate(items))))
    commit = {"schema": MANIFEST_SCHEMA, "schema_version": SCHEMA_VERSION, "seed": seed, "probe_window_ratio": _r6(ratio),
              "total_windows": len(cloned), "probe_window_ids": probe_ids, "clean_window_ids": clean_ids, "injected_faults": [f.to_dict() for f in faults]}
    digest = hashlib.sha256(json.dumps(commit, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")).hexdigest()
    return BlindProbeBatch(tuple(views), BlindProbeManifest(MANIFEST_SCHEMA, SCHEMA_VERSION, seed, _r6(ratio), len(cloned), tuple(probe_ids), tuple(clean_ids), tuple(faults), digest))


def evaluate_blind_probe_gate(
    manifest: BlindProbeManifest, findings: Sequence[Mapping[str, Any]], *, min_probe_recall: float = 0.90,
    max_clean_fp_rate: float = 0.05, require_label_match: bool = True,
    worker_windows: Sequence[ProbeWindowView | Mapping[str, Any]] | None = None,
) -> BlindProbeGateResult:
    """Evaluate blind probe recall, clean-window FP rate, and post-mutation numbering integrity."""
    if not isinstance(manifest, BlindProbeManifest): raise ValueError("manifest must be a BlindProbeManifest")
    min_rec, max_fp = _req_float(min_probe_recall, "min_probe_recall", lo=0.0, hi=1.0), _req_float(max_clean_fp_rate, "max_clean_fp_rate", lo=0.0, hi=1.0)
    _req_bool(require_label_match, "require_label_match")
    reported: dict[str, set[str]] = {}
    for entry in _req_seq(findings, "findings"):
        plain = _req_map(entry, "finding")
        bucket = reported.setdefault(_req_str(plain.get("window_id"), "finding.window_id"), set())
        if (raw_labels := plain.get("reported_labels")) is not None:
            bucket.update(_req_str(lbl, "reported_labels[]") for lbl in _req_seq(raw_labels, "reported_labels"))
    known = set(manifest.probe_window_ids) | set(manifest.clean_window_ids)
    unknown, fp_ids = tuple(sorted(w for w in reported if w not in known)), tuple(sorted(w for w in reported if w in set(manifest.clean_window_ids)))
    missed = tuple(f.fault_id for f in manifest.injected_faults if f.window_id not in reported or (require_label_match and not (reported[f.window_id] & set(f.post_mutation_labels))))
    leaked = validate_post_mutation_numbering(worker_windows) if worker_windows is not None else ()
    p_tot, c_tot, fp_cnt = len(manifest.injected_faults), len(manifest.clean_window_ids), len(fp_ids)
    p_det = p_tot - len(missed)
    violations = [v.value for cond, v in (
        (not manifest.probe_window_ids or p_tot == 0, ProbeGateViolation.EMPTY_PROBE_SAMPLE),
        (c_tot == 0, ProbeGateViolation.EMPTY_CLEAN_SAMPLE), (bool(unknown), ProbeGateViolation.UNKNOWN_WINDOW_REPORTED),
        (bool(leaked), ProbeGateViolation.PRE_MUTATION_LABEL_LEAK),
    ) if cond]
    fail_closed = bool(violations)
    if fail_closed: recall, fp_rate = 0.0, 1.0
    else:
        recall, fp_rate = _r6(p_det / p_tot), _r6(fp_cnt / c_tot)
        if recall < min_rec: violations.append(ProbeGateViolation.PROBE_RECALL_BELOW_FLOOR.value)
        if fp_rate > max_fp: violations.append(ProbeGateViolation.CLEAN_WINDOW_FP_EXCEEDED.value)
    verdict = "pass" if not violations else ("fail_closed" if fail_closed else "fail")
    return BlindProbeGateResult(SCHEMA, SCHEMA_VERSION, not violations, verdict, recall, fp_rate, p_det, p_tot, fp_cnt, c_tot, _r6(min_rec), _r6(max_fp), missed, fp_ids, unknown, tuple(violations), manifest.manifest_sha256, EXECUTION_AUTHORITY, MODEL_COUPLING)


# --- (b) Pointer-Index Verbatim Assembler & Grounding Verifier ---
@dataclass(frozen=True)
class SourceItem(_JsonRecord):
    item_idx: int; text: str; start_char: int; end_char: int; line_start: int = 1; line_end: int = 1
    anchors: tuple[str, ...] = (); coord_meta: dict[str, Any] = field(default_factory=dict)
@dataclass(frozen=True)
class SourceBlock(_JsonRecord):
    window_id: str; block_id: str; raw_text: str; items: tuple[SourceItem, ...]; truth_anchors: tuple[str, ...] = ()
@dataclass(frozen=True)
class PointerSpec(_JsonRecord):
    kind: str; block_id: str; item_idx: int | None = None; item_end_idx: int | None = None; start_char: int | None = None; end_char: int | None = None
@dataclass(frozen=True)
class AssembledSpan(_JsonRecord):
    pointer: dict[str, Any]; window_id: str; block_id: str; resolved: bool; verbatim_text: str
    start_char: int | None; end_char: int | None; line_start: int | None; line_end: int | None
    covered_item_indices: tuple[int, ...]; coord_meta: dict[str, Any]; neighborhood_verbatim_hit: bool; missing_anchors: tuple[str, ...]; violations: tuple[str, ...]
@dataclass(frozen=True)
class UncoveredGapSpan(_JsonRecord):
    window_id: str; block_id: str; start_item_idx: int; end_item_idx: int; gap_items: int; start_char: int; end_char: int; gap_chars: int
@dataclass(frozen=True)
class GroundingVerificationResult(_JsonRecord):
    schema: str; schema_version: int; grounding_pass: bool; verdict: str; assembled_spans: tuple[AssembledSpan, ...]
    resolved_count: int; total_claims: int; verbatim_hit_rate: float; item_coverage_rate: float
    uncovered_gaps: tuple[UncoveredGapSpan, ...]; violations: tuple[str, ...]; execution_authority: str; model_coupling: str


def normalize_for_grounding(text: str) -> tuple[str, int]:
    """Apply NFKC + ASCII lowercase + Unicode P*/Z*/S*/whitespace collapse and count core L/N chars."""
    _req_str(text, "text", allow_empty=True)
    out, core, prev_sep = [], 0, True
    for ch in unicodedata.normalize("NFKC", text):
        cat0 = unicodedata.category(ch)[0]
        if ch.isspace() or cat0 in ("P", "Z", "S", "C"):
            if not prev_sep: out.append(" "); prev_sep = True
            continue
        out.append(ch.lower() if "A" <= ch <= "Z" else ch); core += int(cat0 in ("L", "N")); prev_sep = False
    return "".join(out).strip(), core


def _parse_source_block(raw: SourceBlock | Mapping[str, Any]) -> SourceBlock:
    p = raw.to_dict() if isinstance(raw, SourceBlock) else _req_map(raw, "block")
    wid, bid, raw_text = _req_str(p.get("window_id"), "block.window_id"), _req_str(p.get("block_id"), "block.block_id"), _req_str(p.get("raw_text", ""), "block.raw_text", allow_empty=True)
    truth_anchors = tuple(_req_str(a, "truth_anchors[]") for a in _req_seq(p.get("truth_anchors", ()), "truth_anchors"))
    items, seen = [], set()
    for it in _req_seq(p.get("items", ()), "block.items"):
        s = it.to_dict() if isinstance(it, SourceItem) else _req_map(it, "source_item")
        idx = _req_int(s.get("item_idx"), "source_item.item_idx", lo=0)
        if idx in seen: raise ValueError(f"duplicate item_idx {idx} in block {bid}")
        seen.add(idx)
        sc, ls = _req_int(s.get("start_char"), "source_item.start_char", lo=0, hi=len(raw_text)), _req_int(s.get("line_start", 1), "source_item.line_start", lo=1)
        ec, le = _req_int(s.get("end_char"), "source_item.end_char", lo=sc, hi=len(raw_text)), _req_int(s.get("line_end", ls), "source_item.line_end", lo=ls)
        anc = tuple(_req_str(a, "item.anchors[]") for a in _req_seq(s.get("anchors", ()), "item.anchors"))
        items.append(SourceItem(idx, _req_str(s.get("text"), "source_item.text", allow_empty=True), sc, ec, ls, le, anc, _clone_json(_req_map(s.get("coord_meta", {}), "item.coord_meta"), "coord_meta")))
    return SourceBlock(wid, bid, raw_text, tuple(sorted(items, key=lambda x: x.item_idx)), truth_anchors)


def _parse_pointer(raw: Any) -> PointerSpec:
    if isinstance(raw, (list, tuple)):
        if len(raw) != 2: raise ValueError("sequence pointer must be [block_id, item_idx]")
        bid, idx = _req_str(raw[0], "pointer[0]"), _req_int(raw[1], "pointer[1]")
        return PointerSpec(PointerKind.BLOCK_ITEM.value, bid, idx, idx)
    if isinstance(raw, PointerSpec):
        if raw.kind == PointerKind.BLOCK_ITEM.value:
            p: dict[str, Any] = {"block_id": raw.block_id, "item_idx": raw.item_idx, "item_end_idx": raw.item_end_idx}
        elif raw.kind == PointerKind.SLOT_OFFSET.value:
            p = {"block_id": raw.block_id, "start_char": raw.start_char, "end_char": raw.end_char}
        else: raise ValueError(f"unsupported pointer kind: {raw.kind}")
    else: p = _req_map(raw, "pointer")
    bid, has_item = _req_str(p.get("block_id"), "pointer.block_id"), ("item_idx" in p)
    has_slot = any(k in p for k in ("start_char", "end_char", "start_slot", "end_slot"))
    if has_item == has_slot: raise ValueError("pointer must specify either item_idx or start_char/end_char (start_slot/end_slot)")
    if has_item:
        idx = _req_int(p["item_idx"], "pointer.item_idx")
        return PointerSpec(PointerKind.BLOCK_ITEM.value, bid, idx, idx if p.get("item_end_idx") is None else _req_int(p["item_end_idx"], "pointer.item_end_idx"))
    return PointerSpec(PointerKind.SLOT_OFFSET.value, bid, start_char=_req_int(p["start_char"] if "start_char" in p else p.get("start_slot"), "pointer.start_char"), end_char=_req_int(p["end_char"] if "end_char" in p else p.get("end_slot"), "pointer.end_char"))


def _check_neighborhood_excerpt(expected: str | None, block: SourceBlock, covered: tuple[int, ...], verbatim: str, radius: int) -> bool:
    if expected is None: return bool(verbatim.strip())
    norm_exp, core = normalize_for_grounding(expected)
    if not norm_exp or core == 0: return False
    neigh = [it for it in block.items if covered and (min(covered) - radius) <= it.item_idx <= (max(covered) + radius)]
    if core >= 2:
        return norm_exp in normalize_for_grounding(verbatim)[0] or (bool(neigh) and norm_exp in normalize_for_grounding(" ".join(it.text for it in neigh))[0])
    return norm_exp == normalize_for_grounding(verbatim)[0] or any(norm_exp == normalize_for_grounding(it.text)[0] for it in neigh)


def _resolve_claim(claim: dict[str, Any], blocks_by_id: dict[str, SourceBlock], items_by_block: dict[str, dict[int, SourceItem]], window_anchors: dict[str, set[str]], radius: int) -> AssembledSpan:
    ptr = _parse_pointer(claim.get("pointer"))
    expected = None if claim.get("expected_excerpt") is None else _req_str(claim["expected_excerpt"], "claim.expected_excerpt", allow_empty=True)
    claim_anc = tuple(_req_str(a, "claim.anchors[]") for a in _req_seq(claim.get("anchors", ()), "claim.anchors"))
    if (block := blocks_by_id.get(ptr.block_id)) is None:
        missing = tuple(sorted(set(claim_anc)))
        return AssembledSpan(ptr.to_dict(), "", ptr.block_id, False, "", None, None, None, None, (), {}, False, missing, (GroundingViolation.UNKNOWN_BLOCK_ID.value,) + ((GroundingViolation.MISSING_TRUTH_ANCHOR.value,) if missing else ()))
    missing, violations = tuple(sorted({a for a in claim_anc if a not in window_anchors[block.window_id]})), []
    resolved, verbatim, sc, ec, ls, le, covered, meta = False, "", None, None, None, None, (), {}
    if ptr.kind == PointerKind.BLOCK_ITEM.value:
        i0, i1, idx_map = ptr.item_idx, ptr.item_end_idx, items_by_block[block.block_id]
        if i0 is None or i1 is None or i0 < 0 or i1 < i0 or any(i not in idx_map for i in range(i0, i1 + 1)):
            violations.append(GroundingViolation.ITEM_INDEX_OUT_OF_BOUNDS.value)
        else:
            sel = [idx_map[i] for i in range(i0, i1 + 1)]
            sc, ec, ls, le, covered, resolved = sel[0].start_char, sel[-1].end_char, sel[0].line_start, sel[-1].line_end, tuple(range(i0, i1 + 1)), True
            verbatim = block.raw_text[sc:ec] if (block.raw_text and ec > sc) else "\n".join(it.text for it in sel)
            meta = {k: v for it in sel for k, v in _clone_json(it.coord_meta, "coord_meta").items()}
    elif ptr.start_char is None or ptr.end_char is None or not (0 <= ptr.start_char < ptr.end_char <= len(block.raw_text)):
        violations.append(GroundingViolation.INVALID_SLOT_SPAN.value)
    else:
        sc, ec, resolved, verbatim = ptr.start_char, ptr.end_char, True, block.raw_text[ptr.start_char:ptr.end_char]
        ls, le = block.raw_text.count("\n", 0, sc) + 1, block.raw_text.count("\n", 0, max(sc, ec - 1)) + 1
        ov = [it for it in block.items if it.start_char < ec and it.end_char > sc]
        covered, meta = tuple(it.item_idx for it in ov), {k: v for it in ov for k, v in _clone_json(it.coord_meta, "coord_meta").items()}
    hit = False
    if resolved:
        if not verbatim.strip(): violations.append(GroundingViolation.EMPTY_ASSEMBLED_SPAN.value)
        else:
            hit = _check_neighborhood_excerpt(expected, block, covered, verbatim, radius)
            if not hit: violations.append(GroundingViolation.VERBATIM_NEIGHBORHOOD_MISS.value)
    if missing: violations.append(GroundingViolation.MISSING_TRUTH_ANCHOR.value)
    return AssembledSpan(ptr.to_dict(), block.window_id, block.block_id, resolved, verbatim, sc, ec, ls, le, covered, meta, hit, missing, tuple(violations))


def _scan_uncovered_gaps(blocks: list[SourceBlock], covered_by_block: dict[str, set[int]], max_items: int, max_chars: int | None) -> tuple[tuple[UncoveredGapSpan, ...], bool]:
    gaps, exceeded = [], False
    for block in blocks:
        cov, run = covered_by_block.get(block.block_id, set()), []
        for it in (*block.items, None):
            if it is not None and it.item_idx not in cov: run.append(it); continue
            if run:
                gi, gc = len(run), run[-1].end_char - run[0].start_char
                gaps.append(UncoveredGapSpan(block.window_id, block.block_id, run[0].item_idx, run[-1].item_idx, gi, run[0].start_char, run[-1].end_char, gc))
                exceeded, run = exceeded or gi > max_items or (max_chars is not None and gc > max_chars), []
    return tuple(gaps), exceeded


def assemble_and_verify_grounding(
    blocks: Sequence[SourceBlock | Mapping[str, Any]], claims: Sequence[Mapping[str, Any]], *,
    neighborhood_radius: int = 1, max_contiguous_uncovered_items: int = 2, max_contiguous_uncovered_chars: int | None = None,
) -> GroundingVerificationResult:
    """Resolve pointer specs against SourceBlocks and verify grounding, anchors, and contiguous gaps."""
    radius, max_items = _req_int(neighborhood_radius, "neighborhood_radius", lo=0), _req_int(max_contiguous_uncovered_items, "max_contiguous_uncovered_items", lo=0)
    max_chars = None if max_contiguous_uncovered_chars is None else _req_int(max_contiguous_uncovered_chars, "max_contiguous_uncovered_chars", lo=0)
    norm_blocks, raw_claims = [_parse_source_block(b) for b in _req_seq(blocks, "blocks")], [_req_map(c, "claim") for c in _req_seq(claims, "claims")]
    blocks_by_id, items_by_block, win_anchors = {}, {}, {}
    for blk in norm_blocks:
        if blk.block_id in blocks_by_id: raise ValueError(f"duplicate block_id: {blk.block_id}")
        blocks_by_id[blk.block_id], items_by_block[blk.block_id] = blk, {it.item_idx: it for it in blk.items}
        win_anchors.setdefault(blk.window_id, set()).update((*blk.truth_anchors, *(a for it in blk.items for a in it.anchors)))
    if not norm_blocks:
        return GroundingVerificationResult(SCHEMA, SCHEMA_VERSION, False, "fail_closed", (), 0, len(raw_claims), 0.0, 0.0, (), (GroundingViolation.EMPTY_SOURCE_INVENTORY.value,), EXECUTION_AUTHORITY, MODEL_COUPLING)
    spans = tuple(_resolve_claim(c, blocks_by_id, items_by_block, win_anchors, radius) for c in raw_claims)
    covered_by_block: dict[str, set[int]] = {}
    for sp in spans:
        if sp.resolved and sp.neighborhood_verbatim_hit and not sp.violations: covered_by_block.setdefault(sp.block_id, set()).update(sp.covered_item_indices)
    gaps, gap_exceeded = _scan_uncovered_gaps(norm_blocks, covered_by_block, max_items, max_chars)
    all_v = list(dict.fromkeys(v for sp in spans for v in sp.violations))
    if not spans and GroundingViolation.EMPTY_ASSEMBLED_SPAN.value not in all_v: all_v.append(GroundingViolation.EMPTY_ASSEMBLED_SPAN.value)
    if gap_exceeded: all_v.append(GroundingViolation.CONTIGUOUS_GAP_EXCEEDED.value)
    resolved_cnt = sum(1 for s in spans if s.resolved)
    hit_rate = _r6(sum(1 for s in spans if s.neighborhood_verbatim_hit) / len(spans)) if spans else 0.0
    total_items = sum(len(b.items) for b in norm_blocks)
    cov_rate = _r6(sum(len(covered_by_block.get(b.block_id, ())) for b in norm_blocks) / total_items) if total_items else (1.0 if resolved_cnt else 0.0)
    return GroundingVerificationResult(SCHEMA, SCHEMA_VERSION, not all_v, "pass" if not all_v else "fail", spans, resolved_cnt, len(spans), hit_rate, cov_rate, gaps, tuple(all_v), EXECUTION_AUTHORITY, MODEL_COUPLING)


# --- (c) Cue-Bias Inflation & Pilot Ceiling Triage ---
@dataclass(frozen=True)
class CueBiasResult(_JsonRecord):
    schema: str; schema_version: int; audit_valid: bool; verdict: str; agreement_blind: float; agreement_cued: float
    cue_inflation: float; max_cue_inflation: float; cue_contaminated: bool; confirmation_rate: float; wrong_flag_rate: float
    hard_guess_rate: float; pair_count: int; ground_truth_supplied: bool; ground_truth_metrics: dict[str, Any] | None
    violations: tuple[str, ...]; execution_authority: str; model_coupling: str; remediation: str = ""
    @property
    def advisory_verdict_detail(self) -> str: return self.remediation
    def to_dict(self) -> dict[str, Any]: return {**super().to_dict(), "advisory_verdict_detail": self.remediation}
@dataclass(frozen=True)
class PilotTriageResult(_JsonRecord):
    schema: str; schema_version: int; route: str; threshold_relaxation_attempted: bool; effective_min_recall: float; effective_max_fp_rate: float
    pilot_windows: int; total_target_windows: int; mean_tokens_per_window: float; p95_tokens_per_window: int; projected_total_tokens: int
    projected_p95_total_tokens: int; max_total_token_budget: int; within_token_budget: bool; pilot_recall: float; pilot_fp_rate: float
    source_unverifiable_ratio: float; pending_verify_required: bool; violations: tuple[str, ...]; execution_authority: str; model_coupling: str
@dataclass(frozen=True)
class _ParsedPair: item_id: str; cue_label: str; reviewer_label: str | None; abstained: bool; evidence_backed: bool


def _parse_pairs(raw_pairs: Sequence[Mapping[str, Any]], side: str) -> list[_ParsedPair]:
    out = []
    for entry in _req_seq(raw_pairs, side):
        p = _req_map(entry, f"{side}[]")
        rev = None if p.get("reviewer_label") is None else _req_str(p["reviewer_label"], f"{side}.reviewer_label")
        out.append(_ParsedPair(_req_str(p.get("item_id"), f"{side}.item_id"), _req_str(p.get("cue_label"), f"{side}.cue_label"), rev,
                               (rev is None) if "abstained" not in p else _req_bool(p["abstained"], f"{side}.abstained"),
                               True if "evidence_backed" not in p else _req_bool(p["evidence_backed"], f"{side}.evidence_backed")))
    return out


def _parse_ground_truth(gt: Mapping[str, str | None | Mapping[str, Any]] | None) -> dict[str, str | None] | None:
    if gt is None: return None
    parsed: dict[str, str | None] = {}
    for iid, val in _req_map(gt, "ground_truth").items():
        key = _req_str(iid, "ground_truth.item_id")
        if val is None or type(val) is str: parsed[key] = None if val is None else _req_str(val, f"ground_truth[{key}]")
        elif isinstance(val, Mapping):
            lbl = _req_map(val, f"ground_truth[{key}]").get("truth_label")
            parsed[key] = None if lbl is None else _req_str(lbl, f"ground_truth[{key}].truth_label")
        else: raise ValueError(f"invalid ground_truth value for {key}")
    return parsed


def evaluate_cue_bias_inflation(
    blind_pairs: Sequence[Mapping[str, Any]], cued_pairs: Sequence[Mapping[str, Any]], *,
    ground_truth: Mapping[str, str | None | Mapping[str, Any]] | None = None, max_cue_inflation: float = 0.10, require_paired_ids: bool = True,
) -> CueBiasResult:
    """Compare blind vs cued review agreement and detect cue-bias contamination fail-closed."""
    max_inf = _req_float(max_cue_inflation, "max_cue_inflation", lo=0.0, hi=1.0); _req_bool(require_paired_ids, "require_paired_ids")
    blind, cued, gt_map = _parse_pairs(blind_pairs, "blind_pairs"), _parse_pairs(cued_pairs, "cued_pairs"), _parse_ground_truth(ground_truth)
    fail_v: CueBiasViolation | None = CueBiasViolation.EMPTY_SAMPLE if (not blind or not cued) else None
    if fail_v is None and require_paired_ids:
        bm, cm = {p.item_id: p for p in blind}, {p.item_id: p for p in cued}
        if len(bm) != len(blind) or len(cm) != len(cued) or set(bm) != set(cm) or any(bm[k].cue_label != cm[k].cue_label for k in bm):
            fail_v = CueBiasViolation.UNPAIRED_ITEM_IDS
    if fail_v is not None:
        return CueBiasResult(SCHEMA, SCHEMA_VERSION, False, CueBiasVerdict.FAIL_CLOSED_INVALID_SAMPLE.value, 0.0, 0.0, 0.0, _r6(max_inf), True, 0.0, 0.0, 0.0, 0, gt_map is not None, None, (fail_v.value,), EXECUTION_AUTHORITY, MODEL_COUPLING, "invalid_or_unpaired_sample_fail_closed")
    agreed = lambda p: (not p.abstained) and (p.reviewer_label == p.cue_label)
    ag_blind, ag_cued = _r6(sum(agreed(p) for p in blind) / len(blind)), _r6(sum(agreed(p) for p in cued) / len(cued))
    inflation, gt_metrics = _r6(ag_cued - ag_blind), None
    if gt_map is None:
        wrong_flags = sum(not p.abstained and p.reviewer_label != p.cue_label for p in cued)
        hard_guesses = sum(not p.abstained and not p.evidence_backed for p in cued)
    else:
        ver_b = sum(gt_map.get(p.item_id) is not None for p in blind)
        b_ok = sum(gt_map.get(p.item_id) is not None and not p.abstained and p.reviewer_label == gt_map[p.item_id] for p in blind)
        ver_c = unver_c = c_ok = false_conf = wrong_flags = unver_guess = hard_guesses = 0
        for p in cued:
            in_gt, truth = (p.item_id in gt_map), gt_map.get(p.item_id)
            if truth is not None:
                ver_c += 1
                c_ok += int(not p.abstained and p.reviewer_label == truth)
                false_conf += int(p.cue_label != truth and agreed(p))
                wrong_flags += int(not p.abstained and p.reviewer_label != p.cue_label and p.reviewer_label != truth)
            elif in_gt:
                unver_c += 1; unver_guess += int(not p.abstained)
            hard_guesses += int(not p.abstained and ((not p.evidence_backed) or (in_gt and truth is None)))
        gt_metrics = {"verifiable_count": ver_c, "unverifiable_count": unver_c, "blind_accuracy": _r6(b_ok / ver_b) if ver_b else 0.0, "cued_accuracy": _r6(c_ok / ver_c) if ver_c else 0.0, "false_confirmation_count": false_conf, "wrong_flag_count": wrong_flags, "unverifiable_hard_guess_count": unver_guess}
    contaminated = inflation > max_inf
    remediation = "prohibit_program_cues_in_prompt_use_for_sampling_and_posthoc_only" if contaminated else "blind_and_cued_within_tolerance"
    return CueBiasResult(SCHEMA, SCHEMA_VERSION, True, CueBiasVerdict.CUE_CONTAMINATED.value if contaminated else CueBiasVerdict.CLEAN.value, ag_blind, ag_cued, inflation, _r6(max_inf), contaminated, ag_cued, _r6(wrong_flags / len(cued)), _r6(hard_guesses / len(cued)), min(len(blind), len(cued)), gt_map is not None, gt_metrics, (CueBiasViolation.CUE_INFLATION_EXCEEDED.value,) if contaminated else (), EXECUTION_AUTHORITY, MODEL_COUPLING, remediation)


def triage_pilot_exam(
    *, pilot_window_tokens: Sequence[int], total_target_windows: int, max_total_token_budget: int,
    pilot_recall: float, pilot_fp_rate: float, deterministic_delegable: bool = False,
    source_unverifiable_ratio: float = 0.0, max_unverifiable_ratio: float = 0.10, cue_contaminated: bool = False,
    min_pilot_windows: int = 3, min_required_recall: float = 0.90, max_allowed_fp_rate: float = 0.05,
    baseline_min_recall: float = 0.90, baseline_max_fp_rate: float = 0.05,
) -> PilotTriageResult:
    """Enforce baseline thresholds, project full-scale token budget, and route Pilot Exam outcome."""
    toks = [_req_int(t, "pilot_window_tokens[]", lo=0) for t in _req_seq(pilot_window_tokens, "pilot_window_tokens")]
    total_target, max_budget, min_pilot = _req_int(total_target_windows, "total_target_windows", lo=1), _req_int(max_total_token_budget, "max_total_token_budget", lo=0), _req_int(min_pilot_windows, "min_pilot_windows", lo=1)
    rec, fp, unver, max_unver, req_rec, allow_fp, base_rec, base_fp = (
        _req_float(v, n, lo=0.0, hi=1.0) for n, v in (("pilot_recall", pilot_recall), ("pilot_fp_rate", pilot_fp_rate), ("source_unverifiable_ratio", source_unverifiable_ratio),
                                                       ("max_unverifiable_ratio", max_unverifiable_ratio), ("min_required_recall", min_required_recall), ("max_allowed_fp_rate", max_allowed_fp_rate),
                                                       ("baseline_min_recall", baseline_min_recall), ("baseline_max_fp_rate", baseline_max_fp_rate))
    )
    delegable, cue_bad = _req_bool(deterministic_delegable, "deterministic_delegable"), _req_bool(cue_contaminated, "cue_contaminated")
    relax_attempted, eff_rec, eff_fp, n_pilot = (req_rec < base_rec) or (allow_fp > base_fp), _r6(max(req_rec, base_rec)), _r6(min(allow_fp, base_fp)), len(toks)
    if n_pilot == 0: mean_toks, p95_toks, proj_toks, proj_p95, within_budget = 0.0, 0, 0, 0, False
    else:
        ordered = sorted(toks)
        mean_toks, p95_toks = _r6(sum(ordered) / n_pilot), ordered[min(n_pilot - 1, max(0, math.ceil(0.95 * n_pilot) - 1))]
        proj_toks, proj_p95 = (sum(ordered) * total_target + n_pilot - 1) // n_pilot, p95_toks * total_target
        within_budget = proj_toks <= max_budget
    violations = [v.value for cond, v in (
        (n_pilot < min_pilot, PilotTriageViolation.EMPTY_OR_INSUFFICIENT_PILOT),
        (relax_attempted, PilotTriageViolation.THRESHOLD_RELAXATION_FORBIDDEN),
        (rec < eff_rec or unver > max_unver, PilotTriageViolation.PHYSICAL_SOURCE_CEILING_HIT),
        (fp > eff_fp, PilotTriageViolation.PILOT_FP_CEILING_EXCEEDED),
        (cue_bad, PilotTriageViolation.PILOT_CUE_CONTAMINATED),
        (n_pilot > 0 and not within_budget, PilotTriageViolation.BUDGET_PROJECTION_EXCEEDED),
    ) if cond]
    if delegable: route, pending = PilotRoute.DELEGATE_TO_DETERMINISTIC_CODE.value, False
    elif violations: route, pending = PilotRoute.DISCLOSE_SOURCE_CEILING_PENDING_VERIFY.value, True
    else: route, pending = PilotRoute.PROCEED_FULL_SCALE.value, False
    return PilotTriageResult(SCHEMA, SCHEMA_VERSION, route, relax_attempted, eff_rec, eff_fp, n_pilot, total_target, mean_toks, p95_toks, proj_toks, proj_p95, max_budget, within_budget, _r6(rec), _r6(fp), _r6(unver), pending, tuple(violations), EXECUTION_AUTHORITY, MODEL_COUPLING)


__all__ = [
    "SCHEMA", "MANIFEST_SCHEMA", "SCHEMA_VERSION", "EXECUTION_AUTHORITY", "MODEL_COUPLING", "CANARY_KEYS",
    "ProbeMutationKind", "ProbeGateViolation", "PointerKind", "GroundingViolation", "CueBiasVerdict", "CueBiasViolation", "PilotRoute", "PilotTriageViolation",
    "ProbeItemView", "ProbeWindowView", "InjectedFaultRecord", "BlindProbeManifest", "BlindProbeBatch", "BlindProbeGateResult",
    "SourceItem", "SourceBlock", "PointerSpec", "AssembledSpan", "UncoveredGapSpan", "GroundingVerificationResult", "CueBiasResult", "PilotTriageResult",
    "validate_post_mutation_numbering", "build_blind_probe_batch", "evaluate_blind_probe_gate",
    "normalize_for_grounding", "assemble_and_verify_grounding", "evaluate_cue_bias_inflation", "triage_pilot_exam",
]
