"""Capability fixtures plus actual install/read/process/protocol consumers."""
import errno
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts/kb"), str(ROOT / "scripts/release")]
import platform_runtime as platform


def facts(windows=False, **updates):
    return {"os_name": "nt" if windows else "posix", "platform": "win32" if windows else "darwin",
            "python": [3, 10], "implementation": "cpython",
            "flags": [] if windows else ["O_DIRECTORY", "O_NOFOLLOW", "O_NONBLOCK"],
            "dir_fd": not windows, "no_window": 0x08000000 if windows else None,
            "killpg": not windows, **updates}


class PlatformSelectionTests(unittest.TestCase):
    def test_mac_linux_and_windows_select_only_their_backends(self):
        for observed, backend in ((facts(), "posix"), (facts(platform="linux"), "posix"), (facts(True), "windows")):
            with self.subTest(runtime=observed):
                for operation in ("source_io", "regular_file", "process", "prediction_checkpoint", "correction_lock"):
                    selected = platform.classify(operation, facts=observed)
                    self.assertEqual(selected["status"], "available")
                    self.assertEqual(selected["backend"], backend)
                    self.assertFalse(selected["operation_verified"])
                    self.assertFalse(selected["business_authority"])

    def test_unknown_missing_interfaces_and_optional_features_remain_distinct(self):
        self.assertEqual(platform.classify("source_io", facts=facts(os_name="unknown"))["status"], "unknown")
        self.assertEqual(platform.classify("python", facts=facts(python=[3, 9]))["status"], "unavailable")
        self.assertEqual(platform.classify("source_io", facts=facts(flags=[]))["status"], "unavailable")
        self.assertEqual(platform.classify("process", facts=facts(True, no_window=None))["status"], "unavailable")
        self.assertEqual(platform.classify("unknown", facts=facts())["status"], "unknown")
        self.assertEqual(platform.classify("toml", facts=facts())["status"], "unknown")
        for operation in ("prediction_checkpoint", "correction_lock"):
            win = platform.classify(operation, facts=facts(True))
            self.assertEqual((win["status"], win["backend"], win["reason"]), ("available", "windows", "pinned_win32_backend"))
            missing = platform.classify(operation, facts=facts(flags=[]))
            self.assertEqual((missing["status"], missing["reason"]), ("unavailable", "secure_posix_interfaces_missing"))
            no_dirfd = platform.classify(operation, facts=facts(dir_fd=False))
            self.assertEqual((no_dirfd["status"], no_dirfd["reason"]), ("unavailable", "secure_posix_interfaces_missing"))
        self.assertEqual(platform.classify("sealed_projection", facts=facts(True))["status"], "unavailable")
        self.assertEqual(platform.classify("sealed_projection", facts=facts(platform="linux"))["status"], "unavailable")
        self.assertEqual(platform.classify("sealed_projection", facts=facts())["status"], "available")
        self.assertEqual(platform.classify("source_io", facts=facts(True))["status"], "available")
        for invalid in ({}, {"python": None}, {"python": [True, 10]}, facts(os_name=[]), facts(flags={}), None, 5):
            if invalid is None:
                continue  # None requests real observation, not an injected invalid shape.
            self.assertEqual(platform.classify("source_io", facts=invalid)["status"], "unknown")

    def test_process_options_follow_one_observation(self):
        for observed, expected in ((facts(), {"start_new_session": True, "creationflags": 0}),
                                   (facts(True), {"start_new_session": False, "creationflags": 0x08000000})):
            with mock.patch.object(platform, "runtime_facts", return_value=observed) as sampled:
                self.assertEqual(platform.process_options(), expected)
                sampled.assert_called_once_with()

    def test_json_preserves_unicode_on_utf8_gbk_and_text_only_streams(self):
        value = {"text": "中文路径 / 😀", "authority": False}
        for encoding in ("utf-8", "gbk", "utf-8-sig"):
            binary = io.BytesIO()
            stream = io.TextIOWrapper(binary, encoding=encoding)
            result = platform.emit_json(value, stream)
            self.assertEqual(json.loads(binary.getvalue().decode("utf-8")), value)
            self.assertEqual(result["status"], "available" if encoding == "utf-8" else "alternative")
            stream.detach()
        class TextOnly:
            encoding = "gbk"
            def __init__(self): self.raw = bytearray()
            def write(self, text): self.raw.extend(text.encode(self.encoding))
            def flush(self): pass
        stream = TextOnly()
        self.assertEqual(platform.emit_json(value, stream)["backend"], "ascii-json")
        self.assertEqual(json.loads(bytes(stream.raw).decode("utf-8")), value)

    def test_failures_are_specific_without_claiming_effects_or_retry(self):
        for winerror, expected in ((32, "occupied_path"), (206, "argument_limit"), (5, "access_denied")):
            error = OSError("private target omitted")
            error.winerror = winerror
            result = platform.classify_failure(error, "process")
            self.assertEqual(result["category"], expected)
            self.assertEqual(result["effect"], "unknown")
            self.assertFalse(result["automatic_retry"])
            self.assertNotIn("private target", json.dumps(result))
        self.assertEqual(platform.classify_failure(FileNotFoundError(errno.ENOENT, "missing"), "read")["category"], "missing_path")
        self.assertEqual(platform.classify_failure(UnicodeError(), "json")["category"], "encoding")


class PlatformConsumerTests(unittest.TestCase):
    def test_scheduler_declaration_distinguishes_native_backend_from_execution(self):
        for observed, status, backend in ((facts(), "available", "launchd"),
                (facts(True), "available", "windows-task-scheduler"), (facts(platform="linux"), "unavailable", None)):
            row = platform.classify("scheduler", facts=observed)
            self.assertEqual((row["status"], row["backend"]), (status, backend))
            self.assertFalse(row["operation_verified"])
            self.assertFalse(row["business_authority"])
        self.assertEqual(platform.classify("scheduler", facts=facts(platform=None))["status"], "unknown")

    def test_unsupported_scheduler_stops_full_install_but_core_queries_remain_available(self):
        import install_codex_plugin as installer
        import engineering_entry
        with tempfile.TemporaryDirectory() as name, \
                mock.patch.object(platform, "runtime_facts", return_value=facts(platform="linux")), \
                mock.patch.dict(os.environ, {"SULDE_LAUNCHCTL": ""}), \
                mock.patch.object(installer, "_codex_host_preflight") as host:
            root = Path(name).resolve()
            with self.assertRaisesRegex(installer.InstallError, "required_platform_capability_unavailable") as failed:
                installer.install(artifact=root / "artifact", kb_home=root / "data", codex="not-started", platform="posix")
            host.assert_not_called()
            self.assertFalse((root / "data").exists())
            self.assertEqual(failed.exception.platform_profile["required"]["scheduler"]["reason"], "linux_scheduler_not_integrated")
            query = engineering_entry.safe_evaluate("query", "describe")
            self.assertEqual(query["payload"]["platform"]["capabilities"]["source_io"]["status"], "available")
            self.assertFalse(query["payload"]["business_authority"])

    def test_explicit_controller_is_an_alternative_not_native_success(self):
        with mock.patch.object(platform, "runtime_facts", return_value=facts(platform="linux")):
            row = platform.installation_profile("posix", scheduler_override=True)
        self.assertEqual(row["status"], "available")
        self.assertEqual(row["required"]["scheduler"]["status"], "alternative")
        self.assertFalse(row["required"]["scheduler"]["operation_verified"])

    def test_foreign_install_stops_before_host_registry_or_data_creation(self):
        import install_codex_plugin as installer
        foreign = "posix" if platform.runtime_facts()["os_name"] == "nt" else "windows"
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            with mock.patch.object(installer, "_codex_host_preflight") as host:
                with self.assertRaisesRegex(installer.InstallError, "target_platform_mismatch") as failed:
                    installer.install(artifact=root / "artifact", kb_home=root / "data", codex="never-launched", platform=foreign)
            host.assert_not_called()
            self.assertEqual(failed.exception.platform_profile["status"], "unavailable")
            self.assertFalse((root / "data").exists())

    def test_actual_file_reader_preserves_bytes_and_unsupported_never_opens(self):
        import runtime_adapters
        with tempfile.TemporaryDirectory() as name:
            path = Path(name).resolve() / "source.txt"
            path.write_bytes("中文".encode())
            self.assertEqual(runtime_adapters._read_file(path, 64), "中文".encode())
            with mock.patch.object(platform, "runtime_facts", return_value=facts(flags=[])), \
                    mock.patch.object(runtime_adapters.os, "open") as opened:
                with self.assertRaises(platform.PlatformUnavailable):
                    runtime_adapters._read_file(path, 64)
            opened.assert_not_called()

    def test_actual_cli_describe_exposes_current_classification_without_root(self):
        done = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/kb/engineering_entry.py"), "query", "describe"],
                              capture_output=True, timeout=10)
        self.assertEqual(done.returncode, 0, done.stderr)
        profile = json.loads(done.stdout)["payload"]["platform"]
        self.assertEqual(profile["schema"], platform.SCHEMA)
        self.assertEqual(profile["runtime"], platform.runtime_facts())
        self.assertFalse(profile["business_authority"])

    def test_hook_output_uses_utf8_without_changing_permission_request(self):
        code = ("import json,sys; sys.path.insert(0,sys.argv[1]); "
                "from guardian_advisory import emit_context; "
                "value=json.loads(sys.stdin.buffer.read()); emit_context(value['event'],value['context'])")
        for event in ("PreToolUse", "PermissionRequest"):
            done = subprocess.run([sys.executable, "-B", "-c", code, str(ROOT / "scripts/kb")],
                input=json.dumps({"event": event, "context": "中文 😀"}, ensure_ascii=False).encode(),
                capture_output=True, timeout=10, env={**os.environ, "PYTHONIOENCODING": "gbk"})
            self.assertEqual(done.returncode, 0, done.stderr)
            if event == "PermissionRequest":
                self.assertEqual(done.stdout, b"")
            else:
                self.assertEqual(json.loads(done.stdout.decode("utf-8")), {"hookSpecificOutput": {
                    "hookEventName": event, "additionalContext": "中文 😀"}})

    def test_actual_verification_process_and_missing_capability_terminal_receipt(self):
        import verification_plan
        from engineering_contract import task_binding
        from requirement_evidence import workspace_key
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            (root / "probe.py").write_text("from pathlib import Path\nPath('marker').write_text('ran')\n", encoding="utf-8")
            binding = task_binding(project_key="fixture", workspace_key=workspace_key(root), task_id="platform",
                                   task_version="1", definition_sha256="a" * 64, caller_instance="fixture", adapter="codex")
            plan = {"schema": verification_plan.PLAN_SCHEMA, "binding": binding,
                    "argv": [sys.executable, "-B", "probe.py"], "inputs": ["probe.py"], "timeout_seconds": 5}
            code, normal = verification_plan.run_v3(plan, root=root, evidence_dir=root / "evidence")
            self.assertEqual(code, 0)
            self.assertEqual((root / "marker").read_text(), "ran")
            self.assertEqual(normal["platform"]["status"], "available")
            (root / "marker").unlink()
            missing = {**platform.runtime_facts(), "killpg": False, "no_window": None}
            with mock.patch.object(platform, "runtime_facts", return_value=missing), \
                    mock.patch.object(verification_plan.subprocess, "Popen") as spawn:
                code, failed = verification_plan.run_v3(plan, root=root, evidence_dir=root / "evidence")
            spawn.assert_not_called()
            self.assertNotEqual(code, 0)
            self.assertEqual(failed["diagnostic"], "spawn_failed")
            self.assertEqual(failed["platform_failure"]["reason"], "process_lifecycle_interfaces_missing")
            self.assertEqual(failed["platform_failure"]["effect"], "not_started")
            self.assertFalse((root / "marker").exists())
            records = list((root / "evidence").glob("*/evidence.json"))
            self.assertEqual(len(records), 2)
            self.assertEqual(sum(json.loads(p.read_bytes())["status"] == "passed" for p in records), 1)
