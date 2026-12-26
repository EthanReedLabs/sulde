#!/usr/bin/env python3
"""Sulde advisory-v1 CLI for Hook/Skill delivery, workspace closeout, doctor, and legacy inspection."""

from __future__ import annotations

import argparse
import importlib
import json
import os
from pathlib import Path
import sys
from typing import Any, Sequence

sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"


def _load_sibling(name: str, script: str | None = None):
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name != name or name in sys.modules:
            raise
        loader = sys.modules.get("sulde.loader") or importlib.import_module("sulde.loader")
        return loader.load_module(Path(__file__).resolve().with_name(script or f"{name}.py"), name=name)


_ADVISORY_ACTIONS = frozenset(
    {
        "skill-start",
        "skill-end",
        "codex-hook",
        "codex-hook-probe",
        "release-completed-workspace",
        "finalize-workspace-cleanup",
    }
)
_CODEX_HOOK_EVENTS = (
    "session-start",
    "user-prompt-submit",
    "pre-tool-use",
    "permission-request",
    "post-tool-use",
    "stop",
)
RETIRED_ACTIONS = frozenset(
    {
        "create",
        "revise",
        "create-from-brief",
        "show",
        "activate",
        "pause",
        "resume",
        "propose",
        "propose-revision",
        "prepare-proposal",
        "prepare-continuation",
        "proposal-show",
        "review-proposal",
        "decide-proposal",
        "approve-proposal",
        "apply-proposal",
        "agent-decide-proposal",
        "native-decision",
        "native-decision-preview",
        "approve-event",
        "pre-execution-proof-prepare",
        "pre-execution-proof-finalize",
        "prepare-task-continuation",
        "prepare-workspace-handoff",
        "repository-relocation-preflight",
        "inspect-repository-relocation",
        "recover-repository-relocation",
        "prepare-repository-relocation",
        "prepare-historical-retirement",
        "rebuild-host-observations",
        "rebind-workspace",
        "retire-workspace",
        "report",
        "inventory",
        "reconcile-verifications",
        "interventions",
        "prepare-effect-recovery",
        "corrections",
        "correction-propose",
        "correction-resolve",
        "intervention-show",
        "intervention-ack",
        "intervention-resolve",
        "ack-intervention",
        "resolve-intervention",
    }
)


def _home(args: argparse.Namespace) -> Path:
    return (getattr(args, "home", None) or _load_sibling("sulde_paths").kb_home()).expanduser()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="intent-guardian",
        description=__doc__,
    )
    actions = parser.add_subparsers(dest="action", required=True)

    codex_hook = actions.add_parser(
        "codex-hook",
        help="dispatch one Codex Hook through the current verified runtime",
    )
    codex_hook.add_argument("event", choices=_CODEX_HOOK_EVENTS)
    codex_hook.add_argument("--home", type=Path)

    codex_hook_probe = actions.add_parser(
        "codex-hook-probe",
        help="verify one Codex Hook adapter without consuming Hook stdin",
    )
    codex_hook_probe.add_argument("event", choices=_CODEX_HOOK_EVENTS)
    codex_hook_probe.add_argument("--home", type=Path)

    for action, help_text in (
        ("skill-start", "register the start of a Skill at a host boundary"),
        ("skill-end", "register the completion of a Skill at a host boundary"),
    ):
        skill = actions.add_parser(action, help=help_text)
        skill.add_argument("name")
        skill.add_argument("--skill-path", type=Path, required=True)
        skill.add_argument(
            "--provider", choices=("claude", "codex", "agy", "unknown"), required=True
        )
        skill.add_argument("--session-id", required=True)
        skill.add_argument("--contract", type=Path)
        skill.add_argument("--workspace", type=Path, default=Path.cwd())
        skill.add_argument("--home", type=Path)

    release = actions.add_parser(
        "release-completed-workspace",
        help="observe task files and publish a resumable non-authorizing closeout record",
    )
    release.add_argument("target_workspace", type=Path)
    release.add_argument("--workspace", type=Path)
    release.add_argument("--contract", type=Path)
    release.add_argument("--provider", choices=("claude", "codex", "agy"))
    release.add_argument("--session-id")
    release.add_argument("--home", type=Path)

    cleanup = actions.add_parser(
        "finalize-workspace-cleanup",
        help="re-read Agent-owned Git cleanup from a closeout resource record",
    )
    cleanup_record = cleanup.add_mutually_exclusive_group()
    cleanup_record.add_argument("--record", type=Path)
    cleanup_record.add_argument("--contract", type=Path)
    cleanup.add_argument("--provider", choices=("claude", "codex", "agy"))
    cleanup.add_argument("--session-id")
    cleanup.add_argument("--home", type=Path)

    doctor = actions.add_parser(
        "doctor",
        help="report advisory-v1 host Hook delivery and installation readiness",
    )
    doctor.add_argument("--workspace", type=Path, default=Path.cwd())
    doctor.add_argument("--home", type=Path)
    doctor.add_argument("--provider", choices=("claude", "codex", "agy"))
    doctor.add_argument("--session-id")

    handoff = actions.add_parser(
        "handoff",
        help="project a read-only, session-stripped cross-CLI handoff with worktree/lock preflight",
    )
    handoff.add_argument("--source-host", choices=("claude", "codex", "agy"), required=True)
    handoff.add_argument("--target-host", choices=("claude", "codex", "agy"), required=True)
    handoff.add_argument("--workspace", type=Path, default=Path.cwd())
    handoff.add_argument("--home", type=Path)
    handoff.add_argument("--format", choices=("json", "markdown"), default="json")

    legacy = actions.add_parser(
        "legacy-inspect",
        help="read-only, lock-free inspection and redacted export of historical ledgers",
    )
    legacy.add_argument("--home", type=Path)
    legacy.add_argument("--json", action="store_true")
    legacy.add_argument("--export", type=Path)
    legacy.add_argument("--overwrite", action="store_true")
    return parser


def _run_doctor(args: argparse.Namespace, home: Path) -> int:
    hook_failure_projection = _load_sibling("host_capabilities").hook_failure_projection
    operational_project = _load_sibling("operational_readiness").project
    claude_statusline = _load_sibling("claude_statusline").observe_claude_statusline(
        home,
        run_probe=False,
    )

    operational = operational_project(
        home,
        provider=args.provider,
        session_id=args.session_id,
        workspace=args.workspace,
    )
    provider = operational.get("provider")
    hook_failures = hook_failure_projection(
        home,
        provider=provider if provider in {"claude", "codex", "agy"} else None,
    )
    status = str(operational.get("status") or "degraded")
    next_action = (
        "Advisory delivery is active and verified; native host retains execution authority."
        if status == "ready"
        else (
            "Advisory delivery is not yet verified for this scope; inspect "
            "operational_readiness.reasons and host_readiness."
        )
    )
    if claude_statusline.get("needs_attention") is True:
        repair = claude_statusline.get("repair_command") or "configure-statusline.py --install"
        next_action += (
            f" Claude Code statusLine needs attention ({claude_statusline.get('status')}): "
            f"run {repair}."
        )
    report: dict[str, Any] = {
        "schema": "sulde-advisory-doctor-v1",
        "supervision_mode": "advisory-v1",
        "status": status,
        "provider": provider,
        "readiness_scope": operational.get("readiness_scope"),
        "host_readiness": operational.get("host_readiness", {}),
        "operational_readiness": operational,
        "hook_failures": hook_failures,
        "claude_statusline": claude_statusline,
        "next_action": next_action,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


def _run_advisory(args: argparse.Namespace) -> int:
    try:
        home = _home(args)
        if args.action in {"release-completed-workspace", "finalize-workspace-cleanup"}:
            return _load_sibling("workspace_closeout").cli(args, home)
        if args.action in {"skill-start", "skill-end"}:
            return _load_sibling("guardian_advisory").register_skill(args, home)
        bridge = _load_sibling("codex_hook_bridge", "codex_hook_bridge.py")

        if args.action == "codex-hook-probe":
            return bridge._probe_codex_hook(args.event, home)
        return bridge._dispatch_codex_hook(args.event, home)
    except Exception as error:
        if args.action == "codex-hook-probe":
            print(f"INTENT GUARDIAN: FAIL: {error}", file=sys.stderr)
            return 2
        print(
            f"sulde: advisory_unavailable ({type(error).__name__}); native_authority_unchanged",
            file=sys.stderr,
        )
        return 0


def main(argv: Sequence[str] | None = None) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)
    if raw_args and raw_args[0] in RETIRED_ACTIONS:
        retired = raw_args[0]
        print(
            f"INTENT GUARDIAN: subcommand '{retired}' was retired under advisory-v1. "
            "Use 'intent-guardian legacy-inspect [--json] [--export <path>]' "
            "for read-only access to historical ledgers.",
            file=sys.stderr,
        )
        return 2

    args = _build_parser().parse_args(raw_args)
    if args.action in _ADVISORY_ACTIONS:
        return _run_advisory(args)
    if args.action == "legacy-inspect":
        return _load_sibling("legacy_ledger_inspect").cli(args, _home(args))
    if args.action == "doctor":
        return _run_doctor(args, _home(args))
    if args.action == "handoff":
        mod = _load_sibling("cross_cli_handoff", "cross_cli_handoff.py")
        proj = mod.project_handoff(
            args.workspace, source_host=args.source_host, target_host=args.target_host, home=_home(args)
        )
        print(
            mod.render_handoff_markdown(proj)
            if args.format == "markdown"
            else json.dumps(proj, ensure_ascii=False, indent=2, sort_keys=True)
        )
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
