from __future__ import annotations

import importlib.util
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
import tempfile
import unittest
import venv
from unittest import mock


ROOT = Path(
    os.environ.get("SULDE_PLUGIN_UNDER_TEST", Path(__file__).resolve().parents[1])
)
CONFIGURATOR = ROOT / "scripts" / "kb" / "configure-global.py"


def load_configurator_module():
    spec = importlib.util.spec_from_file_location("configure_global", CONFIGURATOR)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ConfigureGlobalCliTest(unittest.TestCase):
    def test_task_guidance_uses_template_source_without_knowledge_and_preserves_user_rules(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sulde global guidance ") as directory:
            temporary = Path(directory).resolve()
            runtime = temporary / "runtime without knowledge"
            for relative in ("templates/global/claude-rules.md", "templates/global/codex-agents-rules.md",
                             "spec/task-authoring.md"):
                target = runtime / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / relative, target)
            targets = (temporary / "CLAUDE.md", temporary / "AGENTS.md")
            before = "User rule before Sulde.\n\n"
            after = "\nUser rule after Sulde.\n"
            for target in targets:
                target.write_text(before + "<!-- sulde:rules:begin -->\nlegacy guidance\n"
                                  "<!-- sulde:rules:end -->\n" + after, encoding="utf-8")
            command = [sys.executable, "-B", str(CONFIGURATOR), "--claude-md", str(targets[0]),
                       "--agents-md", str(targets[1]), "--kb-home", str(temporary / "absent-kb")]
            environment = {**os.environ, "SULDE_PLUGIN_ROOT": str(runtime)}
            installed = subprocess.run([*command, "--install"], env=environment, capture_output=True,
                                       text=True, encoding="utf-8", errors="replace", timeout=10)
            self.assertEqual(installed.returncode, 0, installed.stdout + installed.stderr)
            snapshots = []
            for target in targets:
                text = target.read_text(encoding="utf-8")
                self.assertTrue(text.startswith(before))
                self.assertTrue(text.endswith(after))
                self.assertNotIn("legacy guidance", text)
                self.assertNotIn("{TASK_AUTHORING}", text)
                reference = next(line for line in text.splitlines() if line.startswith("编码前按任务读取 `"))
                source = Path(reference.split("`")[1])
                self.assertEqual(source, runtime / "spec/task-authoring.md")
                self.assertEqual(source.read_bytes(), (ROOT / "spec/task-authoring.md").read_bytes())
                snapshots.append((target.read_bytes(), target.stat().st_mtime_ns))
            for action in ("--install", "--check"):
                result = subprocess.run([*command, action], env=environment, capture_output=True,
                                        text=True, encoding="utf-8", errors="replace", timeout=10)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual([(target.read_bytes(), target.stat().st_mtime_ns) for target in targets], snapshots)
            self.assertFalse((runtime / "knowledge").exists())
            self.assertFalse((temporary / "absent-kb").exists())

    def test_canonical_kb_home_renders_product_wide_launcher(self) -> None:
        module = load_configurator_module()
        with tempfile.TemporaryDirectory() as temp_dir:
            product_home = Path(temp_dir).resolve() / "sulde-home"
            canonical_kb = product_home / "data" / "kb"
            with mock.patch.dict(os.environ, {"SULDE_HOME": str(product_home)}):
                command = module.kb_cli_command(canonical_kb, platform_name="posix")
            self.assertEqual(command, f'"{product_home / "bin" / "kb-index"}"')

    def test_rendered_kb_command_is_executable_with_spaced_paths(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sulde global rules ") as temp_dir:
            # macOS /var → /private/var 符号链接:期望路径须与被测代码的 resolve 口径一致
            temporary = Path(temp_dir).resolve()
            kb_home = temporary / "KB Home with spaces"
            launcher = kb_home / "bin" / "kb-index"
            claude_md = temporary / "Claude Home" / "CLAUDE.md"
            agents_md = temporary / "Codex Home" / "AGENTS.md"
            launcher.parent.mkdir(parents=True)
            launcher.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "print(json.dumps(sys.argv[1:]))\n",
                encoding="utf-8",
            )
            launcher.chmod(0o755)
            if os.name == "nt":
                venv.EnvBuilder(with_pip=False).create(kb_home / "venv")

            installed = subprocess.run(
                [
                    sys.executable,
                    str(CONFIGURATOR),
                    "--install",
                    "--claude-md",
                    str(claude_md),
                    "--agents-md",
                    str(agents_md),
                    "--kb-home",
                    str(kb_home),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=False,
            )
            self.assertEqual(installed.returncode, 0, installed.stderr)

            command = next(
                line
                for line in agents_md.read_text(encoding="utf-8").splitlines()
                if line.endswith(' search "<症状描述>" -k 5 --json')
            )
            if os.name == "nt":
                expected_prefix = (
                    f'"{kb_home / "venv" / "Scripts" / "python.exe"}" '
                    f'"{launcher}"'
                )
            else:
                expected_prefix = f'"{launcher}"'
            self.assertTrue(command.startswith(expected_prefix), command)
            executed = subprocess.run(
                command,
                shell=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=False,
            )
            self.assertEqual(
                executed.returncode,
                0,
                msg=f"command: {command}\nstdout: {executed.stdout}\nstderr: {executed.stderr}",
            )
            self.assertIn('"search"', executed.stdout)

            checked = subprocess.run(
                [
                    sys.executable,
                    str(CONFIGURATOR),
                    "--check",
                    "--claude-md",
                    str(claude_md),
                    "--agents-md",
                    str(agents_md),
                    "--kb-home",
                    str(kb_home),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                check=False,
            )
            self.assertEqual(checked.returncode, 0, checked.stderr)
            self.assertEqual(checked.stdout.count("rule block OK"), 2)

    def test_posix_shape_stays_direct_and_templates_have_one_cli_placeholder(self) -> None:
        module = load_configurator_module()
        command = module.kb_cli_command(
            PurePosixPath("/tmp/KB Home with spaces"), platform_name="posix"
        )
        expected = Path("/tmp/KB Home with spaces").resolve() / "bin" / "kb-index"
        self.assertEqual(command, f'"{expected}"')

        templates = (
            ROOT / "templates" / "global" / "claude-rules.md",
            ROOT / "templates" / "global" / "codex-agents-rules.md",
        )
        for template in templates:
            source = template.read_text(encoding="utf-8")
            self.assertIn("{KB_CLI}", source)
            self.assertNotIn("{KB_BIN}", source)


if __name__ == "__main__":
    unittest.main()
