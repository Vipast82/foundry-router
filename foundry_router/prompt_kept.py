"""What was put into a conversation's prompt, so that it stays there (v0.181.420).

A model server keeps the beginning of a prompt and reads only what is new behind it. The rules
(lessons.py) and the past work (recall.py) stand before the whole conversation, so one changed
word in them makes the server read all of it again. So the choice is made once for a
conversation and kept here: which rules, which pieces of past work, and how much room they had.
The same choice gives the same words on every later call, after a restart and after the index
was built again.

Only names are kept, no text: the words come from the rules and the index each time. What was
deleted, rated down or is no longer the caller's is therefore out of the prompt on the next
call, and this table holds nothing of anybody's work.

`conv` is a hash of the caller, the persona and the conversation; `turn` a hash of the question
the choice was made for; `kind` is rules, past, or turn (past work for a later question of a
chat, inside its turn), or open (the search for the first question failed, so nothing was
chosen); `task` says that the client works with tools of its own. Rows go KEEP_DAYS after their
last use, and there are at most MOST.

A client that names no conversation: until the first answer nothing tells two that begin with
the same words apart, so they share a choice. From the answer on it is part of the name, and
the choice is taken over (`base`). A first question asked anew after FRESH is chosen for anew.
"""

from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime
from typing import Optional

from .db import utcnow

KEEP_DAYS = 14
MOST = 5000
USED_EVERY = 600           # seconds between two notes of "still in use"
FRESH = 300                # seconds a choice stands for a question that has no answer yet


def _h(*parts: str) -> str:
    return hashlib.sha256("\x00".join(parts).encode("utf-8", "replace")).hexdigest()[:32]


def question(words: str, before: str = "") -> str:
    """The name of a question: its words, and the questions before it in the conversation."""
    return _h(before, words.strip())


def conversation(persona: dict, first: str, part: str = "", answer: Optional[str] = None) -> tuple:
    """(name of this conversation, its name before the first answer or "", has the client named
    it?). ("", "", False) when it cannot be told from others: then nothing is kept for it.
    `answer`: the first one, None while there is none. `part`: a helper's own conversation
    inside it."""
    from . import mixed_rounds, request_context
    if request_context.data_scope() == "?":
        return "", "", False
    own = mixed_rounds.session() or request_context.session_name()
    if not own and not first:
        return "", "", False
    conv = _h(str((persona or {}).get("virtual_name") or ""), request_context.caller_key(),
              own or "first:" + first, part)
    if own or answer is None:
        return conv, "", bool(own)
    return _h(conv, "answer:" + answer), conv, False


def old(row: dict) -> bool:
    """Is this choice too old for a question that is asked now?"""
    try:
        return time.time() - datetime.fromisoformat(row["ts"]).timestamp() > FRESH
    except (KeyError, TypeError, ValueError):
        return True


def rows(db, conv: str) -> dict:
    """{(kind, turn): row} of a conversation."""
    out = {}
    for r in db.query("SELECT kind, turn, items, room, task, ts, used FROM prompt_kept WHERE conv=?",
                      (conv,)) if conv else []:
        r["items"] = json.loads(r["items"] or "[]")
        out[(r["kind"], r["turn"])] = r
    return out


def take_over(db, conv: str, base: str, turns: set, task: bool = False) -> dict:
    """The rows of a conversation that got its first answer since: those chosen for its own
    questions. As `rows`."""
    now = time.time()
    db.executemany(
        "INSERT OR IGNORE INTO prompt_kept (conv, kind, turn, items, room, task, base, ts, used) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        [(conv, k, t, json.dumps(r["items"]), r["room"], int(bool(task)), base, r["ts"], now)
         for (k, t), r in rows(db, base).items() if t in turns])
    return rows(db, conv)


def keep(db, conv: str, kind: str, turn: str, items: list, room: int, task: bool = False,
         instead_of: Optional[dict] = None) -> dict:
    """Keep a choice. When another call of the conversation was first, its choice is the one.
    `instead_of`: the older choice it replaces."""
    now = time.time()
    if instead_of:
        db.execute("DELETE FROM prompt_kept WHERE conv=? AND kind=? AND turn=? AND ts=?",
                   (conv, kind, turn, instead_of["ts"]))
    db.execute("INSERT OR IGNORE INTO prompt_kept (conv, kind, turn, items, room, task, ts, used) "
               "VALUES (?,?,?,?,?,?,?,?)",
               (conv, kind, turn, json.dumps(items), int(room), int(bool(task)), utcnow(), now))
    db.execute("DELETE FROM prompt_kept WHERE used < ?", (now - KEEP_DAYS * 86400,))
    db.execute("DELETE FROM prompt_kept WHERE rowid IN (SELECT rowid FROM prompt_kept "
               "ORDER BY used DESC LIMIT -1 OFFSET ?)", (MOST,))
    return rows(db, conv)[(kind, turn)]


def drop(db, conv: str, kind: str, turn: str, gone: list) -> None:
    """Take pieces out of a kept choice for good."""
    row = rows(db, conv).get((kind, turn))
    if row:
        left = [x for x in row["items"] if x[0] not in gone]
        db.execute("UPDATE prompt_kept SET items=? WHERE conv=? AND kind=? AND turn=?",
                   (json.dumps(left), conv, kind, turn))


def in_use(db, conv: str, have: dict, seen: set, task: bool = False) -> None:
    """Note that the rows `seen` stood in this call's prompt. When a name holds more than one
    first question (one was edited, or a helper sends the same name), the one used last is the
    one that goes on after a compaction, so that is noted each time it changes."""
    now = time.time()

    def due(key):
        used = float(have[key]["used"] or 0)
        return now - used > USED_EVERY or key[0] != "turn" and any(
            float(r["used"] or 0) >= used for k, r in have.items() if k[0] == key[0] and k != key)
    late = [k for k in seen if k in have and due(k)]
    if late:
        db.executemany("UPDATE prompt_kept SET used=? WHERE conv=? AND kind=? AND turn=?",
                       [(now, conv, *k) for k in late])
    if task and any(not r["task"] for r in have.values()):
        db.execute("UPDATE prompt_kept SET task=1 WHERE conv=?", (conv,))


def renamed(db, names: dict) -> None:
    """The index gave entries new names: {old: new}."""
    for r in db.query("SELECT rowid AS id, items FROM prompt_kept WHERE kind!='rules' "
                      "AND items!='[]'") if names else []:
        items = json.loads(r["items"])
        new = [[names.get(x[0], x[0]), *x[1:]] for x in items]
        if new != items:
            db.execute("UPDATE prompt_kept SET items=? WHERE rowid=?", (json.dumps(new), r["id"]))


def conversations(db, since: float) -> dict:
    """{"past": how many conversations had past work in their prompt since then, "rules": ...}"""
    out = {"past": 0, "rules": 0}
    for r in db.query("SELECT CASE kind WHEN 'rules' THEN 'rules' ELSE 'past' END AS k, "
                      "COUNT(DISTINCT conv) AS n FROM prompt_kept WHERE used >= ? AND items != '[]' "
                      # the same conversation before its first answer
                      "AND conv NOT IN (SELECT base FROM prompt_kept WHERE used >= ?) "
                      "GROUP BY k", (since, since)):
        out[r["k"]] = r["n"]
    return out
