"""The Setup wizard and the Components tab of the Foundry Client page (v0.181.300): the
workstation's GUI installer on Windows and Linux.

  Setup (first run, any time later)
    1  router address + one-time code: enrolment (POST /v1/foundry/enroll), the keys go into
       the secret store at once (workstation.apply) and only a keyless copy of the answer stays
    2  components: checkboxes with what is installed and at which version; Kilo / OpenCode
       ticked from the project's coding client (B7)
    3  progress: the tools (provision engine), then the Foundry release at the router's
       version, its venv, the game checkout, the project profile, the game's own tools
       (rokit.toml), then the stack starts
    4  doctor: this machine's platform checks and every component's state
  Components: Install / Repair / Remove per component, any time.

Routes (127.0.0.1 only, the client token like every /api route):
  GET  /api/setup                 enrolled?, the enrolment (no keys), the running job
  POST /api/setup/enrol           {router, code, fingerprint?, root?}
  POST /api/setup/apply           {components, autostart, full_copy, anyway}: the whole setup as
                                  one job (anyway: on a PC that runs Foundry already)
  GET  /api/setup/doctor          platform checks + component states
  GET  /api/provision/components  every component with its detected state (?fresh=1)
  POST /api/provision/plan        {components, action, force}
  POST /api/provision/apply       {components, action: install | repair | uninstall, force:
                                  ids an uninstall removes although Foundry did not install
                                  them (Remove anyway)}
  GET  /api/provision/job         the job's progress events (?offset=N: N counts every event
                                  the job sent, so it stays right after old ones are trimmed)
  POST /api/provision/job/cancel  stop before the next step
"""
from __future__ import annotations

import json
import os
import socket
import threading
import time
import uuid
from pathlib import Path
from typing import Callable, Optional

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

import foundry_platform as _plat
from foundry_platform import winacl

from . import config
from . import release_git as RG
from . import release_source as RS
from .provision import elevate as EL
from .provision import here as HERE
from .provision.engine import ACTIONS, GOOD, Context, default_selection, project_from, vtuple
from .provision.manifest import GROUP_LABELS, load_manifest
from .provision.runner import Runner

JOB_FILE = "setup-job.json"
ENROLMENT_FILE = "enrolment.json"            # the enrolment answer WITHOUT keys
MAX_EVENTS = 3000
STACK = ("kilo", "opencode", "coordinator", "supervisor")
DEFAULT_REPO = RS.DEFAULT_REPO
SPECS_FRESH_S = 3600                         # a spec check older than this runs again at Install


class SetupError(Exception):
    def __init__(self, status: int, message: str, **extra):
        super().__init__(message)
        self.status, self.message, self.extra = status, message, extra


def default_root(os_name: str = "") -> str:
    """Where a workstation's files go: C:/Foundry on Windows (as install/workstation.ps1);
    /srv/foundry for root on Linux (install/workstation.sh), else ~/foundry for a desktop user."""
    os_name = os_name or ("windows" if _plat.is_windows() else "linux")
    if os_name == "windows":
        return "C:/Foundry"
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return "/srv/foundry"
    return os.path.join(os.path.expanduser("~"), "foundry").replace("\\", "/")


def _write_private(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)


class Job:
    def __init__(self, kind: str, action: str, components: list, path: Path):
        self.d = {"id": time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6],
                  "kind": kind, "action": action, "components": list(components),
                  "state": "running", "started_ts": time.time(), "ended_ts": None,
                  "events": [], "events_base": 0, "summary": "", "doctor": None}
        self.path = path
        self.lock = threading.Lock()
        self.cancel = threading.Event()
        self.thread: Optional[threading.Thread] = None
        self.save()

    def emit(self, ev: dict) -> None:
        ev = dict(ev)
        ev.setdefault("ts", round(time.time(), 3))
        with self.lock:
            self.d["events"].append(ev)
            over = len(self.d["events"]) - MAX_EVENTS
            if over > 0:
                # the page's cursor counts every event ever sent: events_base is how many
                # were trimmed off the front, so a cursor stays right past the trim
                self.d["events"] = self.d["events"][over:]
                self.d["events_base"] = int(self.d.get("events_base") or 0) + over
        self.save()

    def step(self, component: str, label: str, state: str, detail: str = "", **kw) -> None:
        self.emit({"type": "step", "component": component, "label": label, "action": "setup",
                   "state": state, "detail": detail, **kw})

    def finish(self, state: str, summary: str) -> None:
        with self.lock:
            self.d.update(state=state, summary=summary, ended_ts=time.time())
        self.save()

    def save(self) -> None:
        with self.lock:
            text = json.dumps(self.d, default=str)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError:
            pass

    @property
    def running(self) -> bool:
        return bool(self.thread and self.thread.is_alive())


class SetupService:
    """Everything behind the routes. Tests pass a fake runner, enrolment connection and
    elevation; the real ones touch the machine and the router."""

    def __init__(self, mgr, cfg_path: Optional[Path] = None, runner_factory=None,
                 connect: Optional[Callable] = None, peer_fingerprint: Optional[Callable] = None,
                 elevate: Optional[Callable] = None, manifest_path: str = "",
                 background: bool = True):
        self.mgr = mgr
        self.cfg_path = Path(cfg_path) if cfg_path else None
        self.runner_factory = runner_factory or Runner
        self.connect = connect
        self.peer_fingerprint = peer_fingerprint or _peer_fingerprint
        self.elevate = elevate
        self.manifest_path = manifest_path
        self.background = background
        self._specs_lock = threading.Lock()
        self.job: Optional[Job] = None
        self.lock = threading.Lock()
        self._rows: Optional[tuple] = None

    # ---------------------------------------------------------------- files
    def dir(self) -> Path:
        return (self.cfg_path.parent if self.cfg_path else config.config_dir()) / "setup"

    def enrolment(self) -> dict:
        try:
            with open(self.dir() / ENROLMENT_FILE, encoding="utf-8") as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def manifest(self):
        return load_manifest(self.manifest_path or None)

    def _cfg(self) -> dict:
        return config.load(self.cfg_path)

    def _enrolled(self) -> dict:
        from . import workstation
        try:
            return workstation.enrolled(self.cfg_path)
        except Exception:                                        # noqa: BLE001
            return {"enrolled": False, "project": "", "projects": [], "backend_url": ""}

    def _last_job(self) -> Optional[dict]:
        if self.job:
            return self.job.d
        try:
            d = json.loads((self.dir() / JOB_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if d.get("state") == "running":           # the client restarted while it ran
            d["state"] = "interrupted"
            d["summary"] = "the Foundry Client stopped while this ran; run it again"
        return d

    # ---------------------------------------------------------------- this PC (v0.181.435)
    def _here(self, r, runs_now: bool = True) -> HERE.Here:
        """What the client's settings say of this PC, and what of the stack runs now."""
        h = HERE.read(r, self.mgr.cfg, self._states() if runs_now else None, runs_now)
        h.sessions = self._sessions(h.running)
        return h

    def _states(self) -> dict:
        """What the manager says of the parts that use the tools: {component: (state, detail, why
        it cannot run at all)}: its program was not found, that is what the error is about
        (one that could not be stopped may run on, also without its program file), and no process
        of it is known."""
        out = {}
        for n in HERE.USERS:
            try:
                st = self.mgr.status(n)
                detail, problem = str(st.get("detail") or ""), str(st.get("problem") or "")
                out[n] = (str(st.get("state") or ""), detail,
                          "" if st.get("pid") or st.get("adopted") or detail != problem else problem)
            except KeyError:
                continue                         # a component this client does not have
            except Exception as e:                               # noqa: BLE001
                out[n] = ("", type(e).__name__, "")
        return out

    def _busy(self, r) -> tuple:
        running, unsure = HERE.busy(r, self.mgr.cfg, self._states())
        return running, unsure, self._sessions(running)

    def _sessions(self, running: dict) -> str:
        sessions = ""
        if "coordinator" in running:
            from . import components as C
            cfg = self.mgr.cfg
            free, why = C.safe_point((cfg.get("client") or {}).get("state_dir") or "",
                                     config.expand((cfg.get("workspace") or {}).get("game") or ""))
            sessions = "" if free else why
        return sessions

    def _context(self, m, r, emit=None) -> Context:
        game = config.expand((self.mgr.cfg.get("workspace") or {}).get("game") or "")
        return Context(m, r, game=game if game and os.path.isdir(game) else "", emit=emit,
                       here=self._here(r), ask=lambda: self._busy(r))

    def _runs_here(self, r, root: str) -> dict:
        """{} on a PC without Foundry; else what the Setup page shows first. `same`: a setup with
        `root` goes into the installation that is there, else it makes a second one."""
        h = self._here(r, runs_now=False)
        if not h.runs:
            return {}
        norm = lambda p: os.path.normcase(os.path.normpath(p))       # noqa: E731
        return {**h.runs, "text": HERE.sentence(h), "same": bool(h.runs["checkout"]) and
                norm(h.runs["checkout"]) == norm(os.path.join(root, "app"))}

    # ---------------------------------------------------------------- status
    def status(self) -> dict:
        st = self._enrolled()
        enr = self.enrolment()
        cfg = self.mgr.cfg
        job = self._last_job()
        r = self.runner_factory()
        os_name = r.os
        root = enr.get("root") or default_root(os_name)
        runs = self._runs_here(r, root)
        return {"enrolled": bool(st.get("enrolled")), "projects": st.get("projects") or [],
                # a PC that was set up by hand needs no wizard (v0.181.435)
                "show_wizard": not st.get("enrolled") and not runs, "runs_here": runs,
                "router": enr.get("router") or cfg["client"].get("backend_url") or "",
                "root": root, "os": os_name,
                "enrolment": _public(enr),
                "job": _job_brief(job), "running": bool(self.job and self.job.running)}

    # ---------------------------------------------------------------- enrolment
    def enrol(self, router: str, code: str, fingerprint: str = "", root: str = "",
              anyway: bool = False) -> dict:
        from . import workstation
        router = (router or "").strip().rstrip("/")
        code = (code or "").strip()
        if not router:
            raise SetupError(400, "the router address is missing (e.g. http://192.168.0.10:11435)")
        try:
            router = workstation.with_scheme(router)
        except ValueError as e:
            raise SetupError(400, str(e)) from None
        if not router.startswith(("http://", "https://")):
            raise SetupError(400, "the router address must start with http:// or https://")
        if not code:
            raise SetupError(400, "the one-time code is missing (Access -> Machines -> Add a "
                                  "workstation on the router)")
        if self.job and self.job.running:
            raise SetupError(409, "a setup step is running; wait for it to finish")
        r = self.runner_factory()
        root = (root or self.enrolment().get("root") or
                default_root(r.os)).replace("\\", "/").rstrip("/")
        runs = self._runs_here(r, root)          # v0.181.435: asked before the code is used
        if runs and not runs["same"] and not anyway:
            raise SetupError(409, f"{runs['text']} Nothing was changed, and the code was not used. To "
                                  "go on, press Set up anyway on the Setup page", runs_here=runs)
        connect = self.connect or workstation._connect               # noqa: SLF001
        try:
            try:
                c = connect(router, fingerprint)
            except workstation.NotTrusted as e:                  # nothing was sent
                got = self.peer_fingerprint(router)
                raise SetupError(409, f"the router's certificate is not trusted on this PC "
                                      f"({e.reason}). Is this the fingerprint Access -> Secrets -> "
                                      "Transport shows on the router? If you gave your DNS name, "
                                      "stop: a trusted certificate asks nothing, so something is "
                                      "wrong there.",
                                 fingerprint_needed=got, reason=e.reason) from None
            try:
                # D28: whose client this PC already runs (the router refuses another user's
                # code before it is spent, v0.181.323)
                c.request("POST", "/v1/foundry/enroll",
                          json.dumps({"code": code, "hostname": socket.gethostname(),
                                      **workstation.enroll_fields(self.cfg_path)}),
                          {"Content-Type": "application/json",
                           "User-Agent": "foundry-client-setup/1"})
                r = c.getresponse()
                raw = r.read()
                status = r.status
            finally:
                c.close()
        except OSError as e:
            raise SetupError(502, f"cannot reach the router at {router} ({e})") from None
        finally:
            code = ""
        try:
            data = json.loads(raw or b"{}")
        except ValueError:
            data = {}
        if 300 <= status < 400:
            raise SetupError(400, f"no answer from the router: {workstation.REDIRECT}. The code "
                                  "was not used")
        if status != 200:
            err = data.get("error") or {}
            raise SetupError(400, "the router refused the code: " + (
                (err.get("message") if isinstance(err, dict) else str(err)) or f"HTTP {status}")
                + " (a code works once: make a New code on Access -> Machines)")
        if data.get("kind") != "workstation":
            raise SetupError(400, "this code is not for a workstation (on the router: Access -> "
                                  "Machines -> Add a workstation)")
        data["router"] = router
        data["tls_pinned"] = fingerprint if router.startswith("https://") else ""
        data["tls_trusted"] = router.startswith("https://") and not fingerprint
        data = workstation.keep_address(data)
        if not data.get("router_http") and router.startswith("http://"):
            data["router_http"] = router
        before = self._enrolled()
        try:
            res = workstation.apply(data, root, "auto", cfg_path=self.cfg_path)
        except workstation.OtherUser as e:                   # one user per machine (D28)
            raise SetupError(409, str(e)) from None
        except (ValueError, OSError, RuntimeError) as e:
            raise SetupError(400, f"the keys could not be stored: {e}") from None
        finally:
            data["keys"] = {}
        keep = {**data, "keys": {}, "root": root, "repo": res.get("repo") or {},
                "fingerprint": fingerprint, "enrolled_ts": time.time(),
                "coding_clients": res.get("coding_clients") or workstation.coding_clients(data),
                "fresh": not before.get("enrolled")}
        _strip_secrets(keep)
        _write_private(self.dir() / ENROLMENT_FILE, keep)
        cfg = self._cfg()                        # with the router's pin as apply() left it
        if keep["fresh"] and not runs:           # (what runs here already is left as it is)
            # nothing starts before the release, the venv and the game are in place: the
            # last setup step switches the stack on
            for n in STACK:
                cfg["components"][n]["enabled"] = False
            config.save(cfg, self.cfg_path)
        self.mgr.reload(cfg)
        sl = getattr(self.mgr, "release_sources", None)
        if sl and (data["tls_pinned"] or data["tls_trusted"]):
            sl.seed(data.get("release_sources"), router)
        self._rows = None
        m = self.manifest()
        return {"ok": True, "machine": data.get("machine"), "project": data.get("project"),
                "router_version": data.get("router_version"), "root": root,
                "coding_clients": keep["coding_clients"],
                "studio_slot": (data.get("studio") or {}).get("slot") or "",
                "keys_changed": bool(res.get("keys_changed")),
                "secret_store": res.get("secret_store"),
                "projects": res.get("projects") or [],
                "preselected": default_selection(m, self.runner_factory().os,
                                                 keep["coding_clients"], project_from(keep))}

    # ---------------------------------------------------------------- components
    def components(self, fresh: bool = False) -> dict:
        with self.lock:
            kept = self._rows if self._rows and not fresh and \
                time.time() - self._rows[0] < 30 else None
        if kept:                                 # what was found; what runs is asked every time
            ctx = kept[1]
            ctx.refresh()
        else:
            ctx = self._context(self.manifest(), self.runner_factory())
        m, r = ctx.m, ctx.r
        enr = self.enrolment()
        # ticked beforehand on a PC that is new to Foundry, and when a setup is done again
        runs = self._runs_here(r, enr.get("root") or default_root(r.os))
        tick = not runs or runs["same"]
        clients = enr.get("coding_clients") or _clients_from_cfg(self.mgr.cfg)
        pre = set(default_selection(m, r.os, clients, project_from(enr)))
        rows = []
        for cid, c in m.components.items():
            rec = c.recipe(r.os)
            if rec is None:
                continue
            d = ctx.detect(cid)
            v = ctx.uninstall_verdict(cid)
            good = d["state"] in GOOD
            rows.append({"id": cid, "label": c.label, "about": c.about, "group": c.group,
                         "group_label": GROUP_LABELS.get(c.group, c.group),
                         "needs": c.needs, "optional": c.optional, "client": c.client,
                         "needs_game": c.needs_game, "kind": rec["kind"],
                         "scope": c.scope(r.os), "admin": c.scope(r.os) == "machine",
                         "state": d["state"], "version": d["version"], "want": d["want"],
                         "match": d["match"], "detail": d["detail"], "path": d.get("path", ""),
                         "link": rec.get("link", ""), "unpinned": c.unpinned(r.os),
                         # Remove touches only what Foundry installed (the install record);
                         # Remove anyway (force) only where the recipe allows it
                         "removable": v["action"] == "uninstall",
                         "remove_forceable": bool(v.get("forceable")),
                         "remove_note": v["detail"],
                         "installed_by_foundry": bool(ctx.recorded(cid)),
                         # why Install cannot work as things stand, and why Repair cannot
                         "blocked": "" if good else ctx.install_blocker(cid),
                         "repair_blocked": ctx.install_blocker(cid),
                         # v0.181.435: a calm word about what was found, what does not work
                         # without it, what to do before an update, who uses it right now
                         "note": d.get("note", ""), "version_wanted": c.version,
                         "older": bool(d["version"]) and vtuple(d["version"]) < vtuple(c.version),
                         "without": c.without if d["state"] == "missing" else "",
                         "before_update": c.before_update if d["version"] and not
                         d["version"] == c.version else "",
                         "in_use": ctx.in_use(cid),
                         # the project uses it
                         "uses": cid in pre, "selected": cid in pre and tick})
        if hasattr(r, "cleanup"):
            r.cleanup()
        out = {"os": r.os, "components": rows,
               "preselected": sorted(pre) if tick else [],
               "runs_here": HERE.sentence(ctx.here), "running": sorted(ctx.here.running.values()),
               "unsure": HERE.why_unsure(ctx.here.unsure),
               "coding_clients": clients, "groups": GROUP_LABELS}
        if not kept:
            with self.lock:
                self._rows = (time.time(), ctx)
        return out

    def plan(self, ids: list, action: str, force=()) -> dict:
        if action not in ACTIONS:
            raise SetupError(400, f"action must be one of {', '.join(ACTIONS)}")
        m = self.manifest()
        r = self.runner_factory()
        ctx = self._context(m, r)
        unknown = [i for i in ids if i not in m.components]
        if unknown:
            raise SetupError(400, "unknown component(s): " + ", ".join(unknown))
        return ctx.plan(ids, action, force=_force(force, ids, action))

    # ---------------------------------------------------------------- jobs
    def _new_job(self, kind: str, action: str, ids: list) -> Job:
        with self.lock:
            if self.job and self.job.running:
                raise SetupError(409, "another setup job is running; wait for it to finish")
            self.job = Job(kind, action, ids, self.dir() / JOB_FILE)
            self._rows = None
            return self.job

    def _spawn(self, job: Job, fn) -> None:
        def run():
            try:
                fn(job)
            except Exception as e:                               # noqa: BLE001
                job.emit({"type": "note", "state": "failed",
                          "detail": f"the job stopped on an internal error: "
                                    f"{type(e).__name__}: {e}"})
                job.finish("failed", f"internal error: {type(e).__name__}: {e}")
        if self.background:
            job.thread = threading.Thread(target=run, name="foundry-setup", daemon=True)
            job.thread.start()
        else:
            run()

    def job_view(self, offset: int = 0) -> dict:
        d = self._last_job()
        if not d:
            return {"job": None, "events": [], "next": 0}
        ev = d.get("events") or []
        base = int(d.get("events_base") or 0)
        end = base + len(ev)
        try:
            offset = int(offset or 0)
        except (TypeError, ValueError):
            offset = 0
        offset = max(base, min(offset, end))          # a cursor older than the trim: from base
        return {"job": _job_brief(d), "events": ev[offset - base:], "next": end,
                "trimmed": base, "doctor": d.get("doctor")}

    def cancel(self) -> dict:
        if not (self.job and self.job.running):
            raise SetupError(409, "no job is running")
        self.job.cancel.set()
        return {"ok": True, "note": "stops before the next step"}

    def _elevate_fn(self, job: Job, ctx: Context):
        if self.elevate:
            return lambda ids, act, force=(): self.elevate(ids, act, job.emit, force=force) \
                if force else self.elevate(ids, act, job.emit)
        return lambda ids, act, force=(): EL.run_elevated(
            ids, act, job.emit, game=ctx.game, os_name=ctx.os, force=force,
            running=ctx.here.running, unsure=bool(HERE.why_unsure(ctx.here.unsure)))

    def start_components(self, ids: list, action: str, force=()) -> dict:
        if action not in ACTIONS:
            raise SetupError(400, f"action must be one of {', '.join(ACTIONS)}")
        m = self.manifest()
        unknown = [i for i in ids if i not in m.components]
        if unknown or not ids:
            raise SetupError(400, "unknown component(s): " + ", ".join(unknown) if unknown
                             else "choose at least one component")
        job = self._new_job("components", action, ids)

        def work(job: Job):
            r = self.runner_factory()
            ctx = self._context(m, r, job.emit)
            ctx.stop = job.cancel.is_set
            try:
                res = ctx.apply(ctx.plan(ids, action, force=_force(force, ids, action)),
                                elevate=self._elevate_fn(job, ctx))
                if action != "uninstall":
                    self._client_paths(ctx, ids)
            finally:
                r.cleanup() if hasattr(r, "cleanup") else None
            self._rows = None
            if job.cancel.is_set():
                job.finish("cancelled", "cancelled")
            else:
                job.finish("done" if res["ok"] else "failed",
                           "all steps done" if res["ok"] else "some steps failed")
        self._spawn(job, work)
        return {"ok": True, "job": _job_brief(job.d)}

    # ---------------------------------------------------------------- recommended specs
    # (a result older than this is checked again before Install)
    def specs(self, facts: Optional[dict] = None) -> dict:
        """This PC against the router's recommended specs (v0.181.312), from the enrollment
        answer's thresholds; saved beside client.toml. `must_accept`: below the minimum on a
        new install, so the Install button needs the "install anyway" tick."""
        from . import specs as S
        from .workstation import asset_pipeline_on
        with self._specs_lock:            # the wizard's own check and Install's, one at a time
            return self._specs(S, asset_pipeline_on, facts)

    def _specs(self, S, asset_pipeline_on, facts: Optional[dict]) -> dict:
        enr = self.enrolment()
        r = self.runner_factory()
        root = enr.get("root") or default_root(r.os)
        router = enr.get("router_http") or enr.get("router") or ""
        res = S.check(facts or S.measure(root, router), enr.get("specs"), S.kind_for(r.os),
                      asset_pipeline_on(enr))
        try:
            S.save(res, self.cfg_path.parent if self.cfg_path else None)
        except OSError:
            pass                          # shown anyway; Install checks again
        return {**res, "must_accept": res["level"] == "red" and bool(enr.get("fresh", True))}

    def start_setup(self, ids: list, autostart: bool = True, specs_ok: bool = False,
                    full_copy: bool = False, anyway: bool = False) -> dict:
        enr = self.enrolment()
        if not enr.get("project"):
            raise SetupError(409, "enrol first (step 1: the router address and a one-time code)")
        if not anyway:                           # v0.181.435
            r = self.runner_factory()
            runs = self._runs_here(r, enr.get("root") or default_root(r.os))
            if runs and not runs["same"]:        # the same folder: that setup is done again
                raise SetupError(409, f"{runs['text']} Nothing was changed. To go on, press Set up "
                                      "anyway on the Setup page", runs_here=runs)
        from . import specs as S
        cfg_dir = self.cfg_path.parent if self.cfg_path else None
        last = S.load(cfg_dir)
        try:
            ts = float(last.get("ts") or 0)
        except (TypeError, ValueError):
            ts = 0.0
        if enr.get("fresh", True) and (not last or ts < time.time() - SPECS_FRESH_S):
            # no check yet (Install pressed before it came back), or an old one: check now
            last = {k: v for k, v in self.specs().items() if k != "must_accept"}
        if last.get("level") == "red" and enr.get("fresh", True):
            if not specs_ok:
                raise SetupError(409, "this PC is below the recommended minimum: tick Install "
                                      "anyway to go on", specs_needed=True)
            last["accepted"] = True
            try:
                S.save(last, cfg_dir)
            except OSError:
                pass                      # the tick is what counts; Fleet shows it next time
        m = self.manifest()
        unknown = [i for i in ids if i not in m.components]
        if unknown:
            raise SetupError(400, "unknown component(s): " + ", ".join(unknown))
        if full_copy:                            # as the installer's --full-copy
            enr = {**enr, "game": {**(enr.get("game") or {}), "recent_only": False}}
        job = self._new_job("setup", "install", ids)
        self._spawn(job, lambda j: self._setup(j, enr, ids, bool(autostart), m))
        return {"ok": True, "job": _job_brief(job.d)}

    # ---------------------------------------------------------------- the setup job
    def _setup(self, job: Job, enr: dict, ids: list, autostart: bool, m) -> None:
        from . import workstation
        r = self.runner_factory()
        root = enr.get("root") or default_root(r.os)
        L = workstation.layout(root, enr["project"])
        here = self._here(r)
        here.installing = True
        ctx = Context(m, r, emit=job.emit, here=here, ask=lambda: self._busy(r))
        ctx.stop = job.cancel.is_set
        lift = self._elevate_fn(job, ctx)
        failed = []
        try:
            tools = [i for i in ids if not m.components[i].needs_game]
            res = ctx.apply(ctx.plan(tools, "install"), elevate=lift)
            failed += [k for k, v in res["results"].items() if v == "failed"]
            for name, fn in (("foundry:root", self._step_root),
                             ("foundry:app", self._step_app), ("foundry:venv", self._step_venv),
                             ("foundry:game", self._step_game),
                             ("foundry:profile", self._step_profile)):
                if job.cancel.is_set():
                    break
                if not fn(job, r, enr, L):
                    failed.append(name)
                    if name != "foundry:profile":
                        job.emit({"type": "note", "state": "failed",
                                  "detail": "setup stopped here: the next steps need this one"})
                        break
            else:
                game_ids = [i for i in ids if m.components[i].needs_game]
                if game_ids and not job.cancel.is_set():
                    ctx.game = L["game"]
                    res = ctx.apply(ctx.plan(game_ids, "install"), elevate=lift)
                    failed += [k for k, v in res["results"].items() if v == "failed"]
                if not job.cancel.is_set():
                    self._client_paths(ctx, ids)
                    if not self._step_start(job, enr, ids, autostart):
                        failed.append("foundry:start")
        finally:
            r.cleanup() if hasattr(r, "cleanup") else None
        self._rows = None
        job.d["doctor"] = self.doctor()
        job.save()
        if job.cancel.is_set():
            job.finish("cancelled", "cancelled: run Setup again to finish")
        elif failed:
            job.finish("failed", "some steps failed: " + ", ".join(failed))
        else:
            job.finish("done", f"this PC is set up for {enr['project']}")

    def _git(self, r) -> str:
        return r.which("git")

    def _step_root(self, job: Job, r, enr: dict, L: dict) -> bool:
        """v0.181.372, Windows: only this account and administrators may change the folder the
        client's code runs from (winacl.py; the installer script does the same)."""
        if r.os != "windows":
            return True
        root, label = L["root"], "Foundry's folder"
        there = r.exists(root)
        if there and r.is_link(root):
            job.step("foundry:root", label, "failed",
                     f"{root} is a link to another folder: remove it, then run Setup again")
            return False
        stranger = r.foreign_owner(root) if there else ""
        if stranger:
            job.step("foundry:root", label, "failed",
                     f"{root} was made by another account ({stranger}): check it and remove it, "
                     "then run Setup again")
            return False
        if not there:
            r.makedirs(root)
        open_to = r.others_who_write(root)
        if r.exists(os.path.join(root, "studio-slot")):
            # a Studio slot's own rules (install/slot.ps1): nobody else changes the folder itself
            if open_to:
                job.step("foundry:root", label, "failed",
                         f"{root} has a studio-slot folder, but others may change it "
                         f"({', '.join(open_to)}). With a Studio slot here run install\\slot.ps1 "
                         f"-Repair as administrator; without one remove {root}\\studio-slot. Then "
                         "run Setup again")
            return not open_to
        if not open_to:
            return self._no_strangers(job, r, root, label)
        job.step("foundry:root", label, "running", f"closing {root} to the other accounts of this PC")
        res = r.run(winacl.close_command(root), timeout=1800)
        left = r.others_who_write(root)
        if not res.ok or left:
            why = _tail(res.out) if not res.ok else ""
            job.step("foundry:root", label, "failed",
                     f"{root} can still be changed by {', '.join(left) or 'other accounts'}"
                     f"{': ' + why if why else ''}. Run install\\workstation.ps1 -Repair as "
                     "administrator, or remove the folder and run Setup again")
            return there                          # in use already: the doctor shows it, too
        if not self._no_strangers(job, r, root, label):
            return False
        job.step("foundry:root", label, "ok", f"only this account and administrators change {root}"
                 + (f". Until now other accounts of this PC could change the files in it. If anybody "
                    f"else uses this PC, delete {root}\\app and {root}\\venv and run Setup again"
                    if there else ""))
        return True

    def _no_strangers(self, job: Job, r, root: str, label: str) -> bool:
        """What others put there while it was open is still theirs after it was closed."""
        found = r.strangers_in(root)
        if found:
            job.step("foundry:root", label, "failed",
                     f"{root} holds items another account of this PC made: {'; '.join(found)}. "
                     "Check and remove them, then run Setup again")
        return not found

    def _step_app(self, job: Job, r, enr: dict, L: dict) -> bool:
        label = "Foundry release"
        version = str(enr.get("router_version") or "")
        tag = "v" + version
        job.step("foundry:app", label, "running", f"Foundry {tag} in {L['app']}")
        git = self._git(r)
        if not git:
            job.step("foundry:app", label, "failed", "Git is not installed (tick Git and run "
                                                     "Setup again)")
            return False
        repo = os.environ.get("FOUNDRY_REPO")
        if not repo:
            own = RS.override_of(self.mgr.cfg)
            sl = getattr(self.mgr, "release_sources", None)
            sources = [own] if own else sl.refresh() if sl else [RS.github()]
            # (a pinned release key: GitHub alone is checked the same way, before it is in place)
            if len(sources) > 1 or sources[0].local or RG.key_pinned():
                return self._app_from_sources(job, r, git, sources, tag, L["app"])
            repo = sources[0].git_url()
        if not r.exists(os.path.join(L["app"], ".git")):
            res = r.run([git, "-c", "advice.detachedHead=false", "clone", "-q", "--branch", tag,
                         "--", repo, L["app"]], timeout=1800)
            if not res.ok:
                job.step("foundry:app", label, "failed", f"git clone of {tag} failed: "
                                                         f"{_tail(res.out)}")
                return False
            job.step("foundry:app", label, "ok", f"cloned {tag} into {L['app']}")
            return True
        cur = r.run([git, "-C", L["app"], "describe", "--tags", "--exact-match"], timeout=60)
        if cur.ok and cur.out.strip() == tag:
            job.step("foundry:app", label, "ok", f"already at {tag}")
            return True
        if self._coordinator_running():
            return self._app_stays(job, cur, tag)
        for argv, what in (([git, "-C", L["app"], "fetch", "-q", "-f", repo,
                             f"+refs/tags/{tag}:refs/tags/{tag}"], "git fetch"),
                           ([git, "-C", L["app"], "-c", "advice.detachedHead=false", "checkout",
                             "-q", "--force", tag], "git checkout")):
            res = r.run(argv, timeout=1800)
            if not res.ok:
                job.step("foundry:app", label, "failed", f"{what} {tag} failed: {_tail(res.out)}")
                return False
        job.step("foundry:app", label, "ok", f"moved to {tag}")
        return True

    def _app_from_sources(self, job: Job, r, git: str, sources: list, tag: str,
                          app: str) -> bool:
        """The release checkout with a LAN copy among the sources, or a pinned release key
        (v0.181.361): read from all of them, compared and checked (release_git.py) before any
        file of it is used."""
        label = "Foundry release"

        def failed(text: str, untouched: bool = True) -> bool:
            job.step("foundry:app", label, "failed",
                     text + ("; nothing was changed" if untouched else ""))
            return False

        def git_in(where: str) -> Callable:
            def run(args: list, env: Optional[dict], timeout: float) -> tuple:
                res = r.run([git, "-C", where, *args], env=env, timeout=timeout)
                return res.code, res.out
            return run

        new = not r.exists(os.path.join(app, ".git"))
        if new:
            if os.path.isdir(app) and os.listdir(app):
                return failed(f"{app} is not empty and not a Foundry checkout")
            # made beside its place and moved there once checked: a stop in between never
            # leaves an unchecked checkout where the next run would find it
            work = app + ".new-checkout"
            RG.remove_tree(work)
            if os.path.lexists(work):
                return failed(f"{work} is in the way and cannot be removed: delete it, then run "
                              "Setup again")
            res = r.run([git, "init", "-q", "--", work], timeout=60)
            if not res.ok:
                return failed(f"git init failed: {_tail(res.out)}")
        else:
            work = app
            cur = r.run([git, "-C", app, "describe", "--tags", "--exact-match"], timeout=60)
            if cur.ok and cur.out.strip() == tag:
                job.step("foundry:app", label, "ok", f"already at {tag}")
                return True
            if self._coordinator_running():
                return self._app_stays(job, cur, tag)
        run, untouched = git_in(work), True

        def must(*args: str) -> None:
            code, out = run(list(args), None, 600)
            if code:
                raise RG.ReleaseError(f"git {args[0]} failed: {_tail(out)}")
        try:
            rel = RG.fetch(run, sources, tag, timeout=1800)
            RG.signed(sources, rel.answered, tag, rel.commit)
            for n in rel.notes:
                job.step("foundry:app", label, "warning", n)
            if new:
                # GitHub stays the checkout's origin: later fetches never need the LAN copy
                gh = next((s for s in sources if not s.local), RS.github())
                must("remote", "add", "origin", gh.git_url())
                must("update-ref", "refs/remotes/origin/main", rel.main)
            untouched = new
            must("checkout", "-q", "--force", "--detach", rel.commit)
            must("update-ref", f"refs/tags/{tag}", rel.obj)
            if new:
                _move_into_place(work, app)
        except (RG.ReleaseError, RS.PinMismatch, OSError) as e:
            if new:
                RG.remove_tree(work)
            return failed(str(e), untouched)
        job.step("foundry:app", label, "ok", (f"{tag} in {app}" if new else f"moved to {tag}")
                 + f", read from {rel.read_from()}")
        return True

    def _app_stays(self, job: Job, cur, tag: str) -> bool:
        at = cur.out.strip() or "another version"
        job.step("foundry:app", "Foundry release", "warning",
                 f"the coordinator runs from this checkout ({at}): it stays as it is; Status -> "
                 f"Update now moves it to {tag} at a gap in the work")
        return True

    def _coordinator_running(self) -> bool:
        try:
            st = self.mgr.status("coordinator")
            return bool(st.get("want")) and st.get("state") in ("running", "starting",
                                                                "unhealthy")
        except Exception:                                        # noqa: BLE001
            return False

    def _step_venv(self, job: Job, r, enr: dict, L: dict) -> bool:
        label = "Python environment"
        py = L["python"]
        job.step("foundry:venv", label, "running", f"{L['venv']} with Foundry's packages")
        if not r.exists(py):
            if r.os == "windows":
                base = r.which("py")
                argv = [base, "-3.12", "-m", "venv", L["venv"]] if base else []
                if not argv:                     # Python 3.12 without its launcher
                    py12 = Context(self.manifest(), r).detect("python")
                    argv = [py12["path"], "-m", "venv", L["venv"]] if py12["state"] == "ok" else []
            else:
                base = r.which("python3")
                argv = [base, "-m", "venv", L["venv"]] if base else []
            if not argv:
                job.step("foundry:venv", label, "failed", "Python 3.12 is not installed (tick "
                                                          "Python and run Setup again)")
                return False
            res = r.run(argv, timeout=600)
            if not res.ok:
                job.step("foundry:venv", label, "failed", f"python -m venv failed: "
                                                          f"{_tail(res.out)}")
                return False
        r.run([py, "-m", "pip", "install", "-q", "--upgrade", "pip"], timeout=900)
        res = r.run([py, "-m", "pip", "install", "-q", "-e", L["app"] + "[client]"],
                    timeout=1800)
        if not res.ok:
            job.step("foundry:venv", label, "failed", f"pip install of Foundry failed: "
                                                      f"{_tail(res.out)}")
            return False
        job.step("foundry:venv", label, "ok", f"{L['venv']} (the coordinator runs from it)")
        return True

    def _step_game(self, job: Job, r, enr: dict, L: dict) -> bool:
        label = "Game checkout"
        game = L["game"]
        if r.exists(os.path.join(game, ".git")):
            job.step("foundry:game", label, "ok", f"already cloned in {game}")
            return True
        g = enr.get("game") or {}
        clone = g.get("clone_url") or ""
        if not clone:
            job.step("foundry:game", label, "failed",
                     "the router has no clone URL for this project: set workspace.clone_url on "
                     "the router (Automation -> Settings), then run Setup again")
            return False
        git = self._git(r)
        if not git:
            job.step("foundry:game", label, "failed", "Git is not installed")
            return False
        job.step("foundry:game", label, "running", f"cloning {clone}")
        repo = enr.get("repo") or {}
        env, pre = {}, []
        if "clone_ssh" not in repo:            # an older summary: the commands from the repo
            from .workstation import git_commands
            repo = {**repo, **git_commands(repo, "", g.get("push_url") or "")}
        if repo.get("clone_ssh"):
            env["GIT_SSH_COMMAND"] = repo["clone_ssh"]
        if repo.get("kind") == "https":
            pre = ["-c", "credential.helper=store"]
        # v0.181.379: another machine holds the whole history; an old file comes when it is read
        part = ["--filter=blob:none"] if g.get("recent_only") is True else []
        res = r.run([git, *pre, "clone", "-q", *part, "--branch", g.get("branch") or "main",
                     "--", clone, game], env=env, timeout=3600)
        if not res.ok:
            job.step("foundry:game", label, "failed",
                     f"cloning {clone} failed: {_tail(res.out)} (a private repo needs "
                     "workspace.repo_key_secret on the router)")
            return False
        if repo.get("core_ssh"):
            r.run([git, "-C", game, "config", "core.sshCommand", repo["core_ssh"]], timeout=60)
        if repo.get("kind") == "https":
            r.run([git, "-C", game, "config", "credential.helper", "store"], timeout=60)
        if repo.get("push_url"):
            r.run([git, "-C", game, "config", "remote.origin.pushurl", repo["push_url"]],
                  timeout=60)
        job.step("foundry:game", label, "ok", f"cloned into {game}")
        return True

    def _step_profile(self, job: Job, r, enr: dict, L: dict) -> bool:
        from . import workstation
        label = "Project settings"
        try:
            out = workstation.write_profile(enr, enr.get("root") or L["root"],
                                            str(self.cfg_path) if self.cfg_path else None)
        except (OSError, ValueError) as e:
            job.step("foundry:profile", label, "failed", f"project.toml / kilo.jsonc: {e}")
            return False
        for p in out.get("problems") or []:
            job.step("foundry:profile", label, "warning", p)
        w = out.get("written") or []
        job.step("foundry:profile", label, "ok",
                 ("written: " + ", ".join(w)) if w else "kept as they were")
        return True

    def _client_paths(self, ctx: Context, ids: list) -> None:
        """A component the client runs gets the path the provisioner put it at (Blender's
        zip lands in the tools folder, not on PATH), unless one is set already."""
        cfg = self._cfg()
        changed = False
        for cid in ids:
            c = ctx.m.components.get(cid)
            if not c or not c.client_component or c.client_component not in cfg["components"]:
                continue
            d = ctx.detect(cid, fresh=True)
            comp = cfg["components"][c.client_component]
            if d["state"] == "ok" and d.get("path") and "path" in comp and not comp.get("path"):
                if c.client_component == "rojo":
                    continue                     # rokit's shim on PATH is found by name
                comp["path"] = d["path"]
                changed = True
        if changed:
            config.save(cfg, self.cfg_path)
            self.mgr.reload(cfg)

    def _step_start(self, job: Job, enr: dict, ids: list, autostart: bool) -> bool:
        label = "Start the stack"
        job.step("foundry:start", label, "running", "switching on the coordinator and the "
                                                    "coding client")
        cfg = self._cfg()
        clients = enr.get("coding_clients") or ["kilo"]
        want = {"kilo": "kilo" in clients or "kilo" in ids,
                "opencode": "opencode" in clients,
                "coordinator": True, "supervisor": True}
        for n, on in want.items():
            if on:
                cfg["components"][n]["enabled"] = True
        try:
            config.save(cfg, self.cfg_path)
        except config.ConfigError as e:
            job.step("foundry:start", label, "failed", f"the settings do not validate: {e}")
            return False
        self.mgr.reload(cfg)
        for n, on in want.items():
            if on and n in self.mgr.procs:
                self.mgr.procs[n].want = True
        started = [n for n, on in want.items() if on]
        if autostart:
            try:
                from . import autostart as AS
                AS.enable()
                job.step("foundry:start", label, "ok", "the Foundry Client starts when you "
                                                       "sign in")
            except Exception as e:                               # noqa: BLE001
                job.step("foundry:start", label, "warning", f"start at sign-in: {e}")
        try:
            k = self.mgr.apply_kilo_config(enr.get("project") or "", False, False)
            if k.get("ok"):
                job.step("foundry:start", label, "ok", "Kilo's role rules written into "
                                                       "kilo.jsonc")
            else:
                job.step("foundry:start", label, "warning",
                         f"Kilo's role rules: {k.get('error')} (Status -> Apply role rules, "
                         "once the coordinator runs)")
        except Exception as e:                                   # noqa: BLE001
            job.step("foundry:start", label, "warning", f"Kilo's role rules: {e}")
        job.step("foundry:start", label, "ok", "running: " + ", ".join(started))
        return True

    # ---------------------------------------------------------------- doctor
    def doctor(self) -> dict:
        from . import doctor as D
        try:
            plat = D.platform_checks()
        except Exception as e:                                   # noqa: BLE001
            plat = {"ok": False, "facts": {}, "checks": [
                {"id": "platform", "label": "platform", "status": "fail",
                 "detail": f"{type(e).__name__}: {e}"}]}
        comps = self.components(fresh=True)
        bad = [c for c in comps["components"] if c["uses"] and c["state"] not in
               (*GOOD, "unsupported")]
        # one that is missing and that nothing of Foundry needs is named, and holds nothing up
        return {"ok": bool(plat.get("ok")) and not [c for c in bad if not c["without"]],
                "platform": plat,
                "components": comps["components"],
                "attention": [{"id": c["id"], "label": c["label"], "state": c["state"],
                               "detail": c["without"] or c["blocked"] or c["detail"],
                               "link": c.get("link", "")} for c in bad]}


# ------------------------------------------------------------------------------- helpers

def _strip_secrets(keep: dict) -> dict:
    """setup/enrolment.json keeps no secret: the keys went to the secret store, the game's
    deploy key to its key file, and the Studio slot's one-time code (and its expiry) is the
    slot's to use, never kept here: only the slot's name stays."""
    keep["keys"] = {}
    game = keep.get("game")
    if isinstance(game, dict):
        keep["game"] = {k: v for k, v in game.items() if k != "repo_key"}
    else:
        keep["game"] = {}
    studio = keep.get("studio")
    keep["studio"] = {k: v for k, v in (studio if isinstance(studio, dict) else {}).items()
                      if k == "slot"}
    rs = keep.get("release_sources")             # v0.181.361: not the LAN copy's read account
    if isinstance(rs, dict) and isinstance(rs.get("sources"), list):
        keep["release_sources"] = {**rs, "sources": [
            {k: v for k, v in s.items() if k not in ("read_user", "read_token")}
            for s in rs["sources"] if isinstance(s, dict)]}
    return keep


def _move_into_place(src: str, dst: str) -> None:
    """Rename the checked checkout to its folder (empty or not there). A virus scanner can hold
    a new file for a moment on Windows: a few tries."""
    for left in range(9, -1, -1):
        try:
            if os.path.isdir(dst):
                os.rmdir(dst)
            os.rename(src, dst)
            return
        except PermissionError as e:
            if not left:
                raise OSError(f"the checked release cannot be moved to {dst} (a program or a "
                              f"terminal uses that folder: close it and run Setup again): {e}") \
                    from None
            time.sleep(0.5)


def _tail(text: str, n: int = 3) -> str:
    return " ".join((text or "").strip().splitlines()[-n:])[:400]


def _public(enr: dict) -> dict:
    """The enrolment as the page may show it: no keys, no repo key, no secrets."""
    if not enr:
        return {}
    return {"machine": enr.get("machine"), "project": enr.get("project"),
            "router": enr.get("router"), "router_version": enr.get("router_version"),
            "coding_clients": enr.get("coding_clients") or [], "root": enr.get("root"),
            "studio_slot": (enr.get("studio") or {}).get("slot") or "",
            "recent_only": (enr.get("game") or {}).get("recent_only") is True,
            "enrolled_ts": enr.get("enrolled_ts")}


def _force(force, ids: list, action: str) -> list:
    """Remove anyway: only with an uninstall, only components that are in it."""
    if action != "uninstall" or not force:
        return []
    if isinstance(force, str):
        force = force.split(",")
    return [str(f).strip() for f in force if str(f).strip() in ids]


def _job_brief(d: Optional[dict]) -> Optional[dict]:
    if not d:
        return None
    return {k: d.get(k) for k in ("id", "kind", "action", "components", "state", "started_ts",
                                  "ended_ts", "summary")} | {
        "events": int(d.get("events_base") or 0) + len(d.get("events") or [])}


def _clients_from_cfg(cfg: dict) -> list:
    comps = cfg.get("components") or {}
    out = ["kilo"] if (comps.get("kilo") or {}).get("enabled", True) else []
    if (comps.get("opencode") or {}).get("enabled"):
        out.append("opencode")
    return out or ["kilo"]


def _peer_fingerprint(router: str) -> str:
    """The router certificate's SHA-256 (AB:CD:...), read without trusting it: the person
    compares it with Access -> Secrets -> Transport before anything is sent."""
    import hashlib
    import ssl
    import urllib.parse
    u = urllib.parse.urlsplit(router)
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        with socket.create_connection((u.hostname, u.port or 443), timeout=15) as s:
            with ctx.wrap_socket(s, server_hostname=u.hostname) as t:
                der = t.getpeercert(binary_form=True)
    except OSError as e:
        raise SetupError(502, f"cannot reach the router at {router} ({e})") from None
    h = hashlib.sha256(der).hexdigest().upper()
    return ":".join(h[i:i + 2] for i in range(0, len(h), 2))


# ------------------------------------------------------------------------------- routes

def register(app: FastAPI, svc: SetupService) -> None:
    def answer(fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except SetupError as e:
            return JSONResponse({"error": e.message, **e.extra}, status_code=e.status)

    async def body(request: Request) -> dict:
        try:
            b = await request.json()
        except ValueError:
            b = {}
        return b if isinstance(b, dict) else {}

    def ids_of(b: dict) -> list:
        v = b.get("components")
        return [str(x) for x in v] if isinstance(v, list) else []

    def force_of(b: dict) -> list:
        v = b.get("force")                    # Remove anyway: ids the operator ticked
        return [str(x) for x in v] if isinstance(v, list) else []

    @app.get("/api/setup")
    async def setup_status():
        return await run_in_threadpool(answer, svc.status)

    @app.post("/api/setup/enrol")
    async def setup_enrol(request: Request):
        b = await body(request)
        return await run_in_threadpool(answer, svc.enrol, str(b.get("router") or ""),
                                       str(b.get("code") or ""), str(b.get("fingerprint") or ""),
                                       str(b.get("root") or ""), b.get("anyway") is True)

    @app.post("/api/setup/apply")
    async def setup_apply(request: Request):
        b = await body(request)
        return await run_in_threadpool(answer, svc.start_setup, ids_of(b),
                                       b.get("autostart", True) is not False,
                                       b.get("specs_ok") is True, b.get("full_copy") is True,
                                       b.get("anyway") is True)

    @app.get("/api/setup/specs")
    async def setup_specs():
        return await run_in_threadpool(answer, svc.specs)

    @app.get("/api/setup/doctor")
    async def setup_doctor():
        return await run_in_threadpool(answer, svc.doctor)

    @app.get("/api/provision/components")
    async def prov_components(fresh: bool = False):
        return await run_in_threadpool(answer, svc.components, fresh)

    @app.post("/api/provision/plan")
    async def prov_plan(request: Request):
        b = await body(request)
        return await run_in_threadpool(answer, svc.plan, ids_of(b),
                                       str(b.get("action") or "install"), force_of(b))

    @app.post("/api/provision/apply")
    async def prov_apply(request: Request):
        b = await body(request)
        return await run_in_threadpool(answer, svc.start_components, ids_of(b),
                                       str(b.get("action") or "install"), force_of(b))

    @app.get("/api/provision/job")
    def prov_job(offset: int = 0):
        return svc.job_view(offset)

    @app.post("/api/provision/job/cancel")
    def prov_cancel():
        return answer(svc.cancel)
