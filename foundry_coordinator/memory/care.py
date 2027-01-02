"""Notes to look at (v0.181.428): doubles, and notes that only name files that are gone. A list
with a proposal for each; nothing here changes a note. Asked for on the Memory page or with
`python -m foundry_coordinator memory check PROJECT`; read-only, in a thread of the coordinator.
"""

from __future__ import annotations

import json
import re
import threading
import time
from collections import Counter, defaultdict
from typing import Callable

from . import dates

ALIKE = 0.92
MOST, CHARS = 100, 300
KEY = "memory_care:"
_WORD = re.compile(r"[A-Za-z0-9_]+")
_FILE = re.compile(r"[A-Za-z0-9_@.-]+(?:/[A-Za-z0-9_@.-]+)+\.[A-Za-z][A-Za-z0-9]{0,7}\b")
# a number, an id, a path, a name in code: two notes that differ in one of these say different things
_NAME = re.compile(r"[A-Za-z0-9_./#%-]*(?:\d|[a-z][A-Z]|_|/)[A-Za-z0-9_./#%-]*|`[^`\n]+`")


def _row(e: dict) -> dict:
    return {"file": e["file"], "heading": str(e["heading"] or "")[:160], "entry_id": e["entry_id"],
            "text": " ".join(str(e["text"] or "").split())[:CHARS]}


def doubles(ents: list, when: dict) -> list:
    """[{"drop", "keep", "why"}]: pairs that say the same with the same numbers and names."""
    sets = [frozenset(w.lower() for w in _WORD.findall(e["text"] or "")) for e in ents]
    count = Counter(w for s in sets for w in s)
    names = [None] * len(ents)
    by, out, gone = defaultdict(list), [], set()
    # two sets that share 92 of 100 words share one of their rarest ones
    for i, s in enumerate(sets):
        if len(s) < 4:
            continue
        rare = sorted(s, key=lambda w: (count[w], w))[:len(s) - int(ALIKE * len(s)) + 1]
        for j in sorted({j for w in rare for j in by[w]}):
            if j in gone or i in gone:
                continue
            o = sets[j]
            if min(len(s), len(o)) < ALIKE * max(len(s), len(o)) or len(s & o) < ALIKE * len(s | o):
                continue
            for k in (i, j):
                if names[k] is None:
                    names[k] = sorted({x.strip(".`").lower() for x in _NAME.findall(ents[k]["text"] or "")})
            if names[i] != names[j]:
                continue
            a, b = ents[i], ents[j]
            # the newer one stays; without dates the longer one, else the later one
            new = max((i, j), key=lambda k: (when.get(ents[k]["entry_id"]) or 0, len(ents[k]["text"]), k))
            old = j if new == i else i
            gone.add(old)
            same = " ".join(a["text"].split()) == " ".join(b["text"].split())
            out.append({"drop": _row(ents[old]), "keep": _row(ents[new]),
                        "why": "word for word the same" if same else "the same with a few other words"})
        for w in rare:
            by[w].append(i)
    return sorted(out, key=lambda x: (x["why"], x["drop"]["file"]))


def gone(ents: list, git: Callable) -> list:
    """Notes of which every file they name was deleted, and no file of that name is there now."""
    now = {x for x in git("ls-files", "-z").split("\0") if x}
    base = {x.rsplit("/", 1)[-1].lower() for x in now}
    maybe = []
    for e in ents:
        named = {x.lstrip("./") for x in _FILE.findall((e["text"] or "").replace("\\", "/"))}
        if named and not any(f.rsplit("/", 1)[-1].lower() in base for f in named):
            maybe.append((e, sorted(named)))
    if not maybe:
        return []
    dead = {x for x in git("log", "--first-parent", "-m", "--diff-filter=D", "--no-renames", "--name-only", "-z",
                           "--format=").replace("\n", "\0").split("\0") if x}
    return [{"note": _row(e), "files": files[:5]} for e, files in maybe if all(f in dead for f in files)]


def check(q: Callable, project: str, git: Callable) -> dict:
    t = time.time()
    ents = q("SELECT * FROM memory_entries WHERE project_id=? ORDER BY file, ord", (project,))
    two, off = doubles(ents, dates.of(q, project)), gone(ents, git)
    return {"ts": time.time(), "notes": len(ents), "seconds": round(time.time() - t, 1), "doubles": two[:MOST],
            "doubles_total": len(two), "gone": off[:MOST], "gone_total": len(off)}


def last(store, project: str) -> dict:
    """What the last check found, {} when there was none."""
    try:
        got = json.loads(store.meta(KEY + project) or "{}")
    except ValueError:
        return {}
    return got if isinstance(got, dict) else {}


def start(c, P) -> str:
    """Begins a check in a thread; what the page is told."""
    live = c.__dict__.setdefault("_memory_care", {})
    if P.id in live and live[P.id].is_alive():
        return "the notes are being checked already"
    from ..session_grades import Git

    def run() -> None:
        try:
            got = check(c.store.q, P.id, Git(P.profile.workspace, timeout=600))
        except Exception as e:                                    # noqa: BLE001
            got = {"ts": time.time(), "error": f"{type(e).__name__}: {e}"[:300]}
            c.log(f"{P.id}: the notes could not be checked: {got['error']}")
        c.store.set_meta(KEY + P.id, json.dumps(got))
    live[P.id] = threading.Thread(target=run, daemon=True, name=f"memory-care-{P.id}")
    live[P.id].start()
    return "the notes are being checked; the list comes in about a minute"


__all__ = ["check", "start", "last", "doubles", "gone"]
