"""foundry_platform: the one place that knows which OS Foundry runs on.

docs/DISTRIBUTED_FOUNDRY.md §7.1 (phase a, Victor 2026-11-27 "Approve, start a"). The
coordinator, the Foundry Client and (from phase b) the slot's lane agent share one code base
for Windows and Linux; every "which OS is this" question in them goes through here, so a
Windows slot and a Linux junction need no forks in the logic.

Rules:
  * stdlib only, importable before anything else (the slot runs it from /opt/foundry);
  * every predicate is read at CALL time (`is_windows()` looks at sys.platform each time), so a
    test that patches sys.platform sees its patch;
  * the constants (NO_WINDOW, CREATE_NO_WINDOW) are fixed at import, exactly like the per-module
    copies they replace (`0x08000000 if os.name == "nt" else 0`).
"""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import sys
import time
from typing import Iterator, Optional

# Windows process creation flags (also defined on POSIX, where nothing uses them)
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200

# the copies this replaces were `0x08000000 if os.name == "nt" else 0`
NO_WINDOW = CREATE_NO_WINDOW if os.name == "nt" else 0


# ----------------------------------------------------------------------------- which OS

def is_windows(sysmod=None) -> bool:
    """`sysmod`: a module's own `sys` reference, for modules whose tests replace that reference
    with a stand-in (foundry_client/autostart.py); default the real sys."""
    return (sysmod or sys).platform == "win32"


def is_linux(sysmod=None) -> bool:
    return str((sysmod or sys).platform).startswith("linux")


def is_macos() -> bool:
    return sys.platform == "darwin"


def os_kind() -> str:
    """"windows", "linux", "macos", or sys.platform for anything else. The value a slot's
    `os` setting takes ([slots.<id>] os = "linux" | "windows")."""
    if is_windows():
        return "windows"
    if is_linux():
        return "linux"
    if is_macos():
        return "macos"
    return sys.platform


# ----------------------------------------------------------------------------- processes

def no_window_flags() -> int:
    """creationflags that keep a child from opening a console window (0 off Windows)."""
    return CREATE_NO_WINDOW if is_windows() else 0


def no_window_kw() -> dict:
    """Popen/run keywords for the same: {"creationflags": ...} on Windows, {} elsewhere."""
    return {"creationflags": CREATE_NO_WINDOW} if is_windows() else {}


def detached_kw() -> dict:
    """Popen keywords for a child that outlives this process and gets no console: Windows
    DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW, POSIX a new session."""
    if is_windows():
        return {"creationflags": DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW}
    return {"start_new_session": True}


def group_kw() -> dict:
    """Popen keywords for a child whose whole process tree kill_tree() can end: POSIX a new
    session (its own process group), Windows no console window (taskkill /T follows the
    parent ids there, so no group is needed)."""
    if is_windows():
        return {"creationflags": CREATE_NO_WINDOW}
    return {"start_new_session": True}


def term_tree(pid: int) -> None:
    """SIGTERM a process by pid and, when it leads its own process group, that whole group
    (POSIX); `taskkill /T /F` on its tree (Windows). For a child started with group_kw() or
    detached_kw() that may have outlived the Popen (a coordinator restart). It never signals
    the caller's own group: a child started without its own session shares it, and SIGTERM to
    that group would end the caller too (a Linux coordinator stopped by its own gate's
    timeout, v0.181.364). Raises OSError when the process is gone (POSIX)."""
    pid = int(pid)
    if is_windows():
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True,
                       timeout=20, creationflags=CREATE_NO_WINDOW)
        return
    import signal
    try:
        group = os.getpgid(pid)
    except OSError:
        group = 0
    if group and group == pid and group != os.getpgrp():
        os.killpg(group, signal.SIGTERM)
    else:
        os.kill(pid, signal.SIGTERM)


def kill_tree(proc, timeout: float = 5.0) -> None:
    """End `proc` (a Popen) and every process it started. POSIX: SIGTERM to its process group
    when it leads one (started with group_kw()), SIGKILL after `timeout`; else the process
    alone. Windows: `taskkill /T /F` on its tree, then Popen.kill() in case taskkill is
    missing. Never raises; a process that already ended is left alone."""
    if proc is None:
        return
    try:
        if proc.poll() is not None:
            return
    except Exception:                                             # noqa: BLE001
        return
    pid = int(getattr(proc, "pid", 0) or 0)
    if is_windows():
        if pid:
            try:
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=30, **no_window_kw())
            except (OSError, subprocess.SubprocessError):
                pass
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=timeout)
        except Exception:                                         # noqa: BLE001
            pass
        return
    import signal
    try:
        group = os.getpgid(pid) if pid else 0
    except OSError:
        group = 0
    leads = bool(group) and group == pid
    try:
        if leads:
            os.killpg(group, signal.SIGTERM)
        else:
            proc.terminate()
    except OSError:
        pass
    try:
        proc.wait(timeout=timeout)
    except Exception:                                             # noqa: BLE001
        pass
    try:
        if leads:
            os.killpg(group, signal.SIGKILL)       # children that ignored SIGTERM, too
        elif proc.poll() is None:
            proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=timeout)
    except Exception:                                             # noqa: BLE001
        pass


def job_shell(script: str, login: bool = True) -> list:
    """argv that runs a job script in the platform's job shell: `bash -lc` on POSIX,
    PowerShell 7 (`pwsh`, else Windows PowerShell) on Windows. The script is passed as one
    argument, never through another shell."""
    if is_windows():
        exe = shutil.which("pwsh") or shutil.which("powershell") or "pwsh"
        return [exe, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script]
    return ["bash", "-lc" if login else "-c", script]


def script_ext() -> str:
    """The extension of a small launcher script this platform runs directly."""
    return ".cmd" if is_windows() else ".sh"


def service_kind() -> str:
    """How the Foundry Client starts at boot here (foundry_client/autostart.py)."""
    return "scheduled-task" if is_windows() else "systemd-user"


# ----------------------------------------------------------------------------- paths

def default_root() -> str:
    """Where a Foundry machine keeps its files when nothing says otherwise. Short on Windows
    (a 113-character temp path broke git there; memory note parallel-pytest-basetemp)."""
    return "C:\\Foundry" if is_windows() else "/srv/foundry"


def lanes_root() -> str:
    """Where a lane host keeps its lane worktrees (phase d), under default_root()."""
    return os.path.join(default_root(), "lanes")


# ----------------------------------------------------------------------------- files

def read_text(path: str, errors: str = "strict") -> str:
    """A text file read as UTF-8 always (this workstation defaults to cp1252: memory note
    workstation-cp1252-default), its newlines as stored (no CRLF translation on either OS)."""
    with open(path, encoding="utf-8", errors=errors, newline="") as f:
        return f.read()


def write_text(path: str, text: str) -> None:
    """Write UTF-8 text atomically (temp file + replace), with the newlines given."""
    tmp = f"{path}.tmp{os.getpid()}"
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    os.replace(tmp, path)


# v0.181.356: files a reader may hold open while they are replaced (the coordinator's pid file
# and heartbeat, which the Client's supervisor reads every poll, and the supervisor's stop file,
# which the coordinator polls). On Windows a plain open() does not share delete, and os.replace
# (MoveFileEx) fails while any reader holds the target: a reader polling in a tight loop could
# keep a writer out past its retry (the gate of v0.181.355). So readers open with delete sharing
# (read_shared) and writers rename with POSIX semantics (replace_file), which Windows 10 and later
# apply while such a reader holds the old file (that reader keeps reading the old one).
_GENERIC_READ = 0x80000000
_DELETE = 0x00010000
_SHARE_ALL = 0x1 | 0x2 | 0x4          # read, write, delete
_OPEN_EXISTING = 3
_ATTR_NORMAL = 0x80
_FILE_RENAME_INFO_EX = 22             # FileRenameInfoEx
_RENAME_REPLACE_POSIX = 0x1 | 0x2     # FILE_RENAME_FLAG_REPLACE_IF_EXISTS | POSIX_SEMANTICS
# the volume or Windows cannot rename that way (FAT, a network share, before Windows 10 1607):
# invalid function, not same device, not supported, invalid parameter
# the errors replace_file raises as they are (not found, access denied, sharing violation);
# any other (a volume, filter or SMB server without FileRenameInfoEx) falls back to os.replace
_RENAME_RAISE = (2, 3, 5, 32)
_K32 = []


def _kernel32():
    if not _K32:
        import ctypes
        from ctypes import wintypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateFileW.restype = wintypes.HANDLE
        k.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                  ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                  wintypes.HANDLE]
        k.SetFileInformationByHandle.restype = wintypes.BOOL
        k.SetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                                 ctypes.c_void_p, wintypes.DWORD]
        k.CloseHandle.restype = wintypes.BOOL
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        _K32.append(k)
    return _K32[0]


def _open_handle(path: str, access: int):
    """A Windows handle to `path` that shares read, write and delete (OSError when it fails)."""
    import ctypes
    k = _kernel32()
    h = k.CreateFileW(str(path), access, _SHARE_ALL, None, _OPEN_EXISTING, _ATTR_NORMAL, None)
    if h is None or h == ctypes.c_void_p(-1).value:
        e = ctypes.WinError(ctypes.get_last_error())
        e.filename = str(path)
        raise e
    return h


def read_shared(path: str, encoding: str = "utf-8", limit: int = -1) -> str:
    """A text file read so that a writer can replace it meanwhile (Windows: opened with delete
    sharing; elsewhere a plain open). Universal newlines; `limit` characters at most (-1: all).
    Raises OSError as open() does (FileNotFoundError when it is not there)."""
    if not is_windows():
        with open(path, encoding=encoding) as f:
            return f.read(limit)
    import msvcrt
    h = _open_handle(path, _GENERIC_READ)
    try:
        fd = msvcrt.open_osfhandle(h, os.O_RDONLY)
    except Exception:
        _kernel32().CloseHandle(h)
        raise
    # open() closes the descriptor (and so the handle) itself when it refuses it
    with open(fd, encoding=encoding) as f:
        return f.read(limit)


def replace_file(src: str, dst: str) -> None:
    """os.replace(src, dst) that also lands while a reader holds `dst` with delete sharing
    (read_shared): on Windows a rename with POSIX semantics, falling back to os.replace where
    the volume or Windows does not support it. A reader that does not share delete still makes
    it fail with PermissionError (callers retry: supervisor.replace_retry)."""
    if not is_windows():
        os.replace(src, dst)
        return
    import ctypes
    from ctypes import wintypes
    name = os.path.abspath(str(dst)).encode("utf-16-le")

    class _RenameInfo(ctypes.Structure):
        _fields_ = [("Flags", wintypes.DWORD), ("RootDirectory", wintypes.HANDLE),
                    ("FileNameLength", wintypes.DWORD),
                    ("FileName", ctypes.c_byte * (len(name) + 2))]
    info = _RenameInfo()
    info.Flags = _RENAME_REPLACE_POSIX
    info.RootDirectory = None
    info.FileNameLength = len(name)
    ctypes.memmove(info.FileName, name, len(name))
    k = _kernel32()
    h = _open_handle(src, _DELETE)
    try:
        ok = k.SetFileInformationByHandle(h, _FILE_RENAME_INFO_EX, ctypes.byref(info),
                                          ctypes.sizeof(info))
        err = 0 if ok else ctypes.get_last_error()
    finally:
        k.CloseHandle(h)
    if not err:
        return
    if err not in _RENAME_RAISE:
        os.replace(src, dst)
        return
    e = ctypes.WinError(err)
    e.filename, e.filename2 = str(src), str(dst)
    raise e


class LockTimeout(TimeoutError):
    pass


@contextlib.contextmanager
def file_lock(path: str, timeout: Optional[float] = None, poll: float = 0.1) -> Iterator[None]:
    """An exclusive advisory lock on `path` (created if missing), held for the `with` block:
    fcntl.flock on POSIX, msvcrt.locking on Windows. `timeout` None waits forever, 0 tries once;
    LockTimeout when it runs out. The lock dies with the process on both systems."""
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
    try:
        while True:
            if _try_lock(fd):
                break
            if deadline is not None and time.monotonic() >= deadline:
                raise LockTimeout(f"{path} is locked by another process")
            time.sleep(poll)
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


def _try_lock(fd: int) -> bool:
    if is_windows():
        import msvcrt
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    import fcntl
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock(fd: int) -> None:
    if is_windows():
        import msvcrt
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        return
    import fcntl
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


# ----------------------------------------------------------------------------- facts

def facts() -> dict:
    """What `foundry-client doctor --platform` reports first (no secrets, no network)."""
    import platform as _p
    return {"os": os_kind(), "release": _p.release(), "machine": _p.machine(),
            "python": sys.version.split()[0], "encoding": sys.getfilesystemencoding(),
            "preferred_encoding": __import__("locale").getpreferredencoding(False),
            "service": service_kind(), "root": default_root(),
            "job_shell": job_shell("")[0]}


__all__ = ["CREATE_NO_WINDOW", "DETACHED_PROCESS", "CREATE_NEW_PROCESS_GROUP", "NO_WINDOW",
           "is_windows", "is_linux", "is_macos", "os_kind", "no_window_flags", "no_window_kw",
           "detached_kw", "group_kw", "term_tree", "kill_tree", "job_shell", "script_ext", "service_kind", "default_root",
           "lanes_root", "read_text", "write_text", "LockTimeout", "file_lock", "facts"]
