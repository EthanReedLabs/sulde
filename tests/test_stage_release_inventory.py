from __future__ import annotations

import importlib.util
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
STAGER = ROOT / "scripts" / "release" / "stage_plugin.py"


def _load_stager():
    name = "sulde_stage_plugin_inventory_tests"
    spec = importlib.util.spec_from_file_location(name, STAGER)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"unable to load stager: {STAGER}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


stage_plugin = _load_stager()


class ReleaseInventoryTests(unittest.TestCase):
    def write_required_sources(self, root: Path) -> None:
        for relative in stage_plugin.REQUIRED_RUNTIME_SOURCE_FILES:
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("# required runtime module\n", encoding="utf-8")

    def test_inventory_adds_only_explicit_required_regular_files(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sulde-release-inventory-") as name:
            root = Path(name)
            self.write_required_sources(root)
            unknown = root / "scripts" / "kb" / "unknown-local.py"
            unknown.write_text("LOCAL_SECRET = 'not-for-release'\n", encoding="utf-8")
            secret = root / "scripts" / "kb" / "mem-sync.key"
            secret.write_text("not-for-release\n", encoding="utf-8")
            tracked = [stage_plugin.GitEntry(Path("README.md"), 0o100644)]

            with mock.patch.object(stage_plugin, "git_entries", return_value=tracked):
                inventory = stage_plugin.release_entries(root)

        paths = [entry.path for entry in inventory]
        self.assertEqual(
            paths,
            [Path("README.md"), *stage_plugin.REQUIRED_RUNTIME_SOURCE_FILES],
        )
        self.assertNotIn(Path("scripts/kb/unknown-local.py"), paths)
        self.assertNotIn(Path("scripts/kb/mem-sync.key"), paths)

    def test_tracked_required_source_is_not_duplicated(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sulde-release-inventory-") as name:
            root = Path(name)
            self.write_required_sources(root)
            tracked_required = stage_plugin.REQUIRED_RUNTIME_SOURCE_FILES[0]
            tracked = [stage_plugin.GitEntry(tracked_required, 0o100644)]

            with mock.patch.object(stage_plugin, "git_entries", return_value=tracked):
                inventory = stage_plugin.release_entries(root)

        self.assertEqual(
            sum(entry.path == tracked_required for entry in inventory),
            1,
        )
        self.assertEqual(
            {entry.path for entry in inventory},
            set(stage_plugin.REQUIRED_RUNTIME_SOURCE_FILES),
        )

    def test_preindex_reuse_input_changes_stale_consumed_release_binding(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sulde-release-reuse-binding-") as name:
            root = Path(name)
            (root / "README.md").write_text("tracked\n", encoding="utf-8")
            self.write_required_sources(root)
            tracked = [stage_plugin.GitEntry(Path("README.md"), 0o100644)]
            with mock.patch.object(stage_plugin, "git_entries", return_value=tracked):
                staged = {entry.path for entry in stage_plugin.release_entries(root)}
            baseline = stage_plugin.tree_digest(root)
            self.assertEqual(stage_plugin.tree_digest(root), baseline)
            for relative in (
                Path("scripts/kb/reuse_advice.py"), Path("scripts/kb/reuse_cache.py"),
                Path("scripts/kb/reuse_languages.py"), Path("hooks/reuse-requirements.txt"),
                Path("spec/proactive-reuse.md"),
            ):
                with self.subTest(input=relative):
                    self.assertIn(relative, staged)
                    path = root / relative
                    original = path.read_bytes()
                    try:
                        path.write_bytes(original + b"# changed consumed input\n")
                        self.assertNotEqual(stage_plugin.tree_digest(root), baseline)
                    finally:
                        path.write_bytes(original)
                    self.assertEqual(stage_plugin.tree_digest(root), baseline)

    def hostile_runtime_allowlists(
        self,
        root: Path,
    ) -> dict[str, tuple[object, ...]]:
        original = stage_plugin.REQUIRED_RUNTIME_SOURCE_FILES
        unknown = Path("scripts/kb/hostile-unknown.py")
        (root / unknown).write_text("HOSTILE=True\n", encoding="utf-8")
        alias_parent = root / "scripts" / "kb" / "alias-parent"
        alias_parent.mkdir()
        parent_alias = Path(
            "scripts/kb/alias-parent/../sulde_paths.py"
        )
        symlink_parent = root / "scripts" / "kb" / "symlink-parent"
        try:
            symlink_parent.symlink_to(".", target_is_directory=True)
        except OSError as error:
            self.skipTest(f"parent symlink fixture unavailable: {error}")
        symlink_alias = Path(
            "scripts/kb/symlink-parent/sulde_paths.py"
        )
        return {
            "exact_duplicate": (*original, original[0]),
            "unknown_regular": (*original, unknown),
            "parent_component_alias": (*original, parent_alias),
            "reordered": (original[1], original[0], *original[2:]),
            "absolute": (*original[:-1], (root / original[-1]).resolve()),
            "parent_symlink_alias": (*original, symlink_alias),
            "wrong_path_type": (*original[:-1], original[-1].as_posix()),
            "empty_path": (*original[:-1], Path("")),
        }

    def test_hostile_allowlists_fail_before_filesystem_or_downstream_touch(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory(prefix="sulde-release-hostile-") as name:
            root = Path(name) / "repo"
            root.mkdir()
            self.write_required_sources(root)

            for label, hostile_inputs in self.hostile_runtime_allowlists(
                root
            ).items():
                with self.subTest(side="stager", attack=label):
                    output = Path(name) / f"artifact-{label}"
                    with (
                        mock.patch.object(
                            stage_plugin,
                            "REQUIRED_RUNTIME_SOURCE_FILES",
                            hostile_inputs,
                        ),
                        mock.patch.object(
                            stage_plugin.os,
                            "lstat",
                            side_effect=AssertionError("os.lstat was touched"),
                        ) as stager_lstat,
                        mock.patch.object(
                            stage_plugin.os,
                            "readlink",
                            side_effect=AssertionError("os.readlink was touched"),
                        ) as stager_readlink,
                        mock.patch.object(
                            stage_plugin,
                            "git_entries",
                            side_effect=AssertionError("Git was touched"),
                        ) as stager_git,
                        mock.patch.object(
                            stage_plugin.hashlib,
                            "sha256",
                            side_effect=AssertionError("SHA-256 was touched"),
                        ) as stager_hash,
                        mock.patch.object(
                            stage_plugin,
                            "copy_entry",
                            side_effect=AssertionError("copy was touched"),
                        ) as stager_copy,
                        mock.patch.object(
                            stage_plugin,
                            "prepare_output",
                            side_effect=AssertionError("output was touched"),
                        ) as stager_output,
                    ):
                        with self.assertRaisesRegex(
                            ValueError,
                            "invalid required runtime source allowlist",
                        ):
                            stage_plugin.stage_codex(root, output, "posix")
                    self.assertEqual(
                        (
                            stager_lstat.call_count,
                            stager_readlink.call_count,
                            stager_git.call_count,
                            stager_hash.call_count,
                            stager_copy.call_count,
                            stager_output.call_count,
                        ),
                        (0, 0, 0, 0, 0, 0),
                    )
                    self.assertFalse(output.exists())

    def test_real_unknown_and_alias_attacks_create_no_artifact(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sulde-release-real-") as name:
            root = Path(name) / "repo"
            root.mkdir()
            self.write_required_sources(root)
            attacks = self.hostile_runtime_allowlists(root)

            for label in (
                "unknown_regular",
                "parent_component_alias",
                "parent_symlink_alias",
            ):
                hostile_inputs = attacks[label]
                with self.subTest(side="stager", attack=label):
                    output = Path(name) / f"real-artifact-{label}"
                    with mock.patch.object(
                        stage_plugin,
                        "REQUIRED_RUNTIME_SOURCE_FILES",
                        hostile_inputs,
                    ):
                        with self.assertRaisesRegex(
                            ValueError,
                            "invalid required runtime source allowlist",
                        ):
                            stage_plugin.stage_codex(root, output, "posix")
                    self.assertFalse(output.exists())

    def test_copy_rejects_a_tracked_symlink_even_when_it_stays_in_tree(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sulde-release-symlink-") as name:
            root = Path(name) / "root"
            output = Path(name) / "output"
            source = root / "scripts" / "kb" / "runtime.py"
            target = root / "local-secret.py"
            source.parent.mkdir(parents=True)
            output.mkdir()
            target.write_text("SECRET = 'must-not-stage'\n", encoding="utf-8")
            try:
                source.symlink_to(target)
            except OSError as error:
                self.skipTest(f"symlink fixture unavailable: {error}")
            with self.assertRaisesRegex(ValueError, "not a regular file"):
                stage_plugin.copy_entry(
                    root,
                    output,
                    stage_plugin.GitEntry(Path("scripts/kb/runtime.py"), 0o120000),
                    output / "runtime.py",
                )

    def test_missing_required_source_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sulde-release-inventory-") as name:
            root = Path(name)
            with mock.patch.object(stage_plugin, "git_entries", return_value=[]):
                with self.assertRaisesRegex(ValueError, "required runtime source"):
                    stage_plugin.release_entries(root)

    def test_non_regular_required_source_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sulde-release-inventory-") as name:
            root = Path(name)
            self.write_required_sources(root)
            non_regular = root / stage_plugin.REQUIRED_RUNTIME_SOURCE_FILES[0]
            non_regular.unlink()
            non_regular.mkdir()
            with mock.patch.object(stage_plugin, "git_entries", return_value=[]):
                with self.assertRaisesRegex(ValueError, "not a regular file"):
                    stage_plugin.release_entries(root)

    def test_staged_codex_runtime_imports_allowlisted_modules(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sulde-staged-runtime-") as name:
            output = Path(name) / "codex"
            completed = subprocess.run(
                [
                    sys.executable,
                    str(STAGER),
                    "--target",
                    "codex",
                    "--platform",
                    "posix",
                    "--output",
                    str(output),
                ],
                cwd=ROOT,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=90,
                check=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            runtime_modules = (
                output / "plugins" / "sulde" / "runtime" / "scripts" / "kb"
            )
            for relative in stage_plugin.REQUIRED_RUNTIME_SOURCE_FILES:
                self.assertTrue((runtime_modules.parent.parent / relative).is_file())

            imported = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-c",
                    (
                        "import sys; sys.path.insert(0, '../..'); "
                        "import command_template, guardian_advisory, "
                        "legacy_ledger_inspect, local_file_operations, "
                        "managed_advisory, operational_readiness, "
                        "provider_events, sulde_paths, task_issues, "
                        "task_issue_delivery, workspace_closeout; "
                        "import sulde, sulde.hygiene.cli; "
                        "assert hasattr(command_template, 'literal_git_add_paths'); "
                        "assert callable(operational_readiness.project); "
                        "assert callable(provider_events.normalize_provider_events); "
                        "assert callable(provider_events.extract_brief_summary); "
                        "assert callable(legacy_ledger_inspect.inspect_summary); "
                        "assert callable(legacy_ledger_inspect.export_redacted); "
                        "assert callable(workspace_closeout.prepare); "
                        "import runpy; cli = runpy.run_path('intent-guardian.py'); "
                        "assert callable(cli['main']); "
                        "assert isinstance(cli['RETIRED_ACTIONS'], frozenset)"
                    ),
                ],
                cwd=runtime_modules,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                check=False,
            )

        self.assertEqual(imported.returncode, 0, imported.stderr)


if __name__ == "__main__":
    unittest.main()
