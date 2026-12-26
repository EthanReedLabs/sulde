"""Cross-platform unit & Windows integration tests for the Windows bridge migration protocol.

Covers ADR ``docs/adr-windows-bridge-migration-protocol.md``:
- Cryptographically pinned predecessor manifest immutability & digest enforcement.
- Fail-closed admission & adversarial rejection matrix (policy=deny, unpinned
  predecessor, frozen run-hook.sh drift, non-bridge drift, extra/missing files,
  bytecode/__pycache__, TOCTOU, hardlinks, symlinks, Windows NTFS junctions).
- Descriptor validation, anti-field-smuggling, and on-disk retirement verification.
- Same-volume external staging, pre-mutation whole-tree rollback guard, and
  idempotent double-rollback.
- Windows handle-safe in-place directory mirroring and zero-write --dry-run preview.
- Full Windows 13-generation occupied upgrade under real held_directory handle,
  mid-migration fault rollback, hard-crash recover_only() idempotency, and full-flow
  adversarial rejections.
"""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import MappingProxyType
import unittest
import zlib

ROOT = Path(__file__).resolve().parents[1]
_MIGRATION_PATH = ROOT / "scripts/release/windows_bridge_migration.py"
_SPEC = importlib.util.spec_from_file_location("sulde_test_windows_bridge_migration", _MIGRATION_PATH)
assert _SPEC is not None and _SPEC.loader is not None
bm = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = bm
_SPEC.loader.exec_module(bm)

# Exact v0.10.7 scripts/run-hook.ps1 (CRLF) compressed with zlib+base64 so tests
# stay hermetic (zero git dependency, zero patching of KNOWN_BRIDGE_PREDECESSORS).
_V0107_PS1_ZLIB_B64 = (
    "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"
)
V0107_PS1_CRLF = zlib.decompress(base64.b64decode(_V0107_PS1_ZLIB_B64))
V0107_PS1_LF = V0107_PS1_CRLF.replace(b"\r\n", b"\n")
V0107_PS1_CRLF_SHA = "ad235ea098dea56d0d48232a7f480f83a5b236067e8d5bc0a391e2196e9b5a74"
V0107_PS1_LF_SHA = "321081c5fb69da9750df009be3d4f89207f2b3e39a69307886fb96435a698092"
V0108_PS1_CRLF_SHA = "7029837f7ef8d22b5d1f437c458584de2f127f1060499877260190be07ed3311"
V0108_PS1_LF_SHA = "6752f87ea4c9d591092e8a7d22ad610f45ef6a842c183af21b878f857b9d73eb"
_SH_BYTES = b"#!/usr/bin/env sh\nexit 0\n"
_SAMPLE_NEW_PS1 = (ROOT / "integrations/codex/plugins/sulde/scripts/run-hook.ps1").read_bytes()
_SAMPLE_NEW_PS1_CRLF = _SAMPLE_NEW_PS1.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _seed_cache_tree(root: Path, ps1_bytes: bytes, sh_bytes: bytes = _SH_BYTES, extra: dict[str, bytes] | None = None) -> None:
    _write(root / ".codex-plugin/plugin.json", b'{"name":"sulde","version":"0.10.7"}\n')
    _write(root / "scripts/run-hook.ps1", ps1_bytes)
    _write(root / "scripts/run-hook.sh", sh_bytes)
    _write(root / "runtime/a.py", b"VALUE = 1\n")
    for rel, content in (extra or {}).items():
        _write(root / rel, content)


def _snapshot_entries_and_blobs(root: Path) -> tuple[list[dict[str, object]], dict[str, bytes]]:
    entries: list[dict[str, object]] = []
    blobs: dict[str, bytes] = {}
    tree = bm.scan_tree_strict(root, check_nlink=False, check_ancestors=False)
    for rel, (kind, mode, digest) in sorted(tree.items()):
        if kind == "directory":
            entries.append({"relative": rel, "kind": "directory", "mode": mode})
        else:
            raw = (root / rel).read_bytes()
            assert digest is not None
            blobs[digest] = raw
            entries.append({"relative": rel, "kind": "file", "mode": mode, "sha256": digest})
    return entries, blobs


class WindowsBridgeMigrationUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="sulde-wbm-unit-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def _make_pair(self, name: str, old_ps1: bytes = V0107_PS1_CRLF, new_ps1: bytes = _SAMPLE_NEW_PS1_CRLF) -> tuple[Path, Path, Path]:
        alias = self.root / "cache" / name
        snap = self.root / "snap" / name
        prep = self.root / "prep" / name
        _seed_cache_tree(alias, old_ps1)
        shutil.copytree(alias, snap)
        shutil.copytree(alias, prep)
        _write(prep / "scripts/run-hook.ps1", new_ps1)
        return alias, snap, prep

    def _plan(self, alias: Path, snap: Path, prep: Path, *, policy: str = "strict-manifest",
              pre_bc: list[str] | None = None, pre_sha: str | None = None, norm_sha: str | None = None,
              new_ps1: bytes = _SAMPLE_NEW_PS1_CRLF, sh_bytes: bytes = _SH_BYTES):
        h = "a" * 64
        targets = {Path("scripts/run-hook.ps1"): (new_ps1, 0o644), Path("scripts/run-hook.sh"): (sh_bytes, 0o755)}
        return bm.plan_retained_bridge_migration(
            alias=alias, snapshot=snap, prepared=prep,
            prestate_bytecode=pre_bc or [], prestate_sha256=pre_sha or h,
            prestate_normalized_sha256=norm_sha or h,
            bridge_relatives=(Path("scripts/run-hook.sh"), Path("scripts/run-hook.ps1")),
            target_bridges=targets, policy=policy,
        )

    def test_manifest_is_immutable_and_pins_exact_predecessors(self) -> None:
        self.assertIsInstance(bm.KNOWN_BRIDGE_PREDECESSORS, MappingProxyType)
        with self.assertRaises(TypeError):
            bm.KNOWN_BRIDGE_PREDECESSORS["scripts/run-hook.ps1"] = frozenset()  # type: ignore[index]
        self.assertEqual(bm.KNOWN_BRIDGE_PREDECESSORS["scripts/run-hook.ps1"], frozenset({V0107_PS1_CRLF_SHA, V0107_PS1_LF_SHA}))
        self.assertEqual(bm.KNOWN_BRIDGE_PREDECESSORS["scripts/run-hook.sh"], frozenset())
        self.assertEqual(_sha(V0107_PS1_CRLF), V0107_PS1_CRLF_SHA)
        self.assertEqual(_sha(V0107_PS1_LF), V0107_PS1_LF_SHA)
        self.assertEqual(_sha(_SAMPLE_NEW_PS1_CRLF), V0108_PS1_CRLF_SHA)
        self.assertEqual(_sha(_SAMPLE_NEW_PS1_CRLF.replace(b"\r\n", b"\n")), V0108_PS1_LF_SHA)

    def test_plan_admits_pinned_predecessors_and_rejects_policy_and_digest_drift(self) -> None:
        alias, snap, prep = self._make_pair("admit-crlf", V0107_PS1_CRLF)
        planned = self._plan(alias, snap, prep)
        self.assertIsNotNone(planned)
        assert planned is not None
        self.assertEqual(len(planned), 1)
        self.assertEqual(planned[0]["relative"], "scripts/run-hook.ps1")
        self.assertEqual(planned[0]["prestate_sha256"], V0107_PS1_CRLF_SHA)
        self.assertEqual(planned[0]["target_sha256"], V0108_PS1_CRLF_SHA)

        alias_lf, snap_lf, prep_lf = self._make_pair("admit-lf", V0107_PS1_LF)
        planned_lf = self._plan(alias_lf, snap_lf, prep_lf)
        self.assertIsNotNone(planned_lf)
        assert planned_lf is not None
        self.assertEqual(planned_lf[0]["prestate_sha256"], V0107_PS1_LF_SHA)

        self.assertIsNone(self._plan(alias, snap, prep, policy="deny"))
        self.assertIsNone(self._plan(alias, snap, prep, pre_bc=["runtime/__pycache__/a.pyc"]))
        self.assertIsNone(self._plan(alias, snap, prep, pre_sha="a" * 64, norm_sha="b" * 64))

        a2, s2, p2 = self._make_pair("unpinned", b"# custom unpinned ps1\r\n")
        self.assertIsNone(self._plan(a2, s2, p2))

        a3, s3, p3 = self._make_pair("sh-drift")
        _write(p3 / "scripts/run-hook.sh", b"#!/usr/bin/env sh\necho changed\n")
        self.assertIsNone(self._plan(a3, s3, p3, sh_bytes=b"#!/usr/bin/env sh\necho changed\n"))

    def test_plan_rejects_structural_bytecode_toctou_hardlink_and_symlink(self) -> None:
        a1, s1, p1 = self._make_pair("non-bridge-drift")
        _write(p1 / "runtime/a.py", b"VALUE = 2\n")
        self.assertIsNone(self._plan(a1, s1, p1))
        self.assertEqual((a1 / "scripts/run-hook.ps1").read_bytes(), V0107_PS1_CRLF)

        a2, s2, p2 = self._make_pair("extra-file")
        _write(p2 / "runtime/extra.py", b"X = 1\n")
        self.assertIsNone(self._plan(a2, s2, p2))

        a3, s3, p3 = self._make_pair("empty-pycache")
        for base in (a3, s3, p3):
            (base / "runtime/__pycache__").mkdir(parents=True)
        self.assertIsNone(self._plan(a3, s3, p3))

        a4, s4, p4 = self._make_pair("toctou")
        _write(a4 / "runtime/a.py", b"LIVE_MUTATED = True\n")
        self.assertIsNone(self._plan(a4, s4, p4))

        a5, s5, p5 = self._make_pair("hardlink")
        try:
            os.link(a5 / "scripts/run-hook.ps1", self.root / "external-hardlink.ps1")
        except PermissionError:
            pass
        else:
            self.assertIsNone(self._plan(a5, s5, p5))
            with self.assertRaisesRegex(bm.BridgeMigrationError, "hard-linked"):
                bm.scan_tree_strict(a5, check_nlink=True, check_ancestors=False)

        a6, s6, p6 = self._make_pair("symlink")
        link_path = a6 / "runtime/link-dir"
        try:
            os.symlink(self.root, link_path, target_is_directory=True)
        except OSError:
            pass
        else:
            self.assertIsNone(self._plan(a6, s6, p6))
            with self.assertRaisesRegex(bm.BridgeMigrationError, "reparse or symbolic link"):
                bm.scan_tree_strict(a6, check_nlink=True, check_ancestors=False)

    def test_validate_and_verify_migration_row_and_anti_smuggling(self) -> None:
        alias, _, prep = self._make_pair("verify-row")
        entries, _ = _snapshot_entries_and_blobs(alias)
        snap_target = {"state": "directory", "entries": entries}
        item = {"relative": "scripts/run-hook.ps1", "prestate_sha256": V0107_PS1_CRLF_SHA,
                "target_sha256": V0108_PS1_CRLF_SHA, "mode": 0o644}
        valid_row = {
            "alias": str(alias), "alias_mode": bm.ALIAS_MODE_RETAINED_BRIDGE_MIGRATION,
            "alias_preexisting": False, "preexisting_target": None, "prestate_bytecode_inventory": [],
            "prestate_tree_sha256": "1" * 64, "prestate_normalized_tree_sha256": "1" * 64,
            "retired_tree_sha256": "2" * 64, "migration_schema": bm.MIGRATION_SCHEMA,
            "migration_schema_version": 1, "migrated_bridge_files": [item],
        }
        self.assertEqual(bm.validate_migration_row(valid_row, snapshot_target=snap_target), [item])

        for mut in (
            {"migration_schema_version": True}, {"migration_schema": "wrong-v2"},
            {"retired_tree_sha256": "1" * 64}, {"prestate_bytecode_inventory": ["a.pyc"]},
            {"migrated_bridge_files": [{**item, "prestate_sha256": "9" * 64}]},
            {"migrated_bridge_files": [{**item, "relative": "runtime/a.py"}]},
            {"migrated_bridge_files": [{**item, "mode": 0o10000}]},
        ):
            with self.assertRaises(bm.BridgeMigrationError):
                bm.validate_migration_row({**valid_row, **mut}, snapshot_target=snap_target)

        for smuggled in bm.MIGRATION_FIELDS:
            with self.assertRaises(bm.BridgeMigrationError):
                bm.assert_no_smuggled_migration_fields({"alias": str(alias), smuggled: "bad"})

        _write(alias / "scripts/run-hook.ps1", _SAMPLE_NEW_PS1_CRLF)
        rec = bm.retirement_record_payload(
            alias=alias, target=prep, version="0.10.7", tree_sha256="2" * 64,
            alias_mode=bm.ALIAS_MODE_RETAINED_BRIDGE_MIGRATION,
            prestate_tree_sha256="1" * 64, migrated_bridge_files=[item],
        )
        # Non-existent target under a dotdot / symlink parent resolves deterministically
        # (macOS /var -> /private/var atomic-v1 pre-creation identity parity).
        nonexistent = prep.parent / "." / prep.name / "not-yet-created"
        rec_pre = bm.retirement_record_payload(alias=alias, target=nonexistent, version="0.10.7", tree_sha256="2" * 64)
        self.assertEqual(rec_pre["target"], str(nonexistent.resolve()))

        bm.verify_retirement_migration_row(valid_row, alias=alias, target=prep, record=rec, alias_present=True)
        with self.assertRaises(bm.BridgeMigrationError):
            bm.verify_retirement_migration_row(valid_row, alias=alias, target=prep, record={**rec, "migration_schema": "bad"}, alias_present=True)
        _write(alias / "scripts/run-hook.ps1", b"tampered\r\n")
        with self.assertRaises(bm.BridgeMigrationError):
            bm.verify_retirement_migration_row(valid_row, alias=alias, target=prep, record=rec, alias_present=True)

        # Post-publication reparse swap at alias/scripts must fail closed.
        real_scripts = self.root / "swapped-scripts"
        _write(real_scripts / "run-hook.ps1", _SAMPLE_NEW_PS1_CRLF)
        shutil.rmtree(alias / "scripts")
        swapped = False
        if os.name == "nt":
            proc = subprocess.run(["cmd", "/c", "mklink", "/J", str(alias / "scripts"), str(real_scripts)], capture_output=True)
            swapped = proc.returncode == 0
        else:
            os.symlink(real_scripts, alias / "scripts", target_is_directory=True)
            swapped = True
        if swapped:
            with self.assertRaisesRegex(bm.BridgeMigrationError, "reparse or symbolic link"):
                bm.verify_retirement_migration_row(valid_row, alias=alias, target=prep, record=rec, alias_present=True)
            if os.name == "nt":
                os.rmdir(alias / "scripts")
            else:
                (alias / "scripts").unlink()

    def test_apply_and_rollback_external_staging_guard_and_idempotency(self) -> None:
        alias, _, prep = self._make_pair("apply-rb")
        entries, blobs = _snapshot_entries_and_blobs(alias)
        migrated = [{"relative": "scripts/run-hook.ps1", "prestate_sha256": V0107_PS1_CRLF_SHA,
                     "target_sha256": V0108_PS1_CRLF_SHA, "mode": 0o644}]

        for bad_staging in (alias, alias / "scripts", alias.parent):
            with self.assertRaisesRegex(bm.BridgeMigrationError, "outside cache root"):
                bm.apply_retained_bridge_migration(alias, source=prep, migrated_bridge_files=migrated, staging_dir=bad_staging)

        staging = self.root / "retired-staging"
        bm.apply_retained_bridge_migration(alias, source=prep, migrated_bridge_files=migrated, staging_dir=staging)
        self.assertEqual(_sha((alias / "scripts/run-hook.ps1").read_bytes()), V0108_PS1_CRLF_SHA)
        self.assertEqual(list(staging.glob("*.mig.*")), [])
        bm.apply_retained_bridge_migration(alias, source=prep, migrated_bridge_files=migrated, staging_dir=staging)

        # Pre-mutation whole-tree rollback guard: foreign file blocks rollback with ZERO mutation.
        foreign = _write(alias / "unexpected.txt", b"foreign")
        with self.assertRaisesRegex(bm.BridgeMigrationError, "unknown entry"):
            bm.restore_migrated_bridge_cache(alias, entries, blobs.__getitem__, migrated_bridge_files=migrated, staging_dir=staging)
        self.assertEqual(_sha((alias / "scripts/run-hook.ps1").read_bytes()), V0108_PS1_CRLF_SHA)
        foreign.unlink()

        # Clean rollback reverts migrated bridge bytes idempotently on all platforms.
        bm.restore_migrated_bridge_cache(alias, entries, blobs.__getitem__, migrated_bridge_files=migrated, staging_dir=staging)
        self.assertEqual(_sha((alias / "scripts/run-hook.ps1").read_bytes()), V0107_PS1_CRLF_SHA)
        bm.restore_migrated_bridge_cache(alias, entries, blobs.__getitem__, migrated_bridge_files=migrated, staging_dir=staging)
        self.assertEqual(_sha((alias / "scripts/run-hook.ps1").read_bytes()), V0107_PS1_CRLF_SHA)
        self.assertEqual(list(staging.glob("*.mig.*")), [])

        # Missing non-bridge restoration uses Windows-only no-replace rename (fails closed on POSIX).
        (alias / "runtime/a.py").unlink()
        if os.name == "nt":
            bm.restore_migrated_bridge_cache(alias, entries, blobs.__getitem__, migrated_bridge_files=migrated, staging_dir=staging)
            self.assertEqual((alias / "runtime/a.py").read_bytes(), b"VALUE = 1\n")
        else:
            with self.assertRaisesRegex(bm.BridgeMigrationError, "requires Windows"):
                bm.restore_migrated_bridge_cache(alias, entries, blobs.__getitem__, migrated_bridge_files=migrated, staging_dir=staging)

    def test_mirror_directory_in_place_collisions_pruning_and_overlap(self) -> None:
        src = self.root / "mirror-src"
        dst = self.root / "mirror-dst"
        _write(src / "keep.txt", b"same")
        _write(src / "updated.txt", b"new-bytes")
        _write(src / "dir-now/child.txt", b"inside-dir")
        _write(src / "file-now", b"now-file")

        _write(dst / "keep.txt", b"same")
        _write(dst / "updated.txt", b"old-bytes")
        _write(dst / "dir-now", b"was-file")
        _write(dst / "file-now/nested.txt", b"was-dir")
        _write(dst / "stale/deep/old.txt", b"remove-me")
        dst_ino = dst.stat().st_ino

        with self.assertRaisesRegex(bm.BridgeMigrationError, "overlapping paths"):
            bm.mirror_directory_in_place(src, src / "sub")

        if os.name == "nt":
            from tests.windows_cache_fixture import held_directory
            with held_directory(dst):
                stats = bm.mirror_directory_in_place(src, dst)
        else:
            stats = bm.mirror_directory_in_place(src, dst)

        self.assertEqual(dst.stat().st_ino, dst_ino)
        self.assertEqual(stats["skipped"], 1)
        self.assertEqual(stats["written"], 3)
        self.assertGreaterEqual(stats["removed_dirs"], 1)
        self.assertEqual((dst / "updated.txt").read_bytes(), b"new-bytes")
        self.assertEqual((dst / "dir-now/child.txt").read_bytes(), b"inside-dir")
        self.assertEqual((dst / "file-now").read_bytes(), b"now-file")
        self.assertFalse((dst / "stale").exists())

    def test_preview_windows_bridge_migrations_13_gen_mixed_and_zero_writes(self) -> None:
        cache_root = self.root / "preview-cache"
        target_root = self.root / "target-plugin"
        fallback_root = self.root / "fallback-plugin"
        _seed_cache_tree(fallback_root, _SAMPLE_NEW_PS1_CRLF)
        versions = [f"0.{i}.0" for i in range(1, 14)]
        for ver in versions:
            _seed_cache_tree(cache_root / ver, V0107_PS1_CRLF)
        _seed_cache_tree(cache_root / "0.10.8-same", _SAMPLE_NEW_PS1_CRLF)
        _seed_cache_tree(cache_root / "0.10.9-tampered", b"# foreign\r\n")
        _seed_cache_tree(cache_root / "0.10.10-pyc", V0107_PS1_CRLF, extra={"runtime/__pycache__/a.pyc": b"\x00"})
        _seed_cache_tree(cache_root / "0.10.8-active", b"# ignored active\r\n")
        before = bm.scan_tree_strict(cache_root, check_nlink=False, check_ancestors=False)

        strict = bm.preview_windows_bridge_migrations(
            cache_root=cache_root, active_version="0.10.8-active",
            target_plugin_root=target_root, fallback_plugin_root=fallback_root,
            bridge_relatives=(Path("scripts/run-hook.sh"), Path("scripts/run-hook.ps1")),
            policy="strict-manifest",
        )
        self.assertEqual(strict["target_bridge_source"], str(fallback_root))
        self.assertEqual(strict["migratable_count"], 13)
        self.assertEqual(strict["unchanged_count"], 1)
        self.assertEqual(strict["rejected_count"], 2)

        denied = bm.preview_windows_bridge_migrations(
            cache_root=cache_root, active_version="0.10.8-active",
            target_plugin_root=target_root, fallback_plugin_root=fallback_root,
            bridge_relatives=(Path("scripts/run-hook.sh"), Path("scripts/run-hook.ps1")),
            policy="deny",
        )
        self.assertEqual(denied["migratable_count"], 0)
        self.assertEqual(denied["unchanged_count"], 1)
        self.assertEqual(denied["rejected_count"], 15)
        self.assertEqual(bm.scan_tree_strict(cache_root, check_nlink=False, check_ancestors=False), before)


@unittest.skipUnless(os.name == "nt", "actual Windows filesystem and host-safe bridge migration")
class WindowsBridgeMigrationFlowTests(unittest.TestCase):
    def setUp(self) -> None:
        from tests import test_windows_install_flow as win_flow
        self.win_flow = win_flow
        self.flow = win_flow.WindowsInstallFlowTests("assert_upgrade_rolled_back")
        self.flow.setUp()
        self.addCleanup(self.flow.doCleanups)

    def _seed_pinned_caches(self, extra_versions: tuple[str, ...]) -> list[Path]:
        self.flow.seed_previous_generation()
        _write(self.flow.old_plugin / "scripts/run-hook.ps1", V0107_PS1_CRLF)
        self.flow.old_plugin_digest = self.flow.installer.tree_digest(self.flow.old_plugin)
        caches = [self.flow.old_plugin]
        for ver in extra_versions:
            dest = self.flow.old_plugin.parent / ver
            shutil.copytree(self.flow.old_plugin, dest)
            manifest = dest / ".codex-plugin/plugin.json"
            doc = json.loads(manifest.read_bytes())
            doc["version"] = ver
            manifest.write_bytes((json.dumps(doc, ensure_ascii=False) + "\n").encode("utf-8"))
            caches.append(dest)
        return caches

    def _run_install(self, *, policy: str = "strict-manifest") -> dict[str, object]:
        return self.flow.installer.install(
            artifact=self.flow.artifact, kb_home=self.flow.kb, codex=str(self.flow.fake_codex),
            platform="windows", runner=self.flow.runner, bridge_migration_policy=policy,
        )

    def _run_dry_run_cli(self, policy: str) -> dict[str, object]:
        cmd = [
            sys.executable, "-B", str(ROOT / "scripts/release/install_codex_plugin.py"),
            "--dry-run", "--platform", "windows", "--json",
            "--bridge-migration-policy", policy,
            "--artifact-root", str(self.flow.artifact), "--kb-home", str(self.flow.kb),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=True, env=os.environ.copy())
        return json.loads(proc.stdout)

    def test_13_generation_occupied_upgrade_and_dry_run_under_held_handle(self) -> None:
        from tests.windows_cache_fixture import held_directory
        extra = tuple(f"0.{i}.0-legacy" for i in range(1, 13))
        caches = self._seed_pinned_caches(extra)
        self.assertEqual(len(caches), 13)

        strict_dry = self._run_dry_run_cli("strict-manifest")
        self.assertEqual(strict_dry["writes"], 0)
        self.assertEqual(strict_dry["windows_bridge_migration_preview"]["migratable_count"], 13)
        self.assertEqual(strict_dry["windows_bridge_migration_preview"]["rejected_count"], 0)
        deny_dry = self._run_dry_run_cli("deny")
        self.assertEqual(deny_dry["windows_bridge_migration_preview"]["migratable_count"], 0)
        self.assertEqual(deny_dry["windows_bridge_migration_preview"]["rejected_count"], 13)

        old_ino = self.flow.old_plugin.stat().st_ino
        self.flow.allow_held_old_prune = True
        with held_directory(self.flow.old_plugin):
            result = self._run_install(policy="strict-manifest")
            self.assertTrue(self.flow.held_prune_observed)
            self.assertEqual(result["status"], "generation_verified")
            self.assertEqual(self.flow.old_plugin.stat().st_ino, old_ino)
            restored = result["legacy_cache_restorations"]
            assert isinstance(restored, list)
            self.assertEqual(len(restored), 13)
            for row in restored:
                self.assertEqual(row["mode"], bm.ALIAS_MODE_RETAINED_BRIDGE_MIGRATION)
                self.assertEqual(row["migration_schema"], bm.MIGRATION_SCHEMA)
            for cache in caches:
                self.assertEqual(_sha((cache / "scripts/run-hook.ps1").read_bytes()), V0108_PS1_CRLF_SHA)
                self.assertEqual(list(cache.rglob("*.mig.*")), [])
            self.flow.installer._verify_new_postconditions(self.flow.records().descriptor, runner=self.flow.runner)

    def test_mid_migration_fault_rollback_and_interrupted_recover_only(self) -> None:
        import install_transaction_journal as journal

        caches = self._seed_pinned_caches(("0.10.5-legacy", "0.10.6-legacy"))
        pre_digests = {c: self.flow.installer.tree_digest(c) for c in caches}
        hits = {"count": 0, "limit": 2, "exc": RuntimeError}
        base_boundary = self.flow.boundary

        def counting_boundary(label: str) -> None:
            base_boundary(label)
            if label == "alias.after_bridge_migrate":
                hits["count"] += 1
                if hits["count"] == hits["limit"]:
                    raise hits["exc"]("injected mid-migration failure")

        self.flow.installer._failure_boundary = counting_boundary
        # Cross-version registry rollback runs `codex plugin add` onto old_plugin;
        # matching WindowsInstallFlowTests L710/L717, exercise multi-gen rollback +
        # registry_repaired re-restore of all 3 caches without holding destination.
        with self.assertRaisesRegex(self.flow.installer.InstallError, "restored old generation"):
            self._run_install()
        self.flow.assert_upgrade_rolled_back()
        for c, digest in pre_digests.items():
            self.assertEqual(self.flow.installer.tree_digest(c), digest)
            self.assertEqual(_sha((c / "scripts/run-hook.ps1").read_bytes()), V0107_PS1_CRLF_SHA)
            self.assertEqual(list(c.rglob("*.mig.*")), [])

        hits.update(count=0, limit=2, exc=self.win_flow.Interrupted)
        with self.assertRaises(self.win_flow.Interrupted):
            self._run_install()
        self.assertIsNotNone(journal.load_active_transaction(self.flow.kb / ".install-recovery"))

        recovered = self.flow.installer.recover_only(kb_home=self.flow.kb, codex=str(self.flow.fake_codex), runner=self.flow.runner)
        self.assertEqual(recovered["status"], "recovered_old_generation")
        self.assertTrue(self.flow.records().verify_restored_snapshot())
        self.assertIsNone(journal.load_active_transaction(self.flow.kb / ".install-recovery"))
        for c, digest in pre_digests.items():
            self.assertEqual(self.flow.installer.tree_digest(c), digest)
            self.assertEqual(_sha((c / "scripts/run-hook.ps1").read_bytes()), V0107_PS1_CRLF_SHA)
            self.assertEqual(list(c.rglob("*.mig.*")), [])

        second = self.flow.installer.recover_only(kb_home=self.flow.kb, codex=str(self.flow.fake_codex), runner=self.flow.runner)
        self.assertEqual(second["status"], "no_recovery_required")

    def test_adversarial_full_flow_rejections_deny_unpinned_pyc_and_ntfs_junction(self) -> None:
        import install_transaction_journal as journal

        caches = self._seed_pinned_caches(("0.10.6-legacy",))
        sibling = caches[1]
        cmds = len(self.flow.commands)

        with self.assertRaisesRegex(self.flow.installer.InstallError, "requires different retirement bytes"):
            self._run_install(policy="deny")
        self.assertIsNone(journal.load_active_transaction(self.flow.kb / ".install-recovery"))
        self.assertFalse(any(c[0] == str(self.flow.fake_codex) and "add" in c for c in self.flow.commands[cmds:]))

        _write(sibling / "scripts/run-hook.ps1", b"# tampered unpinned bridge\r\n")
        with self.assertRaisesRegex(self.flow.installer.InstallError, "requires different retirement bytes"):
            self._run_install(policy="strict-manifest")
        _write(sibling / "scripts/run-hook.ps1", V0107_PS1_CRLF)

        pyc = _write(sibling / "runtime/__pycache__/stale.pyc", b"\x00\x00")
        with self.assertRaisesRegex(self.flow.installer.InstallError, "requires different retirement bytes"):
            self._run_install(policy="strict-manifest")
        shutil.rmtree(pyc.parent)

        outside = self.flow.root / "outside-junction-target"
        outside.mkdir()
        _write(outside / "secret.txt", b"untouched")
        junction = sibling / "runtime/escape-junction"
        subprocess.run(["cmd", "/c", "mklink", "/J", str(junction), str(outside)], check=True, capture_output=True)
        self.addCleanup(lambda: os.rmdir(junction) if os.path.lexists(junction) else None)
        with self.assertRaisesRegex(self.flow.installer.InstallError, "reparse|symbolic link|different retirement"):
            self._run_install(policy="strict-manifest")
        self.assertEqual((outside / "secret.txt").read_bytes(), b"untouched")
        self.assertEqual(self.flow.installation, self.flow.old_registry)
        self.assertIsNone(journal.load_active_transaction(self.flow.kb / ".install-recovery"))
        self.assertFalse(any(c[0] == str(self.flow.fake_codex) and "add" in c for c in self.flow.commands[cmds:]))
