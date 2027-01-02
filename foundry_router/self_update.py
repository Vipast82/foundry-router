"""The router updates itself from its own page (v0.181.404, docs/ROUTER_UPDATE.md).

The router runs in Docker and cannot replace itself, so a helper on its machine does the work
(install/router-update.sh). This part looks for a newer signed release, shows it with its notes,
says what an update would interrupt, takes the click, and tells how it goes. All it can hand to
the helper is a version number (update_box.py); the helper checks the release for itself.

Who may start one, switch "install by itself" on or set its time: who proves to be the owner, as
for ending a usage stop (usage_stop.the_owner). No key alone, session, Lead or chat can, and while
the page is open to everybody nobody can from here: then the page shows the command.

By itself only while that switch is on: in a gap within two hours of the set time, with room for the copy,
with no provider stopped, on a protected page, and never the same release twice.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import shutil
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from . import update_box as box

log = logging.getLogger(__name__)
router = APIRouter()

KV = "self_update"
A = "/admin/api/update"
LOOK_AGAIN_S = 60                  # "Check now" at most once a minute
NOTES_CAP = 40_000
BEAT_S = 600                       # the helper reports every two minutes
FETCH_S = 90                       # so long the helper may take to fetch a request
WINDOW_S = 2 * 3600                # after the set time
GAP_LOOKS = 3                      # so many looks in a row (15 s each) with nothing under way
GAP_WAIT_S = 24 * 3600             # "wait for a gap" gives up after a day
BUILD_ROOM = 4 << 30               # Docker's disk: the image and its build
RUNNING = ("IMPLEMENTING", "VERIFYING", "REVIEWING", "CLOSING")   # foundry_coordinator's active states
COMMAND = "bash install/router-update.sh "
ALERT = "router_update"


def _ver(v: Any) -> Optional[tuple]:
    m = re.fullmatch(r"v?(\d{1,6})\.(\d{1,6})\.(\d{1,6})", str(v or ""))
    return tuple(int(x) for x in m.groups()) if m else None


def here() -> str:
    from . import __version__
    return __version__


def newer(v: Any) -> bool:
    a, b = _ver(v), _ver(here())
    return bool(a and b and a > b)


def _data():
    from .config import data_dir
    return data_dir()


# --------------------------------------------------------------------------- what is kept

def kept(svc) -> dict:
    try:
        v = json.loads(svc.db.reader().kv_get(KV) or "{}")
    except ValueError:
        v = {}
    return v if isinstance(v, dict) else {}


def _keep(svc, **kw) -> dict:
    v = {**kept(svc), **kw}
    v = {k: x for k, x in v.items() if x is not None}
    svc.db.kv_set(KV, json.dumps(v))
    return v


# --------------------------------------------------------------------------- the newest release

def newest() -> dict:
    """GitHub's newest release, with whether its list is signed by the release key. Raises
    release_copy.CopyError. Nothing about this router is sent."""
    from . import release_copy as RC
    from . import release_source as RS
    st, data = RC._gh_json(f"/repos/{RS.DEFAULT_GITHUB_REPO}/releases/latest")
    if st != 200:
        raise RC._gh_refused(st, "the newest release")
    tag = str((data or {}).get("tag_name") or "") if isinstance(data, dict) else ""
    if not _ver(tag) or not tag.startswith("v"):
        raise RC.CopyError("GitHub's newest release has no version number", "github")
    rel = RC._release_of(data, tag)
    urls = {a["name"]: a["url"] for a in rel["assets"]}
    signed, why = False, "its signed list is not there yet"
    if "SHA256SUMS" in urls and "SHA256SUMS.sig" in urls:
        (s1, sums), (s2, sig) = (RC._gh_bytes(urls[n]) for n in ("SHA256SUMS", "SHA256SUMS.sig"))
        if s1 == 200 and s2 == 200:
            v = RC._verify_sig(sums, sig, tag[1:])
            signed, why = v["sig"] == "valid", v["sig_reason"]
    return {"version": tag[1:], "name": rel["name"], "at": rel["published_at"], "url": rel["html_url"],
            "notes": str(data.get("body") or "")[:NOTES_CAP], "signed": signed, "why": why[:300]}


def look(svc) -> dict:
    now = time.time()
    try:
        got, error = newest(), ""
    except Exception as e:                                       # noqa: BLE001
        got, error = None, f"{e}"[:300] if type(e).__name__ == "CopyError" else type(e).__name__
        log.info("no answer about newer releases: %s", error)
    if got and not got["signed"] and available(svc):
        got = None                       # the one after it is still being signed: this one stays
    k = _keep(svc, looked=now, error=error, **({"newest": got} if got else {}))
    return k


def available(svc) -> dict:
    """The newer signed release ({} = none)."""
    n = kept(svc).get("newest") or {}
    return n if newer(n.get("version")) and n.get("signed") else {}


# --------------------------------------------------------------------------- what is going on

def helper() -> dict:
    """What the helper on the router's machine said last. It is only shown, never relied on."""
    s = box.status(_data())
    beat = s.get("beat") if isinstance(s.get("beat"), (int, float)) else 0
    last = s.get("last") if isinstance(s.get("last"), dict) else {}
    facts = s.get("facts") if isinstance(s.get("facts"), dict) else {}
    # (`router-update.sh now` reports too, also where no service waits for a request)
    return {"there": time.time() - beat < BEAT_S and s.get("service") is not False, "beat": beat or None, "facts": facts, "last": last,
            "stuck": str(s.get("stuck") or "")[:2000]}


def under_way(h: Optional[dict] = None) -> bool:
    last = (h or helper())["last"]
    at = last.get("at") if isinstance(last.get("at"), (int, float)) else 0
    return last.get("state") == "working" and time.time() - at < 3 * 3600


def asked_for(k: dict, h: dict) -> bool:
    """Asked for, and the helper has not said a word about it yet: it fetches the request within
    seconds and reports its first step some seconds later."""
    a = k.get("asked") or {}
    return bool(a) and h["last"].get("id") != a.get("id") and 0 <= time.time() - float(a.get("at") or 0) < FETCH_S * 2


def busy(svc) -> dict:
    """What a restart would interrupt."""
    out: dict = {"calls": [], "sprints": [], "other": []}
    try:
        out["calls"] = [{"model": c["model"], "count": c["count"], "seconds": c["seconds"]}
                        for c in svc.pool.active_calls()][:20]
    except Exception:                                            # noqa: BLE001
        pass
    try:
        q = ",".join("?" * len(RUNNING))
        out["sprints"] = [{"project": r["project_id"], "id": r["task_id"], "state": r["state"]}
                          for r in svc.db.reader().query(
                              f"SELECT project_id, task_id, state FROM work_tasks WHERE state IN ({q}) "
                              "AND updated_ts >= ? ORDER BY updated_ts DESC LIMIT 20",
                              (*RUNNING, time.time() - 6 * 3600))]
    except Exception:                                            # noqa: BLE001
        log.warning("the running sprints were not read", exc_info=True)
    from . import backup, release_copy, training_lock
    who = training_lock.holder()
    if who and who != "rewrite":         # older archive files: it ends after the one in hand, see _start
        out["other"].append(f"the training data is being written ({who})")
    if release_copy.running():
        out["other"].append("a release is being copied to the git server")
    if backup.under_way():
        out["other"].append("a backup is being made")
    return out


def is_gap(b: dict) -> bool:
    return not (b["calls"] or b["sprints"] or b["other"])


def room(svc, facts: dict) -> dict:
    """How much the copy needs and what is free where it goes, in bytes."""
    from . import update_copy
    p = update_copy.plan(_data(), svc.config_store.path.parent)
    free = facts.get("free_kb")
    free = int(free) * 1024 if isinstance(free, (int, float)) and free > 0 else \
        shutil.disk_usage(_data()).free
    kept_kb = facts.get("keep_kb")                   # the copy of the last update, which makes way for the new one
    free += int(kept_kb) * 1024 if isinstance(kept_kb, (int, float)) and kept_kb > 0 else 0
    need = p["need"] + p["spare"]
    d = facts.get("docker_free_kb")
    d = int(d) * 1024 if isinstance(d, (int, float)) and d > 0 else None
    return {"need": need, "free": free, "missing": max(0, need - free), "copy": p["need"],
            "holds": [f["name"] for f in p["files"]] + ["the settings"], "left_out": p["left_out"],
            "docker_free": d, "docker_missing": max(0, BUILD_ROOM - d) if d is not None else 0}


def blocked(svc, h: dict, r: dict) -> dict:
    """Why no update can start ({} = one can): {code, text}. The owner's proof is asked later."""
    if h["stuck"]:
        return {"code": "stuck", "text": h["stuck"]}
    if asked_for(kept(svc), h):
        return {"code": "under_way", "text": "an update was asked for already"}
    if not h["there"]:
        return {"code": "no_helper", "text": (
            "the update helper on the router's machine does not answer" if h["beat"] else
            "the update helper is not set up on the router's machine yet") + ": see the command below"}
    if h["facts"].get("blocked"):
        return {"code": "blocked", "text": str(h["facts"]["blocked"])[:600]}
    if under_way(h):
        return {"code": "under_way", "text": "an update is under way"}
    if r["missing"]:
        return {"code": "no_room", "text": (
            f"there is no room for the copy that an update starts with: {_gb(r['need'])} are needed and "
            f"{_gb(r['free'])} are free, so {_gb(r['missing'])} are missing. Shrink the database on "
            "Logs -> Storage, or make room on the router's machine")}
    if r["docker_missing"]:
        return {"code": "no_room", "text": (
            f"Docker's disk on the router's machine has {_gb(r['docker_free'])} free, and building the new "
            f"version needs {_gb(BUILD_ROOM)}")}
    return {}


def _gb(n: float) -> str:
    return f"{n / (1 << 30):.1f} GB"


# --------------------------------------------------------------------------- starting one

class UpdateError(Exception):
    def __init__(self, text: str, code: str, status: int = 409, **more):
        super().__init__(text)
        self.code, self.status, self.more = code, status, more


_starting = threading.Lock()


def start(svc, who: str, version: str, when: str = "now", anyway: bool = False, auto: bool = False) -> dict:
    """Leave the request for the helper (when="now"), or note that it waits for a gap."""
    with _starting:                      # (two browsers, or a click while the clock starts one)
        return _start(svc, who, version, when, anyway, auto)


def _start(svc, who: str, version: str, when: str, anyway: bool, auto: bool) -> dict:
    a = available(svc)
    if not a or a["version"] != version:
        raise UpdateError(f"v{version} is not the newer signed release that this router knows of: check again",
                          "not_available")
    h = helper()
    why = blocked(svc, h, room(svc, h["facts"]))
    if why:
        raise UpdateError(why["text"], why["code"])
    if box.waiting(_data()):
        raise UpdateError("an update was asked for already", "under_way")
    if when == "gap":
        svc.db.log_event("info", "self_update", f"v{version} is installed in the next gap ({who})")
        return _keep(svc, gap={"version": version, "by": who, "at": time.time()}, asked=None)
    b = busy(svc)
    if not is_gap(b) and not anyway:
        raise UpdateError("something is running that the restart would interrupt", "busy", busy=b)
    from . import archive_rewrite
    archive_rewrite.stop("an update of the router began")
    nonce = secrets.token_hex(16)
    out = _keep(svc, gap=None, asked={"version": version, "by": who, "at": time.time(), "id": nonce,
                                      "auto": auto, "from": here()})
    box.ask(_data(), version, nonce)
    svc.db.log_event("warning", "self_update", f"the update to v{version} was started ({who})")
    return out


def cancel(svc) -> dict:
    """End the waiting for a gap. An update that the helper has begun goes on to its end."""
    if box.waiting(_data()):
        box.withdraw(_data())
        return _keep(svc, gap=None, asked=None)
    return _keep(svc, gap=None)


# --------------------------------------------------------------------------- by the clock

_gap = {"n": 0}


def in_window(at: str, now: float) -> bool:
    """Within two hours after the set time of day, by the router's own clock."""
    h, m = (int(x) for x in at.split(":"))
    t = datetime.fromtimestamp(now)
    return (t.hour * 3600 + t.minute * 60 + t.second - h * 3600 - m * 60) % 86400 < WINDOW_S


def _window(at: str, now: float) -> str:
    """The day on which this window began (it may go over midnight)."""
    h, m = (int(x) for x in at.split(":"))
    t = datetime.fromtimestamp(now)
    return (t - timedelta(days=(t.hour, t.minute) < (h, m))).strftime("%Y-%m-%d ") + at


def _held(svc, w: dict) -> str:
    """Claude or ChatGPT, when one was stopped after this was asked for: a person looks first."""
    from .usage_stop import PROVIDERS
    return " and ".join(PROVIDERS[s["provider"]] for s in svc.usage_guard.stops()
                        if float(s.get("since") or 0) > float(w.get("at") or 0))


def tick(svc, now: Optional[float] = None) -> str:
    """Every 15 seconds: look for a release when it is time, tell a result, and start what waits
    for a gap. Returns what it did (for the tests)."""
    now = now or time.time()
    c = svc.config_store.config.updates
    k = kept(svc)
    told = _tell(svc, k)
    k = kept(svc) if told else k
    since = now - float(k.get("looked") or 0)            # (less than 0: the clock was set back)
    if (c.check or c.auto) and not 0 <= since < (min(c.check_hours, 1) if k.get("error") else c.check_hours) * 3600:
        k = look(svc)
        _announce(svc)
    w = k.get("gap") or {}
    auto = not w and _auto_wanted(svc, c, k, now)
    if not w and not auto:
        _gap["n"] = 0
        return told
    if w and not newer(w.get("version")):
        _keep(svc, gap=None)                             # it was updated by hand meanwhile
        return told
    if w and (available(svc).get("version") or w["version"]) != w["version"]:
        _keep(svc, gap=None)
        _alert(svc, "waited", "warning", f"v{w['version']} was not installed",
               f"v{available(svc)['version']} came out while it waited for a gap. Look at it on the page and start it there.")
        return "newer one"
    if w and now - float(w.get("at") or 0) > GAP_WAIT_S:
        _keep(svc, gap=None)
        _alert(svc, "waited", "warning", f"v{w.get('version')} was not installed",
               (f"{_held(svc, w)} was stopped meanwhile, so it waited a day in vain." if _held(svc, w)
                else "There was no gap within a day.") + " Start it from the page when it suits you.")
        return "gave up"
    if w and _held(svc, w):
        _gap["n"] = 0
        return "waits"
    _gap["n"] = _gap["n"] + 1 if is_gap(busy(svc)) else 0
    if _gap["n"] < GAP_LOOKS:
        return "waits"
    _gap["n"] = 0
    v = w.get("version") or available(svc).get("version") or ""
    try:
        start(svc, w.get("by") or "by itself", v, auto=bool(auto))
        return "started"
    except UpdateError as e:
        if e.code in ("busy", "under_way"):
            return "waits"                               # something began just now
        if w:
            _keep(svc, gap=None)
        else:
            _keep(svc, auto_day=_window(c.auto_at, now))
        _alert(svc, "not_started", "warning", f"v{v} was not installed", str(e))
        return e.code


def _auto_wanted(svc, c, k: dict, now: float) -> bool:
    from .releases import _protected
    if not c.auto or not in_window(c.auto_at, now):
        return False
    a = available(svc)
    if not a or a["version"] in (k.get("failed") or []):
        return False
    if k.get("auto_day") == _window(c.auto_at, now):
        return False                                 # it said in this window why it cannot
    if not _protected(svc.config_store.config) or svc.usage_guard.stops():
        return False
    asked = k.get("asked") or {}
    h = helper()
    return h["there"] and not under_way(h) and not (asked and now - float(asked.get("at") or 0) < 3600)


def _announce(svc) -> None:
    a = available(svc)
    if a:
        svc.db.log_event("info", "self_update", f"v{a['version']} can be installed")


def _alert(svc, key: str, severity: str, title: str, text: str) -> None:
    try:
        svc.control.raise_alert(f"{ALERT}:{key}:{int(time.time())}", ALERT, severity, title[:300], text[:2000], {})
    except Exception:                                            # noqa: BLE001
        log.exception("the update's alert was not raised")


def _tell(svc, k: dict) -> str:
    """The end of an update, told once: an alert, and which release is not tried again by itself."""
    asked = k.get("asked") or {}
    if asked and box.waiting(_data()) and time.time() - float(asked.get("at") or 0) > FETCH_S:
        box.withdraw(_data())
        day = _window(svc.config_store.config.updates.auto_at, time.time())
        _keep(svc, asked=None, **({"auto_day": day} if asked.get("auto") else {}))
        _alert(svc, "unfetched", "warning", f"v{asked.get('version')} was not installed",
               "The update helper on the router's machine did not fetch the request. Look there with: "
               + COMMAND + "status")
        return "unfetched"
    last = helper()["last"]
    state, at = last.get("state"), last.get("at")
    if state not in ("done", "failed", "back", "stuck") or not at or at == k.get("told"):
        return ""
    v, why = str(last.get("version") or "")[:20], str(last.get("reason") or "")[:1500]
    failed = [x for x in k.get("failed") or [] if newer(x)]
    if state != "done" and _ver(v) and v not in failed:
        failed.append(v)
    _keep(svc, told=at, asked=None, failed=failed)
    if state == "done":
        _alert(svc, "done", "info", f"The router runs v{here()}",
               f"It was updated from v{last.get('from')}. Its secret store is locked until you unlock it "
               "(Access -> Secrets). If the Foundry Client on your PC is older, update it next.")
    else:
        _alert(svc, state, "critical" if state == "stuck" else "warning",
               {"back": f"The router went back from v{v}", "failed": f"v{v} was not installed",
                "stuck": "A router update needs a person"}[state], why or "The helper gave no reason.")
    return state


def by_itself(path) -> tuple:
    """(auto, auto_at) in a configuration file that a backup is about to replace."""
    import yaml
    try:
        u = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("updates") or {}
        return u.get("auto") is True, str(u.get("auto_at") or "04:00")
    except (OSError, ValueError, AttributeError, yaml.YAMLError):
        return False, ""


def after_restore(config_store, db, before) -> None:
    """A restored backup starts no update and switches none on: "by itself" stays on only when it
    was on just before with the same time, and nothing waits for a gap any more."""
    u = config_store.config.updates
    if u.auto and (True, u.auto_at) != tuple(before):
        config_store.save(lambda raw: raw.setdefault("updates", {}).update(auto=False))
    try:
        v = {k: x for k, x in json.loads(db.kv_get(KV) or "{}").items() if k not in ("gap", "asked")}
    except (ValueError, AttributeError):
        v = {}
    v["told"] = helper()["last"].get("at")           # how the last update ended was told before the restore
    db.kv_set(KV, json.dumps(v))


async def loop(svc) -> None:
    await asyncio.sleep(30)
    while True:
        try:
            await asyncio.to_thread(tick, svc)
        except Exception:                                        # noqa: BLE001
            log.exception("the update check failed")
        await asyncio.sleep(15)


# --------------------------------------------------------------------------- the page

def _personal(svc) -> list:
    """v0.181.426: the connections that belong to one person, named before an update is confirmed."""
    from .user_access import belongs
    return sorted(b.name for b in svc.config_store.config.backend_pool.internal.backends if belongs(svc, b))


def view(svc) -> dict:
    from .usage_stop import the_owner, who_may
    cfg, k, h = svc.config_store.config, kept(svc), helper()
    who = who_may(cfg)
    try:
        r = room(svc, h["facts"])
    except Exception:                                            # noqa: BLE001
        log.exception("the room for a copy was not read")
        r = {"need": 0, "free": 0, "missing": 0, "copy": 0, "holds": [], "left_out": [],
             "docker_free": None, "docker_missing": 0}
    folder = str(h["facts"].get("folder") or "")
    return {"version": here(), "newest": k.get("newest") or {}, "available": bool(available(svc)),
            "looked": k.get("looked"), "error": k.get("error") or "", "helper": h, "room": r,
            "blocked": blocked(svc, h, r), "busy": busy(svc), "gap": {**k["gap"], "held": _held(svc, k["gap"])} if k.get("gap") else {},
            "asked": k.get("asked") or {}, "waiting": bool(box.waiting(_data())) or asked_for(k, h), "under_way": under_way(h),
            "failed": k.get("failed") or [], "clock": datetime.now().strftime("%H:%M"), "settings": cfg.updates.model_dump(),
            "stops": [s["provider"] for s in svc.usage_guard.stops()],
            "may": bool(the_owner()) or who["code"] == "admin_key_needed", **who,
            "personal": _personal(svc),
            "folder": folder, "command": COMMAND + "now", "setup_command": COMMAND + "setup"}


def _svc(request: Request):
    return request.app.state.services


def _no(text: str, code: str, status: int, **more) -> JSONResponse:
    return JSONResponse({"error": text, "code": code, **more}, status_code=status)


async def _body(request: Request) -> dict:
    try:
        b = await request.json()
    except ValueError:
        b = None
    return b if isinstance(b, dict) else {}


@router.get(A)
async def get_update(request: Request):
    """The card: the newest release with its notes, what the helper said, what is running, room."""
    return await asyncio.to_thread(view, _svc(request))


@router.get(A + "/notice")
async def get_notice(request: Request):
    """For the line on every page: is there something to say?"""
    svc = _svc(request)

    def run():
        a, h, k = available(svc), helper(), kept(svc)
        return {"version": here(), "available": a.get("version") or "", "under_way": under_way(h) or asked_for(k, h),
                "step": str(h["last"].get("step") or "")[:20] if under_way(h) else "",
                "stuck": bool(h["stuck"]), "gap": bool(k.get("gap"))}
    return await asyncio.to_thread(run)


@router.post(A + "/check")
async def check_now(request: Request):
    """Ask GitHub now, at most once a minute. It changes nothing on the router."""
    svc = _svc(request)
    k = await asyncio.to_thread(kept, svc)
    wait = LOOK_AGAIN_S - (time.time() - float(k.get("looked") or 0))
    if 0 < wait <= LOOK_AGAIN_S:
        return _no(f"it was checked just now: again in {int(wait) + 1} seconds", "too_soon", 429)
    await asyncio.to_thread(look, svc)
    return {"ok": True, **await asyncio.to_thread(view, svc)}


def _refused(svc) -> Optional[JSONResponse]:
    from .usage_stop import the_owner, who_may
    if the_owner():
        return None
    who = who_may(svc.config_store.config)
    return _no(who["need"], who["code"], 403)


@router.post(A + "/start")
async def start_update(request: Request):
    """{version, when: now|gap, anyway?}: only for who proves to be the owner."""
    svc = _svc(request)
    no = _refused(svc)
    if no is not None:
        return no
    from .usage_stop import the_owner
    b = await _body(request)
    if b.get("when", "now") not in ("now", "gap") or not isinstance(b.get("version"), str):
        return _no("version, and when: now or gap", "bad_request", 400)
    who = the_owner()
    try:
        await asyncio.to_thread(start, svc, who, b["version"], b.get("when", "now"), b.get("anyway") is True)
    except UpdateError as e:
        return _no(str(e), e.code, e.status, **e.more)
    return {"ok": True, **await asyncio.to_thread(view, svc)}


@router.post(A + "/cancel")
async def cancel_update(request: Request):
    """No longer wait for a gap."""
    svc = _svc(request)
    await asyncio.to_thread(cancel, svc)
    return {"ok": True, **await asyncio.to_thread(view, svc)}


@router.put("/admin/api/config/updates")
async def put_settings(request: Request):
    """Any of UpdatesConfig's fields; one that is left out keeps its value. Switching "install by
    itself" on and changing its time need the owner (ConfigStore.save asks, whoever saves)."""
    from .config import UpdatesConfig
    svc = _svc(request)
    b = await _body(request)
    unknown = sorted(set(b) - set(UpdatesConfig.model_fields))
    if unknown or not b:
        return _no(f"unknown setting(s): {', '.join(unknown)}" if unknown else "send the settings",
                   "bad_request", 400)
    try:
        new = UpdatesConfig.model_validate({**svc.config_store.config.updates.model_dump(), **b})
    except ValueError as e:
        from .ui.alerts_routes import _why
        return _no(f"invalid update settings: {_why(e)}", "bad_request", 400)
    dumped = new.model_dump(exclude_defaults=True)

    def mutate(raw):
        if dumped:
            raw["updates"] = dumped
        else:
            raw.pop("updates", None)
    svc.config_store.save(mutate)
    return {"ok": True, **await asyncio.to_thread(view, svc)}
