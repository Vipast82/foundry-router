"""The chat with the watching Owner while pictures are in it (v0.181.434, owner_chat.py).

Without a picture an answer starts from a short digest of the last messages. A picture cannot stand in a
digest, and the person asks about it again. So from a message with pictures on, what was sent for each answer
is kept and sent again in front of the next question, word for word: that question with its pictures, what the
model looked up, and its answer. Each prompt is then the one before it with something added at its end, and
the model's cache has all of it but the end.

It gets shorter only by a cut: when there would be more pictures than the setting allows at once, or more megabytes
of them than BYTES or than the project keeps, when it is too long, or when one of its pictures is not kept any
more. A cut takes the oldest turns until at most half of each limit is left, and begins with a picture again, so
the next cut is several messages away. The question after it has a digest of what went. With no picture left the
digest is back for good. And it goes as a whole when a model refused it and answered without it (`refused`).

`digest`: the turn's question had the whole digest, and not only what came since the turn before it. `open`: made
without the figures of the shared subscriptions (owner_chat.SCHEMA). Who may not see them gets a past of such turns
alone.
"""
from __future__ import annotations

import json
from typing import Any

from . import owner_pics
from .chat_engine import ChatError, _uj

TABLE = "owner_chat_turns"
SCHEMA = [f"""CREATE TABLE IF NOT EXISTS {TABLE} (
      msg INTEGER PRIMARY KEY, project TEXT NOT NULL, open INTEGER DEFAULT 0, pics INTEGER DEFAULT 0,
      size INTEGER DEFAULT 0, digest INTEGER DEFAULT 0, turn TEXT)"""]
TURNS, CHARS = 12, 60_000              # questions with their answers, and the characters in them
# The pictures of one request: 20 MB as they are sent (base64 is a third longer). Claude takes 32 MB a request; no
# connection says its own limit.
BYTES = 15 * owner_pics.MB


def _cut(db, pid: str, mid: int, cfg) -> list:
    """The turns that go along with the question `mid` and its pictures; what is too much goes for good."""
    rows = db.query(f"SELECT msg, open, pics, size, digest FROM {TABLE} WHERE project=? ORDER BY msg", (pid,))
    have = {r["msg"]: (r["n"], r["size"]) for r in db.query(
        "SELECT msg, COUNT(*) AS n, SUM(size) AS size FROM owner_chat_pics WHERE project=? GROUP BY msg",
        (pid,))} if rows else {}
    room = min(BYTES, cfg.pictures_keep_mb * owner_pics.MB or BYTES)

    def fits(part: int) -> bool:
        pics = [have.get(m, (0, 0)) for m in (mid, *(r["msg"] for r in rows))]
        return (sum(n for n, _ in pics) <= cfg.pictures_sent // part and sum(s for _, s in pics) <= room // part
                and len(rows) <= TURNS // part and sum(r["size"] for r in rows) <= CHARS // part
                and all(n == r["pics"] for (n, _), r in zip(pics[1:], rows)))
    if not rows or fits(1):
        return rows
    while rows and not (fits(2) and rows[0]["pics"]):
        rows.pop(0)
    db.execute("DELETE FROM owner_chat_turns WHERE project=? AND msg < ?", (pid, rows[0]["msg"] if rows else 1 << 62))
    return rows


def of(db, pid: str, plain: bool, mid: int, cfg) -> list:
    """The past of the question `mid`: [{"msg", "open", "pics", "turn": its messages}], [] = there is none."""
    rows = _cut(db, pid, mid, cfg)
    if plain:
        rows = [r for r in rows if r["open"]]
        while rows and not rows[0]["pics"]:
            rows.pop(0)
    out = []
    for r in rows:
        turn = _uj((db.query_one(f"SELECT turn FROM {TABLE} WHERE msg=?", (r["msg"],)) or {}).get("turn"), [])
        if r["pics"]:
            turn[0]["images"] = owner_pics.of(db, pid, r["msg"])[0]
        out.append({**r, "turn": turn})
    return out


def sent(past: list, sees: bool) -> list:
    """Those turns as messages for one model. One that cannot see gets a sentence where the pictures were."""
    out = []
    for p in past:
        first = p["turn"][0]
        if p["pics"] and not sees:
            first = {"role": "user", "content": owner_pics.unseen(first["content"], p["pics"])}
        out += [first, *p["turn"][1:]]
    return out


def refused(e: Exception) -> bool:
    """Did the provider answer and refuse what was sent, so that less of it can work? It is not said the same way by
    all, and a proxy may make a 500 of it: then the word for a picture is the sign."""
    from .pool.internal import not_in_plan, refused_request
    text = str(e).lower()
    return not (isinstance(e, ChatError) or getattr(e, "code", "") or not_in_plan(text)) and (
        refused_request(text) or any(x in text for x in ("image", "picture", "request_too_large")))


def drop(db, pid: str) -> None:
    db.execute("DELETE FROM owner_chat_turns WHERE project=?", (pid,))


def since(past: list, plain: bool) -> tuple[int, list]:
    """(the message after which the digest begins, the messages it leaves out). Only what came since the last turn
    when a turn has the rest. One without the figures had a digest without them: that does not count for who may
    see them."""
    told = [p for p in past if plain or not p["open"]]
    return max(p["msg"] for p in told) if any(p["digest"] for p in told) else 0, [p["msg"] for p in past]


def keep(db, pid: str, mid: int, plain: bool, pics: int, digest: bool, turn: Any) -> None:
    """One question with its answer, when it has pictures or others with pictures go before it."""
    if not turn or not pics and not db.query_one(f"SELECT 1 AS x FROM {TABLE} WHERE project=?", (pid,)):
        return
    turn = [{"role": m["role"], "content": m["content"]} for m in turn]
    db.execute(f"INSERT OR REPLACE INTO {TABLE} (msg, project, open, pics, size, digest, turn) VALUES (?,?,?,?,?,?,?)",
               (mid, pid, int(plain), pics, sum(len(m["content"]) for m in turn), int(digest), json.dumps(turn)))


def trim(db, pid: str) -> None:
    db.execute("DELETE FROM owner_chat_turns WHERE project=? AND msg NOT IN (SELECT id FROM owner_chat_msgs WHERE project=?)",
               (pid, pid))
