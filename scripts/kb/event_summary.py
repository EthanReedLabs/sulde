"""Status-only checkpoints: source-bound counters, never an event authority.

Each source advances independently using the existing adapters and atomic cache
writer. Complete malformed rows remain observable facts; an incomplete final
line is projected for this read only. Detail queries keep their original path.
"""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
from operator import itemgetter
from pathlib import Path
import re
import sys

import event_observer as observer


VERSION = 1
COUNTERS = ("by_domain", "by_type", "by_outcome", "by_provider")
TOTALS = ("events_total", "correlated_events", "latest_at", *COUNTERS, "host_delivery_sli")
_P = "+" if sys.version_info >= (3, 11) else ""
_MAX_TIME_NS = 253_402_300_799_000_000_000
_ATTRIB_HOSTS = frozenset({"agy", "codex", "claude"})
_PROVIDERS = frozenset({"claude", "codex", "agy", "import", "system", "unknown"})
_HEALTH_STATUSES = frozenset({"classified", "skipped", "write_failed", "source_unavailable", "source_parse_error", "capture_failed"})
_HEALTH_SKIPS = frozenset({"", "empty_or_invalid_injected", "invalid_injected_ids", "no_latest_recall", "no_transcript", "suppressed_empty"})
_HEALTH_HOSTS = frozenset({"", "claude", "codex", "agy", "unknown"})
_HEALTH_ERR_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
_UTC_ISO_RE = re.compile(r"^([0-9]{4}-[0-9]{2}-[0-9]{2})T([0-9]{2}:[0-9]{2}:[0-9]{2})(?:\.([0-9]{1,6}))?(?:\+00:00|Z)$", re.ASCII)
_S512 = f'[^"\\\\\\x00-\\x1f]{{0,512}}{_P}'
_S256 = f'[^"\\\\\\x00-\\x1f]{{0,256}}{_P}'
_HEX64_OPT = r'(?:"[0-9a-f]{64}"|""|null)'
_YEAR_NZ = r'(?:000[1-9]|00[1-9][0-9]|0[1-9][0-9]{2}|[1-9][0-9]{3})'
_TIME_STRICT = r'T(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]\.[0-9]{6})(?:\+00:00|Z)'
_AT_LINE = r'(' + _YEAR_NZ + r'-(?:(?:0[13578]|1[02])-(?:0[1-9]|[12][0-9]|3[01])|(?:0[469]|11)-(?:0[1-9]|[12][0-9]|30)|02-(?:0[1-9]|[12][0-9]))' + _TIME_STRICT
_AT_BULK = r'(' + _YEAR_NZ + r'-(?:(?:0[13578]|1[02])-(?:0[1-9]|[12][0-9]|3[01])|(?:0[469]|11)-(?:0[1-9]|[12][0-9]|30)|02-(?:0[1-9]|1[0-9]|2[0-8]))' + _TIME_STRICT
_PROVENANCE = (
    r'(?:null|\{\s*(?:"[A-Za-z0-9_.-]{1,64}' + _P + r'":\s*"' + _S512 +
    r'"(?:,\s*"[A-Za-z0-9_.-]{1,64}' + _P + r'":\s*"' + _S512 + r'")*' + _P + r')?\s*\})'
)
_SIGNALS = r'\[(?:"' + _S512 + r'"(?:,\s*"' + _S512 + r'"){0,63}' + _P + r')?\]'


def _build_hc_re(sep: str, prov: str, *, bulk: bool) -> re.Pattern[str]:
    pfx, sfx, at_re = (r"(?m)^\{", r"\}\r?$", _AT_BULK) if bulk else (r"\A\{", r"\}\Z", _AT_LINE)
    return re.compile(
        pfx
        + r'(?:"artifact_generation":' + sep + r'"' + _S512 + r'",' + sep + r')?'
        + r'"at":' + sep + r'"' + at_re + r'",' + sep
        + r'(?:"call_id_sha256":' + sep + r'"' + _S512 + r'",' + sep + r')?'
        + r'"capability_id":' + sep + r'"' + _S512 + r'",' + sep
        + r'"contract_version":' + sep + r'(?:0|[1-9][0-9]{0,5}' + _P + r'),' + sep
        + r'"event_id":' + sep + r'"' + _S512 + r'",' + sep
        + r'"hook_event":' + sep + r'"' + _S512 + r'",' + sep
        + r'(?:"loaded_module_generation":' + sep + r'"' + _S512 + r'",' + sep + r')?'
        + r'"outcome":' + sep + r'"observed",' + sep
        + r'(?:"provenance":' + sep + prov + r',' + sep + r')?'
        + r'"provider":' + sep + r'"(agy|claude|codex|import|system|unknown)",' + sep
        + r'"runtime_sha256":' + sep + r'"' + _S512 + r'",' + sep
        + r'"schema":' + sep + r'"sulde-host-capability-observation-v1",' + sep
        + r'"session_id":' + sep + r'(?:null|"(' + _S256 + r')"),' + sep
        + r'"source":' + sep + r'"' + _S512 + r'",' + sep
        + r'"workspace_id":' + sep + r'(?:null|"(' + _S256 + r')")'
        + sfx,
        re.ASCII,
    )


def _build_obs_re(sep: str, sig: str, *, bulk: bool) -> re.Pattern[str]:
    pfx, sfx = (r"(?m)^\{", r"\}\r?$") if bulk else (r"\A\{", r"\}\Z")
    return re.compile(
        pfx
        + r'"schema":' + sep + r'"sulde-advice-observation-v1",' + sep
        + r'"time_ns":' + sep + r'([1-9][0-9]{0,19}' + _P + r'),' + sep
        + r'"event":' + sep + r'"([^"\\\x00-\x1f]{1,256}' + _P + r')"'
        + r'(?:,' + sep + r'"source_host":' + sep + r'"(agy|claude|codex|unknown)")?'
        + r'(?:,' + sep + r'"session_type":' + sep + r'"(top_level|invoke_subagent|swarm_worker|codex|claude|unknown)")?'
        + r',' + sep + r'"signals":' + sep + sig
        + r',' + sep + r'"authorizing":' + sep + r'(?:true|false)'
        + r',' + sep + r'"effect_verified":' + sep + r'(?:true|false)'
        + r',' + sep + r'"human_approval_observed":' + sep + r'(?:true|false)'
        + r',' + sep + r'"session_sha256":' + sep + r'(?:"([0-9a-f]{64})"|""|null)'
        + r',' + sep + r'"call_sha256":' + sep + _HEX64_OPT
        + r',' + sep + r'"tool_sha256":' + sep + _HEX64_OPT
        + r'(?:,' + sep + r'"intent_sha256":' + sep + _HEX64_OPT + r')?'
        + r'(?:,' + sep + r'"instruction_sha256":' + sep + _HEX64_OPT + r')?'
        + r'(?:,' + sep + r'"callback_status":' + sep + r'(?:"([a-z][a-z0-9]*(?:[._-][a-z0-9]+)*)"|""|null))?'
        + sfx,
        re.ASCII,
    )


_PROVENANCE_EXACT = (
    r'(?:null|\{(?:"[A-Za-z0-9_.-]{1,64}' + _P + r'": "' + _S512 +
    r'"(?:, "[A-Za-z0-9_.-]{1,64}' + _P + r'": "' + _S512 + r'")*' + _P + r')?\})'
)
_SIGNALS_EXACT = r'\[(?:"' + _S512 + r'"(?:,"' + _S512 + r'"){0,63}' + _P + r')?\]'
_CANON_HOST_CAP_RE = _build_hc_re(r"\s*", _PROVENANCE, bulk=False)
_HC_BULK_RE = _build_hc_re(" ", _PROVENANCE_EXACT, bulk=True)
_CANON_ADVISORY_OBS_RE = _build_obs_re(r"\s*", _SIGNALS, bulk=False)
_OBS_BULK_RE = _build_obs_re("", _SIGNALS_EXACT, bulk=True)


def _generator() -> str:
    # Adapter/schema changes invalidate summaries even if VERSION is unchanged.
    root = Path(__file__).resolve().parent
    return hashlib.sha256(b"".join(
        (root / name).read_bytes() for name in (
            "event_summary.py", "event_observer.py", "event_observer_fmt.py",
            "event_contract.py", "event_projection_cache.py",
        )
    )).hexdigest()


def cache_directory(home: Path) -> Path:
    return home / "projections" / "event-summary-v1"


def _safe(path: Path, home: Path) -> bool:
    root = (home / "projections").absolute()
    if not path.absolute().is_relative_to(root):
        return False
    current = root
    try:
        for part in ("", *path.absolute().relative_to(root).parts):
            current = current / part
            if current.is_symlink():
                return False
    except OSError:
        return False
    return True


def _counts(events) -> dict:
    summary = observer._summary(events, [])
    return {key: summary[key] for key in TOTALS}


def _targets(events) -> list[str]:
    return sorted({str(event.get("attributes", {}).get("target_fingerprint") or "")
                   for event in events if event["type"] == "lifecycle.event_settlement"
                   and event["outcome"] in {"inconclusive", "superseded"}})


def _merge(left: dict, right: dict) -> dict:
    return {
        "events_total": left["events_total"] + right["events_total"],
        "correlated_events": left["correlated_events"] + right["correlated_events"],
        "latest_at": max(filter(None, (left["latest_at"], right["latest_at"])), default=None),
        **{key: dict(sorted((Counter(left[key]) + Counter(right[key])).items()))
           for key in COUNTERS},
        "host_delivery_sli": observer._observer_fmt.merge_host_delivery_sli(
            left["host_delivery_sli"], right["host_delivery_sli"]
        ),
    }


def _merge_reports(left: dict, right: dict) -> dict:
    result = {**left}
    for key in ("rows", "events", "invalid_rows", "unsupported_rows"):
        result[key] += right[key]
    result["issues"] = (left["issues"] + right["issues"])[:5]
    result["violation_fingerprints"] = left["violation_fingerprints"] + right["violation_fingerprints"]
    result["status"] = "violations" if result["invalid_rows"] or result["unsupported_rows"] else "healthy"
    return result


def _integer(value) -> bool:
    return type(value) is int and value >= 0


def _hash(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _valid_ymd(ymd: str) -> bool:
    yr, mo, dy = int(ymd[0:4]), int(ymd[5:7]), int(ymd[8:10])
    if yr < 1 or not 1 <= mo <= 12 or dy < 1:
        return False
    if mo == 2:
        leap = (yr % 4 == 0 and yr % 100 != 0) or (yr % 400 == 0)
        return dy <= (29 if leap else 28)
    return dy <= (30 if mo in (4, 6, 9, 11) else 31)


def _valid_hms(hms: str) -> bool:
    return int(hms[0:2]) <= 23 and int(hms[3:5]) <= 59 and int(hms[6:8]) <= 59


def _candidate_prefix_offset(
    candidate, source, file_size: int, generator: str, *, allow_prior_generator: bool = False
) -> int | None:
    if (
        not isinstance(candidate, dict)
        or type(candidate.get("version")) is not int
        or candidate.get("version") != VERSION
        or (not _hash(candidate.get("generator")) if allow_prior_generator else candidate.get("generator") != generator)
        or (candidate.get("kind"), candidate.get("name"), candidate.get("format"))
        != (source.kind, source.logical_name, source.format)
    ):
        return None
    offset = candidate.get("offset")
    if not _integer(offset) or offset > file_size:
        return None
    if source.format == "json" and offset != file_size:
        return None
    return offset


def _safe_source_size(source) -> int | None:
    """Verify source stays inside root without symlinks and return st_size, else None."""
    try:
        relative = source.path.relative_to(source.root)
        current = source.root
        for part in relative.parts:
            current = current / part
            if current.is_symlink():
                return None
        source.path.resolve(strict=True).relative_to(source.root.resolve(strict=True))
        return source.path.stat().st_size
    except (OSError, ValueError):
        return None


def _read_bounded_tail_window(source, file_size: int, max_bytes: int) -> tuple[bytes | None, str | None]:
    """Seek directly to file_size - max_bytes and discard partial leading line."""
    try:
        with source.path.open("rb") as fh:
            fh.seek(max(0, file_size - max_bytes))
            chunk = fh.read(max_bytes)
    except OSError:
        return None, None
    nl = chunk.find(b"\n")
    window = chunk[nl + 1 :] if nl != -1 else b""
    digest = hashlib.sha256(f"window:{file_size}:".encode("ascii") + window).hexdigest()
    return window, digest


def _reject_json_const(token: str):
    raise ValueError(f"non-finite JSON constant: {token}")


def _fast_utc_ts(value, date_cache: dict[str, bool]) -> str | None:
    if not isinstance(value, str):
        return None
    m = _UTC_ISO_RE.match(value.strip())
    if m is None:
        return None
    ymd, hms, us = m.group(1), m.group(2), m.group(3)
    ok = date_cache.get(ymd)
    if ok is None:
        ok = _valid_ymd(ymd)
        date_cache[ymd] = ok
    if not ok or not _valid_hms(hms):
        return None
    return f"{ymd}T{hms}.{(us or '').ljust(6, '0')}Z"


def _safe_corr_val(value) -> tuple[bool, bool]:
    """Return (valid, non_empty) matching event_contract.safe_correlation."""
    if value is None:
        return True, False
    s = str(value).strip()
    if not s:
        return True, False
    if len(s) > 256 or any(ord(ch) < 32 for ch in s):
        return False, False
    return True, True


def _safe_scalar_ok(value) -> bool:
    if value is None or isinstance(value, (int, bool)):
        return True
    if isinstance(value, str):
        return len(value) <= 512
    return False


def _tally_hc_tuples(matches) -> dict:
    n = len(matches)
    return {
        "events_total": n,
        "correlated_events": sum(1 for _, _, s, w in matches if (s and not s.isspace()) or (w and not w.isspace())),
        "latest_at": max(map(itemgetter(0), matches)) + "Z",
        "by_domain": {"lifecycle": n},
        "by_type": {"lifecycle.host_capability": n},
        "by_outcome": {"observed": n},
        "by_provider": dict(sorted(Counter(map(itemgetter(1), matches)).items())),
        "host_delivery_sli": observer._observer_fmt.empty_host_delivery_sli(),
    }


def _tally_obs_tuples(matches) -> dict | None:
    n = len(matches)
    max_time_ns = 0
    sli_by_he: dict[str, Counter[str]] = {}
    for tns_s, ev_raw, host, _stype, _sess, cb in matches:
        tns = int(tns_s)
        ev = ev_raw.strip()
        if not (1 <= tns <= _MAX_TIME_NS) or not ev or (cb and len(cb) > 64):
            return None
        if tns > max_time_ns:
            max_time_ns = tns
        if host:
            sli_by_he.setdefault(host, Counter())[ev[:64]] += 1
    by_host_raw = Counter(map(itemgetter(2), matches))
    sli_legacy = by_host_raw.pop("", 0) + by_host_raw.pop(None, 0)
    sli_attributed = n - sli_legacy
    by_st_raw = Counter(map(itemgetter(3), matches))
    by_st_raw.pop("", None)
    by_st_raw.pop(None, None)
    by_cb_raw = Counter(map(itemgetter(5), matches))
    empty_cb = by_cb_raw.pop("", 0) + by_cb_raw.pop(None, 0)
    if empty_cb:
        by_cb_raw["observed"] += empty_cb
    by_provider: Counter[str] = Counter()
    for host, cnt in by_host_raw.items():
        by_provider[host if host in _ATTRIB_HOSTS else "system"] += cnt
    if sli_legacy:
        by_provider["system"] += sli_legacy
    sess_counts = Counter(map(itemgetter(4), matches))
    correlated = n - sess_counts.get("", 0) - sess_counts.get(None, 0)
    obs_latest = datetime.fromtimestamp(
        max_time_ns / 1_000_000_000, tz=timezone.utc
    ).isoformat(timespec="microseconds").replace("+00:00", "Z")
    return {
        "events_total": n, "correlated_events": correlated, "latest_at": obs_latest,
        "by_domain": {"advisory": n}, "by_type": {"advisory.observation": n},
        "by_outcome": dict(sorted(by_cb_raw.items())), "by_provider": dict(sorted(by_provider.items())),
        "host_delivery_sli": {
            "total_observations": n, "attributed_observations": sli_attributed,
            "legacy_unattributed": sli_legacy,
            "attribution_coverage_pct": round(100.0 * sli_attributed / n, 1),
            "by_host": dict(sorted(by_host_raw.items())), "by_session_type": dict(sorted(by_st_raw.items())),
            "by_host_event": {h: dict(sorted(c.items())) for h, c in sorted(sli_by_he.items())},
        },
    }


def _try_bulk_scan(source, text: str, start_line: int):
    """Whole-text C-regex fast path when text has clean lines and 100% canonical rows."""
    if not text or not text.isascii() or text[0] != "{" or text[-1] != "\n":
        return None
    line_count = text.count("\n")
    is_hc = source.kind == "host-capability"
    matches = (_HC_BULK_RE if is_hc else _OBS_BULK_RE).findall(text)
    if len(matches) != line_count:
        return None
    counts = _tally_hc_tuples(matches) if is_hc else _tally_obs_tuples(matches)
    if counts is None:
        return None
    report = observer._source_report(source)
    report["rows"] = report["events"] = line_count
    return counts, [], report, start_line - 1 + line_count


def _scan_fast_json_records(source, text: str, start_line: int):
    """Fast lossless JSON scanner for recall & memory-adoption-health with exact fallback."""
    lines = text.splitlines()
    end_line = start_line - 1 + len(lines)
    report = observer._source_report(source)
    fast_events = fast_correlated = 0
    latest_at: str | None = None
    by_domain: Counter[str] = Counter()
    by_type: Counter[str] = Counter()
    by_outcome: Counter[str] = Counter()
    by_provider: Counter[str] = Counter()
    fb_counts, fb_targets, date_cache = _counts([]), set(), {}
    is_recall = source.kind == "recall"
    for line_number, raw in enumerate(lines, start_line):
        if not raw.strip():
            continue
        try:
            row = json.loads(raw, parse_constant=_reject_json_const)
        except ValueError:
            row = None
        ts = _fast_utc_ts(row.get("ts"), date_cache) if isinstance(row, dict) else None
        matched = False
        if ts is not None:
            ok_opp, has_opp = _safe_corr_val(row.get("opportunity_id"))
            ok_sid, has_sid = _safe_corr_val(row.get("session_id"))
            if is_recall:
                rsrc = str(row.get("source") or "kb").lower()
                cwd = row.get("cwd")
                dr = str(row.get("drop_reason") or "").strip() or None
                if (
                    rsrc in {"kb", "mem"} and ok_opp and ok_sid
                    and _safe_scalar_ok(row.get("cli_status")) and _safe_scalar_ok(row.get("platform"))
                    and (dr is None or len(dr) <= 512)
                ):
                    dom = "memory" if rsrc == "mem" else "knowledge"
                    inj = row.get("injected")
                    raw_prov = str(row.get("source_host") or row.get("channel") or "unknown").strip().lower()
                    by_domain[dom] += 1
                    by_type[f"{dom}.recall"] += 1
                    by_outcome["injected" if (isinstance(inj, list) and inj) else "empty"] += 1
                    by_provider[raw_prov if raw_prov in _PROVIDERS else "unknown"] += 1
                    fast_correlated += int(has_opp or has_sid or (cwd is not None and bool(str(cwd).strip())))
                    matched = True
            else:
                st = str(row.get("status") or "").strip().lower()
                sk = str(row.get("skip_reason") or "").strip().lower()
                ek = str(row.get("error") or "").strip()
                sh = str(row.get("source_host") or "").strip().lower()
                if (
                    st in _HEALTH_STATUSES and sk in _HEALTH_SKIPS and sh in _HEALTH_HOSTS
                    and (not ek or _HEALTH_ERR_RE.fullmatch(ek) is not None) and ok_opp and ok_sid
                    and all((v := row.get(k)) is None or (type(v) is int and v >= 0)
                            for k in ("event_count", "complete_line_errors", "adopted_count", "not_adopted_count"))
                ):
                    by_domain["memory"] += 1
                    by_type["memory.adoption_health"] += 1
                    by_outcome[st] += 1
                    by_provider["system"] += 1
                    fast_correlated += int(has_opp or has_sid)
                    matched = True
        if matched:
            fast_events += 1
            if latest_at is None or ts > latest_at:
                latest_at = ts
            continue
        fb_ev, fb_rep, _ = observer._parse_source_text(source, raw, start_line=line_number)
        if fb_ev:
            fb_counts = _merge(fb_counts, _counts(fb_ev))
            fb_targets.update(_targets(fb_ev))
        report = _merge_reports(report, fb_rep)
    if fast_events:
        report["rows"] += fast_events
        report["events"] += fast_events
        fast_counts = {
            "events_total": fast_events, "correlated_events": fast_correlated, "latest_at": latest_at,
            "by_domain": dict(sorted(by_domain.items())), "by_type": dict(sorted(by_type.items())),
            "by_outcome": dict(sorted(by_outcome.items())), "by_provider": dict(sorted(by_provider.items())),
            "host_delivery_sli": observer._observer_fmt.empty_host_delivery_sli(),
        }
        return (_merge(fast_counts, fb_counts) if fb_counts["events_total"] else fast_counts), sorted(fb_targets), report, end_line
    return fb_counts, sorted(fb_targets), report, end_line


def _scan_fast_jsonl(source, text: str, start_line: int):
    bulk = _try_bulk_scan(source, text, start_line)
    if bulk is not None:
        return bulk
    lines = text.splitlines()
    end_line = start_line - 1 + len(lines)
    report, fb_counts, fb_targets, date_cache = observer._source_report(source), _counts([]), set(), {}
    is_hc = source.kind == "host-capability"
    pattern = _CANON_HOST_CAP_RE if is_hc else _CANON_ADVISORY_OBS_RE
    matched_rows: list[tuple] = []
    for line_number, raw in enumerate(lines, start_line):
        if not raw.strip():
            continue
        m = pattern.match(raw)
        if m is not None:
            g = m.groups()
            if is_hc:
                ymd = g[0][:10]
                ok = date_cache.get(ymd)
                if ok is None:
                    ok = _valid_ymd(ymd)
                    date_cache[ymd] = ok
                if ok:
                    matched_rows.append(g)
                    continue
            else:
                tns = int(g[0])
                if 1 <= tns <= _MAX_TIME_NS and g[1].strip() and (g[5] is None or len(g[5]) <= 64):
                    matched_rows.append(g)
                    continue
        fb_ev, fb_rep, _ = observer._parse_source_text(source, raw, start_line=line_number)
        if fb_ev:
            fb_counts = _merge(fb_counts, _counts(fb_ev))
            fb_targets.update(_targets(fb_ev))
        report = _merge_reports(report, fb_rep)
    if matched_rows:
        report["rows"] += len(matched_rows)
        report["events"] += len(matched_rows)
        fast_counts = _tally_hc_tuples(matched_rows) if is_hc else _tally_obs_tuples(matched_rows)
        counts = _merge(fast_counts, fb_counts) if fb_counts["events_total"] else fast_counts
        return counts, sorted(fb_targets), report, end_line
    return fb_counts, sorted(fb_targets), report, end_line


def _scan_segment(source, text: str, start_line: int):
    if source.kind in {"host-capability", "advisory-observation"}:
        return _scan_fast_jsonl(source, text, start_line)
    if source.kind in {"recall", "memory-adoption-health"}:
        return _scan_fast_json_records(source, text, start_line)
    events, new_report, end_line = observer._parse_source_text(source, text, start_line=start_line)
    return _counts(events), _targets(events), new_report, end_line


def _valid(
    entry, source, payload: bytes, generator: str, *,
    prefix_hex: str | None = None, allow_prior_generator: bool = False,
) -> bool:
    """Reject corrupt/foreign summaries before trusting any cached counters."""
    if not isinstance(entry, dict):
        return False
    fields = {"version", "generator", "kind", "name", "format", "offset", "lines",
              "prefix", "counts", "targets", "report", "checksum"}
    if (set(entry) != fields or type(entry["version"]) is not int
            or entry["version"] != VERSION
            or (not _hash(entry["generator"]) if allow_prior_generator else entry["generator"] != generator)):
        return False
    if (entry["kind"], entry["name"], entry["format"]) != (source.kind, source.logical_name, source.format):
        return False
    offset, lines = entry["offset"], entry["lines"]
    if not _integer(offset) or not _integer(lines) or offset > len(payload):
        return False
    if source.format == "json" and offset != len(payload):
        return False
    if source.format == "jsonl" and offset > 0 and payload[offset - 1 : offset] != b"\n":
        return False
    expected_prefix = prefix_hex if prefix_hex is not None else hashlib.sha256(memoryview(payload)[:offset]).hexdigest()
    if entry["prefix"] != expected_prefix:
        return False
    try:
        if entry["checksum"] != observer.value_digest({k: v for k, v in entry.items() if k != "checksum"}):
            return False
        counts, report, targets = entry["counts"], entry["report"], entry["targets"]
        if not isinstance(counts, dict) or set(counts) != set(TOTALS):
            return False
        if not all(_integer(counts[k]) for k in ("events_total", "correlated_events")):
            return False
        if counts["correlated_events"] > counts["events_total"]:
            return False
        latest = counts["latest_at"]
        if counts["events_total"] == 0:
            if latest is not None:
                return False
        elif not isinstance(latest, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z", latest):
            return False
        for key in COUNTERS:
            values = counts[key]
            if (not isinstance(values, dict)
                    or any(not isinstance(k, str) or not k or not _integer(v) or v == 0
                           for k, v in values.items())
                    or sum(values.values()) != counts["events_total"]):
                return False
        sli = counts["host_delivery_sli"]
        if (not observer._observer_fmt.valid_host_delivery_sli(sli)
                or sli["total_observations"] != counts["by_type"].get("advisory.observation", 0)):
            return False
        if not isinstance(report, dict) or set(report) != set(observer._source_report(source)):
            return False
        if report["name"] != source.logical_name or report["kind"] != source.kind:
            return False
        if not all(_integer(report[k]) for k in ("rows", "events", "invalid_rows", "unsupported_rows")):
            return False
        bad = report["invalid_rows"] + report["unsupported_rows"]
        if (report["rows"] != report["events"] + bad or report["rows"] > lines
                or report["events"] != counts["events_total"]
                or report["status"] != ("violations" if bad else "healthy")):
            return False
        fingerprints, issues = report["violation_fingerprints"], report["issues"]
        if not isinstance(fingerprints, list) or len(fingerprints) != bad or not all(map(_hash, fingerprints)):
            return False
        if not isinstance(issues, list) or len(issues) != min(bad, 5):
            return False
        for issue in issues:
            if (not isinstance(issue, dict) or set(issue) != {"line", "category", "detail", "fingerprint"}
                    or not _integer(issue["line"]) or not 1 <= issue["line"] <= lines
                    or issue["category"] not in {"invalid", "unsupported"}
                    or not isinstance(issue["detail"], str) or len(issue["detail"]) > 240
                    or issue["fingerprint"] not in fingerprints):
                return False
        if (not isinstance(targets, list) or any(t != "" and not _hash(t) for t in targets)
                or targets != sorted(set(targets))
                or len(targets) > counts["by_type"].get("lifecycle.event_settlement", 0)):
            return False
    except (TypeError, ValueError, KeyError, RecursionError):
        return False
    return True


def _entry(source, payload, offset, lines, counts, targets, report, generator, *, prefix_hex: str | None = None) -> dict:
    digest = prefix_hex if prefix_hex is not None else hashlib.sha256(memoryview(payload)[:offset]).hexdigest()
    value = {"version": VERSION, "generator": generator, "kind": source.kind,
             "name": source.logical_name, "format": source.format, "offset": offset,
             "lines": lines, "prefix": digest,
             "counts": counts, "targets": targets, "report": report}
    return {**value, "checksum": observer.value_digest(value)}


def _project(source, payload, previous, generator, *, build_entry: bool = True, full_sha256: str | None = None):
    """Return visible totals and the last complete prefix, independently."""
    if source.format == "json":
        if previous:
            return previous["counts"], previous["targets"], previous["report"], previous, 0
        events, report, lines = observer._read_source_from_payload(source, payload)
        counts, targets = _counts(events), _targets(events)
        entry = (
            _entry(source, payload, len(payload), lines, counts, targets, report, generator, prefix_hex=full_sha256)
            if build_entry
            else None
        )
        return counts, targets, report, entry, report["rows"]

    offset = previous["offset"] if previous else 0
    try:
        tail = (payload if offset == 0 else payload[offset:]).decode("utf-8", errors="strict")
    except UnicodeError:
        # The original reader treats the whole source as unreadable, not just its
        # new tail. Keep that fact and the old valid checkpoint independently.
        events, report, _ = observer._read_source_from_payload(source, payload)
        return _counts(events), _targets(events), report, previous, 0
    counts = previous["counts"] if previous else _counts([])
    targets = previous["targets"] if previous else []
    report = previous["report"] if previous else observer._source_report(source)
    lines = previous["lines"] if previous else 0
    complete = tail.rfind("\n") + 1
    parsed_rows = 0
    if complete:
        full_tail = complete == len(tail)
        complete_text = tail if full_tail else tail[:complete]
        seg_counts, seg_targets, new_report, lines = _scan_segment(source, complete_text, lines + 1)
        counts = _merge(counts, seg_counts)
        targets = sorted(set(targets) | set(seg_targets))
        report = _merge_reports(report, new_report)
        parsed_rows += new_report["rows"]
        offset = len(payload) if full_tail else offset + len(complete_text.encode("utf-8"))
    if not build_entry:
        entry = None
    elif previous and not complete:
        entry = previous
    else:
        entry = _entry(
            source, payload, offset, lines, counts, targets, report, generator,
            prefix_hex=(full_sha256 if offset == len(payload) else None),
        )
    if complete < len(tail):
        seg_counts, seg_targets, new_report, _ = _scan_segment(source, tail[complete:], lines + 1)
        counts = _merge(counts, seg_counts)
        targets = sorted(set(targets) | set(seg_targets))
        report = _merge_reports(report, new_report)
        parsed_rows += new_report["rows"]
    return counts, targets, report, entry, parsed_rows


def collect_summary(
    home: Path, *, persist_cache: bool = True, read_only_tail_bytes: int | None = None
) -> dict:
    policy = observer._privacy.load_policy(home)
    privacy = observer._privacy.privacy_envelope(policy)
    if privacy["observationEnabled"] is not True:
        return observer._disabled_snapshot(policy, include_events=False)
    cache = observer._projection_cache
    generator = _generator()
    sources = observer.discover_sources(home)
    bounded_ro = (not persist_cache) and isinstance(read_only_tail_bytes, int) and read_only_tail_bytes > 0

    def _load_and_hash(source):
        key = cache.source_key(source.kind, source.logical_name)
        target = cache_directory(home) / f"{key}.json"
        safe = _safe(target, home)
        value, read_status = {}, "unsafe_path"
        if safe:
            try:
                value, read_status = cache.load_cache(target)
            except (OSError, RecursionError, ValueError):
                read_status = "invalid"
        candidate = value.get("sources", {}).get(key)
        if bounded_ro and source.format == "jsonl":
            fsize = _safe_source_size(source)
            if fsize is not None and fsize > read_only_tail_bytes:
                cand_off = _candidate_prefix_offset(candidate, source, fsize, generator, allow_prior_generator=True)
                if cand_off is None or (fsize - cand_off) > read_only_tail_bytes:
                    window, win_sha = _read_bounded_tail_window(source, fsize, read_only_tail_bytes)
                    if window is not None:
                        return source, key, target, safe, read_status, window, None, None, None, win_sha, fsize, True
        payload, unreadable = observer._read_source_payload(source)
        prefix_hex = full_sha256 = None
        if payload is not None:
            mv = memoryview(payload)
            cand_offset = _candidate_prefix_offset(
                candidate, source, len(payload), generator, allow_prior_generator=bounded_ro
            )
            if cand_offset is not None and (source.format != "jsonl" or cand_offset == 0 or payload[cand_offset - 1 : cand_offset] == b"\n"):
                prefix_hasher = hashlib.sha256(mv[:cand_offset])
                prefix_hex = prefix_hasher.hexdigest()
                if cand_offset == len(payload):
                    full_sha256 = prefix_hex
                else:
                    full_hasher = prefix_hasher.copy()
                    full_hasher.update(mv[cand_offset:])
                    full_sha256 = full_hasher.hexdigest()
            else:
                full_sha256 = hashlib.sha256(mv).hexdigest()
        return source, key, target, safe, read_status, payload, unreadable, candidate, prefix_hex, full_sha256, len(payload) if payload is not None else None, False

    if len(sources) > 1:
        with ThreadPoolExecutor(max_workers=min(6 if bounded_ro else 4, len(sources))) as pool:
            loaded = list(pool.map(_load_and_hash, sources))
    else:
        loaded = [_load_and_hash(src) for src in sources]

    counts, targets, reports, cuts = _counts([]), set(), [], []
    reads, writes = Counter(), Counter()
    reused = tailed = rebuilt = discarded = replayed = windowed_sources = 0
    for source, key, target, safe, read_status, payload, unreadable, candidate, prefix_hex, full_sha256, cut_bytes, is_windowed in loaded:
        previous = (
            candidate
            if not is_windowed and payload is not None
            and _valid(candidate, source, payload, generator, prefix_hex=prefix_hex, allow_prior_generator=bounded_ro)
            else None
        )
        if candidate is not None and previous is None:
            discarded += 1
            read_status = "source_mismatch_or_invalid"
        reads[read_status] += 1
        if payload is None:
            current, settlements, report, entry, parsed = _counts([]), [], unreadable, None, 0
            rebuilt += 1
        elif is_windowed:
            current, settlements, report, entry, parsed = _project(
                source, payload, None, generator, build_entry=False, full_sha256=full_sha256,
            )
            report = {**report, "windowed": True, "mode": "windowed"}
            rebuilt += 1
            windowed_sources += 1
        else:
            current, settlements, report, entry, parsed = _project(
                source, payload, previous, generator,
                build_entry=(safe and persist_cache), full_sha256=full_sha256,
            )
            if previous is None:
                rebuilt += 1
                if bounded_ro:
                    report = {**report, "windowed": False, "mode": "full"}
            elif previous["offset"] == len(payload):
                reused += 1
                if bounded_ro:
                    report = {**report, "windowed": False, "mode": "reused"}
            else:
                tailed += 1
                if bounded_ro:
                    report = {**report, "windowed": False, "mode": "incremental"}
        counts = _merge(counts, current)
        targets.update(settlements)
        reports.append(report)
        replayed += parsed
        cuts.append({
            "key": key, "kind": source.kind, "logicalName": source.logical_name,
            "bytes": cut_bytes,
            "sha256": full_sha256, "status": report["status"],
        })
        if not safe:
            write_status = "unsafe_path"
        elif not persist_cache:
            write_status = "read_only"
        elif entry is None or entry is previous:
            write_status = "unchanged" if previous else "not_cacheable"
        elif not _safe(target, home):
            write_status = "unsafe_path"
        else:
            write_status = cache.write_cache(
                target, sources={key: entry},
                as_of_seq=entry["report"]["rows"] - 1, source_revision=entry["prefix"],
            )
        writes[write_status] += 1
    summary = {**observer._summary([], reports), **counts}
    settled = sum(fp in targets for report in reports for fp in report["violation_fingerprints"])
    summary["settled_contract_violations"] = settled
    summary["contract_violations"] = max(0, summary["historical_contract_violations"] - settled)
    summary["contract_healthy"] = summary["contract_violations"] == 0
    projection_cache: dict = {
        "status": ("empty" if not reports else "full_rebuild" if rebuilt == len(reports)
                   else "mixed" if rebuilt else "tail_replay" if tailed else "hit"),
        "readStatuses": dict(sorted(reads.items())), "writeStatuses": dict(sorted(writes.items())),
        "sourcesReused": reused, "sourcesTailReplayed": tailed, "sourcesRebuilt": rebuilt,
        "entriesDiscarded": discarded, "rowsReplayed": replayed,
    }
    if bounded_ro:
        projection_cache["windowed"] = windowed_sources > 0
        projection_cache["mode"] = (
            "windowed" if windowed_sources > 0
            else "incremental" if tailed > 0
            else "reused" if reused > 0 and rebuilt == 0
            else "full"
        )
    return {
        "schema": observer.SNAPSHOT_SCHEMA, "stateVersion": observer.PROJECTION_STATE_VERSION,
        "asOfSeq": sum(report["rows"] for report in reports) - 1,
        "sourceRevision": observer.value_digest(cuts),
        "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "read_only": True, "authoritative_sources_unchanged": True, "privacy": privacy,
        "summary": summary, "sources": reports,
        "projectionCache": projection_cache,
    }
