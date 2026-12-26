"""Comprehensive S1 regression tests for Sulde v0.13.0 verification taxonomy (B-08 / #49)."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from sulde.advisory import guardian
from sulde.advisory import problem_triage as pt
from sulde.advisory import verification_taxonomy as vt
from sulde.loader import load_module, load_runtime_module

ROOT = Path(__file__).resolve().parents[1]

for _mod_name in (
    "engineering_contract",
    "platform_runtime",
    "process_lifecycle",
    "reuse_languages",
    "requirement_projection",
    "goal_feedback",
    "requirement_evidence",
    "task_context",
    "prediction_checkpoint",
    "diagnostic_chain",
    "execution_method",
    "verification_plan",
    "engineering_entry",
):
    load_runtime_module(f"scripts/kb/{_mod_name}.py", name=_mod_name)
if os.name == "nt":
    load_runtime_module("scripts/kb/windows_source_io.py", name="windows_source_io")

import diagnostic_chain as diagnosis  # noqa: E402
from engineering_contract import EvaluationBudget  # noqa: E402
import engineering_entry  # noqa: E402
import execution_method  # noqa: E402
import task_context  # noqa: E402
import verification_plan  # noqa: E402

AGY_ADAPTER = load_module(ROOT / "hooks/lib/agy_adapter.py", name="sulde_test_v0130_agy_adapter")
STAGE_PLUGIN = load_module(ROOT / "scripts/release/stage_plugin.py", name="sulde_test_v0130_stage_plugin")

FORBIDDEN_VETO_KEYS = frozenset({
    "permissionDecision",
    "permissionDecisionReason",
    "updatedInput",
    "continue",
    "stopReason",
})

# Pre-existing host-boundary capability-tier translator & sanitizer modules only.
_LEGACY_HOST_MODEL_BOUNDARY_ALLOWLIST = frozenset({
    "scripts/kb/runtime_provider.py",
    "scripts/release/install_codex_plugin.py",
    "hooks/lib/check_task_md_baseline.py",
})


def _collect_keys(obj: object) -> set[str]:
    if isinstance(obj, dict):
        keys = set(obj.keys())
        for val in obj.values():
            keys |= _collect_keys(val)
        return keys
    if isinstance(obj, (list, tuple)):
        keys: set[str] = set()
        for item in obj:
            keys |= _collect_keys(item)
        return keys
    return set()


def _isolated_env(base: Path) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("SULDE_", "CLAUDE_", "CODEX_"))
        or k.startswith("SULDE_ISOLATED_TEST_")
    }
    guard = os.environ.get("PYTHONPATH", "") if "SULDE_ISOLATED_TEST_RUN_ID" in env else ""
    env.update(
        HOME=str(base / "home"),
        USERPROFILE=str(base / "home"),
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONPATH=guard,
        SULDE_SOURCE_ROOT=str(ROOT),
        SULDE_HOME=str(base / "sulde"),
        SULDE_KB_HOME=str(base / "kb"),
        SULDE_NOTIFY="off",
    )
    return env


def _base_facts(*, upgrade_boundary_stale: bool = False) -> dict:
    facts = {
        "schema": "sulde-verification-assembly-v1",
        "context": {
            "status": "located",
            "coverage": "complete",
            "sourceVersion": "v1",
            "sources": {},
            "diff": {"status": "observed", "changed_paths": []},
            "graph": {"status": "located", "edges": []},
            "stale_paths": [],
            "inventory_complete": True,
            "omitted_paths": [],
        },
        "requirements": {"status": "unknown", "requirements": []},
        "checkpoint": {"status": "not_requested", "persisted": False},
    }
    if upgrade_boundary_stale:
        facts["upgrade_boundary_stale"] = True
    return facts


class TestTaxonomyFrozenContractAndSchema(unittest.TestCase):
    def test_frozen_exported_symbols_and_duality_matrix(self) -> None:
        self.assertEqual(vt.SCHEMA, "sulde-verification-taxonomy-v1")
        self.assertEqual(vt.SPEC_PATH, "spec/verification-taxonomy.md")
        self.assertEqual(vt.MAX_COMPACT_CUE_CHARS, 92)
        self.assertEqual(vt.LAYER_IDS, ("V1", "V2", "V3", "V4", "V5", "V6", "V7"))
        self.assertEqual(vt.STAGE_IDS, ("S1", "S2", "S3"))
        self.assertEqual(
            tuple((x.layer, x.key, x.size, x.latency_hint) for x in vt.VERIFICATION_LAYERS),
            (
                ("V1", "static_invariants", "Small", "ms"),
                ("V2", "deterministic_unit", "Small", "ms~s"),
                ("V3", "contract_seam", "Medium", "s"),
                ("V4", "consistency_resilience", "Medium", "s"),
                ("V5", "real_e2e_viewport", "Large", "s~min"),
                ("V6", "packaging_migration_delivery", "Large", "min"),
                ("V7", "observability_zeroing", "Large", "min"),
            ),
        )
        self.assertEqual(
            vt.PROBLEM_CLASS_TO_LAYERS,
            {
                1: ("V1", "V2"),
                2: ("V1", "V4"),
                3: ("V1", "V3"),
                4: ("V1", "V4"),
                5: ("V1", "V6"),
                6: ("V1", "V7"),
                7: ("V1", "V5"),
            },
        )
        self.assertEqual(
            vt.REQUIRED_FIVE_ARTIFACTS,
            (
                "original_acceptance_criteria",
                "coupling_seams_and_v1_v7_matrix",
                "real_git_diff_and_report",
                "s1_worker_fast_receipts",
                "s2_coordinator_joint_receipt",
            ),
        )
        self.assertEqual(
            tuple(r.key for r in vt.P0_VETO_RULES),
            (
                "fake_mock_for_v3_seam",
                "missed_systemic_verification_layer",
                "tampered_assertion_or_dom_green",
                "sensitive_data_or_pii_leak",
            ),
        )
        self.assertEqual(
            vt.FORBIDDEN_MODEL_KEYS,
            frozenset({
                "model", "models", "model_name", "auditor_model", "reviewer_model",
                "default_model", "allowed_models", "model_allowlist",
                "preferred_model", "reasoning_effort",
            }),
        )
        # 1:1 alignment with problem_triage.PROBLEM_CLASSES
        plan = vt.plan_verification_taxonomy([1, 2, 3, 4, 5, 6, 7])
        self.assertEqual(
            [(c["index"], c["key"], c["systemic"]) for c in plan["problem_classes"]],
            [(c.index, c.key, c.systemic) for c in pt.PROBLEM_CLASSES],
        )

    def test_wire_schema_exact_keys_advisory_boundary_and_zero_veto_keys(self) -> None:
        result = vt.plan_verification_taxonomy([3, 5], coupling="seam:api_v1", changed_paths=["app.py"])
        expected_top = {
            "schema", "spec", "business_authority", "execution_started",
            "execution_authority", "model_coupling", "readonly_audit", "e2e_surface",
            "problem_classes", "coupling_mode", "state_boundary_hits",
            "required_layers", "required_layer_details", "pruned_layers", "stage_plan",
        }
        self.assertEqual(set(result), expected_top)
        self.assertIs(result["business_authority"], False)
        self.assertIs(result["execution_started"], False)
        self.assertEqual(result["execution_authority"], "none_advisory_v1")
        self.assertEqual(result["model_coupling"], "none_external_only")
        self.assertEqual(set(result["stage_plan"]), {"S1", "S2", "S3"})
        s1, s2, s3 = result["stage_plan"]["S1"], result["stage_plan"]["S2"], result["stage_plan"]["S3"]
        self.assertEqual(
            set(s1),
            {"stage_name", "scope", "allowed_sizes", "layers", "forbidden_layers_in_parallel", "worker_slices"},
        )
        self.assertEqual(s1["allowed_sizes"], ["Small"])
        self.assertEqual(s1["forbidden_layers_in_parallel"], ["V5", "V6", "V7"])
        self.assertEqual(
            set(s2),
            {"stage_name", "scope", "coupling_mode", "layers", "required_seams", "prune_joint_seam_run", "runs_once_after_merge"},
        )
        self.assertIs(s2["runs_once_after_merge"], True)
        self.assertEqual(
            set(s3),
            {
                "stage_name", "scope", "auditor_distinct_from_author_and_coordinator",
                "read_only", "context_isolation", "model_selection_owner",
                "required_five_artifacts", "gates", "p0_veto_rules",
                "veto_ownership", "execution_authority",
            },
        )
        self.assertEqual(s3["model_selection_owner"], "external_host_or_orchestrator")
        self.assertIs(s3["auditor_distinct_from_author_and_coordinator"], True)
        self.assertIs(s3["read_only"], True)
        self.assertEqual(s3["execution_authority"], "none_advisory_v1")
        self.assertFalse(_collect_keys(result) & FORBIDDEN_VETO_KEYS)


class TestTaxonomyRoutingPruningAndSeams(unittest.TestCase):
    def test_seven_class_duality_mapping_and_headless_v5_pruning(self) -> None:
        cases = (
            ([1], "point_defect", "auto", ["V1", "V2"]),
            ([2], "architecture_topology", "auto", ["V1", "V4"]),
            ([3], "contract_drift", "auto", ["V1", "V3"]),
            ([4], "consistency_resilience", "auto", ["V1", "V4"]),
            ([5], "platform_delivery", "auto", ["V1", "V6"]),
            ([6], "observability_blindspot", "auto", ["V1", "V7"]),
            ([7], "cross_cutting_baseline", "auto", ["V1", "V5"]),
            ([7], "cross_cutting_baseline", "ui", ["V1", "V5"]),
            ([7], "cross_cutting_baseline", "headless", ["V1", "V3"]),
        )
        for idx_list, key_name, surface, expected_layers in cases:
            with self.subTest(cls=idx_list, surface=surface):
                by_int = vt.plan_verification_taxonomy(idx_list, e2e_surface=surface)
                by_key = vt.plan_verification_taxonomy([key_name, idx_list[0]], e2e_surface=surface)
                self.assertEqual(by_int, by_key)
                self.assertEqual(by_int["required_layers"], expected_layers)

        # Class 1 prunes V3-V7 and prunes S2 joint seam run
        cls1 = vt.plan_verification_taxonomy([1])
        self.assertEqual([p["layer"] for p in cls1["pruned_layers"]], ["V3", "V4", "V5", "V6", "V7"])
        self.assertEqual(cls1["stage_plan"]["S1"]["layers"], ["V1", "V2"])
        self.assertEqual(cls1["stage_plan"]["S2"]["layers"], [])
        self.assertIs(cls1["stage_plan"]["S2"]["prune_joint_seam_run"], True)

        # Class 7 headless explicitly prunes V5 and routes V3
        headless = vt.plan_verification_taxonomy(
            [3, 5, 7],
            e2e_surface="headless",
            coupling="seam:verification_taxonomy_schema_and_spec_anchors",
            changed_paths=["sulde/advisory/verification_taxonomy.py"],
        )
        self.assertEqual(headless["required_layers"], ["V1", "V2", "V3", "V6"])
        pruned_map = {p["layer"]: p["reason"] for p in headless["pruned_layers"]}
        self.assertEqual(pruned_map["V5"], "headless_cross_cutting_no_ui_viewport")
        self.assertEqual(set(pruned_map), {"V4", "V5", "V7"})
        v3_detail = next(d for d in headless["required_layer_details"] if d["layer"] == "V3")
        self.assertIn("headless_cross_cutting_baseline_requires_contract_seam", v3_detail["reasons"])

    def test_readonly_audit_prunes_to_v1_v3_and_validates_before_short_circuit(self) -> None:
        ro = vt.plan_verification_taxonomy(
            [1, 2, 3, 4, 5, 6, 7],
            readonly_audit=True,
            changed_paths=["data/state/ledger.db"],
            state_paths=["data/state/"],
            upgrade_boundary_stale=True,
        )
        self.assertEqual(ro["required_layers"], ["V1", "V3"])
        self.assertEqual([p["layer"] for p in ro["pruned_layers"]], ["V2", "V4", "V5", "V6", "V7"])
        self.assertTrue(
            all(p["reason"] == "readonly_audit_skips_heavy_or_mutating_verification" for p in ro["pruned_layers"])
        )
        self.assertEqual(ro["state_boundary_hits"], ["data/state/ledger.db"])

        # Fail-closed validation MUST run BEFORE readonly_audit=True short-circuiting
        for bad_kwargs in (
            {"problem_classes": [99]},
            {"problem_classes": [True]},
            {"e2e_surface": "mobile"},
            {"coupling": "none", "seams": ["api_v1"]},
            {"state_paths": ["../escape/**"]},
            {"model": "forbidden"},
        ):
            with self.subTest(bad=bad_kwargs):
                with self.assertRaises(ValueError):
                    vt.plan_verification_taxonomy(readonly_audit=True, **bad_kwargs)

    def test_doc_only_vs_empty_vs_protocol_and_executable_paths(self) -> None:
        doc_only = vt.plan_verification_taxonomy(changed_paths=["README.md", "docs/NOTES.TXT"])
        self.assertEqual(doc_only["required_layers"], ["V1"])
        pruned_doc = {p["layer"]: p["reason"] for p in doc_only["pruned_layers"]}
        self.assertEqual(pruned_doc["V2"], "documentation_only_no_runtime_defect")

        empty = vt.plan_verification_taxonomy()
        self.assertEqual(empty["required_layers"], ["V1"])
        pruned_empty = {p["layer"]: p["reason"] for p in empty["pruned_layers"]}
        self.assertEqual(pruned_empty["V2"], "not_triggered_by_selected_problem_classes")

        spec_change = vt.plan_verification_taxonomy(changed_paths=["spec/verification-taxonomy.md"])
        self.assertEqual(spec_change["required_layers"], ["V1", "V3"])
        v3 = next(d for d in spec_change["required_layer_details"] if d["layer"] == "V3")
        self.assertIn("protocol_or_hook_boundary_change", v3["reasons"])
        self.assertEqual(
            {p["layer"]: p["reason"] for p in spec_change["pruned_layers"]}["V2"],
            "not_triggered_by_selected_problem_classes",
        )

        hook_change = vt.plan_verification_taxonomy(changed_paths=["hooks/user_prompt_submit.py"])
        self.assertEqual(hook_change["required_layers"], ["V1", "V2", "V3"])

    def test_worker_slices_overlap_exports_consumes_and_coupling_fail_closed(self) -> None:
        # Disjoint slices with coupling="none" succeed and prune S2
        disjoint = vt.plan_verification_taxonomy(
            [1],
            coupling="none",
            worker_slices=[
                {"name": "w-a", "owned_paths": ["sulde/advisory"], "exports": ["alpha"]},
                {"name": "w-b", "owned_paths": ["sulde/advisory_extra/x.py"], "consumes": ["beta"]},
            ],
        )
        self.assertEqual(disjoint["coupling_mode"], "none")
        self.assertEqual(disjoint["stage_plan"]["S2"]["required_seams"], [])
        self.assertIs(disjoint["stage_plan"]["S2"]["prune_joint_seam_run"], True)

        # Exact owned_paths overlap -> auto seam & V3; contradicts coupling="none"
        exact_slices = [
            {"name": "w-a", "owned_paths": ["app/core.py"]},
            {"name": "w-b", "owned_paths": ["app/core.py"]},
        ]
        exact_plan = vt.plan_verification_taxonomy([1], worker_slices=exact_slices)
        self.assertEqual(exact_plan["coupling_mode"], "seam")
        self.assertIn("V3", exact_plan["required_layers"])
        self.assertTrue(any(s["kind"] == "owned_path_overlap" for s in exact_plan["stage_plan"]["S2"]["required_seams"]))
        with self.assertRaisesRegex(ValueError, "contradicts"):
            vt.plan_verification_taxonomy([1], coupling="none", worker_slices=exact_slices)

        # POSIX directory-prefix overlap -> auto seam & V3; contradicts coupling="none"
        prefix_slices = [
            {"name": "w-dir", "owned_paths": ["sulde/advisory"]},
            {"name": "w-file", "owned_paths": ["sulde/advisory/verification_taxonomy.py"]},
        ]
        prefix_plan = vt.plan_verification_taxonomy([1], worker_slices=prefix_slices)
        self.assertEqual(prefix_plan["coupling_mode"], "seam")
        self.assertIn("V3", prefix_plan["required_layers"])
        with self.assertRaisesRegex(ValueError, "contradicts"):
            vt.plan_verification_taxonomy([1], coupling="none", worker_slices=prefix_slices)

        # exports ∩ consumes across distinct workers -> auto seam; self-export ignored
        ec_slices = [
            {"name": "w-prod", "owned_paths": ["a.py"], "exports": ["schema:v1", "self_tok"], "consumes": ["self_tok"]},
            {"name": "w-cons", "owned_paths": ["b.py"], "consumes": ["schema:v1"]},
        ]
        ec_plan = vt.plan_verification_taxonomy([1], worker_slices=ec_slices)
        ec_seams = ec_plan["stage_plan"]["S2"]["required_seams"]
        self.assertEqual(
            ec_seams,
            [{"name": "export_consume:schema:v1", "kind": "export_consume", "producer": "w-prod", "consumer": "w-cons", "paths": []}],
        )
        self.assertIn("V3", ec_plan["required_layers"])
        with self.assertRaisesRegex(ValueError, "contradicts"):
            vt.plan_verification_taxonomy([1], coupling="none", worker_slices=ec_slices)

        # Explicit coupling="seam" and "seam:<slug>" always enforce V3
        seam_bare = vt.plan_verification_taxonomy(coupling="seam")
        self.assertEqual(seam_bare["coupling_mode"], "seam")
        self.assertIn("V3", seam_bare["required_layers"])
        seam_slug = vt.plan_verification_taxonomy(coupling="seam:contract.v1-a_b")
        self.assertEqual(
            seam_slug["stage_plan"]["S2"]["required_seams"],
            [{"name": "contract.v1-a_b", "kind": "declared_coupling_seam", "producer": "", "consumer": "", "paths": []}],
        )

        # Fail-closed validation checks
        for bad in (
            {"coupling": "seam:"},
            {"coupling": "seam:bad space"},
            {"coupling": "unknown"},
            {"problem_classes": "point_defect"},
            {"changed_paths": "app.py"},
            {"seams": "api_v1"},
            {"worker_slices": [{"name": "a", "owned_paths": ["x.py"]}, {"name": "a", "owned_paths": ["y.py"]}]},
            {"worker_slices": [{"name": " ", "owned_paths": ["x.py"]}]},
            {"worker_slices": [{"name": "a", "owned_paths": "x.py"}]},
            {"worker_slices": [{"name": "a", "owned_paths": ["x.py"], "exports": "tok"}]},
            {"worker_slices": [{"name": "a", "owned_paths": ["x.py"], "extra": 1}]},
            {"seams": [{"name": "s", "extra": 1}]},
            {"readonly_audit": "true"},
            {"upgrade_boundary_stale": 1},
            {"unexpected_kwarg": True},
        ):
            with self.subTest(invalid=bad):
                with self.assertRaises(ValueError):
                    vt.plan_verification_taxonomy(**bad)

    def test_state_paths_glob_and_ddl_or_stale_escalation(self) -> None:
        hit = vt.plan_verification_taxonomy(
            [1],
            changed_paths=["data/state/ledger.db", "data/state_other/ignore.db", "migrations/001.sql", "002.sql"],
            state_paths=["data/state/", "**/*.sql"],
        )
        self.assertEqual(hit["state_boundary_hits"], ["002.sql", "data/state/ledger.db", "migrations/001.sql"])
        self.assertEqual(hit["required_layers"], ["V1", "V2", "V4", "V6"])
        details = {d["layer"]: d["reasons"] for d in hit["required_layer_details"]}
        self.assertIn("persistent_state_or_ddl_consistency_escalation", details["V4"])
        self.assertIn("persistent_state_or_ddl_migration_rollback_escalation", details["V6"])

        stale = vt.plan_verification_taxonomy([1], upgrade_boundary_stale=True)
        self.assertEqual(stale["required_layers"], ["V1", "V2", "V4", "V6"])
        stale_details = {d["layer"]: d["reasons"] for d in stale["required_layer_details"]}
        self.assertIn("upgrade_boundary_stale_conservative_escalation", stale_details["V4"])
        self.assertIn("upgrade_boundary_stale_conservative_escalation", stale_details["V6"])

        for bad_pat in ("/etc/passwd", "../secret/**", 'C' ':\\state', "data\\state", "/", ""):
            with self.subTest(bad_pat=bad_pat):
                with self.assertRaises(ValueError):
                    vt.plan_verification_taxonomy(state_paths=[bad_pat])


class TestZeroModelCouplingFailClosed(unittest.TestCase):
    def test_forbidden_model_keys_rejected_recursively_and_unconditionally(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="sulde-v0130-nomodel-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        (root / "app.py").write_text("def f(): return 1\n", encoding="utf-8")

        for key in sorted(vt.FORBIDDEN_MODEL_KEYS):
            for variant in (key, key.upper()):
                with self.subTest(key=variant):
                    with self.assertRaisesRegex(ValueError, "model-agnostic"):
                        vt.reject_forbidden_model_keys({variant: "x"})
                    with self.assertRaisesRegex(ValueError, "model-agnostic"):
                        vt.reject_forbidden_model_keys({"nested": [{"inner": {variant: "x"}}]})
                    with self.assertRaisesRegex(ValueError, "model-agnostic"):
                        vt.plan_verification_taxonomy(**{variant: "x"})
                    with self.assertRaisesRegex(ValueError, "model-agnostic"):
                        vt.plan_verification_taxonomy(
                            worker_slices=[{"name": "w1", "owned_paths": ["app.py"], variant: "x"}]
                        )
                    with self.assertRaisesRegex(ValueError, "model-agnostic"):
                        vt.plan_verification_taxonomy(seams=[{"name": "s1", variant: "x"}])
                    with self.assertRaisesRegex(ValueError, "model-agnostic"):
                        verification_plan.plan(["app.py"], {}, **{variant: "x"})
                    with self.assertRaisesRegex(ValueError, "model-agnostic"):
                        verification_plan.plan_taxonomy([1], **{variant: "x"})
                    with self.assertRaisesRegex(ValueError, "model-agnostic"):
                        verification_plan.plan_from_facts({"paths": ["app.py"], variant: "x"}, _base_facts())
                    with self.assertRaisesRegex(ValueError, "model-agnostic"):
                        verification_plan.assemble(root, {"paths": ["app.py"], variant: "x"}, EvaluationBudget(time.monotonic() + 5))

    def test_production_source_tree_has_zero_unauthorized_model_name_coupling(self) -> None:
        # Construct regex via segmented strings so this test never self-matches.
        tokens = (
            ("g" + "pt") + r"[-_]?\d",
            ("cl" + "aude") + r"[-_](?:" + ("op" + "us") + "|" + ("son" + "net") + "|" + ("hai" + "ku") + ")",
            r"(?:" + ("op" + "us") + "|" + ("son" + "net") + "|" + ("hai" + "ku") + r")",
            ("gem" + "ini") + r"[-_]?\d",
            r"o[134][-_](?:mini|pro|high)",
            ("deep" + "seek") + r"[-_]?\w+",
            ("qw" + "en") + r"[-_]?\d",
            ("lla" + "ma") + r"[-_]?\d",
            ("mist" + "ral") + r"[-_]?\d",
        )
        rx = re.compile(r"\b(?:" + "|".join(tokens) + r")\b", re.IGNORECASE)
        hits: list[str] = []
        for sub in ("sulde", "scripts", "hooks", "integrations", "tools"):
            base = ROOT / sub
            if not base.is_dir():
                continue
            for path in sorted(base.rglob("*.py")):
                rel = path.relative_to(ROOT).as_posix()
                if sub != "sulde" and rel in _LEGACY_HOST_MODEL_BOUNDARY_ALLOWLIST:
                    continue
                content = path.read_text(encoding="utf-8", errors="replace")
                for lineno, line in enumerate(content.splitlines(), 1):
                    match = rx.search(line)
                    if match:
                        hits.append(f"{rel}:{lineno}:{match.group(0)}")
        self.assertEqual(hits, [], f"unexpected concrete model names in production source: {hits}")


class TestVerificationPlanAndEngineeringEntryIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-v0130-vp-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        (self.root / "app").mkdir()
        (self.root / "app/pure.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        (self.root / "app/store.py").write_text("SQL = 'ALTER TABLE ledger ADD COLUMN rev INT'\n", encoding="utf-8")

    def test_opt_in_backward_compatibility_strict_bool_and_forged_key_rejection(self) -> None:
        base_plan = verification_plan.plan(["app/pure.py"], {"app/pure.py": ["tests/t.py"]}, root=self.root)
        self.assertNotIn("verification_taxonomy", base_plan)
        disabled_plan = verification_plan.plan(["app/pure.py"], {"app/pure.py": ["tests/t.py"]}, root=self.root, taxonomy=False)
        self.assertEqual(base_plan, disabled_plan)

        assembled = verification_plan.assemble(self.root, {"paths": ["app/pure.py"]}, EvaluationBudget(time.monotonic() + 5))
        assembled_false = verification_plan.assemble(
            self.root, {"paths": ["app/pure.py"], "taxonomy": False}, EvaluationBudget(time.monotonic() + 5)
        )
        self.assertNotIn("verification_taxonomy", assembled)
        self.assertEqual(assembled, assembled_false)

        # Strict bool, forged verification_taxonomy, and taxonomy=False conflict rejection
        for bad_params in (
            {"paths": ["app/pure.py"], "taxonomy": "true"},
            {"paths": ["app/pure.py"], "taxonomy": 1},
            {"paths": ["app/pure.py"], "taxonomy": None},
            {"paths": ["app/pure.py"], "readonly_audit": "yes"},
            {"paths": ["app/pure.py"], "readonly_audit": 1},
            {"paths": ["app/pure.py"], "verification_taxonomy": {"required_layers": ["V1"]}},
            {"paths": ["app/pure.py"], "taxonomy": False, "problem_classes": [3]},
            {"paths": ["app/pure.py"], "taxonomy": False, "seams": ["s1"]},
            {"paths": ["app/pure.py"], "taxonomy": False, "worker_slices": [{"name": "w", "owned_paths": ["app/pure.py"]}]},
            {"paths": ["app/pure.py"], "taxonomy": False, "coupling": "seam"},
            {"paths": ["app/pure.py"], "taxonomy": False, "readonly_audit": True},
            {"paths": ["app/pure.py"], "taxonomy": False, "e2e_surface": "headless"},
            {"changed_paths": "app/pure.py", "taxonomy": True},
        ):
            with self.subTest(bad=bad_params):
                with self.assertRaises(ValueError):
                    verification_plan.assemble(self.root, bad_params, EvaluationBudget(time.monotonic() + 5))
                with self.assertRaises(ValueError):
                    verification_plan.plan_from_facts(bad_params, _base_facts(), root=self.root)

    def test_assemble_changed_paths_forwarding_ddl_stale_and_cli_python_S(self) -> None:
        caller_params = {
            "changed_paths": ["app/store.py"],
            "problem_classes": [3],
            "review_checks": True,
            "taxonomy": True,
        }
        snapshot_before = copy.deepcopy(caller_params)
        with mock.patch.object(task_context, "query", wraps=task_context.query) as ctx_spy, \
             mock.patch.object(diagnosis, "query", wraps=diagnosis.query) as diag_spy:
            assembled = verification_plan.assemble(self.root, caller_params, EvaluationBudget(time.monotonic() + 5))
        # Caller params MUST NOT be mutated
        self.assertEqual(caller_params, snapshot_before)
        self.assertNotIn("paths", caller_params)
        self.assertEqual(ctx_spy.call_args.args[1]["paths"], ["app/store.py"])
        self.assertEqual(diag_spy.call_args.args[1]["paths"], ["app/store.py"])

        # Real DDL in app/store.py escalates V4+V6 alongside V1+V2+V3
        tax = assembled["verification_taxonomy"]
        self.assertEqual(tax["schema"], vt.SCHEMA)
        self.assertEqual(tax["state_boundary_hits"], ["app/store.py"])
        self.assertEqual(tax["required_layers"], ["V1", "V2", "V3", "V4", "V6"])

        # plan_taxonomy directly reuses DDL boundary detection
        direct_tax = verification_plan.plan_taxonomy([1], changed_paths=["app/store.py"], root=self.root)
        self.assertEqual(direct_tax["state_boundary_hits"], ["app/store.py"])
        self.assertEqual(direct_tax["required_layers"], ["V1", "V2", "V4", "V6"])

        # upgrade_boundary_stale=True conservatively escalates V4+V6 when opted in,
        # while non-taxonomy plan_from_facts remains unchanged.
        stale_plain = verification_plan.plan_from_facts(
            {"paths": ["app/pure.py"]}, _base_facts(upgrade_boundary_stale=True), root=self.root
        )
        self.assertNotIn("verification_taxonomy", stale_plain)
        stale_tax = verification_plan.plan_from_facts(
            {"paths": ["app/pure.py"], "problem_classes": [1]},
            _base_facts(upgrade_boundary_stale=True),
            root=self.root,
        )["verification_taxonomy"]
        self.assertEqual(stale_tax["required_layers"], ["V1", "V2", "V4", "V6"])

        # Real CLI engineering_entry.py under python -S -B
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
        env.pop("PYTHONPATH", None)
        payload_in = json.dumps({
            "changed_paths": ["app/store.py"],
            "problem_classes": [3, 7],
            "e2e_surface": "headless",
            "coupling": "seam:store_ddl",
        })
        cli_ok = subprocess.run(
            [sys.executable, "-S", "-B", str(ROOT / "scripts/kb/engineering_entry.py"),
             "query", "verification-plan", "--root", str(self.root), "--input-json", payload_in],
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=10,
        )
        self.assertEqual(cli_ok.returncode, 0, cli_ok.stderr + cli_ok.stdout)
        cli_tax = json.loads(cli_ok.stdout)["payload"]["verification_taxonomy"]
        self.assertEqual(cli_tax["required_layers"], ["V1", "V2", "V3", "V4", "V6"])
        self.assertEqual(
            {p["layer"]: p["reason"] for p in cli_tax["pruned_layers"]}["V5"],
            "headless_cross_cutting_no_ui_viewport",
        )

        # CLI rejects forbidden model key fail-closed with returncode 2
        cli_bad = subprocess.run(
            [sys.executable, "-S", "-B", str(ROOT / "scripts/kb/engineering_entry.py"),
             "query", "verification-plan", "--root", str(self.root),
             "--input-json", json.dumps({"paths": ["app/pure.py"], "auditor_model": "forbidden"})],
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=10,
        )
        self.assertEqual(cli_bad.returncode, 2)
        self.assertEqual(json.loads(cli_bad.stdout)["status"], "unavailable")


class TestTriageExecutionMethodStagePluginAndZeroIO(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-v0130-trihost-")
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name).resolve()
        self.home = self.base / "home"
        self.sulde_home = self.base / "sulde"
        self.kb_home = self.base / "kb"
        self.workspace = self.base / "workspace"
        for d in (self.home, self.sulde_home, self.kb_home, self.workspace):
            d.mkdir(parents=True, exist_ok=True)
        self.env = _isolated_env(self.base)

    def test_triage_compact_cue_480_cap_zero_io_and_trihost_dedup(self) -> None:
        # Worst-case all 7 classes + topology_check_needed=True stays <= 480 and keeps both spec links
        worst = pt.TriageAssessment(
            should_emit=True,
            stage="plan_design",
            candidate_classes=(1, 2, 3, 4, 5, 6, 7),
            systemic_cues=("architecture_topology", "contract_drift", "consistency_resilience", "observability_blindspot", "cross_cutting_baseline"),
            topology_check_needed=True,
        )
        cue = vt.render_compact_cue(worst)
        self.assertTrue(cue)
        self.assertLessEqual(len(cue), vt.MAX_COMPACT_CUE_CHARS)
        self.assertEqual(cue, vt.render_compact_cue(worst.to_dict()))
        hint = pt.render_triage_hint(worst)
        self.assertLessEqual(len(hint), pt.MAX_HINT_CHARS)
        self.assertIn("spec/problem-triage.md", hint)
        self.assertIn("spec/verification-taxonomy.md", hint)
        self.assertIn(cue, hint)
        for q in pt.PRE_PLAN_QUESTIONS:
            self.assertIn(q, hint)

        # Silent cases remain empty
        for silent in (None, {}, pt.TriageAssessment(should_emit=False, stage="none")):
            self.assertEqual(vt.render_compact_cue(silent), "")
        for prompt in ("", "你好", "进入下一步", "停止修复，等我确认", "查看 git status"):
            text, _ = pt.evaluate_triage_hint(prompt)
            self.assertEqual(text, "")

        # Zero I/O verified via sys.addaudithook in clean subprocess
        audit_code = (
            "import sys\n"
            f"sys.path.insert(0, {str(ROOT)!r})\n"
            "from sulde.advisory import problem_triage as pt, verification_taxonomy as vt\n"
            "def _audit(event, _args):\n"
            "    if event in {'open','os.scandir','subprocess.Popen','os.mkdir','os.remove','os.rename'}:\n"
            "        raise AssertionError('unexpected I/O: ' + event)\n"
            "sys.addaudithook(_audit)\n"
            "res = vt.plan_verification_taxonomy([1,3,5,7], e2e_surface='headless', coupling='seam:s1', "
            "changed_paths=['data/state/a.db'], state_paths=['data/state/'])\n"
            "assert res['required_layers'] == ['V1','V2','V3','V4','V6']\n"
            "for sample in ('你好', '只读分析多副本 sqlite 锁死与 nacos 契约漂移', '出改造方案：全局 RBAC 权限基线缺失'):\n"
            "    txt, assessment = pt.evaluate_triage_hint(sample)\n"
            "    assert len(txt) <= 480\n"
            "    assert len(vt.render_compact_cue(assessment)) <= 92\n"
        )
        done = subprocess.run(
            [sys.executable, "-B", "-c", audit_code],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
        )
        self.assertEqual(done.returncode, 0, done.stderr)

        # Tri-host delivery + AGY dedup preservation + zero veto keys
        prompt = "出改造方案：多副本共享 SQLite 与 Nacos watch 契约漂移导致扣费重复，请先做架构评估"
        with mock.patch.dict(os.environ, self.env, clear=False), \
             mock.patch.object(AGY_ADAPTER.kb_recall, "collect", return_value=[]), \
             mock.patch.object(AGY_ADAPTER.mem_recall, "collect", return_value=[]):
            g_out = guardian.evaluate(
                "UserPromptSubmit",
                {"prompt": prompt, "cwd": str(self.workspace), "session_id": "v0130-g", "client": "codex"},
                home=self.kb_home,
            )
            self.assertIn("spec/verification-taxonomy.md", g_out["segments"]["triage"])
            self.assertFalse(_collect_keys(g_out) & FORBIDDEN_VETO_KEYS)

            a1 = AGY_ADAPTER.handle_event(
                "PreInvocation",
                {"conversationId": "conv-v0130-1", "workspacePath": str(self.workspace),
                 "initialNumSteps": 0, "invocationNum": 1, "lastUserInput": prompt},
                home=self.kb_home,
            )
            a2 = AGY_ADAPTER.handle_event(
                "PreInvocation",
                {"conversationId": "conv-v0130-1", "workspacePath": str(self.workspace),
                 "initialNumSteps": 0, "invocationNum": 2, "lastUserInput": prompt},
                home=self.kb_home,
            )
            t1 = "\n".join(str((s.get("systemMessage") or {}).get("systemMessage") or "") for s in a1.get("injectSteps") or [])
            t2 = "\n".join(str((s.get("systemMessage") or {}).get("systemMessage") or "") for s in a2.get("injectSteps") or [])
            self.assertIn("spec/verification-taxonomy.md", t1)
            self.assertNotIn("spec/verification-taxonomy.md", t2)
            self.assertFalse(_collect_keys(a1) & FORBIDDEN_VETO_KEYS)

    def test_execution_method_bounds_python_S_and_stage_plugin_registration(self) -> None:
        prompt_text = execution_method.execution_method_prompt()
        self.assertLess(len(prompt_text.encode("utf-8")), 1500)
        ref_text = execution_method.execution_method_reference()
        self.assertIn(pt.triage_reference_line(), ref_text)
        self.assertIn(vt.taxonomy_reference_line(), ref_text)
        self.assertIn("spec/verification-taxonomy.md", ref_text)

        # Verify stage_plugin registration in both CLAUDE_FILES and RUNTIME_FILES
        self.assertIn("spec/verification-taxonomy.md", STAGE_PLUGIN.CLAUDE_FILES)
        self.assertIn("spec/verification-taxonomy.md", STAGE_PLUGIN.RUNTIME_FILES)

        # Verify execution_method + engineering_entry describe guide=execution under python -S
        # even in a minimal copied runtime tree without sulde_paths.py.
        min_root = self.base / "min_runtime"
        kb_dir = min_root / "scripts/kb"
        kb_dir.mkdir(parents=True)
        shutil.copytree(ROOT / "sulde", min_root / "sulde", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        shutil.copyfile(ROOT / "scripts/kb/execution_method.py", kb_dir / "execution_method.py")
        check_code = (
            "import importlib.util\n"
            f"spec = importlib.util.spec_from_file_location('em', {str(kb_dir / 'execution_method.py')!r})\n"
            "mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)\n"
            "assert len(mod.execution_method_prompt().encode('utf-8')) < 1500\n"
            "assert 'spec/verification-taxonomy.md' in mod.execution_method_reference()\n"
        )
        env = {**self.env}
        env.pop("PYTHONPATH", None)
        proc = subprocess.run(
            [sys.executable, "-S", "-B", "-c", check_code],
            capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
