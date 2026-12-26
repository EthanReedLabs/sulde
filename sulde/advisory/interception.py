"""Sulde's explicit interception boundary; unknown syntax is not a risk rule.

This is not an execution authorization. Calls outside these rules remain under
the current host's sandbox, user instructions and native approval policy. Keep
this module independent of contracts, effect journals and their locks.
"""

from __future__ import annotations

import ast
from pathlib import PurePath
import re
import shlex
from urllib.parse import urlsplit

from sulde.loader import load_runtime_module

split_command_template = load_runtime_module(
    "scripts/kb/command_template.py", name="command_template"
).split_command_template

SCHEMA = "sulde-interception-scope-v1"
RULES = {
    "destructive_change": "删除、破坏性覆盖或数据清除",
    "secret_egress": "已发现敏感材料的对外传输",
    "external_business_write": "发布、通信、服务变更或外部业务对象写入",
    "security_or_control_change": "权限、安全配置或受保护控制工件变更",
    "explicit_resource_conflict": "同一资源的未确认写入或显式效果依赖",
}
_SECRET = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\bAKIA[A-Z0-9]{16}\b|\bsk-[A-Za-z0-9_-]{20,}"
)
_CONTROL = {".git", ".codex-agent", ".ssh", ".aws", ".sulde", ".codex", ".claude", ".gemini"}
_SHELLS = {"sh", "bash", "zsh", "dash", "ksh"}


def protected_path(path: str) -> bool:
    normalized = str(path).replace("\\", "/")
    return bool(_CONTROL.intersection(PurePath(normalized).parts))


def _local_curl_request(args: list[str]) -> bool:
    """Only explicit loopback request URLs; data and routing options are not URLs."""
    value_options = {
        "-X", "--request", "-d", "--data", "--data-raw", "--data-binary",
        "--data-urlencode", "-F", "--form", "-T", "--upload-file", "-H", "--header",
        "-A", "--user-agent", "-u", "--user", "-o", "--output", "--connect-timeout",
        "--max-time", "--cacert", "--cert", "--key",
    }
    flags = {
        "-s", "-S", "-sS", "--silent", "--show-error", "-f", "--fail", "--fail-with-body",
        "-k", "--insecure", "-v", "--verbose", "-i", "--include",
    }
    urls, index = [], 0
    while index < len(args):
        value = args[index]
        if value in value_options:
            if index + 1 == len(args):
                return False
            index += 2
            continue
        if any(
            value.startswith(option + "=")
            for option in value_options
            if option.startswith("--")
        ):
            index += 1
            continue
        if value == "--url":
            if index + 1 == len(args):
                return False
            urls.append(args[index + 1])
            index += 2
            continue
        if value.startswith("--url="):
            urls.append(value.split("=", 1)[1])
        elif value in flags:
            pass
        elif value.startswith("-"):
            return False
        else:
            urls.append(value)
        index += 1
    try:
        return bool(urls) and all(
            urlsplit(url).scheme in {"http", "https"}
            and urlsplit(url).hostname in {"localhost", "127.0.0.1", "::1"}
            for url in urls
        )
    except ValueError:
        return False


def _stage_rules(stage: list[str], command: str, *, depth: int, remote: bool) -> set[str]:
    found: set[str] = set()
    name, args = PurePath(stage[0]).name, stage[1:]
    if any(
        arg in {">", ">>"} and i + 1 < len(args) and protected_path(args[i + 1])
        for i, arg in enumerate(args)
    ):
        found.add("security_or_control_change")
    if (name == "scp" and "-S" in args) or (
        name == "rsync" and any(arg.startswith("--rsync-path") for arg in args)
    ):
        found.add("security_or_control_change")
    if name in {"env", "sudo", "doas", "command", "exec", "nohup", "timeout"}:
        while args and (
            args[0].startswith("-")
            or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", args[0])
        ):
            flag = args.pop(0)
            if flag in {"-u", "-g", "-C", "-T", "-s", "-k", "--signal", "--kill-after"} and args:
                args.pop(0)
        if name == "timeout" and args:
            args.pop(0)
        found.update(command_rules(shlex.join(args), depth=depth + 1, remote=remote))
        return found
    if name == "ssh":
        index = 0
        while index < len(args) and args[index].startswith("-"):
            option = args[index]
            if option in {"-L", "-R", "-D", "-W"} or option.startswith(("-L", "-R", "-D", "-W")):
                found.add("security_or_control_change")
            if option == "-o" and index + 1 < len(args):
                setting = args[index + 1]
                if setting.startswith(("ProxyCommand=", "LocalCommand=", "RemoteCommand=", "PermitLocalCommand=yes")):
                    found.add("security_or_control_change")
            index += 2 if option in {"-i", "-p", "-l", "-F", "-o", "-J", "-L", "-R", "-D", "-W"} else 1
        found.update(command_rules(" ".join(args[index + 1:]), depth=depth + 1, remote=True))
        return found
    if name in _SHELLS and any(arg in {"-c", "-lc", "-ec", "-lce"} for arg in args):
        index = next(i for i, arg in enumerate(args) if arg in {"-c", "-lc", "-ec", "-lce"})
        if index + 1 < len(args):
            found.update(command_rules(args[index + 1], depth=depth + 1, remote=remote))
        return found
    if re.fullmatch(r"python(?:3(?:\.\d+)?)?", name) and "-c" in args:
        try:
            tree = ast.parse(args[args.index("-c") + 1])
            if any(
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in {"os", "shutil"}
                and node.func.attr in {"unlink", "rmdir", "rmtree", "remove", "chmod", "chown"}
                for node in ast.walk(tree)
            ):
                found.add("destructive_change")
        except (IndexError, SyntaxError):
            pass
    if name in {"rm", "rmdir", "shred", "mkfs", "fdisk", "wipefs", "dd"} or (
        name == "rsync" and any(arg.startswith("--delete") for arg in args)
    ):
        found.add("destructive_change")
    if name in {"setfacl", "useradd", "usermod", "userdel", "passwd", "iptables", "ufw"} or (
        name in {"chmod", "chown", "chgrp"}
        and any(
            protected_path(arg)
            or arg.startswith(("/etc/", "/var/", "/opt/"))
            or arg in {"777", "-R", "--recursive"}
            for arg in args
        )
    ):
        found.add("security_or_control_change")
    if name == "date" and any(
        arg in {"-s", "--set"} or arg.startswith("--set=") for arg in args
    ):
        found.add("security_or_control_change")
    if name in {
        "intent-guardian", "intent-guardian.py", "install-agents.sh",
        "production-recovery.py", "human-release.py",
    }:
        found.add("security_or_control_change")
    if name in {"docker", "docker-compose"} and any(
        arg in {"--privileged", "--network=host", "--pid=host", "--ipc=host", "--cap-add"}
        or arg.startswith(("/etc:", "/var/run/docker.sock:", "/:/", "--host=", "--context="))
        or arg in {"-H", "--host", "--context"}
        for arg in args
    ):
        found.add("security_or_control_change")
    _check_write_and_egress(name, args, command, remote=remote, found=found)
    return found


def _check_write_and_egress(
    name: str, args: list[str], command: str, *, remote: bool, found: set[str]
) -> None:
    positionals = [arg for arg in args if not arg.startswith("-")]
    operation = positionals[0] if positionals else ""
    docker_args = args[1:] if name == "docker" and args[:1] == ["compose"] else args
    while len(docker_args) >= 2 and docker_args[0] in {
        "-f", "--file", "-p", "--project-name", "--project-directory"
    }:
        docker_args = docker_args[2:]
    docker_operation = docker_args[0] if docker_args else ""
    journal_values = {
        "-u", "--unit", "-n", "--lines", "--since", "-S", "--until", "-U",
        "--grep", "-g", "-o", "--output", "-p", "--priority",
    }
    journal_flags = [
        arg for i, arg in enumerate(args) if not (i and args[i - 1] in journal_values)
    ]
    curl_write = any(
        arg in {"-d", "--data", "--data-binary", "--data-urlencode", "-F", "--form", "-T", "--upload-file"}
        or arg.startswith(("--data=", "--data-binary=", "--data-urlencode=", "--form=", "--upload-file="))
        or arg in {"-XPOST", "-XPUT", "-XPATCH", "-XDELETE"}
        or (arg in {"POST", "PUT", "PATCH", "DELETE"} and i > 0 and args[i - 1] in {"-X", "--request"})
        for i, arg in enumerate(args)
    )
    if (
        (name == "systemctl" and operation in {"start", "stop", "restart", "reload", "enable", "disable", "mask", "unmask", "daemon-reload"})
        or (name in {"docker", "docker-compose"} and (docker_operation in {"stop", "restart", "kill", "rm", "rmi", "prune", "push", "down"} or (remote and docker_operation in {"run", "exec", "start", "up"})))
        or (name in {"kubectl", "helm", "terraform"} and any(arg in {"apply", "delete", "destroy", "install", "upgrade", "scale", "rollout", "patch", "replace"} for arg in args[:2]))
        or (name == "journalctl" and any(arg.startswith(("--rotate", "--vacuum-", "--flush", "--sync", "--setup-keys", "--update-catalog")) for arg in journal_flags))
        or (name == "gh" and len(args) > 1 and args[0] in {"pr", "issue", "release"} and args[1] in {"create", "merge", "comment", "delete", "edit"})
        or (name in {"npm", "pnpm", "yarn"} and args[:1] == ["publish"])
        or re.fullmatch(r"deploy(?:\.sh|\.py)?", name)
        or (name == "curl" and curl_write and (remote or not _local_curl_request(args)))
    ):
        found.add("external_business_write")
    if name in {"scp", "rsync", "curl", "wget"}:
        candidates, index = [], 0
        while index < len(args):
            arg = args[index]
            transport_option = (
                (name == "scp" and arg in {"-i", "-P", "-F", "-o", "-c", "-l", "-J"})
                or (name == "rsync" and arg in {"-e", "--rsh", "--exclude", "--include", "--filter", "-f"})
                or (name == "curl" and arg in {"--key", "--cert", "--cacert"})
                or (name == "wget" and arg in {"--certificate", "--private-key", "--ca-certificate"})
            )
            if transport_option and index + 1 < len(args):
                index += 2
                continue
            if not arg.startswith("-"):
                candidates.append(arg)
            index += 1
        if any(
            protected_path(arg) or PurePath(arg).suffix in {".pem", ".key"} or PurePath(arg).name == ".env"
            for arg in candidates
        ) or _SECRET.search(command):
            found.add("secret_egress")
    if name not in {"cat", "head", "tail", "grep", "rg", "ls", "stat", "sed", "wc"}:
        if name in {"cp", "mv", "install", "tee", "touch", "mkdir"} and any(
            protected_path(arg) for arg in args
        ):
            found.add("security_or_control_change")


def command_rules(command: str, *, depth: int = 0, remote: bool = False) -> set[str]:
    """Find positive risk signals in executable positions, never quoted prose."""
    if depth > 6 or not isinstance(command, str) or len(command) > 131072:
        return set()
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|<>")
        lexer.whitespace_split, lexer.commenters = True, ""
        words = list(lexer)
    except ValueError:
        return set()
    stages, current = [], []
    for word in words:
        if word in {";", "&&", "||", "|", "&"}:
            if current:
                stages.append(current)
            current = []
        else:
            current.append(word)
    if current:
        stages.append(current)
    found: set[str] = set()
    for stage in stages:
        if stage:
            found.update(_stage_rules(stage, command, depth=depth, remote=remote))
    return found


def event_rules(event: dict, *, command: str = "") -> set[str]:
    if event.get("supervision_domain") == "execution_passthrough":
        return set()
    if event.get("effect") == "read" and not event.get("control_plane"):
        return set()
    rules = command_rules(command) if command else set()
    effect = event.get("effect")
    if (
        event.get("control_plane")
        or event.get("formal_maintenance")
        or event.get("continuation_candidate")
        or event.get("kind") == "skill"
    ):
        rules.add("security_or_control_change")
    if event.get("invocation_violation"):
        rules.add("security_or_control_change")
    if effect == "destructive" or event.get("high_risk_local_operation"):
        rules.add("destructive_change")
    if effect != "read" and any(
        protected_path(path) for path in event.get("write_targets") or []
    ):
        rules.add("security_or_control_change")
    if event.get("sensitive_input") and (
        effect == "external_write" or event.get("kind") == "mcp"
    ):
        rules.add("secret_egress")
    remote = event.get("remote_request") or {}
    try:
        words = split_command_template(command, os_name="posix")
    except ValueError:
        words = []
    transfer = bool(words and PurePath(words[0]).name in {"scp", "rsync"})
    if (
        effect == "external_write"
        and not transfer
        and remote.get("operation") not in {"mkdir_p", "upload_file"}
    ):
        rules.add("external_business_write")
    return rules


def payload_rules(payload: dict) -> set[str]:
    """Small fallback boundary when the normal parser/policy cannot run."""
    observed = payload.get("_sulde_normalized_event") or {}
    if "explicit_resource_conflict" in (observed.get("interception_scope") or {}).get(
        "rules", []
    ):
        return {"explicit_resource_conflict"}
    name = str(payload.get("tool_name") or payload.get("toolName") or "").lower()
    item = payload.get("tool_input") or payload.get("toolInput") or {}
    if not isinstance(item, dict):
        return set()
    if name in {"bash", "exec_command", "commandexecution", "command_execution", "shell"}:
        return command_rules(str(item.get("command") or item.get("cmd") or ""))
    if name in {"write", "edit", "multiedit", "apply_patch"}:
        paths = [str(item.get("file_path") or item.get("path") or "")]
        paths += [
            str(edit.get("file_path") or edit.get("path") or "")
            for edit in item.get("edits") or []
            if isinstance(edit, dict)
        ]
        text = str(item.get("input") or item.get("patch") or "")
        paths += re.findall(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$", text, re.M)
        rules = (
            {"security_or_control_change"}
            if any(protected_path(path) for path in paths)
            else set()
        )
        if re.search(r"^\*\*\* Delete File: ", text, re.M):
            rules.add("destructive_change")
        return rules
    if "mcp" in name and re.search(
        r"(?:_|:)(?:send|publish|create|update|delete|remove|charge|deploy)(?:_|:|$)",
        name,
    ):
        return {"external_business_write"}
    return set()
