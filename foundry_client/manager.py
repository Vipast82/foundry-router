"""Runs and watches the components: start in dependency order, health-check, restart
with backoff when one dies or hangs, safe-point restarts for the Kilo server and
coordinator, rotating logs. One thread; the API and tray only call its methods."""
from __future__ import annotations
import foundry_platform as _plat

import copy
import json
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from foundry_platform import keys as KEYS
from . import __version__, secrets
from . import components as _components
from .components import (Spec, build, kilo_config_path, project_ids, safe_point, stack_argv)
from .config import COMPONENTS, OWNER_KEYS, config_path, expand, validate
from .link import RouterLink
from .probe import pid_alive
from .release_source import SourceList
from .update import UpdateCheck

BACKOFF = (2, 5, 15, 30, 60, 120)
LOG_MAX = 20 * 1024 * 1024                    # a bigger log becomes <name>.log.1 at a start
NO_WINDOW = _plat.NO_WINDOW      # CREATE_NO_WINDOW
START_GRACE = 90          # seconds a new process may take to become healthy
STOP_WAIT = 10            # seconds to wait for a killed process to go away
GUARD_EVERY = 60          # v0.181.354 (D65/B-12): seconds between port-owner checks of our Rojo
# v0.181.363: the router's pinned https address: an installer's repair writes it behind the client
ROUTER_DISK_KEYS = ("router_https", "router_fingerprint")
# v0.181.354 (D62, B-06 fix): the [studio] keys account-setup.ps1 -PlaceOnly writes into
# client.toml behind the running client; a save from memory takes them from the file first
STUDIO_DISK_KEYS = ("auto_reopen", "place_id", "universe_id", "never_place_ids")


class Proc:
    def __init__(self, spec: Spec):
        self.spec = spec
        self.p: Optional[subprocess.Popen] = None
        self.state = "stopped"        # stopped | starting | running | unhealthy | waiting | error
        self.detail = ""
        self.started_ts = 0.0
        self.restarts = 0
        self.fails = 0
        self.next_try = 0.0
        self.want = False             # should be running
        self.pending_restart = ""     # "" | "safe" | "now"
        self.pending_since = 0.0
        self.pending_reason = ""      # why a safe-point restart is still waiting
        self.restart_result = ""      # outcome of the last restart: restarted | failed: ... | cancelled
        self.adopted = False          # running, but started outside the client
        self.unhealthy_since = 0.0
        self.last_exit = ""           # how the last process we launched ended
        self.info: dict = {}          # what the health check learned (Rojo: sessionId ...)
        self.session_id = ""          # Rojo: last seen session id (change = plugin must reconnect)
        # v0.181.354 (D62, D65/B-12): the port guard (Spec.port_guard): when our launched process
        # was last found alone on its port (0 = not yet), and the last note made (said once)
        self.guard_at = 0.0
        self.guard_note = ""
        # v0.181.354 (C354-3): the pid of a process adopted at start that the port guard checks
        # (the listener found then); only that pid is ever stopped by the guard
        self.guard_pid: Optional[int] = None
        # v0.181.354 (fix F1): that process's create time (psutil), so a pid Windows gave to
        # another process later is never ended in its place; None = not read
        self.guard_ctime: Optional[float] = None


def _psutil():
    """psutil, or None when it is not installed (tests put a stand-in here)."""
    try:
        import psutil
    except ImportError:
        return None
    return psutil


def _create_time(pid: int) -> Optional[float]:
    """v0.181.354 (fix F1): a process's create time, or None (ended, denied, no psutil)."""
    ps = _psutil()
    if ps is None:
        return None
    try:
        t = ps.Process(int(pid)).create_time()
    except Exception:                                             # noqa: BLE001
        return None
    return float(t) if isinstance(t, (int, float)) else None


def _listens_on(pid: int, port: Optional[int]) -> Optional[bool]:
    """v0.181.354 (fix F1): whether pid listens on the TCP port (any address); None when the
    listeners cannot be read."""
    ps = _psutil()
    if ps is None or not port:
        return None
    try:
        listen = getattr(ps, "CONN_LISTEN", "LISTEN")
        return any(c.pid == pid and c.status == listen and c.laddr and c.laddr.port == port
                   for c in ps.net_connections(kind="tcp"))
    except Exception:                                             # noqa: BLE001
        return None


def _server_pid(procs: dict, name: str) -> Optional[int]:
    """An agent server component's process (kilo, opencode): ours, or the one that owns
    its port (adopted)."""
    pr = procs.get(name)
    if pr is None:
        return None
    if pr.p is not None and pr.p.poll() is None:
        return int(pr.p.pid)
    if pr.adopted and pr.spec.owner_pid:
        try:
            pid = pr.spec.owner_pid()
        except Exception:                                         # noqa: BLE001
            pid = None
        return int(pid) if isinstance(pid, int) and pid > 0 else None
    return None


def _norm(res) -> tuple[bool, str, dict]:
    ok, why, *rest = res
    return bool(ok), str(why), (rest[0] if rest else {}) or {}


class Manager:
    def __init__(self, cfg: dict, log_dir: Optional[str] = None,
                 popen: Callable = subprocess.Popen, clock: Callable[[], float] = time.time,
                 run: Callable = subprocess.run, cfg_path: Optional[Path] = None):
        self.cfg = cfg
        self.cfg_path = cfg_path       # v0.181.354: None = config.config_path() at each read
        self._place_note = ""          # v0.181.354: place_from_disk's last read failure (said once)
        self.popen = popen
        self.run = run                 # one-shot commands (kilo.jsonc generator)
        self.clock = clock
        self.lock = threading.RLock()
        self.log_dir = Path(log_dir or (Path(expand(cfg["client"]["state_dir"])) / "client-logs"))
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.procs: dict[str, Proc] = {n: Proc(s) for n, s in build(cfg).items()}
        self.stop_evt = threading.Event()
        self.thread: Optional[threading.Thread] = None
        self.net_thread: Optional[threading.Thread] = None
        self.events: list[dict] = []
        self._owner_agent_lock = threading.Lock()         # v0.181.383 (owner_agent)
        self.alerts: dict[str, dict] = {}       # things the operator must act on or know
        self.link = RouterLink(lambda: self.cfg["client"]["backend_url"], clock)
        # v0.181.407: tells the owner when the router does not answer. The tray sets `notify`
        self.notify: Optional[Callable[[str, str], bool]] = None
        from .router_watch import RouterWatch
        self.router_watch = RouterWatch(
            lambda: self.cfg, self.link, lambda: expand(self.cfg["client"]["state_dir"]), clock,
            alert=self._alert, clear_alert=self._clear_alert, event=self._event,
            notify=lambda title, text: bool(self.notify and self.notify(title, text)))
        # v0.181.361 (phase 8 R4): the router says where releases come from (GitHub by default)
        self.release_sources = SourceList(self._cfg_with_router,
                                          lambda: str(Path(self.cfg_path or config_path()).parent),
                                          clock=clock, event=lambda t: self._event("update", t),
                                          key_fn=self._router_key)
        self.update = UpdateCheck(lambda: self.cfg["client"].get("update_repo") or
                                  "Vipast82/foundry-router", clock, sources=self.release_sources,
                                  tell=lambda t: self._alert("release_check", t) if t else
                                  self._clear_alert("release_check"))
        from .selfupdate import Updater
        self.updater = Updater(self)
        from .client_requests import RequestQueue
        self.requests = RequestQueue(self)
        # v0.181.411: what takes the room here, measured once a day (the router's Storage page)
        from .disk import DiskReport
        self.disk = DiskReport(lambda: self.cfg, lambda: expand(self.cfg["client"]["state_dir"]), self.stop_evt,
                               clock, event=self._event)
        # v0.181.414: old copies of the coordinator's database that updates left (off as delivered)
        from .cleanup import Cleanup
        self.cleanup = Cleanup(lambda: self.cfg, lambda: expand(self.cfg["client"]["state_dir"]), self.updater.busy,
                               self.stop_evt, clock, event=self._event, broken_fn=self.updater.not_put_back)
        # v0.181.435: Claude Code's sessions for the training data (off as delivered)
        from .claude_sessions import ClaudeSessions
        self.claude_sessions = ClaudeSessions(lambda: self.cfg, self.stop_evt, clock, event=self._event)
        from .resources import ResourceWatch
        self.resources = ResourceWatch(
            lambda: self.cfg.get("resources") or {},
            alert=lambda key, text, level="warn": self._alert(key, text, level),
            clear_alert=self._clear_alert,
            event=self._event,
            game=lambda: (self.cfg.get("workspace") or {}).get("game") or "",
            protected=self._component_pids, clock=clock,
            kilo_pid=self._kilo_pid, kilo_pending=self._kilo_pending,
            restart_kilo=self._restart_kilo_for_memory,
            opencode_pid=self._opencode_pid, opencode_pending=self._opencode_pending,
            restart_opencode=self._restart_opencode_for_memory)
        from .studio import StudioReopen
        self.studio = StudioReopen(lambda: self.cfg.get("studio") or {},
                                   cfg["client"]["state_dir"],
                                   alert=lambda key, text: self._alert(key, text),
                                   read_place=self._studio_on_disk,
                                   log=lambda text: self._event("client", text))

    def _studio_on_disk(self) -> dict:
        """v0.181.354 (D62, B-06): the [studio] table of client.toml as it is on disk now,
        through the client's own loader (the file the client started from). account-setup.ps1
        -PlaceOnly rewrites the place there at every reseed, as the Studio account, and the
        running client never reloads it; a reopen reads it at each request. Raises when the
        file is missing or cannot be read (the reopen then uses the in-memory settings)."""
        from . import config as _config
        p = Path(self.cfg_path or _config.config_path())
        if not p.is_file():
            raise FileNotFoundError(f"{p} is not there")
        return _config.peek(p).get("studio")

    def place_from_disk(self, new: dict, incoming: Optional[dict] = None,
                        path: Optional[Path] = None) -> list:
        """v0.181.354 (D62, B-06 fix): before a save of settings built from memory (`new`, a
        copy about to be written), the [studio] place keys (STUDIO_DISK_KEYS) are taken from
        client.toml as it is on disk now: account-setup.ps1 -PlaceOnly rewrites them there at
        every reseed and the running client never reloads, so a save from memory would put the
        old place back (and the reopen, which reads the file, would refuse the new one).
        A key the save itself changes is kept: `incoming` (PUT /api/settings' document) names
        it with a value other than the one in memory. The keys taken go into self.cfg too, so
        memory and disk agree. A file that is missing or cannot be read changes nothing (the
        client's log says why, once per reason). Returns the keys whose value came from disk."""
        from . import config as _config
        p = Path(path or self.cfg_path or _config.config_path())
        try:
            if not p.is_file():
                return []
            disk = _config.peek(p).get("studio")
            if not isinstance(disk, dict):
                raise ValueError("its [studio] is not a table")
        except Exception as e:                                    # noqa: BLE001
            text = (f"settings save: the Studio place in {p} could not be read "
                    f"({type(e).__name__}: {e})"[:300] + "; the settings in memory are saved")
            if text != self._place_note:
                self._place_note = text
                self._event("client", text)
            return []
        self._place_note = ""
        st = new.get("studio")
        if not isinstance(st, dict):
            st = new["studio"] = {}
        sent = (incoming or {}).get("studio") if isinstance(incoming, dict) else None
        sent = sent if isinstance(sent, dict) else {}
        with self.lock:
            mem = self.cfg.get("studio") if isinstance(self.cfg.get("studio"), dict) else {}
            keep = {k for k in STUDIO_DISK_KEYS if k in sent and sent[k] != mem.get(k)}
            taken = []
            for k in STUDIO_DISK_KEYS:
                if k in keep or k not in disk:
                    continue
                if st.get(k) != disk[k]:
                    taken.append(k)
                st[k] = copy.deepcopy(disk[k])
                if isinstance(self.cfg.get("studio"), dict):
                    self.cfg["studio"][k] = copy.deepcopy(disk[k])
        if taken:
            self._event("client", "settings save: the Studio place keys " + ", ".join(taken)
                        + f" were read again from {p} (written there by account-setup)")
        return taken

    # ---------------------------------------------------------------- lifecycle

    def reload(self, cfg: dict) -> None:
        """New settings: rebuild specs; running components keep running until restarted."""
        with self.lock:
            self.cfg = cfg
            try:
                from . import secrets as _secrets
                _secrets.configure(cfg)
            except Exception:                                    # noqa: BLE001
                pass
            for n, s in build(cfg).items():
                if n in self.procs:
                    self.procs[n].spec = s
                else:
                    self.procs[n] = Proc(s)

    def start_all(self) -> None:
        with self.lock:
            for n in self.order():
                if self.cfg["components"][n]["enabled"]:
                    self.procs[n].want = True

    def order(self) -> list[str]:
        done, out = set(), []

        def visit(n, seen=()):
            if n in done or n in seen:
                return
            for d in self.procs[n].spec.after:
                if d in self.procs:
                    visit(d, (*seen, n))
            done.add(n)
            out.append(n)
        for n in COMPONENTS:
            if n in self.procs:
                visit(n)
        return out

    def run_forever(self, interval: float = 2.0) -> None:
        while not self.stop_evt.is_set():
            try:
                self.step()
                self.requests.poll()
                self.resources.maybe_tick()
                self.sweep_supervisors()
            except Exception as e:                                # noqa: BLE001
                self._event("client", f"internal error: {type(e).__name__}: {e}")
            self.stop_evt.wait(interval)

    def net_loop(self) -> None:
        """Router link every 30 s; the release check at start and every
        client.update_check_minutes (v0.181.257: was a fixed 6 h), then an automatic update
        when client.auto_update is on. Own thread: both can block for several seconds."""
        next_update = self.clock() + 20
        while not self.stop_evt.is_set():
            try:
                self.link.poll()
                self.router_watch.tick()
                self.disk.maybe_start()
                self.cleanup.maybe_start()
                self.claude_sessions.maybe_start()
                cl = self.cfg["client"]
                if cl.get("update_check", True) and self.clock() >= next_update:
                    self.update.poll()
                    next_update = self.clock() + 60 * max(5, int(cl.get("update_check_minutes")
                                                                 or 60))
                    self.updater.maybe_auto()
            except Exception as e:                                # noqa: BLE001
                self._event("client", f"background check failed: {type(e).__name__}: {e}")
            self.stop_evt.wait(30)

    def start_thread(self) -> None:
        if self.thread is None:
            self.thread = threading.Thread(target=self.run_forever, name="foundry-client-manager",
                                           daemon=True)
            self.thread.start()
            self.net_thread = threading.Thread(target=self.net_loop, name="foundry-client-net",
                                               daemon=True)
            self.net_thread.start()
            try:
                self.updater.resume_on_start()     # an update the previous client left running
            except Exception as e:                                # noqa: BLE001
                self._event("update", f"could not resume the update: {type(e).__name__}: {e}")

    def shutdown(self, stop_components: bool = True, adopted: bool = False) -> None:
        """`adopted`: also what an earlier client started (the systemd unit is stopped)."""
        self.stop_evt.set()
        if stop_components:
            for n in reversed(self.order()):
                self._kill(self.procs[n], "client exiting", adopted=adopted)

    # ---------------------------------------------------------------- control

    def start(self, name: str) -> dict:
        with self.lock:
            pr = self.procs[name]
            pr.want, pr.fails, pr.next_try = True, 0, 0.0
        self.step()
        return self.status(name)

    def stop(self, name: str) -> dict:
        with self.lock:
            pr = self.procs[name]
            pr.want = False
            pr.pending_restart = ""
            self._clear_alert(f"restart_wait:{name}")
            if not self._kill(pr, "stopped by the operator", adopted=True):
                pr.state, pr.detail = "error", pr.restart_result or "could not stop it"
            pr.fails, pr.next_try = 0, 0.0
        return self.status(name)

    def restart(self, name: str, force: bool = False, only_wanted: bool = False) -> dict:
        """Ask for a restart; the safe-point kind waits (see `result` in the answer). `only_wanted`: one that
        is stopped stays stopped (`want` in the answer says which)."""
        with self.lock:
            pr = self.procs[name]
            go = pr.want or not only_wanted
            if go:
                pr.want = True
                pr.restart_result = ""
                pr.pending_restart = "now" if force or not pr.spec.safe_restart else "safe"
                pr.pending_since, pr.pending_reason = self.clock(), ""
        if not go:
            return self.status(name)
        self.step()
        return self.with_result(name)

    def cancel_restart(self, name: str) -> dict:
        with self.lock:
            pr = self.procs[name]
            if pr.pending_restart:
                pr.pending_restart, pr.pending_reason = "", ""
                pr.restart_result = "cancelled"
                self._clear_alert(f"restart_wait:{name}")
                self._event(name, "pending restart cancelled")
        return self.with_result(name)

    def with_result(self, name: str) -> dict:
        st = self.status(name)
        pr = self.procs[name]
        st["result"] = (f"waiting for a safe point: {pr.pending_reason}" if pr.pending_restart
                        else pr.restart_result)
        return st

    # ---------------------------------------------------------------- the loop

    def _gather(self) -> tuple[dict, Optional[tuple]]:
        """Health probes and the safe-point read, taken WITHOUT the lock: they do network and
        SQLite I/O that must not stall the status API and the tray."""
        probes: dict = {}
        for n, pr in list(self.procs.items()):
            if (pr.want or pr.pending_restart) and pr.spec.health:
                probes[n] = self._probe(pr)
        safe = None
        if any(pr.pending_restart == "safe" for pr in self.procs.values()):
            safe = safe_point(self.cfg["client"]["state_dir"], (self.cfg.get("workspace") or {}).get("game") or "")
        return probes, safe

    @staticmethod
    def _probe(pr: Proc) -> tuple[bool, str, dict]:
        try:
            return _norm(pr.spec.health())
        except Exception as e:                                    # noqa: BLE001
            return False, f"health check failed: {type(e).__name__}: {e}", {}

    def step(self) -> None:
        probes, safe = self._gather()
        with self.lock:
            now = self.clock()
            for n in self.order():
                self._step_one(n, self.procs[n], now, probes, safe)

    def _step_one(self, n: str, pr: Proc, now: float, probes: dict, safe) -> None:
        cl = self.cfg["client"]
        if pr.p is not None and pr.p.poll() is not None:        # a process we launched ended
            code = pr.p.poll()
            pr.p = None
            pr.last_exit = f"exited with code {code}"
            if pr.want and not pr.pending_restart:
                pr.fails += 1
                pr.next_try = now + BACKOFF[min(pr.fails - 1, len(BACKOFF) - 1)]
                self._event(n, f"exited with code {code}; retry in {int(pr.next_try - now)} s")
                pr.state, pr.detail = "error", pr.last_exit
        running = pr.p is not None or pr.adopted

        if pr.pending_restart:
            blocked = False
            if pr.pending_restart == "safe" and running:
                if safe is None:                         # the request arrived after the gather
                    safe = safe_point(cl["state_dir"], (self.cfg.get("workspace") or {}).get("game") or "")
                ok, why = safe
                if not ok:
                    blocked, pr.pending_reason = True, why
                    limit = int(cl.get("safe_restart_max_wait_minutes") or 0) * 60
                    key = f"restart_wait:{n}"
                    if limit and now - pr.pending_since > limit and key not in self.alerts:
                        self._alert(key, f"The {pr.spec.label} restart has waited "
                                         f"{int((now - pr.pending_since) // 60)} min for a safe "
                                         f"point ({why}). Restart now, or cancel it.")
                        self._event(n, f"restart still waiting for a safe point: {why}")
            if not blocked:
                if self._kill(pr, "restarting", adopted=True):
                    pr.restarts += 1
                    pr.restart_result = "restarted"
                else:
                    pr.restart_result = "failed: " + (pr.restart_result or "could not stop it")
                    pr.state, pr.detail = "error", pr.restart_result
                pr.pending_restart, pr.pending_reason = "", ""
                self._clear_alert(f"restart_wait:{n}")
                pr.next_try, pr.unhealthy_since = 0.0, 0.0
                running = pr.p is not None or pr.adopted
                if pr.restart_result.startswith("failed"):
                    return

        if not pr.want:
            if not running:
                pr.state = "stopped"
                pr.detail = "disabled" if not self.cfg["components"][n]["enabled"] else "stopped"
            return

        if not running:
            if now < pr.next_try:
                return
            if pr.spec.port_guard is not None:
                # v0.181.354 (D62, D65/B-12): a process of another account on the port is never
                # adopted and ours is not started beside it (Rojo has no sign-in)
                verdict, why = self._port_guard(n, pr, None)
                if verdict == "other":
                    pr.state, pr.detail = "error", why
                    pr.next_try = now + 30
                    return
            if pr.spec.health:                       # a fresh read: the old probe predates any kill
                ok, why, info = self._probe(pr)
                if ok:                               # started outside the client: adopt, don't duplicate
                    pr.adopted, pr.info = True, info
                    pr.state, pr.detail = "running", f"{why} (started outside the client)"
                    self._adopted_guard(pr, now)
                    self._seen_info(n, pr, info)
                    return
                if pr.spec.port and _components.port_open(pr.spec.port):
                    # something answers on the port but is not healthy (a wrong password, a
                    # wedged server, another program): a second copy could not bind it
                    pr.state, pr.detail = "error", f"{why}; the port is held by another process"
                    pr.next_try = now + 30
                    return
            elif pr.spec.port and pr.spec.owner_pid and _components.port_open(pr.spec.port):
                # 2026-10-28: a component with no health check (Blender: its add-on socket opens
                # only after Connect) that already listens on its port was started outside the
                # client: adopt it, never start a second copy
                pid = pr.spec.owner_pid()
                if pid:
                    pr.adopted, pr.info = True, {"pid": pid}
                    pr.state, pr.detail = "running", (f"port {pr.spec.port} held by pid {pid} "
                                                      f"(started outside the client)")
                    self._adopted_guard(pr, now)
                    return
            if any(self.procs[d].want and self.procs[d].state not in ("running",)
                   for d in pr.spec.after if d in self.procs):
                pr.state, pr.detail = "waiting", "waiting for " + ", ".join(pr.spec.after)
                return
            self._launch(pr)
            return

        if (pr.spec.port_guard is not None and isinstance(pr.p, subprocess.Popen)
                and pr.p.poll() is None and (not pr.guard_at or now - pr.guard_at >= GUARD_EVERY)):
            # v0.181.354 (D62, D65/B-12): the process we launched must be the only one listening
            # on its port (on any address), checked after its start and then every GUARD_EVERY s
            verdict, why = self._port_guard(n, pr, pr.p.pid)
            if verdict in ("other", "account"):
                self._kill(pr, "stopped by the port check (see the note before)")
                pr.state, pr.detail = "error", why
                pr.next_try = now + 30
                return
            if verdict in ("ours", "unknown"):
                pr.guard_at = now
        elif (pr.spec.port_guard is not None and pr.adopted and pr.p is None
                and (not pr.guard_at or now - pr.guard_at >= GUARD_EVERY)):
            # v0.181.354 (D62, C354-3): a process adopted at start (a listener of this account
            # found before our start, checked then) is checked again on the same cycle as one we
            # started: another account's listener beside it stops it, as it stops ours
            verdict, why = self._port_guard(n, pr, None, stopping=True)
            if verdict == "other":
                self._stop_adopted(pr, "stopped by the port check (see the note before)")
                pr.state, pr.detail = "error", why
                pr.next_try = now + 30
                return
            pr.guard_at = now
        if pr.spec.health:
            ok, why, info = probes.get(n) or self._probe(pr)
            if ok:
                pr.state = "running"
                pr.detail = why + (" (started outside the client)" if pr.adopted else "")
                pr.unhealthy_since, pr.info = 0.0, info
                self._seen_info(n, pr, info)
                if pr.p is not None and now - pr.started_ts > 120:
                    pr.fails = 0
                return
            if pr.adopted and pr.spec.owner_pid and pr.spec.owner_pid() is None:
                pr.adopted = False                   # it went away on its own: normal start path
                pr.state, pr.detail = "stopped", "the external process ended"
                return
            grace = pr.p is not None and now - pr.started_ts < START_GRACE
            pr.state, pr.detail = ("starting" if grace else "unhealthy"), why
            if grace:
                return
            if not pr.unhealthy_since:
                pr.unhealthy_since = now
            limit = int(cl.get("unhealthy_restart_seconds") or 0)
            if limit and now - pr.unhealthy_since > limit and not pr.pending_restart:
                pr.pending_restart = "safe" if pr.spec.safe_restart else "now"
                pr.pending_since, pr.pending_reason = now, ""
                self._event(n, f"unhealthy for {int(now - pr.unhealthy_since)} s ({why}); "
                               f"restarting ({pr.pending_restart})")
        elif pr.p is not None:
            pr.state, pr.detail = "running", f"pid {pr.p.pid}"

    def _adopted_guard(self, pr: Proc, now: float) -> None:
        """v0.181.354 (D62, C354-3): a process adopted with a port guard was checked just now
        (before the adoption, in the start path): the next check is GUARD_EVERY s on, and the
        pid that listened then is the one the guard may stop."""
        if pr.spec.port_guard is None:
            return
        pr.guard_at = now
        pid = None
        if pr.spec.owner_pid:
            try:
                pid = pr.spec.owner_pid()
            except Exception:                                     # noqa: BLE001
                pid = None
        pr.guard_pid = int(pid) if isinstance(pid, int) and pid > 0 else None
        # v0.181.354 (fix F1): its create time, read with the pid
        pr.guard_ctime = _create_time(pr.guard_pid) if pr.guard_pid else None

    def _stop_adopted(self, pr: Proc, why: str) -> None:
        """v0.181.354 (D62, C354-3): stop a process adopted at start that the port guard
        refused. Only the pid found at the adoption (guard_pid) is ended: the port's owner now
        may be the other account's process. Without that pid, nothing is ended and the note
        says to end it by hand.
        v0.181.354 (fix F1): and only while a process with that pid and the create time read at
        the adoption still exists and still listens on the port: an adopted Rojo that ended may
        have left its pid to another process (Windows reuses pids), which is never ended."""
        pid, ctime, label = pr.guard_pid, pr.guard_ctime, pr.spec.label
        pr.adopted, pr.guard_pid, pr.guard_ctime, pr.guard_at = False, None, None, 0.0
        if pid is None or not pid_alive(pid):
            if pid is None:
                self._event(pr.spec.name, f"{label}: the process started outside the client "
                                          "could not be found to stop it; end it by hand")
            return
        now_ctime = _create_time(pid)
        if ctime is None or now_ctime is None or abs(now_ctime - ctime) > 0.01:
            self._event(pr.spec.name, f"{label}: pid {pid} could not be confirmed as the process "
                                      "started outside the client (it may have ended and its "
                                      "pid gone to another process), so it was not stopped; "
                                      "end that process by hand if it is still running")
            return
        if not _listens_on(pid, pr.spec.port):
            self._event(pr.spec.name, f"{label}: the process started outside the client (pid "
                                      f"{pid}) no longer listens on port {pr.spec.port} (or "
                                      "its listeners could not be read), so it was not "
                                      "stopped; end it by hand if it is still running")
            return
        self._kill_pid(pid, None, pr.spec.name != "coordinator")
        deadline = time.monotonic() + STOP_WAIT
        while pid_alive(pid) and time.monotonic() < deadline:
            time.sleep(0.25)
        if pid_alive(pid):
            self._event(pr.spec.name, f"{label}: could not stop the process that was started "
                                      f"outside the client (pid {pid}); end it by hand")
            return
        self._event(pr.spec.name, why)

    def _port_guard(self, n: str, pr: Proc, own: Optional[int], stopping: bool = False) -> tuple:
        """v0.181.354 (D62, D65/B-12): run the component's port guard; (verdict, detail), the
        detail in plain words. A refusal or a check that cannot tell is noted once (an event and
        a line in the component's log), not at every try. stopping (C354-3): the check of a
        running process adopted at start (a refusal stops it)."""
        port = pr.spec.port
        try:
            verdict, why = pr.spec.port_guard(own)
        except Exception as e:                                    # noqa: BLE001
            verdict, why = "unknown", f"the port check failed ({type(e).__name__}: {e})"[:200]
        if verdict == "other":
            done = "stopped" if own or stopping else "not started"
            text = (f"{pr.spec.label} {done}: port {port} is "
                    f"also listened on by {why}, which is not this client's {pr.spec.label}; "
                    f"end that process (or free the port) and the client starts it again")
        elif verdict == "account" and own:
            text = (f"{pr.spec.label} stopped: port {port} is also listened on by {why}, not by "
                    f"the {pr.spec.label} this client started; the one already there is "
                    f"adopted at the next try")
        elif verdict == "unknown":
            text = f"{pr.spec.label}: the owner of port {port} was not checked: {why}"
        else:
            pr.guard_note = ""               # cleared: a later refusal is noted again
            return verdict, why
        if text != pr.guard_note:
            pr.guard_note = text
            self._event(n, text)
            self._log_line(n, text)
        return verdict, text

    def _log_line(self, n: str, text: str) -> None:
        try:
            with open(self.log_dir / f"{n}.log", "ab", buffering=0) as f:
                f.write(f"=== {time.strftime('%Y-%m-%d %H:%M:%S')} {text}\n".encode("utf-8"))
        except OSError:
            pass

    def _seen_info(self, n: str, pr: Proc, info: dict) -> None:
        """Rojo gets a new session id every time it starts; Studio's plugin does not follow."""
        sid = str((info or {}).get("sessionId") or "")
        if not sid:
            return
        if pr.session_id and sid != pr.session_id:
            self._alert("rojo_reconnect", "Rojo restarted (new session). Reconnect the Rojo "
                                          "plugin in Studio: open the Rojo panel and click "
                                          "Connect.")
            self._event(n, "new Rojo session: the Studio plugin must reconnect")
        pr.session_id = sid

    def _launch(self, pr: Proc) -> None:
        s = pr.spec
        if s.problem:
            pr.state, pr.detail = "error", s.problem
            pr.next_try = self.clock() + 30
            return
        missing = [k for k in s.secrets if not secrets.get(k)]
        if missing:
            pr.state, pr.detail = "error", "missing secret(s): " + ", ".join(missing) + \
                " (set them on the Secrets tab)"
            pr.next_try = self.clock() + 30
            return
        # v0.181.398: a component gets the keys it declares and those its own config names, not
        # every key this user has set; the log says which were left out (names, never a value)
        keep = _components.keys_from_the_user(self.cfg, s.name)
        env = {**KEYS.without(keep=keep), **s.env, **secrets.env_for(s.secrets)}
        env = {k: env[k] for k in KEYS.but(env, *OWNER_KEYS)}   # also when old settings name it
        left = sorted(k for k in os.environ if KEYS.is_key(k) and k not in env)
        path = self.log_dir / f"{s.name}.log"
        try:
            if path.stat().st_size > LOG_MAX:
                os.replace(path, path.with_name(path.name + ".1"))
        except OSError:                      # none yet, or a process still writes it
            pass
        logf = open(path, "ab", buffering=0)
        logf.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} start: {self._show(s.argv)}\n"
                   .encode())
        if left:
            logf.write(("=== not passed on (this component does not name them): "
                        + ", ".join(left) + "\n").encode())
        try:
            pr.p = self.popen(s.argv, cwd=s.cwd or None, env=env, stdout=logf,
                              stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                              creationflags=NO_WINDOW)
        except OSError as e:
            pr.state, pr.detail = "error", f"cannot start: {e}"
            pr.fails += 1
            pr.next_try = self.clock() + BACKOFF[min(pr.fails - 1, len(BACKOFF) - 1)]
            return
        finally:
            logf.close()
        pr.adopted = False
        pr.guard_at = 0.0                    # v0.181.354: the new process is checked again
        pr.guard_pid, pr.guard_ctime = None, None
        pr.started_ts = self.clock()
        pr.state, pr.detail = "starting", f"pid {pr.p.pid}"
        self._event(s.name, "started")

    def _kill(self, pr: Proc, why: str, adopted: bool = True) -> bool:
        """Stop the component's process: the one we launched, or (adopted=True) one that was
        running before the client started, found through its port or heartbeat. True when
        nothing of it is left. On failure `restart_result` says why."""
        p = pr.p
        if p is not None and p.poll() is None:
            self._kill_pid(p.pid, p, pr.spec.name != "coordinator")
            pr.p = None
        elif pr.adopted and adopted:
            pr.p = None
            pid = pr.spec.owner_pid() if pr.spec.owner_pid else None
            if pid is not None:
                self._kill_pid(pid, None, pr.spec.name != "coordinator")
                deadline = time.monotonic() + STOP_WAIT
                while pid_alive(pid) and time.monotonic() < deadline:
                    time.sleep(0.25)
                if pid_alive(pid):
                    pr.restart_result = (f"could not stop the process that was started outside "
                                         f"the client (pid {pid})")
                    self._event(pr.spec.name, pr.restart_result)
                    return False
            elif pr.spec.owner_pid is None or self._answers(pr):
                pr.restart_result = ("it was started outside the client and the client cannot "
                                     "find its process; stop it by hand once")
                return False
        elif pr.adopted:
            return True                      # the client is exiting: leave external processes alone
        else:
            pr.p = None                      # nothing is running: only make the state truthful
            pr.state, pr.detail = "stopped", why
            return True
        pr.adopted = False
        pr.state, pr.detail = "stopped", why
        self._event(pr.spec.name, why)
        return True

    def _answers(self, pr: Proc) -> bool:
        """Is the component still there (its health check, or its port)?"""
        if pr.spec.health:
            return self._probe(pr)[0]
        return bool(pr.spec.port and _components.port_open(pr.spec.port))

    @staticmethod
    def _kill_pid(pid: int, p: Optional[subprocess.Popen], tree: bool = True) -> None:
        try:
            if _plat.is_windows():
                # W1.9: the coordinator's process tree holds the DETACHED studio_gate
                # runner (and its MCP children) while a gate runs; `/T` on the coordinator
                # killed it mid-playtest. The coordinator is stopped alone; every other
                # component still goes with its tree.
                subprocess.run(["taskkill", "/PID", str(pid), *(["/T"] if tree else []), "/F"],
                               capture_output=True,
                               creationflags=NO_WINDOW, timeout=30)
            elif p is not None:
                p.terminate()
                try:
                    p.wait(15)
                except subprocess.TimeoutExpired:
                    p.kill()
            else:
                import signal
                os.kill(pid, signal.SIGTERM)
                for _ in range(60):
                    if not pid_alive(pid):
                        return
                    time.sleep(0.25)
                os.kill(pid, signal.SIGKILL)
        except Exception:                                        # noqa: BLE001
            pass

    @staticmethod
    def _show(argv: list) -> str:
        return " ".join(str(a) for a in argv)          # argv never holds secrets

    def _kilo_pid(self) -> Optional[int]:
        """The Kilo server's process: ours, or the one that owns its port (adopted)."""
        return _server_pid(self.procs, "kilo")

    def _kilo_pending(self) -> bool:
        pr = self.procs.get("kilo")
        return bool(pr is not None and pr.pending_restart)

    def _restart_kilo_for_memory(self, why: str) -> str:
        """The resource watch's request: Kilo's ordinary safe-point restart, never forced."""
        if "kilo" not in self.procs:
            return "the client manages no Kilo server"
        if not self.cfg["components"]["kilo"].get("enabled", True):
            return "the Kilo component is disabled"
        st = self.restart("kilo")
        self._event("kilo", f"restart asked by the resource watch: {why}")
        return str(st.get("result") or "pending")

    # v0.181.256: the same memory rule for the OpenCode server (a Bun process like Kilo)
    def _opencode_pid(self) -> Optional[int]:
        return _server_pid(self.procs, "opencode")

    def _opencode_pending(self) -> bool:
        pr = self.procs.get("opencode")
        return bool(pr is not None and pr.pending_restart)

    def _restart_opencode_for_memory(self, why: str) -> str:
        """OpenCode's ordinary safe-point restart, never forced."""
        if "opencode" not in self.procs:
            return "the client manages no OpenCode server"
        if not (self.cfg["components"].get("opencode") or {}).get("enabled", False):
            return "the OpenCode component is disabled"
        st = self.restart("opencode")
        self._event("opencode", f"restart asked by the resource watch: {why}")
        return str(st.get("result") or "pending")

    def sweep_supervisors(self, force: bool = False, ps=None) -> dict:
        """Stop upgrade-supervisor loops for this coordinator state that are not the client's
        own (older clients left them: suploops.py). Only while the client's own supervisor
        runs, at most once a minute; a loop in the middle of an upgrade is left alone."""
        now = self.clock()
        if not force and now < getattr(self, "_sup_sweep_at", 0.0):
            return {}
        self._sup_sweep_at = now + 60
        pr = self.procs.get("supervisor")
        if pr is None or pr.state != "running" or not (pr.p is not None or pr.adopted):
            return {}
        keep = set()
        if pr.p is not None and getattr(pr.p, "pid", None):
            keep.add(int(pr.p.pid))
        own = pr.spec.owner_pid() if pr.spec.owner_pid else None
        if own:
            keep.add(int(own))
        if not keep:
            return {}
        from . import suploops
        res = suploops.sweep(expand(self.cfg["client"]["state_dir"]), keep,
                             lambda pid: self._kill_pid(pid, None, True), ps=ps)
        for pid in res["stopped"]:
            self._event("supervisor", f"stopped an extra upgrade supervisor (pid {pid}) that "
                                      f"an earlier client left running")
        busy = tuple(res["busy"])
        if busy and busy != getattr(self, "_sup_busy_seen", ()):
            self._event("supervisor", "an extra upgrade supervisor is in the middle of an "
                                      f"upgrade (pid {', '.join(map(str, busy))}); it is "
                                      "stopped once that upgrade ends")
        self._sup_busy_seen = busy
        return res

    def _component_pids(self) -> set:
        """The managed components' own processes: the resource watch never stops them."""
        out = set()
        for pr in list(self.procs.values()):
            if pr.p is not None and getattr(pr.p, "pid", None):
                out.add(int(pr.p.pid))
            if pr.adopted and pr.spec.owner_pid:
                try:
                    pid = pr.spec.owner_pid()
                except Exception:                                 # noqa: BLE001
                    pid = None
                if isinstance(pid, int) and pid > 0:
                    out.add(pid)
        return out

    def _event(self, name: str, text: str) -> None:
        self.events.append({"ts": self.clock(), "component": name, "text": text})
        del self.events[:-200]

    def _alert(self, key: str, text: str, level: str = "warn") -> None:
        self.alerts[key] = {"key": key, "text": text, "level": level, "ts": self.clock()}

    def _clear_alert(self, key: str) -> None:
        self.alerts.pop(key, None)

    def dismiss_alert(self, key: str) -> bool:
        with self.lock:
            return self.alerts.pop(key, None) is not None

    # ---------------------------------------------------------------- kilo.jsonc

    def apply_kilo_config(self, project: str = "", dry_run: bool = False,
                          reload: bool = True) -> dict:
        """Regenerate the role-rule permission blocks of kilo.jsonc with the coordinator's
        generator (it backs the file up, writes, reads it back and restores on any mismatch),
        then reload Kilo at the next safe point. Never raises: {ok, error?, ...}."""
        from foundry_automation import jsonc
        cfg = self.cfg
        path = kilo_config_path(cfg, project)
        if not path or not os.path.isfile(path):
            return {"ok": False, "error": f"kilo.jsonc not found ({path or 'no game folder set'}); "
                                          f"set workspace.kilo_config"}

        def valid() -> str:
            try:
                with open(path, encoding="utf-8") as f:
                    jsonc.parse(f.read())
                return ""
            except (OSError, ValueError) as e:
                return str(e)
        bad = valid()
        if bad:
            return {"ok": False, "error": f"kilo.jsonc is not valid JSONC, nothing changed: {bad}"}
        ids = project_ids(cfg["workspace"]["profiles"])
        project = project or cfg["workspace"].get("project") or (ids[0] if len(ids) == 1 else "")
        if not project:
            return {"ok": False, "error": "which project? " + (
                "set workspace.project (found: " + ", ".join(ids) + ")" if ids else
                "no project.toml under the profiles folder")}
        state = expand(cfg["client"]["state_dir"])
        argv = [*stack_argv(cfg), "coordinator", "--state", state, "--profiles",
                expand(cfg["workspace"]["profiles"]), "kilo-config", project, "--path", path]
        if not dry_run:
            argv.append("--apply")
        env = {**KEYS.without(), **secrets.env_for(cfg["components"]["coordinator"].get("secrets") or [])}
        try:
            r = self.run(argv, capture_output=True, text=True, timeout=120, env=env,
                         cwd=expand(cfg["workspace"]["deploy"]) or None, creationflags=NO_WINDOW)
        except (OSError, subprocess.SubprocessError) as e:
            return {"ok": False, "error": f"could not run the generator: {e}"}
        out = (r.stdout or "").strip()
        try:
            res = json.loads(out[out.index("{"):]) if "{" in out else {}
        except ValueError:
            res = {}
        if r.returncode != 0 or not isinstance(res, dict) or "changed" not in res:
            msg = ((r.stderr or "").strip() or out)[-500:] or f"exit code {r.returncode}"
            return {"ok": False, "error": msg}
        result = {"ok": True, "project": project, "path": path, "dry_run": dry_run,
                  "changed": res.get("changed", []), "unchanged": res.get("unchanged", []),
                  "missing": res.get("missing", []), "applied": bool(res.get("applied")),
                  "backup": res.get("backup", "")}
        if result["applied"]:
            bad = valid()
            if bad:                                  # the generator verifies too; belt and braces
                if result["backup"] and os.path.isfile(result["backup"]):
                    import shutil
                    shutil.copy2(result["backup"], path)
                return {**result, "ok": False, "applied": False,
                        "error": f"kilo.jsonc no longer parses ({bad}); the backup was restored"}
            self._event("kilo", f"kilo.jsonc updated for {', '.join(result['changed'])}")
            if reload and self.cfg["components"]["kilo"]["enabled"]:
                result["reload"] = self.restart("kilo")["result"] or "restarted"
        return result

    def owner_agent(self, action: str = "status", kinds=None, router: str = "", path: str = "",
                    dry_run: bool = False) -> dict:
        """v0.181.383: the "Owner" agent in the user's own Kilo and OpenCode config
        (foundry_automation/owner_agent.py). action "status", "write" or "remove". The router
        is this client's own (client.backend_url) unless another address is given. Nothing
        here reads or writes a key: the files name the variable FOUNDRY_OWNER_KEY, and this
        only says whether that variable is set where the client runs."""
        from foundry_automation import owner_agent as OA
        router = str(router or "").strip() or str(self.cfg["client"].get("backend_url") or "")
        if action == "status":
            return {"ok": True, "router": router, "path": OA.MCP_PATH, "key_env": OA.KEY_ENV,
                    "key_set": bool(str(os.environ.get(OA.KEY_ENV) or "").strip()),
                    "programs": [OA.status(k, router, path) for k in OA.KINDS]}
        with self._owner_agent_lock:                 # two writes at once: one after the other
            res = OA.run(action, kinds or (), router, path, dry_run=dry_run)
        if not dry_run:
            for r in res.get("results") or []:
                if r.get("ok") and r.get("changed"):
                    self._event(r["kind"], "Owner agent " + (
                        "written to " if action == "write" else "removed from ") + r["file"])
        return res

    # ---------------------------------------------------------------- views

    def status(self, name: Optional[str] = None) -> dict:
        ov = self._other_version_read()                  # files: read before the lock
        with self.lock:
            def one(n):
                pr = self.procs[n]
                owned = pr.p is not None and pr.p.poll() is None
                return {"name": n, "label": pr.spec.label, "enabled":
                        self.cfg["components"][n]["enabled"], "want": pr.want,
                        "state": pr.state, "detail": pr.detail,
                        "pid": pr.p.pid if owned else None, "adopted": pr.adopted,
                        "uptime_s": round(self.clock() - pr.started_ts) if owned else 0,
                        "restarts": pr.restarts,
                        "problem": pr.spec.problem, "pending_restart": pr.pending_restart,
                        "pending_reason": pr.pending_reason,
                        "pending_for_s": round(self.clock() - pr.pending_since)
                        if pr.pending_restart else 0,
                        "last_exit": pr.last_exit if pr.want else "",
                        "restart_result": pr.restart_result, "info": pr.info,
                        "other_version": self._other_version(n, pr, ov)}
            if name:
                return one(name)
            comps = [one(n) for n in self.order()]
            bad = [c for c in comps if c["want"] and c["state"] in ("error", "unhealthy")]
            busy = [c for c in comps if c["want"] and (c["state"] in ("starting", "waiting")
                                                       or c["pending_restart"])]
            idle = not any(c["want"] for c in comps)
            return {"overall": "error" if bad else "busy" if busy else "idle" if idle else "ok",
                    "components": comps, "config_problems": validate(self.cfg),
                    "events": self.events[-30:], "alerts": list(self.alerts.values()),
                    "router": self.link.snapshot(), "update": self.update.snapshot(),
                    "self_update": self._self_update()}

    OTHER_VERSION_EVERY_S = 5.0

    def _other_version_read(self) -> dict:
        """components.other_version, read at most every OTHER_VERSION_EVERY_S (the page asks
        every few seconds) and not at all while the client updates itself: the checkout
        moves then and the updater restarts the coordinator itself. Never raises."""
        now = time.monotonic()
        got = self.__dict__.get("_ov")
        if got and now - got[0] < self.OTHER_VERSION_EVERY_S:
            return got[1]
        try:
            ov = {} if self._self_update().get("running") else \
                _components.other_version(self.cfg)
        except Exception:                                         # noqa: BLE001
            ov = {}
        self.__dict__["_ov"] = (now, ov)
        return ov

    @staticmethod
    def _other_version(name: str, pr, ov: dict) -> dict:
        """The coordinator's row: it runs another release than its checkout holds
        (v0.181.391). Only while it runs and no restart is pending already. `safe`: its
        restart waits for a safe point (the button says which)."""
        if name != "coordinator" or not ov or pr.pending_restart or \
                pr.state not in ("running", "unhealthy"):
            return {}
        return {**ov, "safe": bool(pr.spec.safe_restart)}

    def _self_update(self) -> dict:
        try:
            return self.updater.status()
        except Exception as e:                                    # noqa: BLE001
            return {"error": f"{type(e).__name__}: {e}"}

    def mcp_status(self, max_age: float = 30.0, probe: Optional[Callable] = None) -> dict:
        """{"mcp": [server probes], "services": [registry rows], "ts"}: the MCP servers Kilo can
        see and the service registry as this client sees it. Cached `max_age` seconds (the probes
        open sockets); never raises. `probe` replaces the real MCP probe in tests."""
        lock = self.__dict__.setdefault("_mcp_lock", threading.Lock())
        with lock:
            cur = self.__dict__.get("_mcp_cache")
            now = self.clock()
            if cur and now - cur["ts"] < max_age:
                return cur
            try:
                rows = (probe or _components.mcp_report)(self.cfg)
            except Exception as e:                                # noqa: BLE001
                rows = []
                self._event("client", f"MCP probe failed: {type(e).__name__}: {e}")
            comp = {c["name"]: {"state": c["state"], "enabled": c["enabled"]}
                    for c in self.status()["components"]}
            try:
                reg = _components.services_report(self.cfg, rows, comp)
            except Exception as e:                                # noqa: BLE001
                reg = []
                self._event("client", f"service report failed: {type(e).__name__}: {e}")
            cur = {"mcp": rows, "services": reg, "ts": now}
            self._mcp_cache = cur
            return cur

    def router_from_disk(self, new: Optional[dict] = None, incoming: Optional[dict] = None,
                         path: Optional[Path] = None) -> None:
        """v0.181.363: ROUTER_DISK_KEYS as client.toml holds them now, into memory and into `new`
        (settings about to be saved), so a repair's new pin needs no restart and no save from
        memory undoes it. Both keys or neither; not when the save itself (`incoming`) changes one.
        A file that is missing or cannot be read changes nothing."""
        from . import config as _config
        try:
            p = Path(path or self.cfg_path or _config.config_path())
            if not p.is_file():                     # peek() answers the defaults for none
                return
            disk = _config.peek(p).get("client")
            got = {k: disk[k] for k in ROUTER_DISK_KEYS}
        except Exception:                                        # noqa: BLE001
            return
        sent = (incoming or {}).get("client") if isinstance(incoming, dict) else None
        with self.lock:
            mem = self.cfg.get("client")
            if not isinstance(mem, dict) or isinstance(sent, dict) and any(
                    k in sent and sent[k] != mem.get(k) for k in ROUTER_DISK_KEYS):
                return
            mem.update(got)
            if new is not None and isinstance(new.get("client"), dict):
                new["client"].update(got)

    def _cfg_with_router(self) -> dict:
        self.router_from_disk()
        return self.cfg

    def _router_key(self) -> str:
        """The key this client sends the router (relay.router_key), for the release sources."""
        from .relay import router_key
        return router_key(self.cfg)

    def observation(self) -> dict:
        """What the relay sends the router: the status without anything local-only."""
        st = self.status()
        return {"client_version": __version__, "overall": st["overall"],
                "components": [{k: c[k] for k in ("name", "label", "state", "detail", "enabled",
                                                  "restarts", "pending_restart", "pending_reason",
                                                  "adopted")} for c in st["components"]],
                "alerts": st["alerts"], "router": st["router"], "update": st["update"],
                "config_problems": st["config_problems"], "events": st["events"][-10:]}

    def tail(self, name: str, lines: int = 200) -> str:
        p = self.log_dir / f"{name}.log"
        if not p.is_file():
            return ""
        with open(p, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 64000))
            data = f.read().decode("utf-8", "replace")
        return "\n".join(data.splitlines()[-lines:])
