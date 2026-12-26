"""Bounded, resumable source discovery owned only by retrospective maintenance."""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
import heapq
import os
from pathlib import Path
import stat

try:
    from sulde.loader import load_module as _load_module
    from sulde.platform.file_lock import lock_exclusive_nonblocking, unlock
except ImportError:
    import sulde_paths as _bootstrap  # noqa: F401
    from sulde.loader import load_module as _load_module
    from sulde.platform.file_lock import lock_exclusive_nonblocking, unlock

_maintenance = _load_module(Path(__file__).with_name("experience_maintenance.py"), name="experience_maintenance")
directory, read_object, write_object, _opened_file = (
    getattr(_maintenance, name) for name in ("directory", "read_object", "write_object", "_opened_file")
)

SCOPES = ("workspaces", "sessions")
SCHEMA = "sulde-audit-discovery-v1"
MAX_DISCOVERY_ENTRIES = 65536


@contextmanager
def _state(home: Path, relative: str, name: str, scopes, *, lock_name=None):
    """A local, nonblocking maintenance lock; no business entry depends on it."""
    parent = directory(home, relative, create=True)
    path = parent / (name + ".state")
    with _opened_file(parent / (lock_name or "." + name + ".lock"), os.O_CREAT | os.O_RDWR) as fd, \
            os.fdopen(fd, "r+b", closefd=False) as stream:
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            raise ValueError("unsafe source maintenance lock")
        lock_exclusive_nonblocking(stream)
        try:
            try:
                state = read_object(path, maximum=16 * 1024 * 1024)
            except FileNotFoundError:
                state = {"schema": SCHEMA, "turn": 0, "scopes": {
                    key: {"after": "", "cycle": 0, "pending": [], "complete": False}
                    for key in scopes}}
            if state.get("schema") != SCHEMA or type(state.get("turn")) is not int:
                raise ValueError("invalid source discovery state")
            for key in scopes:
                slot = state["scopes"][key]
                if (type(slot.get("cycle")) is not int or slot["cycle"] < 0
                        or type(slot.get("complete")) is not bool
                        or not isinstance(slot.get("pending"), list)
                        or len(slot["pending"]) > 4096):
                    raise ValueError("invalid discovery page")
                for name in [slot.get("after"), *slot["pending"]]:
                    if not isinstance(name, str) or "/" in name or "\\" in name or name in {".", ".."}:
                        raise ValueError("invalid discovery source name")
            yield state
            write_object(path, state)
        finally:
            unlock(stream)


def source_state(home: Path):
    return _state(home, "governance", "policy-review-discovery", SCOPES, lock_name=".policy-review-ingest.lock")


def discover_page(source: Path, slot, *, page_entries: int, accept,
                  max_entries: int = MAX_DISCOVERY_ENTRIES):
    """One complete, bounded enumeration yields a resumable lexical page."""
    if slot["pending"]:
        return {"cycle": slot["cycle"], "complete": slot["complete"],
                "pending": len(slot["pending"]), "reason": "pending_page"}
    try:
        if source.is_symlink() or source.parent.is_symlink():
            raise ValueError("source_directory_symlink")
        before = source.stat()
        count = 0
        def names():
            nonlocal count
            with os.scandir(source) as iterator:
                for entry in iterator:
                    count += 1
                    if count > max_entries:
                        raise ValueError("source_inventory_limit")
                    if entry.name > slot["after"]:
                        yield entry.name
        page = heapq.nsmallest(page_entries + 1, names())
        after = source.stat()
        if (before.st_dev, before.st_ino, before.st_mtime_ns, before.st_ctime_ns) != (
                after.st_dev, after.st_ino, after.st_mtime_ns, after.st_ctime_ns):
            raise ValueError("source_directory_changed")
        complete = len(page) <= page_entries
        selected = page[:page_entries]
        slot.update(after="" if complete else selected[-1], complete=complete,
                    pending=[name for name in selected if accept(name)])
        if complete:
            slot["cycle"] += 1
        return {"cycle": slot["cycle"], "complete": complete,
                "entries": count, "pending": len(slot["pending"]),
                "max_discovery_rounds": (count + page_entries - 1) // page_entries,
                "reason": "complete" if complete else "source_discovery_limit"}
    except FileNotFoundError:
        slot.update(after="", pending=[], complete=True)
        return {"cycle": slot["cycle"], "complete": True, "entries": 0,
                "pending": 0, "reason": "absent"}
    except (OSError, ValueError) as error:
        return {"cycle": slot["cycle"], "complete": False, "pending": 0,
                "reason": str(error) if isinstance(error, ValueError) else "source_directory_unavailable"}


def discover(home: Path, state, *, page_entries: int, max_entries: int = MAX_DISCOVERY_ENTRIES):
    """Enumerate a bounded complete snapshot, then page by lexical name.

    scandir offsets are neither portable nor durable. Each scope therefore has
    its own full-enumeration hard ceiling and bounded pending page. At most
    65536 entries per scope are supported; larger/changing directories stay
    explicitly partial, with no guessed continuation. Earlier insertions are
    visited on the next cycle. Fixed directories finish within ceil(N/page).
    """
    coverage = {}
    for key in SCOPES:
        coverage[key] = discover_page(home / "intent" / key, state["scopes"][key],
            page_entries=page_entries, max_entries=max_entries,
            accept=lambda name: name.endswith(".events.jsonl"))
    return coverage


@contextmanager
def inbox_page(home: Path, *, page_entries: int, batch: int, apply: bool):
    """Persist discovery before merge; only completed attempts leave the page.

    If archival or exact acknowledgment fails, the saved pending page survives.
    A read-only preview scans the first page without materializing any state.
    """
    empty = {"schema": SCHEMA, "turn": 0, "scopes": {"inbox": {
        "after": "", "cycle": 0, "pending": [], "complete": False}}}
    context = _state(home, "experience", "inbox-discovery", ("inbox",)) if apply else nullcontext(empty)
    with context as state:
        inbox = directory(home, "experience/inbox")
        slot = state["scopes"]["inbox"]
        coverage = discover_page(inbox, slot, page_entries=page_entries,
            accept=lambda name: len(name) == 69 and name.endswith(".json")
                and all(c in "0123456789abcdef" for c in name[:-5]))
        names = slot["pending"][:batch]
        if apply:
            # The same atomic IO is used for discovery and the post-attempt
            # checkpoint. No canonical records are deleted by this state.
            write_object(home / "experience/inbox-discovery.state", state)
        yield [inbox / name for name in names], coverage
        if apply:
            del slot["pending"][:len(names)]


def next_source(home: Path, state):
    for _ in SCOPES:
        key = SCOPES[state["turn"] % len(SCOPES)]
        state["turn"] += 1
        pending = state["scopes"][key]["pending"]
        if pending:
            return home / "intent" / key / pending.pop(0)
    return None
