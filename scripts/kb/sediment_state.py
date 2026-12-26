"""Source-bound qualification results and model-call budgets in the memory store.

Constructing/reading State never initializes schema. Explicit reserve/record
writes may initialize it. No provider, model, timer or business veto lives here.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import runpy
import sqlite3
import time
from typing import Any
import uuid


try:
    from sulde.loader import load_module as _load_module, load_runtime_module as _load_runtime_module
except ImportError:
    import sulde_paths as _bootstrap  # noqa: F401
    from sulde.loader import load_module as _load_module, load_runtime_module as _load_runtime_module

_runtime = _load_module(Path(__file__).with_name("distill_state.py"), name="distill_state")
Store, StateError = _runtime.Store, _runtime.StateError
RULE_VERSION = "qualification-v1"
GENERATOR_VERSION = "1"
MAX_ATTEMPTS, WAKE_LIMIT, DAY_LIMIT = 3, 5, 20
LEASE_SECONDS = 720
TERMINAL = {"qualified", "needs_evidence", "needs_context", "semantic_conflict", "privacy_review",
            "project_only", "low_increment", "not_useful", "host_denied", "budget_exhausted"}


def canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def publication_policy(home: Path):
    """Parse the worker opt-in without initializing state or selecting a model."""
    path = home / "auto-sediment-policy.json"
    if path.is_symlink():
        raise StateError("scheduled publication policy must be regular data")
    if not path.exists():
        return None
    if not path.is_file() or path.stat().st_size > 8192:
        raise StateError("scheduled publication policy must be bounded regular data")
    try:
        policy = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as error:
        raise StateError("invalid scheduled publication policy") from error
    fields = {"schema", "enabled", "backend", "store_id", "routing_epoch", "max_candidates"}
    if (not isinstance(policy, dict) or set(policy) - fields
            or policy.get("schema") != "sulde-scheduled-publication-v1"
            or type(policy.get("enabled")) is not bool):
        raise StateError("invalid scheduled publication policy schema")
    if not policy["enabled"]:
        return None
    if type(policy.get("max_candidates")) is not int or not 1 <= policy["max_candidates"] <= 5:
        raise StateError("scheduled publication batch must be between 1 and 5")
    if type(policy.get("routing_epoch")) is not int:
        raise StateError("invalid scheduled publication target identity")
    return policy


def _now(value: float | None) -> float:
    value = time.time() if value is None else value
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise StateError("invalid qualification clock")
    return float(value)


def identity(candidate_digest: str, source_digest: str, *, rule_version=RULE_VERSION,
             generator_version=GENERATOR_VERSION) -> dict:
    if any(not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)
           for value in (candidate_digest, source_digest)):
        raise StateError("qualification requires exact candidate/source SHA256")
    if any(not isinstance(value, str) or not 1 <= len(value) <= 128 or "\0" in value
           for value in (rule_version, generator_version)):
        raise StateError("invalid qualification versions")
    value = {"candidate_sha256": candidate_digest, "source_sha256": source_digest,
             "rule_version": rule_version, "generator_version": generator_version}
    return {"key": digest(value), **value}


class State:
    def __init__(self, home: Path, *, initialize=False, target=None):
        self.store = Store(home, initialize=False, target=target)
        self.prefix = self.store.prefix
        if initialize:
            self.ensure()

    def initialize_on(self, connection):
        connection.execute(f"""CREATE TABLE IF NOT EXISTS {self.prefix}qualifications(
            qualification_key TEXT PRIMARY KEY,candidate_sha256 TEXT NOT NULL,source_sha256 TEXT NOT NULL,
            rule_version TEXT NOT NULL,generator_version TEXT NOT NULL,status TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,retry_after DOUBLE PRECISION NOT NULL DEFAULT 0,
            lease_token TEXT,lease_until DOUBLE PRECISION NOT NULL DEFAULT 0,last_call_id TEXT,
            result_json TEXT,created_at DOUBLE PRECISION NOT NULL,updated_at DOUBLE PRECISION NOT NULL,
            UNIQUE(candidate_sha256,source_sha256,rule_version,generator_version))""")
        connection.execute(f"""CREATE TABLE IF NOT EXISTS {self.prefix}qualification_budget(
            budget_key TEXT PRIMARY KEY,calls INTEGER NOT NULL,detail_json TEXT NOT NULL DEFAULT '{{}}',
            updated_at DOUBLE PRECISION NOT NULL)""")

    def _lock(self, connection):
        if self.store.pg:
            connection.execute("SELECT pg_advisory_xact_lock(713047183)")

    def _missing(self, error):
        return (getattr(error, "sqlstate", None) in {"42P01", "3F000"} if self.store.pg else
                isinstance(error, sqlite3.OperationalError) and "no such table" in str(error))

    def ensure(self):
        path = self.store.home / "memory.db"
        if not self.store.pg and not os.path.lexists(path):
            # First explicit processing write may initialize the existing memory
            # domain. Discovery alone never creates an empty stand-in database.
            self.store.home.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(path)
            try:
                _load_runtime_module("tools/kb-index/memory.py", name="memory").create_schema(connection)
                connection.commit()
            finally:
                connection.close()
        connection = self.store.connect(readonly=True)
        try:
            for table in ("qualifications", "qualification_budget"):
                connection.execute(f"SELECT 1 FROM {self.prefix}{table} LIMIT 0")
            return
        except Exception as error:
            if not self._missing(error):
                raise
        finally:
            connection.close()
        with self.store.write() as connection:
            self._lock(connection)
            self.initialize_on(connection)

    def _row(self, connection, key):
        row = connection.execute(self.store.sql(
            f"SELECT * FROM {self.prefix}qualifications WHERE qualification_key=?"), (key,)).fetchone()
        if row:
            actual = identity(row["candidate_sha256"], row["source_sha256"], rule_version=row["rule_version"], generator_version=row["generator_version"])
            if actual["key"] != row["qualification_key"]:
                raise StateError("qualification identity digest mismatch")
        return row

    @staticmethod
    def _eligibility(row, now):
        if row is None:
            return True, "new", 0.0
        if type(row["attempts"]) is not int or not 0 <= row["attempts"] <= MAX_ATTEMPTS:
            raise StateError("invalid qualification attempt count")
        for column in ("retry_after", "lease_until"):
            if type(row[column]) not in (int, float) or not math.isfinite(row[column]) or row[column] < 0:
                raise StateError("invalid qualification timing")
        if row["status"] in TERMINAL:
            return False, "unchanged_" + row["status"], 0.0
        if int(row["attempts"]) >= MAX_ATTEMPTS:
            return False, "attempt_limit", float(row["retry_after"])
        if row["status"] == "processing":
            retry = float(row["lease_until"]) + (300 if int(row["attempts"]) == 1 else 1800)
            return now >= retry, "expired_unknown_retry" if now >= retry else "active_or_unknown_call", retry
        if row["status"] == "processing_failed":
            retry = float(row["retry_after"])
            return now >= retry, "retry_due" if now >= retry else "retry_not_due", retry
        raise StateError("unknown qualification status")

    def due(self, candidate_digest, source_digest, *, rule_version=RULE_VERSION,
            generator_version=GENERATOR_VERSION, now=None):
        bound = identity(candidate_digest, source_digest, rule_version=rule_version, generator_version=generator_version)
        now = _now(now)
        if not self.store.pg and not os.path.lexists(self.store.home / "memory.db"):
            return {**bound, "due": True, "reason": "new", "retry_after": 0,
                    "status": "new", "attempts": 0, "result": None}
        connection = self.store.connect(readonly=True)
        try:
            try:
                row = self._row(connection, bound["key"])
            except Exception as error:
                if not self._missing(error):
                    raise
                row = None
            due, reason, retry = self._eligibility(row, now)
            return {**bound, "due": due, "reason": reason, "retry_after": retry,
                    "status": row["status"] if row else "new", "attempts": int(row["attempts"]) if row else 0,
                    "result": json.loads(row["result_json"]) if row and row["result_json"] else None}
        finally:
            connection.close()

    def _budget(self, connection, key):
        row = connection.execute(self.store.sql(
            f"SELECT calls FROM {self.prefix}qualification_budget WHERE budget_key=?"), (key,)).fetchone()
        if row and (type(row["calls"]) is not int or row["calls"] < 0):
            raise StateError("invalid persisted model-call budget")
        return row["calls"] if row else 0

    def reserve_call(self, candidate_digest, source_digest, *, wake_id, rule_version=RULE_VERSION,
                     generator_version=GENERATOR_VERSION, now=None, lease_seconds=LEASE_SECONDS):
        if not isinstance(wake_id, str) or not 1 <= len(wake_id) <= 256 or "\0" in wake_id:
            raise StateError("invalid wake identity")
        if type(lease_seconds) not in (int, float) or not 1 <= lease_seconds <= 86400:
            raise StateError("invalid qualification lease")
        now = _now(now)
        bound = identity(candidate_digest, source_digest, rule_version=rule_version, generator_version=generator_version)
        day = "day:" + datetime.fromtimestamp(now, timezone.utc).strftime("%Y%m%d")
        wake = "wake:" + hashlib.sha256(wake_id.encode("utf-8")).hexdigest()
        self.ensure()
        with self.store.write() as connection:
            self._lock(connection)
            row = self._row(connection, bound["key"])
            due, reason, retry = self._eligibility(row, now)
            if not due:
                return {**bound, "reserved": False, "reason": reason, "retry_after": retry}
            for key, limit, label in ((wake, WAKE_LIMIT, "wake"), (day, DAY_LIMIT, "day")):
                if self._budget(connection, key) >= limit:
                    return {**bound, "reserved": False, "reason": label + "_budget_exhausted"}
            attempt = int(row["attempts"]) + 1 if row else 1
            token = uuid.uuid4().hex
            connection.execute(self.store.sql(f"INSERT INTO {self.prefix}qualifications "
                "(qualification_key,candidate_sha256,source_sha256,rule_version,generator_version,status,attempts,"
                "retry_after,lease_token,lease_until,last_call_id,created_at,updated_at) "
                "VALUES (?,?,?,?,?,'processing',?,0,?,?,?,?,?) ON CONFLICT(qualification_key) DO UPDATE SET "
                "status='processing',attempts=excluded.attempts,retry_after=0,lease_token=excluded.lease_token,"
                "lease_until=excluded.lease_until,last_call_id=excluded.last_call_id,result_json=NULL,updated_at=excluded.updated_at"),
                (bound["key"], candidate_digest, source_digest, rule_version, generator_version,
                 attempt, token, now + lease_seconds, token, now, now))
            for key in (wake, day):
                connection.execute(self.store.sql(f"INSERT INTO {self.prefix}qualification_budget(budget_key,calls,updated_at) "
                    "VALUES (?,1,?) ON CONFLICT(budget_key) DO UPDATE SET calls=qualification_budget.calls+1,updated_at=excluded.updated_at"), (key, now))
            call = {"qualification_key": bound["key"], "day": day, "wake": wake,
                    "attempt": attempt, "status": "started_unknown"}
            connection.execute(self.store.sql(f"INSERT INTO {self.prefix}qualification_budget VALUES (?,1,?,?)"),
                               ("call:" + token, canonical(call), now))
            return {**bound, "reserved": True, "token": token, "call_id": token, "attempt": attempt,
                    "lease_until": now + lease_seconds, "day_calls": self._budget(connection, day),
                    "wake_calls": self._budget(connection, wake)}

    def finish(self, reservation, status, *, result=None, failure_kind=None, now=None):
        if isinstance(result, dict) and "publication" in result:
            raise StateError("publication readback pointer must be recorded separately")
        if failure_kind is None and isinstance(result, dict):
            failure_kind = result.get("failure_kind")
            if failure_kind is None and isinstance(result.get("qualification"), dict):
                failure_kind = result["qualification"].get("failure_kind")
        if status == "processing_failed" and failure_kind in {"host_denied", "budget_exhausted"}:
            status = failure_kind
        if status not in TERMINAL | {"processing_failed"}:
            raise StateError("invalid qualification result status")
        serialized = canonical(result)
        if len(serialized.encode("utf-8")) > 1_048_576:
            raise StateError("qualification result exceeds bounded storage")
        now = _now(now)
        key, token = reservation["key"], reservation["token"]
        with self.store.write() as connection:
            self._lock(connection)
            row = self._row(connection, key)
            if row and row["last_call_id"] == token and row["status"] == status:
                previous = json.loads(row["result_json"]) if row["result_json"] else None
                if isinstance(previous, dict):
                    previous = {key: value for key, value in previous.items() if key != "publication"}
                if canonical(previous) == serialized:
                    return {"finished": True, "already_finished": True, "status": status}
            if not row or row["status"] != "processing" or row["lease_token"] != token or float(row["lease_until"]) <= now:
                raise StateError("stale qualification lease")
            retry = now + (300 if int(row["attempts"]) == 1 else 1800) if status == "processing_failed" and int(row["attempts"]) < MAX_ATTEMPTS else 0
            changed = connection.execute(self.store.sql(f"UPDATE {self.prefix}qualifications SET status=?,retry_after=?,result_json=?,"
                "lease_token=NULL,lease_until=0,updated_at=? WHERE qualification_key=? AND lease_token=? AND status='processing' AND lease_until>?"),
                (status, retry, serialized, now, key, token, now))
            if changed.rowcount != 1:
                raise StateError("qualification result CAS conflict")
            call_key = "call:" + token
            call = connection.execute(self.store.sql(f"SELECT detail_json FROM {self.prefix}qualification_budget WHERE budget_key=?"), (call_key,)).fetchone()
            detail = {**json.loads(call["detail_json"]), "status": status, "result_sha256": hashlib.sha256(serialized.encode()).hexdigest()}
            connection.execute(self.store.sql(f"UPDATE {self.prefix}qualification_budget SET detail_json=?,updated_at=? WHERE budget_key=?"),
                               (canonical(detail), now, call_key))
            return {"finished": True, "already_finished": False, "status": status, "retry_after": retry}

    def note_publication(self, candidate_digest, source_digest, *, op_key, qualification_sha256,
                         rule_version=RULE_VERSION, generator_version=GENERATOR_VERSION, now=None):
        """Bind a readback locator, never a publication-success assertion.

        The consumer independently verifies operation/history before calling and
        again when recovering from this pointer. No credential or authority is
        inherited from the existence of this row.
        """
        if not isinstance(op_key, str) or not 1 <= len(op_key) <= 128 or "\0" in op_key:
            raise StateError("invalid publication operation identity")
        if not isinstance(qualification_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", qualification_sha256):
            raise StateError("publication requires exact qualification SHA256")
        bound = identity(candidate_digest, source_digest, rule_version=rule_version, generator_version=generator_version)
        now = _now(now)
        with self.store.write() as connection:
            self._lock(connection)
            row = self._row(connection, bound["key"])
            if not row or row["status"] != "qualified" or not row["result_json"]:
                raise StateError("publication pointer requires a qualified result")
            result = json.loads(row["result_json"])
            qualification = result.get("qualification") if isinstance(result, dict) else None
            if not isinstance(qualification, dict) or qualification.get("qualification_sha256") != qualification_sha256:
                raise StateError("publication qualification digest mismatch")
            pointer = {"op_key": op_key}
            previous = result.get("publication")
            if previous is not None:
                if previous != pointer:
                    raise StateError("publication operation pointer conflict")
                return {"noted": True, "already_noted": True, "op_key": op_key, "publication_verified": False}
            changed = connection.execute(self.store.sql(f"UPDATE {self.prefix}qualifications SET result_json=?,updated_at=? "
                "WHERE qualification_key=? AND status='qualified' AND result_json=?"),
                (canonical({**result, "publication": pointer}), now, bound["key"], row["result_json"]))
            if changed.rowcount != 1:
                raise StateError("publication pointer CAS conflict")
            return {"noted": True, "already_noted": False, "op_key": op_key, "publication_verified": False}

    def record(self, candidate_digest, source_digest, status, *, result=None, rule_version=RULE_VERSION,
               generator_version=GENERATOR_VERSION, now=None):
        if status not in TERMINAL - {"qualified", "host_denied", "budget_exhausted"}:
            raise StateError("mechanical cache cannot assert qualified or provider outcome")
        bound = identity(candidate_digest, source_digest, rule_version=rule_version, generator_version=generator_version)
        now, serialized = _now(now), canonical(result)
        if len(serialized.encode("utf-8")) > 1_048_576:
            raise StateError("qualification result exceeds bounded storage")
        self.ensure()
        with self.store.write() as connection:
            self._lock(connection)
            changed = connection.execute(self.store.sql(f"INSERT INTO {self.prefix}qualifications "
                "(qualification_key,candidate_sha256,source_sha256,rule_version,generator_version,status,result_json,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(qualification_key) DO NOTHING"),
                (bound["key"], candidate_digest, source_digest, rule_version, generator_version, status, serialized, now, now))
            return {**bound, "recorded": changed.rowcount == 1}
