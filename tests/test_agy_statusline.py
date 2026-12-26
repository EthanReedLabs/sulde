"""Tests for AGY host capabilities, operational readiness, status, and statusline."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from sulde.loader import load_module

ROOT = Path(__file__).resolve().parents[1]
CLAUDE_STATUSLINE = load_module(ROOT / "scripts" / "kb" / "claude_statusline.py", name="sulde_test_agy_statusline")
DELIVERY_SEAL = load_module(ROOT / "scripts" / "kb" / "delivery_seal.py", name="sulde_test_delivery_seal")
HOST_CAPABILITIES = load_module(ROOT / "scripts" / "kb" / "host_capabilities.py", name="sulde_test_host_capabilities")
HOST_SPECS = load_module(ROOT / "scripts" / "kb" / "host_capability_specs.py", name="sulde_test_host_specs")
OP_READINESS = load_module(ROOT / "scripts" / "kb" / "operational_readiness.py", name="sulde_test_op_readiness")
INTENT_GUARDIAN = load_module(ROOT / "scripts" / "kb" / "intent-guardian.py", name="sulde_test_intent_guardian")


class AgyStatusAndReadinessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-agy-status-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.sulde_home = self.root / "sulde"
        self.kb_home = self.sulde_home / "data" / "kb"
        self.workspace = self.root / "workspace"
        self.runtime_root = self.root / "runtime"
        for d in (self.home, self.kb_home, self.workspace, self.runtime_root):
            d.mkdir(parents=True, exist_ok=True)

    def test_host_capability_specs_and_agy_hook_roundtrip_without_call_id(self) -> None:
        self.assertIn("agy", HOST_CAPABILITIES.PROVIDERS)
        self.assertIn("agy", HOST_SPECS.CAPABILITIES)
        by_id = {spec.capability_id: spec for spec in HOST_SPECS.CAPABILITIES["agy"]}
        self.assertIn("PreInvocation", by_id["prompt_control"].hook_events)
        self.assertTrue(by_id["tool_result"].supervision_gate)
        self.assertTrue(by_id["post_tool_delivery"].supervision_gate)
        self.assertEqual(by_id["post_tool_delivery"].hook_events, ("PostInvocation",))

        env = {
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "SULDE_HOME": str(self.sulde_home),
            "SULDE_KB_HOME": str(self.kb_home),
            "SULDE_RUNTIME_ROOT": str(self.runtime_root),
            "SULDE_SOURCE_ROOT": str(ROOT),
        }
        with mock.patch.dict(os.environ, env, clear=False):
            for ev in ("SessionStart", "PreInvocation", "PostToolUse", "PostInvocation"):
                ok = HOST_CAPABILITIES.record_hook_delivery(
                    {"session_id": "agy-sess-1", "cwd": str(self.workspace)},
                    provider="agy",
                    hook_event=ev,
                    home=self.kb_home,
                )
                self.assertTrue(ok)
            proj = HOST_CAPABILITIES.readiness_projection(
                self.kb_home, provider="agy", session_id="agy-sess-1", workspace=self.workspace
            )
            self.assertEqual(proj["provider"], "agy")
            self.assertEqual(proj["status"], "interactive_ready")
            self.assertEqual(proj["supervision_status"], "live_verified")

    def test_agy_only_delivery_seal_observer_and_readiness(self) -> None:
        plugin_dir = self.home / ".gemini" / "config" / "plugins" / "sulde"
        runtime_dir = plugin_dir / "runtime"
        seal_dir = plugin_dir / ".antigravity-plugin"
        runtime_dir.mkdir(parents=True)
        seal_dir.mkdir(parents=True)
        tree_sha = "a" * 64
        gen = f"0.5.0:{tree_sha}"
        (seal_dir / "generation.json").write_text(
            json.dumps({
                "schema": DELIVERY_SEAL.DELIVERY_GENERATION_SCHEMA,
                "schema_version": 1,
                "provider": "agy",
                "plugin_version": "0.5.0",
                "runtime_tree_sha256": tree_sha,
                "generation": gen,
            }),
            encoding="utf-8",
        )
        loaded = DELIVERY_SEAL.delivery_generation_payload(runtime_dir)
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(loaded["provider"], "agy")
        self.assertEqual(loaded["generation"], gen)

        env = {
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "SULDE_HOME": str(self.sulde_home),
            "SULDE_KB_HOME": str(self.kb_home),
            "SULDE_RUNTIME_ROOT": str(runtime_dir),
        }
        with mock.patch.dict(os.environ, env, clear=False):
            readiness = OP_READINESS.project(
                self.kb_home, provider="agy", session_id="agy-sess-1", workspace=self.workspace
            )
            self.assertEqual(readiness["provider"], "agy")
            self.assertIn("status", readiness)

            obs = CLAUDE_STATUSLINE.observe_claude_statusline(self.kb_home, run_probe=False)
            self.assertIsInstance(obs, dict)

    def test_intent_guardian_doctor_and_handoff_support_agy(self) -> None:
        env = {
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "SULDE_HOME": str(self.sulde_home),
            "SULDE_KB_HOME": str(self.kb_home),
            "SULDE_RUNTIME_ROOT": str(self.runtime_root),
        }
        with mock.patch.dict(os.environ, env, clear=False):
            buf = io.StringIO()
            with mock.patch("sys.stdout", buf):
                rc = INTENT_GUARDIAN.main([
                    "doctor", "--provider", "agy", "--workspace", str(self.workspace), "--home", str(self.kb_home),
                ])
            self.assertEqual(rc, 0)
            report = json.loads(buf.getvalue())
            self.assertEqual(report["schema"], "sulde-advisory-doctor-v1")
            self.assertEqual(report["provider"], "agy")

            buf2 = io.StringIO()
            with mock.patch("sys.stdout", buf2):
                rc2 = INTENT_GUARDIAN.main([
                    "handoff", "--source-host", "agy", "--target-host", "claude",
                    "--workspace", str(self.workspace), "--home", str(self.kb_home), "--format", "json",
                ])
            self.assertEqual(rc2, 0)
            handoff = json.loads(buf2.getvalue())
            self.assertTrue(handoff["read_only"])
            self.assertFalse(handoff["authority_transferred"])
            self.assertEqual(handoff["source_host"], "agy")
            self.assertEqual(handoff["target_host"], "claude")

    def test_mcp_initialize_live_host_provenance_and_untrusted_isolation(self) -> None:
        server = ROOT / "tools" / "kb-mcp" / "server.py"
        init_req = json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "agy", "version": "1"}},
        }) + "\n"

        def run_init(target_kb: Path, *, provider: str, obs_source: str | None) -> None:
            env = {
                **os.environ,
                "HOME": str(self.home),
                "USERPROFILE": str(self.home),
                "SULDE_HOME": str(self.sulde_home),
                "SULDE_KB_HOME": str(target_kb),
                "SULDE_HOST_PROVIDER": provider,
                "SULDE_MCP_OBSERVE_INITIALIZE": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
            }
            if obs_source is None:
                env.pop("SULDE_HOOK_OBSERVATION_SOURCE", None)
            else:
                env["SULDE_HOOK_OBSERVATION_SOURCE"] = obs_source
            proc = subprocess.run(
                [sys.executable, "-B", str(server)],
                input=init_req,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            resp = json.loads(proc.stdout.splitlines()[0])
            self.assertEqual(resp["result"]["serverInfo"]["name"], "sulde-kb")

        # 1) Live host MCP initialize (unset SULDE_HOOK_OBSERVATION_SOURCE) -> HMAC-signed live_verified.
        kb_live = self.root / "kb-mcp-live"
        kb_live.mkdir()
        run_init(kb_live, provider="agy", obs_source=None)
        proj_live = HOST_CAPABILITIES.readiness_projection(kb_live, provider="agy")
        self.assertEqual(proj_live["capabilities"]["mcp_initialize"]["status"], "live_verified")
        self.assertEqual(proj_live["capabilities"]["mcp_initialize"]["live_observations"], 1)
        obs_path = HOST_CAPABILITIES.observation_path(kb_live)
        row = json.loads(obs_path.read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(row["source"], "live_host_hook")
        self.assertEqual(row["hook_event"], "MCPInitialize")
        self.assertIsInstance(row.get("provenance"), dict)
        self.assertEqual(len(row["provenance"]["signature"]), 64)

        # 2) Tampering stored provenance signature MUST invalidate live_verified (security preserved).
        sig = row["provenance"]["signature"]
        row["provenance"]["signature"] = ("0" if sig[0] != "0" else "1") + sig[1:]
        obs_path.write_text(json.dumps(row) + "\n", encoding="utf-8")
        proj_tampered = HOST_CAPABILITIES.readiness_projection(kb_live, provider="agy")
        self.assertEqual(proj_tampered["capabilities"]["mcp_initialize"]["status"], "unobserved")
        self.assertGreaterEqual(proj_tampered["invalid_rows"], 1)

        # 3) Explicit synthetic_smoke stays synthetic_only (never elevated to live_verified).
        kb_smoke = self.root / "kb-mcp-smoke"
        kb_smoke.mkdir()
        run_init(kb_smoke, provider="agy", obs_source="synthetic_smoke")
        proj_smoke = HOST_CAPABILITIES.readiness_projection(kb_smoke, provider="agy")
        self.assertEqual(proj_smoke["capabilities"]["mcp_initialize"]["status"], "synthetic_only")

        # 4) Unknown/canary labels (e.g. promotion_canary) stay unclassified / unobserved.
        kb_canary = self.root / "kb-mcp-canary"
        kb_canary.mkdir()
        run_init(kb_canary, provider="codex", obs_source="promotion_canary")
        proj_canary = HOST_CAPABILITIES.readiness_projection(kb_canary, provider="codex")
        self.assertEqual(proj_canary["capabilities"]["mcp_initialize"]["status"], "unobserved")
        canary_row = json.loads(HOST_CAPABILITIES.observation_path(kb_canary).read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual(canary_row["source"], "unclassified")

        # 5) Direct unsigned record_observation(..., source="live_host_hook") MUST still fail closed.
        kb_direct = self.root / "kb-mcp-direct"
        kb_direct.mkdir()
        with self.assertRaises(HOST_CAPABILITIES.HostProvenanceError):
            HOST_CAPABILITIES.record_observation(
                provider="agy",
                hook_event="MCPInitialize",
                source="live_host_hook",
                home=kb_direct,
                provenance=None,
            )

    def test_agy_cross_host_expected_source_root_respects_codex_seal(self) -> None:
        agy_plugin = self.home / ".gemini" / "config" / "plugins" / "sulde"
        agy_runtime = agy_plugin / "runtime"
        (agy_plugin / ".antigravity-plugin").mkdir(parents=True)
        agy_runtime.mkdir(parents=True)
        (agy_plugin / ".antigravity-plugin" / "generation.json").write_text(
            json.dumps({
                "schema": DELIVERY_SEAL.DELIVERY_GENERATION_SCHEMA,
                "schema_version": 1,
                "provider": "agy",
                "plugin_version": "0.10.1",
                "runtime_tree_sha256": "a" * 64,
                "generation": "0.10.1:" + "a" * 64,
            }),
            encoding="utf-8",
        )
        self.assertEqual(
            CLAUDE_STATUSLINE.expected_source_root_for_status(self.kb_home, agy_runtime),
            agy_runtime,
        )

        codex_plugin = self.root / "codex-cache" / "sulde"
        codex_runtime = codex_plugin / "runtime"
        (codex_plugin / ".codex-plugin").mkdir(parents=True)
        codex_runtime.mkdir(parents=True)
        (codex_plugin / ".codex-plugin" / "generation.json").write_text(
            json.dumps({
                "schema": DELIVERY_SEAL.DELIVERY_GENERATION_SCHEMA,
                "schema_version": 1,
                "provider": "codex",
                "plugin_version": "0.10.1",
                "runtime_tree_sha256": "b" * 64,
                "generation": "0.10.1:" + "b" * 64,
            }),
            encoding="utf-8",
        )
        dep = self.kb_home / "deployment-generation.json"
        dep.write_text(
            json.dumps({
                "schema": "sulde-installed-deployment-generation-v1",
                "schema_version": 1,
                "provider": "codex",
                "status": "generation_verified",
                "runtime_root": str(codex_runtime),
                "runtime_tree_sha256": "b" * 64,
                "generation": "0.10.1:" + "b" * 64,
            }),
            encoding="utf-8",
        )
        if os.name != "nt":
            dep.chmod(0o600)
        self.assertEqual(
            CLAUDE_STATUSLINE.expected_source_root_for_status(self.kb_home, agy_runtime),
            codex_runtime.resolve(),
        )


if __name__ == "__main__":
    unittest.main()
