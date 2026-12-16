"""Thin Windows runtime primitives for the quota host.

Only local Win32 objects are used: a session-local mutex for single-instance
host ownership, two auto-reset events for refresh/stop requests, and a
Toolhelp process snapshot for watching editor processes (Delta and Zed by
default).  No network access and no credential reads happen here.  Non-Windows
fallbacks keep pure-Python tests importable.
"""

from __future__ import annotations

import os
import time
from typing import Callable, Iterable, Sequence

IS_WINDOWS = os.name == "nt"

HOST_MUTEX_NAME = r"Local\AiAgentQuotas.HostMutex"
REFRESH_EVENT_NAME = r"Local\AiAgentQuotas.RefreshEvent"
STOP_EVENT_NAME = r"Local\AiAgentQuotas.StopEvent"

# Single source of truth for the processes watched by default.  Any matching
# process keeps quotas visible; all must exit before the debounced hide.
DEFAULT_PROCESS_NAMES = ("delta-app.exe", "zed.exe")

ERROR_ALREADY_EXISTS = 183
EVENT_MODIFY_STATE = 0x0002
SYNCHRONIZE = 0x00100000
TH32CS_SNAPPROCESS = 0x00000002
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 0x00000102

if IS_WINDOWS:
    import ctypes
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    _CreateToolhelp32Snapshot = _kernel32.CreateToolhelp32Snapshot
    _CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _CreateToolhelp32Snapshot.restype = wintypes.HANDLE

    _Process32FirstW = _kernel32.Process32FirstW
    _Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    _Process32FirstW.restype = wintypes.BOOL

    _Process32NextW = _kernel32.Process32NextW
    _Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    _Process32NextW.restype = wintypes.BOOL

    _CloseHandle = _kernel32.CloseHandle
    _CloseHandle.argtypes = [wintypes.HANDLE]
    _CloseHandle.restype = wintypes.BOOL

    _CreateMutexW = _kernel32.CreateMutexW
    _CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    _CreateMutexW.restype = wintypes.HANDLE

    _OpenMutexW = _kernel32.OpenMutexW
    _OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    _OpenMutexW.restype = wintypes.HANDLE

    _CreateEventW = _kernel32.CreateEventW
    _CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    _CreateEventW.restype = wintypes.HANDLE

    _OpenEventW = _kernel32.OpenEventW
    _OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    _OpenEventW.restype = wintypes.HANDLE

    _SetEvent = _kernel32.SetEvent
    _SetEvent.argtypes = [wintypes.HANDLE]
    _SetEvent.restype = wintypes.BOOL

    _WaitForMultipleObjects = _kernel32.WaitForMultipleObjects
    _WaitForMultipleObjects.argtypes = [
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
        wintypes.BOOL,
        wintypes.DWORD,
    ]
    _WaitForMultipleObjects.restype = wintypes.DWORD

    _INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    def _valid_handle(handle: object) -> bool:
        return bool(handle) and handle not in (-1, _INVALID_HANDLE_VALUE)

else:
    _INVALID_HANDLE_VALUE = 0

    def _valid_handle(handle: object) -> bool:
        return bool(handle)


def _image_basename(name: object) -> str:
    text = str(name).replace("\\", "/").rsplit("/", 1)[-1].strip()
    return text.casefold()


def list_process_entries() -> list[tuple[int, str]]:
    """Return ``(pid, image name)`` pairs via a Toolhelp snapshot."""
    if not IS_WINDOWS:
        return []
    handle = _CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not _valid_handle(handle):
        return []
    entries: list[tuple[int, str]] = []
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if _Process32FirstW(handle, ctypes.byref(entry)):
            while True:
                entries.append((int(entry.th32ProcessID), str(entry.szExeFile)))
                if not _Process32NextW(handle, ctypes.byref(entry)):
                    break
    finally:
        _CloseHandle(handle)
    return entries


class ProcessWatcher:
    """Matches running image names case-insensitively and keeps all PIDs."""

    def __init__(
        self,
        names: Iterable[str] = DEFAULT_PROCESS_NAMES,
        lister: Callable[[], Sequence[tuple[int, str]]] | None = None,
    ) -> None:
        cleaned: list[str] = []
        for name in names or ():
            base = _image_basename(name)
            if not base:
                continue
            if "." not in base:
                base = f"{base}.exe"
            if base not in cleaned:
                cleaned.append(base)
        self._names: tuple[str, ...] = tuple(cleaned) or DEFAULT_PROCESS_NAMES
        self._lister = lister or list_process_entries

    @property
    def names(self) -> tuple[str, ...]:
        return self._names

    def matching_pids(self, entries: Iterable[object]) -> list[int]:
        pids: list[int] = []
        for entry in entries or ():
            try:
                pid, name = entry  # type: ignore[misc]
            except (TypeError, ValueError):
                continue
            if _image_basename(name) in self._names:
                try:
                    pids.append(int(pid))
                except (TypeError, ValueError):
                    continue
        return pids

    def running_pids(self) -> list[int]:
        try:
            entries = self._lister()
        except Exception:
            return []
        return self.matching_pids(entries)


class SingleInstanceMutex:
    """Session-local named mutex; only the first owner gets ``acquired``."""

    def __init__(self, name: str = HOST_MUTEX_NAME) -> None:
        self.name = name
        self.acquired = False
        self._handle: object | None = None
        if not IS_WINDOWS:
            self.acquired = True
            return
        handle = _CreateMutexW(None, False, name)
        error = ctypes.get_last_error()
        if not _valid_handle(handle):
            raise ctypes.WinError(error)
        if error == ERROR_ALREADY_EXISTS:
            _CloseHandle(handle)
            return
        self._handle = handle
        self.acquired = True

    def close(self) -> None:
        if IS_WINDOWS and self._handle is not None:
            _CloseHandle(self._handle)
        self._handle = None
        self.acquired = False

    def __enter__(self) -> "SingleInstanceMutex":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


class HostSignals:
    """Owns the refresh and stop auto-reset events for a running host."""

    def __init__(
        self,
        refresh_name: str = REFRESH_EVENT_NAME,
        stop_name: str = STOP_EVENT_NAME,
    ) -> None:
        self.refresh_name = refresh_name
        self.stop_name = stop_name
        self._refresh: object | None = None
        self._stop: object | None = None
        self._stop_requested = False
        if not IS_WINDOWS:
            return
        refresh = _CreateEventW(None, False, False, refresh_name)
        if not _valid_handle(refresh):
            raise ctypes.WinError(ctypes.get_last_error())
        stop = _CreateEventW(None, False, False, stop_name)
        if not _valid_handle(stop):
            error = ctypes.get_last_error()
            _CloseHandle(refresh)
            raise ctypes.WinError(error)
        self._refresh = refresh
        self._stop = stop

    def wait(self, timeout_ms: int) -> str:
        timeout = max(0, int(timeout_ms))
        if not IS_WINDOWS:
            time.sleep(timeout / 1000.0)
            return "stop" if self._stop_requested else "timeout"
        if self._refresh is None or self._stop is None:
            return "stop"
        handles = (wintypes.HANDLE * 2)(self._refresh, self._stop)
        result = _WaitForMultipleObjects(2, handles, False, timeout)
        if result == WAIT_OBJECT_0:
            return "refresh"
        if result == WAIT_OBJECT_0 + 1:
            return "stop"
        if result == WAIT_TIMEOUT:
            return "timeout"
        raise ctypes.WinError(ctypes.get_last_error())

    def request_refresh(self) -> bool:
        if not IS_WINDOWS:
            return False
        if self._refresh is None:
            return False
        return bool(_SetEvent(self._refresh))

    def request_stop(self) -> None:
        if not IS_WINDOWS:
            self._stop_requested = True
            return
        if self._stop is not None:
            _SetEvent(self._stop)

    def close(self) -> None:
        if IS_WINDOWS:
            for handle in (self._refresh, self._stop):
                if handle is not None:
                    _CloseHandle(handle)
        self._refresh = None
        self._stop = None


def signal_named_event(name: str) -> bool:
    if not IS_WINDOWS:
        return False
    handle = _OpenEventW(EVENT_MODIFY_STATE, False, name)
    if not _valid_handle(handle):
        return False
    try:
        return bool(_SetEvent(handle))
    finally:
        _CloseHandle(handle)


def signal_refresh(name: str = REFRESH_EVENT_NAME) -> bool:
    return signal_named_event(name)


def signal_stop(name: str = STOP_EVENT_NAME) -> bool:
    return signal_named_event(name)


def is_host_running(mutex_name: str = HOST_MUTEX_NAME) -> bool:
    if not IS_WINDOWS:
        return False
    handle = _OpenMutexW(SYNCHRONIZE, False, mutex_name)
    if not _valid_handle(handle):
        return False
    _CloseHandle(handle)
    return True
