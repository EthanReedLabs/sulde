"""Real rollout schema, isolated files and issue store; no model requests.

Shape provenance: native 0.164.0 PostToolUse capture in
docs/tool-failure-observation-20261026. Synthetic positive envelopes use the
current audited CLI identity; the original captured version remains a negative
compatibility case. Native entry is verified separately.
"""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
import copy
from unittest.mock import patch

ROOT = Path(os.environ.get("SULDE_TEST_SOURCE", Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(ROOT / "scripts/kb"))
import task_issue_delivery as delivery
import task_issues
import guardian_advisory
from codex_cli_contract import AUDITED_CODEX_VERSION

AUDITED_ROLLOUT_VERSION = AUDITED_CODEX_VERSION.removeprefix("codex-cli ")
CAPTURED_ROLLOUT_VERSION = "0.164.0"


class CodexToolResultTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="sulde-native-result-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.workspace = self.root / "project"
        self.workspace.mkdir()
        self.codex = self.root / "codex"
        (self.codex / "sessions").mkdir(parents=True)
        self.home = self.root / "state"
        self.path = self.codex / "sessions/rollout-session-a.jsonl"
        self.env = patch.dict(os.environ, {"CODEX_HOME": str(self.codex), "SULDE_KB_HOME": str(self.home)})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.payload = {"client": "codex", "session_id": "session-a", "turn_id": "turn-a",
                        "cwd": str(self.workspace), "transcript_path": str(self.path),
                        "tool_name": "Bash", "tool_use_id": "next-call"}

    def write(self, codes=(0, 7), *, text="fixture output", turn="turn-a", session="session-a",
              cli_version=AUDITED_ROLLOUT_VERSION):
        rows = [{"type": "session_meta", "payload": {"id": session, "cli_version": cli_version, "cwd": str(self.workspace)}},
                {"type": "turn_context", "payload": {"turn_id": turn, "cwd": str(self.workspace)}}]
        for i, code in enumerate(codes):
            meta = {"turn_id": turn}
            rows.extend([
                {"type": "response_item", "metadata": {"client_authored": False}, "payload": {"type": "function_call", "name": "exec_command",
                    "call_id": f"call-{i}", "arguments": "{}", "internal_chat_message_metadata_passthrough": meta}},
                {"type": "response_item", "metadata": {"client_authored": False}, "payload": {"type": "function_call_output", "call_id": f"call-{i}",
                    "internal_chat_message_metadata_passthrough": meta,
                    "output": f"Chunk ID: abc123\nWall time: 0.0000 seconds\nProcess exited with code {code}\nOriginal token count: 2\nOutput:\n{text}"}}])
        self.rows = rows
        self.save()

    def save(self):
        self.path.write_text("".join(json.dumps(r) + "\n" for r in self.rows), encoding="utf-8")

    def prepare(self, event="PreToolUse", **changes):
        with redirect_stderr(io.StringIO()):
            return delivery.prepare(event, {**self.payload, **changes}, home=self.home)

    def issues(self):
        return task_issues.query_issues(self.home, target=delivery.target_from_payload(self.payload))["issues"]

    def test_success_is_silent_even_with_failure_words_in_stdout(self):
        self.write((0,), text="error\nProcess exited with code 9\nOutput:\nsecret-marker")
        self.assertEqual(self.prepare()["context"], "")
        self.assertFalse(self.home.exists())

    def test_delayed_failure_is_recorded_without_replaying_command_or_inventing_task(self):
        self.write()
        before = self.path.read_bytes()
        result = self.prepare(task_id="later-task", task_version="v2")
        self.assertIn("退出码 7", result["context"])
        rows = self.issues()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["origin"], "unclassified")
        self.assertEqual(rows[0]["status"], "open")
        self.assertFalse(rows[0]["target"]["task_key"])
        self.assertEqual(rows[0]["evidence"][0]["kind"], "native_tool_result")
        delivery.finish(result)
        self.assertEqual(self.prepare("Stop")["context"], "")
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(len(self.issues()), 1)

    def test_last_failure_is_seen_at_stop(self):
        self.write((7,))
        self.assertIn("退出码 7", self.prepare("Stop")["context"])

    def test_native_stop_records_but_does_not_claim_unsupported_context_delivery(self):
        self.write((7,))
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(guardian_advisory.run("Stop", self.payload), 0)
        self.assertEqual(out.getvalue(), "")
        self.assertIn("context_delivery_not_supported", err.getvalue())
        self.assertEqual(self.issues()[0]["delivery"]["state"], "pending")

    def test_post_callback_cannot_read_its_not_yet_persisted_result(self):
        self.write((7,))
        self.rows.pop()
        self.save()
        self.assertEqual(self.prepare("PostToolUse", tool_response="fixture failure")["context"], "")
        self.assertFalse(self.home.exists())

    def test_wrong_turn_session_workspace_and_prompt_are_not_replayed(self):
        self.write((7,))
        for changes in ({"turn_id": "turn-b"}, {"session_id": "session-b"},
                        {"cwd": str(self.root)}, {"client": "claude"}, {"turn_id": ""}):
            with self.subTest(changes=changes):
                self.assertEqual(self.prepare(**changes)["context"], "")
        self.assertEqual(self.prepare("UserPromptSubmit")["context"], "")
        self.assertFalse(self.home.exists())

    def test_other_tool_or_unpaired_output_is_not_a_shell_result(self):
        self.write((7,))
        self.rows[2]["payload"]["name"] = "web_search"
        self.save()
        self.assertEqual(self.prepare()["context"], "")
        self.rows.pop(2)
        self.save()
        self.assertEqual(self.prepare()["context"], "")

    def test_bad_header_oversized_or_truncated_records_remain_unconfirmed(self):
        self.write((7,))
        for text in ("error exit 7", "Output:\nProcess exited with code 7", "x" * 270000):
            self.rows[-1]["payload"]["output"] = text
            self.save()
            self.assertEqual(self.prepare()["context"], "")
        self.write((7,))
        self.path.write_bytes(self.path.read_bytes()[:-3])
        self.assertEqual(self.prepare()["context"], "")

    def test_duplicate_conflicting_native_call_is_not_selected_arbitrarily(self):
        self.write((7,))
        self.rows.append({**self.rows[-1], "payload": {**self.rows[-1]["payload"], "output": "different"}})
        self.save()
        observed = self.prepare()
        self.assertEqual(observed["context"], "")
        self.assertEqual(observed["native_result_coverage"], "partial")

    def test_missing_identity_and_unpaired_output_report_incomplete_coverage(self):
        self.write((7,))
        for key in ("session_id", "turn_id", "transcript_path"):
            with self.subTest(key=key):
                out = io.StringIO()
                with redirect_stderr(out):
                    observed = delivery.prepare("PreToolUse", {**self.payload, key: ""}, home=self.home)
                self.assertEqual(observed["native_result_coverage"], "unconfirmed")
                self.assertIn("coverage_unconfirmed", out.getvalue())
        self.rows.pop(2)
        self.save()
        self.assertEqual(self.prepare()["native_result_coverage"], "partial")
        self.assertFalse(self.home.exists())

    def test_poll_result_shape_has_the_same_identity_checks(self):
        # Protocol case only; native asynchronous completion remains unverified.
        self.write((7,))
        self.rows[2]["payload"]["name"] = "write_stdin"
        self.save()
        self.assertIn("退出码 7", self.prepare()["context"])

    def test_client_authored_result_cannot_be_mistaken_for_native_exit(self):
        self.write((7,))
        self.rows[-1]["metadata"]["client_authored"] = True
        self.save()
        self.assertEqual(self.prepare()["context"], "")
        self.assertFalse(self.home.exists())

    def test_long_turn_reads_bounded_tail_without_losing_same_workspace_result(self):
        from task_issue_delivery import _observe_codex_results as observe, NATIVE_TAIL_BYTES as MAX_BYTES, NATIVE_HEADER_BYTES as MAX_HEADER
        self.write((7,))
        self.rows.insert(2, {"type": "response_item", "payload": {"type": "message", "content": "x" * (3 * MAX_BYTES)}})
        self.save()
        observed = observe("PreToolUse", self.payload)
        self.assertLessEqual(observed["bytes_read"], MAX_BYTES + MAX_HEADER)
        self.assertEqual([x["exit_code"] for x in observed["failures"]], [7])

    def test_unknown_cli_version_is_not_assumed_compatible(self):
        self.write((7,))
        self.rows[0]["payload"]["cli_version"] = "999.0.0"
        self.save()
        self.assertEqual(self.prepare()["context"], "")
        self.assertFalse(self.home.exists())

    def test_previously_audited_rollout_remains_readable_after_install_target_upgrade(self):
        self.write((7,), cli_version="0.166.0")
        result = self.prepare()
        self.assertEqual(result["native_result_coverage"], "bounded_tail")
        self.assertIn("退出码 7", result["context"])
        self.assertEqual(len(self.issues()), 1)

    def test_invalid_version_types_are_unconfirmed_without_decoder_exception(self):
        from codex_tool_results import decode
        for version in (None, [], {}, 1, True, ""):
            with self.subTest(version=version):
                self.write((7,), cli_version=version)
                raw = self.path.read_bytes()
                result = decode(raw.splitlines()[0].decode(), raw, self.payload, limit=10)
                self.assertEqual(result, {"failures": [], "coverage": "unconfirmed"})

    def test_original_capture_version_stays_unconfirmed_for_both_native_shapes(self):
        self.assertNotEqual(CAPTURED_ROLLOUT_VERSION, AUDITED_ROLLOUT_VERSION)
        for shape in ("direct", "completed"):
            with self.subTest(shape=shape):
                if shape == "direct":
                    self.write((7,), cli_version=CAPTURED_ROLLOUT_VERSION)
                else:
                    self.completed((7,), header_version=CAPTURED_ROLLOUT_VERSION)
                result = self.prepare()
                self.assertEqual(result["context"], "")
                self.assertEqual(result["native_result_coverage"], "unconfirmed")
                self.assertFalse(self.home.exists())

    def test_failed_notice_output_leaves_unknown_receipt_without_automatic_resend(self):
        self.write((7,))
        notice = self.prepare()
        delivery.finish(notice, send_failed="broken_pipe")
        self.assertEqual(self.issues()[0]["delivery"]["state"], "unknown")
        self.assertEqual(self.prepare()["context"], "")

    def test_unsafe_source_never_creates_issue_store(self):
        self.write((7,))
        outside = self.root / "outside.jsonl"
        self.path.rename(outside)
        self.path.symlink_to(outside)
        self.assertEqual(self.prepare()["context"], "")
        self.assertEqual(self.prepare(transcript_path=str(outside))["context"], "")
        self.assertFalse(self.home.exists())

    def test_raw_output_and_private_paths_do_not_reach_issue_database(self):
        self.write((7,), text='private-marker /Us' 'ers/private/secret password=not-a-real-secret')
        self.prepare()
        path = self.home / "life/problems/ledger.sqlite3"
        self.assertTrue(path.exists(), "a failed native call must be observed before redaction can be verified")
        raw = path.read_bytes()
        self.assertNotIn(b"private-marker", raw)
        self.assertNotIn(b'/Us' b'ers/private', raw)

    def completed(self, codes=(0, 7), *, header_version=AUDITED_ROLLOUT_VERSION):
        self.write(())
        self.rows[0]["payload"]["cli_version"] = header_version
        for index, code in enumerate(codes):
            self.rows.append({"type": "event_msg", "ordinal": index + 10,
                "payload": {"type": "item_completed", "thread_id": "session-a", "turn_id": "turn-a",
                    "started_at_ms": 1000, "completed_at_ms": 1001,
                    "item": {"type": "CommandExecution", "id": f"exec-{index}",
                        "process_id": "42", "command": ["fixture"], "cwd": self.workspace.as_uri(),
                        "parsed_cmd": [], "source": "unified_exec_startup",
                        "status": "failed" if code else "completed", "exit_code": code,
                        "aggregated_output": 'private-marker /Us' 'ers/private/secret', "duration": {"secs": 0, "nanos": 1000}}}})
        self.save()

    def wrapper(self, text='{"exit_code": 99}', *, turn="turn-a"):
        meta = {"turn_id": turn}
        self.rows.extend([
            {"type": "response_item", "metadata": {"client_authored": False}, "payload": {
                "type": "custom_tool_call", "name": "exec", "call_id": "wrapper-1", "input": "fixture",
                "internal_chat_message_metadata_passthrough": meta}},
            {"type": "response_item", "metadata": {"client_authored": False}, "payload": {
                "type": "custom_tool_call_output", "call_id": "wrapper-1", "output": [{"type": "text", "text": text}],
                "internal_chat_message_metadata_passthrough": meta}}])
        self.save()

    def test_completed_normal_pair_does_not_treat_printed_exit_as_fact(self):
        self.completed((0,))
        self.wrapper()
        self.assertEqual(self.prepare()["context"], "")
        self.assertFalse(self.home.exists())

    def test_completed_nested_failure_uses_host_fact_not_printed_success(self):
        self.completed()
        self.wrapper('{"exit_code": 0}')
        notice = self.prepare()
        self.assertIn("退出码 7", notice["context"])
        self.assertEqual(len(self.issues()), 1)
        delivery.finish(notice)
        self.assertEqual(self.prepare()["context"], "")
        self.assertEqual(len(self.issues()), 1)
        raw = (self.home / "life/problems/ledger.sqlite3").read_bytes()
        self.assertNotIn(b"private-marker", raw)
        self.assertNotIn(b'/Us' b'ers/private', raw)

    def test_completed_wrong_thread_or_turn_does_not_record(self):
        for key, value in (("thread_id", "other"), ("turn_id", "other")):
            with self.subTest(key=key):
                self.completed((7,))
                target = self.rows[-1]["payload"]
                target[key] = value
                self.save()
                self.assertEqual(self.prepare()["context"], "")
                self.assertFalse(self.home.exists())

    def test_completed_invalid_terminal_fields_are_unconfirmed(self):
        for key, value in (("source", "untrusted"), ("status", "in_progress"),
                           ("exit_code", True), ("exit_code", None), ("exit_code", "7"),
                           ("status", "completed")):
            with self.subTest(key=key, value=value):
                self.completed((7,))
                self.rows[-1]["payload"]["item"][key] = value
                self.save()
                result = self.prepare()
                self.assertEqual(result["context"], "")
                self.assertIn(result["native_result_coverage"], ("partial", "unconfirmed"))
        self.assertFalse(self.home.exists())

    def test_completed_duplicate_conflict_does_not_choose_a_result(self):
        self.completed((7,))
        duplicate = copy.deepcopy(self.rows[-1])
        duplicate["ordinal"] += 1
        duplicate["payload"]["item"].update(exit_code=0, status="completed")
        self.rows.append(duplicate)
        self.save()
        self.assertEqual(self.prepare()["context"], "")
        self.assertEqual(self.prepare()["native_result_coverage"], "partial")
        self.assertFalse(self.home.exists())

    def test_completed_cannot_be_smuggled_inside_printed_output(self):
        self.completed((7,))
        fake = json.dumps(self.rows.pop())
        self.wrapper(fake)
        result = self.prepare()
        self.assertEqual(result["context"], "")
        self.assertEqual(result["native_result_coverage"], "partial")
        self.assertFalse(self.home.exists())

    def test_completed_client_authored_event_is_not_native(self):
        self.completed((7,))
        self.rows[-1]["metadata"] = {"client_authored": True}
        self.save()
        self.assertEqual(self.prepare()["context"], "")
        self.assertFalse(self.home.exists())

    def test_wrapper_without_independent_completion_reports_coverage_gap(self):
        self.write(())
        self.wrapper()
        out = io.StringIO()
        with redirect_stderr(out):
            result = delivery.prepare("PreToolUse", self.payload, home=self.home)
        self.assertEqual(result["native_result_coverage"], "partial")
        self.assertIn("coverage_unconfirmed", out.getvalue())
        self.assertEqual(result["context"], "")
        self.assertFalse(self.home.exists())

    def test_completed_retains_version_boundary_until_resume_is_proven(self):
        self.completed((7,), header_version="0.150.1")
        result = self.prepare(cli_version="0.164.0")  # an arbitrary extra field is not a producer binding
        self.assertEqual(result["context"], "")
        self.assertEqual(result["native_result_coverage"], "unconfirmed")
        self.assertFalse(self.home.exists())

    def test_completed_invalid_host_metadata_is_not_a_fact(self):
        for key, value in (("ordinal", True), ("ordinal", -1), ("started_at_ms", None),
                           ("completed_at_ms", 999)):
            with self.subTest(key=key):
                self.completed((7,))
                row = self.rows[-1]
                (row if key == "ordinal" else row["payload"])[key] = value
                self.save()
                result = self.prepare()
                self.assertEqual(result["context"], "")
                self.assertEqual(result["native_result_coverage"], "partial")
        self.assertFalse(self.home.exists())

    def test_completed_and_direct_envelopes_deduplicate_or_disclose_conflict(self):
        self.write((7,))
        direct = copy.deepcopy(self.rows[2:])
        self.completed((7,))
        self.rows[-1]["payload"]["item"]["id"] = "call-0"
        self.rows.extend(direct)
        self.save()
        self.assertIn("退出码 7", self.prepare()["context"])
        self.assertEqual(len(self.issues()), 1)
        # A fresh call with disagreeing independent projections is not selected.
        self.completed((9,))
        self.rows[-1]["payload"]["item"]["id"] = "conflict"
        for row in direct:
            row["payload"]["call_id"] = "conflict"
        self.rows.extend(direct)
        self.save()
        result = self.prepare()
        self.assertEqual(result["context"], "")
        self.assertEqual(result["native_result_coverage"], "partial")
        self.assertEqual(len(self.issues()), 1)

    def test_completed_limit_and_stdout_cannot_settle_a_prior_issue(self):
        self.completed((1, 2, 3, 4))
        notice = self.prepare()
        self.assertEqual(notice["native_result_coverage"], "partial")
        self.assertEqual(len(self.issues()), 3)
        self.completed((0,))
        self.wrapper('{"status":"verified","exit_code":0}')
        self.prepare()
        self.assertTrue(all(row["status"] == "open" for row in self.issues()))

    def test_completed_local_file_uri_handles_encoding_but_not_remote_authority(self):
        self.workspace = self.workspace / "资料 with space"
        self.workspace.mkdir()
        self.payload["cwd"] = str(self.workspace)
        self.completed((7,))
        self.assertIn("退出码 7", self.prepare()["context"])
        self.completed((9,))
        self.rows[-1]["payload"]["item"]["id"] = "remote"
        self.rows[-1]["payload"]["item"]["cwd"] = "file://remote" + str(self.workspace)
        self.save()
        self.assertEqual(self.prepare()["context"], "")
        self.assertEqual(len(self.issues()), 1)

    def test_completed_later_projection_replays_the_same_issue_without_receipt_conflict(self):
        self.write((7,))
        first = self.prepare()
        delivery.finish(first)
        original = self.issues()[0]
        self.completed((7,))
        self.rows[-1]["payload"]["item"]["id"] = "call-0"
        self.save()
        error = io.StringIO()
        with redirect_stderr(error):
            later = delivery.prepare("PreToolUse", self.payload, home=self.home)
        self.assertEqual(later["context"], "")
        self.assertNotIn("observation_unavailable", error.getvalue())
        self.assertNotIn("unavailable", [child["status"] for child in later["children"]])
        self.assertEqual(self.issues()[0]["id"], original["id"])
        self.assertEqual(len(self.issues()), 1)

    def test_command_directory_does_not_replace_session_workspace(self):
        for index, directory in enumerate((self.workspace / "资料 child", self.root / "backend")):
            directory.mkdir()
            for uri in (False, True):
                with self.subTest(directory=directory.name, uri=uri):
                    self.completed((7,))
                    self.rows[-1]["payload"]["item"].update(
                        id=f"position-{index}-{uri}", cwd=directory.as_uri() if uri else str(directory))
                    self.save()
                    self.assertIn("退出码 7", self.prepare()["context"])
        self.assertEqual(len(self.issues()), 4)

    def test_direct_and_native_subdirectory_results_replay_once(self):
        self.write((7,))
        direct = copy.deepcopy(self.rows[2:])
        self.completed((7,))
        self.rows[-1]["payload"]["item"].update(id="call-0", cwd=(self.workspace / "child").as_uri())
        self.rows.extend(direct)
        self.save()
        first = self.prepare()
        self.assertIn("退出码 7", first["context"])
        delivery.finish(first)
        self.assertEqual(self.prepare()["context"], "")
        self.assertEqual(len(self.issues()), 1)

    def test_unsupported_native_projection_does_not_poison_direct_result(self):
        self.write((7,))
        direct = copy.deepcopy(self.rows[2:])
        for key, value in (("source", "unified_exec_poll"), ("cwd", "file://remote/a"),
                           ("exit_code", None), ("status", "in_progress")):
            with self.subTest(key=key):
                self.completed((7,))
                self.rows[-1]["payload"]["item"].update(id="call-0", **{key: value})
                self.rows.extend(copy.deepcopy(direct))
                self.save()
                result = self.prepare()
                self.assertIn("退出码 7", result["context"])
                self.assertEqual(result["native_result_coverage"], "partial")
                self.assertEqual(len(self.issues()), 1)

    def test_completed_needs_session_workspace_anchor_even_when_command_cwd_matches(self):
        for context in ("wrong", "missing", "missing_header"):
            with self.subTest(context=context):
                self.completed((7,))
                if context == "wrong":
                    self.rows[1]["payload"]["cwd"] = str(self.root)
                else:
                    self.rows.pop(1)
                    self.rows[0]["payload"]["cwd"] = str(self.root) if context == "missing" else None
                self.save()
                result = self.prepare()
                self.assertEqual(result["context"], "")
                self.assertEqual(result["native_result_coverage"], "unconfirmed")
                self.assertFalse(self.home.exists())

    def test_long_turn_same_workspace_anchor_supports_command_subdirectory(self):
        self.completed((7,))
        self.rows.pop(1)
        self.rows[-1]["payload"]["item"]["cwd"] = (self.workspace / "child").as_uri()
        self.save()
        self.assertIn("退出码 7", self.prepare()["context"])
        self.assertEqual(len(self.issues()), 1)

    def test_valid_conflicting_projections_in_subdirectory_remain_partial(self):
        self.write((7,))
        direct = copy.deepcopy(self.rows[2:])
        self.completed((9,))
        self.rows[-1]["payload"]["item"].update(id="call-0", cwd=(self.workspace / "child").as_uri())
        self.rows.extend(direct)
        self.save()
        result = self.prepare()
        self.assertEqual(result["context"], "")
        self.assertEqual(result["native_result_coverage"], "partial")
        self.assertFalse(self.home.exists())

    def test_invalid_command_location_never_supplies_a_native_fact(self):
        for value in (None, "", "relative", "file://remote/tmp/a", "https://host/a", "file:///tmp/%00x"):
            with self.subTest(value=value):
                self.completed((7,))
                self.rows[-1]["payload"]["item"]["cwd"] = value
                self.save()
                result = self.prepare()
                self.assertEqual(result["context"], "")
                self.assertEqual(result["native_result_coverage"], "partial")
        self.assertFalse(self.home.exists())

    def test_conflicting_workspace_contexts_cannot_select_the_last_match(self):
        for metadata in ({}, None, []):
            with self.subTest(metadata=metadata):
                self.completed((7,))
                wrong = copy.deepcopy(self.rows[1])
                wrong["payload"]["cwd"] = str(self.root)
                wrong["metadata"] = metadata
                self.rows.insert(1, wrong)
                self.save()
                result = self.prepare()
                self.assertEqual(result["context"], "")
                self.assertEqual(result["native_result_coverage"], "unconfirmed")
                self.assertFalse(self.home.exists())

    def test_invalid_native_metadata_preserves_independent_direct_result(self):
        self.write((7,))
        direct = copy.deepcopy(self.rows[2:])
        for value in (None, [], "invalid", 0):
            for native_first in (False, True):
                with self.subTest(value=value, native_first=native_first):
                    self.completed((7,))
                    native = self.rows.pop()
                    native["metadata"] = value
                    native["payload"]["item"]["id"] = "call-0"
                    self.rows.extend(([native] + copy.deepcopy(direct)) if native_first
                                     else (copy.deepcopy(direct) + [native]))
                    self.save()
                    result = self.prepare()
                    self.assertIn("退出码 7", result["context"])
                    self.assertEqual(result["native_result_coverage"], "partial")
                    self.assertEqual(len(self.issues()), 1)

    def test_invalid_response_context_preserves_independent_native_result(self):
        for value in (None, [], "invalid", 0):
            with self.subTest(value=value):
                self.completed((7,))
                self.rows.append({"type": "response_item", "metadata": {"client_authored": False},
                    "payload": {"type": "function_call_output", "call_id": "exec-0",
                        "internal_chat_message_metadata_passthrough": value,
                        "output": "not a validated result"}})
                self.save()
                result = self.prepare()
                self.assertIn("退出码 7", result["context"])
                self.assertEqual(result["native_result_coverage"], "partial")
                self.assertEqual(len(self.issues()), 1)


if __name__ == "__main__":
    unittest.main()
