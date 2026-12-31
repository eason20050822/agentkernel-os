"""Cross-project inference interlock. Never delete or renew another session's file."""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

GPU_LOCK = Path(__file__).resolve().parents[3] / ".gpu_infer.lock"
POLL_SECONDS = 15


def _windows_claim(path: Path) -> Callable[[], None] | None:
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.restype = wintypes.HANDLE
    create.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    close = kernel.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL
    # CREATE_NEW (1) and share=0 make the existence test and acquisition atomic.
    # DELETE_ON_CLOSE also runs if this process terminates unexpectedly.
    handle = create(str(path), 0x40000000 | 0x10000, 0, None, 1, 0x04000000, None)
    if handle == wintypes.HANDLE(-1).value:
        error = ctypes.get_last_error()
        if error in (32, 80, 183) or (error == 5 and path.exists()):
            return None
        raise ctypes.WinError(error)

    def release() -> None:
        if not close(handle):
            raise ctypes.WinError(ctypes.get_last_error())

    return release


def _posix_claim(path: Path) -> Callable[[], None] | None:
    import fcntl

    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
    except FileExistsError:
        return None

    def release() -> None:
        try:
            if path.exists() and os.path.samestat(os.fstat(fd), path.stat()):
                path.unlink()
        finally:
            os.close(fd)

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException:
        release()
        raise
    return release


@contextmanager
def gpu_lock(path: Path = GPU_LOCK) -> Iterator[None]:
    claim = _windows_claim if os.name == "nt" else _posix_claim
    waiting = False
    while (release := claim(path)) is None:
        if not waiting:
            print("GPU busy. Waiting for the shared inference lock (15 s intervals).", flush=True)
            waiting = True
        time.sleep(POLL_SECONDS)
    try:
        yield
    finally:
        release()
