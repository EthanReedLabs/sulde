"""Unit and integration tests for AGY hook adapter, context packer, and rule dedup."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from sulde.advisory import context_packer, interception
from sulde.loader import load_module

ROOT = Path(__file__).resolve().parents[1]
AGY_ADAPTER = load_module(ROOT / "hooks" / "lib" / "agy_adapter.py", name="sulde_test_agy_adapter")
CLAUDE_MD_INJECT = load_module(ROOT / "hooks" / "lib" / "claude_md_inject.py", name="sulde_test_claude_md_inject")
HOST_CAPABILITIES = load_module(ROOT / "scripts" / "kb" / "host_capabilities.py", name="sulde_test_agy_hooks_host_cap")

FORBIDDEN_VETO_KEYS = frozenset({
    "permissionDecision", "permissionDecisionReason", "updatedInput", "continue", "stopReason",
})


def _collect_keys(obj: object) -> set[str]:
    if isinstance(obj, dict):
        keys = set(obj.keys())
        for val in obj.values():
            keys |= _collect_keys(val)
        return keys
    if isinstance(obj, list):
        keys: set[str] = set()
        for item in obj:
            keys |= _collect_keys(item)
        return keys
    return set()


class AgyHooksTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-agy-hooks-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.kb_home = self.root / "sulde" / "data" / "kb"
        self.workspace = self.root / "workspace"
        for d in (self.home, self.kb_home, self.workspace):
            d.mkdir(parents=True, exist_ok=True)
        (self.workspace / ".sulde-config.yaml").write_text(
            "enabled: true\nenforcement_level: balanced\n", encoding="utf-8"
        )

    def test_agy_hooks_manifests_omit_wildcard_pre_tool_use_and_use_named_map(self) -> None:
        for fname in ("hooks.posix.json", "hooks.windows.json"):
            data = json.loads(
                (ROOT / "integrations/agy/plugins/sulde" / fname).read_text(encoding="utf-8")
            )
            self.assertIn("sulde", data)
            self.assertNotIn("hooks", data)
            sulde_hooks = data["sulde"]
            self.assertNotIn("PreToolUse", sulde_hooks)
            for ev in ("SessionStart", "PreInvocation", "PostToolUse", "PostInvocation", "Stop"):
                self.assertIn(ev, sulde_hooks)

    def test_session_start_pre_invocation_post_tool_use_queue_and_stop(self) -> None:
        env = {
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "SULDE_KB_HOME": str(self.kb_home),
            "SULDE_HOME": str(self.root / "sulde"),
            "SULDE_HOST_PROVIDER": "agy",
            "SULDE_NOTIFY": "off",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            # 1) SessionStart caches workspacePath and returns injectSteps or {}
            out_start = AGY_ADAPTER.handle_event(
                "SessionStart",
                {"conversationId": "conv-agy-1", "workspacePath": str(self.workspace)},
                home=self.kb_home,
            )
            self.assertIsInstance(out_start, dict)
            self.assertFalse(_collect_keys(out_start) & FORBIDDEN_VETO_KEYS)
            self.assertNotIn("decision", out_start)

            meta_path = self.kb_home / "runtime" / "agy-session-meta.json"
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            self.assertEqual(meta["conv-agy-1"]["cwd"], str(self.workspace))

            # 2) PreInvocation normalizes lastUserInput -> prompt and emits injectSteps
            out_pre = AGY_ADAPTER.handle_event(
                "PreInvocation",
                {"conversationId": "conv-agy-1", "lastUserInput": "check sqlite schema migration"},
                home=self.kb_home,
            )
            self.assertFalse(_collect_keys(out_pre) & FORBIDDEN_VETO_KEYS)
            if "injectSteps" in out_pre:
                step = out_pre["injectSteps"][0]
                self.assertIn("systemMessage", step)
                self.assertIsInstance(step["systemMessage"]["systemMessage"], str)

            # 3) PostToolUse returns {} and enqueues immutable queue items
            fake_delivery = {
                "notification": {"boundary_key": "b-1"},
                "items": [{"issue_id": "iss-1", "occurrence_id": "occ-1"}],
            }
            with mock.patch.object(
                AGY_ADAPTER,
                "guardian_evaluate",
                return_value={"context": "[Sulde] deferred warning", "delivery": fake_delivery},
            ), mock.patch.object(
                AGY_ADAPTER.task_issue_delivery,
                "serialize_delivery_token",
                return_value=fake_delivery,
            ), mock.patch.object(
                AGY_ADAPTER.task_issue_delivery,
                "deserialize_delivery_token",
                side_effect=lambda x: dict(x) if isinstance(x, dict) else None,
            ):
                out_post1 = AGY_ADAPTER.handle_event(
                    "PostToolUse",
                    {
                        "conversationId": "conv-agy-1",
                        "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest"}, "id": "c1"},
                        "error": "exit code 1",
                    },
                    home=self.kb_home,
                )
                out_post2 = AGY_ADAPTER.handle_event(
                    "PostToolUse",
                    {
                        "conversationId": "conv-agy-1",
                        "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest"}, "id": "c2"},
                        "error": "exit code 1",
                    },
                    home=self.kb_home,
                )
                self.assertEqual(out_post1, {})
                self.assertEqual(out_post2, {})

                # 4) PostInvocation drains queue and deduplicates delivery keys
                out_inv = AGY_ADAPTER.handle_event(
                    "PostInvocation",
                    {"conversationId": "conv-agy-1"},
                    home=self.kb_home,
                )
                resp = out_inv.get("_response", out_inv)
                self.assertIn("injectSteps", resp)
                injected_text = resp["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertIn("deferred warning", injected_text)
                self.assertEqual(len(out_inv.get("_tokens", [])), 1)

                # Second PostInvocation finds empty drained queue
                out_inv2 = AGY_ADAPTER.handle_event(
                    "PostInvocation",
                    {"conversationId": "conv-agy-1"},
                    home=self.kb_home,
                )
                self.assertNotIn("deferred warning", json.dumps(out_inv2))

            # 5) Stop ALWAYS returns {"decision": ""} (never blocking)
            out_stop = AGY_ADAPTER.handle_event(
                "Stop",
                {"conversationId": "conv-agy-1"},
                home=self.kb_home,
            )
            self.assertEqual(out_stop, {"decision": ""})

    def test_context_packer_is_non_silent_and_preserves_p0(self) -> None:
        packed = context_packer.pack_segments(
            [
                context_packer.ContextSegment(text="P0-CRITICAL-INVARIANT", priority=context_packer.P0),
                context_packer.ContextSegment(text="P1-" + "a" * 80, priority=context_packer.P1),
                context_packer.ContextSegment(text="P2-" + "b" * 120, priority=context_packer.P2),
                context_packer.ContextSegment(text="P3-" + "c" * 200, priority=context_packer.P3),
            ],
            max_chars=160,
        )
        self.assertIn("P0-CRITICAL-INVARIANT", packed)
        self.assertIn("[sulde-truncated:", packed)
        self.assertLessEqual(len(packed), 160)

        unwrapped = context_packer.unwrap_hook_json_lines(
            '{"hookSpecificOutput": {"additionalContext": "hello world"}}\nplain line'
        )
        self.assertIn("hello world", unwrapped)
        self.assertIn("plain line", unwrapped)
        self.assertEqual(
            context_packer.valid_payload_cwd({"cwd": str(self.workspace)}),
            str(self.workspace.resolve()),
        )
        self.assertIsNone(context_packer.valid_payload_cwd({"cwd": str(self.root / "missing-dir")}))

    def test_interception_protects_gemini_control_paths_cross_platform(self) -> None:
        self.assertTrue(interception.protected_path('/ho' 'me/u/.gemini/settings.json'))
        self.assertTrue(interception.protected_path('C' ':\\Users\\u\\.gemini\\antigravity-cli\\settings.json'))
        self.assertFalse(interception.protected_path('D' ':\\repo\\src\\app.py'))

    def test_claude_md_inject_deduplicates_when_native_agy_rules_loaded(self) -> None:
        from types import SimpleNamespace
        (self.workspace / "AGENTS.md").write_text("# Sulde AGY native rules\n", encoding="utf-8")
        cfg = SimpleNamespace(project_root=self.workspace)
        self.assertTrue(
            CLAUDE_MD_INJECT._native_rules_already_loaded(
                cfg, {"client": "agy", "cwd": str(self.workspace)}
            )
        )

    def test_agy_run_hook_binds_generation_from_seal_to_workspace_continuity(self) -> None:
        plugin_dir = self.root / "staged-agy-plugin"
        scripts_dir = plugin_dir / "scripts"
        seal_dir = plugin_dir / ".antigravity-plugin"
        scripts_dir.mkdir(parents=True)
        seal_dir.mkdir(parents=True)
        run_hook = scripts_dir / "run-hook.py"
        shutil.copy2(ROOT / "integrations" / "agy" / "plugins" / "sulde" / "scripts" / "run-hook.py", run_hook)
        tree_sha = "b" * 64
        expected_gen = f"0.10.0:{tree_sha}"
        (seal_dir / "generation.json").write_text(
            json.dumps({
                "schema": "sulde-delivery-generation-v1",
                "schema_version": 1,
                "provider": "agy",
                "platform": "windows" if os.name == "nt" else "posix",
                "plugin_version": "0.10.0",
                "runtime_tree_sha256": tree_sha,
                "generation": expected_gen,
            }),
            encoding="utf-8",
        )
        expected_loaded = hashlib.sha256((ROOT / "hooks" / "lib" / "agy_adapter.py").read_bytes()).hexdigest()
        env = {
            **os.environ,
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "SULDE_HOME": str(self.root / "sulde"),
            "SULDE_KB_HOME": str(self.kb_home),
            "SULDE_SOURCE_ROOT": str(ROOT),
            "SULDE_HOST_PROVIDER": "agy",
            "SULDE_NOTIFY": "off",
        }
        env.pop("SULDE_HOOK_OBSERVATION_SOURCE", None)
        env.pop("SULDE_LOADED_MODULE_GENERATION", None)
        env.pop("SULDE_ARTIFACT_GENERATION", None)

        events = [
            ("SessionStart", {"conversationId": "conv-gen-1", "workspacePath": str(self.workspace)}),
            ("PreInvocation", {"conversationId": "conv-gen-1", "workspacePath": str(self.workspace), "lastUserInput": "check continuity"}),
            ("PostToolUse", {"conversationId": "conv-gen-1", "workspacePath": str(self.workspace), "toolCall": {"name": "read_file", "args": {"Path": "a.py"}, "id": "c1"}}),
            ("PostInvocation", {"conversationId": "conv-gen-1", "workspacePath": str(self.workspace)}),
        ]
        for ev, payload in events:
            proc = subprocess.run(
                [sys.executable, "-B", str(run_hook), ev],
                input=json.dumps(payload),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)

        proj = HOST_CAPABILITIES.readiness_projection(
            self.kb_home, provider="agy", session_id="conv-gen-1", workspace=self.workspace
        )
        self.assertEqual(proj["status"], "interactive_ready")
        self.assertEqual(proj["supervision_status"], "live_verified")
        self.assertEqual(proj["workspace_continuity"]["status"], "current_workspace")

        rows = [
            json.loads(line)
            for line in HOST_CAPABILITIES.observation_path(self.kb_home).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertGreaterEqual(len(rows), 4)
        for row in rows:
            self.assertEqual(row.get("loaded_module_generation"), expected_loaded)
            self.assertEqual(row.get("artifact_generation"), expected_gen)
            self.assertEqual(row["provenance"].get("loaded_module_generation"), expected_loaded)
            self.assertEqual(row["provenance"].get("artifact_generation"), expected_gen)

    def test_agy_run_hook_generation_binding_fails_soft_when_seal_missing_or_corrupt(self) -> None:
        plugin_dir = self.root / "unsealed-agy-plugin"
        scripts_dir = plugin_dir / "scripts"
        scripts_dir.mkdir(parents=True)
        run_hook = scripts_dir / "run-hook.py"
        shutil.copy2(ROOT / "integrations" / "agy" / "plugins" / "sulde" / "scripts" / "run-hook.py", run_hook)
        kb_unsealed = self.root / "kb-unsealed"
        kb_unsealed.mkdir()
        env = {
            **os.environ,
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "SULDE_HOME": str(self.root / "sulde"),
            "SULDE_KB_HOME": str(kb_unsealed),
            "SULDE_SOURCE_ROOT": str(ROOT),
            "SULDE_HOST_PROVIDER": "agy",
            "SULDE_NOTIFY": "off",
            # Spoofed outer env MUST be cleared when generation.json is absent/corrupt.
            "SULDE_LOADED_MODULE_GENERATION": "f" * 64,
            "SULDE_ARTIFACT_GENERATION": "9.9.9:" + "f" * 64,
        }
        env.pop("SULDE_HOOK_OBSERVATION_SOURCE", None)
        for ev in ("SessionStart", "PreInvocation", "PostInvocation"):
            proc = subprocess.run(
                [sys.executable, "-B", str(run_hook), ev],
                input=json.dumps({"conversationId": "conv-unsealed", "workspacePath": str(self.workspace)}),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
        proj = HOST_CAPABILITIES.readiness_projection(
            kb_unsealed, provider="agy", session_id="conv-unsealed", workspace=self.workspace
        )
        self.assertEqual(proj["workspace_continuity"]["status"], "missing_generation_binding")

        # Half-binding in record_hook_delivery fails soft instead of raising HostProvenanceError.
        kb_half = self.root / "kb-half"
        kb_half.mkdir()
        half_env = {"SULDE_LOADED_MODULE_GENERATION": "e" * 64, "SULDE_ARTIFACT_GENERATION": ""}
        with mock.patch.dict(os.environ, half_env, clear=False):
            os.environ.pop("SULDE_HOOK_OBSERVATION_SOURCE", None)
            self.assertTrue(
                HOST_CAPABILITIES.record_hook_delivery(
                    {"session_id": "half-1", "cwd": str(self.workspace)},
                    provider="agy",
                    hook_event="PreInvocation",
                    home=kb_half,
                )
            )
        row = json.loads(HOST_CAPABILITIES.observation_path(kb_half).read_text(encoding="utf-8").splitlines()[0])
        self.assertNotIn("loaded_module_generation", row)
        self.assertNotIn("artifact_generation", row)


if __name__ == "__main__":
    unittest.main()
