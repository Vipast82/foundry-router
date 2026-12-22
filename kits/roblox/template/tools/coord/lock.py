"""Shared one-line locks for Studio and merges (docs/COORDINATOR_GUIDE.md).

    python tools/coord/lock.py acquire studio <SPRINT> "<what>" [--owner NAME] [--wait-min 5] [--owner-pid N]
    python tools/coord/lock.py release studio <SPRINT> [--owner NAME]
    python tools/coord/lock.py renew studio <SPRINT> [--owner NAME]      # a long Studio step keeps it fresh
    python tools/coord/lock.py show studio|integration [--stale-min 30]
    python tools/coord/lock.py break-stale studio|integration [--stale-min 30]
    python tools/coord/lock.py --selftest

Lock files: <lock dir>/studio.lock and integration.lock. The lock dir is, in this order: env
<PREFIX>_LOCK_DIR, env GAME_LOCK_DIR, else <scratch base>/<project id>, where <PREFIX> and
<project id> come from game.toml and the scratch base is C:/Roblox/_scratch on Windows and
~/.foundry/_scratch elsewhere (Foundry computes the same default, so the game's tools and
Foundry share one lock).
A lock is ONE line: "<owner> <ISO time> <SPRINT> <what> pid=<n>". Absent file = free. The trailing
pid=<n> is the owner's long-lived process: the first ancestor of lock.py that is not a
shell, Python or its launcher (the agent process), or --owner-pid.

acquire: creates the file only if it is absent (atomic), re-reads it to confirm, prints LOCK_OK and exits 0.
If someone else holds it, it polls every 10 s up to --wait-min minutes (default 0; sessions use 5), then
prints LOCK_BUSY <holder line> and exits 3. It never removes anyone else's lock.
STALE: a lock older than --stale-min minutes (default 30) whose owner is gone (its pid=
process is not running, or the line has no pid) is reported STALE by show / acquire / LOCK_BUSY.
Only `break-stale` removes it, and only while it is STALE (BROKEN, exit 0; else NOT_STALE, exit 5).
A lock whose owner process still runs is never stale, however old.
release: deletes the lock only if the line names this owner and SPRINT; prints RELEASED, else NOT_OURS (exit 4).
renew: same owner + SPRINT rewrites the time (RENEWED), else NOT_OURS (exit 4).
The owner defaults to env <PREFIX>_LOCK_OWNER (or GAME_LOCK_OWNER), else "coordinator".
Rule: read or take studio.lock in its own tool call, never batched with a Studio action.
"""
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import game_config  # noqa: E402  tools/game_config.py: reads game.toml

NAMES = {"studio": "studio.lock", "integration": "integration.lock"}
STALE_MIN = 30.0
SKIP_EXE = {"python.exe", "pythonw.exe", "py.exe", "pyw.exe", "cmd.exe", "pwsh.exe", "powershell.exe",
            "bash.exe", "sh.exe", "conhost.exe", "python3.exe", "uv.exe"}
SKIP_COMM = {"sh", "bash", "dash", "ash", "zsh", "fish", "busybox", "pwsh", "env", "timeout", "nohup", "setsid", "uv"}


def scratch_base():
    """Foundry's machine scratch folder: C:/Roblox/_scratch on Windows, ~/.foundry/_scratch elsewhere."""
    if os.name == "nt":
        return "C:/Roblox/_scratch"
    return os.path.expanduser("~/.foundry/_scratch").replace("\\", "/")


def lock_dir():
    """<PREFIX>_LOCK_DIR, then GAME_LOCK_DIR, then <scratch base>/<project id>."""
    v = game_config.env("LOCK_DIR")
    if v:
        return v
    return scratch_base() + "/" + game_config.project_id()


def path(kind):
    if kind not in NAMES:
        raise SystemExit("unknown lock %r (studio|integration)" % kind)
    return os.path.join(lock_dir(), NAMES[kind])


def read(p):
    try:
        with open(p, "r", encoding="utf-8") as f:
            return f.read().strip()
    except FileNotFoundError:
        return None


# ------------------------------------------------------------------ owner process
def _win_procs():
    """{pid: (parent pid, exe name)} from a Toolhelp snapshot (Windows only)."""
    import ctypes
    from ctypes import wintypes

    class PE(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_void_p), ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_wchar * 260)]
    k32 = ctypes.windll.kernel32
    k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    snap = k32.CreateToolhelp32Snapshot(0x2, 0)
    out = {}
    e = PE()
    e.dwSize = ctypes.sizeof(PE)
    ok = k32.Process32FirstW(snap, ctypes.byref(e))
    while ok:
        out[e.th32ProcessID] = (e.th32ParentProcessID, e.szExeFile.lower())
        ok = k32.Process32NextW(snap, ctypes.byref(e))
    k32.CloseHandle(snap)
    return out


def _linux_owner():
    """The first ancestor in /proc that is no shell and no Python; when there is none, the last one
    below init (which outlives every session)."""
    pid, last = os.getppid(), 0
    while pid > 1:
        with open("/proc/%d/stat" % pid, encoding="utf-8", errors="replace") as f:
            stat = f.read()
        comm = stat[stat.index("(") + 1:stat.rindex(")")]
        if comm in ("systemd", "init"):
            break
        if comm not in SKIP_COMM and not comm.startswith("python"):
            return pid
        last, pid = pid, int(stat[stat.rindex(")") + 1:].split()[1])
    return last or os.getppid()


def owner_pid():
    """The first ancestor that is not a shell or the Python launcher: the session's agent process
    (the coding client / the coordinator), which lives as long as the session does."""
    try:
        if os.name != "nt":
            return _linux_owner()                        # no /proc: the parent, below
        procs = _win_procs()
        pid = procs.get(os.getpid(), (0, ""))[0]
        seen = set()
        while pid and pid not in seen and pid in procs:
            seen.add(pid)
            parent, exe = procs[pid]
            if exe not in SKIP_EXE:
                return pid
            pid = parent
        return pid or os.getppid()
    except Exception:
        return os.getppid()


def pid_alive(pid):
    if not pid:
        return False
    if os.name == "nt":
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
        k32.CloseHandle(h)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def parse(line):
    """-> (owner, sprint, age_min or None, pid or None)."""
    parts = (line or "").split()
    age = None
    if len(parts) > 1:
        try:
            t = datetime.strptime(parts[1], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - t).total_seconds() / 60.0
        except ValueError:
            age = None
    m = re.search(r"\bpid=(\d+)\s*$", line or "")
    return (parts[0] if parts else ""), (parts[2] if len(parts) > 2 else ""), age, (int(m.group(1)) if m else None)


def stale_state(line, stale_min):
    """-> (is_stale, description)."""
    _owner, _sprint, age, pid = parse(line)
    alive = pid_alive(pid) if pid else False
    if age is None:
        return False, "age unknown"
    desc = "age %.0f min, owner pid %s %s" % (
        age, pid if pid else "-", "running" if alive else ("gone" if pid else "not recorded"))
    return (age > stale_min and not alive), desc


def describe(line, stale_min):
    stale, desc = stale_state(line, stale_min)
    return "%s %s (%s)" % ("STALE" if stale else "HELD", line, desc)


# ------------------------------------------------------------------ commands
def acquire(kind, sprint, what, owner, wait_min, poll=10.0, stale_min=STALE_MIN, opid=None):
    p = path(kind)
    deadline = time.time() + wait_min * 60
    last = None
    opid = opid or owner_pid()
    while True:
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        line = "%s %s %s %s pid=%d" % (owner, stamp, sprint, what, opid)
        try:
            fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, (line + "\n").encode("utf-8"))
            os.close(fd)
            if read(p) == line:
                print("LOCK_OK %s" % line)
                return 0
            print("LOCK_RACE %s" % read(p))
        except FileExistsError:
            holder = read(p)
            if holder != last:
                print("held by: %s" % describe(holder, stale_min), flush=True)
                if holder and stale_state(holder, stale_min)[0]:
                    print("STALE: the owner is gone; `%s tools/coord/lock.py break-stale %s` frees it"
                          % ("py -3" if os.name == "nt" else "python3", kind))
                last = holder
        if time.time() >= deadline:
            holder = read(p)
            print("LOCK_BUSY %s" % (describe(holder, stale_min) if holder else "(released meanwhile; try again)"))
            return 3
        time.sleep(poll)


def release(kind, sprint, owner):
    p = path(kind)
    line = read(p)
    if line is None:
        print("RELEASED (was absent)")
        return 0
    parts = line.split()
    if len(parts) > 2 and parts[0] == owner and parts[2] == sprint:
        os.remove(p)
        print("RELEASED")
        return 0
    print("NOT_OURS %s" % line)
    return 4


def renew(kind, sprint, owner):
    p = path(kind)
    line = read(p)
    parts = (line or "").split()
    if len(parts) > 2 and parts[0] == owner and parts[2] == sprint:
        parts[1] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        new = " ".join(parts)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(new + "\n")
        os.replace(tmp, p)
        print("RENEWED %s" % new)
        return 0
    print("NOT_OURS %s" % (line or "ABSENT"))
    return 4


def show(kind, stale_min):
    line = read(path(kind))
    print(describe(line, stale_min) if line else "ABSENT")
    return 0


def break_stale(kind, stale_min):
    p = path(kind)
    line = read(p)
    if line is None:
        print("ABSENT")
        return 0
    stale, desc = stale_state(line, stale_min)
    if not stale:
        print("NOT_STALE %s (%s)" % (line, desc))
        return 5
    if read(p) != line:  # changed while we looked
        print("NOT_STALE (the lock changed; run show again)")
        return 5
    os.remove(p)
    print("BROKEN %s (%s)" % (line, desc))
    return 0


def selftest():
    d = tempfile.mkdtemp(prefix="game_lock_")
    for name in game_config.env_names("LOCK_DIR"):
        os.environ[name] = d
    checks = []
    checks.append(("acquire free", acquire("studio", "T-1", "test", "a", 0) == 0))
    checks.append(("busy for another owner", acquire("studio", "T-2", "test", "b", 0) == 3))
    checks.append(("release wrong owner", release("studio", "T-1", "b") == 4))
    checks.append(("release wrong sprint", release("studio", "T-2", "a") == 4))
    checks.append(("lock line carries pid=", parse(read(path("studio")))[3] is not None))
    checks.append(("fresh lock is not stale", break_stale("studio", STALE_MIN) == 5))
    checks.append(("renew by the owner only", renew("studio", "T-1", "a") == 0 and renew("studio", "T-1", "b") == 4))
    checks.append(("release", release("studio", "T-1", "a") == 0 and read(path("studio")) is None))
    # an old lock whose owner process is gone: STALE, and only break-stale frees it
    old = "x 2026-01-01T00:00:00Z T-9 old pid=999999"
    with open(path("studio"), "w", encoding="utf-8") as f:
        f.write(old + "\n")
    checks.append(("old + owner gone -> STALE", stale_state(old, STALE_MIN)[0]))
    checks.append(("acquire reports STALE, never breaks it", acquire("studio", "T-3", "t", "c", 0) == 3
                   and read(path("studio")) == old))
    checks.append(("--stale-min larger than the age -> not stale", break_stale("studio", 10 ** 9) == 5))
    checks.append(("break-stale frees it", break_stale("studio", STALE_MIN) == 0 and read(path("studio")) is None))
    # an old lock whose owner still runs is never stale
    alive = "y 2026-01-01T00:00:00Z T-8 old pid=%d" % os.getpid()
    with open(path("studio"), "w", encoding="utf-8") as f:
        f.write(alive + "\n")
    checks.append(("old + owner running -> not stale", not stale_state(alive, STALE_MIN)[0]
                   and break_stale("studio", STALE_MIN) == 5))
    os.remove(path("studio"))
    # an old-format line (no pid) older than the limit is stale; a fresh one is not
    checks.append(("no pid + old -> stale", stale_state("z 2026-01-01T00:00:00Z T-7 legacy", STALE_MIN)[0]))
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    checks.append(("no pid + fresh -> not stale", not stale_state("z %s T-7 legacy" % now, STALE_MIN)[0]))
    checks.append(("integration lock", acquire("integration", "T-3", "merge", "a", 0) == 0
                   and release("integration", "T-3", "a") == 0))
    os.rmdir(d)
    ok = True
    for name, good in checks:
        print("SELFTEST %s %s" % ("PASS" if good else "FAIL", name))
        ok = ok and good
    print("LOCK SELFTEST %s" % ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


def _opt(a, name, cast, default):
    if name in a:
        i = a.index(name)
        return a[:i] + a[i + 2:], cast(a[i + 1])
    return a, default


def main(a):
    if a[:1] == ["--selftest"]:
        return selftest()
    a, owner = _opt(a, "--owner", str, game_config.env("LOCK_OWNER", "coordinator"))
    a, wait = _opt(a, "--wait-min", float, 0.0)
    a, stale_min = _opt(a, "--stale-min", float, STALE_MIN)
    a, opid = _opt(a, "--owner-pid", int, None)
    if len(a) == 2 and a[0] == "show":
        return show(a[1], stale_min)
    if len(a) == 2 and a[0] == "break-stale":
        return break_stale(a[1], stale_min)
    if len(a) >= 4 and a[0] == "acquire":
        return acquire(a[1], a[2], " ".join(a[3:]), owner, wait, stale_min=stale_min, opid=opid)
    if len(a) == 3 and a[0] == "release":
        return release(a[1], a[2], owner)
    if len(a) == 3 and a[0] == "renew":
        return renew(a[1], a[2], owner)
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
