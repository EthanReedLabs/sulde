"""Tri-host sandbox verification matrix for Sulde B-15 differential toggle."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]

from sulde.advisory import dispatch_toggle as dt
from sulde.loader import load_module

CONFIGURATOR = ROOT / "scripts/kb/configure-global.py"
STAGER = ROOT / "scripts/release/stage_plugin.py"
VALIDATE_CODEX = ROOT / "scripts/release/validate_codex_plugin.py"
STAGE_MOD = load_module(STAGER, name="test_b15_stage_plugin")
AGY_INST = load_module(ROOT / "scripts/release/install_agy_plugin.py", name="test_b15_agy_inst")
CODEX_INST = load_module(ROOT / "scripts/release/install_codex_plugin.py", name="test_b15_codex_inst")
HOST_CAP = load_module(ROOT / "scripts/kb/host_capabilities.py", name="test_b15_host_cap")
CFG_MOD = load_module(CONFIGURATOR, name="test_b15_cfg_mod")


def _sandbox_env(home_dir: Path, sulde_home: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"SULDE_TASK_DISPATCH", "SULDE_HOST_PROVIDER", "SULDE_KB_HOME", "ANTIGRAVITY_CONVERSATION_ID", "CODEX_THREAD_ID", "CLAUDECODE"}
    }
    env.update({
        "HOME": str(home_dir),
        "USERPROFILE": str(home_dir),
        "SULDE_HOME": str(sulde_home),
        "SULDE_TEST_MODE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": str(ROOT),
    })
    if extra:
        env.update(extra)
    return env


def _run_cfg(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(CONFIGURATOR), *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )


def _count_files(root: Path, filename: str) -> list[Path]:
    found: list[Path] = []
    if not root.is_dir():
        return found
    for dirpath, _dirnames, filenames in os.walk(root, followlinks=False):
        if filename in filenames:
            found.append(Path(dirpath) / filename)
    return sorted(found)


class TriHostToggleMatrixTests(unittest.TestCase):
    def test_rule_trimming_inline_parity_templates_and_isolation(self) -> None:
        self.assertEqual(CFG_MOD.check_templates(ROOT), 0)
        with tempfile.TemporaryDirectory() as tmp:
            kb = Path(tmp) / "sulde" / "data" / "kb"
            for kind in ("agy", "claude", "codex"):
                on_text, _ = CFG_MOD.render_template(kind, ROOT, ROOT, kb, task_dispatch=True)
                off_text, _ = CFG_MOD.render_template(kind, ROOT, ROOT, kb, task_dispatch=False)
                self.assertNotIn("sulde:task-dispatch:", on_text)
                self.assertNotIn("sulde:task-dispatch:", off_text)
                self.assertIn("agent-runtime.py", on_text)
                self.assertNotIn("agent-runtime.py", off_text)
                self.assertIn("## Sulde 全局监督边界", off_text)
                self.assertIn("记忆里程碑标注", off_text)
                if kind == "codex":
                    self.assertIn("## Codex 派单档位纪律", on_text)
                    self.assertIn("$dispatch-task", on_text)
                    self.assertNotIn("## Codex 派单档位纪律", off_text)
                    self.assertNotIn("$dispatch-task", off_text)
                    self.assertIn("## Sulde 知识库(全项目通用)", off_text)
                if kind == "agy":
                    self.assertLessEqual(len(off_text.encode("utf-8")), CFG_MOD.AGY_MAX_BYTES)
                    self.assertLessEqual(len(on_text.encode("utf-8")), CFG_MOD.AGY_MAX_BYTES)

            os_home = CFG_MOD._os_real_home()
            if not os_home.is_relative_to(Path(tempfile.gettempdir()).resolve()):
                old = os.environ.get("SULDE_TEST_MODE")
                os.environ["SULDE_TEST_MODE"] = "1"
                try:
                    with self.assertRaises(CFG_MOD.ConfigError):
                        CFG_MOD._assert_paths_isolated([Path(tmp) / "ok.md", os_home / ".codex/AGENTS.md"])
                finally:
                    if old is None:
                        os.environ.pop("SULDE_TEST_MODE", None)
                    else:
                        os.environ["SULDE_TEST_MODE"] = old

    def test_differential_trihost_sandbox_and_offline_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / "home"
            shome = home / ".sulde"
            home.mkdir()
            env = _sandbox_env(home, shome)

            agy_art = base / "art-agy"
            codex_art = base / "art-codex"
            claude_art = base / "art-claude"
            STAGE_MOD.stage_agy(ROOT, agy_art, "windows", quiet=True, task_dispatch="on", sulde_home=shome)
            STAGE_MOD.stage_codex(ROOT, codex_art, "windows", quiet=True, task_dispatch="on", sulde_home=shome)
            STAGE_MOD.stage_claude(ROOT, claude_art, quiet=True, task_dispatch="on", sulde_home=shome)

            agy_plugin = agy_art / "plugins/sulde"
            codex_plugin = codex_art / "plugins/sulde"
            agy_md = home / ".gemini/AGENTS.md"
            codex_md = home / ".codex/AGENTS.md"
            claude_md = home / ".claude/CLAUDE.md"

            for target, flag, md in (("agy", "--agy-md", agy_md), ("codex", "--agents-md", codex_md), ("claude", "--claude-md", claude_md)):
                p = _run_cfg(["--install", "--target", target, flag, str(md), "--sulde-home", str(shome)], env)
                self.assertEqual(p.returncode, 0, p.stderr)

            off_proc = _run_cfg([
                "--task-dispatch", "off", "--target", "agy", "--sulde-home", str(shome),
                "--agy-plugin-root", str(agy_plugin), "--agy-md", str(agy_md), "--json",
            ], env)
            self.assertEqual(off_proc.returncode, 0, off_proc.stderr)
            self.assertEqual(len(_count_files(agy_plugin / "skills", "SKILL.md")), 21)
            self.assertEqual(len(_count_files(agy_plugin / "disabled-skills", "SKILL.md.disabled")), 8)
            self.assertEqual(len(_count_files(agy_plugin / "disabled-skills", "SKILL.md")), 0)
            self.assertNotIn("agent-runtime.py", agy_md.read_text(encoding="utf-8"))
            self.assertLessEqual(len(agy_md.read_bytes()), CFG_MOD.AGY_MAX_BYTES)
            HOST_CAP.validate_artifact(agy_plugin, provider="agy")

            self.assertTrue((codex_plugin / "skills/dispatch-task/SKILL.md").is_file())
            self.assertIn("## Codex 派单档位纪律", codex_md.read_text(encoding="utf-8"))
            self.assertEqual(len(_count_files(claude_art / "skills", "SKILL.md")), 29)

            st_proc = _run_cfg([
                "--task-dispatch", "status", "--target", "all", "--sulde-home", str(shome),
                "--agy-plugin-root", str(agy_plugin), "--codex-plugin-root", str(codex_plugin),
                "--claude-plugin-root", str(claude_art), "--agy-md", str(agy_md),
                "--agents-md", str(codex_md), "--claude-md", str(claude_md), "--json",
            ], env)
            self.assertEqual(st_proc.returncode, 0, st_proc.stderr)
            st_data = json.loads(st_proc.stdout)
            self.assertFalse(st_data["hosts"]["agy"]["host_feature"])
            self.assertTrue(st_data["hosts"]["codex"]["host_feature"])
            self.assertTrue(st_data["hosts"]["claude"]["host_feature"])

            on_proc = _run_cfg([
                "--task-dispatch", "on", "--target", "agy", "--sulde-home", str(shome),
                "--agy-plugin-root", str(agy_plugin), "--agy-md", str(agy_md), "--json",
            ], env)
            self.assertEqual(on_proc.returncode, 0, on_proc.stderr)
            self.assertEqual(len(_count_files(agy_plugin / "skills", "SKILL.md")), 29)
            self.assertFalse((agy_plugin / "disabled-skills").exists())
            chk = _run_cfg(["--check", "--target", "agy", "--agy-md", str(agy_md), "--sulde-home", str(shome)], env)
            self.assertEqual(chk.returncode, 0, chk.stderr)

    def test_hot_upgrade_preserves_host_toggle_off(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / "home"
            shome = home / ".sulde"
            kb_dir = shome / "data" / "kb"
            home.mkdir()
            dt.set_host_task_dispatch("agy", False, sulde_home=shome)

            on_stage = base / "stage-on"
            off_stage = base / "stage-auto"
            STAGE_MOD.stage_agy(ROOT, on_stage, "windows", quiet=True, task_dispatch="on", sulde_home=shome)
            STAGE_MOD.stage_agy(ROOT, off_stage, "windows", quiet=True, task_dispatch="auto", sulde_home=shome)

            off_plugin = off_stage / "plugins/sulde"
            self.assertFalse((off_plugin / "skills/writing-task-md/SKILL.md").exists())
            self.assertTrue((off_plugin / "disabled-skills/writing-task-md/SKILL.md.disabled").is_file())
            self.assertEqual(len(_count_files(off_plugin / "skills", "SKILL.md")), 21)
            self.assertEqual(len(_count_files(off_plugin / "disabled-skills", "SKILL.md.disabled")), 8)
            self.assertEqual(
                dt.plugin_tree_digest(on_stage / "plugins/sulde/runtime"),
                dt.plugin_tree_digest(off_plugin / "runtime"),
            )

            env = _sandbox_env(home, shome)
            on_stage_digest_before = dt.plugin_tree_digest(on_stage / "plugins/sulde")
            res = AGY_INST.install_agy(
                artifact_root=on_stage, platform="windows", kb_home=kb_dir,
                dry_run=True, skip_launchers=True, task_dispatch="auto", environment=env,
            )
            self.assertFalse(res["task_dispatch_enabled"])
            self.assertEqual(dt.plugin_tree_digest(on_stage / "plugins/sulde"), on_stage_digest_before)
            self.assertTrue((on_stage / "plugins/sulde/skills/writing-task-md/SKILL.md").is_file())

            installed_target = home / ".gemini/config/plugins/sulde"

            def fake_agy_runner(cmd: list[str], *, env=None, cwd=None, timeout=60.0):
                src_plugin = Path(cmd[-1])
                if installed_target.exists():
                    shutil.rmtree(installed_target)
                installed_target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(src_plugin, installed_target)
                return subprocess.CompletedProcess(cmd, 0, "installed", "")

            real_res = AGY_INST.install_agy(
                artifact_root=on_stage, platform="windows", kb_home=kb_dir, agy_exe="agy-fake",
                dry_run=False, skip_launchers=True, task_dispatch="auto", environment=env, runner=fake_agy_runner,
            )
            self.assertEqual(real_res["status"], "installed")
            self.assertFalse(real_res["task_dispatch_enabled"])
            self.assertEqual(dt.plugin_tree_digest(on_stage / "plugins/sulde"), on_stage_digest_before)
            self.assertFalse((installed_target / "skills/writing-task-md/SKILL.md").exists())
            self.assertTrue((installed_target / "disabled-skills/writing-task-md/SKILL.md.disabled").is_file())

    def test_codex_seal_parity_tamper_refusal_and_off_smoke(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / "home"
            shome = home / ".sulde"
            kb_dir = shome / "data" / "kb"
            kb_dir.mkdir(parents=True)
            env = _sandbox_env(home, shome)

            art = base / "codex-art"
            STAGE_MOD.stage_codex(ROOT, art, "windows", quiet=True, task_dispatch="on", sulde_home=shome)
            installed = base / "codex-cache" / "sulde"
            shutil.copytree(art / "plugins/sulde", installed)

            gen = json.loads((installed / ".codex-plugin/generation.json").read_text(encoding="utf-8"))
            initial_sha = dt.plugin_tree_digest(installed)
            dep_path = kb_dir / "deployment-generation.json"
            dep_path.write_text(json.dumps({
                "schema": "sulde-installed-deployment-generation-v1",
                "schema_version": 1,
                "provider": "codex",
                "plugin_tree_sha256": initial_sha,
                "runtime_tree_sha256": gen["runtime_tree_sha256"],
                "generation": gen["generation"],
                "artifact": str(art.resolve()),
                "installed_plugin": str(installed.resolve()),
            }, indent=2) + "\n", encoding="utf-8")
            codex_md = home / ".codex/AGENTS.md"
            self.assertEqual(_run_cfg(["--install", "--target", "codex", "--agents-md", str(codex_md), "--sulde-home", str(shome)], env).returncode, 0)

            off_proc = _run_cfg(["--task-dispatch", "off", "--target", "codex", "--sulde-home", str(shome), "--agents-md", str(codex_md), "--json"], env)
            self.assertEqual(off_proc.returncode, 0, off_proc.stderr)
            self.assertTrue((installed / "disabled-skills/dispatch-task/SKILL.md.disabled").is_file())
            self.assertTrue((art / "plugins/sulde/disabled-skills/dispatch-task/SKILL.md.disabled").is_file())
            self.assertFalse((installed / "skills/dispatch-task/SKILL.md").exists())
            self.assertNotIn("## Codex 派单档位纪律", codex_md.read_text(encoding="utf-8"))

            dep_after = json.loads(dep_path.read_text(encoding="utf-8"))
            self.assertEqual(dep_after["plugin_tree_sha256"], dt.plugin_tree_digest(installed))
            self.assertNotEqual(dep_after["plugin_tree_sha256"], initial_sha)
            self.assertFalse(dep_after["task_dispatch_skills_enabled"])
            self.assertEqual(dep_after["runtime_tree_sha256"], gen["runtime_tree_sha256"])
            self.assertEqual(dep_after["generation"], gen["generation"])

            desc_off = CODEX_INST.validate_plugin_root(installed, expected_version=CODEX_INST.plugin_version())
            self.assertFalse(desc_off["task_dispatch_skills_enabled"])
            val_off = subprocess.run([sys.executable, "-B", str(VALIDATE_CODEX), str(art / "plugins/sulde")], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(val_off.returncode, 0, val_off.stderr)

            hf_before_tamper = dt.host_features_path(sulde_home=shome).read_bytes()
            (installed / "tamper.txt").write_text("tampered", encoding="utf-8")
            refused = _run_cfg(["--task-dispatch", "on", "--target", "codex", "--sulde-home", str(shome), "--agents-md", str(codex_md)], env)
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn("digest mismatch", refused.stderr)
            self.assertEqual(dt.host_features_path(sulde_home=shome).read_bytes(), hf_before_tamper)
            self.assertTrue((installed / "disabled-skills/dispatch-task/SKILL.md.disabled").is_file())
            (installed / "tamper.txt").unlink()

            on_proc = _run_cfg(["--task-dispatch", "on", "--target", "codex", "--sulde-home", str(shome), "--agents-md", str(codex_md), "--json"], env)
            self.assertEqual(on_proc.returncode, 0, on_proc.stderr)
            desc_on = CODEX_INST.validate_plugin_root(installed, expected_version=CODEX_INST.plugin_version())
            self.assertTrue(desc_on["task_dispatch_skills_enabled"])
            self.assertFalse((installed / "disabled-skills").exists())

            hf_before_rule_tamper = dt.host_features_path(sulde_home=shome).read_bytes()
            dep_before_rule_tamper = dep_path.read_bytes()
            digest_before_rule_tamper = dt.plugin_tree_digest(installed)
            orig_md = codex_md.read_text(encoding="utf-8")
            codex_md.write_text(orig_md.replace("Codex 派单档位纪律", "Codex 派单档位纪律-MANUAL-EDIT", 1), encoding="utf-8")
            rule_refused = _run_cfg(["--task-dispatch", "off", "--target", "codex", "--sulde-home", str(shome), "--agents-md", str(codex_md)], env)
            self.assertNotEqual(rule_refused.returncode, 0)
            self.assertIn("managed block modified manually", rule_refused.stderr)
            self.assertEqual(dt.host_features_path(sulde_home=shome).read_bytes(), hf_before_rule_tamper)
            self.assertEqual(dep_path.read_bytes(), dep_before_rule_tamper)
            self.assertEqual(dt.plugin_tree_digest(installed), digest_before_rule_tamper)
            self.assertTrue((installed / "skills/dispatch-task/SKILL.md").is_file())
            codex_md.write_text(orig_md, encoding="utf-8")

            with mock.patch.dict(os.environ, {"SULDE_HOME": str(shome)}):
                self.assertEqual(CODEX_INST._smoke_environment(kb_dir).get("SULDE_HOME"), str(shome))

            calls: list[tuple[list[str], dict[str, str] | None, Path | None]] = []

            def fake_runner(cmd: list[str], *, environment=None, cwd=None, timeout=30, check=True):
                calls.append((cmd, environment, cwd))
                prog = Path(cmd[1]).name
                if prog == "intent-guardian":
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"healthy": True}), "")
                if prog == "sulde-hygiene":
                    return subprocess.CompletedProcess(cmd, 0, "sulde-hygiene help", "")
                if prog == "model-dispatch":
                    if (environment or {}).get("SULDE_TASK_DISPATCH") == "1":
                        return subprocess.CompletedProcess(cmd, 0, json.dumps({"instructions": ["执行任务文件:.ai-workspace/tasks/installed-smoke.md"], "actions": [], "model_advice": False}), "")
                    return subprocess.CompletedProcess(cmd, 2, json.dumps(dt.disabled_payload({"enabled": False, "layer": "env", "host": "codex", "source": "env:SULDE_TASK_DISPATCH", "reason": "env_disabled"})), "")
                raise AssertionError(f"unexpected cmd: {cmd}")

            with mock.patch.dict(os.environ, {"SULDE_TASK_DISPATCH": "1"}):
                probe = CODEX_INST._smoke_launchers_and_dispatch(kb_dir, fake_runner, codex_dispatch=False, task_dispatch="auto")
            self.assertTrue(probe["healthy"])
            md_calls = [c for c in calls if Path(c[0][1]).name == "model-dispatch"]
            self.assertEqual([c[1].get("SULDE_TASK_DISPATCH") for c in md_calls], [None, "1"])
            self.assertTrue(all(c[2] is not None and c[2] != ROOT for c in md_calls))

    def test_claude_dual_root_discovery_and_sibling_assets_offline_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / "home"
            shome = home / ".sulde"
            env = _sandbox_env(home, shome)

            market_root = base / "market-claude"
            cache_root = base / "cache-claude"
            STAGE_MOD.stage_claude(ROOT, market_root, quiet=True, task_dispatch="on", sulde_home=shome)
            shutil.copytree(market_root, cache_root)

            pdir = home / ".claude/plugins"
            pdir.mkdir(parents=True)
            (pdir / "installed_plugins.json").write_text(json.dumps({"plugins": {"sulde-cc@sulde": [{"installPath": str(cache_root)}]}}), encoding="utf-8")
            (pdir / "known_marketplaces.json").write_text(json.dumps({"sulde": {"installLocation": str(market_root)}}), encoding="utf-8")

            off_proc = _run_cfg(["--task-dispatch", "off", "--target", "claude", "--sulde-home", str(shome), "--json"], env)
            self.assertEqual(off_proc.returncode, 0, off_proc.stderr)
            for root in (cache_root, market_root):
                self.assertEqual(len(_count_files(root / "skills", "SKILL.md")), 21)
                self.assertEqual(len(_count_files(root / "disabled-skills", "SKILL.md.disabled")), 8)
                self.assertFalse((root / "skills/coordinator/writing-task-md").exists())
                self.assertTrue((root / "disabled-skills/coordinator/writing-task-md/SKILL.md.disabled").is_file())
                self.assertTrue((root / "disabled-skills/dispatch-task/agents/openai.yaml").is_file())
                HOST_CAP.validate_artifact(root, provider="claude")

            on_proc = _run_cfg(["--task-dispatch", "on", "--target", "claude", "--sulde-home", str(shome), "--json"], env)
            self.assertEqual(on_proc.returncode, 0, on_proc.stderr)
            for root in (cache_root, market_root):
                self.assertEqual(len(_count_files(root / "skills", "SKILL.md")), 29)
                self.assertTrue((root / "skills/dispatch-task/agents/openai.yaml").is_file())
                self.assertFalse((root / "disabled-skills").exists())
                HOST_CAP.validate_artifact(root, provider="claude")


if __name__ == "__main__":
    unittest.main()
