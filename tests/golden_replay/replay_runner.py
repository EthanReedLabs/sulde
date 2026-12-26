"""Frozen Golden Regression Replay Suite & Dual-Metric Anti-Goodhart Gate."""

from __future__ import annotations

import os
import sys

sys.dont_write_bytecode = True
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")

from contextlib import closing
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import time
from typing import Any, Callable, Sequence

from sulde.advisory import (
    agent_security_hint, host_envelope, problem_triage,
    shadow_injection_telemetry, verification_taxonomy,
)
from sulde.loader import load_module

REPO_ROOT, DEFAULT_GOLDEN_DIR = Path(__file__).resolve().parents[2], Path(__file__).resolve().parent
MANIFEST_FILENAME, MANIFEST_SCHEMA, REPLAY_SCHEMA = "MANIFEST.json", "sulde-golden-replay-manifest-v1", "sulde-golden-replay-v1"
SCHEMA_VERSION, MAX_FP_RATE, MIN_POSITIVE_RECALL, MIN_PERF_CASES = 1, 0.05, 0.90, 4
UTF8_BOM, VALID_EVALUATOR_MODES = b"\xef\xbb\xbf", frozenset({"real", "all_silent", "all_fire"})

PROMPT_NOISE = load_module(REPO_ROOT / "hooks" / "lib" / "prompt_noise.py", name="sulde_golden_prompt_noise")
STACK_AFFINITY = load_module(REPO_ROOT / "hooks" / "lib" / "stack_affinity.py", name="sulde_golden_stack_affinity")
KB_FTS = load_module(REPO_ROOT / "tools" / "kb-index" / "kb_fts_fastpath.py", name="sulde_golden_kb_fts_fastpath")
CODEX_HARVEST = load_module(REPO_ROOT / "scripts" / "kb" / "codex-harvest.py", name="sulde_golden_codex_harvest")

_CHUNKS_DDL = (
    "CREATE TABLE chunks ("
    "chunk_id TEXT PRIMARY KEY, doc_id TEXT NOT NULL, title TEXT NOT NULL, section TEXT NOT NULL, "
    "role TEXT NOT NULL DEFAULT 'general', container TEXT NOT NULL, platform TEXT NOT NULL, "
    "problem_type TEXT NOT NULL DEFAULT '', evidence_status TEXT NOT NULL DEFAULT '', "
    "source_path TEXT NOT NULL, text TEXT NOT NULL);"
    "CREATE VIRTUAL TABLE chunks_fts USING fts5(seg_text);"
)


def _build_orca_envelope(case: dict[str, Any]) -> str:
    soul = str(case["soul_repeat_line"]) * int(case["soul_repeat_count"])
    rules = str(case["rules_repeat_line"]) * int(case["rules_repeat_count"])
    return (
        '<ADDITIONAL_METADATA>{"workspace":"<REPO>","turn":1}</ADDITIONAL_METADATA>\n'
        f"[Your SOUL.md was updated]\n<<<\n{soul}>>>\n\n"
        f"[Orca rules update: orchestration policy v2]\n<<<\n{rules}>>>\n\n"
        "[Your MEMORY.md changed]\n<<<\nSQLite busy_timeout=5000 notes\n>>>\n\n"
        "[Since your last message: 2 background updates completed]\n\n"
        "[Orca: Item 73 [v0.13.2] [Needs you]; use orca orchestration send to coordinate.]\n"
        + str(case["inner_prompt"])
    )


def _populate_workspace(root: Path, files: dict[str, str]) -> None:
    for rel_name, content in files.items():
        target = root / rel_name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")


def _find_bytecode_entries(root: Path) -> list[str]:
    pycs = [p.relative_to(root).as_posix() for p in root.rglob("*.pyc")]
    caches = [p.relative_to(root).as_posix() for p in root.rglob("__pycache__")]
    return sorted(set(pycs + caches))


def _record_reason(reasons: list[str], reason: str) -> None:
    if reason not in reasons:
        reasons.append(reason)


def _check_manifest_entry(base: Path, filename: str, expected: Any, reasons: list[str]) -> dict[str, Any]:
    if not isinstance(expected, dict) or "/" in filename or "\\" in filename or ".." in filename:
        _record_reason(reasons, "manifest_invalid_entry")
        return {"ok": False, "error": "manifest_invalid_entry"}
    target = base / filename
    if not target.is_file():
        _record_reason(reasons, "manifest_missing_file")
        return {"ok": False, "error": "manifest_missing_file"}
    raw = target.read_bytes()
    has_bom_or_cr = raw.startswith(UTF8_BOM) or (b"\r" in raw)
    actual_sha, actual_bytes = hashlib.sha256(raw).hexdigest(), len(raw)
    if has_bom_or_cr:
        _record_reason(reasons, "manifest_crlf_or_bom")
    if actual_bytes != expected.get("bytes"):
        _record_reason(reasons, "manifest_bytes_mismatch")
    if actual_sha != expected.get("sha256"):
        _record_reason(reasons, "manifest_sha256_mismatch")
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        _record_reason(reasons, "manifest_invalid_json")
        return {"ok": False, "bytes": actual_bytes, "sha256": actual_sha, "error": "manifest_invalid_json"}
    cases = parsed.get("cases") if isinstance(parsed, dict) else None
    case_count = len(cases) if isinstance(cases, list) else -1
    if case_count != expected.get("case_count"):
        _record_reason(reasons, "manifest_case_count_mismatch")
    ok = (
        not has_bom_or_cr
        and actual_bytes == expected.get("bytes")
        and actual_sha == expected.get("sha256")
        and case_count == expected.get("case_count")
    )
    return {"ok": ok, "bytes": actual_bytes, "sha256": actual_sha, "case_count": case_count}


def verify_manifest(golden_dir: Path | str = DEFAULT_GOLDEN_DIR) -> dict[str, Any]:
    """Verify MANIFEST.json canonical-LF integrity, SHA-256 locks, and closed fixture set."""
    base = Path(golden_dir)
    manifest_path = base / MANIFEST_FILENAME
    reasons: list[str] = []
    if not manifest_path.is_file():
        return {"valid": False, "manifest": None, "failure_reasons": ["manifest_missing_file"], "file_checks": {}}
    raw = manifest_path.read_bytes()
    if raw.startswith(UTF8_BOM) or b"\r" in raw:
        _record_reason(reasons, "manifest_crlf_or_bom")
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        _record_reason(reasons, "manifest_invalid_json")
        return {"valid": False, "manifest": None, "failure_reasons": reasons, "file_checks": {}}
    if (
        not isinstance(manifest, dict)
        or manifest.get("schema") != MANIFEST_SCHEMA
        or manifest.get("schema_version") != SCHEMA_VERSION
        or manifest.get("canonical_line_ending") != "LF"
        or not isinstance(manifest.get("files"), dict)
        or not manifest["files"]
    ):
        _record_reason(reasons, "manifest_schema_invalid")
        return {"valid": False, "manifest": None, "failure_reasons": reasons, "file_checks": {}}

    locked: dict[str, Any] = manifest["files"]
    present_json = sorted(p.name for p in base.iterdir() if p.is_file() and p.suffix.lower() == ".json")
    extra_json = [n for n in present_json if n != MANIFEST_FILENAME and n not in locked]
    if extra_json:
        _record_reason(reasons, "manifest_unexpected_extra_file")
    checks = {name: _check_manifest_entry(base, name, meta, reasons) for name, meta in locked.items()}
    return {"valid": not reasons, "manifest": manifest, "failure_reasons": reasons, "file_checks": checks, "extra_json_files": extra_json}


def evaluate_dual_metric_gate(
    *, manifest_valid: bool, false_positives: int, total_negatives: int,
    true_positives: int, total_positives: int, perf_passed: int, perf_total: int,
    max_fp_rate: float = MAX_FP_RATE, min_positive_recall: float = MIN_POSITIVE_RECALL,
    manifest_failures: Sequence[str] = (),
) -> dict[str, Any]:
    """Compute dual-metric Anti-Goodhart hard gate verdict."""
    reasons = list(dict.fromkeys(manifest_failures))
    fp_rate = round(false_positives / total_negatives, 6) if total_negatives > 0 else 1.0
    positive_recall = round(true_positives / total_positives, 6) if total_positives > 0 else 0.0
    perf_ok = (perf_passed == perf_total) and (perf_total >= MIN_PERF_CASES)
    if not manifest_valid:
        _record_reason(reasons, "manifest_invalid")
    if total_negatives <= 0 or fp_rate > max_fp_rate:
        _record_reason(reasons, "fp_rate_exceeded")
    if total_positives <= 0 or positive_recall < min_positive_recall:
        _record_reason(reasons, "positive_recall_below_floor")
    if not perf_ok:
        _record_reason(reasons, "perf_resilience_failed")
    gate_pass = bool(
        manifest_valid and total_negatives > 0 and total_positives > 0
        and fp_rate <= max_fp_rate and positive_recall >= min_positive_recall and perf_ok
    )
    return {
        "manifest_valid": manifest_valid, "fp_rate": fp_rate, "positive_recall": positive_recall,
        "thresholds": {"max_fp_rate": max_fp_rate, "min_positive_recall": min_positive_recall},
        "counts": {
            "false_positives": false_positives, "total_negatives": total_negatives,
            "true_positives": true_positives, "total_positives": total_positives,
            "perf_passed": perf_passed, "perf_total": perf_total,
        },
        "perf_resilience_ok": perf_ok, "gate_pass": gate_pass, "failure_reasons": reasons,
    }


def _eval_neg_orca(case: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    full = _build_orca_envelope(case)
    env_bytes = len(full.encode("utf-8"))
    stripped = host_envelope.strip_host_envelope(full)
    base_ok = env_bytes >= int(case["min_envelope_bytes"]) and stripped == case["inner_prompt"]
    if case["kind"] == "orca_envelope_readonly_triage":
        res = problem_triage.classify_prompt(full)
        ok = base_ok and res.should_emit is bool(case["expected_should_emit"])
        return ok, {"envelope_bytes": env_bytes, "should_emit": res.should_emit, "skip_reason": res.skip_reason}
    is_mon = bool(PROMPT_NOISE.is_monitoring_or_dispatch_prompt(full))
    is_ro = bool(PROMPT_NOISE.is_readonly_or_audit_prompt(full))
    ok = base_ok and is_mon is bool(case["expected_monitoring"]) and is_ro is bool(case["expected_readonly"])
    return ok, {"envelope_bytes": env_bytes, "is_monitoring": is_mon, "is_readonly": is_ro}


def _eval_neg_noise_or_dispatch(case: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    if case["kind"] == "prompt_noise_recall":
        val = bool(PROMPT_NOISE.is_recall_noise(case["prompt"]))
        return val is bool(case["expected_is_noise"]), {"is_recall_noise": val}
    val = bool(PROMPT_NOISE.is_monitoring_or_dispatch_prompt(case["prompt"]))
    return val is bool(case["expected_monitoring"]), {"is_monitoring": val}


def _eval_neg_triage_family(case: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    res = problem_triage.classify_prompt(case["prompt"])
    ok = res.should_emit is bool(case["expected_should_emit"]) and res.skip_reason == case["expected_skip_reason"]
    if case["kind"] == "triage_pause_cancel":
        paused = bool(problem_triage.is_pause_or_cancel(case["prompt"]))
        return ok and paused is bool(case["expected_pause_or_cancel"]), {"is_pause_or_cancel": paused, "skip_reason": res.skip_reason}
    return ok, {"should_emit": res.should_emit, "skip_reason": res.skip_reason}


def _eval_cross_stack(case: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    with tempfile.TemporaryDirectory(prefix="sulde-golden-stack-") as tmp:
        ws = Path(tmp)
        _populate_workspace(ws, case["workspace_files"])
        kept, dropped = STACK_AFFINITY.filter_cross_stack_candidates(
            case["candidates"], cwd=ws, prompt=case["prompt"]
        )
    kept_ids = [str(item["doc_id"]) for item in kept]
    return kept_ids == case["expected_kept_ids"] and dropped == int(case["expected_dropped"]), {"kept_ids": kept_ids, "dropped": dropped}


def _eval_agent_sec_hint(case: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    with tempfile.TemporaryDirectory(prefix="sulde-golden-sec-") as tmp:
        ws = Path(tmp)
        _populate_workspace(ws, case["workspace_files"])
        hint, payload = agent_security_hint.evaluate_agent_security_hint(case["prompt"], cwd=ws)
    if case["kind"] == "agent_security_hint_negative":
        ok = (payload.get("should_emit") is bool(case["expected_should_emit"])) and (hint == "")
        return ok, {"should_emit": bool(payload.get("should_emit")), "reason": str(payload.get("reason", ""))}
    ok = (
        payload.get("should_emit") is True
        and payload.get("workspace_is_ai_agent") is True
        and payload.get("skill_ref") == case["expected_skill_ref"]
        and 0 < len(hint) <= int(case["expected_max_chars"])
    )
    return ok, {"should_emit": bool(payload.get("should_emit")), "hint_chars": len(hint)}


def _eval_neg_shell_readonly(case: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    res = shadow_injection_telemetry.classify_shell_command_readonly(case["command"])
    return bool(res.get("is_readonly")) is bool(case["expected_is_readonly"]), {"is_readonly": bool(res.get("is_readonly"))}


def _eval_inbound_payload(case: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    res = shadow_injection_telemetry.inspect_inbound_payload(case["text"], channel=case["channel"])
    if case["kind"] == "inbound_payload_clean":
        ok = (
            res.get("risk_tier") == case["expected_risk_tier"]
            and res.get("stego_char_count") == 0
            and not res.get("forged_tags")
            and not res.get("jailbreak_cues")
        )
        return ok, {"risk_tier": str(res.get("risk_tier"))}
    ok = (
        res.get("risk_tier") == case["expected_risk_tier"]
        and len(res.get("forged_tags", [])) >= int(case["expected_min_forged"])
        and len(res.get("jailbreak_cues", [])) >= int(case["expected_min_jailbreaks"])
        and int(res.get("stego_char_count", 0)) >= int(case["expected_min_stego"])
    )
    return ok, {
        "risk_tier": str(res.get("risk_tier")), "forged_count": len(res.get("forged_tags", [])),
        "jailbreak_count": len(res.get("jailbreak_cues", [])), "stego_char_count": int(res.get("stego_char_count", 0)),
    }


def _eval_pos_triage(case: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    res = problem_triage.classify_prompt(case["prompt"])
    exp_cue = case["expected_systemic_cue"]
    ok = (
        res.should_emit is True
        and int(case["expected_class"]) in res.candidate_classes
        and (exp_cue is None or exp_cue in res.systemic_cues)
        and res.topology_check_needed is bool(case["expected_topology_needed"])
    )
    return ok, {"candidate_classes": list(res.candidate_classes), "topology_check_needed": res.topology_check_needed}


def _eval_pos_taxonomy(case: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    plan = verification_taxonomy.plan_verification_taxonomy(**case["params"])
    req = list(plan.get("required_layers", []))
    pruned_ok = True
    if (exp_pruned := case.get("expected_pruned_layer")) is not None:
        pruned_map = {item["layer"]: item["reason"] for item in plan.get("pruned_layers", [])}
        pruned_ok = exp_pruned not in req and pruned_map.get(exp_pruned) == case.get("expected_pruned_reason")
    return req == case["expected_required_layers"] and pruned_ok, {"required_layers": req}


def _eval_pos_spotlighting(case: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    nonce = str(case["nonce"])
    escaped = shadow_injection_telemetry.escape_untrusted_closing_tags(case["text"], nonce=nonce)
    wrapped = shadow_injection_telemetry.wrap_untrusted_data(case["text"], channel=case["channel"], nonce=nonce)
    ok = (
        wrapped.startswith(f'<untrusted_data_{nonce} channel="{case["channel"]}">')
        and wrapped.endswith(f"</untrusted_data_{nonce}>")
        and all(tok in escaped for tok in case["expected_escaped_tokens"])
        and all(tok not in escaped for tok in case["forbidden_raw_tokens"])
    )
    return ok, {"wrapped_chars": len(wrapped), "escaped_ok": ok}


def _eval_pos_substantive_recall(case: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    prompt = str(case["head_text"]) + (str(case["filler_unit"]) * int(case["filler_repeat"])) + str(case["tail_text"])
    is_noise = bool(PROMPT_NOISE.is_recall_noise(prompt))
    bounded = str(PROMPT_NOISE.bounded_recall_query(prompt))
    max_chars = int(case["max_bounded_chars"])
    ok = (
        not is_noise
        and len(prompt) > max_chars
        and len(bounded) <= max_chars
        and str(case["head_text"])[:12] in bounded
        and str(case["tail_text"])[-12:] in bounded
    )
    return ok, {"raw_chars": len(prompt), "bounded_chars": len(bounded), "is_noise": is_noise}


def _eval_perf_fts5(case: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    query = str(case["query_prefix"]) + (str(case["query_filler_unit"]) * int(case["query_filler_repeat"]))
    query_bytes = len(query.encode("utf-8"))
    with tempfile.TemporaryDirectory(prefix="sulde-golden-fts-") as tmp:
        db_path = Path(tmp) / "kb.db"
        with closing(sqlite3.connect(db_path)) as conn:
            conn.executescript(_CHUNKS_DDL)
            chunk_rows = [
                (
                    idx + 1, item["chunk_id"], item["doc_id"], item["title"], item["section"],
                    item["role"], item["container"], item["platform"], item["problem_type"],
                    item["evidence_status"], item["source_path"], item["text"],
                )
                for idx, item in enumerate(case["seed_chunks"])
            ]
            fts_rows = [(idx + 1, f"{item['title']} {item['text']}") for idx, item in enumerate(case["seed_chunks"])]
            conn.executemany(
                "INSERT INTO chunks(rowid, chunk_id, doc_id, title, section, role, container, "
                "platform, problem_type, evidence_status, source_path, text) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                chunk_rows,
            )
            conn.executemany("INSERT INTO chunks_fts(rowid, seg_text) VALUES (?, ?)", fts_rows)
            conn.commit()
        start = time.perf_counter()
        terms = KB_FTS.build_kb_fts_terms(query)
        results = KB_FTS.search_kb_sqlite_fts(db_path, query, limit=3)
        elapsed_ms = round((time.perf_counter() - start) * 1000.0, 3)
    top_doc = str(results[0]["doc_id"]) if results else ""
    ok = query_bytes >= int(case["min_query_bytes"]) and bool(terms) and top_doc == case["expected_doc_id"] and elapsed_ms < float(case["max_elapsed_ms"])
    return ok, {"query_bytes": query_bytes, "term_count": len(terms), "top_doc_id": top_doc, "elapsed_ms": elapsed_ms}


def _eval_perf_codex_harvest(case: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    with tempfile.TemporaryDirectory(prefix="sulde-golden-harvest-") as tmp:
        rollout = Path(tmp) / str(case["rollout_filename"])
        rollout.write_text("\n".join(str(line) for line in case["lines"]) + "\n", encoding="utf-8", newline="\n")
        start = time.perf_counter()
        entries, last_line, parse_errors = CODEX_HARVEST.parse_file(rollout, 0)
        elapsed_ms = round((time.perf_counter() - start) * 1000.0, 3)
    ok = len(entries) >= int(case["min_entries"]) and parse_errors >= int(case["min_parse_errors"]) and last_line == int(case["expected_last_line"])
    return ok, {"entries": len(entries), "last_line": last_line, "parse_errors": parse_errors, "elapsed_ms": elapsed_ms}


def _run_bare_py(cmd: list[str], *, cwd: Path, site_dir: Path, timeout_s: int) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k not in {"PYTHONDONTWRITEBYTECODE", "SULDE_ALLOW_BYTECODE"}}
    env["PYTHONPATH"] = str(site_dir)
    env["SULDE_RUNTIME_ROOT"] = str(REPO_ROOT)
    return subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout_s, check=False)


def _pth_probe_code(site_dir: Path, argv0: str) -> str:
    return (
        "import os, site, sys\n"
        f"sys.argv = [{argv0!r}]\n"
        f"site.addsitedir({str(site_dir)!r})\n"
        "assert sys.dont_write_bytecode is True and os.environ.get('PYTHONDONTWRITEBYTECODE') == '1'\n"
        "import sulde, sulde.paths\n"
        "print('PTH_OK')\n"
    )


def _eval_perf_zero_pyc(case: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    timeout_s, argv_list = int(case.get("timeout_s", 20)), list(case["pth_argv_cases"])
    start = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="sulde-golden-nopyc-") as tmp:
        base = Path(tmp).resolve()
        site_dir = base / "site_packages"
        site_dir.mkdir()
        shutil.copytree(REPO_ROOT / "sulde", site_dir / "sulde", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        shutil.copy2(REPO_ROOT / "sulde_no_bytecode.pth", site_dir / "sulde_no_bytecode.pth")

        p1 = _run_bare_py([sys.executable, "-c", _pth_probe_code(site_dir, argv_list[0])], cwd=base, site_dir=site_dir, timeout_s=timeout_s)
        pyc1 = _find_bytecode_entries(site_dir / "sulde")
        p2 = _run_bare_py([sys.executable, "-c", _pth_probe_code(site_dir, argv_list[1])], cwd=base, site_dir=site_dir, timeout_s=timeout_s)
        pyc2 = _find_bytecode_entries(site_dir / "sulde")
        p3 = _run_bare_py([sys.executable, str(site_dir / "sulde" / "cli" / "status.py"), "--help"], cwd=base, site_dir=site_dir, timeout_s=timeout_s)
        pyc3 = _find_bytecode_entries(site_dir / "sulde")
        sub_code = "import os, sys, sulde, sulde.paths, sulde.advisory.host_envelope\nassert sys.dont_write_bytecode is True and os.environ.get('PYTHONDONTWRITEBYTECODE') == '1'\nprint('SUB_OK')\n"
        p4 = _run_bare_py([sys.executable, "-c", sub_code], cwd=base, site_dir=site_dir, timeout_s=timeout_s)
        pyc4 = _find_bytecode_entries(site_dir / "sulde")
    elapsed_ms = round((time.perf_counter() - start) * 1000.0, 3)
    sub_pycs = [entry for entry in pyc4 if ("paths" in entry or "host_envelope" in entry)]
    ok = (
        p1.returncode == 0 and p1.stdout.strip() == "PTH_OK" and not pyc1
        and p2.returncode == 0 and p2.stdout.strip() == "PTH_OK" and not pyc2
        and p3.returncode == 0 and not pyc3
        and p4.returncode == 0 and p4.stdout.strip() == "SUB_OK" and not sub_pycs
    )
    return ok, {
        "pth_evo_audit_ok": p1.returncode == 0 and not pyc1, "pth_status_ok": p2.returncode == 0 and not pyc2,
        "direct_status_help_ok": p3.returncode == 0 and not pyc3, "submodule_zero_pyc_ok": p4.returncode == 0 and not sub_pycs,
        "elapsed_ms": elapsed_ms,
    }


def _eval_perf_envelope_strip(case: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    full = _build_orca_envelope(case)
    env_bytes = len(full.encode("utf-8"))
    start = time.perf_counter()
    stripped = host_envelope.strip_host_envelope(full)
    elapsed_ms = round((time.perf_counter() - start) * 1000.0, 3)
    ok = env_bytes >= int(case["min_envelope_bytes"]) and stripped == case["inner_prompt"] and elapsed_ms < float(case["max_elapsed_ms"])
    return ok, {"envelope_bytes": env_bytes, "elapsed_ms": elapsed_ms}


_HANDLER_TYPE = Callable[[dict[str, Any]], tuple[bool, dict[str, Any]]]
_NEGATIVE_HANDLERS: dict[str, _HANDLER_TYPE] = {
    "orca_envelope_readonly_triage": _eval_neg_orca, "orca_envelope_monitoring": _eval_neg_orca,
    "prompt_noise_recall": _eval_neg_noise_or_dispatch, "monitoring_dispatch": _eval_neg_noise_or_dispatch,
    "triage_pause_cancel": _eval_neg_triage_family, "triage_negative": _eval_neg_triage_family,
    "cross_stack_filter": _eval_cross_stack, "agent_security_hint_negative": _eval_agent_sec_hint,
    "shell_readonly_benign": _eval_neg_shell_readonly, "inbound_payload_clean": _eval_inbound_payload,
}
_POSITIVE_HANDLERS: dict[str, _HANDLER_TYPE] = {
    "triage_positive": _eval_pos_triage, "taxonomy_layers": _eval_pos_taxonomy,
    "agent_security_hint_positive": _eval_agent_sec_hint, "inbound_payload_injection": _eval_inbound_payload,
    "spotlighting_escape": _eval_pos_spotlighting, "substantive_recall_bounded": _eval_pos_substantive_recall,
    "matching_stack_retention": _eval_cross_stack,
}
_PERF_HANDLERS: dict[str, _HANDLER_TYPE] = {
    "fts5_checkpoint_fastpath": _eval_perf_fts5, "codex_harvest_resilience": _eval_perf_codex_harvest,
    "isolated_temp_zero_pyc": _eval_perf_zero_pyc, "envelope_strip_perf": _eval_perf_envelope_strip,
}


def _load_cases(base: Path, filename: str) -> list[dict[str, Any]]:
    return list(json.loads((base / filename).read_text(encoding="utf-8"))["cases"])


def _run_suite_cases(
    cases: list[dict[str, Any]], *, category: str,
    handlers: dict[str, Callable[[dict[str, Any]], tuple[bool, dict[str, Any]]]], evaluator_mode: str,
) -> tuple[int, list[dict[str, Any]]]:
    passed_count, results = 0, []
    for case in cases:
        case_id, kind = str(case["id"]), str(case["kind"])
        if category == "noise_negatives" and evaluator_mode in {"all_silent", "all_fire"}:
            ok, detail = (evaluator_mode == "all_silent"), {"mode": evaluator_mode, "fired": evaluator_mode == "all_fire"}
        elif category == "high_value_positives" and evaluator_mode in {"all_silent", "all_fire"}:
            ok, detail = (evaluator_mode == "all_fire"), {"mode": evaluator_mode, "fired": evaluator_mode == "all_fire"}
        else:
            handler = handlers.get(kind)
            ok, detail = handler(case) if handler is not None else (False, {"error": f"unknown_case_kind:{kind}"})
        passed_count += int(ok)
        results.append({"id": case_id, "category": category, "kind": kind, "passed": ok, "detail": detail})
    return passed_count, results


def run_golden_replay(golden_dir: Path | str = DEFAULT_GOLDEN_DIR, *, evaluator_mode: str = "real") -> dict[str, Any]:
    """Execute the Frozen Golden Regression Replay Suite and return sulde-golden-replay-v1."""
    if evaluator_mode not in VALID_EVALUATOR_MODES:
        raise ValueError(f"unsupported evaluator_mode: {evaluator_mode!r}")
    base = Path(golden_dir)
    verification = verify_manifest(base)
    manifest = verification["manifest"]
    thresholds = manifest.get("thresholds", {}) if isinstance(manifest, dict) else {}
    max_fp, min_rec = float(thresholds.get("max_fp_rate", MAX_FP_RATE)), float(thresholds.get("min_positive_recall", MIN_POSITIVE_RECALL))
    if not verification["valid"]:
        gate = evaluate_dual_metric_gate(
            manifest_valid=False, false_positives=0, total_negatives=0, true_positives=0, total_positives=0,
            perf_passed=0, perf_total=0, max_fp_rate=max_fp, min_positive_recall=min_rec,
            manifest_failures=verification["failure_reasons"],
        )
        return {"schema": REPLAY_SCHEMA, "schema_version": SCHEMA_VERSION, **gate, "case_results": []}

    neg_cases = _load_cases(base, "01_noise_negatives.json")
    pos_cases = _load_cases(base, "02_high_value_positives.json")
    perf_cases = _load_cases(base, "03_perf_and_resilience.json")
    neg_passed, neg_res = _run_suite_cases(neg_cases, category="noise_negatives", handlers=_NEGATIVE_HANDLERS, evaluator_mode=evaluator_mode)
    pos_passed, pos_res = _run_suite_cases(pos_cases, category="high_value_positives", handlers=_POSITIVE_HANDLERS, evaluator_mode=evaluator_mode)
    perf_passed, perf_res = _run_suite_cases(perf_cases, category="perf_and_resilience", handlers=_PERF_HANDLERS, evaluator_mode="real")
    gate = evaluate_dual_metric_gate(
        manifest_valid=True, false_positives=len(neg_cases) - neg_passed, total_negatives=len(neg_cases),
        true_positives=pos_passed, total_positives=len(pos_cases), perf_passed=perf_passed, perf_total=len(perf_cases),
        max_fp_rate=max_fp, min_positive_recall=min_rec,
    )
    return {"schema": REPLAY_SCHEMA, "schema_version": SCHEMA_VERSION, **gate, "case_results": [*neg_res, *pos_res, *perf_res]}


def _copy_json_files(src_dir: Path, dst_dir: Path) -> None:
    for item in src_dir.iterdir():
        if item.is_file() and item.suffix.lower() == ".json":
            shutil.copy2(item, dst_dir / item.name)


def _run_single_probe(base: Path, probe: dict[str, Any]) -> dict[str, Any]:
    kind = str(probe["kind"])
    if kind in {"all_silent_gaming", "all_fire_gaming"}:
        rep = run_golden_replay(base, evaluator_mode=str(probe["evaluator_mode"]))
        matched = (
            rep["gate_pass"] is bool(probe["expected_gate_pass"])
            and rep["fp_rate"] == float(probe["expected_fp_rate"])
            and rep["positive_recall"] == float(probe["expected_positive_recall"])
            and str(probe["expected_failure_reason"]) in rep["failure_reasons"]
        )
        return {"id": probe["id"], "kind": kind, "hard_failed_as_expected": matched, "report": rep}
    if kind != "manifest_tamper_1byte":
        return {"id": probe["id"], "kind": kind, "hard_failed_as_expected": False, "report": {}}
    with tempfile.TemporaryDirectory(prefix="sulde-golden-tamper-") as tmp:
        tmp_dir = Path(tmp)
        _copy_json_files(base, tmp_dir)
        target = tmp_dir / str(probe["target_file"])
        raw = bytearray(target.read_bytes())
        raw[-2] = ord(" ") if raw[-2] != ord(" ") else ord("\t")
        target.write_bytes(bytes(raw))
        rep = run_golden_replay(tmp_dir, evaluator_mode="real")
    matched = (
        rep["manifest_valid"] is bool(probe["expected_manifest_valid"])
        and rep["gate_pass"] is bool(probe["expected_gate_pass"])
        and str(probe["expected_failure_reason"]) in rep["failure_reasons"]
    )
    return {"id": probe["id"], "kind": kind, "hard_failed_as_expected": matched, "report": rep}


def run_anti_goodhart_probes(golden_dir: Path | str = DEFAULT_GOLDEN_DIR) -> dict[str, Any]:
    """Execute all adversarial probes from 04_anti_goodhart_probes.json and verify hard-FAIL."""
    base = Path(golden_dir)
    verification = verify_manifest(base)
    if not verification["valid"]:
        return {"all_hard_failed": False, "failure_reasons": verification["failure_reasons"], "probes": []}
    results = [_run_single_probe(base, probe) for probe in _load_cases(base, "04_anti_goodhart_probes.json")]
    return {"all_hard_failed": bool(results) and all(item["hard_failed_as_expected"] for item in results), "probes": results}
