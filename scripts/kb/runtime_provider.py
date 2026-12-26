"""Provider selection and command adapters for Sulde host runtimes.

This module is deliberately independent from Claude/Codex/AGY plugin directories.
A scheduled job selects one provider explicitly; an interactive invocation may infer
its own host only from unambiguous host evidence.  A missing selected provider is
always an error and never triggers a cross-provider fallback.
"""

from __future__ import annotations

import importlib
import json
import os
import re
import shutil
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any


def _load_sibling(name: str, script: str | None = None):
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name != name or name in sys.modules:
            raise
        loader = sys.modules.get("sulde.loader") or importlib.import_module("sulde.loader")
        return loader.load_module(Path(__file__).resolve().with_name(script or f"{name}.py"), name=name)


PROVIDERS = ("claude", "codex", "agy")
PROVIDER_ENV = "SULDE_LLM_PROVIDER"
HOST_PROVIDER_ENV = "SULDE_HOST_PROVIDER"
AGENT_PROVIDER_ENV = "SULDE_AGENT_PROVIDER"
EXECUTABLE_ENV = {
    "claude": "SULDE_CLAUDE_EXE",
    "codex": "SULDE_CODEX_EXE",
    "agy": "SULDE_AGY_EXE",
}
CLAUDE_HOST_MARKERS = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_SESSION_ID")
CODEX_HOST_MARKERS = ("CODEX_THREAD_ID", "CODEX_CI")
AGY_HOST_MARKERS = (
    "ANTIGRAVITY_AGENT",
    "ANTIGRAVITY_CONVERSATION_ID",
    "ANTIGRAVITY_TRAJECTORY_ID",
    "ANTIGRAVITY_LS_ADDRESS",
    "AGY",
)

CAPABILITY_TIERS = ("light", "balanced", "deep")
CAPABILITY_RANK = {name: index for index, name in enumerate(CAPABILITY_TIERS)}
LEGACY_CLAUDE_TIERS = {
    "haiku": "light",
    "sonnet": "balanced",
    "opus": "deep",
}
CLAUDE_MODEL_FOR_TIER = {
    "light": "haiku",
    "balanced": "sonnet",
    "deep": "opus",
}
CLAUDE_THINKING_FOR_TIER = {
    "light": "default",
    "balanced": "think hard",
    "deep": "ultrathink",
}
CODEX_REASONING_LEVELS = ("minimal", "low", "medium", "high", "xhigh", "max")
CODEX_REASONING_RANK = {
    name: index for index, name in enumerate(CODEX_REASONING_LEVELS)
}
CODEX_MIN_REASONING_FOR_TIER = {
    "light": "low",
    "balanced": "medium",
    "deep": "high",
}
CODEX_MODEL_FOR_TIER = {
    "light": "gpt-5.6-luna",
    "balanced": "gpt-5.6-terra",
    "deep": "gpt-5.6-sol",
}
CODEX_TIER_FOR_MODEL = {
    model: tier for tier, model in CODEX_MODEL_FOR_TIER.items()
}
CODEX_TIER_FOR_MODEL["gpt-5.6"] = "deep"


class ProviderError(RuntimeError):
    """The configured host provider cannot be selected safely."""


def normalize_capability_tier(value: str) -> str:
    """Normalize the provider-neutral task tier, accepting legacy Claude labels."""
    normalized = value.strip().lower().replace("_", "-")
    normalized = LEGACY_CLAUDE_TIERS.get(normalized, normalized)
    if normalized not in CAPABILITY_RANK:
        expected = ", ".join(CAPABILITY_TIERS)
        raise ProviderError(
            f"unsupported capability tier: {value!r}; expected {expected}"
        )
    return normalized


def legacy_task_profile(
    *,
    model: str | None = None,
    thinking_mode: str | None = None,
) -> tuple[str | None, list[str]]:
    """Translate archived Claude task metadata without making it new truth.

    New task files must use ``capability_tier``. This adapter exists only so an
    archived task can still be executed during the migration window.
    """
    warnings: list[str] = []
    normalized_model = _normalized_optional(model)
    raw_thinking = _normalized_optional(thinking_mode)
    normalized_thinking = raw_thinking.replace("-", " ") if raw_thinking else None
    tier = LEGACY_CLAUDE_TIERS.get(normalized_model or "")
    thinking_tiers = {
        "default": "light",
        "think": "light",
        "think hard": "balanced",
        "ultrathink": "deep",
    }
    thinking_tier = thinking_tiers.get(normalized_thinking or "")
    if normalized_model:
        if tier is None:
            warnings.append(f"unrecognized legacy model metadata: {model}")
        else:
            warnings.append(
                f"legacy model:{normalized_model} migrated in memory to capability_tier:{tier}"
            )
    if normalized_thinking:
        if thinking_tier is None:
            warnings.append(
                f"unrecognized legacy thinking metadata: {thinking_mode}"
            )
        else:
            warnings.append(
                "legacy thinking metadata migrated in memory to "
                f"capability_tier:{thinking_tier}"
            )
            if tier is None or CAPABILITY_RANK[thinking_tier] > CAPABILITY_RANK[tier]:
                tier = thinking_tier
    return tier, warnings


def _normalized_optional(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip().lower()
    return normalized or None


def _claude_model_matches(current_model: str | None, target_model: str) -> bool:
    normalized = _normalized_optional(current_model)
    if normalized is None:
        return False
    return normalized == target_model or target_model in normalized.split("-")


def _codex_model_tier(current_model: str | None) -> str | None:
    normalized = _normalized_optional(current_model)
    if normalized is None:
        return None
    return CODEX_TIER_FOR_MODEL.get(normalized)


_CLAUDE_CONTROL_PATTERNS = (
    (r"(?im)^\s*/model\s+(?:claude(?:-[\w.]+)*|opus|sonnet|haiku)\b", "Claude model command"),
    (r"(?im)^\s*/mode(?:\s|$)", "Claude mode command"),
    (r"(?im)^\s*/assign(?:\s|$)", "Claude assign command"),
    (r"(?im)^\s*/clear(?:\s|$)", "Claude clear command"),
    (r"(?im)^\s*/ralph-loop(?:\s|$)", "Claude ralph-loop command"),
    (r"(?i)\b(?:ultrathink|think hard)\b", "Claude thinking hint"),
)
_CODEX_CONTROL_PATTERNS = (
    (r"(?im)^\s*/reasoning(?:\s|$)", "Codex reasoning command"),
    (r"(?im)^\s*/new(?:\s|$)", "Codex new-session command"),
    (r"(?i)\bgpt-5\.[\w.-]+\b", "Codex model identifier"),
)


def validate_dispatch_instructions(
    provider: str,
    instructions: list[str],
) -> None:
    """Reject provider-specific control leakage in a rendered short dispatch."""
    normalized_provider = provider.strip().lower()
    if normalized_provider not in PROVIDERS:
        raise ProviderError(f"unsupported Sulde provider: {provider}")
    rendered = "\n".join(instructions)
    if normalized_provider == "codex":
        forbidden = _CLAUDE_CONTROL_PATTERNS
    elif normalized_provider == "claude":
        forbidden = _CODEX_CONTROL_PATTERNS
    elif normalized_provider == "agy":
        forbidden = _CLAUDE_CONTROL_PATTERNS + _CODEX_CONTROL_PATTERNS
    else:
        raise ProviderError(f"unsupported Sulde provider: {provider}")
    violations = [label for pattern, label in forbidden if re.search(pattern, rendered)]
    if violations:
        raise ProviderError(
            f"{normalized_provider} dispatch contains foreign-provider controls: "
            + ", ".join(violations)
        )


def _claude_dispatch_plan(
    tier: str,
    model: str | None,
    effort: str | None,
    requested_effort: str | None,
    current_capability_tier: str | None,
) -> dict[str, Any]:
    if requested_effort is not None:
        raise ProviderError("required_effort is only valid for a Codex dispatch")
    target_model = CLAUDE_MODEL_FOR_TIER[tier]
    actions: list[dict[str, str]] = []
    if not _claude_model_matches(model, target_model):
        actions.append(
            {
                "kind": "model",
                "command": f"/model {target_model}",
                "selection": target_model,
            }
        )
    return {
        "provider": "claude",
        "capability_tier": tier,
        "model_advice": True,
        "current": {
            "model": model,
            "capability_tier": (
                normalize_capability_tier(current_capability_tier)
                if current_capability_tier
                else None
            ),
            "reasoning_effort": effort,
        },
        "target": {
            "model": target_model,
            "model_policy": "provider-native-tier",
            "thinking_hint": CLAUDE_THINKING_FOR_TIER[tier],
            "minimum_reasoning_effort": None,
        },
        "actions": actions,
        "notices": [],
        "ready": not actions,
    }


def _codex_dispatch_plan(
    tier: str,
    model: str | None,
    effort: str | None,
    current_effort: str | None,
    requested_effort: str | None,
    required_effort: str | None,
    current_capability_tier: str | None,
    model_advice: bool,
) -> dict[str, Any]:
    if model in LEGACY_CLAUDE_TIERS:
        raise ProviderError(
            "Codex current_model cannot be a Claude model label; read the "
            "current Codex session model before rendering the dispatch"
        )
    current_tier = (
        normalize_capability_tier(current_capability_tier)
        if current_capability_tier
        else _codex_model_tier(model)
    )
    if not model_advice:
        if requested_effort is not None:
            raise ProviderError("required_effort requires explicit --model-advice")
        if effort is not None and effort not in CODEX_REASONING_RANK:
            raise ProviderError(f"unsupported Codex reasoning effort: {current_effort!r}")
        return {
            "provider": "codex",
            "capability_tier": tier,
            "model_advice": False,
            "current": {"model": model, "capability_tier": current_tier,
                        "reasoning_effort": effort},
            "target": {"model": model, "model_policy": "preserve-current-dispatch-only",
                       "thinking_hint": None, "minimum_reasoning_effort": None},
            "actions": [],
            "notices": [],
            "ready": True,
        }
    actions: list[dict[str, str]] = []
    notices: list[str] = []
    target_model = CODEX_MODEL_FOR_TIER[tier]
    if current_tier is None or CAPABILITY_RANK[current_tier] < CAPABILITY_RANK[tier]:
        actions.append(
            {
                "kind": "model",
                "command": "/model",
                "selection": (
                    f"{target_model}（若当前可用列表无此型号，选择 {tier} 档"
                    "或更高的 Codex 模型）"
                ),
            }
        )
    elif CAPABILITY_RANK[current_tier] > CAPABILITY_RANK[tier]:
        notices.append(
            "当前模型高于任务最低能力档；可直接保留，若需要降本再用 /model 下调。"
        )

    minimum_effort = requested_effort or CODEX_MIN_REASONING_FOR_TIER[tier]
    if minimum_effort not in CODEX_REASONING_RANK:
        expected = ", ".join(CODEX_REASONING_LEVELS)
        raise ProviderError(
            f"unsupported required Codex reasoning effort: {required_effort!r}; "
            f"expected {expected}"
        )
    if effort is not None and effort not in CODEX_REASONING_RANK:
        expected = ", ".join(CODEX_REASONING_LEVELS)
        raise ProviderError(
            f"unsupported Codex reasoning effort: {current_effort!r}; "
            f"expected {expected}"
        )
    if effort is None or CODEX_REASONING_RANK[effort] < CODEX_REASONING_RANK[minimum_effort]:
        actions.append(
            {
                "kind": "reasoning",
                "command": "/reasoning",
                "selection": f"{minimum_effort} 或更高",
            }
        )
    return {
        "provider": "codex",
        "capability_tier": tier,
        "model_advice": True,
        "current": {"model": model, "capability_tier": current_tier, "reasoning_effort": effort},
        "target": {
            "model": target_model if any(a["kind"] == "model" for a in actions) else model,
            "model_policy": "preserve-current-if-capable",
            "thinking_hint": None,
            "minimum_reasoning_effort": minimum_effort,
        },
        "actions": actions,
        "notices": notices,
        "ready": not actions,
    }


def _agy_dispatch_plan(
    tier: str,
    model: str | None,
    effort: str | None,
    requested_effort: str | None,
    current_capability_tier: str | None,
) -> dict[str, Any]:
    if requested_effort is not None:
        raise ProviderError("required_effort is only valid for a Codex dispatch")
    current_tier = (
        normalize_capability_tier(current_capability_tier)
        if current_capability_tier
        else None
    )
    return {
        "provider": "agy",
        "capability_tier": tier,
        "model_advice": False,
        "current": {"model": model, "capability_tier": current_tier, "reasoning_effort": effort},
        "target": {
            "model": model,
            "model_policy": "preserve-current-dispatch-only",
            "thinking_hint": None,
            "minimum_reasoning_effort": None,
        },
        "actions": [],
        "notices": [],
        "ready": True,
    }


def model_dispatch_plan(
    provider: str,
    capability_tier: str,
    *,
    current_model: str | None = None,
    current_capability_tier: str | None = None,
    current_effort: str | None = None,
    required_effort: str | None = None,
    model_advice: bool = False,
) -> dict[str, Any]:
    """Return provider-native model/reasoning actions for one interactive task."""
    normalized_provider = provider.strip().lower()
    if normalized_provider not in PROVIDERS:
        raise ProviderError(f"unsupported Sulde provider: {provider}")
    tier = normalize_capability_tier(capability_tier)
    model = _normalized_optional(current_model)
    effort = _normalized_optional(current_effort)
    requested_effort = _normalized_optional(required_effort)
    if normalized_provider == "claude":
        return _claude_dispatch_plan(tier, model, effort, requested_effort, current_capability_tier)
    if normalized_provider == "codex":
        return _codex_dispatch_plan(
            tier, model, effort, current_effort, requested_effort, required_effort,
            current_capability_tier, model_advice,
        )
    if normalized_provider == "agy":
        return _agy_dispatch_plan(tier, model, effort, requested_effort, current_capability_tier)
    raise ProviderError(f"unsupported Sulde provider: {provider}")


def render_dispatch_instructions(
    plan: Mapping[str, Any],
    *,
    task_path: str,
    fresh_session: bool = False,
) -> list[str]:
    """Render copyable, provider-native interactive dispatch instructions."""
    provider = str(plan.get("provider") or "")
    if provider not in PROVIDERS:
        raise ProviderError(f"unsupported Sulde provider: {provider}")
    lines: list[str] = []
    if fresh_session:
        if provider == "claude":
            lines.append("/clear")
        elif provider == "codex":
            lines.append("/new")
        elif provider == "agy":
            lines.append("请在新会话中执行以下任务。")
    actions = plan.get("actions") or []
    for action in actions:
        if not isinstance(action, Mapping):
            raise ProviderError("invalid dispatch action")
        command = str(action.get("command") or "")
        selection = str(action.get("selection") or "")
        if not command:
            raise ProviderError("dispatch action is missing command")
        lines.append(command)
        if selection and command in {"/model", "/reasoning"}:
            lines.append(f"选择:{selection}")
    if not actions and plan.get("model_advice") is True:
        lines.append("当前模型与推理档位已满足任务要求，无需切换。")
    if provider == "claude":
        lines.append(f"/assign 任务文件:{task_path}")
    elif provider in {"codex", "agy"}:
        lines.append(f"执行任务文件:{task_path}")
    validate_dispatch_instructions(provider, lines)
    return lines


def _is_truthy(value: str | None) -> bool:
    return bool(value and value.strip() and value.strip().lower() not in {"0", "false", "no"})


def _host_evidence(environment: Mapping[str, str]) -> set[str]:
    evidence: set[str] = set()
    if any(_is_truthy(environment.get(name)) for name in CLAUDE_HOST_MARKERS):
        evidence.add("claude")
    if any(_is_truthy(environment.get(name)) for name in CODEX_HOST_MARKERS):
        evidence.add("codex")
    if any(_is_truthy(environment.get(name)) for name in AGY_HOST_MARKERS):
        evidence.add("agy")
    return evidence


def resolve_executable(
    provider: str,
    *,
    environment: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] = shutil.which,
) -> str | None:
    """Resolve one provider executable without looking at the other provider."""
    if provider not in PROVIDERS:
        raise ProviderError(f"unsupported Sulde provider: {provider}")
    current = os.environ if environment is None else environment
    override = current.get(EXECUTABLE_ENV[provider], "").strip()
    if override:
        expanded = Path(override).expanduser()
        if expanded.is_file():
            return str(expanded)
        discovered = which(override)
        return discovered
    return which(provider)


def select_provider(
    requested: str | None = None,
    *,
    environment: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] = shutil.which,
) -> tuple[str, str]:
    """Return ``(provider, executable)`` under the no-silent-fallback contract."""
    current = os.environ if environment is None else environment
    configured = (
        requested
        or current.get(PROVIDER_ENV)
        or current.get(HOST_PROVIDER_ENV)
        or "auto"
    ).strip().lower()
    if configured not in (*PROVIDERS, "auto"):
        raise ProviderError(
            f"invalid provider {configured!r}; expected claude, codex, agy, or auto"
        )

    if configured in PROVIDERS:
        executable = resolve_executable(
            configured, environment=current, which=which
        )
        if executable is None:
            variable = EXECUTABLE_ENV[configured]
            raise ProviderError(
                f"selected provider {configured} is unavailable; install/authenticate it "
                f"or set {variable}. Sulde will not fall back to another provider"
            )
        return configured, executable

    evidence = _host_evidence(current)
    if len(evidence) == 1:
        provider = next(iter(evidence))
        executable = resolve_executable(provider, environment=current, which=which)
        if executable is None:
            raise ProviderError(
                f"detected {provider} host but its executable is unavailable; "
                "cross-provider fallback is disabled"
            )
        return provider, executable
    if len(evidence) > 1:
        raise ProviderError(
            f"conflicting host evidence: {', '.join(sorted(evidence))}; "
            f"set {PROVIDER_ENV}=claude, codex, or agy"
        )

    installed = {
        provider: executable
        for provider in PROVIDERS
        if (executable := resolve_executable(provider, environment=current, which=which))
        is not None
    }
    if len(installed) == 1:
        return next(iter(installed.items()))
    if not installed:
        raise ProviderError(
            "neither Claude Code, Codex CLI, nor Antigravity (agy) is available; install one runtime first"
        )
    if set(installed) == {"claude", "codex"}:
        raise ProviderError(
            "both Claude Code and Codex CLI are available but no host owns this invocation; "
            f"set {PROVIDER_ENV}=claude or codex"
        )
    raise ProviderError(
        f"multiple host CLIs are available ({', '.join(sorted(installed))}) "
        f"but no host owns this invocation; set {PROVIDER_ENV}=claude, codex, or agy"
    )


def resolve_managed_run_provider(
    requested: str | None = None,
    *,
    environment: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] = shutil.which,
    test_mode: bool = False,
    adapter: dict | None = None,
) -> tuple[str, str]:
    """Resolve the explicitly selected native host, without a Sulde broker."""
    current = os.environ if environment is None else environment
    if adapter is not None:
        _ra = _load_sibling("runtime_adapters", "runtime_adapters.py")
        PROVIDER, validate_identity = _ra.PROVIDER, _ra.validate_identity
        validate_identity(adapter["identity"])
        if requested not in (None, PROVIDER):
            raise ProviderError("explicit adapter conflicts with requested provider")
        return PROVIDER, adapter["executable"]
    explicit = requested or current.get(AGENT_PROVIDER_ENV) or ""
    return select_provider(explicit or None, environment=current, which=which)


AGY_MANAGED_L3_DENY_RULES = (
    "command(git commit*)",
    "command(git push*)",
    "command(git reset --hard*)",
    "command(git clean -f*)",
    "command(git clean -fd*)",
    "command(git checkout --*)",
    "command(rm -rf*)",
    "command(curl*)",
    "command(wget*)",
    "command(ssh*)",
    "command(scp*)",
    "command(rsync*)",
    "read_url(*)",
)


def _validate_agy_report_path(worktree: Path, report: Path) -> None:
    """Enforce symlink-safe worktree containment for AGY L3 report paths."""
    wt_path = Path(worktree).expanduser()
    rp_path = Path(report).expanduser()
    if rp_path.is_symlink():
        raise ProviderError("AGY managed L3 report path must not be a symlink")
    lexical_wt = Path(os.path.abspath(str(wt_path)))
    lexical_rp = Path(os.path.abspath(str(rp_path)))
    try:
        rel = lexical_rp.relative_to(lexical_wt)
    except ValueError as error:
        raise ProviderError(
            "AGY managed L3 report path must stay inside the isolated worktree"
        ) from error
    current = wt_path
    for part in rel.parts:
        current = current / part
        if current.is_symlink():
            raise ProviderError(
                "AGY managed L3 report path must not traverse a symlink"
            )
    try:
        rp_path.resolve(strict=False).relative_to(wt_path.resolve(strict=False))
    except ValueError as error:
        raise ProviderError(
            "AGY managed L3 report path must stay inside the isolated worktree"
        ) from error


def cognitive_transport(provider: str) -> str:
    """Return stdin/stdout transport mode for cognitive prompts ('text' or 'stream-json')."""
    if provider == "agy":
        return "stream-json"
    if provider in {"claude", "codex"}:
        return "text"
    raise ProviderError(f"unsupported Sulde provider: {provider}")


def task_transport(provider: str) -> str:
    """Return stdin/stdout transport mode for managed L3 tasks ('text' or 'stream-json')."""
    if provider == "agy":
        return "stream-json"
    if provider in {"claude", "codex"}:
        return "text"
    raise ProviderError(f"unsupported Sulde provider: {provider}")


def cognitive_command(provider: str, executable: str) -> list[str]:
    """Build the read-only/headless command used by Sulde cognitive organs."""
    if provider == "claude":
        return [
            executable,
            "-p",
            "--output-format",
            "text",
            "--no-session-persistence",
            "--safe-mode",
            "--permission-mode",
            "plan",
            "--tools",
            "",
        ]
    if provider == "codex":
        return [
            executable,
            "exec",
            "--ephemeral",
            "--ignore-user-config",
            "--ignore-rules",
            "--sandbox",
            "read-only",
            "--skip-git-repo-check",
            "-",
        ]
    if provider == "agy":
        return [
            executable,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--mode",
            "plan",
            "--sandbox",
            "--disable-slash-commands",
            "--print=",
        ]
    raise ProviderError(f"unsupported Sulde provider: {provider}")


def task_command(
    provider: str,
    executable: str,
    *,
    worktree: Path,
    report: Path,
    effort: str,
    adapter: dict | None = None,
) -> list[str]:
    """Build one isolated, workspace-writing task command for L3 execution."""
    if effort not in {"low", "medium", "high"}:
        raise ProviderError(f"unsupported effort: {effort}")
    if adapter is not None:
        _ra = _load_sibling("runtime_adapters", "runtime_adapters.py")
        PROVIDER, validate_identity = _ra.PROVIDER, _ra.validate_identity
        validate_identity(adapter["identity"])
        if (provider != PROVIDER or executable != adapter["executable"]
                or report.relative_to(worktree).as_posix() != adapter["report_relative_path"]):
            raise ProviderError("adapter command/report identity mismatch")
        return list(adapter["command"])
    if provider == "codex":
        return [
            executable,
            "exec",
            "-C",
            str(worktree),
            "--sandbox",
            "workspace-write",
            "--ephemeral",
            "--skip-git-repo-check",
            "--json",
            "--output-last-message",
            str(report),
            "-c",
            'approval_policy="on-request"',
            "-c",
            f'model_reasoning_effort="{effort}"',
            "-",
        ]
    if provider == "claude":
        native_sandbox = os.name != "nt"
        settings = {
            "sandbox": {
                "enabled": native_sandbox,
                "failIfUnavailable": native_sandbox,
                "autoAllowBashIfSandboxed": True,
                "allowUnsandboxedCommands": False,
            },
        }
        return [
            executable,
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--include-hook-events",
            "--no-session-persistence",
            "--safe-mode",
            "--disable-slash-commands",
            "--strict-mcp-config",
            "--permission-mode",
            "acceptEdits" if native_sandbox else "auto",
            "--settings",
            json.dumps(settings, ensure_ascii=True, separators=(",", ":")),
            "--effort",
            effort,
        ]
    if provider == "agy":
        _validate_agy_report_path(worktree, report)
        agy_settings = {
            "enableTerminalSandbox": True,
            "permissions": {
                "deny": list(AGY_MANAGED_L3_DENY_RULES),
            },
        }
        return [
            executable,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--mode",
            "accept-edits",
            "--sandbox",
            "--disable-slash-commands",
            "--effort",
            effort,
            "--settings",
            json.dumps(agy_settings, ensure_ascii=True, separators=(",", ":")),
            "--print=",
        ]
    raise ProviderError(f"unsupported Sulde provider: {provider}")
