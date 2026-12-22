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

from .manifest import UNPINNED, Component, Manifest
from .runner import Result, Runner, RunnerError

ACTIONS = ("install", "repair", "uninstall")
SHARED_DIRS = ("/usr/local", "/usr/local/bin", "/usr", "/opt", "/")
RECORD_SCHEMA = 1
NEVER_REMOVED = ("apt", "detect_only", "rokit")


class StepFailed(RuntimeError):
    pass


def vtuple(v: str) -> tuple:
    nums = re.findall(r"\d+", str(v or ""))
    return tuple(int(n) for n in nums[:4])


def version_ok(found: str, want: str, match: str) -> bool:
    if match == "any" or not want:
        return True
    f, w = vtuple(found), vtuple(want)
    if not f:
        return False
    if match == "exact":
        return f[:len(w)] == w
    n = max(len(f), len(w))
    return f + (0,) * (n - len(f)) >= w + (0,) * (n - len(w))


class Context:
    """One provisioning run: the manifest, the machine (runner), the game checkout and where
    progress goes."""

    def __init__(self, manifest: Manifest, runner: Optional[Runner] = None, game: str = "",
                 emit: Optional[Callable[[dict], None]] = None, clock=time.time):
        self.m = manifest
        self.r = runner or Runner()
        self.os = self.r.os
        # paths are built for the target system (tests plan Linux steps on Windows too)
        self.P = ntpath if self.os == "windows" else posixpath
        self.game = game or ""
        self._emit = emit or (lambda ev: None)
        self.clock = clock
        self.detected: dict[str, dict] = {}
        self._cache: dict[str, str] = {}
        self._done_once: set = set()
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
        return self.r.which("npm.cmd" if self.os == "windows" else "npm") or self.r.which("npm")

    def npm_root(self) -> str:
        if self._cache.get("npm_root"):
            return self._cache["npm_root"]
        npm = self.npm()
        if not npm:
            return ""
        res = self.r.run([npm, "root", "-g"], timeout=120)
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
        argv = list(comp.get(self.os, "detect") or [])
        cands = []
        for b in r.get("bins") or []:
            p = self.expand(b, comp, r)
            if self.r.exists(p):
                cands.append(p)
        if argv:
            w = self.r.which(argv[0])
            if w:
                cands.append(w)
        if not cands:
            return {"state": "missing", "version": "", "path": "",
                    "detail": f"{argv[0] if argv else comp.label} was not found"}
        last = ""
        for exe in cands:
            res = self.r.run([exe, *argv[1:]] if argv else [exe, "--version"],
                             cwd=self.game if comp.needs_game else "", timeout=60)
            m = re.search(comp.get(self.os, "version_regex"), res.out or "")
            ver = m.group(1) if m else ""
            if res.ok or ver:
                if not ver and match != "any":
                    last = f"{exe}: found, but its version could not be read"
                    continue
                if version_ok(ver, want, match):
                    return {"state": "ok", "version": ver, "path": exe, "detail": "found"}
                return {"state": "wrong_version", "version": ver, "path": exe,
                        "detail": f"{ver} is installed; Foundry needs "
                                  f"{want if match == 'exact' else want + ' or newer'}"}
            said = (res.out or "").strip().splitlines()[-1:] or [f"exit {res.code}"]
            last = f"not installed ({self.P.basename(exe)} says: {said[0][:160]})"
        return {"state": "missing", "version": "", "path": "", "detail": last or "not found"}

    def _detect_plugin(self, comp: Component, r: dict) -> dict:
        if not self.plugins_dir():
            return {"state": "missing", "version": "", "path": "",
                    "detail": "no Roblox Studio Plugins folder yet (Linux: open Studio once "
                              "through Vinegar first)"}
        dest = self.expand(r["dest"], comp, r)
        if not self.r.exists(dest):
            return {"state": "missing", "version": "", "path": dest, "detail": "not copied yet"}
        sha = str(r.get("sha256") or "")
        if sha and sha != UNPINNED:
            if self.r.sha256(dest) != sha:
                return {"state": "wrong_version", "version": "", "path": dest,
                        "detail": "a different copy is there (not the pinned one)"}
            return {"state": "ok", "version": comp.version, "path": dest, "detail": "copied"}
        if r.get("source"):
            src = self.expand(r["source"], comp, r)
            if src and self.r.exists(src) and self.r.sha256(src) != self.r.sha256(dest):
                return {"state": "wrong_version", "version": "", "path": dest,
                        "detail": "older than the installed server's copy"}
        return {"state": "ok", "version": comp.version, "path": dest, "detail": "copied"}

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

    def install_blocker(self, cid: str) -> str:
        """Why an install of cid cannot work as things stand ('' when it can). Today: Windows
        with a newer Node than the exact pin. The Node MSI is one per machine and refuses a
        downgrade, so winget cannot put Node 22 over Node 24, and Kilo, OpenCode and the Studio
        MCP server would all fail behind it."""
        comp = self.m.get(cid)
        rec = comp.recipe(self.os) or {}
        det = self.detect(cid)
        if self.os == "windows" and rec.get("kind") == "winget" and det["state"] == \
                "wrong_version" and comp.get(self.os, "match") == "exact" and \
                vtuple(det["version"]) > vtuple(comp.want(self.os)):
            return (f"{comp.label.split(' ')[0]} {det['version']} is installed and Foundry needs "
                    f"exactly {comp.want(self.os)}; Windows will not install an older version "
                    f"over a newer one. Uninstall the newer one first (Settings -> Apps -> "
                    f"{comp.label.split(' ')[0]}, or: winget uninstall --name "
                    f"{comp.label.split(' ')[0]}), then press Install again; nothing that "
                    f"needs it can be installed before")
        return ""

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
        if action != "uninstall":
            stack = list(chosen)
            while stack:
                c = stack.pop()
                for d in self.m.components[c].needs:
                    if d not in chosen and d not in added and \
                            self.detect(d)["state"] not in ("ok",):
                        added[d] = c
                        stack.append(d)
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
                if v["action"] != "uninstall":
                    st["elevated"] = False
                else:
                    users = [o for o in self.m.ids() if cid in self.m.components[o].needs
                             and o not in chosen and self.detect(o)["state"] == "ok"]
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
            elif action == "install" and det["state"] == "ok":
                st.update(action="keep", elevated=False,
                          detail=f"already installed{' ' + det['version'] if det['version'] else ''}")
            else:
                st.update(action=action, detail=det["detail"])
                blocked = self.install_blocker(cid)
                if blocked:
                    st.update(blocked=blocked, detail=blocked, elevated=False)
            for f in comp.unpinned(self.os):
                st["warnings"].append(f"{f} is unpinned in install/components.toml: installed "
                                      f"without a check")
            warnings += [f"{comp.label}: {w}" for w in st["warnings"]]
            steps.append(st)
        return {"action": action, "os": self.os, "steps": steps, "warnings": warnings,
                "elevation": any(s["elevated"] and s["action"] in ACTIONS for s in steps),
                "added": added}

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
            if bad and action != "uninstall":
                names = ", ".join(self.m.components[b].label for b in bad)
                self.event(cid, s["action"], "skipped",
                           f"needs {names}, which failed (see {names} above)")
                results[cid] = "failed"
                continue
            if s.get("blocked"):
                self.event(cid, s["action"], "failed", s["blocked"])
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
                old = self.recorded(cid)
                if old:
                    previous = old.get("previous", "")
                elif before.get("state") in ("ok", "wrong_version"):
                    previous = before.get("version") or "a copy"
                else:
                    previous = ""
                self._record_set(cid, {"version": det.get("version") or comp.version,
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
        if r.get("url"):
            src = self._fetch(comp, r)
        else:
            src = self.expand(r["source"], comp, r)
            if not src or not self.r.exists(src):
                raise StepFailed(f"{src or r['source']} is not there (is the server installed?)")
        self.r.copy(src, dest)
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
            dest = self.expand(r["dest"], comp, r) if self.plugins_dir() else ""
            return "removed" if dest and self.r.remove(dest) else "it was not there"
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
