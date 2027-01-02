"""Claude Code's own session files on this PC, for the training data (v0.181.435). Off as delivered.

While `claude_sessions.enabled` is on, a process of its own (foundry_training/claude_code.py, at low
priority) reads the settled files in small steps and sends them to the router: a few minutes, a few
hundred MB, every few hours. It only reads them. Here it is started, watched and ended: when it is
switched off, when the client ends, and when it takes much longer than it was given. The key and this
PC's stored secrets, which are taken out of what is sent, go through its input, never into an argument."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from typing import Callable, Optional

import foundry_platform as _plat
from foundry_platform import keys as KEYS

from . import secrets
from .config import expand

FIRST_S = 1200                 # after a start
LONGER_S = 1800                # more than its minutes: one large file is always finished
LIMITS = {"every_hours": (1, 720), "minutes": (1, 120), "mb": (10, 20000), "quiet_hours": (1, 8760)}


def validate(c: dict) -> list[str]:
    errs = []
    if not isinstance(c.get("enabled"), bool):
        errs.append("claude_sessions.enabled must be true or false")
    for k, (lo, hi) in LIMITS.items():
        v = c.get(k)
        if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
            errs.append(f"claude_sessions.{k} must be a whole number from {lo} to {hi}")
    for k in ("folder", "key"):
        if not isinstance(c.get(k), str) or any(not x.isprintable() for x in c[k]):
            errs.append(f"claude_sessions.{k} must be one line of text")
    return errs


def said(got: dict) -> str:
    """One run in words, for the events."""
    out = f"Claude Code sessions: {got.get('files', 0)} file(s) read, {got.get('records', 0)} record(s) sent"
    if got.get("left"):
        out += f", {got['left']} file(s) ({got.get('left_mb', 0):,.0f} MB) left for later runs"
    if got.get("too_large"):
        out += f", {got['too_large']} too large to read"
    counts = got.get("counts") or {}
    if counts.get("not_read"):
        out += f", {counts['not_read']} could not be opened (tried again at the next step)"
    if got.get("passed"):
        out += f", {got['passed']} passed over, for they could not be read or taken before (tried again after a week)"
    if counts.get("refused"):
        out += f", {counts['refused']} not taken by the router"
    if counts.get("not_cleaned"):
        out += f", {counts['not_cleaned']} record(s) stay on this PC: they could not be cleaned"
    if counts.get("failed"):
        out += f", {counts['failed']} file(s) could not be read ({', '.join(got.get('errors') or []) or '?'})"
    return out + (f"; stopped: {got['held']}" if got.get("held") else "")


class ClaudeSessions:
    def __init__(self, cfg_fn: Callable[[], dict], stop: threading.Event,
                 clock: Callable[[], float] = time.time, event: Callable[[str, str], None] = lambda *a: None,
                 popen: Callable = subprocess.Popen):
        self.cfg_fn, self.stop, self.clock, self.event, self.popen = cfg_fn, stop, clock, event, popen
        self.thread: Optional[threading.Thread] = None
        self.next = clock() + FIRST_S
        self.last: dict = {}
        self.told = ""

    def settings(self) -> dict:
        from .config import DEFAULTS
        c = self.cfg_fn().get("claude_sessions")
        return {**DEFAULTS["claude_sessions"], **(c if isinstance(c, dict) else {})}

    def maybe_start(self) -> bool:
        """Called every 30 seconds."""
        c = self.settings()
        if c["enabled"] is not True or self.clock() < self.next or (self.thread and self.thread.is_alive()):
            return False
        self.next = self.clock() + 3600 * max(1, int(c["every_hours"]))
        self.thread = threading.Thread(target=self._run, name="foundry-client-claude-sessions", daemon=True)
        self.thread.start()
        return True

    def argv(self, c: dict) -> Optional[list]:
        from .components import console_python, frozen, manager_python
        cfg = self.cfg_fn()
        py = manager_python(cfg) if frozen() else sys.executable
        if not py:
            return None                        # an installed client without the release checkout's Python
        return [console_python(py), "-m", "foundry_training.claude_code", "--stdin",
                "--url", str(cfg["client"]["backend_url"]),
                "--folder", expand(c["folder"]) if c["folder"] else "~/.claude/projects",
                "--state", os.path.join(expand(cfg["client"]["state_dir"]), "claude-sessions.json"),
                "--minutes", str(c["minutes"]), "--mb", str(c["mb"]), "--quiet-hours", str(c["quiet_hours"])]

    def _given(self, c: dict) -> bytes:
        cfg = self.cfg_fn()
        names = {*secrets.KNOWN, c["key"], str(cfg["client"].get("router_key") or "")}
        for comp in (cfg.get("components") or {}).values():
            names |= {str(x) for x in comp.get("secrets") or []}
        secrets.must_read()
        known = secrets.env_for(sorted(n for n in names if n))
        # the keys this process was started with or holds back: the reader does not get them in its
        # environment, so it is told their values to look for
        here = {v for k, v in os.environ.items() if KEYS.is_key(k)} | set(KEYS.held().values())
        return json.dumps({"key": known.get(c["key"], ""),
                           "secrets": sorted({*known.values(), *(v for v in here if len(v) >= 6)})}).encode()

    def _run(self) -> None:
        try:
            self.once()
        except Exception as e:                                   # noqa: BLE001
            self._tell(f"Claude Code sessions could not be read: {type(e).__name__}: {e}"[:300])

    def _tell(self, text: str) -> None:
        if text != self.told:                  # the same answer every few hours is said once
            self.told = text
            self.event("client", text)

    def once(self) -> dict:
        c = self.settings()
        cmd = self.argv(c)
        if cmd is None:
            self._tell("Claude Code sessions are not read: this client needs the release checkout and its "
                       "Python (Settings, Workspace)")
            return {}
        try:
            given = self._given(c)
        except Exception as e:                                   # noqa: BLE001
            # without them nobody could take them out
            self.last = {"held": "this PC's stored secrets cannot be read", "at": self.clock()}
            self._tell("Claude Code sessions are not sent: this PC's stored secrets cannot be read, so they "
                       f"could not be taken out ({type(e).__name__})")
            return self.last
        cfg = self.cfg_fn()
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        deploy = expand((cfg.get("workspace") or {}).get("deploy") or "")
        cwd = next((d for d in (here, deploy) if d and os.path.isfile(
            os.path.join(d, "foundry_training", "claude_code.py"))), None)
        flags = _plat.no_window_flags()
        if _plat.is_windows():
            flags |= getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
        p = self.popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                       cwd=cwd, env=KEYS.without(), creationflags=flags)
        out: list = []
        reader = threading.Thread(target=lambda: out.append(p.stdout.read(200_000)), daemon=True)
        reader.start()
        try:
            try:
                p.stdin.write(given)
                p.stdin.close()
            except OSError:
                pass                           # it is gone already; its answer says why
            end = time.monotonic() + c["minutes"] * 60 + LONGER_S
            while p.poll() is None:
                if self.stop.wait(1) or self.settings()["enabled"] is not True or time.monotonic() > end:
                    return {}
        finally:
            if p.poll() is None:
                _plat.kill_tree(p)             # what it sent is good; the file it was at is read again
            reader.join(5)
        try:
            got = json.loads((out[0] if out else b"").decode("utf-8", "replace").strip().splitlines()[-1])
        except (IndexError, ValueError):
            got = {"held": "the reader ended without an answer"}
        self.last = {**got, "at": self.clock()}
        if got.get("files") or got.get("held") or any((got.get("counts") or {}).get(k) for k in (
                "refused", "failed", "not_cleaned", "not_read")):
            self._tell(said(got))
        return got
