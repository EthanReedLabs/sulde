"""Core unit, YAML edge-case, latency, and runtime-gate tests for Sulde B-15."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]

from sulde.advisory import dispatch_toggle as dt
from sulde.advisory import worker_brief
from sulde.loader import load_module


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    base = {
        k: v
        for k, v in os.environ.items()
        if k
        not in {
            "SULDE_TASK_DISPATCH",
            "SULDE_HOST_PROVIDER",
            "SULDE_HOME",
            "SULDE_KB_HOME",
            "ANTIGRAVITY_AGENT",
            "ANTIGRAVITY_CONVERSATION_ID",
            "ANTIGRAVITY_TRAJECTORY_ID",
            "ANTIGRAVITY_LS_ADDRESS",
            "AGY",
            "CODEX_THREAD_ID",
            "CODEX_CI",
            "CLAUDECODE",
            "CLAUDE_CODE_ENTRYPOINT",
            "CLAUDE_SESSION_ID",
            "CLAUDE_PROJECT_DIR",
            "CLAUDE_CONVERSATION_ID",
            "CLAUDE_CODE_SESSION_ID",
        }
    }
    base["PYTHONDONTWRITEBYTECODE"] = "1"
    base["PYTHONPATH"] = str(ROOT)
    base["SULDE_TEST_MODE"] = "1"
    if extra:
        base.update(extra)
    return base


class DispatchToggleCoreTests(unittest.TestCase):
    def test_default_and_host_marker_precedence(self) -> None:
        res = dt.resolve_task_dispatch(env={}, cwd=ROOT / "tests")
        self.assertEqual(
            res,
            {
                "enabled": True,
                "source": "default",
                "layer": "default",
                "host": "unknown",
                "reason": "default_enabled",
            },
        )
        self.assertEqual(dt.infer_host(env={"ANTIGRAVITY_CONVERSATION_ID": "c1", "CODEX_THREAD_ID": "t1", "CLAUDECODE": "1"}), "agy")
        self.assertEqual(dt.infer_host(env={"CODEX_THREAD_ID": "t1", "CLAUDECODE": "1"}), "codex")
        self.assertEqual(dt.infer_host(env={"CLAUDECODE": "1"}), "claude")
        self.assertEqual(dt.infer_host(env={"SULDE_HOST_PROVIDER": "codex", "ANTIGRAVITY_AGENT": "1"}), "codex")
        self.assertEqual(dt.infer_host(host="claude", env={"SULDE_HOST_PROVIDER": "codex"}), "claude")

    def test_three_layer_precedence_and_invalid_fallbacks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            shome = base / ".sulde"
            proj = base / "proj"
            proj.mkdir()
            dt.set_host_task_dispatch("agy", False, sulde_home=shome)
            dt.set_host_task_dispatch("codex", True, sulde_home=shome)

            d_agy = dt.resolve_task_dispatch(cwd=proj, sulde_home=shome, env={"ANTIGRAVITY_CONVERSATION_ID": "a1"})
            self.assertFalse(d_agy["enabled"])
            self.assertEqual((d_agy["layer"], d_agy["host"], d_agy["reason"]), ("host", "agy", "host_disabled"))

            d_codex = dt.resolve_task_dispatch(cwd=proj, sulde_home=shome, env={"CODEX_THREAD_ID": "t1"})
            self.assertTrue(d_codex["enabled"])
            self.assertEqual((d_codex["layer"], d_codex["host"], d_codex["reason"]), ("host", "codex", "host_enabled"))

            (proj / ".sulde-config.yaml").write_text("enabled: true\nfeatures:\n  task_dispatch: true\n", encoding="utf-8")
            d_proj = dt.resolve_task_dispatch(cwd=proj, sulde_home=shome, env={"ANTIGRAVITY_CONVERSATION_ID": "a1"})
            self.assertTrue(d_proj["enabled"])
            self.assertEqual((d_proj["layer"], d_proj["reason"]), ("project", "project_enabled"))

            d_env = dt.resolve_task_dispatch(cwd=proj, sulde_home=shome, env={"ANTIGRAVITY_CONVERSATION_ID": "a1", "SULDE_TASK_DISPATCH": "off"})
            self.assertFalse(d_env["enabled"])
            self.assertEqual((d_env["layer"], d_env["reason"]), ("env", "env_disabled"))

            d_bad_env = dt.resolve_task_dispatch(cwd=proj, sulde_home=shome, env={"ANTIGRAVITY_CONVERSATION_ID": "a1", "SULDE_TASK_DISPATCH": "maybe"})
            self.assertTrue(d_bad_env["enabled"])
            self.assertEqual(d_bad_env["reason"], "invalid_env_fallback:project_enabled")

            (proj / ".sulde-config.yaml").write_text('features:\n  task_dispatch: "false"\n', encoding="utf-8")
            d_bad_proj = dt.resolve_task_dispatch(cwd=proj, sulde_home=shome, env={"ANTIGRAVITY_CONVERSATION_ID": "a1"})
            self.assertFalse(d_bad_proj["enabled"])
            self.assertEqual(d_bad_proj["reason"], "invalid_project_fallback:host_disabled")

            hf_path = dt.host_features_path(sulde_home=shome)
            hf_path.write_text("{corrupt", encoding="utf-8")
            d_corrupt = dt.resolve_task_dispatch(cwd=base, sulde_home=shome, env={"ANTIGRAVITY_CONVERSATION_ID": "a1"})
            self.assertTrue(d_corrupt["enabled"])
            self.assertEqual(d_corrupt["reason"], "corrupt_host_features_fallback")

            dt.set_host_task_dispatch("agy", False, sulde_home=shome)
            self.assertTrue(hf_path.with_name("host-features.json.corrupt.bak").is_file())

    def test_strict_yaml_parser_edge_cases_and_symlink_rejection(self) -> None:
        self.assertEqual(dt.parse_project_task_dispatch_yaml("task_dispatch: false\n"), ("absent", None))
        self.assertEqual(dt.parse_project_task_dispatch_yaml("other:\n  task_dispatch: false\n"), ("absent", None))
        self.assertEqual(dt.parse_project_task_dispatch_yaml("features:\n  nested:\n    task_dispatch: false\n"), ("absent", None))
        self.assertEqual(dt.parse_project_task_dispatch_yaml("features: {nested: {task_dispatch: true}, task_dispatch: false}\n"), ("valid", False))
        self.assertEqual(dt.parse_project_task_dispatch_yaml("\ufefffeatures:\r\n  task_dispatch: FALSE # inline comment\r\n"), ("valid", False))
        self.assertEqual(dt.parse_project_task_dispatch_yaml('features:\n  "task_dispatch": false\n'), ("valid", False))
        self.assertEqual(dt.parse_project_task_dispatch_yaml("features:\n  'task_dispatch': true\n"), ("valid", True))
        self.assertEqual(dt.parse_project_task_dispatch_yaml("features:\n  url: http://example.com#frag\n  task_dispatch: false # trailing\n"), ("valid", False))
        self.assertEqual(dt.parse_project_task_dispatch_yaml('features:\n  task_dispatch: "false"\n'), ("invalid", None))
        self.assertEqual(dt.parse_project_task_dispatch_yaml("features:\n  task_dispatch: 0\n"), ("invalid", None))

        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "proj"
            proj.mkdir()
            (proj / ".sulde-config.yaml").write_text("features:\n  task_dispatch: false\n", encoding="utf-8")
            with mock.patch.object(dt, "_has_symlink_ancestor", return_value=True):
                res = dt.resolve_task_dispatch(cwd=proj, env={})
            self.assertTrue(res["enabled"])
            self.assertEqual(res["layer"], "default")

    def test_resolve_latency_under_1ms(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            shome = base / ".sulde"
            proj = base / "proj"
            proj.mkdir()
            (proj / ".sulde-config.yaml").write_text("enabled: true\nfeatures:\n  task_dispatch: false\n", encoding="utf-8")
            dt.set_host_task_dispatch("agy", False, sulde_home=shome)
            dt.resolve_task_dispatch(cwd=proj, sulde_home=shome, env={"ANTIGRAVITY_CONVERSATION_ID": "a1"})
            start = time.perf_counter()
            iterations = 200
            for _ in range(iterations):
                dt.resolve_task_dispatch(cwd=proj, sulde_home=shome, env={"ANTIGRAVITY_CONVERSATION_ID": "a1"})
            avg_ms = ((time.perf_counter() - start) * 1000.0) / iterations
            self.assertLessEqual(avg_ms, 1.0, f"resolve_task_dispatch avg={avg_ms:.3f}ms > 1.0ms")

    def test_29_skills_exact_partition_and_digest_parity(self) -> None:
        leaves: list[str] = []
        for dirpath, _dirnames, filenames in os.walk(ROOT / "skills", followlinks=False):
            if "SKILL.md" in filenames:
                leaves.append(Path(dirpath).name)
        self.assertEqual(len(leaves), 29)
        self.assertEqual(len(set(leaves)), 29)
        dispatch_set = {name for name in leaves if dt.is_dispatch_skill(name)}
        retained_set = {name for name in leaves if not dt.is_dispatch_skill(name)}
        self.assertEqual(dispatch_set, set(dt.TASK_DISPATCH_SKILLS))
        self.assertEqual(len(dispatch_set), 8)
        self.assertEqual(len(retained_set), 21)
        for must_keep in ("kb-search", "memory-distill", "sediment", "intent-guardian", "agent-security", "configure-sulde", "code-review"):
            self.assertIn(must_keep, retained_set)

        codex_installer = load_module(ROOT / "scripts/release/install_codex_plugin.py", name="test_b15_codex_inst")
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp) / "plugin"
            (tree / "skills" / "intent-guardian").mkdir(parents=True)
            (tree / "skills" / "intent-guardian" / "SKILL.md").write_text("# ig\n", encoding="utf-8")
            (tree / "disabled-skills" / "dispatch-task").mkdir(parents=True)
            (tree / "disabled-skills" / "dispatch-task" / "SKILL.md.disabled").write_text("# dt\n", encoding="utf-8")
            self.assertEqual(dt.plugin_tree_digest(tree), codex_installer.tree_digest(tree))
            (tree / "bad.pyc").write_bytes(b"\x00\x01")
            with self.assertRaises(ValueError):
                dt.plugin_tree_digest(tree)
            (tree / "bad.pyc").unlink()

            outside = Path(tmp) / "outside"
            outside.mkdir()
            (outside / "secret.txt").write_text("secret", encoding="utf-8")
            real_sulde = Path(tmp) / "real_sulde"
            dt.set_host_task_dispatch("codex", False, sulde_home=real_sulde)
            link_sulde = Path(tmp) / "link_sulde"
            link_in_tree = tree / "linked_dir"
            if os.name == "nt":
                subprocess.run(["cmd", "/c", "mklink", "/J", str(link_sulde), str(real_sulde)], capture_output=True, check=True)
                subprocess.run(["cmd", "/c", "mklink", "/J", str(link_in_tree), str(outside)], capture_output=True, check=True)
            else:
                link_sulde.symlink_to(real_sulde, target_is_directory=True)
                link_in_tree.symlink_to(outside, target_is_directory=True)
            _data, link_status = dt.read_host_features(sulde_home=link_sulde)
            self.assertEqual(link_status, "corrupt")
            with self.assertRaises(OSError):
                dt.set_host_task_dispatch("agy", False, sulde_home=link_sulde)
            with self.assertRaises(ValueError):
                dt.plugin_tree_digest(tree)
            sync_root = Path(tmp) / "sync_plugin"
            (sync_root / "skills" / "dispatch-task").mkdir(parents=True)
            (sync_root / "skills" / "dispatch-task" / "SKILL.md").write_text("# dt\n", encoding="utf-8")
            link_disabled = sync_root / "disabled-skills"
            if os.name == "nt":
                subprocess.run(["cmd", "/c", "mklink", "/J", str(link_disabled), str(outside)], capture_output=True, check=True)
            else:
                link_disabled.symlink_to(outside, target_is_directory=True)
            with self.assertRaises(OSError):
                dt.sync_plugin_dispatch_skills(sync_root, enabled=False)

    def test_skill_trigger_suppresses_dispatch_preserves_kb_security_triage(self) -> None:
        sulde_common = load_module(ROOT / "hooks/lib/sulde_common.py", name="sulde_common")
        load_module(ROOT / "hooks/lib/session_identity.py", name="session_identity")
        skill_trigger = load_module(ROOT / "hooks/lib/skill_trigger.py", name="skill_trigger")
        SuldeConfig = sulde_common.SuldeConfig

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            shome = base / ".sulde"
            proj = base / "proj"
            proj.mkdir()
            dt.set_host_task_dispatch("codex", False, sulde_home=shome)
            cfg = SuldeConfig(
                project_root=proj,
                config_path=proj / ".sulde-config.yaml",
                role="both",
                frontends=[],
                enforcement_level="balanced",
                grace_period_days=7,
                lang="zh",
                enabled=True,
                raw={"enabled": True, "role": "both"},
            )
            combined_prompt = "帮我写 task md 派单给 Dev 发送，并监督 intent-guardian 意图，同时沉淀这次教训"

            buf_off = io.StringIO()
            with mock.patch.dict(os.environ, _clean_env({"SULDE_HOME": str(shome)}), clear=True):
                with contextlib.redirect_stdout(buf_off):
                    skill_trigger.run(cfg, {"client": "codex", "prompt": combined_prompt})
            out_off = buf_off.getvalue()
            self.assertNotIn("[sulde:writing-task-md]", out_off)
            self.assertNotIn("[sulde:dispatch-task]", out_off)
            self.assertIn("[sulde:intent-guardian]", out_off)
            self.assertIn("[sulde:sediment]", out_off)

            buf_on = io.StringIO()
            with mock.patch.dict(os.environ, _clean_env({"SULDE_HOME": str(shome)}), clear=True):
                with contextlib.redirect_stdout(buf_on):
                    skill_trigger.run(cfg, {"client": "claude", "prompt": combined_prompt})
            out_on = buf_on.getvalue()
            self.assertIn("[sulde:writing-task-md]", out_on)
            self.assertIn("[sulde:intent-guardian]", out_on)

            dt.set_host_task_dispatch("agy", False, sulde_home=shome)
            buf_agy = io.StringIO()
            with mock.patch.dict(os.environ, _clean_env({"SULDE_HOME": str(shome), "ANTIGRAVITY_AGENT": "1"}), clear=True):
                with contextlib.redirect_stdout(buf_agy):
                    skill_trigger.run(cfg, {"prompt": combined_prompt})
            out_agy = buf_agy.getvalue()
            self.assertNotIn("[sulde:writing-task-md]", out_agy)
            self.assertIn("[sulde:intent-guardian]", out_agy)

    def test_runtime_gates_model_dispatch_worker_brief_agent_runtime_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            shome = base / ".sulde"
            proj = base / "proj"
            proj.mkdir()
            dt.set_host_task_dispatch("codex", False, sulde_home=shome)

            env_off = _clean_env({"SULDE_HOME": str(shome), "CODEX_THREAD_ID": "th-1"})
            proc_json = subprocess.run(
                [sys.executable, "-B", str(ROOT / "scripts/kb/model-dispatch.py"), "--provider", "codex", "--tier", "balanced", "--task", "t.md", "--format", "json"],
                cwd=proj, env=env_off, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(proc_json.returncode, 2)
            payload = json.loads(proc_json.stdout)
            self.assertEqual(payload["status"], "disabled")
            self.assertEqual(payload["error"], "task_dispatch_disabled")
            self.assertFalse(payload["task_dispatch"]["enabled"])
            self.assertIn("configure-global.py --target codex --task-dispatch on", payload["re_enable"])

            proc_txt = subprocess.run(
                [sys.executable, "-B", str(ROOT / "scripts/kb/model-dispatch.py"), "--provider", "codex", "--tier", "balanced", "--task", "t.md", "--format", "text"],
                cwd=proj, env=env_off, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(proc_txt.returncode, 2)
            self.assertIn("task_dispatch_disabled", proc_txt.stderr)

            proc_override = subprocess.run(
                [sys.executable, "-B", str(ROOT / "scripts/kb/model-dispatch.py"), "--provider", "codex", "--tier", "balanced", "--task", "t.md", "--format", "json"],
                cwd=proj, env={**env_off, "SULDE_TASK_DISPATCH": "1"}, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(proc_override.returncode, 0)
            self.assertEqual(json.loads(proc_override.stdout)["instructions"], ["执行任务文件:t.md"])

            with mock.patch.dict(os.environ, env_off, clear=True):
                wb = worker_brief.build_worker_brief(proj, {"paths": ["a.py"]})
            self.assertEqual(wb["status"], "disabled")
            self.assertEqual(wb["reason"], "task_dispatch_disabled")
            self.assertEqual(wb["snippet"], "")
            self.assertEqual(wb["snippet_chars"], 0)
            self.assertTrue(wb["re_enable"])

            proc_prov = subprocess.run(
                [sys.executable, "-B", str(ROOT / "scripts/kb/agent-runtime.py"), "provision", "--base-ref", "dev", "--base-commit", "0" * 40, "--branch", "task/demo", str(proj), str(proj / ".worktrees/demo")],
                cwd=proj, env=env_off, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(proc_prov.returncode, 2)
            self.assertIn("task_dispatch_disabled", proc_prov.stderr)
            self.assertFalse((proj / ".worktrees/demo").exists())

            brief_file = proj / "brief.md"
            brief_file.write_text("# demo\n", encoding="utf-8")
            proc_run = subprocess.run(
                [sys.executable, "-B", str(ROOT / "scripts/kb/agent-runtime.py"), "run", "--provider", "codex", str(proj), "demo", str(brief_file)],
                cwd=proj, env=env_off, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertEqual(proc_run.returncode, 2)
            self.assertIn("task_dispatch_disabled", proc_run.stderr)

            kb_dir = shome / "data" / "kb"
            kb_dir.mkdir(parents=True)
            proc_status = subprocess.run(
                [sys.executable, "-B", str(ROOT / "scripts/kb/sulde-status.py"), "--json", "--read-only", "--home", str(kb_dir)],
                cwd=proj, env=env_off, capture_output=True, text=True, encoding="utf-8", check=False,
            )
            self.assertLess(len(proc_status.stdout.encode("utf-8")), 32768)
            st = json.loads(proc_status.stdout)
            self.assertIn("task_dispatch", st)
            self.assertEqual(st["task_dispatch"]["hosts"], {"agy": True, "claude": True, "codex": False})
            self.assertFalse(st["task_dispatch"]["effective"]["enabled"])
            self.assertEqual(list(kb_dir.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
