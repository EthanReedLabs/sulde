#!/usr/bin/env python3
"""Unit and integration tests for scripts/kb/session_telemetry_audit.py."""

from __future__ import annotations

import hashlib, importlib.util, io, json, os, sqlite3, tempfile, time, unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
MOD_PATH = REPO_ROOT / "scripts" / "kb" / "session_telemetry_audit.py"
SPEC = importlib.util.spec_from_file_location("session_telemetry_audit", MOD_PATH)
assert SPEC and SPEC.loader
AUDIT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(AUDIT)


def _snapshot_tree(root: Path) -> dict[str, tuple[int, str]]:
    snap: dict[str, tuple[int, str]] = {}
    for p in sorted(root.rglob("*")):
        rel = str(p.relative_to(root)).replace("\\", "/")
        if p.is_symlink():
            snap[rel] = (-1, "symlink")
        elif p.is_file():
            data = p.read_bytes()
            snap[rel] = (len(data), hashlib.sha256(data).hexdigest())
        elif p.is_dir():
            snap[rel] = (0, "dir")
    return snap


def _write_jsonl(path: Path, rows: list[dict | str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(r if isinstance(r, str) else json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")


def _build_memory_db(db_path: Path, now_iso: str) -> None:
    con = sqlite3.connect(str(db_path))
    try:
        con.executescript(
            "CREATE TABLE mem_entries (id INTEGER PRIMARY KEY, project TEXT, session_id TEXT, source_host TEXT, role TEXT, content TEXT, content_hash TEXT, ts TEXT, embedded INTEGER);"
            "CREATE TABLE mem_entities (name TEXT, type TEXT, first_seen TEXT);"
            "CREATE TABLE mem_edges (id INTEGER PRIMARY KEY, src TEXT, rel TEXT, dst TEXT);"
        )
        rows = [
            ('C' ':\\Users\\alice\\GitHub\\sulde', "s1", "agy", "user", "note", "h1", now_iso, 1),
            ('/Us' 'ers/bob/GitHub/synthetic-agent', "s2", "codex", "assistant", "note", "h2", now_iso, 1),
            ('/ho' 'me/carol/work/SyntheticProjects', "s3", "claude", "user", "note", "h3", "2020-01-01T00:00:00Z", 0),
        ]
        con.executemany("INSERT INTO mem_entries (project,session_id,source_host,role,content,content_hash,ts,embedded) VALUES (?,?,?,?,?,?,?,?)", rows)
        con.executemany("INSERT INTO mem_entities VALUES (?,?,?)", [("Sulde", "system", now_iso), ("AGY", "host", now_iso)])
        con.execute("INSERT INTO mem_edges (src,rel,dst) VALUES ('Sulde','runs_on','AGY')")
        con.commit()
    finally:
        con.close()


def _seed_sessions(base: Path) -> tuple[Path, Path, Path]:
    brain, codex, claude = base / "brain", base / "codex", base / "claude"
    _write_jsonl(
        brain / "aaaa1111-0000-0000-0000-000000000001" / ".system_generated" / "logs" / "transcript.jsonl",
        [
            {"type": "SYSTEM_MESSAGE", "source": "SYSTEM_SDK", "content": "The following system message was injected by a SessionStart hook:\n[Sulde 主动确认协议 / advisory-v1]"},
            {"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": '请只读分析不要修改 C' ':\\Users\\alice\\GitHub\\sulde token sk-' 'SecretTestToken1234567890 email alice@example.com 138' '12345678'},
            {"type": "SYSTEM_MESSAGE", "source": "SYSTEM", "content": "[swarm] new board message #12"},
            {"type": "SYSTEM_MESSAGE", "source": "SYSTEM_SDK", "content": "The following system message was injected by a PreInvocation hook:\n[Sulde 主动确认协议 / advisory-v1]\n[Sulde 问题定性分诊；仅建议，不改变权限]\n[Sulde 主动诊断；建议不是缺陷结论]\n[Sulde 主动复用辅助；仅建议，不改变权限]"},
            {"type": "SYSTEM_MESSAGE", "source": "SYSTEM_SDK", "content": "The following system message was injected by a PreInvocation hook:\n[Sulde advisory-v1]\n[Sulde 主动诊断；建议不是缺陷结论]"},
            {"type": "PLANNER_RESPONSE", "source": "MODEL", "thinking": "按 spec/problem-triage.md 7类问题归类 contract_drift 并调用 engineering_query 确认授权 boundary", "tool_calls": [{"name": "read_file"}]},
            {"type": "SYSTEM_MESSAGE", "source": "SYSTEM_SDK", "content": "The following system message was injected by a PostInvocation hook:\n[Sulde 问题提示；当前调用]"},
            "{corrupt json line",
        ],
    )
    _write_jsonl(
        brain / "bbbb2222-0000-0000-0000-000000000002" / ".system_generated" / "logs" / "transcript.jsonl",
        [
            {"type": "SYSTEM_MESSAGE", "source": "SYSTEM_SDK", "content": "The following system message was injected by a SessionStart hook:\n[Sulde advisory-v1]"},
            {"type": "SYSTEM_MESSAGE", "source": "SYSTEM_SDK", "content": "The following system message was injected by a PreInvocation hook:\n[Sulde advisory-v1]"},
            {"type": "SYSTEM_MESSAGE", "source": "SYSTEM", "content": '[Message] timestamp=2026-11-30 sender=parent content=Investigate C' ':\\workspace\\synthetic-agent bug'},
            {"type": "PLANNER_RESPONSE", "source": "MODEL", "thinking": "Checking files"},
        ],
    )
    _write_jsonl(
        brain / "cccc3333-0000-0000-0000-000000000003" / ".system_generated" / "logs" / "transcript.jsonl",
        [
            {"type": "SYSTEM_MESSAGE", "source": "SYSTEM", "content": '<swarm_worker> Active Workspaces: - C' ':\\workspace\\synthetic-repo'},
            {"type": "PLANNER_RESPONSE", "source": "MODEL", "thinking": "Working on swarm slice"},
        ],
    )
    _write_jsonl(
        codex / "2026" / "11" / "rollout-dddd4444.jsonl",
        [
            {"type": "session_meta", "payload": {"id": "dddd4444-1111", "cwd": 'C' ':\\Users\\alice\\GitHub\\SyntheticProjects', "parent_thread_id": "parent1"}},
            {"type": "world_state", "payload": {"hooks": ["Stop", "SessionStart", "UserPromptSubmit"]}},
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "Analyze resume flow"}},
            {"type": "response_item", "payload": {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": ("prefix " * 150) + "UserPromptSubmit [Sulde advisory-v1] [Sulde 问题定性分诊；仅建议，不改变权限]"}]}},
            {"type": "response_item", "payload": {"type": "message", "role": "assistant", "content": "问题定性 contract_drift 确认"}},
            {"type": "event_msg", "payload": {"hook_event_name": "Stop"}},
        ],
    )
    _write_jsonl(
        claude / "proj-resume" / "eeee5555.jsonl",
        [
            {"type": "attachment", "cwd": '/Us' 'ers/bob/GitHub/SyntheticProjects', "isSidechain": False, "attachment": {"type": "hook_additional_context", "hookEvent": "SessionStart", "additionalContext": "[Sulde 主动确认协议 / advisory-v1]"}},
            {"type": "user", "cwd": '/Us' 'ers/bob/GitHub/SyntheticProjects', "message": {"content": "Check layout"}},
            {"type": "attachment", "cwd": '/Us' 'ers/bob/GitHub/SyntheticProjects', "isSidechain": False, "attachment": {"type": "hook_additional_context", "hookEvent": "UserPromptSubmit", "additionalContext": "[Sulde advisory-v1]"}},
            {"type": "attachment", "cwd": '/Us' 'ers/bob/GitHub/SyntheticProjects', "isSidechain": True, "attachment": {"type": "hook_success", "hookEvent": "PostToolUse", "content": ""}},
            {"type": "assistant", "message": {"content": "Reviewed cleanly"}},
        ],
    )
    return brain, codex, claude


def _seed_kb_home(base: Path) -> Path:
    now_ts = time.time()
    now_iso = datetime.fromtimestamp(now_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    kb = base / "kb"
    kb.mkdir(parents=True, exist_ok=True)
    _build_memory_db(kb / "memory.db", now_iso)
    _write_jsonl(
        kb / "recall-log.jsonl",
        [
            {"ts": now_iso, "source": "mem", "source_host": "agy", "injected": ["item1"], "top_scores": [0.85], "cli_status": "ok"},
            {"ts": now_iso, "source": "kb", "source_host": "agy", "injected": [], "top_scores": [0.42], "cli_status": "ok"},
            {"ts": now_iso, "source": "mem", "source_host": "codex", "injected": [], "top_scores": [], "cli_status": "empty"},
        ],
    )
    _write_jsonl(
        kb / "mem-adoption-health.jsonl",
        [{"ts": now_iso, "status": "skipped", "skip_reason": "no_transcript"}, {"ts": now_iso, "status": "skipped", "skip_reason": "no_latest_recall"}, {"ts": now_iso, "status": "adopted"}],
    )
    _write_jsonl(
        kb / "advisory" / "observations.jsonl",
        [
            {"schema": "sulde-advisory-v1", "event": "PreInvocation", "time_ns": int(now_ts * 1e9), "session_sha256": "abc"},
            {"schema": "sulde-advisory-v1", "event": "PostInvocation", "time_ns": int(now_ts * 1e9), "session_sha256": "abc"},
        ],
    )
    _write_jsonl(kb / "host-delivery-observations.jsonl", [{"schema": "sulde-host-delivery-v1", "event": "SessionStart", "ts": now_iso}])
    (kb / "runtime" / "agy-hook-state").mkdir(parents=True, exist_ok=True)
    (kb / "runtime" / "agy-hook-state" / "s1.json").write_text(json.dumps({"turn_key": "10:1234567890abcdef", "advisory_tier": "anchor", "updated_at": now_ts}), encoding="utf-8")
    (kb / "runtime" / "agy-hook-state" / "s2.json").write_text(json.dumps({"turn_key": "12:e3b0c44298fc1c14", "advisory_tier": "anchor", "updated_at": now_ts - 10 * 86400}), encoding="utf-8")
    (kb / "advisory" / "prompt-turns").mkdir(parents=True, exist_ok=True)
    (kb / "advisory" / "prompt-turns" / "p1.json").write_text(json.dumps({"turns": 150, "bucket": 12}), encoding="utf-8")
    (kb / "advisory" / "prompt-turns" / "p2.json").write_text(json.dumps({"turns": 4, "bucket": 0}), encoding="utf-8")
    (kb / "runtime" / "hook-failures").mkdir(parents=True, exist_ok=True)
    (kb / "runtime" / "hook-failures" / "f1.json").write_text(json.dumps({"error_kind": "timeout", "hook_event": "PreInvocation", "provider": "agy"}), encoding="utf-8")
    (kb / "runtime" / "agy-session-meta.json").write_text(
        json.dumps({"aaaa1111-0000-0000-0000-000000000001": {"cwd": 'C' ':\\Users\\alice\\GitHub\\sulde', "project": "synthetic-repo"}}), encoding="utf-8"
    )
    (kb / "harvest.stderr.log").write_text(
        'ERROR failed reading C' ':\\Users\\alice\\secret.txt with Bea' 'rer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abc1234567890 ghp' '_1234567890abcdef1234567890\n',
        encoding="utf-8",
    )
    return kb


class TestSessionTelemetryAudit(unittest.TestCase):
    def test_five_dimensions_and_strict_readonly_invariant(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            brain, codex, claude = _seed_sessions(root)
            kb = _seed_kb_home(root)
            dirs = {"brain": brain, "codex": codex, "claude": claude, "kb": kb}
            pre_snaps = {k: _snapshot_tree(v) for k, v in dirs.items()}
            pre_db_sha = hashlib.sha256((kb / "memory.db").read_bytes()).hexdigest()
            json_out, md_out = root / "outputs" / "baseline.json", root / "outputs" / "baseline.md"

            rc = AUDIT.main(["--days", "14", "--brain-dir", str(brain), "--codex-dir", str(codex), "--claude-dir", str(claude), "--kb-home", str(kb), "--json-out", str(json_out), "--md-out", str(md_out)])
            self.assertEqual(rc, 0)
            for k, v in dirs.items():
                self.assertEqual(pre_snaps[k], _snapshot_tree(v), f"Mutation detected under {k}")
            self.assertEqual(pre_db_sha, hashlib.sha256((kb / "memory.db").read_bytes()).hexdigest())
            self.assertFalse((kb / "memory.db-wal").exists() or (kb / "memory.db-shm").exists())

            rep = json.loads(json_out.read_text(encoding="utf-8"))
            md = md_out.read_text(encoding="utf-8")
            d1, d2, d3, d4, d5 = (rep["dimensions"][k] for k in ("1_hook_coverage", "2_precision_dedup_overhead", "3_delivery_adherence", "4_memory_and_recall", "5_health_errors_privacy"))
            self.assertEqual(d1["total_sessions_scanned"], 5)
            self.assertEqual(d1["by_session_type"]["top_level"]["hook_covered_sessions"], 1)
            self.assertEqual(d1["by_session_type"]["swarm_worker"]["hook_covered_sessions"], 0)
            self.assertEqual(d1["by_session_type"]["codex"]["hook_counts"].get("Stop", 0), 1)
            self.assertEqual(d1["by_session_type"]["claude"]["hook_counts"].get("UserPromptSubmit", 0), 1)
            self.assertEqual(d1["subagent_blind_spot"]["transcript_blindspot_sessions"], 1)
            self.assertEqual(d1["subagent_blind_spot"]["agy_hook_state_empty_prompt_sha"], 1)
            self.assertEqual((d2["same_turn_repeat_events"], d2["compact_anchor_bounces"], d2["readonly_reuse_fp_events"]), (1, 1, 1))
            self.assertEqual(d2["prompt_turns_churn"]["high_churn_ge_100"], 1)
            self.assertIn("cannot prove internal model reasoning", d3["observable_boundary"])
            self.assertEqual(d3["by_injection_type"]["triage"]["observable_adhered_sessions"], 2)
            self.assertEqual((d4["memory_db"]["total_entries"], d4["memory_db"]["within_window_entries"], d4["memory_db"]["graph_entities"], d4["memory_db"]["graph_edges"]), (3, 2, 2, 1))
            self.assertEqual((d4["recall_log"]["hit_count"], d4["recall_log"]["empty_count"], d4["recall_log"]["scored_but_uninjected_count"]), (1, 2, 1))
            self.assertEqual((d5["observations"]["total_records"], d5["agy_hook_state"]["expired_count"], d5["hook_failures"]["count"]), (2, 1, 1))
            self.assertTrue(d5["host_delivery_observations"]["found"] and d5["privacy_compliance"]["veto_keys_zero"] and d5["privacy_compliance"]["raw_prompt_leaks_zero"])

            combined = json_out.read_text(encoding="utf-8") + "\n" + md
            for forbidden in ("alice", "bob", "carol", "sk-SecretTestToken", "ghp_1234567890", "eyJhbGciOiJIUzI1NiJ9", '138' '12345678', "alice@example.com"):
                self.assertNotIn(forbidden, combined)

    def test_redaction_patterns_and_veto_leak_detection(self) -> None:
        raw = 'Path C' ':\\Users\\john\\p and /Us' 'ers/jane/p and /ho' 'me/dev/p sk-abc123456789012 ghp' '_1234567890abcdefghij Bearer tok_12345678901234 -----SyntheticProject----- api' '_key=mysecretvalue123 password=superpass test@example.com 139' '00139000 555-123-4567'
        red = AUDIT.redact_text(raw)
        for leaked in ("john", "jane", "dev", "sk-abc123", "ghp_12345", "tok_12345", "BEGIN RSA", "mysecretvalue123", "superpass", "test@example.com", '139' '00139000', "555-123-4567"):
            self.assertNotIn(leaked, red)
        self.assertEqual(red.count("<HOME>"), 3)
        with tempfile.TemporaryDirectory() as td:
            kb = Path(td) / "kb"
            _write_jsonl(kb / "advisory" / "observations.jsonl", [{"event": "PreInvocation", "permissionDecision": "deny", "lastUserInput": "raw secret prompt"}])
            pc = AUDIT.run_audit(14, None, None, None, kb, 50)["dimensions"]["5_health_errors_privacy"]["privacy_compliance"]
            self.assertFalse(pc["veto_keys_zero"] or pc["raw_prompt_leaks_zero"])
            self.assertEqual((pc["veto_key_hits"], pc["raw_prompt_leak_hits"]), (1, 1))

    def test_symlink_corrupt_and_stdout_cli_failsoft(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            kb = root / "kb"
            (kb / "advisory").mkdir(parents=True, exist_ok=True)
            (kb / "advisory" / "observations.jsonl").write_text("not json\n{}\n", encoding="utf-8")
            target = root / "outside.jsonl"
            target.write_text('{"event": "Stop", "permissionDecision": "deny"}\n', encoding="utf-8")
            symlink_created = False
            try:
                os.symlink(target, kb / "advisory" / "observations.link.jsonl")
                symlink_created = True
            except OSError:
                pass
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(AUDIT.main(["--days", "7", "--kb-home", str(kb), "--format", "json"]), 0)
            rep = json.loads(buf.getvalue())
            if symlink_created:
                self.assertEqual(rep["dimensions"]["5_health_errors_privacy"]["privacy_compliance"]["veto_key_hits"], 0)
            buf_md = io.StringIO()
            with redirect_stdout(buf_md):
                self.assertEqual(AUDIT.main(["--days", "7", "--kb-home", str(root / "nonexistent"), "--format", "md"]), 0)
            self.assertIn("# Sulde Multi-Session Telemetry Audit Baseline", buf_md.getvalue())

    def test_large_transcript_head_tail_and_window_limit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            brain = Path(td) / "brain"
            big_tp = brain / "ffff6666-0000" / ".system_generated" / "logs" / "transcript.jsonl"
            filler = {"type": "GENERIC", "source": "SYSTEM", "content": "x" * 2048}
            rows = [
                {"type": "SYSTEM_MESSAGE", "source": "SYSTEM", "content": '[Message] sender=coord content=Inspect C' ':\\workspace\\synthetic-repo'},
                *[filler for _ in range(1100)],
                {"type": "SYSTEM_MESSAGE", "source": "SYSTEM_SDK", "content": "The following system message was injected by a PreInvocation hook:\n[Sulde 问题定性分诊；仅建议，不改变权限]"},
                {"type": "PLANNER_RESPONSE", "source": "MODEL", "thinking": "spec/problem-triage.md contract_drift"},
            ]
            _write_jsonl(big_tp, rows)
            self.assertGreater(big_tp.stat().st_size, AUDIT.MAX_READ_BYTES)
            old_tp = brain / "99990000-0000" / ".system_generated" / "logs" / "transcript.jsonl"
            _write_jsonl(old_tp, [{"type": "USER_INPUT", "content": "old"}])
            old_ts = time.time() - 30 * 86400
            os.utime(old_tp, (old_ts, old_ts))

            rep = AUDIT.run_audit(14, brain, None, None, None, 10)
            d1 = rep["dimensions"]["1_hook_coverage"]
            self.assertEqual(d1["total_sessions_scanned"], 1)
            self.assertEqual(d1["by_session_type"]["invoke_subagent"]["sessions"], 1)
            self.assertEqual(d1["by_session_type"]["invoke_subagent"]["triage_triggers"], 1)

    def test_project_label_sanitization(self) -> None:
        self.assertEqual(AUDIT.sanitize_project_label('C' ':\\workspace\\synthetic-repo\\.worktrees\\dev'), "synthetic-repo")
        self.assertEqual(AUDIT.sanitize_project_label('D' ':\\SyntheticPortal'), "SyntheticPortal")
        self.assertEqual(AUDIT.sanitize_project_label('C' ':\\Users\\alice'), "home")
        self.assertEqual(AUDIT.sanitize_project_label(""), "unknown")


if __name__ == "__main__":
    unittest.main()
