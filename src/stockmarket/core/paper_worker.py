"""Local single-owner paper-worker lease; not a distributed account coordinator."""

from __future__ import annotations

import os
from pathlib import Path
from typing import BinaryIO
from hashlib import sha256
from threading import Lock


_owned_paths: set[str] = set()
_owned_paths_lock = Lock()


class PaperWorkerLease:
    def __init__(self, database_path: str, *, machine_wide: bool = False) -> None:
        self._file: BinaryIO | None = None
        self._win_mutex = None
        self._win_kernel32 = None
        if database_path == ":memory:":
            return
        path = Path(database_path).resolve()
        self._ownership_key = str(path).casefold()
        with _owned_paths_lock:
            if self._ownership_key in _owned_paths:
                raise ValueError("PAPER_WORKER_ALREADY_OWNED: use a separate database/account")
            _owned_paths.add(self._ownership_key)
        handle: BinaryIO | None = None
        try:
            handle = path.with_name(path.name + ".paper-worker.lock").open("a+b")
            handle.seek(0, 2)
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            if os.name == "nt" and machine_wide:
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            if os.name == "nt":
                # A named mutex provides kernel-managed ownership and an explicit
                # WAIT_ABANDONED recovery path when a Windows worker is terminated.
                import ctypes
                from ctypes import wintypes

                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                create_mutex = kernel32.CreateMutexW
                create_mutex.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
                create_mutex.restype = wintypes.HANDLE
                kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
                kernel32.WaitForSingleObject.restype = wintypes.DWORD
                kernel32.ReleaseMutex.argtypes = (wintypes.HANDLE,)
                kernel32.ReleaseMutex.restype = wintypes.BOOL
                kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
                kernel32.CloseHandle.restype = wintypes.BOOL
                mutex_name = "Local\\stockmarket-paper-worker-" + sha256(
                    str(path).casefold().encode("utf-8")).hexdigest()
                mutex_handle = create_mutex(None, False, mutex_name)
                if not mutex_handle:
                    raise OSError(ctypes.get_last_error(), "CreateMutexW failed")
                result = kernel32.WaitForSingleObject(mutex_handle, 0)
                if result not in (0, 0x80):  # WAIT_OBJECT_0 or WAIT_ABANDONED
                    kernel32.CloseHandle(mutex_handle)
                    raise OSError("paper worker mutex is already owned")
                self._win_mutex = mutex_handle
                self._win_kernel32 = kernel32
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if handle is not None:
                handle.close()
            with _owned_paths_lock:
                _owned_paths.discard(self._ownership_key)
            raise ValueError("PAPER_WORKER_ALREADY_OWNED: use a separate database/account") from exc
        except BaseException:
            if handle is not None:
                handle.close()
            with _owned_paths_lock:
                _owned_paths.discard(self._ownership_key)
            raise
        self._file = handle

    def close(self) -> None:
        if self._file is None:
            return
        handle, self._file = self._file, None
        if os.name == "nt":
            if self._win_mutex is not None and self._win_kernel32 is not None:
                self._win_kernel32.ReleaseMutex(self._win_mutex)
                self._win_kernel32.CloseHandle(self._win_mutex)
                self._win_mutex = None
                self._win_kernel32 = None
        else:
            handle.seek(0)
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()
        with _owned_paths_lock:
            _owned_paths.discard(self._ownership_key)
