"""What the dashboard page keeps on the router (v0.181.402, docs/DASHBOARD.md): the saved layouts,
which every browser can show, and the settings that hold for all of them.

A layout is names of panels, their widths and switches, nothing else; it is checked against the
lists below before it is kept, and again when it is read. It lies in the database beside the
header's logo (table kv). An older release does not know it and leaves it alone.
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

log = logging.getLogger(__name__)

LAYOUTS_KEY = "dash_layouts"
SETTINGS_KEY = "dash_settings"
MAX_LAYOUTS = 30
MAX_BODY = 16_000
NAME = 40                       # characters in a layout's name
PANELS = ("flow", "reqs", "tps", "models", "tools", "data", "usage", "health", "slots", "latency",
          "spend", "memory", "queue", "log")
# parts of the top of the page that can be switched off one by one. Customize and Hide controls
# are not in here: there is always a way back.
PARTS = ("menu", "title", "speed", "motion", "chips", "min", "style", "mode", "tick",
         "pages")
READY = ("Everything", "Speed", "Tools and data", "Sprints", "Wall screen")
FIRST_PAGES = ("Overview", "Dashboard")
STYLES = ("forge", "reactor", "city", "glass", "terminal", "metro")      # dash_looks.js, styles.css
# light or dark where nobody chose: "own" is as each style was drawn, "device" as the device says
MODES = ("own", "light", "dark", "device")
MODE_START = "own"              # until somebody sets it
MAX_OFF = 60                    # models and layers that are switched off


class BadLayout(ValueError):
    pass


def _words(names) -> str:
    """Names somebody sent, short and printable, to say them back."""
    return ", ".join(sorted(str(n).encode("ascii", "replace").decode() for n in names))[:120]


def clean_name(v: Any) -> str:
    name = " ".join(str(v if isinstance(v, str) else "").split())
    if not name or len(name) > NAME or not name.isprintable():
        raise BadLayout(f"a layout needs a name of 1 to {NAME} characters")
    if name.casefold() in {r.casefold() for r in READY}:
        raise BadLayout(f"{name} is the name of a ready-made layout: choose another one")
    return name


def clean_layout(v: Any) -> dict:
    """The layout with known names and sizes only; BadLayout says what is wrong with it."""
    if not isinstance(v, dict):
        raise BadLayout("a layout is an object")
    unknown = set(v) - {"panels", "mini", "gone", "off", "compact", "wall"}
    if unknown:
        raise BadLayout("not a part of a layout: " + _words(unknown))

    def names(key: str, known: tuple) -> list:
        got = v.get(key) or []
        if not isinstance(got, list) or any(x not in known for x in got if isinstance(x, str)) or \
                any(not isinstance(x, str) for x in got):
            raise BadLayout(f"{key} names something this router does not know")
        return [x for x in known if x in got]
    panels = []
    if not isinstance(v.get("panels"), list) or len(v["panels"]) > len(PANELS):
        raise BadLayout("panels is a list of [name, width, height]")
    for p in v["panels"]:
        if not isinstance(p, (list, tuple)) or len(p) != 3 or not isinstance(p[0], str) or \
                p[0] not in PANELS or p[0] in [q[0] for q in panels]:
            raise BadLayout("panels names something this router does not know, or twice")
        w, h = p[1], p[2]
        if type(w) is not int or type(h) is not int or not 3 <= w <= 12 or not 1 <= h <= 9:
            raise BadLayout("a panel is 3 to 12 wide and 1 to 9 high")
        panels.append([p[0], w, h])
    off = v.get("off") or []
    if not isinstance(off, list) or len(off) > MAX_OFF or \
            any(not isinstance(x, str) or not x.isprintable() or not 1 <= len(x) <= 90 or
                not (x in ("m", "t", "r") or x.startswith("model:")) for x in off):
        raise BadLayout(f"off is a list of at most {MAX_OFF} layers and models")
    return {"panels": panels, "mini": names("mini", PANELS), "gone": names("gone", PARTS),
            "off": sorted(set(off)), "compact": v.get("compact") is True,
            "wall": v.get("wall") is True}


def _load(db, key: str) -> dict:
    try:
        d = json.loads(db.kv_get(key) or "{}")
        if not isinstance(d, dict):
            raise ValueError("not an object")
    except (ValueError, RecursionError):
        log.warning("the saved %s could not be read; its text is kept as %s_unread", key, key)
        if db.kv_get(key + "_unread") != db.kv_get(key):     # the next save would write over it
            db.kv_set(key + "_unread", db.kv_get(key))
        d = {}
    return d


def layouts(db) -> list:
    """The saved ones by name. One that a newer release wrote and this one does not know is left
    out of the list, and stays in the database."""
    out = []
    for name, v in _load(db, LAYOUTS_KEY).items():
        try:
            out.append({"name": clean_name(name), "layout": clean_layout((v or {}).get("layout")),
                        "at": (v or {}).get("at")})
        except (BadLayout, AttributeError):
            continue
    return sorted(out, key=lambda x: x["name"].casefold())


def settings(db) -> dict:
    d = _load(db, SETTINGS_KEY)
    first, style, mode = d.get("first_page"), d.get("style"), d.get("mode")
    return {"first_page": first if first in FIRST_PAGES else FIRST_PAGES[0],
            "style": style if style in STYLES else STYLES[0],
            "mode": mode if mode in MODES else MODE_START,
            "pages": d.get("pages") is True}


def _bad(text: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": text}, status_code=status)


async def _body(request: Request) -> dict:
    size = request.headers.get("content-length") or "0"
    if not size.isascii() or not size.isdigit() or int(size[:9]) > MAX_BODY:
        raise BadLayout("this layout is too large")
    raw = await request.body()
    if len(raw) > MAX_BODY:
        raise BadLayout("this layout is too large")
    try:
        b = json.loads(raw or b"{}")
    except (ValueError, RecursionError) as e:
        raise BadLayout("not JSON") from e
    if not isinstance(b, dict):
        raise BadLayout("not an object")
    return b


router = APIRouter()
_HEAD = {"Cache-Control": "no-store"}


def _all(db) -> JSONResponse:
    return JSONResponse({"layouts": layouts(db), "max": MAX_LAYOUTS}, headers=_HEAD)


@router.get("/admin/api/dash/layouts")
async def get_layouts(request: Request):
    return _all(request.app.state.services.db)


@router.post("/admin/api/dash/layouts")
async def save_layout(request: Request):
    """Keep a layout under a name ({name, layout}); one of the same name is replaced only with
    {replace: true}."""
    db = request.app.state.services.db
    try:
        b = await _body(request)
        name, layout = clean_name(b.get("name")), clean_layout(b.get("layout"))
    except BadLayout as e:
        return _bad(str(e))
    d = _load(db, LAYOUTS_KEY)                  # from here to the write nothing waits
    same = next((k for k in d if k.casefold() == name.casefold()), None)
    if same is not None and b.get("replace") is not True:
        return _bad(f"there is a layout named {same} already", 409)
    if same is None and len(d) >= MAX_LAYOUTS:
        return _bad(f"{MAX_LAYOUTS} layouts are kept: delete one first", 409)
    if same is not None:
        del d[same]
    d[name] = {"layout": layout, "at": round(time.time(), 1)}
    db.kv_set(LAYOUTS_KEY, json.dumps(d, ensure_ascii=False))
    db.log_event("info", "admin", f"the dashboard layout {name} was saved")
    return _all(db)


@router.post("/admin/api/dash/layouts/delete")
async def delete_layout(request: Request):
    db = request.app.state.services.db
    try:
        b = await _body(request)
    except BadLayout as e:
        return _bad(str(e))
    d = _load(db, LAYOUTS_KEY)
    if not isinstance(b.get("name"), str) or b["name"] not in d:
        return _bad("there is no layout of that name", 404)
    del d[b["name"]]
    db.kv_set(LAYOUTS_KEY, json.dumps(d, ensure_ascii=False))
    db.log_event("info", "admin", f"the dashboard layout {b['name']} was deleted")
    return _all(db)


@router.get("/admin/api/dash/settings")
async def get_settings(request: Request):
    return JSONResponse(settings(request.app.state.services.db), headers=_HEAD)


@router.post("/admin/api/dash/settings")
async def set_settings(request: Request):
    """What holds for every browser: {first_page: "Overview" | "Dashboard", style: one of STYLES,
    mode: one of MODES, pages: true for the style on the router's other pages too, all three for the
    browsers where nobody chose}. What is not sent stays as it is."""
    svc = request.app.state.services
    try:
        b = await _body(request)
    except BadLayout as e:
        return _bad(str(e))
    if set(b) - {"first_page", "style", "mode", "pages"}:
        return _bad("not a setting of the dashboard: " + _words(b))
    if "first_page" in b and b["first_page"] not in FIRST_PAGES:
        return _bad("first_page is one of: " + ", ".join(FIRST_PAGES))
    if "style" in b and b["style"] not in STYLES:
        return _bad("style is one of: " + ", ".join(STYLES))
    if "mode" in b and b["mode"] not in MODES:
        return _bad("mode is one of: " + ", ".join(MODES))
    if "pages" in b and not isinstance(b["pages"], bool):
        return _bad("pages is true or false")
    svc.db.kv_set(SETTINGS_KEY, json.dumps({**_load(svc.db, SETTINGS_KEY), **b}))      # only what somebody set
    new = settings(svc.db)
    svc.db.log_event("info", "admin", f"the first page is {new['first_page']}, the dashboard's style {new['style']} ({new['mode']}"
                     f"{', on the other pages too' if new['pages'] else ''})")
    return JSONResponse(new, headers=_HEAD)
