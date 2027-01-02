"""Local API + settings page on 127.0.0.1 only. Every /api call needs the per-install
token (header X-Client-Token); the tray opens the page with the token in the URL
fragment, which never reaches the server or a log. Host-header check against DNS
rebinding. Secrets are write-only."""
from __future__ import annotations

import asyncio
import json
import os
import secrets as _rnd
import threading
from importlib import resources
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse

from . import __version__, autostart, config, doctor, secrets
from .config import COMPONENTS
from .manager import Manager

HOSTS = ("127.0.0.1", "localhost")


def token_path() -> Path:
    return config.config_dir() / "api.token"


def load_token() -> str:
    p = token_path()
    if p.is_file():
        t = p.read_text(encoding="utf-8").strip()
        if len(t) >= 32:
            return t
    p.parent.mkdir(parents=True, exist_ok=True)
    t = _rnd.token_urlsafe(32)
    p.unlink(missing_ok=True)                     # never into a file made with other rights
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(t)
    return t


def is_loopback(addr: str) -> bool:
    a = str(addr or "").strip().lower()
    if a.startswith("::ffff:"):
        a = a[7:]
    return a == "::1" or a == "localhost" or a.startswith("127.")


READ_OUT = 32 * 1024 * 1024
READ_OUT_S = 10.0


async def read_out(request: Request) -> None:
    """Take in the rest of a request that is refused. Closing the connection on a body still on its
    way resets it, and the caller then sees "unreachable" in place of the refusal."""
    async def rest():
        n = 0
        async for part in request.stream():
            n += len(part)
            if n > READ_OUT:
                return
    try:
        await asyncio.wait_for(rest(), READ_OUT_S)
    except Exception:                                            # noqa: BLE001 (the caller is gone)
        pass


def create_app(mgr: Manager, token: str, cfg_path: Optional[Path] = None,
               lane=None, lane_token: str = "", bind: str = "127.0.0.1",
               setup=None) -> FastAPI:
    """`lane` (a lane.LaneHost) + `lane_token`: this machine holds lanes for a coordinator
    elsewhere (Distributed Foundry phase b). The /api/lane routes then answer, to the LANE
    token only; the client token never opens them and the lane token opens nothing else.

    `bind`: the address the server listens on. A slot's container binds 0.0.0.0 so docker can
    publish the lane port on the slot host's 127.0.0.1; then only the /api/lane routes answer
    a caller that is not on this machine's loopback (the tunnel arrives through docker's
    bridge), and the settings page and every other route refuse it. Bound to loopback (the
    workstation, the tray) nothing changes."""
    app = FastAPI(title="Foundry Client", docs_url=None, redoc_url=None, openapi_url=None)
    lock = threading.Lock()
    open_bind = not is_loopback(bind)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        r = refusal(request)
        if r is None:
            return await call_next(request)
        await read_out(request)
        return r

    def refusal(request: Request):
        host = (request.headers.get("host") or "").split(":")[0]
        if host not in HOSTS:
            return JSONResponse({"error": "local access only"}, status_code=403)
        lane_path = request.url.path.startswith("/api/lane/")
        if open_bind and not lane_path:
            peer = request.client.host if request.client else ""
            if not is_loopback(peer):
                return JSONResponse({"error": "local access only (this address answers lane "
                                              "calls only)"}, status_code=403)
        if lane_path:
            if lane is None or not lane_token:
                return JSONResponse({"error": "this machine holds no lanes ([lane] is off)"},
                                    status_code=404)
            if not _rnd.compare_digest(request.headers.get("x-lane-token", ""), lane_token):
                return JSONResponse({"error": "missing or wrong lane token"}, status_code=401)
            return None
        if request.url.path.startswith("/api/"):
            if not _rnd.compare_digest(request.headers.get("x-client-token", ""), token):
                return JSONResponse({"error": "missing or wrong client token"}, status_code=401)
        return None

    if lane is not None:
        _lane_routes(app, mgr, lane)

    @app.get("/", response_class=HTMLResponse)
    def page():
        return resources.files("foundry_client").joinpath("static/client.html").read_text("utf-8")

    # v0.181.301: the shared Foundry look (a copy of the router's /ui/forge.css, kept
    # identical by a test), served here so the page works with no router and no internet
    @app.get("/forge.css")
    def forge_css():
        from fastapi.responses import Response
        css = resources.files("foundry_client").joinpath("static/forge.css").read_text("utf-8")
        return Response(css, media_type="text/css", headers={"cache-control": "no-cache"})

    @app.get("/api/status")
    def status():
        from . import mcp_relay as _mcp_relay
        return {**mgr.status(), "version": __version__,
                "backend_url": mgr.cfg["client"]["backend_url"],
                "mcp_relay": _mcp_relay.status(mgr),
                "resources": getattr(getattr(mgr, "resources", None), "last", {}) or {}}

    @app.get("/api/mcp")
    def mcp(fresh: bool = False):
        """MCP servers Kilo can see here and the service registry (what the heartbeat reports)."""
        return mgr.mcp_status(max_age=0 if fresh else 30.0)

    @app.post("/api/components/{name}/{verb}")
    def control(name: str, verb: str, force: bool = False):
        if name not in COMPONENTS or name not in mgr.procs:
            raise HTTPException(404, f"no component {name!r}")
        if verb == "start":
            return mgr.start(name)
        if verb == "stop":
            return mgr.stop(name)
        if verb == "restart":
            return mgr.restart(name, force=force)
        if verb == "cancel-restart":
            return mgr.cancel_restart(name)
        raise HTTPException(404, f"unknown action {verb!r}")

    @app.post("/api/alerts/{key}/dismiss")
    def dismiss(key: str):
        return {"dismissed": mgr.dismiss_alert(key)}

    @app.post("/api/studio/reopen")
    async def studio_reopen(request: Request):
        """Start a Studio auto-reopen job (studio.py): {task?, dry_run?}. The job runs in
        the background; GET /api/studio/jobs/<id> reports it."""
        try:
            body = await request.json()
        except ValueError:
            body = {}
        body = body if isinstance(body, dict) else {}
        return mgr.studio.start(task=str(body.get("task") or ""),
                                dry_run=bool(body.get("dry_run")))

    @app.get("/api/studio/jobs/{jid}")
    def studio_job(jid: str):
        j = mgr.studio.get(jid)
        return j if j else JSONResponse({"error": f"no job {jid}"}, status_code=404)

    @app.get("/api/studio/settings")
    def studio_settings():
        return mgr.studio.settings()

    @app.get("/api/observation")
    def observation():
        return mgr.observation()

    @app.get("/api/doctor")
    def run_doctor():
        return doctor.run(mgr)

    @app.get("/api/specs")
    def machine_specs(fresh: bool = False):
        """This machine against the router's recommended specs (v0.181.312): the saved result,
        or with fresh=true the check again (`foundry-client status`)."""
        from . import specs
        if not fresh:
            return specs.load()
        relay = getattr(mgr, "relay", None)
        if relay:
            return relay.measure_specs()
        th = {}
        deploy = str((mgr.cfg.get("workspace") or {}).get("deploy") or "")
        return specs.recheck(th, str(mgr.cfg["client"].get("backend_url") or ""),
                             root=os.path.dirname(deploy.rstrip("/\\")) if deploy else "")

    @app.get("/api/doctor/platform")
    def run_platform_doctor():
        """The Doctor tab's Platform check: `doctor --platform` (this machine's system and the
        tools a workstation or a slot needs), read-only."""
        return doctor.platform_checks()

    @app.post("/api/router-link/check")
    def check_link():
        return mgr.link.poll()

    @app.post("/api/update/check")
    def check_update():
        return mgr.update.poll()

    # v0.181.257 (Victor: "build this update feature in to the client, so it can update on
    # demand / autoupdate"): selfupdate.Updater moves the deploy checkout to a release at a
    # gap it makes, restarts the coordinator and then this client
    @app.get("/api/update")
    def update_status():
        return mgr.updater.status()

    @app.post("/api/update/apply")
    async def update_apply(request: Request):
        try:
            body = await request.json()
        except ValueError:
            body = {}
        out = mgr.updater.start(str((body or {}).get("tag") or ""))
        return JSONResponse(out, status_code=409) if out.get("error") else out

    # v0.181.432: back to the release before the installed one (goback.py). {tag} is the one the
    # page asked with; only the button sends this
    @app.post("/api/update/back")
    async def update_back(request: Request):
        try:
            body = await request.json()
        except ValueError:
            body = {}
        tag = body.get("tag") if isinstance(body, dict) else None
        if not isinstance(tag, str) or not tag.strip():
            return JSONResponse({"error": "name the release to go back to: {\"tag\": \"v...\"}"}, status_code=400)
        out = mgr.updater.back(tag)
        return JSONResponse(out, status_code=409) if out.get("error") else out

    @app.post("/api/update/cancel")
    def update_cancel():
        out = mgr.updater.cancel()
        return JSONResponse(out, status_code=409) if out.get("error") else out

    @app.post("/api/client/restart")
    def restart_client():
        """2026-10-28 (Victor: "why can't we have a restart option from the client"): start a
        fresh client that waits for this one's port to free, then exit WITHOUT stopping the
        components; the new client adopts the running Kilo, coordinator, Rojo and Blender,
        so no session is interrupted. Picks up new client code and settings."""
        from . import selfrestart
        try:
            pid = selfrestart.restart(mgr)
        except Exception as e:                                    # noqa: BLE001
            return JSONResponse({"error": f"could not start a new client: {e}"}, status_code=500)
        return {"ok": True, "successor_pid": pid,
                "note": "the client restarts in a few seconds; components keep running"}

    @app.post("/api/kilo-config/apply")
    async def kilo_config_apply(request: Request):
        try:
            body = await request.json()
        except ValueError:
            body = {}
        res = await run_in_threadpool(
            mgr.apply_kilo_config, str((body or {}).get("project") or ""),
            bool((body or {}).get("dry_run")), bool((body or {}).get("reload", True)))
        return JSONResponse(res, status_code=200 if res.get("ok") else 400)

    @app.get("/api/owner-agent")
    async def owner_agent_get(request: Request):
        """v0.181.383: is the Owner agent in this user's Kilo and OpenCode config?"""
        q = request.query_params
        return await run_in_threadpool(mgr.owner_agent, "status", None,
                                       str(q.get("router") or ""), str(q.get("path") or ""))

    @app.post("/api/owner-agent")
    async def owner_agent_post(request: Request):
        """Preview, write or remove it. A write or a remove keeps a backup of each file."""
        try:
            body = await request.json()
        except ValueError:
            body = {}
        body = body if isinstance(body, dict) else {}
        action = str(body.get("action") or "")
        if action not in ("preview", "write", "remove"):
            return JSONResponse({"ok": False, "error": "action must be preview, write or remove"},
                                status_code=400)
        kinds = [k for k in ("kilo", "opencode") if body.get(k) is True]
        res = await run_in_threadpool(
            mgr.owner_agent, "write" if action == "preview" else action, kinds,
            str(body.get("router") or ""), str(body.get("path") or ""),
            action == "preview" or body.get("dry_run") is True)
        return JSONResponse(res, status_code=200 if res.get("ok") else 400)

    def _rev() -> str:
        import hashlib
        return hashlib.sha256(json.dumps(mgr.cfg, sort_keys=True, default=str)
                              .encode()).hexdigest()[:16]

    @app.get("/api/settings")
    def get_settings():
        # defaults: the page shows each control's default beside it (v0.181.295)
        return {"settings": mgr.cfg, "path": str(cfg_path or config.config_path()),
                "problems": config.validate(mgr.cfg), "rev": _rev(),
                "defaults": config.DEFAULTS}

    @app.put("/api/settings")
    async def put_settings(request: Request):
        """The body is merged onto the CURRENT settings, so a partial document changes only
        what it names. (A full document, as the settings page sends, replaces every value in it.)"""
        body = await request.json()
        incoming = body.get("settings") or {}
        # 2026-10-28: a Settings page left open saved its stale copy over newer settings
        # (Blender switched back off). A page that names the revision it loaded must match.
        rev = body.get("rev")
        if rev and rev != _rev():                  # a quick answer; checked again under the lock
            return _stale()
        if isinstance(incoming, dict):
            config.migrate(incoming)               # an old page may still send a retired table
        return await run_in_threadpool(_save_settings, incoming, rev)

    def _stale():
        return JSONResponse({"error": "the settings changed since this page was opened; "
                                      "reload the page and save again",
                             "stale": True}, status_code=409)

    def _save_settings(incoming: dict, rev: Optional[str] = None):
        if not isinstance(incoming, dict):
            return JSONResponse({"error": "settings must be a table (a JSON object)"},
                                status_code=400)
        started: list = []          # components this save started
        left_stopped: list = []     # enabled components this save left stopped
        with lock:
            # v0.181.350: the page's revision is checked again here: a save waiting for the
            # lock (set-rojo-project) may commit between the quick check and this one.
            if rev and rev != _rev():
                return _stale()
            # v0.181.350: the check, the merge and what was enabled before are read under the
            # settings lock with the save, so two saves cannot undo each other.
            # Types and ranges of what was sent first (a bad value is named, nothing is
            # saved), then the merged result as a whole.
            problems = config.check_input(incoming)
            new = config.merge_settings(mgr.cfg, incoming) if not problems else None
            if new is not None and hasattr(mgr, "place_from_disk"):
                # v0.181.354 (D62, B-06 fix): the Studio place keys as client.toml holds them
                # now (account-setup -PlaceOnly writes them behind the running client), unless
                # this save changes them (names one with a value other than memory's)
                mgr.place_from_disk(new, incoming, cfg_path)
            if new is not None and hasattr(mgr, "router_from_disk"):
                mgr.router_from_disk(new, incoming, cfg_path)
            problems = problems or config.validate(new)
            if problems:
                return JSONResponse({"error": "; ".join(problems), "problems": problems},
                                    status_code=400)
            relay_was = (mgr.cfg.get("client") or {}).get("relay_enabled", True) is not False
            enabled_was = {n: bool(((mgr.cfg.get("components") or {}).get(n) or {})
                                   .get("enabled")) for n in COMPONENTS}
            config.save(new, cfg_path)
            mgr.reload(new)
            # the router relay follows client.relay_enabled at once: off stops it, on (after
            # off) starts it when the client's run loop is there to own it
            from . import relay as _relay
            _relay.follow_setting(mgr, new, was_on=relay_was)

            def is_on(n):
                return bool(((new.get("components") or {}).get(n) or {}).get("enabled"))
            # only a component this save switches on starts, with the enabled components it
            # waits for (`after`, also theirs): the manager waits only for a dependency it
            # wants, so without them it would start alone. One enabled before and stopped (by
            # hand, or by a reseed: Rojo) stays stopped on an unrelated save.
            to_start: set = set()

            def add(n):
                if n in to_start or n not in mgr.procs:
                    return
                to_start.add(n)
                for d in mgr.procs[n].spec.after:
                    if is_on(d):
                        add(d)
            for n in COMPONENTS:
                if is_on(n) and not enabled_was[n]:
                    add(n)
            for n in mgr.order():                     # dependencies first
                if n not in COMPONENTS:
                    continue
                pr = mgr.procs[n]
                if not is_on(n):
                    if pr.want:
                        mgr.stop(n)
                elif not pr.want:
                    if n in to_start:
                        pr.want = True
                        started.append(n)
                    else:
                        left_stopped.append(n)
        # v0.181.344 (D58): the Studio MCP relay follows studio.mcp_relay at once (outside the
        # settings lock: making its file private runs icacls; its own lock orders the starts)
        from . import mcp_relay as _mcp_relay
        relay = _mcp_relay.follow_setting(mgr)         # the settings as they are now (mgr.cfg)
        note = "saved; running components use the new settings after their next restart"
        if started:
            note += "; started " + _and(started)
        if left_stopped:
            one = len(left_stopped) == 1
            note += (f"; {_and(left_stopped)} {'is' if one else 'are'} stopped: start "
                     f"{'it' if one else 'them'} on Status")
        if relay == "failed":
            note += ("; the Studio MCP relay did not start: " + (getattr(mgr, "mcp_relay_error", "")
                     or "unknown") + " (tried again every 30 s while it is on)")
        return {"ok": True, "note": note, "started": started, "left_stopped": left_stopped,
                "mcp_relay": _mcp_relay.status(mgr)}

    def _and(names: list) -> str:
        return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]

    @app.get("/api/secrets")
    def get_secrets():
        from . import router_watch
        names = {s for c in mgr.cfg["components"].values() for s in c.get("secrets") or []}
        have = secrets.status(names)
        if secrets.store_in_use() != "keyring":        # that one is never kept in a file
            have.pop(router_watch.PASSWORD, None)
        return {"secrets": have, "help": secrets.KNOWN,
                "store": secrets.store_in_use(),
                "file": secrets.secrets_file() if secrets.store_in_use() == "file" else ""}

    @app.put("/api/secrets/{name}")
    async def put_secret(name: str, request: Request):
        body = await request.json()
        from . import router_watch
        try:
            if name == router_watch.PASSWORD:      # only in the system's credential store
                # (in a thread: it waits while an alert is being sent)
                await asyncio.to_thread(mgr.router_watch.set_password, str(body.get("value") or ""))
            else:
                secrets.set_secret(name, str(body.get("value") or ""))
        except (ValueError, RuntimeError) as e:
            raise HTTPException(400, str(e)) from None
        return {"ok": True, "set": bool(body.get("value"))}

    @app.get("/api/router-down")
    def router_down():
        return mgr.router_watch.view()

    @app.post("/api/router-down/test")
    def router_down_test():
        return {"ways": mgr.router_watch.test()}

    @app.post("/api/secrets/import-legacy")
    def import_legacy():
        done = secrets.migrate_legacy(config.expand(mgr.cfg["client"]["state_dir"]))
        return {"imported": done}

    @app.get("/api/logs/{name}")
    def logs(name: str, lines: int = 200):
        if name not in COMPONENTS:
            raise HTTPException(404, f"no component {name!r}")
        return {"name": name, "text": mgr.tail(name, max(10, min(2000, lines)))}

    @app.get("/api/autostart")
    def get_autostart():
        # `enabled` is the sign-in entry this page toggles; `mode` also covers the
        # boot task (install-autostart --at-boot, CLI only: it needs a password prompt)
        m = autostart.mode()
        return {"enabled": autostart.is_enabled(), "mode": m,
                "mode_text": autostart.MODE_TEXT.get(m, "")}

    @app.post("/api/autostart")
    async def set_autostart(request: Request):
        body = await request.json()
        (autostart.enable if body.get("enabled") else autostart.disable)()
        return {"enabled": autostart.is_enabled()}

    # v0.181.300: the Setup wizard and the Components tab (the workstation's GUI installer).
    # `setup`: a setup_api.SetupService (tests pass one with a fake runner)
    from . import setup_api
    app.state.setup = setup or setup_api.SetupService(mgr, cfg_path)
    setup_api.register(app, app.state.setup)

    return app


def _lane_routes(app: FastAPI, mgr, lane) -> None:
    """The lane agent's routes (foundry_client/lane.py; the guard checked the lane token)."""
    from .lane import LaneError

    async def body_of(request: Request) -> dict:
        try:
            b = await request.json()
        except ValueError:
            b = {}
        return b if isinstance(b, dict) else {}

    def answer(fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except LaneError as e:
            return JSONResponse({"error": str(e)}, status_code=e.status)

    def comps() -> dict:
        try:
            return {c["name"]: {"state": c.get("state"), "healthy": c.get("healthy")}
                    for c in mgr.status()["components"] if c["name"] in ("kilo", "opencode")}
        except Exception:                                         # noqa: BLE001
            return {}

    @app.get("/api/lane/health")
    def lane_health():
        return answer(lane.health, comps())

    @app.post("/api/lane/git")
    async def lane_git(request: Request):
        b = await body_of(request)
        return await run_in_threadpool(answer, lane.git, b.get("project"), b.get("lane"),
                                       b.get("argv"), b.get("timeout") or 300, b.get("env"),
                                       b.get("input"))

    @app.post("/api/lane/read")
    async def lane_read(request: Request):
        b = await body_of(request)
        return await run_in_threadpool(answer, lane.read, b.get("project"), b.get("lane"),
                                       b.get("path"), b.get("max_bytes"), b.get("offset") or 0)

    @app.post("/api/lane/stat")
    async def lane_stat(request: Request):
        b = await body_of(request)
        return await run_in_threadpool(answer, lane.stat, b.get("project"), b.get("lane"),
                                       b.get("paths"))

    @app.post("/api/lane/write")
    async def lane_write(request: Request):
        b = await body_of(request)
        return await run_in_threadpool(answer, lane.write, b.get("project"), b.get("lane"),
                                       b.get("path"), b.get("data"), b.get("delete") is True)

    @app.post("/api/lane/run")
    async def lane_run(request: Request):
        b = await body_of(request)
        return answer(lane.start_job, b.get("project"), b.get("lane"), str(b.get("job") or ""),
                      b.get("args") if isinstance(b.get("args"), dict) else {})

    @app.get("/api/lane/run/{rid}")
    def lane_run_status(rid: str, offset: int = 0):
        return answer(lane.run_status, rid, offset)

    @app.post("/api/lane/run_status")
    async def lane_run_status_post(request: Request):
        """The same as GET /api/lane/run/<id>, for callers that only POST (RemoteWorkspace's
        LaneAgent): {id, offset}."""
        b = await body_of(request)
        return answer(lane.run_status, str(b.get("id") or ""), int(b.get("offset") or 0))

    @app.post("/api/lane/run/{rid}/cancel")
    def lane_run_cancel(rid: str):
        return answer(lane.cancel, rid)
