"""Dual-mode S1/S2 contract tests for B-12 self-evolution governance spec and staging."""

from __future__ import annotations

import importlib
import json
import os
from pathlib import Path
import re
import unittest

from sulde.loader import load_module

REPO_ROOT = Path(__file__).resolve().parents[1]
SPEC_REL = "spec/self-evolution-governance.md"
STAGER_PATH = REPO_ROOT / "scripts" / "release" / "stage_plugin.py"
EVO_MOD_PATH = REPO_ROOT / "sulde" / "advisory" / "evo_audit.py"
GOLDEN_MANIFEST_PATH = REPO_ROOT / "tests" / "golden_replay" / "MANIFEST.json"

FROZEN_AUDIT_SCHEMA = "sulde-evo-audit-v1"
FROZEN_MANIFEST_SCHEMA = "sulde-golden-replay-manifest-v1"
FROZEN_REPLAY_SCHEMA = "sulde-golden-replay-v1"
FROZEN_EXECUTION_AUTHORITY = "none_advisory_v1"
FROZEN_MODEL_COUPLING = "none_external_only"
FROZEN_MODEL_SELECTION_OWNER = "external_host_or_orchestrator"
FROZEN_RING1_CODE = "RING1_FROZEN_BLOCKED"
FROZEN_MAX_FP_RATE = 0.05
FROZEN_MIN_POSITIVE_RECALL = 0.90

FROZEN_FORBIDDEN_MODEL_KEYS: frozenset[str] = frozenset({
    "model", "models", "model_name", "auditor_model", "reviewer_model",
    "default_model", "allowed_models", "model_allowlist", "preferred_model",
    "reasoning_effort",
})

REQUIRED_HEADINGS: tuple[str, ...] = (
    "## Purpose and governance boundary",
    "## Three-Ring autonomy matrix",
    "## Five-Stage closed loop",
    "## Quantitative Sense triggers and North-Star five-question filter",
    "## Frozen Golden Replay Judge and Anti-Goodhart dual-metric gate",
    "## Phase E1 CLI contract and phased rollout (E1 -> E2 -> E3)",
    "## Cross-references",
)

REQUIRED_SPEC_ANCHORS: tuple[str, ...] = (
    "advisory-v1", FROZEN_EXECUTION_AUTHORITY, FROZEN_MODEL_COUPLING,
    FROZEN_MODEL_SELECTION_OWNER, FROZEN_RING1_CODE, "RING2_PROPOSAL_GATED",
    "RING3_SEMI_AUTO", FROZEN_AUDIT_SCHEMA, FROZEN_MANIFEST_SCHEMA,
    FROZEN_REPLAY_SCHEMA, "snr_fp_degradation", "low_adoption_rule_bloat",
    "perf_or_contract_breach", "cross_project_verified_pattern", "insufficient_data",
    "Q1_ZERO_MODEL_COUPLING", "Q2_NO_SCHEMA_MUTATION_OR_DAEMON",
    "Q3_JSON_IPC_AND_NO_PRIVATE_PATH", "Q4_ANTI_BLOAT_CAPACITY_RATCHET",
    "Q5_VERIFIED_TELEMETRY_PROVENANCE", "Single In-Flight Slot", "6 x 4h",
    "PreInvocation <= 900 chars", "> 300", "0.05", "0.90", "2 MiB",
    "mode=ro&immutable=1", "sulde-evo-audit", "tests/golden_replay/MANIFEST.json",
    "[task-authoring.md](task-authoring.md)",
    "[verification-plan.md](verification-plan.md)",
    "[anti-self-deception-eval.md](anti-self-deception-eval.md)",
    "[agent-injection-defense.md](agent-injection-defense.md)",
)


def _build_concrete_model_re() -> re.Pattern[str]:
    tier = "|".join("".join(p) for p in (("op", "us"), ("son", "net"), ("hai", "ku")))
    mp = "(?:-" + "".join(("mi", "ni")) + "|-" + "".join(("pr", "o")) + ")?"
    branches = (
        tier,
        "".join(("gp", "t-")) + r"[0-9][a-z0-9._-]*",
        "".join(("cla", "ude-")) + f"(?:[0-9]|{tier})[a-z0-9._-]*",
        "".join(("gem", "ini-")) + r"[0-9][a-z0-9._-]*",
        "".join(("o", "1")) + mp,
        "".join(("o", "3")) + mp,
        "".join(("o", "4-", "mi", "ni")),
        "".join(("dee", "psee", "k-")) + r"[a-z0-9._-]+",
        "".join(("qw", "en-")) + r"[a-z0-9._-]+",
        "".join(("lla", "ma-")) + r"[0-9][a-z0-9._-]*",
        "".join(("co", "dex-", "mi", "ni")),
    )
    return re.compile(r"\b(?:" + "|".join(branches) + r")\b", re.IGNORECASE)


def _build_veto_contradictions() -> tuple[re.Pattern[str], ...]:
    return (
        re.compile("".join(("拥有", "执行", "否决权"))),
        re.compile(r"\b" + "".join(("block", "ing-v1")) + r"\b", re.IGNORECASE),
        re.compile(r"\b" + "".join(("enfo", "rce-deny-v1")) + r"\b", re.IGNORECASE),
    )


def _build_pii_patterns() -> tuple[tuple[str, re.Pattern[str]], ...]:
    win_u = r"[A-Za-z]:\\" + "".join(("Us", "ers")) + r"\\"
    mac_u = "/" + "".join(("Us", "ers")) + "/"
    lin_u = "/" + "".join(("ho", "me")) + "/"
    api_p = (
        r"\b(?:" + "sk" + r"-[A-Za-z0-9]{16,}|"
        + "ghp" + r"_[A-Za-z0-9]{20,}|"
        + "AK" + r"IA[0-9A-Z]{16})\b"
    )
    return (
        ("raw_home_path", re.compile(f"(?:{win_u}|{mac_u}|{lin_u})[A-Za-z0-9._-]+")),
        ("email_address", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),
        ("api_token", re.compile(api_p)),
        ("private_key", re.compile("-----" + "BEGIN [A-Z ]+ PRIVATE KEY" + "-----")),
    )


_MODEL_RE = _build_concrete_model_re()
_VETO_PATTERNS = _build_veto_contradictions()
_PII_PATTERNS = _build_pii_patterns()
_FORBIDDEN_SLASH_CMDS = tuple(
    "/" + c for c in ("model", "mode", "assign", "clear", "ralph-loop", "reasoning", "new")
)


def _read_text(rel_path: str) -> str:
    return (REPO_ROOT / rel_path).read_text(encoding="utf-8")


class TestB12EvoSpecContract(unittest.TestCase):
    """Verify B-12 self-evolution spec, staging manifests, cross-refs, hygiene, and S1/S2 parity."""

    def test_spec_utf8_lf_required_headings_and_anchors(self) -> None:
        raw = (REPO_ROOT / SPEC_REL).read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "UTF-8 BOM forbidden")
        self.assertNotIn(b"\x00", raw, "NUL byte forbidden")
        self.assertNotIn(b"\r", raw, "CR/CRLF forbidden in spec")
        self.assertTrue(raw.endswith(b"\n"), "missing trailing newline")

        doc = raw.decode("utf-8")
        for heading in REQUIRED_HEADINGS:
            self.assertIn(f"\n{heading}\n", doc, f"missing heading {heading!r}")
        for anchor in REQUIRED_SPEC_ANCHORS:
            self.assertIn(anchor, doc, f"missing anchor {anchor!r}")
        for key in sorted(FROZEN_FORBIDDEN_MODEL_KEYS):
            self.assertIn(f"`{key}`", doc, f"missing forbidden model key `{key}`")
        for rx in _VETO_PATTERNS:
            self.assertIsNone(rx.search(doc), f"veto contradiction matched: {rx.pattern}")

    def test_stage_plugin_packages_spec_and_preserves_frozen_allowlist(self) -> None:
        stager = load_module(STAGER_PATH, name="stage_plugin_b12_contract")
        self.assertIn(SPEC_REL, stager.CLAUDE_FILES)
        self.assertIn(SPEC_REL, stager.RUNTIME_FILES)
        self.assertTrue(stager.is_claude_release_path(Path(SPEC_REL)))
        self.assertEqual(
            stager.REQUIRED_RUNTIME_SOURCE_FILES,
            stager._FROZEN_REQUIRED_RUNTIME_SOURCE_ALLOWLIST,
        )
        self.assertNotIn(Path(SPEC_REL), stager.REQUIRED_RUNTIME_SOURCE_FILES)
        self.assertEqual(
            stager._validated_required_runtime_sources(REPO_ROOT),
            stager.REQUIRED_RUNTIME_SOURCE_FILES,
        )

    def test_cross_references_in_task_authoring_and_verification_plan(self) -> None:
        stager = load_module(STAGER_PATH, name="stage_plugin_b12_contract")
        authoring_path = REPO_ROOT / "spec" / "task-authoring.md"
        authoring = authoring_path.read_text(encoding="utf-8")
        self.assertIn("[self-evolution-governance.md](self-evolution-governance.md)", authoring)
        for rel in re.findall(r"\]\(([^)]+)\)", authoring):
            target = (authoring_path.parent / rel).resolve()
            self.assertTrue(target.is_relative_to(REPO_ROOT), f"link escapes root: {rel}")
            self.assertTrue(target.is_file(), f"missing link target: {rel}")
            rel_parts = target.relative_to(REPO_ROOT).parts
            self.assertNotIn("knowledge", rel_parts)
            self.assertNotIn("skills", rel_parts)
            if rel_parts and rel_parts[0] == "spec":
                rel_posix = target.relative_to(REPO_ROOT).as_posix()
                self.assertIn(rel_posix, stager.CLAUDE_FILES)
                self.assertIn(rel_posix, stager.RUNTIME_FILES)

        vplan = _read_text("spec/verification-plan.md")
        for token in (
            "## Controlled self-evolution governance cross-reference",
            "[self-evolution-governance.md](self-evolution-governance.md)",
            SPEC_REL, FROZEN_REPLAY_SCHEMA, FROZEN_AUDIT_SCHEMA, "advisory-v1",
            FROZEN_EXECUTION_AUTHORITY, FROZEN_MODEL_COUPLING, FROZEN_MODEL_SELECTION_OWNER,
        ):
            self.assertIn(token, vplan, f"missing cross-ref token {token!r} in verification-plan.md")

    def test_zero_model_literals_slash_commands_and_pii_or_home_paths(self) -> None:
        this_rel = "tests/test_v0132_b12_evo_spec_contract.py"
        clean_targets = (SPEC_REL, "spec/verification-plan.md", this_rel)
        for rel_path in (*clean_targets, "spec/task-authoring.md"):
            self.assertEqual(_MODEL_RE.findall(_read_text(rel_path)), [], f"model literal in {rel_path}")
        for rel_path in clean_targets:
            text = _read_text(rel_path)
            slash_hits = [
                cmd for cmd in _FORBIDDEN_SLASH_CMDS
                if re.search(rf"(?<![A-Za-z0-9_-]){re.escape(cmd)}\b", text)
            ]
            self.assertEqual(slash_hits, [], f"slash commands in {rel_path}: {slash_hits}")
            for label, rx in _PII_PATTERNS:
                self.assertIsNone(rx.search(text), f"{label} hit in {rel_path}")

    def test_dual_mode_s1_s2_runtime_and_manifest_parity(self) -> None:
        doc = _read_text(SPEC_REL)
        if os.environ.get("SULDE_REQUIRE_V3_SEAM") == "1":
            self.assertTrue(EVO_MOD_PATH.is_file(), "SULDE_REQUIRE_V3_SEAM=1 requires evo_audit.py")
            self.assertTrue(GOLDEN_MANIFEST_PATH.is_file(), "SULDE_REQUIRE_V3_SEAM=1 requires MANIFEST.json")

        if EVO_MOD_PATH.is_file():
            evo_mod = importlib.import_module("sulde.advisory.evo_audit")
            mod_schema = getattr(evo_mod, "EVO_AUDIT_SCHEMA", getattr(evo_mod, "SCHEMA", None))
            self.assertEqual(mod_schema, FROZEN_AUDIT_SCHEMA)
            self.assertEqual(evo_mod.EXECUTION_AUTHORITY, FROZEN_EXECUTION_AUTHORITY)
            self.assertEqual(evo_mod.MODEL_COUPLING, FROZEN_MODEL_COUPLING)
            self.assertEqual(evo_mod.MODEL_SELECTION_OWNER, FROZEN_MODEL_SELECTION_OWNER)
            mod_ring1 = getattr(evo_mod, "RING1_DECISION", getattr(evo_mod, "RING1_FROZEN_BLOCKED", None))
            self.assertEqual(mod_ring1, FROZEN_RING1_CODE)
            mod_keys = getattr(evo_mod, "FROZEN_FORBIDDEN_MODEL_KEYS", getattr(evo_mod, "FORBIDDEN_MODEL_KEYS", ()))
            self.assertEqual(frozenset(mod_keys), FROZEN_FORBIDDEN_MODEL_KEYS)
            ring_out = evo_mod.classify_target_ring("CANON.md")
            ring_vals = set(ring_out.values()) if isinstance(ring_out, dict) else {str(ring_out)}
            self.assertTrue(any(FROZEN_RING1_CODE in str(v) for v in ring_vals), f"unexpected ring: {ring_out!r}")
        else:
            for anchor in (FROZEN_AUDIT_SCHEMA, FROZEN_EXECUTION_AUTHORITY, FROZEN_MODEL_COUPLING, FROZEN_RING1_CODE):
                self.assertIn(anchor, doc)

        if GOLDEN_MANIFEST_PATH.is_file():
            manifest = json.loads(GOLDEN_MANIFEST_PATH.read_text(encoding="utf-8"))
            self.assertEqual(manifest.get("schema"), FROZEN_MANIFEST_SCHEMA)
            self.assertEqual(manifest.get("canonical_line_ending"), "LF")
            thresholds = manifest.get("thresholds") or {}
            self.assertEqual(thresholds.get("max_fp_rate"), FROZEN_MAX_FP_RATE)
            self.assertEqual(thresholds.get("min_positive_recall"), FROZEN_MIN_POSITIVE_RECALL)
        else:
            for anchor in (FROZEN_MANIFEST_SCHEMA, str(FROZEN_MAX_FP_RATE), f"{FROZEN_MIN_POSITIVE_RECALL:.2f}"):
                self.assertIn(anchor, doc)


if __name__ == "__main__":
    unittest.main()
