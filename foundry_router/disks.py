"""Every machine's disk on one page (v0.181.411, Logs -> Storage): what takes the room, how fast it
grows, when it is full, and an alert before that.

It looks and warns. Nothing here deletes anything, and nothing here opens a connection to a machine. What
the machines themselves may remove (v0.181.414) is off as delivered, and is listed first (`cleanups`):

  router      its data folder (storage.py), and what the script on its machine measured: Docker's
              images and build cache, what the containers wrote (install/router-storage.sh, host_box.py)
  pc:<host>   the `disk` block of the Foundry Client's heartbeat; without one, what the coordinator says
  slot:<...>  what the coordinator reads on its slots
  archive     free room over the archive's own connection, and what the router wrote there

One reading a day is kept for each disk (`disk_readings`, KEEP_DAYS). The day's lowest use counts, so a
file that comes and goes within a day is no growth. `pace` says how much a disk grows: use that was
given back again does not count, and neither does one odd day. A date needs NEED_DAYS of readings.
An alert needs a reading that is fresh and says when it was taken."""
from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
from statistics import median
from typing import Optional

from . import history, host_box, storage

log = logging.getLogger(__name__)

GB = 1e9
DAY = 86400
KEEP_DAYS = 90
NEED_DAYS = 14                 # days with a reading before a date is given
WINDOW_DAYS = 21               # what a date is made of
FRESH_S = 26 * 3600            # a reading older than this: no date, no alert
HOST_OLD_S = 48 * 3600         # the script on the router's machine runs once a day
SETTLE_S = 2 * 3600            # after a start, before "the script stopped" is said
GONE_DAYS = 14                 # a machine that says nothing stays on the page this long
MOST = 1 << 60                 # no disk is larger than this
FAR_DAYS = 365                 # a date further off than this is no date
CRITICAL_DAYS = 3
SHOW_ITEMS = 40
SMALL = 50_000_000             # an item under this is left out of the list
KIND = "storage"
_ID = re.compile(r"[^A-Za-z0-9._/:-]+")
_archive: dict = {"at": 0.0, "free": None, "total": None, "error": "", "running": False}
_lock = threading.Lock()
_started = time.time()


def ensure(db) -> None:
    db.execute("CREATE TABLE IF NOT EXISTS disk_readings (machine TEXT, day TEXT, at REAL, total INTEGER, "
               "used INTEGER, low_used INTEGER, items TEXT, PRIMARY KEY (machine, day))")


def _n(v) -> Optional[int]:
    """A size: a whole number that is not negative, or None."""
    return int(v) if type(v) in (int, float) and 0 <= v <= MOST else None       # (never true of "not a number")


def _pct(v) -> Optional[float]:
    return round(float(v), 1) if type(v) in (int, float) and 0 <= v <= 100 else None


def _t(v, now: float) -> Optional[float]:
    """A time of measuring, never later than now."""
    return min(float(v), now) if type(v) in (int, float) and 0 < v <= 1e12 else None


def _s(v, n: int) -> str:
    return "".join(c for c in str(v or "") if c.isprintable())[:n]


def _mid(*parts) -> str:
    return _ID.sub("-", ":".join(str(p) for p in parts))[:120]


def clean_report(raw, now: Optional[float] = None) -> list:
    """The `disk` block of a client's heartbeat, as it is kept: [{disk, total, free, at, items}]."""
    now = time.time() if now is None else now
    out = []
    for d in raw[:6] if isinstance(raw, list) else []:
        if not isinstance(d, dict) or _n(d.get("total")) is None or _n(d.get("free")) is None:
            continue
        out.append({"disk": _s(d.get("disk"), 40), "total": _n(d["total"]), "free": _n(d["free"]),
                    "at": _t(d.get("at"), now), "items": clean_items(d.get("items"), now)})
    return out


def clean_items(raw, now: float) -> list:
    out = []
    for i in raw[:80] if isinstance(raw, list) else []:
        if not isinstance(i, dict) or not _s(i.get("key"), 100):
            continue
        out.append({"key": _ID.sub("-", _s(i["key"], 100)), "label": _s(i.get("label") or i["key"], 120),
                    "bytes": _n(i.get("bytes")), "at": _t(i.get("at"), now),
                    **({"error": _s(i["error"], 200)} if i.get("error") else {}),
                    **({"part": True} if i.get("part") is True else {})})
    return out


CLEANUPS = {"update_backups": "Copies of the coordinator's database made before updates",
            "sprint_folders": "Folders of finished sprints", "pictures": "Old pictures of Meridian's sessions"}


def clean_cleanup(raw, now: Optional[float] = None, project: str = "") -> list:
    """What a machine says about its own clean-ups, as it is kept: [{what, on, keep, at, rows, more, error,
    cleaned}]; a row is {name, bytes, at, go, why}."""
    now = time.time() if now is None else now
    out = []
    for c in raw[:4] if isinstance(raw, list) else []:
        if not isinstance(c, dict) or c.get("what") not in ("update_backups", "sprint_folders"):
            continue
        rows = [{"name": _s(r.get("name"), 80), "bytes": _n(r.get("bytes")), "at": _t(r.get("at"), now),
                 "go": r.get("go") is True, "why": _s(r.get("why"), 240)}
                for r in (c["rows"][:40] if isinstance(c.get("rows"), list) else []) if isinstance(r, dict)]
        done = c.get("cleaned") if isinstance(c.get("cleaned"), dict) else {}
        out.append({"what": c["what"], "on": c.get("on") is True, "keep": _n(c.get("keep")), "at": _t(c.get("at"), now),
                    "rows": rows, "more": _n(c.get("more")) or 0, "error": _s(c.get("error"), 240),
                    "cleaned": {"at": _t(done.get("at"), now), "n": _n(done.get("n")) or 0, "bytes": _n(done.get("bytes")) or 0}
                    if _t(done.get("at"), now) else None, **({"project": _s(project, 60)} if project else {})})
    return out


# -- what each machine says -----------------------------------------------------------

def _row(mid: str, kind: str, name: str, **kw) -> dict:
    return {"id": mid, "kind": kind, "name": name, "total": None, "free": None, "used_pct": None,
            "at": None, "items": [], "notes": [], **kw}


def _router(svc, now: float) -> list:
    d = storage.disk(svc)
    r = _row("router", "router", "Router", where=d.get("where") or "")
    if d.get("error"):
        r["notes"].append("The data folder's disk could not be read: " + _s(d["error"], 160))
    else:
        r.update(total=d["total"], free=d["free"], at=now)
    scan = storage.folders(svc) or {}
    if scan.get("error"):
        r["notes"].append("The data folder could not be measured: " + _s(scan["error"], 160))
    at = scan.get("at")
    top, training = dict(scan.get("top") or {}), scan.get("training") or {}
    if training:
        top.pop("training", None)
        top.update({"training/" + k: v for k, v in training.items()})
    r["items"] = [{"key": _mid("data/" + k), "label": "data/" + _s(k, 100), "bytes": v, "at": at}
                  for k, v in top.items()]
    out = [r]
    h = host_box.status(storage.data_dir(svc), now)
    r["host"] = {k: h.get(k) for k in ("state", "at", "helper", "old_helper")}
    if h["state"] == "none":
        return out
    for i in h["items"]:
        r["items"].append(i)
    for x in h["errors"]:
        r["items"].append({"key": x["key"], "label": x["label"], "bytes": None, "at": h["at"], "error": x["error"]})
    # Docker's own disk, when it is not the one the data folder is on
    for x in h["disks"]:
        if x["what"] == "docker" and r["total"] and abs(x["total"] - r["total"]) > max(1e8, r["total"] * 0.01):
            out.append(_row("router:docker", "router", "Router: Docker's disk", total=x["total"], free=x["free"],
                            at=h["at"], where=x["path"]))
            ours = {i["key"] for i in h["items"]} | {x["key"] for x in h["errors"]}
            out[-1]["items"] = [i for i in r["items"] if i["key"] in ours]
            r["items"] = [i for i in r["items"] if i["key"] not in ours]
            break
    return out


def _machines(svc, now: float) -> list:
    """The workstations and slots, from the heartbeats of the owner's own machines."""
    try:
        sources = [s for s in svc.control.sources() if not (s.get("detail") or {}).get("user_key")]
    except Exception:                                            # noqa: BLE001
        log.exception("the machines' heartbeats could not be read")
        return []
    rows: dict = {}
    for s in sources:
        det = s.get("detail") if isinstance(s.get("detail"), dict) else {}
        host = _s(s.get("host") or s.get("source_id") or "?", 60)
        if s.get("kind") != "client" or not isinstance(det.get("disk"), list):
            continue
        for i, d in enumerate(det["disk"]):
            mid = _mid("pc", host.lower(), *([d.get("disk") or i] if i else []))
            rows[mid] = _row(mid, "workstation", host + (f" ({d['disk']})" if i and d.get("disk") else ""),
                             total=d.get("total"), free=d.get("free"), at=d.get("at"), where=d.get("disk") or "",
                             items=[dict(x) for x in d.get("items") or []], heard=_t(s.get("last_seen"), now))
    slots: dict = {}
    for s in sources:
        if s.get("kind") != "coordinator":
            continue
        det = s.get("detail") if isinstance(s.get("detail"), dict) else {}
        tracks = det.get("tracks") if isinstance(det.get("tracks"), dict) else {}
        host, seen = _s(s.get("host") or s.get("source_id") or "?", 60), _t(s.get("last_seen"), now)
        for pid, st in sorted(tracks.items()):
            if not isinstance(st, dict):
                continue
            j = st.get("junction") if isinstance(st.get("junction"), dict) else {}
            mid = _mid("pc", host.lower())
            if mid not in rows and _n(j.get("free_gb")) is not None:
                rows[mid] = _row(mid, "workstation", host, heard=seen, at=_t(seen, now) if _n(j.get("total_gb")) else None,
                                 **_gib(j), used_pct=_pct(j.get("disk_pct")),
                                 notes=["Only its free room: the Foundry Client there does not say what takes the "
                                        "room (it is older than v0.181.411, or not running)."])
            for sid, x in (st.get("slots") or {}).items() if isinstance(st.get("slots"), dict) else ():
                if not isinstance(x, dict) or _pct(x.get("disk_pct")) is None:
                    continue
                mid = _mid("slot", pid, sid)
                if mid in slots and (slots[mid]["heard"] or 0) >= (seen or 0):
                    continue
                slots[mid] = _row(mid, "slot", _s(sid, 60), project=_s(pid, 60), heard=seen,
                                  at=_t(x.get("disk_at"), now), used_pct=_pct(x.get("disk_pct")), **_gib(x))
    # one slot that two projects use is one disk: the newest reading of it, always under the first one's name
    names: dict = {}
    for mid in sorted(slots):
        r = slots[mid]
        k = (r["name"], r["total"]) if r["total"] else (r["id"],)
        if k not in names:
            names[k] = r
        elif (r["at"] or 0) > (names[k]["at"] or 0):
            names[k] = {**r, "id": names[k]["id"], "project": names[k]["project"]}
    return sorted(rows.values(), key=lambda r: r["name"].lower()) + sorted(names.values(), key=lambda r: r["name"])


def cleanups(svc, now: float) -> list:
    """The clean-ups of the owner's own machines, with the lists they made. Reads what is known."""
    out = []
    h = host_box.status(storage.data_dir(svc), now)
    c, p = _cfg(svc), h.get("pictures")
    row = {"what": "pictures", "machine": "Router", "on": c.clean_meridian_images, "days": c.meridian_images_days,
           "at": h["at"] if p else None, "rows": [], "more": 0, "error": "", "cleaned": _pictures_cleaned(svc),
           "state": "none" if h["state"] == "none" else "old" if h["state"] == "old" or h["old_helper"] else "ok"}
    if p:
        row["rows"] = [{"name": r["name"], "bytes": r["bytes"], "at": _t(r["at"], now), "files": r["files"], "go": True,
                        "why": f"older than {p['days']} day{'' if p['days'] == 1 else 's'}"} for r in p["rows"]]
        row["listed_days"], row["sum"], row["links"] = p["days"], p["sum"], p["links"]
        row["more"] = max(0, ((p["sum"] or {}).get("sessions") or 0) - len(p["rows"]))
    row["error"] = "; ".join(x["error"] for x in h["errors"] if x["label"].endswith("old pictures"))[:240]
    if p and p["sum"] is None and not row["error"]:              # never "nothing there" for "not known"
        row["error"] = "the script gave no figures"
    out.append(row)
    try:
        sources = [s for s in svc.control.sources() if not (s.get("detail") or {}).get("user_key")]
    except Exception:                                            # noqa: BLE001
        log.exception("the machines' heartbeats could not be read")
        return out
    got: dict = {}
    for s in sorted(sources, key=lambda s: s.get("last_seen") or 0):
        det = s.get("detail") if isinstance(s.get("detail"), dict) else {}
        host = _s(s.get("host") or s.get("source_id") or "?", 60)
        found = clean_cleanup(det.get("cleanup"), now) if s.get("kind") == "client" else []
        if s.get("kind") == "coordinator" and isinstance(det.get("tracks"), dict):
            for pid, st in sorted(det["tracks"].items()):
                found += clean_cleanup(st.get("cleanup"), now, str(pid)) if isinstance(st, dict) else []
        for x in found:                                  # (the newest word of each)
            got[(x["what"], host.lower(), x.get("project"))] = {**x, "machine": host, "heard": _t(s.get("last_seen"), now)}
    return out + [got[k] for k in sorted(got, key=str)]


def _pictures_cleaned(svc) -> Optional[dict]:
    try:
        got = json.loads(svc.db.kv_get("disks.pictures_cleaned") or "null")
    except Exception:                                            # noqa: BLE001
        return None
    return got if isinstance(got, dict) else None


def _note_pictures(svc, now: float) -> None:
    """What the script removed goes to the event log, once for each run that removed something."""
    did = host_box.removals(storage.data_dir(svc))
    if not did:
        return
    try:
        told = json.loads(svc.db.kv_get("disks.pictures_told") or "[]")
        told = told if isinstance(told, list) else []
    except ValueError:
        told = []
    new = [d for d in did if d["at"] not in told]
    if not new:
        return
    for d in new:
        svc.db.log_event("info", "storage", f"removed {d['n']} old pictures of Meridian's sessions, {_g(d['bytes'])} "
                                            "(install/router-storage.sh)")
    svc.db.kv_set("disks.pictures_cleaned", json.dumps({**did[-1], "at": min(did[-1]["at"], now)}))
    svc.db.kv_set("disks.pictures_told", json.dumps([d["at"] for d in did]))


def _gib(x: dict) -> dict:
    def size(v):
        return _n(v * 2 ** 30) if _n(v) is not None else None
    return {"total": size(x.get("total_gb")) or None, "free": size(x.get("free_gb"))}


def _remembered(svc) -> dict:
    try:
        got = json.loads(svc.db.kv_get("disks.known") or "{}")
    except Exception:                                            # noqa: BLE001
        return {}
    return got if isinstance(got, dict) else {}


def _remember(svc, rows: list, now: float) -> None:
    """The last figures of each workstation and slot, for when it says nothing."""
    known = {k: v for k, v in _remembered(svc).items() if now - v["at"] < GONE_DAYS * DAY}
    for r in rows:
        if r["kind"] in ("workstation", "slot") and r["at"] and r["total"] and r["free"] is not None:
            known[r["id"]] = {k: r.get(k) for k in ("kind", "name", "project", "where", "total", "free", "at")}
    svc.db.kv_set("disks.known", json.dumps(known))


def _silent(svc, rows: list, now: float) -> list:
    here = {r["id"] for r in rows}
    return [_row(k, v["kind"], v["name"], **{x: v.get(x) for x in ("project", "where", "total", "free", "at")},
                 notes=["It says nothing about its disk now; these are its last figures."])
            for k, v in _remembered(svc).items() if k not in here and now - v["at"] < GONE_DAYS * DAY]


def _archive_row(svc, now: float) -> Optional[dict]:
    """The archive as the last look found it (`look_at_archive` goes there, never a page)."""
    from . import training_archive, training_vault
    d = training_archive.destination(svc)
    if d is None:
        return None
    r = _row("archive", "archive", "Training archive", where=d.describe(),
             total=_archive["total"], free=_archive["free"], at=_archive["at"] or None)
    if _archive["error"]:
        r["notes"].append(_archive["error"])
    elif not _archive["at"]:
        r["notes"].append("Not looked at since the router started; it is asked once an hour.")
    r["notes"].append("Only what Foundry can see: the free room, and what Foundry wrote. Not the disks' health.")
    words = {"dataset": "Dataset versions", "prepared": "Prepared store, dated copies", "capture": "Captured calls"}
    try:
        rows = svc.db.query("SELECT kind, SUM(bytes) AS b, COUNT(*) AS n, MAX(verified_at) AS t FROM archive_segments "
                            "WHERE archive_id=? GROUP BY kind", (training_vault.remembered_id(svc.db),))
    except Exception:                                            # noqa: BLE001  (no archive was ever written)
        rows = []
    r["items"] = [{"key": _mid("archive/" + str(x["kind"])), "bytes": int(x["b"] or 0), "at": now,
                   "label": words.get(x["kind"], str(x["kind"]).replace("_", " ").capitalize()) + f" ({x['n']} files)"}
                  for x in rows]
    return r


def look_at_archive(svc, wait: float = 45.0) -> None:
    """In a thread of its own: a server that hangs holds nothing up."""
    with _lock:
        if _archive["running"]:
            return
        _archive["running"] = True

    def go():
        try:
            _ask_archive(svc)
        except Exception:                                        # noqa: BLE001
            log.exception("the archive's free room could not be read")
        finally:
            _archive["running"] = False
    t = threading.Thread(target=go, name="foundry-archive-room", daemon=True)
    t.start()
    t.join(wait)


def _ask_archive(svc) -> None:
    from . import training_archive
    d = training_archive.destination(svc)
    if d is None:
        _archive.update(at=0.0, free=None, total=None, error="")
        return
    free, total = d.room()
    if free is None:
        _archive.update(error="The archive could not be reached, so its free room is not known"
                              + (" now; the figure is the last one." if _archive["at"] else "."))
    else:
        _archive.update(at=time.time(), free=free, total=total, error="")


def machines(svc, now: Optional[float] = None) -> list:
    now = time.time() if now is None else now
    rows = _router(svc, now) + _machines(svc, now)
    rows += _silent(svc, rows, now)
    try:
        a = _archive_row(svc, now)
    except Exception:                                            # noqa: BLE001
        log.exception("the archive's figures could not be read")
        a = None
    rows += [a] if a else []
    for r in rows:
        if r["total"] and r["free"] is not None:
            r["used_pct"] = round(100.0 * (r["total"] - r["free"]) / r["total"], 1)
        r["fresh"] = r["at"] is not None and now - r["at"] <= FRESH_S
    return rows


# -- readings and the pace --------------------------------------------------------------

def _day(ts: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def record(svc, rows: list, now: float) -> None:
    """Today's reading of every disk that has a fresh one of today."""
    ensure(svc.db)
    for r in rows:
        if r["at"] is None or r["total"] is None or r["free"] is None or _day(r["at"]) != _day(now):
            continue
        used = max(0, r["total"] - r["free"])                    # (each at most MOST: it fits the table)
        items = json.dumps({i["key"]: i["bytes"] for i in r["items"] if i.get("bytes") is not None})
        svc.db.execute(
            "INSERT INTO disk_readings (machine, day, at, total, used, low_used, items) VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(machine, day) DO UPDATE SET at=excluded.at, total=excluded.total, used=excluded.used, "
            "low_used=MIN(low_used, excluded.used), items=excluded.items",
            (r["id"], _day(r["at"]), r["at"], r["total"], used, used, items))
    svc.db.execute("DELETE FROM disk_readings WHERE day < ?", (_day(now - KEEP_DAYS * DAY),))


def _ordinal(day: str) -> int:
    import datetime
    return datetime.date.fromisoformat(day).toordinal()


def readings(svc, machine: str) -> list:
    """[(day number, lowest use that day)], oldest first."""
    ensure(svc.db)
    return [(_ordinal(r["day"]), int(r["low_used"])) for r in svc.db.query(
        "SELECT day, low_used FROM disk_readings WHERE machine=? ORDER BY day", (machine,))]


def _pace(pts: list) -> float:
    """Bytes a day that stay. `pts` = [(day, used)], at least three."""
    n = len(pts)
    step = [(b[1] - a[1]) / (b[0] - a[0]) for a, b in zip(pts, pts[1:])]
    # one odd day (a folder of 19 GB appears, 80 GB are cleaned up) counts as an ordinary one
    mid = median(step)
    far = sorted(range(len(step)), key=lambda i: -abs(step[i] - mid))
    # (but not what a rise before it had brought: that comes and goes, and says nothing about growth)
    odd = far[0]
    risen = sum(max(0, b[1] - a[1]) for a, b in list(zip(pts, pts[1:]))[:odd])
    back = -(pts[odd + 1][1] - pts[odd][1])
    if abs(step[odd] - mid) > 2 * abs(step[far[1]] - mid) and not 0 < back <= 1.25 * risen:
        step[odd] = median(v for i, v in enumerate(step) if i != odd)
    use = [0.0]
    for (a, b), v in zip(zip(pts, pts[1:]), step):
        use.append(use[-1] + v * (b[0] - a[0]))
    # what was given back later is no growth
    for i in range(n - 2, -1, -1):
        use[i] = min(use[i], use[i + 1])
    x = [p[0] for p in pts]
    whole = median((use[j] - use[i]) / (x[j] - x[i]) for i in range(n) for j in range(i + 1, n))
    h = n // 2
    first, last = (use[h] - use[0]) / (x[h] - x[0]), (use[-1] - use[h]) / (x[-1] - x[h])
    return max(0.0, min(whole, first, last))         # it has to grow in both halves


def pace(points: list, today: Optional[int] = None) -> Optional[float]:
    """Bytes a day, or None without enough readings. The smaller of today's answer and the one that
    yesterday's readings gave: one new day alone makes no date."""
    today = points[-1][0] if today is None and points else today
    got = []
    for back in (0, 1):
        pts = [p for p in (points[:-1] if back else points) if p[0] > (today or 0) - back - WINDOW_DAYS]
        if len(pts) >= NEED_DAYS:
            got.append(_pace(pts))
    return min(got) if got else None


def forecast(points: list, free: Optional[int], fresh: bool, today: Optional[int] = None) -> dict:
    """{state: old | wait | steady | grows, have, need, per_day, days}. `days` only when it grows."""
    today = today or (points[-1][0] if points else 0)
    have = len([p for p in points if p[0] > today - WINDOW_DAYS])
    out = {"state": "wait", "have": have, "need": NEED_DAYS, "per_day": None, "days": None}
    if not fresh or free is None:
        return {**out, "state": "old"}
    v = pace(points, today)
    if v is None:
        return out
    out["per_day"] = round(v)
    days = free / v if v > 0 else math.inf
    if days > FAR_DAYS:
        return {**out, "state": "steady"}
    return {**out, "state": "grows", "days": int(days)}


def _changes(svc, machine: str, now: float) -> dict:
    """{item key: bytes more than about a week ago}, from the oldest reading of the last 8 days."""
    rows = svc.db.query("SELECT day, items, used FROM disk_readings WHERE machine=? AND day>=? AND day<? "
                        "ORDER BY day LIMIT 1", (machine, _day(now - 8 * DAY), _day(now)))
    if not rows:
        return {}
    try:
        was = json.loads(rows[0]["items"] or "{}")
    except ValueError:
        was = {}
    return {"since": rows[0]["day"], "used": rows[0]["used"], "items": was if isinstance(was, dict) else {}}


# -- limits and alerts --------------------------------------------------------------------

def _cfg(svc):
    return svc.config_store.config.storage


def free_limit(svc, machine: str) -> float:
    """Gigabytes that should stay free. The router's own is data_retention.warn_free_gb, as before."""
    if machine == "router":
        return float(svc.config_store.config.data_retention.warn_free_gb or 0)
    c = _cfg(svc)
    return float(c.free_limit_gb.get(machine, c.free_limit_default_gb))


def item_limit(svc, machine: str, key: str) -> float:
    return float(_cfg(svc).item_limits_gb.get(f"{machine}|{key}", 0) or 0)


def _g(b) -> str:
    return f"{b / GB:.1f} GB"


def judge(svc, rows: list, open_: frozenset = frozenset()) -> dict:
    """{alert key: (severity, title, detail)} of what is wrong now, by fresh readings only. One that is
    `open_` ends a little later than it began, so a disk at its limit does not alert every hour."""
    out: dict = {}
    warn = int(_cfg(svc).forecast_alert_days or 0)
    for r in rows:
        if not r["fresh"] or r["free"] is None:
            continue
        name, limit = r["name"], free_limit(svc, r["id"])
        more = 1.1 if f"storage:low:{r['id']}" in open_ else 1.0
        low = bool(limit) and r["free"] < limit * GB * more
        if r["id"] == "router":
            full = float(svc.config_store.config.data_retention.warn_used_pct or 0)
            low = low or bool(full) and (r["used_pct"] or 0) >= full - (2 if more > 1 else 0)
        if low:
            out[f"storage:low:{r['id']}"] = (
                "critical" if limit and r["free"] < limit * GB / 2 else "warning",
                f"{name}: {_g(r['free'])} free",
                f"The disk of {name} has {_g(r['free'])} free" + (f", under its limit of {limit:g} GB" if limit and
                                                                   r["free"] < limit * GB else "")
                + ". Logs -> Storage shows what takes the room."
                + (f" The history file goes on being filled until only {history.STOP_FREE / GB:g} GB are free."
                   if r["id"] == "router" and getattr(getattr(svc, "history", None), "on", False) else ""))
        f = r.get("forecast") or {}
        if warn and f.get("state") == "grows" and f["days"] < warn + (2 if f"storage:full:{r['id']}" in open_ else 0):
            out[f"storage:full:{r['id']}"] = (
                "critical" if f["days"] < CRITICAL_DAYS else "warning",
                f"{name}: full in about {f['days']} days",
                f"At {_g(f['per_day'])} a day the {_g(r['free'])} that are free last about {f['days']} days. "
                "Logs -> Storage shows what grows.")
        for i in r["items"]:
            lim = item_limit(svc, r["id"], i["key"])
            at = i.get("at")
            if lim and i.get("bytes") is not None and i["bytes"] > lim * GB and at and r["at"] - at <= 2 * DAY:
                out[f"storage:item:{r['id']}:{i['key']}"] = (
                    "warning", f"{name}: {i['label']} is over its limit",
                    f"{i['label']} takes {_g(i['bytes'])}; its limit is {lim:g} GB.")
    return out


def alerts(svc, rows: list, now: float) -> list:
    """Raise what is wrong, clear what is not any more. One that rests on a machine without a fresh
    reading stays as it is: nothing is known about it."""
    cc = getattr(svc, "control", None)
    if cc is None:
        return []
    on = _cfg(svc).alerts
    have = {a["dedupe_key"]: a for a in cc.db.query(
        "SELECT dedupe_key, severity, status FROM cc_alerts WHERE kind=? AND status IN "
        "('new','acknowledged','dismissed')", (KIND,))}
    want = judge(svc, rows, frozenset(have)) if on else {}
    # the script on the router's machine: only once it has reported, and not right after a start
    host = next((r.get("host") for r in rows if r["id"] == "router"), None) or {}
    if on and host.get("state") == "old" and now - _started > SETTLE_S:
        want["storage:host"] = ("warning", "The router's machine is no longer measured",
                                "install/router-storage.sh has reported nothing for two days, so Docker's part of the "
                                "disk is not known. On the router's machine: bash install/router-storage.sh status")
    for key, (sev, title, detail) in want.items():
        old = have.get(key)
        if old and old["status"] != "dismissed" and (old["severity"], sev) == ("warning", "critical"):
            cc._resolve(key, "it got worse")             # (said again, as what it is now)
        cc.raise_alert(key, KIND, sev, title, detail, {})
    fresh = {r["id"] for r in rows if r["fresh"]}
    here = {r["id"] for r in rows}
    # a thing is under its limit again only when a new size says so
    fine = {f"storage:item:{r['id']}:{i['key']}" for r in rows if r["fresh"] for i in r["items"]
            if i.get("bytes") is not None and i.get("at") and r["at"] - i["at"] <= 2 * DAY}
    for key in have:
        if key in want:
            continue
        if key == "storage:host":
            if not on or host.get("state") != "old":
                cc._resolve(key, "it reports again" if host.get("state") == "ok" else "no longer watched")
            continue
        rest = key.split(":", 2)[-1]
        mid = next((m for m in sorted(here, key=len, reverse=True) if rest == m or rest.startswith(m + ":")), None)
        thing = key.startswith("storage:item:")
        if thing and mid and not item_limit(svc, mid, rest[len(mid) + 1:]):
            cc._resolve(key, "it has no limit any more")
        elif not on or mid is None or (key in fine if thing else mid in fresh):
            cc._resolve(key, "alerts about storage are off" if not on else
                        "that machine is no longer here" if mid is None else
                        "it is under its limit again" if thing else "there is room again")
    return sorted(want)


def _finish(svc, rows: list, now: float) -> list:
    for r in rows:
        r["points"] = readings(svc, r["id"])
        r["forecast"] = forecast(r["points"], r["free"], r["fresh"], _ordinal(_day(now)))
    return rows


def tick(svc, now: Optional[float] = None) -> list:
    """The hourly pass: look at the archive, keep today's readings, raise and clear alerts."""
    now = time.time() if now is None else now
    storage.folders(svc)
    _note_pictures(svc, now)
    look_at_archive(svc)
    rows = machines(svc, now)
    _remember(svc, rows, now)
    record(svc, rows, now)
    return alerts(svc, _finish(svc, rows, now), now)


def report(svc, now: Optional[float] = None) -> dict:
    """What the page shows. Reads what is known; asks no machine."""
    now = time.time() if now is None else now
    out = []
    for r in _finish(svc, machines(svc, now), now):
        was = _changes(svc, r["id"], now)
        seen: dict = {}
        for i in sorted(r.pop("items"), key=lambda i: (-(i.get("bytes") or 0), i["key"])):
            before = (was.get("items") or {}).get(i["key"])
            lim = item_limit(svc, r["id"], i["key"])
            if i["key"] in seen or (not i.get("error") and not lim and (i.get("bytes") or 0) < SMALL):
                continue
            seen[i["key"]] = {**i, "limit_gb": lim, "over": bool(lim and (i.get("bytes") or 0) > lim * GB),
                              "change": i["bytes"] - before if i.get("bytes") is not None and _n(before) is not None
                              else None}
        pts = r.pop("points")
        # what could not be measured always shows, whatever the length of the list
        items = [i for i in seen.values() if not i.get("error")][:SHOW_ITEMS]
        r.update(items=items + [i for i in seen.values() if i.get("error")], left_out=len(seen) - SHOW_ITEMS
                 if len(seen) > SHOW_ITEMS else 0, since=was.get("since"),
                 days=[[d, u] for d, u in pts][-60:], free_limit_gb=free_limit(svc, r["id"]),
                 low=bool(storage.low(svc.config_store.config.data_retention, storage.disk(svc)))
                 if r["id"] == "router" else bool(r["free"] is not None and free_limit(svc, r["id"])
                                                  and r["free"] < free_limit(svc, r["id"]) * GB))
        if r["id"] == "router":
            last = next((h for h in storage.history(svc) if h.get("freed")), None)
            if last:
                r["last_cleanup"] = {"label": _s(last.get("label") or last.get("key"), 100), "freed": last["freed"],
                                     "at": last.get("finished") or last.get("started")}
        out.append(r)
    c, t = _cfg(svc), svc.config_store.config.training_capture
    # each build of the dataset writes gigabytes, here and on the archive; only said, never changed
    advice = {"hours": t.prep_hours, "keep": t.prep_keep_versions} if t.enabled and t.prep_hours and (
        t.prep_hours < 168 or t.prep_keep_versions > 1) else None
    return {"advice": advice, "machines": out, "now": now, "cleanups": cleanups(svc, now), "settings": {
        "clean_meridian_images": c.clean_meridian_images, "meridian_images_days": c.meridian_images_days,
        "alerts": c.alerts, "forecast_alert_days": c.forecast_alert_days,
        "free_limit_default_gb": c.free_limit_default_gb, "free_limit_gb": dict(c.free_limit_gb),
        "item_limits_gb": dict(c.item_limits_gb)}, "need_days": NEED_DAYS}
