"""Windows AF_UNIX adapter for the existing host RPC; no listener or fallback.

CPython on Windows omits AF_UNIX address conversion. Winsock supports it: use
the native connect ABI, then retain Python's bounded send/receive handling.
The kernel peer PID is checked before any WebSocket/RPC data is sent.
"""
from __future__ import annotations

import ctypes as C
from ctypes import wintypes as W
import os
from pathlib import Path
import select
import socket
import struct

from codex_hook_trust import TrustError

if os.name != "nt":
    raise ImportError("Windows host socket is Windows-only")

_winsock = C.WinDLL("ws2_32", use_last_error=True)
_connect = _winsock.connect
_connect.argtypes, _connect.restype = [C.c_size_t, C.c_void_p, C.c_int], C.c_int
_last_error = _winsock.WSAGetLastError
_last_error.argtypes, _last_error.restype = [], C.c_int
_ioctl = _winsock.WSAIoctl
_ioctl.argtypes = [C.c_size_t, W.DWORD, C.c_void_p, W.DWORD,
                  C.c_void_p, W.DWORD, C.POINTER(W.DWORD), C.c_void_p, C.c_void_p]
_ioctl.restype = C.c_int

_kernel = C.WinDLL("kernel32", use_last_error=True)
_open_process = _kernel.OpenProcess
_open_process.argtypes, _open_process.restype = [W.DWORD, W.BOOL, W.DWORD], W.HANDLE
_close = _kernel.CloseHandle
_close.argtypes, _close.restype = [W.HANDLE], W.BOOL
_times = _kernel.GetProcessTimes
_times.argtypes = [W.HANDLE, *([C.POINTER(W.FILETIME)] * 4)]
_times.restype = W.BOOL
_image = _kernel.QueryFullProcessImageNameW
_image.argtypes = [W.HANDLE, W.DWORD, W.LPWSTR, C.POINTER(W.DWORD)]
_image.restype = W.BOOL
_exit_code = _kernel.GetExitCodeProcess
_exit_code.argtypes, _exit_code.restype = [W.HANDLE, C.POINTER(W.DWORD)], W.BOOL


class Process:
    """Retain a query-only handle, binding a PID to its user and lifetime."""
    def __init__(self, pid):
        if type(pid) is not int or pid <= 0:
            raise TrustError("invalid native host PID")
        self.pid, self.handle = pid, _open_process(0x1000, False, pid)
        if not self.handle:
            raise C.WinError(C.get_last_error())
        try:
            # Reuse the existing effective-token/SID reader, without ACL edits.
            import windows_secure_store as security
            token, size = W.HANDLE(), W.DWORD()
            security._check(security._process_token(self.handle, 8, C.byref(token)))
            try:
                security._token_info(token, 1, None, 0, C.byref(size))
                if C.get_last_error() != 122 or not size.value:
                    raise TrustError("native host token identity is unavailable")
                data = C.create_string_buffer(size.value)
                security._check(security._token_info(token, 1, data, size, C.byref(size)))
                owner = security._sid_text(C.cast(data, C.POINTER(C.c_void_p))[0])
                if owner != security.current_sid():
                    raise TrustError("native host belongs to a different effective user")
            finally:
                _close(token)
            self.identity = self.read()
        except BaseException:
            self.close()
            raise

    def read(self):
        code = W.DWORD()
        if not _exit_code(self.handle, C.byref(code)) or code.value != 259:
            raise TrustError("native host has exited")
        created, exited, kernel, user = (W.FILETIME() for _ in range(4))
        if not _times(self.handle, C.byref(created), C.byref(exited), C.byref(kernel), C.byref(user)):
            raise C.WinError(C.get_last_error())
        size = W.DWORD(32768)
        image = C.create_unicode_buffer(size.value)
        if not _image(self.handle, 0, image, C.byref(size)):
            raise C.WinError(C.get_last_error())
        return {"pid": self.pid, "created": (created.dwHighDateTime << 32) | created.dwLowDateTime,
                "executable": image.value}

    def verify(self):
        if self.read() != self.identity:
            raise TrustError("native host process identity changed")

    def close(self):
        if self.handle:
            _close(self.handle)
            self.handle = None

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()


def address(path):
    value = str(path).encode("utf-8")
    if not value or b"\0" in value or len(value) >= 108:
        raise TrustError("Windows local socket path exceeds sockaddr_un bounds")
    # Microsoft afunix.h: ADDRESS_FAMILY followed by char sun_path[108].
    return struct.pack("H", 1) + value.ljust(108, b"\0")


class UnixSocket(socket.socket):
    def __init__(self):
        super().__init__(1, socket.SOCK_STREAM, 0)

    def connect(self, path):
        raw = address(path)
        if _connect(self.fileno(), raw, len(raw)) == 0:
            return
        error = _last_error()
        if error not in (10035, 10036, 10037):
            raise OSError(error, "Windows local socket connect failed")
        _, writable, exceptional = select.select([], [self], [self], self.gettimeout())
        if not writable and not exceptional:
            raise TimeoutError("Windows local socket connect timed out")
        error = self.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
        if error:
            raise OSError(error, "Windows local socket connect failed")

    def peer_pid(self):
        output, count = W.ULONG(), W.DWORD()
        # afunix.h: SIO_AF_UNIX_GETPEERPID = _WSAIOR(IOC_VENDOR, 256).
        if _ioctl(self.fileno(), 0x58000100, None, 0, C.byref(output),
                  C.sizeof(output), C.byref(count), None, None):
            raise OSError(_last_error(), "Windows local socket peer PID unavailable")
        # Windows 11 can return success and a populated ULONG PID while leaving
        # lpNumberOfBytesReturned zero. The zero-initialized PID must still be
        # populated, and connect() always compares it to the observed process.
        if count.value not in (0, C.sizeof(output)) or output.value <= 0:
            raise TrustError("Windows local socket peer PID is malformed: bytes="
                             + str(count.value) + ", pid=" + str(output.value))
        return output.value


def connect(path, *, timeout, expected_pid):
    if type(expected_pid) is not int or expected_pid <= 0:
        raise TrustError("Windows host requires an observed expected peer PID")
    path = Path(path)
    if not path.is_absolute() or path.parent.resolve(strict=True) != path.parent:
        raise TrustError("Windows control socket parent is not canonical")
    # Socket reparse points are not filesystem symlinks. Reject every other tag.
    if path.lstat().st_reparse_tag != 0x80000023:  # IO_REPARSE_TAG_AF_UNIX
        raise TrustError("Windows control endpoint is not an AF_UNIX socket")
    from windows_secure_store import Directory
    directory = Directory(path.parent)
    try:
        result = UnixSocket()
        try:
            result.settimeout(timeout)
            result.connect(path)
            if result.peer_pid() != expected_pid:
                raise TrustError("Windows control socket belongs to a different host PID")
            return result
        except BaseException:
            result.close()
            raise
    finally:
        directory.close()
