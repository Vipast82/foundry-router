"""How often is the picture reviewer right? ([automation] picture_labels, v0.181.374).

The owner is shown past pictures the reviewer judged, without its verdict, and says of each whether it
looks right or has a fault (Automation -> Pictures). Half are pictures it found a fault in, half are
pictures it passed: the two kinds of mistake are counted apart, per model that looked. Nothing waits
for the answers and no sprint is opened by them. The verdict never leaves this coordinator: the router
only gets the picture, its path and its sprint."""

from __future__ import annotations

import base64
import hashlib
import json

SETTING = "picture_labels"                       # how many pictures the owner labels; 0 = off
MOST = 300
EVERY_S = 600
A_TURN = 5                                       # pictures sent per look
READ = 2000                                      # the newest reviews

SCHEMA = """CREATE TABLE IF NOT EXISTS picture_labels (
  project_id TEXT, id TEXT, task_id TEXT, rel TEXT, sha TEXT, revision TEXT, persona TEXT, model TEXT,
  fault INTEGER, state TEXT, good INTEGER, ts REAL, PRIMARY KEY (project_id, id))"""
# state: sent -> done; gone = its bytes are not in git any more


def count(P) -> int:
    from .automation import get
    try:
        return min(MOST, int(get(P, SETTING) or 0))
    except (KeyError, TypeError, ValueError):
        return 0


def migrate(store) -> None:
    if not getattr(store, "_labels_ready", False):
        store.x(SCHEMA)
        store._labels_ready = True


def frames_of(verdict: str, findings: list, rels: list) -> dict:
    """{picture: had it a fault}: a review's word on each of its pictures, for its event. A picture is
    left out when the review said nothing certain about it."""
    from .visual_approval import clean_frames
    out = {rel: False for rel in clean_frames(verdict, findings, rels)}
    out.update({rel: True for rel in rels if any(str(f).startswith(rel + ":") for f in findings or [])
                and verdict == "changes_required"})
    return out


def judged(d: dict) -> dict:
    """The same of a recorded review. One recorded before v0.181.374 names every picture of the sprint,
    also those it did not look at (only the fast lane's names just its own), and holds ten findings at
    most: only what is certain counts."""
    if isinstance(d.get("frames"), dict):
        return {str(k): v is True for k, v in d["frames"].items()}
    from .visual_approval import BATCH_FRAMES
    rels, found = list(d.get("artifacts") or {}), list(d.get("findings") or [])
    got = frames_of(str(d.get("verdict") or ""), found, rels)
    return {k: v for k, v in got.items() if v or (d.get("fast_lane") and len(rels) <= BATCH_FRAMES
                                                  and len(found) < 10)}


def candidates(store, P) -> list:
    """Every judged picture once (the newest look at those bytes), in an order that is random but
    always the same. Only of finished sprints, and of none whose pictures were put to the owner: there
    the page shows what the reviewer said."""
    out: dict = {}
    done = {r["task_id"] for r in store.q("SELECT task_id FROM tasks WHERE project_id=? AND state='COMPLETE'", (P.id,))}
    done -= {r["task_id"] for r in store.q("SELECT DISTINCT task_id FROM events WHERE project_id=? AND "
                                           "kind='pictures_to_owner'", (P.id,))}
    for r in store.q("SELECT task_id, detail FROM events WHERE project_id=? AND kind='model_visual_review' "
                     "ORDER BY id DESC LIMIT ?", (P.id, READ)):
        if r["task_id"] not in done:
            continue
        try:
            d = json.loads(r["detail"] or "{}")
        except ValueError:
            continue
        arts = d.get("artifacts") if isinstance(d.get("artifacts"), dict) else {}
        for rel, fault in judged(d).items():
            sha = str(arts.get(rel) or "")
            if sha and sha not in out:
                out[sha] = {"id": hashlib.sha256(f"label:{P.id}:{sha}".encode()).hexdigest()[:24],
                            "task_id": r["task_id"], "rel": rel, "sha": sha, "fault": fault,
                            "revision": str(d.get("revision") or ""), "persona": str(d.get("persona") or ""),
                            "model": str(d.get("served_model") or "")}
    return sorted(out.values(), key=lambda x: x["id"])


def _next(store, P, want: int) -> list:
    have = {r["id"]: dict(r) for r in store.q("SELECT id, fault, state FROM picture_labels WHERE project_id=?", (P.id,))}
    live = [r for r in have.values() if r["state"] != "gone"]
    room = want - len(live)
    if room <= 0:
        return []
    todo = [x for x in candidates(store, P) if x["id"] not in have]
    n = {f: sum(1 for r in live if bool(r["fault"]) == f) for f in (True, False)}
    out = []
    while todo and len(out) < min(room, A_TURN):
        kind = n[True] <= n[False]               # the kind there are fewer of, while it lasts
        x = next((x for x in todo if x["fault"] == kind), todo[0])
        todo.remove(x)
        n[x["fault"]] += 1
        out.append(x)
    return out


def _send(c, P, x: dict) -> None:
    from .pictures import MAX_BYTES, _shrink
    try:
        blob = P.ws.bytes_at(x["revision"], x["rel"]) or b""
    except Exception:                                            # noqa: BLE001 (not in git here)
        blob = b""
    blob = _shrink(blob) if blob and hashlib.sha256(blob).hexdigest() == x["sha"] else b""
    state = "sent" if 0 < len(blob) <= MAX_BYTES else "gone"
    if state == "sent":
        P.foundry.labels_ask(P.id, [{"id": x["id"], "task": x["task_id"], "rel": x["rel"],
                                     "image": base64.b64encode(blob).decode()}])
    c.store.x("INSERT OR REPLACE INTO picture_labels (project_id, id, task_id, rel, sha, revision, persona, "
              "model, fault, state, good, ts) VALUES (?,?,?,?,?,?,?,?,?,?,NULL,?)",
              (P.id, x["id"], x["task_id"], x["rel"], x["sha"], x["revision"], x["persona"], x["model"],
               int(x["fault"]), state, c.clock()))


def tick(c, P) -> None:
    want = count(P)
    if P.foundry is None:
        return
    at = c.__dict__.setdefault("_labels_at", {})
    if c.clock() - at.get(P.id, -EVERY_S) < EVERY_S:
        return
    at[P.id] = c.clock()
    migrate(c.store)
    if c.store.q("SELECT 1 FROM picture_labels WHERE project_id=? AND state='sent' LIMIT 1", (P.id,)):
        got = [r for r in P.foundry.labels_answers(P.id).get("answers") or [] if isinstance(r.get("good"), bool)]
        for r in got:
            c.store.x("UPDATE picture_labels SET state='done', good=?, ts=? WHERE project_id=? AND id=?",
                      (int(r["good"]), c.clock(), P.id, str(r["id"])))
        if got:
            P.foundry.labels_taken(P.id, [[r["id"], r["at"]] for r in got])
    for x in _next(c.store, P, want):
        _send(c, P, x)


def status(store, P) -> dict:
    """The Quality page's part: {want, asked, answered, models: [...]}, per model that looked."""
    migrate(store)
    rows = store.q("SELECT model, persona, fault, state, good FROM picture_labels WHERE project_id=? AND "
                   "state!='gone'", (P.id,))
    by: dict = {}
    for r in rows:
        if r["state"] != "done":
            continue
        m = by.setdefault((r["model"], r["persona"]), {"passed": 0, "passed_wrong": 0, "faulted": 0, "faulted_wrong": 0})
        kind = "faulted" if r["fault"] else "passed"
        m[kind] += 1
        m[kind + "_wrong"] += bool(r["good"]) == bool(r["fault"])
    return {"want": count(P), "asked": len(rows), "answered": sum(1 for r in rows if r["state"] == "done"),
            "models": [{"model": k[0], "persona": k[1], **v} for k, v in sorted(by.items())]}
