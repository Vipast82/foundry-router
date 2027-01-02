"""What the dashboard page keeps on the router (v0.181.402, docs/DASHBOARD.md): the saved layouts,
which every browser can show, and the settings that hold for all of them.

A layout is names of panels, their widths and switches, nothing else; it is checked against the
lists below before it is kept, and again when it is read. It lies in the database beside the
header's logo (table kv). An older release does not know it and leaves it alone.

v0.181.427: a layout has an arrangement for wide windows (panels, mini) and one for tall ones (tall:
{panels, mini}, or null while nobody made one: the page works it out of the other). A height of 0
means that the panel is as high as its content. Each layout is kept twice: `full`, and `layout` as
the releases before know it, so that going back keeps them. Those replace both when they save.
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
MAX_ROWS = 24                   # the height of a panel set by hand; before v0.181.427 it was 9
MAX_BODY = 16_000
NAME = 40                       # characters in a layout's name
PANELS = ("flow", "reqs", "tps", "models", "tools", "data", "usage", "health", "slots", "latency",
          "spend", "memory", "queue", "log", "cache")
NEW_PANELS = ("cache",)         # the releases before v0.181.432 know nothing of these
# heights for the releases before v0.181.427, which know no "as high as its content"
OLD_ROWS = {"flow": 6, "reqs": 3, "tps": 3, "models": 3, "tools": 3, "data": 3}
OLD_MOST = 9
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


def _names(v: dict, key: str, known: tuple) -> list:
    got = v.get(key) or []
    if not isinstance(got, list) or any(not isinstance(x, str) or x not in known for x in got):
        raise BadLayout(f"{key} names something this router does not know")
    return [x for x in known if x in got]


def _panels(v: dict, least: int) -> list:
    if not isinstance(v.get("panels"), list) or len(v["panels"]) > len(PANELS):
        raise BadLayout("panels is a list of [name, width, height]")
    panels = []
    for p in v["panels"]:
        if not isinstance(p, (list, tuple)) or len(p) != 3 or not isinstance(p[0], str) or \
                p[0] not in PANELS or p[0] in [q[0] for q in panels]:
            raise BadLayout("panels names something this router does not know, or twice")
        w, h = p[1], p[2]
        if type(w) is not int or type(h) is not int or not 3 <= w <= 12 or not least <= h <= MAX_ROWS:
            raise BadLayout(f"a panel is 3 to 12 wide and 1 to {MAX_ROWS} high, or 0 for as high as its content")
        panels.append([p[0], w, h])
    return panels


def clean_layout(v: Any) -> dict:
    """The layout with known names and sizes only; BadLayout says what is wrong with it. One without
    `tall` is from a release before v0.181.427: nobody could set a height there, so its panels
    become as high as their content."""
    if not isinstance(v, dict):
        raise BadLayout("a layout is an object")
    unknown = set(v) - {"panels", "mini", "tall", "gone", "off", "compact", "wall"}
    if unknown:
        raise BadLayout("not a part of a layout: " + _words(unknown))
    tall = v.get("tall")
    if tall is not None:
        if not isinstance(tall, dict) or set(tall) - {"panels", "mini"}:
            raise BadLayout("tall is {panels, mini}")
        tall = {"panels": _panels(tall, 0), "mini": _names(tall, "mini", PANELS)}
    panels = _panels(v, 0 if "tall" in v else 1)
    if "tall" not in v:
        panels = [[n, w, 0] for n, w, _ in panels]
    off = v.get("off") or []
    if not isinstance(off, list) or len(off) > MAX_OFF or \
            any(not isinstance(x, str) or not x.isprintable() or not 1 <= len(x) <= 90 or
                not (x in ("m", "t", "r") or x.startswith("model:")) for x in off):
        raise BadLayout(f"off is a list of at most {MAX_OFF} layers and models")
    return {"panels": panels, "mini": _names(v, "mini", PANELS), "tall": tall,
            "gone": _names(v, "gone", PARTS), "off": sorted(set(off)),
            "compact": v.get("compact") is True, "wall": v.get("wall") is True}


def old_layout(v: dict) -> dict:
    """A clean layout as the releases before v0.181.427 know it: the one for wide windows."""
    return {**{k: x for k, x in v.items() if k != "tall"},
            "mini": [n for n in v["mini"] if n not in NEW_PANELS],
            "panels": [[n, w, min(h or OLD_ROWS.get(n, 2), OLD_MOST)] for n, w, h in v["panels"] if n not in NEW_PANELS]}


def _kept(v: Any) -> dict:
    """What lies in the database, in the newest form of it that this release can read."""
    if "full" in v:
        try:
            return clean_layout(v["full"])
        except BadLayout:                       # a newer release wrote it
            pass
    return clean_layout(v.get("layout"))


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
            out.append({"name": clean_name(name), "layout": _kept(v), "at": v.get("at")})
        except (BadLayout, AttributeError, TypeError):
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
    d[name] = {"layout": old_layout(layout), "full": layout, "at": round(time.time(), 1)}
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
