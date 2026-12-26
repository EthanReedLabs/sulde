"""ACL setup for disposable Windows test fixtures only, never installed state."""
import ctypes as C
from ctypes import wintypes as W
from pathlib import Path


def private_directory(path):
    import windows_secure_store as store

    descriptor = C.c_void_p()
    sid = store.current_sid()
    store._check(store._sddl(f"O:{sid}D:P(A;OICI;FA;;;{sid})", 1, C.byref(descriptor), None))
    try:
        attributes = store._SecurityAttributes(C.sizeof(store._SecurityAttributes), descriptor, False)
        store._check(store._mkdir(str(path), C.byref(attributes)))
    finally:
        store._free(descriptor)
    return Path(path)


def set_dacl(path, dacl):
    """Deliberately mutate an owned fixture to exercise fail-closed checks."""
    import windows_secure_store as store
    descriptor = C.c_void_p()
    store._check(store._sddl(dacl, 1, C.byref(descriptor), None))
    try:
        setter = store._api(store._advapi, "SetFileSecurityW", [W.LPCWSTR, W.DWORD, C.c_void_p], W.BOOL)
        store._check(setter(str(path), 0x80000004, descriptor))
    finally:
        store._free(descriptor)
