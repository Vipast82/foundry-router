"""Sprints that were agreed in the operator chat (v0.181.434).

Two orders come here (control.py), for a project that is not a game. The check gives the sprints their
numbers, writes their files in memory and holds them against the project's own rules. The adding does the
same again, and when that gives the hash of the card it puts them into the list of repo changes
(prep_queue.py), as an entry of its own kind that only this module makes.

It lands alone, at a safe point like every other change: new lines at the end of foundry/tasks.json and one
new file per sprint. A file that is there already is never written over. What cannot land is taken off the
list and says so. When it landed, or was taken off, the order is reported.
"""

from __future__ import annotations

import hashlib
import json
import os
import re

from foundry_automation import project_kind as PK
from foundry_automation import talk_plan as TP

KIND = "sprints"                         # of a prep_queue entry
CHECK, ADD = KINDS = ("talk_sprint_check", "talk_sprint_add")
FEATURE = "sprint_by_talk"
WARN_S, WARN_TREE_S = 600, 1800          # no fetch for so long; a checkout nobody cleans for so long
FREE_S = 3600                            # so long after a try that failed it asks nobody to make room
_ID = re.compile(r"s-(\d{1,6})(?:\.md)?\Z")


class TalkError(ValueError):
    """Why these sprints are not added, for the one who asked."""


def _names(folder: str) -> list:
    try:
        return os.listdir(folder)
    except (FileNotFoundError, NotADirectoryError):
        return []


def _push_to(P) -> str:
    """Where a landed change of this project goes at once ("" = nowhere)."""
    from . import prep_queue as PQ
    if not PQ.settings(P)["push"] or (getattr(P.profile, "publish", None) or {}).get("mode", "none") == "none":
        return ""
    return "/".join(PQ._branch_of(P))


def _first(c, P, entries: list) -> int:
    """The number after the highest one used: in the task file, the records, the folders of sprints, and the
    sprints that were agreed and wait to land."""
    from . import prep_queue as PQ
    PQ.ensure(c.store)
    ws, sw = P.profile.workspace, PK.settings(P.profile)
    seen = [str(t.get("id") or "") for t in entries if isinstance(t, dict)]
    seen += [r["task_id"] for r in c.store.q("SELECT task_id FROM tasks WHERE project_id=?", (P.id,))]
    seen += [os.path.basename(x) for e in PQ.entries(c.store, P.id) if e["kind"] == KIND for x in e["paths"][1:]]
    for d in (TP.SPECS, str(sw.get("acceptance_dir") or "")):
        seen += _names(os.path.join(ws, *d.split("/"))) if d else []
    return 1 + max((int(m.group(1)) for m in (_ID.match(x.lower()) for x in seen) if m), default=0)


def in_the_way(ws: str, rel: str) -> str:
    """What stands where a new file is to go ("" = nothing): the path itself in any spelling of upper and
    lower case, or a folder on the way that leads elsewhere."""
    here, parts = ws, rel.split("/")
    for n, part in enumerate(parts):
        there = next((x for x in _names(here) if x.casefold() == part.casefold()), "")
        if not there:
            return ""
        here = os.path.join(here, there)
        shown = "/".join([*parts[:n], there])
        if n == len(parts) - 1:
            return f"{shown} is there already; it stays as it is"
        real = os.path.join(os.path.realpath(os.path.dirname(here)), there)
        if os.path.islink(here) or os.path.normcase(os.path.realpath(here)) != os.path.normcase(real) \
                or not os.path.isdir(here):
            return f"{shown} is no plain folder"
    return ""


def prepare(c, P, plan: dict, first: int = 0) -> dict:
    """Everything that would be added, in memory. Raises TalkError. `first`: the number already given."""
    from .adapters.project import AdapterError, _parse_task_file
    from .projects.software import planned
    from .projects.software.adapter import SoftwareAdapter, Tree
    plan = TP.plan_of(plan)
    if plan["kind"] != "sprints" or plan["project"] != P.id:
        raise TalkError("that is no plan of sprints for this project")
    if not isinstance(P.adapter, SoftwareAdapter):
        raise TalkError(f"{P.id} is a game: its sprints are planned on its own pages")
    if str(P.profile.tasks.get("file") or "") != TP.TASK_FILE:
        raise TalkError(f"{P.id} keeps its sprints in another file than {TP.TASK_FILE}")
    now = Tree(P.ws, "HEAD")
    if now.find(TP.TASK_FILE) != TP.TASK_FILE or TP.TASK_FILE in now.links:
        raise TalkError(f"{TP.TASK_FILE} is not in the last commit of {P.id}")
    text = now.text(TP.TASK_FILE)
    try:
        entries = _parse_task_file(TP.TASK_FILE, text)
    except AdapterError as e:
        raise TalkError(str(e)) from None
    sw = PK.settings(P.profile)
    first = first or _first(c, P, entries)
    made = TP.made_sprints(plan["sprints"], first, sw["acceptance_dir"]
                           if sw["kind"] == PK.PYTHON and sw["acceptance"] != "off" else "")
    try:
        whole = TP.with_entries(text, [m["entry"] for m in made])
    except TP.PlanError as e:
        raise TalkError(str(e)) from None
    known = {r["task_id"] for r in c.store.q("SELECT task_id FROM tasks WHERE project_id=?", (P.id,))}
    ids = {m["id"] for m in made}
    taken = sorted(ids & (known | {str(t.get("id")) for t in entries if isinstance(t, dict)}))
    if taken:
        raise TalkError(f"{', '.join(taken)} is used already")
    tree = planned.PlannedTree({TP.TASK_FILE: whole, **{m["spec"]: m["text"] for m in made}}, now)
    bad = planned.check(P.profile, c.state_dir, tree, made, known)
    bad += [w for w in (in_the_way(P.profile.workspace, m["spec"]) for m in made) if w]
    if bad:
        raise TalkError("the sprints do not hold: " + "; ".join(bad))
    push = _push_to(P)
    parts = {"project": P.id, "folder": P.profile.workspace, "branch": P.profile.branch, "push": push,
             "entries": [m["entry"] for m in made],
             "files": {m["spec"]: TP.sha(m["text"].encode("utf-8")) for m in made}}
    card = {"id": P.id, "name": P.profile.name, "folder": P.profile.workspace, "branch": P.profile.branch,
            "pushes": push, "sprints": TP.lists_for_card(made)}
    return {"made": TP.made_hash(parts), "first": first, "sprints": made, "card": card, "tasks": text}


def handle(c, P, action: dict, actor: str) -> tuple:
    """(status, detail, result) of one order."""
    from . import prep_queue as PQ
    p = action.get("payload") or {}
    try:
        if not PQ.settings(P)["enabled"]:
            raise TalkError("repo changes are switched off for this project (its settings, Repo changes), so "
                            "nothing could be committed")
        PQ.ensure(c.store)
        had = PQ.get(c.store, _entry_id(action)) if action["kind"] == ADD else None
        if had:                              # the same order once more: its numbers are taken, by itself
            return "queued", "it waits in the list already", {"id": had["id"]}
        got = prepare(c, P, p.get("plan") or {})
        if action["kind"] == CHECK:
            return "applied", "checked: nothing was written", {"ok": True, "made": got["made"], "card": got["card"]}
        if got["made"] != str(p.get("made") or ""):
            raise TalkError("nothing was added: the project changed after the card was shown, so the result "
                            "would not be what the card says. Ask for a new check")
        e = add(c, P, p["plan"], got, action, actor)
    except (TalkError, TP.PlanError) as e:
        return "rejected", str(e), {"ok": False, "say": str(e)}
    return "queued", f"{_ids(got['sprints'])}: waits for a moment when no sprint is in the way", {"id": e["id"]}


def _ids(made: list) -> str:
    return made[0]["id"] + (f" to {made[-1]['id']}" if len(made) > 1 else "")


def _entry_id(action: dict) -> str:
    return "pq-" + hashlib.sha256(str(action["action_id"]).encode()).hexdigest()[:10]


def add(c, P, plan: dict, got: dict, action: dict, actor: str) -> dict:
    """The entry in the list of repo changes. The same order gives the same entry."""
    from . import prep_queue as PQ
    eid, order = _entry_id(action), str(action["action_id"])
    folder = os.path.join(c.state_dir, "prep-patches")
    os.makedirs(folder, exist_ok=True)
    source = os.path.join(folder, f"{eid}.json")
    with open(source, "w", encoding="utf-8") as f:
        json.dump({"plan": plan, "first": got["first"], "made": got["made"], "order": order}, f)
    now, first = c.clock(), got["sprints"][0]["entry"]["title"]
    c.store.x("INSERT INTO prep_queue (id, project_id, ord, kind, source, message, body, condition, "
              "after_actions, hold_tasks, hold_minutes, paths, command, status, sha, log, batch_id, created_by, "
              "created_ts, updated_ts, landed_ts, limited) VALUES "
              "(?,?,?,?,?,?,?,'{}','[]','[]',1,?,'','pending','',?,'',?,?,?,NULL,0)",
              (eid, P.id, len(PQ.entries(c.store, P.id)) + 1, KIND, source,
               f"Add {_ids(got['sprints'])}: {first}"[:PQ.MAX_MESSAGE],
               f"From a plan agreed in the operator chat. Plan: {got['made'][:16]}",
               json.dumps([TP.TASK_FILE, *(m["spec"] for m in got["sprints"])]),
               json.dumps([{"ts": now, "msg": f"added by {actor}"}]), actor[:120], now, now))
    c.store.event(P.id, "", "prep_added", detail={"id": eid, "kind": KIND, "message": first, "by": actor})
    return PQ.get(c.store, eid)


# ------------------------------------------------------------------ landing (called by prep_queue.land)

def _order(e: dict) -> dict:
    with open(e["source"], encoding="utf-8") as f:
        return json.load(f)


def _clean(c, P, eid: str) -> None:
    """Files of a landing that was cut off: those this module wrote, and only while nobody changed them."""
    for rel, was in (json.loads(c.store.meta(f"talk_files:{eid}") or "{}")).items():
        path = os.path.join(P.profile.workspace, *rel.split("/"))
        if os.path.isfile(path) and not os.path.islink(path) and not P.ws.run("ls-files", "--", rel).strip():
            with open(path, "rb") as f:
                same = TP.sha(f.read()) == was
            if same:
                os.remove(path)
    c.store.x("DELETE FROM meta WHERE key=?", (f"talk_files:{eid}",))


def _landed_already(P, plan: dict, first: int) -> bool:
    """The very entries stand in the task file, with their files (a stop right after the commit)."""
    sw, now = PK.settings(P.profile), P.ws
    made = TP.made_sprints(TP.plan_of(plan)["sprints"], first, sw["acceptance_dir"]
                           if sw["kind"] == PK.PYTHON and sw["acceptance"] != "off" else "")
    try:
        had = json.loads(now.run("show", f"HEAD:{TP.TASK_FILE}"))
    except ValueError:
        return False
    return isinstance(had, list) and all(
        m["entry"] in had and now.show_at("HEAD", m["spec"]) == m["text"] for m in made)


def apply(c, P, e: dict, cfg: dict) -> tuple:
    """(sha, note) landed; ("", note) was there; (None, why) refused, with nothing of it left behind.
    e["keep"]: this takes back what it wrote by itself; the landing's reset would take the owner's edits too."""
    from . import prep_queue as PQ
    o, ws = _order(e), P.profile.workspace
    e["keep"] = True
    _clean(c, P, e["id"])
    if _landed_already(P, o["plan"], int(o["first"])):
        return "", "these sprints are in the project already"
    try:
        got = prepare(c, P, o["plan"], int(o["first"]))
    except (TalkError, TP.PlanError) as ex:
        return None, str(ex)
    if got["made"] != o["made"]:
        return None, "the project's settings changed after the card was shown: nothing was added. Ask for a new check"
    files = {m["spec"]: m["text"].encode("utf-8") for m in got["sprints"]}
    path = os.path.join(ws, *TP.TASK_FILE.split("/"))
    with open(path, "rb") as f:
        was = f.read().decode("utf-8")
    if was.replace("\r\n", "\n") != got["tasks"].replace("\r\n", "\n"):
        return None, (f"{TP.TASK_FILE} was changed in the folder and is not committed: nothing was added, and "
                      "your change is still there. Commit it or take it back, then ask for a new check")
    c.store.set_meta(f"talk_files:{e['id']}", json.dumps({r: TP.sha(b) for r, b in files.items()}))
    nl = "\r\n" if "\r\n" in was else "\n"
    ours = TP.with_entries(was.replace("\r\n", "\n"), [m["entry"] for m in got["sprints"]]).replace("\n", nl)
    start = PQ._head(ws)

    def back() -> str:                   # by hand, never `reset --hard`: the folder may hold an edit of this moment
        PQ._git(ws, "reset", "-q", *([start] if not PQ._not_ours(ws, start, set(), [e]) else []))
        _clean(c, P, e["id"])
        return _take_out(path, was, ours, [m["id"] for m in got["sprints"]])
    try:
        sha, note = _write(c, P, e, cfg, files, path, was, ours)
    except Exception as ex:                                       # noqa: BLE001
        sha, note = None, f"{type(ex).__name__}: {ex}"
    except BaseException:
        back()
        raise
    if not sha:
        return None, note + back()
    c.store.x("DELETE FROM meta WHERE key=?", (f"talk_files:{e['id']}",))
    return sha, note


def _write(c, P, e: dict, cfg: dict, files: dict, path: str, was: str, ours: str) -> tuple:
    """Write the files and commit them: (sha, note), or (None, why) with what was written still there."""
    from . import prep_queue as PQ
    from .adapters.git import z_names
    ws = P.profile.workspace
    for rel, data in files.items():
        new = os.path.join(ws, *rel.split("/"))
        os.makedirs(os.path.dirname(new), exist_ok=True)
        with open(new, "xb") as f:
            f.write(data)
    with open(path, "rb") as f:
        if f.read().decode("utf-8") != was:
            return None, f"{TP.TASK_FILE} was changed at this moment: nothing was added"
    with open(path, "wb") as f:
        f.write(ours.encode("utf-8"))
    want = {TP.TASK_FILE, *files}
    a = PQ._git(ws, "add", "--", *sorted(want))
    if a.returncode != 0:
        return None, f"git add failed: {PQ._out(a)[-1000:]}"
    staged = set(z_names(PQ._git(ws, "diff", "--cached", "--name-only", "-z", "--no-renames").stdout))
    if staged != want:
        return None, f"git would commit other files than planned: {', '.join(sorted(staged ^ want)[:6])}"
    if PQ._git(ws, "show", f":{TP.TASK_FILE}").stdout.replace("\r\n", "\n") != ours.replace("\r\n", "\n"):
        return None, f"{TP.TASK_FILE} was changed while the sprints were written into it: nothing is committed"
    sha, note = PQ._commit(c, P, e, cfg)
    return sha or None, note


def _take_out(path: str, was: str, ours: str, ids: list) -> str:
    """Take the refused sprints out of the task file again and leave every other change in it. Returns what the
    owner has to know ("" = the file is as it was)."""
    def read(text: str):
        try:
            return json.loads(text)
        except ValueError:
            return None
    by_hand = (f". Foundry's part could not be taken out of {TP.TASK_FILE} again: it was changed, or held by another "
               f"program, at the same moment. Take {', '.join(ids)} out of it by hand, if they are there: these "
               "sprints were not added")
    try:
        with open(path, "rb") as f:
            now = f.read().decode("utf-8")
    except FileNotFoundError:
        return ""
    except (OSError, ValueError):
        return by_hand
    if now == was:
        return ""
    cut = was.rindex("]")
    head = len(was[:cut].rstrip())
    mine = ours[head:len(ours) - len(was[cut:])]
    had, out = read(now), was if now == ours else None
    # with line ends of both kinds `mine` would be counted from the wrong place: nothing is cut then
    for old, new in ((mine, was[head:cut]), (mine.rstrip(), "")) if ours.startswith(was[:head]) else ():
        if out is None and now.count(old) == 1:
            got = now.replace(old, new)
            if had is None or isinstance(had, list) and read(got) == [
                    x for x in had if not (isinstance(x, dict) and x.get("id") in ids)]:
                out = got
    if out is not None:
        try:
            with open(path, "wb") as f:
                f.write(out.encode("utf-8"))
        except OSError:
            return by_hand
    elif any(json.dumps(i) in now for i in ids):
        return by_hand
    return "" if out == was else f". Your change to {TP.TASK_FILE} is still in the folder"


def waiting(c, P, e: dict, why: str, after_s: float = WARN_S) -> None:
    """Sprints that cannot land as things stand: they ask nobody to make room (holds_up_nobody), and there is
    an alert, once."""
    key = f"talk_warned:{e['id']}"
    c.store.set_meta(f"talk_blocked:{e['id']}", str(c.clock()))
    if c.clock() - float(e["created_ts"] or 0) < after_s or c.store.meta(key):
        return
    c.store.set_meta(key, "1")
    c.store.event(P.id, "", "prep_failed", state="failed", detail={
        "failed": e["id"], "message": e["message"], "alert_class": "prep_failed", "entries": [e["id"]],
        "error": f"\"{e['message']}\" cannot be added as things stand: {why}"[:1000]})


def holds_up_nobody(now: float) -> tuple:
    """(SQL, values) that leaves out, of the list of repo changes, the sprints of a project in which sprints could
    not land a short while ago: new work never waits for them (engine._landing_drain). They wait one behind the
    other, so what stops the first stops them all. Each failed try renews the mark (waiting); once the cause is
    gone they land at the next quiet moment, and after FREE_S they are given one again."""
    return ("NOT (kind='" + KIND + "' AND EXISTS (SELECT 1 FROM prep_queue b JOIN meta m ON "
            "m.key='talk_blocked:'||b.id WHERE b.project_id=prep_queue.project_id AND b.kind='" + KIND + "' AND "
            "b.status='pending' AND CAST(m.value AS REAL) > ?))", (now - FREE_S,))


def report_ended(c, report) -> None:
    """Tell the router about orders whose sprints landed or were taken off the list, each once."""
    from . import prep_queue as PQ
    PQ.ensure(c.store)
    for r in c.store.q("SELECT id, project_id FROM prep_queue WHERE kind=? AND status IN "
                       "('landed','already_applied','removed') AND id NOT IN (SELECT substr(key, 15) FROM meta "
                       "WHERE key LIKE 'talk_reported:%')", (KIND,)):
        e = PQ.get(c.store, r["id"])
        try:
            order = _order(e)["order"]
        except (OSError, ValueError, KeyError):
            order = ""
        ids = [os.path.basename(x)[:-3] for x in e["paths"][1:]]
        if e["status"] == "removed":
            last = next((str(x.get("msg") or "") for x in reversed(e["log"])), "")
            sent = ("failed", f"not added: {last}"[:900], {"ok": False, "say": f"not added: {last}"[:900]})
        else:
            say = f"{', '.join(ids)}: in the project" + (f", commit {e['sha'][:12]}" if e["sha"] else "")
            sent = ("applied", say, {"ok": True, "say": say, "sha": e["sha"], "sprints": ids})
        if not order or report({"action_id": order}, *sent):
            c.store.set_meta(f"talk_reported:{r['id']}", "1")


# ------------------------------------------------------------------ what the heartbeat says

def status(c) -> dict:
    """Per project that is not a game: what it is, how to try it, and what is finished."""
    out: dict = {}
    for pid, P in sorted(c.projects.items()):
        try:
            if not PK.is_software(P.profile):
                continue
        except Exception:                                         # noqa: BLE001
            continue
        try:
            sw = PK.settings(P.profile)
            try:
                titles = {str(t.get("id")): str(t.get("title") or "") for t in P.adapter._task_file()}
            except Exception:                                     # noqa: BLE001 (the file is being changed)
                titles = {}
            rows = c.store.q("SELECT task_id, state, head_sha, updated_ts FROM tasks WHERE project_id=? AND "
                             "state IN ('COMPLETE','CANCELLED') ORDER BY updated_ts DESC", (pid,))
            done = [r for r in rows if r["state"] == "COMPLETE"]
            over = {r["task_id"] for r in rows}
            out[pid] = {"kind": sw["kind"], "folder": P.profile.workspace, "branch": P.profile.branch,
                        "try_text": str(sw.get("try_text") or "")[:2000], "open": len(set(titles) - over),
                        "done": [{"id": r["task_id"], "title": titles.get(r["task_id"], "")[:200],
                                  "sha": r["head_sha"] or "", "ts": r["updated_ts"]} for r in done[:10]]}
        except Exception as e:                                    # noqa: BLE001
            out[pid] = {"error": type(e).__name__}
    return out


__all__ = ["KIND", "KINDS", "FEATURE", "TalkError", "prepare", "handle", "apply", "waiting", "report_ended",
           "holds_up_nobody", "status", "in_the_way"]
