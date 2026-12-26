"""Tests for standalone read-only legacy ledger inspection and advisory-v1 CLI retirement."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "kb"))

import legacy_ledger_inspect as inspect_mod  # noqa: E402

CLI = ROOT / "scripts" / "kb" / "intent-guardian.py"
RETIRED_SAMPLE = (
    "create",
    "activate",
    "pause",
    "resume",
    "approve-proposal",
    "apply-proposal",
    "prepare-proposal",
    "native-decision",
    "approve-event",
    "rebind-workspace",
    "retire-workspace",
    "resolve-intervention",
    "ack-intervention",
    "report",
    "inventory",
    "propose",
    "review-proposal",
    "decide-proposal",
    "show",
)


def _tree_snapshot(root: Path) -> dict[str, tuple[str, int]]:
    if not root.exists():
        return {}
    result: dict[str, tuple[str, int]] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        info = os.lstat(path)
        if path.is_symlink():
            result[rel] = ("symlink:" + os.readlink(path), info.st_mtime_ns)
        elif path.is_file():
            result[rel] = (
                hashlib.sha256(path.read_bytes()).hexdigest(),
                info.st_mtime_ns,
            )
        elif path.is_dir():
            result[rel] = ("dir", info.st_mtime_ns)
    return result


class LegacyLedgerInspectTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="sulde-legacy-inspect-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "kb-home"
        self.home.mkdir()
        self.workspaces_dir = self.home / "intent" / "workspaces"
        self.sessions_dir = self.home / "intent" / "sessions"
        self.workspaces_dir.mkdir(parents=True)
        self.sessions_dir.mkdir(parents=True)

    def _populate_valid_ledgers(self) -> None:
        (self.workspaces_dir / "ws-alpha.active.json").write_text(
            json.dumps(
                {
                    "schema": "sulde-intent-contract-v1",
                    "intent_id": "secret-project-alpha",
                    "objective": "TOP_SECRET_PROMPT_ALPHA sk-live-999999999",
                    "created_at": "2026-08-01T10:00:00Z",
                    "updated_at": "2026-08-02T12:30:00Z",
                }
            ),
            encoding="utf-8",
        )
        (self.workspaces_dir / "ws-alpha.interventions.jsonl").write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "schema": "sulde-intervention-event-v2",
                            "ts": "2026-08-02T13:00:00Z",
                            "detail": "SECRET_INTERVENTION_DETAIL_XYZ",
                        }
                    ),
                    json.dumps(
                        {
                            "schema": "sulde-intervention-event-v2",
                            "at": "2026-08-03T08:15:00Z",
                            "resolved_at": "2026-08-03T09:00:00+00:00",
                            "evidence": "PRIVATE_TOKEN_ghp_abcdef123456",
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        (self.sessions_dir / "sess-beta.approvals.jsonl").write_text(
            json.dumps(
                {
                    "schema": "sulde-approval-pair-event-v2",
                    "decided_at": "2026-08-04T15:45:00Z",
                    "prompt": "SENSITIVE_USER_PROMPT_BETA",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        (self.sessions_dir / "sess-beta.corrections.jsonl").write_text(
            json.dumps(
                {
                    "schema": "sulde-correction-intervention-event-v2",
                    "recorded_at": "2026-08-05T18:20:00Z",
                    "message": "CONFIDENTIAL_CORRECTION_MESSAGE",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        # Unrelated non-ledger file should be ignored cleanly.
        (self.workspaces_dir / "notes.txt").write_text("ignored\n", encoding="utf-8")

    def test_valid_ledgers_and_read_only_immutability(self) -> None:
        self._populate_valid_ledgers()
        before = _tree_snapshot(self.home)

        summary = inspect_mod.inspect_summary(self.home)
        after = _tree_snapshot(self.home)

        self.assertEqual(before, after)
        self.assertEqual(summary["schema"], inspect_mod.INSPECT_SCHEMA)
        self.assertTrue(summary["intent_dir_exists"])
        self.assertTrue(summary["redacted"])
        self.assertEqual(summary["totals"]["files_scanned"], 4)
        self.assertEqual(summary["totals"]["files_readable"], 4)
        self.assertEqual(summary["totals"]["files_unreadable"], 0)
        self.assertEqual(summary["totals"]["records_total"], 5)
        self.assertEqual(summary["totals"]["unreadable_rows"], 0)
        self.assertEqual(summary["scopes"]["workspaces"]["records"], 3)
        self.assertEqual(summary["scopes"]["sessions"]["records"], 2)
        self.assertEqual(
            summary["by_ledger_type"],
            {"active": 1, "interventions": 2, "approvals": 1, "corrections": 1},
        )
        self.assertEqual(summary["timestamps"]["earliest"], "2026-08-01T10:00:00+00:00")
        self.assertEqual(summary["timestamps"]["latest"], "2026-08-05T18:20:00+00:00")
        self.assertEqual(
            summary["schemas"],
            {
                "sulde-approval-pair-event-v2": 1,
                "sulde-correction-intervention-event-v2": 1,
                "sulde-intent-contract-v1": 1,
                "sulde-intervention-event-v2": 2,
            },
        )

        serialized = json.dumps(summary, ensure_ascii=False)
        for secret in (
            "TOP_SECRET_PROMPT_ALPHA",
            "sk-live-999999999",
            "SECRET_INTERVENTION_DETAIL_XYZ",
            "PRIVATE_TOKEN_ghp_abcdef123456",
            "SENSITIVE_USER_PROMPT_BETA",
            "CONFIDENTIAL_CORRECTION_MESSAGE",
            "ws-alpha",
            "sess-beta",
            "secret-project-alpha",
        ):
            self.assertNotIn(secret, serialized)

    def test_missing_intent_directory_is_non_mutating(self) -> None:
        empty_home = self.root / "never-created-home"
        summary = inspect_mod.inspect_summary(empty_home)
        self.assertFalse(empty_home.exists())
        self.assertFalse(summary["intent_dir_exists"])
        self.assertEqual(summary["totals"]["files_scanned"], 0)
        self.assertEqual(summary["totals"]["records_total"], 0)
        self.assertEqual(summary["unreadable_files"], [])
        self.assertEqual(summary["unreadable_rows"], [])

    def test_corrupted_jsonl_and_invalid_active_json_reported_cleanly(self) -> None:
        (self.workspaces_dir / "bad.active.json").write_text("{truncated", encoding="utf-8")
        (self.workspaces_dir / "mixed.interventions.jsonl").write_bytes(
            b'{"schema":"sulde-intervention-event-v1","ts":"2026-08-01T00:00:00Z"}\n'
            b'not-json-RAW_SECRET_LINE\n'
            b'[1, 2, 3]\n'
            b'\xff\xfe\xfd\n'
            b'{"schema":"sulde-intervention-event-v1","ts":"2026-08-02T00:00:00Z"}\n'
        )
        before = _tree_snapshot(self.home)
        summary = inspect_mod.inspect_summary(self.home)

        self.assertEqual(before, _tree_snapshot(self.home))
        self.assertEqual(summary["totals"]["files_scanned"], 2)
        self.assertEqual(summary["totals"]["files_readable"], 1)
        self.assertEqual(summary["totals"]["files_unreadable"], 1)
        self.assertEqual(summary["totals"]["records_total"], 2)
        self.assertEqual(summary["totals"]["unreadable_rows"], 3)
        self.assertEqual(summary["unreadable_files"][0]["reason"], "invalid_json")
        self.assertEqual(
            [row["reason"] for row in summary["unreadable_rows"]],
            ["invalid_json", "row_not_object", "invalid_utf8"],
        )
        self.assertEqual([row["line_number"] for row in summary["unreadable_rows"]], [2, 3, 4])
        self.assertNotIn("RAW_SECRET_LINE", json.dumps(summary))

    def test_symlink_file_and_symlink_dir_are_rejected(self) -> None:
        outside = self.root / "outside.json"
        outside.write_text('{"schema":"sulde-intent-contract-v1"}\n', encoding="utf-8")
        os.symlink(outside, self.workspaces_dir / "linked.active.json")
        os.rmdir(self.sessions_dir)
        outside_dir = self.root / "outside-sessions"
        outside_dir.mkdir()
        (outside_dir / "s.approvals.jsonl").write_text('{"schema":"sulde-approval-pair-event-v1"}\n', encoding="utf-8")
        os.symlink(outside_dir, self.sessions_dir)

        summary = inspect_mod.inspect_summary(self.home)
        reasons = {row["reason"] for row in summary["unreadable_files"]}
        self.assertEqual(reasons, {"symlink_rejected"})
        self.assertEqual(summary["totals"]["files_readable"], 0)
        self.assertEqual(summary["totals"]["records_total"], 0)

    def test_oversized_file_is_rejected_at_4_mib_limit(self) -> None:
        oversized = self.workspaces_dir / "huge.interventions.jsonl"
        oversized.write_bytes(b"a" * (inspect_mod.MAX_FILE_BYTES + 1))

        summary = inspect_mod.inspect_summary(self.home)
        self.assertEqual(summary["totals"]["files_scanned"], 1)
        self.assertEqual(summary["totals"]["files_readable"], 0)
        self.assertEqual(summary["totals"]["files_unreadable"], 1)
        self.assertEqual(summary["unreadable_files"][0]["reason"], "exceeds_max_bytes")
        self.assertEqual(
            summary["unreadable_files"][0]["size_bytes"],
            inspect_mod.MAX_FILE_BYTES + 1,
        )

    @unittest.skipIf(os.name == "nt", "POSIX FIFO test")
    def test_fifo_is_rejected_without_blocking(self) -> None:
        os.mkfifo(self.workspaces_dir / "pipe.approvals.jsonl")
        started = time.monotonic()
        summary = inspect_mod.inspect_summary(self.home)
        elapsed = time.monotonic() - started

        self.assertLess(elapsed, 2.0)
        self.assertEqual(summary["totals"]["files_unreadable"], 1)
        self.assertEqual(summary["unreadable_files"][0]["reason"], "not_regular_file")

    def test_redacted_export_atomic_and_safe_target_checks(self) -> None:
        self._populate_valid_ledgers()
        before = _tree_snapshot(self.home)
        output = self.root / "exports" / "legacy-summary.json"

        exported = inspect_mod.export_redacted(self.home, output)
        self.assertEqual(before, _tree_snapshot(self.home))
        self.assertTrue(output.is_file())
        loaded = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(loaded, exported)
        self.assertEqual(loaded["schema"], inspect_mod.EXPORT_SCHEMA)
        self.assertTrue(loaded["redacted"])
        self.assertEqual(loaded["totals"]["records_total"], 5)
        raw_export = output.read_text(encoding="utf-8")
        self.assertNotIn("TOP_SECRET_PROMPT_ALPHA", raw_export)
        self.assertNotIn(str(self.home), raw_export)

        # Refuses overwriting existing file unless overwrite=True.
        with self.assertRaises(inspect_mod.LegacyInspectError):
            inspect_mod.export_redacted(self.home, output)
        self.assertEqual(json.loads(output.read_text(encoding="utf-8")), exported)

        # Explicit overwrite succeeds.
        replaced = inspect_mod.export_redacted(self.home, output, overwrite=True)
        self.assertEqual(replaced["totals"]["records_total"], 5)

        # Refuses symlink output path and symlink output directory.
        link_file = self.root / "exports" / "link.json"
        os.symlink(output, link_file)
        with self.assertRaises(inspect_mod.LegacyInspectError):
            inspect_mod.export_redacted(self.home, link_file, overwrite=True)

        link_dir = self.root / "linked-exports"
        os.symlink(output.parent, link_dir)
        with self.assertRaises(inspect_mod.LegacyInspectError):
            inspect_mod.export_redacted(self.home, link_dir / "nested.json")

    def test_cli_legacy_inspect_and_export(self) -> None:
        self._populate_valid_ledgers()
        before = _tree_snapshot(self.home)
        export_path = self.root / "cli-export.json"

        result = subprocess.run(
            [
                sys.executable,
                "-B",
                str(CLI),
                "legacy-inspect",
                "--home",
                str(self.home),
                "--json",
                "--export",
                str(export_path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(before, _tree_snapshot(self.home))
        payload = json.loads(result.stdout)
        self.assertEqual(payload["schema"], inspect_mod.EXPORT_SCHEMA)
        self.assertEqual(json.loads(export_path.read_text(encoding="utf-8")), payload)

        # Re-running without --overwrite fails with exit code 2.
        second = subprocess.run(
            [
                sys.executable,
                "-B",
                str(CLI),
                "legacy-inspect",
                "--home",
                str(self.home),
                "--export",
                str(export_path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
        self.assertEqual(second.returncode, 2)
        self.assertIn("exists", second.stderr)

    def test_retired_subcommands_exit_2_without_touching_disk(self) -> None:
        untouched_home = self.root / "must-not-be-created"
        env = {
            **os.environ,
            "SULDE_KB_HOME": str(untouched_home),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        for subcommand in RETIRED_SAMPLE:
            with self.subTest(subcommand=subcommand):
                result = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        str(CLI),
                        subcommand,
                        "--home",
                        str(untouched_home),
                        "--unknown-legacy-flag",
                    ],
                    env=env,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=15,
                    check=False,
                )
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("advisory-v1", result.stderr)
                self.assertIn("legacy-inspect", result.stderr)
                self.assertIn(subcommand, result.stderr)
                self.assertFalse(untouched_home.exists())


if __name__ == "__main__":
    unittest.main()
