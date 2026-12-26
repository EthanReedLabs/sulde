"""Recoverable Task Scheduler participant bound to a durable parent journal.

There is deliberately no implicit native backend/default or installer
activation here. A backend must compare the complete expected inventory before
one effect, acknowledge that effect, and expose an independent observation.
Task Scheduler has no assumed atomic compare-and-swap: connecting a native
backend also requires the deployment fence and runner-generation contract.

XML and enabled state live in the sealed parent descriptor, never in a lock
directory that cleanup deletes. Intent or matching readback alone cannot prove
ownership of an effect. An interrupted unacknowledged effect remains unknown.
The caller holds the outer deployment lock; this participant additionally locks
its own durable receipt store to prevent duplicate consumers of the same plan.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import xml.etree.ElementTree as ET

import install_transaction_journal as journal
import windows_scheduler as scheduler

SCHEMA = "sulde-windows-scheduler-transaction-v1"
ACK_SCHEMA = "sulde-windows-scheduler-effect-ack-v1"
STORE_NAME = "windows-scheduler"
FLOW_SCHEMA = "sulde-windows-scheduler-flow-v1"
_PHASES = {"quiesce": "scheduler_quiesce_started", "reconcile": "scheduler_reconcile_started",
           "activate": "scheduler_activate_started"}
Error = scheduler.SchedulerError
_KINDS = ("started", "ack", "verified", "rejected", "restore-started", "restore-ack", "restored")


class NoMutation(Error):
    """Backend guarantees it rejected BEFORE attempting any scheduler effect.

    Native API failures, timeouts and lost replies must never use this class.
    """


def _bytes(value):
    return (json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":")) + "\n").encode()


def _sha(value):
    return hashlib.sha256(_bytes(value)).hexdigest()


def prepare(before, after, *, generation):
    """Seal caller-validated XML; does not validate runtime/executable authority."""
    before = scheduler.validate_snapshot(before)
    after = scheduler.validate_snapshot(after)
    if not isinstance(generation, str) or not re.fullmatch(r"[^:\s]+:[0-9a-f]{64}", generation):
        raise Error("Windows scheduler generation is invalid")
    for state in (before, after):
        scheduler.reconciliation_plan(state)  # reject active/unknown actors
        if any(row["state"] != ("Ready" if row["enabled"] else "Disabled") for row in state["tasks"]):
            raise Error("Windows scheduler state differs from enabled flag")
    if {row["name"] for row in after["tasks"]} != set(scheduler.DESIRED_LABELS):
        raise Error("Windows scheduler desired inventory is incomplete")
    old = {row["name"]: row for row in before["tasks"]}
    for row in after["tasks"]:
        if row["enabled"] != old.get(row["name"], {}).get("enabled", False):
            raise Error("Windows scheduler enabled state must be preserved; new tasks stay disabled")
    value = {"schema": SCHEMA, "generation": generation, "before": before, "after": after,
             "termination_authority": False, "new_task_activation_authority": False}
    return {**value, "plan_sha256": _sha(value)}


def validate(plan):
    if type(plan) is not dict or set(plan) != {
            "schema", "generation", "before", "after", "termination_authority",
            "new_task_activation_authority", "plan_sha256"}:
        raise Error("Windows scheduler transaction plan fields differ")
    checked = prepare(plan["before"], plan["after"], generation=plan["generation"])
    if plan != checked or type(plan["termination_authority"]) is not bool or type(plan["new_task_activation_authority"]) is not bool:
        raise Error("Windows scheduler transaction plan digest or policy differs")
    return checked


def _disabled(snapshot):
    # Match native producer bytes without relying on its earlier process-global
    # namespace registration: recovery may run in a fresh Python interpreter.
    ET.register_namespace("", "http://schemas.microsoft.com/windows/2004/02/mit/task")
    rows = []
    for row in snapshot["tasks"]:
        if row["enabled"]:
            parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True, insert_pis=True))
            root = ET.fromstring(row["xml"], parser=parser)
            enabled = root.find("{http://schemas.microsoft.com/windows/2004/02/mit/task}Settings/"
                                "{http://schemas.microsoft.com/windows/2004/02/mit/task}Enabled")
            if enabled is None:
                raise Error("Windows scheduler quiescence requires an explicit Enabled setting")
            enabled.text = "false"
            row = {**row, "enabled": False, "state": "Disabled", "xml": ET.tostring(root, encoding="unicode")}
        rows.append(row)
    return scheduler.snapshot(rows)


def prepare_flow(before, after, *, generation):
    """Seal disable/install-disabled/restore-preference plans before any effect.

    Only the original enabled preferences can be restored. All intermediate
    snapshots are derived, never caller-selected permission to enable a task.
    """
    checked = prepare(before, after, generation=generation)
    value = {"schema": FLOW_SCHEMA, "generation": generation,
             "before": checked["before"], "after": checked["after"],
             "quiesced": _disabled(checked["before"]), "suspended": _disabled(checked["after"])}
    return {**value, "flow_sha256": _sha(value)}


def validate_flow(flow):
    if type(flow) is not dict or set(flow) != {
            "schema", "generation", "before", "after", "quiesced", "suspended", "flow_sha256"}:
        raise Error("Windows scheduler flow fields differ")
    checked = prepare_flow(flow["before"], flow["after"], generation=flow["generation"])
    if flow != checked:
        raise Error("Windows scheduler flow digest or intermediate state differs")
    return checked


def forward_phase(component=None):
    if component is None:
        return "scheduler_reconcile_started"
    if component not in _PHASES:
        raise Error("Windows scheduler component is invalid")
    return _PHASES[component]


def plan_for(expected, component=None):
    if component is None:
        return validate(expected.get("windows_scheduler"))
    forward_phase(component)
    flow = validate_flow(expected.get("windows_scheduler_flow"))
    before, after = {"quiesce": ("before", "quiesced"), "reconcile": ("quiesced", "suspended"),
                     "activate": ("suspended", "after")}[component]
    value = {"schema": "sulde-windows-scheduler-component-v1", "component": component,
             "flow_sha256": flow["flow_sha256"], "generation": flow["generation"],
             "before": flow[before], "after": flow[after],
             "termination_authority": False, "new_task_activation_authority": False}
    return {**value, "plan_sha256": _sha(value)}


def _operations(plan):
    before = {row["name"]: row for row in plan["before"]["tasks"]}
    after = {row["name"]: row for row in plan["after"]["tasks"]}
    operations = []
    for name in sorted(set(before) | set(after)):
        if before.get(name) == after.get(name):
            continue
        value = {"schema": "sulde-windows-scheduler-operation-v1", "plan_sha256": plan["plan_sha256"],
                 "index": len(operations), "name": name, "direction": "forward",
                 "before": before.get(name), "after": after.get(name)}
        operations.append({**value, "operation_sha256": _sha(value)})
    return operations


def _reverse(operation):
    value = {key: value for key, value in operation.items() if key != "operation_sha256"}
    value.update(direction="restore", before=operation["after"], after=operation["before"])
    return {**value, "operation_sha256": _sha(value)}


def _checkpoint(plan, operations, count):
    rows = {row["name"]: row for row in plan["before"]["tasks"]}
    for operation in operations[:count]:
        rows.pop(operation["name"], None)
        if operation["after"] is not None:
            rows[operation["name"]] = operation["after"]
    return scheduler.snapshot(list(rows.values()))


def _bind(transaction, phase, component=None):
    # Re-open the actual active descriptor, snapshot and parent hash chain;
    # a caller-supplied dict or detached historical journal grants no writes.
    try:
        active = journal.load_active_transaction(transaction.recovery_root)
    except (journal.JournalError, OSError) as error:
        raise Error("Windows scheduler parent journal is invalid") from error
    if (active is None or isinstance(active, journal.ReverseTransaction)
            or active.transaction_id != transaction.transaction_id
            or active.descriptor_sha256 != transaction.descriptor_sha256
            or active.descriptor != transaction.descriptor):
        raise Error("Windows scheduler requires the exact active parent transaction")
    if active.stage != phase:
        raise Error("Windows scheduler parent phase does not authorize this participant")
    expected = active.descriptor["expected_postconditions"]
    plan = plan_for(expected, component)
    if component is not None and phase != "rollback_started":
        prerequisite = {"quiesce": "prepared", "reconcile": "scheduler_quiesced",
                        "activate": "scheduler_reconciled"}[component]
        if prerequisite not in {record["stage"] for record in active.read_records()}:
            raise Error("Windows scheduler prerequisite is missing: " + prerequisite)
    if (expected.get("provider") != "codex" or expected.get("platform") != "windows"
            or plan["generation"] != active.descriptor["new_generation"]
            or expected.get("generation") != plan["generation"]):
        raise Error("Windows scheduler parent generation/platform binding differs")
    return active, plan


class _Store:
    def __init__(self, transaction, plan, component=None):
        self.transaction = transaction
        self.plan = plan
        self.path = transaction.transaction_root / (STORE_NAME if component is None else STORE_NAME + "-" + component)
        self.parent = None
        self.fd = -1
        self.locked = False

    def __enter__(self):
        try:
            if os.name == "nt":
                import windows_secure_store as native
                self.parent = native.ensure_private_directory(self.path)
                self.fd = self.parent.open("writer.lock", os.O_RDWR | os.O_CREAT)
                native.lock(self.fd, blocking=False)
                self.locked = True
                self.parent.validate_leaf(self.fd, "writer.lock")
            else:
                import fcntl
                journal._ensure_directory(self.path)
                self.fd = os.open(self.path / "writer.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
                journal._validate_metadata(self.path / "writer.lock", directory=False)
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.locked = True
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *_args):
        try:
            if self.locked:
                if os.name == "nt":
                    import windows_secure_store as native
                    native.unlock(self.fd)
                else:
                    import fcntl
                    fcntl.flock(self.fd, fcntl.LOCK_UN)
        finally:
            try:
                if self.fd >= 0:
                    os.close(self.fd)
            finally:
                if self.parent is not None:
                    self.parent.close()

    def _payload(self, kind, operation):
        value = {"schema": "sulde-windows-scheduler-receipt-v1", "kind": kind,
                 "transaction_id": self.transaction.transaction_id,
                 "descriptor_sha256": self.transaction.descriptor_sha256,
                 "plan_sha256": self.plan["plan_sha256"],
                 "operation_sha256": operation["operation_sha256"] if operation is not None else None}
        return _bytes(value)

    @staticmethod
    def name(kind, operation):
        return (f'{operation["index"]:04d}-' if operation is not None else "") + kind + ".json"

    def read(self, name):
        if self.parent is None:
            return journal._read_secure(self.path / name)
        fd = self.parent.open(name, os.O_RDONLY)
        try:
            raw = os.read(fd, 8193)
            if len(raw) > 8192:
                raise Error("Windows scheduler receipt exceeds bound")
            self.parent.validate_leaf(fd, name)
            return raw
        finally:
            os.close(fd)

    def put(self, kind, operation=None):
        name = self.name(kind, operation)
        raw = self._payload(kind, operation)
        if self.parent is not None:
            self.parent.publish(name, raw)  # never replace an earlier fact
            self.parent.validate_leaf(self.fd, "writer.lock")
        else:
            fd, temporary_name = tempfile.mkstemp(prefix=".publish-", dir=self.path)
            temporary = Path(temporary_name)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.link(temporary, self.path / name, follow_symlinks=False)
            finally:
                temporary.unlink()
            journal._fsync_directory(self.path)
        if self.read(name) != raw:
            raise Error("Windows scheduler receipt readback differs")

    def history(self, operations):
        allowed = {"applied.json": self._payload("applied", None),
                   "restored.json": self._payload("restored", None)}
        for operation in operations:
            for kind in _KINDS:
                bound = _reverse(operation) if kind.startswith("restore") else operation
                allowed[self.name(kind, bound)] = self._payload(kind, bound)
        names = set()
        for path in self.path.iterdir():
            if path.name == "writer.lock":
                continue
            if path.name not in allowed or self.read(path.name) != allowed[path.name]:
                raise Error("Windows scheduler receipt bytes or identity are invalid")
            names.add(path.name)
        for index, operation in enumerate(operations):
            present = {kind for kind in _KINDS if self.name(kind, operation) in names}
            if present and ("started" not in present or
                    (index and self.name("verified", operations[index - 1]) not in names)):
                raise Error("Windows scheduler receipt prefix is invalid")
            if (("ack" in present and "rejected" in present)
                    or ((present & {"verified", "restore-started", "restore-ack", "restored"}) and "ack" not in present)
                    or ((present & {"restore-ack", "restored"}) and "restore-started" not in present)):
                raise Error("Windows scheduler receipt transition is invalid")
        if "applied.json" in names and any(self.name("verified", op) not in names for op in operations):
            raise Error("Windows scheduler applied receipt lacks verified effects")
        return names


@contextmanager
def _bound_store(transaction, phase, component=None):
    transaction, plan = _bind(transaction, phase, component)
    try:
        with _Store(transaction, plan, component) as store:
            _bind(transaction, phase, component)  # parent could have changed while opening
            yield transaction, plan, store
    except (OSError, journal.JournalError) as error:
        raise Error("Windows scheduler durable receipt store unavailable") from error


def _ack(reply, operation):
    if (type(reply) is not dict or any(type(key) is not str or type(value) is not str for key, value in reply.items())
            or reply != {"schema": ACK_SCHEMA, "operation_sha256": operation["operation_sha256"]}):
        raise Error("Windows scheduler effect acknowledgement is invalid; ownership unknown")


def _result(status, transaction, plan):
    return {"status": status, "transaction_id": transaction.transaction_id,
            "plan_sha256": plan["plan_sha256"], "execution_authorized": False,
            "operational_ready": False, "scope": "scheduler_tasks_only"}


def apply(transaction, *, backend, failpoint=None, component=None):
    """Apply a sealed plan once; acknowledged prefixes can only be verified.

    Caller owns the parent phase advancement and deployment fence. No implicit
    retries or compensation are performed for an unknown backend outcome.
    """
    fail = failpoint or (lambda _point: None)
    phase = forward_phase(component)
    with _bound_store(transaction, phase, component) as (transaction, plan, store):
        operations = _operations(plan)
        history = store.history(operations)
        if "restored.json" in history or any("-restore" in name for name in history):
            raise Error("Windows scheduler rollback evidence forbids forward replay")
        if "applied.json" in history:
            scheduler.verify_prestate(plan["after"], backend.observe())
            _bind(transaction, phase, component)
            return _result("tasks_verified", transaction, plan)
        for index, operation in enumerate(operations):
            if store.name("verified", operation) in history:
                continue
            if store.name("ack", operation) not in history:
                if store.name("rejected", operation) in history:
                    raise NoMutation("Windows scheduler effect was rejected; only rollback is available")
                if store.name("started", operation) in history:
                    raise Error("Windows scheduler effect ownership is unknown; do not retry")
                scheduler.verify_prestate(_checkpoint(plan, operations, index), backend.observe())
                _bind(transaction, phase, component)
                store.put("started", operation)
                fail(f"operation.{index}.before_effect")
                try:
                    reply = backend.replace(expected=_checkpoint(plan, operations, index), operation=operation)
                except NoMutation:
                    store.put("rejected", operation)
                    raise
                fail(f"operation.{index}.after_effect")
                _ack(reply, operation)
                store.put("ack", operation)
                fail(f"operation.{index}.after_ack")
            scheduler.verify_prestate(_checkpoint(plan, operations, index + 1), backend.observe())
            store.put("verified", operation)
            fail(f"operation.{index}.after_verified")
        scheduler.verify_prestate(plan["after"], backend.observe())
        _bind(transaction, phase, component)
        store.put("applied")
        return _result("tasks_verified", transaction, plan)


def restore(transaction, *, backend, failpoint=None, component=None):
    """Restore only acknowledged effects while exact current state still agrees.

    A lost compensation reply may be recovered by independently observing the
    old state, without re-executing that effect. A terminal replay is read-only.
    """
    fail = failpoint or (lambda _point: None)
    with _bound_store(transaction, "rollback_started", component) as (transaction, plan, store):
        operations = _operations(plan)
        history = store.history(operations)
        observed = backend.observe()
        if "restored.json" in history:
            scheduler.verify_prestate(plan["before"], observed)
            _bind(transaction, "rollback_started", component)
            return _result("tasks_restored", transaction, plan)
        if observed == plan["before"]:
            _bind(transaction, "rollback_started", component)
            store.put("restored")  # observation, not a retroactive effect claim
            return _result("tasks_restored", transaction, plan)
        for operation in operations:
            if (store.name("started", operation) in history
                    and store.name("ack", operation) not in history
                    and store.name("rejected", operation) not in history):
                raise Error("Windows scheduler effect ownership is unknown; retain recovery evidence")
        acknowledged = [op for op in operations if store.name("ack", op) in history]
        for operation in reversed(acknowledged):
            index = operation["index"]
            reverse = _reverse(operation)
            if store.name("restored", operation) in history:
                continue
            current = _checkpoint(plan, operations, index + 1)
            old = _checkpoint(plan, operations, index)
            observed = backend.observe()
            if store.name("restore-started", operation) in history:
                # Even when a reply was lost, equality only grants observation,
                # never permission to repeat a potentially completed effect.
                scheduler.verify_prestate(old, observed)
                store.put("restored", reverse)
                continue
            scheduler.verify_prestate(current, observed)
            _bind(transaction, "rollback_started", component)
            store.put("restore-started", reverse)
            fail(f"restore.{index}.before_effect")
            reply = backend.replace(expected=current, operation=reverse)
            fail(f"restore.{index}.after_effect")
            _ack(reply, reverse)
            store.put("restore-ack", reverse)
            fail(f"restore.{index}.after_ack")
            scheduler.verify_prestate(old, backend.observe())
            store.put("restored", reverse)
            fail(f"restore.{index}.after_verified")
        scheduler.verify_prestate(plan["before"], backend.observe())
        _bind(transaction, "rollback_started", component)
        store.put("restored")
        return _result("tasks_restored", transaction, plan)
