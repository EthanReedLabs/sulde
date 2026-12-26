from __future__ import annotations

import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

from sulde.advisory.edit_hygiene import evaluate_edit_hygiene
from sulde.advisory.hygiene_metrics import (
    ADOPTION_SCHEMA,
    LOG_FILENAME,
    REPORT_SCHEMA,
    detect_explicit_allow_kinds,
    main as metrics_main,
    record_edit_adoption,
    summarize_adoption,
)
from sulde.hygiene import Finding


def _finding(kind: str, path: str, symbol: str, metric: int = 1) -> Finding:
    return Finding("test", kind, path, symbol, metric, 0, f"{path} {kind}", "error", 1)


class HygieneAdoptionMetricsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="hygiene-metrics-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.kb_home = self.root / "kb_home"
        self.kb_home.mkdir()

    def test_detect_explicit_allow_kinds_requires_non_empty_reason(self) -> None:
        code = (
            "try:\n"
            "    work()\n"
            "except Exception:  # sulde:allow-fallback(reason=best effort metric flush)\n"
            "    pass\n"
            "// sulde:allow-unbounded(reason=bounded fixture directory)\n"
            "# sulde:allow-test-change(reason=)\n"
        )
        self.assertEqual(detect_explicit_allow_kinds(code), ["silent_fallback", "unbounded_fs_walk"])
        self.assertEqual(detect_explicit_allow_kinds("# sulde:allow-fallback(reason=   )\n"), [])
        self.assertEqual(
            detect_explicit_allow_kinds("# sulde:allow-test-change(reason=split into helper)\n"),
            ["test_assertion_weakened"],
        )

    def test_empty_log_returns_honest_none_rates(self) -> None:
        report = summarize_adoption(home=self.kb_home)
        self.assertEqual(report["schema"], REPORT_SCHEMA)
        self.assertEqual(report["hygiene_hint_emitted"], {"total": 0, "by_kind": {}})
        self.assertIsNone(report["same_session_remediated_rate"])
        self.assertIsNone(report["explicit_allow_comment_rate"])
        self.assertEqual(report["followed_up_count"], 0)
        self.assertEqual(report["total_observed_edits"], 0)

    def test_remediation_rate_privacy_and_same_call_non_self_remediation(self) -> None:
        secret_session = "sess-private-token-999"
        secret_path = "src/secret_billing_engine.py"
        f_bad = _finding("silent_fallback", secret_path, "charge", metric=1)
        f_worse = _finding("silent_fallback", secret_path, "charge", metric=2)
        f_other = _finding("unbounded_fs_walk", "src/walker.py", "scan", metric=1)

        t0 = time.time_ns()
        # 1. PreToolUse emits silent_fallback on call-1
        self.assertTrue(
            record_edit_adoption(
                secret_session, secret_path, emitted=[f_bad], active=[f_bad],
                after_text="except Exception:\n    pass\n", event_source="PreToolUse",
                call_id="call-1", home=self.kb_home, now_ns=t0,
            )
        )
        # Same call-1 PostToolUse must NOT falsely count as same-session remediation
        self.assertTrue(
            record_edit_adoption(
                secret_session, secret_path, emitted=[], active=[f_bad],
                after_text="except Exception:\n    pass\n", event_source="PostToolUse",
                call_id="call-1", home=self.kb_home, now_ns=t0 + 1000,
            )
        )
        before_followup = summarize_adoption(home=self.kb_home)
        self.assertEqual(before_followup["hygiene_hint_emitted"]["total"], 1)
        self.assertEqual(before_followup["followed_up_count"], 0)
        self.assertIsNone(before_followup["same_session_remediated_rate"])

        # 2. Subsequent edit call-2 resolves silent_fallback via explicit logging
        self.assertTrue(
            record_edit_adoption(
                secret_session, secret_path, emitted=[], active=[],
                after_text="except ValueError as err:\n    logger.warning(err)\n",
                event_source="PostToolUse", call_id="call-2", home=self.kb_home, now_ns=t0 + 2000,
            )
        )
        # 3. Another session emits silent_fallback and WORSENS it in call-4
        self.assertTrue(
            record_edit_adoption(
                "sess-2", secret_path, emitted=[f_bad], active=[f_bad],
                event_source="PreToolUse", call_id="call-3", home=self.kb_home, now_ns=t0 + 3000,
            )
        )
        self.assertTrue(
            record_edit_adoption(
                "sess-2", secret_path, emitted=[f_worse], active=[f_worse],
                event_source="PostToolUse", call_id="call-4", home=self.kb_home, now_ns=t0 + 4000,
            )
        )
        # 4. Third file has an explicit allow comment and no follow-up
        self.assertTrue(
            record_edit_adoption(
                "sess-3", "src/walker.py", emitted=[f_other], active=[f_other],
                after_text="# sulde:allow-unbounded(reason=small fixed config dir)\n",
                event_source="PostToolUse", call_id="call-5", home=self.kb_home, now_ns=t0 + 5000,
            )
        )

        # Privacy boundary: no raw session id, path, or source code in JSONL
        raw_log = (self.kb_home / "advisory" / LOG_FILENAME).read_text(encoding="utf-8")
        self.assertNotIn(secret_session, raw_log)
        self.assertNotIn(secret_path, raw_log)
        self.assertNotIn("secret_billing_engine", raw_log)
        self.assertNotIn("logger.warning", raw_log)
        self.assertIn(ADOPTION_SCHEMA, raw_log)

        report = summarize_adoption(home=self.kb_home)
        self.assertEqual(report["hygiene_hint_emitted"]["total"], 4)
        self.assertEqual(report["hygiene_hint_emitted"]["by_kind"], {"silent_fallback": 3, "unbounded_fs_walk": 1})
        self.assertEqual(report["emitted_unique_count"], 3)
        self.assertEqual(report["followed_up_count"], 2)
        self.assertEqual(report["remediated_count"], 1)
        self.assertEqual(report["eliminated_count"], 1)
        self.assertEqual(report["same_session_remediated_rate"], 0.5)
        self.assertEqual(report["allow_comment_edits"], 1)
        self.assertEqual(report["total_observed_edits"], 5)
        self.assertEqual(report["explicit_allow_comment_rate"], 0.2)
        self.assertEqual(report["allow_comment_by_kind"], {"unbounded_fs_walk": 1})
        self.assertEqual(report["allow_to_emitted_ratio_by_kind"]["unbounded_fs_walk"], 1.0)

    def test_evaluate_edit_hygiene_records_and_tracks_remediation_end_to_end(self) -> None:
        proj = self.root / "proj"
        (proj / "app").mkdir(parents=True)
        target = proj / "app" / "svc.py"
        bad_code = "def run():\n    try:\n        return 1\n    except Exception:\n        pass\n"
        fixed_code = "import logging\ndef run():\n    try:\n        return 1\n    except Exception as err:\n        logging.warning(err)\n        raise\n"

        with mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(self.kb_home)}, clear=False):
            state: dict = {}
            hint1 = evaluate_edit_hygiene(
                "PreToolUse",
                {"session_id": "s-live-1", "tool_name": "Write", "tool_input": {"file_path": "app/svc.py", "content": bad_code}},
                proj, ["app/svc.py"], {}, state, call_id="c1",
            )
            self.assertIn("silent_fallback", hint1)

            target.write_text(fixed_code, encoding="utf-8")
            hint2 = evaluate_edit_hygiene(
                "PostToolUse",
                {"session_id": "s-live-1", "tool_name": "Write", "tool_input": {"file_path": "app/svc.py", "content": fixed_code}},
                proj, ["app/svc.py"], {}, state, call_id="c2",
            )
            self.assertEqual(hint2, "")

        report = summarize_adoption(home=self.kb_home)
        self.assertEqual(report["hygiene_hint_emitted"]["by_kind"]["silent_fallback"], 1)
        self.assertEqual(report["followed_up_count"], 1)
        self.assertEqual(report["remediated_count"], 1)
        self.assertEqual(report["same_session_remediated_rate"], 1.0)

    def test_corrupt_lines_directory_refusal_since_days_and_cli(self) -> None:
        adv_dir = self.kb_home / "advisory"
        adv_dir.mkdir(parents=True)
        old_ns = time.time_ns() - int(10 * 86_400 * 1_000_000_000)
        new_ns = time.time_ns()
        f = _finding("silent_fallback", "a.py", "fn", 1)
        self.assertTrue(record_edit_adoption("s-old", "a.py", emitted=[f], active=[f], home=self.kb_home, now_ns=old_ns))
        self.assertTrue(record_edit_adoption("s-new", "a.py", emitted=[f], active=[f], home=self.kb_home, now_ns=new_ns))
        with (adv_dir / LOG_FILENAME).open("a", encoding="utf-8") as stream:
            stream.write("{not-valid-json\n{\"schema\":\"other\"}\n")

        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = metrics_main(["--home", str(self.kb_home), "--since-days", "2", "--json"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["hygiene_hint_emitted"]["total"], 1)
        self.assertEqual(parsed["corrupt_lines"], 2)

        buf_txt = io.StringIO()
        with mock.patch("sys.stdout", buf_txt):
            self.assertEqual(metrics_main(["--home", str(self.kb_home)]), 0)
        self.assertIn("hygiene-metrics: emitted=2", buf_txt.getvalue())
        self.assertEqual(metrics_main(["--home", str(self.kb_home), "--since-days", "-1"]), 2)
        self.assertEqual(metrics_main(["--home", str(self.kb_home), "--since-days", "nan"]), 2)
        self.assertEqual(metrics_main(["--home", str(self.kb_home), "--since-days", "inf"]), 2)

        # Partial trailing line (missing trailing newline) rotates before appending
        partial_home = self.root / "partial_kb"
        partial_adv = partial_home / "advisory"
        partial_adv.mkdir(parents=True)
        (partial_adv / LOG_FILENAME).write_text("{\"partial\":true", encoding="utf-8")
        self.assertTrue(record_edit_adoption("s-rot", "a.py", emitted=[f], active=[f], home=partial_home))
        rotated = [p for p in partial_adv.iterdir() if p.name.startswith("hygiene-adoption.") and p.name != LOG_FILENAME]
        self.assertEqual(len(rotated), 1)
        rot_report = summarize_adoption(home=partial_home)
        self.assertEqual(rot_report["hygiene_hint_emitted"]["total"], 1)
        self.assertEqual(rot_report["corrupt_lines"], 1)

        # Directory at log path fails open without raising
        bad_home = self.root / "bad_kb"
        (bad_home / "advisory" / LOG_FILENAME).mkdir(parents=True)
        self.assertFalse(record_edit_adoption("s1", "a.py", emitted=[f], active=[f], home=bad_home))

    def test_same_call_dedup_non_worsened_2_to_2_lf_line_endings_and_dedent_guard(self) -> None:
        f1 = _finding("silent_fallback", "src/mod.py", "fn", metric=1)
        f2 = _finding("silent_fallback", "src/mod.py", "fn", metric=2)
        t0 = time.time_ns()

        # 1. PreToolUse + PostToolUse on SAME call_id counts ONCE in emitted total/by_kind/ratio
        self.assertTrue(
            record_edit_adoption(
                "s-dedup", "src/mod.py", emitted=[f1], active=[f1],
                after_text="# sulde:allow-fallback(reason=documented)\n",
                event_source="PreToolUse", call_id="same-call", home=self.kb_home, now_ns=t0,
            )
        )
        self.assertTrue(
            record_edit_adoption(
                "s-dedup", "src/mod.py", emitted=[f1], active=[f1],
                after_text="# sulde:allow-fallback(reason=documented)\n",
                event_source="PostToolUse", call_id="same-call", home=self.kb_home, now_ns=t0 + 100,
            )
        )
        dedup_report = summarize_adoption(home=self.kb_home)
        self.assertEqual(dedup_report["hygiene_hint_emitted"], {"total": 1, "by_kind": {"silent_fallback": 1}})
        self.assertEqual(dedup_report["allow_to_emitted_ratio_by_kind"]["silent_fallback"], 1.0)

        # JSONL writes pure LF even on Windows
        raw_bytes = (self.kb_home / "advisory" / LOG_FILENAME).read_bytes()
        self.assertNotIn(b"\r\n", raw_bytes)

        # 2. Metric 2 -> 2 (non-worsened, not eliminated): remediated=1, eliminated=0
        kb_2to2 = self.root / "kb_2to2"
        self.assertTrue(
            record_edit_adoption(
                "s-2to2", "src/two.py", emitted=[f2], active=[f2],
                event_source="PreToolUse", call_id="c1", home=kb_2to2, now_ns=t0,
            )
        )
        self.assertTrue(
            record_edit_adoption(
                "s-2to2", "src/two.py", emitted=[], active=[f2],
                event_source="PostToolUse", call_id="c2", home=kb_2to2, now_ns=t0 + 1000,
            )
        )
        rep_2to2 = summarize_adoption(home=kb_2to2)
        self.assertEqual(rep_2to2["followed_up_count"], 1)
        self.assertEqual(rep_2to2["remediated_count"], 1)
        self.assertEqual(rep_2to2["eliminated_count"], 0)
        self.assertEqual(rep_2to2["same_session_remediated_rate"], 1.0)

        # 3. Indented snippet fallback does NOT emit mismatched symbol scope into hygiene_metrics
        kb_snip = self.root / "kb_snip"
        proj = self.root / "proj_snip"
        proj.mkdir()
        (proj / "mod.py").write_text("class Box:\n    def keep(self):\n        return 1\n", encoding="utf-8")
        indented_snippet = "    def inner():\n        import sys\n        sys.path.insert(0, '/x')\n"
        with mock.patch.dict(os.environ, {"SULDE_KB_HOME": str(kb_snip)}, clear=False):
            hint = evaluate_edit_hygiene(
                "PreToolUse",
                {
                    "session_id": "s-snip",
                    "tool_name": "Edit",
                    "tool_input": {"file_path": "mod.py", "old_string": "MISSING_ANCHOR", "new_string": indented_snippet},
                },
                proj, ["mod.py"], {}, state={}, call_id="c-snip-1",
            )
            self.assertIn("forbidden_stitching", hint)
            # Subsequent complete edit still keeps the violation (no false eliminated_count!)
            full_after = "class Box:\n    def inner(self):\n        import sys\n        sys.path.insert(0, '/x')\n"
            (proj / "mod.py").write_text(full_after, encoding="utf-8")
            evaluate_edit_hygiene(
                "PostToolUse",
                {"session_id": "s-snip", "tool_name": "Write", "tool_input": {"file_path": "mod.py", "content": full_after}},
                proj, ["mod.py"], {}, state={}, call_id="c-snip-2",
            )
        snip_rep = summarize_adoption(home=kb_snip)
        self.assertEqual(snip_rep["hygiene_hint_emitted"]["total"], 0)
        self.assertEqual(snip_rep["eliminated_count"], 0)

        # 4. Symlinked log/lock refusal
        sym_home = self.root / "sym_kb"
        (sym_home / "advisory").mkdir(parents=True)
        outside = self.root / "outside.jsonl"
        outside.write_text("KEEP", encoding="utf-8")
        try:
            (sym_home / "advisory" / LOG_FILENAME).symlink_to(outside)
        except OSError:
            pass
        else:
            self.assertFalse(record_edit_adoption("s-sym", "a.py", emitted=[f1], active=[f1], home=sym_home))
            self.assertEqual(outside.read_text(encoding="utf-8"), "KEEP")


if __name__ == "__main__":
    unittest.main()
