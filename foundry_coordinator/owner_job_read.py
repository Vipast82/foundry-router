"""What a big job of the watching Owner reads (v0.181.434; the router's owner_jobs.py has the job itself).

The router asks models and counts; this side only reads the project for it. It keeps nothing and changes
nothing: no working file, no row of the store, no branch. A coordinator that was started again reads once
more and sends the same.

With no job there is not one more request: the router names the projects of which a job wants something in
its answer to the heartbeat (`heard`), and only then is asked what. These things are read, all from ONE
commit that stays the same for the whole job, and git is asked once for the commit, not for every sprint: its
files, its history (`History`), and each plan:

  sheet   every sprint that is not finished: its plan, the files it names, what code can tell about its age
  parts   the texts a model gets for one sprint: the plan, the files, the commits on them since the plan
  more    further files that the model named
  plan    one new plan, made of a model's fields and checked (owner_job_plans.py); where the project's plans
          have a form that code can write
  list    all new plans together, with what would be linked anew

What may leave: a plain file of the commit, of a kind in KINDS, with no name that speaks of keys, below no
folder and with no name that begins with a dot, and none that scope.py gives only by a person's yes. Every
text is cleaned of the project's keys first. What was refused is named, with the reason."""
from __future__ import annotations

import bisect
import fnmatch
import re
import threading
import time

from . import owner_job_plans as OP
from . import scope as SC
from . import states as S

FEATURE = "owner_jobs"
PLAN_CHARS, FILE_CHARS = 12_000, 20_000        # of a question: the plan, one file
FIRST_CHARS, MORE_CHARS = 50_000, 45_000       # all files of the first reading, and of the second
FILES, NAMES, COMMITS = 30, 120, 15            # files a sprint may bring, names beside them, commits told
SPRINTS = 60
BYTES = 400_000                                # a larger file is not read at all
POLL_S, IDLE_S = 5.0, 300.0                    # while a job goes on; and how long after its last word
REST = (S.QUEUED, S.READY, S.BLOCKED, S.FAILED, S.PAUSED)
KINDS = (".lua", ".luau", ".py", ".js", ".ts", ".tsx", ".jsx", ".css", ".html", ".md", ".txt", ".rst", ".json",
         ".toml", ".yaml", ".yml", ".csv", ".xml", ".sql", ".sh", ".ps1", ".c", ".h", ".cpp", ".hpp", ".cs", ".go",
         ".rs", ".java", ".kt", ".swift", ".rb", ".php", ".gd", ".glsl", ".hlsl")
KEY_NAME = re.compile(r"(?i)secret|credential|passw|api[_-]?key|private[_-]?key|service[_-]?account|id_(?:rsa|dsa|ecdsa|ed25519)")
KEY_TEXT = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----")
NAMED = re.compile(r"`([A-Za-z0-9_][A-Za-z0-9_./-]*/[A-Za-z0-9_./-]*\.[A-Za-z0-9]+)`")


# ------------------------------------------------------------------------------- what may leave

def refused(path: str, tree: dict) -> str:
    """Why this file is not given to a model ("" = it may be). `tree`: the plain files of the commit."""
    p = str(path or "")
    if p not in tree:
        return "no such file in the commit"
    if any(x.startswith(".") for x in p.split("/")):
        return "a file or folder whose name begins with a dot"
    if SC.ask_first(p) or KEY_NAME.search(p):
        return "its name speaks of keys or of settings of a tool"
    if not p.lower().endswith(KINDS):
        return "no kind of file that is read here"
    if tree[p] > BYTES:
        return f"larger than {BYTES // 1000} KB"
    return ""


def tree_of(ws, commit: str) -> tuple:
    """({path: bytes} of the plain files at the commit: no link, no submodule; {path: blob} of all of them)."""
    from .adapters.git import unquote
    out, blobs = {}, {}
    for line in ws.run("ls-tree", "-r", "-l", commit, check=True, timeout=300).splitlines():
        meta, _, path = line.partition("\t")
        m = meta.split()
        if len(m) == 4 and m[1] == "blob":
            path = unquote(path)
            blobs[path] = m[2]
            if m[0] in ("100644", "100755"):
                out[path] = int(m[3]) if m[3].isdigit() else 0
    return out, blobs


class Fixed:
    """The workspace at one commit: a file's text is asked of git once, and what is not there not at all."""
    def __init__(self, ws, commit: str, blobs: dict):
        self._ws, self._commit, self._blobs, self._texts = ws, commit, blobs, {}

    def __getattr__(self, name):
        return getattr(self._ws, name)

    def blob_at(self, revision: str, rel: str):
        return self._blobs.get(rel) if revision == self._commit else self._ws.blob_at(revision, rel)

    def show_at(self, revision: str, rel: str):
        if revision != self._commit:
            return self._ws.show_at(revision, rel)
        if rel not in self._blobs:
            return None
        if rel not in self._texts:
            if len(self._texts) > 300:
                self._texts.clear()
            self._texts[rel] = self._ws.show_at(revision, rel)
        return self._texts[rel]

    def fetch(self, paths: list) -> None:
        """Reads many files in one call. Only saves time: what does not come whole is asked for by itself later."""
        from .adapters.git import git_env
        want = [(p, self._blobs[p]) for p in paths[:250] if p in self._blobs]
        if not want:
            return
        _, out, _ = self._ws._proc(["cat-file", "--batch"], timeout=120, env=git_env(), input="".join(f"{b}\n" for _, b in want))
        heads = [re.search(rf"(?m)^{blob} blob (\d+)\n", out) for _, blob in want]
        for n, (p, _) in enumerate(want):
            m, end = heads[n], heads[n + 1] if n + 1 < len(want) else None
            if m is None or n + 1 < len(want) and end is None:
                continue
            text = out[m.end():end.start() if end else len(out)][:-1]
            # (the sizes are those in git; a line end may be one byte shorter here)
            if 0 <= int(m.group(1)) - len(text.encode("utf-8")) <= text.count("\n"):
                self._texts[p] = text


class History:
    """Which commits up to one commit touched which file, from one walk through the history, the newest first."""
    def __init__(self, ws, commit: str):
        from .adapters.git import unquote
        self.commits, self.touched, self.deleted, self._known = [], {}, {}, {}
        for line in ws.run("log", "--no-renames", "--name-status", "--format=%x00%H %P%x00%h %cs%x00%s", commit, "--",
                           check=True, timeout=300).split("\n"):
            if line.startswith("\x00"):
                ids, short, subject = (line[1:].split("\x00", 2) + ["", ""])[:3]
                sha, *parents = ids.split()
                self.commits.append((sha, parents, short, subject))
            elif "\t" in line and self.commits:
                how, _, path = line.partition("\t")
                path, n = unquote(path), len(self.commits) - 1
                self.touched.setdefault(path, []).append(n)
                if how == "D":
                    self.deleted.setdefault(path, n)

    def gone(self, path: str) -> str:
        """The last commit that deleted this file ("" = none did)."""
        n = self.deleted.get(path)
        return "" if n is None else self.commits[n][2]

    def since(self, plan: str, paths: list, most: int) -> list:
        """The commits on `paths` that came after the one that last touched `plan`."""
        at = (self.touched.get(plan) or [None])[0]
        if at is None:
            return []
        if at not in self._known:                 # (that commit and all before it)
            where = {c[0]: n for n, c in enumerate(self.commits)}
            seen, todo = set(), [at]
            while todo:
                n = todo.pop()
                if n not in seen:
                    seen.add(n)
                    todo += [where[p] for p in self.commits[n][1] if p in where]
            self._known[at] = seen
        new = sorted({n for p in paths for n in self.touched.get(p, ())} - self._known[at])
        return [f"{self.commits[n][2]} {self.commits[n][3]}" for n in new[:most]]


class Reader:
    """One project at one commit."""
    def __init__(self, P, commit: str):
        from .lead import redacted
        self.P, self.commit = P, commit
        self.tree, blobs = tree_of(P.ws, commit)
        self.ws, self.order, self._history = Fixed(P.ws, commit, blobs), sorted(self.tree), None
        self.clean = lambda s: redacted(P, s)

    @property
    def history(self) -> History:
        if self._history is None:
            self._history = History(self.ws, self.commit)
        return self._history

    def under(self, folder: str) -> list:
        """The first files below a folder."""
        n, out = bisect.bisect_left(self.order, folder + "/"), []
        while n < len(self.order) and self.order[n].startswith(folder + "/") and len(out) < FILES:
            out.append(self.order[n])
            n += 1
        return out

    def file(self, path: str, most: int) -> tuple:
        """(text, cut, why not)."""
        why = refused(path, self.tree)
        if why:
            return "", False, why
        text = self.ws.show_at(self.commit, path)
        if text is None or "\x00" in text:
            return "", False, "it cannot be read as text"
        if KEY_TEXT.search(text):
            return "", False, "it holds a private key"
        text = self.clean(text)
        return text[:most], len(text) > most, ""

    def files(self, paths, room: int, sizes: bool = False) -> tuple:
        """([{path, text, cut}], [{path, why}]). `sizes`: no file is opened, `text` is its length."""
        out, no = [], []
        for p in dict.fromkeys(paths):
            if room < 400:
                no.append({"path": str(p)[:200], "why": "no room left for it"})
                continue
            text, cut, why = self.file(p, min(FILE_CHARS, room)) if not sizes else \
                (min(self.tree.get(p, 0), FILE_CHARS, room), False, refused(p, self.tree))
            if why:
                no.append({"path": str(p)[:200], "why": why})
                continue
            room -= text if sizes else len(text)
            out.append({"path": p, "text": text, "cut": cut})
        return out, no


# ------------------------------------------------------------------------------- one sprint

def resting(t: dict) -> str:
    """Why a job leaves this sprint alone ("" = it may be looked at): it works, or goes on by itself."""
    d = t.get("data") or {}
    if t["state"] not in REST:
        return f"it is {t['state']}"
    if t.get("pause_until") or d.get("usage_hold") or d.get("resume_session"):
        return "it is paused and goes on by itself"
    return ""


def snapshot(c, P) -> list:
    """The sprints that are not finished, in the queue's order. The store is only read here, in the tick."""
    from .owner_acts import untouchable
    states = {t["task_id"]: t["state"] for t in c.store.tasks(P.id)}
    live = {s for r in c.store.tracks(P.id) if r["state"] in ("planned", "running", "merging") for s in r["sprints"]}
    out = []
    for t in c.store.tasks(P.id):
        if t["state"] in S.TERMINAL:
            continue
        tid, q = t["task_id"], c.store.queue_entry(P.id, t["task_id"]) or {}
        deps = [str(d) for d in q.get("deps") or []]
        out.append({"id": tid, "state": t["state"], "rests": resting(t), "deps": {d: states.get(d, "") for d in deps},
                    "held": f"{tid} is on a track" if tid in live else untouchable(c, P, tid)})
    return out


def describe(R: Reader, tid: str) -> dict:
    """{title, plan: its file, text, paths, deps}: the sprint as the commit says it."""
    spec = R.P.adapter.describe_at(tid, R.commit, R.ws)
    rel = str(spec.data.get("plan") or spec.data.get("task_file") or "")
    text = R.ws.show_at(R.commit, rel) if rel.lower().endswith(".md") else None
    if text is None and spec.data.get("spec_source") == "working tree":
        raise ValueError("its plan is not in the commit")
    # (a task file holds all tasks: of it only this one's own words)
    text = text if text is not None else "\n".join(x for x in (spec.title, spec.spec) if x)
    return {"title": spec.title, "plan": rel, "text": text, "scope": [str(s) for s in spec.scope or []],
            "deps": [str(d) for d in spec.deps or []]}


def plans(R: Reader, tids: list) -> list:
    """The files that are likely these sprints' plans, by their names."""
    texts, out = [p for p in R.order if p.lower().endswith(".md") and R.tree[p] <= BYTES], []
    for tid in tids:
        name = re.compile(rf"(?:^|/)(?:[^/]*[^/A-Za-z0-9])?{re.escape(tid)}(?![A-Za-z0-9]|-[A-Za-z]*[0-9])[^/]*$")
        out += sorted((p for p in texts if tid in p and name.search(p)), key=len)[:2]
    return list(dict.fromkeys(out))


def paths_of(R: Reader, d: dict) -> tuple:
    """(the files that are there, the ones named exactly that are not)."""
    there, gone = [], []
    for s in d["scope"]:
        s = s.strip().replace("\\", "/").rstrip("/")
        if s in R.tree:
            there.append(s)
        elif any(ch in s for ch in "*?["):
            fits = re.compile(fnmatch.translate(s)).match
            there += [p for p in R.order if fits(p)][:FILES]
        else:
            under = R.under(s)
            there += under
            if not under and "." in s.rsplit("/", 1)[-1]:
                gone.append(s)
    for p in NAMED.findall(d["text"]):
        (there if p in R.tree else gone).append(p)
    out = [p for p in dict.fromkeys(there) if p != d["plan"]]
    return out[:FILES], list(dict.fromkeys(gone))


def signs(R: Reader, d: dict, paths: list, gone: list, deps: dict) -> tuple:
    """([{k, text}], the commits on its files since the plan was written): what code can tell of its age."""
    out = []
    for p in gone:
        was = R.history.gone(p)
        if was:
            out.append({"k": "gone", "text": f"{p} was deleted ({was})"})
    log = []
    if d["plan"] and paths:
        log = [R.clean(x)[:160] for x in R.history.since(d["plan"], paths, COMMITS + 1)]
        if log:
            n = f"{COMMITS} or more" if len(log) > COMMITS else str(len(log))
            out.append({"k": "changed", "text": f"{n} commit{'' if len(log) == 1 else 's'} on its files since its plan "
                                                "was last changed"})
    for dep, state in deps.items():
        if state in (S.CANCELLED, S.FAILED):
            out.append({"k": "dep", "text": f"it waits for {dep}, which is {state}"})
    return out, log[:COMMITS]


def writes(P) -> bool:
    """Can code write a plan of this project?"""
    return callable(getattr(P.adapter, "redo_plan", None))


def parts(R: Reader, tid: str, deps: dict, sizes: bool = False, whole: bool = False) -> dict:
    """Everything of the first reading. `sizes`: only how long it is (the start sheet). `whole`: with what
    comes after the plan's beginning, for the one that writes it anew."""
    d = describe(R, tid)
    paths, gone = paths_of(R, d)
    sg, log = signs(R, d, paths, gone, {**{x: deps.get(x, "") for x in d["deps"]}, **deps})
    plan = R.clean(d["text"])
    if KEY_TEXT.search(plan):
        raise ValueError("its plan holds a private key")
    files, no = R.files(paths, FIRST_CHARS, sizes)
    dirs = {p.rsplit("/", 1)[0] for p in paths if "/" in p}
    names = [p for p in R.tree if p.rsplit("/", 1)[0] in dirs and p not in paths and not refused(p, R.tree)][:NAMES]
    out = {"id": tid, "title": R.clean(d["title"])[:200], "plan": d["plan"], "signs": sg, "refused": no,
           "chars": min(len(plan), PLAN_CHARS) + sum(f["text"] if sizes else len(f["text"]) for f in files) + sum(map(len, [*log, *names])),
           "files": [f["path"] for f in files]}
    if sizes and writes(R.P):
        out["over"] = max(0, min(len(plan), OP.WHOLE) - PLAN_CHARS)
    if not sizes:
        out.update(text=plan[:PLAN_CHARS], text_cut=len(plan) > PLAN_CHARS, parts=files, log=log, names=names)
        if whole:
            out.update(rest=plan[PLAN_CHARS:OP.WHOLE], rest_cut=len(plan) > OP.WHOLE)
    return out


# ------------------------------------------------------------------------------- what the router wants

def serve(P, want: dict, rows: list, stop=lambda: False, facts=None, kept=None) -> dict:
    """The answer to one want: {job, kind: sheet | parts | more | plan | list, commit, sprint, paths, items,
    olds}. Never raises. `kept`: {project: its Reader}, so that the next want asks git no second time."""
    out = {k: want.get(k) for k in ("job", "kind", "sprint", "round")}
    try:
        commit = str(want.get("commit") or "") or P.ws.head()
        if not re.fullmatch(r"[0-9a-f]{40,64}", commit):
            raise ValueError("that is no commit")
        R = (kept or {}).get(P.id)
        if R is None or R.commit != commit or R.P is not P:
            R = Reader(P, commit)
            if kept is not None:
                kept[P.id] = R
        by = {r["id"]: r for r in rows}
        if want["kind"] == "sheet":
            out.update(commit=commit, rows=[], writes=writes(P))
            R.ws.fetch(plans(R, [r["id"] for r in rows[:SPRINTS] if not r["rests"]]))
            for n, r in enumerate(rows):
                if stop():
                    raise ValueError("the coordinator is stopping")
                x = {"id": r["id"], "state": r["state"], "rests": r["rests"], "held": r["held"]}
                if n >= SPRINTS:
                    x["rests"] = x["rests"] or f"a job looks at {SPRINTS} sprints at most"
                if not x["rests"]:
                    try:
                        x.update(parts(R, r["id"], r["deps"], sizes=True))
                    except Exception as e:                       # noqa: BLE001
                        x["rests"] = f"its plan cannot be read: {R.clean(str(e))[:200]}"
                out["rows"].append(x)
        elif want["kind"] == "parts":
            out.update(parts(R, str(want["sprint"]), (by.get(want["sprint"]) or {}).get("deps") or {}, whole=bool(want.get("whole"))))
        elif want["kind"] == "more":
            files, no = R.files([str(p).strip().replace("\\", "/") for p in want.get("paths") or []][:8], MORE_CHARS)
            out.update(parts=files, refused=no)
        elif want["kind"] in ("plan", "list") and writes(P):
            out.update(OP.check(R, facts or {}, want["items"], want["olds"], str(want["sprint"]) if want["kind"] == "plan" else "",
                                later=want.get("later") or ()))
        else:
            raise ValueError("this coordinator does not know that")
    except Exception as e:                                       # noqa: BLE001
        out["error"] = f"{type(e).__name__}: {e}"[:300]
    return out


def heard(loop, reply) -> None:
    """The router's answer to a heartbeat (control.py). Begins to read when a job wants something."""
    try:
        _heard(loop, reply)
    except Exception as e:                                       # noqa: BLE001
        loop.log(f"a job of the watching Owner: {type(e).__name__}: {str(e)[:200]}")


def _heard(loop, reply) -> None:
    wanted = reply.get(FEATURE) if isinstance(reply, dict) else None
    pids = [p for p in wanted or [] if p in loop.c.projects] if isinstance(wanted, list) else []
    st = loop.__dict__.setdefault("_owner_jobs", {"rows": {}, "facts": {}, "thread": None})
    if pids:
        st["rows"] = {p: snapshot(loop.c, loop.c.projects[p]) for p in pids}
        st["facts"] = {p: OP.facts(loop.c, loop.c.projects[p], st["rows"][p]) for p in pids}
    if pids and not (st["thread"] and st["thread"].is_alive()):
        st["thread"] = threading.Thread(target=_work, args=(loop, st), name="owner-jobs", daemon=True)
        st["thread"].start()


def _work(loop, st: dict, wait=time.sleep) -> None:
    last, kept = time.monotonic(), {}
    while time.monotonic() - last < IDLE_S:
        for pid in list(st["rows"]):
            P = loop.c.projects.get(pid)
            if P is None:
                continue
            try:
                got = loop.foundry.owner_jobs_wants(pid)
                for w in got.get("wants") or []:
                    loop.foundry.owner_jobs_report(pid, serve(P, w, st["rows"].get(pid) or [], facts=st["facts"].get(pid), kept=kept))
                if got.get("open"):
                    last = time.monotonic()
            except Exception as e:                               # noqa: BLE001
                loop.log(f"{pid}: a job of the watching Owner: {type(e).__name__}: {str(e)[:200]}")
        wait(POLL_S)
