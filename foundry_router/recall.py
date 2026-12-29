"""Recall: the work this router already got right, found again when it is needed.

Fine-tuning is the obvious use for a hundred thousand captured conversations,
and it is also the one that needs a trainer, a GPU and a week. This needs
neither. The requests whose work a gate or a review passed are indexed by what
was *asked*, and when a new request looks like one of them, the past request
and what was actually done about it go into the prompt:

    "Work here that passed before, for a request like this one: ..."

Two ways in:

  * a persona with `recall` on gets the best few matches prepended to its
    worker prompt, automatically, with nothing asked of the model;
  * `find_similar_work` lets the operator (or a model that has the tool) search
    the same index by hand.

Embeddings come from the endpoint the semantic cache already uses (one setting,
one host, one model - `semantic_cache.embed_url` / `embed_model`), and vector
search uses sqlite-vec when the extension loads, the same Python cosine scan as
semcache otherwise. Nothing new to install, nothing new to run.

The index is built from the prepared store (`training_prep`), newest work
first, and rebuilt on a schedule after the dataset is prepared. Every failure
degrades to "no recall": an embedding outage must never take down routing, and
a missing index must never fail a request.

What was checked (v0.181.416): an entry keeps the grade its work earned, and the prompt
says it: "verified" passed a gate or a review; "ok" ended without an error and nobody
checked it. Only checked work is indexed unless `recall.tiers` says otherwise. A chat with
a thumbs-down anywhere in it is never indexed, and one rated down later is taken out by the
next build, which also puts right the grade of what is already in.

Whose work: each entry keeps its project and the user it belonged to when it was
done (training_prep.user_test). A request gets only entries of its own user, and
an admin's request only the admins' (v0.181.371; before, everyone's went into
everyone's prompts). A call without a key gets none while users are on. Entries
from before v0.181.371 are not used while users are on until the next build has
filled in whose they are; that needs no new embedding.

Settings: `recall.*`. Off until it is switched on and built.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from collections import Counter
from typing import Optional

from . import prompt_kept, turns
from .db import utcnow
from .semcache import _pack, _unpack

log = logging.getLogger(__name__)

MAX_ENTRIES = 100_000          # a hard ceiling whatever the setting says
REQUEST_CHARS = 4000           # of a past request kept and shown
SOLUTION_CHARS = 20000         # of what was done about it
MIN_GIST = 40                  # below this, stripping took the task away too: keep it all
BOILERPLATE_SHARE = 0.05       # a line in this share of requests is envelope, not task
# Any token carrying a digit is an identifier, not a word: a task id (AS-D03), a sha,
# an attempt number, a size. Counting them as themselves is what stopped "BUILD
# session for sprint <id>" being recognised as the scaffold it is (v0.181.171).
_TOKEN = re.compile(r"[\w.-]*\d[\w.-]*")
# a line is cut into the pieces a writer joined: clauses, parentheticals, sentences
_SEG = re.compile(r"\s+[\u2014\u2013-]\s+|[()\[\]]|(?<=[.:;])\s+")
_ERROR = re.compile(r"(?i)^(error\b|traceback\b|exception\b|\[?fatal\b)")
_state: dict = {"state": "idle"}
_task: dict = {"t": None}


# -- what a request is actually about ----------------------------------------------------
#
# A request that reaches this router is mostly envelope. A coordinator sprint prompt
# carries the same "TRACK SPRINT", "Project rules", "read STATE.md first" blocks every
# time, and that boilerplate is the bulk of the text: embed it and every request lands in
# nearly the same place, so a question about an animation matched a sprint about music at
# 61% simply because they share a preamble. Found on the first live index (v0.181.170),
# where 911 entries all scored 61-63% against everything.
#
# The rule is general and needs no list of patterns: a line appearing in a large share of
# the corpus cannot be what any one request is about. What is left is the task. The lines
# found are kept (`recall_boilerplate`) so a query is stripped the same way the index was.

def _norm_line(line: str) -> str:
    """A piece of text as it is counted: ids, numbers and spacing removed, so the
    same boilerplate carrying a different run id counts as the same text. Pieces
    too short to carry a thought are not counted at all."""
    s = _TOKEN.sub("#", (line or "").lower())     # AS-D03, 7cf256b, a1, 512 -> #
    s = re.sub(r"#[\s#]*#", "#", s)                # a run of them counts as one
    s = re.sub(r"\s+", " ", s).strip(" \t-*#.:\u2014")
    return s if len(s) >= 12 else ""


def segments(line: str) -> list:
    """A line in the pieces a writer joined: clauses, parentheticals, sentences.
    Counting these rather than whole lines is what catches a scaffold wrapped
    around something unique - "BUILD session for sprint AS-D03 - Enemies:
    EN-BADGER (coordinator run ...)" is boilerplate, a title, and boilerplate."""
    return [s.strip() for s in _SEG.split(line or "") if s and s.strip()]


def common_lines(texts: list, share: float = BOILERPLATE_SHARE) -> set:
    """The boilerplate of this corpus: pieces of text appearing in at least
    `share` of the requests (and in at least two). Too few requests to tell:
    nothing is boilerplate."""
    n = len(texts)
    if n < 4:
        return set()
    seen: Counter = Counter()
    for t in texts:
        here = set()
        for line in (t or "").splitlines():
            if _norm_line(line):
                here.add(_norm_line(line))
            here.update(_norm_line(s) for s in segments(line) if _norm_line(s))
        seen.update(here)
    floor = max(2, int(n * share))
    return {s for s, k in seen.items() if k >= floor}


def gist(text: str, common: set) -> str:
    """What this request is about: what is left once every piece of corpus
    boilerplate is taken out. Falls back to the whole request when stripping
    leaves too little to match on."""
    if not common:
        return (text or "").strip()
    keep = []
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        if _norm_line(line) in common:
            continue                              # the whole line is boilerplate
        rest = [s for s in segments(line) if _norm_line(s) not in common]
        if rest:
            keep.append(" ".join(rest) if len(rest) < len(segments(line))
                        else line.strip())
    out = "\n".join(keep).strip()
    return out if len(out) >= MIN_GIST else (text or "").strip()


def looks_like_work(text: str) -> bool:
    """Whether a request is a piece of work at all. A tool's error handed back as
    the request, or the same line repeated, is not something to learn from - it
    was in the first live index (an "ERROR: Cannot read image" entry) and matched
    anything vaguely about pictures."""
    t = (text or "").strip()
    if len(t) < MIN_GIST:
        return False
    lines = [l.strip() for l in t.splitlines() if l.strip()]
    if lines and _ERROR.match(lines[0]):
        return False
    # Only lines that carry a thought count here. A short line normalizes to
    # nothing, so counting those as "the same line" threw away 892 of 911 real
    # entries once stripping got good at its job (v0.181.173).
    said = {_norm_line(l) for l in lines}
    said.discard("")
    if len(said) == 1 and len(lines) > 2:
        return False                              # the same thing over and over
    return True


RRF_K = 60                     # the usual constant; the ranking is insensitive to it
_WORD = re.compile(r"[A-Za-z0-9_]+")


def match_query(text: str, most: int = 40) -> str:
    """A request as an FTS5 MATCH expression. Everything a person or a coordinator
    writes - quotes, parentheses, `AND`, a bare `*` - is an operator to FTS5, so the
    words are taken out and quoted rather than escaped: a search must never fail on
    the punctuation of the thing being searched for."""
    seen, out = set(), []
    for w in _WORD.findall(text or ""):
        lw = w.lower()
        if len(lw) < 3 or lw in seen:
            continue
        seen.add(lw)
        out.append('"' + lw + '"')
        if len(out) >= most:
            break
    return " OR ".join(out)


def lexical(db, text: str, limit: int) -> list:
    """The ids of entries whose WORDS match, best first (SQLite's own BM25).

    Dense search and word search miss different things, and on this store neither
    is reliably better than the other: measured over 61 requests, BM25 alone beat
    the embedding on some queries and lost on as many (p = 0.63). What did win was
    using both - 24 queries better against 10 worse, p = 0.024, recall@3 from 64%
    to 75% (v0.181.179). An identifier like EN-BADGER or mesh_report.json is
    exactly what an embedding blurs and a word match nails."""
    q = match_query(text)
    if not q:
        return []
    try:
        return [r["entry_id"] for r in db.query(
            "SELECT entry_id FROM recall_fts WHERE recall_fts MATCH ? "
            "ORDER BY bm25(recall_fts) LIMIT ?", (q, limit))]
    except Exception as e:                                        # noqa: BLE001
        log.info("recall: word search unavailable (%s)", e)
        return []


def rrf(*rankings) -> dict:
    """Reciprocal rank fusion: each list votes 1/(K + position). A document near
    the top of either list beats one that is middling in both, which is the point -
    the two channels fail on different queries."""
    out: dict = {}
    for ranking in rankings:
        for pos, key in enumerate(ranking):
            out[key] = out.get(key, 0.0) + 1.0 / (RRF_K + pos + 1)
    return out


def boilerplate(db) -> set:
    try:
        return {r["line"] for r in db.query("SELECT line FROM recall_boilerplate")}
    except Exception:                                             # noqa: BLE001
        return set()


# -- what a past piece of work looks like in the index ------------------------------------

def _turns(msgs: list, whole: bool = False) -> list:
    """Every written answer of a conversation with the request it answers, as they are
    kept: [(position of the answer, request, answer)]. `whole`: the request with what programs
    added to it, as entries from before v0.181.420 have it."""
    out, asked = [], ""
    for i, m in enumerate(msgs):
        if m.get("role") not in ("user", "assistant"):
            continue
        if m["role"] == "user":
            words = turns.asked(m)
            if words:                             # a turn the client made itself asks nothing
                asked = (turns.text(turns.as_written(m.get("content"))).strip() if whole
                         else words)[:REQUEST_CHARS]
            continue
        text = (m.get("content") or "").strip()
        if text and asked:
            out.append((i, asked, text[:SOLUTION_CHARS]))
    return out


def _digest(request: str, solution: str) -> str:
    return hashlib.sha256(f"{request}\0{solution}".encode("utf-8", "replace")).hexdigest()[:16]


def _case_id(meta: dict, request: str, solution: str) -> str:
    """The same answer in the same chat is the same piece of work, whatever was said after
    it. Until v0.181.416 this was the task and the answer's position, the same for every
    chat of one length, and all but one of those were left out."""
    return "-".join(str(x) for x in (meta.get("task_id") or "work", meta.get("session_id"),
                                     _digest(request, solution)) if x)


def _entry(example: dict) -> Optional[dict]:
    """One index entry from a keep-everything example: what was asked, and what
    was done about it. None when the example has no answered request in it."""
    msgs = [m for m in (example.get("messages") or []) if isinstance(m, dict)]
    turns = _turns(msgs)
    if not turns:
        return None
    last, asked, solution = turns[-1]
    meta = example.get("meta") or {}
    tools = []
    for m in msgs[:last + 1]:
        for tc in m.get("tool_calls") or []:
            name = ((tc.get("function") or tc) or {}).get("name")
            if name and name not in tools:
                tools.append(str(name))
    return {"case_id": _case_id(meta, asked, solution),
            "task_id": meta.get("task_id") or "", "tier": meta.get("tier") or "",
            "tags": meta.get("tags") or [], "tools": tools,
            "request": asked, "solution": solution}


def _unasked(db) -> set:
    """The entries whose "request" is a turn the client made itself, such as the header of a
    picture a tool opened (v0.181.420: such a turn is no longer taken for a request)."""
    out, after = set(), 0
    while True:
        rows = db.query("SELECT id, case_id, request FROM recall_entries WHERE id > ? "
                        "ORDER BY id LIMIT 200", (after,))
        if not rows:
            return out
        out |= {r["case_id"] for r in rows
                if not turns.asked({"role": "user", "content": r["request"] or ""})}
        after = rows[-1]["id"]


_OLD_ID = re.compile(r"--\d+$")        # an id from before v0.181.416


def _old_entries(db) -> dict:
    """{(task, digest of the text): case_id} of the entries that still have an old id."""
    out, after = {}, 0
    while True:
        rows = db.query("SELECT id, case_id, task_id, request, solution FROM recall_entries "
                        "WHERE id > ? AND case_id LIKE '%--%' ORDER BY id LIMIT 200", (after,))
        if not rows:
            return out
        for r in rows:
            if _OLD_ID.search(r["case_id"] or ""):
                out[(r["task_id"] or "", _digest(r["request"] or "", r["solution"] or ""))] = \
                    r["case_id"]
        after = rows[-1]["id"]


class _Changes:
    """What a build found to put right in the entries that are already in."""

    def __init__(self):
        self.renamed: dict = {}          # old id -> its id now
        self.gone: set = set()           # rated down, or no request: out, and never put in
        self.grade: dict = {}            # id -> the grade its work has now


def _said(ex: dict, inside: list, store) -> list:
    """(request, answer) of every turn of a conversation, the replies as they were captured
    too: a client may send a reply back changed."""
    replies = {pos: c for pos, c in inside}
    both = []
    for i, m in enumerate(ex["messages"]):
        if i in replies:
            both.append({"role": "assistant", "content": store.unpack(
                replies[i]["facts"].get("content"))})
        both.append(m)
    return [(q, a) for whole in (False, True) for _, q, a in _turns(both, whole)]


# turned down, or sent back and put right by later work (v0.181.421): what of it is in already
# takes that grade too, so it is shown only where `recall.tiers` names it
SENT_BACK = ("failed", "repaired")


def _candidates(svc, tiers: tuple, cap: int, have: dict, log=print, unowned=(),
                found_owners: Optional[list] = None, changes: Optional[_Changes] = None) -> tuple:
    """Entries worth indexing, newest work first, skipping what is already in (`have`: its
    ids and grades), as many as fit under `cap`; and the boilerplate among them.
    Reads the prepared store, so it is called in a thread. `unowned`: entries that are in
    but have no owner yet; (owner, project, case_id) of each goes into `found_owners`."""
    from foundry_training import sessions
    from foundry_training.store import TrainingStore

    from . import training_prep, training_quality
    root = training_prep._dirs(svc)["store"]
    if not (root / "normalized.sqlite").exists():
        raise FileNotFoundError("the prepared store is empty - let the router prepare its "
                                "dataset first (Logs → Training → Dataset)")
    store = TrainingStore(str(root), allow_in_repo=True)
    want = {t for t in tiers if t}
    picked, seen = [], set()
    whose = training_prep.user_test(svc)
    unowned = set(unowned)
    changes = changes if changes is not None else _Changes()
    changes.gone |= _unasked(svc.db)
    known = training_quality.Known(svc.db)
    old, have = _old_entries(svc.db), dict(have)
    for pid in store.projects():
        labels: dict = {}
        for e in store.events(pid, "event_type='router_outcome'"):
            if e.get("request_id"):
                labels.setdefault(e["request_id"], []).append((e.get("facts") or {}).get("label"))
        for _sid, calls in sessions._calls(store, pid):
            for last, inside in sessions.conversations(store, calls):
                ex = sessions.build_example(store, last, inside, labels, known)
                if not ex:
                    continue
                meta = ex["meta"]
                task, down = meta.get("task_id") or "", meta["rated_down"]
                if down or meta["tier"] in SENT_BACK:
                    # its earlier turns may be in from before this happened
                    for q, a in _said(ex, inside, store):
                        ids = {_case_id(meta, q, a), old.get((task, _digest(q, a)))} - {None}
                        if down:
                            changes.gone |= ids
                        else:
                            changes.grade.update((i, meta["tier"]) for i in ids if i in have)
                if down:
                    continue
                kept_tier = not want or meta["tier"] in want
                en = _entry(ex)
                if not en or en["case_id"] in seen:
                    continue
                full = _turns(ex["messages"], whole=True)[-1][1]
                was = old.pop((task, _digest(full, en["solution"])), None)
                if full != en["request"]:
                    named = _case_id(meta, full, en["solution"])
                    was = was or (named if named in have else None)
                    # it was cut before the question ended: taken in again, as it is now
                    if was and turns.asked({"role": "user", "content": full}) != en["request"]:
                        changes.gone.add(was)
                        was = None
                if was in changes.gone:
                    was = None
                if was and en["case_id"] not in have:
                    changes.renamed[was] = en["case_id"]
                    have[en["case_id"]] = have.get(was, "")
                    if was in unowned:
                        unowned.add(en["case_id"])
                if not kept_tier and en["case_id"] not in have:
                    continue                 # what is in still gets its grade and owner below
                seen.add(en["case_id"])
                if en["case_id"] in have and have[en["case_id"]] != en["tier"]:
                    changes.grade[en["case_id"]] = en["tier"]
                if en["case_id"] in have and en["case_id"] not in unowned:
                    continue
                who = {whose(pid, (c["facts"] or {}).get("client_id"), c["timestamp"])
                       for c in [*(c for _, c in inside), last]}
                # more than one user's work in one conversation: nobody's
                en["owner"] = who.pop() if len(who) == 1 else "?"
                en["project"] = pid
                if en["case_id"] in unowned and found_owners is not None:
                    found_owners.append((en["owner"], pid, en["case_id"]))
                if en["case_id"] in have:
                    continue
                picked.append(en)
    picked = [e for e in picked if e["case_id"] not in changes.gone]
    picked.sort(key=lambda e: e.get("task_id") or "", reverse=True)
    picked = picked[:max(0, cap - sum(1 for c in have if c not in changes.gone
                                      and c not in changes.renamed))]
    common = common_lines([e["request"] for e in picked])
    kept, junk = [], 0
    for e in picked:
        e["gist"] = gist(e["request"], common)[:REQUEST_CHARS]
        if not looks_like_work(e["gist"]):
            junk += 1
            continue
        kept.append(e)
    saved = sum(len(e["request"]) - len(e["gist"]) for e in kept)
    log(f"recall: {len(kept)} new piece(s) of work to index; {len(common)} boilerplate "
        f"phrase(s) dropped before embedding ({saved:,} characters of envelope)"
        + (f"; {junk} left out as not work" if junk else ""))
    return kept, common


# -- building the index -------------------------------------------------------------------

def _cfg(svc):
    return getattr(svc.config_store.config, "recall", None)


def status(svc) -> dict:
    cfg = _cfg(svc)
    row = svc.db.query_one("SELECT COUNT(*) AS n, MAX(ts) AS newest FROM recall_entries") or {}
    tiers = svc.db.query("SELECT tier, COUNT(*) AS n FROM recall_entries GROUP BY tier")
    bp = svc.db.query_one("SELECT COUNT(*) AS n FROM recall_boilerplate") or {}
    return {"entries": row.get("n") or 0, "newest": row.get("newest") or "",
            "boilerplate": bp.get("n") or 0,
            "by_tier": {r["tier"] or "unknown": r["n"] for r in tiers},
            "enabled": bool(getattr(cfg, "enabled", False)),
            "tiers": list(getattr(cfg, "tiers", []) or []),
            "top_k": int(getattr(cfg, "top_k", 3) or 3),
            "min_similarity": float(getattr(cfg, "min_similarity", 0.45) or 0),
            "relative_floor": float(getattr(cfg, "relative_floor", 0.9) or 0),
            "max_entries": int(getattr(cfg, "max_entries", 20000) or 0),
            "hours": int(getattr(cfg, "rebuild_hours", 24) or 0),
            "embed_model": getattr(svc.config_store.config.semantic_cache, "embed_model", ""),
            "run": dict(_state)}


def running() -> bool:
    t = _task["t"]
    return t is not None and not t.done()


def due(svc, now: Optional[float] = None) -> bool:
    cfg = _cfg(svc)
    if not getattr(cfg, "enabled", False) or running():
        return False
    hours = int(getattr(cfg, "rebuild_hours", 24) or 0)
    if hours <= 0:
        return False
    if _state.get("state") == "running":
        return False
    return (now or time.time()) - float(_state.get("finished") or 0) >= hours * 3600


OWNER_SLICE = 500


def _set_owners(svc, owners: list, unowned: list) -> None:
    """Whose the entries from before v0.181.371 are. One whose work is no longer in the
    prepared store is nobody's ("?"): it cannot be told."""
    known = {c for _, _, c in owners}
    rows = [*owners, *(("?", "", c) for c in unowned if c not in known)]
    for i in range(0, len(rows), OWNER_SLICE):        # a slice at a time: requests get between
        svc.db.executemany("UPDATE recall_entries SET owner=?, project=? WHERE case_id=? AND "
                           "owner IS NULL", rows[i:i + OWNER_SLICE])
    if unowned:
        svc.db.log_event("info", "recall", f"whose work: filled in for {len(known)} of "
                         f"{len(unowned)} older entries; the rest is used for nobody while "
                         "users are on")


def _put_right(svc, ch: _Changes) -> None:
    """The entries that are in, as their work stands now. Nothing is embedded again."""
    def slices(items):
        items = list(items)
        for i in range(0, len(items), OWNER_SLICE):
            yield items[i:i + OWNER_SLICE]
    out = 0
    for part in slices(ch.gone):
        forget_words(svc.db, part)
        out += svc.db.execute_count("DELETE FROM recall_entries WHERE case_id IN (%s)"
                                    % ",".join("?" * len(part)), tuple(part))
    for part in slices(ch.renamed.items()):
        svc.db.executemany("UPDATE OR IGNORE recall_entries SET case_id=? WHERE case_id=?",
                           [(new, was) for was, new in part])
        forget_words(svc.db, [was for was, _ in part])
    if ch.renamed:
        prompt_kept.renamed(svc.db, ch.renamed)
        catch_up_words(svc.db)
    for part in slices(ch.grade.items()):
        svc.db.executemany("UPDATE recall_entries SET tier=? WHERE case_id=?",
                           [(tier, ch.renamed.get(c, c)) for c, tier in part])
    if out or ch.grade:
        svc.db.log_event("info", "recall", f"{out} entry(s) taken out (rated down, or "
                         "nobody asked for it), "
                         f"{len(ch.grade)} given the grade their work has now")


def _gone(ids) -> _Changes:
    ch = _Changes()
    ch.gone = set(ids)
    return ch


async def build(svc, log_fn=None) -> dict:
    """Index every piece of passed work that is not in yet, and put right what is.
    Embeds one at a time, yielding between, so routing keeps its share of the loop."""
    say = log_fn or (lambda m: svc.db.log_event("info", "recall", m))
    cfg = _cfg(svc)
    cap = max(1, min(int(getattr(cfg, "max_entries", 20000) or 20000), MAX_ENTRIES))
    tiers = tuple(getattr(cfg, "tiers", None) or ("verified",))
    _down["sessions"].clear()
    _down["said"].clear()
    _state.update({"state": "running", "started": time.time(), "indexed": 0,
                   "skipped": 0, "total": 0, "error": ""})
    try:
        have = {r["case_id"]: r["tier"] for r in
                svc.db.query("SELECT case_id, tier FROM recall_entries")}
        unowned = [r["case_id"] for r in svc.db.query(
            "SELECT case_id FROM recall_entries WHERE owner IS NULL")]
        owners: list = []
        changes = _Changes()
        found, common = await asyncio.to_thread(_candidates, svc, tiers, cap, have, say,
                                                unowned, owners, changes)
        await asyncio.to_thread(_put_right, svc, changes)
        await asyncio.to_thread(_set_owners, svc, owners, [
            changes.renamed.get(c, c) for c in unowned if c not in changes.gone])
        held = svc.db.query_one("SELECT COUNT(*) AS n FROM recall_entries")["n"]
        if held >= cap:
            _state.update({"state": "done", "finished": time.time(),
                           "note": f"the index is full at {held} (raise the limit to add more)"})
            return dict(_state)
        _state["total"] = len(found)
        _state["boilerplate"] = len(common)
        if common:
            svc.db.execute_count("DELETE FROM recall_boilerplate")
            for line in sorted(common):
                svc.db.execute("INSERT OR IGNORE INTO recall_boilerplate (line) VALUES (?)",
                               (line,))
        for en in found:
            if _state.get("stop"):
                break
            vec = await svc.semcache.embed(en.get("gist") or en["request"])
            if vec is None:
                _state["skipped"] += 1
                if _state["skipped"] > 20 and not _state["indexed"]:
                    raise RuntimeError("the embedding endpoint is not answering - set it up "
                                       "under Routing → Semantic cache first")
                continue
            svc.db.execute(
                "INSERT OR REPLACE INTO recall_entries (ts, case_id, task_id, tier, tags, "
                "tools, request, gist, solution, embedding, dim, project, owner) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (utcnow(), en["case_id"], en["task_id"], en["tier"],
                 json.dumps(en["tags"]), json.dumps(en["tools"]), en["request"],
                 en.get("gist") or "", en["solution"], _pack(vec), len(vec),
                 en["project"], en["owner"]))
            index_words(svc.db, en["case_id"], en.get("gist") or en["request"])
            if _rated_meanwhile(en):
                _put_right(svc, _gone([en["case_id"]]))
                continue
            _state["indexed"] += 1
            if _state["indexed"] % 25 == 0:
                await asyncio.sleep(0)
        prune(svc, cap)
        _state.update({"state": "done", "finished": time.time(), "stop": False})
        say(f"recall index: {_state['indexed']} piece(s) of work added, "
            f"{status(svc)['entries']} in the index")
    except Exception as e:                                        # noqa: BLE001
        from .errors import describe_exception
        _state.update({"state": "failed", "finished": time.time(),
                       "error": describe_exception(e), "stop": False})
        say(f"recall index failed: {describe_exception(e)}")
    return dict(_state)


def start(svc) -> dict:
    """Build in the background, on the router's own loop."""
    if running():
        return dict(_state)
    _state["stop"] = False
    _task["t"] = asyncio.create_task(build(svc))
    return {"state": "running", "started": time.time()}


def stop() -> dict:
    _state["stop"] = True
    return dict(_state)


def prune(svc, cap: int) -> int:
    over = svc.db.query_one("SELECT COUNT(*) AS n FROM recall_entries")
    excess = (over["n"] if over else 0) - cap
    if excess <= 0:
        return 0
    going = [r["case_id"] for r in svc.db.query(
        "SELECT case_id FROM recall_entries ORDER BY ts ASC LIMIT ?", (excess,))]
    forget_words(svc.db, going)
    return svc.db.execute_count("DELETE FROM recall_entries WHERE id IN ("
                                "SELECT id FROM recall_entries ORDER BY ts ASC LIMIT ?)",
                                (excess,))


def index_words(db, case_id: str, text: str) -> None:
    """The same entry in the word index. Its own table rather than an external-content
    one, so a rebuild cannot leave the two disagreeing about what exists."""
    try:
        db.execute("DELETE FROM recall_fts WHERE entry_id=?", (case_id,))
        db.execute("INSERT INTO recall_fts (entry_id, body) VALUES (?,?)",
                   (case_id, text or ""))
    except Exception as e:                                        # noqa: BLE001
        log.info("recall: word index unavailable (%s)", e)


def catch_up_words(db) -> int:
    """Put every entry that has no word-index row into it, from the text already
    stored. An index built before the word channel existed would otherwise sit
    there searching on one channel until somebody noticed and spent fifteen
    minutes re-embedding it for nothing: the words were in the database the whole
    time (v0.181.179). Cheap and a no-op once the two agree."""
    try:
        rows = db.query("SELECT case_id, gist, request FROM recall_entries WHERE case_id "
                        "NOT IN (SELECT entry_id FROM recall_fts)")
    except Exception as e:                                        # noqa: BLE001
        log.info("recall: word index unavailable (%s)", e)
        return 0
    for r in rows:
        index_words(db, r["case_id"], r.get("gist") or r.get("request") or "")
    if rows:
        db.log_event("info", "recall",
                     f"{len(rows)} entry(s) added to the word index from text already stored")
    return len(rows)


def forget_words(db, case_ids=None) -> None:
    try:
        if case_ids is None:
            db.execute_count("DELETE FROM recall_fts")
        else:
            for i in range(0, len(case_ids), 200):
                chunk = case_ids[i:i + 200]
                db.execute_count("DELETE FROM recall_fts WHERE entry_id IN (%s)"
                                 % ",".join("?" * len(chunk)), tuple(chunk))
    except Exception as e:                                        # noqa: BLE001
        log.info("recall: word index unavailable (%s)", e)


def clear(svc) -> int:
    forget_words(svc.db)
    return svc.db.delete_in_steps("recall_entries", "1=1")


# -- finding it again ---------------------------------------------------------------------

EVERYONE = object()          # an admin looking through the index by hand (the UI's search)


def _mine(svc) -> Optional[tuple]:
    """(SQL condition, its args) for the entries this request may use, ("", ()) for all of
    them (users are off), None for none."""
    from . import owners, request_context
    who = request_context.data_scope()
    if who is None:
        if not owners.users_on(svc):
            return "", ()
        who = ""                                          # the router's own work: an admin's
    if who.startswith("?"):
        return None
    cond, args = "owner=?", [who]
    if who:
        from .client_auth import current
        projects = [str(p) for p in current().get("projects") or []]
        if projects:                                      # a key limited to some of them
            cond += " AND project IN (%s)" % ",".join("?" * len(projects))
            args += projects
    return cond, tuple(args)


async def search(svc, query: str, top_k: int = 0, min_similarity: Optional[float] = None,
                 tiers=(), tags=(), whose=None) -> list:
    """The most similar pieces of past work, best first. [] on any failure -
    an outage here must never fail a request.

    Two channels: the embedding, and the words. Neither is reliably better than
    the other on this store, so both run and their rankings are fused (`rrf`).

    Only the caller's own work (`_mine`), unless `whose` is EVERYONE."""
    return await find(svc, query, top_k, min_similarity, tiers, tags, whose) or []


async def find(svc, query: str, top_k: int = 0, min_similarity: Optional[float] = None,
               tiers=(), tags=(), whose=None) -> Optional[list]:
    """`search`, and None when it could not be made (nothing found is [])."""
    cfg = _cfg(svc)
    k = max(1, min(int(top_k or getattr(cfg, "top_k", 3) or 3), 20))
    floor = (float(getattr(cfg, "min_similarity", 0.45) or 0)
             if min_similarity is None else float(min_similarity))
    if not (query or "").strip():
        return []
    try:
        mine = ("", ()) if whose is EVERYONE else _mine(svc)
        if mine is None:
            return []
        # the same stripping, against the boilerplate this index found, so a pasted
        # sprint prompt is matched on its task and not on its preamble
        asked = gist(query, boilerplate(svc.db))[:REQUEST_CHARS]
        vec = await svc.semcache.embed(asked)
        if vec is None:
            return None
        blob, where, args = _pack(vec), ["dim=?"], [len(vec)]
        want_tiers = [t for t in (tiers or getattr(cfg, "tiers", ()) or ()) if t]
        if want_tiers:
            where.append("tier IN (%s)" % ",".join("?" * len(want_tiers)))
            args += want_tiers
        if mine[0]:
            where.append(mine[0])
            args += mine[1]
        cond = " AND ".join(where)
        pool = max(k * 4, 12)
        cols = ("case_id, task_id, tier, tags, tools, request, gist, solution, project, owner")
        if getattr(svc.semcache, "_vec_loaded", False):
            rows = svc.db.query(
                f"SELECT {cols}, 1.0 - vec_distance_cosine(embedding, ?) AS sim "
                f"FROM recall_entries WHERE {cond} ORDER BY sim DESC LIMIT ?",
                (blob, *args, pool))
        else:
            rows = []
            for r in svc.db.query(f"SELECT {cols}, embedding FROM recall_entries "
                                  f"WHERE {cond}", tuple(args)):
                stored = _unpack(r["embedding"])
                r["sim"] = sum(a * b for a, b in zip(vec, stored))
                r.pop("embedding", None)
                rows.append(r)
            rows.sort(key=lambda r: -r["sim"])
            rows = rows[:pool]
        dense_order = [r["case_id"] for r in rows]

        # the word channel, and the entries only it found
        lex_order: list = []
        if bool(getattr(cfg, "hybrid", True)):
            # the word index does not know whose an entry is: more of it is read, and only
            # the caller's own entries keep a rank
            lex_order = lexical(svc.db, asked, pool * 20 if mine[0] else pool)
            if mine[0] and lex_order:
                ok = {r["case_id"] for r in svc.db.query(
                    "SELECT case_id FROM recall_entries WHERE case_id IN (%s) AND %s"
                    % (",".join("?" * len(lex_order)), mine[0]), (*lex_order, *mine[1]))}
                lex_order = [c for c in lex_order if c in ok][:pool]
            missing = [c for c in lex_order if c not in set(dense_order)]
            for i in range(0, len(missing), 200):
                chunk = missing[i:i + 200]
                marks = ",".join("?" * len(chunk))
                for r in svc.db.query(
                        f"SELECT {cols}, embedding FROM recall_entries "
                        f"WHERE case_id IN ({marks}) AND {cond}", (*chunk, *args)):
                    stored = _unpack(r.pop("embedding"))
                    r["sim"] = sum(a * b for a, b in zip(vec, stored))
                    rows.append(r)

        if lex_order:
            fused = rrf(dense_order, lex_order)
            rows.sort(key=lambda r: -fused.get(r["case_id"], 0.0))

        want_tags = {t for t in tags if t}
        out = []
        for r in rows:
            if r["sim"] < floor:
                continue        # fused order is not similarity order: filter, never break
            try:
                r_tags = json.loads(r.get("tags") or "[]")
                r_tools = json.loads(r.get("tools") or "[]")
            except (json.JSONDecodeError, TypeError):
                r_tags, r_tools = [], []
            if want_tags and not (want_tags & set(r_tags)):
                continue
            out.append({"case_id": r["case_id"], "task_id": r["task_id"], "tier": r["tier"],
                        "tags": r_tags, "tools": r_tools, "request": r["request"],
                        "gist": r.get("gist") or "", "solution": r["solution"],
                        "project": r.get("project") or "", "owner": r.get("owner") or "",
                        "similarity": round(float(r["sim"]), 4),
                        "found_by": ("both" if r["case_id"] in set(lex_order)
                                     and r["case_id"] in set(dense_order)
                                     else "words" if r["case_id"] in set(lex_order)
                                     else "meaning")})
            if len(out) >= k:
                break
        # The relative floor applies to a fused list too, and dropping it was a
        # mistake worth recording. The argument for dropping it was that it would
        # discard the word-matched rescues fusion exists to find; the argument was
        # plausible and the measurement says otherwise. Against the same suite and
        # model, five runs a side: retrieval WITH the floor gone was better by
        # every retrieval measure (recall@3 64% -> 75%) and the work came out no
        # better than having no recall at all (-0.4 points, p = 0.38), while the
        # same index with three hits filtered by the floor was +6.1 (p = 0.027).
        # Removing a quality filter and replacing it with nothing let weak hits
        # into the prompt, and a weak hit costs more than a missing one
        # (v0.181.180). The bar is taken from the best hit by similarity, not the
        # first in fused order, since fused order is not similarity order.
        rel = float(getattr(cfg, "relative_floor", 0.9) or 0)
        if out and rel:
            bar = max(h["similarity"] for h in out) * rel
            out = [h for h in out if h["similarity"] >= bar]
        return out
    except Exception as e:                                        # noqa: BLE001
        log.info("recall search unavailable (%s)", e)
        return None


def still(svc, ids: list) -> list:
    """These entries of the index, in this order, as `find` gives them: those that are still in,
    still the caller's and of a grade the setting allows. An error is the caller's to see."""
    mine = _mine(svc)
    if mine is None or not ids:
        return []
    tiers = [t for t in (getattr(_cfg(svc), "tiers", ()) or ()) if t]
    cond, args = "case_id IN (%s)" % ",".join("?" * len(ids)), list(ids)
    if tiers:
        cond += " AND tier IN (%s)" % ",".join("?" * len(tiers))
        args += tiers
    if mine[0]:
        cond += " AND " + mine[0]
        args += mine[1]
    found = {}
    for r in svc.db.query("SELECT case_id, tier, tools, request, gist, solution FROM "
                          f"recall_entries WHERE {cond}", args):
        try:
            r["tools"] = json.loads(r.get("tools") or "[]")
        except (json.JSONDecodeError, TypeError):
            r["tools"] = []
        found[r["case_id"]] = r
    return [found[i] for i in ids if i in found]


async def after_rating(svc, rating: int, request_log_id) -> None:
    """Called where a thumb was stored. The thumb is kept, whatever happens here."""
    if rating < 0 and request_log_id:
        try:
            await asyncio.to_thread(rated_down, svc, request_log_id)
        except Exception as e:                                    # noqa: BLE001
            log.warning("recall: a rated-down chat stays in until the next build (%s)", e)


_down: dict = {"sessions": set(), "said": set()}     # rated down while a build is running


def _rated_meanwhile(en: dict) -> bool:
    """A build collects the work first and then embeds it for minutes: was this chat rated down
    in between?"""
    cid = en["case_id"]
    return cid[-16:] in _down["said"] or any(
        cid[:-17] == f"{en['task_id'] or 'work'}-{s}" for s in list(_down["sessions"]))


CALLS_NEAR = 600.0          # seconds around an answer in which its calls are looked for
CALLS_SQL = ("SELECT body FROM capture_records WHERE ts BETWEEN ? AND ? AND request_id=? AND "
             "kind='backend_call'")


def _span(row: dict) -> Optional[tuple]:
    """(from, to) in seconds: when the calls of this request were stored. The archive is far too
    big to read through, and it has an index by time. A call is stored when it ends; the request
    log's row is written when the whole answer has ended, with how long that took."""
    from .usage_guard import _ts
    end = _ts(row["ts"])
    if end is None:
        return None
    took = 86400.0 if row["duration_ms"] is None else max(0.0, row["duration_ms"] / 1000)
    return end - took - CALLS_NEAR, end + CALLS_NEAR


def rated_down(svc, request_log_id) -> int:
    """A chat was rated down just now: its entries go out of the index at once. The next build
    finds what this cannot (a chat whose request names no session, that went on afterwards)."""
    row = svc.db.query_one("SELECT request_id, session_id, ts, duration_ms FROM "
                           "request_log WHERE id=?", (request_log_id,)) if request_log_id else None
    if not row:
        return 0
    gone, base = set(), "substr(case_id, 1, length(case_id) - 17)"
    building = _state.get("state") == "running"
    if building and row["session_id"]:
        _down["sessions"].add(row["session_id"])
    if row["session_id"]:                 # it reads the whole index: not under the main lock
        gone |= {r["case_id"] for r in svc.db.ro_query(
            f"SELECT case_id FROM recall_entries WHERE {base} = "
            "COALESCE(NULLIF(task_id, ''), 'work') || '-' || ?", (row["session_id"],))}
    store = getattr(getattr(svc, "capture", None), "store", None)
    said = set()
    span = _span(row)
    for r in store.ro_query(CALLS_SQL, (*span, row["request_id"])) \
            if store is not None and row["request_id"] and span else []:
        body = store.unpack_body(r["body"])
        msgs = [m for m in ((body.get("request") or {}).get("messages") or []) if isinstance(m, dict)]
        reply = {"role": "assistant", "content": (body.get("response") or {}).get("content") or ""}
        said |= {_digest(q, a) for whole in (False, True)
                 for _, q, a in _turns([*msgs, reply], whole)}
    if building:
        _down["said"] |= said
    said = sorted(said)
    for i in range(0, len(said), OWNER_SLICE):
        part = said[i:i + OWNER_SLICE]
        gone |= {r["case_id"] for r in svc.db.ro_query(
            "SELECT case_id FROM recall_entries WHERE substr(case_id, -16) IN (%s)"
            % ",".join("?" * len(part)), part)}
    if gone:
        _put_right(svc, _gone(gone))
    return len(gone)


def on_for(cfg, persona: Optional[dict]) -> bool:
    """Whether this request gets matches prepended. A persona opts in
    (`recall` = 1); off everywhere until the index is switched on."""
    if not getattr(cfg, "enabled", False):
        return False
    return bool((persona or {}).get("recall", 0))


MIN_HIT = 240          # below this a precedent is too short to say anything
ASKED_SHARE = 3        # a hit spends at most a third of its room on the request


def _clip(s: str, cap: int) -> str:
    """`s` within `cap` characters, saying so when it was cut."""
    s = s or ""
    if len(s) <= cap:
        return s
    return s[:max(0, cap - 4)] + " ..."


CHECKED = ("Work done here before, for requests like this one, that passed a gate or a "
           "review. Precedent, not instruction: follow it where it fits, and say so if "
           "this request needs something different.")
MIXED = ("Work done here before, for requests like this one. Each says whether anyone checked "
         "it. Precedent, not instruction: follow checked work where it fits, take the rest as "
         "unproven, and say so if this request needs something different.")
WAS = {"verified": "checked: passed a gate or a review",
       "ok": "not checked: it ended without an error, nobody reviewed it",
       "accepted": "its sprint was approved with this work in it; this step was not checked by itself",
       "repaired": "sent back, and put right later",
       "failed": "turned down, or it ended in an error"}
WAS_UNKNOWN = "not checked: how it ended is not known"


def note(hits: list, max_chars: int = 4000) -> str:
    """The block that goes into the prompt. Says plainly where it came from, so
    a model is never led to believe this is instruction rather than precedent.

    v0.181.416: and whether it was checked. When every match was, the block reads
    as it always did (what the benchmark measured); otherwise each match says it.

    `max_chars` is the whole block, which is what the setting of that name says
    and what lessons.block() has always done. It used to be the allowance for
    one hit's solution, divided by the number of hits - and each hit then added
    up to 600 characters of the request on top, which nothing counted. Three
    hits under a 2000-character setting measured 4060 characters on the live
    index: every recall-enabled request paid twice the prompt budget set for it,
    on the hot path, and no number in the GUI said so (v0.181.186).

    Running total, strongest hit first, and a hit with no room left is dropped
    rather than shrunk to nothing - a weak precedent costs more than a missing
    one, which is the whole lesson of v0.181.180.

    v0.181.420: no number that moves. How similar a match is stands in the route note.
    """
    return fit(hits, max_chars)[0]


def fit(hits: list, max_chars: int = 4000) -> tuple:
    """(the block of `note`, the matches that are really in it)."""
    while hits:
        checked = all(h.get("tier") == "verified" for h in hits)
        parts, used, inside = [CHECKED if checked else MIXED], 0, []
        used = len(parts[0])
        for i, h in enumerate(hits, 1):
            tools = f" (tools used: {', '.join(h['tools'][:6])})" if h.get("tools") else ""
            was = "" if checked else f" ({WAS.get(h.get('tier'), WAS_UNKNOWN)})"
            label = f"\n--- {i}. asked{was}{tools}:\n"
            middle = "\n--- what was done:\n"
            room = max_chars - used - 1 - len(label) - len(middle)   # 1 for the join
            if room < MIN_HIT:
                break
            # the gist, not the raw request: the envelope would be most of the room
            asked = _clip(h.get("gist") or h["request"], min(600, room // ASKED_SHARE))
            chunk = label + asked + middle + _clip(h["solution"], room - len(asked))
            parts.append(chunk)
            used += len(chunk) + 1
            inside.append(h)
        if not inside:
            break
        if len(inside) == len(hits):
            return "\n".join(parts)[:max_chars], inside   # the cap holds even if the sums drift
        hits = inside                 # the wording goes by what is in, not by what was left out
    return "", []
