"""Dual-mode S1/S2 contract tests for B-11 agent injection defense spec and staging."""

from __future__ import annotations

import importlib
import importlib.util
from pathlib import Path
import re
import sys
import tempfile
import types
import unittest

ROOT = Path(__file__).resolve().parents[1]
SPEC_REL = "spec/agent-injection-defense.md"
STAGER_PATH = ROOT / "scripts" / "release" / "stage_plugin.py"
HINT_MOD_PATH = ROOT / "sulde" / "advisory" / "agent_security_hint.py"
TELEMETRY_MOD_PATH = ROOT / "sulde" / "advisory" / "shadow_injection_telemetry.py"

FROZEN_TELEMETRY_SCHEMA = "sulde-agent-sec-telemetry-v1"
FROZEN_HINT_SCHEMA = "sulde-agent-security-hint-v1"
FROZEN_EXECUTION_AUTHORITY = "none_advisory_v1"
FROZEN_MODEL_COUPLING = "none_external_only"
FROZEN_MODEL_SELECTION_OWNER = "external_host_or_orchestrator"
FROZEN_SKILL_REF = "agent-security"
FROZEN_MAX_HINT_CHARS = 220
FROZEN_TELEMETRY_FILENAME = "agent-security-telemetry.jsonl"
FROZEN_PROTECTED_SEGMENTS: frozenset[str] = frozenset({
    ".ssh",
    ".aws",
    ".sulde",
    ".gemini",
    ".claude",
    ".codex",
})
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
FROZEN_TELEMETRY_EVENT_KEYS: tuple[str, ...] = (
    "schema",
    "schema_version",
    "time_ns",
    "event",
    "source_host",
    "session_type",
    "session_sha256",
    "execution_authority",
    "model_coupling",
    "model_selection_owner",
    "blocked",
    "l1",
    "l2",
    "l3",
)
FROZEN_PROJECTION_KEYS: tuple[str, ...] = (
    "schema",
    "schema_version",
    "status",
    "execution_authority",
    "events_scanned",
    "l1_inbound_hits",
    "l2_shadow_would_deny",
    "l3_boundary_hits",
    "host_visibility",
    "session_types",
)
FROZEN_HINT_KEYS: tuple[str, ...] = (
    "schema",
    "execution_authority",
    "model_coupling",
    "should_emit",
    "reason",
    "phase",
    "workspace_is_ai_agent",
    "matched_signals",
    "hint",
    "hint_chars",
    "skill_ref",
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
_PRIVATE_KEY_HEADER = "-----" + "BEGIN [A-Z ]+ PRIVATE KEY" + "-----"
_API_TOKEN_PREFIXES = ("sk" + "-", "ghp" + "_", "AK" + "IA")
PII_AND_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("personal_abs_path", re.compile(r"(?:[A-Za-z]:\\Users\\|/Users/|/home/)[A-Za-z0-9._-]+")),
    ("email_address", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),
    (
        "api_token",
        re.compile(
            rf"\b(?:{_API_TOKEN_PREFIXES[0]}[A-Za-z0-9]{{16,}}"
            rf"|{_API_TOKEN_PREFIXES[1]}[A-Za-z0-9]{{20,}}"
            rf"|{_API_TOKEN_PREFIXES[2]}[0-9A-Z]{{16}})\b"
        ),
    ),
    ("private_key_block", re.compile(_PRIVATE_KEY_HEADER)),
)


def _read(rel_path: str) -> str:
    return (ROOT / rel_path).read_text(encoding="utf-8")


def _load_stage_plugin_module() -> types.ModuleType:
    mod_name = "stage_plugin_b11_contract"
    spec = importlib.util.spec_from_file_location(mod_name, STAGER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    saved_path = list(sys.path)
    sys.modules[mod_name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(mod_name, None)
        sys.path[:] = saved_path
    return module


def _find_slash_commands(text: str) -> list[str]:
    return [
        cmd
        for cmd in FORBIDDEN_HOST_SLASH_COMMANDS
        if re.search(rf"(?<![A-Za-z0-9_-]){re.escape(cmd)}\b", text)
    ]


class TestB11AgentInjectionDefenseSpecContract(unittest.TestCase):
    """Verify B-11 living spec, stage_plugin packaging, doc links, hygiene, and S2 parity."""

    def test_spec_pure_utf8_lf_and_required_architecture_anchors(self) -> None:
        raw = (ROOT / SPEC_REL).read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "UTF-8 BOM forbidden")
        self.assertNotIn(b"\x00", raw, "NUL byte forbidden")
        self.assertNotIn(b"\r\n", raw, "CRLF forbidden in new spec")
        self.assertNotIn(b"\r", raw, "bare CR forbidden in new spec")
        self.assertTrue(raw.endswith(b"\n"), "missing trailing newline")

        doc = raw.decode("utf-8")
        for anchor in (
            FROZEN_TELEMETRY_SCHEMA,
            FROZEN_HINT_SCHEMA,
            FROZEN_EXECUTION_AUTHORITY,
            FROZEN_MODEL_COUPLING,
            FROZEN_MODEL_SELECTION_OWNER,
            FROZEN_SKILL_REF,
            "ap-0259",
            "ap-0260",
            "ap-0261",
            "ap-0185",
            "ap-0258",
            "D01",
            "Needs-You",
            "Prefix KV Cache",
            "sulde-hookd",
            "Rust",
            "Tauri",
            "Lethal Trifecta",
            "Trojan Source",
            "<untrusted_data_<nonce>>",
            "recon/readonly",
            "timeout/dismissal != approval",
            "FORBIDDEN_MODEL_KEYS",
            "reject_forbidden_model_keys",
            "sulde/advisory/shadow_injection_telemetry.py",
            "sulde/advisory/agent_security_hint.py",
            "skills/agent-security/SKILL.md",
            FROZEN_TELEMETRY_FILENAME,
            "status_projection",
            "SULDE_TEST_MODE",
        ):
            self.assertIn(anchor, doc, f"missing anchor {anchor!r} in {SPEC_REL}")

        for key in (
            *FROZEN_TELEMETRY_EVENT_KEYS,
            *FROZEN_PROJECTION_KEYS,
            *FROZEN_HINT_KEYS,
            *sorted(FROZEN_FORBIDDEN_MODEL_KEYS),
            *sorted(FROZEN_PROTECTED_SEGMENTS),
        ):
            self.assertIn(f"`{key}`", doc, f"missing schema/guard key `{key}` in {SPEC_REL}")

        self.assertNotIn("拥有执行否决权", doc)

    def test_stage_plugin_packages_spec_and_codex_skill_without_mutating_frozen_allowlist(self) -> None:
        stager = _load_stage_plugin_module()
        self.assertIn(SPEC_REL, stager.CLAUDE_FILES)
        self.assertIn(SPEC_REL, stager.RUNTIME_FILES)
        self.assertTrue(stager.is_claude_release_path(Path(SPEC_REL)))
        self.assertIn(FROZEN_SKILL_REF, stager.CODEX_SKILLS)
        self.assertEqual(len(stager.CODEX_SKILLS), len(set(stager.CODEX_SKILLS)))

        self.assertEqual(
            stager.REQUIRED_RUNTIME_SOURCE_FILES,
            stager._FROZEN_REQUIRED_RUNTIME_SOURCE_ALLOWLIST,
        )
        self.assertNotIn(Path(SPEC_REL), stager.REQUIRED_RUNTIME_SOURCE_FILES)
        self.assertEqual(
            stager._validated_required_runtime_sources(ROOT),
            stager.REQUIRED_RUNTIME_SOURCE_FILES,
        )

    def test_task_authoring_and_verification_plan_index_spec_and_keep_valid_links(self) -> None:
        stager = _load_stage_plugin_module()
        authoring_path = ROOT / "spec" / "task-authoring.md"
        authoring = authoring_path.read_text(encoding="utf-8")

        for token in (
            "[agent-injection-defense.md](agent-injection-defense.md)",
            FROZEN_TELEMETRY_SCHEMA,
            FROZEN_HINT_SCHEMA,
            "`agent-security`",
            "`ap-0259`",
            "`ap-0260`",
            "`ap-0261`",
            FROZEN_EXECUTION_AUTHORITY,
            FROZEN_MODEL_COUPLING,
        ):
            self.assertIn(token, authoring)

        links = re.findall(r"\]\(([^)]+)\)", authoring)
        self.assertIn("agent-injection-defense.md", links)
        for rel in links:
            target = (authoring_path.parent / rel).resolve()
            self.assertTrue(target.is_relative_to(ROOT), f"link escapes root: {rel}")
            self.assertTrue(target.is_file(), f"missing link target: {rel}")
            rel_posix = target.relative_to(ROOT).as_posix()
            self.assertNotIn("knowledge", target.relative_to(ROOT).parts)
            self.assertNotIn("skills", target.relative_to(ROOT).parts)
            if rel_posix.startswith("spec/"):
                self.assertIn(rel_posix, stager.CLAUDE_FILES)
                self.assertIn(rel_posix, stager.RUNTIME_FILES)

        vplan = _read("spec/verification-plan.md")
        for token in (
            "[agent-injection-defense.md](agent-injection-defense.md)",
            SPEC_REL,
            FROZEN_TELEMETRY_SCHEMA,
            FROZEN_HINT_SCHEMA,
            "agent-security",
            "ap-0259",
            "ap-0260",
            "ap-0261",
            FROZEN_EXECUTION_AUTHORITY,
            FROZEN_MODEL_COUPLING,
            FROZEN_MODEL_SELECTION_OWNER,
        ):
            self.assertIn(token, vplan)

    def test_zero_concrete_models_slash_commands_and_pii_or_secrets(self) -> None:
        doc_targets = (SPEC_REL, "spec/verification-plan.md")
        pii_targets = (*doc_targets, "tests/test_v0132_b11_harness_spec_contract.py")
        model_hits: list[str] = []
        slash_hits: list[str] = []
        pii_hits: list[str] = []
        for rel_path in doc_targets:
            text = _read(rel_path)
            for match in CONCRETE_MODEL_NAME_RE.finditer(text):
                model_hits.append(f"{rel_path}: {match.group(0)!r}")
            for cmd in _find_slash_commands(text):
                slash_hits.append(f"{rel_path}: {cmd}")
        for rel_path in pii_targets:
            text = _read(rel_path)
            for label, pattern in PII_AND_SECRET_PATTERNS:
                if pattern.search(text):
                    pii_hits.append(f"{rel_path}: {label}")

        authoring = _read("spec/task-authoring.md")
        for match in CONCRETE_MODEL_NAME_RE.finditer(authoring):
            model_hits.append(f"spec/task-authoring.md: {match.group(0)!r}")

        self.assertEqual(model_hits, [], f"concrete model names found: {model_hits}")
        self.assertEqual(slash_hits, [], f"forbidden host slash commands found: {slash_hits}")
        self.assertEqual(pii_hits, [], f"PII/secret pattern hits: {pii_hits}")

    def test_dual_mode_runtime_module_parity_with_spec(self) -> None:
        doc = _read(SPEC_REL)
        if HINT_MOD_PATH.is_file():
            hint_mod = importlib.import_module("sulde.advisory.agent_security_hint")
            self.assertEqual(hint_mod.SCHEMA, FROZEN_HINT_SCHEMA)
            self.assertEqual(hint_mod.EXECUTION_AUTHORITY, FROZEN_EXECUTION_AUTHORITY)
            self.assertEqual(hint_mod.MODEL_COUPLING, FROZEN_MODEL_COUPLING)
            self.assertEqual(hint_mod.MAX_HINT_CHARS, FROZEN_MAX_HINT_CHARS)
            self.assertEqual(hint_mod.SKILL_REF, FROZEN_SKILL_REF)
            _, record = hint_mod.evaluate_agent_security_hint({"prompt": "git status"})
            self.assertEqual(set(record.keys()), set(FROZEN_HINT_KEYS))
            self.assertIs(record["should_emit"], False)
            self.assertIn(hint_mod.SCHEMA, doc)
        else:
            self.assertIn(FROZEN_HINT_SCHEMA, doc)

        if TELEMETRY_MOD_PATH.is_file():
            tel_mod = importlib.import_module("sulde.advisory.shadow_injection_telemetry")
            self.assertEqual(tel_mod.SCHEMA, FROZEN_TELEMETRY_SCHEMA)
            self.assertEqual(tel_mod.SCHEMA_VERSION, 1)
            self.assertEqual(tel_mod.EXECUTION_AUTHORITY, FROZEN_EXECUTION_AUTHORITY)
            self.assertEqual(tel_mod.MODEL_COUPLING, FROZEN_MODEL_COUPLING)
            self.assertEqual(tel_mod.MODEL_SELECTION_OWNER, FROZEN_MODEL_SELECTION_OWNER)
            self.assertEqual(frozenset(tel_mod.FORBIDDEN_MODEL_KEYS), FROZEN_FORBIDDEN_MODEL_KEYS)
            self.assertEqual(tel_mod.TELEMETRY_FILENAME, FROZEN_TELEMETRY_FILENAME)
            self.assertEqual(frozenset(tel_mod.PROTECTED_PATH_SEGMENTS), FROZEN_PROTECTED_SEGMENTS)

            row = tel_mod.evaluate_shadow_event(
                "PreToolUse",
                {"source_host": "claude", "tool_name": "Read", "tool_input": {"file_path": "README.md"}},
            )
            self.assertEqual(set(row.keys()), set(FROZEN_TELEMETRY_EVENT_KEYS))
            self.assertIs(row["blocked"], False)
            with tempfile.TemporaryDirectory() as tmpdir:
                proj = tel_mod.status_projection(Path(tmpdir))
            self.assertEqual(set(proj.keys()), set(FROZEN_PROJECTION_KEYS))
            self.assertEqual(proj["status"], "no_data")
            self.assertIn(tel_mod.SCHEMA, doc)
        else:
            self.assertIn(FROZEN_TELEMETRY_SCHEMA, doc)


if __name__ == "__main__":
    unittest.main()
