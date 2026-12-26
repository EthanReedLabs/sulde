"""Package facade for managed-run advisory observation helpers."""

from __future__ import annotations

from sulde.loader import load_runtime_module

_impl = load_runtime_module("scripts/kb/managed_advisory.py", name="managed_advisory")

AdvisorySession = _impl.AdvisorySession
HumanPauseProbe = _impl.HumanPauseProbe
ObservationWorker = _impl.ObservationWorker
active_legacy_processes = _impl.active_legacy_processes
bounded_observation = _impl.bounded_observation
monitor = _impl.monitor
optional_call = _impl.optional_call

__all__ = [
    "AdvisorySession",
    "HumanPauseProbe",
    "ObservationWorker",
    "active_legacy_processes",
    "bounded_observation",
    "monitor",
    "optional_call",
]
