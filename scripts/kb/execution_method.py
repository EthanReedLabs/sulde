"""Pure input projections of the existing task-authoring method contract."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import re
import shlex
import sys

try:
    from sulde.advisory.host_envelope import is_short_approval_or_continuation, strip_host_envelope
    from sulde.advisory.problem_triage import triage_reference_line
    from sulde.advisory.verification_taxonomy import taxonomy_reference_line
except (ImportError, ModuleNotFoundError):
    _sulde_paths = Path(__file__).resolve().with_name("sulde_paths.py")
    if _sulde_paths.is_file():
        _boot_spec = importlib.util.spec_from_file_location(
            "_sulde_exec_boot_paths", _sulde_paths
        )
        if _boot_spec is not None and _boot_spec.loader is not None:
            _boot_mod = importlib.util.module_from_spec(_boot_spec)
            sys.modules[_boot_spec.name] = _boot_mod
            _boot_spec.loader.exec_module(_boot_mod)
    try:
        from sulde.advisory.host_envelope import is_short_approval_or_continuation, strip_host_envelope
        from sulde.advisory.problem_triage import triage_reference_line
        from sulde.advisory.verification_taxonomy import taxonomy_reference_line
    except (ImportError, ModuleNotFoundError):
        _adv_dir = Path(__file__).resolve().parents[2] / "sulde" / "advisory"
        _env_spec = importlib.util.spec_from_file_location(
            "_sulde_local_host_envelope", _adv_dir / "host_envelope.py"
        )
        _tax_spec = importlib.util.spec_from_file_location(
            "_sulde_local_verification_taxonomy", _adv_dir / "verification_taxonomy.py"
        )
        _tri_spec = importlib.util.spec_from_file_location(
            "_sulde_local_problem_triage", _adv_dir / "problem_triage.py"
        )
        if (
            _env_spec is None
            or _env_spec.loader is None
            or _tax_spec is None
            or _tax_spec.loader is None
            or _tri_spec is None
            or _tri_spec.loader is None
        ):
            raise
        _env_mod = importlib.util.module_from_spec(_env_spec)
        sys.modules[_env_spec.name] = _env_mod
        sys.modules.setdefault("sulde.advisory.host_envelope", _env_mod)
        _env_spec.loader.exec_module(_env_mod)
        _tax_mod = importlib.util.module_from_spec(_tax_spec)
        sys.modules[_tax_spec.name] = _tax_mod
        sys.modules.setdefault("sulde.advisory.verification_taxonomy", _tax_mod)
        _tax_spec.loader.exec_module(_tax_mod)
        _tri_mod = importlib.util.module_from_spec(_tri_spec)
        sys.modules[_tri_spec.name] = _tri_mod
        _tri_spec.loader.exec_module(_tri_mod)
        strip_host_envelope = _env_mod.strip_host_envelope
        is_short_approval_or_continuation = _env_mod.is_short_approval_or_continuation
        triage_reference_line = _tri_mod.triage_reference_line
        taxonomy_reference_line = _tax_mod.taxonomy_reference_line


def goal_method() -> str:
    """Cross-domain goal comparison; no enrollment or semantic classification."""
    return (
        "任务保原目标/质量；否定、换方法、费用依赖及收尾时核原目标→拟交付→实际产物；"
        "分最终/中间产物/替代/未验。复用不替代原交付；续接不改目标，能力先验，缺口留报告。"
    )


def outcome_method() -> str:
    """Shared source-to-outcome advice; it neither queries nor chooses D06 state."""
    return (
        "核当前 review_checks 关键关系/未知；缺项查源码、不锁任务。"
        "复核先据原需求/消费者找反例，再读作者解释；核最终版本、分节归属/证明前提与实际动作。"
        "D06 原预算：新缺口先定点，指导后同缺口新证据仍失败才分段，保共同不变量。"
        "缺报告格式≠功能失败。"
    )


def completion_method() -> str:
    """Shared advice before review/verification/reporting; no semantic judge."""
    return (
        "反问：目标没实现时，当前断言是否仍会通过？核实际断言与结果消费"
        "（内容/状态/持久化/失败恢复），非成功码/数量。"
        "声明对齐实证/环境，区分未执行/被阻断/未验项；"
        "模拟/缓存/本地≠真实/冷环境/生产；实验完成但收益未达标≠目标实现。"
        "复用当前有效证据，不额外扫库/跑模型/建表；缺入口用原报告。"
    ) + outcome_method()


def execution_method_reference() -> str:
    """Detailed guidance, loaded explicitly rather than repeated in every run."""
    return "Sulde 执行方法（不新增权限）\n" + goal_method() + "\n" + """明确停止线、预算；只读/仅测试，不扩授权。进展/失败不等“继续”；缺授权/决策/外部前置、预算尽/用户停交还。
新增功能验需求正反例；修复先正常对照，同夹具/断言旧红新绿；不得修改被测实现制造旧版失败。注入限外部边界，变异非旧缺陷。
重构验不变量再全量回归；文档免注入；验真实入口/受影响模块，模拟只证协议。
同一失败两次无新证据：查可达性/夹具/首个前置并换方法，不重跑/加超时/开任务/降断言；非重试器/审批门。
项目已确认的测试命令/入口，限授权范围；未知影响非小改。
必要验收后先收尾，再可选检查；预算尽留证据/剩余项，未完成交接、不伪造成功。
用户否定重审缺口/方法；续接留证据/下一步；集中复核、不自行 accepted；无关发现另记。
唯一临时目录、独占创建，不覆盖；正式证据按指定位置、不自动删除。
边界比预计/实际，解释遗漏/简化；基线差异≠本轮独有/权限；截断不称 as_predicted。
据任务/项目/生产实例，记来源/冲突/缺失；首改/变更/收尾用 diagnosis/源码查入口→配置→消费→失败恢复/取消释放；图仅辅助定位，未知非缺陷。
旧连接缺项/根未配：无 root describe→只读 CLI/源码，不重放写入。
按项目短命名/布局，最小设计；抽象需隔离/不变量/真实消费者。
预期失败用既有明确结果；精简保行为/异常契约/取消/释放，不吞错。未知副作用先回读，不盲重试/自锁。
同操作无副作用校验仅稳定区间合并；异步/回调/重入/状态变化留检查，无 await≠稳定；收益看全链。
注释写原因/边界；保许可证/来源/API 文档及安全/错误处理/兼容/必要日志；AIClient 非缺陷，不为拟人化删保护。
审查规则/设计/偏好/未知，附位置/依据/影响/选择，可无问题；引用≠已读，送达≠遵循，协议≠收益。
""" + triage_reference_line() + "\n" + taxonomy_reference_line() + "\n" + completion_method() + "\n"


def execution_method_prompt() -> str:
    """Pure, bounded input; the detailed reference has the same source identity."""
    return "Sulde方法（不新增权限）\n" + goal_method() + "\n" + """明确停止线、预算；未完成交接，不伪造成功，不自行 accepted。新增功能验正反例；修复先正常对照/注入→真实入口/受影响模块；不得修改被测实现制造旧版失败；重构验不变量再全量回归；文档免注入。
首改/变更/收尾用 diagnosis/源码查入口→配置→消费→失败恢复/取消释放；图仅辅助定位。项目已确认的测试命令；按项目惯例复用/最小设计/预期失败明确；稳定区间合并校验，异步/回调/重入/状态变化重检。
必要验收后先收尾，再可选检查；唯一临时目录、独占创建、不覆盖，正式证据保留。目标没实现时，当前断言是否仍会通过？核实际断言与结果消费；实验完成但收益未达标≠目标实现。
""" + outcome_method() + '\n旧连接查源码；详解：describe {"guide":"execution"}/spec/task-authoring.md\n'


def goal_method_anchor() -> str:
    """Compact goal-alignment anchor for interactive UserPromptSubmit turns (<= 45 chars)."""
    return "[Sulde 目标对齐] 保原目标/质量；分最终与中间产物，复用不替代原交付，续接不改。"


def _load_sibling(name: str):
    import importlib
    import sys
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name != name or name in sys.modules:
            raise
        from pathlib import Path
        loader = sys.modules.get("sulde.loader") or importlib.import_module("sulde.loader")
        return loader.load_module(Path(__file__).resolve().with_name(f"{name}.py"), name=name)


_LEADING_SPLIT_RE = re.compile(r"[,，;；。!！\n]|\.(?=\s|$)")
_LEADING_STOP_RE = re.compile(
    r"(?:请)?(?:先|立即)?(?:暂停|停止|取消)(?:当前)?(?:任务|修复|诊断|修改|执行|操作)?"
    r"|先别(?:改|动|继续)"
    r"|(?:please\s+)?(?:stop|pause|cancel)(?:\s+(?:the\s+)?(?:current\s+)?"
    r"(?:task|repair|diagnosis|editing|changing|executing|fixing|work))?",
    re.I,
)
_DIAG_TRIGGER_RE = re.compile(
    r"诊断|排查|修复|调试|故障|漏验|异常恢复|调用链|\b(?:bug|fix|debug|diagnos\w*|regression)\b",
    re.I,
)
_NEGATED_DIAG_RE = re.compile(
    r"(?:"
    r"(?:不需要|无需|不用|不必|别|不要|免于)(?:去|再|进行)?(?:调试|排查|诊断|排障|修复)"
    r"|(?:也|亦|都)?(?:无需|不用|不需要|不必)(?:调试|排查|诊断|排障|修复)"
    r"|\b(?:no\s+need\s+to|don't\s+need\s+to|do\s+not\s+need\s+to|without|skip|no)\s+"
    r"(?:debug(?:ging)?|diagnos\w*|troubleshoot\w*|fix(?:ing)?)"
    r"(?:\s+(?:or|and)\s+(?:debug(?:ging)?|diagnos\w*|troubleshoot\w*|fix(?:ing)?))*\b"
    r")",
    re.I,
)
_ADMIN_REPORT_RE = re.compile(
    r"(?:"
    r"(?:写进|写入|放进|加进|记入|整理成|汇总成|做成|做一份|做个|做|写一份|写个|起草|撰写|生成|输出|整理)"
    r"(?:一下|下)?(?:(?:本周|今日|今天|昨天|昨日|本月|本轮|本次)(?:的)?)?(?:工作)?"
    r"(?:周报|日报|月报|季报|汇报|复盘报告|复盘总结|会议纪要|会议日程|发版说明|发布说明|更新日志|变更日志)"
    r"|(?:更新|补充|维护|撰写|起草|生成|整理)\s*(?:一下|下)?\s*"
    r"(?:CHANGELOG(?:\.md)?|release\s+notes?|发版说明|发布说明|更新日志|变更日志)"
    r"(?!\s*(?:脚本|工具|生成器|插件|代码|解析|模块|函数|接口))"
    r"|\b(?:summarize|summary|draft|write|compile|prepare|update|recap)\b[^.\n]{0,60}"
    r"\b(?:weekly\s+report|daily\s+report|status\s+report|meeting\s+(?:minutes|notes)|"
    r"changelog(?:\.md)?|release\s+notes?|retrospective\s+report)\b"
    r"|\b(?:weekly\s+report|daily\s+report|meeting\s+(?:minutes|notes)|"
    r"changelog(?:\.md)?|release\s+notes?)\b[^.\n]{0,60}"
    r"\b(?:summarize|summary|record|list|document|recap)\b"
    r")",
    re.I,
)
_RETRO_REPORT_MENTION_RE = re.compile(
    r"(?:"
    r"(?:昨天|昨日|上周|本周|上月|本月|本轮|本次|此次|之前|历史|已|已经|刚|刚刚|刚才|最近|记录|总结|汇总|列出|回顾|整理)"
    r"[^，,。；;\n]{0,28}(?:修复|排查|诊断|调试|故障|回归|\bbug\b|\bfix\w*|\bdebug\w*|\bregression\w*)"
    r"|(?:修复|排查|诊断|调试)(?:过|过的|的|了|记录|历史|日志|列表|摘要|报告|说明|情况|汇总|总结|统计)"
    r"|(?:故障|回归|\bbug\b)\s*(?:修复|记录|列表|汇总|总结|回顾|复盘|清单)"
    r"|\b(?:yesterday'?s|this\s+week'?s|recent|past|completed|resolved|fixed)\s+"
    r"(?:bug\s+fix(?:es)?|fix(?:es)?|regression(?:s)?|debugging|outage|incident)\b"
    r"|\b(?:bug\s+fixes|regression\s+fixes|fixed\s+bugs?|debugging\s+session)\b"
    r")",
    re.I,
)


def _should_emit_diagnosis(value: str) -> bool:
    """Pure zero-I/O trigger gate suppressing admin recaps and explicit negations."""
    cleaned = _NEGATED_DIAG_RE.sub(" ", value)
    if not _DIAG_TRIGGER_RE.search(cleaned):
        return False
    if _ADMIN_REPORT_RE.search(cleaned):
        residual = _RETRO_REPORT_MENTION_RE.sub(" ", cleaned)
        return bool(_DIAG_TRIGGER_RE.search(residual))
    return True


def diagnostic_hint(prompt: str, *, interactive: bool = False) -> str:
    """Conditional method plus optional diagnosis detail; no task inference, I/O or control.

    The leading imperative only suppresses advice. It is deliberately not the
    general human-control parser: quotations/embedded business actions do not
    create a pause, and neither this match nor its absence grants authority.
    """
    if not isinstance(prompt, str) or not prompt.strip():
        return ""
    value = strip_host_envelope(prompt)[:8192].lstrip()
    if not value or is_short_approval_or_continuation(value):
        return ""
    # A member-access dot is not a sentence boundary (e.g. cancel.currentTask()).
    leading = _LEADING_SPLIT_RE.split(value, maxsplit=1)[0].strip()
    if _LEADING_STOP_RE.fullmatch(leading):
        return ""
    method = goal_method_anchor() if interactive else ""
    if not _should_emit_diagnosis(value):
        return method
    paths = _load_sibling("sulde_paths")
    kb_home, launcher_home = paths.kb_home, paths.launcher_home
    entry = Path(__file__).with_name("engineering_entry.py")
    command = shlex.quote(sys.executable) + " -B " + shlex.quote(str(entry))
    try:
        fallback = shlex.quote(str(launcher_home(kb_home()) / "bin/sulde-kb-mcp")) + " --engineering-query"
        connection = (
            "describe 不传 root；缺项/project root not explicitly configured 按已有项目只读授权"
            f"（宿主权限仍有效）用 {fallback}，不重放 record。"
        )
    except (OSError, ValueError, RuntimeError):
        connection = (
            "describe 不传 root；稳定入口不可定位/project root not explicitly configured 按已有项目只读授权"
            "（宿主权限仍有效）用上述CLI/源码，不重放 record。"
        )
    detail = (
        "[Sulde 主动诊断；非结论] 改前查入口→消费→恢复（只读任务只分析）："
        "engineering_query(operation=diagnosis, root=当前项目, parameters={paths/symbols})"
        f" 或 {command} query diagnosis --root . --input-json '<paths/symbols>'。"
        + connection
        + "送达不证明遵循，绿测不证明完整闭环。"
    )
    return "\n".join(part for part in (method, detail) if part)
