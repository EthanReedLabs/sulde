"""Shared structural noise gates for capture and recall entry points."""

from __future__ import annotations

from dataclasses import dataclass
import importlib.util
from pathlib import Path
import re
import sys
from typing import Any

_FALLBACK_HOST_BRACKET_RE = re.compile(
    r"\A\[(?:orca(?:\s+rules\s+update)?\s*:|orca\s+sent\b|your\s+(?:(?:soul|memory)\.md(?:\b|[:\s\]])|memory/)"
    r"|since\s+your\s+last\s+message\s*:|system\s+notification\s*-\s*not\s+user\s+input(?:\]|\s*:|\s+))",
    re.IGNORECASE,
)
_FALLBACK_META_RE = re.compile(
    r"\A<ADDITIONAL_METADATA>.{0,32768}?</ADDITIONAL_METADATA>\s*",
    re.IGNORECASE | re.DOTALL,
)
_FALLBACK_SYS_NOTIFY_RE = re.compile(
    r"\A\[system\s+notification\s*-\s*not\s+user\s+input\][^\n]*(?:\r?\n+|\Z)",
    re.IGNORECASE,
)
_FALLBACK_ORCA_RESTART_RE = re.compile(
    r"\AOrca\s+restarted\.\s+Resume\s+the\s+original\s+unfinished\s+user\s+task\s+with\s+existing\s+commitments\s+and\s+authorization\."
    r"\s+Check\s+what['’]s\s+completed\s+or\s+still\s+running\s+before\s+repeating\s+actions\."
    r"\s+Recover\s+needed\s+interrupted\s+work,\s+re-ask\s+only\s+necessary\s+unanswered\s+questions,\s+and\s+continue\s+until\s+done\s+or\s+genuinely\s+blocked\.",
    re.IGNORECASE,
)


def _fallback_strip_bracket(text: str) -> str:
    limit = min(len(text), 32768)
    depth = 0
    for idx in range(limit):
        ch = text[idx]
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return text[idx + 1 :].lstrip()
    split_at = text.find("\n\n", 0, limit)
    return text[split_at + 2 :].lstrip() if split_at >= 0 else ""


def _fallback_strip_host_envelope(prompt: Any) -> str:
    text = str(prompt or "").strip()
    for _ in range(16):
        if not text:
            return ""
        if meta := _FALLBACK_META_RE.match(text):
            text = text[meta.end() :].lstrip()
            continue
        if notify := _FALLBACK_SYS_NOTIFY_RE.match(text):
            text = text[notify.end() :].lstrip()
            continue
        if restart := _FALLBACK_ORCA_RESTART_RE.match(text, 0, min(len(text), 1024)):
            text = text[restart.end() :].lstrip()
            continue
        if _FALLBACK_HOST_BRACKET_RE.match(text[:128]):
            text = _fallback_strip_bracket(text)
            continue
        break
    return text.strip()


def _fallback_is_short_approval_or_continuation(prompt: Any) -> bool:
    text = _fallback_strip_host_envelope(prompt)
    return bool(text and len(text) <= 40 and _TRIVIAL_PLEASANTRY_RE.fullmatch(text))


try:
    from sulde.advisory.host_envelope import is_short_approval_or_continuation, strip_host_envelope
except (ImportError, ModuleNotFoundError):
    _he_path = Path(__file__).resolve().parents[2] / "sulde" / "advisory" / "host_envelope.py"
    if _he_path.is_file():
        _he_spec = importlib.util.spec_from_file_location("_sulde_local_host_envelope", _he_path)
        if _he_spec is not None and _he_spec.loader is not None:
            _he_mod = importlib.util.module_from_spec(_he_spec)
            sys.modules.setdefault(_he_spec.name, _he_mod)
            _he_spec.loader.exec_module(_he_mod)
            strip_host_envelope = _he_mod.strip_host_envelope
            is_short_approval_or_continuation = _he_mod.is_short_approval_or_continuation
        else:
            strip_host_envelope = _fallback_strip_host_envelope
            is_short_approval_or_continuation = _fallback_is_short_approval_or_continuation
    else:
        strip_host_envelope = _fallback_strip_host_envelope
        is_short_approval_or_continuation = _fallback_is_short_approval_or_continuation


MIN_CONTENT_CHARS = 20
MAX_RECALL_QUERY_CHARS = 2000
RECALL_QUERY_TAIL_CHARS = 800
IMAGE_PLACEHOLDER_RE = re.compile(r"(?:\[Image #\d+\]\s*)+")
SYSTEM_NOTIFICATION_MARKER = "[system notification - not user input]"
SYSTEM_PROMPT_HEADER_RE = re.compile(
    # 角色名不穷举：用“你是 <角色> + 输出契约”识别后续新增的 headless 器官。
    r"\A你是\s*\S.{0,60}?[。，,：:\s].{0,400}?"
    r"(?:只输出|必须只输出|严格包含|契约严格为|字段严格为|不执行任何写库)",
    re.IGNORECASE | re.DOTALL,
)
DELEGATED_TASK_HEADER_RE = re.compile(
    # Harness-generated subagent tasks are operational envelopes, not user recall intent.
    # Keep this structural so new skills do not require another hard-coded name.
    r"\A严格按照\s+[^\s]{1,80}\s+定义.{0,240}?"
    r"(?:不要创建|不创建|禁止创建)子代理.{0,1200}?"
    r"Project\s+root\s*:",
    re.IGNORECASE | re.DOTALL,
)
JSON_CONTRACT_RE = re.compile(r"\{\s*[\"“][^\"”\n]{1,80}[\"”]\s*:")
MACHINE_PAYLOAD_RE = re.compile(
    r"(?:待蒸馏窗口|候选原文|指标(?:全景|紧凑摘要)|两路判重命中|"
    r"以下是\s+[^\n]{1,100}原文真源)[：:]"
)
OUTPUT_CONTRACT_MARKERS = (
    "只输出一个 JSON",
    "只输出裸 JSON",
    "顶层必须且只能包含",
    "字段必须严格为",
    "字段严格为",
    "契约严格为",
)
# 只拦没有业务问题、仅用于测量检索通道的合成探针；真实的延迟诊断问题必须放行。
RECALL_PROBE_RE = re.compile(
    r"\A(?:随便|任意)(?:用|给|选)?(?:一个|一条|条)?"
    r"(?:查询|问题|关键词).{0,8}(?:测|测试)(?:一下)?"
    r"(?:检索|召回)?(?:(?:延迟|耗时|性能)(?:基线)?|基线)[？?。！!]?\Z",
    re.IGNORECASE,
)


def is_system_prompt(content: Any) -> bool:
    normalized = strip_host_envelope(content)
    if not normalized:
        return False
    lowered = normalized.lower()
    return bool(
        SYSTEM_PROMPT_HEADER_RE.search(normalized)
        or DELEGATED_TASK_HEADER_RE.search(normalized)
        or (
            any(marker.lower() in lowered for marker in OUTPUT_CONTRACT_MARKERS)
            and JSON_CONTRACT_RE.search(normalized)
            and MACHINE_PAYLOAD_RE.search(normalized)
        )
    )


def is_recall_probe(content: Any) -> bool:
    return bool(RECALL_PROBE_RE.fullmatch(strip_host_envelope(content)))


def is_recall_noise(content: Any) -> bool:
    """Return whether a query has no user recall intent."""
    raw = str(content or "").strip()
    if not raw:
        return False
    stripped = strip_host_envelope(raw)
    if not stripped:
        return True
    return is_system_prompt(stripped) or is_recall_probe(stripped)


def bounded_recall_query(content: Any) -> str:
    """Bound subprocess/tokenization cost while retaining questions at either end."""
    query = str(content)
    if len(query) <= MAX_RECALL_QUERY_CHARS:
        return query
    head_chars = MAX_RECALL_QUERY_CHARS - RECALL_QUERY_TAIL_CHARS - 1
    return query[:head_chars] + "\n" + query[-RECALL_QUERY_TAIL_CHARS:]


def noise_category(content: Any, role: str | None = None) -> str | None:
    """Return one exclusive category shared by capture and pruning."""
    normalized = str(content).strip()
    lowered = normalized.lower()
    if lowered.startswith("<task-notification>") or SYSTEM_NOTIFICATION_MARKER in lowered:
        return "notification"
    if IMAGE_PLACEHOLDER_RE.fullmatch(normalized):
        return "image_placeholder"
    if is_system_prompt(normalized):
        return "system_prompt"
    if role != "summary" and len(normalized) < MIN_CONTENT_CHARS:
        return "short"
    return None


def is_noise_content(content: Any, role: str | None = None) -> bool:
    return noise_category(content, role) is not None


# --- Shared R1 Read-Only / Audit / Reuse Intent Classifier (single source of truth) ---

EDIT_TOOL_NAMES = frozenset({"edit", "write", "multiedit", "apply_patch"})

_UNIVERSAL_NO_EDIT_RE = re.compile(
    r"(?:"
    r"(?:不要|不需要|别|禁止|严禁|不得|切勿|无需|不用|不准)(?:去|再|进行|执行)?(?:修改|改动|改写|改|编辑|写入|写|创建|新建|删除|触碰|动)"
    r"(?:任何|现有|当前)?(?:代码|源码|源文件|文件|业务代码|仓库文件|项目文件|代码或文件|文件或代码)"
    r"|零修改|零改动|零写入|0\s*写入|0\s*修改|只分析不改|只看不改|仅分析不修改|仅审查不修改|只审计不改"
    r"|不改代码|不改文件|不动代码|不动文件|勿改代码|勿改文件|不写代码|不修改任何|不改动任何"
    r"|严格只读(?:独立)?(?:审计|审查|核验|复核|核查|排查|排障|分析|方式|模式|执行|角色)"
    r"|你是[^。\n]{0,30}只读(?:独立)?(?:审计|审查|核验)"
    r"|\bstrictly\s+read[- ]?only\b"
    r"|\b(?:do\s+not|don't|never|must\s+not|cannot|can't)\s+"
    r"(?:edit|modify|write|change|touch|patch|mutate|alter)\s+"
    r"(?:any\s+)?(?:code|files?|source(?:\s+files?)?|workspace|repo(?:sitory)?)\b"
    r"|\bno\s+(?:edits?|code\s+changes?|file\s+modifications?|writes?)\b"
    r")",
    re.IGNORECASE,
)

_READONLY_DIRECTIVE_RE = re.compile(
    r"(?:"
    r"(?:请|帮我|麻烦|先|仅|只)(?:做|进行|执行|开展|以)?(?:一下|下|一次|一份|一轮)?(?:严格|纯)?只读"
    r"(?:审计|审查|核验|复核|核对|检查|分析|排查|排障|调研|探索|评估|巡检|验证|对比|回放|查看)"
    r"|\A\s*(?:严格|仅)?只读(?:审计|审查|核验|复核|核对|检查|分析|排查|排障|评估|巡检)"
    r"|\b(?:perform|run|do|conduct)\s+(?:a\s+)?read[- ]?only\s+"
    r"(?:audit|review|check|analysis|inspection|probe|scan|verification)\b"
    r"|\bread[- ]?only\s+(?:audit|review|check|analysis|inspection|mode|probe|task|verification)\b"
    r"|\b(?:audit|review)[- ]?only\b"
    r")",
    re.IGNORECASE,
)

_NEGATED_MUTATION_RE = re.compile(
    r"(?:"
    r"(?:不要|不需要|别|禁止|严禁|不得|无需|不用|切勿|没有|没|未|无法|未能|不能|不)(?:去|再)?(?:修改|改动|改|编辑|写入|动|修复|重构|删除|更新|创建|新增|添加|触碰)"
    r"(?:任何)?(?:代码|文件|配置|分支|线上|生产|主干|插件|main|dev)?"
    r"|(?:当前|本次|此次|这次|上次|最近|这些|那些|所有|全部|已有|现有|历史)(?:\s*[A-Za-z0-9_.\u4e00-\u9fff-]{1,20})?\s*(?:的)?\s*(?:改动|修改|变更|修复|更新)"
    r"|(?:代码|文件|配置|分支|commit|pr|提交)\s*(?:的)?\s*(?:改动|修改|变更|修复|更新)"
    r"|\b(?:do\s+not|don't|without|never|avoid|did\s+not|didn't|not)\s+"
    r"(?:edit|modify|modifying|chang(?:e|ing)|writ(?:e|ing)|fix|refactor|delet(?:e|ing)|updat(?:e|ing)|touch|patch)\w*"
    r"(?:\s*(?:,|or|and|/)\s*(?:edit|modify|modifying|chang(?:e|ing)|writ(?:e|ing)|fix|refactor|delet(?:e|ing)|updat(?:e|ing)|touch|patch)\w*)*\b"
    r")",
    re.IGNORECASE,
)

_NON_IMPERATIVE_NOUN_RE = re.compile(
    r"(?:"
    r"(?:修复|改造|重构|升级|改进|优化|迁移|开发)(?:方案|建议|计划|路线图|评估|报告|结论|风险|影响|对比|清单)"
    r"|(?:代码|源码)(?:审查|审计|走查|分析|阅读|质量|结构|逻辑|风格)"
    r"|(?:实现|设计)(?:原理|逻辑|方式|细节|机制|现状|路径)"
    r"|(?:修改|改动|变更)(?:记录|历史|日志|列表|统计|摘要|报告|说明|情况|原因|范围|影响)"
    r"|\bcode\s+(?:review|audit|analysis|walkthrough|inspection|quality)\b"
    r"|\b(?:review|audit|inspect|explain|analyze|analyse|summarize|compare)\s+"
    r"(?:the\s+|this\s+|these\s+|our\s+|current\s+|recent\s+)?(?:code|diff|changes?|fix(?:es)?|refactor(?:ing)?|pr|commit|implementation|patch)\b"
    r"|\b(?:fix|refactor|upgrade|migration)\s+(?:plan|proposal|roadmap|report|assessment|review)\b"
    r")",
    re.IGNORECASE,
)

_MUTATION_INTENT_RE = re.compile(
    r"(?:"
    r"(?:修复|修改|改动)(?!记录|历史|日志|列表|统计|摘要|报告|说明|情况|原因|方案|建议|计划|路线图|范围|影响)"
    r"|改一下|改下|改写|编辑|编写|补写|重写|写入|写(?:一个|个|一份|一段|段|好|完|进)"
    r"|实现(?!原理|逻辑|方式|细节|机制|现状|路径)|重构(?!方案|建议|计划|评估|路线图)"
    r"|新增|添加|增加|补充|补全|创建|新建|删除|移除|删掉|替换|更新(?!记录|历史|日志|列表|摘要|说明|情况)|升级(?!方案|路线图|评估)|迁移(?!方案|计划|评估)"
    r"|拆分|合并|补齐|加上|接入|集成|改造(?!方案|计划|评估)|开发(?!计划|评估)"
    r"|调整.{0,12}(?:代码|实现|逻辑|配置|函数|模块|测试)"
    r"|优化.{0,12}(?:代码|实现|逻辑|函数|模块|查询|性能)"
    r"|\b(?:fix|fixes|fixing|implement|implements|implementing|refactor|refactoring|"
    r"edit|editing|write|writing|create|creating|add|adding|modify|modifying|"
    r"update|updating|patch|patching|change|changing|replace|replacing|"
    r"delete|deleting|remove|removing|migrate|migrating|wire|wiring|build|building)\b"
    r")",
    re.IGNORECASE,
)

_TELEMETRY_REUSE_MENTION_RE = re.compile(
    r"(?:"
    r"\[Sulde\s+主动复用辅助[^\]]*\]"
    r"|[`'\"“”](?:主动)?(?:复用|重用)(?:辅助|候选|建议|检查)[`'\"“”]"
    r"|(?:空候选|只读|监控|巡检|误触发|误报)[^\n。；;]{0,12}(?:主动)?(?:复用|重用)(?:辅助|候选|建议|检查)"
    r"|(?:主动)?(?:复用|重用)(?:辅助|候选|建议|检查)(?:误报|误触发|命中|空候选|次数|计数|统计|告警|噪音|拦截|抑制|收紧|分布|占比|指标|率|提示)"
    r"|主动复用辅助"
    r")",
    re.IGNORECASE,
)

_EXPLICIT_REUSE_RE = re.compile(
    r"(?:"
    r"(?:做|跑|运行|执行|查|查看|帮我|请)(?:一下|下)?(?:复用|重用)(?:检查|建议|分析)"
    r"|(?:查找|找|搜索|推荐|给出|列出|看看有没有|看看有哪些)(?:可)?(?:复用|重用)(?:候选|函数|工具|模块|实现|逻辑|代码|辅助|已有)"
    r"|(?:复用|重用)(?:检查|建议|已有)(?!误报|误触发|命中|空候选|次数|计数|统计|告警|噪音|拦截|抑制|收紧|分布|占比|指标|率|提示)"
    r"|查找可复用|有没有可复用|可以复用"
    r"|\b(?:reuse\s+(?:check|advice|candidate|existing|helper)|check\s+for\s+reusable)\b"
    r")",
    re.IGNORECASE,
)

_MONITORING_SAMPLING_RE = re.compile(
    r"(?:"
    r"监控采样|健康采样|遥测采样|巡检采样|采样窗口|监控巡检|定时巡检|只读巡检|只读健康检查|健康检查巡检"
    r"|(?:2h|双小时)\s*窗口|双小时窗"
    r"|\bsulde-live-monitoring\b"
    r"|\bsession_telemetry_audit\b"
    r"|\bsulde-status\s+--json\b"
    r")",
    re.IGNORECASE,
)

_DISPATCH_OR_REPORT_RE = re.compile(
    r"(?:"
    r"\borca\s+orchestration\s+send\b"
    r"|\bdispatch_prompt\b"
    r"|回调\s*bot\s*[:：]|任务已结束|收到回调|转发回调"
    r"|向主人汇报|起草审批摘要|审批摘要|进度汇报|进度同步|状态汇报|汇报当前状态"
    r"|跟踪\s*Item\s*#|更新监控记忆|记录巡检结果|汇总本轮巡检"
    r")",
    re.IGNORECASE,
)

_STRICT_ENVELOPE_RE = re.compile(
    r"(?:"
    r"定时巡检|只读巡检|只读健康检查"
    r"|(?:2h|双小时)\s*窗口|双小时窗"
    r"|\bsulde-live-monitoring\b"
    r"|\borca\s+orchestration\s+send\b"
    r"|\bdispatch_prompt\b"
    r"|回调\s*bot\s*[:：]|收到回调|任务已结束|向主人汇报|起草审批摘要|更新监控记忆|记录巡检结果"
    r")",
    re.IGNORECASE,
)

_REPORTED_ACTION_RE = re.compile(
    r"(?:"
    r"(?:已|已经|刚才|刚刚|本次|此前)(?:完成|修复|修改|改动|更新|升级|重构|补齐|落地)"
    r"|(?:修复|修改|改动|更新|升级|重构)了"
    r"|(?:运行|执行|跑|查看|读取|检查|审计|扫描)\s*[^\s，。,；;]{0,80}\.(?:py|ts|tsx|js|jsx|kt|swift|dart|go|rs|ets)\b"
    r"|\b(?:run|running|execute|executing|read|inspect|check|audit)\s+[^\s,;]{0,80}\.(?:py|ts|tsx|js|jsx|kt|swift|dart|go|rs|ets)\b"
    r")",
    re.IGNORECASE,
)

_IMPERATIVE_CODE_FILE_EDIT_RE = re.compile(
    r"(?:"
    r"(?:修复|修改|改动|改写|编辑|重构|重写|更新|补齐|补写|实现|改造|新增|优化)[^。\n，,；;:：]{0,80}\.(?:py|ts|tsx|js|jsx|kt|swift|dart|go|rs|ets)\b"
    r"|[A-Za-z0-9_./-]+\.(?:py|ts|tsx|js|jsx|kt|swift|dart|go|rs|ets)[^。\n，,；;]{0,20}(?:中|里|的)?(?:代码|函数|逻辑|实现|单测|bug|报错|异常)[^。\n，,；;]{0,20}(?:修复|修改|重构|补齐|重写|更新|改一下|改写)"
    r"|\b(?:fix|edit|modify|refactor|patch|implement|rewrite|update)\s+(?:the\s+)?(?:file\s+)?[A-Za-z0-9_./-]+\.(?:py|ts|tsx|js|jsx|kt|swift|dart|go|rs|ets)\b"
    r")",
    re.IGNORECASE,
)

_EXPLICIT_CODE_BUG_DEBUG_RE = re.compile(
    r"(?:"
    r"(?:调试|排查|定位|诊断|修复)[^。\n，,；;]{0,80}(?:\.(?:py|ts|tsx|js|jsx|kt|swift|dart|go|rs|ets)\b|bug|崩溃|报错|traceback|exception)"
    r"|\b(?:debug|fix|diagnose|troubleshoot)\s+[^\n,;]{0,80}(?:\.(?:py|ts|tsx|js|jsx|kt|swift|dart|go|rs|ets)\b|bug|crash|error|exception)\b"
    r")",
    re.IGNORECASE,
)


def is_monitoring_or_dispatch_prompt(prompt: Any) -> bool:
    """Return True for telemetry/health monitoring, sampling, dispatch, or status-report turns."""
    text = strip_host_envelope(prompt)[:8192]
    if not text:
        return False
    return bool(_MONITORING_SAMPLING_RE.search(text) or _DISPATCH_OR_REPORT_RE.search(text))


def has_imperative_code_file_edit(prompt: Any) -> bool:
    """Return True when a prompt directly asks to edit a source code file (outside pure dispatch/sampling)."""
    text = strip_host_envelope(prompt)[:8192]
    if not text or _STRICT_ENVELOPE_RE.search(text):
        return False
    cleaned = _REPORTED_ACTION_RE.sub(" ", strip_negated_mutations(text))
    return bool(_IMPERATIVE_CODE_FILE_EDIT_RE.search(cleaned))


def should_suppress_kb_monitoring_prompt(prompt: Any) -> bool:
    """Return True when KB recall should skip a monitoring/dispatch envelope unless debugging code."""
    text = strip_host_envelope(prompt)[:8192]
    if not is_monitoring_or_dispatch_prompt(text):
        return False
    if _STRICT_ENVELOPE_RE.search(text):
        return True
    cleaned = _REPORTED_ACTION_RE.sub(" ", strip_negated_mutations(text))
    return not bool(
        _IMPERATIVE_CODE_FILE_EDIT_RE.search(cleaned)
        or _EXPLICIT_CODE_BUG_DEBUG_RE.search(cleaned)
    )


@dataclass(frozen=True)
class PromptReuseIntent:
    """Canonical read-only / audit / reuse classification shared across all hosts."""

    is_readonly: bool
    has_edit_tool: bool
    has_mutation_intent: bool
    has_explicit_reuse: bool
    is_global_readonly: bool
    allow_reuse: bool
    reason: str


def strip_negated_mutations(prompt: str) -> str:
    """Remove negated mutation clauses and non-imperative noun compounds."""
    text = strip_host_envelope(prompt)[:8192]
    text = _NEGATED_MUTATION_RE.sub(" ", text)
    return _NON_IMPERATIVE_NOUN_RE.sub(" ", text)


def classify_prompt_reuse_intent(prompt: Any, *, tool_name: str = "") -> PromptReuseIntent:
    """Single source of truth distinguishing read-only/audit prompts from edit turns."""
    tool = str(tool_name or "").strip().lower()
    has_edit_tool = tool in EDIT_TOOL_NAMES
    if has_edit_tool:
        return PromptReuseIntent(
            is_readonly=False,
            has_edit_tool=True,
            has_mutation_intent=True,
            has_explicit_reuse=False,
            is_global_readonly=False,
            allow_reuse=True,
            reason="edit_tool",
        )
    text = strip_host_envelope(prompt)[:8192]
    if not text:
        return PromptReuseIntent(
            is_readonly=True,
            has_edit_tool=False,
            has_mutation_intent=False,
            has_explicit_reuse=False,
            is_global_readonly=False,
            allow_reuse=False,
            reason="empty",
        )
    if is_short_approval_or_continuation(text):
        return PromptReuseIntent(
            is_readonly=True,
            has_edit_tool=False,
            has_mutation_intent=False,
            has_explicit_reuse=False,
            is_global_readonly=False,
            allow_reuse=False,
            reason="short_approval_or_continuation",
        )
    is_global_readonly = bool(_UNIVERSAL_NO_EDIT_RE.search(text) or _READONLY_DIRECTIVE_RE.search(text))
    cleaned = strip_negated_mutations(text)
    reuse_probe_text = _TELEMETRY_REUSE_MENTION_RE.sub(" ", cleaned)
    has_explicit_reuse = bool(_EXPLICIT_REUSE_RE.search(reuse_probe_text))
    if is_global_readonly:
        return PromptReuseIntent(
            is_readonly=True,
            has_edit_tool=False,
            has_mutation_intent=False,
            has_explicit_reuse=has_explicit_reuse,
            is_global_readonly=True,
            allow_reuse=False,
            reason="global_readonly",
        )
    is_strict_envelope = bool(_STRICT_ENVELOPE_RE.search(text))
    if (
        is_monitoring_or_dispatch_prompt(text)
        and (is_strict_envelope or not has_explicit_reuse)
        and not has_imperative_code_file_edit(text)
    ):
        return PromptReuseIntent(
            is_readonly=True,
            has_edit_tool=False,
            has_mutation_intent=False,
            has_explicit_reuse=False,
            is_global_readonly=False,
            allow_reuse=False,
            reason="monitoring_or_dispatch",
        )
    has_mutation = bool(_MUTATION_INTENT_RE.search(cleaned))
    if has_explicit_reuse:
        return PromptReuseIntent(
            is_readonly=False,
            has_edit_tool=False,
            has_mutation_intent=has_mutation,
            has_explicit_reuse=True,
            is_global_readonly=False,
            allow_reuse=True,
            reason="explicit_reuse",
        )
    if has_mutation:
        return PromptReuseIntent(
            is_readonly=False,
            has_edit_tool=False,
            has_mutation_intent=True,
            has_explicit_reuse=False,
            is_global_readonly=False,
            allow_reuse=True,
            reason="mutation_intent",
        )
    return PromptReuseIntent(
        is_readonly=True,
        has_edit_tool=False,
        has_mutation_intent=False,
        has_explicit_reuse=False,
        is_global_readonly=False,
        allow_reuse=False,
        reason="readonly_or_non_coding",
    )


def is_readonly_or_audit_prompt(prompt: Any, *, tool_name: str = "") -> bool:
    """Return True when the prompt/tool turn should NOT receive coding reuse advice."""
    return classify_prompt_reuse_intent(prompt, tool_name=tool_name).is_readonly


# --- Shared R3 Task-Slash Stripping & Trivial Recall Noise Gate ---

_TASK_SLASH_PREFIX_RE = re.compile(
    r"\A/(?:goal|swarm|plan|boost|grill-me|teamwork|diagnose)[ \t]+(.+)\Z",
    re.IGNORECASE | re.DOTALL,
)

_TRIVIAL_PLEASANTRY_RE = re.compile(
    r"\A[\s`\"'“”‘’,.，。!！?？:：;；~～\-—_]*"
    r"(?:"
    r"继续|继续吧|好的|好|好呀|好哒|收到|明白|明白了|了解|了解了|知道了|可以|行|行的|没问题"
    r"|同意|批准|通过|确认|谢谢|感谢|辛苦了|不错|很好|进入下一步|下一步|开始|开始吧|动手吧|执行吧"
    r"|按这个做|就这样|是的|对|对的|嗯|嗯嗯|哦|ok了"
    r"|ok|okay|k|yes|yep|yeah|yup|sure|alright|got\s+it|sounds\s+good|looks\s+good|lgtm"
    r"|thanks|thank\s+you|thx|ty|continue|proceed|go\s+ahead|next|next\s+step|do\s+it"
    r"|ship\s+it|approved|confirmed|done|great|nice|cool|ack"
    r")"
    r"[\s`\"'“”‘’,.，。!！?？:：;；~～\-—_]*\Z",
    re.IGNORECASE,
)


def strip_task_slash_prefix(prompt: Any) -> str:
    """Strip host envelopes and AGY/task mode slash prefixes (/goal, /plan, /swarm, etc.)."""
    text = strip_host_envelope(prompt)
    if not text.startswith("/"):
        return text
    match = _TASK_SLASH_PREFIX_RE.match(text)
    if match:
        body = match.group(1).strip()
        if body:
            return body
    return text


def is_trivial_recall_prompt(prompt: Any, *, min_chars: int = 6) -> bool:
    """Return True for empty, bare/control slash commands, short approvals, and pleasantries."""
    effective = strip_task_slash_prefix(prompt)
    if not effective or effective.startswith("/"):
        return True
    if _TRIVIAL_PLEASANTRY_RE.fullmatch(effective) or is_short_approval_or_continuation(effective):
        return True
    return len(effective) < max(1, int(min_chars))
