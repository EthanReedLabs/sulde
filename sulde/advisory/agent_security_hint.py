"""Zero-blocking tri-host AI Agent security hint engine (advisory-v1, pure stdlib)."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import json, os, re
from pathlib import Path
from typing import Any

from sulde.advisory.host_envelope import strip_host_envelope
from sulde.advisory.verification_taxonomy import reject_forbidden_model_keys
from sulde.platform.path_guard import is_reparse_or_symlink

try:
    import tomllib as _tomllib
except ImportError:
    _tomllib = None
tomllib: Any = _tomllib
SCHEMA, MAX_HINT_CHARS, SKILL_REF = "sulde-agent-security-hint-v1", 220, "agent-security"
EXECUTION_AUTHORITY, MODEL_COUPLING = "none_advisory_v1", "none_external_only"
HINT_HEADER = "[Sulde Agent 安全提示；仅建议]"
MAX_SCAN_DEPTH, MAX_INSPECTED_FILES, MAX_FILE_BYTES = 2, 48, 32 * 1024

_IGNORED_DIRS = frozenset({".git", "node_modules", "venv", ".venv", "__pycache__", "dist", "build", ".worktrees", ".harness-traces", "tests", "test", "docs", "knowledge", "spec", "skills", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", "target", "vendor", ".next", ".nuxt", "coverage", "__tests__"})
_SOURCE_EXTS = frozenset({".py", ".ts", ".tsx", ".js", ".jsx", ".go", ".rs", ".java", ".kt"})
_EDIT_TOOLS = frozenset({"edit", "write", "multiedit", "apply_patch", "edit_file", "write_file", "replace_file_content", "multi_replace_file_content"})
_MANIFEST_NAMES = frozenset({"pyproject.toml", "package.json", "cargo.toml", "go.mod", "pom.xml", "build.gradle", "build.gradle.kts"})
_MANIFEST_PKGS = frozenset({
    "openai", "anthropic", "google-genai", "google-generativeai", "langchain", "langchain-core", "langgraph",
    "llama-index", "llama_index", "autogen", "pyautogen", "crewai", "pydantic-ai", "pydantic_ai", "dspy",
    "dspy-ai", "semantic-kernel", "litellm", "smolagents", "agno", "fastmcp", "mcp", "@anthropic-ai/sdk",
    "@modelcontextprotocol/sdk", "@ai-sdk/openai", "@ai-sdk/anthropic", "@ai-sdk/google", "async-openai",
    "rig-core", "langchain4j", "dev.langchain4j", "org.springframework.ai", "io.modelcontextprotocol", "spring-ai",
    "github.com/sashabaranov/go-openai", "github.com/openai/openai-go", "github.com/anthropics/anthropic-sdk-go", "github.com/tmc/langchaingo",
})

_TASK_SLASH_RE = re.compile(r"\A/(?:goal|swarm|plan|boost|grill-me|teamwork|diagnose)[ \t]+(.+)\Z", re.I | re.S)
_TRIVIAL_RE = re.compile(
    r"\A[\s`\"'“”‘’,.，。!！?？:：;；~～\-—_]*(?:继续|继续吧|好的|好|收到|明白|明白了|了解|知道了|可以|行|没问题|同意|确认|谢谢|感谢|"
    r"你好|您好|嗨|哈喽|进入下一步|下一步|开始|执行吧|是的|对|嗯|ok|okay|k|yes|yep|sure|thanks|thank\s+you|thx|hi|hello|hey|lgtm|continue|proceed|resume|next|done|ack)[\s`\"'“”‘’,.，。!！?？:：;；~～\-—_]*\Z", re.I,
)
_CONTROL_RE = re.compile(
    r"\A(?:(?:请)?(?:先|立即)?(?:暂停|停止|取消)(?:当前)?(?:任务|修复|诊断|修改|执行|操作)?|先别(?:改|动|继续)|"
    r"(?:批准|拒绝|驳回|确认)(?:\s*当前)?(?:\s*意图)?(?:\s*方案|\s*提案|\s*观察导出|\s*意图)?|(?:确认|重新检查|授权重试|终止)(?:\s*当前)?\s*外部操作|"
    r"(?:please\s+)?(?:stop|pause|cancel|abort)(?:\s+(?:the\s+)?(?:current\s+)?(?:task|editing|changing|executing|work|operation))?|"
    r"(?:approve|reject|confirm|reprobe)\s+(?:the\s+)?(?:current\s+)?(?:proposal|intent|observation|external\s+action))(?:[\s,，;；。.!！:：]|\Z)", re.I,
)
_MONITORING_RE = re.compile(r"(?:sulde-status|sulde-live-monitoring|session_telemetry_audit|orca\s+orchestration\s+send|dispatch_prompt|巡检|采样|回调\s*bot|收到回调|转发回调|向主人汇报|进度汇报|状态汇报|审批摘要|(?:2h|双小时)\s*窗口)", re.I)
_PURE_QA_RE = re.compile(
    r"\A(?:请问|请)?(?:什么是|解释(?:一下|下)?|说明(?:一下|下)?|介绍(?:一下|下)?|.{0,24}版本号是多少|what\s+(?:is|are)\b|explain\b|how\s+(?:does|do)\b|"
    r"git\s+(?:status|log|branch|diff)\b[^\n]{0,40}\Z|(?:查看|看下|看一下|列出|检查)(?:一下|下)?(?:当前)?(?:日志|分支|状态|版本|历史|记录)(?:[\s。.？?]*\Z))", re.I,
)
_NEGATED_EDIT_RE = re.compile(r"(?:(?:不要|不需要|别|禁止|严禁|不得|无需|不用|切勿|不能|不)(?:去|再)?(?:修改|改动|改|编辑|写入|修复|重构|删除|更新|创建|新增|添加)(?:任何)?(?:代码|文件|配置|分支)?|\b(?:do\s+not|don't|without|never|avoid|not)\s+(?:edit|modify|change|write|fix|refactor|delete|update|touch|patch)\w*\b)", re.I)
_REVIEW_RE = re.compile(
    r"(?:(?:独立|全面|严格|安全)?(?:审查|审计|评审|审核)(?:一下|下)?[^\n。]{0,24}(?:代码|架构|方案|改动|变更|计划|补丁|PR|diff|Agent|工具|Prompt|MCP|RAG)|"
    r"代码审查|安全审计|安全审查|架构审计|架构审查|方案评审|独立审计|\b(?:code\s+review|security\s+(?:review|audit)|arch(?:itecture)?\s+(?:review|audit)|"
    r"(?:review|audit)\s+(?:this|the|my|our)?\s*(?:code|pr|diff|patch|plan|design|architecture|agent|prompt|tools?|mcp|rag|changes?))\b)", re.I,
)
_DESIGN_RE = re.compile(
    r"(?:(?:设计|规划|选型|拟定|起草|制定|编写|出|给出)(?:一份|一个|一下|下)?[^\n。]{0,24}(?:架构|技术方案|设计方案|实施方案|改造方案|系统方案|Agent|工作流|RAG|MCP|Prompt|提示词)|"
    r"架构(?:设计|方案|选型|规划|评估)|(?:写|起草)\s*ADR\b|\b(?:design|architect|redesign|write\s+(?:an?\s+)?adr|"
    r"architecture\s+(?:design|plan|proposal)|(?:implementation|technical)\s+(?:plan|spec|design)|plan\s+(?:a|an|the)\s+(?:agent|rag|mcp|workflow|tool|system|architecture))\b)", re.I,
)
_CODING_RE = re.compile(
    r"(?:(?:实现|编写|开发|重构|改造|修复|修改|新增|添加|接入|集成|构建|搭建|补齐|重写|写一个|写个)(?!记录|历史|日志|列表|统计|摘要|报告|说明|情况|原因|原理|方式|细节|机制)|"
    r"\b(?:implement|implementing|build|building|develop|developing|code|coding|refactor|refactoring|fix|fixing|patch|patching|integrate|integrating|wire\s+up|"
    r"(?:add|create|write)\s+(?:a|an|the)?\s*(?:tool|feature|endpoint|handler|agent|mcp|rag|prompt|guard|middleware|function|class|module|service|script))\b)", re.I,
)
_PY_SDK = r"openai|anthropic|langchain(?:_[a-z0-9]+)?|langgraph|llama_index|crewai|pydantic_ai|litellm|mcp|fastmcp|dspy|autogen|smolagents|agno|semantic_kernel|google\.genai|google\.generativeai"
_PY_IMPORT_RE = re.compile(rf"^[ \t]*(?:from[ \t]+(?P<a1>{_PY_SDK})(?:\.[A-Za-z0-9_]+)*[ \t]+import\b|import[ \t]+(?P<a2>{_PY_SDK})(?:\.[A-Za-z0-9_]+)*\b)", re.M)
_JS_IMPORT_RE = re.compile(r"""^[ \t]*(?:(?:import|export)\b[^;\n]*?\bfrom[ \t]+|(?:const|let|var)\b[^=\n]*=\s*require\(\s*)['"](?P<js>openai|@anthropic-ai/sdk|langchain|@langchain/[^'"]+|@modelcontextprotocol/sdk(?:/[^'"]+)?|@ai-sdk/(?:openai|anthropic|google))['"]""", re.M)
_OTHER_IMPORT_RE = re.compile(r"""^[ \t]*(?:use[ \t]+(?P<rs>async_openai|rig)\b|import[ \t]+(?P<jvm>dev\.langchain4j|org\.springframework\.ai|com\.openai|com\.anthropic)\b|"(?P<go>github\.com/(?:sashabaranov/go-openai|openai/openai-go|anthropics/anthropic-sdk-go|tmc/langchaingo))")""", re.M)
_AGENT_SURFACE_RE = re.compile(r"\b(?:system_prompt|tool_choice|function_declarations|AgentExecutor|create_agent|StateGraph|vector_store|retriever|FastMCP|registerTool|inputSchema)\b")
_DEP_NAME_RE = re.compile(r"^\s*([A-Za-z0-9@][A-Za-z0-9_./-]*)")
_GO_REQ_RE = re.compile(r"^[ \t]*(?:require[ \t]+)?([A-Za-z0-9._/-]+)[ \t]+v[0-9]", re.M)
_XML_ID_RE = re.compile(r"<(?:artifactId|groupId)>\s*([A-Za-z0-9_.-]+)\s*</(?:artifactId|groupId)>")
_GRADLE_DEP_RE = re.compile(r"""(?:implementation|api|runtimeOnly)\s*\(?\s*['"]([A-Za-z0-9_.-]+):([A-Za-z0-9_.-]+)""")


@dataclass(frozen=True)
class WorkspaceFingerprint:
    """Bounded AI Agent workspace fingerprint result."""

    workspace_is_ai_agent: bool
    matched_signals: tuple[str, ...]
    reason: str
    files_scanned: int

    def to_dict(self) -> dict[str, Any]:
        return {"workspace_is_ai_agent": self.workspace_is_ai_agent, "matched_signals": list(self.matched_signals), "reason": self.reason, "files_scanned": self.files_scanned}


def is_agent_sec_hint_eligible_prompt(prompt: Any, *, tool_name: str = "") -> tuple[bool, str]:
    """Stage A zero-I/O prompt intent gate returning (eligible, phase_or_reason)."""
    text = strip_host_envelope(prompt)[:8192].strip() if isinstance(prompt, str) else ""
    if not text:
        return False, "empty_prompt"
    if text.startswith("/"):
        match = _TASK_SLASH_RE.match(text)
        if not match or not match.group(1).strip():
            return False, "slash_command"
        text = match.group(1).strip()
    if _TRIVIAL_RE.fullmatch(text):
        return False, "trivial_or_pleasantry"
    if _CONTROL_RE.match(text):
        return False, "human_control_or_pause"
    if _MONITORING_RE.search(text):
        return False, "monitoring_or_dispatch"
    if _REVIEW_RE.search(text):
        return True, "review"
    if _PURE_QA_RE.match(text):
        return False, "readonly_or_qa"
    if _DESIGN_RE.search(text):
        return True, "design"
    cleaned = _NEGATED_EDIT_RE.sub(" ", text)
    if _CODING_RE.search(cleaned) or (str(tool_name or "").strip().lower() in _EDIT_TOOLS and len(cleaned.strip()) >= 8):
        return True, "coding"
    return False, "readonly_or_qa"


def _parse_toml_deps(text: str, *, cargo: bool) -> list[str]:
    if tomllib is None:
        return []
    try:
        data = tomllib.loads(text)
    except ValueError:
        return []
    specs: list[str] = []
    if cargo:
        ws = data.get("workspace")
        for sec in (data.get("dependencies"), data.get("dev-dependencies"), ws.get("dependencies") if isinstance(ws, dict) else None):
            if isinstance(sec, dict):
                specs.extend(str(k) for k in sec)
        return specs
    if isinstance(proj := data.get("project"), dict):
        specs.extend(x for x in (proj.get("dependencies") or ()) if isinstance(x, str)) if isinstance(proj.get("dependencies"), list) else None
        if isinstance(opt := proj.get("optional-dependencies"), dict):
            specs.extend(x for vs in opt.values() if isinstance(vs, list) for x in vs if isinstance(x, str))
    poetry = data.get("tool", {}).get("poetry") if isinstance(data.get("tool"), dict) else None
    if isinstance(poetry, dict) and isinstance(poetry.get("dependencies"), dict):
        specs.extend(str(k) for k in poetry["dependencies"])
    if isinstance(groups := data.get("dependency-groups"), dict):
        specs.extend(x for vs in groups.values() if isinstance(vs, list) for x in vs if isinstance(x, str))
    return specs


def _manifest_hits(name: str, text: str) -> list[str]:
    low, raw_pkgs = name.lower(), []
    if low == "package.json":
        try:
            data = json.loads(text)
        except ValueError:
            return []
        if isinstance(data, dict):
            raw_pkgs.extend(str(k) for sec in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies") if isinstance(data.get(sec), dict) for k in data[sec])
    elif low in {"pyproject.toml", "cargo.toml"}:
        raw_pkgs.extend(_parse_toml_deps(text, cargo=(low == "cargo.toml")))
    elif low.startswith("requirements") and low.endswith(".txt"):
        raw_pkgs.extend(c for ln in text.splitlines() if (c := ln.split("#", 1)[0].strip()) and not c.startswith("-"))
    elif low == "go.mod":
        raw_pkgs.extend(_GO_REQ_RE.findall(text))
    elif low == "pom.xml":
        raw_pkgs.extend(_XML_ID_RE.findall(text))
    elif low.startswith("build.gradle"):
        raw_pkgs.extend(tok for pair in _GRADLE_DEP_RE.findall(text) for tok in pair)
    return sorted({
        p for spec in raw_pkgs
        if (m := _DEP_NAME_RE.match(spec)) and ((p := m.group(1).lower()) in _MANIFEST_PKGS or p.startswith(("@langchain/", "@ai-sdk/", "@modelcontextprotocol/")))
    })


def _code_fallback_hits(ext: str, text: str) -> tuple[set[str], set[str]]:
    if ext == ".py":
        imps = {(m.group("a1") or m.group("a2") or "").lower() for m in _PY_IMPORT_RE.finditer(text)}
    elif ext in {".ts", ".tsx", ".js", ".jsx"}:
        imps = {(m.group("js") or "").lower() for m in _JS_IMPORT_RE.finditer(text)}
    else:
        imps = {(m.group("rs") or m.group("jvm") or m.group("go") or "").lower() for m in _OTHER_IMPORT_RE.finditer(text)}
    imps.discard("")
    return imps, {m.group(0) for m in _AGENT_SURFACE_RE.finditer(text)}


def _read_bounded_text(path: Path) -> str:
    if is_reparse_or_symlink(path):
        return ""
    try:
        with path.open("rb") as handle:
            return handle.read(MAX_FILE_BYTES).decode("utf-8", errors="ignore")
    except OSError:
        return ""
def _scan_dir_entries(cur_dir: Path, depth: int) -> tuple[list[Path], list[Path], list[Path]]:
    manifests, sources, subdirs = [], [], []
    try:
        with os.scandir(cur_dir) as it:
            entries = sorted(it, key=lambda e: e.name)
    except OSError:
        return manifests, sources, subdirs
    for entry in entries:
        epath = Path(entry.path)
        if entry.is_symlink() or is_reparse_or_symlink(epath):
            continue
        low = entry.name.lower()
        if entry.is_dir(follow_symlinks=False):
            if depth < MAX_SCAN_DEPTH and low not in _IGNORED_DIRS:
                subdirs.append(epath)
        elif entry.is_file(follow_symlinks=False):
            if low in _MANIFEST_NAMES or (low.startswith("requirements") and low.endswith(".txt")):
                manifests.append(epath)
            elif epath.suffix.lower() in _SOURCE_EXTS and not (low == "conftest.py" or low.startswith("test_") or ".test." in low or ".spec." in low or low.endswith(("_test.py", "_test.go", "test.java", "test.kt", "tests.java", "tests.kt"))):
                sources.append(epath)
    return manifests, sources, subdirs


def detect_ai_agent_workspace(cwd: str | Path | None) -> WorkspaceFingerprint:
    """Stage B bounded os.scandir workspace scan (<= 2 depth, <= 48 files, <= 32 KiB/file)."""
    root = Path(cwd) if cwd else None
    if root is None or not root.is_dir() or is_reparse_or_symlink(root):
        return WorkspaceFingerprint(False, (), "no_cwd" if root is None else "invalid_or_unsafe_cwd", 0)
    queue, scanned, code_imports, code_surfaces = deque([(root, 0)]), 0, set(), set()
    while queue and scanned < MAX_INSPECTED_FILES:
        cur_dir, depth = queue.popleft()
        manifests, sources, subdirs = _scan_dir_entries(cur_dir, depth)
        for mpath in manifests[: max(0, MAX_INSPECTED_FILES - scanned)]:
            scanned += 1
            if hits := _manifest_hits(mpath.name, _read_bounded_text(mpath)):
                return WorkspaceFingerprint(True, tuple(f"manifest:{h}" for h in hits[:4]), "manifest_dependency", scanned)
        for spath in sources[: max(0, MAX_INSPECTED_FILES - scanned)]:
            scanned += 1
            imps, surfs = _code_fallback_hits(spath.suffix.lower(), _read_bounded_text(spath))
            code_imports.update(imps)
            code_surfaces.update(surfs)
            if code_imports and code_surfaces:
                sigs = tuple([*(f"import:{p}" for p in sorted(code_imports)[:2]), *(f"surface:{s}" for s in sorted(code_surfaces)[:2])])
                return WorkspaceFingerprint(True, sigs, "code_import_and_surface", scanned)
        queue.extend((sd, depth + 1) for sd in subdirs)
    return WorkspaceFingerprint(False, (), "non_ai_workspace", scanned)


def render_agent_security_hint(matched_signals: tuple[str, ...] | list[str]) -> str:
    """Render a compact (<= 220 chars) advisory hint preserved across AGY/Codex/Claude."""
    tags = list(dict.fromkeys(s for sig in matched_signals if (s := str(sig).split(":", 1)[-1].strip())))[:3]
    tag_str, prefix = ",".join(tags) if tags else "AI-SDK", f"{HINT_HEADER} 检测到AI Agent项目("
    suffix = "): 核查①外部/RAG/工具输出Nonce隔离与隐写清洗②只读阶段工具最小集与参数白名单③读取+私数+外发带外闸门(见agent-security)"
    max_tag = max(6, MAX_HINT_CHARS - len(prefix) - len(suffix))
    hint = f"{prefix}{tag_str if len(tag_str) <= max_tag else tag_str[:max_tag - 1] + '…'}{suffix}"
    return hint if len(hint) <= MAX_HINT_CHARS else hint[: MAX_HINT_CHARS - 1] + "…"


def evaluate_agent_security_hint(
    payload: dict[str, Any] | str | None, *, options: dict[str, Any] | None = None,
    cwd: str | Path | None = None, tool_name: str = "",
) -> tuple[str, dict[str, Any]]:
    """Evaluate prompt + workspace into (hint_text, sulde-agent-security-hint-v1 dict)."""
    if options is not None:
        if type(options) is not dict:
            raise ValueError("options must be a dict")
        reject_forbidden_model_keys(options, context="agent_security_hint")
    prompt, eff_tool, eff_cwd = (payload if isinstance(payload, str) else ""), tool_name, cwd
    if isinstance(payload, dict):
        raw_p = payload.get("prompt") if payload.get("prompt") is not None else payload.get("lastUserInput", "")
        prompt = raw_p if isinstance(raw_p, str) else ""
        eff_tool = eff_tool or str(payload.get("tool_name") or payload.get("toolName") or "")
        if not eff_cwd:
            ws = payload.get("workspacePaths")
            eff_cwd = payload.get("cwd") or payload.get("working_directory") or payload.get("workspacePath") or (next((x for x in ws if isinstance(x, str) and x.strip()), None) if isinstance(ws, list) else None)
    base = {"schema": SCHEMA, "execution_authority": EXECUTION_AUTHORITY, "model_coupling": MODEL_COUPLING, "skill_ref": SKILL_REF}
    eligible, stage_a = is_agent_sec_hint_eligible_prompt(prompt, tool_name=eff_tool)
    if not eligible:
        return "", {**base, "should_emit": False, "reason": stage_a, "phase": "none", "workspace_is_ai_agent": False, "matched_signals": [], "hint": "", "hint_chars": 0}
    fp = detect_ai_agent_workspace(eff_cwd)
    if not fp.workspace_is_ai_agent:
        return "", {**base, "should_emit": False, "reason": fp.reason, "phase": stage_a, "workspace_is_ai_agent": False, "matched_signals": [], "hint": "", "hint_chars": 0}
    hint = render_agent_security_hint(fp.matched_signals)
    return hint, {**base, "should_emit": True, "reason": fp.reason, "phase": stage_a, "workspace_is_ai_agent": True, "matched_signals": list(fp.matched_signals), "hint": hint, "hint_chars": len(hint)}
