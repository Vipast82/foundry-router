"""Studio MCP relay (D58, v0.181.344): the Studio MCP servers of a Windows slot run inside
the Foundry Client, in the signed-in Windows session that runs Studio, and reach the
coordinator's gate and the sessions' Kilo through this relay.

Why: on a Windows slot the coordinator's commands arrive over ssh, as the admin account
(upkeep only, D59), in a session with no desktop. Studio runs in another account's desktop
session. An MCP server started over ssh is not known to reach that Studio (D58: no probe;
build the relay). So the client, which runs in Studio's session, starts the server there
and passes its stdin and stdout through a loopback socket.

  listener   RelayServer: 127.0.0.1 only, on studio.mcp_relay_port (0 = a free port).
             At each start it writes {v, port, token, pid} to the relay file
             (studio.mcp_relay_file; empty = default_file(): on Windows
             C:/Foundry/studio-slot/relay/mcp-relay.json, the slot layout; elsewhere
             ~/.config/foundry-client/mcp-relay.json). It is written in a folder of the
             client's own that is made private first (Windows: only the account running the
             client, administrators and SYSTEM, no inherited permissions; Linux: mode 700),
             so no one else can open it before the token is in it; the file gets the same
             permissions itself, then replaces the relay file. A file that cannot be made
             private is never written and the relay does not start.
  connector  python -m foundry_client.mcp_relay connect official|community [--file F]
             (the standard library and foundry_platform only; the slot's bin wrappers studio-mcp-official and
             robloxstudio-mcp run it). It reads the relay file, sends one JSON line
             {"v": 1, "token": ..., "server": ...}, waits for {"ok": true}, then passes
             bytes both ways until either side ends.

  reopen     python -m foundry_client.mcp_relay reopen [--slot-env F] [--task T] (v0.181.345,
             D49 W2): the slot's studio-reopen. One line {"v": 1, "token": ..., "op":
             "reopen", "place_id", "universe_id", "never", "task"}; the client reopens Studio
             (studio.py, forced: Studio is ended when it asks to save) and answers one line
             when the reopen has ended. The place comes from the slot's router settings
             (slot.env's STUDIO_OPEN and ROJO_NEVER_PLACE_IDS), else the client's own.
  ping       python -m foundry_client.mcp_relay ping (v0.181.346, D49 W3): the client answers
             with its release (a client older than this one answers "unknown request", which
             still shows the relay runs). The Windows slot's foundry-slot doctor asks it.
  luau       python -m foundry_client.mcp_relay luau --code C [--server community] (v0.181.346):
             one Studio MCP session through the relay that runs execute_luau and prints the
             answer's text (the doctor's place, HTTP and account check, as mcp-smoke.js does in
             a Linux slot's container).

The caller names only which server: the commands are fixed here (Studio's own mcp.bat of
the client's account, and the pinned robloxstudio-mcp), never taken from the caller. When
the caller's side closes, the server gets end of input and a few seconds to exit, then its
whole process tree is ended (on Windows a job object holds the tree, so a server's children
also end when the client itself exits or is killed). A server that exits closes the socket.
Off by default (studio.mcp_relay); a relay that cannot start is tried again every 30 s
while the setting is on.
"""
from __future__ import annotations

import hmac
import json
import os
import secrets as _rnd
import select
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Optional

import foundry_platform as _plat        # standard library only, beside this package

PROTOCOL = 1
KINDS = ("official", "community")
# = foundry_coordinator.mcp_stdio.COMMUNITY_PACKAGE and install/pins.env MCP_VERSION
# (tests/test_pins_agree_v303.py); the client never imports the coordinator's MCP client
COMMUNITY_PACKAGE = "@chrrxs/robloxstudio-mcp@3.6.0"
NPX = r"C:\Program Files\nodejs\npx.cmd"
HANDSHAKE_MAX = 4096          # bytes of the first line
HANDSHAKE_S = 10.0            # the whole first line, not each read
MAX_HANDSHAKES = 16           # connections still sending their first line
MAX_SESSIONS = 8
GRACE_S = 5.0                 # a server's time to exit after its end of input
RETRY_S = 30.0
# v0.181.345 (D49 W2): requests other than a server session (the slot's studio-reopen)
OPS = ("reopen", "ping")      # ping: v0.181.346 (the slot doctor's relay check)
MAX_OPS = 2                   # requests running at once
REOPEN_WAIT_S = 1500          # a Studio update (15 min), the close, the open and its settle
STDERR_KEEP = 2000            # the tail of a server's stderr kept for the client's events
# the slot layout's relay file (the connector's and the client's default on Windows)
SLOT_FILE = "C:/Foundry/studio-slot/relay/mcp-relay.json"


def _is_windows() -> bool:
    return _plat.is_windows()


def _system32(exe: str) -> str:
    return os.path.join(os.environ.get("SystemRoot") or r"C:\Windows", "System32", exe)


def server_argv(kind: str) -> list:
    """The command of one of the two Studio MCP servers, as the account running this client
    starts it (the same shapes as foundry_coordinator.mcp_stdio's defaults)."""
    if kind == "official":
        if not _is_windows():
            raise ValueError("the official Studio MCP server runs only on Windows")
        lad = os.environ.get("LOCALAPPDATA") or ""
        if not os.path.isabs(lad):
            raise ValueError("LOCALAPPDATA is not set for the account running the client")
        return [_system32("cmd.exe"), "/d", "/c", os.path.join(lad, "Roblox", "mcp.bat")]
    if kind == "community":
        import shutil
        if _is_windows():                       # npx.cmd is a batch file: it needs cmd.exe
            return [_system32("cmd.exe"), "/d", "/c",
                    shutil.which("npx.cmd") or shutil.which("npx") or NPX, "-y", COMMUNITY_PACKAGE]
        return [shutil.which("npx") or "npx", "-y", COMMUNITY_PACKAGE]
    raise ValueError(f"unknown MCP server {kind!r} (known: {', '.join(KINDS)})")


def default_file() -> Path:
    """The same on both sides (the connector needs nothing beyond the standard library)."""
    if _is_windows():
        return Path(SLOT_FILE)
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "foundry-client" / "mcp-relay.json"


def relay_file(st: dict) -> Path:
    f = str((st or {}).get("mcp_relay_file") or "").strip()
    return Path(os.path.expandvars(os.path.expanduser(f))) if f else default_file()


# ------------------------------------------------------------------ Windows pieces
def _own_sid() -> str:
    try:
        out = subprocess.run([_system32("whoami.exe"), "/user", "/fo", "csv", "/nh"],
                             capture_output=True, timeout=20,
                             creationflags=_plat.no_window_flags()).stdout
        # the name is in the console's code page; only the (ASCII) SID is read
        sid = out.decode("ascii", "replace").strip().rsplit(",", 1)[-1].strip().strip('"')
        return sid if sid.startswith("S-1-") else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


SID_RE = r"S-1-5-21-\d{1,10}-\d{1,10}-\d{1,10}-\d{1,10}"     # a local or domain account


def lock_file(path: Path, reader: str = "") -> str:
    """Windows: the file or folder keeps no inherited permission; only this account,
    administrators and SYSTEM may use it (a folder: and what is made in it). v0.181.345:
    `reader` (an account's SID, studio.mcp_relay_reader) may read it too: the slot's upkeep
    account, whose lanes' Kilo runs without administrator rights. '' when done, else why not."""
    import re
    sid = _own_sid()
    if not sid:
        return "the account running the client could not be read (whoami /user)"
    if reader and not re.fullmatch(SID_RE, reader):
        return f"studio.mcp_relay_reader {reader!r} is not an account SID"
    inh = "(OI)(CI)" if Path(path).is_dir() else ""
    try:
        r = subprocess.run([_system32("icacls.exe"), str(path), "/inheritance:r", "/grant:r",
                            f"*{sid}:{inh}F", f"*S-1-5-32-544:{inh}F", f"*S-1-5-18:{inh}F"]
                           + ([f"*{reader}:{inh}R"] if reader else []),
                           capture_output=True, timeout=30,
                           creationflags=_plat.no_window_flags())
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"icacls did not run ({e})"
    out = (r.stdout + r.stderr).decode("utf-8", "replace").strip()
    return "" if r.returncode == 0 else f"icacls failed: {out[:200]}"


def _job():
    """Windows: a job object that ends every process in it when its handle closes."""
    if not _is_windows():
        return None
    try:
        from foundry_coordinator import procjob
        return procjob._win_job()
    except Exception:                                             # noqa: BLE001
        return None


_jobs = threading.Lock()


def _kill(p: subprocess.Popen, job, once: list) -> None:
    """End the server's whole tree, once per session (`once`, shared by every caller, so a
    later call never signals a process group whose id was given out again): its job
    (Windows; children too, even after cmd.exe has exited), else taskkill /T, else its
    process group (POSIX)."""
    with _jobs:
        first, once[0] = not once[0], True
    if first:
        _end_tree(p, job)
    try:
        p.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def _end_tree(p: subprocess.Popen, job) -> None:
    if job is not None:
        try:
            from foundry_coordinator import procjob
            procjob._win_close(job, kill=True)
        except Exception:                                         # noqa: BLE001
            pass
    if not _is_windows():
        try:                                    # the group, even when its leader has exited
            import signal
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass
    if p.poll() is None:
        if _is_windows() and job is None:
            try:
                subprocess.run([_system32("taskkill.exe"), "/T", "/F", "/PID", str(p.pid)],
                               capture_output=True, timeout=15,
                               creationflags=_plat.no_window_flags())
            except (OSError, subprocess.TimeoutExpired):
                pass
        try:
            p.kill()
        except OSError:
            pass


def _read_line(conn: socket.socket, limit: int, deadline: float) -> tuple:
    """(the first line, the bytes after it). The deadline is for the whole line."""
    buf = b""
    while b"\n" not in buf:
        left = deadline - time.monotonic()
        if left <= 0:
            raise ValueError("the first line took too long")
        conn.settimeout(left)
        chunk = conn.recv(256)
        if not chunk:
            break
        buf += chunk
        if len(buf) > limit and b"\n" not in buf[:limit]:
            raise ValueError("the first line is too long")
    i = buf.find(b"\n")
    return (buf, b"") if i < 0 else (buf[:i], buf[i + 1:])


class RelayServer:
    """The client's side. `commands` replaces the two servers' commands (tests only)."""

    def __init__(self, file: Path, port: int = 0, commands: Optional[dict] = None,
                 log: Callable[[str], None] = print, max_sessions: int = MAX_SESSIONS,
                 locker: Optional[Callable[..., str]] = None,
                 ops: Optional[dict] = None, reader: str = ""):
        self.file = Path(file)
        self.port_wanted = int(port or 0)
        self.commands = commands
        self.log = log
        self.max_sessions = max_sessions
        self.locker = locker or (lock_file if _is_windows() else (lambda p: ""))
        self.token = ""
        self.port = 0
        self.sock: Optional[socket.socket] = None
        self.lock = threading.Lock()
        self.sessions: dict = {}           # id -> (Popen, job) or None while it starts
        self.handshakes = 0
        self.served = 0
        self.refused = 0
        self.ops = dict(ops or {})          # v0.181.345: {"reopen": callable(hello) -> reply}
        self.reader = str(reader or "")     # v0.181.345: one more account may read the file
        self.ops_running = 0
        self.requests = 0
        self._stop = threading.Event()
        self._n = 0

    # ---------------------------------------------------------------- lifecycle
    def start(self) -> "RelayServer":
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):     # Windows: no other process shares it
                s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            s.bind(("127.0.0.1", self.port_wanted))
            s.listen(16)
            port = s.getsockname()[1]
            token = _rnd.token_urlsafe(32)
            self._write_file(port, token)
        except (OSError, ValueError):
            s.close()
            raise
        self.sock, self.port, self.token = s, port, token
        threading.Thread(target=self._accept, name="mcp-relay", daemon=True).start()
        self.log(f"Studio MCP relay listening on 127.0.0.1:{self.port} ({self.file})")
        return self

    def _write_file(self, port: int, token: str) -> None:
        """The file is made in a private folder of our own: the folder is locked before the
        file exists, so no handle opened on it beforehand can ever read the token. The file
        gets its own (not inherited) permissions too, then replaces the relay file."""
        self.file.parent.mkdir(parents=True, exist_ok=True)
        d = self.file.parent / f".mcp-relay-{_rnd.token_hex(8)}"
        os.mkdir(d, 0o700)                                 # ours alone: fails if it exists
        tmp = d / self.file.name
        try:
            why = self.locker(d)
            if why:
                raise OSError(f"the relay file could not be made private: {why}")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                         0o600)
            try:
                os.write(fd, json.dumps({"v": PROTOCOL, "port": port, "token": token,
                                         "pid": os.getpid()}).encode("utf-8"))
            finally:
                os.close(fd)
            why = self.locker(tmp, self.reader) if self.reader else self.locker(tmp)
            if why:
                raise OSError(f"the relay file could not be made private: {why}")
            os.replace(tmp, self.file)
        finally:
            for x in (tmp, d):
                try:
                    os.unlink(x) if x is tmp else os.rmdir(x)
                except OSError:
                    pass

    def stop(self) -> None:
        """Quick: the listener closes and the file goes at once; the sessions' servers are
        ended in the background (a settings save waits for none of them)."""
        self._stop.set()
        if self.sock is not None:
            try:
                self.sock.shutdown(socket.SHUT_RDWR)       # wakes a blocked accept (POSIX)
            except OSError:
                pass
            try:
                self.sock.close()
            except OSError:
                pass
        with self.lock:
            live = [v for v in self.sessions.values() if v is not None]
        for p, job, once in live:
            threading.Thread(target=_kill, args=(p, job, once), daemon=True).start()
        # remove the file only while it is still this listener's (another client may have
        # started since and written its own)
        try:
            cur = json.loads(self.file.read_text(encoding="utf-8"))
            if cur.get("token") == self.token:
                self.file.unlink()
        except (OSError, ValueError, AttributeError):
            pass

    def status(self) -> dict:
        with self.lock:
            return {"on": not self._stop.is_set(), "port": self.port, "file": str(self.file),
                    "sessions": len(self.sessions), "served": self.served,
                    "refused": self.refused, "requests": self.requests}

    # ---------------------------------------------------------------- sessions
    def _accept(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            with self.lock:
                busy = self.handshakes >= MAX_HANDSHAKES
                if not busy:
                    self.handshakes += 1
                else:
                    self.refused += 1
            if busy:
                try:
                    conn.close()
                except OSError:
                    pass
                continue
            threading.Thread(target=self._session, args=(conn,), daemon=True).start()

    def _refuse(self, conn: socket.socket, why: str) -> None:
        with self.lock:
            self.refused += 1
        try:
            conn.sendall((json.dumps({"ok": False, "error": why}) + "\n").encode("utf-8"))
        except OSError:
            pass
        try:
            conn.close()
        except OSError:
            pass

    def _hello(self, conn: socket.socket):
        try:
            line, rest = _read_line(conn, HANDSHAKE_MAX, time.monotonic() + HANDSHAKE_S)
            hello = json.loads(line.decode("utf-8"))
            if not isinstance(hello, dict):
                raise ValueError("not a JSON object")
            return hello, rest
        except (OSError, ValueError, UnicodeDecodeError) as e:
            return f"bad first line ({e})"[:200], b""
        finally:
            with self.lock:
                self.handshakes -= 1

    def _op(self, conn: socket.socket, op, hello: dict) -> None:
        """One request (OPS), answered with one line when it has ended; at most MAX_OPS run."""
        fn = self.ops.get(op) if isinstance(op, str) and op in OPS else None
        if fn is None:
            return self._refuse(conn, f"unknown request {op!r}" + (
                "" if self.ops else " (this client takes no requests)"))
        # a ping answers at once and is never refused for running reopens (it only shows the
        # relay runs); the others count towards MAX_OPS
        counted = op != "ping"
        with self.lock:
            full = counted and self.ops_running >= MAX_OPS
            if counted and not full:
                self.ops_running += 1
            if not full:
                self.requests += 1
        if full:
            return self._refuse(conn, f"{MAX_OPS} requests are running; try again later")
        def gone() -> bool:                 # the caller closed (its ssh session ended)
            try:                            # a request sends nothing more: read and drop it
                while True:
                    r, _, _ = select.select([conn], [], [], 0)
                    if not r:
                        return False
                    if conn.recv(4096) == b"":
                        return True
            except (OSError, ValueError):
                return True
        try:
            try:
                out = fn(hello, gone)
            except Exception as e:                                # noqa: BLE001
                out = {"ok": False, "state": "failed", "error": f"{type(e).__name__}: {e}"[:300]}
            if not isinstance(out, dict):
                out = {"ok": False, "error": "the request gave no answer"}
            try:
                conn.settimeout(10)
                conn.sendall((json.dumps(out) + "\n").encode("utf-8"))
            except OSError:
                pass
        finally:
            if counted:
                with self.lock:
                    self.ops_running -= 1
            try:
                conn.close()
            except OSError:
                pass

    def _session(self, conn: socket.socket) -> None:
        hello, rest = self._hello(conn)
        if isinstance(hello, str):
            return self._refuse(conn, hello)
        if type(hello.get("v")) is not int or hello.get("v") != PROTOCOL:
            return self._refuse(conn, f"protocol {hello.get('v')!r}; this client speaks {PROTOCOL}")
        if not hmac.compare_digest(str(hello.get("token") or "").encode("utf-8"),
                                   self.token.encode("utf-8")):
            return self._refuse(conn, "wrong token (read the relay file again)")
        if "op" in hello:                               # v0.181.345: a request, not a session
            return self._op(conn, hello.get("op"), hello)
        kind = hello.get("server")
        if kind not in KINDS:
            return self._refuse(conn, f"unknown server {kind!r} (known: {', '.join(KINDS)})")
        try:
            argv = (self.commands or {}).get(kind) or server_argv(kind)
        except ValueError as e:
            return self._refuse(conn, str(e))
        with self.lock:
            full = len(self.sessions) >= self.max_sessions
            if not full:
                self._n += 1
                sid = self._n
                self.sessions[sid] = None
        if full:
            return self._refuse(conn, f"{self.max_sessions} relay sessions are open; try again later")
        kw = {}
        if _is_windows():
            kw["creationflags"] = _plat.no_window_flags()
        else:
            kw["start_new_session"] = True
        job = _job()
        try:
            p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, **kw)
        except OSError as e:
            with self.lock:
                self.sessions.pop(sid, None)
            if job is not None:
                from foundry_coordinator import procjob
                procjob._win_close(job, kill=False)
            return self._refuse(conn, f"{kind} server did not start: {e}"[:300])
        if job is not None:
            from foundry_coordinator import procjob
            procjob._win_assign(job, p)
        once = [False]
        with self.lock:
            self.sessions[sid] = (p, job, once)
        if self._stop.is_set():                         # stop() ran while this one started
            _kill(p, job, once)
            with self.lock:
                self.sessions.pop(sid, None)
            return self._refuse(conn, "the relay is stopping")
        with self.lock:
            self.served += 1
        tail = bytearray()
        ended = threading.Event()                       # we ended it (not its own exit)

        def err() -> None:
            while True:
                b = p.stderr.read1(4096)
                if not b:
                    return
                tail.extend(b)
                del tail[:-STDERR_KEEP]

        def up() -> None:                               # socket -> server stdin
            try:
                if rest:
                    p.stdin.write(rest)
                    p.stdin.flush()
                while True:
                    b = conn.recv(65536)
                    if not b:
                        break
                    p.stdin.write(b)
                    p.stdin.flush()
            except (OSError, ValueError):
                pass
            try:
                p.stdin.close()
            except (OSError, ValueError):
                pass
            # the caller is gone: the server gets GRACE_S to exit, then its whole tree is ended
            # (also when it exited and left a child holding its output open)
            try:
                p.wait(timeout=GRACE_S)
            except subprocess.TimeoutExpired:
                ended.set()
            _kill(p, job, once)

        try:
            conn.settimeout(None)
            conn.sendall((json.dumps({"ok": True, "server": kind}) + "\n").encode("utf-8"))
            threading.Thread(target=err, daemon=True).start()
            threading.Thread(target=up, daemon=True).start()
            while True:                                 # server stdout -> socket
                b = p.stdout.read1(65536)
                if not b:
                    break
                conn.sendall(b)
        except (OSError, ValueError):
            pass
        finally:
            if p.poll() is None:
                ended.set()                             # the relay ends it, not its own exit
            _kill(p, job, once)
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass
            with self.lock:
                self.sessions.pop(sid, None)
            rc = p.returncode
            if rc not in (0, None) and not self._stop.is_set() and not ended.is_set():
                t = bytes(tail).decode("utf-8", "replace").strip()
                self.log(f"Studio MCP relay: the {kind} server ended (exit {rc})"
                         + (f": {t[-300:]}" if t else ""))


# ------------------------------------------------------------------ the client's hooks
_follow = threading.Lock()


def _note(mgr, log) -> Callable[[str], None]:
    return log or (lambda s: mgr._event("client", s) if hasattr(mgr, "_event") else None)


def reopen_op(mgr, wait_s: float = REOPEN_WAIT_S, poll: float = 1.0) -> Callable[..., dict]:
    """v0.181.345 (D49 W2): the "reopen" request. The client's own Studio reopen (studio.py),
    forced (a slot's Studio is ended when it asks to save, as the Linux slot's studio-reopen
    kills it) and opened on the place the request names (studio.clean_overrides keeps only
    place ids). The answer comes when the job has ended, or after wait_s with the job going on;
    a caller that has gone stops the wait (its request slot is free again), not the job."""
    def run(hello: dict, gone: Callable[[], bool] = lambda: False) -> dict:
        reopen = getattr(mgr, "studio", None)
        if reopen is None:
            return {"ok": False, "state": "failed", "error": "this client has no Studio reopen"}
        ov = {"place_id": hello.get("place_id"), "universe_id": hello.get("universe_id"),
              "never_place_ids": hello.get("never")}
        task = str(hello.get("task") or "")[:80] or "a slot gate"
        job = reopen.start(task=task, overrides=ov, force=True)
        jid = str(job.get("job") or "")
        t0 = time.monotonic()
        while job.get("state") == "running" and time.monotonic() - t0 < wait_s:
            if gone():
                return {"ok": False, "state": "running", "job": jid,
                        "error": "the caller left; the reopen goes on in the client"}
            time.sleep(poll)
            job = reopen.get(jid) or job
        state = str(job.get("state") or "")
        if state == "running":
            return {"ok": False, "state": state, "job": jid,
                    "error": f"Studio's reopen had not ended after {int(wait_s)} s; it goes on "
                             f"in the client (job {jid})"}
        res = str(job.get("result") or "")
        return {"ok": state == "done", "state": state, "job": jid, "result": res,
                **({} if state == "done" else {"error": res or state})}
    return run


def ping_op(hello: dict, gone: Callable[[], bool] = lambda: False) -> dict:
    """v0.181.346 (D49 W3): the "ping" request: the client runs its relay (the slot doctor's
    first check) and says its release."""
    from . import __version__
    return {"ok": True, "state": "done", "client": __version__}


def _start(mgr, cfg: dict, note: Callable[[str], None]) -> bool:
    st = cfg.get("studio") or {}
    try:
        mgr.mcp_relay = RelayServer(relay_file(st), port=int(st.get("mcp_relay_port") or 0),
                                    log=note, ops={"reopen": reopen_op(mgr), "ping": ping_op},
                                    reader=str(st.get("mcp_relay_reader") or "").strip()).start()
        mgr.mcp_relay_error = ""
        return True
    except (OSError, ValueError) as e:
        mgr.mcp_relay = None
        why = f"{e}"
        f = relay_file(st)
        # the private folder's name is new at each try: said as one name, so a failure that
        # lasts is noted once
        import re as _re
        why = _re.sub(r"[^\s'\"]*\.mcp-relay-[0-9a-f]{16}[^\s'\"]*", f"<new {f.name}>", why)[:300]
        if why != getattr(mgr, "mcp_relay_error", ""):  # said once, not at every retry
            note(f"Studio MCP relay did not start: {why} (tried again every {RETRY_S:.0f} s "
                 "while it is on)")
        mgr.mcp_relay_error = why
        return False


def follow_setting(mgr, cfg: Optional[dict] = None,
                   log: Optional[Callable[[str], None]] = None) -> str:
    """At the client's start and after a settings save: the relay follows studio.mcp_relay and
    its port and file at once. Starts one only inside the client's run loop (mgr.relay_stop
    set by `foundry-client run`), so a manager in a test or a tool never listens. Returns
    stopped / started / restarted / unchanged / not started / failed (mgr.mcp_relay_error
    says why)."""
    note = _note(mgr, log)
    with _follow:
        if getattr(mgr, "mcp_relay_closed", False):     # the client is exiting
            return "unchanged"
        cfg = cfg if cfg is not None else mgr.cfg       # keep(): the settings as they are now
        st = cfg.get("studio") or {}
        on = st.get("mcp_relay") is True
        cur = getattr(mgr, "mcp_relay", None)
        if cur is not None and (not on or cur.port_wanted != int(st.get("mcp_relay_port") or 0)
                                or cur.file != relay_file(st)
                                or cur.reader != str(st.get("mcp_relay_reader") or "").strip()):
            cur.stop()
            mgr.mcp_relay = None
            if not on:
                note("Studio MCP relay stopped (studio.mcp_relay is off)")
                return "stopped"
            was = "restarted"
        elif cur is not None:
            return "unchanged"
        elif not on:
            mgr.mcp_relay_error = ""
            return "unchanged"
        else:
            was = "started"
        if getattr(mgr, "relay_stop", None) is None:
            return "not started"
        return was if _start(mgr, cfg, note) else "failed"


def keep(mgr, stop: threading.Event, every: float = RETRY_S) -> threading.Thread:
    """While studio.mcp_relay is on and no relay runs (a port in use, a file that could not be
    written), try again every `every` seconds until `stop` is set."""
    def loop() -> None:
        while not stop.wait(every):
            if getattr(mgr, "mcp_relay", None) is None:
                follow_setting(mgr)                     # reads mgr.cfg under the lock
    t = threading.Thread(target=loop, name="mcp-relay-keep", daemon=True)
    t.start()
    return t


def shutdown(mgr) -> None:
    """The client exits: the relay stops and no retry starts another."""
    with _follow:
        mgr.mcp_relay_closed = True
        cur = getattr(mgr, "mcp_relay", None)
        mgr.mcp_relay = None
    if cur is not None:
        cur.stop()


def status(mgr) -> dict:
    relay = getattr(mgr, "mcp_relay", None)
    if relay is not None:
        return relay.status()
    out = {"on": False}
    if getattr(mgr, "mcp_relay_error", ""):
        out["error"] = mgr.mcp_relay_error
    return out


# ------------------------------------------------------------------ the connector
def _err(err):
    return err or (lambda s: (sys.stderr.write(s + "\n"), sys.stderr.flush()))


def _ask(file: str, extra: dict, wait_s: float, err: Callable[[str], None]):
    """Send the first line (the token from the relay file, and `extra`) and read the answer
    line: (socket, reply, bytes after it), or an exit code (2) once `err` has said why."""
    path = file or os.environ.get("FOUNDRY_MCP_RELAY_FILE") or str(default_file())
    try:
        info = json.loads(Path(path).read_text(encoding="utf-8"))
        port, token = int(info["port"]), str(info["token"])
    except (OSError, ValueError, KeyError, TypeError) as e:
        err(f"mcp-relay: no Studio MCP relay to reach ({path}: {e}); the Foundry Client in "
            "the Studio account's session runs it (studio.mcp_relay)")
        return 2
    s = None
    try:
        s = socket.create_connection(("127.0.0.1", port), timeout=HANDSHAKE_S)
        s.sendall((json.dumps({"v": PROTOCOL, "token": token, **extra}) + "\n").encode("utf-8"))
        line, rest = _read_line(s, HANDSHAKE_MAX, time.monotonic() + wait_s)
        reply = json.loads(line.decode("utf-8") or "{}")
    except (OSError, ValueError) as e:
        if s is not None:
            s.close()
        err(f"mcp-relay: the relay on 127.0.0.1:{port} did not answer ({e})")
        return 2
    if not isinstance(reply, dict):
        reply = {"ok": False, "error": repr(reply)[:200]}
    return s, reply, rest


def connect(kind: str, file: str = "", stdin_fd: int = 0, stdout_fd: int = 1,
            err: Callable[[str], None] = None) -> int:
    """Pass this process's stdin and stdout through the client's relay to one Studio MCP
    server. Exit codes: 0 the session ended, 2 refused or no relay to reach."""
    err = _err(err)
    got = _ask(file, {"server": kind}, HANDSHAKE_S, err)
    if isinstance(got, int):
        return got
    s, reply, rest = got
    if reply.get("ok") is not True:
        err(f"mcp-relay: refused: {reply.get('error')}")
        s.close()
        return 2
    s.settimeout(None)

    def write_all(fd: int, b: bytes) -> None:
        while b:
            n = os.write(fd, b)
            b = b[n:]

    def up() -> None:                                   # our stdin -> the server
        try:
            while True:
                b = os.read(stdin_fd, 65536)
                if not b:
                    break
                s.sendall(b)
        except OSError:
            pass
        try:
            s.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    threading.Thread(target=up, daemon=True).start()
    try:
        if rest:
            write_all(stdout_fd, rest)
        while True:
            b = s.recv(65536)
            if not b:
                break
            write_all(stdout_fd, b)
    except OSError:
        pass
    finally:
        s.close()
    return 0


def read_slot_env(path: str) -> dict:
    """The slot's router settings as slot-secrets writes them (slot.env): {place_id,
    universe_id, never} from STUDIO_OPEN and ROJO_NEVER_PLACE_IDS; {} for anything unread."""
    import re
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return {}
    out, vals = {}, {}
    for line in text.splitlines():
        m = re.match(r"\s*(STUDIO_OPEN|ROJO_NEVER_PLACE_IDS)=['\"]?([^'\"]*)['\"]?\s*$", line)
        if m:
            vals[m.group(1)] = m.group(2)
    link = vals.get("STUDIO_OPEN", "")
    for key, name in (("place_id", "placeId"), ("universe_id", "universeId")):
        m = re.search(r"(?:^|\+)" + name + r":(\d{1,16})(?:\+|$)", link)
        if m and int(m.group(1)) > 0:
            out[key] = int(m.group(1))
    never = [int(x) for x in vals.get("ROJO_NEVER_PLACE_IDS", "").split()
             if x.isdigit() and len(x) <= 16 and int(x) > 0][:50]
    if never:
        out["never"] = never
    return out


def default_slot_env() -> str:
    """Where slot-secrets writes the slot's router settings for the account running it."""
    return str(Path.home() / ".config" / "foundry-slot" / "slot.env")


def reopen(file: str = "", slot_env: str = "", task: str = "",
           out: Callable[[str], None] = print, err: Callable[[str], None] = None,
           wait_s: float = REOPEN_WAIT_S + 60) -> int:
    """v0.181.345: ask the client to reopen Studio and wait for it. Exit codes: 0 Studio is
    back, 1 the reopen failed (the line says why), 2 no relay to reach or refused."""
    err = _err(err)
    req = {"op": "reopen", "task": str(task or "")[:80],
           **read_slot_env(slot_env or default_slot_env())}
    got = _ask(file, req, wait_s, err)
    if isinstance(got, int):
        return got
    s, reply, _ = got
    s.close()
    if reply.get("ok") is True:
        out(f"studio-reopen: Studio is back ({str(reply.get('result') or 'reopened')[:300]})")
        return 0
    why = str(reply.get("error") or reply.get("state") or "no reason given")[:400]
    if "state" not in reply:                    # the relay refused before any reopen
        err(f"mcp-relay: refused: {why}")
        return 2
    out(f"studio-reopen: Studio was not reopened: {why}")
    return 1


def ping(file: str = "", out: Callable[[str], None] = print,
         err: Callable[[str], None] = None) -> int:
    """v0.181.346: is the Studio account's client running its relay? Exit 0 it answered (a
    client older than v0.181.346 answers "unknown request": it runs the relay all the same),
    2 no relay to reach, refused or no answer."""
    err = _err(err)
    got = _ask(file, {"op": "ping"}, HANDSHAKE_S, err)
    if isinstance(got, int):
        return got
    s, reply, _ = got
    s.close()
    if reply.get("ok") is True:
        out(f"relay: the Studio account's client answers (Foundry {str(reply.get('client'))[:20]})")
        return 0
    why = str(reply.get("error") or "no reason given")[:300]
    # v0.181.345 answers "unknown request"; v0.181.344 reads no op and asks for a server
    if why.startswith(("unknown request", "unknown server")):
        out("relay: the Studio account's client answers (older than v0.181.346)")
        return 0
    err(f"mcp-relay: refused: {why}")
    return 2


RPC_LINE_MAX = 8 * 1024 * 1024  # the luau probe's longest JSON-RPC line
LUAU_WAIT_MS = 8000           # the Studio plugin polls its MCP server; time for it to attach


def _rpc_lines(s: socket.socket, buf: bytes, deadline: float):
    """JSON-RPC messages read from the relay socket, one per line, until the deadline."""
    while True:
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            try:
                msg = json.loads(line.decode("utf-8", "replace") or "null")
            except ValueError:
                continue
            if isinstance(msg, dict):
                yield msg
        left = deadline - time.monotonic()
        if left <= 0:
            return
        s.settimeout(min(left, 5.0))
        try:
            chunk = s.recv(65536)
        except socket.timeout:
            continue
        except OSError:
            return
        if not chunk:
            return
        buf += chunk
        if len(buf) > RPC_LINE_MAX:             # one line past this is no answer we read
            return


def luau(code: str, server: str = "community", file: str = "", wait_ms: int = LUAU_WAIT_MS,
         timeout: float = 180.0, out: Callable[[str], None] = print,
         err: Callable[[str], None] = None, nap: Callable[[float], None] = time.sleep) -> int:
    """v0.181.346 (D49 W3): run `code` in the slot's Studio through one relay session to a
    Studio MCP server (initialize, then tools/call execute_luau) and print the answer's text.
    Exit 0 Studio answered, 1 it did not (the line says why), 2 no relay to reach or refused."""
    err = _err(err)
    got = _ask(file, {"server": server}, HANDSHAKE_S, err)
    if isinstance(got, int):
        return got
    s, reply, rest = got
    if reply.get("ok") is not True:
        err(f"mcp-relay: refused: {reply.get('error')}")
        s.close()
        return 2
    deadline = time.monotonic() + max(1.0, float(timeout))
    msgs = None

    def send(obj: dict) -> None:
        s.settimeout(10)
        s.sendall((json.dumps(obj) + "\n").encode("utf-8"))

    def answer(want: int):
        for msg in msgs:
            if msg.get("id") == want and ("result" in msg or "error" in msg):
                return msg
        return None
    try:
        msgs = _rpc_lines(s, rest, deadline)
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "foundry-slot-doctor", "version": "1"}}})
        if answer(1) is None:
            out("luau: the Studio MCP server did not answer initialize")
            return 1
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        nap(max(0, int(wait_ms)) / 1000.0)
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
              "params": {"name": "execute_luau", "arguments": {"code": code}}})
        msg = answer(2)
    except OSError as e:
        out(f"luau: the relay session ended ({e})")
        return 1
    finally:
        s.close()
    if msg is None:
        out(f"luau: no answer from Studio within {int(timeout)} s")
        return 1
    if "error" in msg:
        out(f"luau: error {json.dumps(msg['error'])[:300]}")
        return 1
    res = msg.get("result") if isinstance(msg.get("result"), dict) else {}
    texts = [str(c.get("text") or "") for c in (res.get("content") or [])
             if isinstance(c, dict) and c.get("type") == "text"]
    out("\n".join(texts) if texts else json.dumps(res)[:2000])
    return 1 if res.get("isError") else 0


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="python -m foundry_client.mcp_relay")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("connect", help="pass stdin/stdout to a Studio MCP server through the relay")
    c.add_argument("server", choices=KINDS)
    c.add_argument("--file", default="", help="the relay file (default: FOUNDRY_MCP_RELAY_FILE, "
                                              f"else {SLOT_FILE} on Windows)")
    ro = sub.add_parser("reopen", help="reopen Studio through the client (a slot's studio-reopen)")
    ro.add_argument("--file", default="", help="the relay file (as for connect)")
    ro.add_argument("--slot-env", default="", help="the slot's router settings (default: "
                                                   "~/.config/foundry-slot/slot.env)")
    ro.add_argument("--task", default="")
    pg = sub.add_parser("ping", help="is the Studio account's client running its relay?")
    pg.add_argument("--file", default="", help="the relay file (as for connect)")
    lu = sub.add_parser("luau", help="run Luau in the slot's Studio through the relay")
    lu.add_argument("--code", required=True)
    lu.add_argument("--server", choices=KINDS, default="community")
    lu.add_argument("--file", default="", help="the relay file (as for connect)")
    lu.add_argument("--wait-ms", type=int, default=LUAU_WAIT_MS)
    lu.add_argument("--timeout", type=float, default=180.0)
    a = ap.parse_args(argv)
    if a.cmd == "reopen":
        return reopen(a.file, a.slot_env, a.task)
    if a.cmd == "ping":
        return ping(a.file)
    if a.cmd == "luau":
        return luau(a.code, a.server, a.file, a.wait_ms, a.timeout)
    if _is_windows():
        import msvcrt
        msvcrt.setmode(0, os.O_BINARY)
        msvcrt.setmode(1, os.O_BINARY)
    return connect(a.server, a.file)


if __name__ == "__main__":
    sys.exit(main())
