"""Answer a question from the phone (v0.181.413): buttons in an ntfy message about an open decision.

    offer()     what is added to the message of one alert, or None: at most three buttons, one for
                each of the decision's own options, and only when the message holds the whole question
                and every option. Anything else is answered on the page.
    press()     what a button's request does. The same way in as the page's own answer
                (control_center.create_action), so a question that changed, was answered or is no
                longer open is refused there.
    withdraw()  takes a message off the phone once its question is answered somewhere else.

A button holds a random code. The router keeps its hash and what it stands for: the place, the decision,
the hash of its question, the option and until when. The code opens nothing else and works once. It
travels in the request's body, so it is in no address and no access log. The router takes it from the
home network only.

Off until switched on for a place (`alerts.ways[].buttons`)."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

PATH = "/hooks/alert-answer"
MAX = 3                                   # ntfy shows no more
TEXT_MAX = 3000                           # bytes: ntfy takes 4,096, and the title counts for a reader
LABEL_MAX = 24
CLASSES = ("product_decision", "user_action")
# questions whose offered answers name something that is then done by hand
BY_HAND = frozenset({"obligation_conflict"})
# what a question holds up, by the start of its name: agreed checks that could not be run are
# answered on the page only
PAGE_ONLY = "checks_done:"
# the coordinator sends a question's first 1,500 characters and an option's first 300, without a mark
QUESTION_CUT, OPTION_CUT = 1500, 300
LIVE = ("accepted", "claimed", "queued", "delivered", "applied")
KEEP_S = 7 * 86400                        # a used or old button is remembered so long
TRIES = 3                                 # to take a message off the phone
_ORIGIN = re.compile(r"https?://[A-Za-z0-9.\-\[\]:]{1,200}\Z")
_CODE = re.compile(r"[A-Za-z0-9_-]{43}\Z")

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS al_buttons (
      id INTEGER PRIMARY KEY AUTOINCREMENT, code_hash TEXT UNIQUE, way TEXT, place TEXT, kind TEXT,
      project_id TEXT, task_id TEXT, decision_id TEXT, question_hash TEXT, option TEXT,
      created_ts REAL, expires_ts REAL, used_ts REAL, why TEXT)""",
]


@dataclass
class Offer:
    text: str
    actions: str
    ids: list


def _hash(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def origin(cfg) -> str:
    """Where the phone finds this router: the page's address without its path."""
    try:
        u = urlsplit(cfg.page_url or "")
        got = f"{u.scheme}://{u.netloc}"
    except ValueError:
        return ""
    return got if _ORIGIN.match(got) else ""


def why_not(al, cfg, way) -> str:
    """Why this place's messages carry no buttons although they are switched on ("" = they do)."""
    if way.kind != "ntfy":
        return "only the ntfy app has buttons"
    if not way.webhook_token:
        return "the topic has no access token: anybody who knows its name could answer"
    if not al.token_fits(way):
        return "the access token has to be typed again"
    host = (urlsplit(way.webhook_url).hostname or "").lower()
    if host == "ntfy.sh" or host.endswith(".ntfy.sh"):
        return "ntfy.sh is a public server: buttons need your own ntfy"
    if not origin(cfg):
        return "this page's address is not filled in below: the phone would not know where to answer"
    return ""


# ------------------------------------------------------------------------------ what is offered

def _label(n: int, option: str) -> str:
    """"1 approve": the option's first words, in letters that a header and ntfy's list of buttons
    take. The message has the whole option under the same number."""
    short = re.split(r"[:(;,]| - ", option, maxsplit=1)[0]
    short = " ".join(re.sub(r"[^A-Za-z0-9 ._+/-]", " ", short).split())
    if len(short) > LABEL_MAX:
        short = short[:LABEL_MAX + 1].rsplit(" ", 1)[0][:LABEL_MAX]
    return f"{n} {short}".strip()


def _place(al, way) -> str:
    """Topic, address and token as a hash: a button counts for this one place."""
    return hashlib.sha256(f"{al._where(way)}|{way.webhook_token or ''}".encode("utf-8", "replace")).hexdigest()


def _button(al, cfg, way, label: str, expires: float, **what) -> tuple:
    """(its text in the Actions header, its row's id)."""
    code = secrets.token_urlsafe(32)
    row = {"code_hash": _hash(code), "way": way.name, "place": _place(al, way), "created_ts": al.clock(),
           "expires_ts": expires, **what}
    rid = al.db.execute(f"INSERT INTO al_buttons ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                        tuple(row.values()))
    return f"http, {label}, {origin(cfg)}{PATH}, method=POST, body={code}, clear=true", rid


def _decision(db, alert: dict) -> Optional[dict]:
    r = db.query_one("SELECT data FROM cc_tasks WHERE project_id=? AND task_id=?",
                     (alert.get("project_id"), alert.get("task_id")))
    try:
        data = json.loads((r or {}).get("data") or "{}")
    except ValueError:
        return None
    did = str(alert.get("dedupe_key") or "").split(":", 3)[-1]
    return next((d for d in (data.get("decisions") if isinstance(data, dict) else None) or []
                 if isinstance(d, dict) and d.get("decision_id") == did and d.get("status") == "open"), None)


def _answered(db, alert: dict, did: str) -> bool:
    return bool(db.query_one(
        "SELECT 1 AS x FROM cc_actions WHERE project_id=? AND task_id=? AND kind='decision_answer' AND "
        f"status IN ({','.join('?' * len(LIVE))}) AND json_extract(payload, '$.decision_id')=?",
        (alert["project_id"], alert["task_id"], *LIVE, did)))


def offer(al, cfg, way, row: dict) -> Optional[Offer]:
    """The text and buttons of one waiting message, or None: it goes out as it is."""
    from .alerts import is_image_ask
    from .control_center import _hash as question_hash
    if not way.buttons or row.get("cls") not in CLASSES or not row.get("alert_id") or why_not(al, cfg, way):
        return None
    a = al.cc.alert(row["alert_id"])
    if not a or a["kind"] != "decision" or a["status"] not in ("new", "acknowledged"):
        return None
    d = _decision(al.db, a)
    if not d or d.get("kind") in BY_HAND or PAGE_ONLY in str(d.get("blocks") or "") or is_image_ask(d) or _answered(al.db, a, d["decision_id"]):
        return None
    options, question = d.get("options"), str(d.get("question") or "").strip()
    if not question or len(str(d.get("question"))) >= QUESTION_CUT or not isinstance(options, list) or not 1 <= len(options) <= MAX \
            or len(set(map(str, options))) != len(options):
        return None
    # ({...}: an option that wants words with it)
    if any(not isinstance(o, str) or not o.strip() or len(o) >= OPTION_CUT or "{" in o for o in options):
        return None
    now = al.clock()
    until = now + way.button_hours * 3600
    try:
        until = min(until, float(d.get("deadline_ts") or until))
    except (TypeError, ValueError):
        pass
    if until - now < 120:
        return None
    lines = [f"{a['project_id']} · {a['task_id']}", question, ""]
    lines += [f"{n}. {o}" for n, o in enumerate(options, 1)]
    lines += ["", f"The buttons work on the home network until {al.localtime(until):%a %H:%M}. Tap the "
                  "message for the page."]
    text = "\n".join(lines)
    if len(text.encode("utf-8")) > TEXT_MAX:
        return None
    made = [_button(al, cfg, way, _label(n, o), until, kind="decision", project_id=a["project_id"],
                    task_id=a["task_id"], decision_id=d["decision_id"],
                    question_hash=question_hash(d.get("question") or ""), option=o)
            for n, o in enumerate(options, 1)]
    return Offer(text, "; ".join(m[0] for m in made), [m[1] for m in made])


def offer_test(al, cfg, way, text: str) -> Optional[Offer]:
    """The test message's one button: it shows that the phone reaches this router."""
    if not way.buttons or why_not(al, cfg, way):
        return None
    act, rid = _button(al, cfg, way, "It reached me", al.clock() + 3600, kind="test")
    return Offer(f"{text} Press the button: it tries the way back to the router.", act, [rid])


def forget(al, ids: list) -> None:
    """The buttons of a message that was never sent."""
    for i in ids:
        al.db.execute("DELETE FROM al_buttons WHERE id=? AND used_ts IS NULL", (i,))


# ------------------------------------------------------------------------------ what a press does

def refused_address(svc, request) -> str:
    """Why this request does not come from the home network, or ""."""
    from . import proxy_trust
    from .owner_door import address_ok
    from .users import known_peer
    peer = known_peer(request)
    if proxy_trust.other_proxy(request, svc.config_store.config):
        return "it came through a proxy that is not one of the router's trusted ones"
    if proxy_trust.gateway_of(peer):
        return "it came from Docker's own gateway address, which can stand for any caller"
    return "" if address_ok(peer) else "it did not come from the home network"


def _say(al, way: str, ok: bool, what: str) -> None:
    al._put(f"button:{way}", {"ts": al.clock(), "ok": ok, "what": what[:200]})


def press(svc, code: str, where: str = "") -> tuple:
    """(status, a line for the phone). `where`: why the caller's address is refused."""
    al = svc.alerts
    b = al.db.query_one("SELECT * FROM al_buttons WHERE code_hash=?", (_hash(code),)) \
        if _CODE.match(code or "") else None
    if b is None:
        return 404, "this button is not known here"

    def no(status: int, why: str) -> tuple:
        _say(al, b["way"], False, why)
        return status, why
    if where:
        log.warning("a button of %s was refused: %s", b["way"], where)
        return no(403, where)
    cfg = al.cfg()
    way = next((w for w in cfg.ways if w.name == b["way"]), None)
    if way is None or not (cfg.enabled and way.enabled and way.buttons) or _place(al, way) != b["place"]:
        return no(410, "buttons are switched off for this phone, or its place was changed")
    if b["used_ts"]:
        return _again(al, b, no)
    if al.clock() >= float(b["expires_ts"]):
        return no(410, "this button is too old: answer on the page")
    if not al.db.execute_count("UPDATE al_buttons SET used_ts=? WHERE id=? AND used_ts IS NULL",
                               (al.clock(), b["id"])):
        return 409, "this button was pressed a moment ago"
    if b["kind"] == "test":
        al.arrived(b["way"], True, "the test's button")
        _say(al, b["way"], True, "the test: the phone reaches this router")
        return 200, "it works"
    return _answer(svc, al, b, no)


def _key(b: dict) -> str:
    return f"phone:{b['id']}:{b['code_hash'][:32]}"


def _again(al, b: dict, no) -> tuple:
    """The same button once more (the phone did not get the first reply): never a second answer."""
    if b["kind"] == "test":
        return 200, "it works"
    r = al.db.query_one("SELECT status FROM cc_actions WHERE idem_key=?", (_key(b),))
    if r and r["status"] in LIVE:
        return 200, "taken already"
    if b["why"]:
        return no(409, b["why"])
    if r is None and al.clock() - float(b["used_ts"]) < 60:
        return 409, "this button was pressed a moment ago"       # the first press is still at it
    return no(409, "this button was used, and its answer was not carried out: answer on the page")


def _answer(svc, al, b: dict, no) -> tuple:
    from .control_center import ControlError
    try:
        al.cc.create_action(f"phone button ({b['way']})", [], {
            "kind": "decision_answer", "project_id": b["project_id"], "task_id": b["task_id"],
            "decision_id": b["decision_id"], "option": b["option"], "answer": b["option"],
            "question_hash": b["question_hash"], "authority": "operator",
            "idempotency_key": _key(b)})
    except ControlError as e:
        al.db.execute("UPDATE al_buttons SET why=? WHERE id=?", (str(e)[:200], b["id"]))
        return no(e.status, str(e))
    except Exception:
        # nothing was taken: the same button may be pressed again
        al.db.execute("UPDATE al_buttons SET used_ts=NULL WHERE id=?", (b["id"],))
        raise
    _say(al, b["way"], True, f"{b['task_id']}: {b['option']}")
    al.db.log_event("info", "alerts", f"answered from the phone ({b['way']}): {b['project_id']}/"
                                      f"{b['task_id']}, decision {b['decision_id']}: {b['option'][:120]}")
    return 200, "taken"


# ------------------------------------------------------------------------------ taken off the phone

def withdraw(al, places: list) -> int:
    """Messages with buttons whose question is over: ntfy takes them off the phone. Three tries, then
    the message stays; its buttons answer nothing any more."""
    now, n = al.clock(), 0
    al.db.execute("DELETE FROM al_buttons WHERE expires_ts < ?", (now - KEEP_S,))
    for way in places:
        rows = al.db.query(
            "SELECT o.id, o.alert_id, o.shown FROM al_outbox o JOIN cc_alerts a ON a.alert_id=o.alert_id "
            "WHERE o.way=? AND o.shown > 0 AND o.status='sent' AND a.status NOT IN ('new','acknowledged') "
            "ORDER BY o.id DESC LIMIT 10", (way.name,)) if way.kind == "ntfy" else []
        for r in rows:
            ok = _clear(al, way, r["alert_id"])
            al.db.execute("UPDATE al_outbox SET shown=? WHERE id=?",
                          (-1 if ok or r["shown"] >= TRIES else r["shown"] + 1, r["id"]))
            n += ok
            if not ok:
                break                                    # it does not answer: the next look
    return n


def _clear(al, way, seq: str) -> bool:
    u = urlsplit(way.webhook_url)
    url = u._replace(path=f"{u.path.rstrip('/')}/{seq}/clear", query="", fragment="").geturl()
    if not al.token_fits(way):
        return False
    try:
        status = int(al.post(url, b"", {"Authorization": f"Bearer {way.webhook_token}"}
                             if way.webhook_token else {}, 15.0, method="PUT"))
    except Exception as e:                               # noqa: BLE001 (a message that stays is no harm)
        log.info("a message of %s was not taken off the phone: %s", way.name, type(e).__name__)
        return False
    return 200 <= status < 300


def view(al, cfg, way) -> dict[str, Any]:
    """For the page."""
    return {"buttons_why": why_not(al, cfg, way) if way.kind == "ntfy" else "",
            "button_last": al._get(f"button:{way.name}")}
