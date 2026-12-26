"""Windows parent-installer scheduler ordering; no independent install authority.

The parent owns snapshots, file publication and commit. This module only moves
the scheduler through sealed states, under the same active parent and lease.
"""
from __future__ import annotations

import windows_scheduler as scheduler
import windows_scheduler_native as native
import windows_scheduler_transaction as participant

Error = scheduler.SchedulerError


def transport_for(runner):
    def run(command, *, input, timeout, check):
        return runner(command, input_text=input, timeout=timeout, check=check)
    return native.PowerShellTransport(runner=run)


def prepare(before, *, binding, user_sid, start_at, transport):
    plan = native.prepare(before, binding=binding, user_sid=user_sid, start_at=start_at, transport=transport)
    return participant.prepare_flow(plan["before"], plan["after"], generation=plan["generation"])


def current_sid():
    from windows_secure_store import current_sid
    return current_sid()


def backend(transaction, *, component, transport):
    return native.Backend(transaction, kb_home=transaction.recovery_root.parent,
                          transport=transport, user_sid=current_sid(), component=component)


def _get_backend(transaction, component, transport, backend_factory):
    return (backend_factory or backend)(transaction, component=component, transport=transport)


def advance(transaction, component, *, transport, backend_factory=None, failpoint=None):
    """Begin, apply, independently verify, then complete one parent phase."""
    begin = participant.forward_phase(component)
    end = {"quiesce": "scheduler_quiesced", "reconcile": "scheduler_reconciled",
           "activate": "scheduler_activated"}[component]
    transaction.append(begin)
    effect = _get_backend(transaction, component, transport, backend_factory)
    result = participant.apply(transaction, backend=effect, component=component, failpoint=failpoint)
    transaction.append(end)
    return result


def _history(transaction):
    """Validate every entered store, including completed compensation receipts."""
    phases = {row["stage"] for row in transaction.read_records()}
    result = {}
    for component in ("quiesce", "reconcile", "activate"):
        path = transaction.transaction_root / (participant.STORE_NAME + "-" + component)
        if participant.forward_phase(component) not in phases:
            if path.exists() or path.is_symlink():
                raise Error("Windows scheduler receipt exists for an unentered phase")
            continue
        with participant._bound_store(transaction, "rollback_started", component) as (_, plan, store):
            result[component] = "restored.json" in store.history(participant._operations(plan))
    # Compensation is a reverse prefix; a later phase cannot remain outstanding
    # when an earlier phase has already been marked restored.
    restored_seen = False
    for component in reversed(result):
        if not result[component]:
            restored_seen = True
        elif restored_seen:
            raise Error("Windows scheduler rollback receipt order is invalid")
    return phases, result


def restore_before_files(transaction, *, transport, backend_factory=None, verify_old_state=None):
    """Suspend new tasks and recover old disabled XML BEFORE old files return.

    A completed compensation is never re-executed on recovery. A lost reply or
    foreign inventory change blocks file restoration and retains the journal.
    """
    phases, history = _history(transaction)
    for component in ("activate", "reconcile"):
        if component in history and not history[component]:
            effect = _get_backend(transaction, component, transport, backend_factory)
            participant.restore(transaction, backend=effect, component=component)
    if "scheduler_quiesced" not in phases:
        # No runtime/file effects are permitted before quiescence completes.
        # An early failure restores its acknowledged disables without touching
        # files; the caller must verify that the old snapshot still matches.
        if verify_old_state is None or verify_old_state() is not True:
            raise Error("Windows scheduler cannot resume before old files and registry verify")
        restore_after_files(transaction, transport=transport, backend_factory=backend_factory)
        return {"files_untouched": True}
    flow = participant.validate_flow(transaction.descriptor["expected_postconditions"]["windows_scheduler_flow"])
    target = flow["before"] if history.get("quiesce") else flow["quiesced"]
    effect = _get_backend(transaction, "quiesce", transport, backend_factory)
    scheduler.verify_prestate(target, effect.observe())
    return {"files_untouched": history.get("quiesce", False)}


def restore_after_files(transaction, *, transport, backend_factory=None):
    """Caller has independently verified old files/registry before this call."""
    _, history = _history(transaction)
    effect = _get_backend(transaction, "quiesce", transport, backend_factory)
    if "quiesce" in history and not history["quiesce"]:
        participant.restore(transaction, backend=effect, component="quiesce")
    flow = participant.validate_flow(transaction.descriptor["expected_postconditions"]["windows_scheduler_flow"])
    scheduler.verify_prestate(flow["before"], effect.observe())


def verify_final(descriptor, *, transport, restored=False):
    """Terminal replay is observational, even after a later external edit."""
    flow = participant.validate_flow(descriptor["expected_postconditions"]["windows_scheduler_flow"])
    expected = flow["before" if restored else "after"]
    observed = scheduler.snapshot(transport("inventory"))
    # Reuse the same complete native definition projection as apply/recovery;
    # never ignore actual Enabled/SDDL/state or rewrite sealed rollback bytes.
    projected = native.project_snapshot(observed, (expected,), transport=transport)
    scheduler.verify_prestate(expected, projected)
    return observed
