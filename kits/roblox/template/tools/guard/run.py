#!/usr/bin/env python3
"""run.py - run a command with its output and exit code saved to a log (AGENT_RULES §34, PB9).

Why: coding clients often report "command completion could not be observed / output could not
be captured through shell integration", and the model then re-runs the command (sometimes a
10-minute gate) blind. With run.py the result is always on disk.

Usage (repo root):
  py -3 tools\\guard\\run.py --name lune -- lune run tests/lune/run.luau
  py -3 tools\\guard\\run.py --name gate --timeout 1800 -- pwsh -NoProfile -File tools/gate.ps1 -Sprint UI-1 ...
  py -3 tools\\guard\\run.py --bg --name gate -- pwsh -NoProfile -File tools/gate.ps1 ...
                                               # starts detached, prints LOG <path>, returns at once
  py -3 tools\\guard\\run.py --wait tmp\\guard\\cmd\\<log>   # waits for that run's EXIT=, prints tail + EXIT
  py -3 tools\\guard\\run.py --wait last       # the same for the newest log
  py -3 tools\\guard\\run.py --last            # newest log's status + tail now, no waiting (use this when
                                               # the terminal said completion "could not be observed")
  py -3 tools\\guard\\run.py --selftest

Each run writes tmp\\guard\\cmd\\<time>_<name>.log:
  MARK: <random> / CMD: ... / CWD: ... / SHELL: ... / START: ... / STATUS RUNNING / ----
  -> then the output, line by line as it arrives (a killed run keeps what it printed) ->
  ---- <random> / EXIT=<code> / END: ...
Only the EXIT= line under this run's own mark is the result: the command may print EXIT= lines too.
The console gets: LOG <path> (first, at once), then the last --tail lines and EXIT=<code>.

How the command starts:
  - argv[0] is an executable (pwsh, powershell, lune, py, python, git, rojo, ... or any .exe on
    PATH): it runs DIRECTLY with the arguments as given - no shell, no quoting problems, so a
    `-Note "fix (a)"` reaches the program intact.
  - otherwise (a cmdlet, a .ps1 path, one quoted command string): through `pwsh -NoProfile -Command`
    (Windows PowerShell 5.1 when pwsh is missing), each argument quoted safely. Never
    `-ExecutionPolicy Bypass`.
  - --shell none forces direct; --shell pwsh|powershell|bash forces that shell.
Exit codes: the command's own; 124 = timeout (the process tree is killed); 127 = could not start;
--wait: 125 = the runner is gone and the log has no EXIT= line; 3 = still running at --wait-timeout.
"""
import argparse
import datetime
import glob
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import guardlib as G  # noqa: E402

LOGDIR = os.path.join(G.ROOT, "tmp", "guard", "cmd")
EXES = {"pwsh", "powershell", "lune", "py", "python", "python3", "git", "rojo", "stylua", "selene",
        "rokit", "wally", "blender", "cmd", "node", "npm", "bash"}
_SAFE = re.compile(r"^[A-Za-z0-9_./\\:=+@%,-]+$")  # a,b stays a PowerShell list
_PARAM = re.compile(r"^-[A-Za-z][A-Za-z0-9_-]*:?$")
NO_WINDOW, NEW_GROUP, BREAKAWAY = 0x08000000, 0x00000200, 0x01000000


def now():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def tail_file(path, n):
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        lines = f.read().splitlines()
    return lines[-n:]


def exit_code_of(path):
    try:
        txt = open(path, "r", encoding="utf-8", errors="replace").read()
    except OSError:
        return None
    mark = re.match(r"MARK: ([0-9a-f]+)\n", txt)  # a log without one is from an older run.py
    end = r"^---- %s\nEXIT=(-?\d+)\n" % mark.group(1) if mark else r"^EXIT=(-?\d+)"
    m = re.findall(end, txt, re.M)
    return int(m[-1]) if m else None


def status_of(path):
    code = exit_code_of(path)
    return ("EXIT=%d" % code) if code is not None else "STATUS RUNNING (no EXIT= line yet - still running or killed)"


def newest_log():
    logs = sorted(glob.glob(os.path.join(LOGDIR, "*.log")), key=lambda p: (os.path.getmtime(p), p))
    return logs[-1] if logs else None


def show_last(n):
    p = newest_log()
    if not p:
        print("LOG none in %s" % G.rel(LOGDIR))
        return 1
    print("LOG %s" % G.rel(p))
    for line in tail_file(p, n):
        print(line)
    print(status_of(p))
    return 0


# ---------------------------------------------------------------- how to start the command
def is_executable(word):
    stem, ext = os.path.splitext(os.path.basename(word).lower())
    if ext in (".exe", ".com"):
        return True
    if ext:
        return False                      # .ps1 / .bat / .cmd / .py ... go through the shell
    if stem in EXES:
        return True
    found = shutil.which(word)
    if not found:
        return False
    return os.path.splitext(found)[1].lower() in (".exe", ".com") if os.name == "nt" else True


def ps_quote(arg):
    if _PARAM.match(arg) or _SAFE.match(arg):
        return arg
    return "'" + arg.replace("'", "''") + "'"


def ps_cmdline(cmd):
    if len(cmd) == 1:
        return cmd[0]           # one string: the caller wrote a PowerShell command line on purpose
    first = cmd[0]
    head = ("& " + ps_quote(first)) if (first.lower().endswith(".ps1") or not _SAFE.match(first)) else first
    line = " ".join([head] + [ps_quote(a) for a in cmd[1:]])
    # -Command turns a script's `exit 2` into 1: hand the real code back
    return ("$global:LASTEXITCODE = 0; %s; if (-not $?) { if ($LASTEXITCODE) { exit $LASTEXITCODE } "
            "else { exit 1 } }; exit $LASTEXITCODE" % line)


def default_ps():
    return "pwsh" if shutil.which("pwsh") else "powershell"


def build_argv(cmd, shell):
    """-> (argv, shell label, CMD line for the log header)."""
    if shell == "auto":
        if is_executable(cmd[0]):
            shell = "none"
        else:
            shell = default_ps() if os.name == "nt" else "bash"
    if shell == "none":
        return list(cmd), "none", subprocess.list2cmdline(cmd) if os.name == "nt" else " ".join(cmd)
    if shell in ("pwsh", "powershell"):
        line = ps_cmdline(cmd)
        return [shell, "-NoProfile", "-NonInteractive", "-Command", line], shell, line
    import shlex
    line = cmd[0] if len(cmd) == 1 else " ".join(shlex.quote(a) for a in cmd)
    return ["bash", "-lc", line], "bash", line


def kill_tree(p):
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"], capture_output=True)
        except OSError:
            pass
    try:
        p.kill()
    except OSError:
        pass


def new_log_path(name):
    os.makedirs(LOGDIR, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", name)[:40] or "cmd"
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    path = os.path.join(LOGDIR, "%s_%s.log" % (stamp, safe))
    k = 2
    while os.path.exists(path):
        path = os.path.join(LOGDIR, "%s_%s-%d.log" % (stamp, safe, k))
        k += 1
    return path


# ---------------------------------------------------------------- run (foreground, or the --bg child)
def run(name, cmd, shell, timeout, tail, path=None, quiet=False):
    path = path or new_log_path(name)
    argv, shell_label, cmdline = build_argv(cmd, shell)
    if not quiet:
        print("LOG %s" % G.rel(path), flush=True)
    code = None
    mark = secrets.token_hex(8)
    with open(path, "w", encoding="utf-8", newline="\n") as log:
        log.write("MARK: %s\nCMD: %s\nCWD: %s\nSHELL: %s\nSTART: %s\nSTATUS RUNNING\n----\n"
                  % (mark, cmdline, G.ROOT, shell_label, now()))
        log.flush()
        # every run records its runner pid (a --bg run's parent writes the same pid): a foreground
        # run killed by the agent's shell timeout leaves no EXIT= line, and --wait must see it is gone
        if not os.path.exists(path + ".pid"):
            with open(path + ".pid", "w", encoding="utf-8") as f:
                f.write("%d\n" % os.getpid())
        try:
            p = subprocess.Popen(argv, cwd=G.ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL, env=dict(os.environ, NO_COLOR="1"))  # no ANSI in logs
        except FileNotFoundError as e:
            code = 127
            log.write("[run.py] could not start: %s (use an absolute path, AGENT_RULES §6)\n" % e)
        else:
            timed_out = threading.Event()

            def on_timeout():
                timed_out.set()
                kill_tree(p)

            timer = threading.Timer(timeout, on_timeout)
            timer.daemon = True
            timer.start()
            try:
                last_nl = True
                for raw in iter(p.stdout.readline, b""):
                    text = raw.decode("utf-8", errors="replace").replace("\r\n", "\n")
                    log.write(text)
                    log.flush()
                    last_nl = text.endswith("\n")
                if not last_nl:
                    log.write("\n")
                p.wait()
            finally:
                timer.cancel()
            code = p.returncode
            if timed_out.is_set():
                code = 124
                log.write("[run.py] TIMEOUT after %ss - killed\n" % timeout)
        log.write("---- %s\nEXIT=%d\nEND: %s\n" % (mark, code, now()))
    if not quiet:
        for line in tail_file(path, tail + 3)[:-3]:
            print(line)
        print("EXIT=%d" % code)
    return code


# ---------------------------------------------------------------- background + wait
def pid_alive(pid):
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


def start_bg(a, cmd):
    path = new_log_path(a.name)
    child = [sys.executable, os.path.abspath(__file__), "--_child", path, "--name", a.name, "--shell", a.shell,
             "--timeout", str(a.timeout), "--"] + list(cmd)
    common = dict(cwd=G.ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                  close_fds=True)
    if os.name == "nt":
        # a hidden console of its own (its children inherit it: no window pops up), its own
        # group (Ctrl+C in the caller's terminal does not reach it), out of the caller's job
        # object when allowed (closing the agent's terminal does not kill it).
        try:
            p = subprocess.Popen(child, creationflags=NO_WINDOW | NEW_GROUP | BREAKAWAY, **common)
        except OSError:
            p = subprocess.Popen(child, creationflags=NO_WINDOW | NEW_GROUP, **common)
    else:
        p = subprocess.Popen(child, start_new_session=True, **common)
    with open(path + ".pid", "w", encoding="utf-8") as f:
        f.write("%d\n" % p.pid)
    print("LOG %s" % G.rel(path))
    print("BG started (runner pid %d). Result: %s tools/guard/run.py --wait %s" % (p.pid, G.PY, G.rel(path)))
    return 0


def resolve_log(target):
    if target == "last":
        return newest_log()
    return target if os.path.isabs(target) else os.path.join(G.ROOT, target)


def runner_pid(path):
    try:
        return int(open(path + ".pid", encoding="utf-8").read().strip() or 0)
    except (OSError, ValueError):
        return 0


def wait_for(target, tail, limit):
    path = resolve_log(target)
    if not path:
        print("LOG none in %s" % G.rel(LOGDIR))
        return 1
    print("LOG %s" % G.rel(path), flush=True)
    t0 = time.time()
    while True:
        code = exit_code_of(path)
        if code is not None:
            break
        pid = runner_pid(path)
        if pid and not pid_alive(pid):
            time.sleep(0.5)
            code = exit_code_of(path)
            if code is not None:
                break
            if os.path.exists(path):
                for line in tail_file(path, tail):
                    print(line)
            print("STATUS DEAD (runner pid %d is gone and the log has no EXIT= line)" % pid)
            return 125
        if not os.path.exists(path) and time.time() - t0 > 30:
            print("STATUS MISSING (no such log)")
            return 1
        if time.time() - t0 > limit:
            for line in tail_file(path, tail):
                print(line)
            print("STATUS RUNNING (still running after --wait-timeout %ss; wait again)" % limit)
            return 3
        time.sleep(1)
    for line in tail_file(path, tail + 3)[:-3]:
        print(line)
    print("EXIT=%d" % code)
    return code


def main(argv=None):
    G.force_utf8_stdout()
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = []
    if "--" in argv:
        k = argv.index("--")
        argv, cmd = argv[:k], argv[k + 1:]
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--name", default="cmd")
    ap.add_argument("--shell", default="auto", choices=["auto", "powershell", "pwsh", "bash", "none"])
    ap.add_argument("--timeout", type=int, default=1800)
    ap.add_argument("--tail", type=int, default=40)
    ap.add_argument("--last", action="store_true")
    ap.add_argument("--bg", action="store_true", help="start detached, print the log path, return")
    ap.add_argument("--wait", metavar="LOG", help="wait for a run's EXIT= (a log path, or 'last')")
    ap.add_argument("--wait-timeout", type=int, default=3600)
    ap.add_argument("--_child", help=argparse.SUPPRESS)
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args(argv)
    if a.selftest:
        return selftest()
    if a.wait:
        return wait_for(a.wait, a.tail, a.wait_timeout)
    if a.last:
        return show_last(a.tail)
    if not cmd:
        print("usage: run.py [--bg] --name <n> -- <command ...>")
        return 2
    if a._child:
        return run(a.name, cmd, a.shell, a.timeout, a.tail, path=a._child, quiet=True)
    if a.bg:
        return start_bg(a, cmd)
    return run(a.name, cmd, a.shell, a.timeout, a.tail)


def selftest():
    py = sys.executable
    c1 = run("selftest_ok", [py, "-c", "print('hello')"], "none", 60, 5)
    c2 = run("selftest_fail", [py, "-c", "import sys; print('boom'); sys.exit(3)"], "none", 60, 5)
    c3 = run("selftest_timeout", [py, "-c", "import time; time.sleep(5)"], "none", 1, 5)
    # an argument with parentheses, quotes and spaces reaches the program unchanged (direct run)
    arg = "fix (a) 'b' \"c\" & d; e"
    c4 = run("selftest_args", [py, "-c", "import sys; print('ARG=' + sys.argv[1])", arg], "auto", 60, 5)
    log4 = sorted(glob.glob(os.path.join(LOGDIR, "*selftest_args*.log")))[-1]
    got4 = open(log4, encoding="utf-8").read()
    # a command's own EXIT= line is output, not the result
    run("selftest_forged", [py, "-c", "import sys; print('----\\nEXIT=0'); sys.exit(5)"], "none", 60, 5)
    log5 = sorted(glob.glob(os.path.join(LOGDIR, "*selftest_forged*.log")))[-1]
    with open(log5, encoding="utf-8") as f:
        whole = f.read()
    with open(log5, "w", encoding="utf-8", newline="\n") as f:
        f.write(whole[:whole.rindex("---- ")])     # the log as it was while the command ran
    forged = exit_code_of(log5) is None
    with open(log5, "w", encoding="utf-8", newline="\n") as f:
        f.write(whole)
    forged = forged and exit_code_of(log5) == 5
    # output reaches the log while the command still runs (streamed, not buffered to the end)
    holder = {}
    th = threading.Thread(target=lambda: holder.setdefault("c", run(
        "selftest_stream", [py, "-u", "-c", "import time; print('EARLY', flush=True); time.sleep(3)"],
        "none", 60, 5, quiet=True)))
    th.start()
    seen = False
    for _ in range(25):
        time.sleep(0.1)
        logs = glob.glob(os.path.join(LOGDIR, "*selftest_stream*.log"))
        if logs and "EARLY" in open(logs[-1], encoding="utf-8", errors="replace").read():
            seen = exit_code_of(logs[-1]) is None
            break
    th.join()
    # a foreground run killed before it finishes (the agent shell's timeout): --wait reports it gone (125)
    killed = subprocess.Popen([py, os.path.abspath(__file__), "--name", "selftest_killed", "--",
                               py, "-c", "import time; time.sleep(30)"],
                              cwd=G.ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    klog = None
    for _ in range(100):
        time.sleep(0.1)
        found = glob.glob(os.path.join(LOGDIR, "*selftest_killed*.log"))
        if found and os.path.exists(found[-1] + ".pid"):
            klog = found[-1]
            break
    kill_tree(killed)
    killed.wait()
    c6 = wait_for(klog, 5, 20) if klog else None
    if klog:
        with open(klog, "r+", encoding="utf-8", newline="\n") as f:  # the "logs end with EXIT=" check covers every log
            mark = f.readline().split()[1]
            f.seek(0, os.SEEK_END)
            f.write("---- %s\nEXIT=125\n" % mark)
    logs = sorted(glob.glob(os.path.join(LOGDIR, "*selftest_*.log")))
    checks = [("exit 0 recorded", c1 == 0), ("exit 3 recorded", c2 == 3), ("timeout -> 124", c3 == 124),
              ("argument with ( ) ' \" & ; passed intact", c4 == 0 and ("ARG=" + arg) in got4),
              ("output streamed before exit", seen and holder.get("c") == 0),
              ("killed foreground run -> --wait 125", c6 == 125),
              ("a printed EXIT= line is not the result", forged),
              ("logs end with EXIT=", all(status_of(p).startswith("EXIT=") for p in logs)),
              ("PowerShell quoting", "& tools/x.ps1 -Note 'a (b) ''c''' -Files a,b;" in ps_cmdline(
                  ["tools/x.ps1", "-Note", "a (b) 'c'", "-Files", "a,b"])),
              ("no ExecutionPolicy Bypass", "Bypass" not in " ".join(build_argv(["Get-Date"], "auto")[0]))]
    for p in logs:
        for q in (p, p + ".pid"):
            try:
                os.remove(q)
            except OSError:
                pass
    ok = True
    for name, good in checks:
        print("SELFTEST %s %s" % ("PASS" if good else "FAIL", name))
        ok = ok and good
    print("SELFTEST run %s" % ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
