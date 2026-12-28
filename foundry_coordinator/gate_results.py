"""Which stored gate results count (v0.181.370).

The Studio runner keeps every result in the workspace (`.plan/tmp/gate/<sprint>/*.json`). A later
gate carries a suite's PASS from there, excuses a failure that was there before the sprint, and
reads the sprint's baseline there. A session can write in that folder. So the coordinator records
each result it took in itself, by its content, and gives the runner the list: a file that is not
on it says nothing. A runner started without the list (a session's own run, whose result never
counts for the sprint, or one by hand) reads the folder as before.

The run that has just ended is read from that folder too. So the runner also prints the content's
digest of what it wrote, and its output goes to a log in the coordinator's own state folder: a file
that does not match the last such line of the run is not that run's result (`vouched`)."""
import hashlib
import json
import os
import re
import time
from typing import Optional

ENV = "FOUNDRY_GATE_RESULTS"
KINDS = ("sprint", "calls", "baseline")
SUFFIXES = tuple(f".{k}.json" for k in KINDS)
LOCAL_MAX, SLOT_MAX = 1500, 400            # 17 characters each; a variable on Windows ends at 32767
_SEEDED = "gate_results_seeded:"
MARK = "GATE-RESULT"
_TABLE = """CREATE TABLE IF NOT EXISTS gate_results (
  project_id TEXT, digest TEXT, task_id TEXT, run_id TEXT, head TEXT, ts REAL,
  PRIMARY KEY (project_id, digest))"""


def digest(v) -> str:
    """A result by its content. The review sheet's path is added to the file after it was read."""
    if not isinstance(v, dict):
        return ""
    # through JSON first: the runner holds it with its own key types, the reader as it was written
    v = json.loads(json.dumps({k: x for k, x in v.items() if k != "review_sheet"}))
    return hashlib.sha256(json.dumps(v, sort_keys=True).encode("utf-8")).hexdigest()[:16]


def line(run_id: str, v) -> str:
    """What the runner prints about the result it wrote."""
    return f"{MARK} {run_id} {digest(v)}"


def printed(text: str, run_id: str) -> str:
    """The digest of the LAST such line of this run in `text` ("" = none): what the game's own
    scripts print comes before it."""
    got = re.findall(rf"^{MARK} {re.escape(run_id)} ([0-9a-f]{{16}})\s*$", text or "", re.M) \
        if run_id else []
    return got[-1] if got else ""


def vouched(run: dict, v, ended: bool = False) -> bool:
    """`v` is what this run wrote, by its own output. A run without the `signed` mark (an older
    coordinator's, or a project's own runner script) is taken as before, and so is a slot whose
    copy of Foundry prints no line yet, once its run has ended."""
    if not run.get("signed"):
        return True
    try:
        with open(run.get("log") or "", encoding="utf-8", errors="replace") as f:
            got = printed(f.read(), str(run.get("run_id") or ""))
    except OSError:
        return False
    return got == digest(v) if got else bool(run.get("slot") and ended)


def record(store, project_id: str, task_id: str, v) -> None:
    """The coordinator took this result in from a run it started."""
    if not isinstance(v, dict) or v.get("mode") not in KINDS:
        return
    store.x(_TABLE)
    store.x("INSERT OR REPLACE INTO gate_results VALUES (?,?,?,?,?,?)",
            (project_id, digest(v), task_id, str(v.get("run_id") or ""), str(v.get("head") or ""),
             time.time()))


def baseline_of(v, sprint: str) -> bool:
    """A recorded result is this sprint's baseline only when it says so in itself: the list a run
    gets holds every kind of the project's results, so a session could copy one of its own failed
    sprint results to baseline.json and have its regressions excused. The digest covers these
    fields, so a copy that changed them is not on the list."""
    return isinstance(v, dict) and v.get("mode") == "baseline" and bool(sprint) \
        and str(v.get("sprint") or "") == str(sprint)


def known(store, project_id: str, v) -> bool:
    store.x(_TABLE)
    return bool(store.q("SELECT 1 FROM gate_results WHERE project_id=? AND digest=?",
                        (project_id, digest(v))))


def _seed(store, project_id: str, workspaces: list) -> None:
    """Once per project, for the results from before this release: a stored one counts when the
    coordinator started its run, for that sprint at that commit, and no other file claims the
    same run. Later ones are recorded when they are taken in."""
    if store.meta(_SEEDED + project_id):
        return
    ours: dict = {}
    for r in store.q("SELECT task_id, detail FROM events WHERE project_id=? AND kind IN ("
                     "'fast_lane_gate_started','fast_lane_baseline_started',"
                     "'studio_calls_started')", (project_id,)):
        d = r.get("detail")
        try:
            d = d if isinstance(d, dict) else json.loads(d or "{}")
        except ValueError:
            continue
        if d.get("run_id") and d.get("head"):
            ours[str(d["run_id"])] = (str(r.get("task_id") or ""), str(d["head"]))
    found: dict = {}
    for ws in dict.fromkeys(w for w in workspaces if w) if ours else ():
        for folder, _, names in os.walk(os.path.join(ws, ".plan", "tmp", "gate")):
            for name in names:
                if not name.endswith(SUFFIXES):
                    continue
                try:
                    with open(os.path.join(folder, name), encoding="utf-8") as f:
                        v = json.load(f)
                except (OSError, ValueError):
                    continue
                rid = str(v.get("run_id") or "") if isinstance(v, dict) else ""
                if rid in ours and v.get("mode") in KINDS and ours[rid] == (
                        str(v.get("sprint") or ""), str(v.get("head") or "")):
                    try:
                        at = float(v.get("finished") or 0)
                    except (TypeError, ValueError):
                        at = 0.0
                    found.setdefault((rid, v["mode"]), {})[digest(v)] = (
                        project_id, digest(v), str(v["sprint"]), rid, str(v["head"]), at)
    rows = [r for same in found.values() if len(same) == 1 for r in same.values()]
    with store.tx():
        for row in rows:
            store.x("INSERT OR IGNORE INTO gate_results VALUES (?,?,?,?,?,?)", row)
        store.set_meta(_SEEDED + project_id, str(len(rows)))


def allowed(store, P, task_id: str, slot: bool = False) -> str:
    """The list for one run: this sprint's own results first, then the newest of the project's."""
    store.x(_TABLE)
    try:
        tracks = [t.get("worktree") or "" for t in store.tracks(P.id)]
    except Exception:                                             # noqa: BLE001
        tracks = []
    _seed(store, P.id, [P.profile.workspace] + tracks)
    rows = store.q("SELECT digest FROM gate_results WHERE project_id=? "
                   "ORDER BY (task_id=?) DESC, ts DESC LIMIT ?",
                   (P.id, task_id, SLOT_MAX if slot else LOCAL_MAX))
    return ",".join(r["digest"] for r in rows) or "none"


def trusted() -> Optional[frozenset]:
    """The runner's side: the list it was given, or None (it reads the folder as it is)."""
    text = os.environ.get(ENV)
    return None if text is None else frozenset(text.split(","))


def counts(v, listed: Optional[frozenset]) -> bool:
    return listed is None or digest(v) in listed
