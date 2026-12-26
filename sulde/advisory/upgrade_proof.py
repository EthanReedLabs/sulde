"""Anti-Negative-Upgrade & Net-Lift Proof Gate (``sulde-upgrade-proof-v1``).

Strictly read-only, pure-stdlib, zero-model-coupling four-dimensional Pareto
upgrade gate over dual-track locked inputs (frozen Golden Replay Judge +
redacted bounded telemetry).
"""

from __future__ import annotations

import os
import sys

sys.dont_write_bytecode = True
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")

from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import time
from typing import Any, Mapping

from sulde.advisory.upgrade_proof_probes import (
    DEFAULT_ROUNDS,
    DEFAULT_WINDOW_DAYS,
    LOW_ADOPTION_MIN_INJECTIONS,
    LOW_ADOPTION_RATE_THRESHOLD,
    MAX_ROUNDS,
    MAX_WINDOW_DAYS,
    MIN_ROUNDS,
    MIN_WINDOW_DAYS,
    diagnose_low_adoption_evictions,
    finite_float,
    resolve_now_utc,
    run_interleaved_ab_benchmark,
    sample_redacted_telemetry,
)
from sulde.platform.path_guard import has_symlink_ancestor, is_reparse_or_symlink

UPGRADE_PROOF_SCHEMA = "sulde-upgrade-proof-v1"
SCHEMA_VERSION = 1
EXECUTION_AUTHORITY = "none_advisory_v1"
MODEL_COUPLING = "none_external_only"
MODEL_SELECTION_OWNER = "external_host_or_orchestrator"

MAX_FP_RATE = 0.05
MIN_POSITIVE_RECALL = 0.90
MAX_PRE_INVOCATION_CHARS = 900
LATENCY_ABS_TOLERANCE_MS = 1.5
LATENCY_REL_TOLERANCE = 0.10

VERDICT_NET_POSITIVE = "NET_POSITIVE"
VERDICT_NEUTRAL = "NEUTRAL_NO_LIFT"
VERDICT_NEGATIVE = "NEGATIVE_REGRESSION"

_MANIFEST_NAME = "MANIFEST.json"
_MANIFEST_SCHEMA = "sulde-golden-replay-manifest-v1"
_RUNNER_NAME = "replay_runner.py"
_UTF8_BOM = b"\xef\xbb\xbf"
_SAFE_SLUG_RE = re.compile(r"[^a-zA-Z0-9_.-]+")

__all__ = [
    "DEFAULT_ROUNDS", "DEFAULT_WINDOW_DAYS", "EXECUTION_AUTHORITY",
    "LATENCY_ABS_TOLERANCE_MS", "LATENCY_REL_TOLERANCE",
    "LOW_ADOPTION_MIN_INJECTIONS", "LOW_ADOPTION_RATE_THRESHOLD",
    "MAX_FP_RATE", "MAX_PRE_INVOCATION_CHARS", "MAX_ROUNDS", "MAX_WINDOW_DAYS",
    "MIN_POSITIVE_RECALL", "MIN_ROUNDS", "MIN_WINDOW_DAYS",
    "MODEL_COUPLING", "MODEL_SELECTION_OWNER", "SCHEMA_VERSION",
    "UPGRADE_PROOF_SCHEMA", "VERDICT_NEGATIVE", "VERDICT_NET_POSITIVE",
    "VERDICT_NEUTRAL", "diagnose_low_adoption_evictions",
    "evaluate_pareto_verdict", "render_net_lift_receipt_markdown",
    "run_interleaved_ab_benchmark", "run_upgrade_proof",
    "sample_redacted_telemetry", "verify_golden_judge_integrity",
]


def _redact_root_label(root: Path) -> str:
    leaf = _SAFE_SLUG_RE.sub("-", root.name).strip("-") or "root"
    return f"<REPO>/{leaf[:48]}"


def _read_regular_bytes(path: Path) -> tuple[bytes | None, str | None]:
    if is_reparse_or_symlink(path):
        return None, "symlink_or_reparse_blocked"
    if not path.is_file():
        return None, "missing_file"
    try:
        with path.open("rb") as fh:
            return fh.read(), None
    except OSError as exc:
        return None, type(exc).__name__


def _append_unique(items: list[str], value: str) -> None:
    if value not in items:
        items.append(value)


def _verify_locked_fixture(
    golden_dir: Path, fname: str, meta: Any, reasons: list[str], file_sha: dict[str, str]
) -> None:
    if not isinstance(meta, dict) or "/" in fname or "\\" in fname or ".." in fname:
        _append_unique(reasons, "manifest_invalid_entry")
        return
    raw, err = _read_regular_bytes(golden_dir / fname)
    if raw is None:
        _append_unique(reasons, f"fixture_{err}:{fname}")
        return
    sha = hashlib.sha256(raw).hexdigest()
    file_sha[fname] = sha
    if raw.startswith(_UTF8_BOM) or b"\r" in raw:
        _append_unique(reasons, f"manifest_crlf_or_bom:{fname}")
    if len(raw) != meta.get("bytes"):
        _append_unique(reasons, f"manifest_bytes_mismatch:{fname}")
    if sha != meta.get("sha256"):
        _append_unique(reasons, f"manifest_sha256_mismatch:{fname}")
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        _append_unique(reasons, f"manifest_invalid_json:{fname}")
        return
    cases = parsed.get("cases") if isinstance(parsed, dict) else None
    if not isinstance(cases, list) or len(cases) != meta.get("case_count"):
        _append_unique(reasons, f"manifest_case_count_mismatch:{fname}")


def _verify_single_golden_dir(repo_root: Path, golden_dir: Path) -> dict[str, Any]:
    reasons: list[str] = []
    file_sha: dict[str, str] = {}
    if (
        is_reparse_or_symlink(repo_root)
        or is_reparse_or_symlink(golden_dir)
        or has_symlink_ancestor(golden_dir, stop_at=repo_root)
        or not golden_dir.is_dir()
    ):
        return {"valid": False, "failure_reasons": ["golden_dir_missing_or_unsafe"], "file_sha256": {}}
    mraw, merr = _read_regular_bytes(golden_dir / _MANIFEST_NAME)
    if mraw is None:
        return {"valid": False, "failure_reasons": [f"manifest_{merr}"], "file_sha256": {}}
    file_sha[_MANIFEST_NAME] = hashlib.sha256(mraw).hexdigest()
    if mraw.startswith(_UTF8_BOM) or b"\r" in mraw:
        _append_unique(reasons, "manifest_crlf_or_bom")
    try:
        manifest = json.loads(mraw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        _append_unique(reasons, "manifest_invalid_json")
        return {"valid": False, "failure_reasons": reasons, "file_sha256": file_sha}

    locked = manifest.get("files") if isinstance(manifest, dict) else None
    if (
        not isinstance(manifest, dict)
        or manifest.get("schema") != _MANIFEST_SCHEMA
        or manifest.get("schema_version") != 1
        or manifest.get("canonical_line_ending") != "LF"
        or not isinstance(locked, dict)
        or not locked
    ):
        _append_unique(reasons, "manifest_schema_invalid")
        return {"valid": False, "failure_reasons": reasons, "file_sha256": file_sha}

    present_json = sorted(p.name for p in golden_dir.iterdir() if p.is_file() and p.suffix.lower() == ".json")
    if any(name != _MANIFEST_NAME and name not in locked for name in present_json):
        _append_unique(reasons, "manifest_unexpected_extra_file")
    rraw, rerr = _read_regular_bytes(golden_dir / _RUNNER_NAME)
    if rraw is None:
        _append_unique(reasons, f"runner_{rerr}")
    else:
        file_sha[_RUNNER_NAME] = hashlib.sha256(rraw).hexdigest()
    for fname, meta in sorted(locked.items()):
        _verify_locked_fixture(golden_dir, fname, meta, reasons, file_sha)
    return {"valid": not reasons, "failure_reasons": reasons, "file_sha256": file_sha}


def verify_golden_judge_integrity(base_root: Path | str, candidate_root: Path | str) -> dict[str, Any]:
    """Verify canonical-LF MANIFEST locks on base and candidate plus byte-for-byte parity."""
    b_root, c_root = Path(base_root).expanduser(), Path(candidate_root).expanduser()
    base_res = _verify_single_golden_dir(b_root, b_root / "tests" / "golden_replay")
    cand_res = _verify_single_golden_dir(c_root, c_root / "tests" / "golden_replay")
    reasons: list[str] = []
    for item in base_res["failure_reasons"]:
        _append_unique(reasons, f"base:{item}")
    for item in cand_res["failure_reasons"]:
        _append_unique(reasons, f"candidate:{item}")

    parity: dict[str, dict[str, Any]] = {}
    for key in sorted(set(base_res["file_sha256"]) | set(cand_res["file_sha256"])):
        b_sha, c_sha = base_res["file_sha256"].get(key), cand_res["file_sha256"].get(key)
        match = bool(b_sha and c_sha and b_sha == c_sha)
        parity[key] = {"match": match, "base_sha256": b_sha, "candidate_sha256": c_sha}
        if not match:
            _append_unique(reasons, f"parity_mismatch:{key}")
    return {
        "valid": bool(base_res["valid"] and cand_res["valid"] and not reasons),
        "failure_reasons": reasons,
        "base": base_res,
        "candidate": cand_res,
        "parity": parity,
    }


def _num_or_fail(metrics: Mapping[str, Any], key: str, default: float | None = None) -> float | None:
    if key not in metrics:
        return default
    return finite_float(metrics.get(key))


def _non_bool_nonneg_int(metrics: Mapping[str, Any], key: str, default: int = 0) -> int | None:
    if key not in metrics:
        return default
    val = metrics.get(key)
    return val if (type(val) is int and val >= 0) else None


def _paired_latency_majority(base_metrics: Mapping[str, Any], candidate_metrics: Mapping[str, Any]) -> bool:
    b_raw, c_raw = base_metrics.get("round_latencies_ms"), candidate_metrics.get("round_latencies_ms")
    if b_raw is None or c_raw is None:
        return True
    if isinstance(b_raw, (str, bytes)) or isinstance(c_raw, (str, bytes)) or not isinstance(b_raw, (list, tuple)) or not isinstance(c_raw, (list, tuple)):
        return False
    if not b_raw or len(b_raw) != len(c_raw):
        return False
    pairs = [(bv, cv) for b, c in zip(b_raw, c_raw) if (bv := finite_float(b)) is not None and (cv := finite_float(c)) is not None]
    if len(pairs) != len(b_raw):
        return False
    return sum(1 for bv, cv in pairs if cv < bv) > (len(pairs) / 2.0)


def _fail_verdict(reasons: list[str]) -> dict[str, Any]:
    return {
        "verdict": VERDICT_NEGATIVE, "passed": False, "subtraction_upgrade": False,
        "regression_reasons": reasons, "lift_reasons": [], "deltas": {}, "dimensions": {},
    }


def evaluate_pareto_verdict(
    base_metrics: Mapping[str, Any],
    candidate_metrics: Mapping[str, Any],
    judge_integrity: Mapping[str, Any],
    *,
    eviction_diagnosis: Mapping[str, Any] | None = None,
    evicted_noise_count: int = 0,
) -> dict[str, Any]:
    """Compute four-dimensional Pareto anti-negative-upgrade verdict (fail-closed)."""
    regressions: list[str] = []
    if not isinstance(judge_integrity, Mapping) or not bool(judge_integrity.get("valid")):
        regressions.append("golden_judge_tampered")
    if base_metrics.get("probe_ok") is False or candidate_metrics.get("probe_ok") is False:
        regressions.append("isolated_probe_failed")

    b_fp, c_fp = _num_or_fail(base_metrics, "fp_rate"), _num_or_fail(candidate_metrics, "fp_rate")
    b_rec, c_rec = _num_or_fail(base_metrics, "positive_recall"), _num_or_fail(candidate_metrics, "positive_recall")
    b_p50, c_p50 = _num_or_fail(base_metrics, "p50_ms"), _num_or_fail(candidate_metrics, "p50_ms")
    b_p95, c_p95 = _num_or_fail(base_metrics, "p95_ms"), _num_or_fail(candidate_metrics, "p95_ms")
    b_peak, c_peak = _num_or_fail(base_metrics, "peak_pre_invocation_chars", 0.0), _num_or_fail(candidate_metrics, "peak_pre_invocation_chars")
    b_avg, c_avg = _num_or_fail(base_metrics, "avg_pre_invocation_chars"), _num_or_fail(candidate_metrics, "avg_pre_invocation_chars")
    if any(v is None for v in (b_fp, c_fp, b_rec, c_rec, b_p50, c_p50, b_p95, c_p95, b_peak, c_peak, b_avg, c_avg)):
        return _fail_verdict(regressions + ["missing_or_nonfinite_metrics"])

    assert b_fp is not None and c_fp is not None and b_rec is not None and c_rec is not None
    assert b_p50 is not None and c_p50 is not None and b_p95 is not None and c_p95 is not None
    assert b_peak is not None and c_peak is not None and b_avg is not None and c_avg is not None

    b_adopt = _num_or_fail(base_metrics, "adoption_rate") if "adoption_rate" in base_metrics else None
    c_adopt = _num_or_fail(candidate_metrics, "adoption_rate") if "adoption_rate" in candidate_metrics else None
    b_caps = _non_bool_nonneg_int(base_metrics, "verified_capabilities", 0)
    c_caps = _non_bool_nonneg_int(candidate_metrics, "verified_capabilities", 0)
    c_cap_total = _non_bool_nonneg_int(candidate_metrics, "capability_checks_total", c_caps if c_caps is not None else 0)
    c_cap_passed = _non_bool_nonneg_int(candidate_metrics, "capability_checks_passed", c_caps if c_caps is not None else 0)
    c_evicted = _non_bool_nonneg_int(candidate_metrics, "evicted_noise_count", 0)
    invalid_range = (
        not (0.0 <= b_fp <= 1.0 and 0.0 <= c_fp <= 1.0 and 0.0 <= b_rec <= 1.0 and 0.0 <= c_rec <= 1.0)
        or any(v < 0.0 for v in (b_p50, c_p50, b_p95, c_p95, b_peak, c_peak, b_avg, c_avg))
        or ("adoption_rate" in base_metrics and (b_adopt is None or not (0.0 <= b_adopt <= 1.0)))
        or ("adoption_rate" in candidate_metrics and (c_adopt is None or not (0.0 <= c_adopt <= 1.0)))
        or any(v is None for v in (b_caps, c_caps, c_cap_total, c_cap_passed, c_evicted))
        or type(evicted_noise_count) is not int or evicted_noise_count < 0
        or (c_cap_total is not None and c_cap_passed is not None and c_cap_total > 0 and c_cap_passed > c_cap_total)
    )
    if invalid_range:
        return _fail_verdict(regressions + ["invalid_metric_range"])
    assert b_caps is not None and c_caps is not None and c_cap_total is not None and c_cap_passed is not None and c_evicted is not None

    c_perf_ok, c_ag_ok = bool(candidate_metrics.get("perf_resilience_ok", False)), bool(candidate_metrics.get("anti_goodhart_ok", False))
    eff_evicted = max(evicted_noise_count, c_evicted)
    p50_tol = max(LATENCY_ABS_TOLERANCE_MS, b_p50 * LATENCY_REL_TOLERANCE)
    p95_tol = max(LATENCY_ABS_TOLERANCE_MS, b_p95 * LATENCY_REL_TOLERANCE)
    adopt_improved = b_adopt is not None and c_adopt is not None and c_adopt > b_adopt
    strict_quality_lift = (c_fp < b_fp) or (c_rec > b_rec) or adopt_improved

    if c_fp > b_fp or c_fp > MAX_FP_RATE:
        regressions.append("fp_rate_regression")
    if c_rec < b_rec or c_rec < MIN_POSITIVE_RECALL:
        regressions.append("recall_regression")
    if not c_perf_ok or not c_ag_ok:
        regressions.append("resilience_or_antigoodhart_regression")
    if c_p95 > b_p95 + p95_tol or c_p50 > b_p50 + p50_tol:
        regressions.append("latency_regression")
    if c_peak > MAX_PRE_INVOCATION_CHARS:
        regressions.append("pre_invocation_budget_exceeded")
    if c_avg > b_avg and not strict_quality_lift:
        regressions.append("unjustified_prompt_bloat")
    if c_cap_total > 0 and c_cap_passed < c_cap_total:
        regressions.append("capability_self_check_failed")
    if c_caps < b_caps:
        regressions.append("capability_regression")

    deltas = {
        "fp_rate_delta": round(c_fp - b_fp, 6),
        "positive_recall_delta": round(c_rec - b_rec, 6),
        "p50_ms_delta": round(c_p50 - b_p50, 3),
        "p95_ms_delta": round(c_p95 - b_p95, 3),
        "peak_pre_invocation_chars_delta": round(c_peak - b_peak, 2),
        "avg_pre_invocation_chars_delta": round(c_avg - b_avg, 2),
        "verified_capabilities_delta": c_caps - b_caps,
        "evicted_noise_count": eff_evicted,
        "eviction_candidates_observed": int((eviction_diagnosis or {}).get("total_eviction_candidates", 0)),
    }

    lift_reasons: list[str] = []
    subtraction_signals: list[str] = []
    if not regressions:
        if c_fp < b_fp:
            lift_reasons.append("fp_rate_improved")
        if c_rec > b_rec:
            lift_reasons.append("positive_recall_improved")
        if adopt_improved:
            lift_reasons.append("adoption_rate_improved")
        if (c_avg - b_avg) <= -1.0:
            subtraction_signals.append("pre_invocation_chars_reduced")
        if (b_p95 - c_p95) >= p95_tol and (b_p50 - c_p50) >= p50_tol and _paired_latency_majority(base_metrics, candidate_metrics):
            subtraction_signals.append("p95_latency_improved")
        if eff_evicted > 0:
            subtraction_signals.append("low_adoption_noise_evicted")
        lift_reasons.extend(subtraction_signals)
        if c_caps > b_caps and (c_cap_total == 0 or c_cap_passed == c_cap_total):
            lift_reasons.append("verified_capability_added")

    subtraction_upgrade = bool(not regressions and subtraction_signals)
    verdict = VERDICT_NEGATIVE if regressions else (VERDICT_NET_POSITIVE if lift_reasons else VERDICT_NEUTRAL)
    dimensions = {
        "quality_and_anti_goodhart": "fail" if any(r in regressions for r in ("golden_judge_tampered", "fp_rate_regression", "recall_regression", "resilience_or_antigoodhart_regression")) else ("lift" if any(r in lift_reasons for r in ("fp_rate_improved", "positive_recall_improved", "adoption_rate_improved")) else "pass"),
        "latency_p50_p95": "fail" if "latency_regression" in regressions else ("lift" if "p95_latency_improved" in subtraction_signals else "pass"),
        "pre_invocation_budget": "fail" if any(r in regressions for r in ("pre_invocation_budget_exceeded", "unjustified_prompt_bloat")) else ("lift" if "pre_invocation_chars_reduced" in subtraction_signals else "pass"),
        "capability_and_subtraction_lift": "fail" if any(r in regressions for r in ("capability_self_check_failed", "capability_regression")) else ("lift" if ("verified_capability_added" in lift_reasons or "low_adoption_noise_evicted" in subtraction_signals) else "pass"),
    }
    return {
        "verdict": verdict,
        "passed": verdict == VERDICT_NET_POSITIVE,
        "subtraction_upgrade": subtraction_upgrade,
        "regression_reasons": regressions,
        "lift_reasons": lift_reasons,
        "deltas": deltas,
        "dimensions": dimensions,
    }


def run_upgrade_proof(
    base_root: Path | str,
    candidate_root: Path | str,
    *,
    data_dir: Path | str | None = None,
    window_days: int = DEFAULT_WINDOW_DAYS,
    rounds: int = DEFAULT_ROUNDS,
    now: datetime | str | None = None,
) -> dict[str, Any]:
    """Execute full dual-track isolated A/B upgrade proof and return ``sulde-upgrade-proof-v1``."""
    t0 = time.perf_counter()
    if type(window_days) is not int or not (MIN_WINDOW_DAYS <= window_days <= MAX_WINDOW_DAYS):
        raise ValueError(f"window_days must be an int in {MIN_WINDOW_DAYS}..{MAX_WINDOW_DAYS}")
    if type(rounds) is not int or not (MIN_ROUNDS <= rounds <= MAX_ROUNDS):
        raise ValueError(f"rounds must be an int in {MIN_ROUNDS}..{MAX_ROUNDS}")
    base_path = Path(base_root).expanduser().resolve()
    cand_path = Path(candidate_root).expanduser().resolve()
    if not base_path.is_dir():
        raise ValueError("base_root does not exist or is not a directory")
    if not cand_path.is_dir():
        raise ValueError("candidate_root does not exist or is not a directory")

    now_utc = resolve_now_utc(now)
    judge_integrity = verify_golden_judge_integrity(base_path, cand_path)
    telemetry = sample_redacted_telemetry(data_dir, window_days=window_days, now=now_utc)
    eviction_diagnosis = diagnose_low_adoption_evictions(telemetry)
    benchmark = run_interleaved_ab_benchmark(
        base_path, cand_path, rounds=rounds, telemetry_probes=telemetry["replay_probes"]
    )
    pareto = evaluate_pareto_verdict(
        benchmark["base"], benchmark["candidate"], judge_integrity, eviction_diagnosis=eviction_diagnosis
    )
    return {
        "schema": UPGRADE_PROOF_SCHEMA,
        "schema_version": SCHEMA_VERSION,
        "execution_authority": EXECUTION_AUTHORITY,
        "readonly_enforced": True,
        "model_coupling": MODEL_COUPLING,
        "model_selection_owner": MODEL_SELECTION_OWNER,
        "generated_at": now_utc.isoformat(),
        "base_label": _redact_root_label(base_path),
        "candidate_label": _redact_root_label(cand_path),
        "rounds": rounds,
        "window_days": window_days,
        "verdict": pareto["verdict"],
        "passed": pareto["passed"],
        "subtraction_upgrade": pareto["subtraction_upgrade"],
        "regression_reasons": pareto["regression_reasons"],
        "lift_reasons": pareto["lift_reasons"],
        "judge_integrity": judge_integrity,
        "benchmark": benchmark,
        "pareto": pareto,
        "telemetry_summary": {k: v for k, v in telemetry.items() if k != "replay_probes"},
        "telemetry_probe_count": len(telemetry.get("replay_probes") or ()),
        "eviction_diagnosis": eviction_diagnosis,
        "proof_duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }


def render_net_lift_receipt_markdown(report: Mapping[str, Any]) -> str:
    """Render a concise 1-page UTF-8 LF Markdown net-lift proof receipt."""
    bench = report.get("benchmark") or {}
    base, cand = bench.get("base") or {}, bench.get("candidate") or {}
    pareto = report.get("pareto") or {}
    deltas, dims = pareto.get("deltas") or {}, pareto.get("dimensions") or {}
    judge = report.get("judge_integrity") or {}
    evict = report.get("eviction_diagnosis") or {}

    lines = [
        f"# Sulde Anti-Negative-Upgrade Net-Lift Receipt (`{UPGRADE_PROOF_SCHEMA}`)", "",
        f"- **Verdict**: `{report.get('verdict')}` (`passed={str(bool(report.get('passed'))).lower()}`, `subtraction_upgrade={str(bool(report.get('subtraction_upgrade'))).lower()}`)",
        f"- **Generated At**: `{report.get('generated_at', '')}` | **Duration**: `{report.get('proof_duration_ms', 0)}` ms",
        f"- **Comparison**: `{report.get('base_label', '<REPO>/base')}` -> `{report.get('candidate_label', '<REPO>/candidate')}` (`rounds={report.get('rounds', 0)}`, interleaved `1` warmup + `{','.join(bench.get('schedule') or ())}`)",
        f"- **Governance**: `execution_authority={report.get('execution_authority', EXECUTION_AUTHORITY)}` | `model_coupling={report.get('model_coupling', MODEL_COUPLING)}` | `judge_integrity={str(bool(judge.get('valid'))).lower()}`",
        "", "## Four-Dimensional Interleaved A/B Delta Table", "",
        "| Dimension / Metric | Base | Candidate | Delta | Gate / Tolerance | Status |",
        "| :--- | ---: | ---: | ---: | :--- | :--- |",
        f"| Frozen Golden Judge Integrity | `{str(bool((judge.get('base') or {}).get('valid'))).lower()}` | `{str(bool((judge.get('candidate') or {}).get('valid'))).lower()}` | parity=`{str(bool(judge.get('valid'))).lower()}` | 100% LF SHA-256 parity | `{dims.get('quality_and_anti_goodhart', '-')}` |",
        f"| Golden False-Positive Rate | `{base.get('fp_rate', '-')}` | `{cand.get('fp_rate', '-')}` | `{deltas.get('fp_rate_delta', '-')}` | `<= base` & `<= {MAX_FP_RATE}` | `{dims.get('quality_and_anti_goodhart', '-')}` |",
        f"| Golden Positive Recall | `{base.get('positive_recall', '-')}` | `{cand.get('positive_recall', '-')}` | `{deltas.get('positive_recall_delta', '-')}` | `>= base` & `>= {MIN_POSITIVE_RECALL}` | `{dims.get('quality_and_anti_goodhart', '-')}` |",
        f"| Resilience / Anti-Goodhart | `{base.get('perf_resilience_ok')}/{base.get('anti_goodhart_ok')}` | `{cand.get('perf_resilience_ok')}/{cand.get('anti_goodhart_ok')}` | `-` | `True / True` | `{dims.get('quality_and_anti_goodhart', '-')}` |",
        f"| Hot-Path Latency `p50` (ms) | `{base.get('p50_ms', '-')}` | `{cand.get('p50_ms', '-')}` | `{deltas.get('p50_ms_delta', '-')}` | `<= +max({LATENCY_ABS_TOLERANCE_MS}ms, 10%)` | `{dims.get('latency_p50_p95', '-')}` |",
        f"| Hot-Path Latency `p95` (ms) | `{base.get('p95_ms', '-')}` | `{cand.get('p95_ms', '-')}` | `{deltas.get('p95_ms_delta', '-')}` | `<= +max({LATENCY_ABS_TOLERANCE_MS}ms, 10%)` | `{dims.get('latency_p50_p95', '-')}` |",
        f"| PreInvocation Peak Chars | `{base.get('peak_pre_invocation_chars', '-')}` | `{cand.get('peak_pre_invocation_chars', '-')}` | `{deltas.get('peak_pre_invocation_chars_delta', '-')}` | `<= {MAX_PRE_INVOCATION_CHARS}` chars | `{dims.get('pre_invocation_budget', '-')}` |",
        f"| PreInvocation Avg Chars | `{base.get('avg_pre_invocation_chars', '-')}` | `{cand.get('avg_pre_invocation_chars', '-')}` | `{deltas.get('avg_pre_invocation_chars_delta', '-')}` | No unjustified bloat | `{dims.get('pre_invocation_budget', '-')}` |",
        f"| Verified Capabilities | `{base.get('verified_capabilities', 0)}` | `{cand.get('verified_capabilities', 0)}` | `{deltas.get('verified_capabilities_delta', 0)}` | `100%` self-check pass | `{dims.get('capability_and_subtraction_lift', '-')}` |",
        "", "## Low-Adoption Eviction Ratchet", "",
    ]
    cands = evict.get("eviction_candidates") or []
    if cands:
        lines.extend([
            "| Item ID | Source | Injected | Adopted | Wasted | Adoption Rate | Action |",
            "| :--- | :--- | ---: | ---: | ---: | ---: | :--- |",
        ])
        for item in cands[:10]:
            lines.append(
                f"| `{item.get('item_id')}` | `{item.get('source_kind')}` | {item.get('injected_count')} "
                f"| {item.get('adopted_count')} | {item.get('wasted_injections')} "
                f"| {float(item.get('adoption_rate', 0.0)):.1%} | `{item.get('recommended_action')}` |"
            )
    else:
        lines.append(
            f"- None (no items with `>= {LOW_ADOPTION_MIN_INJECTIONS}` injections and `< {LOW_ADOPTION_RATE_THRESHOLD:.0%}` adoption in window)."
        )
    lines.extend([
        "", "## Verdict Summary", "",
        f"- **Lift Reasons**: `{', '.join(report.get('lift_reasons') or ()) or 'none'}`",
        f"- **Regression Reasons**: `{', '.join(report.get('regression_reasons') or ()) or 'none'}`",
    ])
    return "\n".join(lines) + "\n"
