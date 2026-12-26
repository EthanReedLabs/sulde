"""Real package layouts must carry their platform rules and source reader."""
from contextlib import redirect_stdout
import importlib.util
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts/kb"))
from host_capabilities import HostCapabilityError


class PlatformArtifactContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location(
            "platform_contract_stager", ROOT / "scripts/release/stage_plugin.py")
        cls.stage = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = cls.stage
        spec.loader.exec_module(cls.stage)

    def package(self, output, provider, platform):
        with redirect_stdout(io.StringIO()):
            if provider == "claude":
                self.stage.stage_claude(ROOT, output)
                return output, output
            self.stage.stage_codex(ROOT, output, platform)
            plugin = output / "plugins/sulde"
            return plugin, plugin / "runtime"

    def test_normal_layouts_include_the_declared_reader(self):
        with tempfile.TemporaryDirectory(prefix="sulde-platform-normal-") as name:
            for provider, platform in (("claude", "posix"), ("codex", "posix"), ("codex", "windows")):
                with self.subTest(provider=provider, platform=platform):
                    plugin, runtime = self.package(Path(name) / (provider + platform), provider, platform)
                    for dependency in ("windows_source_io.py", "platform_runtime.py", "pipe_readiness.py"):
                        relative = Path("scripts/kb") / dependency
                        self.assertEqual((runtime / relative).read_bytes(), (ROOT / relative).read_bytes())
                    self.assertEqual((runtime / "spec/platform-runtime.md").read_bytes(),
                                     (ROOT / "spec/platform-runtime.md").read_bytes())
                    result = self.stage.validate_artifact(plugin, provider=provider)
                    self.assertEqual(result["status"], "artifact_ready")

    def test_missing_inventory_dependency_is_a_package_error(self):
        # Model a new dependency omitted from the Git/staging inventory. The
        # actual source, stager and validator remain the implementation under test.
        inventory = self.stage.git_entries(ROOT)
        with tempfile.TemporaryDirectory(prefix="sulde-platform-omitted-") as name:
            for dependency in ("windows_source_io.py", "platform_runtime.py", "pipe_readiness.py"):
                entries = [row for row in inventory if row.path != Path("scripts/kb") / dependency]
                for provider, platform in (("claude", "posix"), ("codex", "posix"), ("codex", "windows")):
                    with self.subTest(dependency=dependency, provider=provider, platform=platform):
                        with mock.patch.object(self.stage, "git_entries", return_value=entries):
                            with self.assertRaisesRegex(HostCapabilityError, dependency):
                                self.package(Path(name) / (dependency + provider + platform), provider, platform)
