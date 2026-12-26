"""Dual-mode S1/S2 contract & V3 seam tests for v0.13.0 verification taxonomy specs and Skills."""

from __future__ import annotations

import importlib
import os
from pathlib import Path
import re
import subprocess
import sys
import unittest
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
V3_MODULE_PATH = ROOT / "sulde" / "advisory" / "verification_taxonomy.py"

# Frozen §1.5 design-contract constants (single source for S1 isolated mode;
# cross-checked live against sulde.advisory.verification_taxonomy in S2 mode).
FROZEN_SCHEMA = "sulde-verification-taxonomy-v1"
FROZEN_SPEC_PATH = "spec/verification-taxonomy.md"
FROZEN_MAX_COMPACT_CUE_CHARS = 92
FROZEN_EXECUTION_AUTHORITY = "none_advisory_v1"
FROZEN_MODEL_COUPLING = "none_external_only"
FROZEN_MODEL_SELECTION_OWNER = "external_host_or_orchestrator"
FROZEN_VETO_OWNERSHIP = "independent_review_and_human_acceptance_only"

FROZEN_LAYER_IDS: tuple[str, ...] = ("V1", "V2", "V3", "V4", "V5", "V6", "V7")
FROZEN_LAYER_KEYS: dict[str, str] = {
    "V1": "static_invariants",
    "V2": "deterministic_unit",
    "V3": "contract_seam",
    "V4": "consistency_resilience",
    "V5": "real_e2e_viewport",
    "V6": "packaging_migration_delivery",
    "V7": "observability_zeroing",
}
FROZEN_LAYER_SIZES: dict[str, str] = {
    "V1": "Small",
    "V2": "Small",
    "V3": "Medium",
    "V4": "Medium",
    "V5": "Large",
    "V6": "Large",
    "V7": "Large",
}
FROZEN_PROBLEM_CLASS_KEYS: tuple[str, ...] = (
    "point_defect",
    "architecture_topology",
    "contract_drift",
    "consistency_resilience",
    "platform_delivery",
    "observability_blindspot",
    "cross_cutting_baseline",
)
FROZEN_STAGE_IDS: tuple[str, ...] = ("S1", "S2", "S3")
FROZEN_STAGE_NAMES: dict[str, str] = {
    "S1": "worker_local_fast_checks",
    "S2": "coordinator_joint_seam_checks",
    "S3": "independent_clean_context_audit",
}
FROZEN_FIVE_ARTIFACTS: tuple[str, ...] = (
    "original_acceptance_criteria",
    "coupling_seams_and_v1_v7_matrix",
    "real_git_diff_and_report",
    "s1_worker_fast_receipts",
    "s2_coordinator_joint_receipt",
)
FROZEN_P0_VETO_KEYS: tuple[str, ...] = (
    "fake_mock_for_v3_seam",
    "missed_systemic_verification_layer",
    "tampered_assertion_or_dom_green",
    "sensitive_data_or_pii_leak",
)
FROZEN_FORBIDDEN_MODEL_KEYS: frozenset[str] = frozenset({
    "model",
    "models",
    "model_name",
    "auditor_model",
    "reviewer_model",
    "default_model",
    "allowed_models",
    "model_allowlist",
    "preferred_model",
    "reasoning_effort",
})

EIGHT_DOC_AND_SKILL_PATHS: tuple[str, ...] = (
    "spec/verification-taxonomy.md",
    "spec/task-authoring.md",
    "spec/verification-plan.md",
    "skills/dev/code-review/SKILL.md",
    "skills/coordinator/handoff-code-review/SKILL.md",
    "skills/coordinator/multi-source-review/SKILL.md",
    "skills/coordinator/dispatch-parallel-task/SKILL.md",
    "skills/coordinator/writing-task-md/SKILL.md",
)
CLEAN_ZERO_SLASH_CMD_FILES: tuple[str, ...] = (
    "spec/verification-taxonomy.md",
    "spec/verification-plan.md",
    "skills/dev/code-review/SKILL.md",
    "skills/coordinator/multi-source-review/SKILL.md",
    "skills/coordinator/dispatch-parallel-task/SKILL.md",
)
FORBIDDEN_HOST_SLASH_COMMANDS: tuple[str, ...] = (
    "/model",
    "/mode",
    "/assign",
    "/clear",
    "/ralph-loop",
    "/reasoning",
    "/new",
)
CONCRETE_MODEL_NAME_RE = re.compile(
    r"\b(?:"
    r"opus|sonnet|haiku"
    r"|gpt-[0-9][a-z0-9._-]*"
    r"|claude-(?:[0-9]|opus|sonnet|haiku)[a-z0-9._-]*"
    r"|gemini-[0-9][a-z0-9._-]*"
    r"|o1(?:-mini|-pro)?|o3(?:-mini|-pro)?|o4-mini"
    r"|deepseek-[a-z0-9._-]+|qwen-[a-z0-9._-]+|llama-[0-9][a-z0-9._-]*|codex-mini"
    r")\b",
    re.IGNORECASE,
)
PII_AND_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("personal_abs_path", re.compile(r"(?:[A-Za-z]:\\Users\\|/Users/|/home/)[A-Za-z0-9._-]+")),
    ("email_address", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),
    ("api_token", re.compile(r"\b(?:sk-[A-Za-z0-9]{16,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16})\b")),
    ("private_key_block", re.compile(r"-----BEGIN [A-Z ]+ PRIVATE KEY-----")),
)


def _read(rel_path: str) -> str:
    return (ROOT / rel_path).read_text(encoding="utf-8")


def _v3_seam_required() -> bool:
    return os.environ.get("SULDE_REQUIRE_V3_SEAM") == "1" or V3_MODULE_PATH.is_file()


def _find_slash_commands(text: str) -> list[str]:
    hits: list[str] = []
    for cmd in FORBIDDEN_HOST_SLASH_COMMANDS:
        if re.search(rf"(?<![A-Za-z0-9_-]){re.escape(cmd)}\b", text):
            hits.append(cmd)
    return hits


class TestVerificationTaxonomySpecsAndSkillsContract(unittest.TestCase):
    """Verify v0.13.0 specs, 5 Skills, zero-model-coupling, hygiene, and S1/S2 V3 seam parity."""

    def test_authoritative_spec_covers_all_frozen_contract_anchors(self) -> None:
        doc = _read(FROZEN_SPEC_PATH)
        for token in (
            FROZEN_SCHEMA,
            FROZEN_SPEC_PATH,
            "sulde/advisory/verification_taxonomy.py",
            FROZEN_EXECUTION_AUTHORITY,
            FROZEN_MODEL_COUPLING,
            FROZEN_MODEL_SELECTION_OWNER,
            FROZEN_VETO_OWNERSHIP,
            "advisory-v1",
            "readonly_audit=True",
            'e2e_surface="headless"',
            "state_paths",
            "upgrade_boundary_stale",
            f"MAX_COMPACT_CUE_CHARS = {FROZEN_MAX_COMPACT_CUE_CHARS}",
            "worker_isolated_small_only",
            "coordinator_post_merge_single_pass",
            "read_only_clean_context_auditor",
            "clean_context_five_artifacts_only",
            "gate1_pre_execution_contract_audit",
            "gate2_pre_delivery_p0_veto_audit",
        ):
            self.assertIn(token, doc, f"missing anchor {token!r} in {FROZEN_SPEC_PATH}")

        for layer_id in FROZEN_LAYER_IDS:
            self.assertIn(f"`{layer_id}`", doc)
            self.assertIn(FROZEN_LAYER_KEYS[layer_id], doc)
            self.assertIn(FROZEN_LAYER_SIZES[layer_id], doc)

        for class_key in FROZEN_PROBLEM_CLASS_KEYS:
            self.assertIn(class_key, doc)

        for stage_id in FROZEN_STAGE_IDS:
            self.assertIn(f"`{stage_id}`", doc)
            self.assertIn(FROZEN_STAGE_NAMES[stage_id], doc)

        for artifact in FROZEN_FIVE_ARTIFACTS:
            self.assertIn(artifact, doc)

        for veto_key in FROZEN_P0_VETO_KEYS:
            self.assertIn(veto_key, doc)

        for model_key in sorted(FROZEN_FORBIDDEN_MODEL_KEYS):
            self.assertIn(f"`{model_key}`", doc)

        self.assertNotIn("拥有执行否决权", doc)

    def test_task_authoring_and_verification_plan_specs_synced(self) -> None:
        authoring = _read("spec/task-authoring.md")
        for token in (
            "[verification-taxonomy.md](verification-taxonomy.md)",
            FROZEN_SCHEMA,
            "V1–V7",
            "S1/S2/S3",
            *FROZEN_P0_VETO_KEYS,
            "problem-triage.md",
            "②/③/④/⑥/⑦",
            "最小充分设计",
            "FAIL",
            "❌ block",
        ):
            self.assertIn(token, authoring)

        vplan = _read("spec/verification-plan.md")
        for token in (
            FROZEN_SCHEMA,
            FROZEN_SPEC_PATH,
            "plan()",
            "plan_from_facts()",
            "assemble()",
            "plan_taxonomy()",
            "engineering_entry query verification-plan",
            "upgrade_boundary_stale",
            "state_paths",
            "V4",
            "V6",
            "reject_forbidden_model_keys",
            "FORBIDDEN_MODEL_KEYS",
            FROZEN_MODEL_SELECTION_OWNER,
        ):
            self.assertIn(token, vplan)

    def test_all_five_skills_synced_and_preserve_existing_triage_anchors(self) -> None:
        code_review = _read("skills/dev/code-review/SKILL.md")
        for token in (
            FROZEN_SPEC_PATH,
            FROZEN_SCHEMA,
            "V1–V7",
            *FROZEN_P0_VETO_KEYS,
            FROZEN_MODEL_SELECTION_OWNER,
            "spec/problem-triage.md",
            "②/③/④/⑥/⑦",
            "最小充分设计",
            "FAIL",
            "❌ block",
        ):
            self.assertIn(token, code_review)

        handoff_review = _read("skills/coordinator/handoff-code-review/SKILL.md")
        for token in (
            FROZEN_SPEC_PATH,
            FROZEN_SCHEMA,
            "V1–V7",
            *FROZEN_P0_VETO_KEYS,
            FROZEN_MODEL_SELECTION_OWNER,
            "15-30min 重型",
            "spec/problem-triage.md",
            "②/③/④/⑥/⑦",
            "最小充分设计",
            "❌ block",
        ):
            self.assertIn(token, handoff_review)
        self.assertNotIn("15-30min opus", handoff_review)

        multi_review = _read("skills/coordinator/multi-source-review/SKILL.md")
        for token in (
            FROZEN_SPEC_PATH,
            FROZEN_SCHEMA,
            "S3",
            *FROZEN_FIVE_ARTIFACTS,
            *FROZEN_P0_VETO_KEYS,
            FROZEN_MODEL_SELECTION_OWNER,
            "spec/problem-triage.md",
            "②/③/④/⑥/⑦",
            "最小充分设计",
            "FAIL",
            "❌ block",
        ):
            self.assertIn(token, multi_review)

        parallel_dispatch = _read("skills/coordinator/dispatch-parallel-task/SKILL.md")
        for token in (
            FROZEN_SPEC_PATH,
            FROZEN_SCHEMA,
            "coupling=none",
            "coupling=seam:<slug>",
            "S1",
            "S2",
            "S3",
            "V1 + V2",
            'forbidden_layers_in_parallel: ["V5", "V6", "V7"]',
            "runs_once_after_merge: true",
            *FROZEN_FIVE_ARTIFACTS,
            FROZEN_MODEL_SELECTION_OWNER,
            "capability_tier",
        ):
            self.assertIn(token, parallel_dispatch)

        writing_task = _read("skills/coordinator/writing-task-md/SKILL.md")
        writing_intro = writing_task.split("## §0.6")[0]
        for token in (
            FROZEN_SPEC_PATH,
            FROZEN_SCHEMA,
            "V1–V7",
            "coupling=none",
            "coupling=seam:<slug>",
            "S1",
            "S2",
            "S3",
            FROZEN_MODEL_SELECTION_OWNER,
            "搜索零命中不是死代码证明",
        ):
            self.assertIn(token, writing_intro)

    def test_zero_concrete_model_names_across_all_eight_docs_and_skills(self) -> None:
        violations: list[str] = []
        for rel_path in EIGHT_DOC_AND_SKILL_PATHS:
            text = _read(rel_path)
            for match in CONCRETE_MODEL_NAME_RE.finditer(text):
                violations.append(f"{rel_path}: {match.group(0)!r}")
        self.assertEqual(violations, [], f"concrete model names found: {violations}")

    def test_zero_host_exclusive_slash_commands_in_new_spec_and_added_sections(self) -> None:
        violations: list[str] = []
        for rel_path in CLEAN_ZERO_SLASH_CMD_FILES:
            for cmd in _find_slash_commands(_read(rel_path)):
                violations.append(f"{rel_path}: {cmd}")

        authoring_review_block = _read("spec/task-authoring.md").split("## Bounded continuous execution", 1)[1].split(
            "## Git task resource closeout", 1
        )[0]
        for cmd in _find_slash_commands(authoring_review_block):
            violations.append(f"spec/task-authoring.md#bounded: {cmd}")

        handoff_text = _read("skills/coordinator/handoff-code-review/SKILL.md")
        handoff_p0 = handoff_text.split("### P0 问题定性前置检查", 1)[1].split("### 维 1", 1)[0]
        handoff_anti = handoff_text.split("## §3 反模式禁区", 1)[1].split("## §4", 1)[0]
        for label, block in (("handoff#P0", handoff_p0), ("handoff#§3", handoff_anti)):
            for cmd in _find_slash_commands(block):
                violations.append(f"{label}: {cmd}")

        writing_intro = _read("skills/coordinator/writing-task-md/SKILL.md").split("## §0.6", 1)[0]
        for cmd in _find_slash_commands(writing_intro):
            violations.append(f"writing-task-md#§0-§0.5: {cmd}")

        self.assertEqual(violations, [], f"forbidden host slash commands: {violations}")

    def test_zero_pii_secrets_and_line_ending_hygiene(self) -> None:
        all_nine = (*EIGHT_DOC_AND_SKILL_PATHS, "tests/test_v0130_specs_and_skills_contract.py")
        pii_hits: list[str] = []
        for rel_path in all_nine:
            raw = (ROOT / rel_path).read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM in {rel_path}")
            self.assertNotIn(b"\x00", raw, f"NUL byte in {rel_path}")
            self.assertTrue(raw.endswith(b"\n"), f"missing trailing newline in {rel_path}")

            without_crlf = raw.replace(b"\r\n", b"")
            self.assertNotIn(b"\r", without_crlf, f"bare CR in {rel_path}")
            self.assertFalse(b"\r\n" in raw and b"\n" in without_crlf, f"mixed CRLF/LF in {rel_path}")
            if os.name != "nt":
                self.assertNotIn(b"\r\n", raw, f"CRLF on POSIX in {rel_path}")

            text = raw.decode("utf-8")
            for label, pattern in PII_AND_SECRET_PATTERNS:
                if pattern.search(text):
                    pii_hits.append(f"{rel_path}:{label}")
        self.assertEqual(pii_hits, [], f"PII/secret pattern hits: {pii_hits}")

    def _assert_live_v3_seam_parity(self, vt: Any) -> None:
        self.assertEqual(vt.SCHEMA, FROZEN_SCHEMA)
        self.assertEqual(vt.SPEC_PATH, FROZEN_SPEC_PATH)
        self.assertTrue((ROOT / vt.SPEC_PATH).is_file())
        self.assertEqual(vt.MAX_COMPACT_CUE_CHARS, FROZEN_MAX_COMPACT_CUE_CHARS)
        self.assertEqual(tuple(vt.LAYER_IDS), FROZEN_LAYER_IDS)
        self.assertEqual(tuple(vt.STAGE_IDS), FROZEN_STAGE_IDS)
        self.assertEqual(tuple(vt.REQUIRED_FIVE_ARTIFACTS), FROZEN_FIVE_ARTIFACTS)
        self.assertEqual(tuple(rule.key for rule in vt.P0_VETO_RULES), FROZEN_P0_VETO_KEYS)
        self.assertEqual(frozenset(vt.FORBIDDEN_MODEL_KEYS), FROZEN_FORBIDDEN_MODEL_KEYS)
        self.assertEqual(len(vt.VERIFICATION_LAYERS), 7)
        self.assertEqual(set(vt.PROBLEM_CLASS_TO_LAYERS), {1, 2, 3, 4, 5, 6, 7})

        full_plan = vt.plan_verification_taxonomy(
            [1, 2, 3, 4, 5, 6, 7],
            coupling="seam:v3_contract_parity",
            changed_paths=[FROZEN_SPEC_PATH],
            e2e_surface="ui",
        )
        self.assertEqual(full_plan["schema"], vt.SCHEMA)
        self.assertEqual(full_plan["spec"], vt.SPEC_PATH)
        self.assertIs(full_plan["business_authority"], False)
        self.assertIs(full_plan["execution_started"], False)
        self.assertEqual(full_plan["execution_authority"], FROZEN_EXECUTION_AUTHORITY)
        self.assertEqual(full_plan["model_coupling"], FROZEN_MODEL_COUPLING)
        self.assertEqual(full_plan["coupling_mode"], "seam")
        self.assertEqual(full_plan["required_layers"], list(FROZEN_LAYER_IDS))

        spec_doc = _read(FROZEN_SPEC_PATH)
        for detail in full_plan["required_layer_details"]:
            layer_id = detail["layer"]
            self.assertEqual(detail["key"], FROZEN_LAYER_KEYS[layer_id])
            self.assertEqual(detail["size"], FROZEN_LAYER_SIZES[layer_id])
            self.assertIn(f"`{layer_id}`", spec_doc)
            self.assertIn(detail["key"], spec_doc)
            self.assertIn(detail["size"], spec_doc)

        stages = full_plan["stage_plan"]
        self.assertEqual(set(stages), set(FROZEN_STAGE_IDS))
        self.assertEqual(stages["S1"]["stage_name"], FROZEN_STAGE_NAMES["S1"])
        self.assertEqual(stages["S1"]["forbidden_layers_in_parallel"], ["V5", "V6", "V7"])
        self.assertEqual(stages["S2"]["stage_name"], FROZEN_STAGE_NAMES["S2"])
        self.assertIs(stages["S2"]["runs_once_after_merge"], True)

        s3 = stages["S3"]
        self.assertEqual(s3["stage_name"], FROZEN_STAGE_NAMES["S3"])
        self.assertEqual(s3["model_selection_owner"], FROZEN_MODEL_SELECTION_OWNER)
        self.assertEqual(s3["veto_ownership"], FROZEN_VETO_OWNERSHIP)
        self.assertEqual(s3["execution_authority"], FROZEN_EXECUTION_AUTHORITY)
        self.assertEqual(s3["required_five_artifacts"], list(vt.REQUIRED_FIVE_ARTIFACTS))
        self.assertEqual([item["key"] for item in s3["p0_veto_rules"]], list(FROZEN_P0_VETO_KEYS))

        for skill_path in EIGHT_DOC_AND_SKILL_PATHS[3:]:
            skill_doc = _read(skill_path)
            self.assertIn(vt.SPEC_PATH, skill_doc)
            self.assertIn(s3["model_selection_owner"], skill_doc)
        for review_skill in EIGHT_DOC_AND_SKILL_PATHS[3:6]:
            review_doc = _read(review_skill)
            for rule in vt.P0_VETO_RULES:
                self.assertIn(rule.key, review_doc)
        for artifact in vt.REQUIRED_FIVE_ARTIFACTS:
            self.assertIn(artifact, spec_doc)
            self.assertIn(artifact, _read("skills/coordinator/multi-source-review/SKILL.md"))
            self.assertIn(artifact, _read("skills/coordinator/dispatch-parallel-task/SKILL.md"))

        ro_plan = vt.plan_verification_taxonomy([1, 5, 7], readonly_audit=True)
        self.assertEqual(ro_plan["required_layers"], ["V1", "V3"])
        hl_plan = vt.plan_verification_taxonomy([7], e2e_surface="headless")
        self.assertIn("V3", hl_plan["required_layers"])
        self.assertNotIn("V5", hl_plan["required_layers"])
        with self.assertRaises(ValueError):
            vt.reject_forbidden_model_keys({"nested": {"auditor_model": "external"}})
        self.assertIn(vt.SPEC_PATH, vt.taxonomy_reference_line())

    def test_v3_runtime_code_spec_and_skills_seam_parity(self) -> None:
        if _v3_seam_required():
            # Forced V3 seam mode (S2 merged tree or SULDE_REQUIRE_V3_SEAM=1):
            # import real runtime module directly with zero silent skip.
            vt = importlib.import_module("sulde.advisory.verification_taxonomy")
            self._assert_live_v3_seam_parity(vt)
            return

        # S1 isolated worktree mode (before core slice merges):
        # verify frozen seam anchors across spec + Skills so S2 merges cleanly.
        self.assertFalse(V3_MODULE_PATH.exists())
        self.assertNotEqual(os.environ.get("SULDE_REQUIRE_V3_SEAM"), "1")
        spec_doc = _read(FROZEN_SPEC_PATH)
        self.assertIn(FROZEN_SCHEMA, spec_doc)
        for skill_path in EIGHT_DOC_AND_SKILL_PATHS[3:]:
            skill_doc = _read(skill_path)
            self.assertIn(FROZEN_SPEC_PATH, skill_doc)
            self.assertIn(FROZEN_MODEL_SELECTION_OWNER, skill_doc)

    def test_require_v3_seam_env_flag_never_silently_skips(self) -> None:
        target = (
            "tests.test_v0130_specs_and_skills_contract."
            "TestVerificationTaxonomySpecsAndSkillsContract."
            "test_v3_runtime_code_spec_and_skills_seam_parity"
        )
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "SULDE_REQUIRE_V3_SEAM": "1"}
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "unittest", target],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        if V3_MODULE_PATH.is_file():
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertNotIn("skipped", proc.stderr.lower())
        else:
            self.assertNotEqual(proc.returncode, 0, "SULDE_REQUIRE_V3_SEAM=1 must fail loudly when module is absent")
            self.assertIn("ModuleNotFoundError", proc.stderr)


if __name__ == "__main__":
    unittest.main()
