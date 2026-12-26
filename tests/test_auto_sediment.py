#!/usr/bin/env python3
"""Isolated git/KB-home integration tests for auto-sediment."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]

from scripts.kb.file_lock import lock_exclusive_nonblocking, unlock
from tests.synthetic_sedimentation import write_examples


MOCK_LLM = '#!/usr/bin/env python3\nimport json\nimport os\nimport sys\nimport time\n\nprompt = sys.stdin.read()\ncounter = os.environ.get("MOCK_LLM_COUNT")\nif counter:\n    try:\n        count = int(open(counter, encoding="utf-8").read())\n    except (FileNotFoundError, ValueError):\n        count = 0\n    with open(counter, "w", encoding="utf-8") as handle:\n        handle.write(str(count + 1))\n\ndef emit(action, container="", target=None, doc_id=None, markdown="", reason="mock"):\n    print(json.dumps({\n        "action": action,\n        "container": container,\n        "target_doc_id": target,\n        "doc_id": doc_id,\n        "markdown": markdown,\n        "reason": reason,\n    }, ensure_ascii=False))\n\ndef v2_document(title, summary, error_text, cause_text, correct_text, *, doc_id="ap-9999", related="", extra=""):\n    related_line = f"related: [{related}]\\n" if related else ""\n    return f"""---\ndoc_id: {doc_id}\ncontainer: anti-patterns\nplatform: cross\nsummary: {summary}\nsedimentation_schema: 2\nproblem_type: bug-fix\nevidence_status: verified\n{related_line}---\n\n# {title}\n\n## 问题原型\n在受控知识写入任务中出现可观察偏差，期望形成可审计闭环，实际结果未满足约束。{extra}\n\n## ❌ 错误\n{error_text}\n\n## 为什么错\n{cause_text}；测试证据已经复现该行为并排除了无关的排版差异。\n\n## 适用边界\n适用于知识生成和合并；只读检索且不产生知识写入时不适用，证据不足时保留存疑。\n\n## 判定样本\n\n### 路由正例\n- **输入**：自动生成知识条目但没有审稿与验证闭环\n- **预期**：apply\n- **原因**：命中受控知识写入条件\n- **来源**：observed\n\n### 路由反例\n- **输入**：只读查询现有知识且不修改任何条目\n- **预期**：skip\n- **原因**：没有发生知识写入动作\n- **来源**：constructed\n\n### 执行合格例\n- **做法或输出**：生成审稿分支并通过结构和证据门禁\n- **预期**：pass\n- **原因**：形成可回读的验证闭环\n- **来源**：observed\n\n### 执行失败例\n- **做法或输出**：只写一段结论就直接宣称沉淀完成\n- **预期**：fail\n- **原因**：缺少边界样本和实际验收证据\n- **来源**：observed\n\n## ✅ 正确\n{correct_text}，并用独立读取与回归测试确认结果。\n\n## 消费与防复发\n由沉淀 Skill、结构校验器和集成测试共同消费；主观语义仍交由人工审查。\n"""\n\nif "SLOW_CANDIDATE" in prompt:\n    time.sleep(float(os.environ.get("MOCK_LLM_SLEEP", "1")))\n    emit("unsure", reason="mock sleep completed")\nelif "BAD_CANDIDATE" in prompt:\n    print("not-json")\nelif "合并成文器" in prompt:\n    emit(\n        "merge",\n        "anti-patterns",\n        "ap-0028",\n        markdown=v2_document(\n            "0028 — Synthetic merge boundary",\n            "Synthetic merge preserves explicit boundaries",\n            "身份与分支职责发生错配，合并候选也未保留通用增量。",\n            "身份边界没有绑定到实际执行分支",\n            "保持身份与分支职责一致并保留合并候选的通用增量",\n            doc_id="ap-0028",\n        ),\n    )\nelif "DENY_CANDIDATE" in prompt:\n    emit(\n        "new",\n        "anti-patterns",\n        markdown=v2_document(\n            "敏感内容",\n            "FAKEPROJ 信息泄漏",\n            "FAKEPROJ 内部标识进入了公开知识内容。",\n            "生成阶段没有执行脱敏检查",\n            "先删除 FAKEPROJ 等内部标识再进入审稿",\n        ),\n    )\nelif "NEW_CANDIDATE" in prompt:\n    emit(\n        "new",\n        "anti-patterns",\n        markdown=v2_document(\n            "自动沉淀测试条目",\n            "自动沉淀新条目的测试症状",\n            "忽略机械防线并直接修改知识真源。",\n            "知识写入没有形成可审计链路",\n            "先产出隔离审稿分支",\n            related="ap-0028",\n        ),\n    )\nelif "SECRET_CANDIDATE" in prompt:\n    emit(\n        "new",\n        "anti-patterns",\n        markdown=v2_document(\n            "密钥测试",\n            "密钥形态必须被拦截",\n            "ghp' '_ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890 被写进知识正文。",\n            "生成阶段没有执行密钥扫描",\n            "检测到密钥形态时拒绝写入并保留审计证据",\n        ),\n    )\nelif "MERGE_CANDIDATE" in prompt:\n    emit("merge", "anti-patterns", "ap-0028")\nelif "SKIP_CANDIDATE" in prompt:\n    emit("skip", target="ap-0028")\nelse:\n    emit("unsure", reason="留人工确认")\n'


MOCK_KB_INDEX = r'''#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

command = Path(__file__).stem
if command == "search":
    print(json.dumps([]))
    raise SystemExit(0)
if command == "build":
    bound_root = Path(sys.argv[sys.argv.index("--repo-root") + 1]).resolve()
    assert bound_root == Path.cwd().resolve(), "index must target the authoring worktree"
    assert (bound_root / ".git").exists(), "index must not target the installed package"
    if os.environ.get("MOCK_KB_BUILD_FAIL"):
        print("mock kb-index build failed", file=sys.stderr)
        raise SystemExit(9)
    print("mock kb-index build passed")
    raise SystemExit(0)
raise SystemExit(2)
'''


class AutoSedimentIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.base = Path(self.temporary.name)
        self.repo = self.base / "repo"
        self.home = self.base / "kb-home"
        self.home.mkdir()
        # Construct a standalone repository, never clone private history or corpus.
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", "--template=", "-b", "main", str(self.repo)], check=True)
        subprocess.run(["git", "config", "user.name", "Auto Sediment Test"], cwd=self.repo, check=True)
        subprocess.run(
            ["git", "config", "user.email", "auto-sediment@example.com"],
            cwd=self.repo,
            check=True,
        )
        installed_scripts = (
            "sulde/__init__.py",
            "sulde/paths.py",
            "sulde/loader.py",
            "sulde/platform/__init__.py",
            "sulde/platform/file_lock.py",
            "sulde/platform/runtime.py",
            "sulde/platform/process.py",
            "sulde/platform/path_guard.py",
            "sulde/storage/__init__.py",
            "sulde/storage/routing.py",
            "hooks/lib/kb_cli.py",
            "hooks/lib/memory_source.py",
            "hooks/lib/prompt_noise.py",
            "hooks/lib/session_identity.py",
            "scripts/kb/auto-sediment.py",
            "scripts/kb/sulde_paths.py",
            "scripts/kb/build-index-md.py",
            "scripts/kb/build-corpus-manifest.py",
            "scripts/kb/command_template.py",
            "scripts/kb/file_lock.py",
            "scripts/kb/windows_secure_store.py",
            "scripts/kb/kb-deny-lint.py",
            "scripts/kb/lint-frontmatter.py",
            "scripts/kb/lint-sedimentation.py",
            "scripts/kb/mem-secret-scan.py",
            "scripts/kb/memory_annotation.py",
            "scripts/kb/sedimentation_schema.py",
            "scripts/kb/l2-draft.py",
            "tools/kb-index/common.py",
            "tools/kb-index/build.py",
            "tools/kb-index/document_store.py",
            "tools/kb-index/corpus_manifest.py",
            "tools/kb-index/memory.py",
            "tools/kb-index/storage.py",
            "tools/kb-index/memory_schema_upgrade.py",
            "skills/sediment/SKILL.md",
            "templates/knowledge/schema.json",
            "templates/knowledge/anti-pattern.md",
            "templates/knowledge/platform-kb.md",
            "templates/knowledge/tech-docs.md",
            "templates/knowledge/case-studies.md",
            "templates/knowledge/work-model.md",
        )
        for relative in installed_scripts:
            source = ROOT / relative
            target = self.repo / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
        _, examples = write_examples(self.base / "synthetic-examples")
        existing = examples["work-model/synthetic-range-0"].read_text(encoding="utf-8")
        existing = existing.replace("work-model/synthetic-range-0", "ap-0028").replace(
            "container: work-model", "container: anti-patterns")
        knowledge = self.repo / "knowledge/anti-patterns"
        knowledge.mkdir(parents=True)
        (knowledge / "0028-synthetic-existing.md").write_text(existing, encoding="utf-8")
        (self.repo / "knowledge/INDEX.md").write_text(
            "# Synthetic knowledge index\n\n## anti-patterns\n\n- ap-0028 Synthetic interval rule\n", encoding="utf-8")
        subprocess.run(
            ["git", "add", *installed_scripts, "knowledge"],
            cwd=self.repo,
            check=True,
        )
        if subprocess.run(
            ["git", "diff", "--cached", "--quiet"], cwd=self.repo, check=False
        ).returncode:
            subprocess.run(
                ["git", "commit", "--quiet", "-m", "test: install auto-sediment"],
                cwd=self.repo,
                check=True,
            )
        self.mock_llm = self.base / "mock-llm.py"
        self.mock_llm.write_text(MOCK_LLM, encoding="utf-8")
        self.mock_llm_cmd = shlex.join([sys.executable, str(self.mock_llm)])
        self.mock_kb_root = self.base / "mock-kb-index"
        self.mock_kb_root.mkdir()
        for command in ("build", "search"):
            (self.mock_kb_root / f"{command}.py").write_text(
                MOCK_KB_INDEX, encoding="utf-8"
            )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def write_candidates(self, *lessons: str) -> None:
        text = "# candidates\n\n" + "".join(
            f"- {lesson}（待 /sediment 人工处理）\n" for lesson in lessons
        )
        (self.home / "distill-candidates.md").write_text(text, encoding="utf-8")

    def run_auto(
        self,
        maximum: int = 5,
        extra_environment: dict[str, str] | None = None,
        extra_arguments: list[str] | None = None,
        runtime: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        environment = os.environ.copy()
        environment["SULDE_KB_HOME"] = str(self.home)
        environment["PYTHONIOENCODING"] = "utf-8"
        if extra_environment:
            environment.update(extra_environment)
        arguments = [
                sys.executable,
                str((runtime or self.repo) / "scripts/kb/auto-sediment.py"),
                "--max-candidates",
                str(maximum),
                "--llm-cmd",
                self.mock_llm_cmd,
                "--kb-index-root",
                str(self.mock_kb_root),
                "--kb-index-python",
                sys.executable,
            ]
        if extra_arguments:
            arguments.extend(extra_arguments)
        return subprocess.run(
            arguments,
            cwd=self.repo,
            env=environment,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            check=False,
        )

    def package_runtime(self) -> Path:
        runtime = self.base / "installed-runtime"
        shutil.copytree(self.repo, runtime, ignore=shutil.ignore_patterns(".git", ".worktrees", "__pycache__"))
        self.assertFalse((runtime / ".git").exists())
        return runtime

    @staticmethod
    def file_snapshot(root: Path) -> dict[str, bytes]:
        return {
            str(path.relative_to(root)): path.read_bytes()
            for path in root.rglob("*") if path.is_file()
        }

    def bind_source(self, root: Path | None = None, **overrides) -> None:
        payload = {
            "schema": "sulde-auto-sediment-source-v1",
            "source_root": str(root or self.repo),
            "git_common_dir": str(self.repo / ".git"),
            **overrides,
        }
        (self.home / "auto-sediment-source.json").write_text(json.dumps(payload), encoding="utf-8")

    def test_packaged_runtime_applies_with_binding_without_executing_source_code(self) -> None:
        self.write_candidates("NEW_CANDIDATE")
        runtime = self.package_runtime()
        self.bind_source()
        # The authoring checkout may have old code. It must supply data, never handlers.
        for relative in (
            "scripts/kb/auto-sediment.py", "scripts/kb/lint-frontmatter.py",
            "scripts/kb/lint-sedimentation.py", "scripts/kb/build-index-md.py",
            "scripts/kb/build-corpus-manifest.py", "scripts/kb/kb-deny-lint.py",
        ):
            (self.repo / relative).write_text("raise SystemExit('SOURCE_CODE_EXECUTED')\n", encoding="utf-8")
        (self.repo / "templates/knowledge/schema.json").write_text("{}\n", encoding="utf-8")
        subprocess.run(["git", "add", "scripts", "templates"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-qm", "test: incompatible authoring scripts"], cwd=self.repo, check=True)
        dirty = self.repo / "developer-notes.txt"
        dirty.write_text("preserve uncommitted work\n", encoding="utf-8")
        before_head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo)
        before_status = subprocess.check_output(["git", "status", "--porcelain"], cwd=self.repo)
        before_runtime = self.file_snapshot(runtime)
        completed = self.run_auto(runtime=runtime)
        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        self.assertIn("new=1", completed.stdout)
        branch = self.surgery_branch(completed.stdout)
        changed = subprocess.check_output(["git", "diff", "--name-only", "HEAD", branch], cwd=self.repo, text=True, encoding="utf-8", errors="replace").splitlines()
        self.assertTrue(changed)
        self.assertTrue(all(path.startswith("knowledge/") for path in changed), changed)
        self.assertEqual(before_head, subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo))
        self.assertEqual(before_status, subprocess.check_output(["git", "status", "--porcelain"], cwd=self.repo))
        self.assertEqual(dirty.read_text(), "preserve uncommitted work\n")
        self.assertEqual(before_runtime, self.file_snapshot(runtime))
        self.assertEqual(subprocess.check_output(["git", "worktree", "list", "--porcelain"], cwd=self.repo, text=True, encoding="utf-8", errors="replace").count("worktree "), 1)

    def test_packaged_runtime_without_binding_fails_before_state_writes(self) -> None:
        runtime = self.package_runtime()
        self.write_candidates("NEW_CANDIDATE")
        before = self.file_snapshot(self.home)
        before_runtime = self.file_snapshot(runtime)
        # cwd is a valid source checkout: it must not become an implicit binding.
        completed = self.run_auto(runtime=runtime)
        self.assertEqual(completed.returncode, 2, completed.stdout + completed.stderr)
        self.assertIn("source binding required", completed.stderr)
        self.assertEqual(before, self.file_snapshot(self.home))
        self.assertEqual(before_runtime, self.file_snapshot(runtime))
        self.assertFalse((self.repo / ".worktrees").exists())

    def test_real_index_builder_reads_explicit_source_not_packaged_corpus(self) -> None:
        runtime = self.package_runtime()
        # Package has one document; selected source has none. No embedding is needed.
        subprocess.run(["git", "rm", "-q", "knowledge/anti-patterns/0028-synthetic-existing.md"], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "-qm", "test: empty authoring corpus"], cwd=self.repo, check=True)
        before = self.file_snapshot(runtime)
        entry = runtime / "tools/kb-index/build.py"
        wrapper = """
import runpy, sys, types
for name in ('jieba', 'numpy', 'fastembed'):
    sys.modules[name] = types.ModuleType(name)
class NoEmbedding:
    def __init__(self, **kwargs):
        raise AssertionError('unexpected embedding: read the packaged corpus')
sys.modules['fastembed'].TextEmbedding = NoEmbedding
entry = sys.argv.pop(1)
sys.path.insert(0, str(__import__('pathlib').Path(entry).parent))
sys.argv[0] = entry
runpy.run_path(entry, run_name='__main__')
"""
        result = subprocess.run(
            [sys.executable, "-B", "-c", wrapper, str(entry), "--repo-root", str(self.repo)],
            cwd=runtime, env={**os.environ, "SULDE_KB_HOME": str(self.home)},
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("docs=0", result.stdout)
        connection = sqlite3.connect(self.home / "kb.db")
        try:
            head = connection.execute("SELECT value FROM meta WHERE key='git_head'").fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(head, subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.repo, text=True, encoding="utf-8", errors="replace").strip())
        self.assertEqual(before, self.file_snapshot(runtime))

    def test_invalid_source_bindings_fail_without_candidate_or_git_writes(self) -> None:
        runtime = self.package_runtime()
        self.write_candidates("NEW_CANDIDATE")
        for overrides in (
            {"schema": "wrong"}, {"source_root": "relative"},
            {"source_root": str(self.base / "missing")},
            {"source_root": str(self.repo / "knowledge")},
            {"git_common_dir": str(runtime)},
            {"git_common_dir": None},
        ):
            with self.subTest(overrides=overrides):
                self.bind_source(**overrides)
                before = self.file_snapshot(self.home)
                completed = self.run_auto(runtime=runtime)
                self.assertEqual(completed.returncode, 2, completed.stderr + completed.stdout)
                self.assertNotIn("Traceback", completed.stderr)
                self.assertEqual(before, self.file_snapshot(self.home))
                self.assertFalse((self.repo / ".worktrees").exists())

    def test_packaged_runtime_explicit_source_supports_decide_then_apply(self) -> None:
        runtime = self.package_runtime()
        self.write_candidates("NEW_CANDIDATE")
        arguments = ["--source-root", str(self.repo)]
        decided = self.run_auto(runtime=runtime, extra_arguments=arguments + ["--decide-only"])
        self.assertEqual(decided.returncode, 0, decided.stderr + decided.stdout)
        self.assertFalse((self.repo / ".worktrees").exists())
        run_id = self.run_id(decided.stdout)
        applied = self.run_auto(runtime=runtime, extra_arguments=arguments + ["--apply", run_id])
        self.assertEqual(applied.returncode, 0, applied.stderr + applied.stdout)
        branch = self.surgery_branch(applied.stdout)
        head = subprocess.check_output(["git", "rev-parse", branch], cwd=self.repo)
        repeated = self.run_auto(runtime=runtime, extra_arguments=arguments + ["--apply", run_id])
        self.assertEqual(repeated.returncode, 2)
        self.assertEqual(head, subprocess.check_output(["git", "rev-parse", branch], cwd=self.repo))

    def test_packaged_runtime_apply_failure_preserves_source_and_candidates(self) -> None:
        runtime = self.package_runtime()
        self.bind_source()
        self.write_candidates("NEW_CANDIDATE")
        before = (self.home / "distill-candidates.md").read_bytes()
        completed = self.run_auto(runtime=runtime, extra_environment={"MOCK_KB_BUILD_FAIL": "1"})
        self.assertEqual(completed.returncode, 2, completed.stderr + completed.stdout)
        self.assertIn("kb-index build exited 9", completed.stderr)
        self.assertEqual(before, (self.home / "distill-candidates.md").read_bytes())
        self.assertEqual(subprocess.check_output(["git", "status", "--porcelain"], cwd=self.repo), b"")
        self.assertEqual(subprocess.check_output(["git", "worktree", "list", "--porcelain"], cwd=self.repo, text=True, encoding="utf-8", errors="replace").count("worktree "), 1)

    def test_packaged_legacy_apply_recovers_block_related_without_model(self) -> None:
        runtime = self.package_runtime()
        self.bind_source()
        self.mock_llm.write_text(MOCK_LLM.replace(
            'f"related: [{related}]\\n"', 'f"related:\\n  - {related}\\n"'), encoding="utf-8")
        self.write_candidates("NEW_CANDIDATE")
        decided = self.run_auto(runtime=runtime, extra_arguments=["--decide-only"])
        self.assertEqual(decided.returncode, 0, decided.stderr)
        run_id = self.run_id(decided.stdout)
        path = self.home / "sediment-runs" / f"decisions-{run_id}.jsonl"
        original = path.read_bytes()
        self.assertIn("related:\\n  - ap-0028", original.decode("utf-8"))
        runtime_before = self.file_snapshot(runtime)
        counter = self.home / "forbidden-model-call"
        applied = self.run_auto(runtime=runtime, extra_arguments=["--apply", run_id],
                              extra_environment={"MOCK_LLM_COUNT": str(counter)})
        self.assertEqual(applied.returncode, 0, applied.stderr + applied.stdout)
        self.assertFalse(counter.exists())
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(self.file_snapshot(runtime), runtime_before)
        branch = self.surgery_branch(applied.stdout)
        content = subprocess.check_output(
            ["git", "show", f"{branch}:knowledge/anti-patterns/0029-auto-sediment.md"],
            cwd=self.repo, text=True, encoding="utf-8", errors='replace')
        self.assertIn('related: ["ap-0028"]', content)
        self.assertIn("## 判定样本", content)
        self.assertEqual(subprocess.check_output(["git", "status", "--porcelain"], cwd=self.repo), b"")

    def test_binding_rejects_knowledge_symlink_and_isolation_bypass(self) -> None:
        runtime = self.package_runtime()
        self.bind_source()
        before = self.file_snapshot(self.home)
        bypass = self.run_auto(runtime=runtime, extra_environment={"SULDE_AUTO_SEDIMENT_ISOLATED": "1"})
        self.assertEqual(bypass.returncode, 2)
        self.assertIn("isolated execution requires", bypass.stderr)
        external = self.base / "external.md"
        external.write_text("preserve\n")
        (self.repo / "knowledge/escape.md").symlink_to(external)
        linked = self.run_auto(runtime=runtime)
        self.assertEqual(linked.returncode, 2)
        self.assertIn("rejects symlinks", linked.stderr)
        self.assertEqual(external.read_text(), "preserve\n")
        self.assertEqual(before, self.file_snapshot(self.home))

    def branch_name_prefix(self) -> str:
        return f"auto-sediment/{datetime.now().astimezone().strftime('%Y%m%d')}"

    def surgery_branch(self, output: str) -> str:
        match = re.search(r"\bbranch=(auto-sediment/\S+)", output)
        self.assertIsNotNone(match, output)
        return match.group(1)

    def run_id(self, output: str) -> str:
        match = re.search(r"\brun_id=(\d{8}-\d{6}(?:-[0-9a-f]{32})?)\b", output)
        self.assertIsNotNone(match, output)
        return match.group(1)

    def decision_records(self, run_id: str) -> list[dict]:
        path = self.home / "sediment-runs" / f"decisions-{run_id}.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def sediment_pending(self) -> int:
        environment = os.environ.copy()
        environment["SULDE_KB_HOME"] = str(self.home)
        completed = subprocess.run(
            [sys.executable, "scripts/kb/l2-draft.py", "--refresh"],
            cwd=self.repo,
            env=environment,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            check=False,
        )
        self.assertEqual(completed.returncode, 1, completed.stderr + completed.stdout)
        registry = json.loads((self.home / "l2" / "registry.json").read_text(encoding="utf-8"))
        return registry["channels"]["sediment_draft"]["pending"]

    def test_new_creates_numbered_document_branch_commit_and_marker(self) -> None:
        self.write_candidates("NEW_CANDIDATE 根因：缺少审稿分支")
        before = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=self.repo,
            text=True,
            encoding="utf-8",
            errors="replace",
        ).strip()
        completed = self.run_auto()
        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        self.assertIn("new=1 merge=0 skip=0 unsure=0", completed.stdout)
        self.assertEqual(
            subprocess.check_output(
                ["git", "branch", "--show-current"],
                cwd=self.repo,
                text=True,
                encoding="utf-8",
                errors="replace",
            ).strip(),
            "main",
        )
        branch = self.surgery_branch(completed.stdout)
        self.assertTrue(branch.startswith(self.branch_name_prefix()))
        main_after = subprocess.check_output(
            ["git", "rev-parse", "main"],
            cwd=self.repo,
            text=True,
            encoding="utf-8",
            errors="replace",
        ).strip()
        surgery_after = subprocess.check_output(
            ["git", "rev-parse", branch],
            cwd=self.repo,
            text=True,
            encoding="utf-8",
            errors="replace",
        ).strip()
        self.assertEqual(before, main_after)
        self.assertNotEqual(before, surgery_after)
        paths = subprocess.check_output(
            ["git", "ls-tree", "-r", "--name-only", branch, "--", "knowledge/anti-patterns"],
            cwd=self.repo,
            text=True,
            encoding="utf-8",
            errors="replace",
        ).splitlines()
        created = [path for path in paths if path.endswith("-auto-sediment.md")]
        self.assertEqual(len(created), 1)
        rendered = subprocess.check_output(
            ["git", "show", f"{branch}:{created[0]}"],
            cwd=self.repo,
            encoding="utf-8",
            errors="replace",
        )
        self.assertIn("sedimented_by: auto", rendered)
        self.assertRegex(rendered, r'doc_id: "ap-\d{4}"')
        reverse = subprocess.check_output(
            ["git", "show", f"{branch}:knowledge/anti-patterns/0028-synthetic-existing.md"],
            cwd=self.repo,
            encoding="utf-8",
            errors="replace",
        )
        created_id = re.search(r'doc_id: "(ap-\d{4})"', rendered).group(1)
        self.assertIn(created_id, reverse)
        self.assertIn("✅ 候选已成文待入库 ap-", (self.home / "distill-candidates.md").read_text(encoding="utf-8"))
        self.assertIn("database_ingested=false", completed.stdout)
        self.assertTrue((self.home / "auto-sediment.log").is_file())

    def test_merge_skip_and_unsure_have_correct_effects(self) -> None:
        self.write_candidates("MERGE_CANDIDATE", "SKIP_CANDIDATE", "UNSURE_CANDIDATE")
        before = subprocess.check_output(
            ["git", "rev-parse", "main"],
            cwd=self.repo,
            text=True,
            encoding="utf-8",
            errors="replace",
        ).strip()
        completed = self.run_auto()
        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        branch = self.surgery_branch(completed.stdout)
        self.assertEqual(
            subprocess.check_output(
                ["git", "rev-parse", "main"],
                cwd=self.repo,
                text=True,
                encoding="utf-8",
                errors="replace",
            ).strip(),
            before,
        )
        self.assertNotEqual(
            subprocess.check_output(
                ["git", "rev-parse", branch],
                cwd=self.repo,
                text=True,
                encoding="utf-8",
                errors="replace",
            ).strip(),
            before,
        )
        target = subprocess.check_output(
            ["git", "show", f"{branch}:knowledge/anti-patterns/0028-synthetic-existing.md"],
            cwd=self.repo,
            encoding="utf-8",
            errors="replace",
        )
        self.assertIn("合并候选的通用增量", target)
        self.assertNotIn("sedimented_by: auto", target)
        message = subprocess.check_output(
            ["git", "log", "-1", "--pretty=%B", branch],
            cwd=self.repo,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.assertIn("MERGE: MERGE_CANDIDATE -> ap-0028", message)
        candidates = (self.home / "distill-candidates.md").read_text(encoding="utf-8")
        self.assertIn("MERGE_CANDIDATE（✅ 候选已成文待入库 ap-0028）", candidates)
        self.assertIn("SKIP_CANDIDATE（✅ 判重放弃:已有 ap-0028）", candidates)
        self.assertIn("UNSURE_CANDIDATE（❓ 证据不足待裁决）", candidates)

    def test_apply_failure_restores_original_branch_and_clean_worktree(self) -> None:
        self.write_candidates("NEW_CANDIDATE 根因：模拟 apply 中 build 抛错")
        before = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=self.repo,
            text=True,
            encoding="utf-8",
            errors="replace",
        ).strip()

        completed = self.run_auto(extra_environment={"MOCK_KB_BUILD_FAIL": "1"})

        self.assertEqual(completed.returncode, 2, completed.stderr + completed.stdout)
        self.assertIn("kb-index build exited 9", completed.stderr)
        self.assertEqual(
            subprocess.check_output(
                ["git", "branch", "--show-current"],
                cwd=self.repo,
                text=True,
                encoding="utf-8",
                errors="replace",
            ).strip(),
            "main",
        )
        self.assertEqual(
            subprocess.check_output(
                ["git", "rev-parse", "HEAD"],
                cwd=self.repo,
                text=True,
                encoding="utf-8",
                errors="replace",
            ).strip(),
            before,
        )
        self.assertEqual(
            subprocess.check_output(
                ["git", "status", "--porcelain=v1"],
                cwd=self.repo,
                text=True,
                encoding="utf-8",
                errors="replace",
            ),
            "",
        )
        self.assertIn(
            "待 /sediment 人工处理",
            (self.home / "distill-candidates.md").read_text(encoding="utf-8"),
        )

    def test_dirty_source_worktree_isolated_apply_preserves_progress(self) -> None:
        self.write_candidates("SKIP_CANDIDATE")
        dirty = self.repo / "developer-notes.txt"
        dirty.write_text("preserve this untracked work\n", encoding="utf-8")
        self.assertEqual(self.sediment_pending(), 1)

        completed = self.run_auto()

        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        self.assertIn("new=0 merge=0 skip=1 unsure=0", completed.stdout)
        self.assertEqual(dirty.read_text(encoding="utf-8"), "preserve this untracked work\n")
        self.assertIn(
            "SKIP_CANDIDATE（✅ 判重放弃:已有 ap-0028）",
            (self.home / "distill-candidates.md").read_text(encoding="utf-8"),
        )
        self.assertEqual(self.sediment_pending(), 0)
        self.assertEqual(
            subprocess.check_output(
                ["git", "worktree", "list", "--porcelain"],
                cwd=self.repo,
                text=True,
                encoding="utf-8",
                errors="replace",
            ).count("worktree "),
            1,
        )

    def test_single_decision_failure_downgrades_to_unsure_without_blocking_batch(self) -> None:
        self.write_candidates("BAD_CANDIDATE", "SKIP_CANDIDATE")

        completed = self.run_auto()

        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        self.assertIn("new=0 merge=0 skip=1 unsure=1", completed.stdout)
        candidates = (self.home / "distill-candidates.md").read_text(encoding="utf-8")
        self.assertIn("BAD_CANDIDATE（❓ 证据不足待裁决）", candidates)
        self.assertIn("SKIP_CANDIDATE（✅ 判重放弃:已有 ap-0028）", candidates)

    def test_deny_stops_without_commit_or_candidate_progress(self) -> None:
        self.write_candidates("DENY_CANDIDATE")
        (self.home / "sediment-deny.json").write_text(
            json.dumps({"patterns": ["FAKEPROJ"]}), encoding="utf-8"
        )
        before = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=self.repo,
            text=True,
            encoding="utf-8",
            errors="replace",
        ).strip()
        completed = self.run_auto()
        self.assertEqual(completed.returncode, 1, completed.stderr + completed.stdout)
        after = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=self.repo,
            text=True,
            encoding="utf-8",
            errors="replace",
        ).strip()
        self.assertEqual(before, after)
        self.assertIn(
            "待 /sediment 人工处理",
            (self.home / "distill-candidates.md").read_text(encoding="utf-8"),
        )

    def test_builtin_secret_patterns_apply_without_local_deny_file(self) -> None:
        self.write_candidates("SECRET_CANDIDATE")
        before = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=self.repo,
            text=True,
            encoding="utf-8",
            errors="replace",
        ).strip()
        completed = self.run_auto()
        self.assertEqual(completed.returncode, 1, completed.stderr + completed.stdout)
        after = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=self.repo,
            text=True,
            encoding="utf-8",
            errors="replace",
        ).strip()
        self.assertEqual(before, after)
        self.assertFalse((self.home / "sediment-deny.json").exists())
        self.assertIn(
            "待 /sediment 人工处理",
            (self.home / "distill-candidates.md").read_text(encoding="utf-8"),
        )

    def test_limit_lock_and_idempotent_empty_input(self) -> None:
        self.write_candidates(*(f"UNSURE_{number}" for number in range(6)))
        completed = self.run_auto(maximum=5)
        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        candidates = (self.home / "distill-candidates.md").read_text(encoding="utf-8")
        self.assertEqual(candidates.count("❓ 证据不足待裁决"), 5)
        self.assertEqual(candidates.count("待 /sediment 人工处理"), 1)

        second_home = self.base / "lock-home"
        second_home.mkdir()
        (second_home / "distill-candidates.md").write_text(
            "- UNSURE_LOCK（待 /sediment 人工处理）\n", encoding="utf-8"
        )
        lock = (second_home / "auto-sediment.lock").open("a+")
        lock_exclusive_nonblocking(lock)
        environment = os.environ.copy()
        environment["SULDE_KB_HOME"] = str(second_home)
        environment["PYTHONIOENCODING"] = "utf-8"
        locked = subprocess.run(
            [sys.executable, "scripts/kb/auto-sediment.py", "--llm-cmd", self.mock_llm_cmd],
            cwd=self.repo,
            env=environment,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            check=False,
        )
        unlock(lock)
        lock.close()
        self.assertEqual(locked.returncode, 2)
        self.assertIn("another auto-sediment instance", locked.stderr)

        empty_home = self.base / "empty-home"
        empty_home.mkdir()
        (empty_home / "distill-candidates.md").write_text(
            "- done（❓ 存疑留人工）\n", encoding="utf-8"
        )
        environment["SULDE_KB_HOME"] = str(empty_home)
        empty = subprocess.run(
            [sys.executable, "scripts/kb/auto-sediment.py"],
            cwd=self.repo,
            env=environment,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            check=False,
        )
        self.assertEqual(empty.returncode, 0)
        self.assertIn("无待处理", empty.stdout)

    def test_decide_only_persists_one_jsonl_record_per_candidate(self) -> None:
        self.write_candidates("SKIP_CANDIDATE", "UNSURE_CANDIDATE")

        completed = self.run_auto(extra_arguments=["--decide-only"])

        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        run_id = self.run_id(completed.stdout)
        records = self.decision_records(run_id)
        self.assertEqual(len(records), 2)
        self.assertEqual([record["candidate_line_index"] for record in records], [2, 3])
        self.assertEqual(
            subprocess.check_output(
                ["git", "branch", "--show-current"],
                cwd=self.repo,
                text=True,
                encoding="utf-8",
                errors="replace",
            ).strip(),
            "main",
        )
        self.assertIn("待 /sediment 人工处理", (self.home / "distill-candidates.md").read_text(encoding="utf-8"))

    def test_structured_problem_card_is_bound_to_persisted_decision(self) -> None:
        candidate_path = self.home / "distill-candidates.md"
        candidate_path.write_text(
            """# candidates

### Layer1 问题卡

- **问题类型**：workflow
- **任务与触发场景**：首次语境下生成受控知识
- **症状与差异**：实际没有审稿分支，期望形成隔离审稿
- **根因与证据缺口**：写入流程没有隔离边界
- **证据状态**：verified
- **一手证据 entry_id**：42
- **路由正例**（observed）：自动写知识但没有审稿分支
- **路由反例**（constructed）：只读检索现有知识
- **执行合格例**（constructed）：生成隔离分支并通过门禁
- **执行失败例**（observed）：直接修改主分支就宣称完成
- **沉淀候选**：NEW_CANDIDATE 根因：缺少审稿分支（待 /sediment 人工处理）
""",
            encoding="utf-8",
        )
        decided = self.run_auto(extra_arguments=["--decide-only"])
        self.assertEqual(decided.returncode, 0, decided.stderr + decided.stdout)
        run_id = self.run_id(decided.stdout)
        record = self.decision_records(run_id)[0]
        self.assertRegex(record["context_sha256"], r"^[0-9a-f]{64}$")

        candidate_path.write_text(
            candidate_path.read_text(encoding="utf-8").replace(
                "首次语境", "已被篡改的语境"
            ),
            encoding="utf-8",
        )
        applied = self.run_auto(extra_arguments=["--apply", run_id])

        self.assertEqual(applied.returncode, 2)
        self.assertIn("problem-card context changed", applied.stderr)
        self.assertNotIn(
            f"auto-sediment/{run_id}",
            subprocess.check_output(
                ["git", "branch", "--format=%(refname:short)"],
                cwd=self.repo,
                text=True,
                encoding="utf-8",
                errors="replace",
            ).splitlines(),
        )

    def test_apply_uses_persisted_decision_to_create_branch_and_commit(self) -> None:
        self.write_candidates("NEW_CANDIDATE 根因：两阶段应用")
        counter = self.base / "llm-count.txt"
        environment = {"MOCK_LLM_COUNT": str(counter)}
        decided = self.run_auto(
            extra_environment=environment, extra_arguments=["--decide-only"]
        )
        self.assertEqual(decided.returncode, 0, decided.stderr + decided.stdout)
        run_id = self.run_id(decided.stdout)
        self.assertEqual(counter.read_text(encoding="utf-8"), "1")

        applied = self.run_auto(
            extra_environment=environment, extra_arguments=["--apply", run_id]
        )

        self.assertEqual(applied.returncode, 0, applied.stderr + applied.stdout)
        self.assertEqual(counter.read_text(encoding="utf-8"), "1")
        branch = self.surgery_branch(applied.stdout)
        self.assertEqual(branch, f"auto-sediment/{run_id}")
        self.assertIn(
            "chore(kb): auto-sediment candidates",
            subprocess.check_output(
                ["git", "log", "-1", "--pretty=%B", branch],
                cwd=self.repo,
                encoding="utf-8",
                errors="replace",
            ),
        )
        self.assertIn("✅ 候选已成文待入库", (self.home / "distill-candidates.md").read_text(encoding="utf-8"))

    def test_resume_skips_persisted_indices_and_calls_llm_only_for_remaining(self) -> None:
        self.write_candidates("UNSURE_ONE", "UNSURE_TWO", "UNSURE_THREE")
        counter = self.base / "llm-count.txt"
        environment = {"MOCK_LLM_COUNT": str(counter)}
        first = self.run_auto(
            maximum=1,
            extra_environment=environment,
            extra_arguments=["--decide-only"],
        )
        self.assertEqual(first.returncode, 0, first.stderr + first.stdout)
        run_id = self.run_id(first.stdout)
        self.assertEqual(counter.read_text(encoding="utf-8"), "1")
        decision_path = self.home / "sediment-runs" / f"decisions-{run_id}.jsonl"
        with decision_path.open("ab") as handle:
            handle.write(b'{"candidate_line_index":')

        resumed = self.run_auto(
            maximum=3,
            extra_environment=environment,
            extra_arguments=["--resume", run_id],
        )

        self.assertEqual(resumed.returncode, 0, resumed.stderr + resumed.stdout)
        self.assertIn("resume_skipped=1", resumed.stdout)
        self.assertEqual(counter.read_text(encoding="utf-8"), "3")
        self.assertEqual(len(self.decision_records(run_id)), 3)

    def test_per_candidate_timeout_downgrades_to_unsure_and_continues(self) -> None:
        self.assert_candidate_timeout_batch()

    def test_second_candidate_timeout_still_finishes_and_preserves_git(self) -> None:
        # Inject delay only in the external fixture provider. The real batch
        # entry and its per-candidate 100ms deadline remain unchanged.
        self.mock_llm.write_text(MOCK_LLM.replace(
            'elif "SKIP_CANDIDATE" in prompt:\n',
            'elif "SKIP_CANDIDATE" in prompt:\n    time.sleep(1)\n'), encoding="utf-8")
        self.assert_candidate_timeout_batch(require_second_timeout=True)

    def assert_candidate_timeout_batch(self, *, require_second_timeout: bool = False) -> None:
        self.write_candidates("SLOW_CANDIDATE", "SKIP_CANDIDATE")
        before_refs = subprocess.check_output(["git", "show-ref", "--heads"], cwd=self.repo)
        before_status = subprocess.check_output(["git", "status", "--porcelain"], cwd=self.repo)
        before = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=self.repo,
            text=True,
            encoding="utf-8",
            errors="replace",
        ).strip()

        completed = self.run_auto(
            extra_environment={"MOCK_LLM_SLEEP": "1"},
            extra_arguments=["--per-candidate-timeout", "0.1"],
        )

        self.assertEqual(completed.returncode, 0, completed.stderr + completed.stdout)
        records = self.decision_records(self.run_id(completed.stdout))
        self.assertEqual([(row["candidate_line_index"], row["lesson"]) for row in records],
                         [(2, "SLOW_CANDIDATE"), (3, "SKIP_CANDIDATE")])
        first, second = (row["decision"] for row in records)
        self.assertEqual((first["action"], first["target_doc_id"]), ("unsure", None))
        self.assertTrue(first["reason"].startswith("判定超时降级: "), first)
        # Each subprocess has its own deadline, including interpreter startup.
        # A fast fixture is not guaranteed to finish within 100ms under load.
        if second["action"] == "skip":
            self.assertFalse(require_second_timeout, second)
            self.assertEqual(second["target_doc_id"], "ap-0028")
            self.assertEqual(second["reason"], "mock")
            self.assertIn("new=0 merge=0 skip=1 unsure=1", completed.stdout)
            second_marker = "SKIP_CANDIDATE（✅ 判重放弃:已有 ap-0028）"
        else:
            self.assertEqual((second["action"], second["target_doc_id"]), ("unsure", None))
            self.assertTrue(second["reason"].startswith("判定超时降级: "), second)
            self.assertIn("new=0 merge=0 skip=0 unsure=2", completed.stdout)
            second_marker = "SKIP_CANDIDATE（❓ 证据不足待裁决）"
        self.assertIn("decided=2", completed.stdout)
        self.assertIn("applied=2", completed.stdout)
        candidates = (self.home / "distill-candidates.md").read_text(encoding="utf-8")
        self.assertIn("SLOW_CANDIDATE（❓ 证据不足待裁决）", candidates)
        self.assertIn(second_marker, candidates)
        self.assertIn("branch=none", completed.stdout)
        self.assertEqual(
            subprocess.check_output(
                ["git", "rev-parse", "HEAD"],
                cwd=self.repo,
                text=True,
                encoding="utf-8",
                errors="replace",
            ).strip(),
            before,
        )
        self.assertNotIn(
            f"auto-sediment/{self.run_id(completed.stdout)}",
            subprocess.check_output(
                ["git", "branch", "--format=%(refname:short)"],
                cwd=self.repo,
                text=True,
                encoding="utf-8",
                errors="replace",
            ).splitlines(),
        )
        self.assertEqual(subprocess.check_output(["git", "show-ref", "--heads"], cwd=self.repo), before_refs)
        self.assertEqual(subprocess.check_output(["git", "status", "--porcelain"], cwd=self.repo), before_status)

    def test_repeated_apply_of_same_run_is_rejected(self) -> None:
        self.write_candidates("UNSURE_CANDIDATE")
        decided = self.run_auto(extra_arguments=["--decide-only"])
        self.assertEqual(decided.returncode, 0, decided.stderr + decided.stdout)
        run_id = self.run_id(decided.stdout)
        first = self.run_auto(extra_arguments=["--apply", run_id])
        self.assertEqual(first.returncode, 0, first.stderr + first.stdout)
        self.assertIn("branch=none", first.stdout)
        self.assertNotIn(
            f"auto-sediment/{run_id}",
            subprocess.check_output(
                ["git", "branch", "--format=%(refname:short)"],
                cwd=self.repo,
                text=True,
                encoding="utf-8",
                errors="replace",
            ).splitlines(),
        )

        repeated = self.run_auto(extra_arguments=["--apply", run_id])

        self.assertEqual(repeated.returncode, 2, repeated.stderr + repeated.stdout)
        self.assertIn("candidate changed since decide", repeated.stderr)
        self.assertEqual(
            subprocess.check_output(
                ["git", "branch", "--show-current"],
                cwd=self.repo,
                text=True,
                encoding="utf-8",
                errors="replace",
            ).strip(),
            "main",
        )

    def test_human_can_resolve_all_unsure_candidates_without_git_branch(self) -> None:
        self.write_candidates("UNSURE_ONE", "UNSURE_TWO")
        decided = self.run_auto(extra_arguments=["--decide-only"])
        self.assertEqual(decided.returncode, 0, decided.stderr + decided.stdout)
        run_id = self.run_id(decided.stdout)
        applied = self.run_auto(extra_arguments=["--apply", run_id])
        self.assertEqual(applied.returncode, 0, applied.stderr + applied.stdout)
        self.assertIn("branch=none", applied.stdout)

        records = self.decision_records(run_id)
        resolution_file = self.base / "manual-resolutions.json"
        resolutions = [
            {
                "candidate_line_index": records[0]["candidate_line_index"],
                "lesson": records[0]["lesson"],
                "action": "merge",
                "target": "ap-0028",
                "reason": "human verified the lesson was merged into the canonical document",
            },
            {
                "candidate_line_index": records[1]["candidate_line_index"],
                "lesson": records[1]["lesson"],
                "action": "skip",
                "target": "resume-kit-skill/consistency-check.js",
                "reason": "human verified an external workflow already enforces this lesson",
            },
        ]
        resolution_file.write_text(
            json.dumps(resolutions, ensure_ascii=False), encoding="utf-8"
        )
        arguments = [
            "--resolve-manual",
            run_id,
            "--resolution-file",
            str(resolution_file),
            "--approved-by",
            "human-test",
        ]
        resolved = self.run_auto(extra_arguments=arguments)

        self.assertEqual(resolved.returncode, 0, resolved.stderr + resolved.stdout)
        self.assertIn("phase=manual-resolve resolved=2", resolved.stdout)
        self.assertIn("new=0 merge=1 skip=1 branch=none", resolved.stdout)
        candidates = (self.home / "distill-candidates.md").read_text(encoding="utf-8")
        self.assertIn("UNSURE_ONE（✅ 候选已成文待入库 ap-0028）", candidates)
        self.assertIn(
            "UNSURE_TWO（✅ 判重放弃:已有 resume-kit-skill/consistency-check.js）",
            candidates,
        )
        audit_path = (
            self.home / "sediment-runs" / f"manual-resolutions-{run_id}.json"
        )
        audit = json.loads(audit_path.read_text(encoding="utf-8"))
        self.assertEqual(audit["run_id"], run_id)
        self.assertEqual(audit["approved_by"], "human-test")
        self.assertEqual(audit["resolutions"], resolutions)
        self.assertNotIn(
            f"auto-sediment/{run_id}",
            subprocess.check_output(
                ["git", "branch", "--format=%(refname:short)"],
                cwd=self.repo,
                text=True,
                encoding="utf-8",
                errors="replace",
            ).splitlines(),
        )

        repeated = self.run_auto(extra_arguments=arguments)
        self.assertEqual(repeated.returncode, 0, repeated.stderr + repeated.stdout)
        log_records = [
            json.loads(line)
            for line in (self.home / "auto-sediment.log")
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        manual_logs = [
            record
            for record in log_records
            if record.get("run_id") == run_id
            and record.get("phase") == "manual_resolve"
        ]
        self.assertEqual(len(manual_logs), 1)


if __name__ == "__main__":
    unittest.main()
