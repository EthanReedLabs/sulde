"""Real current-task control files; no provider, installed home or scheduler."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
from concurrent.futures import ThreadPoolExecutor
import threading

from tests.test_agent_runtime import load_runtime_module


@unittest.skipUnless(os.name == "nt", "native Windows task control files")
class WindowsAgentControlTests(unittest.TestCase):
    def setUp(self):
        self.runtime = load_runtime_module()
        import windows_secure_store as store
        from tests.windows_acl_fixture import private_directory, set_dacl
        self.store, self.private_directory, self.set_dacl = store, private_directory, set_dacl
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.temporary = Path(temporary.name).resolve()
        self.root = private_directory(self.temporary / "workspace")
        self.control = private_directory(self.temporary / "guardian-program")
        self.briefs = private_directory(self.control / "briefs")
        self.source = self.briefs / "approved.md"
        self.raw = "# Task\r\n\r\n原生冻结任务。\n".encode("utf-8")
        self.source.write_bytes(self.raw)
        self.digest = hashlib.sha256(self.raw).hexdigest()

    def read(self, path, *, static=False, digest=None):
        return self.runtime.safe_control_read(path, allowed_parent=path.parent,
            expected_sha256=self.digest if digest is None else digest, local_static_copy=static)

    def test_external_control_reads_exact_bytes_before_any_provider(self):
        payload, digest, path = self.read(self.source)
        self.assertEqual((payload, digest, path), (self.raw, self.digest, self.source))
        self.assertFalse((self.root / ".codex-agent").exists())

    def test_native_state_creation_is_private_and_idempotent(self):
        state = self.runtime.state_directory(self.root)
        self.assertEqual(state, self.root / ".codex-agent")
        directory = self.store.Directory(state)
        try:
            before = directory.private_security_stamp()
        finally:
            directory.close()
        self.assertEqual(self.runtime.state_directory(self.root), state)
        directory = self.store.Directory(state)
        try:
            self.assertEqual(directory.private_security_stamp(), before)
        finally:
            directory.close()

    def test_runtime_text_atomic_write_uses_exact_native_publication(self):
        state = self.runtime.state_directory(self.root)
        path = state / "mutable.json"
        text = "中文\r\nmutable control\n"
        self.runtime.atomic_write(path, text)
        self.assertEqual(path.read_bytes(), text.encode("utf-8"))
        self.runtime.atomic_write(path, text + "replaced\n")
        self.assertEqual(path.read_bytes(), (text + "replaced\n").encode("utf-8"))

    def test_runtime_binary_atomic_write_uses_exact_native_publication(self):
        state = self.runtime.state_directory(self.root)
        path = state / "mutable.bin"
        raw = self.raw + b"\x00\x1a"
        self.runtime.atomic_write_bytes(path, raw)
        self.assertEqual(path.read_bytes(), raw)
        self.runtime.atomic_write_bytes(path, raw + b"replacement")
        self.assertEqual(path.read_bytes(), raw + b"replacement")

    def test_runtime_atomic_write_sync_failure_is_not_success(self):
        state = self.runtime.state_directory(self.root)
        path = state / "mutable.bin"
        original = self.store.Directory.flush
        def fail(directory):
            if directory.path == state:
                raise OSError("fixture runtime publication sync failure")
            return original(directory)
        with mock.patch.object(self.store.Directory, "flush", autospec=True, side_effect=fail):
            with self.assertRaisesRegex(OSError, "fixture runtime publication sync failure"):
                self.runtime.atomic_write_bytes(path, self.raw)
        self.assertEqual(path.read_bytes(), self.raw)
        self.runtime.atomic_write_bytes(path, self.raw)
        self.assertEqual(path.read_bytes(), self.raw)

    def test_runtime_atomic_write_rejects_unsafe_target_without_repair(self):
        state = self.runtime.state_directory(self.root)
        target = state / "target.bin"
        target.write_bytes(self.raw)
        path = state / "mutable.bin"
        path.symlink_to(target)
        for _ in range(2):
            with self.assertRaises(PermissionError):
                self.runtime.atomic_write_bytes(path, b"must not replace alias")
        self.assertTrue(path.is_symlink())
        self.assertEqual(target.read_bytes(), self.raw)
        path.unlink()
        path.write_bytes(self.raw)
        self.set_dacl(path, f"D:P(A;;FA;;;{self.store.current_sid()})(A;;FR;;;WD)")
        for _ in range(2):
            with self.assertRaises(PermissionError):
                self.runtime.atomic_write_bytes(path, b"must not repair ACL")
        self.assertEqual(path.read_bytes(), self.raw)

    def test_static_publication_is_kernel_readonly_and_replayable(self):
        state = self.private_directory(self.root / ".codex-agent")
        target = self.runtime.install_static_control(state, "fixture.brief.md", self.raw, source=self.source)
        self.assertEqual(self.read(target, static=True)[0], self.raw)
        before = target.stat().st_ino
        with self.assertRaises(PermissionError):
            descriptor = os.open(target, os.O_WRONLY)
            os.close(descriptor)
        self.assertEqual(self.runtime.install_static_control(state, target.name, self.raw, source=self.source), target)
        self.assertEqual(target.stat().st_ino, before)
        self.assertEqual(target.read_bytes(), self.raw)

    def test_real_external_import_then_local_reuse_preserves_authority(self):
        brief, text, origin = self.runtime.acquire_brief(self.root, "fixture", self.source,
            expected_sha256=self.digest, control_root=self.control)
        self.assertEqual(origin, "external_import")
        self.assertEqual(text.encode("utf-8"), self.raw)
        self.assertEqual(brief.read_bytes(), self.raw)
        repeated, text, origin = self.runtime.acquire_brief(self.root, "fixture", brief,
            expected_sha256=self.digest, control_root=self.control)
        self.assertEqual((repeated, origin, text.encode("utf-8")), (brief, "local_reuse", self.raw))

    def test_external_shared_read_is_allowed_but_shared_write_is_rejected(self):
        sid = self.store.current_sid()
        self.set_dacl(self.briefs, f"D:P(A;OICI;FA;;;{sid})(A;;FR;;;WD)")
        self.set_dacl(self.source, f"D:P(A;;FA;;;{sid})(A;;FR;;;WD)")
        self.assertEqual(self.read(self.source)[0], self.raw)
        self.set_dacl(self.source, f"D:P(A;;FA;;;{sid})(A;;FW;;;WD)")
        for _ in range(2):
            with self.assertRaises(self.runtime.AgentRuntimeError):
                self.read(self.source)
        self.assertEqual(self.source.read_bytes(), self.raw)

    def test_state_rejects_existing_shared_acl_without_repair(self):
        state = self.private_directory(self.root / ".codex-agent")
        self.set_dacl(state, f"D:P(A;OICI;FA;;;{self.store.current_sid()})(A;;FR;;;WD)")
        for _ in range(2):
            with self.assertRaises(self.runtime.AgentRuntimeError):
                self.runtime.state_directory(self.root)
        self.assertEqual(list(state.iterdir()), [])

    def test_readonly_attribute_is_not_a_private_static_dacl_or_repair_license(self):
        state = self.private_directory(self.root / ".codex-agent")
        target = state / "unsealed.md"
        target.write_bytes(self.raw)
        target.chmod(0o400)
        try:
            for _ in range(2):
                with self.assertRaises(self.runtime.AgentRuntimeError):
                    self.read(target, static=True)
                # In particular, source == target must not bypass validation.
                with self.assertRaises(self.runtime.AgentRuntimeError):
                    self.runtime.install_static_control(state, target.name, self.raw, source=target)
            self.assertEqual(target.read_bytes(), self.raw)
        finally:
            target.chmod(0o600)  # owned fixture cleanup, never product ACL repair

    def test_fresh_native_peer_can_write_source_but_not_frozen_copy(self):
        state = self.runtime.state_directory(self.root)
        target = self.runtime.install_static_control(state, "frozen.md", self.raw, source=self.source)
        source = (
            "import os,sys; f=os.open(sys.argv[1],os.O_WRONLY); os.close(f)\n"
            "try: f=os.open(sys.argv[2],os.O_WRONLY)\n"
            "except PermissionError: print('source writable; static denied')\n"
            "else: os.close(f); raise SystemExit('static write unexpectedly allowed')\n"
        )
        result = subprocess.run([sys.executable, "-I", "-B", "-c", source, str(self.source), str(target)],
            capture_output=True, text=True, encoding="utf-8", timeout=5,
            creationflags=subprocess.CREATE_NO_WINDOW, errors="replace")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "source writable; static denied")
        self.assertEqual(target.read_bytes(), self.raw)

    def test_digest_bounds_and_invalid_binding_fail_before_state_creation(self):
        for digest in ("0" * 64, "A" * 64, "invalid", True):
            with self.subTest(digest=digest), self.assertRaises(self.runtime.AgentRuntimeError):
                self.read(self.source, digest=digest)
        with mock.patch.object(self.runtime, "_MAX_CONTROL_BYTES", 8):
            with self.assertRaisesRegex(self.runtime.AgentRuntimeError, "size"):
                self.read(self.source)
        self.source.write_bytes(b"")
        with self.assertRaisesRegex(self.runtime.AgentRuntimeError, "size"):
            self.read(self.source)
        self.assertFalse((self.root / ".codex-agent").exists())

    def test_direct_child_and_native_component_boundaries_are_not_normalized_away(self):
        with self.assertRaises(self.runtime.AgentRuntimeError):
            self.runtime.safe_control_read(self.source, allowed_parent=self.control,
                expected_sha256=self.digest, local_static_copy=False)
        state = self.runtime.state_directory(self.root)
        for name in ("../escape.md", "sub/file.md", "NUL", "file:stream", "trailing.", ""):
            with self.subTest(name=name), self.assertRaises(self.runtime.AgentRuntimeError):
                self.runtime.install_static_control(state, name, self.raw, source=self.source)
        self.assertEqual(list(state.iterdir()), [])
        self.assertFalse((self.root / "escape.md").exists())

    def test_leaf_and_parent_symlinks_never_redirect_control_reads(self):
        link = self.briefs / "alias.md"
        link.symlink_to(self.source)
        with self.assertRaises(self.runtime.AgentRuntimeError):
            self.read(link)
        alias = self.control / "alias"
        alias.symlink_to(self.briefs, target_is_directory=True)
        with self.assertRaises(self.runtime.AgentRuntimeError):
            self.read(alias / self.source.name)
        root_alias = self.temporary / "workspace-alias"
        root_alias.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(self.runtime.AgentRuntimeError):
            self.runtime.state_directory(root_alias)
        self.assertFalse((self.root / ".codex-agent").exists())
        self.assertEqual(self.source.read_bytes(), self.raw)

    def test_hardlinked_external_control_is_rejected_without_writing(self):
        alias = self.briefs / "hardlink.md"
        try:
            os.link(self.source, alias)
        except PermissionError as error:
            if getattr(error, "winerror", None) == 5:
                self.skipTest("MXC refuses hardlink fixture; scoped native supplement required")
            raise
        for path in (self.source, alias):
            with self.assertRaises(self.runtime.AgentRuntimeError):
                self.read(path)
            self.assertEqual(path.read_bytes(), self.raw)

    def test_in_place_content_drift_is_not_accepted(self):
        original = os.read
        changed = False
        def mutate(descriptor, count):
            nonlocal changed
            raw = original(descriptor, count)
            if raw and not changed:
                changed = True
                self.source.write_bytes(self.raw + b"drift")
            return raw
        with mock.patch.object(os, "read", side_effect=mutate):
            with self.assertRaisesRegex(self.runtime.AgentRuntimeError, "changed"):
                self.read(self.source)
        self.assertTrue(changed)

    def test_valid_file_acl_drift_is_not_accepted_as_same_control(self):
        original = os.read
        changed = False
        def mutate(descriptor, count):
            nonlocal changed
            raw = original(descriptor, count)
            if raw and not changed:
                changed = True
                self.set_dacl(self.source, f"D:P(A;;FR;;;{self.store.current_sid()})")
            return raw
        with mock.patch.object(os, "read", side_effect=mutate):
            with self.assertRaisesRegex(self.runtime.AgentRuntimeError, "changed"):
                self.read(self.source)
        self.assertTrue(changed)
        self.assertEqual(self.source.read_bytes(), self.raw)

    def test_parent_acl_drift_is_not_accepted_as_same_control(self):
        original = os.read
        changed = False
        def mutate(descriptor, count):
            nonlocal changed
            raw = original(descriptor, count)
            if raw and not changed:
                changed = True
                self.set_dacl(self.briefs,
                    f"D:P(A;OICI;FA;;;{self.store.current_sid()})(A;;FR;;;BA)")
            return raw
        with mock.patch.object(os, "read", side_effect=mutate):
            with self.assertRaisesRegex(self.runtime.AgentRuntimeError, "parent.*changed"):
                self.read(self.source)
        self.assertTrue(changed)

    def test_handles_pin_leaf_and_parent_and_release_after_digest_failure(self):
        original = os.read
        attempted = False
        def probe(descriptor, count):
            nonlocal attempted
            if not attempted:
                attempted = True
                with self.assertRaises(PermissionError):
                    self.source.rename(self.briefs / "moved.md")
                with self.assertRaises(PermissionError):
                    self.briefs.rename(self.control / "moved-briefs")
            return original(descriptor, count)
        with mock.patch.object(os, "read", side_effect=probe):
            with self.assertRaisesRegex(self.runtime.AgentRuntimeError, "SHA-256"):
                self.read(self.source, digest="0" * 64)
        self.assertTrue(attempted)
        moved = self.briefs / "moved.md"
        self.source.rename(moved)
        moved.rename(self.source)
        self.briefs.rename(self.control / "released-briefs")

    def test_changed_static_payload_never_overwrites_a_winner(self):
        state = self.runtime.state_directory(self.root)
        target = self.runtime.install_static_control(state, "frozen.md", self.raw, source=self.source)
        before = target.stat().st_ino, target.read_bytes()
        with self.assertRaises(self.runtime.AgentRuntimeError):
            self.runtime.install_static_control(state, target.name, b"different", source=self.source)
        self.assertEqual((target.stat().st_ino, target.read_bytes()), before)
        self.assertEqual([path.name for path in state.iterdir()], [target.name])

    def test_static_is_sealed_before_visibility_and_seal_failure_leaves_no_final(self):
        state = self.runtime.state_directory(self.root)
        target = state / "frozen.md"
        original = self.store._seal_new_readonly
        def seal(handle):
            self.assertFalse(target.exists())
            original(handle)
            self.store._validate_security(handle, directory=False, readonly=True)
        with mock.patch.object(self.store, "_seal_new_readonly", side_effect=seal) as observed:
            self.runtime.install_static_control(state, target.name, self.raw, source=self.source)
        self.assertEqual(observed.call_count, 1)
        with mock.patch.object(self.store, "_set_security", return_value=5):
            with self.assertRaises(self.runtime.AgentRuntimeError):
                self.runtime.install_static_control(state, "failed.md", self.raw, source=self.source)
        self.assertEqual([path.name for path in state.iterdir()], [target.name])
        self.assertEqual(target.read_bytes(), self.raw)

    def test_visible_static_after_failed_flush_is_not_acknowledged_without_resync(self):
        state = self.runtime.state_directory(self.root)
        target = state / "frozen.md"
        with mock.patch.object(self.store.Directory, "flush", side_effect=OSError("fixture directory sync")):
            for _ in range(2):
                with self.assertRaisesRegex(self.runtime.AgentRuntimeError, "fixture directory sync"):
                    self.runtime.install_static_control(state, target.name, self.raw, source=self.source)
                self.assertEqual(self.read(target, static=True)[0], self.raw)
        before = target.stat().st_ino
        self.assertEqual(self.runtime.install_static_control(state, target.name, self.raw, source=self.source), target)
        self.assertEqual(target.stat().st_ino, before)
        self.assertEqual([path.name for path in state.iterdir()], [target.name])

    def test_visible_state_after_failed_flush_also_requires_resync(self):
        with mock.patch.object(self.store.Directory, "flush", side_effect=OSError("fixture directory sync")):
            for _ in range(2):
                with self.assertRaisesRegex(self.runtime.AgentRuntimeError, "fixture directory sync"):
                    self.runtime.state_directory(self.root)
        self.assertEqual(self.runtime.state_directory(self.root), self.root / ".codex-agent")

    def test_concurrent_publication_is_no_clobber_and_explicit_replay_is_safe(self):
        state = self.runtime.state_directory(self.root)
        barrier = threading.Barrier(2, timeout=5)
        original = self.store._move
        def move(*args):
            barrier.wait()
            return original(*args)
        def install(payload):
            try:
                path = self.runtime.install_static_control(state, "frozen.md", payload, source=self.source)
                return path.read_bytes(), None
            except self.runtime.AgentRuntimeError as error:
                return None, error
        payloads = [self.raw, self.raw + b"different"]
        with mock.patch.object(self.store, "_move", side_effect=move):
            with ThreadPoolExecutor(max_workers=2) as executor:
                results = list(executor.map(install, payloads))
        self.assertEqual(sum(error is None for _, error in results), 1, results)
        target = state / "frozen.md"
        winner = target.read_bytes()
        self.assertIn(winner, payloads)
        self.assertEqual(self.runtime.install_static_control(state, target.name, winner, source=self.source), target)
        self.assertEqual([path.name for path in state.iterdir()], [target.name])

    def test_task_and_binding_freeze_then_native_local_reuse(self):
        (self.root / "base.txt").write_bytes(b"base\n")
        task_parent = self.private_directory(self.control / "task-definitions")
        task = {"schema": self.runtime.TASK_V1_SCHEMA, "task_id": "T04", "title": "Fixture",
            "owner": "test-runtime", "capability_tier": "light", "base_commit": "fixture",
            "depends_on": [], "supersedes": [], "owned_paths": ["base.txt"], "requirements": [],
            "acceptance": ["fixture verification"], "evidence_gates": {"implemented": ["task_report"],
                "task_verified": ["targeted_tests"], "integrated": ["integration_tests"],
                "system_verified": ["system_tests"]}}
        task_source = task_parent / "T04.json"
        task_raw = json.dumps(task, ensure_ascii=False, sort_keys=True).encode("utf-8") + b"\n"
        task_source.write_bytes(task_raw)
        args = SimpleNamespace(owned_path=[], task_definition=task_source,
            task_definition_sha256=hashlib.sha256(task_raw).hexdigest(), task_id="T04")
        payload, parsed, owned, origin, _ = self.runtime.read_task_authority(
            args, self.root, self.control, brief_origin="external_import", test_mode=True)
        self.assertTrue(origin.startswith("external_import:"))
        state = self.runtime.state_directory(self.root)
        local = self.runtime.install_static_control(state, "fixture.task.json", payload, source=task_source)
        binding = self.runtime.execution_binding_envelope(task_payload=payload, task=parsed,
            brief_relative_path="briefs/approved.md", brief_sha256=self.digest,
            root=self.root, owned_paths=owned, test_mode=True)
        binding_raw, binding_digest = self.runtime.execution_binding_artifact(binding)
        frozen = self.runtime.install_static_control(state, "fixture.task-binding.json", binding_raw,
            source=self.source)
        readback = self.read(frozen, static=True, digest=hashlib.sha256(binding_raw).hexdigest())[0]
        self.assertEqual(self.runtime.validate_execution_binding(readback, expected=binding), binding_digest)
        args.task_definition = local
        repeated = self.runtime.read_task_authority(args, self.root, self.control,
            brief_origin="local_reuse", test_mode=True)
        self.assertEqual(repeated[:3], (payload, parsed, owned))
        self.assertTrue(repeated[3].startswith("local_reuse:"))

    def test_coordinator_root_uses_real_acl_not_posix_mode(self):
        self.assertEqual(self.runtime.coordinator_control_root(self.root, self.control, test_mode=True),
                         self.control)
        self.set_dacl(self.control, f"D:P(A;OICI;FA;;;{self.store.current_sid()})(A;;FW;;;WD)")
        for _ in range(2):
            with self.assertRaises(self.runtime.AgentRuntimeError):
                self.runtime.coordinator_control_root(self.root, self.control, test_mode=True)

    def test_binding_directory_identity_is_real_native_and_refuses_aliases(self):
        directory = self.store.Directory(self.root)
        try:
            volume, index = directory.identity
        finally:
            directory.close()
        before = self.runtime._worktree_identity(self.root)
        self.assertEqual(before, {"path": str(self.root), "device": volume, "inode": index})
        alias = self.temporary / "alias-workspace"
        alias.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(self.runtime.AgentRuntimeError):
            self.runtime._worktree_identity(alias)
        self.root.rename(self.temporary / "previous-workspace")
        self.private_directory(self.root)
        after = self.runtime._worktree_identity(self.root)
        self.assertEqual(before["path"], after["path"])
        self.assertNotEqual(before["inode"], after["inode"])

    def test_production_git_control_source_authentication_is_retained(self):
        def git(root, *args):
            result = subprocess.run(["git", "-C", str(root), *args], capture_output=True,
                text=True, encoding="utf-8", timeout=10, creationflags=subprocess.CREATE_NO_WINDOW, errors="replace")
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.strip()
        git(self.temporary, "init", "-q")
        (self.temporary / "fixture.txt").write_bytes(b"fixture\n")
        git(self.temporary, "add", "fixture.txt")
        git(self.temporary, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.com",
            "-c", "core.hooksPath=" + str(self.temporary / "absent-hooks"), "commit", "-qm", "fixture")
        self.assertEqual(self.runtime.coordinator_control_root(self.root, self.control, test_mode=False),
                         self.control)
        identity = self.runtime._git_common_directory_identity(self.root, test_mode=False)
        self.assertEqual(identity, self.runtime._opened_directory_identity(self.temporary / ".git", label="fixture"))
        foreign = self.private_directory(self.temporary / "foreign-repo")
        git(foreign, "init", "-q")
        foreign_control = self.private_directory(foreign / "guardian-program")
        with self.assertRaisesRegex(self.runtime.AgentRuntimeError, "Git source"):
            self.runtime.coordinator_control_root(self.root, foreign_control, test_mode=False)

    def test_readonly_publication_flag_cannot_be_combined_with_replace(self):
        state = self.runtime.state_directory(self.root)
        target = self.runtime.install_static_control(state, "frozen.md", self.raw, source=self.source)
        directory = self.store.Directory(state)
        try:
            with self.assertRaises(PermissionError):
                directory.publish(target.name, b"changed", replace=True, readonly=True)
        finally:
            directory.close()
        self.assertEqual(self.read(target, static=True)[0], self.raw)


if __name__ == "__main__":
    unittest.main()
