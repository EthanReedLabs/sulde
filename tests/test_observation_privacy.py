"""Tests for observation privacy modes and one-shot redacted export control."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT_DIR = ROOT / "scripts" / "kb"
sys.path.insert(0, str(SCRIPT_DIR))

from event_observer import collect_snapshot, status_projection  # noqa: E402
from observation_privacy import (  # noqa: E402
    ObservationPrivacyError,
    export_advisory,
    export_approved,
    export_proposal_path,
    load_policy,
    policy_path,
    prepare_advisory_export,
    prepare_export,
    privacy_envelope,
    set_mode,
)


NOW = "2026-08-15T10:00:00+08:00"


def write_jsonl(path: Path, *rows: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8",
    )


class ObservationPrivacyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.home = self.root / "kb"
        self.workspace = self.root / "workspace"
        self.home.mkdir()
        self.workspace.mkdir()

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def seed_event(self, *, message: str = "private diagnostic text") -> Path:
        path = self.home / "notify-log.jsonl"
        write_jsonl(
            path,
            {
                "ts": NOW,
                "message": message,
                "cwd": str(self.workspace / "private-customer"),
            },
        )
        return path

    def prepare(self, destination: Path) -> tuple[dict, dict]:
        snapshot = collect_snapshot(
            self.home,
            workspaces=[self.workspace],
            include_events=True,
        )
        card = prepare_export(
            self.home,
            output=destination,
            snapshot=snapshot,
            workspaces=[self.workspace],
        )
        return snapshot, card

    def run_cli(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                "-B",
                str(SCRIPT_DIR / "event-observer.py"),
                *arguments,
                "--home",
                str(self.home),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )

    def test_default_local_policy_is_enabled_but_never_export_authority(self) -> None:
        policy = load_policy(self.home)
        envelope = privacy_envelope(policy)
        self.assertEqual(envelope["mode"], "local")
        self.assertTrue(envelope["observationEnabled"])
        self.assertFalse(envelope["portableExportEnabled"])
        self.assertTrue(envelope["portableExportRequiresExplicitProposal"])
        self.assertFalse(envelope["authoritativeLogsAffected"])

        self.seed_event()
        snapshot = collect_snapshot(self.home)
        self.assertEqual(snapshot["privacy"]["mode"], "local")
        self.assertEqual(snapshot["summary"]["events_total"], 1)

    def test_disabled_mode_never_reads_sources_or_writes_projection_cache(self) -> None:
        source = self.seed_event(message="must remain unread")
        before = source.read_bytes()
        collect_snapshot(self.home)
        self.assertTrue((self.home / "projections/event-observer-v1.json").is_file())
        set_mode(self.home, "disabled")

        snapshot = collect_snapshot(self.home)
        status = status_projection(self.home)

        self.assertEqual(snapshot["privacy"]["mode"], "disabled")
        self.assertFalse(snapshot["privacy"]["observationEnabled"])
        self.assertIsNone(snapshot["summary"]["contract_healthy"])
        self.assertIsNone(snapshot["summary"]["events_total"])
        self.assertEqual(snapshot["events"], [])
        self.assertEqual(snapshot["sources"], [])
        self.assertEqual(snapshot["projectionCache"]["status"], "privacy_disabled")
        self.assertFalse((self.home / "projections/event-observer-v1.json").exists())
        self.assertEqual(source.read_bytes(), before)
        self.assertFalse(status["event_observation_enabled"])
        self.assertTrue(status["event_observation_privacy_healthy"])
        self.assertIsNone(status["event_contract_violations"])

        set_mode(self.home, "local")
        restored = collect_snapshot(self.home)
        self.assertEqual(restored["summary"]["events_total"], 1)

    def test_malformed_policy_fails_closed_without_claiming_a_healthy_zero(self) -> None:
        self.seed_event()
        path = policy_path(self.home)
        path.parent.mkdir(parents=True)
        path.write_text('{"schema":"future-policy","mode":"local"}\n', encoding="utf-8")

        snapshot = collect_snapshot(self.home)
        status = status_projection(self.home)

        self.assertFalse(snapshot["privacy"]["policyHealthy"])
        self.assertFalse(snapshot["privacy"]["observationEnabled"])
        self.assertIsNone(snapshot["summary"]["contract_violations"])
        self.assertFalse(status["event_observation_privacy_healthy"])

    @unittest.skipIf(os.name == "nt", "symlink creation requires extra Windows privileges")
    def test_policy_symlink_fails_closed_without_following_external_content(self) -> None:
        outside = self.root / "outside-policy.json"
        outside.write_text(
            json.dumps(
                {
                    "schema": "sulde-observation-privacy-policy-v1",
                    "mode": "local",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        path = policy_path(self.home)
        path.parent.mkdir(parents=True)
        path.symlink_to(outside)

        snapshot = collect_snapshot(self.home)

        self.assertFalse(snapshot["privacy"]["policyHealthy"])
        self.assertFalse(snapshot["privacy"]["observationEnabled"])
        self.assertEqual(outside.read_text(encoding="utf-8").count("\n"), 1)

    def test_local_mode_refuses_to_prepare_a_portable_export(self) -> None:
        self.seed_event()
        snapshot = collect_snapshot(self.home, include_events=True)
        with self.assertRaisesRegex(ObservationPrivacyError, "approved-export"):
            prepare_export(
                self.home,
                output=self.root / "events.json",
                snapshot=snapshot,
            )

    def test_empty_approved_export_does_not_create_a_proposal_or_output(self) -> None:
        set_mode(self.home, "approved-export")
        destination = self.root / "empty.json"
        snapshot = collect_snapshot(self.home, include_events=True)
        with self.assertRaisesRegex(ObservationPrivacyError, "no matching"):
            prepare_export(
                self.home,
                output=destination,
                snapshot=snapshot,
            )
        self.assertFalse(destination.exists())

    def test_approved_export_publishes_one_exact_frozen_redacted_cut(self) -> None:
        source = self.seed_event()
        set_mode(self.home, "approved-export")
        destination = self.root / "approved-events.json"

        snapshot, card = self.prepare(destination)

        self.assertFalse(destination.exists())
        self.assertEqual(card["decisionSurface"]["type"], "agent-options-card")
        self.assertFalse(card["decisionSurface"]["humanApprovalObserved"])
        self.assertIn("已经脱敏", card["contains"])
        self.assertIn("隐藏思维", card["excludes"])
        self.assertGreater(card["dataCut"]["returnedEvents"], 0)
        proposal = json.loads(
            export_proposal_path(self.home, card["proposalDigest"]).read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(
            proposal["frozenSnapshot"]["sourceRevision"],
            snapshot["sourceRevision"],
        )
        self.assertNotIn("private diagnostic text", json.dumps(proposal, ensure_ascii=False))
        if os.name != "nt":
            self.assertEqual(
                stat.S_IMODE(
                    export_proposal_path(
                        self.home, card["proposalDigest"]
                    ).stat().st_mode
                ),
                0o600,
            )

        # Appending new log data after preparing does not alter the frozen cut.
        write_jsonl(
            source,
            {
                "ts": "2026-08-15T10:01:00+08:00",
                "message": "post prepare private message",
                "cwd": str(self.workspace),
            },
        )

        result = export_approved(self.home, None, card["proposalDigest"])

        self.assertEqual(result["status"], "completed")
        self.assertTrue(destination.is_file())
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o600)
        exported = json.loads(destination.read_text(encoding="utf-8"))
        self.assertEqual(exported["schema"], "sulde-observation-export-v1")
        self.assertEqual(exported["sourceRevision"], snapshot["sourceRevision"])
        self.assertEqual(len(exported["events"]), card["dataCut"]["returnedEvents"])
        self.assertTrue(exported["privacy"]["oneShotProposalConsumed"])
        self.assertFalse(exported["privacy"]["networkTransmissionAuthorized"])
        rendered = json.dumps(exported, ensure_ascii=False)
        self.assertNotIn("private diagnostic text", rendered)
        self.assertNotIn("post prepare private message", rendered)
        self.assertNotIn(str(self.workspace), rendered)
        with self.assertRaisesRegex(ObservationPrivacyError, "already consumed"):
            export_approved(self.home, None, card["proposalDigest"])

    def test_destination_race_never_overwrites_and_consumes_one_shot_proposal(self) -> None:
        self.seed_event()
        set_mode(self.home, "approved-export")
        destination = self.root / "raced-events.json"
        _snapshot, card = self.prepare(destination)
        destination.write_text("human-owned\n", encoding="utf-8")

        with self.assertRaisesRegex(ObservationPrivacyError, "proposal was consumed"):
            export_approved(self.home, None, card["proposalDigest"])

        self.assertEqual(destination.read_text(encoding="utf-8"), "human-owned\n")
        self.assertFalse(
            export_proposal_path(self.home, card["proposalDigest"]).exists()
        )
        with self.assertRaisesRegex(ObservationPrivacyError, "already consumed"):
            export_approved(self.home, None, card["proposalDigest"])

    def test_cli_route_closes_mode_prepare_and_export(self) -> None:
        self.seed_event()
        configured = self.run_cli("set-privacy", "--mode", "approved-export")
        self.assertEqual(configured.returncode, 0, configured.stderr)
        self.assertEqual(json.loads(configured.stdout)["mode"], "approved-export")
        destination = self.root / "cli-events.json"
        prepared = self.run_cli(
            "prepare-export",
            "--output",
            str(destination),
            "--workspace",
            str(self.workspace),
        )
        self.assertEqual(prepared.returncode, 0, prepared.stderr)
        card = json.loads(prepared.stdout)
        self.assertEqual(card["decisionSurface"]["type"], "agent-options-card")
        self.assertFalse(card["decisionSurface"]["humanApprovalObserved"])

        exported = self.run_cli("export", "--proposal", card["proposalDigest"])
        self.assertEqual(exported.returncode, 0, exported.stderr)
        self.assertEqual(json.loads(exported.stdout)["status"], "completed")
        self.assertEqual(
            json.loads(destination.read_text(encoding="utf-8"))["schema"],
            "sulde-observation-export-v1",
        )

    def test_advisory_helpers_work_without_contract_path(self) -> None:
        self.seed_event()
        set_mode(self.home, "approved-export")
        destination = self.root / "advisory-events.json"
        snapshot = collect_snapshot(self.home, include_events=True)
        card = prepare_advisory_export(self.home, None, output=destination, snapshot=snapshot)
        result = export_advisory(self.home, None, card["proposalDigest"])
        self.assertEqual(result["status"], "completed")
        self.assertTrue(destination.is_file())

    def test_cli_verify_reports_disabled_as_unavailable_not_healthy(self) -> None:
        set_mode(self.home, "disabled")
        completed = self.run_cli("verify")
        self.assertEqual(completed.returncode, 3, completed.stderr)
        payload = json.loads(completed.stdout)
        self.assertEqual(payload["privacy"]["mode"], "disabled")
        self.assertIsNone(payload["summary"]["contract_healthy"])

    def test_disabling_purges_derived_payloads_without_touching_authoritative_logs(self) -> None:
        source = self.seed_event()
        before = source.read_bytes()
        set_mode(self.home, "approved-export")
        _snapshot, card = self.prepare(self.root / "never-exported.json")
        proposal_path = export_proposal_path(self.home, card["proposalDigest"])
        self.assertTrue(proposal_path.is_file())

        policy = set_mode(self.home, "disabled")

        self.assertEqual(policy["cleanup"]["status"], "completed")
        self.assertGreaterEqual(policy["cleanup"]["derivedFilesRemoved"], 1)
        self.assertEqual(policy["cleanup"]["authoritativeLogsRemoved"], 0)
        self.assertEqual(policy["cleanup"]["externalExportsRemoved"], 0)
        self.assertFalse(proposal_path.exists())
        self.assertEqual(source.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
