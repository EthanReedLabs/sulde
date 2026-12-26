"""Real disposable Windows aliases prepared by the standard isolation owner."""
from contextlib import contextmanager
import os
from pathlib import Path
import tempfile


@contextmanager
def hardlinked_pair():
    selected = os.environ.get('SULDE_TEST_HARDLINK_FIXTURE')
    if selected:
        yield Path(selected), 'original.py', 'alias.py'
        return
    error = os.environ.get('SULDE_TEST_HARDLINK_FIXTURE_ERROR')
    if error:
        raise RuntimeError('native hardlink fixture unavailable: ' + error)
    # Direct native unittest invocation, without the repository's MXC owner.
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary).resolve()
        (root / 'original.py').write_bytes(b'untouched')
        os.link(root / 'original.py', root / 'alias.py')
        yield root, 'original.py', 'alias.py'


def assert_process_gone(test, pid):
    """Read-only native observation; Windows os.kill(pid, 0) is NOT a query."""
    import ctypes as C
    from ctypes import wintypes as W
    kernel = C.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes, kernel.OpenProcess.restype = [W.DWORD, W.BOOL, W.DWORD], W.HANDLE
    kernel.WaitForSingleObject.argtypes, kernel.WaitForSingleObject.restype = [W.HANDLE, W.DWORD], W.DWORD
    kernel.CloseHandle.argtypes, kernel.CloseHandle.restype = [W.HANDLE], W.BOOL
    handle = kernel.OpenProcess(0x100000, False, pid)
    if not handle:
        error = C.get_last_error()
        if error == 87:  # nonexistent PID only; access denied is not "gone".
            return
        raise C.WinError(error)
    try:
        test.assertEqual(kernel.WaitForSingleObject(handle, 0), 0, 'owned process remains alive')
    finally:
        test.assertTrue(kernel.CloseHandle(handle))
