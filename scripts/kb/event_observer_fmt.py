"""Read-only formatting helpers for Sulde event_observer projections."""

from __future__ import annotations

from collections import Counter
from typing import Any, Iterable, Mapping

VALID_SOURCE_HOSTS = frozenset({"agy", "codex", "claude", "unknown"})
VALID_SESSION_TYPES = frozenset(
    {"top_level", "invoke_subagent", "swarm_worker", "codex", "claude", "unknown"}
)
_SLI_KEYS = frozenset(
    {
        "total_observations",
        "attributed_observations",
        "legacy_unattributed",
        "attribution_coverage_pct",
        "by_host",
        "by_session_type",
        "by_host_event",
    }
)


def parse_advisory_attribution(
    row: Mapping[str, Any], error_cls: type[Exception]
) -> tuple[str | None, str | None]:
    """Validate optional source_host/session_type on advisory observations."""
    source_host: str | None = None
    if "source_host" in row:
        raw_host = row["source_host"]
        if not isinstance(raw_host, str):
            raise error_cls("advisory observation source_host must be a string")
        normalized_host = raw_host.strip().lower()
        if normalized_host not in VALID_SOURCE_HOSTS:
            raise error_cls("advisory observation source_host is invalid")
        source_host = normalized_host
    session_type: str | None = None
    if "session_type" in row:
        raw_st = row["session_type"]
        if not isinstance(raw_st, str):
            raise error_cls("advisory observation session_type must be a string")
        normalized_st = raw_st.strip().lower()
        if normalized_st not in VALID_SESSION_TYPES:
            raise error_cls("advisory observation session_type is invalid")
        session_type = normalized_st
    return source_host, session_type


def empty_host_delivery_sli() -> dict[str, Any]:
    """Return an empty unified cross-host advisory delivery SLI summary."""
    return {
        "total_observations": 0,
        "attributed_observations": 0,
        "legacy_unattributed": 0,
        "attribution_coverage_pct": 0.0,
        "by_host": {},
        "by_session_type": {},
        "by_host_event": {},
    }


def host_delivery_sli(events: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Aggregate unified cross-host delivery SLI strictly over advisory.observation events."""
    total = 0
    attributed = 0
    legacy = 0
    by_host: Counter[str] = Counter()
    by_session_type: Counter[str] = Counter()
    by_host_event: dict[str, Counter[str]] = {}
    for event in events:
        if event.get("type") != "advisory.observation":
            continue
        total += 1
        attrs = event.get("attributes") if isinstance(event.get("attributes"), Mapping) else {}
        host = attrs.get("source_host")
        stype = attrs.get("session_type")
        hook_event = str(attrs.get("hook_event") or "unknown").strip()[:64] or "unknown"
        if isinstance(host, str) and host in VALID_SOURCE_HOSTS:
            attributed += 1
            by_host[host] += 1
            by_host_event.setdefault(host, Counter())[hook_event] += 1
        else:
            legacy += 1
        if isinstance(stype, str) and stype in VALID_SESSION_TYPES:
            by_session_type[stype] += 1
    return {
        "total_observations": total,
        "attributed_observations": attributed,
        "legacy_unattributed": legacy,
        "attribution_coverage_pct": round(100.0 * attributed / total, 1) if total else 0.0,
        "by_host": dict(sorted(by_host.items())),
        "by_session_type": dict(sorted(by_session_type.items())),
        "by_host_event": {h: dict(sorted(c.items())) for h, c in sorted(by_host_event.items())},
    }


def merge_host_delivery_sli(left: Mapping[str, Any], right: Mapping[str, Any]) -> dict[str, Any]:
    """Associatively merge two host_delivery_sli summaries."""
    total = int(left["total_observations"]) + int(right["total_observations"])
    attributed = int(left["attributed_observations"]) + int(right["attributed_observations"])
    legacy = int(left["legacy_unattributed"]) + int(right["legacy_unattributed"])
    by_host = dict(sorted((Counter(left["by_host"]) + Counter(right["by_host"])).items()))
    by_session_type = dict(
        sorted((Counter(left["by_session_type"]) + Counter(right["by_session_type"])).items())
    )
    merged_he: dict[str, Counter[str]] = {}
    for side in (left, right):
        for host, ev_map in side["by_host_event"].items():
            merged_he.setdefault(host, Counter()).update(ev_map)
    return {
        "total_observations": total,
        "attributed_observations": attributed,
        "legacy_unattributed": legacy,
        "attribution_coverage_pct": round(100.0 * attributed / total, 1) if total else 0.0,
        "by_host": by_host,
        "by_session_type": by_session_type,
        "by_host_event": {h: dict(sorted(c.items())) for h, c in sorted(merged_he.items())},
    }


def _nonneg_int(value: Any) -> bool:
    return type(value) is int and value >= 0


def _valid_count_map(value: Any, allowed: frozenset[str] | None = None, *, max_key_len: int = 64) -> bool:
    if not isinstance(value, dict):
        return False
    for key, count in value.items():
        if not isinstance(key, str) or not key or len(key) > max_key_len:
            return False
        if allowed is not None and key not in allowed:
            return False
        if type(count) is not int or count <= 0:
            return False
    return True


def valid_host_delivery_sli(value: Any) -> bool:
    """Strictly validate a cached host_delivery_sli object before trusting it."""
    if not isinstance(value, dict) or set(value) != _SLI_KEYS:
        return False
    total = value["total_observations"]
    attributed = value["attributed_observations"]
    legacy = value["legacy_unattributed"]
    if not (_nonneg_int(total) and _nonneg_int(attributed) and _nonneg_int(legacy)):
        return False
    if attributed + legacy != total:
        return False
    cov = value["attribution_coverage_pct"]
    expected_cov = round(100.0 * attributed / total, 1) if total else 0.0
    if isinstance(cov, bool) or not isinstance(cov, (int, float)) or cov != expected_cov:
        return False
    by_host = value["by_host"]
    by_session_type = value["by_session_type"]
    by_host_event = value["by_host_event"]
    if not _valid_count_map(by_host, VALID_SOURCE_HOSTS) or sum(by_host.values()) != attributed:
        return False
    if not _valid_count_map(by_session_type, VALID_SESSION_TYPES) or sum(by_session_type.values()) > total:
        return False
    if not isinstance(by_host_event, dict) or set(by_host_event) != set(by_host):
        return False
    for host, ev_map in by_host_event.items():
        if not _valid_count_map(ev_map) or sum(ev_map.values()) != by_host[host]:
            return False
    return True


def format_status_projection(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """Build the compact status projection consumed by sulde-status and governance."""
    summary = snapshot["summary"]
    privacy = snapshot["privacy"]
    cache = snapshot["projectionCache"]
    return {
        "event_observation_privacy_mode": privacy["mode"],
        "event_observation_privacy_healthy": privacy["policyHealthy"],
        "event_observation_enabled": privacy["observationEnabled"],
        "event_observation_export_enabled": privacy["portableExportEnabled"],
        "event_projection_state_version": snapshot["stateVersion"],
        "event_projection_as_of_seq": snapshot["asOfSeq"],
        "event_projection_source_revision": snapshot["sourceRevision"],
        "event_summary_cache_status": cache["status"],
        "event_summary_cache_reads": cache.get("readStatuses", {}),
        "event_summary_cache_writes": cache.get("writeStatuses", {}),
        "event_summary_rows_replayed": cache.get("rowsReplayed", 0),
        "event_contract_schema": summary["event_schema"],
        "event_contract_healthy": summary["contract_healthy"],
        "event_contract_violations": summary["contract_violations"],
        "event_contract_historical_violations": summary["historical_contract_violations"],
        "event_contract_settled_violations": summary["settled_contract_violations"],
        "event_invalid_rows": summary["invalid_rows"],
        "event_unsupported_rows": summary["unsupported_rows"],
        "event_sources_discovered": summary["sources_discovered"],
        "event_sources_healthy": summary["sources_healthy"],
        "event_sources_unreadable": summary["sources_unreadable"],
        "event_rows_total": summary["rows_total"],
        "event_observations_total": summary["events_total"],
        "event_correlated_total": summary["correlated_events"],
        "event_observation_latest_at": summary["latest_at"],
        "event_observations_by_domain": summary["by_domain"],
    }


def lineage_attributes(row: Mapping[str, Any]) -> dict[str, Any]:
    """Extract safe hash-only prompt/route/backend lineage attributes from a row."""
    attrs: dict[str, Any] = {}
    prompt_sha = row.get("prompt_sha256")
    if isinstance(prompt_sha, str) and len(prompt_sha) == 64:
        attrs["prompt_sha256"] = prompt_sha
    domains = row.get("route_domains")
    if isinstance(domains, list) and all(isinstance(d, str) and d for d in domains):
        attrs["route_domains"] = list(domains[:4])
    backend = row.get("backend") or row.get("backend_version")
    if isinstance(backend, str) and backend.strip():
        attrs["backend"] = backend.strip()[:64]
    if row.get("cli_internal_prompt") == "unobserved":
        attrs["cli_internal_prompt"] = "unobserved"
    return attrs


def host_capability_boundary_summary(sli: Mapping[str, Any]) -> dict[str, Any]:
    """Describe Hook-capable hosts vs AGY /swarm zero-hook host capability boundary."""
    by_host = sli.get("by_host") if isinstance(sli.get("by_host"), Mapping) else {}
    by_st = sli.get("by_session_type") if isinstance(sli.get("by_session_type"), Mapping) else {}
    hook_capable_types = ("top_level", "invoke_subagent", "codex", "claude")
    hook_capable_obs = sum(
        int(by_st[st])
        for st in hook_capable_types
        if st in by_st and type(by_st[st]) is int and by_st[st] >= 0
    )
    raw_swarm = by_st.get("swarm_worker", 0)
    swarm_obs = int(raw_swarm) if type(raw_swarm) is int and raw_swarm >= 0 else 0
    observed_hosts = sorted(k for k in by_host if isinstance(k, str) and k in VALID_SOURCE_HOSTS)
    return {
        "hook_capable_hosts": ["agy", "codex", "claude"],
        "hook_capable_session_types": list(hook_capable_types),
        "hook_capable_observations": hook_capable_obs,
        "observed_hosts": observed_hosts,
        "zero_hook_boundary_session_types": ["swarm_worker"],
        "swarm_worker_observations": swarm_obs,
        "agy_swarm_worker_boundary": {
            "zero_hook_host_boundary": True,
            "alarm_suppressed_by_host_boundary": True,
            "fallback_mode": "static_rules_and_coordinator_gate",
            "explanation": (
                "AGY /swarm worker sessions do not receive host Hook callbacks; "
                "zero Hook delivery on swarm_worker is a host architectural boundary, "
                "not a Sulde delivery failure."
            ),
        },
    }
