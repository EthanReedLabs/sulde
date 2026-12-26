"""Read readiness for owned subprocess pipes, without consuming background readers.

Windows select() accepts sockets, not anonymous pipes. PeekNamedPipe preserves
the caller's bounded reads, EOF handling and ownership of process cleanup.
"""
from __future__ import annotations

import os
import selectors
import time


def pipe_read_selector():
    return _WindowsPipeSelector() if os.name == "nt" else selectors.DefaultSelector()


class _WindowsPipeSelector:
    def __init__(self):
        import ctypes
        from ctypes import wintypes
        import msvcrt

        self._ctypes, self._wintypes, self._msvcrt = ctypes, wintypes, msvcrt
        self._peek = ctypes.WinDLL("kernel32", use_last_error=True).PeekNamedPipe
        self._peek.argtypes = (
            wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD),
        )
        self._peek.restype = wintypes.BOOL
        self._keys = {}

    def register(self, fileobj, events, data=None):
        if events != selectors.EVENT_READ:
            raise ValueError("subprocess pipe selector only supports reads")
        descriptor = fileobj if isinstance(fileobj, int) else fileobj.fileno()
        if descriptor in self._keys:
            raise KeyError("pipe is already registered")
        key = selectors.SelectorKey(fileobj, descriptor, events, data)
        self._keys[descriptor] = key
        return key

    def unregister(self, fileobj):
        descriptor = fileobj if isinstance(fileobj, int) else fileobj.fileno()
        return self._keys.pop(descriptor)

    def select(self, timeout=None):
        deadline = None if timeout is None else time.monotonic() + max(0, timeout)
        while True:
            ready = []
            for key in self._keys.values():
                available = self._wintypes.DWORD()
                handle = self._msvcrt.get_osfhandle(key.fd)
                if self._peek(handle, None, 0, None, self._ctypes.byref(available), None):
                    if available.value:
                        ready.append((key, selectors.EVENT_READ))
                else:
                    error = self._ctypes.get_last_error()
                    if error in (109, 232, 233):
                        ready.append((key, selectors.EVENT_READ))
                    else:
                        raise self._ctypes.WinError(error)
            if ready:
                return ready
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                return []
            time.sleep(.01 if remaining is None else min(.01, remaining))

    def get_map(self):
        return self._keys

    def close(self):
        self._keys.clear()  # Stream handles remain owned by the subprocess owner.
