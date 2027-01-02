"""Which notes fit a task: by its words and its files (v0.181.428, [automation] memory_choice
= "words_files"; the search tool for sessions ranks with it too, session_search.py).

slices.py counts tags: a note about any file of a large folder matches, so thousands do, and of
equals the oldest wins. Here a word, a file or an id counts by how rare it is among the notes, and
of equals the newer note wins. The candidates come from the full-text table, so the cost is that
of a few hundred notes, not of all of them. No model, no embeddings, no package.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional

from .index import tokens

MOST_WORDS = 36              # of a question that are looked for
LOOK = 320                   # candidates of each of the two questions (words; files and ids)
TITLE, GOAL, PLAN = 3.0, 2.0, 0.6
WHOLE, NAME, FOLDER = 4.0, 3.0, 0.5
OWN_ID, NEAR_ID = 5.0, 2.0
DOUBLE = 0.6                 # of their words: two notes that say much the same
COMMON, COMMON_PART = 3, 0.2 # notes about the files many sprints share, and their part of the room

_TOKEN = re.compile(r"[a-z0-9]+")
_FENCE = re.compile(r"^```.*?^```", re.M | re.S)
STOP = frozenset("""
the and for with from this that are not but into its was were has have any all one two per via see use used when
then than also only each every never always there their which what will would can could should must may might
does did done make makes made more most less least same other others where while after before until over under
about between both file files sprint sprints task tasks plan plans step steps test tests note notes work works
new old first last next now yes none add adds added run runs code line lines list name names read write docs
doc src tools lua luau spec md json png true false status evidence check checks gate commit commits
cannot cant how why where when who still""".split())


def stem(w: str) -> str:
    """"captures", "captured" and "capturing" are one word. Crude on purpose: it is also what the
    full-text table is asked for, as the beginning of a word."""
    if len(w) <= 4 or not w.isalpha():
        return w
    for end in ("ings", "ing", "ied", "ies", "ed", "es", "s"):
        if w.endswith(end) and len(w) - len(end) >= 3:
            w = w[:-len(end)]
            break
    return w[:-1] if len(w) > 4 and w.endswith("e") else w


def words(text: str) -> list:
    """The words of a text that say something, in order, as stems."""
    return [stem(w) for w in _TOKEN.findall(str(text or "").lower())
            if len(w) >= 3 and w not in STOP and not w.isdigit()]


def _path(p: str) -> str:
    return str(p or "").replace("\\", "/").strip().strip("/").lower()


@dataclass
class Want:
    """What is asked for: {word: weight}, files and globs, {id: weight}."""
    words: dict = field(default_factory=dict)
    files: list = field(default_factory=list)
    ids: dict = field(default_factory=dict)


def want_of(spec, goal: str = "", track: str = "") -> Want:
    w = Want()

    def more(text: str, each: float, most: float) -> None:
        for x in words(text):
            w.words[x] = min(max(most, w.words.get(x, 0)), w.words.get(x, 0) + each)
    more(getattr(spec, "title", "") or "", TITLE, TITLE)
    more(goal, GOAL, GOAL + 1)
    more(_FENCE.sub(" ", str(getattr(spec, "spec", "") or ""))[:20000], PLAN / 4, PLAN)
    w.files = list(dict.fromkeys(_path(g) for g in getattr(spec, "scope", None) or [] if _path(g)))
    for d in getattr(spec, "deps", None) or []:
        w.ids[str(d)] = NEAR_ID
    if track:
        w.ids[track] = NEAR_ID
    if getattr(spec, "task_id", ""):
        w.ids[spec.task_id] = OWN_ID
    return w


def _quoted(s: str) -> str:
    return '"' + s.replace('"', " ") + '"'


class Table:
    """The notes of one project in the full-text table. `q(sql, args)` may be read-only."""

    def __init__(self, q: Callable, project: str):
        self.q, self.project = q, project
        self._df: dict = {}
        self.total = max(1, int(q("SELECT COUNT(*) AS n FROM memory_fts")[0]["n"]))

    def rare(self, match: str) -> float:
        """How much finding this says: 0 for what every note has."""
        if match not in self._df:
            n = int(self.q("SELECT COUNT(*) AS n FROM memory_fts WHERE memory_fts MATCH ?", (match,))[0]["n"])
            self._df[match] = math.log(1 + (self.total - n + 0.5) / (n + 0.5)) if n else 0.0
        return self._df[match]

    def rows(self, parts: list, most: int = LOOK) -> list:
        if not parts:
            return []
        return [dict(r) for r in self.q(
            "SELECT e.* FROM memory_fts f JOIN memory_entries e ON e.project_id=f.project_id AND "
            "e.entry_id=f.entry_id WHERE memory_fts MATCH ? AND f.project_id=? "
            "ORDER BY bm25(memory_fts, 0, 0, 1.0, 2.0, 1.0, 0.5) LIMIT ?", (" OR ".join(parts), self.project, most))]


class Plain:
    """The same without a full-text table (an SQLite that has none): reads every note."""

    def __init__(self, q: Callable, project: str):
        self.all = [dict(r) for r in q("SELECT * FROM memory_entries WHERE project_id=?", (project,))]
        self.hay = [" " + " ".join(_TOKEN.findall(f"{r['file']} {r['heading']} {r['text']} {r['tags']}".lower())) + " "
                    for r in self.all]
        self.total, self._df = max(1, len(self.all)), {}

    @staticmethod
    def _needle(match: str) -> str:
        return " " + " ".join(_TOKEN.findall(match.lower())) + ("" if match.endswith("*") else " ")

    rare = Table.rare

    def q(self, _sql: str, args: tuple) -> list:
        x = self._needle(args[0])
        return [{"n": sum(x in h for h in self.hay)}]

    def rows(self, parts: list, most: int = LOOK) -> list:
        need = [(self._needle(p), self.rare(p)) for p in parts]
        got = [(sum(w for x, w in need if x in h), i) for i, h in enumerate(self.hay)]
        return [self.all[i] for s, i in sorted(got, key=lambda g: (-g[0], g[1]))[:most] if s > 0]


class Ranker:
    """Scores texts against one question."""

    def __init__(self, table, want: Want):
        self.t = table
        rated = sorted(((w * table.rare(_quoted(x) + "*"), x) for x, w in sorted(
            want.words.items(), key=lambda i: (-i[1], i[0]))[:MOST_WORDS * 4]), key=lambda i: (-i[0], i[1]))
        self.words = {x: s for s, x in rated[:MOST_WORDS] if s > 0}
        self.files: list = []                 # (the words of a path in a row, what it says, its rank)
        self.parts: list = []
        self.whole: list = []
        for g in want.files[:120]:
            head = re.split(r"[*?\[{]", g)[0]
            whole = head == g
            tail = g.rsplit("/", 1)[-1]
            folder = (g if whole else head).rsplit("/", 1)[0] if "/" in (g if whole else head) else ""
            kinds = [(g, WHOLE, 0), (tail if "." in tail else "", NAME, 1)] if whole else []
            for text, w, rank in kinds + [(folder if folder.count("/") else "", FOLDER, 2)]:
                row = " ".join(_TOKEN.findall(text))
                if row and not any(x[0] == row and x[2] == rank for x in self.files):
                    r = table.rare(_quoted(text))
                    if r > 0:
                        self.files.append((row, w * r, rank))
                        if not rank:
                            self.whole.append(_quoted(text))
                        if rank < 2 or r > 3:
                            self.parts.append(_quoted(text))
        self.ids = []
        for i, w in want.ids.items():
            row = " ".join(_TOKEN.findall(i.lower()))
            r = table.rare(_quoted(i)) if row else 0
            if r > 0:
                self.ids.append((row, w * r))
                self.parts.append(_quoted(i))

    def candidates(self) -> list:
        """Notes that may fit, each once."""
        got = {r["entry_id"]: r for r in self.t.rows([_quoted(x) + "*" for x in self.words])}
        got.update((r["entry_id"], r) for r in self.t.rows(self.parts))
        got.update((r["entry_id"], r) for r in self.t.rows(self.whole, LOOK // 2))
        return list(got.values())

    def shared(self, text: str, heading: str = "") -> int:
        """How many of the files asked for a text names in full."""
        row = " " + " ".join(_TOKEN.findall(f"{heading} {text}".lower())) + " "
        return sum(f" {x} " in row for x, _, rank in self.files if not rank)

    def score(self, text: str, heading: str = "") -> float:
        toks = _TOKEN.findall(f"{heading} {text}".lower())
        row, have = " " + " ".join(toks) + " ", {stem(w) for w in toks}
        s = math.fsum(w for x, w in self.words.items() if x in have)
        # a long text holds more words by chance
        s /= 0.6 + 0.4 * max(0.5, min(3.0, len(toks) / 45))
        # of a path the whole one counts, else its name, else its folder; a text that lists many
        # files is about none of them
        seen, hits = set(), []
        for x, w, rank in sorted(self.files, key=lambda f: f[2]):
            if f" {x} " in row:
                if rank and any(x in y for y in seen):
                    continue
                seen.add(x)
                hits.append(w)
        hits.sort(reverse=True)
        s += math.fsum(w / 2 ** i for i, w in enumerate(hits[:6]))
        return s + max([w for x, w in self.ids if f" {x} " in row] or [0.0])


def alike(a: frozenset, b: frozenset) -> bool:
    return bool(a and b) and len(a & b) >= DOUBLE * len(a | b)


def choose(table, want: Want, dates: dict, skip: Iterable[str] = (), room: int = 0,
           cost: Optional[Callable] = None) -> list:
    """[(score, note)], best first, as many as fit into `room` tokens. `dates`: {entry_id: when};
    without them the later one in a file is the newer."""
    if room <= 0:
        return []
    r, skip = Ranker(table, want), set(skip)
    ranked = []
    for e in r.candidates():
        if e["entry_id"] in skip or e["text"].rstrip().endswith("-->"):       # (a comment is no note)
            continue
        s = r.score(e["text"], e["heading"])
        if "resolved" in (e["heading"] or "").lower():
            s /= 2
        if s > 0:
            ranked.append((round(s, 1), dates.get(e["entry_id"]) or (float("inf") if dates else 0), e))
    ranked.sort(key=lambda x: (-x[0], -x[1], x[2]["file"], -x[2]["ord"]))
    out, said, used = [], [], 0
    cost = cost or (lambda e: tokens(e["text"]))

    def take(s: float, e: dict, most: float, alike: float) -> bool:
        nonlocal used
        n = cost(e)
        if used + n > most:
            return False
        mine = frozenset(_TOKEN.findall(e["text"].lower()))
        if any(len(mine & x) >= alike * len(mine | x) for x in said):
            return False
        said.append(mine)
        used += n
        out.append((s, {**e, "tags": (e["tags"] or "").split()}))
        return True
    # what holds for files that many sprints change together (an index and the test that counts
    # it) is in no word of the task and rare in none of them: a few places are kept for it
    common = sorted(((r.shared(e["text"], e["heading"]), s, at, e) for s, at, e in ranked),
                    key=lambda x: (-x[0], -x[2], x[3]["file"], -x[3]["ord"]))
    for n, s, _, e in common:
        if n < 2 or len(out) >= COMMON:
            break
        take(s, e, room * COMMON_PART, DOUBLE / 2)
    had = {e["entry_id"] for _, e in out}
    for s, _, e in ranked:
        if room - used < 25:
            break
        if e["entry_id"] not in had:
            take(s, e, room, DOUBLE)
    return sorted(out, key=lambda x: -x[0])


def table_for(q: Callable, project: str):
    import sqlite3
    try:
        return Table(q, project)
    except sqlite3.OperationalError:
        return Plain(q, project)
