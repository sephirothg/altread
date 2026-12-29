"""Native Windows sleep-prevention, single-instance guard, and auto-restart watchdog.

Launches and supervises ``main.py`` using pure Python stdlib (zero third-party
dependencies). Keeps the host system awake via Win32 ``SetThreadExecutionState``
(allowing the display to sleep naturally), blocks duplicate same-directory
instances without terminating them, and restarts ``main.py`` with capped
exponential backoff after unexpected crashes.
"""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Callable

# Win32 SetThreadExecutionState flags (system stays awake; display may turn off).
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001

# Win32 process inspection constants.
TH32CS_SNAPPROCESS = 0x00000002
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
PROCESS_QUERY_INFORMATION = 0x0400
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_VM_READ = 0x0010
STILL_ACTIVE = 259

# Win32 console control events.
CTRL_C_EVENT = 0
CTRL_BREAK_EVENT = 1
CTRL_CLOSE_EVENT = 2
CTRL_LOGOFF_EVENT = 5
CTRL_SHUTDOWN_EVENT = 6

# Windows exit codes indicating user-initiated Ctrl+C / console close termination.
WIN_CTRL_C_EXIT_UNSIGNED = 0xC000013A  # 3221225786
WIN_CTRL_C_EXIT_SIGNED = -1073741510

# Distinct watchdog exit codes.
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_ALREADY_RUNNING = 2


@dataclass(frozen=True)
class WatchdogConfig:
    """Configuration parameters for MonitorWatchdog."""

    base_dir: Path
    target_script: Path
    target_args: tuple[str, ...] = ()
    python_executable: str = sys.executable
    lock_path: Path | None = None
    log_path: Path | None = None
    initial_backoff_seconds: float = 10.0
    max_backoff_seconds: float = 60.0
    backoff_multiplier: float = 2.0
    stable_reset_seconds: float = 300.0
    graceful_shutdown_timeout_seconds: float = 15.0
    wait_existing_seconds: float = 5.0
    wait_poll_interval_seconds: float = 0.5
    max_restarts: int | None = None
    prevent_sleep: bool = True

    @property
    def resolved_lock_path(self) -> Path:
        return self.lock_path or (self.base_dir / "data" / "monitor_watchdog.lock")

    @property
    def resolved_log_path(self) -> Path:
        return self.log_path or (self.base_dir / "logs" / "watchdog.log")


@dataclass(frozen=True)
class ExistingInstance:
    """Represents a detected live monitor or watchdog instance in the same directory."""

    pid: int
    kind: str  # "watchdog" | "monitor"
    source: str  # "lockfile" | "process_scan"
    detail: str = ""


class WatchdogLogger:
    """Lightweight timestamped logger writing to logs/watchdog.log and stdout."""

    def __init__(self, log_path: Path, *, echo: bool = True) -> None:
        self.log_path = log_path
        self.echo = echo
        self._lock = threading.Lock()

    def log(self, level: str, message: str) -> None:
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"{timestamp} | {level:<5} | {message}"
        with self._lock:
            if self.echo:
                try:
                    print(line, flush=True)
                except OSError:
                    pass
            try:
                self.log_path.parent.mkdir(parents=True, exist_ok=True)
                with self.log_path.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
            except OSError:
                pass

    def info(self, message: str) -> None:
        self.log("INFO", message)

    def warning(self, message: str) -> None:
        self.log("WARN", message)

    def error(self, message: str) -> None:
        self.log("ERROR", message)


class SleepPreventer:
    """In-process Win32 sleep prevention via SetThreadExecutionState.

    Prevents automatic system sleep while active without altering Windows power
    plans or preventing the monitor/display from turning off naturally.
    """

    def __init__(self) -> None:
        self._active = False
        self._kernel32 = None
        if sys.platform == "win32":
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.SetThreadExecutionState.argtypes = [ctypes.c_uint32]
            kernel32.SetThreadExecutionState.restype = ctypes.c_uint32
            self._kernel32 = kernel32

    @property
    def active(self) -> bool:
        return self._active

    def enable(self) -> int:
        """Enable ES_CONTINUOUS | ES_SYSTEM_REQUIRED. Returns previous state (non-zero on Windows)."""
        if self._kernel32 is None:
            self._active = True
            return 1
        flags = ES_CONTINUOUS | ES_SYSTEM_REQUIRED
        prev_state = int(self._kernel32.SetThreadExecutionState(flags))
        if prev_state == 0:
            err = ctypes.get_last_error()
            raise OSError(err, f"SetThreadExecutionState(enable) failed with Win32 error {err}")
        self._active = True
        return prev_state

    def disable(self) -> int:
        """Restore default thread execution state (ES_CONTINUOUS)."""
        if self._kernel32 is None:
            self._active = False
            return 1
        prev_state = int(self._kernel32.SetThreadExecutionState(ES_CONTINUOUS))
        self._active = False
        if prev_state == 0:
            err = ctypes.get_last_error()
            raise OSError(err, f"SetThreadExecutionState(disable) failed with Win32 error {err}")
        return prev_state

    def __enter__(self) -> SleepPreventer:
        self.enable()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._active:
            try:
                self.disable()
            except OSError:
                pass


def _normalize_path(path: str | Path) -> str:
    return os.path.normcase(os.path.realpath(os.fspath(path)))


def _split_windows_cmdline(cmdline: str) -> list[str]:
    """Split a Windows command line using CommandLineToArgvW (fallback to shlex)."""
    if not cmdline:
        return []
    if sys.platform == "win32":
        try:
            shell32 = ctypes.WinDLL("shell32", use_last_error=True)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            shell32.CommandLineToArgvW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
            shell32.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
            kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
            kernel32.LocalFree.restype = wintypes.HLOCAL

            argc = ctypes.c_int(0)
            argv_ptr = shell32.CommandLineToArgvW(cmdline, ctypes.byref(argc))
            if argv_ptr:
                try:
                    return [argv_ptr[i] for i in range(argc.value)]
                finally:
                    kernel32.LocalFree(argv_ptr)
        except Exception:
            pass
    try:
        return [tok.strip('"') for tok in shlex.split(cmdline, posix=False)]
    except ValueError:
        return [tok.strip('"') for tok in cmdline.split()]


def extract_python_script_path(argv: list[str], cwd: str | None) -> Path | None:
    """Extract the resolved Python script path from a python process argv + cwd."""
    if len(argv) < 2:
        return None
    skip_next = False
    for token in argv[1:]:
        if skip_next:
            skip_next = False
            continue
        cleaned = token.strip().strip('"')
        if not cleaned:
            continue
        if cleaned in ("-c", "-m"):
            return None
        if cleaned in ("-W", "-X", "--check-hash-based-pycs"):
            skip_next = True
            continue
        if cleaned.startswith("-"):
            continue
        candidate = Path(cleaned)
        if not candidate.is_absolute():
            if not cwd:
                return None
            candidate = Path(cwd) / candidate
        return candidate
    return None


def extract_flag_value(argv: list[str], flag: str) -> str | None:
    """Return value for ``--flag VALUE`` or ``--flag=VALUE`` in argv, if present."""
    for idx, token in enumerate(argv[1:], start=1):
        if token == flag and idx + 1 < len(argv):
            return argv[idx + 1].strip().strip('"')
        if token.startswith(flag + "="):
            return token.split("=", 1)[1].strip().strip('"')
    return None


def is_pid_alive(pid: int) -> bool:
    """Return True if a process with the given PID is currently active."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            err = ctypes.get_last_error()
            # ERROR_ACCESS_DENIED (5) means the process exists but belongs to another privilege level.
            return err == 5
        try:
            exit_code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def get_process_creation_time(pid: int) -> int | None:
    """Return Windows FILETIME 64-bit process creation timestamp (or None if unavailable)."""
    if sys.platform != "win32" or pid <= 0:
        return None
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        creation = wintypes.FILETIME()
        exit_t = wintypes.FILETIME()
        kernel_t = wintypes.FILETIME()
        user_t = wintypes.FILETIME()
        if not kernel32.GetProcessTimes(
            handle,
            ctypes.byref(creation),
            ctypes.byref(exit_t),
            ctypes.byref(kernel_t),
            ctypes.byref(user_t),
        ):
            return None
        return (creation.dwHighDateTime << 32) | creation.dwLowDateTime
    finally:
        kernel32.CloseHandle(handle)


def get_process_image_name(pid: int) -> str | None:
    """Return full executable path for a PID on Windows (or None if inaccessible)."""
    if sys.platform != "win32" or pid <= 0:
        return None
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        size = wintypes.DWORD(32768)
        buf = ctypes.create_unicode_buffer(size.value)
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return None
        return buf.value
    finally:
        kernel32.CloseHandle(handle)


def _list_windows_python_pids() -> list[int]:
    """Enumerate running Python PIDs using CreateToolhelp32Snapshot (zero subprocesses)."""
    if sys.platform != "win32":
        return []

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == INVALID_HANDLE_VALUE:
        return []
    pids: list[int] = []
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if not kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            return []
        while True:
            exe = entry.szExeFile.lower()
            if exe.startswith("python"):
                pids.append(int(entry.th32ProcessID))
            if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                break
    finally:
        kernel32.CloseHandle(snapshot)
    return pids


def _read_windows_process_cwd_and_cmdline(pid: int) -> tuple[str | None, str | None]:
    """Read (cwd, cmdline) of a same-user 64-bit Windows process via PEB (read-only)."""
    if sys.platform != "win32" or ctypes.sizeof(ctypes.c_void_p) != 8 or pid <= 0:
        return None, None

    class PROCESS_BASIC_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("Reserved1", ctypes.c_void_p),
            ("PebBaseAddress", ctypes.c_void_p),
            ("Reserved2", ctypes.c_void_p * 2),
            ("UniqueProcessId", ctypes.c_void_p),
            ("Reserved3", ctypes.c_void_p),
        ]

    class UNICODE_STRING(ctypes.Structure):
        _fields_ = [
            ("Length", wintypes.USHORT),
            ("MaximumLength", wintypes.USHORT),
            ("Buffer", ctypes.c_void_p),
        ]

    ntdll = ctypes.WinDLL("ntdll")
    ntdll.NtQueryInformationProcess.argtypes = [
        wintypes.HANDLE,
        wintypes.ULONG,
        ctypes.c_void_p,
        wintypes.ULONG,
        ctypes.POINTER(wintypes.ULONG),
    ]
    ntdll.NtQueryInformationProcess.restype = ctypes.c_long
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.ReadProcessMemory.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    kernel32.ReadProcessMemory.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    handle = kernel32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, pid)
    if not handle:
        return None, None
    try:
        pbi = PROCESS_BASIC_INFORMATION()
        ret_len = wintypes.ULONG(0)
        status = ntdll.NtQueryInformationProcess(
            handle, 0, ctypes.byref(pbi), ctypes.sizeof(pbi), ctypes.byref(ret_len)
        )
        if status != 0 or not pbi.PebBaseAddress:
            return None, None

        proc_params_ptr = ctypes.c_void_p()
        bytes_read = ctypes.c_size_t(0)
        # 64-bit PEB: ProcessParameters pointer is at offset 0x20.
        if not kernel32.ReadProcessMemory(
            handle,
            ctypes.c_void_p(pbi.PebBaseAddress + 0x20),
            ctypes.byref(proc_params_ptr),
            ctypes.sizeof(proc_params_ptr),
            ctypes.byref(bytes_read),
        ) or not proc_params_ptr.value:
            return None, None

        def _read_unicode_string(offset: int) -> str | None:
            us = UNICODE_STRING()
            if not kernel32.ReadProcessMemory(
                handle,
                ctypes.c_void_p(proc_params_ptr.value + offset),
                ctypes.byref(us),
                ctypes.sizeof(us),
                ctypes.byref(bytes_read),
            ):
                return None
            if us.Length == 0 or not us.Buffer:
                return ""
            char_count = us.Length // 2
            buf = ctypes.create_unicode_buffer(char_count + 1)
            if not kernel32.ReadProcessMemory(
                handle,
                ctypes.c_void_p(us.Buffer),
                buf,
                us.Length,
                ctypes.byref(bytes_read),
            ):
                return None
            return buf.value

        # 64-bit RTL_USER_PROCESS_PARAMETERS: CurrentDirectory.DosPath @ 0x38, CommandLine @ 0x70.
        cwd = _read_unicode_string(0x38)
        cmdline = _read_unicode_string(0x70)
        return cwd, cmdline
    except Exception:
        return None, None
    finally:
        kernel32.CloseHandle(handle)


def scan_running_same_dir_instances(
    base_dir: Path,
    target_script: Path,
    *,
    exclude_pids: set[int] | None = None,
    watchdog_script: Path | None = None,
) -> list[ExistingInstance]:
    """Scan live Windows Python processes for same-directory main.py or watchdog.py."""
    if sys.platform != "win32":
        return []
    excluded = set(exclude_pids or set())
    excluded.add(os.getpid())

    norm_base = _normalize_path(base_dir)
    norm_target = _normalize_path(target_script)
    norm_watchdog = _normalize_path(watchdog_script or Path(__file__))

    matches: list[ExistingInstance] = []
    for pid in _list_windows_python_pids():
        if pid in excluded:
            continue
        cwd, cmdline = _read_windows_process_cwd_and_cmdline(pid)
        if not cmdline:
            continue
        argv = _split_windows_cmdline(cmdline)
        script_path = extract_python_script_path(argv, cwd)
        if script_path is None:
            continue
        try:
            norm_script = _normalize_path(script_path)
        except OSError:
            continue

        if norm_script == norm_target:
            matches.append(
                ExistingInstance(
                    pid=pid,
                    kind="monitor",
                    source="process_scan",
                    detail=cmdline,
                )
            )
            continue

        if norm_script == norm_watchdog:
            # Ignore read-only probe invocations (e.g. watchdog.py --check-only).
            if "--check-only" in argv[1:]:
                continue
            explicit_base = extract_flag_value(argv, "--base-dir")
            effective_base = explicit_base or cwd or str(script_path.parent)
            try:
                if _normalize_path(effective_base) == norm_base:
                    matches.append(
                        ExistingInstance(
                            pid=pid,
                            kind="watchdog",
                            source="process_scan",
                            detail=cmdline,
                        )
                    )
            except OSError:
                continue
    return matches


class InstanceGuard:
    """Single-instance lockfile + live process detector with stale-lock recovery."""

    def __init__(
        self,
        base_dir: Path,
        target_script: Path,
        lock_path: Path,
        *,
        pid_alive_fn: Callable[[int], bool] = is_pid_alive,
        creation_time_fn: Callable[[int], int | None] = get_process_creation_time,
        image_name_fn: Callable[[int], str | None] = get_process_image_name,
        process_scanner_fn: Callable[..., list[ExistingInstance]] = scan_running_same_dir_instances,
    ) -> None:
        self.base_dir = base_dir
        self.target_script = target_script
        self.lock_path = lock_path
        self._pid_alive = pid_alive_fn
        self._creation_time = creation_time_fn
        self._image_name = image_name_fn
        self._process_scanner = process_scanner_fn
        self._owned = False
        self._owner_pid = os.getpid()
        self._owner_creation_time = self._creation_time(self._owner_pid)

    def _read_lock_data(self) -> dict[str, Any] | None:
        if not self.lock_path.exists():
            return None
        try:
            raw = self.lock_path.read_text(encoding="utf-8")
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else None
        except (OSError, json.JSONDecodeError):
            return None

    def _is_recorded_pid_live(self, pid: Any, recorded_creation_time: Any) -> bool:
        if not isinstance(pid, int) or pid <= 0 or pid == self._owner_pid:
            return False
        if not self._pid_alive(pid):
            return False
        if isinstance(recorded_creation_time, int) and recorded_creation_time > 0:
            actual_ct = self._creation_time(pid)
            if actual_ct is not None and actual_ct != recorded_creation_time:
                return False
        else:
            # No creation timestamp recorded: verify executable is still Python when accessible.
            img = self._image_name(pid)
            if img is not None and "python" not in Path(img).name.lower():
                return False
        return True

    def detect_existing(self) -> tuple[ExistingInstance | None, bool]:
        """Inspect lockfile and live processes without mutating state.

        Returns ``(existing_instance_or_none, lockfile_is_stale)``.
        """
        lock_is_stale = False
        if self.lock_path.exists():
            data = self._read_lock_data()
            if data is None:
                lock_is_stale = True
            else:
                wd_pid = data.get("watchdog_pid")
                wd_ct = data.get("watchdog_creation_time")
                if self._is_recorded_pid_live(wd_pid, wd_ct):
                    return (
                        ExistingInstance(
                            pid=int(wd_pid),
                            kind="watchdog",
                            source="lockfile",
                            detail=f"lock={self.lock_path}",
                        ),
                        False,
                    )
                child_pid = data.get("child_pid")
                child_ct = data.get("child_creation_time")
                if self._is_recorded_pid_live(child_pid, child_ct):
                    return (
                        ExistingInstance(
                            pid=int(child_pid),
                            kind="monitor",
                            source="lockfile",
                            detail=f"lock={self.lock_path}",
                        ),
                        False,
                    )
                lock_is_stale = True

        scanned = self._process_scanner(
            self.base_dir,
            self.target_script,
            exclude_pids={self._owner_pid},
        )
        if scanned:
            return scanned[0], lock_is_stale
        return None, lock_is_stale

    def acquire(self) -> tuple[bool, ExistingInstance | None, str | None]:
        """Atomically acquire single-instance lock.

        Returns ``(acquired, conflict_instance, stale_cleanup_note)``.
        """
        conflict, lock_is_stale = self.detect_existing()
        if conflict is not None:
            return False, conflict, None

        stale_note: str | None = None
        if lock_is_stale and self.lock_path.exists():
            old_data = self._read_lock_data() or {}
            old_pid = old_data.get("watchdog_pid") or old_data.get("child_pid")
            try:
                self.lock_path.unlink()
                stale_note = f"Cleared stale lockfile {self.lock_path} (previous pid={old_pid})"
            except OSError:
                pass

        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        payload = self._build_payload(child_pid=None, child_creation_time=None)
        encoded = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")

        try:
            fd = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            # Another instance raced us during startup; re-check without killing anything.
            conflict_after, _ = self.detect_existing()
            if conflict_after is None:
                data = self._read_lock_data() or {}
                raced_pid = int(data.get("watchdog_pid") or data.get("child_pid") or 0)
                conflict_after = ExistingInstance(
                    pid=raced_pid,
                    kind="watchdog",
                    source="lockfile",
                    detail=f"lock={self.lock_path}",
                )
            return False, conflict_after, stale_note

        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(encoded)
        except OSError:
            try:
                self.lock_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

        self._owned = True
        return True, None, stale_note

    def update_child(self, child_pid: int | None) -> None:
        """Update the lockfile with the active child PID (atomic replace)."""
        if not self._owned:
            return
        child_ct = self._creation_time(child_pid) if child_pid else None
        payload = self._build_payload(child_pid=child_pid, child_creation_time=child_ct)
        tmp_path = self.lock_path.with_suffix(".lock.tmp")
        try:
            tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp_path, self.lock_path)
        except OSError:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    def release(self) -> None:
        """Release lockfile if still owned by this watchdog PID."""
        if not self._owned:
            return
        try:
            data = self._read_lock_data()
            if data is None or data.get("watchdog_pid") == self._owner_pid:
                self.lock_path.unlink(missing_ok=True)
        except OSError:
            pass
        finally:
            self._owned = False

    def _build_payload(
        self, *, child_pid: int | None, child_creation_time: int | None
    ) -> dict[str, Any]:
        return {
            "watchdog_pid": self._owner_pid,
            "watchdog_creation_time": self._owner_creation_time,
            "child_pid": child_pid,
            "child_creation_time": child_creation_time,
            "base_dir": str(self.base_dir),
            "target_script": str(self.target_script),
            "started_at": datetime.now().isoformat(timespec="seconds"),
        }


def compute_backoff_seconds(
    consecutive_failures: int,
    *,
    initial_seconds: float = 10.0,
    max_seconds: float = 60.0,
    multiplier: float = 2.0,
) -> float:
    """Calculate capped exponential backoff delay for the N-th consecutive failure."""
    attempt = max(1, consecutive_failures)
    delay = initial_seconds * (multiplier ** (attempt - 1))
    return min(max_seconds, delay)


def is_user_interrupt_exit(exit_code: int) -> bool:
    """Return True if exit_code indicates normal stop or Windows Ctrl+C / close."""
    return exit_code in (0, -2, 130, WIN_CTRL_C_EXIT_UNSIGNED, WIN_CTRL_C_EXIT_SIGNED)


class MonitorWatchdog:
    """Supervises main.py with sleep prevention, single-instance guard, and auto-restart."""

    def __init__(
        self,
        config: WatchdogConfig,
        *,
        sleep_preventer: SleepPreventer | None = None,
        instance_guard: InstanceGuard | None = None,
        logger: WatchdogLogger | None = None,
        popen_factory: Callable[..., subprocess.Popen[Any]] = subprocess.Popen,
        monotonic_fn: Callable[[], float] = time.monotonic,
        install_signal_handlers: bool = True,
    ) -> None:
        self.config = config
        self.sleep_preventer = sleep_preventer or SleepPreventer()
        self.instance_guard = instance_guard or InstanceGuard(
            base_dir=config.base_dir,
            target_script=config.target_script,
            lock_path=config.resolved_lock_path,
        )
        self.logger = logger or WatchdogLogger(config.resolved_log_path)
        self._popen = popen_factory
        self._monotonic = monotonic_fn
        self._install_signal_handlers = install_signal_handlers

        self._stop_event = threading.Event()
        self._cleanup_done = threading.Event()
        self._active_child: subprocess.Popen[Any] | None = None
        self._console_handler_ref: Any = None

    def request_stop(self, reason: str = "signal") -> None:
        if not self._stop_event.is_set():
            self.logger.info(f"收到退出信号（{reason}），准备优雅停止监控子进程...")
            self._stop_event.set()

    def _register_handlers(self) -> tuple[Any, Any, Any]:
        prev_sigint = signal.getsignal(signal.SIGINT)
        prev_sigterm = signal.getsignal(signal.SIGTERM) if hasattr(signal, "SIGTERM") else None
        prev_sigbreak = signal.getsignal(signal.SIGBREAK) if hasattr(signal, "SIGBREAK") else None

        def _handle_sig(signum: int, _frame: Any) -> None:
            self.request_stop(f"signal={signum}")

        signal.signal(signal.SIGINT, _handle_sig)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, _handle_sig)
        if hasattr(signal, "SIGBREAK"):
            signal.signal(signal.SIGBREAK, _handle_sig)

        if sys.platform == "win32":
            self._register_windows_console_handler()
        return prev_sigint, prev_sigterm, prev_sigbreak

    def _restore_handlers(self, previous: tuple[Any, Any, Any]) -> None:
        prev_sigint, prev_sigterm, prev_sigbreak = previous
        try:
            signal.signal(signal.SIGINT, prev_sigint)
            if prev_sigterm is not None and hasattr(signal, "SIGTERM"):
                signal.signal(signal.SIGTERM, prev_sigterm)
            if prev_sigbreak is not None and hasattr(signal, "SIGBREAK"):
                signal.signal(signal.SIGBREAK, prev_sigbreak)
        except (ValueError, OSError):
            pass
        if sys.platform == "win32" and self._console_handler_ref is not None:
            try:
                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel32.SetConsoleCtrlHandler.argtypes = [ctypes.c_void_p, wintypes.BOOL]
                kernel32.SetConsoleCtrlHandler.restype = wintypes.BOOL
                kernel32.SetConsoleCtrlHandler(self._console_handler_ref, False)
            except Exception:
                pass
            self._console_handler_ref = None

    def _register_windows_console_handler(self) -> None:
        handler_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)

        def _console_ctrl_handler(ctrl_type: int) -> bool:
            if ctrl_type in (CTRL_C_EVENT, CTRL_BREAK_EVENT):
                self._stop_event.set()
                return False  # Let Python SIGINT & child console process handle Ctrl+C naturally.
            if ctrl_type in (CTRL_CLOSE_EVENT, CTRL_LOGOFF_EVENT, CTRL_SHUTDOWN_EVENT):
                self._stop_event.set()
                # Allow main loop a brief window to stop child, release sleep flag, and remove lock.
                self._cleanup_done.wait(timeout=3.5)
                return False
            return False

        self._console_handler_ref = handler_type(_console_ctrl_handler)
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.SetConsoleCtrlHandler.argtypes = [handler_type, wintypes.BOOL]
            kernel32.SetConsoleCtrlHandler.restype = wintypes.BOOL
            kernel32.SetConsoleCtrlHandler(self._console_handler_ref, True)
        except Exception:
            self._console_handler_ref = None

    def _terminate_child_gracefully(self, proc: subprocess.Popen[Any]) -> None:
        if proc.poll() is not None:
            return
        deadline = self._monotonic() + max(0.5, self.config.graceful_shutdown_timeout_seconds)
        # On Ctrl+C in a shared Windows console, the child already received CTRL_C_EVENT.
        # Give it a short window first, then issue terminate(), then kill() if stuck.
        soft_wait = min(deadline, self._monotonic() + 3.0)
        while self._monotonic() < soft_wait:
            if proc.poll() is not None:
                return
            time.sleep(0.1)

        if proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass
        while self._monotonic() < deadline:
            if proc.poll() is not None:
                return
            time.sleep(0.1)

        if proc.poll() is None:
            self.logger.warning(f"子进程 PID={proc.pid} 优雅退出超时，执行强制终止。")
            try:
                proc.kill()
                proc.wait(timeout=5.0)
            except (OSError, subprocess.SubprocessError):
                pass

    def run(self) -> int:
        """Run the watchdog loop until user interrupt, normal exit, or max_restarts."""
        self._cleanup_done.clear()
        acquired, conflict, stale_note = self.instance_guard.acquire()
        if stale_note:
            self.logger.warning(stale_note)

        # Quick-restart grace wait: if user closed the old window and immediately reopened
        # within a few seconds, poll every 0.5s up to wait_existing_seconds (default 5.0s)
        # before rejecting startup as a duplicate instance.
        if not acquired and self.config.wait_existing_seconds > 0:
            wait_total = max(0.0, float(self.config.wait_existing_seconds))
            poll_step = max(0.05, float(self.config.wait_poll_interval_seconds))
            first_pid = conflict.pid if conflict is not None else 0
            first_kind = (
                "守护进程 (watchdog.py)"
                if (conflict is not None and conflict.kind == "watchdog")
                else "监控主进程 (main.py)"
            )
            self.logger.info(
                f"检测到同目录已有{first_kind} PID={first_pid}，等待最多 {wait_total:.1f}s 确认旧实例是否正在退出..."
            )
            wait_start = self._monotonic()
            deadline = wait_start + wait_total
            while not acquired and not self._stop_event.is_set():
                remaining = deadline - self._monotonic()
                if remaining <= 0:
                    break
                if self._stop_event.wait(timeout=min(poll_step, remaining)):
                    break
                acquired, conflict, retry_stale_note = self.instance_guard.acquire()
                if retry_stale_note:
                    self.logger.warning(retry_stale_note)
            if acquired:
                elapsed_wait = max(0.0, self._monotonic() - wait_start)
                self.logger.info(
                    f"旧实例 PID={first_pid} 已在 {elapsed_wait:.2f}s 内退出，继续正常拉起新监控。"
                )

        if not acquired:
            assert conflict is not None
            kind_label = "守护进程 (watchdog.py)" if conflict.kind == "watchdog" else "监控主进程 (main.py)"
            self.logger.warning(
                f"检测到同目录已有运行中的{kind_label}：PID={conflict.pid} "
                f"(来源={conflict.source})，拒绝重复启动以避免撞写 data/ 状态文件。"
            )
            print(
                "\n[防双开保护] 检测到当前目录已有监控实例正在运行！\n"
                f"  - 已有实例类型: {kind_label}\n"
                f"  - 已有实例 PID : {conflict.pid}\n"
                f"  - 监控目录     : {self.config.base_dir}\n"
                "  - 处理方式     : 已安全退出本次启动（未干扰或强杀现有实盘进程）。\n"
                "  - 如需重启     : 请先在原监控窗口按 Ctrl+C 或关闭窗口后再双击启动。\n",
                flush=True,
            )
            self._cleanup_done.set()
            return EXIT_ALREADY_RUNNING

        prev_handlers: tuple[Any, Any, Any] | None = None
        sleep_enabled = False
        try:
            if self._install_signal_handlers:
                prev_handlers = self._register_handlers()

            if self.config.prevent_sleep:
                prev_state = self.sleep_preventer.enable()
                sleep_enabled = True
                self.logger.info(
                    f"防休眠已启用 (SetThreadExecutionState=ES_CONTINUOUS|ES_SYSTEM_REQUIRED, "
                    f"prev=0x{prev_state:08X}；允许屏幕自然熄屏，退出后自动恢复系统休眠)"
                )

            self.logger.info(
                f"监控守护已启动 | watchdog_pid={os.getpid()} | base_dir={self.config.base_dir} | "
                f"target={self.config.target_script.name}"
            )

            consecutive_failures = 0
            restarts_performed = 0
            launch_count = 0

            while not self._stop_event.is_set():
                launch_count += 1
                cmd = [
                    self.config.python_executable,
                    str(self.config.target_script),
                    *self.config.target_args,
                ]
                started_at = self._monotonic()
                self.logger.info(f"启动监控子进程 (第 {launch_count} 次): {' '.join(cmd)}")
                proc = self._popen(cmd, cwd=str(self.config.base_dir))
                self._active_child = proc
                self.instance_guard.update_child(proc.pid)

                # Wait for child while staying responsive to stop signals.
                try:
                    while True:
                        exit_code = proc.poll()
                        if exit_code is not None:
                            break
                        if self._stop_event.is_set():
                            self._terminate_child_gracefully(proc)
                            exit_code = proc.poll()
                            break
                        self._stop_event.wait(timeout=0.25)
                except KeyboardInterrupt:
                    self.request_stop("KeyboardInterrupt")
                    self._terminate_child_gracefully(proc)
                    exit_code = proc.poll()

                uptime_seconds = max(0.0, self._monotonic() - started_at)
                self._active_child = None
                self.instance_guard.update_child(None)

                if self._stop_event.is_set():
                    self.logger.info(
                        f"用户主动退出 | child_pid={proc.pid} | exit_code={exit_code} | "
                        f"uptime={uptime_seconds:.1f}s"
                    )
                    return EXIT_OK

                if exit_code is None or is_user_interrupt_exit(exit_code):
                    self.logger.info(
                        f"监控子进程正常/中断退出 | child_pid={proc.pid} | exit_code={exit_code} | "
                        f"uptime={uptime_seconds:.1f}s（不再自动重启）"
                    )
                    return EXIT_OK

                # Abnormal crash path.
                reset_msg = ""
                if uptime_seconds >= self.config.stable_reset_seconds and consecutive_failures > 0:
                    consecutive_failures = 0
                    reset_msg = (
                        f"（此前稳定运行 {uptime_seconds:.1f}s >= "
                        f"{self.config.stable_reset_seconds:.0f}s，退避计数已重置）"
                    )

                consecutive_failures += 1
                if self.config.max_restarts is not None and restarts_performed >= self.config.max_restarts:
                    self.logger.error(
                        f"监控子进程异常退出 | child_pid={proc.pid} | exit_code={exit_code} | "
                        f"uptime={uptime_seconds:.1f}s | 已达到最大重启次数 ({self.config.max_restarts})，守护退出。"
                    )
                    return int(exit_code) if exit_code != 0 else EXIT_ERROR

                delay = compute_backoff_seconds(
                    consecutive_failures,
                    initial_seconds=self.config.initial_backoff_seconds,
                    max_seconds=self.config.max_backoff_seconds,
                    multiplier=self.config.backoff_multiplier,
                )
                self.logger.error(
                    f"监控子进程异常退出 | child_pid={proc.pid} | exit_code={exit_code} | "
                    f"uptime={uptime_seconds:.1f}s | 连续异常={consecutive_failures} 次{reset_msg} | "
                    f"将在 {delay:.1f}s 后自动重启..."
                )
                restarts_performed += 1
                if self._stop_event.wait(timeout=delay):
                    self.logger.info("退避等待期间收到退出信号，取消重启并退出。")
                    return EXIT_OK

            return EXIT_OK
        finally:
            if self._active_child is not None:
                self._terminate_child_gracefully(self._active_child)
                self._active_child = None
            if sleep_enabled:
                try:
                    prev = self.sleep_preventer.disable()
                    self.logger.info(
                        f"防休眠已释放 (SetThreadExecutionState=ES_CONTINUOUS, prev=0x{prev:08X}；系统恢复正常休眠策略)"
                    )
                except OSError as exc:
                    self.logger.warning(f"释放防休眠状态失败: {exc}")
            self.instance_guard.release()
            if prev_handlers is not None:
                self._restore_handlers(prev_handlers)
            self._cleanup_done.set()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Altcoin monitor watchdog: anti-sleep, single-instance guard, and crash auto-restart."
    )
    parser.add_argument(
        "--base-dir",
        default=None,
        help="Monitor project root directory (default: directory containing watchdog.py)",
    )
    parser.add_argument(
        "--target",
        default="main.py",
        help="Target Python script relative to base-dir (default: main.py)",
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="Read-only single-instance check without modifying lockfiles, logs, or launching child",
    )
    parser.add_argument(
        "--no-prevent-sleep",
        action="store_true",
        help="Disable Win32 SetThreadExecutionState sleep prevention",
    )
    parser.add_argument(
        "--initial-backoff",
        type=float,
        default=10.0,
        help="Initial crash restart backoff in seconds (default: 10)",
    )
    parser.add_argument(
        "--max-backoff",
        type=float,
        default=60.0,
        help="Maximum crash restart backoff in seconds (default: 60)",
    )
    parser.add_argument(
        "--stable-reset",
        type=float,
        default=300.0,
        help="Stable uptime in seconds after which failure backoff resets (default: 300)",
    )
    parser.add_argument(
        "--wait-existing",
        type=float,
        default=5.0,
        help="Seconds to wait for an exiting same-dir instance before rejecting startup (default: 5.0)",
    )
    parser.add_argument(
        "--max-restarts",
        type=int,
        default=None,
        help="Optional cap on auto-restarts (default: unlimited)",
    )
    parser.add_argument(
        "target_args",
        nargs=argparse.REMAINDER,
        help="Optional arguments forwarded to target script (prefix with --)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    base_dir = Path(args.base_dir).resolve() if args.base_dir else Path(__file__).resolve().parent
    target_script = Path(args.target)
    if not target_script.is_absolute():
        target_script = (base_dir / target_script).resolve()

    forwarded = list(args.target_args)
    if forwarded and forwarded[0] == "--":
        forwarded = forwarded[1:]

    config = WatchdogConfig(
        base_dir=base_dir,
        target_script=target_script,
        target_args=tuple(forwarded),
        initial_backoff_seconds=max(0.0, args.initial_backoff),
        max_backoff_seconds=max(0.0, args.max_backoff),
        stable_reset_seconds=max(0.0, args.stable_reset),
        wait_existing_seconds=max(0.0, args.wait_existing),
        max_restarts=args.max_restarts,
        prevent_sleep=not args.no_prevent_sleep,
    )

    if args.check_only:
        guard = InstanceGuard(
            base_dir=config.base_dir,
            target_script=config.target_script,
            lock_path=config.resolved_lock_path,
        )
        existing, lock_stale = guard.detect_existing()
        if existing is not None:
            print(
                f"EXISTING_INSTANCE | kind={existing.kind} | pid={existing.pid} | "
                f"source={existing.source} | base_dir={config.base_dir}"
            )
            return EXIT_ALREADY_RUNNING
        print(
            f"NO_EXISTING_INSTANCE | stale_lock={lock_stale} | base_dir={config.base_dir}"
        )
        return EXIT_OK

    watchdog = MonitorWatchdog(config)
    return watchdog.run()


if __name__ == "__main__":
    raise SystemExit(main())
