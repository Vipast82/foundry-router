"""Lessons: the mistakes this project keeps making, turned into rules it is told.

Item 3 of the "useful without fine-tuning" plan, and the other half of recall
(`recall.py`). Recall carries the work that passed; this carries what went
wrong, because a reviewer's finding is only worth something the second time if
nobody has to find it again.

Every finding the work earned is collected from the prepared store - a check
that failed, a reviewer's text, a vision pass asking for changes, a human
rejecting the work - and they are **clustered by meaning**, not by wording.
Two reviewers writing "keyboard copy is shown at touch sizes" and "Settings
shows key bindings in the pad frames" are the same lesson twice, and no regular
expression will ever say so. The embedding endpoint the semantic cache already
uses says so.

A cluster that bit enough separate pieces of work becomes a **candidate**: how
often it happened, which tasks it bit, and the real findings behind it. A model
may draft the one line that would have prevented it. Nothing is ever applied on
its own: the operator reads the candidate, writes or edits the rule, and
approves it. Only then does it go into a prompt, and only for a persona that
asks for it.

    proposed  ->  active     the rule goes into the prompt
              ->  rejected   never offered again

Mining again updates how often a lesson has happened and never touches what the
operator decided about it.

Settings: `lessons.*`. Off until it is switched on and a rule is approved.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from typing import Optional

from .db import utcnow
from .semcache import _pack, _unpack

log = logging.getLogger(__name__)

MAX_FINDINGS = 20_000          # newest first; a hard ceiling whatever the setting says
# A "mistake" that covers a third of every finding ever written is not a rule anyone
# can follow, it is a category. Such a cluster is reported and left out (v0.181.176).
MAX_CLUSTER_SHARE = 0.15
MIN_CHARS = 40                 # shorter than this says nothing a rule could prevent
TEXT_CHARS = 1200              # of one finding kept and embedded
_state: dict = {"state": "idle"}
_task: dict = {"t": None}

# a model that must never word a rule, judge, or help (operator's standing rule)
NEVER_DRAFT = re.compile(r"(?i)\b(fable|mythos)\b")

DRAFT_PROMPT = """Below are findings a reviewer, a gate or a person wrote about one
recurring mistake in this project. Write the ONE line that, had the model been told it
beforehand, would have prevented the mistake.

Rules for your answer:
- one sentence, imperative, at most 200 characters;
- about what to do, not about what went wrong;
- concrete enough to act on, general enough to apply next time;
- no preamble, no quotes, no markdown - the sentence only.

The findings:
{findings}"""


# -- the findings ------------------------------------------------------------------------

def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()[:TEXT_CHARS]


def _id(*parts) -> str:
    return hashlib.sha256("\x00".join(str(p) for p in parts).encode()).hexdigest()[:24]


def _iso(ts: float) -> str:
    from datetime import datetime, timezone
    try:
        return datetime.fromtimestamp(float(ts or 0), timezone.utc).isoformat(timespec="seconds")
    except (ValueError, OSError, OverflowError):
        return ""


def _from_review(facts: dict) -> list:
    """A frontier review's findings, with their severity."""
    out = []
    res = facts.get("result")
    if isinstance(res, str):
        try:
            res = json.loads(res)
        except (json.JSONDecodeError, TypeError):
            res = {}
    if not isinstance(res, dict):
        return out
    for key in ("findings", "blockers", "major", "minor", "info"):
        items = res.get(key)
        if not isinstance(items, list):
            continue
        for it in items:
            if isinstance(it, dict):
                text = it.get("text") or it.get("finding") or it.get("detail") or ""
                sev = str(it.get("severity") or it.get("level") or key)
            else:
                text, sev = it, key
            text = _clean(text)
            if len(text) >= MIN_CHARS:
                out.append((text, sev))
    return out


def findings(store, pid: str) -> list:
    """Every finding of one project, oldest first. Each is what somebody said was
    wrong, and where it came from."""
    out = []

    def add(ev, text, src, sev=""):
        text = _clean(text)
        if len(text) < MIN_CHARS:
            return
        out.append({"id": _id(src, ev.get("task_id"), text), "text": text, "source": src,
                    "severity": str(sev or "")[:40], "task_id": ev.get("task_id") or "",
                    "ts": float(ev.get("timestamp") or 0)})

    for ev in store.events(pid, "event_type='verification' AND verification_status='FAIL'"):
        f = ev.get("facts") or {}
        add(ev, f"{f.get('check') or ''}: {f.get('detail') or ''}", "check")
    for ev in store.events(pid, "event_type='review'"):
        f = ev.get("facts") or {}
        if str(f.get("verdict") or "").upper() in ("APPROVED", "APPROVE", "PASS"):
            continue
        for text, sev in _from_review(f):
            add(ev, text, "review", sev)
    for ev in store.events(pid, "event_type='human_correction'"):
        f = ev.get("facts") or {}
        for item in (f.get("findings") or []):
            add(ev, item.get("text") if isinstance(item, dict) else item, "human")
    for ev in store.events(pid, "event_type='label'"):
        f = ev.get("facts") or {}
        if f.get("label") == "gate_verdict":
            for ch in (f.get("failed") or []):
                if isinstance(ch, dict):
                    add(ev, f"{ch.get('name') or ch.get('check') or ''}: "
                            f"{ch.get('detail') or ch.get('reason') or ''}", "gate")
                else:
                    add(ev, ch, "gate")
        elif f.get("label") in ("vision_verdict", "critique"):
            if str(f.get("verdict") or "").upper() in ("APPROVED", "APPROVE"):
                continue
            for item in (f.get("findings") or []):
                add(ev, item.get("text") if isinstance(item, dict) else item,
                    "vision" if f.get("label") == "vision_verdict" else "critique")
    out.sort(key=lambda r: r["ts"])
    return out


def collect(svc, limit: int, log_fn=print) -> list:
    """The newest findings across every project in the prepared store. Reads
    SQLite, so it is called in a thread."""
    from foundry_training.store import TrainingStore

    from . import training_prep
    root = training_prep._dirs(svc)["store"]
    if not (root / "normalized.sqlite").exists():
        raise FileNotFoundError("the prepared store is empty - let the router prepare its "
                                "dataset first (Logs → Training → Dataset)")
    store = TrainingStore(str(root), allow_in_repo=True)
    out, seen = [], set()
    for pid in store.projects():
        for f in findings(store, pid):
            if f["id"] in seen:
                continue
            seen.add(f["id"])
            out.append(f)
    out.sort(key=lambda r: r["ts"], reverse=True)
    log_fn(f"lessons: {len(out)} finding(s) in the store")
    return out[:limit]


# -- clustering by meaning ---------------------------------------------------------------

def _cos(a: list, b: list) -> float:
    return sum(x * y for x, y in zip(a, b))


def cluster(rows: list, floor: float) -> list:
    """Leader clustering on L2-normalized vectors: a finding joins the cluster whose
    ANCHOR it is closest to, if it is at least `floor` close to it, else it starts
    its own. Newest first on the way in, so a cluster is named after its newest
    finding.

    The anchor never moves, and that is the whole point. Averaging the members into
    a centre and comparing against that lets a cluster walk across the space - each
    addition tugs the centre a little further - until it absorbs everything nearby.
    On the first real run that put 3,577 of 8,000 findings in one "mistake" and
    7,606 of them in twelve, which is not a rulebook, it is a shrug (v0.181.176).
    Against a fixed anchor, "within 0.80" means the same thing for the first member
    and the thousandth."""
    out: list = []
    for r in rows:
        vec = r["vec"]
        best, best_sim = None, floor
        for c in out:
            sim = _cos(vec, c["anchor_vec"])
            if sim >= best_sim:
                best, best_sim = c, sim
        if best is None:
            out.append({"anchor": r["id"], "anchor_vec": list(vec), "members": [r]})
        else:
            best["members"].append(r)
    return out


# -- candidates --------------------------------------------------------------------------

def _cfg(svc):
    return getattr(svc.config_store.config, "lessons", None)


def _known(db) -> list:
    """Every lesson with its anchor's vector, when that finding is still embedded."""
    out = []
    for r in db.query("SELECT l.id, l.anchor, l.state, f.embedding FROM lessons l "
                      "LEFT JOIN lesson_findings f ON f.finding_id = l.anchor"):
        try:
            vec = _unpack(r["embedding"]) if r.get("embedding") else None
        except Exception:                                         # noqa: BLE001
            vec = None
        out.append({"id": r["id"], "anchor": r["anchor"], "state": r["state"], "vec": vec})
    return out


def _match(c: dict, known: list, floor: float) -> Optional[dict]:
    """The lesson this cluster is. v0.181.372 (05/L1): the anchor is the cluster's newest
    finding, so the next finding of the same kind made a new anchor, and a rejected lesson
    came back as new (an approved one got a double). Now: the same anchor, else a lesson
    whose anchor is one of this cluster's findings, else the lesson whose anchor is closest
    to this cluster's, at least `floor` close."""
    known = [k for k in known if not k.get("taken")]     # each lesson is one cluster of a pass
    by_anchor = {k["anchor"]: k for k in known}
    if c["anchor"] in by_anchor:
        return by_anchor[c["anchor"]]
    for m in c["members"]:
        if m["id"] in by_anchor:
            return by_anchor[m["id"]]
    best, best_sim = None, floor
    for k in known:
        if k["vec"] and len(k["vec"]) == len(c["anchor_vec"]):
            sim = _cos(c["anchor_vec"], k["vec"])
            if sim >= best_sim:
                best, best_sim = k, sim
    return best


def _upsert(db, c: dict, known: Optional[list] = None, floor: float = 2.0) -> tuple:
    """A cluster as a candidate: (its state, or "new"; the anchor it is stored under). An
    existing one keeps whatever the operator decided, its wording and its anchor; only what
    was measured is refreshed."""
    members = sorted(c["members"], key=lambda m: m["ts"])
    tasks = sorted({m["task_id"] for m in members if m["task_id"]})
    sources = sorted({m["source"] for m in members})
    examples = [m["text"] for m in members[-6:]]
    row = _match(c, known if known is not None else _known(db), floor)
    fields = (len(members), json.dumps(tasks), json.dumps(sources), json.dumps(examples),
              _iso(members[0]["ts"]), _iso(members[-1]["ts"]))
    if row:
        row["taken"] = True
        # the operator's scope is theirs, like the wording: only measurements refresh
        db.execute("UPDATE lessons SET seen=?, tasks=?, sources=?, examples=?, first_seen=?, "
                   "last_seen=? WHERE id=?", (*fields, row["id"]))
        return row["state"], row["anchor"]
    db.execute("INSERT INTO lessons (ts, anchor, rule, draft, seen, tasks, sources, examples, "
               "first_seen, last_seen, state, scope) "
               "VALUES (?,?,'','',?,?,?,?,?,?,'proposed',?)",
               (utcnow(), c["anchor"], *fields, scope_from(tasks)))
    if known is not None:
        known.append({"id": None, "anchor": c["anchor"], "state": "proposed", "taken": True,
                      "vec": list(c["anchor_vec"])})
    return "new", c["anchor"]


def _forget_stale(db, anchors: list) -> int:
    """Candidates this pass did not produce again are dropped.

    Clustering changes - a threshold, better stripping, more findings - and a
    candidate from an older pass then describes a grouping that no longer exists.
    Leaving it costs more than it saves: the first fixed run left a stale
    3,577-finding "mistake" sitting at the top of the queue, above every real
    candidate, because the list is ordered by how often something happened
    (v0.181.178). What the operator DECIDED is never touched - an approved rule
    stays approved and a rejected one stays rejected - only the ones still waiting.
    """
    rows = db.query("SELECT id, anchor FROM lessons WHERE state='proposed'")
    stale = [r["id"] for r in rows if r["anchor"] not in set(anchors)]
    for i in range(0, len(stale), 400):
        chunk = stale[i:i + 400]
        db.execute_count("DELETE FROM lessons WHERE id IN (%s)" % ",".join("?" * len(chunk)),
                         tuple(chunk))
    return len(stale)


def status(svc) -> dict:
    cfg = _cfg(svc)
    by = {r["state"]: r["n"] for r in svc.db.query(
        "SELECT state, COUNT(*) AS n FROM lessons GROUP BY state")}
    cached = svc.db.query_one("SELECT COUNT(*) AS n FROM lesson_findings") or {}
    return {"by_state": by, "proposed": by.get("proposed", 0), "active": by.get("active", 0),
            "rejected": by.get("rejected", 0), "findings_cached": cached.get("n") or 0,
            "enabled": bool(getattr(cfg, "enabled", False)),
            "min_seen": int(getattr(cfg, "min_seen", 3) or 3),
            "min_tasks": int(getattr(cfg, "min_tasks", 2) or 2),
            "cluster_similarity": float(getattr(cfg, "cluster_similarity", 0.8) or 0),
            "max_findings": int(getattr(cfg, "max_findings", 8000) or 0),
            "max_chars": int(getattr(cfg, "max_chars", 1500) or 0),
            # approved and not in the prompt, because the budget ran out: the one
            # number that said nothing when two rules silently fell off the end
            "dropped": len(rulebook(svc.db, int(getattr(cfg, "max_chars", 1500) or 1500))[1]),
            # active rules that only reach the work they name
            "scoped": int((svc.db.query_one(
                "SELECT COUNT(*) AS n FROM lessons WHERE state='active' AND "
                "COALESCE(scope,'')<>''") or {}).get("n") or 0),
            "hours": int(getattr(cfg, "mine_hours", 0) or 0),
            "below_bar": int(_state.get("below_bar") or 0),
            "draft_model": getattr(cfg, "draft_model", "") or "",
            "run": dict(_state)}


def running() -> bool:
    t = _task["t"]
    return t is not None and not t.done()


def due(svc, now: Optional[float] = None) -> bool:
    """A scheduled pass only ever adds candidates to the queue; it can neither
    approve nor change a rule, so leaving it on is safe."""
    cfg = _cfg(svc)
    if not getattr(cfg, "enabled", False) or running():
        return False
    hours = int(getattr(cfg, "mine_hours", 0) or 0)
    if hours <= 0 or _state.get("state") == "running":
        return False
    return (now or time.time()) - float(_state.get("finished") or 0) >= hours * 3600


def lessons(db, state: str = "", limit: int = 200) -> list:
    where, args = ("WHERE state=?", (state,)) if state else ("", ())
    out = []
    for r in db.query(f"SELECT * FROM lessons {where} ORDER BY seen DESC, last_seen DESC "
                      f"LIMIT {max(1, min(limit, 1000))}", args):
        for k in ("tasks", "sources", "examples"):
            try:
                r[k] = json.loads(r.get(k) or "[]")
            except (json.JSONDecodeError, TypeError):
                r[k] = []
        out.append(r)
    return out


async def mine(svc, log_fn=None) -> dict:
    """Collect the findings, embed the ones not embedded yet, cluster them, and
    write the candidates. Everything the operator decided is left alone."""
    say = log_fn or (lambda m: svc.db.log_event("info", "lessons", m))
    cfg = _cfg(svc)
    limit = max(10, min(int(getattr(cfg, "max_findings", 8000) or 8000), MAX_FINDINGS))
    floor = float(getattr(cfg, "cluster_similarity", 0.8) or 0.8)
    min_seen = max(1, int(getattr(cfg, "min_seen", 3) or 3))
    min_tasks = max(1, int(getattr(cfg, "min_tasks", 2) or 2))
    _state.update({"state": "running", "started": time.time(), "findings": 0, "embedded": 0,
                   "clusters": 0, "new": 0, "error": "", "stop": False})
    try:
        rows = await asyncio.to_thread(collect, svc, limit, say)
        _state["findings"] = len(rows)
        # A finding carries an envelope of its own: every vision finding opens with
        # the model and persona that wrote it and the path of the frame it looked at.
        # Embedding that makes thousands of unrelated findings look alike - the same
        # mistake recall made (v0.181.176), so the same machinery fixes it.
        from .recall import common_lines, gist
        common = common_lines([r["text"] for r in rows])
        for r in rows:
            r["gist"] = gist(r["text"], common)
        _state["boilerplate"] = len(common)
        say(f"lessons: {len(common)} boilerplate phrase(s) dropped before embedding")
        have = {r["finding_id"]: r for r in svc.db.query(
            "SELECT finding_id, embedding, gist FROM lesson_findings")}
        for r in rows:
            if _state.get("stop"):
                break
            hit = have.get(r["id"])
            if hit and (hit.get("gist") or "") == r["gist"]:
                r["vec"] = _unpack(hit["embedding"])
                continue            # same text, same stripping: the vector still stands
            vec = await svc.semcache.embed(r["gist"])
            if vec is None:
                if not _state["embedded"]:
                    raise RuntimeError("the embedding endpoint is not answering - set it up "
                                       "under Routing → Semantic cache first")
                continue
            r["vec"] = vec
            svc.db.execute(
                "INSERT OR REPLACE INTO lesson_findings (finding_id, ts, source, severity, "
                "task_id, text, gist, embedding, dim) VALUES (?,?,?,?,?,?,?,?,?)",
                (r["id"], _iso(r["ts"]), r["source"], r["severity"], r["task_id"], r["text"],
                 r["gist"], _pack(vec), len(vec)))
            _state["embedded"] += 1
            if _state["embedded"] % 25 == 0:
                await asyncio.sleep(0)
        if _state.get("stop"):
            # v0.181.372 (05/L1): a stopped pass read part of the findings. Clustering that part
            # dropped the waiting candidates the rest holds; it writes nothing now
            _state.update({"state": "stopped", "finished": time.time(), "stop": False,
                           "gone": 0})
            say(f"lessons: stopped after {_state['embedded']} new finding(s) were embedded; "
                "no candidate was written or dropped")
            return dict(_state)
        rows = [r for r in rows if r.get("vec")]
        clusters = await asyncio.to_thread(cluster, rows, floor)
        _state["clusters"] = len(clusters)
        new, huge, thin, kept = 0, 0, 0, []
        known = _known(svc.db)          # a few hundred rows, like the writes below
        ceiling = max(min_seen, int(len(rows) * MAX_CLUSTER_SHARE))
        # the clusters that hold a stored lesson's own finding choose first: the others may only
        # be close to it (one of them took a rejected lesson's place, and its mistake was lost)
        anchors = {k["anchor"] for k in known}
        clusters.sort(key=lambda c: not (c["anchor"] in anchors
                                         or any(m["id"] in anchors for m in c["members"])))
        for c in clusters:
            tasks = {m["task_id"] for m in c["members"] if m["task_id"]}
            if len(c["members"]) < min_seen or len(tasks) < min_tasks:
                thin += 1
                continue
            if len(c["members"]) > ceiling:
                huge += 1
                continue            # a category, not a mistake: no rule could cover it
            st, anchor = _upsert(svc.db, c, known, floor)
            kept.append(anchor)
            if st == "new":
                new += 1
        _state["too_broad"] = huge
        _state["below_bar"] = thin
        _state["gone"] = _forget_stale(svc.db, kept)
        _state.update({"state": "done", "finished": time.time(), "new": new, "stop": False})
        say(f"lessons: {len(clusters)} cluster(s) from {len(rows)} finding(s), "
            f"{new} new candidate(s) waiting for you"
            + (f"; {thin} below the bar" if thin else "")
            + (f"; {huge} too broad to be a rule" if huge else "")
            + (f"; {_state['gone']} stale candidate(s) dropped" if _state.get("gone") else ""))
    except Exception as e:                                        # noqa: BLE001
        from .errors import describe_exception
        _state.update({"state": "failed", "finished": time.time(),
                       "error": describe_exception(e), "stop": False})
        say(f"lessons mining failed: {describe_exception(e)}")
    return dict(_state)


def start(svc) -> dict:
    if running():
        return dict(_state)
    _state["stop"] = False
    _task["t"] = asyncio.create_task(mine(svc))
    return {"state": "running", "started": time.time()}


def stop() -> dict:
    _state["stop"] = True
    return dict(_state)


# -- wording, and the operator's decision ------------------------------------------------

async def draft(svc, lesson_id: int, model: str = "") -> dict:
    """Ask a model for the one line that would have prevented this. The wording
    is a suggestion in its own field; the rule stays empty until the operator
    writes or accepts one."""
    cfg = _cfg(svc)
    model = (model or getattr(cfg, "draft_model", "") or "").strip()
    if not model:
        return {"ok": False, "error": "no drafting model is set (Lessons -> draft with)"}
    if NEVER_DRAFT.search(model):
        return {"ok": False, "error": f"{model} may not word a rule - a Fable-class model is "
                                      f"never used as a helper or a judge here"}
    row = svc.db.query_one("SELECT * FROM lessons WHERE id=?", (lesson_id,))
    if not row:
        return {"ok": False, "error": "no such lesson"}
    try:
        examples = json.loads(row.get("examples") or "[]")
    except (json.JSONDecodeError, TypeError):
        examples = []
    if not examples:
        return {"ok": False, "error": "this lesson has no findings behind it"}
    text = DRAFT_PROMPT.format(findings="\n".join(f"- {e}" for e in examples[:6]))
    try:
        result, backend = await svc.pool.chat(model, [{"role": "user", "content": text}],
                                              max_tokens=300)
    except Exception as e:                                        # noqa: BLE001
        from .errors import describe_exception
        return {"ok": False, "error": describe_exception(e)}
    from .usage import account_alone
    account_alone(svc.db, svc.registry, svc.pool, model, backend, result, "lessons")
    from .brain import prompts
    _think, clean = prompts.split_think(result.content or "")
    first = clean.strip().splitlines()[0] if clean.strip() else ""
    line = _clean(first.strip().strip('"'))[:300]
    if not line:
        return {"ok": False, "error": f"{model} returned nothing to use"}
    svc.db.execute("UPDATE lessons SET draft=? WHERE id=?", (line, lesson_id))
    return {"ok": True, "draft": line, "model": model, "backend": backend}


def decide(svc, lesson_id: int, state: str, rule: str = "", who: str = "operator",
           scope: Optional[str] = None) -> dict:
    """Approve (with the wording that goes into the prompt), reject, or put a
    lesson back. A rule is never active without wording."""
    if state not in ("active", "rejected", "proposed"):
        raise ValueError("a lesson is proposed, active or rejected")
    row = svc.db.query_one("SELECT * FROM lessons WHERE id=?", (lesson_id,))
    if not row:
        raise ValueError("no such lesson")
    rule = _clean(rule or row.get("rule") or "")[:300]
    if state == "active" and not rule:
        raise ValueError("write the rule that goes into the prompt before approving it")
    keep = row.get("scope") or ""
    scope = keep if scope is None else _clean(scope)[:200]
    svc.db.execute("UPDATE lessons SET state=?, rule=?, scope=?, decided_by=?, decided_at=? "
                   "WHERE id=?", (state, rule, scope, who, utcnow(), lesson_id))
    svc.db.log_event("info", "lessons", f"lesson {lesson_id} {state} by {who}"
                     + (f" for {scope}" if state == "active" and scope else "")
                     + (f": {rule}" if state == "active" else ""))
    return {"ok": True, "id": lesson_id, "state": state, "rule": rule, "scope": scope}


def forget(svc, lesson_id: int) -> int:
    return svc.db.execute_count("DELETE FROM lessons WHERE id=?", (lesson_id,))


# -- what reaches the model --------------------------------------------------------------

def on_for(cfg, persona: Optional[dict]) -> bool:
    if not getattr(cfg, "enabled", False):
        return False
    return bool((persona or {}).get("lessons", 0))


SCOPE_CAP = 6000       # of the request we read looking for a task id
_WORD = r"[A-Za-z0-9]"


def scope_from(tasks: list) -> str:
    """A scope proposed from the task ids a cluster was mined from: the families
    it bit, as patterns, or "" when it is spread too wide to be about one kind of
    work.

    Measured on the queue this was built for: of 180 candidates, 39 came from one
    family, 118 from two and 23 from three or more, and all seven rules approved
    first came from VQ and VR-AS alone. So the task list is a good enough guess
    to put in front of the operator, who edits or clears it (v0.181.189).
    """
    fams = sorted({_family(t) for t in tasks if t})
    if not fams or len(fams) > 2:
        return ""                     # everywhere, which is what an empty scope means
    # a bare prefix, because the separator is not consistent: VQ-17 puts a dash
    # after the family and VR-AS09 does not, so a pattern carrying one matches
    # half the ids it should
    return ",".join(f + "*" for f in fams)


def _family(task: str) -> str:
    """VR-AS09 -> VR-AS, VQ-14b -> VQ, POL-7a -> POL, WIRE-2 -> WIRE: the letters
    that name the kind of work, stopping at the number that names the sprint."""
    keep = []
    for p in str(task or "").split("-"):
        head = re.match(r"[A-Za-z]+", p or "")
        if not head:
            break                               # the part is a number: done
        keep.append(head.group())
        if head.group() != p:
            break                               # letters then digits: AS09 ends it
    return "-".join(keep)


def in_scope(scope: str, text: str) -> bool:
    """Whether a rule scoped to `scope` belongs in a request that reads like
    `text`. An empty scope is everywhere.

    The patterns are matched against the request rather than a task id being
    pulled out of it first. `interventions.sprint_of` exists and would be the
    obvious thing to use, but its pattern matches `C15` and `R1` as readily as
    `VQ-17`, so extracting first adds a way to be wrong that testing the
    patterns directly does not have.
    """
    pats = [p.strip() for p in str(scope or "").split(",") if p.strip()]
    if not pats:
        return True
    head = (text or "")[:SCOPE_CAP]
    for p in pats:
        if p.endswith("*"):
            stem = re.escape(p[:-1])
            if re.search(rf"(?<!{_WORD}){stem}", head):
                return True
        elif re.search(rf"(?<!{_WORD}){re.escape(p)}(?!{_WORD})", head):
            return True
    return False


def request_text(messages: list) -> str:
    """The part of a request a task id is named in: the system turns and the
    first thing the user said, which is where a sprint brief puts it."""
    out = []
    for m in (messages or [])[:6]:
        c = m.get("content")
        if isinstance(c, str) and c.strip():
            out.append(c[:SCOPE_CAP])
            if m.get("role") == "user":
                break
    return "\n".join(out)[:SCOPE_CAP]


HEAD = ("Rules this project learned the hard way. Each one is a mistake that was made "
        "here more than once and was approved as a rule by the operator - follow them.")


def rulebook(db, max_chars: int = 1500, text: Optional[str] = None) -> tuple:
    """The approved rulebook, most-seen first, as it goes into the prompt, and the
    ids of any rules there was no room for.

    A rule that does not fit is skipped, not treated as the end of the list. It
    used to stop the loop, so one long rule hid every rule after it however
    small - which is what happened the first time seven rules were approved
    against a 1500-character budget needing 1834: the two with the fewest
    findings vanished, the GUI still said seven were active, and nothing
    anywhere said otherwise. The operator is told now, by the note that goes
    with the block and by the count in status() (v0.181.187).
    """
    ids, dropped, held = choose(db, max_chars, text)
    return wording(db, ids, max_chars), dropped, held


def wording(db, ids: list, max_chars: int = 1500) -> str:
    """The rules of `choose`, in that order, as they are worded now. One that was withdrawn or
    deleted since is left out (v0.181.420)."""
    found = {int(r["id"]): r["rule"] for r in db.query(
        "SELECT id, rule FROM lessons WHERE state='active' AND rule<>'' AND id IN (%s)"
        % ",".join("?" * len(ids)), ids)} if ids else {}
    parts, used = [HEAD], len(HEAD)
    for i in ids:
        line = f"{len(parts)}. {found.get(i, '')}"      # the numbering stays contiguous
        if i in found and used + len(line) + 1 <= max_chars:
            parts.append(line)
            used += len(line) + 1
    return "\n".join(parts) if len(parts) > 1 else ""


def choose(db, max_chars: int = 1500, text: Optional[str] = None) -> tuple:
    """(ids of the rules that go into the prompt, those there was no room for, those that are
    for other work)."""
    rows = db.query("SELECT id, rule, seen, scope FROM lessons WHERE state='active' "
                    "AND rule<>'' ORDER BY seen DESC, id ASC")
    if not rows:
        return [], [], []
    held = []
    if text is not None:                      # None means "every rule", for the GUI
        keep = []
        for r in rows:
            (keep if in_scope(r["scope"] or "", text) else held).append(r)
        rows = keep
    ids, used, dropped = [], len(HEAD), []
    for r in rows:
        line = f"{len(ids) + 1}. {r['rule']}"
        if used + len(line) + 1 > max_chars:
            dropped.append(int(r["id"]))
            continue
        ids.append(int(r["id"]))
        used += len(line) + 1
    return ids, dropped, [int(r["id"]) for r in held]


def block(db, max_chars: int = 1500, text: Optional[str] = None) -> str:
    """The rulebook text alone, for callers that have nowhere to report a drop."""
    return rulebook(db, max_chars, text)[0]
