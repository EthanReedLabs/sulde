"""Regression tests for AGY subagent [Message] fallback, same-turn dedup, and tier monotonicity."""

from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

from sulde.advisory import guardian
from sulde.advisory import problem_triage as pt
from sulde.loader import load_module

ROOT = Path(__file__).resolve().parents[1]
AGY_TRANSCRIPT = load_module(
    ROOT / "tools" / "kb-index" / "agy_transcript.py",
    name="sulde_test_v0106_agy_transcript",
)
AGY_ADAPTER = load_module(
    ROOT / "hooks" / "lib" / "agy_adapter.py",
    name="sulde_test_v0106_agy_adapter",
)
AGY_DEDUP = AGY_ADAPTER.agy_dedup
MEMORY = load_module(ROOT / "tools" / "kb-index" / "memory.py", name="sulde_test_v0106_memory")
EVENT_OBSERVER = load_module(
    ROOT / "scripts" / "kb" / "event_observer.py",
    name="sulde_test_v0106_event_observer",
)

FORBIDDEN_VETO_KEYS = frozenset({
    "permissionDecision",
    "permissionDecisionReason",
    "updatedInput",
    "continue",
    "stopReason",
})

SYSTEMIC_SUBAGENT_PROMPT = (
    "请做只读排障并给出一份修复方案（不要修改任何代码或文件）："
    "多副本滚动发版时共享 SQLite 锁死，policy-hub /v1/watch 契约漂移且 "
    "except Exception 静默吞错 0 告警，导致计费扣减 deduct_quota 重复扣款。"
)

CROSS_CUTTING_SUBAGENT_PROMPT = (
    "请先做架构评估并给出改造方案（不要修改任何文件）："
    "全局 RBAC 权限基线和 UI design_token 横切规范缺失，各模块权限校验持续漂移。"
)


def _collect_keys(obj: object) -> set[str]:
    if isinstance(obj, dict):
        keys = set(obj.keys())
        for val in obj.values():
            keys |= _collect_keys(val)
        return keys
    if isinstance(obj, list):
        keys: set[str] = set()
        for item in obj:
            keys |= _collect_keys(item)
        return keys
    return set()


def _injected_text(resp: dict) -> str:
    steps = resp.get("injectSteps") or []
    return "\n".join(
        str((step.get("systemMessage") or {}).get("systemMessage") or "")
        for step in steps
        if isinstance(step, dict)
    )


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n"
    path.write_bytes(data.encode("utf-8"))


def _sys_message_content(sender: str, body: str, *, timestamp: str = "2026-11-30T02:00:00Z") -> str:
    return (
        "The following is a <SYSTEM_MESSAGE> not actually sent by the user. "
        "It is provided by the system as important information to pay attention to.\n\n"
        "<SYSTEM_MESSAGE>\n"
        f"[Message] timestamp={timestamp} sender={sender} priority=MESSAGE_PRIORITY_HIGH content={body}\n"
        "</SYSTEM_MESSAGE>"
    )


def _hook_injected_content(hook_name: str, body: str) -> str:
    return (
        "The following is a <SYSTEM_MESSAGE> not actually sent by the user. "
        "It is provided by the system as important information to pay attention to.\n\n"
        "<SYSTEM_MESSAGE>\n"
        f"The following system message was injected by a {hook_name} hook:\n"
        f"{body}\n"
        "</SYSTEM_MESSAGE>"
    )


def _user_input_row(step_index: int, prompt: str) -> dict:
    return {
        "step_index": step_index,
        "source": "USER_EXPLICIT",
        "type": "USER_INPUT",
        "status": "DONE",
        "created_at": "2026-11-30T02:00:00Z",
        "content": (
            f"<USER_REQUEST>\n{prompt}\n</USER_REQUEST>\n"
            "<ADDITIONAL_METADATA>meta</ADDITIONAL_METADATA>"
        ),
    }


def _subagent_msg_row(step_index: int, sender: str, body: str) -> dict:
    return {
        "step_index": step_index,
        "source": "SYSTEM",
        "type": "SYSTEM_MESSAGE",
        "status": "DONE",
        "created_at": "2026-11-30T02:00:01Z",
        "content": _sys_message_content(sender, body),
    }


def _hook_row(step_index: int, hook_name: str, body: str) -> dict:
    return {
        "step_index": step_index,
        "source": "SYSTEM_SDK",
        "type": "SYSTEM_MESSAGE",
        "status": "DONE",
        "created_at": "2026-11-30T02:00:00Z",
        "content": _hook_injected_content(hook_name, body),
    }


class TestAgyTranscriptAnchorParser(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="sulde-v0106-anchor-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def test_extract_subagent_message_accepts_valid_and_caps_length(self) -> None:
        raw = _sys_message_content("3fa3c44a-b9b9-4f85-82d4-c5928d1c4d45", SYSTEMIC_SUBAGENT_PROMPT)
        parsed = AGY_TRANSCRIPT.extract_subagent_message(raw)
        self.assertEqual(parsed, ("3fa3c44a-b9b9-4f85-82d4-c5928d1c4d45", SYSTEMIC_SUBAGENT_PROMPT))

        # Inner prose mentioning <SYSTEM_MESSAGE> / </SYSTEM_MESSAGE> is preserved cleanly.
        nested_body = "Inspect <SYSTEM_MESSAGE> handling and </SYSTEM_MESSAGE> edge cases in parser."
        nested_raw = _sys_message_content("parent-coord-01", nested_body)
        self.assertEqual(
            AGY_TRANSCRIPT.extract_subagent_message(nested_raw),
            ("parent-coord-01", nested_body),
        )

        # Oversized body is bounded to MAX_ANCHOR_TEXT_CHARS (16,384).
        huge = _sys_message_content("parent-coord-01", "A" * 20000)
        capped = AGY_TRANSCRIPT.extract_subagent_message(huge)
        self.assertIsNotNone(capped)
        assert capped is not None
        self.assertEqual(len(capped[1]), AGY_TRANSCRIPT.MAX_ANCHOR_TEXT_CHARS)

        # Truncated compact transcript.jsonl preview still extracts sender and task body cleanly.
        truncated_preview = _sys_message_content(
            "eed85fbf-0f20-470f-9400-7601f49227aa",
            "只读排障 503 根因并出改造方案\n<truncated 4281 bytes>\n验收标准：0 重复注入",
        )
        parsed_trunc = AGY_TRANSCRIPT.extract_subagent_message(truncated_preview)
        self.assertIsNotNone(parsed_trunc)
        assert parsed_trunc is not None
        self.assertEqual(parsed_trunc[0], "eed85fbf-0f20-470f-9400-7601f49227aa")
        self.assertIn("只读排障 503 根因", parsed_trunc[1])

    def test_extract_subagent_message_strictly_excludes_hooks_system_tasks_and_sulde(self) -> None:
        excluded_samples = [
            _hook_injected_content("PreInvocation", "[Sulde advisory-v1] 旁路提示"),
            _hook_injected_content("SessionStart", "[Sulde 主动确认协议 / advisory-v1]"),
            _sys_message_content("system", "[swarm] new board message #169"),
            _sys_message_content(
                "5bbc4592-42ed-4c3a-8ff9-7d7777793f22/task-43",
                'Task id "5bbc4592-42ed-4c3a-8ff9-7d7777793f22/task-43" finished with result:\nCommand exited with code 0.',
            ),
            _sys_message_content("timer", "Timer fired for check"),
            _sys_message_content("cron", "Cron triggered"),
            _sys_message_content("parent-1", "[Sulde 问题定性分诊；仅建议，不改变权限] 7类定性"),
            _sys_message_content("parent-1", "[sulde-kb] score=0.9"),
            _sys_message_content("parent-1", "   \n  "),
            "[Message] timestamp=2026-11-30T02:00:00Z content=Missing sender must fail",
            "",
        ]
        for sample in excluded_samples:
            with self.subTest(sample=sample[:60]):
                self.assertIsNone(AGY_TRANSCRIPT.extract_subagent_message(sample))

    def test_extract_latest_turn_anchor_bounded_head_and_tail_and_parse_drop(self) -> None:
        transcript = self.root / "subagent-large.jsonl"
        step2_row = _subagent_msg_row(2, "3fa3c44a-b9b9-4f85-82d4-c5928d1c4d45", SYSTEMIC_SUBAGENT_PROMPT)
        # parse_agy_record MUST STILL hard-drop SYSTEM_MESSAGE even for valid [Message]!
        self.assertIsNone(AGY_TRANSCRIPT.parse_agy_record(step2_row))

        rows = [
            _hook_row(0, "SessionStart", "[Sulde 主动确认协议 / advisory-v1]"),
            _hook_row(1, "PreInvocation", "[Sulde advisory-v1]"),
            step2_row,
        ]
        # Pad > 700 KiB of GENERIC tool outputs so step 2 stays in head 64 KiB only.
        filler = "X" * 8000
        for idx in range(3, 98):
            rows.append({
                "step_index": idx,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "DONE",
                "content": f"step {idx} {filler}",
            })
        _write_jsonl(transcript, rows)
        self.assertGreater(
            transcript.stat().st_size,
            AGY_TRANSCRIPT.ANCHOR_HEAD_BYTES + AGY_TRANSCRIPT.ANCHOR_TAIL_BYTES,
        )

        anchor = AGY_TRANSCRIPT.extract_latest_turn_anchor(transcript)
        self.assertIsNotNone(anchor)
        assert anchor is not None
        self.assertIsNone(anchor["latest_user_input"])
        self.assertEqual(anchor["latest_message"]["step_index"], 2)
        self.assertEqual(anchor["latest_message"]["text"], SYSTEMIC_SUBAGENT_PROMPT)

        # Follow-up [Message] appended to tail updates latest_message step_index.
        with transcript.open("ab") as handle:
            followup = _subagent_msg_row(99, "3fa3c44a-b9b9-4f85-82d4-c5928d1c4d45", CROSS_CUTTING_SUBAGENT_PROMPT)
            handle.write((json.dumps(followup, ensure_ascii=False) + "\n").encode("utf-8"))
        anchor2 = AGY_TRANSCRIPT.extract_latest_turn_anchor(transcript)
        self.assertIsNotNone(anchor2)
        assert anchor2 is not None
        self.assertEqual(anchor2["latest_message"]["step_index"], 99)
        self.assertEqual(anchor2["latest_message"]["text"], CROSS_CUTTING_SUBAGENT_PROMPT)

    def test_extract_latest_turn_anchor_fails_soft_on_symlink_corrupt_and_oversized_line(self) -> None:
        missing = self.root / "does-not-exist.jsonl"
        self.assertIsNone(AGY_TRANSCRIPT.extract_latest_turn_anchor(missing))

        corrupt = self.root / "corrupt.jsonl"
        corrupt.write_bytes(b"\xff\xfe{not json\n" + b"garbage-no-newline" * 50)
        self.assertIsNone(AGY_TRANSCRIPT.extract_latest_turn_anchor(corrupt))

        giant_no_nl = self.root / "giant-no-nl.jsonl"
        giant_no_nl.write_bytes(b"A" * (700 * 1024))
        self.assertIsNone(AGY_TRANSCRIPT.extract_latest_turn_anchor(giant_no_nl))

        # Symlink / reparse point transcript fails soft.
        regular = self.root / "regular.jsonl"
        _write_jsonl(regular, [_subagent_msg_row(2, "parent-1", SYSTEMIC_SUBAGENT_PROMPT)])
        with mock.patch.object(
            AGY_TRANSCRIPT._PATH_GUARD,
            "is_reparse_or_symlink",
            side_effect=lambda p: Path(p) == regular,
        ):
            self.assertIsNone(AGY_TRANSCRIPT.extract_latest_turn_anchor(regular))


class _IsolatedAgyParityMixin:
    def _init_env(self, prefix: str) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix=prefix)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.kb_home = self.root / "kb"
        self.workspace = self.root / "workspace"
        for directory in (self.home, self.kb_home, self.workspace):
            directory.mkdir(parents=True, exist_ok=True)
        (self.workspace / ".sulde-config.yaml").write_text(
            "enabled: true\nenforcement_level: balanced\n", encoding="utf-8"
        )
        src = self.workspace / "src"
        src.mkdir(parents=True, exist_ok=True)
        (src / "alpha.py").write_text("def parse_alpha(x):\n    return x\n", encoding="utf-8")
        (src / "common_helper.py").write_text("def parse_alpha(x):\n    return x\n", encoding="utf-8")
        self.db_path = MEMORY.initialize(self.kb_home / "memory.db")
        self.env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "USERPROFILE": str(self.home),
                "PYTHONDONTWRITEBYTECODE": "1",
                "SULDE_HOME": str(self.root / "sulde"),
                "SULDE_KB_HOME": str(self.kb_home),
                "SULDE_HOST_PROVIDER": "agy",
                "SULDE_NOTIFY": "off",
            },
            clear=False,
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        os.environ.pop("SULDE_VERBOSE_GUIDANCE", None)

    def _pre(
        self,
        conv_id: str,
        *,
        steps: int = 0,
        prompt: str = "",
        transcript: Path | str | None = None,
        tool_call: dict | None = None,
    ) -> dict:
        payload: dict[str, object] = {
            "conversationId": conv_id,
            "workspacePath": str(self.workspace),
            "initialNumSteps": steps,
            "lastUserInput": prompt,
        }
        if transcript is not None:
            payload["transcriptPath"] = str(transcript)
        if tool_call is not None:
            payload["toolCall"] = tool_call
        return AGY_ADAPTER.handle_event("PreInvocation", payload, home=self.kb_home)


class TestAgySubagentFallbackAndIsolation(_IsolatedAgyParityMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._init_env("sulde-v0106-subagent-")

    def test_subagent_step2_message_triggers_triage_diag_recall_once_and_dedups_steps(self) -> None:
        conv_id = "34d05374-4cc8-47a1-ba2b-d5aca30db00e"
        transcript = (
            self.home / ".gemini" / "antigravity-cli" / "brain" / conv_id
            / ".system_generated" / "logs" / "transcript.jsonl"
        )
        _write_jsonl(transcript, [_hook_row(0, "SessionStart", "[Sulde 主动确认协议 / advisory-v1]")])
        kb_calls: list[str] = []
        mem_calls: list[str] = []

        def fake_kb(payload, *, home=None):
            kb_calls.append(str(payload.get("prompt") or ""))
            return ["[sulde-kb] id=kb-sub-1 SQLite Rolling Deploy Playbook"]

        def fake_mem(payload, *, home=None):
            mem_calls.append(str(payload.get("prompt") or ""))
            return ["[sulde-mem] id=88 Prior 503 policy-hub 304 drift note"]

        with mock.patch.object(AGY_ADAPTER.kb_recall, "collect", side_effect=fake_kb), \
             mock.patch.object(AGY_ADAPTER.mem_recall, "collect", side_effect=fake_mem):
            AGY_ADAPTER.handle_event("SessionStart", {"conversationId": conv_id, "workspacePath": str(self.workspace)}, home=self.kb_home)
            # Step 1: initial PreInvocation before step 2 [Message] -> empty prompt, no triage/recall.
            t1 = _injected_text(self._pre(conv_id, steps=1))
            self.assertIn("[Sulde advisory-v1]", t1)
            self.assertNotIn(pt.TRIAGE_HEADER, t1)
            self.assertEqual((kb_calls, mem_calls), ([], []))

            # Step 2: parent task arrives as SYSTEM_MESSAGE [Message]; omit transcriptPath to test brain probe!
            _write_jsonl(
                transcript,
                [
                    _hook_row(0, "SessionStart", "[Sulde 主动确认协议 / advisory-v1]"),
                    _hook_row(1, "PreInvocation", "[Sulde advisory-v1]"),
                    _subagent_msg_row(2, "3fa3c44a-b9b9-4f85-82d4-c5928d1c4d45", SYSTEMIC_SUBAGENT_PROMPT),
                ],
            )
            norm = AGY_ADAPTER.normalize_agy_payload(
                "PreInvocation",
                {"conversationId": conv_id, "workspacePath": str(self.workspace), "lastUserInput": ""},
            )
            self.assertEqual(norm["prompt"], SYSTEMIC_SUBAGENT_PROMPT)
            self.assertEqual(norm["prompt_source"], "transcript_message")
            self.assertEqual(norm["turn_anchor_step"], 2)
            self.assertEqual(Path(norm["transcript_path"]), transcript)

            # Step 3: PreInvocation fires triage + diag + goal + recall ONCE; read-only keeps reuse off.
            out_step3 = self._pre(conv_id, steps=3)
            self.assertFalse(_collect_keys(out_step3) & FORBIDDEN_VETO_KEYS)
            t3 = _injected_text(out_step3)
            for expected in (pt.TRIAGE_HEADER, "[Sulde 主动诊断", "[Sulde 目标对齐]", "[sulde-kb]", "[sulde-mem]"):
                self.assertIn(expected, t3)
            self.assertNotIn("[Sulde 主动复用辅助", t3)
            self.assertEqual((len(kb_calls), len(mem_calls)), (1, 1))

            # Steps 4..N with incrementing initialNumSteps MUST NOT repeat anything.
            for steps in (5, 7, 11, 16):
                self.assertEqual(self._pre(conv_id, steps=steps), {"terminationBehavior": ""})
            self.assertEqual((len(kb_calls), len(mem_calls)), (1, 1))

        # Stop hook MUST NOT ingest SYSTEM_MESSAGE [Message] into memory.db (only PLANNER_RESPONSE).
        with transcript.open("ab") as handle:
            planner = {
                "step_index": 8, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
                "created_at": "2026-11-30T02:01:00Z",
                "content": "Completed read-only 503 root-cause report with systemic class 2, 3, 4, 6 evidence.",
            }
            handle.write((json.dumps(planner, ensure_ascii=False) + "\n").encode("utf-8"))
        stop_res = AGY_ADAPTER.handle_event(
            "Stop",
            {"conversationId": conv_id, "workspacePath": str(self.workspace), "transcriptPath": str(transcript), "lastUserInput": ""},
            home=self.kb_home,
        )
        self.assertEqual(stop_res, {"decision": ""})
        with closing(sqlite3.connect(self.db_path)) as conn:
            rows = conn.execute("SELECT role, content FROM mem_entries ORDER BY id").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "assistant")
        self.assertIn("Completed read-only 503", rows[0][1])

    def test_subagent_readonly_query_greeting_and_coordinator_isolation(self) -> None:
        with mock.patch.object(AGY_ADAPTER.kb_recall, "collect", return_value=[]), \
             mock.patch.object(AGY_ADAPTER.mem_recall, "collect", return_value=[]):
            for idx, msg in enumerate(("查看 git status 和 main 分支日志", "你好")):
                tpath = self.root / f"quiet-sub-{idx}.jsonl"
                _write_jsonl(tpath, [_subagent_msg_row(2, "coord-1", msg)])
                text = _injected_text(self._pre(f"sub-quiet-0000{idx}", steps=3, transcript=tpath))
                self.assertNotIn(pt.TRIAGE_HEADER, text)
                self.assertNotIn("[Sulde 主动诊断", text)
                self.assertNotIn("[Sulde 主动复用辅助", text)

        coord_transcript = self.root / "coordinator.jsonl"
        _write_jsonl(coord_transcript, [_user_input_row(0, "查看 main 分支状态"), _subagent_msg_row(10, "subagent-99", SYSTEMIC_SUBAGENT_PROMPT)])
        coord_norm = AGY_ADAPTER.normalize_agy_payload(
            "PreInvocation",
            {"conversationId": "coord-main-0001", "workspacePath": str(self.workspace), "transcriptPath": str(coord_transcript), "lastUserInput": "查看 main 分支状态"},
        )
        self.assertEqual((coord_norm["prompt"], coord_norm["prompt_source"], coord_norm["turn_anchor_step"]), ("查看 main 分支状态", "last_user_input", 0))

        superseded_transcript = self.root / "superseded.jsonl"
        _write_jsonl(superseded_transcript, [_subagent_msg_row(2, "parent-1", SYSTEMIC_SUBAGENT_PROMPT), _user_input_row(10, "查看 git status")])
        sup_norm = AGY_ADAPTER.normalize_agy_payload(
            "PreInvocation",
            {"conversationId": "sup-conv-000001", "workspacePath": str(self.workspace), "transcriptPath": str(superseded_transcript), "lastUserInput": ""},
        )
        self.assertEqual(sup_norm["prompt"], "")
        self.assertNotIn("prompt_source", sup_norm)

        bad_norm = AGY_ADAPTER.normalize_agy_payload(
            "PreInvocation",
            {"conversationId": "../../etc/passwd", "workspacePath": str(self.workspace), "lastUserInput": ""},
        )
        self.assertEqual((bad_norm["transcript_path"], bad_norm["prompt"]), ("", ""))


class TestAgySameTurnDedupAndTierMonotonicity(_IsolatedAgyParityMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._init_env("sulde-v0106-dedup-")

    def _prompt_turn_state(self, conv_id: str) -> dict:
        path = self.kb_home / "advisory" / "prompt-turns" / f"{hashlib.sha256(conv_id.encode('utf-8')).hexdigest()}.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def test_incrementing_initial_num_steps_emits_once_and_does_not_churn_prompt_turns(self) -> None:
        conv_id = "conv-same-turn-3fa3c44a"
        transcript = self.root / "top-level.jsonl"
        edit_prompt = "修复 src/alpha.py 的 parse_alpha 多副本 SQLite 锁死回归 bug"
        _write_jsonl(transcript, [_user_input_row(3088, edit_prompt)])
        recall_count = 0

        def fake_kb(_payload, *, home=None):
            nonlocal recall_count
            recall_count += 1
            return ["[sulde-kb] id=kb-1 SQLite lock guidance"]

        with mock.patch.object(AGY_ADAPTER.kb_recall, "collect", side_effect=fake_kb), \
             mock.patch.object(AGY_ADAPTER.mem_recall, "collect", return_value=[]):
            t1 = _injected_text(self._pre(conv_id, steps=3089, prompt=edit_prompt, transcript=transcript))
            for expected in ("[Sulde advisory-v1]", "[Sulde 主动诊断", pt.TRIAGE_HEADER, "[Sulde 主动复用辅助", "[sulde-kb]"):
                self.assertIn(expected, t1)
            self.assertEqual((recall_count, self._prompt_turn_state(conv_id)["turns"]), (1, 1))

            with transcript.open("ab") as handle:
                pad_row = {"step_index": 3090, "source": "MODEL", "type": "GENERIC", "content": "Z" * (600 * 1024)}
                handle.write((json.dumps(pad_row) + "\n").encode("utf-8"))

            for step_num in (3093, 3097, 3100, 3104, 3110, 3125):
                self.assertEqual(
                    self._pre(conv_id, steps=step_num, prompt=edit_prompt, transcript=transcript),
                    {"terminationBehavior": ""},
                )
            self.assertEqual((recall_count, self._prompt_turn_state(conv_id)["turns"]), (1, 1))

            # Identical prompt text on a genuinely NEW user turn (step_index=3130) re-triggers once + refreshes >512 KiB.
            with transcript.open("ab") as handle:
                handle.write((json.dumps(_user_input_row(3130, edit_prompt), ensure_ascii=False) + "\n").encode("utf-8"))
            t2 = _injected_text(self._pre(conv_id, steps=3131, prompt=edit_prompt, transcript=transcript))
            for expected in ("Sulde 主动确认协议", "[Sulde 主动诊断", "[sulde-kb]"):
                self.assertIn(expected, t2)
            self.assertEqual((recall_count, self._prompt_turn_state(conv_id)["turns"]), (2, 2))

            # Immediately following step after periodic_refresh MUST NOT bounce compact -> anchor!
            self.assertEqual(
                self._pre(conv_id, steps=3135, prompt=edit_prompt, transcript=transcript),
                {"terminationBehavior": ""},
            )
            self.assertEqual(AGY_DEDUP.load_state_snapshot(conv_id, self.kb_home)["advisory_tier"], "compact")

    def test_no_transcript_fallback_key_and_compact_full_monotonicity_and_risk(self) -> None:
        conv_id = "conv-no-transcript-1"
        prompt = "排查 503 根因并给出方案"
        with mock.patch.object(AGY_ADAPTER.kb_recall, "collect", return_value=[]), \
             mock.patch.object(AGY_ADAPTER.mem_recall, "collect", return_value=[]):
            self.assertIn("[Sulde 主动诊断", _injected_text(self._pre(conv_id, steps=10, prompt=prompt)))
            self.assertEqual(self._pre(conv_id, steps=14, prompt=prompt), {"terminationBehavior": ""})
            self.assertTrue(AGY_DEDUP.load_state_snapshot(conv_id, self.kb_home)["turn_key"].startswith("prompt:"))

            compact_dir = self.kb_home / "advisory" / "compacted"
            compact_dir.mkdir(parents=True, exist_ok=True)
            flag = compact_dir / f"{hashlib.sha256(conv_id.encode('utf-8')).hexdigest()}.flag"
            flag.write_text("1", encoding="utf-8")
            self.assertIn("Sulde 主动确认协议", _injected_text(self._pre(conv_id, steps=18, prompt=prompt)))
            self.assertFalse(flag.exists())

            # Next step MUST NOT bounce compact -> anchor.
            self.assertEqual(self._pre(conv_id, steps=22, prompt=prompt), {"terminationBehavior": ""})
            self.assertEqual(AGY_DEDUP.load_state_snapshot(conv_id, self.kb_home)["advisory_tier"], "compact")

            # Upgrade compact -> full emits immediately; subsequent full -> anchor does NOT bounce.
            with mock.patch.dict(os.environ, {"SULDE_VERBOSE_GUIDANCE": "1"}, clear=False):
                self.assertIn("PreToolUse 提示发生在调用发起后", _injected_text(self._pre(conv_id, steps=24, prompt=prompt)))
            self.assertEqual(self._pre(conv_id, steps=26, prompt=prompt), {"terminationBehavior": ""})
            self.assertEqual(AGY_DEDUP.load_state_snapshot(conv_id, self.kb_home)["advisory_tier"], "full")

            # risk_changed still overrides monotonic suppression immediately.
            t_risk = _injected_text(
                self._pre(
                    conv_id,
                    steps=28,
                    prompt=prompt,
                    tool_call={"name": "run_command", "args": {"CommandLine": "rm -rf /tmp/stale"}, "id": "r1"},
                )
            )
            self.assertIn("[Sulde 风险提示", t_risk)
            self.assertIn("[Sulde advisory-v1]", t_risk)

    def test_agy_uses_512k_step_while_codex_keeps_128k_step(self) -> None:
        self.assertEqual(guardian.AGY_TRANSCRIPT_STEP_BYTES, 512 * 1024)
        self.assertEqual(guardian.CODEX_TRANSCRIPT_STEP_BYTES, 128 * 1024)

        agy_tp = self.root / "agy-rollout.jsonl"
        codex_tp = self.root / "codex-rollout.jsonl"
        agy_tp.write_bytes(b"a" * 1024)
        codex_tp.write_bytes(b"c" * 1024)

        # Turn 1 initializes baseline bucket=0 for both.
        self.assertEqual(
            guardian.select_guidance("PreInvocation", {"session_id": "agy-s1", "client": "agy", "transcript_path": str(agy_tp)}, home=self.kb_home),
            guardian.GUIDANCE_ANCHOR,
        )
        self.assertEqual(
            guardian.select_guidance("UserPromptSubmit", {"session_id": "cdx-s1", "client": "codex", "transcript_path": str(codex_tp)}, home=self.kb_home),
            guardian.GUIDANCE_ANCHOR,
        )

        # Grow both to 200 KiB: Codex refreshes (>128 KiB), AGY stays anchor (<512 KiB).
        agy_tp.write_bytes(b"a" * (200 * 1024))
        codex_tp.write_bytes(b"c" * (200 * 1024))
        self.assertEqual(
            guardian.select_guidance("PreInvocation", {"session_id": "agy-s1", "client": "agy", "transcript_path": str(agy_tp)}, home=self.kb_home, same_turn=False),
            guardian.GUIDANCE_ANCHOR,
        )
        self.assertEqual(
            guardian.select_guidance("UserPromptSubmit", {"session_id": "cdx-s1", "client": "codex", "transcript_path": str(codex_tp)}, home=self.kb_home),
            guardian.GUIDANCE_COMPACT,
        )

        # Grow AGY to 550 KiB: same_turn=True stays anchor, new turn (same_turn=False) refreshes to COMPACT.
        agy_tp.write_bytes(b"a" * (550 * 1024))
        self.assertEqual(
            guardian.select_guidance("PreInvocation", {"session_id": "agy-s1", "client": "agy", "transcript_path": str(agy_tp)}, home=self.kb_home, same_turn=True),
            guardian.GUIDANCE_ANCHOR,
        )
        self.assertEqual(
            guardian.select_guidance("PreInvocation", {"session_id": "agy-s1", "client": "agy", "transcript_path": str(agy_tp)}, home=self.kb_home, same_turn=False),
            guardian.GUIDANCE_COMPACT,
        )


class TestSecurityPrivacyAndCrossPlatformPaths(_IsolatedAgyParityMixin, unittest.TestCase):
    def setUp(self) -> None:
        self._init_env("sulde-v0106-sec-")

    def test_zero_raw_prompt_leak_zero_veto_keys_and_clean_event_contract(self) -> None:
        sentinel = "PRIVATE_SUBAGENT_SECRET_SENTINEL_88421"
        conv_id = "conv-privacy-88421"
        transcript = self.root / "privacy-sub.jsonl"
        _write_jsonl(transcript, [_subagent_msg_row(2, "coord-priv", f"{SYSTEMIC_SUBAGENT_PROMPT} {sentinel}")])

        with mock.patch.object(AGY_ADAPTER.kb_recall, "collect", return_value=[]), \
             mock.patch.object(AGY_ADAPTER.mem_recall, "collect", return_value=[]):
            resp = AGY_ADAPTER.handle_event(
                "PreInvocation",
                {
                    "conversationId": conv_id,
                    "workspacePath": str(self.workspace),
                    "transcriptPath": str(transcript),
                    "initialNumSteps": 3,
                    "lastUserInput": "",
                },
                home=self.kb_home,
            )
        self.assertFalse(_collect_keys(resp) & FORBIDDEN_VETO_KEYS)
        self.assertIn(pt.TRIAGE_HEADER, _injected_text(resp))

        # Check observations.jsonl, agy-hook-state/*.json, prompt-turns/*.json, agy-session-meta.json.
        persisted_files = [
            self.kb_home / "advisory" / "observations.jsonl",
            self.kb_home / "runtime" / "agy-session-meta.json",
            *list((self.kb_home / "runtime" / "agy-hook-state").glob("*.json")),
            *list((self.kb_home / "advisory" / "prompt-turns").glob("*.json")),
        ]
        self.assertGreaterEqual(len(persisted_files), 4)
        for path in persisted_files:
            raw = path.read_text(encoding="utf-8")
            self.assertNotIn(sentinel, raw, f"Raw prompt sentinel leaked into {path}")

        snapshot = EVENT_OBSERVER.collect_snapshot(self.kb_home, use_cache=False, persist_cache=False)
        summary = snapshot["summary"]
        self.assertEqual(summary["contract_violations"], 0, summary)
        self.assertEqual(summary["invalid_rows"], 0, summary)
        self.assertIs(summary["contract_healthy"], True)

    def test_cross_platform_path_strings_and_missing_home_env_fail_soft(self) -> None:
        # Both POSIX-style forward slashes and native paths work when transcript exists.
        transcript = self.root / "xplat-sub.jsonl"
        _write_jsonl(transcript, [_subagent_msg_row(2, "coord-xplat", SYSTEMIC_SUBAGENT_PROMPT)])
        for path_str in (str(transcript), transcript.as_posix()):
            norm = AGY_ADAPTER.normalize_agy_payload(
                "PreInvocation",
                {
                    "conversationId": "conv-xplat-0001",
                    "workspacePath": str(self.workspace),
                    "transcriptPath": path_str,
                    "lastUserInput": "",
                },
            )
            self.assertEqual(norm["prompt_source"], "transcript_message")
            self.assertEqual(norm["turn_anchor_step"], 2)

        # Non-existent POSIX / macOS / Windows path strings fail soft cleanly.
        for fake_path in (
            '/Us' 'ers/alice/.gemini/antigravity-cli/brain/11111111/transcript.jsonl',
            '/ho' 'me/bob/.gemini/antigravity-cli/brain/22222222/transcript.jsonl',
            'Z' ':\\nonexistent\\.gemini\\antigravity-cli\\brain\\33333333\\transcript.jsonl',
        ):
            norm = AGY_ADAPTER.normalize_agy_payload(
                "PreInvocation",
                {"conversationId": "conv-xplat-miss", "transcriptPath": fake_path, "lastUserInput": ""},
            )
            self.assertEqual(norm["prompt"], "")
            self.assertNotIn("turn_anchor_step", norm)

        # Path.home() raising RuntimeError (missing HOME/USERPROFILE) fails soft cleanly.
        with mock.patch.object(Path, "home", side_effect=RuntimeError("no home")):
            norm = AGY_ADAPTER.normalize_agy_payload(
                "PreInvocation",
                {"conversationId": "34d05374-4cc8-47a1-ba2b-d5aca30db00e", "lastUserInput": ""},
            )
            self.assertEqual(norm["prompt"], "")
            self.assertEqual(norm["transcript_path"], "")

        # Symlink ancestor under ~/.gemini/antigravity-cli/brain fails soft cleanly.
        conv_sym = "a061c727-89e1-44ac-8ddc-42aca7c2a193"
        sym_tp = (
            self.home / ".gemini" / "antigravity-cli" / "brain" / conv_sym
            / ".system_generated" / "logs" / "transcript.jsonl"
        )
        _write_jsonl(sym_tp, [_subagent_msg_row(2, "coord-sym", SYSTEMIC_SUBAGENT_PROMPT)])
        with mock.patch.object(AGY_ADAPTER, "has_symlink_ancestor", return_value=True):
            norm_sym = AGY_ADAPTER.normalize_agy_payload(
                "PreInvocation",
                {"conversationId": conv_sym, "lastUserInput": ""},
            )
            self.assertEqual(norm_sym["prompt"], "")
            self.assertEqual(norm_sym["transcript_path"], "")


if __name__ == "__main__":
    unittest.main()
