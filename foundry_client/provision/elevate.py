"""Machine-wide steps through one short-lived elevated helper (B12: per-user steps never run
elevated, so npm's per-user prefix, the secret store and autostart stay with the person).

Windows: ShellExecuteEx "runas" starts `foundry-client provision --apply --plan <file>
--machine-only --events <file>` (Windows shows its own administrator prompt); the parent waits,
reading the helper's JSON progress lines from the events file as they come.
Linux: pkexec does the same on a desktop; without one (or without pkexec) the exact sudo line is
returned for the person to run, and the steps wait.

The plan file names component ids, the action, the components forced off (uninstall) and which
parts of Foundry run now (root does not see the person's settings) only:
the elevated helper reads its own manifest, so a changed plan file cannot make it run anything
else.

Linux, as root: the plan folder is the person's own (mode 0700); the events file in it is theirs
(0600) and the helper opens it with O_NOFOLLOW and checks it is a plain file with one link, so it
cannot be turned into a write to some other file. An AppImage is never run with
APPIMAGE_EXTRACT_AND_RUN as root: that runtime unpacks into /tmp/appimage_extracted_<md5>, reuses
a folder that is already there without checking who owns it and skips files of the same size,
so anyone on the machine could plant the program root then runs. The helper unpacks the bundle
into a fresh `mktemp -d` folder of root's (0700) instead and removes it afterwards."""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import stat
import tempfile
import time
from typing import Callable, Optional

import foundry_platform as _plat

SW_HIDE = 0
SEE_MASK_NOCLOSEPROCESS = 0x00000040
ERROR_CANCELLED = 1223


def helper_argv() -> list:
    """How this program runs itself: the console twin of an installed client, the AppImage
    file (the mounted squashfs is not readable by root), or `python -m foundry_client`."""
    if getattr(sys, "frozen", False):
        appimage = os.environ.get("APPIMAGE")
        if appimage and not _plat.is_windows():
            return ["/bin/sh", "-c", APPIMAGE_AS_ROOT, appimage]
        d = os.path.dirname(sys.executable)
        con = os.path.join(d, "foundry-client.exe" if _plat.is_windows() else "foundry-client")
        return [con if os.path.isfile(con) else sys.executable]
    exe = sys.executable
    if _plat.is_windows() and os.path.basename(exe).lower() == "pythonw.exe":
        alt = os.path.join(os.path.dirname(exe), "python.exe")
        exe = alt if os.path.isfile(alt) else exe
    return [exe, "-m", "foundry_client"]


# `sh -c` script: $0 is the AppImage, "$@" the provision arguments. Unpacks only the bundle
# (--appimage-extract writes ./squashfs-root in the current folder) into root's own fresh
# folder, runs its foundry-client, removes the folder.
APPIMAGE_AS_ROOT = (
    'd=$(mktemp -d) || exit 1; cd "$d" || exit 1; '
    '"$0" --appimage-extract usr/lib/foundry-client >/dev/null 2>&1 '
    '|| { cd /; rm -rf "$d"; echo "could not unpack $0" >&2; exit 1; }; '
    '"$d/squashfs-root/usr/lib/foundry-client/foundry-client" "$@"; rc=$?; '
    'cd /; rm -rf "$d"; exit $rc')


def write_plan(ids: list, action: str, game: str = "", force=(), running=(),
               unsure: bool = False) -> tuple[str, str]:
    """A private folder (0700, the person's) with plan.json and an empty events file (0600,
    the person's: root writes it regardless, through open_events); (plan path, events path)."""
    d = tempfile.mkdtemp(prefix="foundry-elevate-")
    plan = os.path.join(d, "plan.json")
    with open(plan, "w", encoding="utf-8") as f:
        json.dump({"components": list(ids), "action": action, "game": game,
                   **({"force": list(force)} if force else {}),
                   **({"running": sorted(running)} if running else {}),
                   **({"unsure": True} if unsure else {})}, f)
    events = os.path.join(d, "events.jsonl")
    fd = os.open(events, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                 0o600)
    os.close(fd)
    return plan, events


def open_events(path: str):
    """The events file for appending, safely when root writes into the person's folder: never
    through a symlink (O_NOFOLLOW), only a plain file with one link (no hard link to another
    file), and on POSIX only one owned by the folder's owner. Creates it (0600) when missing."""
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise OSError(f"{path} is not a plain file with one link: not written")
        if not _plat.is_windows():
            owner = os.stat(os.path.dirname(os.path.abspath(path))).st_uid
            if st.st_uid != owner:
                raise OSError(f"{path} is not owned by its folder's owner: not written")
    except Exception:
        os.close(fd)
        raise
    return os.fdopen(fd, "a", encoding="utf-8", buffering=1)


def helper_args(plan: str, events: str, action: str) -> list:
    return ["provision", "--uninstall" if action == "uninstall" else "--apply",
            *(["--repair"] if action == "repair" else []), "--plan", plan, "--machine-only",
            "--events", events, "--yes"]


class Tail:
    """Reads new JSON lines from the events file and forwards them. Bytes, with a byte offset:
    only complete lines (up to the last \n) are read and decoded, a partial last line waits for
    the next poll, CRLF works, nothing is read twice; a line that does not decode or parse is
    skipped (it never marks a machine step failed)."""

    def __init__(self, path: str, emit: Callable[[dict], None]):
        self.path, self.emit, self.pos = path, emit, 0
        self.results: dict = {}

    def poll(self) -> None:
        try:
            with open(self.path, "rb") as f:
                f.seek(self.pos)
                chunk = f.read()
        except OSError:
            return
        end = chunk.rfind(b"\n")
        if end < 0:
            return
        self.pos += end + 1
        for raw in chunk[:end].split(b"\n"):
            try:
                ln = raw.decode("utf-8").strip()
                if not ln:
                    continue
                ev = json.loads(ln)
            except ValueError:                 # UnicodeDecodeError is a ValueError too
                continue
            if not isinstance(ev, dict):
                continue
            ev["elevated"] = True
            if ev.get("type") == "done" and isinstance(ev.get("results"), dict):
                self.results.update(ev["results"])
                continue                       # the parent sends its own "done"
            if ev.get("type") == "plan":
                continue                       # and its own plan
            if ev.get("type") == "step" and ev.get("state") in ("ok", "failed") and \
                    ev.get("component"):
                self.results[ev["component"]] = ev["state"]
            self.emit(ev)


def run_elevated(ids: list, action: str, emit: Callable[[dict], None], game: str = "",
                 os_name: str = "", launcher: Optional[Callable] = None,
                 poll: float = 0.5, timeout: float = 4 * 3600, force=(), running=(),
                 unsure: bool = False) -> dict:
    """Run the machine steps for `ids` elevated; {component: state}. `launcher(argv, plan,
    events)` replaces the real start (tests); it returns an object with wait()/poll().
    `force`: components an uninstall removes although Foundry did not install them. `running`,
    `unsure`: what of Foundry runs on this PC now, as here.busy told the caller."""
    force = [i for i in force or () if i in ids]
    plan, events = write_plan(ids, action, game, force, running, unsure)
    argv = helper_argv()
    args = helper_args(plan, events, action)
    tail = Tail(events, emit)
    os_name = os_name or ("windows" if _plat.is_windows() else "linux")
    if launcher is not None:
        proc = launcher(argv + args, plan, events)
    elif os_name == "windows":
        proc = _shell_execute_runas(argv[0], subprocess.list2cmdline(argv[1:] + args))
    else:
        proc = _pkexec(argv + args, sudo_line(ids, action, game, force))
    if isinstance(proc, str):                 # could not start: why
        _cleanup(plan)
        emit({"ts": time.time(), "type": "note", "state": "failed", "detail": proc,
              "component": "", "action": action, "elevated": True})
        return {i: "failed" for i in ids}
    deadline = time.time() + timeout
    while proc.poll() is None and time.time() < deadline:
        tail.poll()
        time.sleep(poll)
    tail.poll()
    code = proc.poll()
    if code is None:
        emit({"ts": time.time(), "type": "note", "state": "failed", "component": "",
              "action": action, "detail": "the elevated helper did not finish in time"})
    out = {i: tail.results.get(i, "failed") for i in ids}
    _cleanup(plan)
    return out


def _cleanup(plan: str) -> None:
    import shutil
    shutil.rmtree(os.path.dirname(plan), ignore_errors=True)


def _settings_for_root() -> str:
    """root looks into this person's settings for what runs now (here.busy), and for that only."""
    from ..config import config_path
    p = config_path()
    return f"env FOUNDRY_CLIENT_CONFIG={shlex.quote(str(p))} " if p.is_file() else ""


def sudo_line(ids: list, action: str, game: str = "", force=()) -> str:
    """The command a person runs on a Linux machine with no desktop prompt."""
    base = helper_argv()
    comp = ",".join(ids)
    verb = "--uninstall" if action == "uninstall" else "--apply"
    rep = " --repair" if action == "repair" else ""
    return "sudo " + _settings_for_root() + " ".join(shlex.quote(a) for a in base) + \
        f" provision {verb}{rep} --machine-only --components {shlex.quote(comp)} --yes" + \
        (f" --force-remove {shlex.quote(','.join(force))}" if force else "") + \
        (f" --game {shlex.quote(game)}" if game else "")


# ------------------------------------------------------------------------------- Windows

class _WinProc:
    def __init__(self, handle):
        self.h = handle
        self.code = None

    def poll(self):
        if self.code is not None:
            return self.code
        import ctypes
        k = ctypes.windll.kernel32
        if k.WaitForSingleObject(self.h, 0) != 0:          # WAIT_OBJECT_0
            return None
        c = ctypes.c_ulong()
        k.GetExitCodeProcess(self.h, ctypes.byref(c))
        k.CloseHandle(self.h)
        self.code = int(c.value)
        return self.code


def _shell_execute_runas(exe: str, params: str):
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.windll.kernel32
    sid = wintypes.DWORD(0)
    if k32.ProcessIdToSessionId(k32.GetCurrentProcessId(), ctypes.byref(sid)) and sid.value == 0:
        return "no desktop session here to show the administrator prompt in (a service): run " \
               "foundry-client provision from an administrator terminal instead"
    # ShellExecuteEx may hand the verb to a shell extension: COM first (Microsoft's advice)
    try:
        ctypes.windll.ole32.CoInitializeEx(None, 0x2 | 0x4)  # APARTMENTTHREADED|DISABLE_OLE1DDE
    except Exception:                                            # noqa: BLE001
        pass

    class SHELLEXECUTEINFOW(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("fMask", ctypes.c_ulong),
                    ("hwnd", wintypes.HWND), ("lpVerb", wintypes.LPCWSTR),
                    ("lpFile", wintypes.LPCWSTR), ("lpParameters", wintypes.LPCWSTR),
                    ("lpDirectory", wintypes.LPCWSTR), ("nShow", ctypes.c_int),
                    ("hInstApp", wintypes.HINSTANCE), ("lpIDList", ctypes.c_void_p),
                    ("lpClass", wintypes.LPCWSTR), ("hkeyClass", wintypes.HKEY),
                    ("dwHotKey", wintypes.DWORD), ("hIconOrMonitor", wintypes.HANDLE),
                    ("hProcess", wintypes.HANDLE)]
    info = SHELLEXECUTEINFOW()
    info.cbSize = ctypes.sizeof(info)
    info.fMask = SEE_MASK_NOCLOSEPROCESS
    info.lpVerb = "runas"
    info.lpFile = exe
    info.lpParameters = params
    info.nShow = SW_HIDE
    if not ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(info)):
        err = ctypes.GetLastError()
        if err == ERROR_CANCELLED:
            return "administrator rights were not given (the Windows prompt was declined): " \
                   "the machine-wide steps did not run"
        return f"could not start the elevated helper (Windows error {err}): run " \
               f"foundry-client provision from an administrator terminal instead"
    if not info.hProcess:
        return "the elevated helper started but cannot be watched"
    return _WinProc(info.hProcess)


# ------------------------------------------------------------------------------- Linux

def _pkexec(argv: list, fallback: str):
    import shutil
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return "no desktop here to ask for the root password: run this in a terminal, then " \
               "press Check again:\n  " + fallback
    pk = shutil.which("pkexec")
    if not pk:
        return "pkexec is not installed: run this in a terminal, then press Check again:\n  " \
               + fallback
    try:
        return subprocess.Popen([pk, *argv], stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as e:
        return f"could not start pkexec ({e})"

