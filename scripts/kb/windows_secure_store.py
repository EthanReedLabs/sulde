"""Windows handle-relative private journal storage (no ACL repair or fallback).

Only local drive paths are supported. Canonical ancestors are opened one at a
time without following reparse points and retained without delete sharing.
Leaf opens use NtCreateFile relative to the retained directory, never a rebuilt
pathname. New files receive a protected owner-only DACL at creation. Existing
objects must already satisfy the policy; this module never changes their ACLs.

The current effective user is the owner. SYSTEM and built-in Administrators are
trusted machine principals (like privileged root on POSIX); other principals
may not access private leaves or mutate the final parent. Unknown ACE forms,
NULL DACLs, reparse points and multiply-linked leaves fail closed.
"""
from __future__ import annotations

import ctypes as C
from ctypes import wintypes as W
import errno
import os
from pathlib import Path
import re
import sys

if os.name != "nt":
    raise ImportError("windows_secure_store is Windows-only")

import msvcrt

P = C.c_void_p
DWORD = W.DWORD
HANDLE = W.HANDLE


class _UnicodeString(C.Structure):
    _fields_ = [("Length", W.USHORT), ("MaximumLength", W.USHORT), ("Buffer", P)]


class _ObjectAttributes(C.Structure):
    _fields_ = [("Length", DWORD), ("RootDirectory", HANDLE),
                ("ObjectName", C.POINTER(_UnicodeString)), ("Attributes", DWORD),
                ("SecurityDescriptor", P), ("SecurityQualityOfService", P)]


class _IoStatus(C.Structure):
    _fields_ = [("Status", C.c_size_t), ("Information", C.c_size_t)]


class _FileInfo(C.Structure):
    _fields_ = [("attributes", DWORD), ("creation", W.FILETIME),
                ("access", W.FILETIME), ("write", W.FILETIME),
                ("volume", DWORD), ("size_high", DWORD), ("size_low", DWORD),
                ("links", DWORD), ("index_high", DWORD), ("index_low", DWORD)]


class _Acl(C.Structure):
    _fields_ = [("revision", W.BYTE), ("reserved", W.BYTE), ("size", W.WORD),
                ("count", W.WORD), ("reserved2", W.WORD)]


class _Ace(C.Structure):
    _fields_ = [("kind", W.BYTE), ("flags", W.BYTE), ("size", W.WORD),
                ("mask", DWORD)]


class _Overlapped(C.Structure):
    _fields_ = [("internal", C.c_size_t), ("internal_high", C.c_size_t),
                ("offset", DWORD), ("offset_high", DWORD), ("event", HANDLE)]


class _SecurityAttributes(C.Structure):
    _fields_ = [("length", DWORD), ("descriptor", P), ("inherit", W.BOOL)]


_kernel = C.WinDLL("kernel32", use_last_error=True)
_advapi = C.WinDLL("advapi32", use_last_error=True)
_ntdll = C.WinDLL("ntdll", use_last_error=True)


def _api(dll, name, args, result):
    function = getattr(dll, name)
    function.argtypes, function.restype = args, result
    return function


_close = _api(_kernel, "CloseHandle", [HANDLE], W.BOOL)
_free = _api(_kernel, "LocalFree", [P], P)
_process = _api(_kernel, "GetCurrentProcess", [], HANDLE)
_thread = _api(_kernel, "GetCurrentThread", [], HANDLE)
_create = _api(_kernel, "CreateFileW", [W.LPCWSTR, DWORD, DWORD, P, DWORD, DWORD, HANDLE], HANDLE)
_info = _api(_kernel, "GetFileInformationByHandle", [HANDLE, C.POINTER(_FileInfo)], W.BOOL)
_flush = _api(_kernel, "FlushFileBuffers", [HANDLE], W.BOOL)
_lock = _api(_kernel, "LockFileEx", [HANDLE, DWORD, DWORD, DWORD, DWORD, C.POINTER(_Overlapped)], W.BOOL)
_unlock = _api(_kernel, "UnlockFileEx", [HANDLE, DWORD, DWORD, DWORD, C.POINTER(_Overlapped)], W.BOOL)
_write = _api(_kernel, "WriteFile", [HANDLE, P, DWORD, C.POINTER(DWORD), C.POINTER(_Overlapped)], W.BOOL)
_system_time = _api(_kernel, "GetSystemTimeAsFileTime", [C.POINTER(W.FILETIME)], None)
_set_time = _api(_kernel, "SetFileTime", [HANDLE, C.POINTER(W.FILETIME),
    C.POINTER(W.FILETIME), C.POINTER(W.FILETIME)], W.BOOL)
_process_token = _api(_advapi, "OpenProcessToken", [HANDLE, DWORD, C.POINTER(HANDLE)], W.BOOL)
_thread_token = _api(_advapi, "OpenThreadToken", [HANDLE, DWORD, W.BOOL, C.POINTER(HANDLE)], W.BOOL)
_token_info = _api(_advapi, "GetTokenInformation", [HANDLE, C.c_int, P, DWORD, C.POINTER(DWORD)], W.BOOL)
_sid_string = _api(_advapi, "ConvertSidToStringSidW", [P, C.POINTER(P)], W.BOOL)
_security = _api(_advapi, "GetSecurityInfo", [HANDLE, C.c_int, DWORD, C.POINTER(P), P, C.POINTER(P), P, C.POINTER(P)], DWORD)
_set_security = _api(_advapi, "SetSecurityInfo", [HANDLE, C.c_int, DWORD, P, P, P, P], DWORD)
_get_dacl = _api(_advapi, "GetSecurityDescriptorDacl", [P, C.POINTER(W.BOOL), C.POINTER(P), C.POINTER(W.BOOL)], W.BOOL)
_get_ace = _api(_advapi, "GetAce", [P, DWORD, C.POINTER(P)], W.BOOL)
_valid_acl = _api(_advapi, "IsValidAcl", [P], W.BOOL)
_sddl = _api(_advapi, "ConvertStringSecurityDescriptorToSecurityDescriptorW", [W.LPCWSTR, DWORD, C.POINTER(P), P], W.BOOL)
_nt_create = _api(_ntdll, "NtCreateFile", [C.POINTER(HANDLE), DWORD, C.POINTER(_ObjectAttributes),
    C.POINTER(_IoStatus), P, DWORD, DWORD, DWORD, DWORD, P, DWORD], W.LONG)
_set_file_info = _api(_kernel, "SetFileInformationByHandle", [HANDLE, C.c_int, P, DWORD], W.BOOL)
_move = _api(_kernel, "MoveFileExW", [W.LPCWSTR, W.LPCWSTR, DWORD], W.BOOL)
_mkdir = _api(_kernel, "CreateDirectoryW", [W.LPCWSTR, C.POINTER(_SecurityAttributes)], W.BOOL)
_dos_error = _api(_ntdll, "RtlNtStatusToDosError", [W.LONG], DWORD)

_INVALID = C.c_void_p(-1).value
_REPARSE = 0x400
_DIRECTORY = 0x10
_READ_CONTROL = 0x20000
_ATTRIBUTES = 0x80
_TRUSTED_MACHINE = frozenset({"S-1-5-18", "S-1-5-32-544"})
_PARENT_MUTATION = 0x520D0156  # generic all/write/max, delete, DAC/owner, file writes


def _check(result):
    if not result:
        raise C.WinError(C.get_last_error())
    return result


def _sid_text(sid):
    output = P()
    _check(_sid_string(sid, C.byref(output)))
    try:
        return C.wstring_at(output)
    finally:
        _free(output)


def current_sid():
    """Effective token identity, including impersonation; never an env string."""
    token = HANDLE()
    if not _thread_token(_thread(), 8, True, C.byref(token)):
        if C.get_last_error() != 1008:  # ERROR_NO_TOKEN only
            raise C.WinError(C.get_last_error())
        _check(_process_token(_process(), 8, C.byref(token)))
    try:
        size = DWORD()
        _token_info(token, 1, None, 0, C.byref(size))  # TokenUser
        if C.get_last_error() != 122 or not size.value:
            raise C.WinError(C.get_last_error())
        data = C.create_string_buffer(size.value)
        _check(_token_info(token, 1, data, size, C.byref(size)))
        return _sid_text(C.cast(data, C.POINTER(P))[0])
    finally:
        _close(token)


def _validate_security(handle, *, directory, readonly=False):
    owner, acl, descriptor = P(), P(), P()
    result = _security(handle, 1, 5, C.byref(owner), None, C.byref(acl), None, C.byref(descriptor))
    if result:
        raise C.WinError(result)
    try:
        user = current_sid()
        if not owner or _sid_text(owner) != user:
            raise PermissionError("authority store owner is not the effective user")
        if not acl or not _valid_acl(acl):
            raise PermissionError("authority store requires a valid non-NULL DACL")
        # OWNER RIGHTS represents this object's current owner, not other users.
        # Accept it only after the exact effective-owner check above. Windows
        # Python mkdir(0700) and existing recovery stores can use this SID.
        trusted = _TRUSTED_MACHINE | {user, "S-1-3-4"}
        for index in range(C.cast(acl, C.POINTER(_Acl)).contents.count):
            pointer = P()
            _check(_get_ace(acl, index, C.byref(pointer)))
            ace = C.cast(pointer, C.POINTER(_Ace)).contents
            if ace.kind not in (0, 1) or ace.size < 16:
                raise PermissionError("authority store has an unsupported ACE")
            if ace.flags & 8 or ace.kind == 1:  # inherit-only or deny: grants nothing
                continue
            sid = _sid_text(pointer.value + 8)
            forbidden = ace.mask & _PARENT_MUTATION if directory else ace.mask
            if sid not in trusted and forbidden:
                raise PermissionError("authority store DACL grants untrusted access")
            if readonly and ace.mask & ~0x80120089:  # GENERIC_READ or FILE_GENERIC_READ only
                raise PermissionError("static control DACL grants non-read access")
        # A local observation stamp, never an authority token. Callers can
        # detect even an otherwise-valid ACL change across a bounded read.
        return user, C.string_at(acl, C.cast(acl, C.POINTER(_Acl)).contents.size)
    finally:
        _free(descriptor)


def _information(handle, *, directory):
    value = _FileInfo()
    _check(_info(handle, C.byref(value)))
    if value.attributes & _REPARSE or bool(value.attributes & _DIRECTORY) != directory:
        raise PermissionError("authority store rejects reparse points or wrong object type")
    if not directory and value.links != 1:
        raise PermissionError("authority store leaf must have exactly one hard link")
    return value


def _identity(handle, *, directory):
    value = _information(handle, directory=directory)
    return value.volume, (value.index_high << 32) | value.index_low


def _leaf(name):
    if (type(name) is not str or not name or name in {".", ".."}
            or any(c in name for c in '\\/:\x00<>"|?*')
            or any(ord(c) < 32 for c in name) or name.endswith((" ", "."))
            or re.fullmatch(r"(?i)(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?", name)):
        raise PermissionError("invalid authority store leaf name")
    return name


def _relative(parent, name, access, disposition, *, directory=False, share=3):
    _leaf(name)
    buffer = C.create_unicode_buffer(name)
    length = len(name.encode("utf-16-le"))
    if length > 65532:
        raise PermissionError("authority store leaf name too long")
    string = _UnicodeString(length, length + 2, C.cast(buffer, P))
    security = P()
    if disposition != 1:  # new object only; never updates an existing DACL
        sid = current_sid()
        _check(_sddl(f"O:{sid}D:P(A;;FA;;;{sid})", 1, C.byref(security), None))
    attributes = _ObjectAttributes(C.sizeof(_ObjectAttributes), parent,
        C.pointer(string), 0x40, security, None)  # case insensitive
    handle, io = HANDLE(), _IoStatus()
    try:
        status = _nt_create(C.byref(handle), access | 0x100000, C.byref(attributes),
            C.byref(io), None, 0x80, share, disposition,
            0x200000 | 0x20 | (1 if directory else 0x40), None, 0)
        if status < 0:
            raise C.WinError(_dos_error(status))
        return handle.value
    finally:
        if security:
            _free(security)


class Directory:
    """Retained no-delete ancestor handles and handle-relative leaf operations."""
    def __init__(self, path, *, private=True):
        self.handles = []
        self._private = private
        self.path = Path(path)
        # Callers resolve intended aliases first. Do not silently resolve here.
        if not self.path.is_absolute() or not re.fullmatch(r"[A-Za-z]:\\", self.path.anchor):
            raise PermissionError("authority store requires a canonical local drive path")
        try:
            handle = _create(self.path.anchor, 0x80000000,
                             3, None, 3, 0x2200000, None)
            if handle == _INVALID:
                raise C.WinError(C.get_last_error())
            self.handles.append(handle)
            _information(handle, directory=True)
            walked = Path(self.path.anchor)
            for component in self.path.parts[1:]:
                _leaf(component)
                walked /= component
                # Each previously opened ancestor remains pinned. Win32 opens
                # also preserve compatibility with host filesystem mediation.
                handle = _create(str(walked), 0x80000000, 3, None, 3, 0x2200000, None)
                if handle == _INVALID:
                    raise C.WinError(C.get_last_error())
                self.handles.append(handle)
                _information(handle, directory=True)
            self.handle = handle
            self.identity = _identity(handle, directory=True)
            self.validate()
        except BaseException:
            self.close()
            raise

    def close(self):
        while self.handles:
            _close(self.handles.pop())

    def private_security_stamp(self):
        """Stricter snapshot profile: no untrusted read grants on this directory."""
        self.validate()
        return self.identity, _validate_security(self.handle, directory=False)

    def validate(self):
        if not self.handles or self.handles[-1] != self.handle:
            raise PermissionError("authority store directory is closed or substituted")
        for handle in self.handles:
            _information(handle, directory=True)
        if _identity(self.handle, directory=True) != self.identity:
            raise PermissionError("authority store parent identity changed")
        if self._private:
            _validate_security(self.handle, directory=True)
        named = _create(str(self.path), _READ_CONTROL | _ATTRIBUTES, 3, None, 3, 0x2200000, None)
        if named == _INVALID:
            raise C.WinError(C.get_last_error())
        try:
            if _identity(named, directory=True) != self.identity:
                raise PermissionError("authority store parent pathname changed")
        finally:
            _close(named)

    def open(self, name, flags, *, private=True):
        self.validate()
        if flags & os.O_TRUNC:
            raise PermissionError("authority store never truncates on open")
        mode = flags & (os.O_RDONLY | os.O_WRONLY | os.O_RDWR)
        access = {os.O_RDONLY: 0x80000000, os.O_WRONLY: 0x40000000,
                  os.O_RDWR: 0xC0000000}[mode] | _READ_CONTROL | _ATTRIBUTES
        if flags & os.O_APPEND and mode in {os.O_WRONLY, os.O_RDWR}:
            # FILE_APPEND_DATA without FILE_WRITE_DATA makes each kernel write
            # append, even when independent handles opened at the same EOF or
            # a caller seeks. One lseek at open is not append semantics.
            access = 0x4 | _READ_CONTROL | _ATTRIBUTES
            if mode == os.O_RDWR:
                access |= 0x80000000
        disposition = (2 if flags & os.O_EXCL else 3) if flags & os.O_CREAT else 1
        handle = _relative(self.handle, name, access, disposition)
        try:
            _information(handle, directory=False)
            if private:
                _validate_security(handle, directory=False)
            fd = msvcrt.open_osfhandle(handle, mode | os.O_BINARY | os.O_NOINHERIT)
            handle = None  # CRT owns it now
            return fd
        finally:
            if handle is not None:
                _close(handle)

    def stat(self, name):
        fd = self.open(name, os.O_RDONLY, private=False)
        try:
            return os.fstat(fd)
        finally:
            os.close(fd)

    def verify_bytes(self, name, expected):
        """Return exact private leaf identity/version after a bounded read, no writes."""
        if type(expected) is not bytes:
            raise ValueError("exact expected publication bytes required")
        fd = self.open(name, os.O_RDONLY)
        try:
            stamp = private_file_stamp(fd)
            before = os.fstat(fd)
            if before.st_size != len(expected):
                raise PermissionError("existing publication differs from expected bytes")
            chunks, remaining = [], len(expected) + 1
            while remaining:
                block = os.read(fd, min(remaining, 65536))
                if not block:
                    break
                chunks.append(block)
                remaining -= len(block)
            after = os.fstat(fd)
            if (b"".join(chunks) != expected
                    or (before.st_size, before.st_mtime_ns, before.st_ctime_ns) !=
                       (after.st_size, after.st_mtime_ns, after.st_ctime_ns)
                    or private_file_stamp(fd) != stamp):
                raise PermissionError("existing publication bytes or security changed")
            self.validate_leaf(fd, name)
            return stamp, (before.st_size, before.st_mtime_ns, before.st_ctime_ns)
        finally:
            os.close(fd)

    def validate_leaf(self, fd, name, *, private=True):
        self.validate()
        handle = msvcrt.get_osfhandle(fd)
        identity = _identity(handle, directory=False)
        if private:
            _validate_security(handle, directory=False)
        named = self.open(name, os.O_RDONLY, private=private)
        try:
            if _identity(msvcrt.get_osfhandle(named), directory=False) != identity:
                raise PermissionError("authority store leaf pathname identity changed")
        finally:
            os.close(named)
        value = os.fstat(fd)
        return value.st_dev, value.st_ino

    def flush(self):
        self.validate()
        handle = _create(str(self.path), 0xC0000000, 3, None, 3, 0x2200000, None)
        if handle == _INVALID:
            raise C.WinError(C.get_last_error())
        try:
            if _identity(handle, directory=True) != self.identity:
                raise PermissionError("authority store flush parent changed")
            _check(_flush(handle))
        finally:
            _close(handle)

    def publish(self, name, payload, *, replace=False, readonly=False):
        """Fsync private bytes then atomically rename within the pinned parent.

        No-replace publication is the default. Replace requires the caller's
        cooperating-writer lock/CAS; it is never a permission to repair ACLs.
        Failed temporary files are removed by their own handle, not pathname.
        """
        self.validate()
        _leaf(name)
        if (not self._private or type(payload) is not bytes or type(replace) is not bool
                or type(readonly) is not bool or (readonly and replace)):
            raise PermissionError("atomic publication requires a private parent and exact bytes")
        if replace:
            try:
                existing = self.open(name, os.O_RDONLY)
            except FileNotFoundError:
                pass
            else:
                os.close(existing)
        temporary = f".publish-{os.getpid()}-{os.urandom(16).hex()}"
        # Publication alone shares DELETE so MoveFileEx can rename the staged
        # object while we retain its HANDLE. Other authority leaves do not.
        handle = _relative(self.handle, temporary, 0xC0010080 | (0x40000 if readonly else 0), 2, share=7)
        descriptor = -1
        published = False
        expected_identity = None
        try:
            _information(handle, directory=False)
            _validate_security(handle, directory=False)
            descriptor = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY | os.O_NOINHERIT)
            view = memoryview(payload)
            while view:
                written = os.write(descriptor, view)
                if written <= 0:
                    raise OSError("atomic publication made no progress")
                view = view[written:]
            os.fsync(descriptor)
            if readonly:
                # Only this newly created staging object is changed. Existing
                # entries are never re-ACLed. Seal before publishing the name;
                # this owned write handle, like a pre-chmod POSIX fd, closes
                # before success/readback so no writable lease escapes.
                _seal_new_readonly(handle)
                os.fsync(descriptor)
            self.validate()
            _information(handle, directory=False)
            _validate_security(handle, directory=False, readonly=readonly)
            expected_identity = _identity(handle, directory=False)
            # Same-volume MoveFileEx performs the no-replace check atomically.
            # Both names are under our pinned private directory. Keep the
            # source handle to bind the independent publication readback.
            _check(_move(str(self.path / temporary), str(self.path / name), 8 | int(replace)))
            published = True
        finally:
            try:
                if not published:
                    delete = W.BOOL(True)
                    if not _set_file_info(handle, 4, C.byref(delete), C.sizeof(delete)):
                        cleanup_error = C.WinError(C.get_last_error())
                        active_error = sys.exc_info()[1]
                        if active_error is None:
                            raise cleanup_error
                        note = f"temporary publication retained: {temporary}: {cleanup_error}"
                        if callable(getattr(active_error, "add_note", None)):
                            active_error.add_note(note)
                        else:  # Python 3.10 keeps the original failure, too.
                            active_error.sulde_cleanup_note = note
            finally:
                if descriptor >= 0:
                    os.close(descriptor)
                else:
                    _close(handle)
        self.flush()
        published_fd = self.open(name, os.O_RDONLY)
        try:
            _validate_security(msvcrt.get_osfhandle(published_fd), directory=False, readonly=readonly)
            if _identity(msvcrt.get_osfhandle(published_fd), directory=False) != expected_identity:
                raise PermissionError("atomic publication identity changed")
            chunks = []
            remaining = len(payload) + 1
            while remaining:
                chunk = os.read(published_fd, remaining)
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            if b"".join(chunks) != payload:
                raise PermissionError("atomic publication readback differs")
            self.validate_leaf(published_fd, name)
        finally:
            os.close(published_fd)


def _seal_new_readonly(handle):
    """Publish's new, owned WRITE_DAC staging handle only; not an ACL repair API."""
    _information(handle, directory=False)
    _validate_security(handle, directory=False)
    descriptor, acl = P(), P()
    present, defaulted = W.BOOL(), W.BOOL()
    _check(_sddl(f"D:P(A;;FR;;;{current_sid()})", 1, C.byref(descriptor), None))
    try:
        _check(_get_dacl(descriptor, C.byref(present), C.byref(acl), C.byref(defaulted)))
        if not present.value or not acl:
            raise PermissionError("static publication requires a non-NULL DACL")
        result = _set_security(handle, 1, 0x80000004, None, None, acl, None)
        if result:
            raise C.WinError(result)
        _validate_security(handle, directory=False, readonly=True)
    finally:
        _free(descriptor)


def ensure_private_directory(path):
    """Create one private directory if absent; validate, never repair, a winner."""
    path = Path(path)
    try:
        return Directory(path)
    except FileNotFoundError:
        pass
    try:
        parent = Directory(path.parent, private=False)
    except FileNotFoundError:
        parent = ensure_private_directory(path.parent)
    descriptor = P()
    selected = None
    try:
        _leaf(path.name)
        sid = current_sid()
        _check(_sddl(f"O:{sid}D:P(A;OICI;FA;;;{sid})", 1, C.byref(descriptor), None))
        attributes = _SecurityAttributes(C.sizeof(_SecurityAttributes), descriptor, False)
        if not _mkdir(str(path), C.byref(attributes)):
            error = C.get_last_error()
            if error != 183:  # concurrent directory creation only
                raise C.WinError(error)
        selected = Directory(path)
        parent.validate()
        parent.flush()
        return selected
    except BaseException:
        if selected is not None:
            selected.close()
        raise
    finally:
        if descriptor:
            _free(descriptor)
        parent.close()


def private_file_stamp(fd):
    """Validate a single-link private leaf and observe its native identity/ACL."""
    handle = msvcrt.get_osfhandle(fd)
    return _identity(handle, directory=False), _validate_security(handle, directory=False)


def touch(fd):
    """Refresh derived access/write times on this validated leaf, never a path."""
    stamp = private_file_stamp(fd)
    now = W.FILETIME()
    _system_time(C.byref(now))
    _check(_set_time(msvcrt.get_osfhandle(fd), None, C.byref(now), C.byref(now)))
    if private_file_stamp(fd) != stamp:
        raise PermissionError("touched leaf identity or security changed")


class StagedFile:
    """Explicit-lifetime, single-link snapshot staging under a pinned directory.

    close() deliberately retains the entry for interrupted recovery. discard()
    deletes only the validated owned handle; publish() never replaces a winner.
    The caller must hold its content-address writer lock and flush the parent.
    This is separate from Directory.publish's exception-cleanup contract.
    """
    def __init__(self, directory, name, *, create):
        self.directory, self.name = directory, _leaf(name)
        self.fd = -1
        self.published = False
        if not directory._private or type(create) is not bool:
            raise PermissionError("staging requires an explicit private directory")
        directory.private_security_stamp()
        handle = _relative(directory.handle, name, 0xC0010080, 2 if create else 1, share=7)
        try:
            _information(handle, directory=False)
            _validate_security(handle, directory=False)
            self.fd = msvcrt.open_osfhandle(handle, os.O_RDWR | os.O_BINARY | os.O_NOINHERIT)
            handle = None
            self.stamp = private_file_stamp(self.fd)
            self.validate()
        except BaseException:
            self.close()
            raise
        finally:
            if handle is not None:
                _close(handle)

    def validate(self):
        if self.fd < 0:
            raise PermissionError("staging handle is closed")
        self.directory.private_security_stamp()
        if private_file_stamp(self.fd) != self.stamp:
            raise PermissionError("staging identity or security changed")
        # The staging handle has DELETE access for rename/discard. Its readback
        # handle must share DELETE too; ordinary private leaves still do not.
        named = _relative(self.directory.handle, self.name, 0x80020080, 1, share=7)
        try:
            if (_identity(named, directory=False),
                    _validate_security(named, directory=False)) != self.stamp:
                raise PermissionError("staging pathname identity or security changed")
        finally:
            _close(named)

    def publish(self, name):
        if self.published:
            raise PermissionError("staging already published")
        _leaf(name)
        self.validate()
        os.fsync(self.fd)
        _check(_move(str(self.directory.path / self.name),
                     str(self.directory.path / name), 8))
        self.name, self.published = name, True
        self.validate()

    def discard(self):
        if self.published:
            raise PermissionError("never discard a published snapshot")
        self.validate()
        delete = W.BOOL(True)
        _check(_set_file_info(msvcrt.get_osfhandle(self.fd), 4,
                              C.byref(delete), C.sizeof(delete)))

    def close(self):
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


def lock(fd, *, blocking=True, exclusive=True):
    overlapped = _Overlapped()
    if not _lock(msvcrt.get_osfhandle(fd), (2 if exclusive else 0) | (0 if blocking else 1), 0, 1, 0, C.byref(overlapped)):
        error = C.get_last_error()
        if error == 33:  # ERROR_LOCK_VIOLATION
            raise BlockingIOError(errno.EAGAIN, "authority store writer lock is busy")
        raise C.WinError(error)


def append(fd, data):
    """One kernel EOF append, independent of any stale per-handle seek offset."""
    payload = bytes(data)
    if len(payload) > 0xFFFFFFFF:
        raise ValueError("append exceeds one native write")
    buffer = C.create_string_buffer(payload)
    written = DWORD()
    overlapped = _Overlapped()
    overlapped.offset = overlapped.offset_high = 0xFFFFFFFF
    _check(_write(msvcrt.get_osfhandle(fd), buffer, len(payload), C.byref(written), C.byref(overlapped)))
    return written.value


def unlock(fd):
    overlapped = _Overlapped()
    _check(_unlock(msvcrt.get_osfhandle(fd), 0, 1, 0, C.byref(overlapped)))
