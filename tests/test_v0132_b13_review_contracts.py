"""S1 contract & hermetic FTS5 tests for v0.13.2 B-13 Task 3 review specs and ap-0262."""

from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import re
import tempfile
import unittest

from sulde.advisory import evo_audit, verification_taxonomy as vt
from sulde.loader import load_module, load_runtime_module

ROOT = Path(__file__).resolve().parents[1]
SED = load_module(ROOT / "scripts" / "kb" / "sedimentation_schema.py", name="b13_sed_schema")
for _mod in ("storage", "search_contract", "common", "kb_fts_fastpath"):
    load_runtime_module(f"tools/kb-index/{_mod}.py", name=_mod)
import common as kb_common
import kb_fts_fastpath

CARD_REL = "knowledge/anti-patterns/0262-test-bloat-revert-green-and-unverified-perf-revert.md"
_ASCII_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{1,63}")
_CJK_RE = re.compile(r"[\u3400-\u9fff]+")
_SHARED = ("Test LoC vs Prod LoC", "Revert-Must-Fail", "Performance: None, because ...", "Revert Residue:", "ap-0262")
TARGETS: tuple[tuple[str, str], ...] = (
    ("spec/verification-taxonomy.md", "## 8. Anti-Test-Bloat, Revert-Must-Fail & Structured Disclosure Contract"),
    ("spec/task-authoring.md", "[verification-taxonomy.md](verification-taxonomy.md)"),
    ("skills/coordinator/writing-task-md/SKILL.md", "spec/verification-taxonomy.md"),
    ("skills/dev/code-review/SKILL.md", "spec/verification-taxonomy.md"),
    ("skills/coordinator/handoff-code-review/SKILL.md", "spec/verification-taxonomy.md"),
)


def _fts_seg(text: str) -> str:
    toks = [m.lower() for m in _ASCII_RE.findall(text)]
    for run in _CJK_RE.findall(text):
        toks.extend(run[i : i + n] for n in (2, 3) for i in range(max(0, len(run) - n + 1)))
    return " ".join(toks)


_SYNTH_AP_0262 = (
    "---\ndoc_id: ap-0262\ncontainer: anti-patterns\nplatform: cross\n"
    "summary: Anti-test-bloat Revert-Must-Fail and Structured Disclosure\nsedimentation_schema: 2\nproblem_type: design-decision\nevidence_status: verified\n---\n\n"
    "# 0262 — Anti-test-bloat Revert-Must-Fail and Structured Disclosure\n\n- **平台**：cross\n\n"
    "## 问题原型\n\nanti-test-bloat Test LoC vs Prod LoC Revert-Must-Fail Revert Residue git revert Performance None because 测试膨胀 回滚残留\n\n"
    "## ❌ 错误\n\n使用双边假 Mock、泄露探针标签或省略结构化验证披露。\n\n"
    "## 为什么错\n\n破坏验收真值闭环（anti-test-bloat Test LoC vs Prod LoC Revert-Must-Fail Revert Residue git revert Performance None because 测试膨胀 回滚残留）。\n\n"
    "## 适用边界\n\n适用于跨模块工程验收与安全治理；纯只读静态说明不触发。\n\n"
    "## 判定样本\n\n### 路由正例\n\n"
    "- **输入**：处理 anti-test-bloat Test LoC vs Prod LoC Revert-Must-Fail Revert Residue git revert Performance None because 测试膨胀 回滚残留 相关验收门禁\n- **预期**：apply\n- **原因**：命中核心验收契约\n- **来源**：constructed\n\n"
    "### 路由反例\n\n- **输入**：查看命令行帮助文本\n- **预期**：skip\n- **原因**：无状态变更与评测探针\n- **来源**：constructed\n\n"
    "### 执行合格例\n\n- **做法或输出**：完整满足真值契约并通过回归验证\n- **预期**：pass\n- **原因**：闭环核验通过\n- **来源**：constructed\n\n"
    "### 执行失败例\n\n- **做法或输出**：跳过门禁或放宽断言阈值\n- **预期**：fail\n- **原因**：违反防退化不变量\n- **来源**：constructed\n\n"
    "## ✅ 正确\n\n按规范执行 anti-test-bloat Test LoC vs Prod LoC Revert-Must-Fail Revert Residue git revert Performance None because 测试膨胀 回滚残留 校验并独立复核。\n\n"
    "## 消费与防复发\n\n由公开规范、Skill 与回归单测共同消费。\n"
)

class TestB13ReviewContracts(unittest.TestCase):
    """Verify Task 3 specs, Skills, ap-0262 schema/INDEX/MANIFEST, and FTS5 #1 rank."""

    def test_specs_skills_anchors_lf_and_frozen_budgets(self) -> None:
        self.assertEqual((evo_audit.MAX_PRE_INVOCATION_CHARS, vt.MAX_COMPACT_CUE_CHARS, len(vt.P0_VETO_RULES)), (900, 92, 4))
        for rel, anchor in TARGETS:
            raw = (ROOT / rel).read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf") or b"\r" in raw or not raw.endswith(b"\n"), f"LF/BOM error: {rel}")
            text = raw.decode("utf-8")
            for tok in (anchor, *_SHARED):
                self.assertIn(tok, text, f"missing {tok!r} in {rel}")

    def test_ap_0262_v2_schema_index_and_manifest(self) -> None:
        manifest = json.loads((ROOT / "knowledge" / "MANIFEST.json").read_text(encoding="utf-8"))
        if (ROOT / CARD_REL).is_file():
            text = (ROOT / CARD_REL).read_text(encoding="utf-8")
            self.assertIn(CARD_REL, {d["path"] for d in manifest["documents"]})
        else:
            text = _SYNTH_AP_0262
            self.assertEqual(manifest["document_count"], 0)
        self.assertEqual(SED.validate_document(text, root=ROOT, require_v2=True), [])
        self.assertIsNone(SED.PLACEHOLDER_RE.search(text))
        f, _ = SED.split_document(text)
        self.assertEqual((f["doc_id"], f["problem_type"], f["evidence_status"], f["platform"]), ("ap-0262", "design-decision", "verified", "cross"))

    def test_hermetic_sqlite_fts5_ranks_ap_0262_first(self) -> None:
        cards = sorted(p for p in (ROOT / "knowledge" / "anti-patterns").glob("*.md") if p.name not in {"INDEX.md", "README.md"})
        with tempfile.TemporaryDirectory() as tmp:
            seed_root = ROOT
            if not cards:
                seed_root = Path(tmp) / "seed"
                synth_p = seed_root / CARD_REL
                synth_p.parent.mkdir(parents=True, exist_ok=True)
                synth_p.write_text(_SYNTH_AP_0262, encoding="utf-8")
                cards = [synth_p]
            db_path = Path(tmp) / "isolated-kb.db"
            with closing(kb_common.connect(db_path)) as conn:
                kb_common.create_schema(conn)
                for path in cards:
                    doc = kb_common.parse_document(seed_root, path.relative_to(seed_root))
                    for ch in kb_common.chunks_for(doc):
                        cur = conn.execute(
                            "INSERT INTO chunks(chunk_id, doc_id, title, section, role, container, platform, problem_type, evidence_status, source_path, text) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (ch.chunk_id, ch.doc_id, ch.title, ch.section, ch.role, ch.container, ch.platform, ch.problem_type, ch.evidence_status, ch.source_path, ch.text),
                        )
                        conn.execute("INSERT INTO chunks_fts(rowid, seg_text) VALUES (?, ?)", (cur.lastrowid, _fts_seg(f"{ch.title}\n{ch.text}")))
                conn.commit()
            for q in ("anti-test-bloat Test LoC Revert-Must-Fail", "Revert Residue git revert Performance None because", "测试膨胀 Revert-Must-Fail 回滚残留"):
                hits = kb_fts_fastpath.search_kb_sqlite_fts(db_path, q, limit=5)
                self.assertTrue(hits and hits[0]["doc_id"] == "ap-0262", f"expected #1 ap-0262 for {q!r}, got {hits[:3]}")


if __name__ == "__main__":
    unittest.main()
