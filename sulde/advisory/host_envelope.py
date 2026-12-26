"""Pure zero-I/O host system envelope stripper for Sulde hooks and advisory engines.

Removes only edge-anchored (leading ``\\A`` and trailing ``\\Z``) known host
orchestration/system wrappers while preserving user prose, code, stack traces,
and interior brackets/delimiters byte-for-byte.
"""

from __future__ import annotations

import re
from typing import Any

MAX_ENVELOPE_SCAN_CHARS = 32768
MAX_ENVELOPE_ITERATIONS = 16

_ORCA_HEADER_PREFIX_RE = re.compile(
    r"\A\[(?:"
    r"orca(?:\s+rules\s+update)?\s*:"
    r"|orca\s+sent\b"
    r"|your\s+(?:(?:soul|memory)\.md(?:\b|[:\s\]])|memory/)"
    r"|since\s+your\s+last\s+message\s*:"
    r"|agent\s+mail\.(?:\s+status\s+never\s+wakes\s*:|\s+)"
    r"|for\s+your\s+information\s*:\s*there\s+is\s+nothing\s+to\s+answer\b"
    r")",
    re.IGNORECASE,
)

_BRACKET_HEADER_PREFIX_RE = re.compile(
    r"\A\[(?:"
    r"orca(?:\s+rules\s+update)?\s*:"
    r"|orca\s+sent\b"
    r"|your\s+(?:(?:soul|memory)\.md(?:\b|[:\s\]])|memory/)"
    r"|since\s+your\s+last\s+message\s*:"
    r"|system\s+notification\s*-\s*not\s+user\s+input(?:\]|\s*:|\s+)"
    r"|agent\s+mail\.(?:\s+status\s+never\s+wakes\s*:|\s+)"
    r"|for\s+your\s+information\s*:\s*there\s+is\s+nothing\s+to\s+answer\b"
    r")",
    re.IGNORECASE,
)

_BOX_MAIL_HEADER_LINE_RE = re.compile(
    r"\A(?:─{2,}|-{4,})[ \t]*From:[ \t]*"
    r"(?P<sender>ORCA:[A-Za-z0-9_:-]+|STRUCTWORKER_[A-Za-z0-9_:-]*|TERM_[A-Za-z0-9_-]+)"
    r"(?:[ \t]+\([^)\r\n]{1,64}\))*[ \t]*(?:─{2,}|-{4,})[ \t]*(?:\r?\n+|\Z)",
    re.IGNORECASE,
)
_TRAILING_BOX_MAIL_HEADER_RE = re.compile(
    r"(?:\A|\r?\n)[ \t]*(?:─{2,}|-{4,})[ \t]*From:[ \t]*"
    r"(?P<sender>ORCA:[A-Za-z0-9_:-]+|STRUCTWORKER_[A-Za-z0-9_:-]*|TERM_[A-Za-z0-9_-]+)"
    r"(?:[ \t]+\([^)\r\n]{1,64}\))*[ \t]*(?:─{2,}|-{4,})[ \t]*\r?\n",
    re.IGNORECASE,
)
_REPLY_QUOTE_HEAD_RE = re.compile(
    r"\A>[ \t]*Replying[ \t]+to[ \t]+(?:the[ \t]+)?(?:earlier[ \t]+)?message[ \t]+from\b[^\n]*(?:\r?\n|\Z)",
    re.IGNORECASE,
)
_REPLY_QUOTE_CONT_RE = re.compile(r">[ \t]?[^\n]*(?:\r?\n|\Z)")
_APPROVAL_TECH_BLOCKLIST_RE = re.compile(
    r"(?:\.[a-z0-9]{1,6}\b|[/\\`?？]|"
    r"修复|排查|排障|诊断|调试|报错|崩溃|异常|重构|迁移|审计|审查|评审|分析|架构|数据库|锁死|超时|回归|内存|性能|"
    r"\b(?:fix|bug|error|debug|diagnos\w*|refactor|migrat\w*|audit|review|analy[sz]\w*|sqlite|nacos|k8s|docker|git|push|drop|delete)\b)",
    re.IGNORECASE,
)
_SHORT_APPROVAL_CLAUSE = (
    r"(?:"
    r"(?:(?:就|先|直接|确认|同意|采用|选|用|按|按照|走)\s*){0,2}"
    r"(?:(?:方案|选项|计划)\s*[A-Da-d1-9]|[A-Da-d1-9]|第[一二三四五1-5]个)"
    r"(?:\s*(?:来|去)?(?:实施|执行|推进|做|办|处理|开始|就行|即可))?"
    r"|(?:按|按照|就按|依照|遵照)(?:上述|上面|你|您|这个|此|该|原)?(?:的)?(?:建议|方案(?:\s*[A-Da-d1-9])?|计划|思路|方式)"
    r"(?:\s*(?:来|去)?(?:实施|执行|推进|做|办|处理|开始|走))?"
    r"|(?:确认|同意|批准|通过|好的|好呀|好哒|好|行|行的|可以|没问题|收到|明白|明白了|了解|了解了|知道了|是的|对|对的|嗯|嗯嗯|ok了)"
    r"|(?:请)?(?:直接)?(?:继续|接着|进入下一步|下一步|开始|动手|执行|推进|实施|就这样|按这个做|按这个来|就按这个来)"
    r"(?:(?:执行|推进|实施|完成|当前任务))?"
    r"|(?:ok|okay|k|yes|yep|yeah|yup|sure|alright|got\s+it|sounds\s+good|looks\s+good|lgtm|"
    r"approved|confirmed|ack|continue|resume|proceed|go\s+ahead|next(?:\s+step)?|do\s+it|ship\s+it|"
    r"(?:go\s+with\s+|use\s+|pick\s+|choose\s+)?(?:option|plan|choice)\s*[A-D1-9]|"
    r"follow\s+(?:the\s+)?(?:recommendation|suggestion|plan))"
    r")"
)
_SHORT_APPROVAL_TAIL = r"(?:[，,、。\s]*(?:吧|呀|啊|即可|就行|了|谢谢|感谢|辛苦了|不用再问了|无需再问|直接开始|直接做|直接执行|直接实施))*"
_SHORT_APPROVAL_RE = re.compile(
    r"\A[\s`\"'“”‘’,.，。!！:：;；~～\-—_]*"
    + _SHORT_APPROVAL_CLAUSE
    + r"(?:[\s,，、。!！:：;；]+"
    + _SHORT_APPROVAL_CLAUSE
    + r")?"
    + _SHORT_APPROVAL_TAIL
    + r"[\s`\"'“”‘’,.，。!！:：;；~～\-—_]*\Z",
    re.IGNORECASE,
)
SHORT_APPROVAL_MAX_CHARS = 40
_BOX_MAIL_CLOSE_DIVIDER_RE = re.compile(r"\r?\n[ \t]*(?:─{20,}|-{20,})[ \t]*(?:\r?\n)*")
_TRAILING_BOX_MAIL_CLOSE_RE = re.compile(r"\r?\n[ \t]*(?:─{20,}|-{20,})[ \t]*\Z")
_FENCE_LINE_RE = re.compile(r"(?m)^[ \t]*(`{3,}|~{3,})")

_SYS_NOTIFY_LINE_RE = re.compile(
    r"\A\[system\s+notification\s*-\s*not\s+user\s+input\][^\n]*(?:\r?\n+|\Z)",
    re.IGNORECASE,
)
_ORCA_RESTART_PREFIX_RE = re.compile(
    r"\AOrca\s+restarted\.\s+Resume\s+the\s+original\s+unfinished\s+user\s+task\s+with\s+existing\s+commitments\s+and\s+authorization\.",
    re.IGNORECASE,
)
_ORCA_RESTART_BODY_PATTERN = (
    r"Orca\s+restarted\.\s+Resume\s+the\s+original\s+unfinished\s+user\s+task\s+with\s+existing\s+commitments\s+and\s+authorization\."
    r"\s+Check\s+what['’]s\s+completed\s+or\s+still\s+running\s+before\s+repeating\s+actions\."
    r"\s+Recover\s+needed\s+interrupted\s+work,\s+re-ask\s+only\s+necessary\s+unanswered\s+questions,\s+and\s+continue\s+until\s+done\s+or\s+genuinely\s+blocked\."
)
_ORCA_RESTART_PREAMBLE_RE = re.compile(r"\A" + _ORCA_RESTART_BODY_PATTERN, re.IGNORECASE)
_TRAILING_ORCA_RESTART_RE = re.compile(r"(?:\A|\r?\n)[ \t]*" + _ORCA_RESTART_BODY_PATTERN + r"[ \t]*\Z", re.IGNORECASE)

_META_OPEN_RE = re.compile(r"<ADDITIONAL_METADATA>", re.IGNORECASE)
_META_CLOSE_RE = re.compile(r"</ADDITIONAL_METADATA>", re.IGNORECASE)
_LEADING_META_OPEN_RE = re.compile(r"\A<ADDITIONAL_METADATA>", re.IGNORECASE)
_TRAILING_META_CLOSE_RE = re.compile(r"</ADDITIONAL_METADATA>\Z", re.IGNORECASE)
_PARAGRAPH_BREAK_RE = re.compile(r"\r?\n\r?\n")
_ANGLE_OPEN_LINE_RE = re.compile(r"\A<<<[ \t]*\r?\n")
_ANGLE_CLOSE_LINE_RE = re.compile(r"\r?\n>>>[ \t]*(?=\r?\n|\Z)")
_ANGLE_CLOSE_BOUNDARY_RE = re.compile(r">>>[ \t]*(?:\r?\n\r?\n|\Z)")
_TRAILING_ANGLE_OPEN_LINE_RE = re.compile(r"(?:\A|\r?\n)<<<[ \t]*(?=\r?\n)")


def starts_with_orca_box_mail(text: Any) -> bool:
    """Return True when text begins with an Orca/TERM box-line mail header."""
    head = str(text or "").lstrip()[:256]
    return bool(head) and bool(_BOX_MAIL_HEADER_LINE_RE.match(head))


def _is_automated_box_sender(sender: str) -> bool:
    upper = sender.upper()
    return upper.startswith(("ORCA:", "STRUCTWORKER_"))


def starts_with_orca_status_mail(text: Any) -> bool:
    """Return True when text begins with an ORCA:* or STRUCTWORKER_* automated box-mail header."""
    head = str(text or "").lstrip()[:256]
    if not head:
        return False
    match = _BOX_MAIL_HEADER_LINE_RE.match(head)
    return bool(match and _is_automated_box_sender(match.group("sender")))


def starts_with_orca_header(text: Any) -> bool:
    """Return True when text begins with an Orca orchestration/context header."""
    head = str(text or "").lstrip()[:256]
    return bool(head) and bool(
        _ORCA_HEADER_PREFIX_RE.match(head)
        or _BOX_MAIL_HEADER_LINE_RE.match(head)
        or _ORCA_RESTART_PREFIX_RE.match(head)
    )


def starts_with_host_envelope(text: Any) -> bool:
    """Return True when text begins with any known host system envelope header."""
    head = str(text or "").lstrip()[:256]
    if not head:
        return False
    return bool(
        _BRACKET_HEADER_PREFIX_RE.match(head)
        or _LEADING_META_OPEN_RE.match(head)
        or _BOX_MAIL_HEADER_LINE_RE.match(head)
        or _ORCA_RESTART_PREFIX_RE.match(head)
        or _REPLY_QUOTE_HEAD_RE.match(head)
    )


def _inside_open_fence(text: str, pos: int) -> bool:
    open_char, open_len = "", 0
    for match in _FENCE_LINE_RE.finditer(text, 0, pos):
        marker = match.group(1)
        ch, length = marker[0], len(marker)
        if not open_char:
            open_char, open_len = ch, length
        elif ch == open_char and length >= open_len:
            open_char, open_len = "", 0
    return bool(open_char)


def _is_term_box_trailer_line(line: str) -> bool:
    s = line.strip()
    if not s.endswith("]"):
        return False
    return s.lower().startswith((
        "[payload:",
        "[reply: orca orchestration reply",
        "[for your information: there is nothing to answer",
    ))


def _pop_term_trailer_lines(inner: str) -> str:
    kept = inner.splitlines()
    while kept and (not kept[-1].strip() or _is_term_box_trailer_line(kept[-1])):
        kept.pop()
    return "\n".join(kept).strip()


def _strip_leading_box_mail(text: str) -> tuple[str, bool]:
    hdr = _BOX_MAIL_HEADER_LINE_RE.match(text, 0, min(len(text), 256))
    if hdr is None:
        return text, False
    is_orca_status = _is_automated_box_sender(hdr.group("sender"))
    limit = min(len(text), MAX_ENVELOPE_SCAN_CHARS)
    close = _BOX_MAIL_CLOSE_DIVIDER_RE.search(text, hdr.end(), limit)
    intervening = (
        _TRAILING_BOX_MAIL_HEADER_RE.search(text, hdr.end(), close.start())
        if close is not None
        else None
    )
    if intervening is not None:
        close = None
    if is_orca_status:
        if close is not None:
            return text[close.end() :].lstrip(), True
        if intervening is not None:
            return text[intervening.start() :].lstrip(), True
        after_hdr = text[hdr.end() :]
        if hdr.group("sender").upper().startswith("STRUCTWORKER_") or after_hdr.lstrip().lower().startswith("subject: your owner updated") or any(
            marker in after_hdr for marker in ("Your owner changed item", "orca bot item show", "[Payload:")
        ):
            return "", True
        return after_hdr.lstrip(), True
    if close is not None:
        clean_inner = _pop_term_trailer_lines(text[hdr.end() : close.start()])
        after_box = text[close.end() :].lstrip()
        for _ in range(4):
            after_box, stripped = _strip_one_leading_envelope(after_box)
            if not stripped:
                break
        return "\n".join(part for part in (clean_inner, after_box) if part), True
    return _pop_term_trailer_lines(text[hdr.end() :]), True


def _strip_leading_bracket_block(text: str) -> str:
    limit = min(len(text), MAX_ENVELOPE_SCAN_CHARS)
    depth = 0
    for idx in range(limit):
        ch = text[idx]
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return text[idx + 1 :].lstrip()
    para = _PARAGRAPH_BREAK_RE.search(text, 0, limit)
    return text[para.end() :].lstrip() if para else ""


def _strip_leading_angle_block(text: str) -> tuple[str, bool]:
    if not text.startswith("<<<"):
        return text, False
    limit = min(len(text), MAX_ENVELOPE_SCAN_CHARS)
    if _ANGLE_OPEN_LINE_RE.match(text, 0, min(limit, 32)):
        close_line = _ANGLE_CLOSE_LINE_RE.search(text, 3, limit)
        if close_line is not None:
            return text[close_line.end() :].lstrip(), True
        close_boundary = _ANGLE_CLOSE_BOUNDARY_RE.search(text, 3, limit)
        if close_boundary is not None:
            return text[close_boundary.end() :].lstrip(), True
        return text, False
    close_idx = text.find(">>>", 3, limit)
    if close_idx >= 0:
        return text[close_idx + 3 :].lstrip(), True
    return text, False


def _strip_leading_metadata_block(text: str) -> tuple[str, bool]:
    open_match = _LEADING_META_OPEN_RE.match(text, 0, min(len(text), 64))
    if open_match is None:
        return text, False
    limit = min(len(text), MAX_ENVELOPE_SCAN_CHARS)
    close_match = _META_CLOSE_RE.search(text, open_match.end(), limit)
    if close_match is None:
        return text, False
    return text[close_match.end() :].lstrip(), True


def _strip_leading_orca_restart(text: str) -> tuple[str, bool]:
    match = _ORCA_RESTART_PREAMBLE_RE.match(text, 0, min(len(text), 1024))
    if match is None:
        return text, False
    return text[match.end() :].lstrip(), True


def _strip_leading_reply_quote(text: str) -> tuple[str, bool]:
    head = _REPLY_QUOTE_HEAD_RE.match(text, 0, min(len(text), 1024))
    if head is None:
        return text, False
    pos = head.end()
    limit = min(len(text), MAX_ENVELOPE_SCAN_CHARS)
    while pos < limit:
        cont = _REPLY_QUOTE_CONT_RE.match(text, pos, limit)
        if cont is None:
            break
        pos = cont.end()
    return text[pos:].lstrip(), True


def _strip_one_leading_envelope(text: str) -> tuple[str, bool]:
    if not text:
        return "", False
    if text[0] in ("─", "-"):
        return _strip_leading_box_mail(text)
    if text[0] == ">":
        return _strip_leading_reply_quote(text)
    if text[0] == "<":
        return _strip_leading_metadata_block(text)
    if text[0] in ("O", "o"):
        return _strip_leading_orca_restart(text)
    if text[0] != "[":
        return text, False
    head = text[:256]
    if notify := _SYS_NOTIFY_LINE_RE.match(text, 0, min(len(text), MAX_ENVELOPE_SCAN_CHARS)):
        rest = text[notify.end() :].lstrip()
        rest, _ = _strip_leading_angle_block(rest)
        return rest, True
    if _BRACKET_HEADER_PREFIX_RE.match(head):
        rest = _strip_leading_bracket_block(text)
        rest, _ = _strip_leading_angle_block(rest)
        return rest, True
    return text, False


def _is_line_start(text: str, index: int) -> bool:
    if index <= 0:
        return True
    prev_nl = text.rfind("\n", 0, index)
    return text[prev_nl + 1 : index].strip(" \t\r") == ""


def _strip_trailing_metadata_block(text: str) -> tuple[str, bool]:
    tail_probe_start = max(0, len(text) - 32)
    close_match = _TRAILING_META_CLOSE_RE.search(text, tail_probe_start)
    if close_match is None:
        return text, False
    close_start = close_match.start()
    win_start = max(0, close_start - MAX_ENVELOPE_SCAN_CHARS)
    last_open = None
    for match in _META_OPEN_RE.finditer(text, win_start, close_start):
        last_open = match
    if last_open is None:
        return text, False
    if _META_CLOSE_RE.search(text, last_open.end(), close_start) is not None:
        return text, False
    return text[: last_open.start()].rstrip(), True


def _strip_trailing_bracket_header(text: str) -> tuple[str, bool]:
    if not text.endswith("]"):
        return text, False
    limit_start = max(0, len(text) - MAX_ENVELOPE_SCAN_CHARS)
    depth = 0
    for idx in range(len(text) - 1, limit_start - 1, -1):
        ch = text[idx]
        if ch == "]":
            depth += 1
        elif ch == "[":
            depth -= 1
            if depth == 0:
                if _is_line_start(text, idx) and _BRACKET_HEADER_PREFIX_RE.match(text[idx : idx + 256]):
                    return text[:idx].rstrip(), True
                return text, False
    return text, False


def _strip_trailing_sys_notify(text: str) -> tuple[str, bool]:
    prev_nl = text.rfind("\n")
    line_start = prev_nl + 1
    if len(text) - line_start > MAX_ENVELOPE_SCAN_CHARS:
        return text, False
    last_line = text[line_start:].lstrip(" \t")
    if _SYS_NOTIFY_LINE_RE.match(last_line):
        return text[:line_start].rstrip(), True
    return text, False


def _strip_trailing_angle_with_header(text: str) -> tuple[str, bool]:
    if not text.endswith(">>>"):
        return text, False
    close_start = len(text) - 3
    win_start = max(0, close_start - MAX_ENVELOPE_SCAN_CHARS)
    open_pos = -1
    is_multiline_open = False
    for match in _TRAILING_ANGLE_OPEN_LINE_RE.finditer(text, win_start, close_start):
        open_pos = match.start()
        if text[open_pos] in "\r\n":
            open_pos = text.find("<<<", open_pos, match.end())
        is_multiline_open = True
    if open_pos < 0:
        open_pos = text.rfind("<<<", win_start, close_start)
    if open_pos < 0:
        return text, False
    if is_multiline_open:
        if _ANGLE_CLOSE_LINE_RE.search(text, open_pos + 3, close_start) is not None:
            return text, False
    elif text.find(">>>", open_pos + 3, close_start) >= 0:
        return text, False
    prefix = text[:open_pos].rstrip()
    stripped, removed = _strip_trailing_bracket_header(prefix)
    if removed:
        return stripped, True
    stripped, removed = _strip_trailing_sys_notify(prefix)
    if removed:
        return stripped, True
    return text, False


def _strip_trailing_box_mail(text: str) -> tuple[str, bool]:
    close = _TRAILING_BOX_MAIL_CLOSE_RE.search(text, max(0, len(text) - 256))
    if close is None:
        return text, False
    win_start = max(0, close.start() - MAX_ENVELOPE_SCAN_CHARS)
    last_hdr = None
    for match in _TRAILING_BOX_MAIL_HEADER_RE.finditer(text, win_start, close.start()):
        last_hdr = match
    if last_hdr is None or _inside_open_fence(text, last_hdr.start()):
        return text, False
    if _BOX_MAIL_CLOSE_DIVIDER_RE.search(text, last_hdr.end(), close.start()) is not None:
        return text, False
    prefix = text[: last_hdr.start()].rstrip()
    if _is_automated_box_sender(last_hdr.group("sender")):
        return prefix, True
    clean_inner = _pop_term_trailer_lines(text[last_hdr.end() : close.start()])
    return "\n\n".join(part for part in (prefix, clean_inner) if part), True


def _strip_trailing_orca_restart(text: str) -> tuple[str, bool]:
    if not text.endswith("."):
        return text, False
    win_start = max(0, len(text) - 1024)
    match = _TRAILING_ORCA_RESTART_RE.search(text, win_start)
    if match is None or _inside_open_fence(text, match.start()):
        return text, False
    return text[: match.start()].rstrip(), True


def _strip_one_trailing_envelope(text: str) -> tuple[str, bool]:
    if not text:
        return "", False
    if text[-1] in ("─", "-"):
        return _strip_trailing_box_mail(text)
    if text[-1] == ">":
        if text.endswith(">>>"):
            return _strip_trailing_angle_with_header(text)
        return _strip_trailing_metadata_block(text)
    if text[-1] == "]":
        stripped, removed = _strip_trailing_bracket_header(text)
        if removed:
            return stripped, True
    if text[-1] == ".":
        stripped, removed = _strip_trailing_orca_restart(text)
        if removed:
            return stripped, True
    return _strip_trailing_sys_notify(text)


def strip_host_envelope(prompt: Any) -> str:
    """Strip leading and trailing known host system envelopes in O(N) bounded time."""
    text = str(prompt or "").strip()
    if not text:
        return ""
    for _ in range(MAX_ENVELOPE_ITERATIONS):
        if not text:
            return ""
        text, stripped_lead = _strip_one_leading_envelope(text)
        if stripped_lead:
            continue
        text, stripped_tail = _strip_one_trailing_envelope(text)
        if stripped_tail:
            continue
        break
    return text.strip()


def is_short_approval_or_continuation(prompt: Any) -> bool:
    """Return True only for pure short approval, option-selection, or continuation commands."""
    text = strip_host_envelope(prompt)
    if not text or "\n" in text or "\r" in text or len(text) > SHORT_APPROVAL_MAX_CHARS:
        return False
    if _APPROVAL_TECH_BLOCKLIST_RE.search(text):
        return False
    return bool(_SHORT_APPROVAL_RE.fullmatch(text))
