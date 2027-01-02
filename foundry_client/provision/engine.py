"""Detect, plan, install, verify and remove workstation components (install/components.toml).

Every step reports JSON progress events through `emit`:
  {"ts", "type": "step" | "plan" | "note" | "done", "component", "label", "action",
   "state": "running" | "ok" | "failed" | "skipped" | "warning" | "waiting", "detail",
   "elevated"}
The Setup wizard shows them live; `foundry-client provision --json` prints them one per line;
the elevated helper writes them to a file its parent reads.

Machine-wide steps (recipe scope = machine: winget, apt, /usr/local) need administrator or root;
per-user steps never run elevated (B12). apply() runs the machine steps first, through the
`elevate` callback when this process is not elevated, then the per-user ones in order; an
uninstall runs the other way round (the per-user steps, then the machine ones), so Kilo is
removed with npm before Node goes.

Remove only touches what Foundry installed: every install or repair this provisioner makes is
recorded (installed.json, record_path) with the version that was there before it, and an
uninstall leaves anything else alone unless the operator forces that component. A path a
dpkg/rpm package owns is never emptied or removed, forced or not.
"""
from __future__ import annotations

import getpass
import json
import ntpath
import posixpath
import re
import time
from typing import Callable, Optional

from . import here as HERE
from .manifest import UNPINNED, Component, Manifest
from .runner import Result, Runner, RunnerError

ACTIONS = ("install", "repair", "uninstall")
SHARED_DIRS = ("/usr/local", "/usr/local/bin", "/usr", "/opt", "/")
RECORD_SCHEMA = 1
NEVER_REMOVED = ("apt", "detect_only", "rokit")
# v0.181.435: what an install leaves alone. there = it is on this PC, but its version cannot be
# told from it; double = two copies of a plugin, which only the person can sort out
GOOD = ("ok", "there")
STATE_WORDS = {"ok": "installed", "there": "there, version not known", "double": "two copies",
               "missing": "not installed", "wrong_version": "other version",
               "manual": "install it yourself", "needs_game": "comes with the game",
               "unsupported": "not on this system", "unknown": "could not check"}
# npm looks for a newer npm by itself now and then: never from a check
NPM_QUIET = {"npm_config_update_notifier": "false"}


NOT_BY_ITSELF = "Updating Foundry does not update this tool"


class StepFailed(RuntimeError):
    pass


def vtuple(v: str) -> tuple:
    nums = re.findall(r"\d+", str(v or ""))
    return tuple(int(n) for n in nums[:4])


def version_ok(found: str, want: str, match: str, oldest: str = "") -> bool:
    if match == "any" or not want:
        return True
    f, w = vtuple(found), vtuple(want)
    if not f:
        return False
    if match == "exact":
        return f[:len(w)] == w
    if match == "line":
        return f[:2] == w[:2]
    if match == "tested" and oldest:
        w = vtuple(oldest)
    n = max(len(f), len(w))
    return f + (0,) * (n - len(f)) >= w + (0,) * (n - len(w))


def _is_mcp(r: dict) -> bool:
    return r.get("package") == HERE.MCP_PACKAGE


class Context:
    """One provisioning run: the manifest, the machine (runner), the game checkout and where
    progress goes."""

    def __init__(self, manifest: Manifest, runner: Optional[Runner] = None, game: str = "",
                 emit: Optional[Callable[[dict], None]] = None, clock=time.time,
                 here: Optional[HERE.Here] = None,
                 ask: Optional[Callable[[], tuple]] = None, helper: bool = False):
        self.m = manifest
        self.r = runner or Runner()
        self.os = self.r.os
        # paths are built for the target system (tests plan Linux steps on Windows too)
        self.P = ntpath if self.os == "windows" else posixpath
        self.game = game or ""
        self.here = here or HERE.Here()          # what the client's settings say (v0.181.435)
        # what runs now, asked again before each step: () -> (running, unsure, sessions)
        self.ask = ask
        self.helper = helper                     # the elevated helper: the plan was made elsewhere
        self._emit = emit or (lambda ev: None)
        self.clock = clock
        self.detected: dict[str, dict] = {}
        self._cache: dict[str, str] = {}
        self._done_once: set = set()
        self.held: set = set()                   # left as they were because something uses them
        self.stop: Callable[[], bool] = lambda: False       # a cancel between steps

    # ---------------------------------------------------------------- events
    def event(self, component: str = "", action: str = "", state: str = "", detail: str = "",
              type: str = "step", **kw) -> dict:
        c = self.m.components.get(component)
        ev = {"ts": round(self.clock(), 3), "type": type, "component": component,
              "label": c.label if c else component, "action": action, "state": state,
              "detail": str(detail)[:2000], **kw}
        try:
            self._emit(ev)
        except Exception:                                        # noqa: BLE001
            pass
        return ev

    # ---------------------------------------------------------------- placeholders
    def _value(self, key: str, comp: Optional[Component], recipe: Optional[dict]) -> str:
        r = self.r
        if key == "version":
            return comp.version if comp else ""
        if key == "version_mm":
            return ".".join(str(n) for n in vtuple(comp.version)[:2]) if comp else ""
        if key == "home":
            return r.home()
        if key == "localappdata":
            return r.env("LOCALAPPDATA") or self.P.join(r.home(), "AppData", "Local")
        if key == "appdata":
            return r.env("APPDATA") or self.P.join(r.home(), "AppData", "Roaming")
        if key == "programfiles":
            return r.env("ProgramFiles") or "C:/Program Files"
        if key == "programfiles_x86":
            return r.env("ProgramFiles(x86)") or "C:/Program Files (x86)"
        if key == "tools":
            if self.os == "windows":
                return self.P.join(self._value("localappdata", comp, recipe), "Foundry", "tools")
            return self.P.join(r.home(), ".local", "share", "foundry", "tools")
        if key == "tmp":
            return r.tempdir()
        if key == "game":
            return self.game
        if key == "plugins":
            return self.plugins_dir()
        if key == "npm_root":
            return self.npm_root()
        if key == "dest" and recipe:
            return self.expand(recipe.get("dest") or "", comp, None)
        raise KeyError(key)

    def expand(self, s: str, comp: Optional[Component] = None,
               recipe: Optional[dict] = None) -> str:
        def sub(m):
            return self._value(m.group(1), comp, recipe)
        out = re.sub(r"\{([a-z_0-9]+)\}", sub, str(s or ""))
        return self.P.normpath(out) if ("/" in out or "\\" in out) and not out.startswith(
            ("http://", "https://")) else out

    def plugins_dir(self) -> str:
        """Roblox Studio's Plugins folder: %LOCALAPPDATA%\\Roblox\\Plugins on Windows; on Linux
        the one inside Vinegar's Studio prefix, once Studio has run there ('' before)."""
        if "plugins" in self._cache:
            return self._cache["plugins"]
        if self.os == "windows":
            out = self.P.join(self._value("localappdata", None, None), "Roblox", "Plugins")
        else:
            user = self.r.env("USER") or self.r.env("LOGNAME") or _user()
            out = ""
            for base in (self.P.join(self.r.home(), ".local", "share", "vinegar", "prefixes",
                                      "studio"),
                         self.P.join(self.r.home(), ".var", "app", "org.vinegarhq.Vinegar",
                                      "data", "vinegar", "prefixes", "studio")):
                if self.r.exists(base):
                    out = self.P.join(base, "drive_c", "users", user, "AppData", "Local",
                                       "Roblox", "Plugins")
                    break
        self._cache["plugins"] = out
        return out

    def npm(self) -> str:
        w = self.r.which("npm.cmd" if self.os == "windows" else "npm") or self.r.which("npm")
        if not w and self.os == "windows":           # Node's own folder, when PATH lacks it
            p = self.P.join(self._value("programfiles", None, None), "nodejs", "npm.cmd")
            w = p if self.r.exists(p) else ""
        return w

    def npm_root(self) -> str:
        if self._cache.get("npm_root"):
            return self._cache["npm_root"]
        npm = self.npm()
        if not npm:
            return ""
        res = self.r.run([npm, "root", "-g"], env=NPM_QUIET, timeout=120)
        out = res.out.strip().splitlines()[-1].strip() if res.ok and res.out.strip() else ""
        if out:
            self._cache["npm_root"] = out
        return out

    # ---------------------------------------------------------------- detect
    def detect(self, cid: str, fresh: bool = False) -> dict:
        if not fresh and cid in self.detected:
            return self.detected[cid]
        comp = self.m.get(cid)
        try:
            d = self._detect(comp)
        except Exception as e:                                   # noqa: BLE001
            d = {"state": "unknown", "version": "", "path": "",
                 "detail": f"could not check: {type(e).__name__}: {e}"}
        d.update(id=cid, want=comp.want(self.os), match=comp.get(self.os, "match"))
        d.setdefault("note", "")
        self.detected[cid] = d
        return d

    def _detect(self, comp: Component) -> dict:
        r = comp.recipe(self.os)
        if r is None:
            return {"state": "unsupported", "version": "", "path": "",
                    "detail": f"not available on {self.os.title()}"}
        kind = r["kind"]
        want, match = comp.want(self.os), comp.get(self.os, "match")
        if kind == "detect_only":
            for pat in r.get("paths") or []:
                hits = self.r.glob(self.expand(pat, comp, r))
                if hits:
                    return {"state": "ok", "version": "", "path": hits[-1], "detail": "found"}
            return {"state": "manual", "version": "", "path": "",
                    "detail": r.get("manual") or "install it yourself", "link": r.get("link", "")}
        if kind == "plugin":
            return self._detect_plugin(comp, r)
        if comp.needs_game and not self.game:
            return {"state": "needs_game", "version": "", "path": "",
                    "detail": "comes from the game's rokit.toml, after the game is cloned"}
        if _is_mcp(r):
            return self._detect_mcp(comp, r)
        d = self._detect_program(comp, r)
        if comp.id == "node" and d["state"] == "ok" and not self.npm():
            users = [c.label for c in self.m.components.values()
                     if (c.recipe(self.os) or {}).get("kind") == "npm"]
            return {**d, "state": "wrong_version", "note": "", "no_npm": True, "detail":
                    f"{d['version']} is installed, but without npm, and {' and '.join(users)} are "
                    f"installed with npm"}
        return d

    def _candidates(self, comp: Component, r: dict, argv: list) -> list[tuple]:
        """Where the program may be: [(path, arguments that print its version, from)], `from`
        = setting (the client's own setting: what the client starts) | bins (where Foundry puts
        it) | path | places (the program's own installer)."""
        out, seen = [], set()

        def add(p: str, src: str) -> None:
            k = self.P.normcase(self.P.normpath(p)) if p else ""
            if not p or k in seen or not self.r.exists(p):
                return
            seen.add(k)
            stem = re.sub(r"(?i)\.(exe|cmd|bat)$", "", re.split(r"[/\\]", p)[-1]).lower()
            out.append((p, argv[1:] if argv and (stem == argv[0] or src == "path")
                        else ["--version"], src))
        own = self.here.paths.get(comp.client_component or comp.client or "")
        if own:
            add(own if re.search(r"[/\\]", own) else self.r.which(own), "setting")
        for b in r.get("bins") or []:
            add(self.expand(b, comp, r), "bins")
        if argv:
            add(self.r.which(argv[0]), "path")
        for pat in r.get("places") or []:
            x = self.expand(pat, comp, r)
            for p in sorted(self.r.glob(x), key=vtuple, reverse=True) if "*" in x else [x]:
                add(p, "places")
        return out

    def _detect_program(self, comp: Component, r: dict) -> dict:
        argv = list(comp.get(self.os, "detect") or [])
        want, match = comp.want(self.os), comp.get(self.os, "match")
        cands = self._candidates(comp, r, argv)
        if not cands:
            return {"state": "missing", "version": "", "path": "",
                    "detail": f"{argv[0] if argv else comp.label} was not found"}
        # a program that answers for another one (py for Python 3.12, npm for a package, rokit's
        # stand-in for the game's tools) says no when that one is not there
        asks = r["kind"] == "rokit" or bool(argv) and argv[0] in ("py", "npm")
        found, last = [], None
        for exe, args, src in cands:
            quiet = {"env": NPM_QUIET} if argv and argv[0] == "npm" else {}
            res = self.r.run([exe, *args], cwd=self.game if comp.needs_game else "", timeout=60,
                             **quiet)
            m = re.search(comp.get(self.os, "version_regex"), res.out or "")
            ver = m.group(1) if m else ""
            if res.ok or ver:
                if not ver and match != "any":
                    last = {"state": "there", "version": "", "path": exe, "src": src,
                            "detail": f"found at {exe}, but its version could not be read"}
                    if src == "setting":
                        return last
                    continue
                d = {**self._judge(comp, ver), "path": exe, "src": src}
                found.append(d)
                if match != "line" or src == "setting":      # the first that answers counts
                    break
                continue
            said = ((res.out or "").strip().splitlines()[-1:] or [f"exit {res.code}"])[0][:160]
            if src == "setting":                 # that one is started, whatever else is here
                return {"state": "unknown", "version": "", "path": exe, "src": src, "detail":
                        f"the Foundry Client's setting names {exe}. It is there, but it could not "
                        f"be checked ({said})"}
            if asks and res.code != 124:
                last = last or {"state": "missing", "version": "", "path": "", "detail":
                                f"not installed ({self.P.basename(exe)} says: {said})"}
            else:
                last = {"state": "unknown", "version": "", "path": exe, "detail":
                        f"{exe} is there, but it could not be checked ({said})"}
        if not found:
            return last
        best = max(found, key=lambda d: (d["src"] == "setting", d["state"] == "ok",
                                         vtuple(d["version"])))
        notes = [best["note"]] if best.get("note") else []
        if best["src"] == "places" and not (comp.client_component or comp.client) and \
                not (argv and self.r.which(argv[0])):
            notes.append(f"It is at {best['path']}, but not on your PATH, so Foundry may not find "
                         f"it: add that folder to your PATH.")
        own = self.here.paths.get(comp.client_component or comp.client or "")
        if own and best["src"] != "setting":
            notes.append(f"The Foundry Client's setting names {own}, which is not there.")
        best["note"] = " ".join(notes)
        return best

    def _judge(self, comp: Component, ver: str) -> dict:
        """What a found version means: {"state", "version", "detail", "note"}."""
        want, match = comp.want(self.os), comp.get(self.os, "match")
        good = version_ok(ver, want, match, comp.oldest)
        f, w = vtuple(ver), vtuple(want)
        if good:
            note = ""
            if match == "tested" and f[:len(w)] > w:
                note = f"{ver} is newer than {want}, the version this release was tested with."
            elif match in ("tested", "line") and f[:len(w)] != w:
                note = f"{ver} is fine. This release was tested with {want}."
            return {"state": "ok", "version": ver, "detail": "found", "note": note}
        if match == "line":
            why = f"Foundry needs {'.'.join(str(n) for n in w[:2])}.x (tested with {want})"
        elif match == "tested" and comp.oldest:
            why = f"Foundry needs {comp.oldest} or newer (tested with {want})"
        elif match == "tested":
            why = f"this release was tested with {want}. {NOT_BY_ITSELF}"
        else:
            why = f"Foundry needs {want if match == 'exact' else want + ' or newer'}"
        return {"state": "wrong_version", "version": ver, "detail": f"{ver} is installed; {why}"}

    # ------------------------------------------------------ the Studio MCP server and its plugin
    def _detect_mcp(self, comp: Component, r: dict) -> dict:
        """The server as it is really started (v0.181.435): npx may bring the version a settings
        file names, with no install on this PC. npx itself is never run from here."""
        have = self._detect_program(comp, r)
        have["installed"] = have["version"]
        rows = [{**e, "version": e["version"] or (comp.version if e["how"] == "own" else
                                                  have["version"] if e["how"] == "program" else "")}
                for e in self.here.mcp]
        errs = self.here.mcp_errors
        unread = f"Could not read {', '.join(errs)}, so it is not counted here." if errs else ""
        says = "; ".join(f"{e['who']} {'starts ' + e['version'] if e['version'] else 'names no fixed version'}"
                         f"{' (' + e['file'] + ')' if e['file'] else ''}" for e in rows)
        if self.here.installing or not self.here.runs:
            # an installation, or a PC on which Foundry has not run yet: the server is installed,
            # whatever npx could bring, because its plugin is copied from it
            have["note"] = " ".join(x for x in (f"{says[:1].upper()}{says[1:]}." if says else "",
                                                unread) if x)
            return have
        if not rows:
            if errs and have["state"] != "ok":
                return {**have, "state": "unknown", "detail": "could not check which version is "
                        f"started: {', '.join(errs)} could not be read"}
            if unread:
                have["note"] = unread
            return have
        boss = [e["version"] for e in rows if e["who"] == "the coordinator"]
        named = {e["version"] for e in rows}
        out = {"version": (boss or [""])[0] or next((v for v in sorted(named) if v), ""),
               "path": have["path"] if have["installed"] else "", "installed": have["installed"],
               "starts": rows, "files": sorted({e["file"] for e in rows if e["how"] != "program"
                                                and e["file"] and e["version"] != comp.version})}
        if len(named) > 1:
            return {**out, "state": "wrong_version", "mixed": True, "note": unread, "detail":
                    f"different versions are started: {says}. All must be the same: Studio refuses "
                    f"a server whose version is not the plugin's"}
        if named == {""}:
            return {**out, "state": "there", "note": unread, "detail": f"{says}: npx takes "
                    f"whatever version it has. Write {comp.version} there"}
        if out["version"] != comp.version:
            return {**out, "state": "wrong_version", "note": unread, "detail":
                    f"{says}; this release was tested with {comp.version}"}
        note = f"{says[:1].upper()}{says[1:]}."
        if not have["installed"]:
            note += " npx brings it, so nothing needs to be installed."
        elif have["installed"] != out["version"]:
            note += f" {have['installed']} is installed on this PC too, and nothing here starts it."
        return {**out, "state": "ok", "detail": "found", "note": f"{note} {unread}".strip()}

    def _mcp_copies(self, comp: Component, r: dict) -> list[tuple]:
        """The plugin files of the server's packages on this PC: [(version, file)], the installed
        package's first, then those npx keeps. ('' = its version could not be read.)"""
        src = str(r.get("source") or "")
        if not src.startswith("{npm_root}/"):
            return []
        rel = src[len("{npm_root}/"):]
        pkg = "/".join(rel.split("/")[:2])
        roots = [self.npm_root()] if self.npm_root() else []
        cache = self.r.env("npm_config_cache") or self.r.env("NPM_CONFIG_CACHE") or (
            self.P.join(self._value("localappdata", None, None), "npm-cache")
            if self.os == "windows" else self.P.join(self.r.home(), ".npm"))
        kept = self.P.normpath(self.P.join(cache, "_npx", "*", "node_modules", pkg, "package.json"))
        roots += [p[:-len("/" + pkg + "/package.json")] for p in self.r.glob(kept)]
        out = []
        for root in roots:
            f = self.P.normpath(self.P.join(root, rel))
            if not self.r.exists(f):
                continue
            try:
                v = str(json.loads(self.r.read_text(self.P.normpath(
                    self.P.join(root, pkg, "package.json")))).get("version") or "")
            except (OSError, ValueError, KeyError, AttributeError):
                v = ""
            if not v and root == roots[0]:
                v = self.detect(comp.needs[0]).get("installed", "") if comp.needs else ""
            out.append((v, f))
        return out

    def _plugin_files(self, comp: Component, r: dict) -> list[str]:
        """Every copy of this plugin in Studio's Plugins folder, by the names it is known under
        (its own installer uses another one than Foundry)."""
        dest = self.expand(r["dest"], comp, r)
        folder = self.P.dirname(dest)
        names = list(r.get("names") or []) + [self.P.basename(dest)]
        out: list = []
        for x in (self.P.join(folder, n) for n in names):
            if self.r.exists(x) and self.P.normcase(x) not in [self.P.normcase(o) for o in out]:
                out.append(x)
        return out

    def _detect_plugin(self, comp: Component, r: dict) -> dict:
        if not self.plugins_dir():
            return {"state": "missing", "version": "", "path": "",
                    "detail": "no Roblox Studio Plugins folder yet (Linux: open Studio once "
                              "through Vinegar first)"}
        files = self._plugin_files(comp, r)
        if not files:
            return {"state": "missing", "version": "", "path": self.expand(r["dest"], comp, r),
                    "detail": "not copied yet"}
        if len(files) == 1:
            return self._judge_plugin(comp, r, files[0])
        rows = [(f, self._judge_plugin(comp, r, f)) for f in files]
        keep = next((f for f, d in rows if d["state"] == "ok"), files[0])
        drop = [self.P.basename(f) for f in files if f != keep]
        return {"state": "double", "version": "", "path": keep, "detail":
                f"{len(files)} copies are in Studio's Plugins folder "
                f"({', '.join(self.P.basename(f) for f in files)}), and Studio loads them all. "
                f"Close Studio, then delete {' and '.join(drop)} from {self.P.dirname(keep)} "
                f"yourself and keep {self.P.basename(keep)}. Foundry deletes none of them"}

    def _judge_plugin(self, comp: Component, r: dict, path: str) -> dict:
        name, sha = self.P.basename(path), self.r.sha256(path)
        pin = str(r.get("sha256") or "")
        ok = {"state": "ok", "path": path, "detail": "copied"}
        if pin and pin != UNPINNED:
            if sha == pin:
                return {**ok, "version": comp.version}
            e = self.recorded(comp.id)               # what Foundry put there earlier
            mine = e.get("sha256") == sha if e.get("sha256") else \
                self.P.normcase(path) == self.P.normcase(self.expand(r["dest"], comp, r))
            if e.get("version") and mine and vtuple(e["version"]) < vtuple(comp.version):
                return {"state": "wrong_version", "version": str(e["version"]), "path": path,
                        "detail": f"{name} is version {e['version']}; this release was tested with "
                                  f"{comp.version}. {NOT_BY_ITSELF}"}
            return {"state": "there", "version": "", "path": path, "detail":
                    f"found as {name}. Its version cannot be read from the file; it is not the file "
                    f"of {comp.version} that Foundry would install. Studio's plugin list shows it"}
        if not r.get("source"):
            return {**ok, "version": comp.version}
        srv = self.detect(comp.needs[0]) if comp.needs else {}
        runs = str(srv.get("version") or "")
        copies = [(v, self.r.sha256(f)) for v, f in self._mcp_copies(comp, r)]
        same = [v for v, h in copies if h == sha]
        if not runs:                             # nothing to compare it with: never judged
            which = next((f" (it is the one of {v})" for v in same if v), "")
            return {"state": "there", "version": "", "path": path, "detail":
                    f"found as {name}{which}, but it could not be compared: it is not known which "
                    f"version of the server is started here"}
        if runs in same:
            return {**ok, "version": runs}
        refuse = "They refuse each other: server and plugin must be the same version"
        if same and any(same):
            v = next(x for x in same if x)
            return {"state": "wrong_version", "version": v, "path": path, "detail":
                    f"the plugin is {v}, the server that is started here is {runs}. {refuse}"}
        if any(v == runs for v, _ in copies):
            return {"state": "wrong_version", "version": "", "path": path, "detail":
                    f"this is not the plugin of the server that is started here ({runs}). {refuse}"}
        return {"state": "there", "version": "", "path": path, "detail":
                f"found as {name}, but it could not be compared: the files of server {runs} are "
                f"not on this PC"}

    # ---------------------------------------------------------------- the install record
    def record_path(self, scope: str) -> str:
        """installed.json: what this provisioner installed. Machine steps record machine-wide
        (an elevated helper may run as another account), per-user steps in the user's own
        folder. FOUNDRY_PROVISION_STATE moves both (tests, a portable install)."""
        scope = "machine" if scope == "machine" else "user"
        over = self.r.env("FOUNDRY_PROVISION_STATE")
        if over:
            return self.P.join(over, f"installed-{scope}.json")
        if self.os == "windows":
            base = (self.r.env("ProgramData") or "C:/ProgramData") if scope == "machine" \
                else self._value("localappdata", None, None)
            return self.P.join(base, "Foundry", "provision", "installed.json")
        if scope == "machine":
            return "/var/lib/foundry/provision/installed.json"
        state = self.r.env("XDG_STATE_HOME") or self.P.join(self.r.home(), ".local", "state")
        return self.P.join(state, "foundry", "provision", "installed.json")

    def _read_record(self, scope: str) -> dict:
        p = self.record_path(scope)
        try:
            if not self.r.exists(p):
                return {}
            data = json.loads(self.r.read_text(p))
            comps = data.get("components") if isinstance(data, dict) else None
            return {k: v for k, v in (comps or {}).items() if isinstance(v, dict)}
        except Exception:                                        # noqa: BLE001
            return {}

    def recorded(self, cid: str) -> dict:
        """The record's entry for cid ({} when Foundry did not install it)."""
        comp = self.m.components.get(cid)
        if not comp:
            return {}
        own = comp.scope(self.os)
        for scope in (own, "user" if own == "machine" else "machine"):
            e = self._read_record(scope).get(cid)
            if e:
                return e
        return {}

    def _record_set(self, cid: str, entry: Optional[dict]) -> None:
        comp = self.m.get(cid)
        scope = comp.scope(self.os)
        comps = self._read_record(scope)
        if entry is None:
            if cid not in comps:
                return
            comps.pop(cid)
        else:
            comps[cid] = entry
        try:
            self.r.write_text(self.record_path(scope), json.dumps(
                {"schema": RECORD_SCHEMA, "components": comps}, indent=1, sort_keys=True) + "\n")
        except Exception as e:                                   # noqa: BLE001
            self.event(cid, "record", "warning",
                       f"could not update the install record {self.record_path(scope)}: {e}")

    def pkg_owner(self, path: str) -> str:
        """Linux: the dpkg or rpm package that owns `path` ('' when none, or not Linux)."""
        if self.os != "linux" or not path or not self.r.exists(path):
            return ""
        key = "pkg:" + path
        if key in self._cache:
            return self._cache[key]
        out = ""
        for tool, args in (("dpkg", ["-S", path]), ("rpm", ["-qf", path])):
            exe = self.r.which(tool)
            if not exe:
                continue
            res = self.r.run([exe, *args], timeout=60)
            line = (res.out or "").strip().splitlines()[:1]
            if res.ok and line and "not owned" not in line[0] and "no path found" not in line[0]:
                out = line[0].split(":")[0].strip() if tool == "dpkg" else line[0].strip()
                break
        self._cache[key] = out
        return out

    def _package_owned(self, comp: Component, r: dict, paths=None) -> tuple:
        """The first of the recipe's paths (dest when clean, uninstall_paths, links) that a
        system package owns: (path, package), or ('', '')."""
        if self.os != "linux" or r.get("kind") != "download":
            return "", ""
        if paths is None:
            paths = list(r.get("uninstall_paths") or [])
            if r.get("clean"):
                paths.append(r["dest"])
            paths += list(r.get("links") or {})
        for p in paths:
            x = self.expand(p, comp, r)
            pkg = self.pkg_owner(x)
            if pkg:
                return x, pkg
        return "", ""

    def _put_there(self, comp: Component, r: dict, entry: dict) -> str:
        """The plugin file Foundry itself put into Studio's folder, by its record: that name with
        that content ('' when it is gone or is another file now)."""
        dest = self.expand(r["dest"], comp, r) if self.plugins_dir() else ""
        path = str(entry.get("path") or dest)
        folder = lambda p: self.P.normcase(self.P.normpath(self.P.dirname(p)))  # noqa: E731
        if not entry or not dest or folder(path) != folder(dest) or not self.r.exists(path):
            return ""
        sha, pin = str(entry.get("sha256") or ""), str(r.get("sha256") or "")
        if not sha and pin and pin != UNPINNED and entry.get("version") == comp.version:
            sha = pin                            # a record from before the hash was kept
        try:
            return path if not sha or self.r.sha256(path) == sha else ""
        except OSError:                          # it cannot be read now: not known to be that file
            return ""

    def _plugin_verdict(self, comp: Component, r: dict, entry: dict, forced: bool) -> dict:
        """uninstall_verdict for a plugin whose recorded file is not there (any more): what is
        there under another name was put there by somebody else, and is never removed."""
        cid, files = comp.id, self._plugin_files(comp, r) if self.plugins_dir() else []
        if not files:
            return {"action": "skip", "why": "missing", "detail": "not installed",
                    "forget": bool(entry), "forceable": False}
        dest = self.expand(r["dest"], comp, r)
        if not self.r.exists(dest):
            return {"action": "keep", "why": "elsewhere", "forget": bool(entry), "forceable": False,
                    "detail": f"{self.P.basename(files[0])} was not put there by Foundry: left alone. "
                              f"Delete it yourself from {self.P.dirname(files[0])} if you want it gone"}
        what = "is not the file Foundry put there" if entry else "was not put there by Foundry"
        return {"action": "uninstall" if forced else "keep", "why": "" if forced else "not_recorded",
                "forceable": not forced, "detail": "" if forced else
                f"{self.P.basename(dest)} {what}: left alone (force it: Remove anyway, or "
                f"--force-remove {cid})"}

    def uninstall_verdict(self, cid: str, forced: bool = False) -> dict:
        """What Remove does with cid: {"action": uninstall | keep | skip, "detail", "why":
        never | package | not_recorded | previous | missing | "", "forceable"}."""
        comp = self.m.get(cid)
        rec = comp.recipe(self.os)
        out = {"action": "uninstall", "detail": "", "why": "", "forceable": False}
        if rec is None:
            return {**out, "action": "skip", "detail": "not available here", "why": "never"}
        if rec.get("uninstall") == "keep" or rec["kind"] in NEVER_REMOVED:
            return {**out, "action": "keep", "why": "never",
                    "detail": rec.get("uninstall_note") or _keep_note(rec["kind"])}
        det = self.detect(cid)
        path, pkg = self._package_owned(comp, rec)
        if pkg:
            return {**out, "action": "keep", "why": "package",
                    "detail": f"{path} belongs to the system package {pkg}: remove it with the "
                              f"package manager"}
        entry = self.recorded(cid)
        if rec["kind"] == "plugin" and not self._put_there(comp, rec, entry):
            return {**out, **self._plugin_verdict(comp, rec, entry, forced)}
        if _is_mcp(rec) and not det.get("installed"):
            return {**out, "action": "skip", "why": "missing", "forget": bool(entry), "detail":
                    "nothing is installed here: npx brings it" if det.get("starts")
                    else "not installed"}
        if not entry and not self._own_place(comp, rec, det):
            return {**out, "action": "keep", "why": "elsewhere",
                    "detail": f"{det['path']} was put there by its own installer, not by Foundry: "
                              f"remove it there"}
        missing = det["state"] in ("missing", "manual", "needs_game", "unsupported")
        if missing and not (entry and rec["kind"] == "download"):
            return {**out, "action": "skip", "why": "missing", "detail": "not installed",
                    "forget": bool(entry)}
        if not entry and not forced:
            found = f" ({det['version'] or 'found'} at {det['path']})" if det.get("path") else ""
            return {**out, "action": "keep", "why": "not_recorded", "forceable": True,
                    "detail": f"not installed by Foundry{found}: left alone (force it: Remove "
                              f"anyway, or --force-remove {cid})"}
        if entry.get("previous") and not forced:
            return {**out, "action": "keep", "why": "previous", "forceable": True,
                    "detail": f"{entry['previous']} was installed before Foundry updated it: "
                              f"left installed (force it: Remove anyway, or --force-remove "
                              f"{cid})"}
        return out

    def _own_place(self, comp: Component, r: dict, det: dict) -> bool:
        """Is the program that was found one Foundry's own recipe puts there (and so could take
        away)? True when nothing was found."""
        if r["kind"] != "download" or not det.get("path"):
            return True
        norm = lambda p: self.P.normcase(self.P.normpath(p))         # noqa: E731
        at = norm(det["path"])
        mine = ([r["dest"]] if r.get("clean") else []) + list(r.get("uninstall_paths") or []) + \
            list(r.get("bins") or []) + list(r.get("links") or {})
        return any(at == x or at.startswith(x + self.P.sep)
                   for x in (norm(self.expand(p, comp, r)) for p in mine))

    def refresh(self) -> None:
        """What runs now, asked again (a program may start while another step works)."""
        if self.ask:
            self.here.running, self.here.unsure, self.here.sessions = self.ask()

    def in_use(self, cid: str) -> str:
        """Why cid is not changed now ('' when it can be): it is on this PC, and something that
        uses it runs, or it cannot be told whether it does (v0.181.435). What runs comes from
        here.busy alone. A tool that is not there can always be installed."""
        det = self.detect(cid)
        there = bool(det.get("path")) or \
            det["state"] == "unknown" and det.get("installed") != ""      # a check that broke off
        return self._used(cid) if there and det["state"] != "missing" else ""

    def _used(self, cid: str) -> str:
        names = [n for n in ("coordinator", "kilo", "opencode") if n in self.here.running]
        names += [n for n in ("rojo", "blender") if n in self.here.running and cid == n]
        if not names:
            why = HERE.why_unsure(self.here.unsure, cid)
            return f"{why[:1].upper()}{why[1:]}, then try again: a tool that may be in use is not " \
                   f"changed" if why else ""
        who = " and ".join(self.here.running[n] for n in names)
        return (f"{who[:1].upper()}{who[1:]} {'run' if len(names) > 1 else 'runs'} on this PC now"
                f"{' (' + self.here.sessions + ')' if self.here.sessions else ''}, and a tool in "
                f"use is not changed. " + (self.here.way or
                f"Stop {'them' if len(names) > 1 else 'it'} first (Foundry Client, Status), then "
                f"try again"))

    def install_blocker(self, cid: str) -> str:
        """Why an install or repair of cid cannot work as things stand ('' when it can)."""
        comp = self.m.get(cid)
        rec = comp.recipe(self.os) or {}
        det = self.detect(cid)
        if det["state"] == "double":
            return det["detail"]
        if _is_mcp(rec) and det.get("files"):
            at = [f for f in det["files"] if f != HERE.OWN]
            return f"{det['detail']}. An install here would not change what is started: " + (
                f"the version is written in {' and '.join(at)}. Write {comp.version} there" if at
                else "the version belongs to the Foundry release the coordinator runs from and "
                     "moves with its update")
        if det.get("src") == "setting" and det["state"] != "ok" and \
                not self._lands_at(comp, rec, det["path"]):
            return (f"the Foundry Client's setting names {det['path']}"
                    f"{' (' + det['version'] + ')' if det['version'] else ''}, and that one is "
                    f"started. An install here would put a copy beside it and change nothing. Change "
                    f"or empty that path in the Foundry Client's Settings first")
        # Windows: the Node installer is one per machine and puts no older version over a newer
        if self.os == "windows" and rec.get("kind") == "winget" and \
                comp.get(self.os, "match") == "tested" and \
                vtuple(det["version"]) > vtuple(comp.want(self.os)):
            if det.get("no_npm"):
                return (f"{comp.label.split(' ')[0]} {det['version']} is here without npm, and Windows "
                        f"puts no older version over it: run its own installer again and choose npm "
                        f"there")
            return (f"{comp.label.split(' ')[0]} {det['version']} is newer than {comp.want(self.os)} "
                    f"and works. Windows puts no older version over it, so there is nothing to do")
        return self.in_use(cid) or next(
            (f"{self.m.components[p].label} must change with it, and that is not possible now: {why}"
             for p in self._goes_with(cid) for why in [self.install_blocker(p)] if why), "")

    def _goes_with(self, cid: str) -> list:
        """The plugin that is in Studio's folder and is not the one of the server an install of cid
        brings: Studio refuses the pair, so both change or neither. (The elevated helper does not
        see the person's folder; whoever made its plan did.)"""
        comp = self.m.components[cid]
        if self.helper or not _is_mcp(comp.recipe(self.os) or {}):
            return []
        out = []
        for o, c in self.m.components.items():
            r = c.recipe(self.os) or {}
            if cid in c.needs and r.get("kind") == "plugin" and r.get("source") and \
                    self.detect(o)["state"] != "missing" and \
                    self.detect(o)["version"] != comp.version:
                out.append(o)
        return out

    def _acts(self, cid: str, action: str, fetch) -> bool:
        """Does an install or repair change cid (or would, when nothing stood in its way)?"""
        return action == "repair" or cid in fetch or self.detect(cid)["state"] not in GOOD

    def _lands_at(self, comp: Component, r: dict, path: str) -> bool:
        """Does an install of comp write the program at `path`?"""
        if r.get("kind") == "download":
            return self._own_place(comp, r, {"path": path})
        norm = lambda p: self.P.normcase(self.P.normpath(p)) if p else ""      # noqa: E731
        argv = list(comp.get(self.os, "detect") or [])
        mine = [self.expand(b, comp, r) for b in r.get("bins") or []] + \
            [self.r.which(argv[0]) if argv else ""]
        return norm(path) in [norm(p) for p in mine if p]

    def _without_files(self, cid: str, chosen: list, action: str) -> list:
        """The servers that run without an install (npx), and whose files a chosen plugin is
        copied from: they are not on this PC, so that version is installed first."""
        comp = self.m.components[cid]
        r = comp.recipe(self.os) or {}
        if r.get("kind") != "plugin" or not r.get("source") or not self.plugins_dir() or \
                action == "install" and self.detect(cid)["state"] in GOOD:
            return []
        return [d for d in comp.needs if self.detect(d)["state"] == "ok"
                and self.detect(d).get("starts") and not self.detect(d)["installed"]
                and not any(v == self.detect(d)["version"] for v, _ in self._mcp_copies(comp, r))]

    # ---------------------------------------------------------------- plan
    def order(self, ids) -> list[str]:
        """`ids` in dependency order (the manifest's own order breaks ties); game-tool
        components last."""
        want = set(ids)
        out: list[str] = []

        def visit(n):
            if n in out:
                return
            for d in self.m.components[n].needs:
                if d in want:
                    visit(d)
            out.append(n)
        for n in self.m.ids():
            if n in want:
                visit(n)
        return [n for n in out if not self.m.components[n].needs_game] + \
            [n for n in out if self.m.components[n].needs_game]

    def _npx_brings(self, cid: str) -> bool:
        """A server whose version a settings file names: an install adds nothing to it."""
        return bool(self.detect(cid).get("starts")) and bool(self.detect(cid).get("files"))

    def elevated(self, comp: Component) -> bool:
        return comp.scope(self.os) == "machine" and not self.r.is_admin()

    def plan(self, ids, action: str = "install", force=()) -> dict:
        """`force`: components an uninstall removes although Foundry did not install them
        (never one its recipe keeps, nor a path a system package owns)."""
        if action not in ACTIONS:
            raise ValueError(f"action must be one of {', '.join(ACTIONS)}")
        chosen = [i for i in dict.fromkeys(ids) if i in self.m.components]
        unknown = [i for i in ids if i not in self.m.components]
        added: dict[str, str] = {}
        fetch: set = set()
        pair: set = set()
        if action != "uninstall":
            # what is not changed now brings nothing along either
            free = [c for c in chosen if not (self._acts(c, action, ()) and self.install_blocker(c))]
            for c in free:
                fetch.update(self._without_files(c, chosen, action))
            stack = list(free)
            while stack:
                c = stack.pop()
                for d in self.m.components[c].needs:
                    if d not in chosen and d not in added and (d in fetch or
                            self.detect(d)["state"] not in GOOD and not self._npx_brings(d)):
                        added[d] = c
                        stack.append(d)
            for c in [*chosen, *added]:
                if _is_mcp(self.m.components[c].recipe(self.os) or {}) and \
                        self._acts(c, action, fetch) and not self.install_blocker(c):
                    for p in self._goes_with(c):
                        pair.add(p)
                        if p not in chosen:
                            added.setdefault(p, c)
        allids = chosen + list(added)
        order = self.order(allids)
        if action == "uninstall":
            order = list(reversed(order))
        steps, warnings = [], []
        if unknown:
            warnings.append("unknown component(s) left out: " + ", ".join(unknown))
        for cid in order:
            comp = self.m.components[cid]
            rec = comp.recipe(self.os)
            det = self.detect(cid)
            st = {"component": cid, "label": comp.label, "scope": comp.scope(self.os),
                  "elevated": bool(rec) and self.elevated(comp), "needs": list(comp.needs),
                  "needs_game": comp.needs_game, "detected": det, "warnings": [],
                  "added_for": added.get(cid, "")}
            if rec is None:
                st.update(action="skip", detail=det["detail"])
            elif action == "uninstall":
                v = self.uninstall_verdict(cid, forced=cid in set(force or ()))
                st.update(action=v["action"], detail=v["detail"], why=v["why"],
                          forceable=v["forceable"],
                          forced=cid in set(force or ()) and v["action"] == "uninstall")
                if v.get("forget"):
                    st["forget"] = True
                busy = self.in_use(cid) if v["action"] == "uninstall" else ""
                if busy:
                    st.update(blocked=busy, detail=busy, held=True)
                if v["action"] != "uninstall" or busy:
                    st["elevated"] = False
                else:
                    users = [o for o in self.m.ids() if cid in self.m.components[o].needs
                             and o not in chosen and self.detect(o)["state"] in GOOD]
                    if users:
                        st["warnings"].append(f"still needed by {', '.join(users)}")
            elif comp.needs_game and not self.game:
                st.update(action="later", elevated=False,
                          detail="runs once the game is cloned (the game's rokit.toml; "
                                 "--game DIR)")
            elif rec["kind"] == "plugin" and not self.plugins_dir():
                st.update(action="later", elevated=False,
                          detail="no Roblox Studio Plugins folder yet: open Studio once (Linux: "
                                 "through Vinegar), then Components -> Install")
            elif rec["kind"] == "detect_only":
                st.update(action="manual" if det["state"] != "ok" else "keep", elevated=False,
                          detail=det["detail"] if det["state"] != "ok" else "found")
            elif action == "install" and det["state"] in GOOD and cid not in fetch and \
                    cid not in pair:
                st.update(action="keep", elevated=False,
                          detail=f"already installed{' ' + det['version'] if det['version'] else ''}"
                          if det["state"] == "ok" else f"left as it is: {det['detail']}")
            else:
                server = next((x for x in steps if x["component"] in comp.needs), {}) \
                    if cid in pair else {}
                st.update(action=action, detail=f"goes with {server['label']} "
                          f"{self.m.components[server['component']].version}: both must be the same "
                          f"version" if server else det["detail"] if cid not in fetch else
                          f"the files of {comp.label} {comp.version} are not on this PC, and its "
                          f"plugin comes with them")
                blocked = self.install_blocker(cid)
                held = bool(blocked) and bool(self.in_use(cid))
                if not blocked and self.helper and cid in added:
                    # the one who made the plan sees this tool: root, without the person's PATH,
                    # must not put a second one beside it while something uses it
                    blocked = self._used(cid)
                    held = bool(blocked)
                # a tool that needs one which is not changed now would be installed without it
                stuck = next((x for x in steps if x["component"] in comp.needs and
                              x.get("blocked") and x["action"] in ACTIONS), None)
                if not blocked and stuck:
                    blocked = f"needs {stuck['label']}, which is not changed now: {stuck['blocked']}"
                    held = bool(stuck.get("held"))
                if blocked:
                    st.update(blocked=blocked, detail=blocked, elevated=False, held=held)
                elif det.get("path"):
                    st["warnings"] += self._over(comp, rec, det, bool(server))
            if rec and rec["kind"] == "plugin" and st["action"] in ACTIONS and not st.get("blocked"):
                st["warnings"] += self._studio_note()
            for f in comp.unpinned(self.os):
                st["warnings"].append(f"{f} is unpinned in install/components.toml: installed "
                                      f"without a check")
            warnings += [f"{comp.label}: {w}" for w in st["warnings"]]
            steps.append(st)
        return {"action": action, "os": self.os, "steps": steps, "warnings": warnings,
                "elevation": any(s["elevated"] and s["action"] in ACTIONS for s in steps),
                "added": added}

    def _studio_note(self) -> list[str]:
        """Studio takes its plugins when it starts: what to do when it is open now."""
        on = self.r.studio_open() if hasattr(self.r, "studio_open") else False
        if on is False:
            return []
        return [("Roblox Studio is open. Save your work, and close it and open it again afterwards: it"
                 if on else "If Roblox Studio is open, close it and open it again afterwards: it")
                + " takes a changed plugin only when it starts."]

    def _over(self, comp: Component, r: dict, det: dict, paired: bool = False) -> list[str]:
        """What an install or repair does to the copy that is there already. `paired`: its server
        is replaced in the same run."""
        out = []
        if r["kind"] == "plugin" and det["state"] != "missing":
            srv = comp.needs[0] if comp.needs else ""
            new = (self.m.components[srv].version if paired else self.detect(srv).get("version")) \
                if srv else ""
            out.append(f"{self.P.basename(det['path'])} is replaced by the one of "
                       f"{new or comp.version}")
        elif not self._own_place(comp, r, det):
            out.append(f"{det['path']} stays as it is; Foundry's own copy is put beside it")
        elif det["version"] and vtuple(det["version"]) > vtuple(comp.version) and comp.version:
            out.append(f"{det['version']} is replaced by the older {comp.version}")
        if comp.before_update and det["version"] and \
                vtuple(det["version"]) != vtuple(comp.version):
            out.append(comp.before_update)
        return out

    # ---------------------------------------------------------------- apply
    def apply(self, plan: dict, machine_only: bool = False, user_only: bool = False,
              elevate: Optional[Callable[[list, str], dict]] = None) -> dict:
        """Run a plan. The machine steps first (through `elevate(ids, action)` -> {id: state}
        when this process is not elevated), then the per-user steps; a step whose dependency
        failed is skipped. Returns {"ok", "results": {id: state}}."""
        action = plan["action"]
        self.event(type="plan", action=action, state="running",
                   detail=f"{sum(1 for s in plan['steps'] if s['action'] in ACTIONS)} step(s)",
                   steps=[{k: s[k] for k in ("component", "label", "action", "scope",
                                             "elevated")} for s in plan["steps"]])
        results: dict[str, str] = {}
        steps = plan["steps"]
        if machine_only:
            steps = [s for s in steps if s["scope"] == "machine"]
        if user_only:
            steps = [s for s in steps if s["scope"] != "machine"]
        lift = [s for s in steps if s["action"] in ACTIONS and s.get("elevated")
                and not self.r.is_admin()]
        lifted = {s["component"] for s in lift}

        def run_lift():
            if not lift:
                return
            ids = [s["component"] for s in lift]
            if action == "uninstall" and self.stop():
                for i in ids:
                    self.event(i, action, "skipped", "cancelled")
                    results[i] = "cancelled"
                return
            if elevate is None:
                for s in lift:
                    results[s["component"]] = "failed"
                    self.event(s["component"], s["action"], "failed",
                               "needs administrator rights (run it again elevated)")
                return
            for s in lift:
                self.event(s["component"], s["action"], "waiting",
                           "waiting for administrator rights", elevated=True)
            try:
                forced = [s["component"] for s in lift if s.get("forced")]
                # the helper plans again from its own manifest: a forced removal travels along
                got = (elevate(ids, action, force=forced) if forced
                       else elevate(ids, action)) or {}
            except Exception as e:                               # noqa: BLE001
                got = {}
                self.event(type="note", state="failed",
                           detail=f"the elevated helper did not run: {e}")
            for i in ids:
                results[i] = got.get(i, "failed")
                self.detected.pop(i, None)       # what comes after looks at what is there now
                if i not in got:
                    self.event(i, action, "failed", "the elevated helper did not report it")

        # install / repair: the machine steps (what the rest needs) first; uninstall: the
        # per-user steps first (Kilo goes with npm while Node is still there), the machine
        # ones last. Manifest.validate keeps a machine component from needing a per-user one.
        if action != "uninstall":
            run_lift()
        for s in steps:
            cid = s["component"]
            if cid in results or cid in lifted:
                continue
            if self.stop():
                self.event(cid, s["action"], "skipped", "cancelled")
                results[cid] = "cancelled"
                continue
            bad = [d for d in s.get("needs") or [] if results.get(d) == "failed"]
            if s["action"] not in ACTIONS:
                if s["action"] == "manual":
                    det = s.get("detected") or {}
                    self.event(cid, "manual", "waiting", s["detail"], link=det.get("link", ""))
                    results[cid] = "manual"
                else:
                    self.event(cid, s["action"], "skipped", s["detail"])
                    results[cid] = "ok" if s["action"] == "keep" else "skipped"
                    if s.get("forget"):
                        self._record_set(cid, None)          # recorded, but gone already
                continue
            if s.get("blocked"):
                if s.get("held"):
                    self.held.add(cid)
                self.event(cid, s["action"], "failed", s["blocked"])
                results[cid] = "failed"
                continue
            if bad and action != "uninstall":
                names = ", ".join(self.m.components[b].label for b in bad)
                self.event(cid, s["action"], "skipped",
                           f"needs {names}, which failed (see {names} above)")
                results[cid] = "failed"
                continue
            results[cid] = self.run_step(cid, s["action"], s.get("warnings") or [])
        if action == "uninstall":
            run_lift()
        ok = all(v in ("ok", "skipped", "manual") for v in results.values())
        self.event(type="done", action=action, state="ok" if ok else "failed",
                   detail="done" if ok else "some steps failed", results=results)
        return {"ok": ok, "results": results}

    def run_step(self, cid: str, action: str, warnings=()) -> str:
        comp = self.m.get(cid)
        rec = comp.recipe(self.os) or {}
        for w in warnings:
            self.event(cid, action, "warning", w)
        self.event(cid, action, "running", _doing(action, comp))
        before = self.detect(cid)
        self.refresh()
        busy = self.in_use(cid)
        if busy:
            self.held.add(cid)
            self.event(cid, action, "failed", busy)
            return "failed"
        old = self.recorded(cid)
        if rec.get("kind") == "plugin" and not self._put_there(comp, rec, old):
            old = {}                             # the file that is there now is somebody else's
        try:
            if action == "uninstall":
                note = self._uninstall(comp, rec)
                self._record_set(cid, None)
                det = self.detect(cid, fresh=True)
                if det["state"] == "ok" and rec.get("kind") != "plugin":
                    self.event(cid, action, "warning", f"removed, but it is still found at "
                                                       f"{det['path']} (another copy)")
                self.event(cid, action, "ok", note or "removed")
                return "ok"
            note = self._install(comp, rec, repair=action == "repair")
            det = self.detect(cid, fresh=True)
            if det["state"] == "ok" and rec.get("kind") not in NEVER_REMOVED:
                if old:
                    previous = old.get("previous", "")
                elif "installed" in before:      # the version npx starts is not one that was here
                    previous = before["installed"]
                elif before.get("state") in (*GOOD, "wrong_version"):
                    previous = before.get("version") or "a copy"
                else:
                    previous = ""
                extra = {"sha256": self.r.sha256(det["path"]), "path": det["path"]} \
                    if rec.get("kind") == "plugin" else {}
                self._record_set(cid, {**extra, "version": det.get("version") or comp.version,
                                       "kind": rec.get("kind", ""), "scope": comp.scope(self.os),
                                       "at": round(self.clock()), "previous": previous})
            if det["state"] == "ok":
                self.event(cid, action, "ok", (note + "; " if note else "") +
                           f"installed{' ' + det['version'] if det['version'] else ''}")
                return "ok"
            raise StepFailed(f"installed, but the check says: {det['detail']}" +
                             (f" ({note})" if note else ""))
        except (StepFailed, RunnerError, OSError) as e:
            self.event(cid, action, "failed", str(e))
            return "failed"
        except Exception as e:                                   # noqa: BLE001
            self.event(cid, action, "failed", f"{type(e).__name__}: {e}")
            return "failed"

    # ---------------------------------------------------------------- recipes
    def _run(self, argv: list, what: str, cwd: str = "", env=None, check: bool = True,
             timeout: float = 3600) -> Result:
        res = self.r.run(argv, cwd=cwd, env=env, timeout=timeout)
        if check and not res.ok:
            tail = " ".join((res.out or "").strip().splitlines()[-3:])[:500]
            raise StepFailed(f"{what} failed (exit {res.code}){': ' + tail if tail else ''}")
        return res

    def _install(self, comp: Component, r: dict, repair: bool = False) -> str:
        kind = r.get("kind")
        if kind == "winget":
            argv = ["winget", "install", "--id", r["id"], "-e", "--silent",
                    "--accept-package-agreements", "--accept-source-agreements",
                    "--disable-interactivity", "--scope", r.get("scope", "machine")]
            if r.get("version") and r["version"] != UNPINNED:
                argv += ["--version", r["version"]]
            if repair:
                argv.append("--force")
            res = self._run(argv, f"winget install {r['id']}", check=False)
            # winget exits non-zero when the package is already there: the check decides
            return "" if res.ok else f"winget exit {res.code}"
        if kind == "apt":
            env = {"DEBIAN_FRONTEND": "noninteractive"}
            if "apt-update" not in self._done_once:
                self._run(["apt-get", "update", "-qq"], "apt-get update", env=env)
                self._done_once.add("apt-update")
            self._run(["apt-get", "install", "-y", "-qq", *r["packages"]],
                      "apt-get install " + " ".join(r["packages"]), env=env)
            return ""
        if kind == "download":
            return self._download(comp, r)
        if kind == "npm":
            return self._npm(comp, r)
        if kind == "rokit":
            if not self.game or not self.r.exists(self.P.join(self.game, "rokit.toml")):
                raise StepFailed("needs the game checkout with its rokit.toml (it runs after "
                                 "the game is cloned)")
            key = "rokit:" + self.game
            if key not in self._done_once:
                rokit = self._program("rokit")
                self._run([rokit, "install", "--no-trust-check"], "rokit install", cwd=self.game)
                self._done_once.add(key)
            return f"from {self.P.join(self.game, 'rokit.toml')}"
        if kind == "plugin":
            return self._plugin(comp, r)
        if kind == "detect_only":
            raise StepFailed(r.get("manual") or "install it yourself")
        raise StepFailed(f"unknown recipe kind {kind!r}")

    def _program(self, name: str) -> str:
        for cid in (name,):
            c = self.m.components.get(cid)
            r = c.recipe(self.os) if c else None
            for b in (r or {}).get("bins") or []:
                p = self.expand(b, c, r)
                if self.r.exists(p):
                    return p
        w = self.r.which(name)
        if not w:
            raise StepFailed(f"{name} was not found (install it first)")
        return w

    def _fetch(self, comp: Component, r: dict) -> str:
        url = self.expand(r["url"], comp, r)
        tmp = self.P.join(self.r.tempdir(), f"{comp.id}-{url.rsplit('/', 1)[-1]}")
        self.event(comp.id, "download", "running", url)
        self.r.download(url, tmp)
        want = str(r.get("sha256") or "")
        if want == UNPINNED or not want:
            self.event(comp.id, "download", "warning",
                       "no pinned SHA-256 for this download: it was not checked")
        else:
            got = self.r.sha256(tmp)
            if got != want:
                self.r.remove(tmp)
                raise StepFailed(f"the download's SHA-256 is {got}, not the pinned {want}: "
                                 "nothing was installed")
        return tmp

    def _download(self, comp: Component, r: dict) -> str:
        path, pkg = self._package_owned(comp, r, ([r["dest"]] if r.get("clean") else []) +
                                        list(r.get("links") or {}))
        if pkg:
            raise StepFailed(f"{path} belongs to the system package {pkg}: Foundry does not "
                             f"overwrite it (update it with the package manager)")
        if r.get("apt_deps") and self.os == "linux":
            env = {"DEBIAN_FRONTEND": "noninteractive"}
            self._run(["apt-get", "install", "-y", "-qq", *r["apt_deps"]],
                      "apt-get install (libraries)", env=env)
        tmp = self._fetch(comp, r)
        dest = self.expand(r["dest"], comp, r)
        clean = {"clean": True} if r.get("clean") else {}
        if clean and self.P.normpath(dest) in SHARED_DIRS:
            raise StepFailed(f"refusing to empty {dest}")
        arch = r.get("archive", "file")
        if arch == "file":
            self.r.copy(tmp, dest)
        else:
            self.r.extract(tmp, dest, arch, int(r.get("strip") or 0), r.get("members"),
                           **clean)
        for b in r.get("bins") or []:
            self.r.chmod_x(self.expand(b, comp, r))
        for link, target in (r.get("links") or {}).items():
            self.r.symlink(self.expand(target, comp, r), self.expand(link, comp, r))
        for cmd in r.get("post") or []:
            argv = [self.expand(a, comp, r) for a in cmd]
            self._run(argv, " ".join(self.P.basename(a) for a in argv[:2]))
        added = [self.expand(p, comp, r) for p in r.get("path_add") or []]
        for p in added:
            self.r.add_user_path(p)
        return f"in {dest}" + (f"; {', '.join(added)} added to your PATH" if added else "")

    def _npm(self, comp: Component, r: dict) -> str:
        npm = self.npm()
        if not npm:
            raise StepFailed("npm was not found: install Node.js first")
        spec = f"{r['package']}@{comp.version}"
        want = str(r.get("integrity") or "")
        if want and want != UNPINNED:
            res = self._run([npm, "view", spec, "dist.integrity"], f"npm view {spec}",
                            timeout=300)
            got = (res.out.strip().splitlines() or [""])[-1].strip().strip("'\"")
            if got != want:
                raise StepFailed(f"the npm registry's {spec} does not have the pinned integrity "
                                 f"(install/components.toml): got {got or 'nothing'}")
        else:
            self.event(comp.id, "install", "warning", f"{spec} has no pinned integrity")
        self._run([npm, "install", "-g", "--no-fund", "--no-audit", spec], f"npm install {spec}",
                  timeout=1800)
        return spec

    def _plugin(self, comp: Component, r: dict) -> str:
        if not self.plugins_dir():
            raise StepFailed("there is no Roblox Studio Plugins folder yet (Linux: install "
                             "Vinegar and open Studio once through it, then Repair)")
        dest = self.expand(r["dest"], comp, r)
        there = self._plugin_files(comp, r)
        if len(there) > 1:                       # never a third, and none is deleted
            raise StepFailed(self.detect(comp.id, fresh=True)["detail"])
        if r.get("url"):
            src = self._fetch(comp, r)
        else:
            runs = str(self.detect(comp.needs[0]).get("version") or "") if comp.needs else ""
            copies = self._mcp_copies(comp, r)
            needs = self.m.components[comp.needs[0]].label if comp.needs else "the server"
            if not runs:                         # never an arbitrary one of those npx keeps
                raise StepFailed(
                    f"it is not known which version of the server is started here, so no plugin is "
                    f"copied: both must be the same version. See {needs}" if copies or there else
                    f"{self.expand(r['source'], comp, r) or r['source']} is not there (is the "
                    f"server installed?)")
            src = next((f for v, f in copies if v == runs), "")
            if not src:
                raise StepFailed(
                    f"the files of server {runs} are not on this PC, so its plugin cannot be "
                    f"copied. Press Repair at {needs} first: that installs them")
        # over the one that is there, under its name: a second file would be a second plugin
        try:
            return self._put_plugin(src, dest, there)
        except OSError as e:
            raise StepFailed(f"Studio's plugin file could not be changed ({type(e).__name__})"
                             f"{self._close_studio()}") from e

    def _close_studio(self) -> str:
        on = self.r.studio_open() if hasattr(self.r, "studio_open") else False
        return ". Roblox Studio is open and may hold it: close Studio, then try again" if on else ""

    def _put_plugin(self, src: str, dest: str, there: list) -> str:
        if there and self.P.splitext(there[0])[1].lower() == self.P.splitext(dest)[1].lower():
            self.r.copy(src, there[0])
            return f"copied to {there[0]}, over the one that was there"
        self.r.copy(src, dest)
        if there:
            self.r.remove(there[0])
            return f"copied to {dest}; {there[0]} was taken away, so that there is one"
        return f"copied to {dest}"

    def _uninstall(self, comp: Component, r: dict) -> str:
        kind = r.get("kind")
        if kind == "winget":
            self._run(["winget", "uninstall", "--id", r["id"], "-e", "--silent",
                       "--disable-interactivity"], f"winget uninstall {r['id']}")
            return ""
        if kind == "npm":
            npm = self.npm()
            if not npm:
                raise StepFailed("npm was not found")
            self._run([npm, "uninstall", "-g", r["package"]], f"npm uninstall {r['package']}")
            return ""
        if kind == "plugin":
            # the file of the record, or (forced) the one under Foundry's own name; no other
            dest = self._put_there(comp, r, self.recorded(comp.id)) or \
                (self.expand(r["dest"], comp, r) if self.plugins_dir() else "")
            try:
                gone = bool(dest) and self.r.remove(dest)
            except OSError as e:
                raise StepFailed(f"{self.P.basename(dest)} could not be removed "
                                 f"({type(e).__name__}){self._close_studio()}") from e
            return f"removed {self.P.basename(dest)}" if gone else "it was not there"
        if kind == "download":
            gone = []
            paths = r.get("uninstall_paths") or ([r["dest"]] if r.get("clean") else [])
            path, pkg = self._package_owned(comp, r, list(paths) + list(r.get("links") or {}))
            if pkg:
                raise StepFailed(f"{path} belongs to the system package {pkg}: nothing was "
                                 f"removed")
            for p in paths:
                x = self.expand(p, comp, r)
                if self.P.normpath(x) in SHARED_DIRS:
                    raise StepFailed(f"refusing to remove {x}")
                if self.r.remove(x):
                    gone.append(x)
            for link in (r.get("links") or {}):
                x = self.expand(link, comp, r)
                if self.r.remove(x):
                    gone.append(x)
            for p in (r.get("path_add") or []) + (r.get("path_remove") or []):
                self.r.remove_user_path(self.expand(p, comp, r))
            return ("removed " + ", ".join(gone)) if gone else "nothing was there"
        return _keep_note(kind)


def _keep_note(kind: str) -> str:
    return {"apt": "a system package: left installed (other programs may use it)",
            "detect_only": "installed by you: remove it yourself",
            "rokit": "kept with the game's toolchain (rokit.toml)"}.get(kind, "left installed")


def _doing(action: str, comp: Component) -> str:
    return {"install": "installing", "repair": "repairing",
            "uninstall": "removing"}.get(action, action) + f" {comp.label}"


def _user() -> str:
    try:
        return getpass.getuser()
    except Exception:                                            # noqa: BLE001
        return "user"


# ------------------------------------------------------------------------------- selection

def project_uses(c, project: dict | None) -> bool:
    """v0.181.314: does the project use this component (`when`)? Unknown = yes, as before."""
    p = project if isinstance(project, dict) else {}
    if c.when == "rojo":
        sync = p.get("studio_sync")
        return not isinstance(sync, str) or not sync or sync == "rojo"
    if c.when == "assets":
        return p.get("asset_pipeline") is not False
    return True


def default_selection(m: Manifest, os_name: str, coding_clients=None,
                      project: dict | None = None) -> list[str]:
    """The components ticked by default on `os_name`: every `default` one the project uses
    (`when`: Rojo and its plugin only with studio_sync rojo, Blender only with the asset
    pipeline; a project the answer says nothing about gets them all), and the coding clients the
    project uses (B7: the enrolment answer's coding_clients; both when unknown)."""
    clients = set(coding_clients) if coding_clients else {"kilo", "opencode"}
    out = []
    for cid, c in m.components.items():
        if c.recipe(os_name) is None:
            continue
        if c.client:
            if c.client in clients:
                out.append(cid)
        elif c.default and project_uses(c, project):
            out.append(cid)
    return out


def project_from(enr: dict | None) -> dict:
    """What the enrolment answer says about the project's tools (v0.181.314): studio_sync and
    asset_pipeline, only when it says them."""
    e = enr if isinstance(enr, dict) else {}
    out: dict = {}
    if isinstance(e.get("studio_sync"), str) and e["studio_sync"]:
        out["studio_sync"] = e["studio_sync"]
    if isinstance(e.get("asset_pipeline"), bool):
        out["asset_pipeline"] = e["asset_pipeline"]
    return out


def parse_selection(m: Manifest, os_name: str, text: str, coding_clients=None,
                    project: dict | None = None) -> list[str]:
    """--components: "default", "all", or a comma list; "default,-blender,+rojo" works too."""
    words = [w.strip() for w in str(text or "default").replace(" ", ",").split(",") if w.strip()]
    base: list[str] = []
    rest = []
    for w in words:
        if w == "default":
            base += default_selection(m, os_name, coding_clients, project)
        elif w == "all":
            base += [c for c in m.ids() if m.components[c].recipe(os_name) is not None]
        else:
            rest.append(w)
    if not base and all(w.startswith(("+", "-")) for w in rest):
        base = default_selection(m, os_name, coding_clients, project)
    out = list(dict.fromkeys(base))
    for w in rest:
        if w.startswith("-"):
            out = [x for x in out if x != w[1:]]
        else:
            name = w.lstrip("+")
            if name not in m.components:
                raise ValueError(f"unknown component {name!r} (known: {', '.join(m.ids())})")
            if name not in out:
                out.append(name)
    return out
