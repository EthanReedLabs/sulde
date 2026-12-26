"""Unified 7-Class Problem Triage Engine (advisory-only, zero I/O, cross-platform).

This module is the single source of truth for Sulde's 7-class problem triage
rubric, pre-plan questions, independent-audit P0 veto rule, prompt-stage
trigger classifier, and cross-service topology cue vocabulary.

All outputs are strictly advisory: this module never performs disk/network I/O,
never invokes subprocesses, and never emits execution-permission veto keys.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any

try:
    from sulde.advisory.host_envelope import is_short_approval_or_continuation, strip_host_envelope
    from sulde.advisory.verification_taxonomy import render_compact_cue
except (ImportError, ModuleNotFoundError):
    import importlib.util as _ilu
    from pathlib import Path as _Path
    import sys as _sys

    def _load_sibling_advisory(mod_name: str, filename: str):
        spec = _ilu.spec_from_file_location(mod_name, _Path(__file__).resolve().with_name(filename))
        if spec is None or spec.loader is None:
            raise ModuleNotFoundError(mod_name)
        mod = _ilu.module_from_spec(spec)
        _sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        return mod

    _he_mod = _load_sibling_advisory("_sulde_local_host_envelope", "host_envelope.py")
    strip_host_envelope = _he_mod.strip_host_envelope
    is_short_approval_or_continuation = _he_mod.is_short_approval_or_continuation
    render_compact_cue = _load_sibling_advisory(
        "_sulde_local_verification_taxonomy", "verification_taxonomy.py"
    ).render_compact_cue

SCHEMA = "sulde-problem-triage-v1"
TOPOLOGY_SCHEMA = "sulde-topology-checks-v1"
TRIAGE_HEADER = "[Sulde 问题定性分诊；仅建议，不改变权限]"
MAX_HINT_CHARS = 480


@dataclass(frozen=True)
class ProblemClass:
    """One canonical entry in Sulde's 7-class problem triage rubric."""

    index: int
    key: str
    title: str
    systemic: bool
    required_route: str
    forbidden_shortcut: str


PROBLEM_CLASSES: tuple[ProblemClass, ...] = (
    ProblemClass(
        index=1,
        key="point_defect",
        title="点状实现缺陷（补丁级）",
        systemic=False,
        required_route="最小精准修复 + 负向单测锁死（禁无关重构）",
        forbidden_shortcut="禁无关重构或无回归锁死的随手改动",
    ),
    ProblemClass(
        index=2,
        key="architecture_topology",
        title="架构与拓扑结构性问题",
        systemic=True,
        required_route="先写 ADR 多方案定量权衡 + 解耦所有权与进程生命周期 + 故障注入验收（禁调超时/sleep/吞错补丁）",
        forbidden_shortcut="禁调超时/sleep/吞错补丁",
    ),
    ProblemClass(
        index=3,
        key="contract_drift",
        title="跨组件协议与契约漂移",
        systemic=True,
        required_route="单一事实源契约钉死 + 真依赖集成测试入 CI（禁造更复杂假 Mock）",
        forbidden_shortcut="禁造更复杂假 Mock",
    ),
    ProblemClass(
        index=4,
        key="consistency_resilience",
        title="资金/数据一致性与韧性问题",
        systemic=True,
        required_route="状态机区分硬撤销与瞬态抖动 + 幂等/断点保护 + 未知先回读（禁整单作废/盲重放）",
        forbidden_shortcut="禁整单作废/盲重放",
    ),
    ProblemClass(
        index=5,
        key="platform_delivery",
        title="平台/环境/构建交付问题",
        systemic=False,
        required_route="声明式配置/平台抽象锁死 + 目标平台实机或容器回归",
        forbidden_shortcut="禁靠临时环境参数或手工补丁掩盖平台差异",
    ),
    ProblemClass(
        index=6,
        key="observability_blindspot",
        title="可观测性与验收盲区问题",
        systemic=True,
        required_route="禁静默吞错 + 消费端 SLI/告警同批交付 + 跨周期主路径验收",
        forbidden_shortcut="禁静默吞错或无告警盲目上线",
    ),
    ProblemClass(
        index=7,
        key="cross_cutting_baseline",
        title="全局横切规范缺失（UI/安全/权限）",
        systemic=True,
        required_route="先立唯一全局基线与共享底座，再分批消费 + 自动巡检",
        forbidden_shortcut="禁在局部页面/模块零散打补丁",
    ),
)

SYSTEMIC_CLASS_INDICES: frozenset[int] = frozenset({2, 3, 4, 6, 7})

PRE_PLAN_QUESTIONS: tuple[str, ...] = (
    "滚动发版、多副本、进程重启或跨平台切换时，本问题是否会换种方式复发？",
    "是否涉及跨服务协议契约、资金/状态失血或组件所有权错配？",
    "对应可观测性（日志/指标/告警）与防复发回归测试是否与代码同批交付？",
)

P0_AUDIT_VETO_RULE: str = (
    "独立审查/审计 P0 否决红线：将 ②/③/④/⑥/⑦ 系统性债务按局部调超时、加 sleep、"
    "静默吞错或最小文件 Diff 补丁收口，构成 P0 级一票否决项（独立审查/审计禁止签发 PASS）；"
    "必须明确区分「最小充分设计」（按问题定性闭合根因、消费者与防复发链）与「最小文件 Diff」（局部止血掩盖结构债务）。"
)

TOPOLOGY_PATTERNS: dict[str, str] = {
    "shared_state_lifecycle": (
        r"sqlite|replica|docker[_-]?compose|dockerfile|kubernetes|\bk8s\b|"
        r"shutdown|sigterm|graceful|worker|shared[_-]?volume|mount"
    ),
    "cross_service_contract": (
        r"nacos|consul|etcd|grpc|protobuf|webhook|upstream|"
        r"long[_-]?poll|watch|endpoint|gateway|microservice"
    ),
    "consistency_billing": (
        r"billing|charge|deduct|refund|payment|quota|ledger|"
        r"idempoten|transaction|outbox|compensat"
    ),
    "observability_swallow": (
        r"except\s+exception|silent|swallow|suppress|alert|metric|"
        r"healthcheck|readiness|liveness|\bsli\b|\bslo\b"
    ),
    "cross_cutting_policy": (
        r"rbac|\bacl\b|authz|middleware|design[_-]?token|"
        r"error[_-]?code|security[_-]?policy"
    ),
}

TOPOLOGY_CHECKS: dict[str, tuple[int, str, str]] = {
    "shared_state_lifecycle": (
        2,
        "共享状态与进程生命周期",
        "核对多副本、滚动发版、共享 SQLite/本地卷及进程退出清理归属；是否需解耦状态所有权与写 ADR？",
    ),
    "cross_service_contract": (
        3,
        "跨服务协议与配置契约",
        "核对外部配置/注册中心及跨服务 RPC/HTTP 契约的单一事实源、断连恢复与真依赖集成验证。",
    ),
    "consistency_billing": (
        4,
        "资金与状态一致性韧性",
        "核对计费/扣减/退款/状态机的硬撤销与瞬态抖动边界、幂等键、断点保护与未知先回读。",
    ),
    "observability_swallow": (
        6,
        "可观测性与静默吞错盲区",
        "核对宽泛异常捕获/静默吞错是否掩盖故障，消费端 SLI/告警与跨周期主路径验收是否同批交付。",
    ),
    "cross_cutting_policy": (
        7,
        "全局横切规范与权限基线",
        "核对鉴权/权限/错误码/设计规范是否已立唯一全局基线与共享底座，避免各模块零散打补丁。",
    ),
}

_SHORT_CLASS_LABELS: dict[int, str] = {
    1: "①点状",
    2: "②架构拓扑",
    3: "③契约漂移",
    4: "④一致性韧性",
    5: "⑤平台交付",
    6: "⑥可观测盲区",
    7: "⑦全局基线",
}

_EDIT_TOOL_NAMES = frozenset({"edit", "write", "multiedit", "apply_patch"})
_LEADING_SPLIT_RE = re.compile(r"[,，;；。!！\n]|\.(?=\s|$)")
_PAUSE_CANCEL_RE = re.compile(
    r"(?:请)?(?:先|立即)?(?:暂停|停止|取消)(?:当前)?(?:任务|修复|诊断|修改|执行|操作)?"
    r"|先别(?:改|动|继续)"
    r"|(?:please\s+)?(?:stop|pause|cancel)(?:\s+(?:the\s+)?(?:current\s+)?"
    r"(?:task|repair|diagnosis|editing|changing|executing|fixing|work))?",
    re.IGNORECASE,
)

_GREETING_CHAT_RE = re.compile(
    r"^(?:"
    r"你好|您好|嗨|哈喽|早上好|下午好|晚上好|谢谢|感谢|好的|收到|明白|ok|okay|hi|hello|hey|thanks|thank you"
    r"|今天星期几|现在几点|天气怎么样"
    r")[。!！?？.\s]*$",
    re.IGNORECASE,
)

_BARE_CONTINUATION_RE = re.compile(
    r"^(?:"
    r"(?:请)?(?:继续|接着|进入下一步|下一步|开始下一步|继续执行|继续完成|继续当前任务)"
    r"|(?:please\s+)?(?:continue|resume|proceed|next|go\s+on)(?:\s+(?:with\s+)?(?:the\s+)?(?:approved\s+)?(?:task|work|step|plan))?"
    r")[。!！.\s]*$",
    re.IGNORECASE,
)

_NEGATED_EDIT_RE = re.compile(
    r"(?:"
    r"(?:不要|别|禁止|无需|不用|切勿|严禁|不能|先别|不)(?:去|再)?(?:修改|改动|改|编辑|写入|动|修复|重构|删除|更新|创建|新增|添加)"
    r"(?:任何)?(?:代码|文件|配置|分支)?"
    r"|\b(?:do\s+not|don't|without|never|avoid|not)\s+"
    r"(?:edit|modify|change|write|fix|refactor|delete|update|touch|patch)\w*"
    r"(?:\s*(?:,|or|and|/)\s*(?:edit|modify|change|write|fix|refactor|delete|update|touch|patch)\w*)*\b"
    r")",
    re.IGNORECASE,
)

_REVIEW_AUDIT_RE = re.compile(
    r"(?:"
    r"(?:独立|全面|严格)?(?:审查|审计|评审)(?:一下|下)?(?:当前|这份|这个|本次)?(?:修复方案|改造方案|实施方案|架构方案|设计方案|方案|代码|补丁|改动|变更|计划|架构|PR|diff)"
    r"|代码审查|独立审计|方案审计|架构审计|质量审计|方案评审"
    r"|\b(?:code\s+review|plan\s+review|design\s+review|arch(?:itecture)?\s+review|"
    r"independent\s+(?:review|audit)|"
    r"(?:review|audit)\s+(?:this|the|my|our)?\s*(?:plan|fix|patch|pr|diff|design|code|remediation|migration|architecture|changes?))\b"
    r")",
    re.IGNORECASE,
)

_PLAN_DESIGN_RE = re.compile(
    r"(?:"
    r"(?:出|给|给出|写|制定|设计|拟定|评估|整理)(?:一份|一个|一下|下)?(?:修复|实施|改造|设计|技术|架构|迁移|治理|根治|重构|优化)方案"
    r"|修复方案|实施方案|改造方案|设计方案|技术方案|迁移方案|治理方案|根治方案|重构方案"
    r"|架构(?:评估|设计|选型|演进|方案)|(?:写|起草|输出)\s*ADR"
    r"|\b(?:adr|migration\s+plan|remediation\s+plan|implementation\s+plan|"
    r"architecture\s+(?:design|evaluation|assessment|plan|proposal)|"
    r"plan\s+how\s+to\s+(?:fix|solve|migrate|refactor|redesign)|"
    r"design\s+(?:a\s+)?(?:fix|solution|migration|baseline)|redesign)\b"
    r")",
    re.IGNORECASE,
)

_READONLY_RCA_RE = re.compile(
    r"(?:"
    r"只读排障|只读诊断|只读分析|排障|根因分析|故障分析|排查|诊断"
    r"|(?:只)?分析(?:一下|下)?(?:这次|本次|该)?(?:故障|根因|报错|崩溃|异常|泄漏|超时|失败|回归|问题)"
    r"|定位(?:一下|下)?(?:根因|原因|故障|bug|报错|失败)"
    r"|为什么.{0,30}(?:失败|报错|崩溃|挂了|卡住|超时|不生效|没触发|异常|丢数据|扣费|503|502|500)"
    r"|\b(?:root[\s-]?cause(?:\s+analysis)?|rca|troubleshoot\w*|diagnos\w*|debug(?:ging)?|"
    r"investigate\s+(?:the\s+)?(?:bug|failure|crash|error|incident|outage|regression|timeout|503|502|500))\b"
    r")",
    re.IGNORECASE,
)

_REPAIR_EDIT_RE = re.compile(
    r"(?:"
    r"(?:修复|修一下|修好|解决)(?!记录|历史|日志|列表|统计|摘要|报告|说明|情况|原因|方案)"
    r"|重构(?!方案|计划|评估)|改造(?!方案|计划|评估)|迁移(?!方案|计划|评估)"
    r"|\b(?:fix|fixes|fixing|hotfix|refactor|refactoring|patch|patching|remediate|remediating)\b"
    r")",
    re.IGNORECASE,
)

_PURE_LOOKUP_RE = re.compile(
    r"(?:"
    r"^(?:请)?(?:查看|列出|看看|展示|显示|解释(?:一下|下)?|说明(?:一下|下)?|介绍(?:一下|下)?|读一下|检查)"
    r"|\b(?:show|list|explain|describe|inspect|check|read|print|view)\b"
    r")",
    re.IGNORECASE,
)

_CLASS_CUE_PATTERNS: tuple[tuple[int, re.Pattern[str]], ...] = (
    (
        1,
        re.compile(
            r"正则|拼写|边界条件|空指针|单点(?:缺陷|bug|问题)|字段映射错"
            r"|\b(?:regex|regexp|typo|off[\s-]?by[\s-]?one|null[\s-]?check|edge[\s-]?case|point[\s-]?defect)\b",
            re.IGNORECASE,
        ),
    ),
    (
        2,
        re.compile(
            r"多副本|多实例|滚动发版|滚动更新|滚动部署|共享\s*sqlite|进程重启|服务重启|容器重启|"
            r"所有权错配|所有权|拓扑|架构(?:评估|耦合|拓扑|改造|瓶颈|缺陷)|生命周期|共享卷|本地盘"
            r"|\b(?:multi[\s-]?replica|rolling[\s-]?(?:deploy|update|release)|shared[\s-]?sqlite|"
            r"sqlite|replicas?|k8s|kubernetes|docker[\s-]?compose|restart|graceful\s+shutdown|"
            r"sigterm|ownership|topology|lifecycle)\b",
            re.IGNORECASE,
        ),
    ),
    (
        3,
        re.compile(
            r"跨服务|协议(?:漂移|不一致|契约)?|契约(?:漂移|不一致)?|长轮询|配置中心|注册中心|"
            r"假\s*mock|上下游|接口(?:契约|漂移|不兼容)"
            r"|\b(?:nacos|consul|etcd|rpc|grpc|proto(?:buf)?|api[\s-]?contract|contract[\s-]?drift|"
            r"long[\s-]?poll|watch\s*\(|cross[\s-]?service|webhook|upstream|downstream|fake\s+mock|mock)\b",
            re.IGNORECASE,
        ),
    ),
    (
        4,
        re.compile(
            r"计费|扣费|扣减|退款|付款|支付|资金|余额|额度|账务|账本|幂等|状态机|一致性|"
            r"整单作废|断点保护|盲重放|双写|并发竞争|瞬态抖动"
            r"|\b(?:billing|charge|charging|refund|deduct(?:ion)?|payment|quota|ledger|balance|"
            r"idempoten\w*|state[\s-]?machine|toctou|consisten\w*|outbox|compensat\w*|race\s+condition)\b",
            re.IGNORECASE,
        ),
    ),
    (
        5,
        re.compile(
            r"跨平台|构建(?:交付|失败)|打包|换行符|路径分隔符|环境差异|容器镜像|镜像构建"
            r"|\b(?:windows|linux|macos|darwin|wsl|crlf|docker|container|dockerfile|packaging|cross[\s-]?platform)\b",
            re.IGNORECASE,
        ),
    ),
    (
        6,
        re.compile(
            r"静默吞错|吞错|吞异常|静默失败|静默.{0,12}(?:吞|异常|失败|丢弃|忽略)|"
            r"0\s*告警|零告警|无告警|告警(?:缺失|空白)|监控(?:盲区|缺失)|可观测|漏验|验收盲区|指标缺失"
            r"|\b(?:swallow(?:ed|ing)?|silent[\s-]?(?:error|fail\w*|except\w*)|"
            r"silent\b.{0,30}\b(?:error|fail\w*|except\w*|catch|drop\w*)|"
            r"except\s+exception|0[\s-]?alert|zero[\s-]?alert|no[\s-]?alert|"
            r"monitoring|observability|\bsli\b|\bslo\b|blackout|blind[\s-]?spot)\b",
            re.IGNORECASE,
        ),
    ),
    (
        7,
        re.compile(
            r"设计规范|设计系统|全局基线|统一基线|权限(?:体系|基线|模型|策略)|"
            r"鉴权(?:体系|基线|中间件)?|横切|安全基线|统一错误码|UI\s*规范"
            r"|\b(?:design[\s-]?system|design[\s-]?token|cross[\s-]?cutting|global[\s-]?baseline|"
            r"rbac|authz|authorization|permission\s+(?:model|policy|baseline)|security\s+baseline)\b",
            re.IGNORECASE,
        ),
    ),
)

_TOPOLOGY_TRIGGER_RE = re.compile(
    r"多副本|多实例|滚动发版|滚动更新|跨服务|集群|容器|进程重启|所有权|注册中心|配置中心"
    r"|\b(?:replica|rolling[\s-]?deploy|cross[\s-]?service|cluster|k8s|kubernetes|"
    r"docker[\s-]?compose|nacos|consul|etcd|grpc|upstream|microservice|restart)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class TriageAssessment:
    """Result of classifying a prompt/tool event for 7-class problem triage."""

    should_emit: bool
    stage: str
    candidate_classes: tuple[int, ...] = ()
    systemic_cues: tuple[str, ...] = ()
    topology_check_needed: bool = False
    skip_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": SCHEMA,
            "should_emit": self.should_emit,
            "stage": self.stage,
            "candidate_classes": list(self.candidate_classes),
            "systemic_cues": list(self.systemic_cues),
            "topology_check_needed": self.topology_check_needed,
            "skip_reason": self.skip_reason,
        }


def is_pause_or_cancel(prompt: str) -> bool:
    """Match the exact leading pause/cancel imperative used by diagnostic_hint."""
    if not isinstance(prompt, str) or not prompt.strip():
        return False
    value = strip_host_envelope(prompt)[:8192].lstrip()
    if not value:
        return False
    leading = _LEADING_SPLIT_RE.split(value, maxsplit=1)[0].strip()
    return bool(_PAUSE_CANCEL_RE.fullmatch(leading))


def _detect_stage(raw_text: str, cleaned_text: str, *, tool_name: str) -> tuple[str, str]:
    if _REVIEW_AUDIT_RE.search(raw_text):
        return "review_audit", ""
    if _PLAN_DESIGN_RE.search(raw_text):
        return "plan_design", ""
    if _READONLY_RCA_RE.search(raw_text):
        return "readonly_rca", ""
    if _REPAIR_EDIT_RE.search(cleaned_text):
        return "repair_edit", ""
    if tool_name.strip().lower() in _EDIT_TOOL_NAMES:
        if _PURE_LOOKUP_RE.search(raw_text) and not _REPAIR_EDIT_RE.search(cleaned_text):
            return "none", "pure_fact_lookup"
        if len(cleaned_text.strip()) >= 8:
            return "repair_edit", ""
    if _PURE_LOOKUP_RE.search(raw_text):
        return "none", "pure_fact_lookup"
    return "none", "no_engineering_triage_intent"


def classify_prompt(prompt: str, *, tool_name: str = "") -> TriageAssessment:
    """Classify prompt/tool intent without any I/O or execution authority."""
    if not isinstance(prompt, str) or not prompt.strip():
        return TriageAssessment(should_emit=False, stage="none", skip_reason="empty_prompt")
    text = strip_host_envelope(prompt)[:8192].strip()
    if not text:
        return TriageAssessment(should_emit=False, stage="none", skip_reason="empty_prompt")
    if is_pause_or_cancel(text):
        return TriageAssessment(should_emit=False, stage="none", skip_reason="pause_or_cancel")
    if _GREETING_CHAT_RE.fullmatch(text):
        return TriageAssessment(should_emit=False, stage="none", skip_reason="greeting_or_chat")
    if _BARE_CONTINUATION_RE.fullmatch(text) or is_short_approval_or_continuation(text):
        return TriageAssessment(should_emit=False, stage="none", skip_reason="bare_continuation")

    cleaned = _NEGATED_EDIT_RE.sub(" ", text)
    stage, skip_reason = _detect_stage(text, cleaned, tool_name=tool_name)
    if stage == "none":
        return TriageAssessment(should_emit=False, stage="none", skip_reason=skip_reason)

    matched_indices = tuple(
        cls_idx for cls_idx, pattern in _CLASS_CUE_PATTERNS if pattern.search(text)
    )
    systemic_cues = tuple(
        PROBLEM_CLASSES[idx - 1].key
        for idx in matched_indices
        if idx in SYSTEMIC_CLASS_INDICES
    )
    topology_needed = bool(
        (set(matched_indices) & {2, 3, 4, 6}) or _TOPOLOGY_TRIGGER_RE.search(text)
    )
    return TriageAssessment(
        should_emit=True,
        stage=stage,
        candidate_classes=matched_indices,
        systemic_cues=systemic_cues,
        topology_check_needed=topology_needed,
        skip_reason="",
    )


def render_triage_hint(assessment: TriageAssessment) -> str:
    """Render a compact (<= 480 chars) advisory triage block."""
    if not assessment.should_emit:
        return ""
    parts: list[str] = [
        f"{TRIAGE_HEADER} 7类定性：①点状②架构拓扑③契约漂移④一致性韧性⑤平台交付⑥可观测盲区⑦全局基线；"
        "②③④⑥⑦禁局部调参/sleep/吞错补丁，须ADR或基线（最小充分设计≠最小文件Diff，违者独立审查P0否决）。",
    ]
    if assessment.candidate_classes:
        labels = "、".join(_SHORT_CLASS_LABELS[idx] for idx in assessment.candidate_classes)
        parts.append(f"线索(非定论)：{labels}。")
    questions = (
        f"方案前三问：1){PRE_PLAN_QUESTIONS[0]} "
        f"2){PRE_PLAN_QUESTIONS[1]} "
        f"3){PRE_PLAN_QUESTIONS[2]}"
    )
    parts.append(questions)
    if assessment.topology_check_needed:
        parts.append("先核跨服务/多副本拓扑与所有权（单仓扫描不证跨仓拓扑）。")
    cue = render_compact_cue(assessment)
    if cue:
        parts.append(cue)
    suffix = "详见 spec/problem-triage.md & spec/verification-taxonomy.md"
    body = " ".join(parts)
    text = f"{body} {suffix}"
    if len(text) <= MAX_HINT_CHARS:
        return text
    budget = MAX_HINT_CHARS - len(suffix) - 2
    if budget > 0:
        return f"{body[:budget]}… {suffix}"
    return text[: MAX_HINT_CHARS - 1] + "…"


def evaluate_triage_hint(
    payload: dict[str, Any] | str | None,
    *,
    tool_name: str = "",
) -> tuple[str, TriageAssessment]:
    """Evaluate a hook payload or raw prompt string into (hint_text, assessment)."""
    if isinstance(payload, dict):
        raw_prompt = payload.get("prompt")
        if raw_prompt is None:
            raw_prompt = payload.get("lastUserInput", "")
        prompt = raw_prompt if isinstance(raw_prompt, str) else ""
        effective_tool = tool_name or str(payload.get("tool_name") or payload.get("toolName") or "")
    elif isinstance(payload, str):
        prompt = payload
        effective_tool = tool_name
    else:
        prompt = ""
        effective_tool = tool_name
    assessment = classify_prompt(prompt, tool_name=effective_tool)
    return render_triage_hint(assessment), assessment


def triage_reference_line() -> str:
    """Single-line method summary consumed by execution_method projections."""
    return (
        "问题定性分诊（spec/problem-triage.md）：先按7类定性并答方案前三问；"
        "命中②/③/④/⑥/⑦禁局部调参/sleep/吞错补丁，须先立ADR或全局基线，"
        "区分「最小充分设计」与「最小文件Diff」（违者独立审查P0否决）。"
    )
