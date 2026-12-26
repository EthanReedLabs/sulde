"""Append-only, source-bound memory corrections; never engineering fact promotion."""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone

MAX_RELATIONS = 1000


def _pg(connection):
    return getattr(connection, "_sulde_target", None) is not None


def _table(connection, name):
    return "memory." + name if _pg(connection) else name


def _mark(connection):
    return "%s" if _pg(connection) else "?"


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _sha(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _scope(value, project=None):
    if value is None:
        value = {}
    if not isinstance(value, dict) or set(value) - {"project", "task_id", "version", "previous_version"}:
        raise ValueError("invalid correction scope")
    result = dict(value)
    if project is not None:
        if result.get("project", project) != project:
            raise ValueError("correction project differs from source")
        result["project"] = project
    for item in result.values():
        if not isinstance(item, str) or len(item) > 256:
            raise ValueError("invalid correction scope identity")
    return result


def _known(value):
    return isinstance(value, str) and bool(value.strip()) and value.lower() not in {"unknown", "none", "*", "unverified"}


def _complete(scope):
    return all(_known(scope.get(key)) for key in ("project", "task_id", "version"))


def _exists(connection):
    if _pg(connection):
        return connection.execute("SELECT to_regclass('memory.mem_corrections') AS relation").fetchone()["relation"] is not None
    return connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mem_corrections'").fetchone() is not None


def initialize(connection):
    """Explicit correction-write setup; readers never create tables."""
    connection.execute("CREATE TABLE IF NOT EXISTS " + _table(connection, "mem_corrections") + "("
        "relation_sha256 text PRIMARY KEY,previous_entry_id bigint NOT NULL,replacement_entry_id bigint NOT NULL,"
        "previous_sha256 text NOT NULL,replacement_sha256 text NOT NULL,relation text NOT NULL,"
        "project text NOT NULL,task_id text NOT NULL,version text NOT NULL,scope_json text NOT NULL,"
        "evidence_quote text NOT NULL,status text NOT NULL,reason text NOT NULL,created_at text NOT NULL)")
    connection.execute("CREATE INDEX IF NOT EXISTS mem_corrections_scope ON " + _table(connection, "mem_corrections") +
                       "(project,task_id,version,previous_entry_id)")


def _entry(connection, identity):
    mark = _mark(connection)
    row = connection.execute("SELECT e.*,s.source_json FROM " + _table(connection, "mem_entries") +
        " e LEFT JOIN " + _table(connection, "mem_entry_sources") + " s ON s.entry_id=e.id WHERE e.id=" + mark,
        (identity,)).fetchone()
    if row is None:
        raise ValueError("correction source entry is missing")
    result = dict(row)
    try:
        parsed = json.loads(row["source_json"]) if row["source_json"] else {}
        result["source"] = parsed if isinstance(parsed, dict) else {}
    except (ValueError, TypeError):
        result["source"] = {}
    return result


def _source_valid(entry):
    source = entry["source"]
    content_sha = _sha(entry["content"])
    if source.get("stored_sha256"):
        return source["stored_sha256"] == content_sha
    return source.get("truncated") is False and source.get("sha256") == content_sha


def _eligibility(previous, replacement, scope, quote):
    if not _source_valid(previous) or not _source_valid(replacement):
        return "declared", "source_integrity_unavailable"
    if any(entry["source"].get("truncated") is not False for entry in (previous, replacement)):
        return "declared", "complete_source_readback_unavailable"
    if not _complete(scope):
        return "declared", "task_version_scope_unavailable"
    for entry, version in ((previous, scope.get("previous_version", scope["version"])), (replacement, scope["version"])):
        source_scope = entry["source"].get("scope", {})
        if not isinstance(source_scope, dict) or any(source_scope.get(key) != expected for key, expected in (
            ("project", scope["project"]), ("task_id", scope["task_id"]), ("version", version))):
            return "declared", "source_scope_unavailable_or_different"
    if replacement["role"] != "user" or replacement["source"].get("type") != "user_statement":
        return "declared", "assistant_statement_is_not_independent_evidence"
    if not quote.strip() or quote not in replacement["content"]:
        return "declared", "explicit_correction_quote_unavailable"
    # A typed relation is a scoped user declaration, not verified engineering truth.
    return "source_bound_user_declaration", ""


def _relation_value(previous, replacement, relation, scope, quote, status, reason):
    return {"previous_entry_id": int(previous["id"]), "replacement_entry_id": int(replacement["id"]),
        "previous_sha256": previous["source"].get("sha256") or "unknown",
        "replacement_sha256": replacement["source"].get("sha256"), "relation": relation,
        "scope": scope, "evidence_quote": quote, "status": status, "reason": reason,
        "previous_source_meta_sha256": _sha(_canonical(previous["source"])),
        "replacement_source_meta_sha256": _sha(_canonical(replacement["source"]))}


def register_correction(connection, previous_entry_id, replacement_entry_id, source_sha256,
                        relation="supersedes", scope=None, *, evidence_quote=""):
    """Bind the caller's explicit semantic declaration, not judge language truth."""
    if (type(previous_entry_id) is not int or type(replacement_entry_id) is not int
            or min(previous_entry_id, replacement_entry_id) < 1 or previous_entry_id == replacement_entry_id):
        raise ValueError("correction requires two distinct source entry identities")
    if relation not in {"supersedes", "retracts"} or not isinstance(source_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", source_sha256):
        raise ValueError("invalid correction relation or source digest")
    if not isinstance(evidence_quote, str) or len(evidence_quote) > 2000:
        raise ValueError("correction quote exceeds bound")
    active = int(connection.info.transaction_status) != 0 if _pg(connection) else connection.in_transaction
    if active:
        raise ValueError("correction registration requires an idle connection")
    with connection:
        if _pg(connection):
            connection.execute("SELECT pg_advisory_xact_lock(hashtextextended('sulde-memory-current',0))")
        else:
            connection.execute("BEGIN IMMEDIATE")
        initialize(connection)
        previous, replacement = _entry(connection, previous_entry_id), _entry(connection, replacement_entry_id)
        if previous["project"] != replacement["project"]:
            raise ValueError("correction cannot cross projects")
        scope = _scope(scope, previous["project"])
        if replacement["source"].get("sha256") != source_sha256:
            raise ValueError("correction source digest differs from captured source")
        previous_digest = previous["source"].get("sha256") or "unknown"
        status, reason = _eligibility(previous, replacement, scope, evidence_quote)
        value = _relation_value(previous, replacement, relation, scope, evidence_quote, status, reason)
        key = _sha(_canonical(value))
        mark = _mark(connection)
        cursor = connection.execute("INSERT INTO " + _table(connection, "mem_corrections") +
            "(relation_sha256,previous_entry_id,replacement_entry_id,previous_sha256,replacement_sha256,relation,"
            "project,task_id,version,scope_json,evidence_quote,status,reason,created_at) VALUES (" +
            ",".join([mark] * 14) + ") ON CONFLICT(relation_sha256) DO NOTHING",
            (key, previous_entry_id, replacement_entry_id, previous_digest, source_sha256, relation,
             scope["project"], scope.get("task_id", ""), scope.get("version", ""), _canonical(scope),
             evidence_quote, status, reason, datetime.now(timezone.utc).isoformat()))
    return {"relation_sha256": key, "status": status, "reason": reason, "replayed": cursor.rowcount == 0,
            "verified_current": False}


def read_projection(connection, entry_ids=None, *, scope=None):
    """Return private relation labels; absent/unknown scope never hides raw history."""
    if not _exists(connection):
        return {}
    mark = _mark(connection)
    query_scope = _scope(scope) if scope is not None else {}
    clauses, params = [], []
    requested_ids = None
    if entry_ids is not None:
        ids = sorted(set(entry_ids))
        if not ids:
            return {}
        if len(ids) > MAX_RELATIONS or any(type(identity) is not int or identity < 1 for identity in ids):
            raise ValueError("correction readback is bounded")
        requested_ids = set(ids)
        if not _complete(query_scope):
            clauses.append("previous_entry_id IN (" + ",".join([mark] * len(ids)) + ")")
            params.extend(ids)
    if _complete(query_scope):
        for field in ("project", "task_id", "version"):
            clauses.append(field + "=" + mark)
            params.append(query_scope[field])
    elif entry_ids is None:
        return {}
    rows = connection.execute("SELECT * FROM " + _table(connection, "mem_corrections") +
        (" WHERE " + " AND ".join(clauses) if clauses else "") + " ORDER BY relation_sha256 LIMIT " + str(MAX_RELATIONS + 1), params).fetchall()
    if len(rows) > MAX_RELATIONS:
        raise ValueError("correction scope exceeds bounded readback")
    result = {}
    for row in rows:
        item = dict(row)
        ident = int(item["previous_entry_id"])
        recorded_scope = json.loads(item["scope_json"])
        label = {"currentness": "scoped_correction_declared", "applicable": False,
            "replacement_entry_id": item["replacement_entry_id"], "relation": item["relation"],
            "scope": recorded_scope, "relation_sha256": item["relation_sha256"], "verified_current": False,
            "basis": item["status"], "reason": item["reason"]}
        try:
            previous, replacement = _entry(connection, ident), _entry(connection, item["replacement_entry_id"])
            valid = previous["source"].get("sha256") == item["previous_sha256"] and replacement["source"].get("sha256") == item["replacement_sha256"]
            valid = valid and _sha(_canonical(_relation_value(previous, replacement, item["relation"], recorded_scope,
                item["evidence_quote"], item["status"], item["reason"]))) == item["relation_sha256"]
            status, reason = _eligibility(previous, replacement, recorded_scope, item["evidence_quote"])
        except (ValueError, TypeError):
            valid, status, reason = False, "declared", "source_unavailable"
        if not valid:
            label.update(reason="source_binding_changed", basis="unverified")
        elif status != "source_bound_user_declaration" or item["status"] != "source_bound_user_declaration":
            label.update(reason=reason, basis="unverified")
        elif _complete(query_scope) and all(recorded_scope.get(field) == query_scope[field] for field in ("project", "task_id", "version")):
            label.update(currentness="superseded" if item["relation"] == "supersedes" else "retracted", applicable=True)
        result.setdefault(ident, []).append(label)
    for ident, declarations in result.items():
        # Unqualified declarations cannot obscure a later source-bound relation.
        preferred = [item for item in declarations if item["basis"] == "source_bound_user_declaration"] or declarations
        targets = {(_canonical(item.get("scope")), item.get("relation"), item.get("replacement_entry_id")) for item in preferred}
        if len({item[0] for item in targets}) > 1:
            result[ident] = {"currentness": "multiple_scoped_corrections", "applicable": False,
                             "verified_current": False, "basis": "scoped_declarations"}
        elif len(targets) > 1:
            # Conflicting declarations are not resolved by recency or row order.
            result[ident] = {"currentness": "conflicting_corrections", "applicable": False,
                             "verified_current": False, "basis": "unresolved"}
        else:
            result[ident] = preferred[0]
    # A cycle cannot establish a current replacement. Preserve both originals.
    adjacency = {identity: item.get("replacement_entry_id") for identity, item in result.items() if item.get("applicable")}
    for ident, label in result.items():
        seen, cursor = {ident}, label.get("replacement_entry_id")
        while cursor in adjacency:
            if cursor in seen:
                label.update(currentness="cyclic_corrections", applicable=False, basis="unresolved")
                break
            seen.add(cursor)
            cursor = adjacency[cursor]
    return {key: value for key, value in result.items() if requested_ids is None or key in requested_ids}


def exclusions(connection, *, scope=None):
    return {identity for identity, item in read_projection(connection, scope=scope).items()
            if item.get("applicable") and item.get("currentness") in {"superseded", "retracted"}}
