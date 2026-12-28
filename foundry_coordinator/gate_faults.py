"""A fault of the test harness is not a fault of the game ([automation] gate_faults).

1. A scripted Studio gate that stopped because Studio's scripts were not HEAD's (Rojo, the plugin,
   the place) is repaired and asked for again, twice at most, before the sprint is stopped.
2. A gate whose only faults are a few red rows runs those rows once more, unchanged, before a
   session, a repair or a merge hears of them. What is red again is real; the second result is the
   one that counts, when it played every one of those rows itself. Where it cannot run, or does not
   get Studio in AGAIN_WAIT_S, the first result counts.
3. A row that was red and passes at the same code FLIPS. It never passes in silence: it gets a
   label and an owner (the sprint its check belongs to), whoever asked for the gate is told, and it
   stays on the Quality page until it passed STEADY fresh runs in a row (STEADY_CHANGED after its
   check was changed).

The streaks behind the measure are kept with quality_records alone too. Not covered: the gates of
the fast lane, and a run by hand (`foundry studio-calls run`) is not run a second time.
"""

from __future__ import annotations

import json
import re

SETTING = "gate_faults"
MAX_ROWS = 8                  # more red rows than this: something they share, not a flip
SYNC_TRIES, SYNC_WAIT_S = 2, 90
STEADY, STEADY_CHANGED = 10, 3
AGAIN_WAIT_S, FAULT_WAIT_S = 1800, 900
SHOWN = 40
INDEX = "tests/RegressionIndex.lua"

SCHEMA = """
CREATE TABLE IF NOT EXISTS gate_flips (
  project_id TEXT, row TEXT, file TEXT, file_sha TEXT, owner TEXT, first_ts REAL, last_ts REAL,
  times INTEGER, tasks TEXT, passes INTEGER DEFAULT 0, changed INTEGER DEFAULT 0, state TEXT, why TEXT,
  track TEXT DEFAULT '',
  PRIMARY KEY (project_id, row));
CREATE TABLE IF NOT EXISTS gate_streaks (
  run_id TEXT PRIMARY KEY, project_id TEXT, task_id TEXT, fails INTEGER, changed TEXT, ts REAL);
CREATE INDEX IF NOT EXISTS idx_gstreaks_task ON gate_streaks(project_id, task_id);
"""


def on(P) -> bool:
    from .automation import get
    try:
        return get(P, SETTING) is True
    except (KeyError, TypeError):
        return False


def migrate(store) -> None:
    if getattr(store, "_gate_faults_ready", False):
        return
    for stmt in SCHEMA.split(";"):
        if stmt.strip():
            store.x(stmt)
    store._gate_faults_ready = True


# ------------------------------------------------------------------ 1. Studio is not in sync

def sync_again(c, P, t: dict, run: dict, error: str) -> dict | None:
    """The request to ask for again after a sync stop, its repair started; None = a stop."""
    from . import autoheal as AH
    n = int(run.get("sync_tries") or 0)
    if not on(P) or run.get("cli") or run.get("track") or n >= SYNC_TRIES:
        return None
    sig = AH.infra_signature(error)
    if sig not in AH.STUDIO_SYNC_SIGS or sig in AH.STALE_SIGS and AH._studio_sync(c, P) == "manual":
        return None                  # copied by hand: only its session can copy HEAD again
    done = AH.repair(c, P, {**t, "blocker": error}, sig, "restart")
    c.store.event(P.id, t["task_id"], "studio_calls_sync_retry", detail={
        "run_id": run.get("run_id"), "error": str(error)[:400], "signature": sig, "try": n + 1,
        "of": SYNC_TRIES, "repairs": [r.get("repair") for r in done]})
    return {**_same(run), "sync_tries": n + 1, "not_before": c.clock() + SYNC_WAIT_S, "sync_sig": sig,
            "job": next((str(r["job"]) for r in done if r.get("job")), ""), "since": c.clock()}


def sync_waits(c, P, pend: dict) -> bool:
    """Is the repair before this request still on its way?"""
    from . import autoheal as AH
    now = c.clock()
    if now < float(pend.get("not_before") or 0):
        return True
    since = float(pend.get("since") or 0)
    if pend.get("job") and AH.studio_job_runs(c, pend["job"], since):
        return True
    return bool(pend.get("sync_sig")) and now - since < FAULT_WAIT_S \
        and AH.fault_present(c, P, pend["sync_sig"]) is True


def _same(run: dict) -> dict:
    """The run's own request, to be started again."""
    import time
    return {"req": dict(run.get("req") or {}), "ts": time.time(),
            **{k: run.get(k) for k in ("session_id", "auto", "cli", "track", "again") if run.get(k)},
            "sync_tries": int(run.get("sync_tries") or 0)}


# ------------------------------------------------------------------ 2. once more, unchanged

def red(outcome: dict) -> list:
    return [str(f["row"]) for f in outcome.get("failures") or [] if f.get("row")]


def _other_faults(rows: list, v: dict) -> bool:
    """Is a required check red that is not one of these rows? A rerun would not answer for it."""
    ok = {f"regression.{x}" for x in rows} | {"regression.verdict"}
    return any(isinstance(x, dict) and x.get("required") and x.get("result") != "PASS"
               and x.get("id") not in ok and not re.fullmatch(r"regression\.call\d+", str(x.get("id")))
               for x in v.get("checks") or [])


def once_more(c, P, t: dict, run: dict, outcome: dict, text: str, v: dict | None = None,
              flips: list = ()) -> dict | None:
    """The request that runs the red rows again, with this first result in it; None = it counts."""
    rows, v = red(outcome), v or {}
    if not on(P) or run.get("again") or run.get("cli") or outcome.get("stage") == "host" \
            or outcome.get("result") == "PASS" or not 0 < len(rows) <= MAX_ROWS or _other_faults(rows, v):
        return None
    c.store.event(P.id, t["task_id"], "studio_calls_again", detail={
        "run_id": run.get("run_id"), "head": run.get("head"), "rows": rows,
        "track": str(run.get("track") or "")})
    pend = _same(run)
    pend["req"]["rerun"] = "failed"              # what passed is not played again
    return {**pend, "again": {
        "outcome": {k: x for k, x in outcome.items() if k != "prompt"}, "text": text,
        "since": c.clock(), "flips": list(flips), "v": _brief(t["task_id"], v)}}


def _brief(tid: str, v: dict) -> dict:
    """What is still needed of the first result when the second one cannot count."""
    cut = lambda x, n: str(x or "")[:n]                           # noqa: E731
    return {"sprint": tid,
            "failures": [{**{k: f.get(k) for k in ("row", "verdict", "calls", "lines")},
                          "detail": cut(f.get("detail"), 300),
                          "fail_lines": [cut(x, 300) for x in (f.get("fail_lines") or [])[:5]]}
                         for f in v.get("failures") or []][:MAX_ROWS],
            "manual": [{"row": m.get("row"), "why": cut(m.get("why"), 200)} for m in v.get("manual") or []][:20],
            "rows": {str(k): {"verdict": r.get("verdict"), "fresh": True}
                     for k, r in (v.get("rows") or {}).items() if isinstance(r, dict) and r.get("fresh")}}


def replayed(again: dict, v: dict | None) -> bool:
    """Did the second run play every row that was red? A result taken over from an older run, or a
    row left out as red before the sprint, is no answer."""
    rows = (v or {}).get("rows") or {}
    return all((rows.get(x) or {}).get("fresh") and rows[x].get("verdict") in ("PASS", "FAIL")
               for x in red(again.get("outcome") or {}))


def merged(again: dict, v: dict | None) -> dict | None:
    """Both runs of one gate as one result: what the second did not play stays as the first left it."""
    first = (again.get("v") or {}).get("rows") or {}
    if not first or not isinstance(v, dict):
        return v
    new = {k: r for k, r in (v.get("rows") or {}).items() if isinstance(r, dict) and r.get("fresh")}
    return {**v, "rows": {**(v.get("rows") or {}), **first, **new}}


# ------------------------------------------------------------------ 3. rows that flip

def same_code(P, tid: str, a: str, b: str) -> bool:
    """Did only what a gate itself writes change between the two commits?"""
    from . import studio_calls as SC
    from .profile import matches_any
    from .quality import paper
    if not a or not b:
        return False
    try:
        if a != b and not P.ws.is_ancestor(a, b):
            return False
        changed = P.ws.changed_files(a, b)
    except Exception:                                             # noqa: BLE001 (git cannot say)
        return False
    pats = [x.replace("{task}", tid) for x in
            list(SC.EXEMPT) + list(SC.settings(P).get("outputs") or [])]
    return all(paper(f) or matches_any(f, pats) for f in changed)


def passed(v: dict | None) -> set:
    """The rows this run played and that passed (not the ones it carried)."""
    return {str(k) for k, r in ((v or {}).get("rows") or {}).items()
            if isinstance(r, dict) and r.get("verdict") == "PASS" and r.get("fresh")}


def _file(P, row: str) -> str:
    fn = getattr(P.adapter, "expectation_rows", None)
    try:
        rows = fn(INDEX, P.ws.show_at("HEAD", INDEX)) if callable(fn) else None
        name = str(((rows or {}).get(row) or {}).get("rest", {}).get("file") or "")
        for path in (f"tests/{name}.lua", f"tests/{name}.luau") if name else ():
            if P.ws.run("ls-tree", "--name-only", "HEAD", "--", path).strip():
                return path
    except Exception:                                             # noqa: BLE001 (no index, no git)
        pass
    return ""


def _blob(P, path: str) -> str:
    try:
        return P.ws.run("rev-parse", f"HEAD:{path}").strip() if path else ""
    except Exception:                                             # noqa: BLE001
        return ""


def owner(c, P, row: str, path: str) -> str:
    """The sprint a check belongs to: the one it is named after, else the last one whose own commit
    ("<sprint>: ...") changed its file; "" = none known."""
    from .second_look import names_sprint
    known = [r["task_id"] for r in c.store.q("SELECT task_id FROM tasks WHERE project_id=?", (P.id,))]
    named = [x for x in known if names_sprint(row, x) or (path and names_sprint(path, x))]
    if named:
        return max(named, key=len)
    try:
        subjects = P.ws.run("log", "-30", "--format=%s", "--", path).split("\n") if path else []
    except Exception:                                             # noqa: BLE001
        subjects = []
    for s in subjects:
        for x in sorted(known, key=len, reverse=True):
            if re.match(rf"\W{{0,2}}{re.escape(x)}(?![\w-])", s):
                return x
    return ""


def note(c, P, t: dict, reds: dict, now: dict, v: dict | None) -> tuple:
    """After every gate that gave a result: label the rows that flipped and count the steady runs of
    the labelled ones. `reds` is the sprint's {row: {head, run_id}} of the last red run of each row.
    Returns (the rows that flipped now, the new `reds`). A row that never ran is neither."""
    store, tid, head, ts = c.store, t["task_id"], str(now.get("head") or ""), c.clock()
    lane = str(getattr(P.profile, "__dict__", {}).get("track") or "")
    migrate(store)
    ok, bad = passed(v), {str(k) for k, r in ((v or {}).get("rows") or {}).items() if isinstance(r, dict)
                          and r.get("verdict") == "FAIL" and r.get("fresh")}
    reds, memo, out = dict(reds or {}), {}, []
    have = {r["row"]: r for r in store.q("SELECT * FROM gate_flips WHERE project_id=?", (P.id,))}
    for row in sorted(ok & set(reds)):
        was = reds.pop(row)
        if was["head"] not in memo:
            memo[was["head"]] = same_code(P, tid, was["head"], head)
        if not memo[was["head"]]:
            continue
        path, old = _file(P, row), have.get(row) or {}
        again = old.get("state") == "open"
        times = int(old["times"]) + 1 if again else 1
        who = owner(c, P, row, path)
        tasks = sorted({*(json.loads(old.get("tasks") or "[]") if again else []), tid})[-20:]
        store.x("INSERT OR REPLACE INTO gate_flips (project_id, row, file, file_sha, owner, first_ts, "
                "last_ts, times, tasks, passes, changed, state, why, track) VALUES (?,?,?,?,?,?,?,?,?,0,0,'open','',?)",
                (P.id, row, path, _blob(P, path), who, old["first_ts"] if again else ts, ts, times,
                 json.dumps(tasks), lane))
        out.append({"row": row, "file": path, "owner": who, "times": times})
        store.event(P.id, tid, "gate_row_flipped", detail={
            **out[-1], "red_run": was.get("run_id"), "run_id": now.get("run_id"), "head": head})
    for row in sorted((ok | bad) - {f["row"] for f in out}):
        r = have.get(row)
        if not r or r["state"] != "open":
            continue
        n, changed, sha = int(r["passes"] or 0) + 1, int(r["changed"] or 0), _blob(P, r["file"])
        if lane != r["track"]:
            sha = r["file_sha"]                  # another checkout: its copy says nothing about a change
        elif r["file"] and sha != r["file_sha"]:
            n, changed = 1, 1                    # another check from here on: its runs count anew
        n = 0 if row in bad else n
        why = "" if n < (STEADY_CHANGED if changed else STEADY) else \
            f"it passed {n} runs in a row" + (" after its check was changed" if changed else "")
        store.x("UPDATE gate_flips SET passes=?, changed=?, file_sha=?, state=?, why=? WHERE project_id=? "
                "AND row=?", (n, changed, sha or r["file_sha"], "closed" if why else "open", why, P.id, row))
        if why:
            store.event(P.id, tid, "gate_row_steady", detail={"row": row, "why": why})
    reds.update({x: {"head": head, "run_id": now.get("run_id")} for x in bad})
    return out, dict(list(reds.items())[-60:])


def _whose(tid: str, f: dict) -> str:
    if f["owner"] == tid:
        return "yours: make it steady before you report DONE, then ask for the gate again"
    return f"it belongs to {f['owner']}: leave it" if f["owner"] else "it has no owner yet: leave it"


def findings(tid: str, flips: list) -> list:
    """The rows that flipped, a line each."""
    return [f"row {f['row']}" + (f" ({f['file']})" if f["file"] else "")
            + f" failed and then passed at the same code; {_whose(tid, f)}" for f in flips or []]


def other_code(c, P, tid: str, again: dict, head: str, v: dict | None) -> str:
    """The rows that were red in the first run and pass in the second, but at other code: no flip, and
    never in silence either. An event, and a line for the session."""
    was = str((again.get("outcome") or {}).get("head") or "")
    now = sorted(set(red(again.get("outcome") or {})) & passed(v))
    if not now or same_code(P, tid, was, head):
        return ""
    c.store.event(P.id, tid, "gate_rows_changed_code", detail={"rows": now, "red_at": was, "green_at": head})
    return (f"\nRed at {was[:12]} and green now, at {str(head)[:12]}: {', '.join(now)}. The code changed "
            "between the two runs: make sure your change is why they pass.\n")


def text(tid: str, flips: list) -> str:
    """What the session is told about the rows that flipped ("" = none)."""
    if not flips:
        return ""
    lines = [f"- {f['row']}" + (f" ({f['file']})" if f["file"] else "") + f": {_whose(tid, f)}" for f in flips]
    return ("\n## Rows that failed and then passed at the same code\n" + "\n".join(lines) + "\n"
            "They are labelled as flipping and stay on the Quality page. To make a check steady: set "
            "up what it needs itself, wait for the state it reads instead of a fixed time, and clean "
            "up after itself. Never change what the row expects.\n")


# ------------------------------------------------------------------ the measure

def _kind(files: list) -> str:
    """What a streak of red gates changed until it passed: product, tests or nothing."""
    from .quality import paper
    files = [f for f in files if not paper(f)]
    if any(not f.startswith(("tests/", "tools/", "scripts/")) for f in files):
        return "product"
    return "tests" if files else "nothing"


def streak(c, P, tid: str, outcome: dict) -> None:
    """A gate passed after red ones a session had to work on: one row for the measure."""
    from . import quality as Q
    if not (Q.on(P) or on(P)) or outcome.get("result") != "PASS" or outcome.get("track"):
        return
    migrate(c.store)
    runs = []
    for r in c.store.q("SELECT detail FROM events WHERE project_id=? AND task_id=? AND kind="
                       "'studio_calls_done' ORDER BY id DESC LIMIT 60", (P.id, tid)):
        try:
            d = json.loads(r["detail"] or "{}")
        except ValueError:                       # cut when it was stored
            break
        if d.get("run_id") == outcome.get("run_id") or d.get("track"):
            continue
        if d.get("result") == "PASS":
            break
        runs.append(d)
    if not runs:
        return
    try:
        changed = _kind(P.ws.changed_files(str(runs[-1].get("head") or ""), str(outcome["head"])))
    except Exception:                                             # noqa: BLE001 (git cannot say)
        return
    c.store.x("INSERT OR REPLACE INTO gate_streaks (run_id, project_id, task_id, fails, changed, ts) "
              "VALUES (?,?,?,?,?,?)", (outcome["run_id"], P.id, tid, len(runs), changed, c.clock()))


def rows(store, P) -> list:
    """The labelled rows for the Quality page, the ones that flip now first."""
    migrate(store)
    return [{**{k: r[k] for k in ("row", "file", "owner", "times", "passes", "last_ts", "state", "why")},
             "tasks": json.loads(r["tasks"] or "[]")[-6:]}
            for r in store.q("SELECT * FROM gate_flips WHERE project_id=? ORDER BY state='open' DESC, "
                             "last_ts DESC LIMIT ?", (P.id, SHOWN))]


def measure(store, P, tasks: list) -> dict:
    """Of the red streaks a session worked on, those that passed with no product change."""
    migrate(store)
    q = "(" + ",".join("?" * len(tasks)) + ")"
    n = {r["changed"]: int(r["n"]) for r in store.q(
        f"SELECT changed, COUNT(*) AS n FROM gate_streaks WHERE project_id=? AND task_id IN {q} "
        "GROUP BY changed", (P.id, *tasks))}
    ev = {r["kind"]: int(r["n"]) for r in store.q(
        "SELECT kind, COUNT(*) AS n FROM events WHERE project_id=? AND kind IN ('studio_calls_again', "
        f"'gate_row_flipped', 'studio_calls_sync_retry') AND task_id IN {q} GROUP BY kind",
        (P.id, *tasks))}
    from .quality import pct
    total = sum(n.values())
    said = (("streaks where only tests changed", n.get("tests")),
            ("where nothing changed", n.get("nothing")),
            ("red gates run once more, unchanged", ev.get("studio_calls_again")),
            ("rows that flipped", ev.get("gate_row_flipped")),
            ("sync faults repaired and asked again", ev.get("studio_calls_sync_retry")))
    return {"key": "gate_no_product", "label": "Red Studio gate streaks that ended with no change of the game",
            "unit": "%", "better": "lower", "value": pct(total - n.get("product", 0), total), "of": total,
            "parts": [{"label": k, "n": v} for k, v in said if v]}
