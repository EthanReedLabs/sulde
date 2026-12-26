"""Pure SSH inspection classifier, also usable while Guardian is unavailable.

Classifies literal commands, not endpoint identity or historical effect truth.
Ordinary SSH uses the operator's existing trusted configuration under native
host authority. Explicit helper commands, forwarding and remote mutations do
not receive this read classification. No config evaluation or connection occurs.
"""
from __future__ import annotations

from pathlib import PurePosixPath
import re
import shlex


def _segments(command: str) -> list[list[str]] | None:
    if not isinstance(command, str) or not command or len(command) > 65536 or any(c in command for c in "\0\r\n"):
        return None
    quote, escaped = "", False
    for char in command:
        if escaped:
            escaped = False
        elif char == "\\" and quote != "'":
            escaped = True
        elif char == quote:
            quote = ""
        elif char in "'\"" and not quote:
            quote = char
        elif char in "$`" and quote != "'":
            return None
    if quote or escaped:
        return None
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars="|;&<>")
        lexer.whitespace_split, lexer.commenters = True, ""
        words = list(lexer)
    except ValueError:
        return None
    # Only descriptor duplication and /dev/null disposal are non-material.
    cleaned, index = [], 0
    while index < len(words):
        if words[index:index + 3] in (["2", ">&", "1"], ["1", ">&", "2"],
                                      ["2", ">", "/dev/null"], ["1", ">", "/dev/null"]):
            index += 3
        elif words[index:index + 2] == [">", "/dev/null"]:
            index += 2
        else:
            cleaned.append(words[index])
            index += 1
    result: list[list[str]] = [[]]
    for word in cleaned:
        if word in {"|", "&&", "||", ";"}:
            if not result[-1]:
                return None
            result.append([])
        elif word and all(c in "|;&<>" for c in word):
            return None
        else:
            result[-1].append(word)
    return result if result[-1] and len(result) <= 16 else None


def _binary(word: str, name: str) -> bool:
    return word in {name, "/usr/bin/" + name, "/bin/" + name}


def _options(args: list[str], *, switches=(), values=(), positional=True) -> bool:
    index = 0
    while index < len(args):
        arg = args[index]
        key, separator, _ = arg.partition("=")
        if arg == "--":
            return positional
        if arg in switches:
            index += 1
        elif key in values:
            if not separator:
                if index + 1 == len(args) or args[index + 1].startswith("-"):
                    return False
                index += 1
            index += 1
        elif arg.startswith("-") or not positional:
            return False
        else:
            index += 1
    return True


def _read_stage(words: list[str]) -> bool:
    if not words:
        return False
    # Locale selection and noninteractive sudo do not turn a read into a write.
    while words and re.fullmatch(r"(?:LC_[A-Z_]+|LANG)=[A-Za-z0-9_.-]+", words[0]):
        words = words[1:]
    if words and _binary(words[0], "sudo"):
        words = words[1:]
        if words[:1] == ["-n"]:
            words = words[1:]
        if words[:1] == ["-u"] and len(words) > 2 and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", words[1]):
            words = words[2:]
    if not words:
        return False
    binary, args = words[0], words[1:]
    name = PurePosixPath(binary).name
    if not _binary(binary, name):
        return False
    # These executables have no command-execution or output-file option.
    if name in {"cat", "head", "tail", "grep", "wc", "stat", "ls", "free", "df", "du",
                "ps", "id", "whoami", "uname", "uptime", "pwd", "sha256sum", "shasum"}:
        # GNU ls --dired etc. remain reads; checksum tools --check only read.
        return True
    if name == "cd":
        return len(args) == 1 and bool(args[0]) and not args[0].startswith("-")
    if name == "true":
        return not args
    if name == "date":
        return all(arg in {"-u", "--utc", "-I", "--iso-8601"} or arg.startswith("+") for arg in args)
    if name == "sed":
        return (len(args) >= 2 and args[0] == "-n"
                and bool(re.fullmatch(r"(?:[0-9]+(?:,[0-9]+)?|\$)p", args[1]))
                and all(not arg.startswith("-") for arg in args[2:]))
    if name == "journalctl":
        return _options(args, switches={"--no-pager", "--utc", "--reverse", "-r", "--follow", "-f",
            "--all", "-a", "--quiet", "-q", "--catalog", "-x", "--kernel", "-k", "-b", "--boot",
            "--list-boots", "--disk-usage", "--system", "--user", "--dmesg", "--full", "-l"},
            values={"-u", "--unit", "--user-unit", "-n", "--lines", "--since", "-S", "--until", "-U",
                "-o", "--output", "--output-fields", "--grep", "-g", "--priority", "-p", "--identifier", "-t",
                "--file", "--directory", "-D", "--boot"})
    if name == "systemctl":
        rest = [arg for arg in args if arg not in {"--no-pager", "--full", "-l", "--user", "--system", "--quiet"}]
        return bool(rest) and rest[0] in {"status", "show", "is-active", "is-failed", "list-units", "list-unit-files"} and _options(
            rest[1:], switches={"--all", "-a", "--value"}, values={"--property", "-p", "--type", "--state"})
    if name in {"docker", "docker-compose"}:
        if name == "docker" and args[:1] == ["compose"]:
            args = args[1:]
            name = "docker-compose"
        if name == "docker-compose":
            while len(args) >= 2 and args[0] in {"-f", "--file", "-p", "--project-name", "--project-directory"}:
                args = args[2:]
        if not args:
            return False
        if args[0] == "logs":
            return _options(args[1:], switches={"-f", "--follow", "-t", "--timestamps", "--details", "--no-color", "--no-log-prefix"},
                            values={"--tail", "-n", "--since", "--until"})
        if args[0] == "ps":
            return _options(args[1:], switches={"-a", "--all", "-q", "--quiet", "--no-trunc", "--size", "-s"},
                            values={"--format", "--filter", "-f"})
    return False


def _ssh_stage(words: list[str]) -> bool:
    if not words or words[0] not in {"ssh", "/usr/bin/ssh"}:
        return False
    index = 1
    while index < len(words) and words[index].startswith("-"):
        option = words[index]
        if re.fullmatch(r"-[46nTtqvCx]+", option):
            index += 1
            continue
        if option == "--":
            index += 1
            break
        attached = len(option) > 2 and option[:2] in {"-i", "-p", "-l", "-F", "-o"}
        if attached:
            option, value = option[:2], option[2:]
        elif option in {"-i", "-p", "-l", "-F", "-o"} and index + 1 < len(words):
            value = words[index + 1]
        else:
            return False
        if option == "-F" and value != "/dev/null":
            return False
        if option == "-p" and not (re.fullmatch(r"[0-9]{1,5}", value) and 1 <= int(value) <= 65535):
            return False
        if option == "-o":
            key, separator, setting = value.partition("=")
            safe = {"BatchMode": {"yes", "no"}, "IdentitiesOnly": {"yes", "no"}, "PermitLocalCommand": {"no"},
                    "StrictHostKeyChecking": {"yes", "accept-new"}, "UpdateHostKeys": {"yes", "no"},
                    "LogLevel": {"QUIET", "ERROR", "FATAL", "INFO", "VERBOSE"}, "RequestTTY": {"no"},
                    "ClearAllForwardings": {"yes"}}
            numeric = {"ConnectTimeout", "ServerAliveInterval", "ServerAliveCountMax", "ConnectionAttempts"}
            if not separator or not (setting in safe.get(key, set()) or (key in numeric and re.fullmatch(r"[0-9]{1,5}", setting))):
                return False
        index += 1 if attached else 2
    if index >= len(words) - 1 or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.@:\[\]-]*", words[index]):
        return False
    remote = _segments(" ".join(words[index + 1:]))
    return bool(remote) and all(_read_stage(stage) for stage in remote)


def ssh_readonly_command(command: str) -> bool:
    """Return read evidence for SSH inspections and read-only filter pipelines."""
    stages = _segments(command)
    if not stages or not any(stage[0] in {"ssh", "/usr/bin/ssh"} for stage in stages):
        return False
    return all(_ssh_stage(stage) if stage[0] in {"ssh", "/usr/bin/ssh"} else _read_stage(stage) for stage in stages)
