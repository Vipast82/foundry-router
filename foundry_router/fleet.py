"""Fleet (router → Fleet → Fleet): every machine that works for Foundry, across all projects,
in one table (Distributed Foundry, docs/DISTRIBUTED_FOUNDRY.md).

    GET /admin/api/fleet

Read-only. It joins what the router already holds; nothing here talks to a machine:
  * Access → Machines (machines.py): the slots and workstations added there, their enrolment,
    their client key's last request, their lane keys (lane_keys.state);
  * the "which workstation runs each game" claims (one active workstation per project);
  * the heartbeats of Foundry Clients (source kind `client`: version, components) and of
    coordinators (source kind `coordinator`: version, and the `tracks` block per project with
    its tracks, `lane_tunnels`, `slots` (lanes, os, studio, disk %, the slot's Foundry version,
    and since v0.181.300 its image: release label, build time, a built image waiting) and
    `junction` (this workstation's disk));
  * each machine's last secrets pull (Access → Secrets' pull log: "locked" = the store was);
  * each project's deployed automation settings (slots.<id>.lanes, [automation] remote_lanes,
    [client] kind).

Words used on the page: a **slot** is a machine that runs Studio and lanes; a **lane** is a
track whose worktree and sessions live on a slot; the **junction** is the main workstation (the
coordinator, the main checkout, the only machine that publishes).

Each row has the three lane checks a slot needs, kept apart so the page can say which one is
missing: lane keys on (Access → Machines → Lanes), the slot's `lanes` setting on, and the lane
agent answering (the coordinator's tunnel to it is up). `warnings` lists what does not fit
together (see `_warnings`).
"""

from __future__ import annotations

import re
import time
from typing import Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

router = APIRouter()
A = "/admin/api/fleet"
MACHINES_LINK = "/ui#Machines"
TRACKS_LINK = "/ui/automation#tracks"
SETTINGS_LINK = "/ui/automation#settings"
LIVE_TRACK_STATES = ("planned", "running", "merging", "failed")
# The release that last changed what goes into the Studio slot image: contrib/studio-slot/
# Dockerfile and the files it COPYs (the tool pins are its ARG lines). A slot whose image label
# (org.foundry.release, v0.181.300+) is older, or has no label, gets a Fleet warning: its image
# lacks that change. tests/test_slot_installers.py (test_the_slot_image_release_moves_when_the_
# image_changes) fails when those files change and this is not moved to the release that
# changes them (it keeps their hash).
# v0.181.303: Kilo 7.8.40, OpenCode 2.5.1, robloxstudio-mcp 3.6.0 (ARG pins, mcp-smoke.js)
# v0.181.325: entrypoint.sh keeps the desktop closed when a VNC password is required and none is set
# v0.181.329: slot-checkout --sync mcp_push and the entrypoint's Rojo loop leave Rojo stopped while the project pushes (plan 11 R1)
# v0.181.337: slot-checkout and studio-reopen check the project wherever --expect-project stands, and an empty SLOT_PROJECT means animaluprising (D44)
# v0.181.378: the entrypoint makes the checkout from a copy that keeps the recent history only
# v0.181.379: slot-secrets and the lane agent take an https router with a trusted certificate (no
# fingerprint), the host's CA list included
# v0.181.388: slot-checkout installs the tools the game's rokit.toml pins whenever that list moved
SLOT_IMAGE_RELEASE = "0.181.388"
DISK_WARN_PCT = 85


def _v(s) -> str:
    return str(s or "").strip().lstrip("vV")


def _rel(s) -> Optional[tuple]:
    try:
        t = tuple(int(x) for x in _v(s).split("."))
    except ValueError:
        return None
    return t if len(t) == 3 else None


# v0.181.355 (slot upgrade): a Windows slot's self-upgrade (`foundry-slot upgrade`, run by its
# coordinator when the project's slot_auto_upgrade is on), as the heartbeat's slots block
# carries it: {state, at, rc, to, last}
UPGRADE_STATES = ("started", "running", "ok", "failed")
# v0.181.356: the release's SHA256SUMS not readable yet (nothing changed); v0.181.358 (D66): or
# its signature (SHA256SUMS.sig) not readable yet or not uploaded yet
UPGRADE_SUMS_RC = 12
UPGRADE_LOG = "C:\\Foundry\\studio-slot\\upgrade.log"
UPGRADE_FIX = ("run install\\slot.ps1 -Repair by hand as the slot's administrator (the log is "
               + UPGRADE_LOG + ")")

# v0.181.365 (R2b): the same cases and advice as the coordinator's slotkeep.upgrade_fix: a stop over
# the release itself, where a repair by hand stops the same way
_UPGRADE_SOURCES = re.compile(r"release sources name different commits|the LAN copy \(https://")
_UPGRADE_SIGNATURE = re.compile(r"not signed by the release key|does not verify against its signature|"
                                r"is signed for another release|names another commit than its tag|"
                                r"signed lines do not name it|, not the published |is not on main of |"
                                r"the tag v\S+ of .* is not a commit|SHA256SUMS has no line for ")


def upgrade_fix(up: dict) -> str:
    last, log = str(up.get("last") or ""), f"; the log is {UPGRADE_LOG}"
    if up.get("rc") == UPGRADE_SUMS_RC:
        return ("a repair by hand stops the same way until the release's files can be read: check that the "
                "slot reaches GitHub, and look at the release workflow's sums job there "
                "(docs/RELEASE_SIGNING.md, When the signing fails)" + log)
    if _UPGRADE_SOURCES.search(last):
        return ("the LAN copy differs from GitHub or failed a check, so a repair by hand stops the same way: "
                "Fleet → Setup → Releases → Check sources, and look at the LAN git server" + log)
    if _UPGRADE_SIGNATURE.search(last):
        return ("the release on GitHub is not what the release key signed, so a repair by hand stops the same "
                "way: do not force it; Fleet → Setup → Releases → Check sources, and look at that "
                "release on GitHub" + log)
    return UPGRADE_FIX


def _plain(s, n: int) -> str:
    """Control characters become spaces, then cut to n (the page escapes the rest)."""
    return "".join(" " if ord(c) < 32 or 127 <= ord(c) < 160 else c for c in str(s))[:n].strip()


def _iso_ts(s) -> Optional[float]:
    from datetime import datetime, timezone
    try:
        d = datetime.fromisoformat(str(s).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.timestamp()


def _slot_upgrade(up) -> Optional[dict]:
    """The heartbeat's `upgrade` for one Windows slot, cut and checked; None when absent or its
    state is not one of UPGRADE_STATES. `at` stays as sent (an ISO time or epoch); `at_ts` is
    its epoch when it can be read (the page's "upgraded" pill lasts a day from it)."""
    if not isinstance(up, dict) or up.get("state") not in UPGRADE_STATES:
        return None
    at, at_ts = up.get("at"), None
    if isinstance(at, (int, float)) and not isinstance(at, bool):
        at = at_ts = float(at)
    elif isinstance(at, str) and at.strip():
        at = _plain(at, 40)
        at_ts = _iso_ts(at)
    else:
        at = None
    rc = up.get("rc")
    if isinstance(rc, str) and re.fullmatch(r"-?\d{1,10}", rc.strip()):
        rc = int(rc.strip())
    if not isinstance(rc, int) or isinstance(rc, bool):
        rc = None
    out = {"state": up["state"], "at": at, "at_ts": at_ts, "rc": rc,
           "to": _plain(_v(up.get("to")), 20) if isinstance(up.get("to"), str) else "",
           "last": _plain(up.get("last"), 200) if isinstance(up.get("last"), str) else ""}
    if up.get("sums_failed") is True:
        out["sums_failed"] = True       # v0.181.356: 24 hours of rc 12 waits, now a failure
    return out


def _project_settings(svc, project: str) -> dict:
    try:
        dep = svc.automation.deployed(project) or {}
    except Exception:                                            # noqa: BLE001
        return {}
    s = ((dep.get("doc") or {}).get("settings") or {})
    return s if isinstance(s, dict) else {}


def _projects(svc) -> list[str]:
    try:
        from .secrets_api import _projects as P
        return list(P(svc))
    except Exception:                                            # noqa: BLE001
        return []


def _sources(svc) -> list[dict]:
    try:
        return list(svc.control.sources())
    except Exception:                                            # noqa: BLE001
        return []


def _coordinator_tracks(sources: list) -> dict:
    """{project: (status, source)} from the freshest coordinator that reports the project."""
    out: dict = {}
    for s in sources:
        if s.get("kind") != "coordinator":
            continue
        tr = (s.get("detail") or {}).get("tracks")
        if not isinstance(tr, dict):
            continue
        for pid, st in tr.items():
            if not isinstance(st, dict) or st.get("error"):
                continue
            cur = out.get(pid)
            if cur is None or (s.get("last_seen") or 0) > (cur[1].get("last_seen") or 0):
                out[pid] = (st, s)
    return out


def _full_copy(st: dict, machine: str) -> Optional[dict]:
    """The game's copy on one workstation (its coordinator's full_copy.view): does it hold the whole
    history, and git's last check of it. None when it does not say."""
    c = (st.get("junction") or {}).get("copy") if isinstance(st.get("junction"), dict) else None
    if not isinstance(c, dict) or not isinstance(c.get("whole"), bool):
        return None
    at = c.get("at")
    return {"machine": machine, "whole": c["whole"], "ok": c["ok"] if isinstance(c.get("ok"), bool) else None,
            "at": float(at) if isinstance(at, (int, float)) and not isinstance(at, bool) else None,
            "why": _plain(c.get("why") or "", 300)}


def _copies(sources: list, project: str, rows: list = ()) -> list[tuple]:
    """[(the copy, its source)] of every coordinator that reports the project now, not only of the one
    that did so last: a second workstation on standby reports too. The best copy first; the last known
    ones when none is fresh. A sound whole copy counts for a week after its machine last reported: a
    computer that is off at night has not lost it."""
    got = []
    for s in sources:
        tr = (s.get("detail") or {}).get("tracks") if s.get("kind") == "coordinator" else None
        st = tr.get(project) if isinstance(tr, dict) else None
        c = _full_copy(st, next((x["name"] for x in rows if x.get("coordinator") and
                                 x["coordinator"] == s.get("source_id")), str(s.get("host") or ""))) \
            if isinstance(st, dict) and not st.get("error") else None
        if c:
            got.append((c, s))
    now = time.time()
    got = [x for x in got if x[1].get("fresh") or x[0]["whole"] and x[0]["ok"] is not False
           and now - (x[1].get("last_seen") or 0) < 7 * 86400] or got
    return sorted(got, key=lambda x: (not x[0]["whole"], x[0]["ok"] is False, -(x[1].get("last_seen") or 0)))


def full_copy_elsewhere(svc, project: str, keys, hostname: str = "") -> bool:
    """A machine other than this one (its client keys, its host name) runs or stands by for the project
    now and holds its whole history: a new workstation then takes the recent history only."""
    try:
        return any(c["whole"] and c["ok"] is not False and src.get("fresh") and src.get("client_id") not in set(keys)
                   and not (hostname and str(src.get("host") or "").lower() == hostname.lower())
                   for c, src in _copies(_sources(svc), project))
    except Exception:                                            # noqa: BLE001
        return False


class _Row(dict):
    """One machine; `_names` / `_keys` are how heartbeats and claims are matched to it."""

    def __init__(self, **kw):
        super().__init__(**kw)
        self._names: set = set()
        self._keys: set = set()

    def matches(self, host: str = "", key: str = "") -> bool:
        return bool((host and host.lower() in self._names) or (key and key in self._keys))


def _new_row(name: str, kind: str) -> _Row:
    return _Row(name=name, kind=kind, projects=[], os="", studio="", host="", source="",
                enrolled_ts=None, enrolled_hostname="", state="", last_seen=None,
                version="", version_from="", version_ok=None, disk_pct=None, lanes=None,
                tunnel=None, running=[], components={}, specs=None, active_for=[], standby_for=[],
                note="", links={"machines": MACHINES_LINK, "tracks": TRACKS_LINK},
                # v0.181.300: a workstation's two versions (B6), a slot's image (B4), the
                # failed tracks among `running` (B5), the last secrets pull (B10)
                client_version="", coordinator_version="", coordinator_version_ok=None,
                # the installed Foundry Client app's own version (heartbeat manager_version):
                # the tray app / package, which can be older than the release it runs
                client_app_version="", client_app_ok=None,
                image=None, image_created="", image_pending="", image_ok=None,
                failed_tracks=0, secrets_pull=None)


def _state(view: dict) -> str:
    if view.get("key") == "disabled":
        return "revoked"
    if not view.get("enrolled_ts"):
        return "waiting for its installer" if view.get("code_pending") else "not installed"
    if (view.get("settings") or {}).get("enabled") is False:
        return "installed, not ready yet"
    return "connected"


def build(svc, now: Optional[float] = None) -> dict:
    from . import __version__ as router_version
    from . import client_keys
    from . import machines as M
    now = now or time.time()
    sources = _sources(svc)
    coord = _coordinator_tracks(sources)
    projects = _projects(svc)
    for pid in coord:
        if pid not in projects:
            projects.append(pid)
    psets = {p: _project_settings(svc, p) for p in projects}
    try:
        seen = client_keys.activity.snapshot()["seen"]
    except Exception:                                            # noqa: BLE001
        seen = {}
    try:
        mrows = svc.machines.list()
    except Exception:                                            # noqa: BLE001
        mrows = []
    rows: list[_Row] = []
    slots_by_id: dict = {}
    # ---- machines added on Access → Machines
    for m in mrows:
        try:
            view = M._view(svc, m, seen)
        except Exception:                                        # noqa: BLE001
            view = {k: m.get(k) for k in ("name", "kind", "project", "slot", "host",
                                          "enrolled_ts", "enrolled_hostname")}
        r = _new_row(m["name"], "slot" if m.get("kind") == "slot" else "workstation")
        r._names |= {str(m["name"]).lower()}
        if m.get("enrolled_hostname"):
            r._names.add(str(m["enrolled_hostname"]).lower())
        r.update(projects=[m["project"]] if m.get("project") else [], host=m.get("host") or "",
                 source="machines", enrolled_ts=m.get("enrolled_ts"),
                 enrolled_hostname=m.get("enrolled_hostname") or "", state=_state(view),
                 last_seen=view.get("last_seen"), note=m.get("note") or "")
        lp0 = view.get("last_pull") or {}
        if lp0.get("outcome"):
            r["secrets_pull"] = {"outcome": str(lp0["outcome"]), "ts": lp0.get("ts")}
        settings = view.get("settings") or {}
        if r["kind"] == "slot":
            sid = m.get("slot") or m["name"]
            r["slot"] = sid
            # v0.181.337 (gap audit): a sign-in the router waits for, or one the slot's
            # coordinator reports (needs_signin), shows on the row
            try:
                from . import slot_pool as SPL
                rd = SPL.readiness(svc, str(m.get("project") or ""), str(sid)) or {}
                if SPL.pending(m) or rd.get("state") == "needs_signin":
                    r["needs_signin"] = True
            except Exception:                                    # noqa: BLE001
                pass
            r._keys |= {m["name"], f"{sid}-kilo", f"{sid}-opencode"}
            os_ = str(settings.get("os") or m.get("os") or "linux")
            r.update(os=os_, studio=str(settings.get("studio")
                                        or ("native" if os_ == "windows" else "container")))
            lp = view.get("last_pull") or {}
            if lp.get("ts") and (r["last_seen"] or 0) < lp["ts"]:
                r["last_seen"] = lp["ts"]
            r["lanes"] = {"keys": bool((view.get("lanes") or {}).get("on")),
                          "setting": settings.get("lanes") is True,
                          "agent": None,
                          "remote_lanes": ((psets.get(m.get("project")) or {})
                                           .get("automation") or {}).get("remote_lanes") is True,
                          "enabled": settings.get("enabled") is not False}
            slots_by_id[(m.get("project"), sid)] = r
            # v0.181.351 (router agent): a Windows slot with a lanes account and the state of
            # its lanes key (none | enabled | disabled; the lanes account pulls with it)
            lu = str(settings.get("lanes_user") or "").strip()
            if os_ == "windows" and lu:
                r["lanes_key"] = {"user": lu[:20],
                                  "state": str(view.get("lanes_key") or "none")[:10]}
        else:
            r._keys |= set(M.ws_key_names(m["name"]))
            r.update(os=str(m.get("os") or ""),
                     studio=(f"slot {view.get('studio_slot')}" if view.get("studio_slot")
                             else ""))
            for k in M.ws_key_names(m["name"]):
                ts = (seen.get(k) or {}).get("last_ts")
                if ts and (r["last_seen"] or 0) < ts:
                    r["last_seen"] = ts
        rows.append(r)
    # ---- workstations that checked in to run a game (one active per project)
    try:
        claims = svc.machines.claims()
    except Exception:                                            # noqa: BLE001
        claims = []
    for c in claims:
        r = next((x for x in rows if x["kind"] == "workstation"
                  and x.matches(c.get("name") or "", c.get("client") or "")), None)
        if r is None:
            r = _new_row(c.get("name") or c.get("client") or "?", "workstation")
            r.update(source="check-in", state="checked in")
            rows.append(r)
        if c.get("name"):
            r._names.add(str(c["name"]).lower())
        if c.get("client"):
            r._keys.add(c["client"])
        (r["active_for"] if c.get("active") else r["standby_for"]).append(c["project"])
        if c["project"] not in r["projects"]:
            r["projects"].append(c["project"])
        if c.get("last_ts") and (r["last_seen"] or 0) < c["last_ts"]:
            r["last_seen"] = c["last_ts"]
    # ---- heartbeats: Foundry Clients and coordinators
    for s in sources:
        if s.get("kind") not in ("client", "coordinator"):
            continue
        host, key = str(s.get("host") or ""), str(s.get("client_id") or "")
        d0 = s.get("detail") if isinstance(s.get("detail"), dict) else {}
        user = bool(d0.get("user_key"))
        # v0.181.322: a user's heartbeat names any host it likes; it is matched by its key
        # only, so it never lands on the admin's workstation or a slot host
        mh = "" if user else host
        r = next((x for x in rows if x["kind"] == "slot" and x.matches(mh, key)), None) \
            or next((x for x in rows if x["kind"] == "workstation" and x.matches(mh, key)), None)
        if r is None:
            r = _new_row((f"{host} ({key})" if user and host else host)
                         or s.get("source_id") or "?", "workstation")
            r.update(source="heartbeat", state="reporting")
            rows.append(r)
        if host and not user:
            r._names.add(host.lower())
        if s.get("last_seen") and (r["last_seen"] or 0) < s["last_seen"]:
            r["last_seen"] = s["last_seen"]
        d = s.get("detail") or {}
        if s["kind"] == "client":
            ver = _v(d.get("client_version") or s.get("version"))
            if ver:
                r.update(version=ver, version_from="Foundry Client heartbeat", client_version=ver)
            app = _v(d.get("manager_version"))
            if app:
                r["client_app_version"] = app
            r["components"] = {c.get("name"): {"enabled": c.get("enabled"), "state": c.get("state")}
                               for c in d.get("components") or [] if isinstance(c, dict)}
            if d.get("specs"):
                r["specs"] = d["specs"]          # v0.181.312: the machine's spec check
            if r["kind"] == "workstation" and r["state"] in ("", "reporting"):
                r["state"] = "reporting" if s.get("fresh") else "not reporting"
        else:
            r["coordinator"] = s.get("source_id")
            ver = _v(s.get("version") or d.get("foundry_version") or d.get("coordinator_version"))
            if ver:
                r["coordinator_version"] = ver
            if ver and not r["version"]:
                r.update(version=ver, version_from="coordinator heartbeat")
            for pid in d.get("projects") or []:
                if isinstance(pid, str) and pid not in r["projects"]:
                    r["projects"].append(pid)
    # ---- what each coordinator says about its projects' lanes and slots
    for pid, (st, src) in coord.items():
        ws = next((x for x in rows if x.get("coordinator") == src.get("source_id")), None)
        if ws is not None:
            j = st.get("junction") or {}
            if j.get("disk_pct") is not None:
                ws["disk_pct"] = j["disk_pct"]
            main = (st.get("main") or {}).get("sprint")
            if main:
                ws["running"].append({"project": pid, "track": "main", "sprint": main,
                                      "state": "running"})
        for t in st.get("tracks") or []:
            if t.get("state") not in LIVE_TRACK_STATES:
                continue
            item = {"project": pid, "track": t.get("name"), "sprint": t.get("current_sprint") or "",
                    "state": t.get("state")}
            host = str(t.get("host") or "")
            if host:
                r = slots_by_id.get((pid, host))
                if r is not None:
                    r["running"].append({**item, "lane": True})
            elif ws is not None:
                ws["running"].append(item)
            if t.get("slot") and t.get("slot") != host:
                r = slots_by_id.get((pid, t["slot"]))
                if r is not None:
                    r["running"].append({**item, "studio_only": True})
        tun = st.get("lane_tunnels") or {}
        for sid, info in (st.get("slots") or {}).items():
            r = slots_by_id.get((pid, sid))
            if r is None:
                continue
            if info.get("disk_pct") is not None:
                r["disk_pct"] = info["disk_pct"]
            # v0.181.424: when the coordinator last read the slot, also while a track or a gate holds it;
            # `lost` while it does not answer (the values shown are the last good ones)
            at = info.get("disk_at")
            if isinstance(at, (int, float)) and not isinstance(at, bool) and at <= now + 300:
                r["last_seen"] = max(r["last_seen"] or 0, float(at))
                if isinstance(info.get("lost"), dict):
                    lost = info["lost"]
                    read = lost.get("read")
                    r["lost"] = {"read": float(read) if isinstance(read, (int, float)) and not isinstance(read, bool) else float(at),
                                 "what": str(lost.get("what") or "")[:40], "why": str(lost.get("why") or "")[:160]}
            if info.get("foundry") and "." in str(info["foundry"]):
                r.update(version=_v(info["foundry"]), version_from="slot upkeep")
            if "image" in info:                  # read by the slot upkeep ('' = no label)
                r.update(image=_v(info["image"]), image_created=str(info.get("image_created") or ""),
                         image_pending=str(info.get("image_pending") or ""))
            # v0.181.337 (gap audit): the slot host's spec check, as its coordinator read it
            sp = info.get("specs")
            if isinstance(sp, dict) and sp.get("level") in ("ok", "yellow", "red") \
                    and not r.get("specs"):
                r["specs"] = {"level": sp["level"], "kind": "slot_host",
                              "rows": [x for x in (sp.get("rows") or []) if isinstance(x, dict)][:12],
                              "ts": sp.get("ts")}
                if isinstance(sp.get("failed"), str) and sp["failed"]:
                    r["specs"].update(failed=sp["failed"][:160], failed_at=sp.get("failed_at"))
            if info.get("account") == "needs sign-in":
                r["needs_signin"] = True
            # v0.181.349 (D49 W4): a Windows slot's Studio version and scripts' release (its
            # `foundry-slot status`, read by the upkeep), and scripts_behind when they are older
            # than the last release that changed the slot's scripts or its installer (or carry
            # no release mark); only when reported (a Linux row gets none of them)
            # v0.181.352 (D64): relay_tools, the Studio MCP calls its relay refused
            for k, n in (("studio_version", 40), ("scripts", 20), ("scripts_behind", 200),
                         ("status_stale", 80), ("relay_tools", 300)):
                if isinstance(info.get(k), str) and info[k]:
                    r[k] = info[k][:n]
            # when its status was last read (epoch; the page shows the age), and status_stale
            # above when that is more than three upkeep rounds ago
            if isinstance(info.get("status_at"), (int, float)) \
                    and not isinstance(info["status_at"], bool):
                r["status_at"] = float(info["status_at"])
            # v0.181.351: a Windows slot's lanes account as its coordinator checked it (over
            # the admin's ssh), and why the slot takes no lane work while it is not a standard
            # account checked in the last day (cut here; the page escapes it)
            if info.get("os") == "windows":
                lc = info.get("lanes_check")
                if isinstance(lc, dict):
                    at = lc.get("at")
                    r["lanes_check"] = {
                        "user": str(lc.get("user") or "")[:20],
                        "verdict": str(lc.get("verdict") or "")[:300],
                        "at": float(at) if isinstance(at, (int, float))
                        and not isinstance(at, bool) else None}
                for k, n in (("lanes_account", 160), ("lanes_refused", 400)):
                    if isinstance(info.get(k), str) and info[k]:
                        r[k] = info[k][:n]
                # v0.181.351 (review): a checked standard account the slot takes lane work with
                # shows too (the page's pill: "lanes account: standard"); the warning below
                # stays for refusals only
                if not r.get("lanes_refused") and not r.get("lanes_account") and \
                        (r.get("lanes_check") or {}).get("verdict") == "standard":
                    r["lanes_account"] = "standard"
                # v0.181.355 (slot upgrade): the slot's last self-upgrade as its coordinator
                # read it from `foundry-slot status` (cut here; the page escapes it)
                up = _slot_upgrade(info.get("upgrade"))
                if up:
                    r["upgrade"] = up
        for sid, tv in tun.items():
            r = slots_by_id.get((pid, sid))
            if r is None or not isinstance(tv, dict):
                continue
            r["tunnel"] = {"state": tv.get("state"), "since": tv.get("since"),
                           "error": tv.get("error") or "", "failures": tv.get("failures") or 0}
            if r["lanes"] is not None:
                r["lanes"]["agent"] = tv.get("state") == "up"
    rv = _v(router_version)
    need = _rel(SLOT_IMAGE_RELEASE)
    for r in rows:
        if r["version"]:
            r["version_ok"] = r["version"] == rv
        if r["coordinator_version"]:
            r["coordinator_version_ok"] = r["coordinator_version"] == rv
        if r["client_app_version"]:
            got, want = _rel(r["client_app_version"]), _rel(rv)
            # older than this router's release; a newer app (or one not X.Y.Z) is not flagged
            r["client_app_ok"] = not (got and want and got < want)
        if r["image"] is not None:
            got = _rel(r["image"])
            r["image_ok"] = bool(got and need and got >= need)
        r["failed_tracks"] = sum(1 for x in r["running"] if x.get("state") == "failed")
    proj = []
    for p in projects:
        copies = [c for c, _ in _copies(sources, p, rows)]
        s = psets.get(p) or {}
        slots = s.get("slots") if isinstance(s.get("slots"), dict) else {}
        st = (coord.get(p) or ({}, {}))[0]
        active = next((x["name"] for x in rows if p in x["active_for"]), "")
        proj.append({"id": p, "client_kind": str((s.get("client") or {}).get("kind") or "kilo"),
                     "remote_lanes": (s.get("automation") or {}).get("remote_lanes") is True,
                     "slots": {sid: {"lanes": (v or {}).get("lanes") is True,
                                     "enabled": (v or {}).get("enabled") is not False,
                                     "os": str((v or {}).get("os") or "linux")}
                               for sid, v in sorted(slots.items()) if isinstance(v, dict)},
                     "workstation": active, "reported": bool(st),
                     "full_copy": copies[0] if copies else None, "copies": copies,
                     "coordinator_age_s": round(now - ((coord.get(p) or ({}, {}))[1]
                                                       .get("last_seen") or now))
                     if p in coord else None})
    out_rows = [dict(r) for r in sorted(rows, key=lambda x: (x["kind"] != "workstation",
                                                            x["name"]))]
    from . import git_servers                    # v0.181.332: LAN git servers
    gits = git_servers.fleet_rows(svc, now)
    warns = _warnings(rows, proj, rv, now) + [
        {"kind": "git_server", "machine": g["name"],
         "text": f"Git server {g['name']}: " + "; ".join(g["problems"])}
        for g in gits if g["problems"]]
    warns += _host_keys_warnings(svc, mrows)     # v0.181.351 (C-2, router agent)
    warns += _lanes_key_warnings(rows)           # v0.181.351 (router agent)
    from . import git_repos                      # v0.181.333: mirrors (plan 12.2)
    try:
        mirs = git_repos.mirrors(svc)
    except Exception:                                            # noqa: BLE001
        mirs = []
    by_p: dict = {}
    for m in mirs:
        by_p.setdefault(m["project"], []).append(
            {k: m[k] for k in ("kind", "server", "remote_url", "last_sync_ts", "problems")})
        if m["problems"]:
            warns.append({"kind": "git_mirror", "machine": m["server"],
                          "text": f"Git mirror of {m['project']} ({m['kind']}, "
                                  f"{m['remote_url']}): " + "; ".join(m["problems"])})
    for p in proj:
        p["mirrors"] = by_p.get(p.get("id"), [])
    return {"router_version": rv, "now": now, "projects": proj, "machines": out_rows,
            "slot_image_release": SLOT_IMAGE_RELEASE, "git_servers": gits,
            "warnings": warns,
            "links": {"machines": MACHINES_LINK, "tracks": TRACKS_LINK,
                      "settings": SETTINGS_LINK}}


def _host_keys_warnings(svc, mrows: list) -> list[dict]:
    """v0.181.351 (C-2): a Windows slot whose reported ssh host keys differ from the accepted
    ones (they wait for an admin; the coordinator keeps the accepted ones). Fingerprints only,
    never the keys."""
    from .machines import fingerprint
    out = []
    for m in mrows:
        try:
            keys = svc.machines.pending_host_keys(m["name"]) if m.get("kind") == "slot" else []
        except Exception:                                        # noqa: BLE001
            keys = []
        if not keys:
            continue
        fps = [fingerprint(k)[:60] for k in keys][:8]
        out.append({"kind": "slot_host_keys_pending", "machine": m["name"], "fingerprints": fps,
                    "fix": "accept them on Access → Machines → Settings only if the slot was "
                           "reinstalled; else discard them and check the slot",
                    "text": f"{m['name']} reported new ssh host keys ({', '.join(fps)}): they "
                            "wait for an admin (the coordinator keeps the accepted ones). Accept "
                            "them on Access → Machines → Settings only if the slot was "
                            "reinstalled; else something may be posing as the slot."})
    return out


LANES_KEY_FIX = "run install\\slot.ps1 on it again (as its administrator)"


def _lanes_key_warnings(rows: list) -> list[dict]:
    """v0.181.351: a Windows slot with a lanes account whose lanes key is missing or disabled
    (its lanes account then pulls nothing). A revoked slot is left out (its row says so)."""
    out = []
    for r in rows:
        lk = r.get("lanes_key") if r.get("kind") == "slot" else None
        if not isinstance(lk, dict) or lk.get("state") == "enabled" \
                or r.get("state") == "revoked":
            continue
        what = "is disabled" if lk.get("state") == "disabled" else "is missing"
        out.append({"kind": "windows_lanes_key_missing", "machine": r["name"],
                    "fix": LANES_KEY_FIX,
                    "text": f"{r['name']}: the lanes key of its lanes account {lk.get('user')} "
                            f"{what}, so lane work there pulls no secrets: {LANES_KEY_FIX}."})
    return out


def _ago(ts, now: float) -> str:
    try:
        d = max(0.0, now - float(ts))
    except (TypeError, ValueError):
        return ""
    return f"{round(d / 60)} min ago" if d < 5400 else f"{d / 3600:.1f} h ago" if d < 172800 else f"{round(d / 86400)} days ago"


def _warnings(rows: list, projects: list, rv: str, now: Optional[float] = None) -> list[dict]:
    """What does not fit together, in plain words, each with the machine / project it is about:
    a project on OpenCode whose workstation runs no OpenCode server; remote lanes on with no
    slot that has lanes on; a slot with lane keys but its `lanes` setting off, or the reverse;
    a machine on another Foundry version than this router. v0.181.300: a workstation whose
    Foundry Client and coordinator run different releases; a slot image older than the last
    image change (SLOT_IMAGE_RELEASE) or without a release label; a disk at DISK_WARN_PCT or
    more; machines whose last secrets pull was refused because the secret store was locked.
    v0.181.349 (D49 W4): a Windows slot whose scripts are older than the last release that
    changed them or its installer, or carry no release mark (windows_scripts_old, its
    coordinator's text as the fix); a slot whose spec check is below the minimum
    (slot_specs_red, its LOW rows named). v0.181.355 (slot upgrade): a Windows slot whose
    self-upgrade failed (windows_slot_upgrade_failed, the repair by hand as the fix)."""
    now = now or time.time()
    out = []
    by_name = {r["name"]: r for r in rows}
    for p in projects:
        if p["client_kind"] == "opencode" and p["workstation"]:
            ws = by_name.get(p["workstation"]) or {}
            oc = (ws.get("components") or {}).get("opencode")
            if oc is not None and oc.get("enabled") is False:
                out.append({"kind": "opencode_off", "project": p["id"], "machine": ws["name"],
                            "text": f"{p['id']} uses OpenCode, but the OpenCode server is off on "
                                    f"its workstation {ws['name']} (Foundry Client → Settings → "
                                    f"OpenCode server)."})
        # (a slot with lanes on that is still switched off, its installer not done, shows that
        # in its own row)
        if p["remote_lanes"] and not any(s["lanes"] for s in p["slots"].values()):
            out.append({"kind": "remote_lanes_no_slot", "project": p["id"],
                        "text": f"{p['id']} has remote_lanes on, but none of its slots has lanes "
                                f"on, so every new track still runs on the workstation."})
        fc = p.get("full_copy")
        if fc and not fc["whole"]:
            out.append({"kind": "no_full_copy", "project": p["id"], "machine": fc["machine"],
                        "text": f"No machine that reports here holds the whole history of {p['id']}: {fc['machine'] or 'its workstation'} "
                                "has the recent part and fetches older files from the git server when they are read. "
                                "To make it the full copy, run there in the game's folder: git fetch --refetch --no-filter "
                                "origin, and when that has ended git config --unset remote.origin.partialclonefilter. It "
                                "counts once git has checked that every file is there, by itself within a day."})
        whole = [c for c in p.get("copies") or [] if c["whole"]]
        for c in whole:
            if c["ok"] is False:
                sound = next((x for x in whole if x["ok"] is not False), None)
                out.append({"kind": "full_copy_fault", "project": p["id"], "machine": c["machine"],
                            "text": f"The full copy of {p['id']} on {c['machine'] or 'its workstation'} did not pass git's "
                                    f"weekly check: {c['why']}. " + (
                                        f"{sound['machine'] or 'Another machine'} holds the whole history too." if sound else
                                        "No other machine that reports here has a sound copy of the whole history.")})
    for r in rows:
        ln = r.get("lanes")
        if r["kind"] == "slot" and ln is not None:
            if ln["keys"] and not ln["setting"]:
                out.append({"kind": "lane_keys_setting_off", "machine": r["name"],
                            "project": (r["projects"] or [""])[0],
                            "text": f"{r['name']} has its lane keys, but its slots.{r['slot']}"
                                    f".lanes setting is off: it holds no lanes yet."})
            elif ln["setting"] and not ln["keys"]:
                out.append({"kind": "lane_setting_no_keys", "machine": r["name"],
                            "project": (r["projects"] or [""])[0],
                            "text": f"{r['name']} has slots.{r['slot']}.lanes on, but no lane "
                                    f"keys (Access → Machines → Lanes): its Kilo and OpenCode "
                                    f"cannot call the router."})
            elif ln["setting"] and ln["remote_lanes"] and ln["agent"] is False:
                out.append({"kind": "lane_agent_down", "machine": r["name"],
                            "project": (r["projects"] or [""])[0],
                            "text": f"{r['name']} should hold lanes, but its lane agent does not "
                                    f"answer (tunnel {((r.get('tunnel') or {}).get('state'))})."})
        lost = r.get("lost") or {}               # v0.181.424: a kept reading is shown, and warns of nothing
        if r.get("version_ok") is False and not (lost and "image" != lost.get("what")):
            out.append({"kind": "version_mismatch", "machine": r["name"],
                        "text": f"{r['name']} runs Foundry v{r['version']} ({r['version_from']}), "
                                f"this router v{rv}."})
        cv, kv = r.get("client_version"), r.get("coordinator_version")
        if r["kind"] == "workstation" and cv and kv and cv != kv:
            out.append({"kind": "client_coordinator_mismatch", "machine": r["name"],
                        "text": f"{r['name']}: its Foundry Client runs v{cv} and its coordinator "
                                f"v{kv} (this router v{rv}). Both should run the same release: "
                                f"deploy it and press Restart client (Foundry Client → Update now "
                                f"does both)."})
        if r.get("client_app_ok") is False:
            out.append({"kind": "client_app_old", "machine": r["name"],
                        "text": f"{r['name']}: the installed Foundry Client app is "
                                f"v{r['client_app_version']}, older than this router (v{rv}). "
                                f"Install the new Foundry Client package on that machine (Update "
                                f"now moves the release it runs, not the app itself)."})
        if r["kind"] == "slot" and r.get("image_ok") is False and not (lost and "Foundry" != lost.get("what")):
            img = r.get("image") or ""
            fix = (f"Update it when the slot is idle: on the slot, `foundry-slot update` (as "
                   f"studio or root), or `setup-host.sh --repair` once on a slot installed "
                   f"before v0.181.300 (it switches only while the slot is idle).")
            if r.get("image_pending"):
                fix = (f"{r['image_pending']} is built and switches at the slot's next idle "
                       f"(`foundry-slot status` on the slot).")
            out.append({"kind": "slot_image_old" if img else "slot_image_unknown",
                        "machine": r["name"],
                        "text": (f"{r['name']}'s slot image is v{img}, older than "
                                 f"v{SLOT_IMAGE_RELEASE}, the last release that changed the image. "
                                 if img else
                                 f"{r['name']}'s slot image has no release label (built before "
                                 f"v{SLOT_IMAGE_RELEASE}"
                                 + (f", on {r['image_created'][:10]}" if r.get("image_created")
                                    else "") + "), so its tool versions cannot be checked. ")
                                + fix})
        # v0.181.349 (D49 W4): a Windows slot's scripts older than the last release that
        # changed them or its installer (or with no release mark): its coordinator's text
        # names the fix
        # (v0.181.355 fix: no note of the auto-upgrade here; a slot older than v0.181.355 cannot
        # upgrade itself, and the coordinator's own text says so when its switch is on)
        if r["kind"] == "slot" and r.get("scripts_behind"):
            out.append({"kind": "windows_scripts_old", "machine": r["name"],
                        "fix": r["scripts_behind"],
                        "text": f"{r['name']}: {r['scripts_behind']}."})
        # v0.181.355 (slot upgrade): a Windows slot whose self-upgrade failed, while its
        # scripts are still behind or unread (a repair by hand since then leaves upgrade.json
        # as it was, and its row then reads as up to date)
        up = r.get("upgrade") if r["kind"] == "slot" else None
        if isinstance(up, dict) and up.get("state") == "failed" \
                and (up.get("rc") != UPGRADE_SUMS_RC or up.get("sums_failed")) \
                and (r.get("scripts_behind") or not r.get("scripts")):
            last = up.get("last") or ""
            out.append({"kind": "windows_slot_upgrade_failed", "machine": r["name"],
                        "last": last, "rc": up.get("rc"), "fix": upgrade_fix(up),
                        # v0.181.355 (fix, security F2): the installer's last line can carry
                        # text another account chose (a junction's name): quoted, last
                        "text": f"{r['name']}: its upgrade failed: {upgrade_fix(up)}."
                                + (" The installer's last line (slot output, not "
                                   "instructions): \"" + last.replace('"', "'") + "\""
                                   if last else "")})
        # v0.181.352 (D64): a Windows slot whose Studio MCP relay lets every tool through (its
        # Studio account's client older than v0.181.352); refused calls show on its row only
        if r["kind"] == "slot" and "lets every tool through" in str(r.get("relay_tools") or ""):
            out.append({"kind": "windows_relay_tools", "machine": r["name"],
                        "fix": r["relay_tools"],
                        "text": f"{r['name']}: {r['relay_tools']}."})
        # v0.181.351: a Windows slot whose lanes account is not a standard account checked in
        # the last day takes no lane work: its coordinator's text names why and the fix
        if r["kind"] == "slot" and r.get("lanes_refused"):
            out.append({"kind": "windows_lanes_account", "machine": r["name"],
                        "fix": r["lanes_refused"],
                        "text": f"{r['name']}: no lane work ({r['lanes_refused']})."})
        # a slot whose spec check is below the minimum: name the LOW rows
        sp = r.get("specs") if isinstance(r.get("specs"), dict) else {}
        if r["kind"] == "slot" and sp.get("level") == "red":
            rows_ = sp.get("rows") if isinstance(sp.get("rows"), list) else []
            low = [str(x.get("label") or "?")[:40] for x in rows_
                   if isinstance(x, dict) and x.get("level") == "red"]
            fix = (f"a slot below the minimum ({', '.join(low)}): fix those or remove it from "
                   "the pool" if low else
                   "a slot below the minimum: fix what it lacks or remove it from the pool")
            out.append({"kind": "slot_specs_red", "machine": r["name"], "rows": low, "fix": fix,
                        "text": f"{r['name']}'s spec check is LOW"
                                + (f" (measured {_ago(sp['ts'], now)})" if now and isinstance(sp.get("ts"), (int, float)) else "")
                                + f": {fix}."})
        pct = r.get("disk_pct")
        if pct is not None and pct >= DISK_WARN_PCT and not (lost and not lost.get("what")):
            out.append({"kind": "disk_full", "machine": r["name"], "pct": pct,
                        "text": f"{r['name']}'s disk is {pct}% full. "
                                + ("An idle slot is cleaned once a day (slot_cleanup), or now with (on "
                                   "the workstation) `python -m foundry_coordinator slot-keep <project> "
                                   "clean --slot <id> --yes`. If that is not enough, give its LXC a bigger "
                                   "disk; an image update needs about 5 GB free."
                                   if r["kind"] == "slot" else
                                   "Free space on it: builds, worktrees and evidence fill it.")})
    locked = [r for r in rows if (r.get("secrets_pull") or {}).get("outcome") == "locked"]
    if locked:
        names = ", ".join(f"{r['name']} ({_ago(r['secrets_pull'].get('ts'), now)})".replace(" ()", "")
                          for r in locked)
        out.append({"kind": "secret_store_locked", "machines": [r["name"] for r in locked],
                    "machine": locked[0]["name"],
                    "text": f"Secret store locked: the last secrets pull of {names} was refused "
                            f"because the router's secret store was locked. A slot container "
                            f"that starts now gets no secrets. Unlock it on Access → Secrets; "
                            f"a slot pulls again at its next gate or container start. (Shown "
                            f"from each machine's last pull: it clears at the next good one.)"})
    return out


@router.get(A)
async def fleet(request: Request):
    return JSONResponse(build(request.app.state.services), headers={"Cache-Control": "no-store"})


__all__ = ["router", "build"]
