"""Source-bound memory qualification; no model, database writes or tool authority.

The caller supplies a semantic assessment after reading source material.  This
module verifies bindings and quoted observations, not natural-language truth.
Source kinds must come from the capture/evidence adapter, never be inferred from
an Agent's claim that its own answer was a successful tool result.
"""
from __future__ import annotations

from functools import lru_cache
import hashlib
from itertools import islice
import json
import os
from pathlib import Path
import re
import runpy
import stat
from typing import Any, Iterable

from sedimentation_schema import extract_samples, split_document, validate_document


SCHEMA = "sulde-memory-review-v1"
MAX_SOURCE_BYTES = 1_000_000
MAX_SOURCES = 32
SOURCE_KINDS = frozenset({
    "user_requirement", "official_document", "tool_result", "source_code",
    "change_record", "independent_review", "agent_statement", "plan", "constructed",
})
PROJECT_VALUES = frozenset({"durable", "temporary", "low_increment", "unknown"})
CLAIMS = {
    "user_guidance": {"rule": {"user_requirement"}, "applicability": {"user_requirement"}},
    "engineering_fix": {
        "symptom": {"tool_result", "independent_review"},
        "root_cause": {"tool_result", "source_code", "change_record", "independent_review"},
        "remedy": {"source_code", "change_record", "independent_review"},
        "outcome": {"tool_result", "independent_review"},
    },
    "platform_fact": {
        "fact": {"official_document"}, "applicability": {"official_document"},
    },
    "uncertainty_boundary": {
        "observation": {"tool_result", "independent_review"},
        "limit": {"tool_result", "official_document", "independent_review"},
        "safe_next_step": {"official_document", "source_code", "independent_review"},
    },
}
PRIVATE_PATH = re.compile(r"/Users/[^/\s]+/|/home/[^/\s]+/|[A-Za-z]:\\Users\\[^\\\s]+\\")


def digest(value: Any) -> str:
    """Canonical binding, not proof of a claim's correctness."""
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _text(value: Any, limit: int = 2000) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= limit


def _sha(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _identity(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,200}", value) is not None


def _is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    )


def _read_file(path: Path, roots: Iterable[Path], limit: int) -> bytes:
    """Open a bounded regular file beneath an explicit root, without symlinks."""
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("source_outside_scope")
    selected = None
    for declared in roots:
        declared = Path(declared).expanduser().absolute()
        actual = declared.resolve(strict=True)
        for root in (declared, actual):
            try:
                parts = path.relative_to(root).parts
            except ValueError:
                continue
            if parts:
                selected = (actual, parts)
                break
        if selected:
            break
    if selected is None:
        raise ValueError("source_outside_scope")
    root, parts = selected
    descriptors = []
    try:
        if os.open in os.supports_dir_fd:
            descriptor = os.open(root.anchor, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            descriptors.append(descriptor)
            # Resolve authorized aliases once, then anchor every component.
            # A root/ancestor swapped for a symlink after resolve cannot move
            # this read outside the explicitly authorized directory.
            for part in root.parts[1:]:
                descriptor = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                     dir_fd=descriptor)
                descriptors.append(descriptor)
            for part in parts[:-1]:
                descriptor = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                     dir_fd=descriptor)
                descriptors.append(descriptor)
            descriptor = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                 dir_fd=descriptor)
            descriptors.append(descriptor)
            before = os.fstat(descriptor)
        else:
            # Windows: reject symlinks/junctions and bind the opened file to the
            # inspected inode. Expected content hashes are checked separately.
            target = root
            for part in parts:
                target /= part
                if _is_link(target.lstat()):
                    raise ValueError("source_link")
            target.resolve(strict=True).relative_to(root)
            before = target.stat()
            descriptor = os.open(target, os.O_RDONLY | getattr(os, "O_BINARY", 0))
            descriptors.append(descriptor)
            opened = os.fstat(descriptor)
            if (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
                raise ValueError("source_changed")
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("source_not_regular")
        if before.st_size > limit:
            raise ValueError("source_oversized")
        blocks, size = [], 0
        while True:
            block = os.read(descriptor, min(65536, limit + 1 - size))
            if not block:
                break
            blocks.append(block)
            size += len(block)
            if size > limit:
                raise ValueError("source_oversized")
        after = os.fstat(descriptor)
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise ValueError("source_changed")
        return b"".join(blocks)
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def read_source(source: dict[str, Any], *, allowed_roots: Iterable[Path] = (),
                max_bytes: int = MAX_SOURCE_BYTES) -> dict[str, Any]:
    """Ephemeral private material; qualification output never includes its text/path."""
    if not isinstance(source, dict):
        return {"source_id": None, "kind": None, "sha256": None, "version": None,
                "status": "unavailable", "reason": "invalid_source_binding"}
    result = {"source_id": source.get("source_id"), "kind": source.get("kind"),
              "sha256": source.get("sha256"), "version": source.get("version"),
              "status": "unavailable"}
    if (not _identity(result["source_id"]) or not isinstance(result["kind"], str)
            or result["kind"] not in SOURCE_KINDS
            or not _sha(result["sha256"]) or not _text(result["version"], 200)
            or PRIVATE_PATH.search(result["version"])
            or not _text(source.get("path"), 4096)
            or type(max_bytes) is not int or not 0 < max_bytes <= MAX_SOURCE_BYTES):
        return {"source_id": result["source_id"] if _identity(result["source_id"]) else None,
                "kind": result["kind"] if isinstance(result["kind"], str) and result["kind"] in SOURCE_KINDS else None,
                "sha256": result["sha256"] if _sha(result["sha256"]) else None,
                "version": result["version"] if _text(result["version"], 200)
                and not PRIVATE_PATH.search(result["version"]) else None,
                "status": "unavailable", "reason": "invalid_source_binding"}
    try:
        raw = _read_file(Path(source["path"]).expanduser(), allowed_roots, max_bytes)
        actual = hashlib.sha256(raw).hexdigest()
        if actual != result["sha256"]:
            return {**result, "reason": "source_hash_changed"}
        return {**result, "status": "read", "text": raw.decode("utf-8"), "bytes": len(raw)}
    except UnicodeError:
        return {**result, "reason": "source_not_utf8"}
    except (OSError, ValueError, RuntimeError) as error:
        reason = str(error) if isinstance(error, ValueError) else "source_unavailable"
        # No private path or provider stderr in persisted qualifications.
        return {**result, "reason": reason if reason.startswith("source_") else "source_unavailable"}


@lru_cache(maxsize=1)
def _secret_patterns():
    try:
        from sulde.loader import load_module as _load_module
    except ImportError:
        import sulde_paths as _bootstrap  # noqa: F401
        from sulde.loader import load_module as _load_module
    scanner = Path(__file__).with_name("kb-deny-lint.py")
    return _load_module(scanner).load_secret_patterns()


def privacy_signals(markdown: str, *, public_metadata: Any = None,
                    private_terms: Iterable[str] = ()) -> list[str]:
    """Signals require review; a clean result is not semantic privacy proof."""
    public = markdown + "\n" + json.dumps(public_metadata or {}, ensure_ascii=False)
    signals = ["private_absolute_path"] if PRIVATE_PATH.search(public) else []
    signals.extend("secret:" + name for name, pattern in _secret_patterns() if pattern.search(public))
    folded = public.casefold()
    signals.extend("private_term:" + str(index) for index, value in enumerate(private_terms)
                   if _text(value) and value.casefold() in folded)
    return signals


def review_context(candidate: dict[str, Any], *, sources=(), allowed_roots=(),
                   max_chars: int = 40000) -> dict[str, Any]:
    """Supply the existing Agent one bounded dossier; caller must not log its text."""
    if type(max_chars) is not int or not 0 < max_chars <= 40000:
        raise ValueError("max_chars must be within 1..40000")
    selected = list(islice(iter(sources), MAX_SOURCES + 1))
    if len(selected) > MAX_SOURCES:
        raise ValueError("too many evidence sources")
    roots = tuple(allowed_roots)
    material = [read_source(item, allowed_roots=roots) for item in selected]
    if sum(len(item.get("text", "")) for item in material) > max_chars:
        material = [{key: value for key, value in item.items() if key != "text"}
                    for item in material]
        return {"candidate_sha256": digest(candidate), "status": "needs_context",
                "reason": "select_smaller_source_bundle", "sources": material}
    return {"candidate_sha256": digest(candidate), "status": "ready", "sources": material}


def assessment_instructions(candidate: dict[str, Any]) -> str:
    """Append to the existing decision prompt; no extra model invocation needed."""
    claim_type = candidate.get("claim_type", "engineering_fix")
    required = CLAIMS.get(claim_type, {}) if isinstance(claim_type, str) else {}
    return (
        "在原判重/成文JSON另附review对象。它是对已提供一手材料的语义审阅，不是自我完成宣称。"
        "review字段：candidate_sha256、reviewer_id、method=source_readback、"
        "project_value=durable|temporary|low_increment|unknown、generalizable(boolean)、"
        "privacy=public|redacted|private|uncertain、dedup=new|merge|existing|conflict、reason、"
        "source_bindings（source_id到{kind,sha256,version}）、claims（角色到支持材料列表）。"
        "samples（样本角色到支持材料列表；observed必须对应实际材料，constructed无需伪造来源）。"
        "每项支持含source_id、从材料逐字引用的quote、说明为何支持该主张的reason。"
        "不能把Agent陈述、计划、构造样本当实测；缺材料就明确留待证，不猜根因。"
        "user_guidance只证明用户规范，草稿必须knowledge_kind=user_guidance且problem_type为workflow或design-decision；不得写成工程效果已证。"
        "私人或项目状态可以高度有价值，但不自动成为通用知识。"
        "不要复制路径/密钥到通用正文或public source_ref。"
        "candidate_sha256必须照抄：" + digest(candidate)
        + "；所需claim角色及允许来源类型：" + json.dumps(required, ensure_ascii=False, default=sorted)
    )


def qualify_candidate(candidate: dict[str, Any], *, sources=(), assessment=None,
                      allowed_roots=(), markdown: str | None = None,
                      processing_error: dict[str, Any] | None = None,
                      private_terms=(), public_metadata=None) -> dict[str, Any]:
    """Validate a source-readback assessment; return a serializable private decision.

    Assessment fields: candidate_sha256, reviewer_id, method=source_readback,
    project_value, generalizable, privacy=public|redacted|private|uncertain,
    dedup=new|merge|existing|conflict, reason, source_bindings mapping IDs to
    {kind,sha256,version}, and claims mapping required claim roles to lists of
    {source_id, quote, reason}. Quotes must occur in the read-back source and
    its kind must support the claim. Semantic support remains the Agent's
    responsibility; code does not infer it from keywords or a passing exit.
    """
    result = {"schema": SCHEMA, "status": "needs_evidence", "project_value": "unknown",
              "knowledge_eligibility": "pending", "evidence_status": "inconclusive",
              "missing": [], "source_bindings": [], "machine_checks": {},
              "semantic_truth_verified_by_code": False, "knowledge_write_performed": False,
              "business_authority": False}

    def finish(status: str, *missing: str) -> dict[str, Any]:
        result["status"] = status
        result["missing"] = list(missing)
        result["knowledge_eligibility"] = ("eligible" if status == "qualified" else
                                            "pending" if status in {"needs_evidence", "needs_context"}
                                            else "not_eligible")
        result["qualification_sha256"] = digest(result)
        return result

    if not isinstance(candidate, dict):
        return finish("processing_failed", "invalid_candidate")
    try:
        result["candidate_sha256"] = digest(candidate)
        if len(json.dumps(candidate, ensure_ascii=False).encode("utf-8")) > 128000:
            return finish("processing_failed", "candidate_oversized")
    except (TypeError, ValueError, UnicodeError):
        return finish("processing_failed", "invalid_candidate")
    if processing_error is not None:
        kind = processing_error.get("kind") if isinstance(processing_error, dict) else None
        known = {"provider_unavailable", "provider_timeout", "invalid_output", "io_error",
                 "budget_exhausted", "host_denied"}
        result["failure_kind"] = kind if isinstance(kind, str) and kind in known else "processing_failure"
        result["retryable_processing"] = isinstance(kind, str) and kind in known - {"budget_exhausted", "host_denied"}
        return finish("processing_failed", result["failure_kind"])
    if not isinstance(assessment, dict):
        return finish("needs_evidence", "source_readback_assessment_missing")
    try:
        assessment_sha256 = digest(assessment)
    except (TypeError, ValueError, UnicodeError):
        return finish("processing_failed", "invalid_semantic_assessment")
    value = assessment.get("project_value")
    if (not isinstance(value, str) or value not in PROJECT_VALUES
            or type(assessment.get("generalizable")) is not bool):
        return finish("processing_failed", "invalid_value_assessment")
    result["project_value"] = value
    if assessment.get("candidate_sha256") != result["candidate_sha256"]:
        return finish("needs_evidence", "candidate_assessment_stale")
    if (assessment.get("method") != "source_readback" or not _identity(assessment.get("reviewer_id"))
            or not _text(assessment.get("reason"))):
        return finish("needs_evidence", "source_review_basis_missing")
    result["semantic_review"] = {"reviewer_id": assessment["reviewer_id"],
                                 "method": "source_readback", "assessment_sha256": assessment_sha256}
    privacy = assessment.get("privacy")
    if not isinstance(privacy, str):
        return finish("processing_failed", "invalid_privacy_assessment")
    if privacy == "private":
        return finish("project_only")
    if value == "low_increment" or assessment.get("dedup") == "existing":
        return finish("low_increment")
    if not assessment["generalizable"]:
        return finish("project_only")
    if privacy not in {"public", "redacted"}:
        return finish("privacy_review", "privacy_boundary_uncertain")
    if assessment.get("dedup") == "conflict":
        return finish("semantic_conflict", "knowledge_semantic_conflict")
    if not isinstance(assessment.get("dedup"), str) or assessment["dedup"] not in {"new", "merge"}:
        return finish("needs_context", "dedup_review_missing")
    claim_type = candidate.get("claim_type", "engineering_fix")
    if not isinstance(claim_type, str) or claim_type not in CLAIMS:
        return finish("needs_context", "claim_type_not_generalizable")
    try:
        selected = list(islice(iter(sources), MAX_SOURCES + 1))
    except TypeError:
        return finish("processing_failed", "invalid_source_bundle")
    if len(selected) > MAX_SOURCES or any(not isinstance(item, dict) for item in selected):
        return finish("processing_failed", "invalid_source_bundle")
    roots = tuple(allowed_roots)
    material = [read_source(item, allowed_roots=roots) for item in selected]
    try:
        own_draft = hashlib.sha256(markdown.encode("utf-8")).hexdigest() if isinstance(markdown, str) else None
    except UnicodeError:
        own_draft = None
    own_text = {candidate.get(key) for key in ("text", "lesson") if isinstance(candidate.get(key), str)}
    for item in material:
        user_norm = claim_type == "user_guidance" and item["kind"] == "user_requirement"
        if item["status"] == "read" and not user_norm and (item["sha256"] == own_draft or item["text"].strip() in own_text):
            item.update(status="unavailable", reason="candidate_self_reference")
    ids = [item["source_id"] for item in material]
    if any(not _identity(value) for value in ids):
        return finish("processing_failed", "invalid_source_identity")
    if len(ids) != len(set(ids)):
        return finish("processing_failed", "duplicate_source_identity")
    material.sort(key=lambda item: item["source_id"])
    result["source_bindings"] = [{key: value for key, value in item.items()
                                   if key not in {"text", "bytes"}} for item in material]
    by_id = {item["source_id"]: item for item in material}
    bound = assessment.get("source_bindings", {})
    claims = assessment.get("claims", {})
    if not isinstance(bound, dict) or not isinstance(claims, dict):
        return finish("processing_failed", "invalid_claim_assessment")
    def has_support(supports, kinds):
        if not isinstance(supports, list) or len(supports) > MAX_SOURCES:
            return False
        for support in supports:
            if not isinstance(support, dict) or not _identity(support.get("source_id")):
                continue
            source = by_id.get(support.get("source_id"))
            if source is None or source["status"] != "read" or source["kind"] not in kinds:
                continue
            if bound.get(source["source_id"]) != {key: source[key] for key in ("kind", "sha256", "version")}:
                continue
            quote = support.get("quote")
            if (_text(quote, 1000) and len(quote.strip()) >= 6 and quote in source["text"]
                    and _text(support.get("reason"))):
                return True
        return False

    missing = []
    for role, kinds in CLAIMS[claim_type].items():
        supports = claims.get(role, [])
        if not isinstance(supports, list) or len(supports) > MAX_SOURCES:
            return finish("processing_failed", "invalid_claim_support")
        if not has_support(supports, kinds):
            missing.append("claim_unsupported:" + role)
    result["machine_checks"]["source_claim_bindings"] = not missing
    if missing:
        return finish("needs_evidence", *missing)
    if not isinstance(markdown, str) or not markdown.strip():
        return finish("needs_context", "complete_knowledge_draft_missing")
    try:
        draft_bytes = markdown.encode("utf-8")
    except UnicodeError:
        return finish("processing_failed", "knowledge_draft_not_utf8")
    if "\0" in markdown:
        return finish("processing_failed", "knowledge_draft_contains_nul")
    if len(draft_bytes) > MAX_SOURCE_BYTES:
        return finish("processing_failed", "knowledge_draft_oversized")
    result["draft_sha256"] = hashlib.sha256(draft_bytes).hexdigest()
    if assessment.get("draft_sha256", result["draft_sha256"]) != result["draft_sha256"]:
        return finish("needs_evidence", "draft_assessment_stale")
    errors = validate_document(markdown, require_v2=True)
    result["machine_checks"]["document_schema"] = not errors
    if errors:
        # Some validator messages include invalid field values. Preserve counts,
        # not private draft fragments, in durable worker/diagnostic output.
        result["machine_checks"]["document_error_count"] = len(errors)
        return finish("processing_failed", "invalid_knowledge_document")
    expected = "inconclusive" if claim_type == "uncertainty_boundary" else "verified"
    fields = split_document(markdown)[0]
    if claim_type == "user_guidance" and (fields.get("knowledge_kind") != "user_guidance"
                                          or fields.get("problem_type") not in {"workflow", "design-decision"}):
        return finish("needs_context", "user_norm_must_not_claim_engineering_result")
    if fields.get("evidence_status") != expected:
        return finish("needs_evidence", "draft_evidence_status_mismatch")
    sample_support = assessment.get("samples", {})
    if not isinstance(sample_support, dict):
        return finish("processing_failed", "invalid_sample_assessment")
    observed_kinds = {"tool_result", "independent_review", "official_document"}
    missing = ["observed_sample_unsupported:" + sample.role for sample in extract_samples(markdown)
               if sample.source == "observed" and not has_support(sample_support.get(sample.role, []), observed_kinds)]
    result["machine_checks"]["sample_source_bindings"] = not missing
    if missing:
        return finish("needs_evidence", *missing)
    try:
        signals = privacy_signals(markdown, public_metadata=public_metadata, private_terms=private_terms)
    except (TypeError, ValueError, UnicodeError):
        return finish("processing_failed", "invalid_public_metadata")
    result["machine_checks"]["privacy_signals"] = signals
    if signals:
        return finish("privacy_review", *signals)
    result["evidence_status"] = expected
    return finish("qualified")
