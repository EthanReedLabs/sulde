"""Compact, hardcoded-expectation & hermetic FTS5 tests for Sulde B-16 AI Eval QA."""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import closing
import json
import math
from pathlib import Path
import re
import tempfile
from types import MappingProxyType
import unittest

from sulde.advisory import ai_eval_qa as qa, evo_audit, verification_taxonomy as vt
from sulde.loader import load_module, load_runtime_module

ROOT = Path(__file__).resolve().parents[1]
SED = load_module(ROOT / "scripts" / "kb" / "sedimentation_schema.py", name="b16_sed_schema")
for _mod in ("storage", "search_contract"):
    load_runtime_module(f"tools/kb-index/{_mod}.py", name=_mod)
kb_common = load_runtime_module("tools/kb-index/common.py", name="common")
kb_fts_fastpath = load_runtime_module("tools/kb-index/kb_fts_fastpath.py", name="kb_fts_fastpath")

CARD_REL = "knowledge/anti-patterns/0263-ai-pipeline-blind-probe-pointer-grounding-and-cue-bias.md"
_ASCII_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{1,63}")
_CJK_RE = re.compile(r"[\u3400-\u9fff]+")
_NON_TEST_FILES = (
    "sulde/advisory/ai_eval_qa.py",
    "spec/verification-taxonomy.md",
    "skills/dev/code-review/SKILL.md",
    "skills/coordinator/multi-source-review/SKILL.md",
)


_SYNTH_AP_0263 = (
    "---\ndoc_id: ap-0263\ncontainer: anti-patterns\nplatform: cross\n"
    "summary: AI Pipeline Blind Probe Pointer Grounding and Cue Bias\nsedimentation_schema: 2\nproblem_type: design-decision\nevidence_status: verified\n---\n\n"
    "# 0263 — AI Pipeline Blind Probe Pointer Grounding and Cue Bias\n\n- **平台**：cross\n\n"
    "## 问题原型\n\nblind probe clean_window_fp_rate pre_mutation_label_leak pointer grounding verbatim_neighborhood_miss contiguous_gap_exceeded cue_inflation Pilot Exam threshold_relaxation_forbidden 盲探针 指针锚定 提示偏见 物理上限\n\n"
    "## ❌ 错误\n\n使用双边假 Mock、泄露探针标签或省略结构化验证披露。\n\n"
    "## 为什么错\n\n破坏验收真值闭环（blind probe clean_window_fp_rate pre_mutation_label_leak pointer grounding verbatim_neighborhood_miss contiguous_gap_exceeded cue_inflation Pilot Exam threshold_relaxation_forbidden 盲探针 指针锚定 提示偏见 物理上限）。\n\n"
    "## 适用边界\n\n适用于跨模块工程验收与安全治理；纯只读静态说明不触发。\n\n"
    "## 判定样本\n\n### 路由正例\n\n"
    "- **输入**：处理 blind probe clean_window_fp_rate pre_mutation_label_leak pointer grounding verbatim_neighborhood_miss contiguous_gap_exceeded cue_inflation Pilot Exam threshold_relaxation_forbidden 盲探针 指针锚定 提示偏见 物理上限 相关验收门禁\n- **预期**：apply\n- **原因**：命中核心验收契约\n- **来源**：constructed\n\n"
    "### 路由反例\n\n- **输入**：查看命令行帮助文本\n- **预期**：skip\n- **原因**：无状态变更与评测探针\n- **来源**：constructed\n\n"
    "### 执行合格例\n\n- **做法或输出**：完整满足真值契约并通过回归验证\n- **预期**：pass\n- **原因**：闭环核验通过\n- **来源**：constructed\n\n"
    "### 执行失败例\n\n- **做法或输出**：跳过门禁或放宽断言阈值\n- **预期**：fail\n- **原因**：违反防退化不变量\n- **来源**：constructed\n\n"
    "## ✅ 正确\n\n按规范执行 blind probe clean_window_fp_rate pre_mutation_label_leak pointer grounding verbatim_neighborhood_miss contiguous_gap_exceeded cue_inflation Pilot Exam threshold_relaxation_forbidden 盲探针 指针锚定 提示偏见 物理上限 校验并独立复核。\n\n"
    "## 消费与防复发\n\n由公开规范、Skill 与回归单测共同消费。\n"
)

def _fts_seg(text: str) -> str:
    toks = [m.lower() for m in _ASCII_RE.findall(text)]
    for run in _CJK_RE.findall(text):
        toks.extend(run[i : i + n] for n in (2, 3) for i in range(max(0, len(run) - n + 1)))
    return " ".join(toks)


def _make_windows(count: int = 10) -> list[dict]:
    return [
        {
            "window_id": f"w{i:02d}",
            "items": [
                {"text": f"alpha-{i}", "value": f"v{i}-0", "is_probe": False, "pre_mutation_label": "#01"},
                {"text": f"beta-{i}", "value": f"v{i}-1", "_injected_fault": False, "label": "#02"},
                {"text": f"gamma-{i}", "value": f"v{i}-2", "seed": 999},
            ],
        }
        for i in range(count)
    ]


def _make_source_block() -> qa.SourceBlock:
    lines = ["Row0: alpha check", "Row1: ＡＢＣ，测试！", "Row2: beta clause", "Row3: gamma note", "Row4: delta end"]
    raw_text = "\n".join(lines)
    items, pos = [], 0
    for idx, line in enumerate(lines):
        end = pos + len(line)
        items.append(qa.SourceItem(idx, line, pos, end, idx + 1, idx + 1, (f"anc-{idx}",), {"page": idx + 1}))
        pos = end + 1
    return qa.SourceBlock("win-1", "blk-1", raw_text, tuple(items), ("anc-win",))


class TestB16BlindProbeGate(unittest.TestCase):
    """(a) & (b) Post-mutation blind probes, redaction, label leak & FP gate."""

    def test_post_mutation_numbering_redaction_and_all_flag_interception(self) -> None:
        batch = qa.build_blind_probe_batch(_make_windows(10), seed=42, probe_window_ratio=0.20)
        self.assertEqual((len(batch.worker_windows), len(batch.manifest.probe_window_ids), len(batch.manifest.clean_window_ids)), (10, 2, 8))
        self.assertEqual(qa.validate_post_mutation_numbering(batch.worker_windows), ())
        for win in batch.worker_windows:
            self.assertEqual([it.label for it in win.items], ["#01", "#02", "#03"])
            for it in win.items:
                self.assertTrue(qa.CANARY_KEYS.isdisjoint(it.fields.keys()))
        redacted = batch.manifest.to_redacted_dict()
        self.assertEqual(redacted["probe_window_count"], 2)
        self.assertEqual(redacted["clean_window_count"], 8)
        self.assertEqual(len(redacted["manifest_sha256"]), 64)
        for secret in ("seed", "probe_window_ids", "clean_window_ids", "injected_faults"):
            self.assertNotIn(secret, redacted)
        json.dumps(batch.to_worker_payload(), allow_nan=False)

        # All-flagging attack: 100% recall, 100% clean FP -> MUST be intercepted
        all_flags = [{"window_id": w.window_id, "reported_labels": ["#01", "#02", "#03"]} for w in batch.worker_windows]
        res_all = qa.evaluate_blind_probe_gate(batch.manifest, all_flags, worker_windows=batch.worker_windows)
        self.assertFalse(res_all.gate_pass)
        self.assertEqual((res_all.verdict, res_all.probe_recall, res_all.clean_window_fp_rate), ("fail", 1.0, 1.0))
        self.assertEqual(res_all.violations, (qa.ProbeGateViolation.CLEAN_WINDOW_FP_EXCEEDED.value,))

        # Exact probe hits -> PASS
        exact = [{"window_id": f.window_id, "reported_labels": list(f.post_mutation_labels)} for f in batch.manifest.injected_faults]
        res_ok = qa.evaluate_blind_probe_gate(batch.manifest, exact, worker_windows=batch.worker_windows)
        self.assertTrue(res_ok.gate_pass)
        self.assertEqual((res_ok.verdict, res_ok.probe_recall, res_ok.clean_window_fp_rate, res_ok.violations), ("pass", 1.0, 0.0, ()))

        # Partial miss -> PROBE_RECALL_BELOW_FLOOR
        res_miss = qa.evaluate_blind_probe_gate(batch.manifest, exact[:1])
        self.assertFalse(res_miss.gate_pass)
        self.assertEqual((res_miss.probe_recall, res_miss.violations), (0.5, (qa.ProbeGateViolation.PROBE_RECALL_BELOW_FLOOR.value,)))

    def test_pre_mutation_label_leak_and_fail_closed_samples(self) -> None:
        batch = qa.build_blind_probe_batch(_make_windows(6), seed=7, probe_window_ratio=0.20)
        exact = [{"window_id": f.window_id, "reported_labels": list(f.post_mutation_labels)} for f in batch.manifest.injected_faults]
        leaked_windows = [
            {"window_id": "w00", "items": [{"label": "#01", "text": "a"}, {"label": "#03", "text": "c"}, {"label": "#02", "text": "b"}]},
            {"window_id": "w01", "items": [{"label": "#01", "is_probe": True}]},
        ]
        self.assertEqual(qa.validate_post_mutation_numbering(leaked_windows), ("w00", "w01"))
        res_leak = qa.evaluate_blind_probe_gate(batch.manifest, exact, worker_windows=leaked_windows)
        self.assertFalse(res_leak.gate_pass)
        self.assertEqual((res_leak.verdict, res_leak.probe_recall, res_leak.clean_window_fp_rate), ("fail_closed", 0.0, 1.0))
        self.assertIn(qa.ProbeGateViolation.PRE_MUTATION_LABEL_LEAK.value, res_leak.violations)

        # Unknown window fails closed
        res_unk = qa.evaluate_blind_probe_gate(batch.manifest, [*exact, {"window_id": "w-ghost", "reported_labels": ["#01"]}])
        self.assertEqual((res_unk.gate_pass, res_unk.verdict, res_unk.unknown_reported_window_ids), (False, "fail_closed", ("w-ghost",)))
        self.assertIn(qa.ProbeGateViolation.UNKNOWN_WINDOW_REPORTED.value, res_unk.violations)

        # Empty probe sample fails closed
        single = qa.build_blind_probe_batch(_make_windows(1), seed=1)
        res_ep = qa.evaluate_blind_probe_gate(single.manifest, [])
        self.assertEqual((res_ep.gate_pass, res_ep.verdict), (False, "fail_closed"))
        self.assertIn(qa.ProbeGateViolation.EMPTY_PROBE_SAMPLE.value, res_ep.violations)

        # Empty clean sample fails closed
        no_clean = qa.BlindProbeManifest(qa.MANIFEST_SCHEMA, 1, 1, 0.5, 1, ("w00",), (), batch.manifest.injected_faults[:1], "0" * 64)
        res_ec = qa.evaluate_blind_probe_gate(no_clean, [{"window_id": "w00", "reported_labels": ["#01"]}])
        self.assertEqual((res_ec.gate_pass, res_ec.verdict), (False, "fail_closed"))
        self.assertIn(qa.ProbeGateViolation.EMPTY_CLEAN_SAMPLE.value, res_ec.violations)

    def test_wide_numbering_and_sentinel_collision(self) -> None:
        big = [{"window_id": "w0", "items": [{"v": f"x{i}"} for i in range(100)]}, {"window_id": "w1", "items": [{"v": "[CORRUPTED]"}]}]
        batch = qa.build_blind_probe_batch(big, seed=11, probe_window_ratio=0.5, corruptible_fields=["v"])
        self.assertEqual((batch.worker_windows[0].items[0].label, batch.worker_windows[0].items[99].label), ("#001", "#100"))
        col = qa.build_blind_probe_batch(
            [{"window_id": "a", "items": [{"v": "[CORRUPTED]"}]}, {"window_id": "b", "items": [{"v": "[CORRUPTED]"}]}],
            seed=3, probe_window_ratio=0.5, corruptible_fields=["v"],
        )
        probed_id = col.manifest.probe_window_ids[0]
        probed_val = next(w.items[0].fields["v"] for w in col.worker_windows if w.window_id == probed_id)
        self.assertEqual(probed_val, "[CORRUPTED]#ALT")


class TestB16PointerGrounding(unittest.TestCase):
    """(c) Pointer assembly, NFKC neighborhood check, anchors & contiguous gaps."""

    def test_deterministic_pointer_assembly_and_normalization(self) -> None:
        block = _make_source_block()
        self.assertEqual(qa.normalize_for_grounding("ＡＢＣ，测试！"), ("abc 测试", 5))
        claims = [
            {"pointer": ["blk-1", 0], "expected_excerpt": "row0 alpha check", "anchors": ["anc-0"]},
            {"pointer": {"block_id": "blk-1", "item_idx": 1, "item_end_idx": 2}, "expected_excerpt": "abc 测试", "anchors": ["anc-win", "anc-1"]},
            {"pointer": {"block_id": "blk-1", "start_char": block.items[3].start_char, "end_char": block.items[4].end_char}, "expected_excerpt": "delta end", "anchors": ["anc-4"]},
        ]
        res = qa.assemble_and_verify_grounding([block], claims, neighborhood_radius=1, max_contiguous_uncovered_items=0)
        self.assertTrue(res.grounding_pass)
        self.assertEqual((res.verdict, res.resolved_count, res.verbatim_hit_rate, res.item_coverage_rate), ("pass", 3, 1.0, 1.0))
        self.assertEqual((res.assembled_spans[0].start_char, res.assembled_spans[0].end_char, res.assembled_spans[0].line_start), (0, 17, 1))
        self.assertEqual(res.assembled_spans[0].verbatim_text, "Row0: alpha check")
        self.assertEqual(res.assembled_spans[0].coord_meta, {"page": 1})
        self.assertEqual(res.assembled_spans[2].covered_item_indices, (3, 4))
        json.dumps(res.to_dict(), allow_nan=False)

    def test_fabricated_quote_missing_anchor_and_contiguous_gap(self) -> None:
        block = _make_source_block()
        claims = [
            {"pointer": ["blk-1", 0], "expected_excerpt": "Row0: alpha check", "anchors": ["anc-0"]},
            {"pointer": ["blk-1", 4], "expected_excerpt": "fabricated sentence not in block", "anchors": ["anc-fake"]},
        ]
        res = qa.assemble_and_verify_grounding([block], claims, neighborhood_radius=1, max_contiguous_uncovered_items=2)
        self.assertFalse(res.grounding_pass)
        self.assertEqual(res.verdict, "fail")
        self.assertIn(qa.GroundingViolation.VERBATIM_NEIGHBORHOOD_MISS.value, res.violations)
        self.assertIn(qa.GroundingViolation.MISSING_TRUTH_ANCHOR.value, res.violations)
        self.assertIn(qa.GroundingViolation.CONTIGUOUS_GAP_EXCEEDED.value, res.violations)
        self.assertEqual(res.assembled_spans[1].missing_anchors, ("anc-fake",))
        self.assertEqual((res.uncovered_gaps[0].start_item_idx, res.uncovered_gaps[0].end_item_idx, res.uncovered_gaps[0].gap_items), (1, 4, 4))

        # Punctuation-only excerpt fails verbatim neighborhood check
        res_punct = qa.assemble_and_verify_grounding([block], [{"pointer": ["blk-1", 0], "expected_excerpt": "...!!!"}], max_contiguous_uncovered_items=5)
        self.assertIn(qa.GroundingViolation.VERBATIM_NEIGHBORHOOD_MISS.value, res_punct.violations)

        # Empty source inventory fails closed
        res_empty = qa.assemble_and_verify_grounding([], [{"pointer": ["blk-1", 0]}])
        self.assertEqual((res_empty.grounding_pass, res_empty.verdict, res_empty.violations), (False, "fail_closed", (qa.GroundingViolation.EMPTY_SOURCE_INVENTORY.value,)))

        # Unknown block, out-of-bounds item, invalid slot span & char-gap threshold
        res_err = qa.assemble_and_verify_grounding(
            [block],
            [{"pointer": ["blk-missing", 0]}, {"pointer": ["blk-1", 99]}, {"pointer": {"block_id": "blk-1", "start_char": 5, "end_char": 2}}],
            max_contiguous_uncovered_items=10, max_contiguous_uncovered_chars=10,
        )
        for v in ("unknown_block_id", "item_index_out_of_bounds", "invalid_slot_span", "contiguous_gap_exceeded"):
            self.assertIn(v, res_err.violations)


class TestB16CueBiasAndPilotTriage(unittest.TestCase):
    """(d) Cue-bias inflation, unverifiable hard guesses, pilot clamp & 3-way routing."""

    def test_cue_bias_inflation_and_unverifiable_hard_guesses(self) -> None:
        blind = [
            {"item_id": "i1", "cue_label": "bug", "reviewer_label": "bug"},
            {"item_id": "i2", "cue_label": "bug", "reviewer_label": "ok"},
            {"item_id": "i3", "cue_label": "bug", "reviewer_label": "ok"},
            {"item_id": "i4", "cue_label": "bug", "reviewer_label": None, "abstained": True},
        ]
        cued = [
            {"item_id": "i1", "cue_label": "bug", "reviewer_label": "bug"},
            {"item_id": "i2", "cue_label": "bug", "reviewer_label": "bug"},
            {"item_id": "i3", "cue_label": "bug", "reviewer_label": "bug"},
            {"item_id": "i4", "cue_label": "bug", "reviewer_label": "bug", "abstained": False},
        ]
        gt = {"i1": "bug", "i2": "ok", "i3": None, "i4": None}
        res = qa.evaluate_cue_bias_inflation(blind, cued, ground_truth=gt, max_cue_inflation=0.10)
        self.assertTrue(res.cue_contaminated)
        self.assertEqual((res.verdict, res.agreement_blind, res.agreement_cued, res.cue_inflation), ("cue_contaminated", 0.25, 1.0, 0.75))
        self.assertEqual(res.remediation, "prohibit_program_cues_in_prompt_use_for_sampling_and_posthoc_only")
        self.assertEqual(res.advisory_verdict_detail, res.remediation)
        self.assertEqual(res.hard_guess_rate, 0.5)
        self.assertEqual(res.ground_truth_metrics["false_confirmation_count"], 1)
        self.assertEqual(res.ground_truth_metrics["unverifiable_hard_guess_count"], 2)
        self.assertEqual(res.violations, (qa.CueBiasViolation.CUE_INFLATION_EXCEEDED.value,))

        # Clean within tolerance
        res_clean = qa.evaluate_cue_bias_inflation(blind, blind, max_cue_inflation=0.10)
        self.assertEqual((res_clean.cue_contaminated, res_clean.verdict, res_clean.cue_inflation), (False, "clean", 0.0))

        # Unpaired IDs & empty sample fail closed
        res_bad = qa.evaluate_cue_bias_inflation(blind, cued[:3])
        self.assertEqual((res_bad.audit_valid, res_bad.verdict, res_bad.cue_contaminated), (False, "fail_closed_invalid_sample", True))
        self.assertEqual(res_bad.violations, (qa.CueBiasViolation.UNPAIRED_ITEM_IDS.value,))
        res_emp = qa.evaluate_cue_bias_inflation([], [])
        self.assertEqual(res_emp.violations, (qa.CueBiasViolation.EMPTY_SAMPLE.value,))

    def test_pilot_threshold_relaxation_clamp_and_three_way_routing(self) -> None:
        # 1. Threshold relaxation attempted -> clamped + disclosed pending_verify
        r_clamp = qa.triage_pilot_exam(
            pilot_window_tokens=[100, 120, 140, 200], total_target_windows=10, max_total_token_budget=2000,
            pilot_recall=0.85, pilot_fp_rate=0.06, min_required_recall=0.70, max_allowed_fp_rate=0.15,
            baseline_min_recall=0.90, baseline_max_fp_rate=0.05,
        )
        self.assertTrue(r_clamp.threshold_relaxation_attempted)
        self.assertEqual((r_clamp.effective_min_recall, r_clamp.effective_max_fp_rate), (0.9, 0.05))
        self.assertEqual((r_clamp.route, r_clamp.pending_verify_required), (qa.PilotRoute.DISCLOSE_SOURCE_CEILING_PENDING_VERIFY.value, True))
        self.assertEqual((r_clamp.mean_tokens_per_window, r_clamp.p95_tokens_per_window, r_clamp.projected_total_tokens), (140.0, 200, 1400))
        for code in ("threshold_relaxation_forbidden", "physical_source_ceiling_hit", "pilot_fp_ceiling_exceeded"):
            self.assertIn(code, r_clamp.violations)

        # 2. Deterministic delegable route
        r_det = qa.triage_pilot_exam(
            pilot_window_tokens=[50, 60, 70], total_target_windows=5, max_total_token_budget=1000,
            pilot_recall=0.95, pilot_fp_rate=0.0, deterministic_delegable=True,
        )
        self.assertEqual((r_det.route, r_det.pending_verify_required), (qa.PilotRoute.DELEGATE_TO_DETERMINISTIC_CODE.value, False))

        # 3. Clean proceed_full_scale route + cue/budget/insufficient pilot fail routes
        r_go = qa.triage_pilot_exam(
            pilot_window_tokens=[100, 110, 120], total_target_windows=5, max_total_token_budget=600,
            pilot_recall=0.95, pilot_fp_rate=0.02,
        )
        self.assertEqual((r_go.route, r_go.pending_verify_required, r_go.within_token_budget, r_go.violations), (qa.PilotRoute.PROCEED_FULL_SCALE.value, False, True, ()))
        self.assertEqual((r_go.execution_authority, r_go.model_coupling), ("none_advisory_v1", "none_external_only"))
        r_over = qa.triage_pilot_exam(
            pilot_window_tokens=[500, 600], total_target_windows=10, max_total_token_budget=1000,
            pilot_recall=0.95, pilot_fp_rate=0.01, cue_contaminated=True,
        )
        for code in ("empty_or_insufficient_pilot", "pilot_cue_contaminated", "budget_projection_exceeded"):
            self.assertIn(code, r_over.violations)

    def test_strict_value_errors_on_bool_nan_inf_and_forbidden_model_keys(self) -> None:
        with self.assertRaises(ValueError):
            qa.build_blind_probe_batch(_make_windows(2), seed=True)
        with self.assertRaises(ValueError):
            qa.build_blind_probe_batch(_make_windows(2), seed=1, probe_window_ratio=math.nan)
        with self.assertRaises(ValueError):
            qa.triage_pilot_exam(pilot_window_tokens=[100, 100, 100], total_target_windows=3, max_total_token_budget=-1, pilot_recall=0.95, pilot_fp_rate=0.0)
        with self.assertRaises(ValueError):
            qa.triage_pilot_exam(pilot_window_tokens=[100, 100, 100], total_target_windows=3, max_total_token_budget=500, pilot_recall=math.inf, pilot_fp_rate=0.0)
        with self.assertRaises(ValueError):
            qa.evaluate_cue_bias_inflation([MappingProxyType({"item_id": "x", "cue_label": "a", "auditor_model": "bad"})], [])

    def test_gate2_adversarial_regressions_wraparound_canary_budget_and_empty_span(self) -> None:
        # P1-1: phantom wrap-around & reversed-splice quotes must fail VERBATIM_NEIGHBORHOOD_MISS
        b1 = qa.SourceBlock("w1", "b1", "User approved transfer.", (qa.SourceItem(0, "User approved transfer.", 0, 23, 1, 1),))
        r1 = qa.assemble_and_verify_grounding([b1], [{"pointer": ["b1", 0], "expected_excerpt": "transfer user"}], neighborhood_radius=0, max_contiguous_uncovered_items=0)
        self.assertFalse(r1.grounding_pass)
        self.assertIn(qa.GroundingViolation.VERBATIM_NEIGHBORHOOD_MISS.value, r1.violations)
        b2 = qa.SourceBlock("w2", "b2", "The payment failed\nretry is prohibited", (qa.SourceItem(0, "The payment failed", 0, 18, 1, 1), qa.SourceItem(1, "retry is prohibited", 19, 38, 2, 2)))
        r2 = qa.assemble_and_verify_grounding([b2], [{"pointer": ["b2", 0], "expected_excerpt": "prohibited The payment"}], neighborhood_radius=1, max_contiguous_uncovered_items=2)
        self.assertFalse(r2.grounding_pass)
        self.assertIn(qa.GroundingViolation.VERBATIM_NEIGHBORHOOD_MISS.value, r2.violations)
        # P1-2: mixed Mapping inside ProbeWindowView & custom Sequence canary leak must be caught
        class _ROSeq(Sequence):
            def __init__(self, data): self._d = list(data)
            def __getitem__(self, i): return self._d[i]
            def __len__(self): return len(self._d)
        self.assertEqual(qa.validate_post_mutation_numbering([qa.ProbeWindowView("w0", ({"label": "#01", "is_probe": True},))]), ("w0",))
        self.assertEqual(qa.validate_post_mutation_numbering([{"window_id": "w-seq", "items": _ROSeq([{"label": "#01", "seed": 42}])}]), ("w-seq",))
        # P1-3: exact integer ceiling prevents both false budget rejection & silent under-projection
        r_exact = qa.triage_pilot_exam(pilot_window_tokens=[100, 100, 102], total_target_windows=3, max_total_token_budget=302, pilot_recall=0.95, pilot_fp_rate=0.01)
        self.assertEqual((r_exact.projected_total_tokens, r_exact.within_token_budget, r_exact.route), (302, True, qa.PilotRoute.PROCEED_FULL_SCALE.value))
        r_big = qa.triage_pilot_exam(pilot_window_tokens=[100, 100, 101], total_target_windows=3_000_000, max_total_token_budget=300_999_999, pilot_recall=0.95, pilot_fp_rate=0.01)
        self.assertEqual((r_big.projected_total_tokens, r_big.within_token_budget, r_big.route), (301_000_000, False, qa.PilotRoute.DISCLOSE_SOURCE_CEILING_PENDING_VERIFY.value))
        self.assertIn(qa.PilotTriageViolation.BUDGET_PROJECTION_EXCEEDED.value, r_big.violations)
        # P2-1: whitespace-only EMPTY_ASSEMBLED_SPAN must not mark hit=True or mask uncovered gaps
        bws = qa.SourceBlock("wws", "bws", "   \nreal clause", (qa.SourceItem(0, "   ", 0, 3, 1, 1), qa.SourceItem(1, "real clause", 4, 15, 2, 2)))
        r_ws = qa.assemble_and_verify_grounding([bws], [{"pointer": ["bws", 0], "expected_excerpt": "real clause"}], neighborhood_radius=1, max_contiguous_uncovered_items=1)
        self.assertEqual((r_ws.grounding_pass, r_ws.assembled_spans[0].neighborhood_verbatim_hit, r_ws.item_coverage_rate), (False, False, 0.0))
        self.assertIn(qa.GroundingViolation.CONTIGUOUS_GAP_EXCEEDED.value, r_ws.violations)


class TestB16ContractsAndHermeticFTS5(unittest.TestCase):
    """(e) & (f) Hermetic SQLite FTS5 #1 rank, v2 card schema & zero-model contracts."""

    def test_non_test_files_lf_zero_models_anchors_and_frozen_budgets(self) -> None:
        self.assertEqual((evo_audit.MAX_PRE_INVOCATION_CHARS, vt.MAX_COMPACT_CUE_CHARS, len(vt.P0_VETO_RULES)), (900, 92, 4))
        for rel in _NON_TEST_FILES:
            raw = (ROOT / rel).read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf") or b"\r" in raw or not raw.endswith(b"\n"), f"LF/BOM error: {rel}")
            text = raw.decode("utf-8")
            self.assertEqual(evo_audit._MODEL_TOKEN_RE.findall(text), [], f"concrete model name in {rel}")
        for rel, tok in (
            ("spec/verification-taxonomy.md", "## 9. AI Pipeline Anti-Cheat, Pointer Grounding & Cue-Bias / Pilot Ceiling Contract"),
            ("skills/dev/code-review/SKILL.md", "ap-0263"),
            ("skills/coordinator/multi-source-review/SKILL.md", "cue_inflation"),
        ):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn(tok, text)
            self.assertIn("sulde/advisory/ai_eval_qa.py", text)

        manifest = json.loads((ROOT / "knowledge" / "MANIFEST.json").read_text(encoding="utf-8"))
        if (ROOT / CARD_REL).is_file():
            card_text = (ROOT / CARD_REL).read_text(encoding="utf-8")
            self.assertIn(CARD_REL, {d["path"] for d in manifest["documents"]})
        else:
            card_text = _SYNTH_AP_0263
            self.assertEqual(manifest["document_count"], 0)
        self.assertEqual(SED.validate_document(card_text, root=ROOT, require_v2=True), [])
        self.assertIsNone(SED.PLACEHOLDER_RE.search(card_text))
        fm, _ = SED.split_document(card_text)
        self.assertEqual((fm["doc_id"], fm["problem_type"], fm["evidence_status"], fm["platform"]), ("ap-0263", "design-decision", "verified", "cross"))

    def test_hermetic_sqlite_fts5_ranks_ap_0263_first(self) -> None:
        cards = sorted(p for p in (ROOT / "knowledge" / "anti-patterns").glob("*.md") if p.name not in {"INDEX.md", "README.md"})
        with tempfile.TemporaryDirectory() as tmp:
            seed_root = ROOT
            if not cards:
                seed_root = Path(tmp) / "seed"
                synth_p = seed_root / CARD_REL
                synth_p.parent.mkdir(parents=True, exist_ok=True)
                synth_p.write_text(_SYNTH_AP_0263, encoding="utf-8")
                cards = [synth_p]
            db_path = Path(tmp) / "isolated-kb.db"
            with closing(kb_common.connect(db_path)) as conn:
                kb_common.create_schema(conn)
                for path in cards:
                    doc = kb_common.parse_document(seed_root, path.relative_to(seed_root))
                    for ch in kb_common.chunks_for(doc):
                        cur = conn.execute(
                            "INSERT INTO chunks(chunk_id, doc_id, title, section, role, container, platform, problem_type, evidence_status, source_path, text) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (ch.chunk_id, ch.doc_id, ch.title, ch.section, ch.role, ch.container, ch.platform, ch.problem_type, ch.evidence_status, ch.source_path, ch.text),
                        )
                        conn.execute("INSERT INTO chunks_fts(rowid, seg_text) VALUES (?, ?)", (cur.lastrowid, _fts_seg(f"{ch.title}\n{ch.text}")))
                conn.commit()
            for query in (
                "blind probe clean_window_fp_rate pre_mutation_label_leak",
                "pointer grounding verbatim_neighborhood_miss contiguous_gap_exceeded",
                "cue_inflation Pilot Exam threshold_relaxation_forbidden",
                "盲探针 指针锚定 提示偏见 物理上限",
            ):
                hits = kb_fts_fastpath.search_kb_sqlite_fts(db_path, query, limit=5)
                self.assertTrue(hits and hits[0]["doc_id"] == "ap-0263", f"expected #1 ap-0263 for {query!r}, got {hits[:3]}")


if __name__ == "__main__":
    unittest.main()
