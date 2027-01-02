"""New plans for outdated sprints, checked before a person sees them (v0.181.434, owner_job_read.py).

A model gives fields, never a file. Here code makes the plan of them, in the form of every other plan, and
reads it back as each later step would. All of it stands on the one commit of the job, with the new plans laid
over it (`Tree`): a file that is only in the working folder does not count, and a new plan may wait for another
new one. Nothing is written: no file, no row of the store.

What a field may say: one line, no heading, no word that names a field of a plan, no sign that cannot be seen.
What comes back must be the plan that was meant, all of it: a second plan is made of the same files and links
with neutral words, and the two may differ in those words only (`_differs`).

What code decides, and no answer: the new id, the tier and the risk (those of the old plan), Needs, and the
last form of each link. A sprint that waited for one that goes waits for its new one, or for nothing when
none comes. Each line of a new plan that names a command, an address, a tool or a path that the old plan does
not have is marked for the person (`fresh`), and so is each file that only the new plan may change."""
from __future__ import annotations

import hashlib
import re
from types import SimpleNamespace

from . import plancheck
from . import scope as SC
from . import states as S

WHOLE = 40_000                                  # a longer plan is not written anew
FILES, LINES, WAITS, IDS = 40, 30, 12, 99
CHARS = {"title": 90, "goal": 1200, "build": 600, "acceptance": 300, "steps": 300}
GONE = (S.CANCELLED, S.FAILED)
LINKED = (S.QUEUED, S.BLOCKED)                  # only their links can be changed
PATH = re.compile(r"[A-Za-z0-9_.()@+ -]+(/[A-Za-z0-9_.()@+ -]+|/\*{1,2}|/\*\.[A-Za-z0-9]+)*/?")
FIELD = re.compile(r"(?i)\bdepends on\b|\b(?:tier|risk|next)\s*:|<!--|-->|```|~~~|^\s*(?:models|split|needs)\s*:|"
                   r"\bverified inside\b|COMPLETE-PENDING")
# (letters that are drawn as nothing)
BLANK = {0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x2800, 0x3164, 0xFFA0, *range(0xFE00, 0xFE10)}

_TOOL = (r"(?i:(?:curl|wget|pip3?|npm|npx|pnpm|yarn|git|gh|python3?|pwsh|powershell|bash|zsh|ssh|scp|rsync|docker|podman|sudo|"
         r"iwr|irm|iex|certutil|bitsadmin|schtasks|taskkill|winget|choco|rojo|wally|lune|rokit|aftman|cargo)\b|"
         r"(?:Invoke|Start|Stop|Remove|New|Set|Get|Out|Add)-[a-z]{4,}|cmd(?:\.exe)? /|(?:rm|del|rmdir) +[^\s,;)]|reg add)|"
         r"(?:Invoke|Start|Stop|Remove|New|Set|Get|Out|Add)-[A-Z][A-Za-z]+")
NAMES = re.compile("|".join((
    r"`([^`\n]+)`",                                                      # whatever is set in code
    r"([A-Za-z][A-Za-z0-9+.-]*://[^\s`)>\]]+|\bwww\.[^\s`)]+|[\w.+-]+@[\w-]+\.[\w.-]+)",
    r"(\b(?:\d{1,3}\.){3}\d{1,3}\b|\b(?:[a-z0-9-]+\.)+(?:com|net|org|io|dev|app|gg|xyz|info|co|ai|cc|ru|cn|example)\b)",
    rf"((?<![\w/.-])(?:{_TOOL})[^`,;)\n]*)",
    r"((?:(?<![A-Za-z])[A-Za-z]:[\\/]|~/|\.\./|\$env:|%)[^\s`,;)]*)",
    r"((?<![\w.:])[A-Za-z_][\w.:]*\((?!e?s\))[^)\n]{0,80})",              # a call: name(, a.name(, a:name(
    r"((?<![\w.\\-])[\w.-]+(?:\\[\w.-]+)+|(?<!\d)\d{6,}(?!\d))",
    r"((?<![\w./\\-])[\w-]+\.(?i:js|mjs|ts|py|ps1|psm1|bat|cmd|sh|exe|dll|msi|vbs|jar|lua|luau|rbxm|rbxmx|rbxl|zip|json|toml|ya?ml)\b)",
    r"((?<![\w/])[\w.-]+(?:/[\w.*-]+)*/[\w*-]*\.[A-Za-z0-9]+|(?<![\w/])[\w.-]+(?:/[\w.-]+){2,})",
    r"(\b[A-Za-z][A-Za-z0-9]*(?:_+[A-Za-z0-9]+)+\b|(?<!\w)--?[A-Za-z][\w-]{2,})")))


class Tree:
    """The plain files of the reader's commit, and texts that are in no file yet laid over them."""
    def __init__(self, R, extra=None):
        self.R, self.extra = R, dict(extra or {})
        if "below" not in R.__dict__:
            R.below, R.texts = _below(R.tree), {}
        self.below = _below(self.extra)

    def plus(self, more: dict) -> "Tree":
        return Tree(self.R, {**self.extra, **more})

    def paths(self) -> list:
        return [*self.R.tree, *(p for p in self.extra if p not in self.R.tree)]

    def isfile(self, rel: str) -> bool:
        return rel in self.extra or rel in self.R.tree

    def isdir(self, rel: str) -> bool:
        return rel in self.below or rel in self.R.below

    def exists(self, rel: str) -> bool:
        return self.isfile(rel) or self.isdir(rel)

    def names(self, rel: str) -> list:
        if not self.isdir(rel):
            raise FileNotFoundError(rel)
        return sorted(self.below.get(rel, set()) | self.R.below.get(rel, set()))

    def read(self, rel: str) -> str:
        if rel in self.extra:
            return self.extra[rel]
        if rel not in self.R.tree:
            raise FileNotFoundError(rel)
        if rel not in self.R.texts:
            self.R.texts[rel] = self.R.ws.show_at(self.R.commit, rel)
        if self.R.texts[rel] is None:
            raise OSError(f"{rel} cannot be read at the commit")
        return self.R.texts[rel]


def _below(paths) -> dict:
    out: dict = {"": set()}
    for p in paths:
        at = ""
        for name in p.split("/"):
            out.setdefault(at, set()).add(name)
            at = f"{at}/{name}" if at else name
    return out


def unseen(s: str) -> list:
    """The signs of a text that a page would not show as what they are, by their numbers."""
    return sorted({f"U+{ord(c):04X}" for c in s if c not in " \t" and (not c.isprintable() or ord(c) in BLANK)})


def _under(tid: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "_", tid)


def own_paths(line: str, old: str, new: str, files=None) -> str:
    """The line with the old sprint's own files as the new one's. One that is there already stays."""
    def swap(m):
        p = m.group(0)
        if files is not None and files.exists(p.rstrip("/.")):
            return p
        p = re.sub(rf"(?<=/){re.escape(old)}(?=[/_])", new, p)
        return p.replace(f"tests/checks/{_under(old)}_check.", f"tests/checks/{_under(new)}_check.")
    return re.sub(r"[A-Za-z0-9_.][A-Za-z0-9_./-]*/[A-Za-z0-9_./*-]*", swap, line)


# ------------------------------------------------------------------------------- what stands now

def facts(c, P, rows: list) -> dict:
    """Of every sprint its state; of those that are not finished (owner_job_read.snapshot) what they wait for,
    what a person took off that, and why they may not be changed. Asked in the tick."""
    tasks = {t["task_id"]: t for t in c.store.tasks(P.id)}
    return {"states": {i: t["state"] for i, t in tasks.items()}, "deps": {r["id"]: list(r["deps"]) for r in rows},
            "dropped": {r["id"]: [str(d) for d in (tasks[r["id"]].get("data") or {}).get("deps_dropped") or []] for r in rows},
            "rests": {r["id"]: r["rests"] for r in rows}, "held": {r["id"]: r["held"] for r in rows}}


def ids(R, olds: list, states: dict) -> dict:
    """{old id: the id of its new plan}: -R1, or the next that nothing of the project has."""
    taken, all_, out = set(states), "\n".join(R.tree), {}
    for old in olds:
        base = re.sub(r"-R\d+$", "", old)
        out[old] = next((x for x in (f"{base}-R{n}" for n in range(1, IDS)) if x not in taken and not re.search(
            rf"(?<![A-Za-z0-9]){re.escape(x)}(?![0-9])|tests/checks/{re.escape(_under(x))}_", all_)), "")
        taken.add(out[old])
    return out


# ------------------------------------------------------------------------------- one plan

def read(got: dict, old: str, new: str) -> tuple:
    """(the fields, each word of them on one line, [why they cannot be used])."""
    from .sizing import ACCEPT_CHARS, _flat
    got, bad, out = got if isinstance(got, dict) else {}, [], {}
    flat = lambda v: _flat(str(v).replace("<ID>", new), 20_000)            # noqa: E731
    for k in CHARS:
        one = k in ("title", "goal")
        raw = got.get(k)
        xs = [raw if isinstance(raw, str) else ""] if one else [x for x in raw if isinstance(x, str)] if isinstance(raw, list) else []
        xs = [x for x in map(flat, xs) if x]
        if not xs:
            bad.append(f"{k} is missing")
        if len(xs) > LINES:
            bad.append(f"{k} has more than {LINES} lines")
        for x in xs:
            if len(x) > CHARS[k]:
                bad.append(f"a line of {k} is longer than {CHARS[k]} characters: {x[:60]}")
            m = FIELD.search(x)
            if m:
                bad.append(f"{k} has \"{m.group(0).strip()}\", which names a field of a plan: say it in other words")
            if unseen(x):
                bad.append(f"{k} has signs that nobody can see ({', '.join(unseen(x)[:5])})")
        out[k] = (xs or [""])[0] if one else xs
    if sum(map(len, out["acceptance"])) > ACCEPT_CHARS:
        bad.append(f"the acceptance lines have more than {ACCEPT_CHARS} characters together")
    files = [str(f).strip().strip("`").replace("\\", "/").replace("<ID>", new) for f in got.get("files") or [] if isinstance(f, str)]
    out["files"] = list(dict.fromkeys(own_paths(f, old, new) if f == f"tests/checks/{_under(old)}_check.lua" else f
                                      for f in files if f))
    if not out["files"] or len(out["files"]) > FILES:
        bad.append(f"files must name 1 to {FILES} files")
    for f in out["files"]:
        if not PATH.fullmatch(f) or any(x in ("", ".", "..") or x != x.strip() for x in f.rstrip("/").split("/")):
            bad.append(f"files: {f[:80]} is no path of this project (one path a line, nothing beside it)")
        elif "*" in f and f.startswith("tests/"):
            bad.append(f"files: {f} is a pattern; name the files below tests/ one by one")
        elif SC.ask_first(f):
            bad.append(f"files: {f} is only changed by a person's own yes")
    # (an old plan writes "S-4 (order)"; whether a link is one code decides)
    out["waits"] = list(dict.fromkeys(re.sub(r"\s*\(order\)$", "", d.strip()) for d in got.get("depends_on") or []
                                      if isinstance(d, str) and d.strip()))
    if len(out["waits"]) > WAITS:
        bad.append(f"depends_on names more than {WAITS} sprints")
    return out, bad


def _links(A, F: dict, old: str, waits: list, new: dict, without: set, later=()) -> tuple:
    """([the sprints it waits for, in their last form], [what code took off], [what is wrong]). `later`: the sprints
    that the job has not settled yet. A link to one stays as it is, and the list at the end judges it."""
    out, off, bad = [], [], []
    for d in waits:
        state = F["states"].get(d)
        if d == old:
            bad.append("depends_on names the sprint itself")
        elif new.get(d):
            out.append(new[d])
        elif d in without:
            off.append(f"{d}, which goes without a new one")
        elif d in (F["dropped"].get(old) or []):
            off.append(f"{d}, which a person took off {old}")
        elif d in later:
            out.append(d)
        elif state in GONE:
            bad.append(f"depends_on: {d} is {state}, so a sprint that waits for it never starts")
        elif state or A.dependency_done(d):
            out.append(d)
        else:
            bad.append(f"depends_on: {d} is no sprint on the queue and none that is finished")
    return list(dict.fromkeys(out)), off, bad


def fresh(line: str, before: str, old: str, new: str) -> list:
    """What this line names that the old plan does not: commands, addresses, tools, paths."""
    out = []
    for m in NAMES.finditer(line):
        x = " ".join(next(g for g in m.groups() if g).split()).rstrip(".:, ")
        if x and x not in before and x.replace(new, old).replace(_under(new), _under(old)) not in before:
            out.append(x)
    return list(dict.fromkeys(out))


def _differs(A, tree: Tree, old: str, new: str, text: str, path: str, f: dict, before: str) -> tuple:
    """(the sprint as every later step would read it, what in it is not as it was meant, the lines that no
    field wrote)."""
    from .sizing import KEEP_WHOLE
    from .tracks import analysis as AN
    words = {"qtitleq": f["title"], "qgoalq": f["goal"], **{f"qaccept{n}q": x for n, x in enumerate(f["acceptance"])},
             **{f"qstep{n}q": x for n, x in enumerate(f["steps"])}}
    _, plain, _ = A.redo_plan(old, new, before, {
        **f, "title": "qtitleq", "goal": "qgoalq", "build": ["qbuildq"] * len(f["build"]),
        "acceptance": [k for k in words if k.startswith("qaccept")], "steps": [k for k in words if k.startswith("qstep")]})
    real, want = (A.at(tree.plus({path: t})) for t in (text, plain))
    spec, meant = real.describe(new), want.describe(new)
    said = meant.spec
    for k, v in words.items():
        said = said.replace(k, v)
    check = f"tests/checks/{_under(new)}_check.lua"
    wrong = [name for name, a, b in (
        ("title", spec.title, f["title"]), ("goal, acceptance or steps", spec.spec, said),
        ("files", spec.scope, [x for x in f["files"] if x != check] + [check]), ("files", spec.scope, meant.scope),
        ("links", spec.deps, [d.split(" (")[0] for d in f["deps"]]), ("links", spec.deps, meant.deps),
        ("tier, risk or pictures", spec.tags, meant.tags), ("tier", (spec.data or {}).get("tier"), f["tier"]),
        ("needs or skills", spec.data, meant.data),
        *(("links or files as the tracks read them", fn(text), fn(plain)) for fn in (
            lambda t: AN.plan_deps(t, new, lambda d: tree.isfile(f"docs/progress/{d}_PLAN.md")),
            lambda t: AN.plan_order_deps(t, new), AN.plan_files, AN.plan_tier, AN.plan_retired)),
        ("size or models", (bool(KEEP_WHOLE.search(text)), plancheck.models_line(text)),
         (bool(KEEP_WHOLE.search(plain)), plancheck.models_line(plain))),
        ("who checks it", getattr(real, "verification_owner", str)(new), getattr(want, "verification_owner", str)(new)),
    ) if a != b]
    return spec, list(dict.fromkeys(wrong)), set(plain.split("\n")) - {f"- `{x}`" for x in f["files"]}


def one(R, F: dict, old: str, got: dict, new: dict, without: set, tree: Tree, later=()) -> dict:
    """One new plan, and everything that is wrong with it: {plan | problems | stuck}. `stuck`: no other
    answer would help."""
    from .owner_job_read import KEY_TEXT, describe
    from .tracks import analysis as AN
    nid, A = new[old], R.P.adapter.at(tree)
    was, path_ = R.P.adapter.describe_at(old, R.commit, R.ws), describe(R, old)
    before = path_["text"].replace("\r\n", "\n")
    if not nid or len(nid) > 31:
        return {"stuck": f"there is no free id for a new plan of {old}"}
    if len(before) > WHOLE:
        return {"stuck": f"its plan is longer than {WHOLE:,} characters: a job writes no such plan anew"}
    f, bad = read(got, old, nid)
    deps, off, wrong = _links(A, F, old, f["waits"], new, without, later)
    if bad or wrong:
        return {"problems": bad + wrong}
    order = {new.get(d, d) for d in AN.plan_order_deps(before, old)}
    f.update(deps=[f"{d} (order)" if d in order else d for d in deps], tier=was.data.get("tier") or "A",
             high="risk:high" in was.tags)
    path, text, left = A.redo_plan(old, nid, before, f)
    if KEY_TEXT.search(text) or R.clean(text) != text:
        return {"stuck": "something in it looks like a key"}
    if unseen(text.replace("\n", "")):
        return {"stuck": f"its Needs have signs that nobody can see ({', '.join(unseen(text.replace(chr(10), ''))[:5])})"}
    spec, wrong, plain = _differs(A, tree, old, nid, text, path, f, before)
    bad += [f"read back, its {x} would not be what you wrote: a line of it is read as a field of the plan" for x in wrong]
    if "visual" in was.tags and "visual" not in spec.tags:
        bad.append("the old sprint delivers pictures that are looked at, and this one would not: name them in files, as "
                   "docs/evidence/<ID>/name.png")
    if (was.data or {}).get("needs") != (spec.data or {}).get("needs"):
        return {"stuck": "its Needs would be read differently in a new plan"}
    here = tree.plus({path: text})
    why = A.at(here).preflight_task(spec)
    if why:
        bad.append(str(why))
    c = SimpleNamespace(store=SimpleNamespace(tasks=lambda pid: [{"task_id": t} for t in F["states"]]), log=lambda *_: None)
    P = SimpleNamespace(id=R.P.id, profile=R.P.profile, adapter=A.at(here))
    bad += [x["text"] for x in plancheck.check(c, P, nid, text, spec.scope, here) if not x.get("warn_only")]
    if bad:
        return {"problems": list(dict.fromkeys(bad))}
    check = f"tests/checks/{_under(nid)}_check.lua"
    # (what it may change is held against the old plan's own list, by name: a word about a file there is none of it)
    wider = [x for x in spec.scope if x != check and x not in {*was.scope, *(own_paths(x, old, nid) for x in was.scope)}]
    named = {f"- `{x}`": [x] if x in wider else [] for x in spec.scope}
    return {"plan": {
        "id": old, "new": nid, "path": path, "title": f["title"], "text": text, "sha": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "tier": f["tier"], "tags": spec.tags, "files": spec.scope, "waits": deps, "waited": F["deps"].get(old) or [], "off": off,
        "gone": [x for x in was.scope if x not in spec.scope and own_paths(x, old, nid) not in spec.scope],
        "check": check, "left_out": left, "wider": wider,
        "marks": [{"n": n, "what": what} for n, line in enumerate(text.split("\n"), 1) if line not in plain
                  for what in [named[line] if line in named else fresh(line, before, old, nid)] if what]}}


# ------------------------------------------------------------------------------- all of them

PENDING = "pending"


def check(R, F: dict, items: list, olds: list, only: str = "", later=()) -> dict:
    """{plans, bad: {old id: {problems | stuck}}, links, ids}. `items`: [{id, fields: {...} | None (it goes without
    a new one) | "pending"}]; `olds`: every sprint of the job in its order, so that an id stays the same.
    `only`: this one alone is judged, beside the others as they are now (`later`: see _links). Else all are, and one that cannot be
    takes back what hung on it, until nothing is wrong."""
    named, bad, got = ids(R, olds, F["states"]), {}, {i["id"]: i.get("fields") for i in items}
    while True:
        go = [x for x in olds if x in got and x not in bad]
        new = {x: named[x] for x in go if got[x] is not None}
        without = {x for x in go if got[x] is None}
        # (beside each other first as names, so that one may wait for the next)
        tree = Tree(R, {f"docs/progress/{new[x]}_PLAN.md": f"# {new[x]} — {x} — PLAN\n" for x in new if new[x]})
        plans, found = [], {}
        for x in go if not only else [only]:
            r = {} if only else _moved(F, x)
            if not r and got[x] is not None:
                try:
                    r = one(R, F, x, got[x], new, without, tree, later if only else ())
                except Exception as e:                           # noqa: BLE001
                    r = {"stuck": f"the format check failed: {type(e).__name__}: {R.clean(str(e))[:200]}"}
            if r.get("plan"):
                plans.append(r["plan"])
            elif r:
                found[x] = r
        links, no = ([], {}) if only else _relink(F, go, new, without)
        found.update(no)
        found.update({x: y for x, y in _loops(F, go, {p["id"]: p for p in plans}, new, links).items() if x not in found})
        if not found or only:
            return {"plans": plans, "bad": {**bad, **found}, "links": links, "without": sorted(without, key=olds.index)}
        bad.update(found)


def _moved(F: dict, x: str) -> dict:
    """Since the job began a sprint may have started or ended."""
    state = F["states"].get(x)
    if x not in F["rests"]:
        return {"stuck": f"it is {state} now" if state else "it is not on the queue any more"}
    why = F["rests"][x] or F["held"][x]
    return {"stuck": f"it cannot be changed now: {why}"} if why else {}


def _relink(F: dict, go: list, new: dict, without: set) -> tuple:
    """([{id, state, before, after}] of the sprints that wait for one that goes, {old id: why it must stay})."""
    out, bad = [], {}
    for t, deps in F["deps"].items():
        mine = [d for d in deps if d in go]
        if t in go or not mine:
            continue
        why = "" if F["states"][t] in LINKED else f"it is {F['states'][t]}"
        why = why or F["rests"][t] or F["held"][t]
        if why:
            bad.update({d: {"stuck": f"{t} waits for it, and what {t} waits for cannot be changed now: {why}"} for d in mine})
            continue
        out.append({"id": t, "state": F["states"][t], "before": deps,
                    "after": list(dict.fromkeys(new.get(d, d) for d in deps if d not in without))})
    return out, bad


def _loops(F: dict, go: list, plans: dict, new: dict, links: list) -> dict:
    """{old id: why}: new plans that would wait for themselves."""
    graph = {t: deps for t, deps in F["deps"].items() if t not in go}
    graph.update({x["id"]: x["after"] for x in links})
    graph.update({p["new"]: p["waits"] for p in plans.values()})
    out = {}
    for old, p in plans.items():
        seen, stack = set(), list(p["waits"])
        while stack:
            n = stack.pop()
            if n == p["new"]:
                out[old] = {"problems": [f"{p['new']} would wait for itself, by way of {', '.join(sorted(seen)) or 'its own link'}"]}
                break
            if n not in seen:
                seen.add(n)
                stack += graph.get(n, [])
    return out
