"""One worked example for a new sprint (v0.181.422): a card from an earlier sprint of the project.

What a building session is told about earlier work are facts from the records and from git:

  the sprint's goal in its plan's own words, the files it changed together, one piece of its code
  as it was approved, what the review sent back about that code, the test and the checks that
  passed, and the commit to read

At most TEXT_MAX characters, "precedent, not instruction". No model writes any of it, and what is
not on record is left out.

`facts` works a finished sprint out from its sessions' grades (session_grades.py), the reviews and
git; the running coordinator keeps them in `work_cards`. `choose` picks one for a sprint that
starts: approved work this start's commit holds, sharing a code file (a rare file counts more than
one that every sprint changes), else, for assets, the same folder. Nothing fits: no card.

The card is part of the first prompt, which stays as it is for the whole session. Its text is kept
per run (`work_examples`), so a first prompt that is made again is the same to the byte, and every
later session of the sprint gets the same card. `[automation] work_examples`: off, record (choose
and note, show nothing) or on.
"""

from __future__ import annotations

import fnmatch
import heapq
import json
import math
import os
import re
import threading
import time
from typing import Callable, Iterable, Optional

from . import session_grades as SG
from .adapters.git import unquote
from foundry_training.worked_examples import CLOSING, HEAD, TAIL

VERSION = 1                       # of the rules below: older facts are worked out again
MODES = ("off", "record", "on")
TEXT_MAX = 2000
WIDE = (25, 1050)                 # the lines and characters of code in a card
SMALL = (14, 600)                 # and where the rest needs the room
REAL_MIN = 3                      # lines of a piece that are code: fewer say nothing
BEFORE_MAX = 8                    # lines of what was sent back
QUOTE_MAX = 250                   # of one finding, whole sentences
GOAL_MAX = 320
LOOK_AT = 4                       # sprints whose code is read for one choice
FILES_EACH = 3                    # and files of each
ENOUGH = 150                      # characters of code that say something
CHOICE_S = 8.0                    # a choice that takes longer gives none: the main loop waits for it
LONG = 5000                       # lines of a file that is not read for a piece of code
NEAR = 25                         # lines between a finding and the change that answers it
FEATURE = "work_examples"
KINDS = ("example_hide",)

CODE_ENDS = (".lua", ".luau", ".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cs", ".go", ".rs", ".java",
             ".kt", ".c", ".h", ".cpp", ".hpp", ".rb", ".php", ".swift", ".sh", ".ps1", ".sql", ".css",
             ".html", ".vue", ".gd")
LANG = {".luau": "lua", ".py": "python", ".ps1": "powershell", ".sh": "bash", ".mjs": "js"}
WEIGHT = {"blocker": 0, "critical": 0, "major": 1, "minor": 2}

SCHEMA = """
CREATE TABLE IF NOT EXISTS work_cards (
  project_id TEXT, task_id TEXT, version INTEGER, graded REAL, data TEXT, ts REAL,
  hidden INTEGER DEFAULT 0, hidden_by TEXT, PRIMARY KEY (project_id, task_id));
CREATE TABLE IF NOT EXISTS work_examples (
  project_id TEXT, task_id TEXT, run_id TEXT, session_id TEXT, card TEXT, text TEXT, mode TEXT,
  rule TEXT, reason TEXT, near TEXT, anchor TEXT, ts REAL, withdrawn INTEGER DEFAULT 0,
  PRIMARY KEY (project_id, task_id, run_id));
CREATE INDEX IF NOT EXISTS idx_work_examples_card ON work_examples(project_id, card)
"""
_LOCK = threading.Lock()
_AGAIN = "again"                  # the rule of an answer that is none: a later session of the sprint asks anew


class Late(Exception):
    """A choice that took too long."""


class _Until:
    """A repository that answers until a moment."""

    def __init__(self, git, end: float):
        self.git, self.end = git, end

    def __call__(self, *args, **kw) -> str:
        left, had = self.end - time.time(), self.git.timeout
        if left <= 0:
            raise Late
        self.git.timeout = min(had, max(left, 0.5))
        try:
            return self.git(*args, **kw)
        except SG.GitGone:
            if time.time() >= self.end:
                raise Late from None
            raise
        finally:
            self.git.timeout = had


def migrate(store) -> None:
    with _LOCK:
        if not getattr(store, "_work_cards_ready", False):
            with store.tx():
                for sql in SCHEMA.split(";"):
                    if sql.strip():
                        store.x(sql)
            store._work_cards_ready = True


def _has(q: Callable, table: str) -> bool:
    return bool(q("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)))


# ---- words and files ----------------------------------------------------------------------------

def is_code(path: str) -> bool:
    """Code of the project or a tool or test of it, not a document and not an asset's own file."""
    p = path.lower()
    return p.endswith(CODE_ENDS) and SG._kind(path) < 2 and not p.startswith("assets/")


def is_test(path: str) -> bool:
    return SG._kind(path) == 1


def folder(path: str) -> str:
    """The folder of an asset: the first three parts of its path; "" for anything else."""
    parts = path.split("/")
    return "/".join(parts[:3]) if parts[0].lower() == "assets" and len(parts) > 3 else ""


def kind_of(files: Iterable[str]) -> str:
    """What kind of work a list of files is, by where most of them are."""
    n: dict = {}
    for f in files:
        p = "/" + f.lower()
        k = ("docs" if SG._kind(f) == 2 else "tests" if SG._kind(f) == 1 else
             "assets" if p.startswith("/assets/") or "/blender/" in p else
             "map" if "/map" in p else
             "server" if "/server/" in p else
             "screens" if "/ui/" in p or "/gui/" in p or "/client/" in p else "code")
        n[k] = n.get(k, 0) + 1
    made = {k: v for k, v in n.items() if k not in ("docs", "tests")}
    return max(sorted(made or n), key=(made or n).get) if n else ""


_STOP = frozenset("this that with from have will when then than them they their there which what into over "
                  "only every each after before must never sprint plan file files test tests check checks "
                  "does more most also where while same other the and for".split())


def words(text: str) -> frozenset:
    return frozenset(w for w in re.findall(r"[a-z][a-z0-9_]{3,}", str(text or "").lower())
                     if w not in _STOP)


def alike(a: str, b: str) -> bool:
    """Whether two findings say the same."""
    x, y = words(a), words(b)
    return bool(x and y) and len(x & y) * 2 >= min(len(x), len(y))


def sentences(text: str, most: int = QUOTE_MAX) -> str:
    """The whole sentences from the start that fit; "" when the first does not."""
    text, out = " ".join(str(text or "").split()), ""
    for s in re.split(r"(?<=[.!?])\s+(?=[\"'`(]?[A-Z0-9`])", text):
        new = f"{out} {s}".strip()
        if len(new) > most:
            break
        out = new
    return out


# a finding about what was not run, ticked or written down says nothing about the code
_ABOUT_RECORDS = re.compile(
    r"\b(?:plan'?s? (?:step|tick|note|row|checklist|line)|checklist|unticked|evidence|packet|"
    r"gate (?:run|log|result|output|evidence|was|is|has|fail\w*|(?:did|does) not)|no gate|missing gate|"
    r"(?:gate|test|run) log|logs? (?:is|are|was|were) (?:missing|not|old|stale)|missing logs?|"
    r"step \d+ of the plan|not (?:yet )?ticked|"
    r"(?:tests?|checks?|specs?|suites?) (?:is|are|was|were) (?:not|never) (?:yet )?run|"
    r"not committed|uncommitted|PASS line|out of scope|scope (?:rule|list)|(?-i:RESULTS|HANDOVER))\b", re.I)
# one that says of itself that it is not done (a panel that "remains open" is about the code)
_STILL_OPEN = re.compile(r"\b(?:findings?|points?|rows?|issues?|items?|defects?|gaps?)\b[^.]{0,80}\b(?:remains?|stays?|"
                         r"(?:is|are) still|still) (?:open|unresolved|unfixed)\b", re.I)
# a check on how the work was handed in, whatever adapter names it
_HANDED_IN = re.compile(r"^coordinator\.|(?:^|\.)(?:commits?|clean|scope|evidence)$", re.I)


def _sections(text: str) -> dict:
    out: dict = {"": []}
    now = ""
    for line in text.split("\n"):
        m = re.match(r"^#{2,3}\s+(.+?)\s*$", line)
        if m:
            now = m.group(1).lower()
            out.setdefault(now, [])
        else:
            out[now].append(line)
    return out


def _prose(lines: list) -> str:
    out, fence = [], False
    for line in lines:
        s = line.strip()
        if s.startswith(("```", "~~~")):
            fence = not fence
            continue
        if fence or not s or s[0] in "#|>" or re.match(r"^\*\*[^*]{2,40}:\*\*", s) or \
                re.match(r"^[-*]\s*\[[ x~]\]", s) or re.match(r"^<!--", s):
            if out and not s:
                break
            continue
        out.append(re.sub(r"^(?:[-*]|\d+[.)])\s+", "", s))
    return " ".join(out)


def _mended(text: str) -> str:
    """A plan whose dashes and quotes were once saved in the wrong encoding."""
    def back(m):
        try:
            return m.group(0).encode("cp1252").decode("utf-8")
        except UnicodeError:
            return m.group(0)
    return re.sub("\u00e2\u20ac.", back, text or "")


# who wrote or changed the plan, and when: nothing about the work
_NOTE = re.compile(r"^\W*(?:\*\*|\()?[^.:]{0,60}\b20\d\d-\d\d-\d\d\b")
_SAYS = re.compile(r"\*\*(?:goal|purpose|why|rule|what)\b[^*]{0,20}:?\*\*:?\s*(.{20,})", re.I)


def _short(said: str) -> str:
    """The sentences that fit; of a first one that is too long its first parts, never up to the
    middle of a bracket. "" for words that say no goal."""
    said = " ".join(re.split(r"\s\*\*[A-Z][^*]{2,40}:\*\*", said)[0].replace("**", "").split())
    said = re.sub(r"^(?:deliverables?|goal|purpose)\b[^:.]{0,90}:\s+", "", said, flags=re.I)
    out = sentences(said, GOAL_MAX)
    if not out:
        deep, cut = 0, 0
        for i, ch in enumerate(said[:GOAL_MAX]):
            deep += (ch in "([") - (ch in ")]")
            if deep <= 0 and ch in ";:," and said[i + 1:i + 2] == " ":
                cut = i
        out = said[:cut] + " ..." if cut >= 60 else ""
    plain = re.sub(r"\([^()]*\)", "", out).strip()
    if _NO_GOAL.match(plain) or out.count("`") >= 6 or re.search(r"\.\w+`?:\d+", out):
        return ""                                             # a heading's rest, or a list of facts
    return out


_NO_GOAL = re.compile(r"^(?:for|in|on|at|with|from|per)(?:\s+[^\s,;:.]+){0,4}\s*[.:]?$", re.I)     # (no room for a verb)


def goal_of(text: str, task: str = "") -> str:
    """A plan's own words for what it is for, short; "" when it has none of its own."""
    got = _sections(text or "")
    for want in ("goal", "purpose", "what", "assets", "spec", "task", ""):
        for name, lines in got.items():
            if name != want and not (want not in ("", "what") and name.startswith(want + " ")):
                continue
            # a plan may quote its specification: the marks of a quote are not part of it
            plain = [re.sub(r"^\s*(?:>\s?)+", "", x) for x in lines] if want in ("spec", "task") else lines
            plain = [x for x in plain if not _NOTE.match(x.strip())
                     and not (task and re.match(rf"\W*{re.escape(task)}\b", x.strip()))]
            for x in plain:
                m = _SAYS.search(x)
                if m:
                    return _short(m.group(1))
            if not want and len(got) > 1:                 # above the first heading stand notes
                continue
            said = _prose([re.sub(r"^\*\*[^*]{2,60}:\*\*\s*(?=\S.{40})", "", x.strip()) for x in plain])
            if len(said) >= 20:
                return _short(said)
    return ""


def title_of(text: str, task: str) -> str:
    """The plan's heading without the sprint's name; else the line its specification starts with."""
    own = rf"^(?:sprint\s+)?{re.escape(task)}\b[\s:.\u2013\u2014-]*"
    m = re.search(r"^#\s+(.+?)\s*$", text or "", re.M)
    said = re.sub(own, "", m.group(1) if m else "", flags=re.I)
    said = re.sub(r"[\s\u2013\u2014-]*\(?\bplan\)?\s*$", "", said, flags=re.I)
    if not said.strip():
        m = re.search(rf"^\s*(?:>\s?)+{re.escape(task)}\s*[:\u2013\u2014-]+\s*(.+?)\s*$", text or "", re.M)
        said = re.sub(r"(?:\s*\*?\([^()]*\)\*?)+\s*$", "", m.group(1)) if m else ""
    return said.strip(" \u2013\u2014-")[:160]


def plan_files(text: str) -> list:
    """The paths a plan says its sprint may change: the first of each line in that section."""
    out = []
    for name, lines in _sections(text or "").items():
        if name.startswith(("files", "scope")):
            for line in lines:
                m = re.match(r"^\s*(?:[-*]|\d+[.)])\s+(?:\[[ x~]\]\s*)?`([^`]+)`", line)
                if m:
                    out.append(m.group(1).strip().replace("\\", "/"))
    return list(dict.fromkeys(out))


def plan_at(git, rev: str, task: str, listed: Iterable[str] = ()) -> str:
    """The text of a sprint's plan in one commit, "" when it has none there."""
    want = re.compile(rf"(?:.*/)?{re.escape(task)}[_-]plan\.md", re.I)
    path = next((f for f in listed if want.fullmatch(f)), "") or next(
        (f for f in git("ls-tree", "-r", "-z", "--name-only", rev, check=False).split("\0") if want.fullmatch(f)), "")
    return _mended(git("show", f"{rev}:{path}", check=False)) if path else ""


# ---- one finished sprint ------------------------------------------------------------------------

# (a name that is put together from pieces is none: a comma or a bracket follows the whole of it)
_ROW = re.compile(r"""\b(?:it|test|case|check|describe|expect_row|row)\s*\(\s*(?:\w+\s*,\s*)?(["'])"""
                  r"""((?:(?!\1).){6,90})\1\s*[,)]""")
_PY = re.compile(r"^\s*(?:async\s+)?def\s+(test_\w{4,90})")


_PUTS_BACK = re.compile(r"\b(?:tear ?down|clean(?:ed|s|ing)?[ -]?up|restor\w+|undone|returned|left (?:open|over|behind)|(?:put|is|are|and \w+|switch\w*|all) "
                        r"back|back (?:to|at) (?:normal|\w+ (?:state|value)s?))\b|\bback$", re.I)


def _stems(text: str) -> frozenset:
    """Its words by their first five letters: "attack" and "attacks" are one."""
    return frozenset(w[:5] for w in words(text)) - {"playe", "serve", "clien", "still", "every"}


def _numstat(git, shas: list) -> dict:
    """{commit: {"at": author time, "parents": [commit], "files": {path: lines it added}}}, in the
    order they were made."""
    out: dict = {}
    for i in range(0, len(shas), 200):
        text = git("log", "--no-walk=unsorted", "--ignore-missing", "--stdin", "--numstat", "--no-renames",
                   "--format=%x1e%H%x1f%at%x1f%P", input="\n".join(shas[i:i + 200]) + "\n", check=False)
        for rec in text.split("\x1e")[1:]:
            head, _, body = rec.partition("\n")
            sha, at, parents = (head.strip("\r").split("\x1f") + ["", ""])[:3]
            files = {}
            for line in body.split("\n"):
                p = line.rstrip("\r").split("\t", 2)
                if len(p) == 3:
                    files[unquote(p[2])] = int(p[0]) if p[0].isdigit() else 0
            out[sha] = {"at": int(at or 0), "parents": parents.split(), "files": files}
    return {s: out[s] for s in _in_time(out)}


def _in_time(own: dict) -> list:
    """The commits as they were made: a parent before its child, else by time, those of one second
    by name. The same for the same commits, whatever order they come in."""
    after: dict = {}
    waits = {s: {p for p in c["parents"] if p in own and p != s} for s, c in own.items()}
    for s, before in waits.items():
        for p in before:
            after.setdefault(p, []).append(s)
    free = [(own[s]["at"], s) for s, before in waits.items() if not before]
    heapq.heapify(free)
    out = []
    while free:
        _, s = heapq.heappop(free)
        out.append(s)
        for x in after.get(s, []):
            waits[x].discard(s)
            if not waits[x]:
                heapq.heappush(free, (own[x]["at"], x))
    return out


def _path(said: str) -> str:
    p = str(said or "").strip().strip("`'\" ").replace("\\", "/")
    p = re.sub(r":[\d,\- ]+$", "", p)
    return p[2:] if p.startswith("./") else p


def _line(f: dict) -> int:
    """The line a finding is about, 0 when it names none."""
    m = re.search(r"\d+", str(f.get("line") or "")) or re.search(r":(\d+)", str(f.get("file") or ""))
    return int(m.group(m.lastindex or 0)) if m else 0


def _corrections(q: Callable, project: str, task: str, done_ts: float, own: dict) -> list:
    """What a review sent back about code, and the commits that put it right: only a finding on a
    code file that a later commit of the sprint changed, that no later review says again, and not
    one of a review whose very commit was approved later."""
    rows = [r for r in q("SELECT reviewed_sha, verdict, valid, result, ts FROM reviews WHERE project_id=? AND "
                         "task_id=? AND ts<=? ORDER BY ts", (project, task, done_ts)) if r["valid"]]
    for r in rows:
        r["said"] = [f for f in (SG._js(r["result"], {}) or {}).get("findings") or [] if isinstance(f, dict)]
    out = []
    for i, r in enumerate(rows):
        if r["verdict"] != "CHANGES_REQUIRED":
            continue
        later = rows[i + 1:]
        if any(x["verdict"] == "APPROVED" and x["reviewed_sha"] == r["reviewed_sha"] for x in later):
            continue
        until = later[0]["ts"] if later else done_ts
        fixes = {s: c for s, c in own.items() if r["ts"] < c["at"] <= until}
        for f in r["said"]:
            weight, path = str(f.get("severity") or "").lower(), _path(f.get("file"))
            text = str(f.get("message") or "")
            mine = [s for s, c in fixes.items() if path in c["files"]]
            if weight not in WEIGHT or not is_code(path) or not mine:
                continue
            said = sentences(text)
            if not said or _ABOUT_RECORDS.search(said) or _STILL_OPEN.search(text):
                continue
            # said again, also by a review that names no code file for it
            if any((_path(g.get("file")) == path or not is_code(_path(g.get("file"))))
                   and alike(g.get("message"), text) for x in later for g in x["said"]):
                continue
            out.append({"weight": weight, "file": path, "text": said, "fixes": mine, "ts": r["ts"],
                        "line": _line(f), "seen": str(r["reviewed_sha"] or "")})
    return sorted(out, key=lambda c: (is_test(c["file"]), WEIGHT[c["weight"]], -c["ts"]))[:12]


def _pictures(q: Callable, project: str, task: str, done_ts: float, own: dict) -> list:
    """What the picture review sent back, in the judge's words where there are some: only what a
    later commit followed and no later look said again."""
    rounds = []
    for r in q("SELECT ts, evidence, actor FROM transitions WHERE project_id=? AND task_id=? AND ts<=? AND "
               "from_state='AWAITING_HUMAN' AND to_state='CHANGES_REQUIRED' ORDER BY id",
               (project, task, done_ts)):
        if str(r["actor"] or "").startswith("coordinator"):
            continue
        rounds.append((r["ts"], [str(x) for x in (SG._js(r["evidence"], {}) or {}).get("findings") or []]))
    out = []
    for i, (ts, said) in enumerate(rounds):
        if not any(c["at"] > ts for c in own.values()):
            continue
        for x in said:
            seen, judge, told = x.partition(" -- judge: ")
            plain = re.sub(r"^\s*(?:model:\S+:\s+)?(?:\S+\.(?:png|jpe?g|webp)\S*:\s+)?", "", seen)
            text = sentences(told if judge else plain)
            if len(text) < 15 or (not judge and re.match(r"\W*(?:minor|nit)\b", plain, re.I)) or any(alike(x, y) for _, more in rounds[i + 1:] for y in more):
                continue
            out.append({"text": text, "judge": bool(judge), "ts": ts})
    return sorted(out, key=lambda c: (not c["judge"], -c["ts"]))[:4]


def _recipe(git, anchor: str, files: list) -> list:
    """How an asset was made, as its own files say it: the tool, model, size, steps and seed of a
    prompt.txt, and the numbers of its mesh report."""
    out = []
    prompts = [f for f in files if re.search(r"(?:^|/)prompt[^/]*\.txt$", f, re.I)]
    for f in prompts[:1]:
        text = git("show", f"{anchor}:{f}", check=False)[:20000]
        got = re.findall(r"(?im)^\s*((?:tool|model|size[^:\n]{0,20}|length|steps[^:\n]{0,20}|guidance|seed[^:\n]{0,20}"
                         r"|settings|cfg)\s*:[^\n]{1,140})", text)
        said = "; ".join(" ".join(x.split()) for x in got[:6])
        if not re.search(r"\b(?:seed|steps|cfg|settings)\b[^:]*:\s*[^\s<]", said, re.I):
            said += ("; " if said else "") + "settings not recorded"
        out.append(f"`{f}`: {said}"[:420])
    for f in [f for f in files if re.search(r"mesh_report[^/]*\.json$", f, re.I) and f.startswith("assets/")][:2]:
        d = SG._js(git("show", f"{anchor}:{f}", check=False)[:2_000_000], {})
        if isinstance(d, dict) and isinstance(d.get("total_tris"), (int, float)):
            size = d.get("dims") if isinstance(d.get("dims"), list) else []
            out.append(f"`{f}`: {d['total_tris']} triangles"
                       + (f" of {d['budget']} allowed" if d.get("budget") else "")
                       + (", size " + " x ".join(f"{float(x):g}" for x in size[:3])
                          if size and all(isinstance(x, (int, float)) for x in size[:3]) else ""))
    return out[:3]


def facts(q: Callable, git, project: str, task: str, done_ts: float, rows: list,
          describe: Optional[Callable] = None) -> dict:
    """What a card can say of one finished sprint. {"none": why} when it cannot be one."""
    rows = sorted(rows, key=lambda r: str(r.get("session_id") or ""))
    good = [r for r in rows if r.get("grade") in ("accepted", "repaired")]
    shas = list(dict.fromkeys(c[1] for r in good for c in r.get("commits") or [] if len(c) > 1 and c[1]))
    if not good:
        return {"none": "no session of it is graded as part of the approved work"}
    if not shas:
        return {"none": "its commits are not on the main branch yet"}
    git("rev-parse", "--git-dir")             # a repository that cannot be read is no answer: it raises
    own = _numstat(git, shas)
    if not own:
        return {"none": "its commits are no longer in the repository"}
    order = list(own)
    anchor = next((r["approved_main"] for r in reversed(good) if r.get("approved_main")), "") or order[-1]
    added: dict = {}
    for c in own.values():
        for f, n in c["files"].items():
            added[f] = added.get(f, 0) + n
    files = SG.in_order(added)
    code = [f for f in files if is_code(f)]
    # its plan and its summary
    listing = [f for f in files if task in f]
    summary = next((f for f in listing if re.fullmatch(rf"{re.escape(task)}[_-]summary\.md", f.rsplit("/", 1)[-1],
                                                       re.I)), "")
    text = plan_at(git, anchor, task, files)
    title = title_of(text, task)
    if not text and describe is not None:
        try:
            spec = describe(task, anchor)
            title, text = str(spec.title or ""), str(spec.spec or "")
        except Exception:                                         # noqa: BLE001 - a card without its goal
            pass
    # the test written for this sprint before one that many sprints add a line to
    flat = re.sub(r"\W|_", "", task).lower()
    tests = sorted((f for f in code if is_test(f)), key=lambda f: (flat not in re.sub(r"\W|_", "", f).lower(), -added[f], f))
    goal = goal_of(text, task)
    corrections = _corrections(q, project, task, done_ts, own)
    names: list = []
    if tests:
        diff = git("log", "--no-walk=unsorted", "--ignore-missing", "--stdin", "-p", "-U0", "--no-color",
                   "--no-renames", "--no-ext-diff", "--no-textconv", "--format=", "--",
                   *[f":(literal){f}" for f in tests[:20]], input="\n".join(order) + "\n", check=False)
        at, all_ = "", []
        for line in diff[:4_000_000].split("\n"):
            if line.startswith("+++ "):
                at = unquote(line[4:].rstrip("\t\r"))[2:]
            elif line.startswith("+"):
                m = _ROW.search(line)
                name = m.group(2) if m else (_PY.match(line[1:]) or [None, ""])[1]
                if name and [at, name] not in all_[-3000:]:
                    all_.append([at, name])
        # of a test's rows those that speak of the sprint's own matter, not those that put things back
        about = _stems(" ".join([title, goal, *[c["text"] for c in corrections]]))
        for f in tests[:6]:
            rows_ = [(len(_stems(n.replace("_", " ")) & about), n) for at, n in all_ if at == f and not _PUTS_BACK.search(n)]
            names += [[f, n] for hits, n in sorted(rows_, key=lambda x: -x[0]) if hits][:3]
        told = {f for f, _ in names}
        tests.sort(key=lambda f: (flat not in re.sub(r"\W|_", "", f).lower(), f not in told, -added[f], f))
    checks = []
    sets = q("SELECT set_id FROM verifications WHERE project_id=? AND task_id=? AND phase='verify' AND "
             "executed_ts<=? ORDER BY id DESC LIMIT 1", (project, task, done_ts))
    if sets:
        got = q("SELECT check_name, result, required FROM verifications WHERE set_id=? AND project_id=? AND "
                "task_id=? ORDER BY id", (sets[0]["set_id"], project, task))
        if got and not any(r["required"] and r["result"] == "FAIL" for r in got):
            checks = list(dict.fromkeys(str(r["check_name"])[:60] for r in got if r["result"] == "PASS"
                                       # (its own bookkeeping says nothing about the code)
                                       and not _HANDED_IN.search(str(r["check_name"]))))[:4]
    keep = set(code[:200])
    return {"task": task, "title": title, "goal": goal, "kind": kind_of(files),
            "plan_files": plan_files(text)[:200], "anchor": anchor, "done": done_ts,
            # a list: its order is the order they were made in, and a stored object has none
            "own": [{"sha": s, "at": own[s]["at"], "files": [f for f in own[s]["files"] if f in keep]}
                    for s in order[-200:]],
            "files": [f for f in files if SG._kind(f) < 2][:60], "files_total": sum(SG._kind(f) < 2 for f in files),
            "code": {f: added[f] for f in code[:200]},
            "folders": sorted({x for x in map(folder, files) if x})[:40],
            "corrections": corrections,
            "pictures": _pictures(q, project, task, done_ts, own),
            "recipe": _recipe(git, anchor, files) if any(f.startswith("assets/") for f in files) else [],
            "tests": tests[:6], "names": names, "checks": checks, "summary": summary}


# ---- a piece of code ----------------------------------------------------------------------------

def blame(git, anchor: str, path: str, first: str) -> list:
    """[(commit, its text, its line in that commit)] of every line of a file as it was approved."""
    since = [f"{first}^..{anchor}"] if git("rev-parse", "--verify", "--quiet", f"{first}^", check=False).strip() \
        else [anchor]
    out, sha, at = [], "", 0
    for line in git("blame", "--porcelain", *since, "--", path, check=False).split("\n"):
        if line.startswith("\t"):
            out.append((sha, line[1:].rstrip("\r"), at))
        else:
            m = re.match(r"^([0-9a-f]{40,64}) (\d+) \d+", line)
            if m:
                sha, at = m.group(1), int(m.group(2))
    return out


_CLOSER = re.compile(r"^(?:end\b|else\b|elseif\b|elif\b|except\b|finally\b|[)}\]])")
_COMMENT = ("--", "#", "//", "/*", "*", '"""')
_LOADS = re.compile(r"^(?:import|from|use|using)\s|:GetService\(|\brequire\s*\(|^#include")


def _is_real(x: str) -> bool:
    s = x.strip()
    return sum(ch.isalnum() for ch in s) >= 3 and not s.startswith(_COMMENT) and not _LOADS.search(s)


def _is_list(lines: list) -> bool:
    """Whether the lines are data: names and values, one after the other."""
    said = [x.strip() for x in lines if sum(ch.isalnum() for ch in x) >= 3 and not x.strip().startswith(_COMMENT)]
    data = sum(bool(re.match(r"""^[\w."'\[\]]*\s*[=:]?\s*["'{\d-].*,$""", x)) for x in said)
    return bool(said) and data * 10 > len(said) * 6


_ACTS = re.compile(r"\b(?:function|def|if|for|while|repeat|switch|match|try|class|func|fn|do)\b|=>|\)\s*\{$")


def _level(lines: list) -> int:
    """What a piece shows: 0 a list of data, 1 plain statements, 2 something that is done."""
    if _is_list(lines):
        return 0
    full = [x for x in lines if x.strip()]
    return 2 if any(_indent(y) > _indent(x) and _ACTS.search(x) for x, y in zip(full, full[1:])) else 1


def _worth(lines: list) -> float:
    """How much a stretch of lines shows: code over comments, what is done over lists of data."""
    n = 0.0
    for x in lines:
        s = x.strip()
        if sum(ch.isalnum() for ch in s) >= 3:
            n += min(len(s), 80) * (1.0 if _is_real(x) else 0.3)
    return n * (0.4, 0.6, 1.0)[_level(lines)]


def _fits(lines: list, room: tuple = WIDE) -> bool:
    return len(lines) <= room[0] and sum(len(x) + 1 for x in _dedent(lines)) <= room[1]


def _indent(x: str) -> int:
    return len(x) - len(x.lstrip()) + 3 * (len(x) - len(x.lstrip("\t")))


def _dedent(lines: list) -> list:
    full = [x for x in lines if x.strip()]
    pre = os.path.commonprefix([re.match(r"\s*", x).group(0) for x in full]) if full else ""
    return [x[len(pre):] if x.strip() else "" for x in lines]


def _cut(lines: list, lo: int, hi: int, until: float, room: tuple = WIDE, deep: int = 0) -> list:
    """The stretches of whole blocks in lines[lo:hi] that fit into a card, as (from, to)."""
    while lo < hi and not lines[lo].strip():
        lo += 1
    while hi > lo and not lines[hi - 1].strip():
        hi -= 1
    if lo >= hi:
        return []
    if _fits(lines[lo:hi], room):
        return [(lo, hi)]
    least = min(_indent(x) for x in lines[lo:hi] if x.strip())
    starts = [i for i in range(lo, hi) if lines[i].strip() and _indent(lines[i]) == least
              and not _CLOSER.match(lines[i].strip())]
    if not starts:
        return []
    ends, out = [*starts[1:], hi], []
    for i, a in enumerate(starts):
        if time.time() > until:
            raise Late
        best = 0
        for b in ends[i:]:
            if not _fits(lines[a:b], room):
                break
            best = b
        if best:
            while not lines[best - 1].strip():
                best -= 1
            out.append((a, best))
        elif deep < 6 and ends[i] - a > 2:                        # one block too long: what is in it,
            at = a + 1                                             # between its "else" and its "end"
            for k in range(a + 1, ends[i] + 1):
                if k == ends[i] or (lines[k].strip() and _indent(lines[k]) <= least):
                    out += _cut(lines, at, k, until, room, deep + 1)
                    at = k + 1
    return out


def _runs(mine: list, lines: list, gap: int = 0) -> list:
    """Stretches of the wanted lines; blank ones, and up to `gap` others, may lie between."""
    out: list = []
    for i, m in enumerate(mine):
        if not m or not lines[i].strip():
            continue
        if out and sum(1 for k in range(out[-1][1], i) if lines[k].strip()) <= gap:
            out[-1][1] = i + 1
        else:
            out.append([i, i + 1])
    return out


_MIDDLE = re.compile(r"^[)}\]]?\s*(?:else|elseif|elif|except|finally|catch)\b")


def _around(lines: list, a: int, b: int, room: tuple = WIDE) -> tuple:
    """The whole block a stretch stands in, from its first line to its end; the stretch itself when
    that does not fit or there is none."""
    least = min((_indent(x) for x in lines[a:b] if x.strip()), default=0)
    up = a - 1
    while up >= 0 and (not lines[up].strip() or _indent(lines[up]) >= least or _CLOSER.match(lines[up].strip())):
        up -= 1
    if up < 0:
        return a, b
    head, down = _indent(lines[up]), b
    while down < len(lines):
        x = lines[down].strip()
        if x and _indent(lines[down]) <= head:
            if _indent(lines[down]) < head or not _CLOSER.match(x):
                break
            if not _MIDDLE.match(x):
                down += 1
                break
        down += 1
    while not lines[down - 1].strip():
        down -= 1
    return (up, down) if _fits(lines[up:down], room) else (a, b)


def _is_note(x: str) -> bool:
    return x.strip().startswith(("--", "#", "//", "/*", "*"))


_BLOCKS = (((".lua", ".luau"), r"(?:^|\s)--\[(=*)\[", "]{}]"), ((".py",), r"^\s*[rRuUfF]?(\"{3}|'{3})", "{}"),
           ((".ps1",), r"^\s*<#()", "#>"), ((".html", ".vue"), r"^\s*<!--()", "-->"),
           (tuple(x for x in CODE_ENDS if x not in (".lua", ".luau", ".py", ".rb", ".sh", ".gd")), r"^\s*/\*()", "*/"))


def _read(lines: list, path: str) -> list:
    """The lines as they are weighed: every one inside a comment of many lines begins like a note."""
    out, until, pre, text = [], "", "", ""
    python = path.lower().endswith(".py")
    kinds = [(re.compile(start), end) for ends, start, end in _BLOCKS if path.lower().endswith(ends)]
    for x in lines:
        if until:
            out.append(f"{pre}--{x.strip()}")
            if until in x:
                until = ""
            continue
        if text:                                            # a text of many lines that the code uses
            text = "" if text in x else text
            out.append(x)
            continue
        for start, end in kinds:
            m = start.search(x)
            if m:
                end = end.format(m.group(1)) if "{}" in end else end
                pre = re.match(r"\s*", x).group(0)
                if end not in x[m.end():]:
                    until = end
                if not x[:m.start()].strip():               # (code may stand before it)
                    x = f"{pre}--{x.strip()}"
                break
        else:
            text = next((q for q in ('"""', "'''") if python and x.count(q) % 2), "")
        out.append(x)
    return out


def _whole(lines: list, a: int, b: int, secret: list, room: tuple) -> Optional[tuple]:
    """A stretch as it can be shown: with the block it stands in when it is short, from no place in the
    middle of a block that ends in it, no block open at its end, no half of a comment at its start and none of the next function's at its end. None when
    that does not fit, or when it holds too little code."""
    def ok(x: int, y: int) -> bool:
        return x < y and _fits(lines[x:y], room) and not any(secret[x:y])
    if _is_note(lines[a]) and a > 0 and _is_note(lines[a - 1]):
        up = a
        while up > 0 and _is_note(lines[up - 1]):
            up -= 1
        if ok(up, b):
            a = up
        else:
            while a < b and _is_note(lines[a]):
                a += 1
    def low() -> int:
        return min((_indent(x) for x in lines[a:b] if x.strip() and not _is_note(x)), default=0)

    def start() -> int:
        """Past the closers at its start."""
        at = a
        while at < b and (not lines[at].strip() or _CLOSER.match(lines[at].strip())):
            at += 1
        return at
    a = start()
    if a >= b:
        return None
    for _ in range(3):                              # a few lines say little without the block they are in
        lo, hi = _around(lines, a, b, room)
        if b - a >= 10 or (lo, hi) == (a, b) or not ok(lo, hi):
            break
        a, b = lo, hi
    while a < b:                                    # the block that ends in it: from its first line, else without it
        first = next((k for k in range(a, b) if lines[k].strip() and not _is_note(lines[k])), b)
        if first == b or _indent(lines[first]) <= low():
            break
        up = first - 1
        while up >= 0 and (not lines[up].strip() or _is_note(lines[up]) or _indent(lines[up]) > low()
                           or _CLOSER.match(lines[up].strip())):
            up -= 1
        if up >= 0 and _indent(lines[up]) == low() and ok(up, b):
            a = up
            break
        a = next(k for k in range(first, b) if lines[k].strip() and _indent(lines[k]) <= low())
        a = start()
    least = low()
    while sum(map(_is_real, lines[a:b])) < REAL_MIN:          # or, of a long one, the lines beside them
        up = a > 0 and lines[a - 1].strip() and _indent(lines[a - 1]) >= least \
            and not _CLOSER.match(lines[a - 1].strip()) and ok(a - 1, b)
        a -= bool(up)
        down = b < len(lines) and lines[b].strip() and _indent(lines[b]) >= least and ok(a, b + 1)
        b += bool(down)
        if not (up or down):
            break
    while ok(a, b):
        while b > a and (not lines[b - 1].strip() or _is_note(lines[b - 1])):
            b -= 1
        if b <= a:
            return None
        k = b
        while k < len(lines) and (not lines[k].strip() or _is_note(lines[k])):
            k += 1
        if k == len(lines) or not (_indent(lines[k]) > low() or (
                _CLOSER.match(lines[k].strip()) and _indent(lines[k]) == low())):
            return (a, b) if sum(map(_is_real, lines[a:b])) >= REAL_MIN else None
        b = k + 1                                   # what follows is still of a block that began here
    return None


def _hunks(text: str) -> list:
    """[(first old line, how many, how many new, the old lines, the new ones,
    the first new line)] of a diff without context."""
    out = []
    for h in re.split(r"(?m)^(?=@@ )", text)[1:]:
        head, _, body = h.partition("\n")
        m = re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", head)
        if m:
            out.append((int(m.group(1)), int(m.group(2) or 1), int(m.group(4) or 1),
                        [x[1:].rstrip("\r") for x in body.split("\n") if x.startswith("-")],
                        [x[1:].rstrip("\r") for x in body.split("\n") if x.startswith("+")], int(m.group(3))))
    return out


_PLAIN = ("-p", "-U0", "--no-color", "--no-renames", "--no-ext-diff", "--no-textconv")


def _answer(git, f: str, c: dict, own: set) -> Optional[dict]:
    """The one change that answers a finding: {"sha": its commit, "at": its lines in that
    commit, "old": what the sprint had there before, [] when that is long or was not the sprint's}. The
    one next to the finding's line; of a finding without one the only change of that file; else None."""
    got = []
    for sha in c["fixes"][:4]:
        line = 0
        if c.get("line") and c.get("seen") and git("rev-parse", "--verify", "--quiet", f"{c['seen']}^{{commit}}",
                                                    check=False).strip():
            line = c["line"]                       # where that line stood just before this commit
            for a, n, new, *_ in reversed(_hunks(git("diff", *_PLAIN, c["seen"], f"{sha}^", "--", f":(literal){f}",
                                                       check=False))):
                if a + max(n, 1) <= c["line"]:
                    line += new - n
        for a, n, many, old, new, to in _hunks(git("diff-tree", "--no-commit-id", *_PLAIN, sha, "--", f":(literal){f}",
                                            check=False)):
            if any(sum(ch.isalnum() for ch in x) >= 3 for x in [*old, *new]):
                away = max(a - line, line - (a + max(n, 1) - 1), 0) if line > 0 else None
                got.append((away, sha, a, n, old, range(to, to + many)))
    if len(got) != 1 or got[0][0] is not None or len(c["fixes"]) > 4:
        got = sorted((x for x in got if x[0] is not None and x[0] <= NEAR), key=lambda x: x[0])
    if not got:
        return None
    _, sha, a, n, old, at = got[0]
    if not any(x.strip() for x in old) or len(old) > BEFORE_MAX:
        old = []
    else:
        whose = re.findall(r"(?m)^([0-9a-f]{40,64}) \d+ \d+", git(
            "blame", "--porcelain", "-L", f"{a},{a + n - 1}", f"{sha}^", "--", f, check=False))
        if not whose or not all(w in own for w in whose):
            old = []
    return {"sha": sha, "at": at, "old": old}


def _secret(lines: list) -> list:
    """For each line whether a secret is in it, or it is part of one."""
    from foundry_training.redact import Redactor, known_here
    text = "\n".join(lines)
    clean = Redactor(known_here()).text(text)
    if clean == text:
        return [False] * len(lines)
    left = set(clean.split("\n"))
    return [x not in left for x in lines]


def piece(git, card: dict, f: str, until: float) -> Optional[dict]:
    """The lines of one file to show: those a correction left there, else the largest accepted
    stretch of the sprint's own. {"from", "to", "lines", "before", "commit", "finding"}."""
    touched = [c["sha"] for c in card["own"] if f in c["files"]]
    if not touched:
        return None
    rows = blame(git, card["anchor"], f, touched[0])
    if len(rows) > LONG:
        return None
    lines = [x for _, x, _ in rows]
    look = _read(lines, f)                         # comments of many lines are weighed as notes
    secret = _secret(lines)
    ours = {x["sha"] for x in card["own"]}
    for c in [*[c for c in card.get("corrections") or [] if c["file"] == f], None]:
        want = set(c["fixes"]) if c else set(touched)
        mine = [sha in want and not hid for (sha, *_), hid in zip(rows, secret)]
        # of a correction, the lines that answer the finding; what stood there before only with them
        answer = _answer(git, f, c, ours) if c else None
        met = [answer is not None and sha == answer["sha"] and at in answer["at"] and sum(map(str.isalnum, x)) >= 3
               for sha, x, at in rows]

        def best(spans: list, room: tuple) -> Optional[tuple]:
            """(the lines that answer, their worth, from, to) of the best stretch that can be shown."""
            got = []
            for a, b in spans:
                n = sum(1 for k in range(a, b) if mine[k] and sum(ch.isalnum() for ch in lines[k]) >= 3)
                if n >= (1 if c else REAL_MIN) and not any(secret[a:b]):
                    got.append((sum(met[a:b]), _worth([x for x, m in zip(look[a:b], mine[a:b]) if m]), -a, b))
            for hits, worth, a, b in sorted(got, reverse=True)[:12]:
                span = _whole(look, -a, b, secret, room)
                # (what is shown is the sprint's, and the answer when the stretch had it)
                if span and _fits(lines[span[0]:span[1]], room) and any(mine[k] and _is_real(look[k]) for k in range(*span)) \
                        and bool(hits) == any(met[span[0]:span[1]]):
                    return hits, worth, *span
            return None
        got = best([x for lo, hi in _runs(mine, lines, 3 if c else 0) for x in _cut(look, lo, hi, until)], WIDE)
        if not got:
            continue
        hits, worth, a, b = got
        shas = [rows[k][0] for k in range(a, b) if mine[k]]
        old = _dedent(answer["old"]) if hits and answer["old"] else []
        less = best(_cut(look, a, b, until, SMALL), SMALL) if not _fits(lines[a:b], SMALL) else None
        if less and hits and not less[0]:
            less = None
        out = {"file": f, "from": a + 1, "to": b, "lines": lines[a:b], "finding": c, "worth": worth,
               "level": _level(look[a:b]), "commit": max(sorted(set(shas)), key=shas.count),
               "before": old if not any(_secret(old)) else []}
        out["small"] = {**out, "from": less[2] + 1, "to": less[3], "lines": lines[less[2]:less[3]]} if less else None
        return out
    return None


def still_there(git, base: str, p: dict) -> float:
    """The part of a piece's lines that the code a session starts from has; 0 when the file is gone."""
    now = {x.strip() for x in git("show", f"{base}:{p['file']}", check=False).split("\n")}
    ask = [x.strip() for x in p["lines"] if x.strip()]
    return sum(x in now for x in ask) / len(ask) if ask else 0.0


# ---- the text -----------------------------------------------------------------------------------

def _fence(body: list, path: str) -> str:
    runs = [len(m) for x in body for m in re.findall(r"`+", x)]
    mark = "`" * max(3, max(runs, default=0) + 1)
    end = os.path.splitext(path)[1].lower()
    return f"{mark}{LANG.get(end, end.lstrip('.'))}\n" + "\n".join(body) + f"\n{mark}"


def quotes_of(card: dict, p: Optional[dict]) -> list:
    """The findings a card may quote, best first: that of the piece shown, then the others; what the
    picture review said only beside a picture's own work."""
    mine = (p or {}).get("finding")
    got = ([mine] if mine else []) + [c for c in card.get("corrections") or [] if c is not mine]
    got = [c for c in got if c["weight"] != "minor" or (p and c["file"] == p["file"])]
    if not got and (card["kind"] == "assets" or card["kind"] in ("screens", "map") and (p is None or _is_seen(p["file"]))):
        got = [{**c, "weight": "pictures"} for c in card.get("pictures") or []]
    return got


def _is_seen(path: str) -> bool:
    """Whether a file draws something: a screen or a part of the map, not the data behind it."""
    return kind_of([path]) in ("screens", "map") and not re.search(
        r"(?:^|/)(?:models?|adapters?|state|stores?|controllers?|utils?|net|data|config)/", path, re.I)


# (files, quotes, others on the file, test names, "sent back", the small piece): what is needed least goes first
_SHORTER = ((7, 2, True, 2, True, False), (5, 2, True, 1, True, False), (5, 1, True, 1, True, False),
            (4, 1, False, 1, True, False), (3, 1, False, 0, True, False), (3, 1, False, 0, False, False),
            (5, 1, True, 1, False, True), (3, 1, False, 0, False, True), (2, 1, False, 0, False, True),
            (2, 0, False, 0, False, True), (2, 0, False, 0, False, False))


def render(card: dict, p: Optional[dict], why: str, fresh: float, others: list, common: Iterable[str] = ()) -> str:
    """The card in at most TEXT_MAX characters: what is least needed goes first, its goal and the
    files changed together last. `common`: files that say nothing, for every sprint changes them."""
    from foundry_training.redact import Redactor, known_here
    clean = Redactor(known_here()).text
    task, common = card["task"], set(common)
    card = {**card, "title": clean(card.get("title") or ""), "goal": clean(card.get("goal") or "")}
    quotes = [f"- ({c['weight']}) " + (f"`{c['file']}`: " if c.get("file") else "") + c["text"]
              + (f" (put right in `{c['by'][:12]}`)" if c.get("by") else "") for c in quotes_of(card, p)]
    names = [n for f, n in card.get("names") or [] if f in (card.get("tests") or [])[:1]]
    code = sorted((f for f in card["code"] if f not in common), key=lambda f: (is_test(f), -card["code"][f], f))
    if p or code:
        files, total = [f for f in code if not p or f != p["file"]], len([f for f in code if not p or f != p["file"]])
    else:
        files, total = card["files"], card["files_total"]

    def text(most: int, quote: int, more: bool, proof: int, before: bool, small: bool, bare: bool = False) -> tuple:
        shown = (p["small"] or p) if p and small else p
        out = [HEAD, f"Chosen by the coordinator: {why}. Your plan and the code in this checkout decide; where "
                     "they say something else, they are right."]
        out.append(f"**{task}{': ' + card['title'] if card.get('title') else ''}** (approved "
                   f"{time.strftime('%Y-%m-%d', time.gmtime(card['done']))})")
        if card.get("goal") and not bare:
            out.append(f"Goal: {card['goal']}")
        if files and not bare:
            out.append(("Changed together with it: " if p else "Files: ") + ", ".join(f"`{f}`" for f in files[:most])
                       + (f" and {total - most} more" if total > most else ""))
        block = _fence(_dedent(shown["lines"]), shown["file"]) if shown else ""
        if shown:
            out.append(f"`{shown['file']}`, lines {shown['from']}-{shown['to']} as approved"
                       + ("" if shown.get("fresh", fresh) >= 1 else " (changed since: read the file)") + ":")
            out.append(block)
            if before and shown["before"]:
                out.append("sent back:\n" + _fence(shown["before"], shown["file"]))
        out += [f"Made with: {x}" for x in card.get("recipe") or []]
        if quotes[:quote]:
            out.append("The review sent back, and it was put right:\n" + "\n".join(quotes[:quote]))
        said = "".join(f"`{f}`" for f in (card.get("tests") or [])[:1])
        if said and names[:proof]:
            said += " (" + ", ".join(f'"{n}"' for n in names[:proof]) + ")"
        passed = ", ".join(card.get("checks") or []) if more else ""
        if said or passed:
            out.append("Proved by: " + "; ".join(x for x in (said, f"checks passed: {passed}" if passed else "") if x))
        out.append(f"To read all of it: `git show {(p or {}).get('commit', card['anchor'])[:12]}`"
                   + (" (also changed this file: " + ", ".join(f"{t} `{s[:12]}`" for t, s in others) + ")"
                      if more and others else ""))
        out.append(TAIL)
        return "\n".join(out), block
    for how in (*_SHORTER, (0, 0, False, 0, False, True, True)):
        got, block = text(*how)
        got = clean(got)
        if len(got) <= TEXT_MAX:              # whole, or not at all
            return got if got.startswith(HEAD) and got.endswith(TAIL) and block in got else ""
    return ""


# ---- choosing -----------------------------------------------------------------------------------

def _weights(cards: list) -> dict:
    """{code file: what sharing it says}: much for a rare one, nothing for one that more than one
    sprint in eight changes (a test index, the texts, a list of ids)."""
    n: dict = {}
    for c in cards:
        for f in c["code"]:
            n[f] = n.get(f, 0) + 1
    most = max(5, len(cards) * 0.12)
    return {f: math.log(1 + len(cards) / k) * (0.3 if is_test(f) else 1.0) for f, k in n.items() if k <= most}


def rank(cards: list, want: dict) -> list:
    """[(score, card, rule, [shared])], best first. `want`: {"task", "title", "goal", "files"}."""
    w = _weights(cards)
    known = {f for c in cards for f in c["code"]}
    named = [f for f in want["files"] if f in known or not any(ch in f for ch in "*?[")]
    globs = [f for f in want["files"] if f not in named]
    kind, said = kind_of([f.split("*")[0] or f for f in want["files"]]), words(f"{want['title']} {want['goal']}")
    folders = {x for x in map(folder, want["files"]) if x and not any(ch in x for ch in "*?[")}
    in_folders: dict = {}
    for c in cards:
        for x in c["folders"]:
            in_folders[x] = in_folders.get(x, 0) + 1
    out = []
    for c in cards:
        shared = {f: w[f] for f in named if f in c["code"] and f in w}
        for g in globs:
            for f in c["code"]:
                if f in w and f not in shared and fnmatch.fnmatch(f, g):
                    shared[f] = w[f] * 0.3
        rule = "file"
        whole = math.sqrt(math.fsum(w[f] ** 2 for f in c["code"] if f in w)) or 1.0
        if not shared:
            rule = "folder"
            shared = {x: 0.5 * math.log(1 + len(cards) / in_folders[x]) for x in c["folders"] if x in folders}
            whole = math.sqrt(len(c["folders"])) or 1.0
        if not shared:
            continue
        near = words(f"{c['title']} {c['goal']}")
        score = math.fsum(shared.values()) / whole * (1.25 if c["kind"] == kind else 1.0) \
            + 0.25 * (len(said & near) / len(said) if said else 0)
        out.append((score, c, rule, sorted(shared, key=lambda f: (-shared[f], f))))
    # shared code comes before a shared test, that before a shared folder; of equals, the newer one
    return sorted(out, key=lambda x: (x[2] == "folder", all(map(is_test, x[3])), -round(x[0], 3), -x[1]["done"],
                                      x[1]["task"]))


def choose(cards: list, want: dict, git, base: str, before: Optional[float] = None) -> dict:
    """{"card", "text", "rule", "near", "reason"}: the card for a sprint that starts at `base`, ""
    with the reason when there is none. `before`: only sprints that finished before that moment."""
    end = time.time() + CHOICE_S
    near: list = []
    try:
        return _choose(cards, want, _Until(git, end), base, before, end, near)
    except Late:
        return {**_NONE, "rule": _AGAIN, "near": near, "reason": "the choice took too long"}


_NONE = {"card": "", "text": "", "rule": "", "near": [], "anchor": ""}


def _choose(cards: list, want: dict, git, base: str, before: Optional[float], end: float, looked: list) -> dict:
    if not base or not git("rev-parse", "--verify", "--quiet", f"{base}^{{commit}}", check=False).strip():
        return {**_NONE, "rule": _AGAIN, "reason": "the commit this session starts from is not in the repository here"}
    pool = [c for c in cards if c["task"] != want["task"] and (before is None or c["done"] < before)]
    if not pool:
        return {**_NONE, "rule": _AGAIN, "reason": "no finished sprint has a card yet"}
    ranked, seen, said, rare = rank(pool, want), [], {}, _weights(pool)

    def held(c: dict) -> bool:
        if c["task"] not in said:
            said[c["task"]] = git("merge-base", c["anchor"], base, check=False).strip() == c["anchor"]
        return said[c["task"]]

    def near(but: str = "") -> list:
        return [{"card": c["task"], "score": round(s, 2), "shared": shared[:2],
                 **({"why": passed[c["task"]]} if c["task"] in passed else {})}
                for s, c, _, shared in ranked[:6] if c["task"] != but][:4]

    def made(score: float, c: dict, rule: str, shared: list, got: Optional[dict], fresh: float) -> dict:
        """The answer with this sprint's card, {} when it does not fit into one."""
        what = f"it changed `{got['file'] if got else shared[0]}`, which this sprint's plan names too" \
            if rule == "file" else f"it made assets in the same folder (`{shared[0]}`)"
        others = []
        if got:
            for x in sorted((x for x in pool if x is not c and got["file"] in x["code"]),
                            key=lambda x: (-x["done"], x["task"]))[:4]:
                if len(others) < 2 and held(x):
                    last = [y["sha"] for y in x["own"] if got["file"] in y["files"]]
                    if last:
                        others.append((x["task"], last[-1]))
        ours = {x["sha"] for x in c["own"]}
        for x in quotes_of(c, got)[:2]:             # the commit that put it right, where that can be told
            if x.get("fixes"):
                answer = _answer(git, x["file"], x, ours)
                x["by"] = answer["sha"] if answer else x["fixes"][0] if len(x["fixes"]) == 1 and not x.get("line") else ""
        proof = [f for f in c["tests"] if f in rare]      # not an index that every sprint adds a line to
        text = render({**c, "tests": proof}, got, what, fresh, others, [f for f in c["code"] if f not in rare])
        return {"card": c["task"], "text": text, "rule": rule, "near": near(c["task"]), "anchor": c["anchor"],
                "reason": f"{what}; score {score:.2f}" + ("" if fresh >= 1 else "; changed since")} if text else {}
    passed: dict = {}
    weak = None
    for score, c, rule, shared in ranked[:12]:
        looked[:] = near()
        if not held(c):
            passed[c["task"]] = "its work is not in the code this session starts from"
            continue
        if len(seen) >= LOOK_AT:
            break
        seen.append(c["task"])
        # what it built, then what proved it
        files = sorted(shared, key=is_test) if rule == "file" else \
            sorted((f for f in c["code"] if not is_test(f)), key=lambda f: (-c["code"][f], f))
        got, fresh, read, best = None, 1.0, False, ()
        for f in files[:FILES_EACH]:
            p = piece(git, c, f, end)
            read = read or p is not None
            here = still_there(git, base, p) if p else 0.0
            if here < 0.5:
                continue
            p["fresh"] = here
            if p["small"]:
                p["small"]["fresh"] = still_there(git, base, p["small"])
                if p["small"]["fresh"] < 0.5:
                    p["small"] = None
            rank_ = (p["finding"] is not None, p["level"] > 0 and not is_test(f), p["level"], p["worth"])
            if got is None or rank_ > best:
                got, fresh, best = p, here, rank_
            if got["finding"] or (got["level"] == 2 and got["worth"] >= ENOUGH):
                break                                     # else the next file may show more
        if got is None and not (c["kind"] == "assets" and (c["recipe"] or c["pictures"])):
            passed[c["task"]] = "none of its code is still there as it was approved" if read else \
                "it has no piece of code that can be shown"
            continue
        if got and not got["level"] and not got["finding"]:       # only a list of data: the next sprint may show more
            weak = weak or (score, c, rule, shared, got, fresh)
            passed[c["task"]] = "it has only a list of data to show"
            continue
        answer = made(score, c, rule, shared, got, fresh)
        if answer:
            return answer
        passed[c["task"]] = "it does not fit into a card"
    answer = made(*weak) if weak else {}
    return answer or {
        **_NONE, "near": near(), "reason": "no earlier sprint is near enough" if not ranked else
        "the near ones have nothing to show: " + "; ".join(f"{k}: {v}" for k, v in list(passed.items())[:3])}


# ---- in the running coordinator -------------------------------------------------------------------

EVERY_S = 60.0
MOST = 20                         # sprints a pass
_MARK = "work_card"               # the word in a session's binding; the router leaves its own past work out


def mode(P) -> str:
    from .automation import get
    got = str(get(P, "work_examples") or "off")
    return got if got in MODES else "off"


def _for_persona(P, tid: str) -> bool:
    from .automation import get
    only = [str(x) for x in get(P, "work_examples_personas") or []]
    return not only or P.profile.persona("implementer", tid) in only


def _git(P) -> SG.Git:
    """The project's repository on this machine (a slot lane's copy here)."""
    return SG.Git(getattr(P.ws, "mirror", "") or P.profile.workspace, timeout=15)


def todo(q: Callable, project: str) -> list:
    """[(sprint, when it finished, when it was graded)] that have no card of these rules, newest first."""
    if not _has(q, "sprint_files"):
        return []
    have = {r["task_id"]: (r["version"], r["graded"]) for r in q(
        "SELECT task_id, version, graded FROM work_cards WHERE project_id=?", (project,))} \
        if _has(q, "work_cards") else {}
    return [(r["task_id"], float(r["completed_ts"] or 0), r["ts"]) for r in q(
        "SELECT task_id, completed_ts, ts FROM sprint_files WHERE project_id=? ORDER BY completed_ts DESC",
        (project,)) if have.get(r["task_id"]) != (VERSION, r["ts"])]


def grades_of(q: Callable, project: str, task: str) -> list:
    return [SG._js(r["data"], {}) for r in q("SELECT data FROM session_grades WHERE project_id=? AND task_id=? "
                                             "ORDER BY session_id", (project, task))]


def packed(got: dict) -> str:
    """A card as it is stored. The names in it are sorted: what has an order is a list."""
    return json.dumps(got, sort_keys=True)


def keep(store, project: str, task: str, graded: float, got: dict) -> None:
    migrate(store)
    store.x("INSERT INTO work_cards (project_id, task_id, version, graded, data, ts) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(project_id, task_id) DO UPDATE SET version=excluded.version, graded=excluded.graded, "
            "data=excluded.data, ts=excluded.ts",
            (project, task, VERSION, graded, packed(got), time.time()))


def cards(q: Callable, project: str) -> list:
    """The cards that may be shown."""
    if not _has(q, "work_cards"):
        return []
    got = [SG._js(r["data"], {}) for r in q("SELECT data FROM work_cards WHERE project_id=? AND hidden=0 AND "
                                            "version=? ORDER BY task_id", (project, VERSION))]
    from .fixed_tasks import sprints
    apart = sprints(q, project)               # a test task's answer is no example
    return [c for c in got if c.get("task") and c["task"] not in apart]


def tick(c, P) -> None:
    """Once a minute, and only while the setting is not off: a card for each graded sprint, in a thread."""
    from .automation import get
    if mode(P) == "off" and not get(P, "session_search"):        # the sessions' search looks in them too
        return
    st = c.__dict__.setdefault("_work_cards", {"at": {}, "live": {}, "bad": {}, "said": {}})
    now = time.time()
    if now - st["at"].get(P.id, 0) < EVERY_S:
        return
    st["at"][P.id] = now
    th = st["live"].get(P.id)
    if th is not None and th.is_alive():
        return
    migrate(c.store)
    th = st["live"][P.id] = threading.Thread(target=_live, args=(c, P, st), daemon=True, name=f"work-cards-{P.id}")
    th.start()


def _live(c, P, st: dict) -> None:
    q = None
    try:
        q = SG.reader(c.store.path)
        bad = st["bad"].setdefault(P.id, {})
        git = SG.Git(P.profile.workspace, timeout=60)
        git("rev-parse", "--git-dir")                             # else the next pass asks again
        for task, done, graded in [x for x in todo(q, P.id) if bad.get((x[0], x[2]), 0) < time.time()][:MOST]:
            try:
                keep(c.store, P.id, task, graded, facts(
                    q, git, P.id, task, done, grades_of(q, P.id, task),
                    describe=lambda t, rev: P.adapter.describe_at(t, rev, P.ws)))
            except Exception as e:                                # noqa: BLE001
                bad[(task, graded)] = time.time() + 3600          # it holds up none of the others
                _tell(c, st, P.id, f"{task}: {type(e).__name__}: {e}"[:300])
    except Exception as e:                                        # noqa: BLE001
        _tell(c, st, P.id, f"{type(e).__name__}: {e}"[:300])
    finally:
        if q is not None:
            q.close()


def _tell(c, st: dict, project: str, trouble: str) -> None:
    if st["said"].get(project) != trouble:
        st["said"][project] = trouble
        c.log(f"{project}: worked examples: {trouble}")


def _row(store, project: str, task: str, run_id: str) -> Optional[dict]:
    if not getattr(store, "_work_cards_ready", False) and not _has(store.q, "work_examples"):
        return None
    r = store.q("SELECT * FROM work_examples WHERE project_id=? AND task_id=? AND run_id=?", (project, task, run_id))
    return r[0] if r else None


def _shown(r: Optional[dict]) -> str:
    """What a run's first prompt holds of it."""
    return f"\n\n{r['text']}\n" if r and r["mode"] == "on" and r["text"] else ""


def again(c, P, tid: str, run_id: str) -> str:
    """The part of a first prompt that is made again: what that run got, whatever the setting is
    now and however a card would be written today."""
    try:
        return _shown(_row(c.store, P.id, tid, run_id))
    except Exception:                                             # noqa: BLE001
        return ""


def _note(store, P, tid: str, run_id: str, got: dict, how: str) -> dict:
    migrate(store)
    store.x("INSERT OR IGNORE INTO work_examples (project_id, task_id, run_id, session_id, card, text, mode, rule, "
            "reason, near, anchor, ts) VALUES (?,?,?,'',?,?,?,?,?,?,?,?)",
            (P.id, tid, run_id, got["card"], got["text"], how, got["rule"], got["reason"][:600],
             json.dumps(got["near"]), got.get("anchor") or "", time.time()))
    return _row(store, P.id, tid, run_id)


def for_build(c, P, t: dict, spec, run_id: str, base: str) -> str:
    """The card for a building or repairing session's first prompt, "" when there is none or the
    setting only records. Never stops a start: what fails is noted."""
    tid = t["task_id"]
    try:
        had = _row(c.store, P.id, tid, run_id)
        if had is not None:
            return _shown(had)
        how = mode(P)
        if how == "off" or not _for_persona(P, tid):
            return ""
        migrate(c.store)
        # one answer for a sprint: every later session gets the same card, to the byte, or none too
        was = c.store.q("SELECT * FROM work_examples WHERE project_id=? AND task_id=? AND rule NOT IN ('summary',?) "
                        "AND withdrawn=0 ORDER BY ts DESC LIMIT 1", (P.id, tid, _AGAIN))
        git = _git(P)
        if was:
            got = {**{k: was[0][k] or "" for k in ("card", "text", "rule", "reason", "anchor")},
                   "near": SG._js(was[0]["near"], [])}
            at = got["anchor"]
            if at and git("merge-base", at, base, check=False).strip() != at:
                got = {**_NONE, "rule": _AGAIN, "reason": f"the work of {got['card']}, this sprint's example, is not in "
                                                          "the code this session starts from"}
        else:
            want = {"task": tid, "title": spec.title, "goal": goal_of(_mended(spec.spec), tid), "files": list(spec.scope)}
            got = choose(cards(c.store.q, P.id), want, git, base)
        return _shown(_note(c.store, P, tid, run_id, got, how))
    except Exception as e:                                        # noqa: BLE001
        return _failed(c, P, tid, run_id, e)


def _failed(c, P, tid: str, run_id: str, e: Exception) -> str:
    """No card, and that is this run's answer: a start that is tried again does not ask again."""
    why = f"{type(e).__name__}: {e}"[:300]
    try:
        _note(c.store, P, tid, run_id, {**_NONE, "rule": _AGAIN, "reason": f"it could not be chosen ({why})"}, mode(P))
        c.store.event(P.id, tid, "warning", detail={"work_example": why})
    except Exception:                                             # noqa: BLE001 - it never stops a start
        pass
    return ""


def for_close(c, P, t: dict, spec, run_id: str) -> str:
    """One line for a closing session: the newest accepted summary of the same kind of work, when
    that file is in its checkout."""
    tid = t["task_id"]
    try:
        had = _row(c.store, P.id, tid, run_id)
        if had is not None:
            return _shown(had)
        how = mode(P)
        if how == "off" or not _for_persona(P, tid):
            return ""
        kind = kind_of([f.split("*")[0] or f for f in spec.scope])
        pool = sorted((x for x in cards(c.store.q, P.id) if x.get("summary") and x["kind"] == kind
                       and x["task"] != tid), key=lambda x: (-x["done"], x["task"]))
        x = next((x for x in pool[:5] if P.ws.exists(x["summary"])), None)
        if x is None:
            return ""
        got = {"card": x["task"], "rule": "summary", "reason": f"the newest accepted summary of the same kind ({kind})",
               "near": [], "text": f"{CLOSING}`{x['summary']}`."}
        return _shown(_note(c.store, P, tid, run_id, got, how))
    except Exception as e:                                        # noqa: BLE001
        return _failed(c, P, tid, run_id, e)


def bound(c, P, sid: str, tid: str, run_id: str) -> dict:
    """What a session's binding says of its card, {} when its prompt holds none. The first time, the
    choice is written down as an event of that session."""
    try:
        r = _row(c.store, P.id, tid, run_id)
        if r is None:
            return {}
        if not r["session_id"]:
            c.store.x("UPDATE work_examples SET session_id=? WHERE project_id=? AND task_id=? AND run_id=?",
                      (sid, P.id, tid, run_id))
            c.store.event(P.id, tid, "work_example", session_id=sid, detail={
                "mode": r["mode"], "card": r["card"], "rule": r["rule"], "reason": r["reason"],
                "near": SG._js(r["near"], []), "chars": len(r["text"] or "")})
        return {_MARK: r["card"]} if r["mode"] == "on" and r["text"] and r["rule"] != "summary" else {}
    except Exception:                                             # noqa: BLE001 - a mark never stops a session
        return {}


def hide(c, P, card: str, off: bool, by: str) -> str:
    """The page's "Never show this one": no later session gets this card. A session that has it in
    its prompt keeps it."""
    migrate(c.store)
    if not c.store.q("SELECT 1 FROM work_cards WHERE project_id=? AND task_id=?", (P.id, card)):
        raise ValueError(f"{card} has no card")
    with c.store.tx():
        c.store.x("UPDATE work_cards SET hidden=?, hidden_by=? WHERE project_id=? AND task_id=?",
                  (int(off), by[:80] if off else "", P.id, card))
        c.store.x("UPDATE work_examples SET withdrawn=? WHERE project_id=? AND card=?", (int(off), P.id, card))
    c.store.event(P.id, card, "work_card_hidden" if off else "work_card_shown", detail={"by": by[:80]})
    return f"{card} is not shown as an example again" if off else f"{card} may be shown as an example again"


def view(q: Callable, project: str, t: dict) -> Optional[dict]:
    """For the sprint's page: the card its sessions got (or would have got), None when nothing was chosen."""
    if not _has(q, "work_examples"):
        return None
    rows = q("SELECT * FROM work_examples WHERE project_id=? AND task_id=? AND rule<>'summary' "
             "ORDER BY rule=?, ts DESC LIMIT 1", (project, t["task_id"], _AGAIN))
    if not rows:
        return None
    r = rows[0]
    n = q("SELECT COUNT(*) AS n FROM work_examples WHERE project_id=? AND task_id=? AND card=? AND "
          "rule<>'summary' AND session_id<>''", (project, t["task_id"], r["card"]))[0]["n"]
    return {"mode": r["mode"], "card": r["card"], "text": r["text"] or "", "rule": r["rule"], "reason": r["reason"],
            "near": SG._js(r["near"], []), "sessions": n, "hidden": bool(r["withdrawn"])}


def status(c) -> dict:
    """{project: how its worked examples stand} for the heartbeat; only projects that use them."""
    out = {}
    for pid, P in c.projects.items():
        how, q = mode(P), c.store.q
        if how == "off":
            continue
        n = lambda sql, *a: q(sql, (pid, *a))[0]["n"]                                          # noqa: E731
        graded = n("SELECT COUNT(*) AS n FROM sprint_files WHERE project_id=?") if _has(q, "sprint_files") else 0
        done = n("SELECT COUNT(*) AS n FROM tasks WHERE project_id=? AND state='COMPLETE'")
        got = {"mode": how, "finished": done, "graded": graded, "cards": 0, "hidden": 0, "sessions": 0, "why": ""}
        if _has(q, "work_cards"):
            got["cards"] = n("SELECT COUNT(*) AS n FROM work_cards WHERE project_id=? AND hidden=0 AND version=? AND "
                             "data NOT LIKE '{\"none\"%'", VERSION)
            got["hidden"] = n("SELECT COUNT(*) AS n FROM work_cards WHERE project_id=? AND hidden=1")
            got["sessions"] = n("SELECT COUNT(*) AS n FROM work_examples WHERE project_id=? AND card<>'' AND "
                                "rule<>'summary' AND session_id<>''")
            got["left"] = max(0, graded - n("SELECT COUNT(*) AS n FROM work_cards WHERE project_id=? AND version=?",
                                            VERSION))
        if not graded:
            got["why"] = "no finished sprint is graded yet: grade them first (Finished work)"
        elif not got["cards"]:
            got["why"] = "the cards are being made" if got.get("left") else "no graded sprint has work that can be shown"
        elif done - graded > 0:
            got["why"] = f"{done - graded} finished sprints are not graded, so they have no card"
        out[pid] = got
    return out


# ---- python -m foundry_coordinator work-cards -------------------------------------------------------

def add_parser(sub) -> None:
    p = sub.add_parser("work-cards", help="the worked examples of a project: counts; with --write, a card for "
                                          "each graded sprint; --pairs shows what the newest sprints would get")
    p.add_argument("project")
    p.add_argument("--write", action="store_true", help="keep the cards. Without it nothing is written and the "
                                                        "database is opened read-only")
    p.add_argument("--pairs", type=int, default=0, metavar="N", help="for the N newest finished sprints: the card "
                                                                     "each would have got when it started")
    p.add_argument("--sprint", action="append", default=[], help="the same for this sprint (repeatable)")
    p.add_argument("--grades", default="", metavar="FILE", help="take the grades from the rows `grade-work --rows` "
                                                                "wrote, for a store that has none yet")
    p.add_argument("--repo", default="", help="the game's checkout (default: the project's workspace)")
    p.add_argument("--out", default="", metavar="FILE", help="write the pairs to this file")


def _started(q: Callable, project: str, task: str) -> tuple:
    """(the commit a sprint's first session started from, when)."""
    for r in q("SELECT created_ts, data FROM sessions WHERE project_id=? AND task_id=? AND role='implementer' "
               "ORDER BY created_ts LIMIT 1", (project, task)):
        d = SG._js(r["data"], {})
        return str(d.get("head_start") or d.get("prompt_head") or ""), float(r["created_ts"] or 0)
    return "", 0.0


def pairs(q: Callable, git, project: str, have: list, tasks: list) -> list:
    """Per sprint: what it was, and the card it would have got at its first start."""
    by = {c["task"]: c for c in have}
    out = []
    for task in tasks:
        me = by.get(task) or {}
        base, ts = _started(q, project, task)
        if not base and me:
            base, ts = f"{me['own'][0]['sha']}^", float(me["own"][0]["at"])
        # what a start reads: the plan of that commit, without what the sprint wrote into it later
        text = plan_at(git, base, task) if base else ""
        want = {"task": task, "title": title_of(text, task), "goal": goal_of(text, task), "files": plan_files(text)} \
            if plan_files(text) else {"task": task, "title": me.get("title") or "", "goal": me.get("goal") or "",
                                      "files": me.get("plan_files") or sorted(me.get("code") or {})}
        out.append({"task": task, **{k: want[k] for k in ("title", "goal", "files")}, "at_start": bool(plan_files(text)),
                    **{"got": choose(have, want, git, base, ts or None)}})
    return out


def pairs_text(rows: list) -> str:
    out = [f"# What the {len(rows)} newest sprints would have got", ""]
    for r in rows:
        g = r["got"]
        out += [f"## {r['task']}: {r['title']}", "", f"Goal: {r['goal']}", "",
                f"Files its plan names ({'at the start' if r['at_start'] else 'as approved: the start has none'}): " + ", ".join(f"`{f}`" for f in r["files"] if is_code(f))[:900], "",
                f"**Card: {g['card'] or 'none'}** ({g['reason']})", "",
                "Near: " + (", ".join(f"{x['card']} {x['score']} ({', '.join(x['shared'])})"
                                      + (f", passed over: {x['why']}" if x.get("why") else "") for x in g["near"])
                            or "nothing"), ""]
        if g["text"]:
            out += [f"{len(g['text'])} characters:", "", "\n".join("> " + x for x in g["text"].split("\n")), ""]
    return "\n".join(out)


def command(a, state_dir: str, say: Callable = print) -> int:
    path = os.path.join(state_dir, "coordinator.sqlite")
    if not os.path.isfile(path):
        say(f"error: no coordinator database at {path}")
        return 2
    q, store = SG.reader(path), None
    try:
        row = q("SELECT workspace FROM projects WHERE project_id=?", (a.project,))
        if not row:
            say(f"error: unknown project {a.project!r}")
            return 2
        git = SG.Git(a.repo or row[0]["workspace"] or "", timeout=120)
        rec = SG.Records(q, a.project)
        done = dict(rec.done())
        rows: dict = {}
        if a.grades:
            if a.write:
                say("error: --grades is for looking; the cards are kept from the store's own grades (grade-work --write)")
                return 2
            with open(a.grades, encoding="utf-8") as f:
                for line in f:
                    r = json.loads(line)
                    rows.setdefault(r["task_id"], []).append(r)
            graded = {t: 0.0 for t in rows}
        else:
            graded = {r["task_id"]: r["ts"] for r in q("SELECT task_id, ts FROM sprint_files WHERE project_id=?",
                                                       (a.project,))} if _has(q, "sprint_files") else {}
        say(f"{len(done)} finished sprints, {len(graded)} graded")
        if not graded:
            say("no cards: they are made from the grades (python -m foundry_coordinator grade-work "
                f"{a.project} --write, or Finished work on the Training page)")
            return 0
        if a.write:
            from .store import Store
            store = Store(path)
            migrate(store)
        kept = {r["task_id"]: SG._js(r["data"], {}) for r in q(
            "SELECT task_id, data, version, graded FROM work_cards WHERE project_id=?", (a.project,))
            if (r["version"], r["graded"]) == (VERSION, graded.get(r["task_id"]))} if _has(q, "work_cards") else {}
        hidden = {r["task_id"] for r in q("SELECT task_id FROM work_cards WHERE project_id=? AND hidden=1",
                                          (a.project,))} if _has(q, "work_cards") else set()
        have, why, shown = [], {}, time.time()
        for n, task in enumerate(sorted((t for t in graded if t in done), key=lambda t: done[t]), 1):
            got = kept.get(task)
            if got is None:
                try:
                    # through the stored form, as a session's card comes: what is seen here is what it gets
                    got = json.loads(packed(facts(q, git, a.project, task, done[task],
                                                  rows.get(task) or grades_of(q, a.project, task))))
                except Exception as e:                            # noqa: BLE001
                    got = {"none": f"it could not be read ({type(e).__name__})"}
                    say(f"  {task}: {type(e).__name__}: {e}"[:300])
                else:
                    if store:
                        keep(store, a.project, task, graded[task], got)
            if got.get("task"):
                have.append(got)
            else:
                why[got.get("none")] = why.get(got.get("none"), 0) + 1
            if time.time() - shown >= 30:
                shown = time.time()
                say(f"  {n} of {len(graded)} sprints")
        kinds: dict = {}
        for c in have:
            kinds[c["kind"]] = kinds.get(c["kind"], 0) + 1
        say(f"{len(have)} cards" + (f", {len(hidden)} of them never shown" if hidden else "") + ": "
            + ", ".join(f"{k} {n}" for k, n in sorted(kinds.items(), key=lambda x: -x[1])))
        say(f"  with a review's words on code: {sum(bool(c['corrections']) for c in have)}, with the picture "
            f"review's: {sum(bool(c['pictures']) for c in have)}, with a recipe: {sum(bool(c['recipe']) for c in have)}")
        for k, n in sorted(why.items(), key=lambda x: -x[1]):
            say(f"  no card for {n}: {k}")
        newest = sorted((t for t in graded if t in done), key=lambda t: -done[t])[:max(0, a.pairs)]
        ask = list(dict.fromkeys([*a.sprint, *newest]))
        if ask:
            got = pairs(q, git, a.project, [c for c in have if c["task"] not in hidden], ask)
            say(f"{sum(bool(r['got']['card']) for r in got)} of {len(got)} sprints would have got a card")
            text = pairs_text(got)
            if a.out:
                with open(a.out, "w", encoding="utf-8", newline="\n") as f:
                    f.write(text)
                say(f"written to {a.out}")
            else:
                say(text)
        say("kept" if store else "nothing was written (--write keeps the cards)")
        return 0
    except (SG.GitGone, OSError, ValueError) as e:
        say(f"error: {e}")
        return 2
    finally:
        q.close()
